"""Pydantic models as bsonic models (``uv add 'bsonic[pydantic]'``).

::

    from datetime import datetime
    from typing import Annotated, ClassVar

    from pydantic import BaseModel, Field, HttpUrl

    import bsonic


    class Address(BaseModel):  # plain pydantic models nest as embedded documents
        street: str
        city: str


    class Customer(bsonic.PydanticModel, collection="customers"):
        email: Annotated[str, bsonic.Unique()]
        name: str = Field(min_length=1)
        website: HttpUrl | None = None  # stored as pydantic dumps it to JSON
        address: Address | None = None
        created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None

        by_city: ClassVar[bsonic.Index] = bsonic.Index("address.city")  # pydantic's mypy plugin needs ClassVar

A :class:`PydanticModel` is a pydantic model and a bsonic model: pydantic validates its values,
and bsonic stores them with the Rust plans of native models. Reads build the instances of *exact*
models in Rust, as ``model_construct()`` builds them, and have pydantic validate the others
(docs/adr/0020-pydantic-models.md). Field options are ``Annotated`` markers
(:class:`bsonic.Unique`, :class:`bsonic.StoredName`, ...); class attributes are paths at runtime
(``Customer.name == "Ada"``), and :func:`bsonic.attr` types them for type checkers.
"""

from __future__ import annotations

import collections.abc
import contextlib
import contextvars
import copy as _copy
import datetime as _dt
import enum
import functools
import operator
import sys
import types
import typing
import warnings
from contextvars import ContextVar
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self, cast, override

