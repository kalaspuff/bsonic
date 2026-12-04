"""Models and embedded documents: :class:`Model`, :class:`Document` and the metaclass behind them.

A model's fields live in ``__slots__``: reading ``user.age`` runs no Python code. Each concrete
class gets a metaclass of its own, whose properties answer ``User.age`` with the field's path, and
the class's ``__setattr__`` validates assignments. Instances that bsonic reads are built in Rust,
without ``__init__`` or validation (docs/design/api.md sections 3.1 and 15).
"""

from __future__ import annotations

import contextlib
import copy as _copy
import re
import sys
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, Self, dataclass_transform, override

from bsonic import _core
from bsonic._schema import (
    COPY,
    DEFAULT,
    REQUIRED,
    Declared,
    Invalid,
    Schema,
    check_key,
    field_errors,
    raise_invalid,
    schema_of,
)
from bsonic.attributes import MISSING, FieldInfo, created_at, field, id_field, ttl, updated_at, version
from bsonic.errors import DocumentDecodeError, FieldError, FieldNotLoadedError
from bsonic.expressions import Attr
from bsonic.types import ObjectId

if TYPE_CHECKING:
    from bsonic._core import DocumentPlan

__all__ = [
    "Document",
    "Model",
    "ModelMeta",
    "ModelOptions",
    "after_delete",
    "after_load",
    "after_save",
    "after_update",
    "before_delete",
    "before_save",
    "before_update",
    "undeclared",
    "upgrade",
    "validator",
]

#: The slots bsonic keeps on instances besides the fields: undeclared keys of a stored document
#: (models and documents), and for models the document's bytes as read and the repository.
_DOCUMENT_SLOTS: Final = ("_bsonic_extra",)
_MODEL_SLOTS: Final = ("_bsonic_extra", "_bsonic_raw", "_bsonic_repo")
_AUTOMATIC: Final = frozenset({"created_at", "updated_at", "version"})


@dataclass(frozen=True, slots=True)
class ModelOptions:
    """A model's class keywords, with what it inherits.

    Attributes:
        is_model: A model (``bsonic.Model``) rather than an embedded document.
        abstract: Declares fields for subclasses; no instances.
        collection: The logical collection name.
        database: The logical database name, when not the client's default.
        entity: The name stored in the type attribute for this class's documents.
        type_attribute: The stored name of the entity (``"_type"`` by default).
        undeclared: ``"keep"`` or ``"forbid"`` keys that no field declares.
    """

    is_model: bool
    abstract: bool = False
    collection: str | None = None
    database: str | None = None
    entity: str | None = None
    type_attribute: str | None = None
    undeclared: Literal["keep", "forbid"] = "keep"


# ---- decorators ------------------------------------------------------------------------------

_MARK: Final = "__bsonic_mark__"
_HOOKS: Final = ("before_save", "after_save", "before_update", "after_update", "before_delete", "after_delete")


def _mark[F: Callable[..., Any]](function: F, mark: str) -> F:
    target = getattr(function, "__func__", function)  # a classmethod or staticmethod
    setattr(target, _MARK, mark)
    return function


def validator[F: Callable[..., Any]](function: F) -> F:
    """Marks a method as a model validator: ``def check(self) -> None``, raising ``ValueError``.

    Validators check rules across fields. They run after the fields are validated, on
    construction, and before every write.

    Example::

        class Booking(bsonic.Model, collection="bookings"):
            starts: Attr[datetime]
            ends: Attr[datetime]

            @bsonic.validator
            def ends_after_start(self) -> None:
                if self.ends <= self.starts:
                    raise ValueError("ends must be after starts")
    """
    return _mark(function, "validator")


def upgrade[F: Callable[..., Any]](function: F) -> F:
    """Marks a classmethod that upgrades a stored document that its model cannot read.

    It receives the document as a ``dict`` (as bsonic decodes documents without a model) and returns
    it upgraded; bsonic decodes the result again. It runs only for documents that fail to decode,
    so those of the current shape stay on the fast path.

    Example::

        @bsonic.upgrade
        @classmethod
        def from_v1(cls, document: dict[str, Any]) -> dict[str, Any]:
            if isinstance(document.get("age"), str):  # version 1 stored ages as text
                document["age"] = int(document["age"])
            return document
    """
    return _mark(function, "upgrade")


