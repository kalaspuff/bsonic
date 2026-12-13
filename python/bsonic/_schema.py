"""Model schemas: each field's type resolved from its annotation, its validation, and its plan.

A model's schema is built once, when its class is defined (or on first use, when an annotation
names a class that is defined later). For each field it holds:

* a :class:`TypeSpec`: how values are checked when they are assigned (``check``) and the *kind*
  that the class's :class:`~bsonic._core.DocumentPlan` reads and writes them with in Rust;
* the field's options from its specifier (:class:`~bsonic.attributes.FieldInfo`);
* what a stored document without the field reads as.

Decoding never runs this module's checks: Rust checks each stored value against its field's kind,
exactly (docs/design/api.md section 3.4).
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import enum
import functools
import os
import re
import sys
import threading
import types
import typing
import uuid
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, override

from bsonic._core import DocumentPlan, EncodedValue, ObjectId, Ref, ValueKind
from bsonic._delete_rules import check_fields, check_files
from bsonic._utils import with_article
from bsonic.attributes import MISSING, ChosenBy, FieldInfo, Role
from bsonic.codecs import EpochMillisCodec, type_codec
from bsonic.errors import FieldError, problem_text, validation_error
from bsonic.types import Binary

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from bsonic import models
    from bsonic.codecs import Codec

__all__ = ["FieldSpec", "Invalid", "Schema", "TypeSpec", "UnsupportedType", "schema_of"]

UTC: Final = _dt.UTC
_INT64_MIN: Final = -(2**63)
_INT64_MAX: Final = 2**63 - 1

#: The BSON types (as ``$type`` names them) that values of a kind are stored as.
_ALL_BSON: Final = frozenset({"*"})
#: Those of :class:`bsonic.EpochMillisCodec`: a write stores a long, a read takes the others too.
_EPOCH_MILLIS_BSON: Final = frozenset({"int", "long", "double"})


# ---- problems ------------------------------------------------------------------------------


class Key(str):
    """A key of a ``dict`` field, in the path of a problem (shown as ``[…]`` in messages)."""

    __slots__ = ()


#: A step of a path into a value: a field's name, a position in a list, or a key of a dict.
type Segment = str | int | Key


class Invalid(Exception):  # noqa: N818 - internal, never raised to applications
    """Problems found inside a value: ``(path into the value, message)`` pairs."""

    def __init__(self, problems: list[tuple[tuple[Segment, ...], str]]) -> None:
        super().__init__(problems)
        self.problems = problems


def render(path: Iterable[Segment], *, mask: bool = False) -> str:
    """A path as text: ``address.city``, ``tags[2]``, ``labels['de']`` (``labels[…]`` with ``mask``)."""
    text = ""
    for segment in path:
        if isinstance(segment, int):
            text += f"[{segment}]"
        elif isinstance(segment, Key):
            text += "[…]" if mask else f"[{str(segment)!r}]"
        else:
            text = f"{text}.{segment}" if text else segment
    return text


def _collect(
    problems: list[tuple[tuple[Segment, ...], str]] | None, segment: Segment, error: ValueError | Invalid
) -> list[tuple[tuple[Segment, ...], str]]:
    found = problems if problems is not None else []
    if isinstance(error, Invalid):
        found.extend(((segment, *path), message) for path, message in error.problems)
    else:
        found.append(((segment,), str(error)))
    return found


def field_errors(name: str, error: ValueError | Invalid, value: Any) -> list[FieldError]:
    """The :class:`FieldError` objects of a problem with the field ``name``."""
    if isinstance(error, Invalid):
        return [FieldError(render((name, *path)), message) for path, message in error.problems]
    return [FieldError(name, str(error), value)]


def raise_invalid(model: type, errors: Sequence[FieldError]) -> typing.NoReturn:
    """Raises the :class:`~bsonic.ValidationError` of ``errors`` (dict keys masked in the message)."""
    summary = "; ".join(problem_text(mask_keys(error.path), error.message) for error in errors)
    raise validation_error(f"{model.__name__} is invalid: {summary}", errors)


_KEY_IN_PATH: Final = re.compile(r"\[(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")\]")


def mask_keys(path: str) -> str:
    """``path`` with its dict keys masked (``labels[…]``): keys may hold personal data."""
    return _KEY_IN_PATH.sub("[…]", path)


# ---- types ---------------------------------------------------------------------------------


class TypeSpec:
    """How the values of one annotation are checked, described and stored.

    Attributes:
        name: How messages name the type (``"int"``, ``"list[str]"``, ``"Address | None"``).
        kind: What the Rust plan reads and writes (see ``Kind::parse`` in crates/bsonic-py).
        check: Validates a value and returns it normalized (``ValueError`` or :class:`Invalid`).
        accepts: Whether a value is of this type as it is (unions pick their member with it).
        bson: The BSON types its values are stored as (``{"*"}``: any).
        nullable: Whether ``None`` is a value (``X | None``).
        documents: The embedded document classes it refers to (their plans must be defined).
        literal: The values of a ``Literal`` (``None`` for other types).
        sized: Whether values have a length (``min_length=`` and ``max_length=`` apply).
        members: The types of a union's members.
        form: What the type is: the first item of ``kind`` (``"list"``, ``"optional"``, ...), or
            ``kind`` itself (``"str"``).
        element: The type of the elements of a list, tuple or set, or of a dict's values.
        inner: The type of ``X | None``'s values other than ``None``.
    """

    __slots__ = (
        "_chooses",
        "_refs",
        "accepts",
        "bson",
        "check",
        "documents",
        "element",
        "form",
        "inner",
        "kind",
        "literal",
        "members",
        "name",
        "nullable",
        "sized",
        "value_kind",
    )

    def __init__(
        self,
        name: str,
        kind: str | tuple[Any, ...],
        check: Callable[[Any], Any],
        accepts: Callable[[Any], bool],
        bson: frozenset[str],
        *,
        nullable: bool = False,
        documents: tuple[type, ...] = (),
        literal: tuple[Any, ...] | None = None,
        sized: bool = False,
        element: TypeSpec | None = None,
        inner: TypeSpec | None = None,
        members: tuple[TypeSpec, ...] = (),
    ) -> None:
        self.name = name
        self.kind = kind
        self.check = check
        self.accepts = accepts
        self.bson = bson
        self.nullable = nullable
        self.documents = documents
        self.literal = literal
        self.sized = sized
        self.form: str = kind if isinstance(kind, str) else kind[0]
        self.element = element
        self.inner = inner
        self.members = members
        self.value_kind: ValueKind | None = None
        self._refs: bool | None = None
        self._chooses: bool | None = None

    def holds_refs(self) -> bool:
        """Whether values of the type can hold a :class:`bsonic.Ref` (of a ``Ref`` type, or in an embedded document)."""
        found = self._refs
        if found is None:
            found = self._refs = _may_hold_refs(self, set())
        return found

    def holds_choices(self) -> bool:
        """Whether values of the type can hold a union of documents told apart by a function, at any depth."""
        found = self._chooses
        if found is None:
            found = self._chooses = _may_choose(self, frozenset())
        return found

    def encode(self, value: Any, what: object, checked: bool = False, depth: int = 1) -> EncodedValue:
        """``value`` (checked already) encoded as this type stores it, for a filter or an update.

        ``checked`` is for a value that a write stores (an update action's, never a condition's):
        the discriminator functions of the unions it holds are checked against what it is stored
        as, as a write of an instance checks them. ``depth`` is the level an update stores the
        value at (``1``: a field of the document; one more for each document or array holding
        it), so that its nesting is limited as a write of the whole document limits it.

        Raises:
            InvalidDocumentError: The value is not of the type, holds a key that MongoDB would read
                as an operator or a path, or (``checked``) would read back as another member of a
                union told apart by a function; ``what`` names it in the message (a ``str``, or an
                object whose ``repr()`` does, taken only then).
        """
        value_kind = self.value_kind
        if value_kind is None:
            value_kind = self.value_kind = ValueKind(self.kind)
        if checked:
            chooses = self._chooses
            if chooses is None:
                chooses = self.holds_choices()
            if chooses:
                return value_kind.encode_stored(value, what, depth)
        return value_kind.encode(value, what, depth)

    def __repr__(self) -> str:
        return f"TypeSpec({self.name})"


def _got(value: Any) -> str:
    return type(value).__name__


def _check_any(value: Any) -> Any:
    return value


def _check_str(value: Any) -> str:
    if type(value) is str:
        return value
    if isinstance(value, str):  # a StrEnum member, a str subclass: stored, and read back, as str
        return str.__str__(value)
    raise ValueError(f"expected str, got {_got(value)}")


def _check_int(value: Any) -> int:
    if type(value) is not int:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"expected int, got {_got(value)}")
        value = int.__index__(value)  # an IntEnum member: stored, and read back, as int
    if not _INT64_MIN <= value <= _INT64_MAX:
        raise ValueError("integers must fit in 64 bits (-2**63 to 2**63 - 1); store larger ones as Decimal or str")
    return value


def _check_float(value: Any) -> float:
    if type(value) is float:
        return value
    if isinstance(value, float):
        return float(value)
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            converted = float(value)
        except OverflowError:
            raise ValueError("the integer is too large for a float") from None
        if int(converted) != value:  # beyond 2**53, a double holds only some integers: never round one
            raise ValueError(
                "the integer cannot be stored exactly as a float (a double holds every integer up to 2**53): "
                "store it as int or Decimal, or pass a float"
            )
        return converted
    raise ValueError(f"expected float, got {_got(value)}")


def _check_decimal(value: Any) -> Decimal:
    if not isinstance(value, Decimal):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"expected Decimal, got {_got(value)}")
        value = Decimal(value)
    if value.is_finite():
        _, digits, exponent = value.as_tuple()
        if len(digits) > 34 or not -6176 <= int(exponent) <= 6111:
            raise ValueError(
                "cannot be stored exactly as a BSON decimal128 (34 significant digits, exponents -6176 to 6111)"
            )
    elif value.is_nan() and (value.is_snan() or value.is_signed() or value.as_tuple().digits):
        # decimal128 stores every NaN as the same quiet one.
        raise ValueError("cannot be stored exactly as a BSON decimal128: use Decimal('NaN'), quiet, unsigned, plain")
    return value


def _check_bool(value: Any) -> bool:
    if value is True or value is False:
        return value
    raise ValueError(f"expected bool, got {_got(value)}")


def _check_bytes(value: Any) -> bytes:
    if type(value) is bytes:
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise ValueError(f"expected bytes, got {_got(value)}")


def _check_binary(value: Any) -> Binary:
    if isinstance(value, Binary):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(f"expected Binary, got {_got(value)}: wrap it as bsonic.Binary(data, subtype)")
    raise ValueError(f"expected Binary, got {_got(value)}")


def _check_datetime(value: Any) -> _dt.datetime:
    if not isinstance(value, _dt.datetime):
        raise ValueError(f"expected datetime, got {_got(value)}")
    if value.tzinfo is not UTC:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "datetimes must be aware (have a time zone), such as datetime.now(UTC): "
                "BSON stores UTC, and a naive datetime does not say which time it is"
            )
        try:
            value = value.astimezone(UTC)
        except OverflowError:
            raise ValueError(
                "is outside the years 1 to 9999 in UTC, which Python's datetime holds: bsonic could not read it back"
            ) from None
    microsecond = value.microsecond
    if microsecond % 1000:  # BSON dates hold milliseconds: the instance holds what a read returns
        value = value.replace(microsecond=microsecond - microsecond % 1000)
    return value


def _check_date(value: Any) -> _dt.date:
    if type(value) is _dt.date:
        return value
    if isinstance(value, _dt.datetime):
        raise ValueError("expected date, got datetime (store a datetime in a datetime field, or pass value.date())")
    if isinstance(value, _dt.date):
        return _dt.date(value.year, value.month, value.day)
    raise ValueError(f"expected date, got {_got(value)}")


def _check_timedelta(value: Any) -> _dt.timedelta:
    if not isinstance(value, _dt.timedelta):
        raise ValueError(f"expected timedelta, got {_got(value)}")
    microseconds = value.microseconds
    if microseconds % 1000:  # stored as milliseconds
        value = _dt.timedelta(days=value.days, seconds=value.seconds, microseconds=microseconds - microseconds % 1000)
    return value


def _check_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            raise ValueError("expected a UUID (or its text)") from None
    raise ValueError(f"expected UUID, got {_got(value)}")


def _check_object_id(value: Any) -> ObjectId:
    if type(value) is ObjectId:
        return value
    if isinstance(value, str):
        if ObjectId.is_valid(value):
            return ObjectId(value)
        raise ValueError("expected an ObjectId (or its 24 hexadecimal digits)")
    raise ValueError(f"expected ObjectId, got {_got(value)}")


def exact_test(spec: TypeSpec, value: str, bind: Callable[[Any], str]) -> str | None:
    """A Python expression of the variable ``value``, true only of values that ``spec.check`` returns as they are.

    Generated code (a model's ``__init__``) sets such values without calling the check, and calls
    it for the others, which it normalizes or refuses: the expression must never be true of a
    value that the check would change or refuse. ``None`` when the type has none. ``bind`` gives
    the name under which the code sees an object it needs (``type``, a class): the expression uses
    no other, since a variable of the code (a field's) may have the name of a builtin.
    """
    check = spec.check
    of = f"{bind(type)}({value})"
    if check is _check_str:
        return f"{of} is {bind(str)}"
    if check is _check_int:
        return f"({of} is {bind(int)} and {_INT64_MIN} <= {value} <= {_INT64_MAX})"
    if check is _check_float:
        return f"{of} is {bind(float)}"
    if check is _check_bool:
        return f"({value} is True or {value} is False)"
    if check is _check_bytes:
        return f"{of} is {bind(bytes)}"
    if check is _check_binary:
        return f"{of} is {bind(Binary)}"
    if check is _check_object_id:
        return f"{of} is {bind(ObjectId)}"
    if check is _check_datetime:
        return f"({of} is {bind(_dt.datetime)} and {value}.tzinfo is {bind(UTC)} and not {value}.microsecond % 1000)"
    if check is _check_any:
        return "True"
    if spec.form == "document" and len(spec.documents) == 1:  # the check of _document_spec: isinstance
        return f"{of} is {bind(spec.documents[0])}"
    if spec.form == "optional" and spec.inner is not None:  # the check of _optional_spec: None, or the inner one
        inner = exact_test(spec.inner, value, bind)
        return None if inner is None else f"({value} is None or {inner})"
    return None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_date(value: Any) -> bool:
    return isinstance(value, _dt.date) and not isinstance(value, _dt.datetime)


ANY: Final = TypeSpec("Any", "any", _check_any, lambda _: False, _ALL_BSON)
_PRIMITIVES: Final[dict[Any, TypeSpec]] = {
    str: TypeSpec("str", "str", _check_str, lambda value: isinstance(value, str), frozenset({"string"}), sized=True),
    int: TypeSpec("int", "int", _check_int, _is_int, frozenset({"int", "long"})),
    float: TypeSpec("float", "float", _check_float, lambda value: isinstance(value, float), frozenset({"double"})),
    Decimal: TypeSpec(
        "Decimal", "decimal", _check_decimal, lambda value: isinstance(value, Decimal), frozenset({"decimal"})
    ),
    bool: TypeSpec("bool", "bool", _check_bool, lambda value: isinstance(value, bool), frozenset({"bool"})),
    bytes: TypeSpec(
        "bytes",
        "bytes",
        _check_bytes,
        lambda value: isinstance(value, (bytes, bytearray, memoryview)),
        frozenset({"binData"}),
        sized=True,
    ),
    Binary: TypeSpec(
        "Binary", "binary", _check_binary, lambda value: isinstance(value, Binary), frozenset({"binData"}), sized=True
    ),
    _dt.datetime: TypeSpec(
        "datetime", "datetime", _check_datetime, lambda value: isinstance(value, _dt.datetime), frozenset({"date"})
    ),
    _dt.date: TypeSpec("date", "date", _check_date, _is_date, frozenset({"date"})),
    _dt.timedelta: TypeSpec(
        "timedelta",
        "timedelta",
        _check_timedelta,
        lambda value: isinstance(value, _dt.timedelta),
        frozenset({"int", "long"}),
    ),
    uuid.UUID: TypeSpec(
        "UUID", "uuid", _check_uuid, lambda value: isinstance(value, uuid.UUID), frozenset({"binData"})
    ),
    ObjectId: TypeSpec(
        "ObjectId", "objectid", _check_object_id, lambda value: isinstance(value, ObjectId), frozenset({"objectId"})
    ),
}
_NONE: Final = TypeSpec("None", "any", lambda value: value, lambda value: value is None, frozenset({"null"}))

_TAG_TYPES: Final = (str, int, bool)
_BSON_OF_TAG: Final = {str: "string", int: "int", bool: "bool"}


def _tag_bson(values: Iterable[Any]) -> frozenset[str]:
    found: set[str] = set()
    for value in values:
        if type(value) is int:
            found.update(("int", "long"))
        else:
            found.add(_BSON_OF_TAG[type(value)])
    return frozenset(found)


def _enum_spec(cls: type[enum.Enum], where: str) -> TypeSpec:
    stored: dict[Any, enum.Enum] = {}
    seen: dict[tuple[type, Any], enum.Enum] = {}
    for member in cls:
        value = member.value
        if type(value) not in _TAG_TYPES:
            raise UnsupportedType(
                f"{where}: bsonic stores enums by their members' values, which must be str, int or bool; "
                f"{cls.__name__}.{member.name} is {with_article(type(value).__name__)} (use codec= for other enums)"
            )
        if value in stored and (type(value), value) not in seen:
            raise TypeError(f"{where}: {cls.__name__} has members whose values True and 1 (or False and 0) collide")
        stored[value] = member
        seen[type(value), value] = member
    allowed = ", ".join(repr(value) for value in stored)

    def check(value: Any) -> enum.Enum:
        if type(value) is cls or isinstance(value, cls):
            return value
        # By the type of the members' values, as reads find them: Enum(value) compares with ==,
        # which would take True for 1, 1 for True and 1.0 for 1.
        if isinstance(value, bool):
            member = seen.get((bool, value))
        elif isinstance(value, int):
            member = seen.get((int, int.__index__(value)))
        elif isinstance(value, str):
            member = seen.get((str, str.__str__(value)))
        else:
            member = None
        if member is None:
            raise ValueError(f"expected {cls.__name__} (one of {allowed}), got another {_got(value)}")
        return member

    return TypeSpec(
        cls.__name__,
        ("enum", cls.__name__, cls, stored),
        check,
        lambda value: isinstance(value, cls),
        _tag_bson(stored),
        literal=None,
    )


def _literal_spec(values: tuple[Any, ...], where: str) -> TypeSpec:
    by_key: dict[tuple[type, Any], Any] = {}
    stored: dict[Any, Any] = {}
    for value in values:
        tag = value.value if isinstance(value, enum.Enum) else value
        if type(tag) not in _TAG_TYPES:
            raise TypeError(f"{where}: Literal values must be str, int, bool or enum members, got {type(tag).__name__}")
        if tag in stored and (type(tag), tag) not in by_key:
            raise TypeError(f"{where}: the Literal values True and 1 (or False and 0) collide")
        stored[tag] = value
        by_key[type(tag), tag] = value
    name = f"Literal[{', '.join(repr(value) for value in values)}]"
    python_values = tuple(stored.values())

    def check(value: Any) -> Any:
        if isinstance(value, enum.Enum):
            if any(value is known for known in python_values):
                return value
            value = value.value
        kind = type(value)
        if kind is not str and isinstance(value, str):
            kind = str
        found = by_key.get((kind, value), MISSING)
        if found is MISSING:
            raise ValueError(f"expected {name}")
        return found

    def accepts(value: Any) -> bool:
        if isinstance(value, enum.Enum):
            return any(value is known for known in python_values)
        return (type(value), value) in by_key

    return TypeSpec(name, ("literal", name, None, stored), check, accepts, _tag_bson(stored), literal=python_values)


def _sequence_spec(origin: type, element: TypeSpec) -> TypeSpec:
    name = f"tuple[{element.name}, ...]" if origin is tuple else f"{origin.__name__}[{element.name}]"
    element_check = element.check
    plain = element is ANY
    build: Callable[[Any], Any] = origin
    sets = origin in (set, frozenset)
    accepted = (set, frozenset, list, tuple) if sets else (list, tuple)

    def check(value: Any) -> Any:
        if not isinstance(value, accepted):
            raise ValueError(f"expected {name}, got {_got(value)}")
        if plain:
            return build(value)
        try:
            items = [element_check(item) for item in value]
        except (ValueError, Invalid):
            problems = None
            for index, item in enumerate(value):
                try:
                    element_check(item)
                except (ValueError, Invalid) as error:
                    problems = _collect(problems, index, error)
            raise Invalid(problems or []) from None
        return items if build is list else build(items)

    kinds = {list: "list", tuple: "tuple", set: "set", frozenset: "frozenset"}
    accepts_types = (set, frozenset) if sets else (list, tuple)
    return TypeSpec(
        name,
        (kinds[origin], element.kind),
        check,
        lambda value: isinstance(value, accepts_types),
        frozenset({"array"}),
        documents=element.documents,
        sized=True,
        element=element,
    )


def check_key(key: Any) -> str | None:
    """What is wrong with a key of a stored document, or ``None`` (api.md section 3.3)."""
    if not isinstance(key, str):
        return f"keys must be str, got {_got(key)}"
    if not key:
        return "keys must not be empty"
    if key[0] == "$":
        return "keys must not start with '$' (MongoDB reads them as operators)"
    if "." in key:
        return "keys must not contain '.' (MongoDB reads them as paths)"
    if "\0" in key:
        return "keys must not contain NUL characters"
    return None


def _dict_spec(element: TypeSpec) -> TypeSpec:
    name = f"dict[str, {element.name}]"
    element_check = element.check

    def check(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise ValueError(f"expected {name}, got {_got(value)}")
        items: dict[str, Any] = {}
        problems = None
        for key, item in value.items():
            problem = check_key(key)
            if problem is not None:
                problems = _collect(problems, Key(key) if isinstance(key, str) else Key(repr(key)), ValueError(problem))
                continue
            try:
                items[str.__str__(key)] = element_check(item)
            except (ValueError, Invalid) as error:
                problems = _collect(problems, Key(key), error)
        if problems:
            raise Invalid(problems)
        return items

    return TypeSpec(
        name,
        ("dict", element.kind),
        check,
        lambda value: isinstance(value, Mapping),
        frozenset({"object"}),
        documents=element.documents,
        sized=True,
        element=element,
    )


def _document_spec(cls: type) -> TypeSpec:
    name = cls.__name__

    def check(value: Any) -> Any:
        if isinstance(value, cls):
            return value
        raise ValueError(f"expected {name}, got {_got(value)}")

    plan = plan_of(cls)
    return TypeSpec(
        name,
        ("document", plan),
        check,
        lambda value: isinstance(value, cls),
        frozenset({"object"}),
        documents=(cls,),
    )


def _optional_spec(inner: TypeSpec) -> TypeSpec:
    inner_check = inner.check

    def check(value: Any) -> Any:
        if value is None:
            return None
        return inner_check(value)

    return TypeSpec(
        f"{inner.name} | None",
        ("optional", inner.kind),
        check,
        lambda value: value is None or inner.accepts(value),
        inner.bson | {"null"},
        nullable=True,
        documents=inner.documents,
        literal=inner.literal,
        sized=inner.sized,
        inner=inner,
    )


class _IndistinguishableError(TypeError):
    """A union whose documents are stored alike, refused with how to give it a discriminator.

    ``base`` is what is wrong, without the advice: ``resolve_type`` advises otherwise where the
    annotation holds pydantic's ``Discriminator``, which native models do not read.
    """

    def __init__(self, base: str, advice: str, first: str) -> None:
        super().__init__(f"{base}. {advice}")
        self.base = base
        self.advice = advice
        self.first = first

    @override
    def __reduce__(self) -> tuple[Any, ...]:  # copied and pickled whole (a worker process raises it)
        return (type(self), (self.base, self.advice, self.first))


def _spelled(value: Any) -> str:
    """A key of a ``chosen_by=`` mapping as code writes it (``1``, ``"grid"``)."""
    return f'"{value}"' if isinstance(value, str) else repr(value)


def with_chosen_by(
    error: _IndistinguishableError, annotation: Any, where: str, earlier: Sequence[FieldSpec], *, pydantic: bool
) -> _IndistinguishableError:
    """``error`` with the advice of a field declared before the union that chooses its member.

    For a model's field whose value is a union of embedded documents, the other way to tell its
    members apart is a field declared before it that says which member it is (``chosen_by=``,
    ``bsonic.ChosenBy``): the advice names the fields that could (#627). ``error`` as it is for any
    other field (a union inside a list, a member's own field).
    """
    while True:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        else:
            break
    origin = typing.get_origin(annotation)
    members = list(typing.get_args(annotation)) if origin is types.UnionType or origin is typing.Union else []
    nullable = type(None) in members
    members = [member for member in members if member is not type(None)]
    if len(members) < 2 or not all(_is_document_class(member) for member in members):
        return error

    def choices(spec: FieldSpec) -> list[Any]:  # the values of a Literal or an enum
        return list(spec.type.kind[3].values())  # pyrefly: ignore[missing-attribute] - an enum's or a literal's kind

    # What chosen_union() takes, of the fields the model declares itself (not its id or its timestamps): an
    # int or a str, or a Literal or an enum with a value for each member (every member must be chosen).
    able = [
        spec
        for spec in earlier
        if spec.role is None
        and (
            spec.type.kind in ("int", "str")
            or (spec.type.form in ("literal", "enum") and len(choices(spec)) >= len(members))
        )
    ]
    # The example: a version number first, then a Literal or an enum (whose values it lists), then a str.
    first = next(
        (
            spec
            for rank in ("int", "closed", "str")
            for spec in able
            if (spec.type.kind == rank if rank != "closed" else spec.type.form in ("literal", "enum"))
        ),
        None,
    )
    chooser = first.name if first is not None else "version"
    if first is None or first.type.kind == "int":
        pairs = [(index, member) for index, member in enumerate(members, 1)]
    elif first.type.kind == "str":
        pairs = [(member.__name__.lower(), member) for member in members]
    else:  # each of its values gives a member: the members in order, and the last for the values left
        pairs = [(value, members[min(index, len(members) - 1)]) for index, value in enumerate(choices(first))]
    keys = ", ".join(
        f"{f'{type(value).__name__}.{value.name}' if isinstance(value, enum.Enum) else _spelled(value)}: "
        f"{member.__name__}"
        for value, member in pairs
    )
    candidates = [spec.name for spec in able]
    union = " | ".join(member.__name__ for member in members) + (" | None" if nullable else "")
    spelled = (
        f'Annotated[{union}, bsonic.ChosenBy("{chooser}", {{{keys}}})]'
        if pydantic
        else f'field(chosen_by=("{chooser}", {{{keys}}}))'
    )
    if candidates:
        named = ", ".join(candidates)
        fields = f"the field{'s' if len(candidates) > 1 else ''} declared before it that can: {named}"
    else:
        fields = "an int, a str, a Literal or an enum declared before the union"
    chosen = (
        f"; or, when another field of the model says which member it is (a version number), let it choose: "
        f"{spelled} ({fields}; bsonic guide modeling, Unions)"
    )
    advice, codec = error.advice.rsplit("; or store one of them differently", 1)
    advice = f"{advice}{chosen}; or store one of them differently{codec}"
    return _IndistinguishableError(error.base, advice, error.first)


def _union_spec(members: list[TypeSpec], where: str, *, pydantic: bool = False) -> TypeSpec:
    name = " | ".join(member.name for member in members)
    codec = "bsonic.UseCodec(...)" if pydantic else "codec="
    seen: dict[str, TypeSpec] = {}
    for member in members:
        if member.bson == _ALL_BSON:
            raise TypeError(
                f"{where}: {name}: {member.name} takes any stored value, so a stored value cannot tell the members "
                f"apart; declare the field Any, or use {codec}"
            )
        for bson in sorted(member.bson):
            if bson in seen:
                other = seen[bson]
                base = (
                    f"{where}: {name}: {other.name} and {member.name} are both stored as BSON {bson}, so a stored "
                    "value cannot tell them apart"
                )
                if other.form != "document" or member.form != "document":  # list[A] | list[B] takes none
                    raise TypeError(f"{base}: store one of them differently ({codec})")
                if pydantic:
                    advice = (
                        'Give the union a discriminator: Field(discriminator="kind") names a Literal field that each '
                        "member declares with a value of its own, and Discriminator(function) takes a function that "
                        "returns the tag of a stored document, given it as a dict, with each member "
                        f"Annotated[{other.name}, Tag(...)]; or store one of them differently ({codec})"
                    )
                else:
                    advice = (
                        'Give the field a discriminator: field(discriminator="kind") names a Literal field that each '
                        "member declares with a value of its own, and field(discriminator=function) takes a function "
                        "that returns the class of a stored document, given it as a dict; or store one of them "
                        f"differently ({codec})"
                    )
                raise _IndistinguishableError(base, advice, other.name)
            seen[bson] = member

    def check(value: Any) -> Any:
        for member in members:
            if member.accepts(value):
                return member.check(value)
        for member in members:
            try:
                return member.check(value)
            except (ValueError, Invalid):
                continue
        raise ValueError(f"expected {name}, got {_got(value)}")

    return TypeSpec(
        name,
        ("union", name, [member.kind for member in members]),
        check,
        lambda value: any(member.accepts(value) for member in members),
        frozenset().union(*(member.bson for member in members)),
        documents=tuple(cls for member in members for cls in member.documents),
        members=tuple(members),
    )


def _tagged_spec(classes: list[type], discriminator: str, where: str) -> TypeSpec:
    name = " | ".join(cls.__name__ for cls in classes)
    plans: dict[Any, DocumentPlan] = {}
    stored_key: str | None = None
    for cls in classes:
        found = _discriminator_of(cls, discriminator, where)
        if found is None:
            tag = cls.__name__.lower()
            example = (
                f'{discriminator}: Literal["{tag}"] = "{tag}"'
                if is_pydantic(cls)
                else f'{discriminator}: Attr[Literal["{tag}"]] = field(default="{tag}")'
            )
            raise TypeError(
                f"{where}: {cls.__name__} has no field {discriminator!r} declared as a Literal of one value, which "
                f"the discriminator needs ({example})"
            )
        key, value = found
        if stored_key is not None and key != stored_key:
            raise TypeError(f"{where}: the members of {name} store {discriminator!r} under different names")
        stored_key = key
        if value in plans:
            raise TypeError(f"{where}: two members of {name} have the discriminator value {value!r}")
        plans[value] = plan_of(cls)
    accepted = tuple(classes)

    def check(value: Any) -> Any:
        if isinstance(value, accepted):
            return value
        raise ValueError(f"expected {name}, got {_got(value)}")

    return TypeSpec(
        name,
        ("tagged", name, stored_key, plans),
        check,
        lambda value: isinstance(value, accepted),
        frozenset({"object"}),
        documents=accepted,
    )


def _chosen_spec(members: list[Any], choose: Callable[[Any], Any], where: str, *, native: bool = False) -> TypeSpec:
    """A union of documents told apart by a function (pydantic's ``Discriminator(function)``).

    Each member is ``Annotated[Cls, Tag("tag")]``. A stored document is read as the member whose
    tag the function returns when called with the document as a dict of its stored names (as
    pydantic calls it with a dict of input); nothing of the member is stored besides its fields.
    A native model's ``field(discriminator=function)`` names plain classes, and its function
    returns the class (``native``): each class's name is its tag.

    Raises:
        TypeError: A member is not a document class with a ``Tag`` (a class of a native model's
            union), or two members share a tag.
    """
    if native and not any(typing.get_origin(member) is typing.Annotated for member in members):
        return _class_chosen_spec(members, choose, where)
    plans: dict[Any, DocumentPlan] = {}
    classes: list[type] = []
    for member in members:
        tag: Any = None
        cls = member
        if typing.get_origin(member) is typing.Annotated:
            cls, *metadata = typing.get_args(member)
            tag = next((item.tag for item in metadata if type(item).__name__ == "Tag"), None)
        cls = _document_class(cls, where)
        if not isinstance(tag, str):
            raise TypeError(
                f"{where}: a union told apart by a function (Discriminator(function)) names the tag of each member "
                f"that the function returns: Annotated[{cls.__name__}, pydantic.Tag(...)]"
            )
        if tag in plans:
            raise TypeError(f"{where}: two members of the union have the tag {tag!r}")
        plans[tag] = plan_of(cls)
        classes.append(cls)
    name = " | ".join(cls.__name__ for cls in classes)
    accepted = tuple(classes)

    def check(value: Any) -> Any:
        if isinstance(value, accepted):
            return value
        raise ValueError(f"expected {name}, got {_got(value)}")

    return TypeSpec(
        name,
        ("tagged", name, "", plans, choose),
        check,
        lambda value: isinstance(value, accepted),
        frozenset({"object"}),
        documents=accepted,
    )


class _NoMember:
    """What a native model's discriminator function returned that is not a class of its union."""

    __slots__ = ("found",)

    def __init__(self, found: object) -> None:
        self.found = found

    @override
    def __repr__(self) -> str:
        return repr(self.found)


def _class_chosen_spec(members: list[Any], choose: Callable[[Any], Any], where: str) -> TypeSpec:
    """A native model's union of documents told apart by a function that returns the class.

    The plan's tags are the classes' names: the function's class is turned into its name, and
    anything else into a :class:`_NoMember` that no tag equals (a read or a write names it).

    Raises:
        TypeError: A member is not a document class, or two members share a name.
    """
    classes = [_document_class(member, where) for member in members]
    tags: dict[type, str] = {}
    for cls in classes:
        if cls.__name__ in tags.values():
            raise TypeError(
                f"{where}: two members of the union are named {cls.__name__}, which a discriminator function's "
                "class is stored and named by: rename one"
            )
        tags[cls] = cls.__name__

    def chosen(document: Any) -> Any:
        found = choose(document)
        return tags[found] if isinstance(found, type) and found in tags else _NoMember(found)

    name = " | ".join(cls.__name__ for cls in classes)
    accepted = tuple(classes)

    def check(value: Any) -> Any:
        if isinstance(value, accepted):
            return value
        raise ValueError(f"expected {name}, got {_got(value)}")

    return TypeSpec(
        name,
        ("tagged", name, "", {tag: plan_of(cls) for cls, tag in tags.items()}, chosen),
        check,
        lambda value: isinstance(value, accepted),
        frozenset({"object"}),
        documents=accepted,
    )


class Chosen:
    """How a field of a document chooses the member of a union in another of its fields (``chosen_by=``).

    Attributes:
        sibling: The field that chooses (declared before the union: a ``Literal``, an enum, an
            ``int`` or a ``str``).
        by_tag: The member of each stored value of the sibling.
        values: Each stored value of the sibling that chooses a member, as its type holds it.
        union: The field that holds the union (set once it is made).
    """

    __slots__ = ("by_tag", "sibling", "union", "values")

    def __init__(self, sibling: FieldSpec, by_tag: dict[Any, type], values: dict[Any, Any]) -> None:
        self.sibling = sibling
        self.by_tag = by_tag
        self.values = values
        self.union: FieldSpec | None = None

    def member(self, value: Any) -> type | None:
        """The member that a value of the sibling (an enum member, a literal value, an int or a str) chooses."""
        if isinstance(value, enum.Enum):
            value = value.value
        elif type(value) is bool and self.sibling.type.form == "int":
            return None  # (an int field's value is never a bool, which 1 and True would confuse)
        return self.by_tag.get(value)

    def values_of(self, member: type) -> list[Any]:
        """The values of the sibling (as its type holds them) that choose ``member``."""
        return [self.values[tag] for tag, cls in self.by_tag.items() if cls is member]


def chosen_union(
    annotation: Any,
    where: str,
    info: FieldInfo,
    earlier: Sequence[FieldSpec],
    *,
    pydantic: bool,
    validate: Callable[[Any], Any] | None = None,
) -> tuple[TypeSpec, Chosen]:
    """The type of a union of documents whose member a field declared before it chooses (``chosen_by=``).

    The field that chooses is a ``Literal`` or an enum, whose values all choose a member, or an
    ``int`` or a ``str``, whose values are then the mapping's keys: a stored value outside them is
    a document that does not fit, and a write of one is refused. Each key goes through the whole
    validation of the field that chooses (``validate``; a native field's check, with its bounds,
    constraints and validators, when not given), which must take it as it is: a value it refuses
    or changes never chooses its member.

    Raises:
        TypeError: The field is not such a union, the field that chooses is not declared before it
            as a ``Literal``, an enum, an ``int`` or a ``str``, its validation refuses or changes a
            key, or the members its values name do not match the union's.
    """
    assert info.chosen_by is not None
    sibling_name, given = info.chosen_by
    spelled = "bsonic.ChosenBy(...)" if pydantic else "chosen_by="
    if info.discriminator is not None or info.codec is not None:
        other = "a codec" if info.codec is not None else "a discriminator"
        raise TypeError(f"{where}: {spelled} chooses the member of the union, and the field has {other} too")
    while True:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        else:
            break
    origin = typing.get_origin(annotation)
    members = list(typing.get_args(annotation)) if origin is types.UnionType or origin is typing.Union else []
    nullable = type(None) in members
    members = [member for member in members if member is not type(None)]
    if len(members) < 2 or not all(_is_document_class(member) for member in members):
        raise TypeError(
            f"{where}: {spelled} is for a field whose value is a union of embedded documents (Grid | Stack, or "
            f"Grid | Stack | None), got {getattr(annotation, '__name__', None) or annotation!r}"
        )
    name = " | ".join(member.__name__ for member in members)
    sibling = next((spec for spec in earlier if spec.name == sibling_name), None)
    if sibling is None:
        raise TypeError(
            f"{where}: {spelled} names {sibling_name!r}, which is not a field declared before it: declare the field "
            "whose value chooses the member first"
        )
    if validate is None and not pydantic:
        validate = sibling.check  # its type, bounds, constraints and validators
    base = sibling.type
    open_type = base.kind in ("int", "str")  # its values: the mapping's keys
    if base.form not in ("literal", "enum") and not open_type:
        raise TypeError(
            f"{where}: {spelled} names {sibling_name}, which is {base.name}: the field whose value chooses the "
            "member is a Literal, an enum, an int or a str (and not optional)"
        )
    stored: dict[Any, Any] = (
        {value: value for value in given} if open_type else base.kind[3]  # pyrefly: ignore[bad-assignment] - an enum's or a literal's kind
    )
    by_tag: dict[Any, type] = {}
    exact = (int if base.kind == "int" else str) if open_type else None  # (not a bool for an int, nor an enum member)
    for value, member in given.items():
        try:
            checked = base.check(value) if exact is None or type(value) is exact else MISSING
        except (ValueError, Invalid):
            checked = MISSING
        if checked is MISSING:
            raise TypeError(
                f"{where}: {spelled} gives a member for {value!r}, which is not a value of {sibling_name} ({base.name})"
            )
        if member not in members:
            raise TypeError(
                f"{where}: {spelled} gives {member.__name__} for {value!r}, which is not a member of {name}"
            )
        tag = checked.value if isinstance(checked, enum.Enum) else checked
        _refuse_unchosen_key(where, spelled, sibling_name, value, checked, tag, validate)
        if tag in by_tag and by_tag[tag] is not member:
            raise TypeError(f"{where}: {spelled} gives two members for {value!r}")
        by_tag[tag] = member
    left = [repr(value) for tag, value in stored.items() if tag not in by_tag]
    if left:
        raise TypeError(
            f"{where}: {spelled} gives no member for {', '.join(left)}, a value of {sibling_name}: give the member "
            "of each of its values"
        )
    unchosen = [member.__name__ for member in members if member not in by_tag.values()]
    if unchosen:
        raise TypeError(
            f"{where}: no value of {sibling_name} chooses {', '.join(unchosen)}, a member of {name}: give it a value, "
            "or leave it out of the union"
        )
    if open_type and len(sibling.missing) == 2 and sibling.missing[0] == "value":
        default = sibling.missing[-1]  # (a factory's values are checked as they are made)
        if type(default) is not exact or default not in by_tag:
            raise TypeError(
                f"{where}: {spelled} gives no member for {default!r}, the default of {sibling_name}: give its member, "
                f"or a default among {', '.join(repr(value) for value in by_tag)}"
            )
    accepted = tuple(members)

    def check(value: Any) -> Any:
        if isinstance(value, accepted):
            return value
        raise ValueError(f"expected {name}, got {_got(value)}")

    spec = TypeSpec(
        name,
        ("tagged", name, "", {tag: plan_of(member) for tag, member in by_tag.items()}, None, sibling.stored),
        check,
        lambda value: isinstance(value, accepted),
        frozenset({"object"}),
        documents=accepted,
    )
    values = {tag: stored[tag] for tag in by_tag}
    return (_optional_spec(spec) if nullable else spec), Chosen(sibling, by_tag, values)


def _refuse_unchosen_key(
    where: str,
    spelled: str,
    sibling_name: str,
    value: Any,
    checked: Any,
    tag: Any,
    validate: Callable[[Any], Any] | None,
) -> None:
    """Refuses a key of ``chosen_by=`` that the validation of the field that chooses refuses or changes.

    Such a key never chooses its member: no value of the field is ever it (#520). The validation
    gets the value the key stands for (``checked``: an enum's member for its value), as the field
    holds it, so that a strict field, or a ``Literal`` of enum members, takes a key given as a value.
    """
    if validate is None:
        return
    try:
        validated = validate(checked)
    except (ValueError, Invalid) as error:  # (pydantic's ValidationError is a ValueError)
        raise TypeError(
            f"{where}: {spelled} gives a member for {value!r}, which {sibling_name} refuses: {_reason(error)}"
        ) from None
    found = validated.value if isinstance(validated, enum.Enum) else validated
    if type(found) is not type(tag) or found != tag:
        raise TypeError(
            f"{where}: {spelled} gives a member for {value!r}, which {sibling_name} changes to {found!r}: give the "
            f"member for {found!r}"
        )


def _reason(error: ValueError | Invalid) -> str:
    """What a check's error says: its messages (an ``Invalid``'s or a pydantic ``ValidationError``'s)."""
    if isinstance(error, Invalid):
        return "; ".join(message for _, message in error.problems)
    errors = getattr(error, "errors", None)
    if callable(errors):  # pydantic's ValidationError
        with contextlib.suppress(Exception):
            return "; ".join(str(problem["msg"]) for problem in errors(include_url=False))
    return str(error)


def _inferred_discriminator(classes: list[type], where: str) -> str | None:
    """The field that tells a union of documents apart without ``discriminator=``, or ``None``.

    It is a field that every member declares as a ``Literal`` of one value, under the same stored
    name, with a value of its own in each member (``kind: Literal["card"]``, ``kind:
    Literal["transfer"]``): the discriminator that ``discriminator="kind"`` would name.

    Raises:
        TypeError: Several fields would do, so the union must name one.
    """
    tags = [_literal_tags(cls, where) for cls in classes]
    found: list[str] = []
    for name in tags[0]:  # in the first member's order
        entries = [members.get(name) for members in tags]
        if any(entry is None for entry in entries):
            continue
        keys = {entry[0] for entry in entries if entry is not None}
        values = [entry[1] for entry in entries if entry is not None]
        if len(keys) == 1 and len(set(values)) == len(values):  # (True and 1 are one value, as for the plans)
            found.append(name)
    if len(found) > 1:
        names = " | ".join(cls.__name__ for cls in classes)
        fields = " and ".join(repr(name) for name in found)
        spelled = "Field(discriminator=...)" if any(is_pydantic(cls) for cls in classes) else "field(discriminator=...)"
        raise TypeError(
            f"{where}: {names}: the fields {fields} each tell the members apart (a Literal of one value in each); "
            f"name the one that does with {spelled}"
        )
    return found[0] if found else None


def _literal_tags(cls: type, where: str) -> dict[str, tuple[str, Any]]:
    """The fields of ``cls`` declared as a ``Literal`` of one tag value: name → (stored name, value)."""
    if is_pydantic(cls):
        from bsonic._pydantic import _resolve_annotations

        _resolve_annotations(cls)  # pyrefly: ignore[bad-argument-type]
        names: Iterable[str] = list(cls.__pydantic_fields__)  # pyrefly: ignore[missing-attribute]
    else:
        names = list(type.__getattribute__(cls, "__bsonic_infos__"))
    tags: dict[str, tuple[str, Any]] = {}
    for name in names:
        try:
            found = _discriminator_of(cls, name, where)
        except TypeError:  # a Literal of another type of value: no tag
            continue
        if found is not None:
            tags[name] = found
    return tags


def _discriminator_of(cls: type, name: str, where: str) -> tuple[str, Any] | None:
    """The stored name and the ``Literal`` value of the field ``name`` of the document class ``cls``."""
    if is_pydantic(cls):
        from bsonic._pydantic import discriminator_of

        return discriminator_of(cls, name, where)
    infos: dict[str, Declared] = type.__getattribute__(cls, "__bsonic_infos__")
    declared = infos.get(name)
    if declared is None:
        return None
    assert declared.owner is not None
    annotation = _unwrap_attr(_own_hints(declared.owner, (name,))[name])
    while isinstance(annotation, typing.TypeAliasType):
        annotation = annotation.__value__
    if typing.get_origin(annotation) is not Literal or len(typing.get_args(annotation)) != 1:
        return None
    (value,) = typing.get_args(annotation)
    value = value.value if isinstance(value, enum.Enum) else value
    if type(value) not in _TAG_TYPES:
        raise TypeError(f"{where}: discriminator values must be str, int or bool")
    return declared.info.stored_name or name, value


def _codec_spec(codec: Codec[Any], where: str, cls: type | None = None, *, shown: str | None = None) -> TypeSpec:
    """The spec of values stored by ``codec``: a field's own, or the codec of the class ``cls`` (its type's).

    The plan's kind holds ``cls`` fifth, which :func:`kind_classes` finds (a registration of a
    codec for a class that a model holds already is refused). ``shown`` is the annotation of a type
    that does not allow ``None`` (all but ``Any`` and ``object``): ``None`` never reaches the
    codec then, even when its ``validate()`` (or the type's own pydantic schema) takes it, as the
    encoder refuses it too (the kind's last item).
    """
    for method in ("validate", "encode", "decode"):
        if not callable(getattr(codec, method, None)):
            raise TypeError(f"{where}: a codec needs validate(), encode() and decode() (see bsonic.Codec)")
    describe = getattr(codec, "describe", None)
    name = describe() if callable(describe) else type(codec).__name__

    if shown is None:

        def check(value: Any) -> Any:
            return codec.validate(value)

    else:
        refusal = none_refused(shown)

        def check(value: Any) -> Any:
            if value is None:
                raise ValueError(refusal)
            return codec.validate(value)

    # The numbers that epoch milliseconds are stored and read as: pages sort on them, and an optional
    # unique field's index leaves out the documents without one.
    bson = _EPOCH_MILLIS_BSON if isinstance(codec, EpochMillisCodec) else _ALL_BSON
    accepts: Callable[[Any], bool] = (lambda _: False) if cls is None else (lambda value: isinstance(value, cls))
    return TypeSpec(name, ("codec", name, "any", codec, cls, shown), check, accepts, bson)


#: Why ``None`` is refused for a type stored by a codec that does not allow it (pydantic's template).
NONE_REFUSED: Final = "got None, which {type} does not allow: declare {type} | None to store None as null"


def none_refused(shown: str) -> str:
    """Why ``None`` is refused for a type stored by a codec that does not allow it (``shown``: the type)."""
    return NONE_REFUSED.format(type=shown)


def _type_codec_spec(annotation: type, where: str) -> TypeSpec | None:
    """The spec of a class whose type has a codec (``__bsonic_codec__``, ``bsonic.register_codec()``), else ``None``."""
    try:
        codec = type_codec(annotation)
    except TypeError as error:
        raise TypeError(f"{where}: {error}") from None
    return None if codec is None else _codec_spec(codec, where, annotation, shown=_annotation_text(annotation))


def kind_classes(cls: type, seen: set[type]) -> Iterator[tuple[type, str, type]]:
    """``(class, field, held)`` for each class ``held`` that a field of ``cls`` stores by its type, at any depth.

    That is a class stored with the codec of its type, or (in a pydantic model) as pydantic dumps
    it; classes stored with a field's own codec are not. Embedded documents are walked once
    (``seen``); a class whose schema is not built yet holds none.
    """
    if cls in seen:
        return
    seen.add(cls)
    schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
    if schema is None:
        return
    for name, field in schema.fields.items():
        yield from _classes_of(field.type.kind, seen, cls, name)


def _classes_of(kind: Any, seen: set[type], owner: type, name: str) -> Iterator[tuple[type, str, type]]:
    if isinstance(kind, str):
        return
    form = kind[0]
    if form in ("optional", "list", "tuple", "set", "frozenset", "dict"):
        yield from _classes_of(kind[1], seen, owner, name)
    elif form == "union":
        for member in kind[2]:
            yield from _classes_of(member, seen, owner, name)
    elif form == "document":
        yield from kind_classes(kind[1].cls, seen)
    elif form == "tagged":
        for plan in kind[3].values():
            yield from kind_classes(plan.cls, seen)
    elif form == "codec" and len(kind) > 4 and isinstance(kind[4], type):
        yield owner, name, kind[4]


def _ref_spec(annotation: Any, where: str) -> TypeSpec:
    """The spec of ``Ref[Model]``: a reference stored as the target's id, in the id's exact type.

    Values are references to the model (a reference to a subclass is made one to the model, as a
    read builds it), or what one is built from: an instance of the model, or its id, checked by
    the type of the model's id.

    Raises:
        TypeError: ``Ref`` without a model, or with a class that is not a model with a collection.
    """
    arguments = typing.get_args(annotation)
    if len(arguments) != 1:
        raise TypeError(f"{where}: Ref takes the model it refers to: Ref[Customer]")
    (target,) = arguments
    while isinstance(target, typing.TypeAliasType):
        target = target.__value__
    from bsonic.models import _Persistence

    if not isinstance(target, type) or not issubclass(target, _Persistence):
        shown = getattr(target, "__name__", None) or repr(target)
        raise TypeError(
            f"{where}: Ref[{shown}]: a reference points to a model with a collection (bsonic.Model or "
            "bsonic.PydanticModel); embed a bsonic.Document instead"
        )
    options = type.__getattribute__(target, "__bsonic_options__")
    if options.collection is None:
        raise TypeError(
            f"{where}: Ref[{target.__name__}]: {target.__name__} has no collection, so no document can be "
            "referenced; refer to the model that declares one (collection=...)"
        )
    id_spec = target_id(target)[1]
    name = f"Ref[{target.__name__}]"
    id_check = id_spec.check
    make = Ref._make

    def check(value: Any) -> Any:
        if type(value) is Ref:
            model = value.model
            if model is target or (isinstance(model, type) and issubclass(model, target)):
                # A reference of its own: a fetch through one holder does not change another's.
                return make(target, value.key, value._source, (value.value,) if value.fetched else None)
            raise ValueError(f"expected {name}, got a reference to {model.__name__}")
        if isinstance(value, target):
            built = Ref(value)
            return make(target, built.key, built._source, (value,))
        if isinstance(value, _Persistence):
            raise ValueError(f"expected {name} ({with_article(target.__name__)} or its id), got {_got(value)}")
        try:
            checked = id_check(value)
        except (ValueError, Invalid):
            if isinstance(value, Mapping) and not id_spec.documents:
                raise ValueError(
                    f"expected {name}: {with_article(target.__name__)}, or its id ({id_spec.name}), got a "
                    f"document: a reference "
                    "holds the id alone, and a document in its place is never read (a request body could name any "
                    "document); take its id first (document['_id'])"
                ) from None
            raise ValueError(
                f"expected {name}: {with_article(target.__name__)}, or its id ({id_spec.name}), got {_got(value)}"
            ) from None
        return make(target, checked, None, None)

    return TypeSpec(
        name,
        ("ref", name, id_spec.kind, target),
        check,
        lambda value: type(value) is Ref and value.model is target,
        id_spec.bson,
        documents=id_spec.documents,
    )


def ref_name(model: type) -> str:
    """The name that a union of references (``Ref[Post] | Ref[Photo]``) stores for ``model``.

    The model's entity when it declares one (a polymorphic model's subclass), else its class name.
    """
    entity = type.__getattribute__(model, "__bsonic_options__").entity
    return entity if entity is not None else model.__name__


def _refs_spec(members: list[TypeSpec], where: str) -> TypeSpec:
    """The type of a reference to a document of one of several models (``Ref[Post] | Ref[Photo]``, ADR 0056).

    Stored as ``{"model": name, "id": id}``: the name of the model (:func:`ref_name`), and the id
    as that model's id is stored.

    Raises:
        TypeError: A member is not a reference, two members store the same name, or one member's
            model is a subclass of another's (a reference to it would be both).
    """
    name = " | ".join(member.name for member in members)
    odd = next((member for member in members if member.form != "ref"), None)
    if odd is not None:
        raise TypeError(
            f"{where}: {name}: a union of references holds references alone, and {odd.name} is not one: declare "
            "the other value in a field of its own"
        )
    targets: list[type] = [
        typing.cast("type", member.kind[3]) for member in members
    ]  # ("ref", name, the id's kind, the model)
    by_name: dict[str, tuple[type, TypeSpec]] = {}
    for target, member in zip(targets, members, strict=True):
        for other in targets:
            if other is not target and issubclass(target, other):
                raise TypeError(
                    f"{where}: {name}: {target.__name__} is a subclass of {other.__name__}, so a reference to one "
                    f"would be a reference to both: Ref[{other.__name__}] refers to its subclasses' documents too"
                )
        stored = ref_name(target)
        if stored in by_name:
            raise TypeError(
                f"{where}: {name}: Ref[{by_name[stored][0].__qualname__}] and Ref[{target.__qualname__}] would both "
                f"store the model's name {stored!r}, so a stored reference could not tell them apart: rename one of "
                "the classes"
            )
        by_name[stored] = (target, member)
    shown = " or ".join(target.__name__ for target in targets)

    def member_of(model: Any) -> TypeSpec | None:
        for target, member in zip(targets, members, strict=True):
            if model is target or (isinstance(model, type) and issubclass(model, target)):
                return member
        return None

    def check(value: Any) -> Any:
        if type(value) is Ref:
            member = member_of(value.model)
            if member is None:
                raise ValueError(f"expected {name}, got a reference to {value.model.__name__}")
            return member.check(value)
        from bsonic.models import _Persistence

        if isinstance(value, _Persistence):
            member = member_of(type(value))
            if member is None:
                raise ValueError(f"expected {name} (an instance of {shown}), got {_got(value)}")
            return member.check(value)
        if isinstance(value, Mapping):
            keys = set(value)
            if keys != {"model", "id"}:
                raise ValueError(
                    f'expected {name}: a reference, an instance of {shown}, or {{"model": name, "id": id}}, got a '
                    "document of other keys"  # (the keys may be a request's: left out of the message)
                )
            model = value["model"]
            found = by_name.get(model) if isinstance(model, str) else None
            if found is None:
                names = ", ".join(repr(stored) for stored in by_name)
                raise ValueError(f"expected {name}: the model is one of {names}, got {_got(model)}")
            return found[1].check(value["id"])
        raise ValueError(
            f"expected {name}: a reference (bsonic.Ref({targets[0].__name__}, id)), an instance of {shown}, or "
            f'{{"model": name, "id": id}}, got {_got(value)}: an id alone does not say which model it is of'
        )

    return TypeSpec(
        name,
        ("refs", name, [(stored, member.kind[2], target) for stored, (target, member) in by_name.items()]),
        check,
        lambda value: type(value) is Ref and any(value.model is target for target in targets),
        frozenset({"object"}),
    )


def target_id(target: type) -> tuple[str, TypeSpec]:
    """The name and the type of the id of the model ``target``, for references to it.

    A model whose schema is being built (references in a cycle: an order refers to a customer
    that refers to orders, or a category to its parent) has its id resolved alone.
    """
    schema = type.__getattribute__(target, "__dict__").get("__bsonic_schema__")
    if schema is None and target not in _BUILDING:
        schema = schema_of(target)
    if schema is not None:
        assert schema.id is not None
        return schema.id.name, schema.id.type
    if is_pydantic(target):
        from bsonic._pydantic import id_spec

        return id_spec(target)
    infos: dict[str, Declared] = type.__getattribute__(target, "__bsonic_infos__")
    name, declared = next(iter(infos.items()))  # the id first (resolve_id)
    assert declared.owner is not None
    hint = _own_hints(declared.owner, (name,))[name]
    return name, resolve_type(_unwrap_attr(hint), f"{target.__name__}.{name}", declared.info)


def _unwrap_attr(annotation: Any) -> Any:
    """``Attr[X]`` → ``X``."""
    from bsonic.expressions import Attr

    if typing.get_origin(annotation) is Attr:
        return typing.get_args(annotation)[0]
    return annotation


class UnsupportedType(TypeError):  # noqa: N818 - a TypeError, as models raise when they are defined
    """bsonic cannot store a type: native models refuse it, pydantic models store it as pydantic dumps it."""


class Fallback(Protocol):
    """What a pydantic model stores a type that bsonic does not know as (``bsonic._pydantic``)."""

    #: The model's ``use_enum_values=True``: its enum fields hold their members' values.
    enum_values: bool

    def __call__(self, annotation: Any, where: str, /) -> TypeSpec:
        """The spec of ``annotation`` (with its ``Annotated`` metadata), in the field ``where``."""
        ...


def _pydantic_discriminator(item: object) -> str | Callable[[Any], Any] | None:
    """The discriminator that an item of pydantic's ``Annotated`` metadata gives a union, if any.

    ``Field(discriminator="kind")``, ``Field(discriminator=Discriminator("kind" or function))``
    and a bare ``Discriminator("kind" or function)``, unwrapped as ``_pydantic._field_info`` unwraps
    a field's own: the field name or the function. (By name: this module never imports pydantic.)
    """
    found = getattr(item, "discriminator", None)
    if type(found).__name__ == "Discriminator":  # Field(discriminator=Discriminator(...))
        found = getattr(found, "discriminator", None)
    elif type(item).__name__ != "Discriminator" and not isinstance(found, str):
        return None
    return found if isinstance(found, str) or callable(found) else None


def _foreign_discriminator(annotation: Any) -> str | Callable[[Any], Any] | None:
    """The discriminator that pydantic's ``Annotated`` metadata gives a union (which native models do not read)."""
    return next(
        (found for item in typing.get_args(annotation)[1:] if (found := _pydantic_discriminator(item)) is not None),
        None,
    )


def _without_foreign_discriminator(
    annotation: Any, where: str, info: FieldInfo | None, foreign: str | Callable[[Any], Any]
) -> TypeSpec:
    """A native field's type whose ``Annotated`` metadata holds pydantic's discriminator, which it does not read.

    The union is resolved as if the discriminator were not there; when its documents cannot be
    told apart, the refusal says to move the discriminator to ``field(discriminator=...)``.

    Raises:
        TypeError: As :func:`resolve_type`.
    """
    try:
        return resolve_type(typing.get_args(annotation)[0], where, info)
    except _IndistinguishableError as error:
        given = f'"{foreign}"' if isinstance(foreign, str) else "function"
        returns = (
            ""
            if isinstance(foreign, str)
            else f" with a function that returns the member's class ({error.first}), not its tag,"
        )
        raise TypeError(
            f"{error.base}. A native model reads no pydantic Discriminator: give the field "
            f"field(discriminator={given}){returns} or declare the model a bsonic.PydanticModel"
        ) from None


def _chosen_by_in(annotation: Any) -> ChosenBy | None:
    """The ``bsonic.ChosenBy`` at the top of ``annotation`` (through type aliases and ``Annotated``), if any."""
    while True:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is typing.Annotated:
            found = next((item for item in typing.get_args(annotation)[1:] if isinstance(item, ChosenBy)), None)
            if found is not None:
                return found
            annotation = typing.get_args(annotation)[0]
        else:
            return None


def _misplaced_chosen_by(annotation: Any, where: str, *, native: bool, optional: bool) -> TypeError:
    """The refusal of a ``bsonic.ChosenBy`` that is not at the top of a pydantic field's annotation."""
    marker = _chosen_by_in(annotation)
    assert marker is not None
    while isinstance(annotation, typing.TypeAliasType) or typing.get_origin(annotation) is typing.Annotated:
        annotation = annotation.__value__ if isinstance(annotation, typing.TypeAliasType) else annotation.__origin__
    members = typing.get_args(annotation) if typing.get_origin(annotation) in (types.UnionType, typing.Union) else ()
    union = " | ".join(getattr(member, "__name__", repr(member)) for member in members) or "Grid | Stack"
    spelled = f'bsonic.ChosenBy("{marker.field}", {{...}})'
    if native:
        return TypeError(
            f"{where}: bsonic.ChosenBy(...) is for the fields of a pydantic model; a native model's field takes "
            f'field(chosen_by=("{marker.field}", {{...}})), on the field that holds the union'
        )
    if optional:
        return TypeError(
            f"{where}: {spelled} marks a union inside `| None`: put None in that union, "
            f"Annotated[{union} | None, {spelled}]"
        )
    return TypeError(
        f"{where}: {spelled} goes at the top of the field's annotation, around the whole union "
        f"(Annotated[{union}, {spelled}], or a type alias of it): a union in a list, a dict, a tuple or another "
        "union is not chosen by a field; tell its members apart with a tag field or a Discriminator(function)"
    )


def _names_itself(alias: typing.TypeAliasType) -> bool:
    """Whether a type alias's value names the alias again, at any depth (``type Tree = int | list[Tree]``)."""
    seen: set[int] = set()
    pending: list[Any] = [alias.__value__]
    while pending:
        current = pending.pop()
        if current is alias or typing.get_origin(current) is alias:
            return True
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, typing.TypeAliasType):
            pending.append(current.__value__)
        else:
            origin = typing.get_origin(current)
            if isinstance(origin, typing.TypeAliasType):
                pending.append(origin)
            pending.extend(argument for argument in typing.get_args(current) if not isinstance(argument, list))
    return False


#: The modules whose ``JsonValue`` type alias a field stores as any JSON value: bsonic's, and
#: pydantic's, whose union tells its members apart with a ``Discriminator`` of its own (#521).
_JSON_VALUE_MODULES: Final = frozenset({"bsonic.types", "pydantic.types"})


def _is_json_value(annotation: Any) -> bool:
    """Whether the annotation is bsonic's or pydantic's ``JsonValue`` alias (stored as any JSON value).

    pydantic makes its alias with ``typing_extensions.TypeAliasType``, a class of its own before
    Python 3.15 (``typing.TypeAliasType`` from then on): the alias is told by its class's name, not
    by ``isinstance``.
    """
    return (
        type(annotation).__name__ == "TypeAliasType"
        and getattr(annotation, "__name__", None) == "JsonValue"
        and getattr(annotation, "__module__", None) in _JSON_VALUE_MODULES
    )


def resolve_type(
    annotation: Any,
    where: str,
    info: FieldInfo | None = None,
    *,
    discriminator: str | Callable[[Any], Any] | None = None,
    fallback: Fallback | None = None,
) -> TypeSpec:
    """The :class:`TypeSpec` of a field's annotation (the ``X`` of ``Attr[X]``).

    A field's ``discriminator=`` applies to the union of documents in it, at any depth of lists,
    sets, dicts and ``| None`` (``Attr[list[Card | Invoice]]``). ``fallback`` gives the spec of a
    type that bsonic does not know (a pydantic model's: ``EmailStr``, ``HttpUrl``), at any depth.

    Raises:
        TypeError: bsonic cannot store the type (:class:`UnsupportedType` without a
            ``fallback``), or a union's members are stored alike.
    """
    codec = info.codec if info is not None else None
    if info is not None and discriminator is None:
        discriminator = info.discriminator
    original = annotation  # what the fallback stores (with its Annotated metadata)
    while True:
        if _is_json_value(annotation):
            return ANY
        if isinstance(annotation, typing.TypeAliasType):
            if _names_itself(annotation):
                if fallback is not None:  # stored as pydantic dumps it, recursion and all
                    spec = fallback(original, where)
                    # (None may come from an alias it names: type Json = Scalar | list[Json])
                    return _optional_spec(spec) if takes_none(annotation) else spec
                name = annotation.__name__
                raise TypeError(
                    f"{where}: {name} is a recursive type alias (its value names {name} again), which a native model "
                    f"cannot check: declare Attr[bsonic.JsonValue] for any JSON value, a bsonic.Document with a "
                    f"field that holds a list of its own class for a tree, or make the model a bsonic.PydanticModel, "
                    f"which stores {name} as pydantic dumps it"
                )
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is typing.Annotated:
            if any(isinstance(item, ChosenBy) for item in typing.get_args(annotation)[1:]):
                raise _misplaced_chosen_by(annotation, where, native=fallback is None, optional=False)
            if fallback is None and discriminator is None and (foreign := _foreign_discriminator(annotation)):
                return _without_foreign_discriminator(annotation, where, info, foreign)
            if fallback is not None and discriminator is None:
                # pydantic: `Annotated[Card | Invoice, Field(discriminator="kind")]` in a list, or
                # `Annotated[Annotated[Grid, Tag("grid")] | ..., Discriminator(function)]`
                discriminator = _foreign_discriminator(annotation)
            annotation = typing.get_args(annotation)[0]
        elif isinstance(annotation, typing.NewType):
            annotation = annotation.__supertype__
        else:
            break
    origin = typing.get_origin(annotation)
    if origin is types.UnionType or origin is typing.Union:
        members = list(typing.get_args(annotation))
        nullable = type(None) in members
        members = [member for member in members if member is not type(None)]
        if nullable and len(members) == 1 and _chosen_by_in(members[0]) is not None:
            raise _misplaced_chosen_by(members[0], where, native=fallback is None, optional=True)
        if codec is not None:
            if len(members) != 1:
                spelled = "bsonic.UseCodec(...)" if fallback is not None else "codec="
                raise TypeError(f"{where}: a field with {spelled} is one type, or one type | None")
            inner = _codec_spec(codec, where)
        elif callable(discriminator):
            inner = _chosen_spec(members, discriminator, where, native=fallback is None)
        elif discriminator is not None:
            classes = [_document_class(member, where) for member in members]
            inner = _tagged_spec(classes, discriminator, where)
        elif (
            len(members) > 1
            and all(_is_document_class(member) for member in members)
            and (inferred := _inferred_discriminator(members, where))
        ):
            inner = _tagged_spec(members, inferred, where)
        elif len(members) == 1:
            inner = resolve_type(members[0], where, discriminator=discriminator, fallback=fallback)
        else:
            resolved = [resolve_type(member, where, fallback=fallback) for member in members]
            if any(member.form == "ref" for member in resolved):
                inner = _refs_spec(resolved, where)
            else:
                inner = _union_spec(resolved, where, pydantic=fallback is not None)
        return _optional_spec(inner) if nullable else inner
    if codec is not None:
        shown = None if annotation is Any or annotation is object else _annotation_text(annotation)
        return _codec_spec(codec, where, shown=shown)
    if discriminator is not None and origin not in (list, set, frozenset, tuple, dict):
        example = "Card | Invoice" if fallback is not None else "Attr[Card | Invoice]"
        raise TypeError(f"{where}: discriminator= is for a union of documents ({example}, or in a list or dict)")
    if annotation is Any or annotation is object:
        return ANY
    if origin is Ref or annotation is Ref:
        return _ref_spec(annotation, where)
    try:
        primitive = _PRIMITIVES.get(annotation)
    except TypeError:  # an annotation that holds unhashable metadata (Annotated[int, {}] in an argument)
        primitive = None
    if primitive is not None:
        return primitive
    if annotation is type(None) or annotation is None:
        raise TypeError(f"{where}: a field cannot hold only None")
    if origin is Literal:
        return _literal_spec(typing.get_args(annotation), where)
    if isinstance(annotation, type) and (typed := _type_codec_spec(annotation, where)) is not None:
        return typed  # the codec of the class (ADR 0040)
    if (
        isinstance(origin, type)
        and origin not in (list, set, frozenset, tuple, dict, type)
        and (typed := _type_codec_spec(origin, where)) is not None
    ):
        return typed  # the codec of a generic class, parameterized (Box[int])
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        if fallback is not None and fallback.enum_values:
            # The field holds the members' values, stored as they are.
            values = tuple(member.value for member in annotation)
            odd = next((value for value in values if type(value) not in _TAG_TYPES), MISSING)
            if odd is not MISSING:
                raise TypeError(
                    f"{where}: with use_enum_values=True the field holds its members' values, which bsonic stores "
                    f"when they are str, int or bool; {annotation.__name__} has "
                    f"{with_article(type(odd).__name__)} value (drop "
                    "use_enum_values, or store the field with bsonic.UseCodec(...))"
                )
            return _literal_spec(values, where)
        try:
            return _enum_spec(annotation, where)
        except UnsupportedType:
            if fallback is None:
                raise
            return fallback(original, where)  # members of other values: stored as pydantic dumps them
    if origin in (list, set, frozenset):
        (element,) = typing.get_args(annotation) or (Any,)
        spec = resolve_type(element, where, discriminator=discriminator, fallback=fallback)
        if origin is not list:
            _require_hashable(spec, where)
        return _sequence_spec(origin, spec)
    if origin is tuple:
        arguments = typing.get_args(annotation)
        if len(arguments) != 2 or arguments[1] is not Ellipsis:
            if fallback is not None:
                return fallback(original, where)
            raise UnsupportedType(f"{where}: bsonic stores tuple[X, ...]; for fixed fields, declare a bsonic.Document")
        return _sequence_spec(tuple, resolve_type(arguments[0], where, discriminator=discriminator, fallback=fallback))
    if origin is dict or annotation is dict:
        key, value = typing.get_args(annotation) or (str, Any)
        if key is not str:
            if fallback is not None:
                return fallback(original, where)
            raise UnsupportedType(f"{where}: dict keys must be str (MongoDB's keys are strings), got {key!r}")
        return _dict_spec(resolve_type(value, where, discriminator=discriminator, fallback=fallback))
    if annotation in (list, set, frozenset):
        return _sequence_spec(annotation, ANY)
    if _is_document_class(annotation):
        return _document_spec(annotation)
    if fallback is not None:
        return fallback(original, where)
    shown = getattr(annotation, "__name__", None) or repr(annotation)
    if isinstance(annotation, type) and typing.get_origin(annotation) is None:
        raise UnsupportedType(
            f"{where}: bsonic does not store {shown!r}; give the class a codec once (__bsonic_codec__ = ... on the "
            f"class, or bsonic.register_codec({shown}, ...) before this model class is created), give this field "
            "one (field(codec=...)), or use a type of the BSON types reference or a bsonic.Document"
        )
    raise UnsupportedType(
        f"{where}: bsonic does not store {shown!r}; use a type of the BSON types reference, a bsonic.Document, or "
        "field(codec=...)"
    )


def _is_document_class(value: Any) -> bool:
    from bsonic.models import Document, Model

    if not isinstance(value, type):
        return False
    if issubclass(value, Document):
        return not issubclass(value, Model)
    if is_pydantic(value):
        if getattr(value, "__pydantic_root_model__", False):
            return False  # a RootModel is its root value, which pydantic models store as it dumps it
        # A pydantic model with a collection is a model of its own, not an embedded document.
        options = type.__getattribute__(value, "__dict__").get("__bsonic_options__")
        return options is None or not options.is_model
    return False


def _document_class(annotation: Any, where: str) -> type:
    if not _is_document_class(annotation):
        raise TypeError(
            f"{where}: discriminator= is for a union of embedded documents (bsonic.Document or pydantic "
            f"BaseModel classes), got {annotation!r}"
        )
    return annotation


def is_pydantic(cls: Any) -> bool:
    """Whether ``cls`` is a pydantic model class (without importing pydantic: none is, until it is imported)."""
    pydantic = sys.modules.get("pydantic")
    if pydantic is None or not isinstance(cls, type):
        return False
    return issubclass(cls, pydantic.BaseModel)


def plan_of(cls: type) -> DocumentPlan:
    """The plan of a model or embedded document class: its own (a plain pydantic model gets one now)."""
    plan = type.__getattribute__(cls, "__dict__").get("__bsonic_plan__")
    if plan is None:
        if is_pydantic(cls):
            from bsonic._pydantic import prepare

            return prepare(cls)
        plan = type.__getattribute__(cls, "__bsonic_plan__")
    return plan


def _require_hashable(spec: TypeSpec, where: str) -> None:
    kind = spec.kind[0] if isinstance(spec.kind, tuple) else spec.kind
    if kind in ("list", "set", "dict", "document", "tagged", "any"):
        raise TypeError(f"{where}: set elements must be hashable; {spec.name} is not")


def epoch_millis(spec: TypeSpec) -> bool:
    """Whether a field's values are stored by :class:`bsonic.EpochMillisCodec` (``| None`` too)."""
    while spec.form == "optional" and spec.inner is not None:
        spec = spec.inner
    return spec.form == "codec" and isinstance(spec.kind[3], EpochMillisCodec)


def is_time(spec: TypeSpec) -> bool:
    """Whether a field holds a datetime that bsonic can set: a ``datetime`` field, or one of epoch milliseconds."""
    return spec.name in ("datetime", "datetime | None") or epoch_millis(spec)


def refuse_none_default(
    where: str, spec: TypeSpec, default: Any, annotation: Any, spelled: str, *, unchecked: bool = False
) -> None:
    """Refuses a field whose default is ``None`` while its type does not allow ``None``.

    A codec whose ``validate()`` (or whose type's pydantic schema) takes ``None`` lets such a default
    through, and a write would then hand ``None`` to its ``encode()``, far from the declaration.
    ``unchecked`` says that nothing checks the default (pydantic's, without ``validate_default``):
    then a field of any type that does not allow ``None`` is refused, as a write of it would fail.
    ``spelled`` shows the annotation to write, as ``"Attr[{}]"`` or ``"{}"``.

    Raises:
        TypeError: The default is ``None`` and the field does not allow it.
    """
    if (
        default is None
        and (spec.form == "codec" or (unchecked and not spec.nullable and spec.kind != "any"))
        and not takes_none(annotation)
    ):
        shown = _annotation_text(_bare(annotation))
        raise TypeError(
            f"{where}: the default is None, but the field does not allow None: declare it "
            f"{spelled.format(shown + ' | None')} to store None as null, or give it another default"
        )


def _bare(annotation: Any) -> Any:
    """An annotation without its ``Annotated`` metadata and type aliases (``Annotated[Any, ...]`` is ``Any``)."""
    while True:
        if isinstance(annotation, typing.TypeAliasType):
            annotation = annotation.__value__
        elif typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        else:
            return annotation


def _pydantic_takes_none(annotation: Any) -> bool:
    """Whether pydantic's validation of a parameterized generic alias takes ``None`` (``takes_none``).

    pydantic binds the alias's parameters to its arguments; a type it cannot build, or anything it
    raises but a validation error, is taken to take ``None`` (never refused before pydantic sees it).
    """
    try:
        from pydantic import ConfigDict, TypeAdapter
        from pydantic import ValidationError as PydanticValidationError
    except ImportError:  # (a native model: nothing binds it)
        return True
    try:
        # (An arbitrary class is checked by isinstance(), which refuses None.)
        TypeAdapter(annotation, config=ConfigDict(arbitrary_types_allowed=True)).validate_python(None)
    except PydanticValidationError:
        return False
    except Exception:  # noqa: BLE001  # (RecursionError, a schema it cannot build)
        return True
    return True


def takes_none(annotation: Any) -> bool:
    """Whether a type may take ``None`` as one of its own values: ``False`` only where it surely cannot.

    ``None`` in a union (``str | None``, also through an alias that a union names, as a recursive
    ``type Json = Scalar | list[Json]`` does), ``Literal[None]``, an enum with a member whose value is
    ``None``, and ``Any`` or ``object`` take it. A parameterized generic alias (``Tree[int | None]``)
    takes it where pydantic's validation of it does (pydantic binds its parameters), and a type
    too deep to settle, or that pydantic cannot build, is taken to take it: never refused ``None``
    before pydantic's own validation sees it, and never raising.
    """
    seen: set[int] = set()
    pending = [annotation]
    steps = 0
    while pending:
        steps += 1
        if steps > 1_000:
            return True  # (too deep to settle: not refused)
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if current is None or current is type(None) or current is Any or current is object:
            return True
        if isinstance(current, typing.TypeVar):
            return True  # (a parameter of an alias: whatever it is given)
        if isinstance(current, typing.TypeAliasType):
            pending.append(current.__value__)
        elif isinstance(current, typing.NewType):
            pending.append(current.__supertype__)
        elif isinstance(current, type) and issubclass(current, enum.Enum):
            if any(member.value is None for member in current):
                return True
        else:
            origin = typing.get_origin(current)
            arguments = typing.get_args(current)
            if isinstance(origin, typing.TypeAliasType):
                if _pydantic_takes_none(current):  # a generic alias, parameterized: pydantic binds it
                    return True
                continue
            if origin is typing.Annotated:
                pending.append(arguments[0])
            elif origin is types.UnionType or origin is typing.Union:
                pending.extend(arguments)
            elif origin is typing.Literal and None in arguments:
                return True
    return False


def _annotation_text(annotation: Any) -> str:
    """An annotation as a class statement writes it: ``Box[int]``, ``list[Money | None]``, ``Money``."""
    if annotation is type(None):
        return "None"
    origin = typing.get_origin(annotation)
    arguments = typing.get_args(annotation)
    if origin is types.UnionType or origin is typing.Union:
        return " | ".join(_annotation_text(item) for item in arguments)
    if origin is not None and arguments:
        shown = ", ".join("..." if item is Ellipsis else _annotation_text(item) for item in arguments)
        return f"{_annotation_text(origin)}[{shown}]"
    return getattr(annotation, "__name__", None) or repr(annotation)


def check_time_codec(where: str, what: str, info: FieldInfo, spelled: str) -> None:
    """Refuses a codec on a field that bsonic sets (``created_at()``), but :class:`bsonic.EpochMillisCodec`.

    Raises:
        TypeError: Another codec.
    """
    if info.codec is not None and not isinstance(info.codec, EpochMillisCodec):
        raise TypeError(
            f"{where}: {what} declares a datetime that bsonic sets, stored as a BSON date or, with {spelled}, as "
            "epoch milliseconds; it takes no other codec"
        )


# ---- fields --------------------------------------------------------------------------------


class Declared:
    """A field as a class body declares it: its options and the class whose annotation gives its type."""

    __slots__ = ("info", "owner")

    def __init__(self, info: FieldInfo, owner: type | None) -> None:
        self.info = info
        self.owner = owner


def resolve_id(
    where: str, infos: dict[str, Declared], default: Declared | None, *, unique: str, index: str
) -> dict[str, Declared]:
    """The fields of a model with its id first: the field declared the id, else the field ``id``.

    A field is declared the id by ``id_field()`` (``bsonic.Id()``) or by the stored name ``_id``.
    Once one is, the default ``id`` (``default``, the ``ObjectId`` of ``bsonic.Model``) is no
    field of the class, and a field named ``id`` that the class declares is an ordinary one. The
    id's options become those of an id: stored as ``_id``, immutable.

    ``unique`` and ``index`` are how the class declares those options, for messages
    (``unique=True``, ``bsonic.Unique()``).

    Raises:
        TypeError: Two fields are declared the id, or the id declares an index of its own.
    """
    declared = [
        attr
        for attr, item in infos.items()
        if item is not default and (item.info.role == "id" or item.info.stored_name == "_id")
    ]
    for attr in declared:
        role = infos[attr].info.role
        if role not in (None, "id"):
            raise TypeError(
                f"{where}.{attr}: the stored name _id is the id's, and bsonic sets {role} itself: give the field "
                "another stored name"
            )
    if len(declared) > 1:
        raise TypeError(
            f"{where}: {' and '.join(declared)} are both declared the id; a model has one id: declare the "
            "others with a stored name of their own"
        )
    if declared:
        name = declared[0]
        if name != "id" and default is not None and infos.get("id") is default:
            del infos["id"]  # bsonic's default id: the model declares its own
    elif "id" in infos:
        name = "id"
    else:
        return infos
    item = infos[name]
    info = item.info
    for option, text in (("unique", unique), ("index", index)):
        if getattr(info, option):
            raise TypeError(
                f"{where}.{name}: the id is unique and indexed already (MongoDB's _id index): leave out {text}"
            )
    if info.role != "id" or info.stored_name != "_id" or not info.immutable:
        info = copy.copy(info)
        info.role = "id"
        info.stored_name = "_id"
        info.immutable = True
        if item.owner is None:  # the class's own declaration: its owner is set once the class exists
            item.info = info
        else:
            item = Declared(info, item.owner)
    return {name: item, **{attr: other for attr, other in infos.items() if attr != name}}


def subclasses(cls: type) -> list[type]:
    """The subclasses of a model, at every depth, that bsonic built.

    A class whose creation raised after Python made it (one that bsonic refused, such as a
    subclass that changes the delete rule of its base, or a pydantic model refused once pydantic
    had built it) stays among its base's subclasses while something holds it, such as the
    traceback of its error. It is no model of the application, so it is left out: only classes
    that bsonic marked as created at the end of their definition (``__bsonic_created__``) count.
    """
    found: list[type] = []
    pending = list(type.__subclasses__(cls))
    while pending:
        klass = pending.pop()
        if klass not in found and type.__getattribute__(klass, "__dict__").get("__bsonic_created__"):
            found.append(klass)
            pending.extend(type.__subclasses__(klass))
    return found


def check_same_id(where: str, base: type, infos: Mapping[str, Declared]) -> None:
    """Refuses a subclass of a concrete model whose id is another field than its base's.

    The documents of a polymorphic model share one collection, and its repositories one id.

    Raises:
        TypeError: The subclass declares another field the id.
    """
    options = type.__getattribute__(base, "__dict__").get("__bsonic_options__")
    if options is None or options.abstract or not options.is_model:
        return
    ids = list(type.__getattribute__(base, "__bsonic_infos__"))[:1]
    if ids and infos and next(iter(infos)) != ids[0]:
        raise TypeError(
            f"{where}: {next(iter(infos))} and {ids[0]} are both declared the id; a model has one id, and a subclass "
            f"keeps the id of {base.__name__}"
        )


_IMMUTABLE_DEFAULTS: Final = (
    type(None),
    str,
    int,
    float,
    bool,
    bytes,
    Binary,
    Decimal,
    _dt.datetime,
    _dt.date,
    _dt.timedelta,
    uuid.UUID,
    ObjectId,
    frozenset,
)


def _is_immutable(value: Any) -> bool:
    if isinstance(value, enum.Enum) or type(value) in _IMMUTABLE_DEFAULTS:
        return True
    if type(value) is tuple:
        return all(_is_immutable(item) for item in value)
    return False


#: How the constructor fills a field it gets no value for (:attr:`FieldSpec.step`).
REQUIRED: Final = 0
DEFAULT: Final = 1
COPY: Final = 2
FACTORY: Final = 3
FACTORY_VALUES: Final = 4


class FieldSpec:
    """A resolved field of a model or an embedded document.

    Attributes:
        name: The Python name.
        stored: The stored name (``"_id"`` for the id of a model).
        type: How values are checked and stored.
        check: Validates a value: the type, then the field's constraints and validators.
        info: The options of the field's specifier.
        role: ``"id"``, ``"created_at"``, ``"updated_at"``, ``"version"``, ``"ttl"`` or ``None``.
        missing: What a stored document without the field reads as (for the Rust plan).
        init: Whether the constructor takes the field.
        annotation: The type the field's values have (``X`` of ``Attr[X]``), for the constructor's
            signature.
        step: What the constructor does without a value: ``(name, check, how, payload)``, with
            ``how`` one of :data:`REQUIRED`, :data:`DEFAULT` (``payload`` is the checked
            default, immutable), :data:`COPY` (a mutable default, copied), :data:`FACTORY` and
            :data:`FACTORY_VALUES` (a factory that gets the values of the earlier fields).
    """

    __slots__ = (
        "annotation",
        "check",
        "chooses",
        "chosen",
        "info",
        "init",
        "missing",
        "name",
        "omit_none",
        "paired",
        "role",
        "step",
        "stored",
        "type",
    )

    def __init__(
        self,
        name: str,
        stored: str,
        spec: TypeSpec,
        check: Callable[[Any], Any],
        info: FieldInfo,
        role: Role | None,
        missing: tuple[str] | tuple[str, Any],
        annotation: Any = Any,
    ) -> None:
        self.name = name
        self.annotation = annotation
        self.stored = stored
        self.type = spec
        self.check = check
        self.info = info
        self.role: Role | None = role
        self.missing = missing
        #: ``None`` leaves the key out of the stored document (``store_none=False``; see ``omits_none()``).
        self.omit_none = False
        #: A union of documents whose member another field chooses (``chosen_by=``): how.
        self.chosen: Chosen | None = None
        #: The unions of documents whose member this field chooses.
        self.chooses: tuple[Chosen, ...] = ()
        #: Either of the two: update actions keep the value they set (``UpdateAction._given``).
        self.paired = False
        self.init = info.init
        step: tuple[str, Callable[[Any], Any], int, Any]
        if info.default_factory is not None:
            step = (name, check, FACTORY_VALUES if info.factory_values else FACTORY, info.default_factory)
        elif info.default is MISSING:
            step = (name, check, REQUIRED, None)
        elif _is_immutable(info.default):
            step = (name, check, DEFAULT, info.default)
        else:
            step = (name, check, COPY, info.default)
        self.step = step

    def __repr__(self) -> str:
        return f"FieldSpec({self.name}: {self.type.name})"


def choose(union: FieldSpec, chosen: Chosen) -> None:
    """Records that ``chosen.sibling`` chooses the member of ``union``."""
    chosen.union = union
    union.chosen = chosen
    union.paired = True
    chosen.sibling.chooses = (*chosen.sibling.chooses, chosen)
    chosen.sibling.paired = True


def _is_binary(spec: TypeSpec) -> bool:
    """Whether the type is ``Binary`` or ``Binary | None``."""
    if spec.form == "optional" and spec.inner is not None:
        spec = spec.inner
    return spec.kind == "binary"


def _constrained(spec: TypeSpec, info: FieldInfo, where: str) -> Callable[[Any], Any]:
    """The field's check: its type's, then its constraints and validators (``None`` passes them)."""
    checks: list[Callable[[Any], Any]] = []
    if info.min_length is not None or info.max_length is not None:
        if not spec.sized:
            raise TypeError(f"{where}: min_length= and max_length= are for str, bytes, lists, sets and dicts")
        least, most = info.min_length, info.max_length

        def lengths(value: Any) -> Any:
            length = len(value.data) if isinstance(value, Binary) else len(value)
            if least is not None and length < least:
                raise ValueError(f"must have a length of at least {least}")
            if most is not None and length > most:
                raise ValueError(f"must have a length of at most {most}")
            return value

        checks.append(lengths)
    if info.subtype is not None:
        if not _is_binary(spec):
            raise TypeError(f"{where}: subtype= is for bsonic.Binary fields")
        allowed = info.subtype

        def subtypes(value: Binary) -> Binary:
            if value.subtype not in allowed:
                shown = " or ".join(str(subtype) for subtype in allowed)
                raise ValueError(f"must have the binary subtype {shown}, got subtype {value.subtype}")
            return value

        checks.append(subtypes)
    if info.pattern is not None:
        if spec.name not in ("str", "str | None"):
            raise TypeError(f"{where}: pattern= is for str fields")
        try:
            compiled = re.compile(info.pattern)
        except re.error as error:
            raise TypeError(f"{where}: pattern= is not a valid regular expression: {error}") from None

        def matches(value: str) -> str:
            if compiled.fullmatch(value) is None:
                raise ValueError(f"must match the pattern {info.pattern!r}")
            return value

        checks.append(matches)
    inner_check = spec.check
    bounds = [(bound, operator) for operator, bound in _bounds(info) if bound is not None]
    if bounds:
        checked_bounds = []
        for bound, operator in bounds:
            try:
                checked_bounds.append((inner_check(bound) if spec.kind != "any" else bound, operator))
            except (ValueError, Invalid):
                raise TypeError(f"{where}: the bound {operator} {bound!r} is not {with_article(spec.name)}") from None

        for bound, operator in checked_bounds:
            checks.append(_bound_check(operator, bound))
    checks.extend(info.validators)
    if not checks:
        return spec.check
    base = spec.check
    if len(checks) == 1:
        only = checks[0]

        def check_one(value: Any) -> Any:
            value = base(value)
            if value is None:
                return None
            return only(value)

        return check_one

    def check(value: Any) -> Any:
        value = base(value)
        if value is None:
            return None
        for step in checks:
            value = step(value)
        return value

    return check


def _bound_check(operator: str, bound: Any) -> Callable[[Any], Any]:
    """A check that values are ``operator`` ``bound``."""
    message = f"must be {operator} {bound!r}"
    if operator == ">=":

        def at_least(value: Any) -> Any:
            if not value >= bound:
                raise ValueError(message)
            return value

        return at_least
    if operator == ">":

        def above(value: Any) -> Any:
            if not value > bound:
                raise ValueError(message)
            return value

        return above
    if operator == "<=":

        def at_most(value: Any) -> Any:
            if not value <= bound:
                raise ValueError(message)
            return value

        return at_most

    def below(value: Any) -> Any:
        if not value < bound:
            raise ValueError(message)
        return value

    return below


def _bounds(info: FieldInfo) -> list[tuple[str, Any]]:
    return [(">=", info.ge), (">", info.gt), ("<=", info.le), ("<", info.lt)]


# ---- schemas -------------------------------------------------------------------------------


class Schema:
    """The resolved fields and options of a model or embedded document class.

    Attributes:
        cls: The class.
        fields: The fields by Python name, in declaration order (a model's id first).
        by_stored: The fields by stored name.
        init_fields: The fields the constructor takes.
        init_steps: Their :attr:`FieldSpec.step`.
        abstract: The class is abstract (no instances).
        auto: The fields bsonic sets on writes, by role (``"created_at"``, ``"updated_at"``,
            ``"version"``).
        plan: The plan Rust decodes and encodes the class's documents with.
        validators: The model validators (``@bsonic.validator`` methods), in definition order.
        upgrades: The ``@bsonic.upgrade`` classmethods, in definition order.
        hooks: Lifecycle hooks by kind (``"before_save"``, ...).
        pydantic: What bsonic knows of a pydantic model (``None`` for other classes).
        computed: The stored properties (``bsonic.stored``), which writes compute and store and
            reads do not assign: they are not in :attr:`fields`, and are in :attr:`by_stored`
            and :attr:`declared`.
        declared: The fields and the stored properties by Python name: what paths name.
    """

    __slots__ = (
        "_forms",
        "_refs",
        "abstract",
        "auto",
        "by_stored",
        "cls",
        "computed",
        "declared",
        "delete_rules",
        "fields",
        "hooks",
        "id",
        "init_fields",
        "init_steps",
        "owned_files",
        "plan",
        "pydantic",
        "reached",
        "redeclared",
        "scopes",
        "upgrades",
        "validators",
    )

    def __init__(
        self,
        cls: type,
        fields: list[FieldSpec],
        plan: DocumentPlan,
        validators: list[Callable[[Any], Any]],
        upgrades: list[Callable[[dict[str, Any]], dict[str, Any]]],
        hooks: dict[str, list[Callable[..., Any]]],
        computed: Sequence[FieldSpec] = (),
    ) -> None:
        self.cls = cls
        self.fields = {spec.name: spec for spec in fields}
        self.computed = tuple(computed)
        self.declared = {**self.fields, **{spec.name: spec for spec in computed}}
        self.by_stored = {spec.stored: spec for spec in (*fields, *computed)}
        self.init_fields = tuple(spec for spec in fields if spec.init)
        self.init_steps = tuple(spec.step for spec in self.init_fields)
        self.abstract: bool = type.__getattribute__(cls, "__bsonic_options__").abstract
        self.auto = {spec.role: spec for spec in fields if spec.role in ("created_at", "updated_at", "version")}
        #: The id of a model, whatever its name (``None`` for an embedded document).
        self.id: FieldSpec | None = fields[0] if fields and fields[0].role == "id" else None
        self.plan = plan
        self.validators = tuple(validators)
        self.upgrades = tuple(upgrades)
        self.hooks = hooks
        #: What bsonic knows of a pydantic model (``bsonic._pydantic.PydanticSchema``), or ``None``.
        self.pydantic: Any = None
        self._refs: tuple[str, ...] | None = None
        self._forms: tuple[tuple[str, Any], ...] | None = None
        #: The fields that declare a delete rule (``field(on_delete=...)``), checked: see ``bsonic._delete_rules``.
        self.delete_rules: tuple[FieldSpec, ...] = ()
        #: The fields whose documents own GridFS files (``field(owns_files=...)``), checked: ADR 0058.
        self.owned_files: tuple[FieldSpec, ...] = ()
        #: What limits conditions on the fields of this subclass to the entities that have them, by
        #: query model and stored key, and the token of the model classes they were found with
        #: (``bsonic.expressions._subclass_scope``, ADR 0061).
        self.scopes: tuple[object, dict[tuple[type, object], dict[str, Any] | None]] = (None, {})
        #: The fields of bases that this class declares again under another stored name or type, by
        #: base and stored key: the field's name and how it differs, or ``None`` where it is alike
        #: (``bsonic.expressions.check_redeclared``).
        self.redeclared: dict[tuple[type, object], tuple[str, str] | None] = {}
        #: What updates of this class check against the types of the models they reach, and the token
        #: of the model classes it was found with (``bsonic.expressions.check_reached``): by whether
        #: the update is of one instance, whether some of those models (or a base) declare a field
        #: with types that differ; by a path's model, stored key and that, the models to build its
        #: actions again through, with the field's name.
        self.reached: tuple[
            object, dict[bool, bool], dict[tuple[type | None, object, bool], tuple[tuple[type, str], ...]]
        ] = (None, {}, {})

    @property
    def forms(self) -> tuple[tuple[str, Any], ...]:
        """The fields a write fixes to what a read returns, as ``(name, kind)``: containers of datetimes and the like.

        Assigning a field normalizes its value, but a list or dict edited in place is not seen
        until it is written (``bsonic._normalize``). Empty for most models, so that a write looks
        no further. Computed on first use: the schemas of embedded documents are built by then.
        """
        found = self._forms
        if found is None:
            from bsonic._normalize import forms_of

            found = self._forms = forms_of(self)
        return found

    @property
    def refs(self) -> tuple[str, ...]:
        """The fields that may hold a :class:`bsonic.Ref`: of a ``Ref`` type, or embedding documents that have some.

        Empty for most models, so that a write looks no further. Computed on first use: the
        schemas of embedded documents are built by then.
        """
        found = self._refs
        if found is None:
            found = self._refs = tuple(
                name for name, spec in self.fields.items() if _may_hold_refs(spec.type, {self.cls})
            )
        return found

    def __repr__(self) -> str:
        return f"<Schema of {self.cls.__name__}: {', '.join(self.fields)}>"


def _kind_holds_ref(kind: Any) -> bool:
    if not isinstance(kind, tuple):
        return False
    return kind[:1] in (("ref",), ("refs",)) or any(_kind_holds_ref(part) for part in kind)


def _may_hold_refs(spec: TypeSpec, seen: set[type]) -> bool:
    """Whether values of the type can hold a reference: by its kind, or through an embedded document."""
    if _kind_holds_ref(spec.kind):
        return True
    for document in spec.documents:
        if document in seen:
            continue
        seen = {*seen, document}
        if any(_may_hold_refs(field.type, seen) for field in schema_of(document).fields.values()):
            return True
    return False


def _kind_chooses(kind: Any) -> bool:
    if not isinstance(kind, tuple):
        return False
    return (len(kind) > 4 and kind[0] == "tagged") or any(_kind_chooses(part) for part in kind)


def _may_choose(spec: TypeSpec, seen: frozenset[type]) -> bool:
    """Whether values of the type can hold a union told apart by a function: by its kind, or through a document."""
    if _kind_chooses(spec.kind):
        return True
    for document in spec.documents:
        if document in seen:
            continue
        inner = seen | {document}
        if any(_may_choose(field.type, inner) for field in schema_of(document).fields.values()):
            return True
    return False


#: Classes whose schema is being built (a document that holds itself, directly or not).
_BUILDING: set[type] = set()
#: Held while schemas are built (by one thread at a time: a plan is defined once), re-entered for
#: the schemas of the documents a schema embeds.
_BUILD_LOCK: Final = threading.RLock()


def _hold_for_fork() -> None:
    """Takes the locks of the codecs' registry and of schema builds before ``fork()``.

    In that order, as ``register_codec()`` takes them, so that no other thread holds them as the child
    is made: the child's first registration or schema build would wait for them forever
    (docs/architecture.md, invariant 9).
    """
    from bsonic import codecs

    codecs._REGISTERING.acquire()
    _BUILD_LOCK.acquire()


def _release_after_fork() -> None:
    from bsonic import codecs

    _BUILD_LOCK.release()
    codecs._REGISTERING.release()


if hasattr(os, "register_at_fork"):  # (Windows has no fork())
    os.register_at_fork(before=_hold_for_fork, after_in_parent=_release_after_fork, after_in_child=_release_after_fork)


def schema_of(cls: type) -> Schema:
    """The schema of a model or embedded document class, built on first use.

    Raises:
        TypeError: The class is not a model, or its fields break bsonic's rules.
        NameError: An annotation names a class that does not exist (yet).
    """
    schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
    if schema is not None:
        return schema
    if not isinstance(type.__getattribute__(cls, "__dict__").get("__bsonic_infos__"), dict):
        if not is_pydantic(cls):
            raise TypeError(f"{cls.__name__} is not a bsonic model or document")
        from bsonic._pydantic import prepare

        prepare(cls)  # a plain pydantic model, embedded in a model
    with _BUILD_LOCK:
        schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
        if schema is not None:  # another thread built it meanwhile
            return schema
        return _build(cls)


def _own_hints(cls: type, names: Iterable[str]) -> dict[str, Any]:
    """The evaluated annotations of the fields ``names`` that ``cls`` itself declares."""
    namespace = type.__getattribute__(cls, "__dict__")
    globalns: dict[str, Any] | None = namespace.get("__bsonic_globalns__")
    if globalns is None:
        module = sys.modules.get(cls.__module__)
        globalns = dict(vars(module)) if module is not None else {}
    localns: dict[str, Any] = dict(namespace.get("__bsonic_localns__") or {})
    localns.setdefault(cls.__name__, cls)
    if sys.version_info >= (3, 14):
        import annotationlib

        try:
            raw = annotationlib.get_annotations(cls, format=annotationlib.Format.VALUE)
        except NameError:
            raw = annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
        texts = annotationlib.get_annotations(cls, format=annotationlib.Format.STRING)
    else:
        raw = namespace.get("__annotations__", {})
        texts = raw
    carrier = _Annotations()
    carrier.__annotations__ = {name: raw[name] for name in names}
    hints = typing.get_type_hints(carrier, globalns=globalns, localns=localns, include_extras=True)
    for name in names:
        text = texts.get(name)
        if isinstance(text, str) and ("|" in text or "Union" in text or "Optional" in text or "Literal" in text):
            hints[name] = _as_written(hints[name], text, globalns, localns)
    return hints


def _as_written(hint: Any, text: str, globalns: dict[str, Any], localns: dict[str, Any]) -> Any:
    """``hint``, the evaluated annotation ``text``, with its unions and ``Literal`` values in ``text``'s order.

    typing caches its subscripted aliases and compares their arguments by equality, which ignores
    the order of a union's members and of a ``Literal``'s values: ``Attr[int | str]`` evaluates to
    the ``Attr[str | int]`` that another module made first, and messages and ``bsonic.schema_of()``
    would name its order (issue #554). The class's own text says what it wrote. Without that text
    (an annotation evaluated as the class was made, on Python 3.12 and 3.13 without ``from
    __future__ import annotations``), or where it cannot tell, ``hint`` is taken as it is.
    """
    import ast

    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        return hint

    def evaluate(node: ast.expr) -> Any:
        return eval(compile(ast.Expression(node), "<annotation>", "eval"), globalns, localns)  # noqa: S307 - as get_type_hints()

    try:
        written = _written(hint, node, evaluate)
    except Exception:  # noqa: BLE001 - the order is for messages: any doubt keeps the hint
        return hint
    return written if written == hint else hint


def _written(hint: Any, node: Any, evaluate: Callable[[Any], Any]) -> Any:
    """``hint`` rebuilt where an alias in it holds a union or a ``Literal`` in another order than ``node``'s."""
    import ast

    origin = typing.get_origin(hint)
    if origin is typing.Union or origin is types.UnionType:
        members: list[Any] | None = None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            members = []
            pending: list[ast.expr] = [node]
            while pending:
                each = pending.pop()
                if isinstance(each, ast.BinOp) and isinstance(each.op, ast.BitOr):
                    pending.extend((each.right, each.left))
                else:
                    members.append(each)
        elif isinstance(node, ast.Subscript):
            special = evaluate(node.value)
            if special is typing.Optional:
                members = [node.slice, ast.copy_location(ast.Constant(None), node)]  # (compile() needs its place)
            elif special is typing.Union:
                members = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
        if members is None:
            return hint
        values = [_written(evaluate(member), member, evaluate) for member in members]
        if sys.version_info >= (3, 14) or isinstance(hint, types.UnionType):
            return functools.reduce(lambda left, right: left | right, values)  # (Python flattens and deduplicates)
        # A typing.Union before 3.14: `|` and Union[...] go through typing's cache, which would hand back
        # the alias another module made (Annotated[int | str, ...] | None). Flattened and deduplicated
        # as Union[...] does, and made by the uncached copy_with() of typing's aliases.
        flat: list[Any] = []
        for value in values:
            if value is None:
                value = type(None)
            inner = typing.get_args(value) if typing.get_origin(value) in (typing.Union, types.UnionType) else (value,)
            flat.extend(item for item in inner if item not in flat)
        return typing._GenericAlias.copy_with(hint, tuple(flat))  # type: ignore[attr-defined]
    if origin is Literal:
        return evaluate(node)  # (its values, as a tuple, are a key of typing's cache in their order)
    arguments = typing.get_args(hint)
    if not arguments or not isinstance(node, ast.Subscript):
        return hint
    nodes = list(node.slice.elts) if isinstance(node.slice, ast.Tuple) else [node.slice]
    if origin is typing.Annotated:
        inner = typing.get_args(hint)[0]
        written = _written(inner, nodes[0], evaluate)
        return hint if written is inner else hint.copy_with((written,))
    if len(nodes) != len(arguments):
        return hint
    rebuilt = tuple(_written(argument, each, evaluate) for argument, each in zip(arguments, nodes, strict=True))
    if all(new is old for new, old in zip(rebuilt, arguments, strict=True)):
        return hint
    if isinstance(hint, types.GenericAlias):
        return types.GenericAlias(origin, rebuilt)
    return hint.copy_with(rebuilt)


def stored_values(
    schema: Schema, instance: Any, overrides: dict[str, Any] | None = None, *, lenient: bool = False
) -> dict[str, Any] | None:
    """What an encoding of ``instance`` takes besides its slots: its stored properties' values, and ``overrides``.

    Each property computes its value now, which its field's check validates as it would a value
    assigned (``ValidationError`` when the property returns what its type refuses). The plan
    stores a stored property only from these: never from the instance.

    ``lenient`` leaves out a stored property that reads a field a partial instance lacks, rather
    than raise (comparisons of a partial instance with the document as read, which leaves it out
    too).

    Raises:
        ValidationError: A stored property returned a value its type refuses.
        FieldNotLoadedError: A stored property of a partial instance reads a field the read left out.
    """
    if not schema.computed:
        return overrides
    from bsonic.errors import FieldNotLoadedError

    values = dict(overrides) if overrides else {}
    errors: list[FieldError] = []
    for spec in schema.computed:
        try:
            value = getattr(instance, spec.name)
        except FieldNotLoadedError as error:
            if lenient:
                continue
            name = type(instance).__name__
            raise FieldNotLoadedError(
                f"{name}.{spec.name} is a stored property, computed on every write, and it reads a field this instance "
                f"does not hold ({error}): read the fields it reads too"
            ) from error
        try:
            values[spec.name] = spec.check(value)
        except (ValueError, Invalid) as error:
            errors.extend(field_errors(spec.name, error, value))
    if errors:
        raise_invalid(schema.cls, errors)
    return values


def stored_hint(owner: type, attr: str, where: str) -> Any:
    """The type of the stored property ``attr`` of ``owner``: its method's return annotation, evaluated."""
    method = getattr(type.__getattribute__(owner, "__dict__").get(attr), "fget", None)
    if method is None:  # a pydantic model's @computed_field wraps it
        found = type.__getattribute__(owner, "__dict__").get(attr)
        method = getattr(getattr(found, "wrapped", None), "fget", None)
    if method is None:
        raise TypeError(f"{where}: bsonic.stored decorates a method")
    namespace = type.__getattribute__(owner, "__dict__")
    globalns: dict[str, Any] | None = namespace.get("__bsonic_globalns__")
    if globalns is None:
        module = sys.modules.get(owner.__module__)
        globalns = dict(vars(module)) if module is not None else {}
    localns: dict[str, Any] = dict(namespace.get("__bsonic_localns__") or {})
    localns.setdefault(owner.__name__, owner)
    try:
        hints = typing.get_type_hints(method, globalns=globalns, localns=localns, include_extras=True)
    except NameError as error:
        raise NameError(
            f"{where}: the return annotation names {error.name!r}, which is not defined where the class is",
            name=error.name,
        ) from None
    if "return" not in hints:
        raise TypeError(f"{where}: annotate the return type of a stored property (def {attr}(self) -> str), its type")
    return hints["return"]


class _Annotations:
    """Holds annotations for :func:`typing.get_type_hints` to evaluate."""

    __annotations__: dict[str, Any]


def _build(cls: type) -> Schema:
    from bsonic import models

    if cls in _BUILDING:
        raise TypeError(f"{cls.__name__}: its schema is used while it is being built")
    _BUILDING.add(cls)
    try:
        if is_pydantic(cls):
            from bsonic._pydantic import build_schema

            return build_schema(cls)
        return _build_fields(cls, models)
    finally:
        _BUILDING.discard(cls)


def omits_none(
    where: str,
    spec: TypeSpec,
    info: FieldInfo,
    options: models.ModelOptions,
    missing: tuple[str] | tuple[str, Any],
    role: Role | None,
) -> bool:
    """Whether a field leaves its key out of the stored document while its value is ``None``.

    The field's ``store_none=`` decides; without it the class's does, for the fields that can be
    ``None``. A key left out reads as the field's default, so only a field whose default is
    ``None`` can leave it out.

    Raises:
        TypeError: ``store_none=False`` on a field that cannot be ``None``, is the id, or has
            another default than ``None``.
    """
    explicit = info.store_none
    if explicit is True or (explicit is None and options.store_none):
        return False
    if role == "computed":
        return spec.nullable or spec.form == "any"  # the property is computed on a read: a key left out changes nothing
    if role == "id" or not (spec.nullable or spec.form == "any"):
        if explicit is None:
            return False
        raise TypeError(
            f"{where}: store_none=False leaves a None out of the document, and this field cannot be None "
            "(an optional field, `X | None`, can)"
        )
    if missing != ("value", None):
        given = (
            "is required, it has no default (a pydantic `X | None` without `= None` is required too)"
            if missing == ("required",)
            else "has a default that is not None"
        )
        raise TypeError(
            f"{where}: store_none=False leaves a None out of the document, and a document without the key reads as "
            f"the field's default, but the field {given}: give it a default of None (field(default=None); `= None` "
            "in a pydantic model), or keep its nulls with field(store_none=True) (in a pydantic model "
            "Annotated[..., bsonic.StoreNone(True)])"
        )
    return True


def _build_fields(cls: type, models: Any) -> Schema:
    infos: dict[str, Declared] = type.__getattribute__(cls, "__bsonic_infos__")
    options: models.ModelOptions = type.__getattribute__(cls, "__bsonic_options__")
    is_model = options.is_model
    name = cls.__name__
    hints: dict[str, Any] = {}
    by_owner: dict[type, list[str]] = {}
    for attr, declared in infos.items():
        assert declared.owner is not None
        if declared.info.role != "computed":
            by_owner.setdefault(declared.owner, []).append(attr)
    for owner, names in by_owner.items():
        try:
            hints.update(_own_hints(owner, names))
        except NameError as error:
            raise NameError(
                f"{owner.__name__}: an annotation names {error.name!r}, which is not defined where the class is; "
                "define it in the class's module (a class defined later is found when the model is first used)",
                name=error.name,
            ) from None
    specs: list[FieldSpec] = []
    computed: list[FieldSpec] = []
    stored_names: dict[str, str] = {}
    nested: list[type] = []
    for attr, declared in infos.items():
        info = declared.info
        where = f"{name}.{attr}"
        role = info.role
        if role == "computed":
            assert declared.owner is not None
            spec = resolve_type(stored_hint(declared.owner, attr, where), where, info)
            stored = info.stored_name or attr
            for key in (stored, *info.read_names):
                problem = check_key(key)
                if problem is not None:
                    raise TypeError(f"{where}: the stored name {key!r} is refused: {problem}")
                if key in stored_names:
                    raise TypeError(f"{where}: {key!r} is also the stored name of {stored_names[key]}")
                stored_names[key] = attr
            made = FieldSpec(attr, stored, spec, _constrained(spec, info, where), info, role, ("computed",))
            made.omit_none = omits_none(where, spec, info, options, ("computed",), role)
            computed.append(made)
            nested.extend(spec.documents)
            continue
        if role == "id" and not is_model:
            raise TypeError(
                f'{where}: an embedded document has no id: declare the field with field() (field(stored_name="_id") '
                "reads the _id of an aggregation's results)"
            )
        annotation = _unwrap_attr(hints[attr])
        chosen: Chosen | None = None
        if info.chosen_by is not None:
            spec, chosen = chosen_union(annotation, where, info, specs, pydantic=False)
        else:
            try:
                spec = resolve_type(annotation, where, info)
            except _IndistinguishableError as error:
                raise with_chosen_by(error, annotation, where, specs, pydantic=False) from None
        stored = "_id" if role == "id" else (info.stored_name or attr)
        problem = check_key(stored)
        if problem is not None:
            raise TypeError(f"{where}: the stored name {stored!r} is refused: {problem}")
        if stored == "_id" and role != "id" and is_model:
            raise TypeError(f"{where}: only the id is stored as _id")
        for key in (stored, *info.read_names):
            problem = check_key(key)
            if problem is not None:
                raise TypeError(f"{where}: the stored name {key!r} is refused: {problem}")
            if key in stored_names:
                raise TypeError(f"{where}: {key!r} is also the stored name of {stored_names[key]}")
            stored_names[key] = attr
        if role == "id":
            if spec.nullable or spec.kind[0] in ("list", "tuple", "set", "frozenset") or spec.kind == "any":
                raise TypeError(f"{where}: the id cannot be None, Any or an array (MongoDB refuses arrays as _id)")
            if spec.form in ("ref", "refs"):
                raise TypeError(
                    f"{where}: the id cannot be a reference: declare it the referenced model's id type, and the "
                    "reference as a field of its own"
                )
            if info.read_names:
                raise TypeError(f"{where}: the id cannot have read_names")
        if role in ("created_at", "updated_at"):
            check_time_codec(where, f"bsonic.{role}()", info, "codec=bsonic.EpochMillisCodec()")
            if not is_time(spec):
                raise TypeError(f"{where}: bsonic.{role}() declares a datetime field (Attr[datetime])")
        if role == "version" and spec.name not in ("str", "str | None"):
            raise TypeError(f"{where}: bsonic.version() declares a str field (Attr[str])")
        if role == "ttl" and spec.name not in ("datetime", "datetime | None"):  # (ttl() takes no codec)
            raise TypeError(
                f"{where}: bsonic.ttl() declares a datetime field (Attr[datetime] or Attr[datetime | None])"
            )
        check = _constrained(spec, info, where)
        missing: tuple[str] | tuple[str, Any]
        if role in ("created_at", "updated_at", "version"):
            missing = ("value", None) if spec.nullable else ("empty",)
        elif role == "id":
            missing = ("required",)
        elif info.default is not MISSING:
            refuse_none_default(where, spec, info.default, annotation, "Attr[{}]")
            try:
                default = check(info.default)
            except (ValueError, Invalid) as error:
                detail = "; ".join(str(problem) for problem in field_errors(attr, error, None))
                raise TypeError(f"{where}: the default is invalid: {detail}") from None
            info.default = default
            missing = (
                ("value", default) if _is_immutable(default) else ("factory", functools.partial(copy.deepcopy, default))
            )
        elif info.default_factory is not None:
            missing = ("factory_values" if info.factory_values else "factory", info.default_factory)
        elif spec.nullable:
            missing = ("value", None)
        else:
            missing = ("required",)
        made = FieldSpec(attr, stored, spec, check, info, role, missing, annotation)
        made.omit_none = omits_none(where, spec, info, options, missing, role)
        if chosen is not None:
            choose(made, chosen)
        specs.append(made)
        nested.extend(spec.documents)
    if is_model and (not specs or specs[0].role != "id"):
        raise TypeError(f"{name}: a model's first field is its id")
    entity_key = options.type_attribute or "_type"
    if is_model and entity_key in stored_names:
        raise TypeError(
            f"{name}: the type attribute {entity_key!r} is also the stored name of {stored_names[entity_key]}"
        )
    delete_rules = check_fields(cls, specs, computed, is_model=is_model, pydantic=False)
    owned_files = check_files(cls, specs, is_model=is_model, pydantic=False)
    plan: DocumentPlan = type.__getattribute__(cls, "__bsonic_plan__")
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
            check=models.read_problems if is_model and options.validate_reads else None,
            validate_reads=is_model and options.validate_reads,
        )
    validators, upgrades, hooks = models.collect_methods(cls)
    schema = Schema(cls, specs, plan, validators, upgrades, hooks, computed)
    schema.delete_rules = delete_rules
    schema.owned_files = owned_files
    type.__setattr__(cls, "__bsonic_schema__", schema)
    finish(cls, schema, nested)
    return schema


def finish(cls: type, schema: Schema, nested: Iterable[type]) -> None:
    """Builds the schemas of the documents a schema embeds, and registers a subclass's entity with its bases."""
    for document in nested:
        if document not in _BUILDING:
            schema_of(document)
    options = type.__getattribute__(cls, "__bsonic_options__")
    if options.is_model and options.entity is not None:
        for klass in cls.__mro__:
            klass_options = type.__getattribute__(klass, "__dict__").get("__bsonic_options__")
            if klass_options is None or not klass_options.is_model or klass_options.collection is None:
                continue
            ancestor = schema_of(klass) if klass is not cls else schema
            ancestor.plan.register_entity(options.entity, schema.plan)