import annotated_types
from pydantic import (
    AliasChoices,
    AliasPath,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    FutureDate,
    FutureDatetime,
    GetCoreSchemaHandler,
    NaiveDatetime,
    PastDate,
    PastDatetime,
    PlainValidator,
    PydanticSchemaGenerationError,
    PydanticUndefinedAnnotation,
    SecretBytes,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    WrapValidator,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError
from pydantic._internal._config import ConfigWrapper
from pydantic._internal._model_construction import ModelMetaclass, build_lenient_weakvaluedict
from pydantic._internal._typing_extra import parent_frame_namespace
from pydantic.fields import FieldInfo as PydanticFieldInfo
from pydantic.functional_serializers import PlainSerializer, WrapSerializer
from pydantic.json_schema import Examples, SkipJsonSchema, WithJsonSchema
from pydantic.types import AllowInfNan, Discriminator, FailFast, Strict, Tag
from pydantic_core import CoreSchema, PydanticCustomError, PydanticUndefined, SchemaValidator

from bsonic import _core
from bsonic._delete_rules import check_fields, check_files, model_created
from bsonic._schema import (
    _ALL_BSON,
    _BUILD_LOCK,
    _TAG_TYPES,
    NONE_REFUSED,
    Chosen,
    Declared,
    FieldSpec,
    Invalid,
    Key,
    Schema,
    Segment,
    TypeSpec,
    _check_datetime,
    _check_timedelta,
    _chosen_by_in,
    _IndistinguishableError,
    _is_immutable,
    check_key,
    check_same_id,
    check_time_codec,
    choose,
    chosen_union,
    epoch_millis,
    finish,
    omits_none,
    raise_invalid,
    refuse_none_default,
    render,
    resolve_id,
    resolve_type,
    schema_of,
    stored_hint,
    stored_values,
    takes_none,
    with_chosen_by,
)
from bsonic.attributes import (
    MISSING,
    TTL,
    BinaryOptions,
    ChosenBy,
    CreatedAt,
    FieldInfo,
    Id,
    Indexed,
    OnDelete,
    OwnsFiles,
    Role,
    Stored,
    StoredName,
    StoreNone,
    Unique,
    UpdatedAt,
    UseCodec,
    Version,
    _refuse_wrapped_stored,
)
from bsonic.codecs import EpochMillisCodec
from bsonic.collection import Index
from bsonic.errors import FieldError
from bsonic.expressions import Attr
from bsonic.indexes import ShardKey, check_declarations, model_indexes, shard_key_of
from bsonic.models import (
    _MODEL_SLOTS,
    _STORED_CONTEXT,
    ModelOptions,
    _decode,
    _get,
    _NoField,
    _Persistence,
    check_concrete_bases,
    check_repository_model,
    collect_methods,
    hides_id,
    refuse_ref_id,
    resolve_options,
)
from bsonic.refs import RefUnion, ref_union
from bsonic.types import ObjectId

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from pydantic import ValidationInfo
    from pydantic._internal._namespace_utils import MappingNamespace

    from bsonic._core import DocumentPlan
    from bsonic.aggregation import Aggregation
    from bsonic.expressions import RawPipeline
    from bsonic.indexes import TimeSeries
    from bsonic.query import DecodeErrorPolicy
    from bsonic.repository import Repository

__all__ = ["PydanticModel", "build_schema", "discriminator_of", "prepare"]

#: bsonic's markers. Pydantic keeps them in a field's metadata and ignores them.
_MARKERS: Final = (Id, Unique, Indexed, StoredName, CreatedAt, UpdatedAt, Version, TTL, UseCodec)
_ROLES: Final[dict[type, Role]] = {
    Id: "id",
    CreatedAt: "created_at",
    UpdatedAt: "updated_at",
    Version: "version",
    TTL: "ttl",
}
#: Metadata that only serializes or describes values (or makes validation strict, which decoding
#: is): validating values with it gives what constructing an instance of them does.
_INERT: Final = (
    Strict,
    AllowInfNan,
    FailFast,
    PlainSerializer,
    WrapSerializer,
    WithJsonSchema,
    cast("type", SkipJsonSchema),  # a class at runtime, an alias to type checkers
    Examples,
    Discriminator,
    Tag,
)
#: The options of ``StringConstraints`` that change values (its others are checks).
_TRANSFORMS: Final = ("strip_whitespace", "to_lower", "to_upper")
#: Configuration that changes values as pydantic validates them.
_CONFIG_TRANSFORMS: Final = (
    "str_strip_whitespace",
    "str_to_lower",
    "str_to_upper",
    "use_enum_values",
    "validate_default",
)
#: Kinds whose values a write normalizes: BSON keeps milliseconds of dates and durations in UTC.
_TIME_KINDS: Final = frozenset({"datetime", "timedelta", "any"})


# ---- class creation ------------------------------------------------------------------------------

#: Whether pydantic is building a ``PydanticModel`` class in this context (see ``_ModelMetaclass``).
_BUILDING: ContextVar[bool] = ContextVar("bsonic_pydantic_building", default=False)
#: The classes that ``PydanticModel.model_rebuild()`` builds in this context: their schemas may name
#: them again (``parent: Ref[Node] | None``), which must not rebuild them once more.
_REBUILDING: ContextVar[frozenset[type]] = ContextVar("bsonic_pydantic_rebuilding", default=frozenset())


# Type checkers never see this metaclass: `PydanticModel` names pydantic's for them (`_Metaclass`).
class _ModelMetaclass(ModelMetaclass):
    """Pydantic's metaclass, with the field paths of base classes hidden while it builds a class.

    Pydantic reads ``getattr(cls, name)`` for every field while it collects the fields of a new
    class, inherited ones included, and takes what it finds for the field's default (and warns
    that a redeclared field "shadows an attribute in parent"). The class attributes of fields are
    bsonic's paths, so a subclass of a ``PydanticModel`` would get its base's paths as defaults.
    While a class is built, paths answer class access with ``AttributeError``, as the deleted
    class attributes of a plain pydantic model do, so pydantic copies the fields of the base.
    """

    def __new__(mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, **kwargs: Any) -> type:
        config = namespace.get("model_config")
        if isinstance(config, dict) and "ignored_types" in config:
            # A class's ignored_types replaces its base's: the index declarations stay ignored.
            namespace["model_config"] = {**config, "ignored_types": (*config["ignored_types"], Index, ShardKey)}
        if kwargs.get("__pydantic_reset_parent_namespace__", True):
            # Pydantic resolves the names of annotations in the namespace of the frame that calls
            # its metaclass, which is this one: hand it the class statement's.
            namespace["__pydantic_parent_namespace__"] = build_lenient_weakvaluedict(parent_frame_namespace())
            kwargs["__pydantic_reset_parent_namespace__"] = False
        if any(isinstance(base, _ModelMetaclass) for base in bases):
            # Before pydantic warns that the field shadows a method.
            _refuse_api_names(name, _annotated_names(namespace))
        token = _BUILDING.set(True)
        try:
            return super().__new__(mcs, name, bases, namespace, **kwargs)
        finally:
            _BUILDING.reset(token)

    def __getattr__(cls, name: str) -> Any:
        # Called only for names the class does not have: `Model.id` of a model whose id has
        # another name says which.
        if name == "id":
            _hidden_id(cls)
        return super().__getattr__(name)  # pyrefly: ignore[missing-attribute]


def _where(handler: Any) -> str:
    """The field whose type pydantic is building a schema of (``Order.lines``), as far as it says.

    ``handler.field_name`` is pydantic's; the model it belongs to is read from pydantic's schema
    generation, which keeps it in a private stack: left out where a pydantic release has none.
    """
    field_name = getattr(handler, "field_name", None)
    stack = getattr(getattr(handler, "_generate_schema", None), "model_type_stack", None)
    owner = stack.get() if stack is not None and callable(getattr(stack, "get", None)) else None
    if not isinstance(field_name, str):
        return ""
    return f"{owner.__name__}.{field_name}: " if isinstance(owner, type) else f"{field_name}: "


class _NativeTypeError(TypeError):
    """A native document or ``Attr[...]`` in a pydantic schema: refused, with what to write instead."""


def native_schema(source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
    """Pydantic's schema of a native document class (``bsonic.Document.__get_pydantic_core_schema__``).

    Pydantic validates no native document: a model with ``arbitrary_types_allowed=True`` holds
    instances as they are (an ``isinstance`` check), as pydantic would without this method, and
    any other is refused with what to write instead of pydantic's advice to allow arbitrary types.

    Raises:
        TypeError: The pydantic model does not allow arbitrary types.
    """
    try:
        return handler(source)
    except PydanticSchemaGenerationError:
        pass
    name = source.__name__
    where = _where(handler)
    if getattr(source, "__bsonic_options__", None) is not None and source.__bsonic_options__.is_model:
        raise _NativeTypeError(
            f"{where}{name} is a native bsonic.Model, which a pydantic model cannot hold: refer to it with "
            f"bsonic.Ref[{name}], embed a pydantic model of its fields (class {name}Data(pydantic.BaseModel)), or "
            "declare the model that holds it a native bsonic.Model with Attr[...] fields throughout"
        ) from None
    plain = ""
    with contextlib.suppress(TypeError, NameError):  # a class whose fields cannot be resolved yet
        spec = next(iter(schema_of(source).fields.values()), None)
        plain = f" ({spec.name}: {spec.type.name})" if spec is not None else ""
    raise _NativeTypeError(
        f"{where}{name} is a native bsonic.Document, which a pydantic model cannot hold: embed a pydantic model "
        f"(class {name}(pydantic.BaseModel)) with fields of plain types{plain}, or declare the model that holds "
        "it a native bsonic.Model with Attr[...] fields throughout"
    ) from None


def attr_schema(source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
    """Pydantic's schema of ``Attr[X]`` (``Attr.__get_pydantic_core_schema__``): refused with what to write.

    Raises:
        TypeError: Always: ``Attr[X]`` declares a field of a native model, and a pydantic model's
            field is the type ``X`` alone.
    """
    arguments = typing.get_args(source)
    inner = _type_text(arguments[0]) if arguments else "X"
    field_name = getattr(handler, "field_name", None)
    example = field_name if isinstance(field_name, str) else "name"
    raise _NativeTypeError(
        f"{_where(handler)}{_type_text(source)} declares a field of a native model (bsonic.Model, bsonic.Document); "
        f"a pydantic model's field is the type alone ({example}: {inner}), with Annotated[{inner}, ...] for "
        "constraints and bsonic's markers"
    )


def _type_text(annotation: Any) -> str:
    """An annotation as it is written (``float | None``, ``Attr[int]``)."""
    if isinstance(annotation, type) and not typing.get_args(annotation):
        return annotation.__name__
    return repr(annotation).replace("bsonic.expressions.", "").replace("typing.", "")


def _hidden_id(cls: type) -> None:
    """Raises the ``AttributeError`` that names the id of a model whose id is not ``id``, if it is one."""
    for klass in cls.__mro__:
        found = type.__getattribute__(klass, "__dict__").get("id")
        if found is not None:
            if isinstance(found, _NoField):
                found.__get__(None, cls)
            return


def _annotated_names(namespace: Mapping[str, Any]) -> list[str]:
    """The names that a class statement annotates, before the class exists."""
    annotations = namespace.get("__annotations__")
    if annotations is None and sys.version_info >= (3, 14):
        # Without `from __future__ import annotations`, a function evaluates them.
        annotate = namespace.get("__annotate_func__") or namespace.get("__annotate__")
        if callable(annotate):
            import annotationlib

            annotations = annotationlib.call_annotate_function(annotate, annotationlib.Format.FORWARDREF)
    return list(annotations or ())


def _refuse_api_names(name: str, fields: Iterable[str]) -> None:
    """Refuses fields named as a method of the model API (``save``), which they would hide."""
    taken = sorted(_MODEL_API.intersection(fields))
    if taken:
        field_name = taken[0]
        raise TypeError(
            f"{name}.{field_name}: {field_name} is a name of the model API; name the field differently and keep the "
            f"stored name with Annotated[..., bsonic.StoredName({field_name!r})]"
        )


class _FieldPath(Attr[Any]):
    """The class attribute of a ``PydanticModel`` field: its path (hidden while pydantic builds a class).

    Instances keep their values in ``__dict__``, which comes first for a descriptor without
    ``__set__``: the path answers only class access.
    """

    __slots__ = ()

    def __get__(self, instance: object | None, owner: type | None = None, /) -> Any:
        if instance is None and not _BUILDING.get():
            return self
        raise AttributeError(self._python)


def _resolve_annotations(model: type[BaseModel]) -> None:
    """Resolves annotations that name classes declared after the model (``address: Address | None``).

    Pydantic leaves them unresolved until the model is rebuilt, which it does when the first
    instance is created; bsonic builds the schema earlier (``ensure_indexes()``, a repository).

    Raises:
        NameError: An annotation names a class that does not exist (yet).
    """
    if model.__pydantic_complete__ or model in _REBUILDING.get():
        return  # (a class being rebuilt has its fields resolved: pydantic builds its schema from them)
    try:
        # The namespace the class was declared in, not this function's.
        model.model_rebuild(raise_errors=True, _parent_namespace_depth=0)
    except PydanticUndefinedAnnotation as error:
        raise NameError(
            f"{model.__name__}: an annotation names {error.name!r}, which is not defined where the class is; define "
            f"it before the model is used, or call {model.__name__}.model_rebuild() where it is",
            name=error.name,
        ) from None


def _owner(cls: type, name: str) -> type:
    """The class that declares the field ``name`` of ``cls``, for the indexes it declares.

    That is the most derived class that annotates it, or for a field of a plain pydantic base
    (an existing model that a ``PydanticModel`` subclasses) the first ``PydanticModel`` that has it.
    """
    owner: type | None = None
    for klass in reversed(cls.__mro__):
        if not issubclass(klass, PydanticModel) or name not in klass.__pydantic_fields__:
            continue
        if owner is None or name in _own_annotations(klass):
            owner = klass
    return owner or cls


def _own_annotations(cls: type) -> Mapping[str, Any]:
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
    return type.__getattribute__(cls, "__dict__").get("__annotations__", {})


def _takes_data(field: PydanticFieldInfo) -> bool:
    return bool(field.default_factory_takes_validated_data)  # None without a factory


def _field_info(model: type, name: str, field: PydanticFieldInfo, *, is_model: bool) -> FieldInfo:
    """The bsonic options of a pydantic field: its markers, default, bounds and discriminator.

    Raises:
        TypeError: Markers that contradict each other.
    """
    where = f"{model.__name__}.{name}"
    role: Role | None = None
    options: dict[str, Any] = {}
    for marker in field.metadata:
        if isinstance(marker, Unique):
            options["unique"] = True
        elif isinstance(marker, Indexed):
            options["index"] = True
        elif isinstance(marker, StoredName):
            options["stored_name"] = marker.name
            options["read_names"] = marker.read_names
        elif isinstance(marker, UseCodec):
            options["codec"] = marker.codec
        elif isinstance(marker, OnDelete):
            options["on_delete"] = marker.rule
            options["hooks"] = marker.hooks
        elif isinstance(marker, OwnsFiles):
            options["owns_files"] = marker.bucket
        elif isinstance(marker, StoreNone):
            options["store_none"] = marker.store
        elif isinstance(marker, ChosenBy):
            options["chosen_by"] = (marker.field, marker.members)
        elif isinstance(marker, BinaryOptions):
            options["subtype"] = marker.subtype
        elif isinstance(marker, _MARKERS):
            marked = _ROLES[type(marker)]
            if role is not None and role != marked:
                raise TypeError(f"{where}: a field takes one of bsonic.Id, CreatedAt, UpdatedAt, Version and TTL")
            role = marked
    if "chosen_by" not in options and (aliased := _chosen_by_in(field.annotation)) is not None:
        options["chosen_by"] = (aliased.field, aliased.members)  # in a type alias that the field names
    discriminator: Any = field.discriminator
    if isinstance(discriminator, Discriminator):
        discriminator = discriminator.discriminator
    # A factory that takes the validated data (which a read has not) makes the field required.
    factory = cast("Callable[[], Any] | None", None if _takes_data(field) else field.default_factory)
    return FieldInfo(
        default=MISSING if field.default is PydanticUndefined or factory is not None else field.default,
        default_factory=factory,
        role=role,
        immutable=bool(field.frozen),
        discriminator=discriminator,
        description=field.description,
        repr=field.repr,
        **options,
        **_bounds(field.metadata),
    )


def _bounds(metadata: list[Any]) -> dict[str, Any]:
    """The bounds and lengths of a field's constraints: update actions guard them (``ge=0``)."""
    bounds: dict[str, Any] = {}
    for item in metadata:
        if isinstance(item, StringConstraints):
            items: list[Any] = [annotated_types.MinLen(item.min_length or 0)]
            if item.max_length is not None:
                items.append(annotated_types.MaxLen(item.max_length))
        elif isinstance(item, annotated_types.GroupedMetadata):
            items = list(item)
        elif isinstance(item, BinaryOptions):
            items = [annotated_types.MinLen(item.min_length or 0)]
            if item.max_length is not None:
                items.append(annotated_types.MaxLen(item.max_length))
        else:
            items = [item]
        for constraint in items:
            for key in ("ge", "gt", "le", "lt"):
                if isinstance(constraint, getattr(annotated_types, key.capitalize())):
                    bounds[key] = getattr(constraint, key)
            if isinstance(constraint, annotated_types.MinLen) and constraint.min_length:
                bounds["min_length"] = constraint.min_length
            elif isinstance(constraint, annotated_types.MaxLen):
                bounds["max_length"] = constraint.max_length
    return bounds


def _infos(cls: type, *, is_model: bool) -> dict[str, Declared]:
    """The fields of a pydantic model as bsonic declares them (a model's id first, see ``resolve_id``)."""
    fields = cls.__pydantic_fields__  # pyrefly: ignore[missing-attribute]
    owned = is_model and issubclass(cls, PydanticModel)
    infos = {
        name: Declared(_field_info(cls, name, field, is_model=is_model), _owner(cls, name) if owned else cls)
        for name, field in fields.items()
    }
    if not is_model:
        return infos
    default = infos.get("id") if _default_id(cls) else None
    return resolve_id(cls.__name__, infos, default, unique="bsonic.Unique()", index="bsonic.Indexed()")


def _default_id(cls: type) -> bool:
    """Whether the field ``id`` of a model is ``PydanticModel``'s: no other class of it annotates ``id``."""
    for klass in cls.__mro__:
        if klass is PydanticModel:
            return True
        if "id" in _annotated_names(type.__getattribute__(klass, "__dict__")):
            return False
    return False


def _declares_id(field: PydanticFieldInfo) -> bool:
    """Whether a pydantic field is marked the id: ``bsonic.Id()``, or the stored name ``_id``."""
    return any(
        isinstance(marker, Id) or (isinstance(marker, StoredName) and marker.name == "_id") for marker in field.metadata
    )


def _drop_default_id(cls: type[BaseModel]) -> None:
    """Takes ``PydanticModel``'s field ``id`` out of a model that marks another field the id.

    Pydantic collects the fields of every base, so a subclass has the default ``id`` until it
    is taken out of its fields and the model rebuilt (its validator, serializer, signature and
    JSON schema): then ``id`` is no field of it, as for a ``bsonic.Model``.
    """
    fields = cls.__pydantic_fields__
    if "id" not in fields or not any(_declares_id(field) for name, field in fields.items() if name != "id"):
        return
    if not _default_id(cls):
        return  # a field id of the class's own: resolve_id refuses two ids, or keeps it as a field
    type.__setattr__(cls, "__pydantic_fields__", {name: field for name, field in fields.items() if name != "id"})
    cls.model_rebuild(force=True, raise_errors=False, _parent_namespace_depth=0)


def _refuses_none(cls: type) -> dict[str, str]:
    """The fields of a model that refuse ``None`` (by name: the type shown), once its schema is built.

    A class whose schema is not built yet (an annotation that names a class defined later) refuses
    none: its writes refuse it.
    """
    return type.__getattribute__(cls, "__dict__").get("__bsonic_refuses_none__") or {}


def _none_refused(cls: type, name: str, shown: str) -> PydanticValidationError:
    """The pydantic error of ``None`` in a field whose codec's type does not allow it."""
    return PydanticValidationError.from_exception_data(
        cls.__name__,
        [{"type": PydanticCustomError("none_refused", NONE_REFUSED, {"type": shown}), "loc": (name,), "input": None}],
    )


def _find_none_refused(cls: type, specs: Sequence[FieldSpec], decorators: Any) -> None:
    """Keeps on the class the fields stored by a codec whose type takes no None (its own schema may).

    Construction, validation and assignments refuse ``None`` in them, rather than the write that
    would hand it to ``encode()``: ``__bsonic_refuses_none__`` (by name: the type shown) for
    assignments, ``__bsonic_none_inputs__`` (the input keys, the name where the configuration reads
    only aliases, the name, the type shown) for input, worked out here once. A field with a
    validator of its own that runs before its type's (a ``@field_validator`` of mode before, wrap or
    plain, or such a validator in its ``Annotated`` metadata) may turn ``None`` into a value: its
    input is left to it, and so are its assignments when the model validates them; a ``None`` it
    leaves is refused by the write.
    """
    validated: set[str] = set()
    for decorator in decorators.field_validators.values():
        if decorator.info.mode != "after":
            validated.update(decorator.info.fields)
    fields = cls.__pydantic_fields__  # pyrefly: ignore[missing-attribute]
    config = cls.model_config  # pyrefly: ignore[missing-attribute]
    validates_assignment = bool(config.get("validate_assignment"))
    by_name = bool(config.get("validate_by_name") or config.get("populate_by_name"))
    by_alias = config.get("validate_by_alias", True) is not False
    refused: dict[str, str] = {}
    inputs: list[tuple[tuple[str, ...], tuple[str, ...], str, str]] = []
    for spec in specs:
        kind = spec.type.kind
        if spec.type.form != "codec" or len(kind) <= 5 or kind[5] is None:
            continue
        shown: str = kind[5]
        field = fields[spec.name]
        own = (
            spec.name in validated
            or "*" in validated
            or any(isinstance(item, _VALIDATORS_BEFORE) for item in (*field.metadata, *_alias_metadata(field)))
        )
        if not (own and validates_assignment):
            refused[spec.name] = shown
        if own:
            continue
        alias = field.validation_alias if field.validation_alias is not None else field.alias
        keys: tuple[str, ...] = ()
        if alias is None or by_name:  # (with an alias, pydantic reads the name only when it validates by name)
            keys = (spec.name,)
        if alias is not None and by_alias:
            choices = alias.choices if isinstance(alias, AliasChoices) else (alias,)
            keys = (*keys, *(choice for choice in choices if isinstance(choice, str) and choice not in keys))
        # The name, where the configuration reads only aliases: a call may still validate by name
        # (model_validate(..., by_name=True)), so None under it is refused when no alias is given.
        by_name_keys = () if spec.name in keys else (spec.name,)
        inputs.append((keys, by_name_keys, spec.name, shown))
    type.__setattr__(cls, "__bsonic_refuses_none__", refused)
    type.__setattr__(cls, "__bsonic_none_inputs__", tuple(inputs))


def _install(cls: type[PydanticModel]) -> None:
    """Gives a new ``PydanticModel`` class what bsonic keeps on model classes: its paths, plan and options."""
    name = cls.__name__
    _refuse_api_names(name, cls.__pydantic_fields__)  # the fields of plain pydantic bases too
    options: ModelOptions = type.__getattribute__(cls, "__bsonic_options__")
    infos = _infos(cls, is_model=True)
    for base in cls.__bases__:
        if isinstance(base, _ModelMetaclass) and base is not PydanticModel:
            check_same_id(name, base, infos)
    paths: dict[str, Attr[Any]] = {}
    for field_name, declared in infos.items():
        path = _FieldPath(cls, field_name, declared.info.stored_name or field_name)
        paths[field_name] = path
        type.__setattr__(cls, field_name, path)
    for field_name, declared in _stored_properties(cls).items():
        # The property stays the class attribute: it answers class access with this path.
        infos[field_name] = declared
        paths[field_name] = Attr(cls, field_name, declared.info.stored_name or field_name)
    if "id" not in infos and infos and hides_id(cls):
        type.__setattr__(cls, "id", _NoField(next(iter(infos))))  # its id has another name
    refuse_ref_id(cls, infos)
    type.__setattr__(cls, "__bsonic_infos__", infos)
    type.__setattr__(cls, "__bsonic_paths__", paths)
    type.__setattr__(cls, "__bsonic_schema__", None)
    type.__setattr__(cls, "__bsonic_plan__", _core.DocumentPlan(cls, name))
    namespace = dict(vars(cls))
    bases = [base for base in cls.__mro__[1:] if issubclass(base, PydanticModel)]
    declares = options.collection is not None and not any(
        type.__getattribute__(base, "__bsonic_options__").collection for base in bases
    )
    check_declarations(cls, namespace, is_model=True, declares_collection=declares)
    for value in namespace.values():
        if isinstance(value, ShardKey):
            for key, _ in value.keys:
                top = key.split(".", 1)[0]
                if top not in infos:
                    raise TypeError(f"{name}: the shard key names {key!r}, which is not a field")
    if not cls.__pydantic_complete__:
        # The fields that resolve; the others when pydantic completes the class (`model_rebuild()`).
        _require_aware_datetimes(cls, rebuild=False)
    if cls.__pydantic_complete__:
        # An annotation that names a class defined later: the schema is built on first use.
        with contextlib.suppress(NameError):
            schema_of(cls)
            if not options.abstract:
                model_indexes(cls)  # refuses indexes that MongoDB would, now rather than at ensure_indexes()


def _class_attributes(cls: type) -> list[tuple[str, Any]]:
    """The attributes that the pydantic classes of ``cls``'s MRO define."""
    return [
        (attr, value)
        for klass in cls.__mro__
        if issubclass(klass, BaseModel) and klass is not BaseModel
        for attr, value in type.__getattribute__(klass, "__dict__").items()
    ]


def _stored_properties(cls: type) -> dict[str, Declared]:
    """The stored properties (``bsonic.stored``) of a pydantic model, its bases' too, by name.

    Under ``@computed_field`` or not, the class keeps the property itself.
    """
    found: dict[str, Declared] = {}
    for attr, pydantic_field in cls.__pydantic_fields__.items():  # pyrefly: ignore[missing-attribute]
        if isinstance(pydantic_field.default, Stored):  # a method named as a field, which pydantic took as its default
            raise TypeError(f"{cls.__name__}.{attr}: {attr} is both a field and a stored property")
    for klass in cls.__mro__:
        if klass is PydanticModel or not issubclass(klass, BaseModel):
            continue
        for attr, value in type.__getattribute__(klass, "__dict__").items():
            if attr in found or not isinstance(value, Stored):
                _refuse_wrapped_stored(f"{cls.__name__}.{attr}", value)
                continue
            where = f"{cls.__name__}.{attr}"
            if attr in cls.__pydantic_fields__:  # pyrefly: ignore[missing-attribute]
                raise TypeError(f"{where}: {attr} is both a field and a stored property")
            if attr.startswith("_"):
                raise TypeError(f"{where}: field names cannot start with '_'; use stored_name={attr!r}")
            if attr in _MODEL_API:
                raise TypeError(
                    f"{where}: {attr} is a name of the model API; name the method differently and keep the stored "
                    f"name with bsonic.stored(stored_name={attr!r})"
                )
            value.name = attr
            found[attr] = Declared(value.info, klass)
    return found


def prepare(cls: type) -> DocumentPlan:
    """The plan of a plain pydantic model that a model embeds, made on first use.

    The class gets bsonic's class attributes (its plan, options and schema), as models and
    documents have; its schema is built with the schemas of the models that embed it.
    """
    with _BUILD_LOCK:
        namespace = type.__getattribute__(cls, "__dict__")
        plan = namespace.get("__bsonic_plan__")
        if plan is not None:
            return plan
        type.__setattr__(cls, "__bsonic_options__", ModelOptions(is_model=False))
        type.__setattr__(cls, "__bsonic_infos__", {})
        type.__setattr__(cls, "__bsonic_paths__", {})
        type.__setattr__(cls, "__bsonic_schema__", None)
        plan = _core.DocumentPlan(cls, cls.__name__)
        type.__setattr__(cls, "__bsonic_plan__", plan)
        return plan


# ---- exactness -----------------------------------------------------------------------------------


def _metadata_problem(item: object) -> str | None:
    """Why validating a value with this ``Annotated`` metadata may give other than constructing does.

    ``None`` when it never does: bsonic's markers, what only serializes or describes values,
    and constraints, which are checked when values are set (as native models' are) rather than
    on reads.
    """
    if item is None or isinstance(item, (*_MARKERS, *_INERT, BinaryOptions)):
        return None
    if isinstance(item, StringConstraints):
        changes = [name for name in _TRANSFORMS if getattr(item, name, None)]
        return f"StringConstraints({changes[0]}=True)" if changes else None
    if isinstance(item, (annotated_types.BaseMetadata, annotated_types.GroupedMetadata)):
        return None
    if type(item).__name__ == "_PydanticGeneralMetadata":  # pattern=, max_digits=, union_mode=, ...
        return None
    if isinstance(item, PydanticFieldInfo):  # Annotated[X, Field(...)] inside a field's type
        return next((problem for inner in item.metadata if (problem := _metadata_problem(inner))), None)
    if hasattr(item, "__get_pydantic_core_schema__"):
        return type(item).__name__  # a validator (AfterValidator, ...), or a type of its own
    return None  # pydantic ignores it


def _inner_problems(annotation: Any, where: str) -> list[str]:
    """Why validating values of a field's type may give other than constructing does (its metadata inside).

    Raises:
        TypeError: A bsonic marker inside the type, where it marks nothing.
    """
    problems: list[str] = []
    seen: set[int] = set()
    pending = [annotation]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, typing.TypeAliasType):
            pending.append(current.__value__)
            continue
        origin = typing.get_origin(current)
        if origin is Annotated:
            inner, *metadata = typing.get_args(current)
            for item in metadata:
                if isinstance(item, _MARKERS):
                    marker = type(item).__name__
                    raise TypeError(
                        f"{where}: bsonic.{marker}() marks a field: put it in the Annotated[...] of the field's whole "
                        f"type (Annotated[X | None, bsonic.{marker}(...)])"
                    )
                problem = _metadata_problem(item)
                if problem is not None:
                    problems.append(problem)
            pending.append(inner)
        elif origin is not Literal:
            pending.extend(typing.get_args(current))
    return problems


_INPUT_CHECK: Final = "_refuse_stored_input"
#: Validators in a field's ``Annotated`` metadata that run before its type's, and may take ``None``.
_VALIDATORS_BEFORE: Final = (BeforeValidator, WrapValidator, PlainValidator)
_AUTOMATIC_ROLES: Final = frozenset({"created_at", "updated_at", "version"})


def _alias_metadata(field: Any) -> list[Any]:
    """The ``Annotated`` metadata inside the type aliases of a field's annotation.

    pydantic keeps it out of ``field.metadata`` (``type Due = Annotated[Moment, BeforeValidator(...)]``).
    """
    found: list[Any] = []
    annotation = field.annotation
    seen: set[int] = set()
    while id(annotation) not in seen:
        seen.add(id(annotation))
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is Annotated:
            annotation, *metadata = typing.get_args(annotation)
            found.extend(metadata)
        else:
            break
    return found


def _takes_input_key(model: type[BaseModel], key: str) -> bool:
    """Whether a field of the model is given by the input key ``key`` (as its alias, or its name)."""
    for name, info in model.__pydantic_fields__.items():
        alias = info.validation_alias if info.validation_alias is not None else info.alias
        if name == key or alias == key:
            return True
        if isinstance(alias, AliasChoices) and key in alias.choices:
            return True
    return False


def _own_validators(decorators: Any) -> list[str]:
    """The model validators of an application: those of the class, less bsonic's check of its input keys."""
    return [name for name in decorators.model_validators if name != _INPUT_CHECK]


def _automatic_inputs(cls: type) -> tuple[tuple[str, AliasPath | None, str], ...]:
    """The input keys of the fields bsonic sets (``created_at``, ``updated_at``, ``version``).

    Each is ``(key, path, field name)``: the field's name and its aliases, whichever the model takes,
    none of them is input. An ``AliasPath`` (``path``, shown as ``key``: ``"meta.created"``) reads
    the field from inside the input. Kept on the class (``__bsonic_automatic_inputs__``), found the
    first time it validates input.
    """
    found = type.__getattribute__(cls, "__dict__").get("__bsonic_automatic_inputs__")
    if found is not None:
        return found
    # By key and path: a path shown as "meta.created" never replaces a plain alias "meta.created".
    keys: dict[tuple[str, tuple[str | int, ...] | None], tuple[str, AliasPath | None, str]] = {}
    fields = cls.__pydantic_fields__  # pyrefly: ignore[missing-attribute]
    for name, declared in _infos(cls, is_model=True).items():
        if declared.info.role not in _AUTOMATIC_ROLES:
            continue
        keys[name, None] = (name, None, name)
        field = fields[name]
        alias = field.validation_alias if field.validation_alias is not None else field.alias
        choices = alias.choices if isinstance(alias, AliasChoices) else (alias,)
        for choice in choices:
            if isinstance(choice, str):
                keys[choice, None] = (choice, None, name)
            elif isinstance(choice, AliasPath):
                shown = ".".join(str(part) for part in choice.path)
                keys[shown, tuple(choice.path)] = (shown, choice, name)
    found = tuple(keys.values())
    type.__setattr__(cls, "__bsonic_automatic_inputs__", found)
    return found


def _given(data: Any, key: str, path: AliasPath | None, *, attributes: bool) -> Any:
    """The value of the input ``data`` under ``key`` or ``path`` (``None`` where it has none).

    ``attributes``: ``data`` is an object whose attributes pydantic reads (``from_attributes``), as
    it reads them: attributes, and the items of the mappings and sequences they hold.
    """
    value = data
    for part in path.path if path is not None else (key,):
        if isinstance(value, str | bytes):  # pydantic never indexes into text
            return None
        if isinstance(value, collections.abc.Mapping) and part not in value:  # (never a __missing__ value)
            return None
        try:
            if isinstance(part, str) and attributes and not isinstance(value, collections.abc.Mapping):
                value = getattr(value, part)
            else:
                value = value[part]
        except Exception:  # noqa: BLE001 - no value there: pydantic finds none either
            return None
    return value


#: The validation context of what bsonic read or wrote (``bsonic.is_stored_validation()`` tells it):
#: its check of input keys passes it.
_TRUSTED: Final = _STORED_CONTEXT

#: The class of the instance whose attribute is being assigned (``validate_assignment=True`` hands
#: its before-validators the instance's whole state, which is code, not input).
_ASSIGNING: Final[contextvars.ContextVar[type | None]] = contextvars.ContextVar("bsonic_assigning", default=None)


def _trusted_validator(cls: Any) -> Callable[..., Any]:
    """``validate_python`` of the model for what bsonic read or wrote, without its check of input keys.

    Reads, refills and the revalidation of a write hand pydantic the values bsonic stored, the
    automatic fields' included, under the fields' names (or aliases), never ``_id``. Every model
    validator of the application runs, with an empty context (:data:`_TRUSTED`).

    The class's own validator (``__pydantic_validator__``) refuses what is not input, for every way
    input reaches it (the constructor, ``model_validate()``, nested models, a ``TypeAdapter``), and
    pydantic-core reuses it for any schema that names the class. So a
    :class:`PydanticModel`'s reads validate with a validator of their own, built once from the
    class's core schema less bsonic's check and with no validator reused (``_use_prebuilt=False``):
    the check would cost each document a Python call (#244). Reads take the class's validator,
    whose check returns at once for the trusted context, where pydantic-core cannot build one
    (before pydantic 2.13), and where pydantic plugins wrap it (so that they see reads, as before).
    """
    validator = cls.__pydantic_validator__
    if not (
        _SEPARATE_READ_VALIDATORS
        and type(validator) is SchemaValidator  # not a plugin's
        and _INPUT_CHECK in cls.__pydantic_decorators__.model_validators
    ):
        return functools.partial(validator.validate_python, context=_TRUSTED)
    # Kept on the class with the validator it was made beside: a forced `model_rebuild()` replaces both.
    found = type.__getattribute__(cls, "__dict__").get("__bsonic_trusted__")
    if found is not None and found[0] is validator:
        return found[1]
    reading = SchemaValidator(
        _without_input_check(cls.__pydantic_core_schema__, vars(PydanticModel)[_INPUT_CHECK].__func__),
        ConfigWrapper(cls.model_config, check=False).core_config(title=cls.__name__),
        _use_prebuilt=False,
    )
    made = functools.partial(reading.validate_python, context=_TRUSTED)
    type.__setattr__(cls, "__bsonic_trusted__", (validator, made))
    return made


def _without_input_check(node: Any, check: Callable[..., Any]) -> Any:
    """A core schema without bsonic's check of input keys, ``check`` (of every model it holds).

    Only the dicts and lists on the way to a check are copied: the rest (default values among
    them, which may be of a subclass of ``dict``) are the schema's own objects.
    """
    if isinstance(node, list):
        entries = [_without_input_check(entry, check) for entry in node]
        return node if all(made is entry for made, entry in zip(entries, node, strict=True)) else entries
    if not isinstance(node, dict):
        return node
    if node.get("type") == "function-before":
        function = node.get("function")
        if isinstance(function, dict) and getattr(function.get("function"), "__func__", None) is check:
            return _without_input_check(node["schema"], check)
    values = {key: _without_input_check(value, check) for key, value in node.items()}
    return node if all(values[key] is value for key, value in node.items()) else values


def _builds_separate_validators() -> bool:
    """Whether pydantic-core builds validators that reuse no class's (``_use_prebuilt``: pydantic 2.13 on)."""
    try:
        SchemaValidator({"type": "any"}, None, _use_prebuilt=False)
    except TypeError:
        return False
    return True


#: Whether reads of models validate with a validator of their own (:func:`_trusted_validator`).
_SEPARATE_READ_VALIDATORS: Final = _builds_separate_validators()


def _inexact(cls: type[BaseModel], options: ModelOptions) -> list[str]:
    """Why reads of the model must have pydantic validate its documents (empty: it is exact).

    A model is exact when building an instance as ``model_construct()`` does gives what
    ``model_validate()`` gives for a document that bsonic wrote: no validators or
    ``model_post_init()`` to run, no private attributes to set up, no configuration or metadata
    that changes values.
    """
    problems: list[str] = []
    if options.validate_reads:
        problems.append("validate_reads=True")
    decorators = cls.__pydantic_decorators__
    if _own_validators(decorators) or decorators.root_validators:
        problems.append("model validators")
    if decorators.field_validators or decorators.validators:
        problems.append("field validators")
    if cls.__pydantic_post_init__ is not None or cls.__private_attributes__:
        problems.append("model_post_init() or private attributes")
    config = cls.model_config
    if config.get("extra") == "allow":
        problems.append('extra="allow"')
    problems.extend(f"{key}=True" for key in _CONFIG_TRANSFORMS if config.get(key))
    for name, field in cls.__pydantic_fields__.items():
        where = f"{cls.__name__}.{name}"
        if field.validate_default:
            problems.append(f"{name}: validate_default=True")
        if field.default_factory is not None and _takes_data(field):
            problems.append(f"{name}: a default_factory that takes the validated data")
        problems.extend(f"{name}: {problem}" for item in field.metadata if (problem := _metadata_problem(item)))
        problems.extend(f"{name}: {problem}" for problem in _inner_problems(field.annotation, where))
    return problems


# ---- types that bsonic does not know ----------------------------------------------------------------


def _message(error: PydanticValidationError) -> str:
    """A pydantic error's message without the input, which pydantic quotes (values may be personal data)."""
    return "; ".join(
        f"{render(_segments(problem['loc']))}: {problem['msg']}" if problem["loc"] else problem["msg"]
        for problem in error.errors(include_url=False, include_context=False, include_input=False)
    )


def problems_without_input(error: ValueError) -> list[tuple[tuple[Segment, ...], str]]:
    """A pydantic error's problems as ``(path, message)`` pairs, without the input it quotes."""
    if not isinstance(error, PydanticValidationError):
        return [((), str(error))]
    return [
        (_segments(problem["loc"]), problem["msg"])
        for problem in error.errors(include_url=False, include_context=False, include_input=False)
    ]


def _segments(loc: tuple[int | str, ...]) -> tuple[int | Key, ...]:
    """A path into a value from pydantic's ``loc``: positions, and keys (masked in messages)."""
    return tuple(Key(segment) if isinstance(segment, str) else segment for segment in loc)


def _unchanged(value: Any) -> Any:
    return value


class _JsonForm:
    """Stores values of a type that bsonic does not know as pydantic dumps them to JSON.

    ``HttpUrl``, ``EmailStr``, ``IPv4Address``, ``tuple[int, str]`` or a dataclass are stored as
    ``TypeAdapter(T).dump_python(value, mode="json")`` gives them, and validated from it when
    read (a model that pydantic validates reads them as they are stored, and validates them
    with the rest).
    """

    __slots__ = ("_adapter", "decode", "name")

    def __init__(self, adapter: TypeAdapter[Any], name: str, *, read: bool) -> None:
        self._adapter = adapter
        self.name = name
        self.decode: Callable[[Any], Any] = self.validate if read else _unchanged

    def describe(self) -> str:
        return self.name

    def validate(self, value: Any) -> Any:
        try:
            return self._adapter.validate_python(value)
        except PydanticValidationError as error:
            raise ValueError(_message(error)) from None

    def encode(self, value: Any) -> Any:
        return self._adapter.dump_python(value, mode="json")

    def __bsonic_construct__(self, value: Any) -> Any:
        """The value of a document decoded without validation (``decode_model(..., construct=True)``)."""
        return self.validate(value)


class _SecretForm:
    """Stores a ``SecretStr`` or ``SecretBytes`` as its value (which its JSON form masks)."""

    __slots__ = ("_adapter", "cls", "name")

    def __init__(self, cls: type[SecretStr | SecretBytes]) -> None:
        self.cls = cls
        self.name = cls.__name__
        self._adapter: TypeAdapter[Any] = TypeAdapter(cls)

    def describe(self) -> str:
        return self.name

    def validate(self, value: Any) -> Any:
        try:
            return self._adapter.validate_python(value)
        except PydanticValidationError as error:
            raise ValueError(_message(error)) from None

    def encode(self, value: Any) -> Any:
        return value.get_secret_value()

    def decode(self, stored: Any) -> Any:
        return self.cls(stored)


def _bare(annotation: Any) -> Any:
    """``annotation`` without ``Annotated``, type aliases and ``NewType``."""
    while True:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is Annotated:
            annotation = typing.get_args(annotation)[0]
        elif isinstance(annotation, typing.NewType):
            annotation = annotation.__supertype__
        else:
            return annotation


class _Fallback:
    """The spec of a type that bsonic does not know, in a field of a pydantic model (``resolve_type``)."""

    __slots__ = ("enum_values", "exact", "secret")

    def __init__(self, *, exact: bool, enum_values: bool) -> None:
        self.exact = exact
        self.enum_values = enum_values
        #: Whether the field being resolved holds a secret (``SecretStr``).
        self.secret = False

    def __call__(self, annotation: Any, where: str) -> TypeSpec:
        base = _bare(annotation)
        if base is AwareDatetime or base is PastDatetime or base is FutureDatetime:
            return resolve_type(_dt.datetime, where)  # stored as dates, checked when set
        if base is PastDate or base is FutureDate:
            return resolve_type(_dt.date, where)
        if base is NaiveDatetime:
            raise TypeError(
                f"{where}: bsonic stores datetimes in UTC and reads them back aware, so a NaiveDatetime would not read "
                "back as it was: declare AwareDatetime (or a plain datetime, which bsonic takes aware)"
            )
        if base is SecretStr or base is SecretBytes:
            self.secret = True
            secret = _SecretForm(base)
            inner, bson = ("str", frozenset({"string"})) if base is SecretStr else ("bytes", frozenset({"binData"}))
            return TypeSpec(
                secret.name,
                ("codec", secret.name, inner, secret),
                secret.validate,
                lambda value: isinstance(value, base),
                bson,
            )
        if isinstance(base, type) and issubclass(base, _Persistence):
            raise TypeError(
                f"{where}: {base.__name__} is a model, with a collection of its own: embed a pydantic BaseModel, or "
                "store its id"
            )
        return self._json(annotation, base, where)

    def _json(self, annotation: Any, base: Any, where: str) -> TypeSpec:
        name = getattr(base, "__name__", None) if typing.get_origin(base) is None else None
        named = annotation
        while typing.get_origin(named) is Annotated:
            named = typing.get_args(named)[0]
        if name is None and isinstance(named, typing.TypeAliasType):
            name = named.__name__  # type Tree = int | list[Tree]: Tree, not its expansion
        name = name or repr(base)
        refusal = (
            f"{where}: bsonic stores {name} as pydantic dumps it to JSON, and pydantic has no JSON form of it; store "
            "it with a codec (Annotated[..., bsonic.UseCodec(...)])"
        )
        try:
            adapter: TypeAdapter[Any] = TypeAdapter(annotation)
        except (PydanticSchemaGenerationError, _NativeTypeError):  # the adapter allows no arbitrary types
            raise TypeError(refusal) from None
        if adapter.core_schema.get("type") == "is-instance":
            raise TypeError(refusal)
        try:
            json_type = adapter.json_schema(mode="serialization").get("type")
        except Exception:  # noqa: BLE001 - a type without a JSON schema: any stored value
            json_type = None
        inner, bson = {
            "string": ("str", frozenset({"string"})),
            "integer": ("int", frozenset({"int", "long"})),
            "boolean": ("bool", frozenset({"bool"})),
        }.get(json_type, ("any", _ALL_BSON))  # pyrefly: ignore[no-matching-overload]
        form = _JsonForm(adapter, name, read=self.exact)
        accepts: Callable[[Any], bool] = (
            (lambda value: isinstance(value, base))
            if isinstance(base, type) and typing.get_origin(base) is None
            else (lambda _: False)
        )
        held = base if isinstance(base, type) and typing.get_origin(base) is None else None
        origin = typing.get_origin(base)
        if held is None and isinstance(origin, type) and origin.__module__ != "builtins":
            held = origin  # a generic class, parameterized (Box[int]): a codec of Box would store it
        # The class fifth: bsonic.register_codec() refuses a class that a model stores as pydantic dumps it.
        # Then the type, which takes no None (a union with None is optional around it), even when its schema
        # does, unless None is one of its own values (an alias a union names, an enum member's value).
        shown = None if takes_none(annotation) else name
        return TypeSpec(name, ("codec", name, inner, form, held, shown), form.validate, accepts, bson)


# ---- validation outside pydantic's own calls -----------------------------------------------------


def _input_keys(model: type[BaseModel]) -> dict[str, str]:
    """The key pydantic's validator reads each field from, by Python name: the name, or its alias.

    A model takes its fields by name only when its configuration says so (``validate_by_name``,
    ``populate_by_name``); otherwise a field with an alias (its own, or one of the model's
    ``alias_generator``) takes the alias, and one with ``AliasChoices`` its first string choice.

    Raises:
        TypeError: A field's validation alias is a path, which no flat key gives.
    """
    config = model.model_config
    by_name = bool(config.get("populate_by_name") or config.get("validate_by_name"))
    by_alias = config.get("validate_by_alias", True)
    keys: dict[str, str] = {}
    for name, info in model.__pydantic_fields__.items():
        alias = info.validation_alias if info.validation_alias is not None else info.alias
        if by_name or alias is None or not by_alias:
            keys[name] = name
        elif isinstance(alias, str):
            keys[name] = alias
        elif isinstance(alias, AliasChoices) and any(isinstance(choice, str) for choice in alias.choices):
            keys[name] = next(choice for choice in alias.choices if isinstance(choice, str))
        else:
            raise TypeError(
                f"{model.__name__}.{name}: its validation alias is a path ({alias!r}), which bsonic cannot give a "
                "value: use a string alias, or set validate_by_name=True in the model's configuration"
            )
    return keys


def _problems_of(error: PydanticValidationError, names: Mapping[str, str]) -> list[tuple[tuple[Any, ...], str]]:
    """A pydantic error as ``(path, message)`` pairs: fields by name, ``__model__`` for the model's own."""
    found: list[tuple[tuple[Any, ...], str]] = []
    for problem in error.errors(include_url=False, include_context=False, include_input=False):
        loc = problem["loc"]
        if not loc:
            found.append((("__model__",), problem["msg"]))
            continue
        head = loc[0]
        first = names.get(head, head) if isinstance(head, str) else head
        found.append(((first, *_segments(loc[1:])), problem["msg"]))
    return found


def field_is_plain(model: type[BaseModel], name: str) -> bool:
    """Whether only its type checks a pydantic field's values: no ``Field`` constraints, no validators of its own."""
    found = model.model_fields.get(name)
    if found is None or found.metadata:
        return False
    for decorator in model.__pydantic_decorators__.field_validators.values():
        fields = decorator.info.fields
        if name in fields or "*" in fields:
            return False
    return True


class _FieldCheck:
    """Validates a value of one field given outside an instance (a value an update action sets).

    Pydantic validates instances, and has no public API that validates the value of one field.
    This runs the field's schema from the model's core schema (its type, ``Field`` constraints,
    ``Annotated`` validators and ``@field_validator`` s, under the model's config), then bsonic's
    check of the type, which normalizes the value as a read returns it (datetimes in UTC, to the
    millisecond). Validators that take a ``ValidationInfo`` are left out, since they may read
    other fields, which a single value lacks, and so are model validators. Built on first use.
    """

    __slots__ = ("_validate", "model", "name", "normalize")

    def __init__(self, model: type[BaseModel], name: str, normalize: Callable[[Any], Any]) -> None:
        self.model = model
        self.name = name
        self.normalize = normalize
        self._validate: Callable[[Any], Any] | None = None

    def __call__(self, value: Any) -> Any:
        validate = self._validate
        if validate is None:
            try:
                found = _field_validation(self.model, self.name)
            except (KeyError, TypeError, AttributeError, StopIteration):  # a core schema of another layout
                found = None
            validate = self._validate = found or _unchanged
        try:
            value = validate(value)
        except PydanticValidationError as error:
            raise Invalid(
                [
                    (_segments(problem["loc"]), problem["msg"])
                    for problem in error.errors(include_url=False, include_context=False, include_input=False)
                ]
            ) from None
        return self.normalize(value)


class _InfoValidatorError(Exception):
    """A field's schema is a plain validator that takes a ``ValidationInfo`` (it cannot be left out)."""


def _field_validation(model: type[BaseModel], name: str) -> Callable[[Any], Any] | None:
    """``validate_python`` of a validator of the field's core schema, or ``None`` if there is none."""
    definitions: list[Any] = []
    node: Any = model.__pydantic_core_schema__
    while node.get("type") != "model":
        kind = node.get("type")
        if kind == "definitions":
            definitions.extend(node["definitions"])
            node = node["schema"]
        elif kind == "definition-ref":
            node = next((entry for entry in definitions if entry.get("ref") == node["schema_ref"]), None)
            if node is None:
                return None
        elif kind in ("function-before", "function-after", "function-wrap"):  # model validators
            node = node["schema"]
        else:
            return None
    fields = node["schema"]
    while fields.get("type") in ("function-before", "function-after", "function-wrap"):
        fields = fields["schema"]  # model validators of mode="before" (and root validators)
    if fields.get("type") != "model-fields" or name not in fields["fields"]:
        return None
    try:
        schema = _without_info_validators(fields["fields"][name]["schema"])
    except _InfoValidatorError:
        return None
    if definitions:
        schema = {"type": "definitions", "schema": schema, "definitions": definitions}
    return SchemaValidator(schema, node.get("config")).validate_python


def _chooser_validation(model: type, name: str) -> Callable[[Any], Any] | None:
    """The validation of the field that chooses a union's member (``bsonic.ChosenBy``), or ``None``.

    Each key of the mapping goes through it when the class is created (``chosen_union``).
    """
    if not issubclass(model, BaseModel) or not model.__pydantic_complete__:
        return None
    try:
        return _field_validation(model, name)
    except (KeyError, TypeError, AttributeError, StopIteration):  # a core schema of another layout
        return None


def _without_info_validators(node: Any) -> Any:
    """A copy of a core schema without the validators that take a ``ValidationInfo``.

    Nested models keep theirs: they validate their own fields, with ``info.data``.

    Raises:
        _InfoValidatorError: The schema is a plain validator that takes one.
    """
    if isinstance(node, list):
        return [_without_info_validators(entry) for entry in node]
    if not isinstance(node, dict):
        return node
    kind = node.get("type")
    if kind == "model":
        return node
    function = node.get("function")
    takes_info = isinstance(function, dict) and function.get("type") == "with-info"
    if takes_info and kind in ("function-before", "function-after", "function-wrap"):
        return _without_info_validators(node["schema"])
    if takes_info and kind == "function-plain":
        raise _InfoValidatorError
    return {key: _without_info_validators(value) for key, value in node.items()}


class _Revalidate:
    """Validates an instance's values again before a write, so that its model validators see every change.

    Pydantic validates a value when it is assigned, but not when a list it holds changes in
    place: model validators that check rules across fields run on the values a write stores.
    """

    __slots__ = ("inputs", "names")

    def __init__(self, inputs: Mapping[str, str]) -> None:
        self.inputs = dict(inputs)
        self.names = {key: name for name, key in inputs.items()}

    def __call__(self, instance: BaseModel) -> None:
        state = instance.__dict__
        data = {key: state[name] for name, key in self.inputs.items() if name in state}
        extra = instance.__pydantic_extra__
        if extra:
            data.update(extra)
        model = type(instance)
        try:
            _trusted_validator(model)(data)
        except PydanticValidationError as error:
            raise_invalid(
                model,
                [FieldError(render(path), message) for path, message in _problems_of(error, self.names)],
            )


# ---- schemas -------------------------------------------------------------------------------------


class PydanticSchema:
    """What bsonic knows of a pydantic model, besides what every schema holds (``Schema.pydantic``).

    Attributes:
        exact: Reads build instances as ``model_construct()`` does, without validation.
        reasons: Why the model is not exact (what pydantic must run on reads).
        inputs: The key pydantic's validator reads each field from, by field name.
        times: The fields whose values may hold datetimes or timedeltas, which writes normalize.
    """

    __slots__ = ("exact", "inputs", "reasons", "times")

    def __init__(self, *, exact: bool, reasons: list[str], inputs: dict[str, str], times: tuple[str, ...]) -> None:
        self.exact = exact
        self.reasons = tuple(reasons)
        self.inputs = inputs
        self.times = times

    def written(self, instance: Any, stamps: Mapping[str, Any]) -> None:
        """Updates an instance that a write stored: its datetimes as stored, and the fields it set."""
        state = instance.__dict__
        for name in self.times:
            value = state.get(name, MISSING)
            if value is not MISSING:
                normalized = _stored_times(value)
                if normalized is not value:
                    state[name] = normalized
        if stamps:
            instance.__pydantic_fields_set__.update(stamps)


def _stored_times(value: Any) -> Any:
    """``value`` with its datetimes and timedeltas as BSON stores them (in UTC, to the millisecond).

    Lists, dicts and embedded models change in place; tuples and sets are rebuilt when they change.
    """
    if isinstance(value, _dt.datetime):
        return value if value.tzinfo is None else _check_datetime(value)  # a naive one is refused when written
    if isinstance(value, _dt.timedelta):
        return _check_timedelta(value)
    if isinstance(value, list):
        for position, item in enumerate(value):
            normalized = _stored_times(item)
            if normalized is not item:
                value[position] = normalized
    elif isinstance(value, dict):
        for key, item in value.items():
            normalized = _stored_times(item)
            if normalized is not item:
                value[key] = normalized
    elif isinstance(value, (tuple, set, frozenset)):
        items = [_stored_times(item) for item in value]
        if any(new is not old for new, old in zip(items, value, strict=True)):
            return type(value)(items)
    elif isinstance(value, BaseModel):
        state = value.__dict__
        for name in type(value).__pydantic_fields__:
            item = state.get(name, MISSING)
            if item is not MISSING:
                normalized = _stored_times(item)
                if normalized is not item:
                    state[name] = normalized
    return value


def _holds_times(kind: Any, seen: set[type]) -> bool:
    """Whether values of a plan kind may hold datetimes or timedeltas (in documents too)."""
    if isinstance(kind, str):
        return kind in _TIME_KINDS
    form = kind[0]
    if form in ("optional", "list", "tuple", "set", "frozenset", "dict"):
        return _holds_times(kind[1], seen)
    if form == "union":
        return any(_holds_times(member, seen) for member in kind[2])
    if form == "document":
        return _document_holds_times(kind[1].cls, seen)
    if form == "tagged":
        return any(_document_holds_times(plan.cls, seen) for plan in kind[3].values())
    if form == "codec":
        return isinstance(kind[3], EpochMillisCodec)  # datetimes, read back in UTC
    return False  # enums, literals and other codecs (which store their own form)


def _document_holds_times(cls: type, seen: set[type]) -> bool:
    if cls in seen:
        return False
    seen.add(cls)
    return any(_holds_times(spec.type.kind, seen) for spec in schema_of(cls).fields.values())


def _aware(annotation: Any) -> Any:
    """``annotation`` with its plain ``datetime`` made ``AwareDatetime``, in unions, lists, sets, tuples and dicts."""
    if annotation is _dt.datetime:
        return AwareDatetime
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if not arguments:
        return annotation
    changed = tuple(_aware(argument) for argument in arguments)
    if all(new is old for new, old in zip(changed, arguments, strict=True)):
        return annotation
    if origin is typing.Union or origin is types.UnionType:
        return functools.reduce(operator.or_, changed)
    if origin in (list, set, frozenset, dict, tuple):
        return cast("Any", origin)[changed]
    return annotation


def _require_aware_datetimes(cls: type[BaseModel], *, rebuild: bool = True) -> None:
    """Has a model's plain ``datetime`` fields refuse naive values when the instance is made or assigned.

    BSON stores UTC and reads datetimes back aware, so a write refuses a naive one anyway:
    declaring the field ``AwareDatetime`` has pydantic refuse it where it comes in (a
    ``ValidationError`` naming the field, as native models raise). Fields that say more are left
    as declared: ``Annotated`` metadata (constraints, a codec), and fields with a
    ``@field_validator`` or ``validate_default`` (a validator may make a naive value aware, which
    pydantic's type check would refuse before it runs). ``rebuild=False`` (a class whose
    annotations name classes defined later) changes the annotations that resolve only, and
    ``PydanticModel.model_rebuild()`` calls it again when pydantic completes the class.
    """
    validated: set[str] = set()
    for decorator in cls.__pydantic_decorators__.field_validators.values():  # pyrefly: ignore[missing-attribute]
        validated.update(decorator.info.fields)
    changed = False
    inherited: dict[str, Any] = getattr(cls, "__bsonic_declared__", {})
    if "__bsonic_declared__" in type.__getattribute__(cls, "__dict__"):
        declared = dict(inherited)  # this class's own record, of an earlier call (rebuild=False)
    else:
        # A base class's record holds for the fields it declares, not for those this class declares anew.
        own = _own_annotations(cls)
        declared = {name: annotation for name, annotation in inherited.items() if name not in own}
    for name, field in cls.__pydantic_fields__.items():  # pyrefly: ignore[missing-attribute]
        # A union of references validates and dumps as one (ADR 0056), whatever else the field says.
        try:
            # (a mark of the field's own is in its metadata: Annotated[Ref[A] | Ref[B], bsonic.RefUnion()])
            marked = any(isinstance(item, RefUnion) for item in field.metadata)
            annotation = field.annotation if marked else ref_union(field.annotation)
        except TypeError as error:
            raise TypeError(f"{cls.__name__}.{name}: {error}") from None
        original = field.annotation
        if annotation is not original:
            field.annotation = annotation
            changed = True
        if not (field.metadata or field.validate_default or name in validated or "*" in validated):
            annotation = _aware(field.annotation)
            if annotation is not field.annotation:
                field.annotation = annotation
                changed = True
        if field.annotation is not original:
            declared[name] = original
    # The annotations as the class declares them, for messages (``build_schema``): a record of its
    # own, which a later call (the class completed) keeps.
    type.__setattr__(cls, "__bsonic_declared__", declared)
    if changed and rebuild:
        cls.model_rebuild(force=True)


def _marks(where: str, annotation: Any) -> bool:
    """Whether ``annotation`` holds a union of references (which :func:`~bsonic.refs.ref_union` marks).

    Raises:
        TypeError: A member of such a union has metadata of its own, named for the field ``where``.
    """
    try:
        return ref_union(annotation) is not annotation
    except TypeError as error:
        raise TypeError(f"{where}: {error}") from None


def _holds_mark(annotation: Any, expanding: frozenset[Any] = frozenset()) -> bool:
    """Whether ``annotation`` has a :class:`~bsonic.RefUnion` mark, at any level."""
    while isinstance(annotation, typing.TypeAliasType):
        if annotation in expanding:  # an alias that names itself (bsonic.JsonValue): looked into already
            return False
        expanding = expanding | {annotation}
        annotation = annotation.__value__
    if typing.get_origin(annotation) is Annotated and any(
        isinstance(item, RefUnion) for item in annotation.__metadata__
    ):
        return True
    return any(_holds_mark(argument, expanding) for argument in typing.get_args(annotation))


def _kind_holds(kind: Any, form: str) -> bool:
    """Whether a plan kind is of ``form``, or holds one (in ``| None``, lists, sets, tuples, dicts and unions)."""
    if not isinstance(kind, tuple):
        return False
    if kind[0] == form:
        return True
    if kind[0] in ("optional", "list", "tuple", "set", "frozenset", "dict"):
        return _kind_holds(kind[1], form)
    return kind[0] == "union" and any(_kind_holds(member, form) for member in kind[2])


def build_schema(cls: type) -> Schema:
    """The schema of a pydantic model: a ``PydanticModel``, or a plain one that a model embeds.

    Raises:
        TypeError: The fields break bsonic's rules, or a type has no stored form.
        NameError: An annotation names a class that does not exist (yet).
    """
    _resolve_annotations(cls)  # pyrefly: ignore[bad-argument-type]
    options: ModelOptions = type.__getattribute__(cls, "__bsonic_options__")
    is_model = options.is_model
    if is_model and "id" in cls.__pydantic_fields__:  # pyrefly: ignore[missing-attribute]
        # The markers of an annotation that did not resolve when the class was created.
        _drop_default_id(cls)  # pyrefly: ignore[bad-argument-type]
    name = cls.__name__
    if issubclass(cls, PydanticModel):
        _require_aware_datetimes(cls)
    fields: dict[str, PydanticFieldInfo] = cls.__pydantic_fields__  # pyrefly: ignore[missing-attribute]
    infos = _infos(cls, is_model=is_model)
    stored_properties = _stored_properties(cls) if is_model else {}
    if not is_model:
        for attr, value in _class_attributes(cls):
            if isinstance(value, Stored):
                raise TypeError(
                    f"{name}.{attr}: bsonic.stored stores a property of a model, and {name} is embedded in one: "
                    "declare the stored property on the models that embed it"
                )
    if is_model:
        key = shard_key_of(cls)
        for top in {field.split(".", 1)[0] for field, _ in key.keys} if key is not None else ():
            declared = infos.get(top)
            if declared is not None and not declared.info.immutable:
                # MongoDB moves a document whose shard key changes between shards: the fields stay.
                declared.info.immutable = True
        paths: dict[str, Attr[Any]] = type.__getattribute__(cls, "__bsonic_paths__")
        for attr, declared in infos.items():
            # The markers of an annotation that did not resolve when the class was created.
            path = paths.get(attr)
            stored = declared.info.stored_name or attr
            if path is not None and path._stored != (stored,):
                path._stored = (stored,)
    type.__setattr__(cls, "__bsonic_infos__", {**infos, **stored_properties})
    reasons = _inexact(cls, options)  # pyrefly: ignore[bad-argument-type]
    exact = not reasons
    fallback = _Fallback(exact=exact, enum_values=bool(cls.model_config.get("use_enum_values")))
    specs: list[FieldSpec] = []
    stored_names: dict[str, str] = {}
    nested: list[type] = []
    for attr, declared in infos.items():
        info = declared.info
        field = fields[attr]
        where = f"{name}.{attr}"
        role = info.role
        if not is_model:
            _refuse_model_markers(name, attr, info)
        annotation: Any = field.annotation
        if field.metadata:
            annotation = Annotated[(annotation, *field.metadata)]  # pyrefly: ignore[invalid-annotation]
        fallback.secret = False
        chosen: Chosen | None = None
        if info.chosen_by is not None:
            spec, chosen = chosen_union(
                annotation, where, info, specs, pydantic=True, validate=_chooser_validation(cls, info.chosen_by[0])
            )
        else:
            try:
                spec = resolve_type(annotation, where, info, fallback=fallback)
            except _IndistinguishableError as error:
                raise with_chosen_by(error, annotation, where, specs, pydantic=True) from None
        if fallback.secret:
            info.secret = True
        stored = "_id" if role == "id" else (info.stored_name or attr)
        for key in (stored, *info.read_names):
            problem = check_key(key)
            if problem is not None:
                raise TypeError(f"{where}: the stored name {key!r} is refused: {problem}")
            if key in stored_names:
                raise TypeError(f"{where}: {key!r} is also the stored name of {stored_names[key]}")
            stored_names[key] = attr
        if stored == "_id" and role != "id" and is_model:
            raise TypeError(f"{where}: only the id is stored as _id")
        _check_role(cls, where, role, spec, info, field)
        if not issubclass(cls, PydanticModel) and (
            # (Sequence[...] and Mapping[...] are pydantic's to store: the annotation shows the union there)
            _marks(where, annotation) or (_kind_holds(spec.kind, "refs") and not _holds_mark(annotation))
        ):
            raise TypeError(
                f"{where}: a union of references ({spec.name}) in a plain pydantic model, which pydantic validates "
                "member by member (an id would be taken as the first model's) and dumps as ids: mark the union "
                "bsonic.RefUnion() in the annotation (Annotated[Ref[A] | Ref[B], bsonic.RefUnion()]), which "
                "validates it as one value, or declare the field on the bsonic.PydanticModel that holds the document"
            )
        # pydantic checks a default only with validate_default, whose validators may turn None into a value.
        # The id and the automatic fields have checks of their own (_check_role), as in native models.
        unchecked = role not in ("id", "created_at", "updated_at", "version") and not _validates_default(cls, field)
        declared = getattr(cls, "__bsonic_declared__", {}).get(attr, field.annotation)  # not bsonic's AwareDatetime
        refuse_none_default(where, spec, field.default, declared, "{}", unchecked=unchecked)
        missing = _missing(role, field)
        made = FieldSpec(attr, stored, spec, _FieldCheck(cls, attr, spec.check), info, role, missing)
        made.omit_none = omits_none(where, spec, info, options, missing, role)
        if chosen is not None:
            choose(made, chosen)
        specs.append(made)
        nested.extend(spec.documents)
    if is_model and (not specs or specs[0].role != "id"):
        raise TypeError(f"{name}: a model's first field is its id")
    computed: list[FieldSpec] = []
    for attr, declared in stored_properties.items():
        info = declared.info
        where = f"{name}.{attr}"
        assert declared.owner is not None
        spec = resolve_type(stored_hint(declared.owner, attr, where), where, info, fallback=fallback)
        stored = info.stored_name or attr
        problem = check_key(stored)
        if problem is not None:
            raise TypeError(f"{where}: the stored name {stored!r} is refused: {problem}")
        if stored in stored_names:
            raise TypeError(f"{where}: {stored!r} is also the stored name of {stored_names[stored]}")
        stored_names[stored] = attr
        made = FieldSpec(attr, stored, spec, spec.check, info, "computed", ("computed",))
        made.omit_none = omits_none(where, spec, info, options, ("computed",), "computed")
        computed.append(made)
        nested.extend(spec.documents)
    entity_key = options.type_attribute or "_type"
    if is_model and entity_key in stored_names:
        raise TypeError(
            f"{name}: the type attribute {entity_key!r} is also the stored name of {stored_names[entity_key]}"
        )
    delete_rules = check_fields(cls, specs, computed, is_model=is_model, pydantic=True)
    owned_files = check_files(cls, specs, is_model=is_model, pydantic=True)
    decorators = cls.__pydantic_decorators__  # pyrefly: ignore[missing-attribute]
    revalidates = bool(_own_validators(decorators) or decorators.root_validators)
    inputs = _input_keys(cls) if not exact or revalidates else {attr: attr for attr in infos}  # pyrefly: ignore
    extra_allow = cls.model_config.get("extra") == "allow"  # pyrefly: ignore[missing-attribute]
    names = {key: attr for attr, key in inputs.items()}
    plan: DocumentPlan = type.__getattribute__(cls, "__dict__")["__bsonic_plan__"]
    if not plan.defined:
        plan.define(
            [
                (spec.name, spec.stored, spec.type.kind, spec.missing, spec.info.read_names, spec.omit_none)
                for spec in (*specs, *computed)
            ],
            undeclared=options.undeclared,
            extra_slot="_bsonic_extra",
            raw_slot="_bsonic_raw" if is_model else None,
            entities=(entity_key, {}, not options.abstract) if is_model else None,
            entity=(entity_key, options.entity) if is_model and options.entity is not None else None,
            pydantic=(
                exact,
                # Exact models are validated only embedded in a read that validates: their class's
                # validator spares them building another.
                functools.partial(cls.__pydantic_validator__.validate_python, context=_TRUSTED)
                if exact
                else _trusted_validator(cls),
                [*(inputs[spec.name] for spec in specs), *(spec.name for spec in computed)],  # never read
                extra_allow,
                PydanticValidationError,
                functools.partial(_problems_of, names=names),
            ),
            validate_reads=is_model and options.validate_reads,
        )
    validators, upgrades, hooks = collect_methods(cls)
    if revalidates:
        validators.insert(0, _Revalidate(inputs))
    schema = Schema(cls, specs, plan, validators, upgrades, hooks, computed)
    schema.delete_rules = delete_rules
    schema.owned_files = owned_files
    extra = PydanticSchema(exact=exact, reasons=reasons, inputs=inputs, times=())
    schema.pydantic = extra
    type.__setattr__(cls, "__bsonic_schema__", schema)
    if is_model:
        _find_none_refused(cls, specs, decorators)
    finish(cls, schema, nested)
    extra.times = tuple(spec.name for spec in specs if _holds_times(spec.type.kind, {cls}))
    return schema


def id_spec(cls: type) -> tuple[str, TypeSpec]:
    """The name and the type of the id of a model whose schema is being built (references in a cycle)."""
    _resolve_annotations(cls)  # pyrefly: ignore[bad-argument-type]
    name, declared = next(iter(_infos(cls, is_model=True).items()))  # the id first (resolve_id)
    field = cls.__pydantic_fields__[name]  # pyrefly: ignore[missing-attribute]
    annotation: Any = field.annotation
    if field.metadata:
        annotation = Annotated[(annotation, *field.metadata)]  # pyrefly: ignore[invalid-annotation]
    fallback = _Fallback(exact=True, enum_values=bool(cls.model_config.get("use_enum_values")))  # pyrefly: ignore
    return name, resolve_type(annotation, f"{cls.__name__}.{name}", declared.info, fallback=fallback)


def id_annotation(cls: type) -> Any:
    """The annotation of the id of the pydantic model ``cls`` (with its ``Annotated`` metadata)."""
    _resolve_annotations(cls)  # pyrefly: ignore[bad-argument-type]
    name = next(iter(_infos(cls, is_model=True)))
    field = cls.__pydantic_fields__[name]  # pyrefly: ignore[missing-attribute]
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]  # pyrefly: ignore[invalid-annotation]
    return field.annotation


def _refuse_model_markers(name: str, attr: str, info: FieldInfo) -> None:
    """Refuses the markers of models on a field of a plain pydantic model, which is an embedded document."""
    where = f"{name}.{attr}"
    if info.role == "id":
        raise TypeError(f"{where}: bsonic.Id() marks a model's id; {name} is an embedded document, which has none")
    if info.role in ("created_at", "updated_at", "version"):
        raise TypeError(
            f"{where}: bsonic sets {info.role} on a model's documents; {name} is an embedded document, which has none"
        )
    if info.unique or info.index or info.role == "ttl":
        keywords = ", expire_after=0" if info.role == "ttl" else (", unique=True" if info.unique else "")
        raise TypeError(
            f"{where}: the marker declares an index, and {name} is an embedded document: declare "
            f'bsonic.Index("<field>.{attr}"{keywords}) on the models that embed {name}'
        )


def _validates_default(cls: type, field: PydanticFieldInfo) -> bool:
    """Whether pydantic validates the field's default (``validate_default``, of the field or the model)."""
    if field.validate_default is not None:
        return field.validate_default
    return bool(cls.model_config.get("validate_default"))  # pyrefly: ignore[missing-attribute]


def _check_role(
    cls: type, where: str, role: Role | None, spec: TypeSpec, info: FieldInfo, field: PydanticFieldInfo
) -> None:
    if role == "id":
        if spec.nullable or spec.form in ("list", "tuple", "set", "frozenset") or spec.kind == "any":
            raise TypeError(f"{where}: the id cannot be None, Any or an array (MongoDB refuses arrays as _id)")
        if spec.form in ("ref", "refs"):
            raise TypeError(
                f"{where}: the id cannot be a reference: declare it the referenced model's id type, and the "
                "reference as a field of its own"
            )
        if info.read_names:
            raise TypeError(f"{where}: the id cannot have read_names")
        if field.default is None and not _validates_default(cls, field):  # (pydantic checks no default)
            raise TypeError(
                f"{where}: the id cannot be None, so it cannot default to None: leave it without a default "
                "(required), or give it a default_factory"
            )
    elif role in ("created_at", "updated_at", "version"):
        expected = "str | None" if role == "version" else "datetime | None"
        if role != "version":
            marked = "bsonic.CreatedAt()" if role == "created_at" else "bsonic.UpdatedAt()"
            check_time_codec(where, marked, info, "bsonic.UseCodec(bsonic.EpochMillisCodec())")
        fits = spec.name == expected or (role != "version" and spec.nullable and epoch_millis(spec))
        if not fits or field.default is not None:
            marker = {"created_at": "CreatedAt", "updated_at": "UpdatedAt", "version": "Version"}[role]
            raise TypeError(
                f"{where}: bsonic.{marker}() marks a field of {expected} with the default None, which bsonic sets "
                f"when it writes the document ({where.rsplit('.', 1)[1]}: Annotated[{expected}, "
                f"bsonic.{marker}()] = None)"
            )
    elif role == "ttl" and epoch_millis(spec):
        raise TypeError(
            f"{where}: bsonic.TTL() declares a TTL index, and MongoDB expires documents only by BSON dates, so a field "
            "stored as epoch milliseconds (bsonic.EpochMillisCodec()) never expires one: store the date as a datetime "
            "without the codec"
        )
    elif role == "ttl" and spec.name not in ("datetime", "datetime | None"):
        raise TypeError(f"{where}: bsonic.TTL() marks a datetime field (or datetime | None)")


def _missing(role: Role | None, field: PydanticFieldInfo) -> tuple[str] | tuple[str, Any]:
    """What a stored document without the field reads as, for an exact model (as ``model_construct()``)."""
    if role == "id":
        return ("required",)
    if field.default_factory is not None:
        return ("required",) if _takes_data(field) else ("factory", field.default_factory)
    default = field.default
    if default is PydanticUndefined:
        return ("required",)  # pydantic's `x: int | None` is required too
    if _is_immutable(default):
        return ("value", default)
    return ("factory", functools.partial(_copy.deepcopy, default))


def discriminator_of(cls: type, name: str, where: str) -> tuple[str, Any] | None:
    """The stored name and the ``Literal`` value of the field ``name`` of the pydantic model ``cls``."""
    _resolve_annotations(cls)  # pyrefly: ignore[bad-argument-type]
    field = cls.__pydantic_fields__.get(name)  # pyrefly: ignore[missing-attribute]
    if field is None:
        return None
    annotation = field.annotation
    while isinstance(annotation, typing.TypeAliasType):
        annotation = annotation.__value__
    if typing.get_origin(annotation) is not Literal or len(typing.get_args(annotation)) != 1:
        return None
    (value,) = typing.get_args(annotation)
    value = value.value if isinstance(value, enum.Enum) else value
    if type(value) not in _TAG_TYPES:
        raise TypeError(f"{where}: discriminator values must be str, int or bool")
    stored = next((marker.name for marker in field.metadata if isinstance(marker, StoredName)), None)
    return stored or name, value


# ---- the model class -----------------------------------------------------------------------------


if TYPE_CHECKING:
    # Type checkers see pydantic's own metaclass: pydantic's mypy plugin turns its
    # `dataclass_transform` off and types the model itself (fields inherited from plain pydantic
    # bases included), which it does for no other metaclass (#638), and every other checker applies
    # its `dataclass_transform` to the classes it builds. A metaclass derived from it would have to
    # repeat that `dataclass_transform` (checkers apply a metaclass's only to the classes built by
    # that very metaclass), which the plugin would not turn off.
    _Metaclass = ModelMetaclass
else:
    _Metaclass = _ModelMetaclass


class PydanticModel(BaseModel, _Persistence, metaclass=_Metaclass):
    """A pydantic model whose documents bsonic stores in a collection.

    It is a real pydantic model (validation, ``model_dump()``, JSON schema, FastAPI) and has the
    persistence of :class:`bsonic.Model`: ``Model.create(client, ...)``, ``Model.get(client, id)``,
    ``Model.find(client, ...)``, and ``save()``, ``delete()``, ``update()``, ``refresh()``,
    ``increment()``, ``decrement()`` and ``add()`` on instances that a repository read or wrote.
    Its class keywords are those of :class:`bsonic.Model`. Fields take bsonic's options as
    ``Annotated`` markers (:class:`bsonic.Unique`, :class:`bsonic.StoredName`, ...), and indexes
    are class attributes, annotated ``ClassVar`` for pydantic's mypy plugin, which refuses a pydantic
    model's class attribute without an annotation
    (``by_city: ClassVar[bsonic.Index] = bsonic.Index("address.city")``).

    Every model has an id, stored as ``_id``: the field ``id``, a new :class:`bsonic.ObjectId` for
    each new instance, unless the model redeclares it (``id: Annotated[str, bsonic.Id()]``) or
    marks another field the id (``sku: Annotated[str, bsonic.Id()]``), which leaves the model no
    field ``id``.
    Assignments are validated (``validate_assignment=True``), and model validators run again
    before every write. At runtime ``Customer.name`` is the field's path; type checkers see the
    field's type there, and ``bsonic.attr(Customer.name)`` types it as a path.

    Example::

        class Customer(bsonic.PydanticModel, collection="customers"):
            email: Annotated[str, bsonic.Unique()]
            name: str = Field(min_length=1)
            created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
            version: Annotated[str | None, bsonic.Version()] = None
    """

    # bsonic's state of an instance (the undeclared keys, the stored document, the repository):
    # slots, out of `__dict__`, whose other keys pydantic's validated assignments move into
    # `__pydantic_extra__` on an `extra="allow"` model.
    __slots__ = _MODEL_SLOTS

    model_config = ConfigDict(ignored_types=(Index, ShardKey), validate_assignment=True)

    if TYPE_CHECKING:
        # Type checkers see `Any`, so that a model can redeclare the id with a type of its own, as
        # for `bsonic.Model` (models.py).
        id: Any = Field(default_factory=ObjectId)
    else:
        id: Annotated[ObjectId, Id()] = Field(default_factory=ObjectId)

        # Out of type checkers' sight, which keep the constructor they derive from the fields.
        def __init__(self, /, **data: Any) -> None:
            # pydantic's `BaseModel.__init__` (the same in 2.11 to 2.14), which also starts the state
            # of a write, as `bsonic.Model`'s `__init__` does: no write whose outcome is unknown,
            # not read. Empty, the slots would raise and catch an `AttributeError` on each read
            # (about 0.3 µs; a write reads them several times). Instances that pydantic's
            # validator builds otherwise (`model_validate()`) get them on their first write
            # (`models._fill`).
            __tracebackhide__ = True
            object.__setattr__(self, "_bsonic_unresolved", None)
            object.__setattr__(self, "_bsonic_read", None)
            validated_self = self.__pydantic_validator__.validate_python(data, self_instance=self)
            if self is not validated_self:
                warnings.warn(
                    "A custom validator is returning a value other than `self`.\n"
                    "Returning anything other than `self` from a top level model validator isn't supported when "
                    "validating via `__init__`.\n"
                    "See the `model_validator` docs (https://docs.pydantic.dev/latest/concepts/validators/"
                    "#model-validators) for more details.",
                    stacklevel=2,
                )

        # pydantic's mark of its own `__init__`: `model_validate()` and nested models skip it.
        __init__.__pydantic_base_init__ = True

    def __setattr__(self, name: str, value: Any) -> None:
        if value is None and (shown := _refuses_none(type(self)).get(name)) is not None:
            raise _none_refused(type(self), name, shown)
        token = _ASSIGNING.set(type(self))
        try:
            super().__setattr__(name, value)
        finally:
            _ASSIGNING.reset(token)

    @model_validator(mode="before")
    @classmethod
    def _refuse_stored_input(cls, data: Any, info: ValidationInfo) -> Any:
        # Input of `model_validate()`, `model_validate_json()`, the constructor and nested models
        # (a request body): the stored key of the id, and the fields bsonic sets, are not input. A
        # stored document has `from_document()`; bsonic's own reads and refills validate without
        # this check (`_trusted_validator`).
        # What bsonic read or wrote comes with its context (_TRUSTED), and an assignment to an
        # instance of the class (its whole state, the fields bsonic set included) is code.
        if info.context is _TRUSTED or _ASSIGNING.get() is cls:
            return data
        attributes = type(data) is not dict and not isinstance(data, collections.abc.Mapping)
        # An instance of a bsonic model is code (what bsonic set, or code did); another object is
        # input that `from_attributes` reads as it reads a dict (a request body validated into a
        # model with extra="allow", a dataclass).
        if attributes and isinstance(data, _Persistence | str | bytes | bytearray):
            return data
        if not attributes and "_id" in data and not _takes_input_key(cls, "_id"):
            try:
                # The key that validation reads the id from: its alias, unless the model takes names too.
                field = next(iter(_infos(cls, is_model=True)))
                name = _input_keys(cls).get(field, field)
            except Exception:  # noqa: BLE001 - a model that is being refused anyway
                name = "id"
            raise PydanticCustomError(
                "stored_id",
                "the key '_id' is the stored name of the id, not an input key: use `{field}` (the field's "
                "name), or `{model}.from_document()` for a stored document",
                {"field": name, "model": cls.__name__},
            )
        # The class's own dict, read once for both lists of input keys below (each lookup through
        # `_automatic_inputs()` and `type.__getattribute__` cost every constructor ~50 ns).
        own = type.__getattribute__(cls, "__dict__")
        automatic = own.get("__bsonic_automatic_inputs__")
        if automatic is None:
            automatic = _automatic_inputs(cls)
        for key, path, name in automatic:
            # A key of a mapping, the usual case, is a lookup; a path or an attribute is a walk.
            given = (
                key in data and data[key] is not None
                if path is None and not attributes
                else _given(data, key, path, attributes=attributes) is not None
            )
            if given:
                raise PydanticCustomError(
                    "automatic_field",
                    "`{key}` is not input: bsonic sets {model}.{name} when it writes the document. Leave it out "
                    "(None is taken); an import or a migration sets it in code, on the instance "
                    "(instance.{name} = value) before its put(), or reads stored documents with "
                    "`{model}.from_document()`",
                    {"key": key, "model": cls.__name__, "name": name},
                )
        if attributes:  # (None in a field that refuses it is refused by the write)
            return data
        # None given to a field stored by a codec whose type takes none (its own schema may).
        # The field's name counts where no alias is given: a call may validate by name (by_name=True).
        for keys, by_name_keys, name, shown in own.get("__bsonic_none_inputs__", ()):
            given = [key for key in keys if key in data]
            if not given:
                given = [key for key in by_name_keys if key in data]
            if any(data[key] is None for key in given):
                raise PydanticCustomError("none_refused", "{field}: " + NONE_REFUSED, {"field": name, "type": shown})
        return data

    def __init_subclass__(
        cls,
        *,
        collection: str | None = None,
        database: str | None = None,
        abstract: bool = False,
        entity: str | None = None,
        type_attribute: str | None = None,
        undeclared: Literal["keep", "forbid"] | None = None,
        on_decode_error: DecodeErrorPolicy | None = None,
        validate_reads: bool | None = None,
        change_stream_images: bool | None = None,
        repository: type[Repository[Any]] | None = None,
        store_none: bool | None = None,
        view_on: type[_Persistence] | None = None,
        pipeline: RawPipeline | Callable[[Aggregation[dict[str, Any]]], Aggregation[Any]] | None = None,
        timeseries: TimeSeries | None = None,
        **kwargs: Any,
    ) -> None:
        # The class keywords that are not pydantic's configuration (ConfigDict) come here.
        bases = [base for base in cls.__bases__ if issubclass(base, PydanticModel)]
        options = resolve_options(
            cls.__name__,
            [type.__getattribute__(base, "__bsonic_options__") for base in bases],
            is_model=True,
            base="bsonic.PydanticModel",
            abstract=abstract,
            collection=collection,
            database=database,
            entity=entity,
            type_attribute=type_attribute,
            undeclared=undeclared,
            on_decode_error=on_decode_error,
            validate_reads=validate_reads,
            change_stream_images=change_stream_images,
            repository=repository,
            store_none=store_none,
            view_on=view_on,
            pipeline=pipeline,
            timeseries=timeseries,
        )
        check_concrete_bases(cls.__name__, bases)
        if repository is not None:
            check_repository_model(cls, repository)
        type.__setattr__(cls, "__bsonic_options__", options)
        super().__init_subclass__(**kwargs)

    @classmethod
    @override
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        # Pydantic has collected the fields: paths answer class access again, also in the hooks
        # of subclasses.
        _BUILDING.set(False)
        super().__pydantic_init_subclass__(**kwargs)
        _drop_default_id(cls)
        _install(cls)
        model_created(cls)  # the delete rules of references are found again (bsonic._delete_rules)

    @classmethod
    @override
    def model_rebuild(
        cls,
        *,
        force: bool = False,
        raise_errors: bool = True,
        _parent_namespace_depth: int = 2,
        _types_namespace: MappingNamespace | None = None,
    ) -> bool | None:
        """Pydantic's ``model_rebuild()``, which also completes what bsonic declares of the fields.

        A class whose annotations name classes defined later is incomplete when it is created,
        and pydantic completes it here, explicitly or on its first use: bsonic then declares its
        unions of references (``Ref[A] | Ref[B]``) and its plain datetimes as they are validated
        (``AwareDatetime``), and has pydantic build the validator from them, before any instance
        is made.
        """
        complete = cls.__pydantic_complete__
        token = _REBUILDING.set(_REBUILDING.get() | {cls})
        try:
            built = super().model_rebuild(
                force=force,
                raise_errors=raise_errors,
                # The caller's frame is one further away from pydantic's method.
                _parent_namespace_depth=_parent_namespace_depth + 1 if _parent_namespace_depth > 0 else 0,
                _types_namespace=_types_namespace,
            )
        finally:
            _REBUILDING.reset(token)
        if not complete and cls.__pydantic_complete__ and "__bsonic_plan__" in type.__getattribute__(cls, "__dict__"):
            _require_aware_datetimes(cls)  # rebuilds the class when it changes a field
        return built

    @classmethod
    @override
    def __get_pydantic_core_schema__(cls, source: type[BaseModel], handler: GetCoreSchemaHandler, /) -> CoreSchema:
        # The schema of the class in another one (a TypeAdapter, a FastAPI body): pydantic builds
        # an incomplete class's from its annotations as declared, so the class is completed first.
        if (
            not cls.__pydantic_complete__
            and cls not in _REBUILDING.get()
            and "__bsonic_plan__" in type.__getattribute__(cls, "__dict__")
        ):
            cls.model_rebuild(raise_errors=False, _parent_namespace_depth=0)  # names it cannot resolve stay so
        return handler(source)

    def to_document(self) -> dict[str, Any]:
        """The document as bsonic stores it: stored names, and values as stored (see :meth:`bsonic.Model.to_document`).

        Raises:
            InvalidDocumentError: A value is not of its field's type.
        """
        schema = schema_of(type(self))
        return _core.encode_model(schema.plan, self, stored_values(schema, self)).decode()

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Self:
        """An instance of a stored document (the inverse of :meth:`to_document`), unbound.

        Its keys are checked at every level as :meth:`bsonic.Model.from_document` checks them.

        Raises:
            InvalidDocumentError: A key is empty, starts with ``$`` or contains ``.``.
            DocumentDecodeError: The document does not fit the model (``@bsonic.upgrade``
                methods get a chance to upgrade it first).
        """
        return _decode(cls, schema_of(cls), _core.encode(document, strict=True))

    if not TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            # Called only for names the instance does not have (pydantic's private attributes).
            if name == "id":
                _hidden_id(type(self))
            return super().__getattr__(name)

    @override
    def __copy__(self) -> Self:
        clone = super().__copy__()
        for name in _MODEL_SLOTS:
            value = _get(self, name)
            if value is not MISSING:
                object.__setattr__(clone, name, value)
        return clone

    @override
    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        memo = {} if memo is None else memo
        clone = super().__deepcopy__(memo)
        for name in _MODEL_SLOTS:
            value = _get(self, name)
            if value is not MISSING:
                # The repository (a client) is shared, as native models share it.
                object.__setattr__(clone, name, value if name == "_bsonic_repo" else _copy.deepcopy(value, memo))
        return clone

    @override
    def __getstate__(self) -> dict[Any, Any]:
        # The repository (a client) stays behind: an unpickled instance is unbound.
        state = super().__getstate__()
        for name in _MODEL_SLOTS:
            value = _get(self, name)
            if value is not MISSING and name != "_bsonic_repo":
                state[name] = value
        return state

    @override
    def __setstate__(self, state: dict[Any, Any]) -> None:
        super().__setstate__(state)
        for name in _MODEL_SLOTS:
            if name in state:
                object.__setattr__(self, name, state[name])


#: Names of the model API (methods and properties of ``PydanticModel``), which fields cannot take.
#: Pydantic's own names (``model_*``) are pydantic's to protect.
_MODEL_API: Final = frozenset(
    name for klass in (PydanticModel, _Persistence) for name in vars(klass) if not name.startswith(("_", "model_"))
)

type.__setattr__(PydanticModel, "__bsonic_options__", ModelOptions(is_model=True, abstract=True))
type.__setattr__(PydanticModel, "__bsonic_infos__", _infos(PydanticModel, is_model=True))
type.__setattr__(PydanticModel, "__bsonic_paths__", {"id": _FieldPath(PydanticModel, "id", "_id")})
type.__setattr__(PydanticModel, "id", PydanticModel.__bsonic_paths__["id"])  # pyrefly: ignore[missing-attribute]
type.__setattr__(PydanticModel, "__bsonic_schema__", None)
type.__setattr__(PydanticModel, "__bsonic_plan__", _core.DocumentPlan(PydanticModel, "PydanticModel"))
