"""References between models: :class:`bsonic.Ref` fields, and fetching the references of many instances at once.

A field annotated ``Attr[bsonic.Ref[Customer]]`` stores the id of a ``Customer`` document, in the
exact type of ``Customer``'s id, and holds a :class:`~bsonic.Ref`: ``order.customer.id`` is the
id, and ``await order.customer.fetch()`` reads the customer. Nothing is fetched implicitly:
:func:`fetch_refs` resolves the references of many instances with one read per model.

Example::

    class Customer(bsonic.Model, collection="customers"):
        name: Attr[str]


    class Order(bsonic.Model, collection="orders"):
        customer: Attr[bsonic.Ref[Customer]]


    order = await Order.create(client, customer=ada)  # an instance, or its id
    customer = await order.customer.fetch()  # Customer | None

    orders = await Order.find(client).all()
    customers = await bsonic.fetch_refs(orders, Order.customer)  # one read
    orders[0].customer.value  # what the fetch found, without I/O
"""

from __future__ import annotations

import decimal
import functools
import operator
import types
import typing
from typing import TYPE_CHECKING, Any, Final, overload

from bsonic._core import Ref
from bsonic.errors import RefNotFetchedError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from bsonic import _joins
    from bsonic.aggregation import _RefPath
    from bsonic.client import Client
    from bsonic.expressions import Path
    from bsonic.models import _Persistence
    from bsonic.repository import Repository
    from bsonic.session import Session

__all__ = ["Ref", "UnsavedRefWarning", "fetch_refs"]


class UnsavedRefWarning(UserWarning):
    """The warning of a write that leaves a fetched referenced instance with unsaved changes.

    Given by writes of a client made with ``unsaved_refs="warn"`` (``"raise"`` refuses them with a
    :class:`~bsonic.ValidationError` instead): saving the holder writes it alone, never what its
    references point to.
    """


# ---- what the native Ref calls --------------------------------------------------------------


def _parts(target: Any, id: Any) -> tuple[type, Any, Any, tuple[Any] | None]:
    """What ``Ref(target)`` or ``Ref(model, id)`` holds: ``(model, id, source, (value,) or None)``.

    Raises:
        TypeError: ``target`` is not a model instance, or ``model`` not a model class with a collection.
        ValueError: The id is not of the type of the model's id.
    """
    from bsonic._schema import Invalid, target_id
    from bsonic.attributes import MISSING
    from bsonic.models import _get, _Persistence

    if id is None:
        if isinstance(target, type):
            raise TypeError(f"Ref({target.__name__}, id) takes the id of the document it refers to")
        if not isinstance(target, _Persistence):
            raise TypeError(
                f"Ref() takes a model instance (Ref(ada)), or a model and an id (Ref(Customer, id)), got "
                f"{type(target).__name__}"
            )
        model = type(target)
        _check_target(model)
        name, _ = target_id(model)
        repository = _get(target, "_bsonic_repo")
        source = None if repository is MISSING else repository
        return model, getattr(target, name), source, (target,)
    if not isinstance(target, type) or not issubclass(target, _Persistence):
        raise TypeError(
            f"Ref(model, id) takes a model class first (Ref(Customer, id)), got {type(target).__name__}; a model "
            "instance alone is Ref(ada)"
        )
    _check_target(target)
    spec = target_id(target)[1]
    try:
        checked = spec.check(id)
    except (ValueError, Invalid):
        raise ValueError(
            f"Ref({target.__name__}, id): the id of {target.__name__} is {spec.name}, got {type(id).__name__}"
        ) from None
    return target, checked, None, None


def _check_target(model: type) -> None:
    options = type.__getattribute__(model, "__bsonic_options__")
    if options.collection is None:
        raise TypeError(f"{model.__name__} has no collection, so a reference cannot point to its documents")


def _not_fetched(model: type) -> RefNotFetchedError:
    return RefNotFetchedError(
        f"this reference to {model.__name__} was not fetched, and reading its value never reads the database: "
        "`await ref.fetch()` first, or `await bsonic.fetch_refs(instances, Model.field)` for many"
    )


#: Where the moving guide shows references that are not the instances they point to.
_REFERENCES_GUIDE: Final = "bsonic guide moving-from-another-odm#references-that-loaded-themselves"


def _of_target(ref: Ref[Any], name: str) -> tuple[str, type] | None:
    """What ``name`` is on the model a reference points to (``"a field"``, ``"an attribute"``) and of which class.

    The class of what a fetch found first (a subclass of the target declares more fields), then the
    target's.
    """
    classes: list[type] = []
    if ref.fetched and ref.value is not None:
        classes.append(type(ref.value))
    classes.append(ref.model)
    for cls in classes:
        infos = getattr(cls, "__bsonic_infos__", None)
        if isinstance(infos, dict) and name in infos:
            return "a field", cls
    for cls in classes:
        if hasattr(cls, name):
            return "an attribute", cls
    return None


