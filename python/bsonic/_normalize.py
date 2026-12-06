"""What a write leaves of the containers of a native instance: their values as a read returns them.

Assigning a field normalizes its value (a datetime in UTC to the millisecond, an ``int`` of a
``float`` field as a float), but a container edited in place (``instance.times.append(moment)``) is
not seen: the document stores the normalized value, so after a write the instance would differ
from what a read of it returns. A write walks the fields that can hold such values in containers
(:attr:`bsonic._schema.Schema.forms`, empty for most models, which pay nothing) and fixes them in
place, as ``bsonic._pydantic`` does for pydantic models.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

from bsonic._schema import Schema, _check_decimal, _check_float, schema_of
from bsonic.attributes import MISSING

#: The kinds whose values a read returns differently from how a program may hold them.
_UTC = _dt.UTC
_PLAIN = frozenset({tuple, set, frozenset})
_LEAVES = frozenset({"datetime", "timedelta", "float", "decimal", "any"})
_SEQUENCES = frozenset({"list", "tuple", "set", "frozenset"})


def _holds(kind: Any, seen: set[type]) -> bool:
    """Whether values of ``kind`` can hold, inside a container or an embedded document, something a read changes."""
    if isinstance(kind, str):
        return kind in _LEAVES
    form = kind[0]
    if form in _SEQUENCES or form in ("optional", "dict"):
        return _holds(kind[1], seen)
    if form == "union":
        return any(_holds(member, seen) for member in kind[2])
    if form == "document":
        return _document_holds(kind[1].cls, seen)
    if form == "tagged":
        return any(_document_holds(plan.cls, seen) for plan in kind[3].values())
    return False  # codecs store their own forms; enums, literals, references and the rest read back as they are


def _document_holds(cls: type, seen: set[type]) -> bool:
    if cls in seen:
        return False
    seen.add(cls)
    return any(_holds(spec.type.kind, seen) for spec in schema_of(cls).fields.values())


def _is_container(kind: Any) -> bool:
    """Whether a field of ``kind`` holds something that assigning it did not fix: a container, a document, ``Any``."""
    if isinstance(kind, str):
        return kind == "any"
    form = kind[0]
    if form == "optional":
        return _is_container(kind[1])
    if form == "union":
        return any(_is_container(member) for member in kind[2])
    return form in _SEQUENCES or form in ("dict", "document", "tagged")


def forms_of(schema: Schema) -> tuple[tuple[str, Any], ...]:
    """The fields of a class that a write fixes, as ``(name, kind)``: containers of datetimes, floats and the like."""
    return tuple(
        (name, spec.type.kind)
        for name, spec in schema.fields.items()
        if _is_container(spec.type.kind) and _holds(spec.type.kind, set())
    )


def stored_forms(instance: Any, forms: tuple[tuple[str, Any], ...]) -> None:
    """Fixes the containers of ``instance`` (the ``forms`` of its schema) to what a read returns, in place."""
    for name, kind in forms:
        value = _slot(instance, name)
        if value is not MISSING:
            fixed = _fix(kind, value)
            if fixed is not value:
                object.__setattr__(instance, name, fixed)


def _slot(instance: object, name: str) -> Any:
    try:
        return object.__getattribute__(instance, name)
    except AttributeError:
        return MISSING


def _fix(kind: Any, value: Any) -> Any:
    """``value`` as a read returns it: lists, dicts, sets and documents are fixed in place, other values returned."""
    if isinstance(kind, str):
        return _fix_leaf(kind, value)
    form = kind[0]
    if form == "optional":
        return value if value is None else _fix(kind[1], value)
    if form == "list":
        if type(value) is list:
            inner = kind[1]
            if inner == "datetime":  # the common case, looked at without a call per item
                for position, item in enumerate(value):
                    if item.__class__ is not _dt.datetime or item.tzinfo is not _UTC or item.microsecond % 1000:
                        value[position] = _fix_leaf("datetime", item)
            elif inner == "float":
                for position, item in enumerate(value):
                    if item.__class__ is not float:
                        value[position] = _fix_leaf("float", item)
            else:
                for position, item in enumerate(value):
                    fixed = _fix(inner, item)
                    if fixed is not item:
                        value[position] = fixed
        return value
    if form == "dict":
        if type(value) is dict:
            inner = kind[1]
            for key, item in value.items():
                fixed = _fix(inner, item)
                if fixed is not item:
                    value[key] = fixed
        return value
    if form in ("set", "frozenset", "tuple"):
        if type(value) in _PLAIN:  # (a NamedTuple or another subclass is not rebuilt from a list)
            items = [_fix(kind[1], item) for item in value]
            if any(new is not old for new, old in zip(items, value, strict=True)):
                if type(value) is set:
                    value.clear()
                    value.update(items)
                    return value
                return type(value)(items)
        return value
    if form in ("document", "tagged"):
        _fix_document(value)
        return value
    if form == "union":
        for member in kind[2]:
            fixed = _fix_member(member, value)
            if fixed is not value:
                return fixed
        return value
    return value


def _fix_member(kind: Any, value: Any) -> Any:
    """What a member of a union does to ``value``: only members of the value's own shape look at it."""
    if isinstance(kind, str):
        return _fix_leaf(kind, value) if kind in ("datetime", "timedelta") else value
    form = kind[0]
    if (
        (form in ("list", "dict", "document", "tagged", "optional", "union"))
        or (form == "tuple" and isinstance(value, tuple))
        or (form in ("set", "frozenset") and isinstance(value, (set, frozenset)))
    ):
        return _fix(kind, value)
    return value


