"""Strawberry GraphQL types of bsonic models (``uv add 'bsonic[strawberry]'``).

Strawberry's pydantic integration (``strawberry.experimental.pydantic.type``) turns a
:class:`bsonic.PydanticModel` into a GraphQL type, but it cannot read the type of what pydantic
does not know as a GraphQL scalar: a :class:`bsonic.ObjectId`, and a :class:`bsonic.Ref`, whose
``strawberry.auto`` fails when the schema is built. :func:`type` and :func:`input` take the same
arguments as Strawberry's and give such fields the GraphQL ``ID``::

    import strawberry
    import bsonic
    import bsonic.strawberry as bsonic_strawberry


    class Author(bsonic.PydanticModel, collection="authors"):
        name: str


    class Comment(bsonic.PydanticModel, collection="comments"):
        text: str
        author: bsonic.Ref[Author]


    @bsonic_strawberry.type(model=Comment)
    class CommentType:
        id: strawberry.auto  # ID: the ObjectId in 24 hexadecimal digits
        text: strawberry.auto
        author: strawberry.auto  # ID: the id of the referenced author

The module may have ``from __future__ import annotations``: the classes' annotations are
evaluated first (Strawberry's pydantic integration reads ``strawberry.auto`` and
``strawberry.Private`` as they are), so those names must exist when the class is created.

A ``datetime`` field is a ``DateTime``: bsonic declares a ``PydanticModel``'s plain ``datetime``
fields pydantic's ``AwareDatetime``, which Strawberry has no scalar of (an input still refuses naive
values, as the model does).

GraphQL has no ``Literal``: a ``strawberry.auto`` field of one (or of a PEP 695 alias of one, alone,
in an optional or a list, or beside another type) is refused when the class is declared, with what
to write instead (``str``, or an enum in the model; beside another type, a resolver of its own or a
split of the model's field), rather than failing when the schema is built.

A reference is exposed as the id of what it refers to, as it is in JSON; the object itself is a
resolver that reads it in one query for all the references a request asks for
(:func:`ref_loader`, over :func:`bsonic.fetch_refs`). ``type(model=Comment, refs={"author":
AuthorType})`` writes that resolver: ``author: strawberry.auto`` is then the ``AuthorType``, read
through a loader kept in the request's context. A native model's target takes a Strawberry type
written by hand and the function that builds it: ``refs={"venue": (VenueType, venue_type)}``.
The field is as nullable as the model's: a required reference is non-null, and fails with
:class:`~bsonic.DocumentNotFoundError` (naming the model, and an ``ObjectId`` id) when its document is gone; an
optional one is ``null`` then, and a list leaves it out.

A reference to one of several models (``bsonic.Ref[Post] | bsonic.Ref[Photo]``) takes a type for
each member, in the union's order: ``refs={"target": (PostType, PhotoType)}`` (a native member's as
a ``(type, function)`` pair) makes ``target: strawberry.auto`` a GraphQL union of them, each
reference read through the loader of the model it names.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import collections.abc
import contextlib
import datetime
import functools
import operator
import sys
import types
import typing
from typing import TYPE_CHECKING, Any, Final, Union, dataclass_transform

try:
    import pydantic
    import strawberry
    from strawberry.dataloader import DataLoader
    from strawberry.experimental.pydantic import input as _strawberry_input
    from strawberry.experimental.pydantic import type as _strawberry_type
    from strawberry.types.field import StrawberryField
except ImportError as error:  # pragma: no cover - exercised by installing without the extra
    raise ImportError("bsonic.strawberry needs Strawberry: install it with `uv add 'bsonic[strawberry]'`") from error

from bsonic._utils import with_article
from bsonic.models import Model
from bsonic.refs import Ref, fetch_refs
from bsonic.types import ObjectId

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from bsonic._pydantic import PydanticModel
    from bsonic.client import Client
    from bsonic.session import Session

__all__ = ["from_pydantic", "input", "ref_loader", "to_pydantic", "type"]

_SEQUENCES = (list, set, frozenset, collections.abc.Sequence, collections.abc.Set, collections.abc.Collection)

#: pydantic's datetime types, which Strawberry has no scalar of: a ``datetime`` is its ``DateTime``.
_PYDANTIC_DATETIMES = frozenset(
    getattr(pydantic, name)
    for name in ("AwareDatetime", "NaiveDatetime", "PastDatetime", "FutureDatetime")
    if hasattr(pydantic, name)
)


def _graphql(annotation: Any) -> Any:
    """The GraphQL annotation of a pydantic field's, or ``MISSING`` when Strawberry reads it as it is.

    A :class:`~bsonic.Ref` and an :class:`~bsonic.ObjectId` are an ``ID``, alone or in an optional,
    a union or a list.
    """
    if annotation is ObjectId:
        return strawberry.ID
    origin = typing.get_origin(annotation)
    if origin is Ref:
        return strawberry.ID
    arguments = typing.get_args(annotation)
    if origin is typing.Annotated:
        return _graphql(arguments[0])
    if origin is Union or origin is types.UnionType:
        replaced = [_graphql(argument) for argument in arguments]
        if all(item is _MISSING for item in replaced):
            return _MISSING
        kept = tuple(argument if item is _MISSING else item for argument, item in zip(arguments, replaced, strict=True))
        return functools.reduce(operator.or_, kept)
    if origin in _SEQUENCES or (origin is tuple and len(arguments) == 2 and arguments[1] is Ellipsis):
        replaced_item = _graphql(arguments[0]) if arguments else _MISSING
        return _MISSING if replaced_item is _MISSING else list[replaced_item]  # type: ignore[valid-type]
    return _MISSING


def _plain_datetimes(annotation: Any) -> Any:
    """``annotation`` with pydantic's datetime types made ``datetime``, alone or in an optional, a union or a list.

    bsonic declares a ``PydanticModel``'s plain ``datetime`` fields ``AwareDatetime`` (naive values are
    refused), and Strawberry knows no scalar of pydantic's datetime types: they are a ``DateTime``.
    Returns ``annotation`` itself when it holds none.
    """
    if annotation in _PYDANTIC_DATETIMES:
        return datetime.datetime
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is typing.Annotated:
        plain = _plain_datetimes(arguments[0])
        return annotation if plain is arguments[0] else plain
    if origin is Union or origin is types.UnionType:
        changed = tuple(_plain_datetimes(argument) for argument in arguments)
        if all(new is old for new, old in zip(changed, arguments, strict=True)):
            return annotation
        return functools.reduce(operator.or_, changed)
    if origin in _SEQUENCES or (origin is tuple and len(arguments) == 2 and arguments[1] is Ellipsis):
        item = _plain_datetimes(arguments[0]) if arguments else arguments
        return annotation if not arguments or item is arguments[0] else list[item]  # type: ignore[valid-type]
    return annotation


def _literal_in(annotation: Any, seen: frozenset[int] = frozenset()) -> Any:
    """The ``Literal`` in an annotation (also behind an alias, ``Annotated``, a union or a list), else ``None``."""
    if id(annotation) in seen:
        return None
    seen = seen | {id(annotation)}
    if isinstance(annotation, typing.TypeAliasType):
        return _literal_in(annotation.__value__, seen)
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return annotation
    arguments = typing.get_args(annotation)
    if origin is typing.Annotated:
        arguments = arguments[:1]
    elif not (origin is Union or origin is types.UnionType or origin in _SEQUENCES or origin is tuple):
        return None
    return next((found for found in (_literal_in(argument, seen) for argument in arguments) if found is not None), None)


def _beside_literal(annotation: Any, seen: frozenset[int] = frozenset()) -> bool:
    """Whether a union in an annotation holds a type but ``None`` beside its ``Literal`` (``datetime | Literal``)."""
    if id(annotation) in seen:
        return False
    seen = seen | {id(annotation)}
    if isinstance(annotation, typing.TypeAliasType):
        return _beside_literal(annotation.__value__, seen)
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is Union or origin is types.UnionType:
        return any(argument is not types.NoneType and _literal_in(argument) is None for argument in arguments) or any(
            _beside_literal(argument, seen) for argument in arguments
        )
    if origin is typing.Annotated:
        return _beside_literal(arguments[0], seen)
    if origin in _SEQUENCES or origin is tuple:
        return any(_beside_literal(argument, seen) for argument in arguments)
    return False


def _refuse_literal(model: builtins.type[Any], name: str, annotation: Any) -> None:
    """Raises when ``strawberry.auto`` would have to give a ``Literal`` a GraphQL type, which Strawberry cannot read."""
    literal = _literal_in(annotation)
    if literal is None:
        return
    shown = (
        f"bsonic.strawberry: {model.__qualname__}.{name} is a Literal ({annotation!r}), which strawberry.auto cannot "
        "give a GraphQL type: GraphQL has no Literal"
    )
    if _beside_literal(annotation):
        # (a GraphQL union holds object types only: a str or an enum beside a datetime fails as the Literal does)
        raise TypeError(
            f"{shown}, and a GraphQL union holds object types only, so no scalar or enum can stand beside the "
            "field's other types either: Strawberry would fail when the schema is built. In the Strawberry type, "
            f"declare {name} with a type and a resolver of its own (a str made of either kind of value, say), or "
            "split the model's field in two (its other types, with None, and a field of the Literal's values)."
        )
    values = typing.get_args(literal)
    kinds = {value.__class__ for value in values}
    plain = next(iter(kinds)).__name__ if len(kinds) == 1 and kinds <= {str, int, bool} else None
    declare = (
        f"declare it `{name}: {plain}` (the same shape with {plain} for an optional or a list; to_pydantic() still "
        "refuses the values the model does not allow), or "
        if plain
        else "declare it with the type of its values, or "
    )
    raise TypeError(
        f"{shown}, and Strawberry would fail when the schema is built, naming the type it cannot read. "
        f"In the Strawberry type, {declare}make the model's field an enum.Enum, which "
        "Strawberry turns into a GraphQL enum."
    )


def _holds_ref_union(annotation: Any) -> bool:
    """Whether an annotation holds a union of references (``Ref[Post] | Ref[Photo]``, marked ``RefUnion``)."""
    from bsonic.refs import RefUnion

    arguments = typing.get_args(annotation)
    if typing.get_origin(annotation) is typing.Annotated and any(isinstance(item, RefUnion) for item in arguments[1:]):
        return True
    return any(_holds_ref_union(argument) for argument in arguments)


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


_MISSING: Any = _Missing()


def _ids(value: Any) -> Any:
    """What a field of ``ID`` holds: a reference as the id it refers to, in lists too."""
    if isinstance(value, Ref):
        return value.key
    if isinstance(value, list | tuple | set | frozenset):
        return [_ids(item) for item in value]
    return value


def _names_auto_or_private(annotation: str) -> bool:
    """Whether the annotation text names ``auto`` or ``Private`` (as a name or an attribute, not inside a string)."""
    try:
        tree = ast.parse(annotation, mode="eval")
    except SyntaxError:
        return False
    return any(
        (isinstance(node, ast.Name) and node.id in {"auto", "Private"})
        or (isinstance(node, ast.Attribute) and node.attr in {"auto", "Private"})
        for node in ast.walk(tree)
    )


def _resolve_strings(cls: builtins.type[Any], annotations: dict[str, Any], scope: dict[str, Any]) -> None:
    """Evaluates the string annotations of ``cls`` (``from __future__ import annotations``), in place.

    Strawberry's pydantic integration decides which fields are ``strawberry.auto`` or private by
    looking at the annotations as they are, where a module with the future import has text. Names
    resolve in the scope that declares the class (a function's variables), then the module of the
    class, then the class body, as ``typing.get_type_hints`` finds them. Text that cannot be
    evaluated yet (a type declared further down the module) stays text for Strawberry to resolve,
    unless it names ``auto`` or ``Private``, which must be read now.
    """
    module = sys.modules.get(cls.__module__)
    namespace = {**vars(cls), **(vars(module) if module is not None else {}), **scope}
    for name, annotation in list(annotations.items()):
        if not isinstance(annotation, str):
            continue
        try:
            annotations[name] = eval(annotation, namespace)  # noqa: S307 - a class's annotation, as typing.get_type_hints does
        except Exception as error:
            if _names_auto_or_private(annotation):
                raise TypeError(
                    f"bsonic.strawberry cannot read the annotation {annotation!r} of {cls.__qualname__}.{name} "
                    f"({error.__class__.__name__}: {error}). Strawberry's pydantic integration reads strawberry.auto "
                    "and strawberry.Private when the class is created, so the names they use must exist then: "
                    "import them at the top of the module (not under TYPE_CHECKING) and declare what a Private "
                    "annotation names before the class."
                ) from error


def _complete(model: Any) -> None:
    """Has pydantic complete a ``PydanticModel`` whose annotations name classes defined after it.

    Its fields are then as bsonic declares them (``Ref[A] | Ref[B]`` validated as one). Names
    that do not resolve yet stay so: Strawberry says which when it builds the schema.
    """
    from bsonic._pydantic import PydanticModel, _resolve_annotations

    if isinstance(model, builtins.type) and issubclass(model, PydanticModel):
        with contextlib.suppress(NameError):
            _resolve_annotations(model)


def _decorate(
    wrap: Callable[..., Any],
    model: builtins.type[Any],
    all_fields: bool,
    options: dict[str, Any],
    refs: Mapping[str, _Target] | None = None,
) -> Callable[[builtins.type[Any]], builtins.type[Any]]:
    from strawberry.types.auto import StrawberryAuto

    def decorate(cls: builtins.type[Any]) -> builtins.type[Any]:
        annotations = cls.__annotations__  # the dict Strawberry reads: edited in place
        _resolve_strings(cls, annotations, sys._getframe(1).f_locals)  # the scope of the class statement
        _complete(model)
        fields = getattr(model, "model_fields", None)
        if fields is None:
            native = ""
            if _is_native(model):
                native = (
                    f": {model.__name__} is a native model: write its Strawberry type by hand (@strawberry.type), and "
                    "resolve a reference to it with bsonic.strawberry.ref_loader(convert), convert building that type "
                    "from the document (bsonic guide web-applications#with-references)"
                )
            raise TypeError(f"bsonic.strawberry takes a bsonic.PydanticModel, got {model!r}{native}")
        objects = _check_refs(model, fields, refs or {}, options.get("is_input", False))
        changed: dict[str, Any] = {}
        for name, info in fields.items():
            current = annotations.get(name, _MISSING)
            if current is _MISSING:
                if not all_fields:
                    if name in objects:
                        raise TypeError(
                            f"bsonic.strawberry: refs={{{name!r}: ...}}: {cls.__qualname__} does not declare {name}: "
                            f"declare it `{name}: strawberry.auto` (or pass all_fields=True)"
                        )
                    continue
            elif not isinstance(current, StrawberryAuto):
                if name in objects:
                    raise TypeError(
                        f"bsonic.strawberry: refs={{{name!r}: ...}}: {model.__name__}.{name} is declared by hand in "
                        f"{cls.__qualname__}: declare it `{name}: strawberry.auto`, which refs= makes the object type"
                    )
                continue
            if name in objects:
                entries, many, optional = objects[name]
                resolver = _ref_resolver(name, entries, many=many, optional=optional, owner=model.__name__)
                annotations[name] = resolver.__annotations__["return"]  # declared: all_fields=True leaves it be
                # The name and description Strawberry gives a field of the model: a field with a
                # resolver is taken as it is, so it gets them here.
                shown = info.alias if info.alias is not None and options.get("use_pydantic_alias", True) else None
                setattr(cls, name, strawberry.field(resolver=resolver, name=shown, description=info.description))
                continue
            if _holds_ref_union(info.annotation):
                members = _union_shape(info.annotation)
                example = (
                    ", ".join(f"{member.__name__}Type" for member in members[0])
                    if members is not None and not options.get("is_input", False) and wrap is not _strawberry_input
                    else ""
                )
                given = (
                    "give refs= a Strawberry type of each model, in the union's order "
                    f"(refs={{{name!r}: ({example})}}: a native model's as a (type, function) pair), which makes it a "
                    "GraphQL union of them; or "
                    if example
                    else ""
                )
                raise TypeError(
                    f"bsonic.strawberry: {model.__qualname__}.{name} holds references to one of several models, which "
                    f"strawberry.auto alone gives no GraphQL type: {given}declare it in the Strawberry type with a "
                    "resolver of its own (ref.model and ref.key name the document)"
                    + (
                        ", or declare the type's fields one by one (all_fields=True takes every field) and leave it out"
                        if all_fields
                        else ", or leave it out"
                    )
                )
            replaced = _graphql(info.annotation)
            if replaced is _MISSING:
                _refuse_literal(model, name, info.annotation)  # (beside a datetime too: datetime | Literal["never"])
                plain = _plain_datetimes(info.annotation)
                if plain is not info.annotation:
                    annotations[name] = plain  # (the model's own validation still refuses a naive datetime)
                continue
            annotations[name] = _plain_datetimes(replaced)
            changed[name] = info.annotation
        built = wrap(model=model, all_fields=all_fields, **options)(cls)
        if changed or objects:
            _convert_references(built, list(changed), list(objects))
        if changed:
            _convert_ids(built, changed)
        _keep_source(built, model, changed)
        if options.get("is_input", False) or wrap is _strawberry_input:
            _fresh_defaults(built, fields)
        built._bsonic_model = model  # what from_pydantic() and to_pydantic() of this module check
        return built

    return decorate


#: Default factories whose every value is the same (an empty container): a schema may show it.
_SAME_EVERY_TIME: Final = (list, dict, set, frozenset, tuple)


def _fresh_defaults(cls: builtins.type[Any], fields: Mapping[str, Any]) -> None:
    """Has an input type's fields whose model default comes from a factory take a new one for each input.

    Strawberry shows a field's default in the schema, calling its ``default_factory`` once when the
    type is made, and GraphQL fills that one value in for every request that leaves the field out:
    every new document would get the same id (which ``put()`` then overwrites) or the same
    timestamp. Such a field is optional in the schema, without a default; left out, it takes the
    factory's value when the input is made, and given ``null``, ``to_pydantic()`` calls the factory.
    A factory of an empty container (``list``) keeps its default in the schema.
    """
    from strawberry.types.base import StrawberryOptional
    from strawberry.types.unset import UNSET

    fresh: dict[str, Callable[[], Any]] = {}
    for field in cls.__strawberry_definition__.fields:
        info = fields.get(field.python_name)
        factory = getattr(info, "default_factory", None)
        if factory is None or any(factory is kind for kind in _SAME_EVERY_TIME) or field.base_resolver is not None:
            continue
        if getattr(info, "default_factory_takes_data", False):  # (Strawberry cannot call one either)
            continue
        field.default_value = UNSET
        if not isinstance(field.type, StrawberryOptional):
            field.type = StrawberryOptional(field.type)
            fresh[field.python_name] = factory
    if not fresh:
        return
    original = cls.to_pydantic

    def to_pydantic(self: Any, **kwargs: Any) -> Any:
        if getattr(self, "_bsonic_source", None) is None:  # not an edit of a stored instance
            for name, factory in fresh.items():
                if name not in kwargs and getattr(self, name, None) is None:
                    kwargs[name] = factory()  # null: the model's default, as when it is left out
        return original(self, **kwargs)

    cls.to_pydantic = to_pydantic


#: What ``refs=`` maps a field to: a Strawberry type of a ``PydanticModel`` target (made by
#: :func:`type`), or a Strawberry type and the function that builds it from a target's document;
#: for a union of references, a tuple of those, one per member.
type _Target = _Member | tuple[_Member, ...]

#: One target of ``refs=``: a Strawberry type of :func:`type`, or a type and the function that builds it.
type _Member = builtins.type[Any] | tuple[builtins.type[Any], Callable[[Any], Any]]

#: How a field of ``refs=`` resolves a reference to one model: ``(Strawberry type, convert, the
#: model)``, the model ``None`` for references to one model (every reference takes the entry).
type _Entry = tuple[builtins.type[Any], Callable[[Any], Any], builtins.type[Any] | None]


def _check_refs(
    model: builtins.type[Any], fields: Mapping[str, Any], refs: Mapping[str, _Target], is_input: bool
) -> dict[str, tuple[tuple[_Entry, ...], bool, bool]]:
    """The fields ``refs=`` makes object types: ``{name: (entries, a list of them, may be None)}``.

    Each entry is ``(Strawberry type, convert, model)``: ``convert`` builds the type from a
    target's document, the type's ``from_pydantic`` for a type of :func:`type`, or the function
    given beside a type (``(VenueType, venue_type)``), which a native target needs. A field of
    references to one model has one entry; a union (``Ref[Post] | Ref[Photo]``) one per member,
    given in its order (``refs={"target": (PostType, PhotoType)}``).

    Raises:
        TypeError: A name is not a field of references of the model, a type is not a Strawberry type
            of the references' target (or of a class it derives from), the type is an input, or a
            native target has no function that builds its type.
    """
    if not refs:
        return {}
    if is_input:
        raise TypeError(
            "bsonic.strawberry: refs= makes reference fields object types, and an input type takes ids: leave refs= out"
        )
    found: dict[str, tuple[tuple[_Entry, ...], bool, bool]] = {}
    for name, given in refs.items():
        shown = f"bsonic.strawberry: refs={{{name!r}: ...}}"
        info = fields.get(name)
        if info is None:
            raise TypeError(f"{shown}: {model.__name__} has no field {name}")
        union = _union_shape(info.annotation)
        if union is not None:
            members, many, optional = union
            found[name] = (_union_entries(model, name, members, given, shown), many, optional)
            continue
        shape = _ref_shape(info.annotation)
        if shape is None:
            raise TypeError(
                f"{shown}: {model.__name__}.{name} is {getattr(info.annotation, '__name__', info.annotation)}, not a "
                "reference (bsonic.Ref[Model], optional, or a list of them)"
            )
        target, many, optional = shape
        found[name] = ((_entry(model, name, target, given, shown),), many, optional)
    return found


def _union_entries(
    model: builtins.type[Any], name: str, members: tuple[builtins.type[Any], ...], given: object, shown: str
) -> tuple[_Entry, ...]:
    """The entries of ``refs=`` for a union of references: one per member, given in the union's order.

    Raises:
        TypeError: ``given`` is not a tuple of one type (or ``(type, function)`` pair) per member, or
            an entry is not a Strawberry type of its member.
    """
    names = ", ".join(member.__name__ for member in members)
    example = ", ".join(f"{member.__name__}Type" for member in members)
    if not isinstance(given, (tuple, list)) or len(given) != len(members):
        got = f"{len(given)} items" if isinstance(given, (tuple, list)) else getattr(given, "__name__", repr(given))
        raise TypeError(
            f"{shown}: {model.__name__}.{name} holds references to one of several models ({names}): give a Strawberry "
            f"type of each, in that order (refs={{{name!r}: ({example})}}; "
            f"a native model's as a (type, function) pair), got {got}"
        )
    entries = tuple(
        (*_entry(model, name, member, item, shown)[:2], member)
        for member, item in zip(members, typing.cast("Sequence[Any]", given), strict=True)
    )
    types_ = [entry[0] for entry in entries]
    if len(set(types_)) != len(types_):
        raise TypeError(
            f"{shown}: {model.__name__}.{name}: give each model of the union ({names}) a Strawberry type of its own, "
            "which GraphQL tells the documents apart by"
        )
    return entries


def _entry(model: builtins.type[Any], name: str, target: Any, given: object, shown: str) -> _Entry:
    """The entry of ``refs=`` for references to ``target``: a type of :func:`type`, or a type and its function.

    Raises:
        TypeError: As :func:`_check_refs`.
    """
    if isinstance(given, tuple):
        return (*_converted_target(given, shown), None)
    target_type: Any = given
    behind = getattr(target_type, "_pydantic_type", None)
    if _is_native(target):
        raise TypeError(
            f"{shown}: {target.__name__} is a native model (bsonic.Model), which has no type of "
            f"bsonic.strawberry.type(): give refs= a Strawberry type of it written by hand and the function that "
            f"builds one from {with_article(target.__name__)}, refs={{{name!r}: ({target.__name__}Type, convert)}}, or "
            f"declare {target.__name__} a bsonic.PydanticModel (bsonic guide web-applications#with-references)"
        )
    if not isinstance(target_type, builtins.type) or not isinstance(behind, builtins.type):
        raise TypeError(
            f"{shown}: {target_type!r} is not a Strawberry type of {target.__name__} "
            f"(@bsonic.strawberry.type(model={target.__name__}), or a type and the function that builds it: "
            f"({getattr(target_type, '__name__', 'TargetType')}, convert))"
        )
    if not issubclass(target, behind):
        definition: Any = getattr(target_type, "__strawberry_definition__", target_type)
        raise TypeError(
            f"{shown}: {definition.name} is not a Strawberry "
            f"type of {target.__name__}, which {model.__name__}.{name} refers to, but of {behind.__name__}"
        )
    return (target_type, typing.cast("Any", target_type).from_pydantic, None)


def _converted_target(given: tuple[Any, ...], shown: str) -> tuple[builtins.type[Any], Callable[[Any], Any]]:
    """The Strawberry type and the function of ``refs={"venue": (VenueType, convert)}``, checked.

    Raises:
        TypeError: Not a pair of an object type (``@strawberry.type``) and a function.
    """
    if len(given) != 2:
        raise TypeError(f"{shown}: a tuple of refs= is (StrawberryType, convert), got {len(given)} items")
    target_type, convert = given
    definition = getattr(target_type, "__strawberry_definition__", None)
    if not isinstance(target_type, builtins.type) or definition is None:
        raise TypeError(f"{shown}: {target_type!r} is not a Strawberry type (@strawberry.type)")
    if getattr(definition, "is_input", False):
        raise TypeError(f"{shown}: {target_type.__name__} is an input type: refs= makes fields object types")
    if not callable(convert) or isinstance(convert, builtins.type) or not isinstance(convert, collections.abc.Hashable):
        raise TypeError(
            f"{shown}: ({target_type.__name__}, convert) takes a function that builds "
            f"{with_article(target_type.__name__)} from "
            f"the referenced document (hashable: the request's loaders are kept by it), got {convert!r}"
        )
    return target_type, convert


def _is_native(model: object) -> bool:
    """Whether ``model`` is a native model class (``bsonic.Model``), which ``bsonic.strawberry`` takes no type of."""
    return isinstance(model, builtins.type) and issubclass(model, Model)


def _union_shape(annotation: Any) -> tuple[tuple[builtins.type[Any], ...], bool, bool] | None:
    """``(the members' models, a list of references, may be None)`` of a union of references, else ``None``."""
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is typing.Annotated:
        return _union_shape(arguments[0])
    if origin is Union or origin is types.UnionType:
        kept = [argument for argument in arguments if argument is not types.NoneType]
        if len(kept) > 1 and all(typing.get_origin(argument) is Ref for argument in kept):
            return tuple(typing.get_args(argument)[0] for argument in kept), False, len(kept) < len(arguments)
        if len(kept) == 1 and len(kept) < len(arguments):
            inner = _union_shape(kept[0])
            return None if inner is None else (inner[0], inner[1], True)
        return None
    if origin in _SEQUENCES or (origin is tuple and len(arguments) == 2 and arguments[1] is Ellipsis):
        inner = _union_shape(arguments[0])
        return (inner[0], True, False) if inner is not None and not inner[1] and not inner[2] else None
    return None


def _ref_shape(annotation: Any) -> tuple[Any, bool, bool] | None:
    """``(target model, a list of references, may be None)`` of a field of references, else ``None``."""
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is Ref:
        return arguments[0], False, False
    if origin is typing.Annotated:
        return _ref_shape(arguments[0])
    if origin is Union or origin is types.UnionType:
        kept = [argument for argument in arguments if argument is not types.NoneType]
        if len(kept) == 1 and len(kept) < len(arguments):
            inner = _ref_shape(kept[0])
            return None if inner is None else (inner[0], inner[1], True)
        return None
    if origin in _SEQUENCES or (origin is tuple and len(arguments) == 2 and arguments[1] is Ellipsis):
        item = typing.get_args(arguments[0]) if typing.get_origin(arguments[0]) is Ref else None
        return (item[0], True, False) if item else None
    return None


#: Where a context that is a mapping keeps the loaders of reference fields (a context object: an attribute).
_LOADERS = "bsonic.strawberry.ref_loaders"


def _loader(context: Any, target_type: builtins.type[Any], convert: Callable[[Any], Any]) -> DataLoader[Ref[Any], Any]:
    """The request's loader of the documents of ``target_type``: one per context, type and converter, made on first use.

    Raises:
        TypeError: There is no context (``schema.execute(..., context_value={})``), or it keeps no attributes.
    """
    from bsonic.client import Client
    from bsonic.session import Session

    if context is None:
        raise TypeError(
            "bsonic.strawberry: a field of refs= needs a context, where it keeps the request's loaders: "
            "schema.execute(..., context_value={}) (Strawberry's FastAPI router gives one)"
        )
    if isinstance(context, collections.abc.MutableMapping):
        mapping = typing.cast("collections.abc.MutableMapping[str, Any]", context)
        loaders = mapping.get(_LOADERS)
        if loaders is None:
            loaders = mapping[_LOADERS] = {}
        client = mapping.get("client")
    else:
        loaders = getattr(context, "_bsonic_ref_loaders", None)
        if loaders is None:
            loaders = {}
            try:
                context._bsonic_ref_loaders = loaders
            except AttributeError:
                raise TypeError(
                    f"bsonic.strawberry: a field of refs= keeps the request's loaders in its context, and "
                    f"{builtins.type(context).__name__} takes no attributes: use a dict or an object that does"
                ) from None
        client = getattr(context, "client", None)
    key = (target_type, convert)
    loader = loaders.get(key)
    if loader is None:
        given = client if isinstance(client, (Client, Session)) else None
        loader = loaders[key] = ref_loader(convert, client=given)
    return loader


def _ref_resolver(
    name: str, entries: tuple[_Entry, ...], *, many: bool, optional: bool, owner: str
) -> Callable[..., Any]:
    """The resolver of a field of ``refs=``: the documents its references point to, as the entries' types.

    Of a union of references, each reference is read through the loader of the model it names,
    and the field's type is the GraphQL union of the entries' types. The field is as nullable as the
    model's: a required reference is a non-null field, whose resolver raises
    :class:`~bsonic.DocumentNotFoundError` when the document is gone (naming an ``ObjectId`` id, never
    another; GraphQL then nulls the
    parent), and an optional one resolves to ``null`` then. A list leaves the documents that are gone out.
    """
    from bsonic.errors import DocumentNotFoundError

    def present(ref: Ref[Any], value: Any) -> Any:
        if value is None and not optional:
            # An ObjectId is never personal data; any other id is a value the application chose (an
            # email address), which stays in .id and out of the message that GraphQL sends the client.
            which = f" (id {ref.id})" if isinstance(ref.id, ObjectId) else ""
            raise DocumentNotFoundError(
                f"{owner}.{name} refers to {with_article(ref.model.__name__)} that does not exist{which}, "
                f"and the field is required: was it deleted?",
                model=ref.model,
                id=ref.id,
            )
        return value

    def chosen(ref: Ref[Any]) -> tuple[builtins.type[Any], Callable[[Any], Any]]:
        for target_type, convert, model in entries:
            if model is None or issubclass(ref.model, model):
                return target_type, convert
        raise TypeError(f"bsonic.strawberry: {name}: a reference to {ref.model.__name__}, which refs= gives no type")

    only = (entries[0][0], entries[0][1]) if len(entries) == 1 else None  # one model: nothing to choose

    def entry(ref: Ref[Any]) -> tuple[builtins.type[Any], Callable[[Any], Any]]:
        return only if only is not None else chosen(ref)

    def converted(ref: Ref[Any]) -> Any:
        if ref.value is None:
            return None
        return only[1](ref.value) if only is not None else chosen(ref)[1](ref.value)

    async def loaded(context: Any, ref: Ref[Any]) -> Any:
        return await _loader(context, *entry(ref)).load(ref)

    async def resolve(self: Any, info: strawberry.Info) -> Any:
        held = getattr(self, "_bsonic_refs", {}).get(name, _MISSING)
        if held is _MISSING:
            raise TypeError(
                f"bsonic.strawberry: {builtins.type(self).__name__}.{name} resolves the references from_pydantic() "
                f"kept, and this instance was made otherwise: make it with "
                f"bsonic.strawberry.from_pydantic({builtins.type(self).__name__}, instance)"
            )
        if held is None:
            return None
        if many:
            refs = list(held)
            if all(ref.fetched for ref in refs):  # loaded with the read (fetch()): no further query
                if only is not None:
                    convert = only[1]
                    return [convert(ref.value) for ref in refs if ref.value is not None]
                return [item for item in map(converted, refs) if item is not None]
            if len(entries) == 1:
                found = await _loader(info.context, entries[0][0], entries[0][1]).load_many(refs)
            else:  # each model's loader: they read in the same pass of the event loop
                found = await asyncio.gather(*(loaded(info.context, ref) for ref in refs))
            return [item for item in found if item is not None]
        if held.fetched:
            return present(held, converted(held))
        return present(held, await loaded(info.context, held))

    types_ = [target_type for target_type, _, _ in entries]
    one: Any = functools.reduce(operator.or_, types_)  # a GraphQL union of several
    shown = list[one] if many else one
    resolve.__annotations__ = {"self": Any, "info": strawberry.Info, "return": shown | None if optional else shown}
    resolve.__name__ = name
    return resolve


def _convert_references(cls: builtins.type[Any], names: list[str], objects: list[str]) -> None:
    """Has ``cls.from_pydantic`` give the ids of the references, which a GraphQL ``ID`` serializes as text.

    The references of the fields of ``refs=`` (``objects``) are kept on the instance for their
    resolvers, and ``to_pydantic()`` gives them back to the model.
    """
    original = cls.from_pydantic

    def from_pydantic(instance: Any, extra: dict[str, Any] | None = None) -> Any:
        built = original(instance, extra)
        for name in names:
            value = getattr(built, name, None)
            converted = _ids(value)
            if converted is not value:
                setattr(built, name, converted)
        if objects:
            built._bsonic_refs = {name: getattr(instance, name) for name in objects}
        return built

    cls.from_pydantic = staticmethod(from_pydantic)
    if objects and hasattr(cls, "to_pydantic"):
        to_original = cls.to_pydantic

        def to_pydantic(self: Any, **kwargs: Any) -> Any:
            for name, value in getattr(self, "_bsonic_refs", {}).items():
                kwargs.setdefault(name, value)
            return to_original(self, **kwargs)

        cls.to_pydantic = to_pydantic


def _keep_source(cls: builtins.type[Any], model: builtins.type[Any], ids: Mapping[str, Any]) -> None:
    """Has ``to_pydantic()`` of an instance made by ``from_pydantic()`` of a stored instance return that instance.

    Strawberry's ``to_pydantic()`` makes a new instance, which a ``save()`` would write as a new
    document. When the instance ``from_pydantic()`` was given was read or written by a
    repository, ``to_pydantic()`` converts the type's values as Strawberry does (``ids``: the
    fields of ``ID`` s, which become the model's references and ids), validates those that differ
    with the instance's other values as the model validates a new instance (its validators see the
    new values together; when only fields the edit leaves alone are refused, stored before a bound
    was added, the changes are assigned one by one to a copy, as plain assignments are), and stores
    them in that instance (``save()`` then writes the
    fields whose values differ from the stored document). A reference shown as an ``ID`` is
    unchanged while it holds the id the stored reference refers to. A change to a frozen field
    (``Field(frozen=True)``), or to any field of a frozen model (``frozen=True`` in its
    ``model_config``), is refused as assignment refuses it (a ``ValidationError`` of type
    ``frozen_field`` or ``frozen_instance``). A value the model refuses raises, and the instance
    keeps the values it had. Keywords that name no field of the model go to its validation, as
    Strawberry hands them to the model (``extra="ignore"`` leaves them out). An instance never
    stored gives a new one, as Strawberry makes it.
    """
    import dataclasses

    import pydantic
    import pydantic_core
    from strawberry.experimental.pydantic.conversion import convert_strawberry_class_to_pydantic_model

    from bsonic._pydantic import _ASSIGNING
    from bsonic.refs import is_bound

    from_original = cls.from_pydantic
    to_original = cls.to_pydantic
    fields = model.model_fields

    def from_pydantic(instance: Any, extra: dict[str, Any] | None = None) -> Any:
        built = from_original(instance, extra)
        built._bsonic_source = instance
        return built

    def to_pydantic(self: Any, **kwargs: Any) -> Any:
        source = getattr(self, "_bsonic_source", None)
        if source is None or not is_bound(source):
            return to_original(self, **kwargs)
        held = getattr(self, "_bsonic_refs", {})
        values: dict[str, Any] = {}
        for field in dataclasses.fields(self):
            name = field.name
            if name not in fields or name in held or name in kwargs:
                continue
            value = convert_strawberry_class_to_pydantic_model(getattr(self, name))
            values[name] = _from_id(ids[name], value) if name in ids else value
        values.update(kwargs)
        kind = builtins.type(source)  # a subclass of the type's model keeps its own fields
        own = kind.model_fields
        unknown = {name: value for name, value in values.items() if name not in own}
        changed = {
            name: value
            for name, value in values.items()
            if name in own and not _unchanged(value, getattr(source, name))
        }
        if not changed and not unknown:
            return source
        # Refused as assignment refuses them (pydantic checks frozen before it validates).
        frozen = kind.model_config.get("frozen", False)
        refused: list[Any] = [
            {"type": "frozen_instance" if frozen else "frozen_field", "loc": (name,), "input": value}
            for name, value in changed.items()
            if frozen or own[name].frozen
        ]
        if refused:
            raise pydantic_core.ValidationError.from_exception_data(kind.__name__, refused)
        # Checked together, as the model checks a new instance (its validators see every new value at
        # once), then stored: a value the model refuses changes nothing.
        state = {name: getattr(source, name) for name in own}
        state.update(changed)
        state.update(unknown)  # as Strawberry hands them to the model: its extra= decides
        token = _ASSIGNING.set(kind)  # the fields bsonic sets are the instance's own here
        try:
            fresh = kind.model_validate(state, by_alias=False, by_name=True)
        except pydantic.ValidationError as error:
            if any(
                not found["loc"] or found["loc"][0] in changed or found["loc"][0] in unknown for found in error.errors()
            ):
                raise
            # Only fields the edit leaves alone are refused (stored before a bound was added): the
            # changes are assigned as plain assignments are, in order, each validated alone, to a
            # copy first, so that a refused one changes nothing.
            fresh = source.model_copy()
            for name, value in changed.items():
                setattr(fresh, name, value)
        finally:
            _ASSIGNING.reset(token)
        stored = source.__dict__
        for name in own:
            value = fresh.__dict__[name]
            if value != stored[name]:
                stored[name] = value
                source.__pydantic_fields_set__.add(name)
        return source

    cls.from_pydantic = staticmethod(from_pydantic)
    cls.to_pydantic = to_pydantic


def _unchanged(value: Any, stored: Any) -> bool:
    """Whether a value ``to_pydantic()`` converted is the stored one: a reference shown as an ``ID`` holds its id."""
    if isinstance(stored, Ref) and not isinstance(value, Ref):
        return value == stored.key
    if isinstance(stored, list | tuple) and isinstance(value, list | tuple):
        if len(value) != len(stored):
            return False
        return all(_unchanged(item, kept) for item, kept in zip(value, stored, strict=True))
    return value == stored


def _from_id(annotation: Any, value: Any) -> Any:
    """The value of a field for the ``ID`` a client sent: text, where a reference's id may be a number."""
    if value is None:
        return None
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is Ref:
        if isinstance(value, str):
            (target,) = arguments
            try:
                return Ref(target, value)
            except ValueError:
                try:
                    return Ref(target, int(value))
                except ValueError:
                    return value  # not an id of the target: validation says so
        return value
    if origin is typing.Annotated:
        return _from_id(arguments[0], value)
    if origin is Union or origin is types.UnionType:
        for argument in arguments:
            inner = typing.get_origin(argument)
            if inner is Ref or inner is tuple or inner in _SEQUENCES:
                return _from_id(argument, value)
        return value
    if (origin in _SEQUENCES or origin is tuple) and arguments and isinstance(value, list | tuple | set | frozenset):
        return [_from_id(arguments[0], item) for item in value]
    return value


def _convert_ids(cls: builtins.type[Any], annotations: dict[str, Any]) -> None:
    """Has ``cls.to_pydantic()`` (an input type's) turn the ``ID`` of a reference into the target's id type.

    GraphQL delivers every ``ID`` as text, and a model whose id is an ``int`` takes the number.
    """
    original = cls.to_pydantic

    def to_pydantic(self: Any, **kwargs: Any) -> Any:
        for name, annotation in annotations.items():
            if name not in kwargs and hasattr(self, name):
                kwargs[name] = _from_id(annotation, getattr(self, name))
        return original(self, **kwargs)

    cls.to_pydantic = to_pydantic


# Strawberry makes the class a dataclass with a keyword-only __init__ of its fields, as strawberry.type does.
@dataclass_transform(order_default=False, kw_only_default=True, field_specifiers=(strawberry.field, StrawberryField))
def type[T](
    model: builtins.type[PydanticModel],
    *,
    name: str | None = None,
    is_input: bool = False,
    is_interface: bool = False,
    description: str | None = None,
    directives: Sequence[object] | None = (),
    all_fields: bool = False,
    include_computed: bool = False,
    use_pydantic_alias: bool = True,
    refs: Mapping[str, _Target] | None = None,
) -> Callable[[builtins.type[T]], builtins.type[T]]:
    """``strawberry.experimental.pydantic.type`` of a :class:`bsonic.PydanticModel`, with ``ID`` for ids and references.

    The arguments are Strawberry's, and ``refs``. A field declared ``strawberry.auto`` (or every
    field of the model with ``all_fields=True``) whose type is a :class:`bsonic.ObjectId` or a
    :class:`bsonic.Ref`, alone or in an optional, a union or a list, becomes a GraphQL ``ID``, and
    ``from_pydantic()`` gives the id a reference holds. A field you annotate yourself is left as you
    declared it.

    Type checkers see the decorated class as the class you wrote, so its name works in
    annotations, with a keyword-only ``__init__`` of the fields it declares, as Strawberry makes it
    (to them, a declared field stays required where the model gives it a default, and a class of
    ``all_fields=True`` takes no arguments). None sees the ``from_pydantic()`` and
    ``to_pydantic()`` methods that the decorator adds: call :func:`from_pydantic` and
    :func:`to_pydantic` of this module, which every checker types (``from_pydantic(AuthorType,
    author)`` is an ``AuthorType``), or mark the methods' calls ``# type: ignore[attr-defined]``,
    and ``# ty: ignore[missing-attribute]`` for ty.

    ``refs`` makes reference fields the object types of their targets instead
    (``refs={"customer": CustomerType}``): the field is then a resolver that reads the documents
    through the request's :func:`ref_loader` (one query per model for every reference the
    request asks for, made when first needed and kept in the request's context: a dict, or an
    object that takes attributes; its ``client``, when it has one, reads), or none when the
    instance's references were loaded with its read (``Query.fetch()``). A ``Ref[Customer]`` is
    ``CustomerType`` (``null`` when the customer was deleted), a list of references a list
    without the deleted ones. The field keeps the GraphQL name and description Strawberry gives it
    without ``refs``: its pydantic alias (unless ``use_pydantic_alias=False``) and its description.
    A target that is a native model (``bsonic.Model``), which has no type of this decorator, takes
    a Strawberry type written by hand and the function that builds it from a document:
    ``refs={"venue": (VenueType, venue_type)}`` (the function may be given for any target).

    A reference to one of several models (``bsonic.Ref[Post] | bsonic.Ref[Photo]``, alone, optional
    or in a list) takes one of those for each model, in the union's order:
    ``refs={"target": (PostType, PhotoType)}`` makes the field the GraphQL union of the types
    (``PostTypePhotoType``, which a query reads with fragments: ``... on PostType { title }``), and
    each reference is read through the loader of the model it names.

    Example::

        @bsonic.strawberry.type(model=Order, refs={"customer": CustomerType})
        class OrderType:
            number: strawberry.auto
            customer: strawberry.auto  # CustomerType, read by the request's loader

    Raises:
        TypeError: ``model`` is not a :class:`bsonic.PydanticModel`; or a name of ``refs`` is not
            a field of references of the model that the class declares ``strawberry.auto``, its type
            is not a Strawberry type of the references' target (a native target's is a pair of a
            Strawberry type and a function), or the type is an input; of a union of references,
            ``refs`` does not give one type of each model, in its order, each its own.
    """
    return _decorate(
        _strawberry_type,
        model,
        all_fields,
        {
            "name": name,
            "is_input": is_input,
            "is_interface": is_interface,
            "description": description,
            "directives": directives,
            "include_computed": include_computed,
            "use_pydantic_alias": use_pydantic_alias,
        },
        refs,
    )


# Strawberry makes the class a dataclass with a keyword-only __init__ of its fields, as strawberry.type does.
@dataclass_transform(order_default=False, kw_only_default=True, field_specifiers=(strawberry.field, StrawberryField))
def input[T](
    model: builtins.type[PydanticModel],
    *,
    name: str | None = None,
    is_interface: bool = False,
    description: str | None = None,
    directives: Sequence[object] | None = (),
    all_fields: bool = False,
    use_pydantic_alias: bool = True,
) -> Callable[[builtins.type[T]], builtins.type[T]]:
    """``strawberry.experimental.pydantic.input`` for a :class:`bsonic.PydanticModel`: :func:`type` of an input type.

    ``to_pydantic()`` hands a reference's ``ID`` to the model, which validates it as it validates
    the id in a request body. A field whose model default comes from a factory (the id, a
    timestamp) is optional in the schema, without a default: each input that leaves it out, or
    gives ``null``, takes a new value of the factory (Strawberry alone shows one value, made when
    the schema is built, which every request would get). A factory of an empty container keeps its
    default.
    """
    return _decorate(
        _strawberry_input,
        model,
        all_fields,
        {
            "name": name,
            "is_interface": is_interface,
            "description": description,
            "directives": directives,
            "use_pydantic_alias": use_pydantic_alias,
        },
    )


def _model_of(cls: object, helper: str, given: str) -> builtins.type[Any]:
    """The model of a class made by :func:`type` or :func:`input`; refuses any other class.

    ``given`` says what the caller was given (the class, or an instance of it), for the message.
    """
    model = getattr(cls, "_bsonic_model", None) if isinstance(cls, builtins.type) else None
    if model is None:
        raise TypeError(
            f"bsonic.strawberry.{helper}() takes {'an object of ' if helper == 'to_pydantic' else ''}a class made "
            f"by bsonic.strawberry.type() or input(), got {given}: decorate the class with "
            "@bsonic.strawberry.type(model=...) or @bsonic.strawberry.input(model=...)"
        )
    return model


def from_pydantic[T](cls: builtins.type[T], instance: PydanticModel, /, extra: dict[str, Any] | None = None) -> T:
    """``cls.from_pydantic(instance, extra)``, typed: the instance of ``cls`` that shows ``instance``.

    The ``from_pydantic()`` method that :func:`type` and :func:`input` add is one no type checker
    sees (they see the class as written); this calls it, and every checker reads the result as
    ``cls``. It does exactly what the method does.

    Example::

        author = await Author.create(client, name="Ada")
        shown = bsonic_strawberry.from_pydantic(AuthorType, author)  # an AuthorType

    Raises:
        TypeError: ``cls`` was not made by :func:`type` or :func:`input`.
    """
    given = cls.__name__ if isinstance(cls, builtins.type) else f"{builtins.type(cls).__name__} {cls!r}"
    _model_of(cls, "from_pydantic", given)
    converted: T = cls.from_pydantic(instance, extra)  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
    return converted


def to_pydantic[M: PydanticModel](value: object, model: builtins.type[M], /, **kwargs: Any) -> M:
    """``value.to_pydantic(**kwargs)``, typed: the ``model`` instance an object of :func:`type` or :func:`input` gives.

    The ``to_pydantic()`` method that the decorators add is one no type checker sees; this calls it,
    and every checker reads the result as ``model``, which must be the model the class of ``value``
    was made for (or a base class of it). It does exactly what the method does: an input's values
    validated by the model, or, for an object made by ``from_pydantic()`` of a stored instance, that
    instance with the edited fields.

    Example::

        edited = bsonic_strawberry.to_pydantic(shown, Author, name="Grace")  # an Author
        await edited.save()  # the instance shown came from: its document is updated

    Raises:
        TypeError: the class of ``value`` was not made by :func:`type` or :func:`input`, or for a
            model that is not ``model`` or a subclass of it.
    """
    kind = builtins.type(value)
    made_for = _model_of(kind, "to_pydantic", f"an instance of {kind.__name__}")
    if not (isinstance(model, builtins.type) and issubclass(made_for, model)):
        raise TypeError(
            f"bsonic.strawberry.to_pydantic(): {kind.__name__} was made for {made_for.__name__}, not "
            f"{getattr(model, '__name__', repr(model))}: give its model, to_pydantic(value, {made_for.__name__})"
        )
    converted: M = value.to_pydantic(**kwargs)  # type: ignore[attr-defined]  # ty: ignore[unresolved-attribute]
    return converted


def ref_loader[M, T](
    convert: Callable[[M], T],
    *,
    client: Client | Session | None = None,
) -> DataLoader[Ref[Any], T | None]:
    """A Strawberry ``DataLoader`` of the documents that references point to: one query per model per pass.

    The resolvers of a request ask ``await loader.load(ref)`` for each reference they meet, and
    the loader reads all of those of one pass of the event loop with :func:`bsonic.fetch_refs`
    (one query for each model, each id once). ``convert`` turns a document into what the resolver
    returns (``functools.partial(bsonic.strawberry.from_pydantic, AuthorType)``, which type checkers
    type, where ``AuthorType.from_pydantic`` is a method none of them sees); a reference whose
    document is gone loads ``None``.
    Make one loader per request, as a loader caches what it loaded.

    Args:
        convert: Called with each document found.
        client: The client or session to read through. By default, the current client.
    """

    async def load(refs: list[Ref[Any]]) -> list[T | None]:
        found = await fetch_refs(refs, client=client)
        return [convert(found[ref]) if ref in found else None for ref in refs]

    return DataLoader(load_fn=load)