def _through(ref: Ref[Any], name: str, of: tuple[str, type], doing: str) -> str:
    """The message of ``doing`` the target's ``name`` (``of``: what it is, of which class) through a reference."""
    model = ref.model.__name__
    what, cls = of
    start = (
        f"Ref[{model}] has no attribute {name!r}: {name} is {what} of {cls.__name__}, and a reference holds only its id"
    )
    if not ref.fetched:
        return (
            f"{start} (ref.id): {doing} ref.value.{name} once the reference is fetched (fetch() on the query "
            f"that reads it, or await ref.fetch()) ({_REFERENCES_GUIDE})"
        )
    if ref.value is None:
        return f"{start} (ref.id), and its fetch found no document of {model} with that id (ref.value is None)"
    return f"{start} and what its fetch found: {doing} ref.value.{name}"


def _attribute(ref: Ref[Any], name: str) -> Any:
    """``ref.name`` of a name that is not the reference's own: ``Ref.__getattr__``, which Python calls only then.

    Raises:
        AttributeError: Always; naming ``ref.value.name`` when the target has such a field or attribute.
    """
    if name.startswith("_"):  # what hasattr() probes: the plain message, at once
        raise AttributeError(f"'bsonic.Ref' object has no attribute {name!r}", name=name, obj=ref)
    if hasattr(Ref, name):  # its own, whose getter raised (ref.id of a target with a field named id)
        return object.__getattribute__(ref, name)
    of = _of_target(ref, name)
    if of is None:
        raise AttributeError(f"'bsonic.Ref' object has no attribute {name!r}", name=name, obj=ref)
    raise AttributeError(_through(ref, name, of, "read"), name=name, obj=ref)


def _refuse_assignment(ref: Ref[Any], name: str, doing: str) -> AttributeError:
    """The error of ``ref.name = value`` (``doing``: ``"set"``) or ``del ref.name`` (``"delete"``)."""
    if hasattr(Ref, name):
        return AttributeError(f"attribute {name!r} of 'bsonic.Ref' objects is not writable", name=name, obj=ref)
    of = None if name.startswith("_") else _of_target(ref, name)
    if of is None:
        return AttributeError(
            f"'bsonic.Ref' object has no attribute {name!r}, and a reference is immutable", name=name, obj=ref
        )
    return AttributeError(_through(ref, name, of, doing), name=name, obj=ref)


def _set_attribute(ref: Ref[Any], name: str, value: object) -> None:
    """``Ref.__setattr__``: a reference is immutable."""
    raise _refuse_assignment(ref, name, "set")


def _delete_attribute(ref: Ref[Any], name: str) -> None:
    """``Ref.__delattr__``: a reference is immutable."""
    raise _refuse_assignment(ref, name, "delete")


# Python's own hooks, set on the native class, rather than PyO3's: a `__getattr__` of PyO3 wraps every
# attribute read in its trampoline (+30 ns for `ref.model`), where Python's only looks the hook up
# (+5 ns), and calls it only when a read fails. Assignments always fail: a reference is immutable.
type.__setattr__(Ref, "__getattr__", _attribute)
type.__setattr__(Ref, "__setattr__", _set_attribute)
type.__setattr__(Ref, "__delattr__", _delete_attribute)


def _repository[M: _Persistence](
    model: type[M], client: Client | Session | None, source: Any, call: str
) -> Repository[M]:
    """Where a fetch of ``model`` reads: the client passed, else what ``source`` read through, else the current client.

    Raises:
        TypeError: ``client`` is not a client or a session, or there is none to use.
    """
    from bsonic.client import Client
    from bsonic.client import _current as _current_client
    from bsonic.models import _SET_CLIENT
    from bsonic.session import Session

    if client is not None:
        if not isinstance(client, (Client, Session)):
            raise TypeError(f"{call} takes a bsonic.Client (or a bsonic.Session), got {type(client).__name__}")
        return client.model(model)
    if source is not None:
        session = source.session
        if session is not None and not session.ended:
            return session.model(model)
        return source.client.model(model)
    current = _current_client()
    if current is None:
        raise TypeError(
            f"{call} needs a client: pass one, or read the instances that hold the references through one (their "
            f"references fetch through it), or {_SET_CLIENT}"
        )
    return current.model(model)


async def _fetch(ref: Ref[Any], client: Client | Session | None) -> Any:
    """``ref.fetch(client)``: reads the referenced document, and keeps it as the reference's value."""
    repository = _repository(ref.model, client, ref._source, "Ref.fetch()")
    found = await repository.get(ref.key)
    ref._set_value(found)
    return found