def _fix_document(value: Any) -> None:
    schema = type.__getattribute__(type(value), "__dict__").get("__bsonic_schema__")
    if schema is not None:
        forms = schema.forms
        if forms:
            stored_forms(value, forms)


def _fix_leaf(kind: str, value: Any) -> Any:
    """A datetime, timedelta, float or decimal as a read returns it; ``Any`` values are walked."""
    try:
        if kind == "datetime":
            if isinstance(value, _dt.datetime) and (value.tzinfo is not _dt.UTC or value.microsecond % 1000):
                return _stored_datetime(value)
        elif kind == "timedelta":
            if isinstance(value, _dt.timedelta) and value.microseconds % 1000:
                return _dt.timedelta(
                    days=value.days, seconds=value.seconds, microseconds=value.microseconds - value.microseconds % 1000
                )
        elif kind == "float":
            if type(value) is int:
                return _check_float(value)
        elif kind == "decimal":
            if type(value) is int:
                return _check_decimal(value)
        elif kind == "any":
            return _fix_any(value)
    except (ValueError, OverflowError):
        pass  # the write took it, so a read returns it: leave what is not ours to fix
    return value


def _stored_datetime(value: _dt.datetime) -> _dt.datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    value = value.astimezone(_dt.UTC)
    microsecond = value.microsecond
    return value.replace(microsecond=microsecond - microsecond % 1000) if microsecond % 1000 else value


def _fix_any(value: Any) -> Any:
    """The datetimes and timedeltas of an ``Any`` value as a read returns them (lists and dicts in place)."""
    if isinstance(value, _dt.datetime):
        return _fix_leaf("datetime", value)
    if isinstance(value, _dt.timedelta):
        return _fix_leaf("timedelta", value)
    if type(value) is list:
        for position, item in enumerate(value):
            fixed = _fix_any(item)
            if fixed is not item:
                value[position] = fixed
    elif type(value) is dict:
        for key, item in value.items():
            fixed = _fix_any(item)
            if fixed is not item:
                value[key] = fixed
    elif type(value) in _PLAIN:
        items = [_fix_any(item) for item in value]
        if any(new is not old for new, old in zip(items, value, strict=True)):
            return type(value)(items)
    return value
