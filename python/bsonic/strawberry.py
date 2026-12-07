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

A reference is exposed as the id of what it refers to, as it is in JSON; the object itself is a
resolver that reads it in one query for all the references a request asks for
(:func:`ref_loader`, over :func:`bsonic.fetch_refs`).
"""

from __future__ import annotations

import collections.abc
import functools
import operator
import types
import typing
from typing import TYPE_CHECKING, Any, Union

try:
    import strawberry
    from strawberry.dataloader import DataLoader
    from strawberry.experimental.pydantic import input as _strawberry_input
    from strawberry.experimental.pydantic import type as _strawberry_type
except ImportError as error:  # pragma: no cover - exercised by installing without the extra
    raise ImportError("bsonic.strawberry needs Strawberry: install it with `uv add 'bsonic[strawberry]'`") from error

from bsonic.refs import Ref, fetch_refs
from bsonic.types import ObjectId

if TYPE_CHECKING:
    import builtins
    from collections.abc import Callable, Sequence

    from strawberry.experimental.pydantic.conversion_types import StrawberryTypeFromPydantic

    from bsonic._pydantic import PydanticModel
    from bsonic.client import Client
    from bsonic.session import Session

__all__ = ["input", "ref_loader", "type"]

_SEQUENCES = (list, set, frozenset, collections.abc.Sequence, collections.abc.Set, collections.abc.Collection)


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


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


_MISSING: Any = _Missing()


def _ids(value: Any) -> Any:
    """What a field of ``ID`` holds: a reference as the id it refers to, in lists too."""
    if isinstance(value, Ref):
        return value.id
    if isinstance(value, list | tuple | set | frozenset):
        return [_ids(item) for item in value]
    return value


def _decorate(
    wrap: Callable[..., Any],
    model: builtins.type[Any],
    all_fields: bool,
    options: dict[str, Any],
) -> Callable[[builtins.type[Any]], builtins.type[Any]]:
    from strawberry.types.auto import StrawberryAuto

    def decorate(cls: builtins.type[Any]) -> builtins.type[Any]:
        annotations = cls.__annotations__  # the dict Strawberry reads: edited in place
        fields = getattr(model, "model_fields", None)
        if fields is None:
            raise TypeError(f"bsonic.strawberry takes a bsonic.PydanticModel, got {model!r}")
        changed: dict[str, Any] = {}
        for name, info in fields.items():
            current = annotations.get(name, _MISSING)
            if current is _MISSING:
                if not all_fields:
                    continue
            elif not isinstance(current, StrawberryAuto):
                continue
            replaced = _graphql(info.annotation)
            if replaced is _MISSING:
                continue
            annotations[name] = replaced
            changed[name] = info.annotation
        built = wrap(model=model, all_fields=all_fields, **options)(cls)
        if changed:
            _convert_references(built, list(changed))
            _convert_ids(built, changed)
        return built

    return decorate


def _convert_references(cls: builtins.type[Any], names: list[str]) -> None:
    """Has ``cls.from_pydantic`` give the ids of the references, which a GraphQL ``ID`` serializes as text."""
    original = cls.from_pydantic

    def from_pydantic(instance: Any, extra: dict[str, Any] | None = None) -> Any:
        built = original(instance, extra)
        for name in names:
            value = getattr(built, name, None)
            converted = _ids(value)
            if converted is not value:
                setattr(built, name, converted)
        return built

    cls.from_pydantic = staticmethod(from_pydantic)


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


def type[M: PydanticModel](
    model: builtins.type[M],
    *,
    name: str | None = None,
    is_input: bool = False,
    is_interface: bool = False,
    description: str | None = None,
    directives: Sequence[object] | None = (),
    all_fields: bool = False,
    include_computed: bool = False,
    use_pydantic_alias: bool = True,
) -> Callable[..., builtins.type[StrawberryTypeFromPydantic[M]]]:
    """``strawberry.experimental.pydantic.type`` of a :class:`bsonic.PydanticModel`, with ``ID`` for ids and references.

    The arguments are Strawberry's. A field declared ``strawberry.auto`` (or every field of the
    model with ``all_fields=True``) whose type is a :class:`bsonic.ObjectId` or a
    :class:`bsonic.Ref`, alone or in an optional, a union or a list, becomes a GraphQL ``ID``, and
    ``from_pydantic()`` gives the id a reference holds. A field you annotate yourself is left as you
    declared it.

    Raises:
        TypeError: ``model`` is not a :class:`bsonic.PydanticModel`.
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
    )


def input[M: PydanticModel](
    model: builtins.type[M],
    *,
    name: str | None = None,
    is_interface: bool = False,
    description: str | None = None,
    directives: Sequence[object] | None = (),
    all_fields: bool = False,
    use_pydantic_alias: bool = True,
) -> Callable[..., builtins.type[StrawberryTypeFromPydantic[M]]]:
    """``strawberry.experimental.pydantic.input`` for a :class:`bsonic.PydanticModel`: :func:`type` of an input type.

    ``to_pydantic()`` hands a reference's ``ID`` to the model, which validates it as it validates
    the id in a request body.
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


def ref_loader[M, T](
    convert: Callable[[M], T],
    *,
    client: Client | Session | None = None,
) -> DataLoader[Ref[Any], T | None]:
    """A Strawberry ``DataLoader`` of the documents that references point to: one query per model per pass.

    The resolvers of a request ask ``await loader.load(ref)`` for each reference they meet, and
    the loader reads all of those of one pass of the event loop with :func:`bsonic.fetch_refs`
    (one query for each model, each id once). ``convert`` turns a document into what the resolver
    returns (``AuthorType.from_pydantic``); a reference whose document is gone loads ``None``.
    Make one loader per request, as a loader caches what it loaded.

    Args:
        convert: Called with each document found.
        client: The client or session to read through. By default, the current client.
    """

    async def load(refs: list[Ref[Any]]) -> list[T | None]:
        found = await fetch_refs(refs, client=client)
        return [convert(found[ref]) if ref in found else None for ref in refs]

    return DataLoader(load_fn=load)