def _pydantic_schema(source: Any, handler: Any) -> Any:
    """The pydantic core schema of ``Ref[Model]`` (its ``__get_pydantic_core_schema__``).

    Values are references, instances of the model or its ids, which bsonic checks as it checks a
    native model's field. JSON (``model_dump(mode="json")``, FastAPI's bodies and responses) and
    JSON schemas have the id as the model's id has it: an ``ObjectId``'s 24 hexadecimal digits, a
    ``str``, an ``int``.
    """
    from pydantic_core import core_schema

    arguments = typing.get_args(source)
    if len(arguments) != 1:
        raise TypeError("Ref takes the model it refers to: Ref[Customer]")
    (target,) = arguments
    spec: list[Any] = []

    def check(value: Any) -> Any:
        if not spec:  # resolved on first use: the model may not be complete when pydantic builds the schema
            from bsonic._schema import resolve_type

            spec.append(resolve_type(source, f"Ref[{target.__name__}]"))
        return spec[0].check(value)

    try:
        id_schema = handler.generate_schema(_id_annotation(target))
    except Exception:  # noqa: BLE001 - an id pydantic has no schema of (an embedded bsonic.Document): any value
        id_schema = core_schema.any_schema()
    validator = core_schema.no_info_plain_validator_function(check)
    return core_schema.json_or_python_schema(
        json_schema=core_schema.chain_schema([id_schema, validator]),
        python_schema=validator,
        serialization=core_schema.plain_serializer_function_ser_schema(_id_of, return_schema=id_schema),
    )