def before_save[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before the instance is written by ``create()``,
    ``put()`` or ``save()``; it may change the instance, and raising aborts the write.
    """  # noqa: D205
    return _mark(function, "before_save")


def after_save[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after the instance was written (see :func:`before_save`)."""
    return _mark(function, "after_save")


def before_update[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before an update of the instance; raising aborts it."""
    return _mark(function, "before_update")


def after_update[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after an update of the instance."""
    return _mark(function, "after_update")


def before_delete[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before the instance is deleted; raising aborts it."""
    return _mark(function, "before_delete")


def after_delete[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after the instance was deleted."""
    return _mark(function, "after_delete")


def after_load[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync) that runs on each instance read from MongoDB."""
    return _mark(function, "after_load")


def collect_methods(
    cls: type,
) -> tuple[list[Callable[[Any], Any]], list[Callable[[dict[str, Any]], dict[str, Any]]], dict[str, list[Any]]]:
    """The validators, upgrades and hooks of a class, its bases' first, by name (overrides win)."""
    found: dict[str, tuple[str, Any]] = {}
    for klass in reversed(cls.__mro__):
        for name, value in vars(klass).items():
            mark = getattr(getattr(value, "__func__", value), _MARK, None)
            if mark is not None:
                found[name] = (mark, value)
            elif name in found:
                del found[name]  # overridden without the mark
    validators: list[Callable[[Any], Any]] = []
    upgrades: list[Callable[[dict[str, Any]], dict[str, Any]]] = []
    hooks: dict[str, list[Any]] = {}
    for name, (mark, _) in found.items():
        bound = getattr(cls, name)
        if mark == "validator":
            validators.append(getattr(cls, name))
        elif mark == "upgrade":
            if not isinstance(_vars_lookup(cls, name), classmethod):
                raise TypeError(f"{cls.__name__}.{name}: @bsonic.upgrade marks a classmethod")
            upgrades.append(bound)
        else:
            hooks.setdefault(mark, []).append(getattr(cls, name))
    return validators, upgrades, hooks


def _vars_lookup(cls: type, name: str) -> Any:
    """The attribute ``name`` as a class of ``cls``'s MRO defines it (not bound)."""
    for klass in cls.__mro__:
        if name in vars(klass):
            return vars(klass)[name]
    return None


# ---- the metaclass ---------------------------------------------------------------------------

_ATTR_TEXT: Final = re.compile(r"\s*(?:[\w.]+\.)?Attr\[")
_CLASS_VAR_TEXT: Final = re.compile(r"\s*(?:[\w.]+\.)?ClassVar\b")

#: Names that fields cannot take: the model API's, and the metaclass's (`mro`).
_DOCUMENT_API: Final = frozenset({"to_document", "from_document", "copy", "validate", "to_dict", "mro"})
_MODEL_API: Final = _DOCUMENT_API | frozenset(
    {
        "create",
        "get",
        "find",
        "save",
        "delete",
        "update",
        "add",
        "increment",
        "decrement",
        "refresh",
        "is_loaded",
    }
)


def _is_attr(annotation: object) -> bool:
    if isinstance(annotation, str):  # from __future__ import annotations
        return _ATTR_TEXT.match(annotation) is not None
    forward = getattr(annotation, "__forward_arg__", None)  # a name defined later, on 3.14+
    if isinstance(forward, str):
        return _ATTR_TEXT.match(forward) is not None
    return typing.get_origin(annotation) is Attr


def _is_class_var(annotation: object) -> bool:
    if isinstance(annotation, str):
        return _CLASS_VAR_TEXT.match(annotation) is not None
    forward = getattr(annotation, "__forward_arg__", None)
    if isinstance(forward, str):
        return _CLASS_VAR_TEXT.match(forward) is not None
    return annotation is ClassVar or typing.get_origin(annotation) is ClassVar


def _own_annotations(namespace: dict[str, Any]) -> dict[str, object]:
    """The class body's annotations, before the class exists (its slots are declared first)."""
    if "__annotations__" in namespace:  # Python 3.12 and 3.13, or `from __future__ import annotations`
        return dict(namespace["__annotations__"])
    annotate = namespace.get("__annotate_func__") or namespace.get("__annotate__")
    if annotate is None or sys.version_info < (3, 14):
        return {}
    import annotationlib

    return dict(annotationlib.call_annotate_function(annotate, annotationlib.Format.FORWARDREF))


def _path_property(table: dict[type, Attr[Any]], name: str) -> property:
    # `table.get` is the getter: one lookup in C, rather than a Python function call. The table
    # maps the class (the only one this metaclass is the metaclass of) to its path.
    return property(table.get, doc=f"The path of the field {name}.")


def _defining_namespaces() -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The global and local names where the class statement runs, for its annotations' names.

    The globals are the module's (or those ``exec()`` got); the locals, a function's (a snapshot),
    or ``None`` at module level.
    """
    frame = sys._getframe(2)
    if frame.f_locals is frame.f_globals:
        return frame.f_globals, None
    return frame.f_globals, dict(frame.f_locals)


def _check_name(value: object, what: str, where: str) -> str:
    if not isinstance(value, str) or not value or "$" in value or "\0" in value:
        raise TypeError(f"{where}: {what} must be a non-empty str without '$' and NUL, got {value!r}")
    return value


class ModelMeta(type):
    """The metaclass of models and embedded documents.

    It turns the fields that a class body annotates ``Attr[...]`` into slots, gives each concrete
    class a metaclass of its own whose properties return the fields' paths, and checks the class
    keywords.
    """

    def __new__(  # noqa: D102 - the class's documentation covers it
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        *,
        abstract: bool = False,
        collection: str | None = None,
        database: str | None = None,
        entity: str | None = None,
        type_attribute: str | None = None,
        undeclared: Literal["keep", "forbid"] | None = None,
        **kwargs: Any,
    ) -> ModelMeta:
        library = bool(namespace.pop("__bsonic_library__", False))
        model_bases = [base for base in bases if isinstance(base, ModelMeta)]
        inherited = [type.__getattribute__(base, "__bsonic_options__") for base in model_bases]
        is_model = bool(namespace.pop("__bsonic_model__", False)) or any(options.is_model for options in inherited)
        where = name
        # Class keywords, with what the bases declare.
        base_collection = next((options.collection for options in inherited if options.collection), None)
        base_database = next((options.database for options in inherited if options.database), None)
        base_type_attribute = next((options.type_attribute for options in inherited if options.type_attribute), None)
        if not is_model and (collection or database or entity or type_attribute):
            raise TypeError(f"{where}: collection=, database=, entity= and type_attribute= are for models")
        if collection is not None:
            _check_name(collection, "collection", where)
            if base_collection is not None:
                raise TypeError(f"{where}: a subclass keeps its base's collection ({base_collection!r})")
        if database is not None:
            _check_name(database, "database", where)
            if base_database is not None:
                raise TypeError(f"{where}: a subclass keeps its base's database ({base_database!r})")
        if type_attribute is not None:
            problem = check_key(type_attribute)
            if problem is not None:
                raise TypeError(f"{where}: type_attribute {type_attribute!r} is refused: {problem}")
            if base_collection is not None or base_type_attribute is not None:
                raise TypeError(f"{where}: type_attribute= is declared where the collection is")
        if entity is not None and (not isinstance(entity, str) or not entity):
            raise TypeError(f"{where}: entity must be a non-empty str, got {entity!r}")
        if undeclared is not None and undeclared not in ("keep", "forbid"):
            raise TypeError(f'{where}: undeclared must be "keep" or "forbid", got {undeclared!r}')
        options = ModelOptions(
            is_model=is_model,
            abstract=abstract,
            collection=collection or base_collection,
            database=database or base_database,
            entity=entity,
            type_attribute=type_attribute or base_type_attribute,
            undeclared=undeclared or next((options.undeclared for options in inherited), "keep"),
        )
        if is_model and not abstract and not library and options.collection is None:
            raise TypeError(f'{where}: a model needs a collection (class {name}(bsonic.Model, collection="..."))')
        concrete_bases = [
            base
            for base in model_bases
            if not type.__getattribute__(base, "__bsonic_options__").abstract
            and not any(other is not base and issubclass(other, base) for other in model_bases)
        ]
        if len(concrete_bases) > 1:
            raise TypeError(
                f"{where}: a model can derive from one concrete model; declare the others abstract=True "
                f"({', '.join(base.__name__ for base in concrete_bases)})"
            )
        # The fields: the bases', then the class body's.
        infos: dict[str, Declared] = {}
        for base in reversed(model_bases):
            infos.update(type.__getattribute__(base, "__bsonic_infos__"))
        reserved = _MODEL_API if is_model else _DOCUMENT_API
        own: list[Declared] = []
        for attr, annotation in _own_annotations(namespace).items():
            if _is_class_var(annotation):
                continue
            if not _is_attr(annotation):
                # Type checkers take every other annotation for a constructor argument, too.
                raise TypeError(
                    f"{where}.{attr}: annotate fields as Attr[...] ({attr}: Attr[{_text(annotation)}]), and class "
                    "attributes as ClassVar[...]; other instance attributes need a slot (__slots__ = (...))"
                )
            if attr.startswith("_"):
                raise TypeError(f"{where}.{attr}: field names cannot start with '_'; use stored_name={attr!r}")
            if attr in reserved:
                raise TypeError(
                    f"{where}.{attr}: {attr} is a name of the model API; name the field differently and keep the "
                    f"stored name with field(stored_name={attr!r})"
                )
            value = namespace.pop(attr, MISSING)
            info = value if isinstance(value, FieldInfo) else FieldInfo(default=value)
            declared = Declared(info, None)
            infos[attr] = declared
            own.append(declared)
        for attr, value in namespace.items():
            if isinstance(value, FieldInfo):
                raise TypeError(f"{where}.{attr}: a field needs an annotation ({attr}: Attr[...] = field(...))")
            if attr in infos and not any(declared is infos[attr] for declared in own):
                raise TypeError(
                    f"{where}.{attr}: {attr} is a field of a base; redeclare it with an annotation "
                    f"({attr}: Attr[...] = field(default=...)) to change its default"
                )
        # Slots: the fields that no base keeps in a slot, and bsonic's own, in the first
        # concrete class (abstract classes have none, so that several can be combined).
        slotted: set[str] = set()
        for base in bases:
            for klass in base.__mro__:
                slotted.update(vars(klass).get("__slots__", ()))
        user_slots = namespace.get("__slots__", ())
        if isinstance(user_slots, str):
            user_slots = (user_slots,)
        if abstract:
            namespace["__slots__"] = tuple(user_slots)
        else:
            internal = _MODEL_SLOTS if is_model else _DOCUMENT_SLOTS
            namespace["__slots__"] = (
                tuple(attr for attr in infos if attr not in slotted)
                + tuple(slot for slot in internal if slot not in slotted)
                + tuple(user_slots)
            )
        meta: type = mcs
        tables: dict[str, dict[type, Attr[Any]]] = {}
        if not abstract:
            # A metaclass of the class's own: its properties answer `Model.field` with the path
            # (a metaclass's data descriptors come first in class attribute lookups, and never
            # in instance ones). A subclass's metaclass derives from its base's: only new fields
            # need a property.
            # Every field gets a property of this metaclass, which the subclasses' metaclasses
            # override with their own.
            tables = {attr: {} for attr in infos}  # filled once the class exists
            properties = {attr: _path_property(tables[attr], attr) for attr in infos}
            meta = type(
                f"{name}Meta", (mcs,), {"__module__": namespace.get("__module__", mcs.__module__), **properties}
            )
        globalns, localns = (None, None) if library else _defining_namespaces()
        cls = super().__new__(meta, name, bases, namespace, **kwargs)  # pyrefly: ignore[bad-argument-type]
        for declared in own:
            declared.owner = cls
        paths_of_class = {
            attr: Attr(
                cls,
                attr,
                "_id" if is_model and attr == "id" else (declared.info.stored_name or attr),
                relative=not is_model,
            )
            for attr, declared in infos.items()
        }
        for attr, table in tables.items():
            table[cls] = paths_of_class[attr]
        type.__setattr__(cls, "__bsonic_infos__", infos)
        type.__setattr__(cls, "__bsonic_options__", options)
        type.__setattr__(cls, "__bsonic_paths__", paths_of_class)
        type.__setattr__(cls, "__bsonic_schema__", None)
        type.__setattr__(cls, "__bsonic_globalns__", globalns)
        type.__setattr__(cls, "__bsonic_localns__", localns)
        type.__setattr__(cls, "__bsonic_plan__", _core.DocumentPlan(cls, name))
        if abstract:
            # No slots to shadow: the paths are class attributes.
            for attr, path in paths_of_class.items():
                if attr not in slotted:
                    type.__setattr__(cls, attr, path)
        if not library:
            # An annotation that names a class defined later: the schema is built on first use.
            with contextlib.suppress(NameError):
                schema_of(cls)
        return cls  # pyrefly: ignore[bad-return]


def _text(annotation: object) -> str:
    if isinstance(annotation, str):
        return annotation
    return getattr(annotation, "__name__", None) or repr(annotation)


# ---- instances -------------------------------------------------------------------------------


def _schema(instance: object) -> Schema:
    cls = type(instance)
    # Every class sets its own `__bsonic_schema__` (None until built), so this never finds a base's.
    return cls.__bsonic_schema__ or schema_of(cls)  # pyrefly: ignore[missing-attribute]


def _get(instance: object, name: str) -> Any:
    """A slot's value, or ``MISSING`` when it is empty."""
    try:
        return object.__getattribute__(instance, name)
    except AttributeError:
        return MISSING


def _plain(value: Any) -> Any:
    if isinstance(value, Document):
        return value.to_dict()
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _run_validators(instance: Any, schema: Schema) -> None:
    for check in schema.validators:
        try:
            check(instance)
        except ValueError as error:
            raise_invalid(type(instance), [FieldError("__model__", str(error))])


# Type checkers recognize `dataclass_transform` only when it decorates the class itself.
@dataclass_transform(
    kw_only_default=True, field_specifiers=(field, id_field, created_at, updated_at, version, ttl, FieldInfo)
)
class Document(metaclass=ModelMeta, abstract=True):
    """An embedded document: fields like a model's, stored inside another document.

    It has no collection, no id and no persistence methods. Documents nest to any depth, in lists
    and in dicts. A document read from a stored document keeps the keys its class does not
    declare and writes them back; one that the application builds writes only its fields.

    Example::

        class Address(bsonic.Document):
            street: Attr[str]
            city: Attr[str]


        class User(bsonic.Model, collection="users"):
            name: Attr[str]
            address: Attr[Address | None] = field(default=None)
    """

    __slots__ = ()
    __bsonic_library__ = True

    __bsonic_plan__: ClassVar[DocumentPlan]
    __bsonic_options__: ClassVar[ModelOptions]
    __bsonic_schema__: ClassVar[Schema | None]

    if TYPE_CHECKING:

        def __init_subclass__(cls, *, abstract: bool = False, undeclared: Literal["keep", "forbid"] = ...) -> None:
            """The class keywords (see :class:`Model`)."""

    else:

        def __init__(self, /, **values: Any) -> None:
            cls = type(self)
            schema = _schema(self)
            if schema.abstract:
                raise TypeError(f"{cls.__name__} is abstract: create instances of its subclasses")
            errors: list[FieldError] | None = None
            set_slot = object.__setattr__
            set_slot(self, "_bsonic_extra", None)
            for name, check, how, payload in schema.init_steps:
                value = values.pop(name, MISSING)
                if value is MISSING:
                    if how == DEFAULT:  # checked when the class was created
                        set_slot(self, name, payload)
                        continue
                    if how == COPY:
                        set_slot(self, name, _copy.deepcopy(payload))
                        continue
                    if how == REQUIRED:
                        if errors is None:
                            errors = []
                        errors.append(FieldError(name, "is required"))
                        continue
                    value = payload()
                try:
                    value = check(value)
                except (ValueError, Invalid) as error:
                    if errors is None:
                        errors = []
                    errors.extend(field_errors(name, error, value))
                    continue
                set_slot(self, name, value)
            if values:
                unknown = next(iter(values))
                if unknown in schema.fields:
                    raise TypeError(f"{cls.__name__}.{unknown} is set when the document is written; do not pass it")
                raise TypeError(f"{cls.__name__}() got an unexpected keyword argument {unknown!r}")
            if errors:
                raise_invalid(cls, errors)
            if schema.validators:
                _run_validators(self, schema)

        def __setattr__(self, name: str, value: Any) -> None:
            spec = _schema(self).fields.get(name)
            if spec is None:
                if name.startswith("_bsonic_"):
                    raise AttributeError(f"{name} is bsonic's")
                object.__setattr__(self, name, value)
                return
            try:
                value = spec.check(value)
            except (ValueError, Invalid) as error:
                raise_invalid(type(self), field_errors(name, error, value))
            object.__setattr__(self, name, value)

        def __delattr__(self, name: str) -> None:
            if name in _schema(self).fields:
                raise AttributeError(
                    f"{type(self).__name__}.{name}: fields cannot be deleted; assign None (an optional field) "
                    "or remove the stored key with an update"
                )
            object.__delattr__(self, name)

        def __getattr__(self, name: str) -> Any:
            # Called only when a slot is empty, or for a name that is no attribute: reads of
            # values never get here.
            cls = type(self)
            schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
            spec = schema.fields.get(name) if schema is not None else None
            if spec is None:
                raise AttributeError(f"{cls.__name__!r} object has no attribute {name!r}")
            if spec.role in _AUTOMATIC:
                raise FieldNotLoadedError(
                    f"{cls.__name__}.{name} is set when the document is written; this instance was not written yet"
                )
            raise FieldNotLoadedError(
                f"{cls.__name__}.{name} was not read: a projection left it out (read the document with the field, "
                "or refresh() the instance)"
            )

    @override
    def __repr__(self) -> str:
        parts = []
        for spec in _schema(self).fields.values():
            if not spec.info.repr or spec.info.secret:
                continue
            value = _get(self, spec.name)
            if value is not MISSING:
                parts.append(f"{spec.name}={value!r}")
        return f"{type(self).__name__}({', '.join(parts)})"

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return all(_get(self, name) == _get(other, name) for name in _schema(self).fields)

    __hash__: ClassVar[None] = None  # type: ignore[assignment]  # pyrefly: ignore[bad-override] - mutable

    def to_dict(self) -> dict[str, Any]:
        """The field values by Python name; embedded documents become dicts, sets lists.

        Fields that a partial read left out, and automatic fields not written yet, are left out.
        """
        result: dict[str, Any] = {}
        for name in _schema(self).fields:
            value = _get(self, name)
            if value is not MISSING:
                result[name] = _plain(value)
        return result

    def to_document(self) -> dict[str, Any]:
        """The document as bsonic stores it: stored names, and values as stored (enums as their values).

        Raises:
            InvalidDocumentError: A value is not of its field's type (a list appended to after
                validation, say).
        """
        return _core.encode_model(type(self).__bsonic_plan__, self).decode()

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Self:
        """An instance of a stored document (the inverse of :meth:`to_document`), unbound.

        Polymorphic models return an instance of the class the document's entity names.

        Raises:
            DocumentDecodeError: The document does not fit the model (``@bsonic.upgrade``
                methods get a chance to upgrade it first).
        """
        schema = schema_of(cls)
        data = _core.encode(document)
        return _decode(cls, schema, data)

    def validate(self) -> None:
        """Validates every field (types, constraints, validators) and the model validators.

        Raises:
            ValidationError: With ``.errors`` listing every problem.
        """
        schema = _schema(self)
        errors: list[FieldError] = []
        for spec in schema.fields.values():
            value = _get(self, spec.name)
            if value is MISSING:
                continue
            try:
                checked = spec.check(value)
            except (ValueError, Invalid) as error:
                errors.extend(field_errors(spec.name, error, value))
                continue
            if checked is not value:
                object.__setattr__(self, spec.name, checked)
        if errors:
            raise_invalid(type(self), errors)
        _run_validators(self, schema)

    def copy(self, **changes: Any) -> Self:
        """A new, unsaved instance with the same values, some of them changed (validated).

        Automatic fields (``created_at``, ``updated_at``, ``version``) start empty, as in a new
        instance, and undeclared keys are left behind. The id is kept: pass ``id=`` for a new
        document (``user.copy(id=bsonic.ObjectId())``). ``copy.copy()`` and ``copy.deepcopy()``
        make exact duplicates instead.

        Raises:
            TypeError: ``changes`` names something that is not a field.
            ValueError: The instance holds only the fields a projection read.
            ValidationError: A changed value is invalid.
        """
        schema = _schema(self)
        unknown = [name for name in changes if name not in schema.fields]
        if unknown:
            raise TypeError(f"{type(self).__name__}.copy() got unexpected field(s) {', '.join(map(repr, unknown))}")
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_bsonic_extra", None)
        memo: dict[int, Any] = {id(self): clone}
        for spec in schema.fields.values():
            value = _get(self, spec.name)
            if spec.role in _AUTOMATIC:
                continue
            if value is MISSING:
                raise ValueError(
                    f"{type(self).__name__}.copy(): this instance holds only the fields a projection read, so a copy "
                    "would hold made-up values of the others: refresh() it first"
                )
            object.__setattr__(clone, spec.name, _copy.deepcopy(value, memo))
        for name, value in changes.items():
            setattr(clone, name, value)
        return clone

    def __copy__(self) -> Self:
        clone = object.__new__(type(self))
        for name, value in _slots(self):
            object.__setattr__(clone, name, value)
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        clone = object.__new__(type(self))
        memo[id(self)] = clone
        for name, value in _slots(self):
            object.__setattr__(clone, name, value if name == "_bsonic_repo" else _copy.deepcopy(value, memo))
        return clone

    def __replace__(self, **changes: Any) -> Self:
        """``copy.replace(instance, **changes)``: a duplicate with some fields changed, validated.

        Like ``copy.copy()``, the duplicate is shallow and keeps what the instance knows about its
        stored document, so saving it writes the changes to that document.

        Raises:
            TypeError: ``changes`` names something that is not a field.
            ValidationError: A changed value is invalid, or a model validator refuses the result.
        """
        schema = _schema(self)
        unknown = [name for name in changes if name not in schema.fields]
        if unknown:
            raise TypeError(f"copy.replace() of a {type(self).__name__} got unexpected field(s) {', '.join(unknown)}")
        clone = _copy.copy(self)
        errors: list[FieldError] = []
        for name, value in changes.items():
            try:
                object.__setattr__(clone, name, schema.fields[name].check(value))
            except (ValueError, Invalid) as error:
                errors.extend(field_errors(name, error, value))
        if errors:
            raise_invalid(type(self), errors)
        _run_validators(clone, schema)
        return clone

    def __getstate__(self) -> dict[str, Any]:
        # The repository (a client) stays behind: an unpickled instance is unbound.
        return {name: value for name, value in _slots(self) if name != "_bsonic_repo"}

    def __setstate__(self, state: Mapping[str, Any]) -> None:
        fields = _schema(self).fields
        for name, value in state.items():
            if name in fields or name.startswith("_bsonic_"):
                object.__setattr__(self, name, value)


def _slots(instance: object) -> list[tuple[str, Any]]:
    """The slots of an instance that hold a value: fields and bsonic's own."""
    found = []
    for klass in type(instance).__mro__:
        for name in vars(klass).get("__slots__", ()):
            value = _get(instance, name)
            if value is not MISSING:
                found.append((name, value))
    return found


def _decode(cls: type, schema: Schema, data: bytes) -> Any:
    """Decodes a document as an instance of ``cls`` (the upgrades get a chance after a failure)."""
    plan = schema.plan
    keep_raw = type.__getattribute__(cls, "__bsonic_options__").is_model
    try:
        return _core.decode_model(plan, data, keep_raw=keep_raw)
    except DocumentDecodeError as error:
        if not schema.upgrades:
            raise
        failure = error
    document = _core.decode(data)
    try:
        for step in schema.upgrades:
            document = step(document)
        upgraded = _core.encode(document)
    except (ValueError, TypeError, KeyError) as error:  # the upgrade cannot read the document either
        raise failure from error
    try:
        return _core.decode_model(plan, upgraded, keep_raw=keep_raw)
    except DocumentDecodeError:
        raise failure from None


def undeclared(instance: Document) -> dict[str, Any]:
    """The keys of the stored document that the instance's class does not declare, with their values.

    They are decoded as bsonic decodes documents without a model. ``put()`` writes them back, and
    ``save()`` leaves them alone. The dict is a copy.
    """
    if not isinstance(instance, Document):
        raise TypeError(f"undeclared() takes a model or document instance, got {type(instance).__name__}")
    extra = _get(instance, "_bsonic_extra")
    return {} if extra is MISSING or extra is None else dict(extra)


class Model(Document, abstract=True):
    """A model: documents of one collection, typed.

    Declare the collection with class keywords, and the fields with ``Attr[T]`` annotations. Every
    model has the field ``id``, stored as ``_id``: a new :class:`bsonic.ObjectId` for each new
    instance, unless the model redeclares it (``id: Attr[str] = bsonic.id_field()``).

    Class keywords:
        collection: The logical collection name (the client maps it to a physical one).
        database: A logical database name, when not the client's default.
        abstract: A base class with shared fields and no collection of its own.
        entity: The entity name of a polymorphic model's subclass, stored in ``type_attribute``.
        type_attribute: The stored name of the entity (``"_type"`` by default), declared where the
            collection is.
        undeclared: ``"keep"`` (the default) keeps the keys that no field declares and writes them
            back; ``"forbid"`` makes reading a document with one raise ``DocumentDecodeError``.

    Example::

        class User(bsonic.Model, collection="users"):
            email: Attr[str] = field(unique=True, validators=(str.lower,))
            name: Attr[str] = field(min_length=1)
            age: Attr[int | None] = field(default=None, ge=0)
            created_at: Attr[datetime] = bsonic.created_at()
            version: Attr[str] = bsonic.version()
    """

    __slots__ = ()
    __bsonic_library__ = True
    __bsonic_model__ = True

    if TYPE_CHECKING:
        # Type checkers see `Any`, so that a model can redeclare the id with a type of its own
        # (`id: Attr[str] = bsonic.id_field()`): pyright, mypy and pyrefly all accept that
        # override of no other declaration. A model that wants its ObjectId typed redeclares it
        # as `id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`.
        id: Attr[Any] = id_field(default_factory=ObjectId)
    else:
        id: Attr[ObjectId] = id_field(default_factory=ObjectId)

    if TYPE_CHECKING:

        def __init_subclass__(
            cls,
            *,
            collection: str | None = None,
            database: str | None = None,
            abstract: bool = False,
            entity: str | None = None,
            type_attribute: str | None = None,
            undeclared: Literal["keep", "forbid"] = ...,
        ) -> None:
            """The class keywords (see the class's documentation)."""
