"""Prototype: decoding plans for dataclasses and pydantic models, resolved once per class.

``plan_for(cls)`` reads a class's fields and their annotations once and hands Rust a plan: the
attribute and BSON key of each field, the type it accepts (nested models get their own plans),
and how values are stored (instance ``__dict__``, ``__slots__`` offsets, or pydantic's
``model_construct()`` layout). Decoding then runs no Python code per document.
"""

from __future__ import annotations

import dataclasses
import datetime
import types
import typing
from typing import Any

from ._native import (  # noqa: F401
    LIMITED_API,
    ObjectId,
    Plan,
    configure,
    decode_dicts,
    decode_dicts_bson_crate,
    decode_models,
    encode_dicts,
    encode_model,
    encode_models,
)

try:  # the bench modules exist only in the full build (not in every experiment)
    from ._native import (  # noqa: F401
        Client,
        attached_ns,
        decode_dicts_parallel,
        decode_on_thread,
        noop,
        set_step_budget,
        start_decode_thread,
    )
except ImportError:  # pragma: no cover
    pass

MISSING = object()

_OBJECT_ID_TYPES: tuple[type, ...] = (ObjectId,)
try:
    import bson

    _OBJECT_ID_TYPES += (bson.ObjectId,)
except ImportError:  # pragma: no cover
    pass


def _is_pydantic(cls: type) -> bool:
    return hasattr(cls, "__pydantic_fields__")


def pydantic_construct_is_exact(cls: type) -> tuple[bool, str]:
    """Whether building instances as ``model_construct()`` does gives what ``model_validate()``
    would, for values that already have the declared types: no validators, no post-init hook, no
    private attributes, no extra fields kept, no constraints or custom types on fields."""
    decorators = cls.__pydantic_decorators__
    for kind in ("validators", "field_validators", "root_validators", "model_validators"):
        if getattr(decorators, kind, None):
            return False, f"has {kind}"
    if cls.__pydantic_post_init__:
        return False, "has model_post_init"
    if cls.__private_attributes__:
        return False, "has private attributes"
    if cls.model_config.get("extra") == "allow":
        return False, "keeps extra fields"
    for name, field in cls.model_fields.items():
        if field.metadata:
            return False, f"field {name} has constraints"
        if field.default_factory is not None:
            return False, f"field {name} has a default factory"
    return True, ""


def _kind(annotation: Any, storage: str | None, cache: dict[type, Plan]) -> Any:
    origin = typing.get_origin(annotation)
    if annotation is str:
        return "str"
    if annotation is bool:
        return "bool"
    if annotation is int:
        return "int"
    if annotation is float:
        return "float"
    if annotation is datetime.datetime:
        return "datetime"
    if annotation is Any:
        return "any"
    if isinstance(annotation, type) and issubclass(annotation, _OBJECT_ID_TYPES):
        return "objectid"
    if origin is list:
        (inner,) = typing.get_args(annotation)
        return ("list", _kind(inner, storage, cache))
    if origin in (typing.Union, types.UnionType):
        args = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(args) == 1 and len(typing.get_args(annotation)) == 2:
            return ("optional", _kind(args[0], storage, cache))
    if isinstance(annotation, type) and (dataclasses.is_dataclass(annotation) or _is_pydantic(annotation)):
        return plan_for(annotation, storage, _cache=cache)
    raise TypeError(f"the spike has no kind for {annotation!r}")


def plan_for(cls: type, storage: str | None = None, *, _cache: dict[type, Plan] | None = None) -> Plan:
    """The decoding plan of a dataclass or pydantic model (and of the models it nests).

    ``storage`` (for dataclasses): ``"dict"``, ``"setattr"`` or ``"slots"``; by default
    ``"slots"`` for classes with ``__slots__`` and ``"dict"`` otherwise. Pydantic models use
    ``"pydantic"`` (refused when ``model_construct()`` would not match ``model_validate()``).
    """
    cache = {} if _cache is None else _cache
    if cls in cache:
        return cache[cls]
    fields: list[tuple[str, str, Any, Any]] = []
    if _is_pydantic(cls):
        exact, reason = pydantic_construct_is_exact(cls)
        if not exact:
            raise TypeError(f"{cls.__name__}: model_construct() is not exact ({reason}); validate instead")
        own = "pydantic"
        for name, field in cls.model_fields.items():
            default = MISSING if field.is_required() else field.default
            key = field.alias or name
            fields.append((name, key, _kind(field.annotation, storage, cache), default))
    elif dataclasses.is_dataclass(cls):
        own = storage or ("slots" if "__slots__" in cls.__dict__ else "dict")
        if own == "slots" and "__slots__" not in cls.__dict__:
            own = "dict"
        if own == "dict" and "__slots__" in cls.__dict__:
            own = "slots"
        if own == "slots" and LIMITED_API:
            own = "setattr"  # the stable ABI hides member offsets
        hints = typing.get_type_hints(cls)
        for field in dataclasses.fields(cls):
            if field.default is not dataclasses.MISSING:
                default = field.default
            elif field.default_factory is not dataclasses.MISSING:
                raise TypeError("the spike has no default factories")
            else:
                default = MISSING
            key = "_id" if field.name == "id" else field.name
            fields.append((field.name, key, _kind(hints[field.name], storage, cache), default))
    else:
        raise TypeError(f"{cls!r} is neither a dataclass nor a pydantic model")
    plan = Plan(cls, fields, own, MISSING)
    cache[cls] = plan
    return plan