class RefUnion:
    """Pydantic validates a union of references (``Ref[Post] | Ref[Photo]``) as one value with this mark.

    Pydantic would validate each member alone, taking an id as the first member's, and dump the id
    alone: with the mark, it validates the union as a native model's field does (a reference, an
    instance, or ``{"model": name, "id": id}``; never an id alone) and dumps ``{"model": name, "id":
    id}``, in JSON with the id as its model's id has it (ADR 0056).

    bsonic puts the mark on the fields of a :class:`bsonic.PydanticModel` itself. A plain pydantic
    model that a model embeds is not bsonic's to change: its unions of references take the mark in
    their annotation, which validates them the same way wherever the class is used::

        class Pin(pydantic.BaseModel):
            target: Annotated[bsonic.Ref[Post] | bsonic.Ref[Photo], bsonic.RefUnion()]
            also: list[Annotated[bsonic.Ref[Post] | bsonic.Ref[Photo], bsonic.RefUnion()]] = []

    Raises:
        TypeError: When pydantic builds the schema of a class whose marked annotation is not a union
            of two or more ``Ref[...]`` (and ``None``, which it may hold).
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "RefUnion()"

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        union = _aliased(source)
        arguments = typing.get_args(union) if typing.get_origin(union) in _UNIONS else ()
        members = [argument for argument in arguments if argument is not type(None)]
        if len(members) < 2 or not all(typing.get_origin(member) is Ref for member in members):
            raise TypeError(
                f"RefUnion() marks a union of references (Ref[A] | Ref[B]), not {_named(source)}: "
                "put it on the union alone (Annotated[Ref[A] | Ref[B], bsonic.RefUnion()])"
            )
        if len(members) != len(arguments):  # Annotated[Ref[A] | Ref[B] | None, RefUnion()]
            source = functools.reduce(operator.or_, members)
            return core_schema.nullable_schema(self.__get_pydantic_core_schema__(source, handler))
        source = union
        targets = [typing.get_args(member)[0] for member in members]
        spec: list[Any] = []

        def check(value: Any) -> Any:
            if not spec:  # resolved on first use: a model may not be complete when pydantic builds the schema
                from bsonic._schema import resolve_type

                spec.append(resolve_type(source, " | ".join(f"Ref[{target.__name__}]" for target in targets)))
            return spec[0].check(value)

        def id_schema(target: Any) -> Any:
            try:
                return handler.generate_schema(_id_annotation(target))
            except Exception:  # noqa: BLE001 - an id pydantic has no schema of: any value
                return core_schema.any_schema()

        from bsonic._schema import ref_name

        names = [ref_name(target) for target in targets]
        ids = [id_schema(target) for target in targets]
        stored = core_schema.typed_dict_schema(
            {
                "model": core_schema.typed_dict_field(core_schema.literal_schema(names)),
                "id": core_schema.typed_dict_field(core_schema.union_schema(ids)),
            }
        )
        # JSON reads the id by the model the document names: a union of the ids would take the
        # first member's that accepts it (a str id of 24 hex digits as an ObjectId). The JSON
        # schema stays the one of `stored`.
        named = core_schema.tagged_union_schema(
            {
                name: core_schema.typed_dict_schema(
                    {
                        "model": core_schema.typed_dict_field(core_schema.literal_schema([name])),
                        "id": core_schema.typed_dict_field(id_),
                    }
                )
                for name, id_ in zip(names, ids, strict=True)
            },
            discriminator="model",
            custom_error_type="ref_union",
            custom_error_message=(
                'a reference to one of several models is {"model": name, "id": id}, the name one of '
                + ", ".join(repr(name) for name in names)
            ),
            metadata={"pydantic_js_functions": [lambda _schema, handler: handler(stored)]},
        )
        # What `dump` returns has the id as JSON has it already: a union of the ids would dump it
        # with the first member's serializer (an int id as an ObjectId's text).
        dumped = core_schema.typed_dict_schema(
            {
                "model": core_schema.typed_dict_field(core_schema.literal_schema(names)),
                "id": core_schema.typed_dict_field(
                    core_schema.union_schema(ids, serialization=core_schema.plain_serializer_function_ser_schema(_same))
                ),
            }
        )
        adapters: dict[type, Any] = {}

        def dump(ref: Any, info: Any) -> Any:
            if not isinstance(ref, Ref):
                return ref
            key = ref.key
            if info.mode_is_json():
                adapter = adapters.get(ref.model)
                if adapter is None:
                    from pydantic import TypeAdapter

                    adapter = adapters[ref.model] = TypeAdapter(_id_annotation(ref.model))
                key = adapter.dump_python(key, mode="json")
            return {"model": ref_name(ref.model), "id": key}

        validator = core_schema.no_info_plain_validator_function(check)
        return core_schema.json_or_python_schema(
            json_schema=core_schema.chain_schema([named, validator]),
            python_schema=validator,
            serialization=core_schema.plain_serializer_function_ser_schema(dump, info_arg=True, return_schema=dumped),
        )


def _same(value: Any) -> Any:
    return value


#: The modules whose generic classes :func:`ref_union` marks the elements of (``origin[elements]``
#: gives the container again): lists, sets, tuples, dicts, ``OrderedDict``, ``deque``, ``Sequence``,
#: ``Mapping``, ``Iterable``, ...
_CONTAINER_MODULES: Final = ("builtins", "collections", "collections.abc")


def ref_union(annotation: Any, *, _expanding: frozenset[Any] = frozenset()) -> Any:
    """``annotation`` with each union of references in it marked :class:`RefUnion`.

    In ``| None``, ``Annotated`` (its metadata kept, after the mark), and the generic classes of
    ``builtins``, ``collections`` and ``collections.abc`` (lists, sets, tuples, dicts, ``OrderedDict``,
    ``Sequence``, ``Mapping``, ``Iterable``, ...) too; other annotations are returned as they are.
    """
    if isinstance(annotation, typing.TypeAliasType):  # type Target = Ref[A] | Ref[B]
        if annotation in _expanding:  # an alias that names itself (bsonic.JsonValue): as it is
            return annotation
        expanded = ref_union(annotation.__value__, _expanding=_expanding | {annotation})
        return annotation if expanded is annotation.__value__ else expanded
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if not arguments:
        return annotation
    if origin is typing.Union or origin is types.UnionType:
        members = [argument for argument in arguments if argument is not type(None)]
        if len(members) > 1 and all(typing.get_origin(member) is Ref for member in members):
            marked = typing.Annotated[functools.reduce(operator.or_, members), RefUnion()]  # pyrefly: ignore[invalid-annotation]
            return marked | None if len(members) != len(arguments) else marked
        if len(members) > 1 and all(typing.get_origin(_bare(member)) is Ref for member in members):
            shown = " | ".join(_shown(member) for member in members)
            raise TypeError(
                f"{shown}: a union of references is validated as one value, so a member takes no Annotated metadata "
                f"of its own: put it on the whole union (Annotated[{shown}, ...])"
            )
    if origin is typing.Annotated:
        metadata = annotation.__metadata__
        if any(isinstance(item, RefUnion) for item in metadata):
            return annotation  # marked already
        inner = ref_union(arguments[0], _expanding=_expanding)
        if inner is arguments[0]:
            return annotation
        return typing.Annotated[(inner, *metadata)]  # pyrefly: ignore[invalid-annotation]
    changed = tuple(ref_union(argument, _expanding=_expanding) for argument in arguments)
    if all(new is old for new, old in zip(changed, arguments, strict=True)):
        return annotation
    if origin is typing.Union or origin is types.UnionType:
        return functools.reduce(operator.or_, changed)
    if isinstance(origin, type) and origin.__module__ in _CONTAINER_MODULES:
        return typing.cast("Any", origin)[changed]
    return annotation


_UNIONS: Final = (typing.Union, types.UnionType)


def _aliased(annotation: Any) -> Any:
    """``annotation``, or what a ``type`` statement names (``type Target = Ref[A] | Ref[B]``)."""
    while isinstance(annotation, typing.TypeAliasType):
        annotation = annotation.__value__
    return annotation


def _bare(annotation: Any) -> Any:
    """``annotation`` without its ``Annotated`` metadata."""
    while typing.get_origin(annotation) is typing.Annotated:
        annotation = typing.get_args(annotation)[0]
    return annotation


def _shown(member: Any) -> str:
    """``Ref[Post]`` of a member of a union of references, as its model's name shows it."""
    target = typing.get_args(_bare(member))[0]
    return f"Ref[{getattr(target, '__name__', target)}]"


def _named(annotation: Any) -> str:
    """An annotation as messages show it: ``Ref[Post] | None``, ``list[int]``."""
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin in _UNIONS:
        return " | ".join(_named(argument) for argument in arguments)
    if origin is typing.Annotated:
        return f"Annotated[{_named(arguments[0])}, ...]"
    if annotation is type(None):
        return "None"
    if origin is not None and arguments:
        name = getattr(origin, "__name__", None) or repr(origin)
        return f"{name}[{', '.join(_named(argument) for argument in arguments)}]"
    return getattr(annotation, "__name__", None) or repr(annotation)


def _id_of(ref: Any) -> Any:
    return ref.key if isinstance(ref, Ref) else ref


def _id_annotation(target: Any) -> Any:
    """The annotation of the id of the model ``target`` (``ObjectId`` for bsonic's default)."""
    from bsonic._schema import _own_hints, _unwrap_attr, is_pydantic

    if not isinstance(target, type):
        raise TypeError(f"Ref[{target!r}]: a reference points to a model")
    if is_pydantic(target):
        from bsonic._pydantic import id_annotation

        return id_annotation(target)
    infos = type.__getattribute__(target, "__bsonic_infos__")
    name, declared = next(iter(infos.items()))
    return _unwrap_attr(_own_hints(declared.owner, (name,))[name])


# ---- references to instances that were never written ---------------------------------------


def is_bound(instance: Any) -> bool:
    """Whether a repository read or wrote the instance (it has a stored document)."""
    from bsonic.attributes import MISSING
    from bsonic.models import _get

    for slot in ("_bsonic_repo", "_bsonic_raw"):
        held = _get(instance, slot)
        if held is not MISSING and held is not None:
            return True
    return False


def find_unwritten(
    value: Any,
    path: str,
    queued: Any,
    found: list[tuple[str, Any]],
    unsaved: list[tuple[str, Any, frozenset[str]]] | None = None,
    writing: Any = None,
) -> None:
    """Adds to ``found`` the references in ``value`` that hold an instance never written, as ``(path, instance)``.

    References, in lists, sets, tuples, dicts and the embedded documents that have some, are
    looked at; a reference built from an id holds no instance and is never checked. An instance
    in ``queued`` (ids of the instances a batch or transaction writes) counts as written, and so
    does ``writing``, the instance whose write is checked (a reference to itself: that write
    stores it). With ``unsaved`` (a client's ``unsaved_refs``), the references that hold an
    instance read or written whose fields changed since (not a ``queued`` one) are added to it,
    with the fields.
    """
    from bsonic.models import _Persistence

    kind = type(value)
    if kind is Ref:
        if value.fetched:
            held = value.value
            # `queued` is asked last, and only when the answer counts: a batch builds its set of ids
            # on the first question, which a batch of documents that refer to stored instances
            # (without `unsaved_refs`) never needs.
            if held is not writing and isinstance(held, _Persistence):
                if not is_bound(held):
                    if queued is None or id(held) not in queued:
                        found.append((path, held))
                elif unsaved is not None and (queued is None or id(held) not in queued):
                    fields = _changed(held)
                    if fields:
                        unsaved.append((path, held, fields))
    elif kind in (list, tuple, set, frozenset):
        for position, item in enumerate(value):
            find_unwritten(item, f"{path}[{position}]", queued, found, unsaved, writing)
    elif kind is dict:
        for key, item in value.items():
            find_unwritten(item, f"{path}[{key!r}]", queued, found, unsaved, writing)
    elif not isinstance(value, _Persistence):
        schema = type.__getattribute__(kind, "__dict__").get("__bsonic_schema__")
        if schema is not None:
            for name in schema.refs:
                find_unwritten(getattr(value, name, None), f"{path}.{name}", queued, found, unsaved, writing)


def _changed(instance: Any) -> frozenset[str]:
    """``bsonic.changed(instance)`` of an instance that holds its stored document, else nothing.

    An instance deleted since it was read holds none (a save of it would create it again), and one
    read with ``read_only()`` keeps no copy to compare with: neither is reported.
    """
    from bsonic.attributes import MISSING
    from bsonic.models import _get
    from bsonic.repository import changed

    raw = _get(instance, "_bsonic_raw")
    if raw is MISSING or raw is None:
        return frozenset()
    try:
        return changed(instance)
    except ValueError:
        return frozenset()


def refuse_unwritten(model: type, found: list[tuple[str, Any]]) -> None:
    """Raises the :class:`~bsonic.ValidationError` for the references that ``find_unwritten`` found (none: returns)."""
    if not found:
        return
    from bsonic._schema import raise_invalid
    from bsonic.errors import FieldError

    raise_invalid(
        model,
        [
            FieldError(
                path,
                f"refers to an instance of {type(held).__name__} that was never written: create() it first (in a "
                "batch or a transaction, write it in the same one)",
            )
            for path, held in found
        ],
    )


def check_written(instance: Any, schema: Any, queued: Any = None, unsaved_refs: str | None = None) -> None:
    """Refuses the instance of a model that holds a reference to an instance that was never written.

    With ``unsaved_refs`` (the client's option), a reference that holds an instance read or
    written whose fields changed since, and that ``queued`` does not name (the instances the
    batch or transaction creates, puts or saves), is refused
    (``"raise"``) or warned of (``"warn"``, :class:`UnsavedRefWarning`) too. A reference to
    ``instance`` itself is neither: this write stores it.

    Raises:
        ValidationError: A reference holds an instance that no repository read or wrote, and
            that ``queued`` does not name; or (``unsaved_refs="raise"``) one with unsaved changes.
    """
    refs = schema.refs
    if not refs:
        return
    found: list[tuple[str, Any]] = []
    unsaved: list[tuple[str, Any, frozenset[str]]] | None = [] if unsaved_refs is not None else None
    for name in refs:
        find_unwritten(getattr(instance, name, None), name, queued, found, unsaved, instance)
    refuse_unwritten(type(instance), found)
    if unsaved:
        _refuse_unsaved(type(instance), unsaved, unsaved_refs)


def _refuse_unsaved(model: type, unsaved: list[tuple[str, Any, frozenset[str]]], how: str | None) -> None:
    """Raises (``how="raise"``) or warns of the references whose instances have unsaved changes."""
    from bsonic._schema import raise_invalid
    from bsonic.errors import FieldError

    def message(held: Any, fields: frozenset[str]) -> str:
        return (
            f"refers to an instance of {type(held).__name__} with unsaved changes ({', '.join(sorted(fields))}): "
            "save it first (in the same transaction when they must change together), or both in "
            "client.transaction() or a batch; saving this document writes it alone"
        )

    if how == "raise":
        raise_invalid(model, [FieldError(path, message(held, fields)) for path, held, fields in unsaved])
    import os
    import warnings

    from bsonic._schema import mask_keys

    # Shown at the application's call (save(), a transaction's end, ...): bsonic's own frames are skipped.
    package = os.path.dirname(os.path.abspath(__file__)) + os.sep
    for path, held, fields in unsaved:
        warnings.warn(
            f"{model.__name__}.{mask_keys(path)} {message(held, fields)}",
            UnsavedRefWarning,
            skip_file_prefixes=(package,),
        )


# ---- fetching many ----------------------------------------------------------------------------


@overload
async def fetch_refs[M](
    refs: Iterable[Ref[M] | None], /, *, client: Client | Session | None = None, through: Sequence[_RefPath] = ()
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs(
    refs: Iterable[Ref[Any] | None], /, *, client: Client | Session | None = None, through: Sequence[_RefPath] = ()
) -> dict[Ref[Any], Any]: ...
@overload
async def fetch_refs[A, B](
    instances: Iterable[object],
    path: Path[Ref[A] | Ref[B]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B], A | B]: ...
@overload
async def fetch_refs[A, B](
    instances: Iterable[object],
    path: Path[Ref[A] | Ref[B] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B], A | B]: ...
@overload
async def fetch_refs[A, B](
    instances: Iterable[object],
    path: Path[list[Ref[A] | Ref[B]]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B], A | B]: ...
@overload
async def fetch_refs[A, B, C](
    instances: Iterable[object],
    path: Path[Ref[A] | Ref[B] | Ref[C]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B] | Ref[C], A | B | C]: ...
@overload
async def fetch_refs[A, B, C](
    instances: Iterable[object],
    path: Path[Ref[A] | Ref[B] | Ref[C] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B] | Ref[C], A | B | C]: ...
@overload
async def fetch_refs[A, B, C](
    instances: Iterable[object],
    path: Path[list[Ref[A] | Ref[B] | Ref[C]]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[A] | Ref[B] | Ref[C], A | B | C]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[Ref[M]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[Ref[M] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[list[Ref[M]]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[list[Ref[M]] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[set[Ref[M]]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[tuple[Ref[M], ...]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[M](
    instances: Iterable[object],
    path: Path[set[Ref[M]] | None]
    | Path[tuple[Ref[M], ...] | None]
    | Path[frozenset[Ref[M]]]
    | Path[frozenset[Ref[M]] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[M], M]: ...
@overload
async def fetch_refs[R: Ref[Any]](
    instances: Iterable[object],
    path: Path[R],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[R, Any]: ...
@overload
async def fetch_refs[R: Ref[Any]](
    instances: Iterable[object],
    path: Path[R | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[R, Any]: ...
@overload
async def fetch_refs[R: Ref[Any]](
    instances: Iterable[object],
    path: Path[list[R]],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[R, Any]: ...
@overload
async def fetch_refs[R: Ref[Any]](
    instances: Iterable[object],
    path: Path[list[R] | None]
    | Path[tuple[R, ...]]
    | Path[tuple[R, ...] | None]
    | Path[set[R]]
    | Path[set[R] | None]
    | Path[frozenset[R]]
    | Path[frozenset[R] | None],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[R, Any]: ...
@overload
async def fetch_refs[R: Ref[Any] | None](
    instances: Iterable[object],
    path: Path[R],
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[Any], Any]: ...
async def fetch_refs(
    items: Iterable[Any],
    path: Path[Any] | None = None,
    /,
    *,
    client: Client | Session | None = None,
    through: Sequence[_RefPath] = (),
) -> dict[Ref[Any], Any]:
    """Fetches many references at once: one read for each model they point to, never one per reference.

    Pass the references (``fetch_refs([order.customer for order in orders])``), or instances and
    the field that holds them (``fetch_refs(orders, Order.customer)``; a field of references,
    optional ones, or lists, tuples and sets of them, ``fetch_refs(posts, Post.tags)``). Each
    reference keeps what was found as its ``value`` (``None`` when its document does not exist),
    so that ``order.customer.value`` reads no more, and the result maps each reference whose
    document exists to it (``found.get(order.customer)``). The references of one model are read
    with one ``batch_get()`` of their ids (a ``$in`` for every thousand), through ``client``, else
    the client or session that read the first reference, else the current client.

    Example::

        orders = await Order.find(client, Order.status == "open").all()
        await bsonic.fetch_refs(orders, Order.customer)
        names = [order.customer.value.name for order in orders if order.customer.value]

    ``through`` goes on through the documents loaded, level by level, as :meth:`bsonic.Query.fetch`'s
    does: ``fetch_refs(orders, Order.customer, through=(Customer.region,))`` reads the customers,
    then their regions, one read per model and level; the result maps the first level's references.

    Raises:
        TypeError: ``path`` is not a field of references of the instances' model, an instance is of
            another model, a path of ``through`` is of a model no level loads or leads back to its
            model, or there is no client to read with; before any I/O.
    """
    from bsonic import _joins

    further: tuple[_joins.Reference, ...] = ()
    if path is None:
        refs = [item for item in items if item is not None]
        for ref in refs:
            if type(ref) is not Ref:
                raise TypeError(
                    f"fetch_refs() takes references (or instances and a field of references: fetch_refs(orders, "
                    f"Order.customer)), got {type(ref).__name__}"
                )
        if through:
            further = _joins.through_paths((), through, "fetch_refs", starts=dict.fromkeys(ref.model for ref in refs))
    else:
        refs, first = _refs_at(items, path)
        if through:
            further = _joins.through_paths((first,), through, "fetch_refs")
    models = dict.fromkeys(ref.model for ref in refs)
    source = next((ref._source for ref in refs if ref._source is not None), None)
    repositories = {model: _repository(model, client, source, "fetch_refs()") for model in models}
    found = await _load(refs, repositories)
    if further:

        def repository(model: type) -> Repository[Any]:
            return _repository(typing.cast("Any", model), client, source, "fetch_refs()")

        await _joins.load_through(refs, further, repository)
    return found


async def _load(refs: list[Ref[Any]], repositories: Mapping[type, Repository[Any]]) -> dict[Ref[Any], Any]:
    """Reads the documents ``refs`` point to, one read per model (a ``$in`` for every thousand ids).

    Each reference keeps what was found as its value (``None``: no document); returns the
    references whose document exists, and it. ``repositories`` reads each model.
    """
    from bsonic.expressions import raw_filter
    from bsonic.repository import _BATCH_GET_CHUNK

    by_model: dict[type, list[Ref[Any]]] = {}
    for ref in refs:
        by_model.setdefault(ref.model, []).append(ref)
    found: dict[Ref[Any], Any] = {}
    for model, group in by_model.items():
        repository = repositories[model]
        key = id_key(repository)
        keys = [key(ref.key) for ref in group]
        unique = list(dict.fromkeys(keys))
        encode = repository._id_path._encode
        name = repository._id_name
        by_key: dict[Any, Any] = {}
        with repository.client._model_span(model, "batch_get"):
            for start in range(0, len(unique), _BATCH_GET_CHUNK):
                chunk = unique[start : start + _BATCH_GET_CHUNK]
                # (The keys of ids that are not plain are their stored forms already: a new bound method
                # of the path each time, which `is` never matches.)
                ids = [encode(value) for value in chunk] if key is _same else chunk
                async for instance in repository.find().filter(raw_filter({"_id": {"$in": ids}})):
                    by_key[key(getattr(instance, name))] = instance
        for ref, wanted in zip(group, keys, strict=True):
            instance = by_key.get(wanted)
            ref._set_value(instance)
            if instance is not None:
                found[ref] = instance
    return found


#: The kinds of ids that are equal in Python exactly when their stored values are.
_PLAIN_IDS: Final = frozenset({"objectid", "str", "int", "uuid"})


def id_key(repository: Repository[Any]) -> Callable[[Any], Any]:
    """What tells the ids of the repository's model apart: the id itself, or its stored form (a ``datetime``'s, ...).

    MongoDB compares a ``Decimal`` as a number, so ``Decimal("1.5")`` finds the document of
    ``Decimal("1.50")`` (and 0 that of -0, which the unique index of ids takes for one value):
    a ``Decimal`` id is told apart by the stored form of its normalized value.
    """
    spec = repository._id_path._type()
    if spec is not None and spec.kind in _PLAIN_IDS:
        return _same
    encode = repository._id_path._encode
    if spec is not None and spec.kind == "decimal":

        def decimal_key(value: Any) -> Any:
            encoded = encode(value)  # checked first: a value it refuses raises as it would without the key
            if isinstance(value, (decimal.Decimal, int)) and not isinstance(value, bool):
                return encode(_normalized(decimal.Decimal(value)))
            return encoded

        return decimal_key
    return encode


#: Normalizes Decimal128 values exactly: 34 digits (Python's default context rounds to 28), and
#: exponents clamped as IEEE decimal128's are (``10E+6111`` stays ``1.0E+6112`` with exponent 6111).
_DECIMAL128: Final = decimal.Context(prec=34, Emax=6144, Emin=-6143, clamp=1)


def _normalized(value: decimal.Decimal) -> decimal.Decimal:
    """A ``Decimal`` that a ``Decimal128`` holds, without trailing zeros (``1.50`` as ``1.5``, ``-0`` as ``0``)."""
    if not value.is_finite():
        return value
    return decimal.Decimal(0) if value.is_zero() else value.normalize(_DECIMAL128)


def _same(value: Any) -> Any:
    return value


#: What to do with references to one of several models in place of a $lookup that compares their paths.
_LOAD_UNION: Final = (
    "look up what they point to with lookup({path!r}, into=...), which reads each model's collection by the "
    "model and the id the references name"
)


def refuse_union(path: Path[Any], call: str, name: str) -> None:
    """Refuses ``path`` as ``name=`` of ``call`` (a ``$lookup``'s) when it holds references to several models.

    They are stored as ``{"model": ..., "id": ...}``, which no field of another collection equals.

    Raises:
        TypeError: ``path`` holds ``Ref[Post] | Ref[Photo]`` (alone, optional, or in a list, tuple or set).
    """
    from bsonic.expressions import _unwrap

    spec = _unwrap(path._type())
    if spec is not None and spec.form in ("list", "tuple", "set", "frozenset"):
        spec = _unwrap(spec.element)
    if spec is not None and spec.form == "refs":
        shown = " or ".join(typing.cast("type", model).__name__ for _, _, model in spec.kind[2])
        raise TypeError(
            f"{call}: {name}={path!r} holds references to one of several models ({shown}), stored as {{model, id}} "
            f"documents that no field of another collection equals: {_LOAD_UNION.format(path=path)}"
        )


def _targets(path: Path[Any], call: str) -> tuple[type[_Persistence], ...]:
    """The models that the references at ``path`` point to: one, or the members of ``Ref[Post] | Ref[Photo]``.

    Raises:
        TypeError: ``path`` does not hold references.
    """
    from bsonic.expressions import _unwrap

    spec = _unwrap(path._type())
    if spec is not None and spec.form in ("list", "tuple", "set", "frozenset"):
        spec = _unwrap(spec.element)
    if spec is not None and spec.form == "refs":
        return tuple(
            typing.cast("type[_Persistence]", model) for _, _, model in spec.kind[2]
        )  # ("refs", name, [(stored name, id kind, model), ...])
    if spec is None or spec.form != "ref":
        shown = "an untyped value" if spec is None else spec.name
        raise TypeError(f"{call}: {path!r} holds {shown}, not references (Attr[bsonic.Ref[Model]])")
    return (typing.cast("type[_Persistence]", spec.kind[3]),)  # ("ref", name, the id's kind, the model)


def _refs_at(instances: Iterable[Any], path: Path[Any]) -> tuple[list[Ref[Any]], _joins.Reference]:
    """The references that the field ``path`` of each instance holds (through embedded documents and lists of them).

    Returns them, and the path checked.

    Raises:
        TypeError: ``path`` is not a field of references of a model, or an instance is not of its model.
    """
    from bsonic._joins import reference
    from bsonic.expressions import Path

    if not isinstance(path, Path) or path._model is None:
        raise TypeError(
            "fetch_refs() takes the field of the model that holds the references (fetch_refs(orders, Order.customer)), "
            f"got {path!r}"
        )
    found = reference(path._model, path, "fetch_refs")
    model = found.model
    items = list(instances)
    for instance in items:
        if not isinstance(instance, model):
            raise TypeError(
                f"fetch_refs(..., {path!r}) takes instances of {model.__name__}, got {type(instance).__name__}"
            )
    return found.refs(items), found
