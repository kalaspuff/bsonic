"""The BSON types that have no Python equivalent, and :class:`ObjectId`.

Documents read from MongoDB hold plain Python values wherever one fits (``str``, ``int``,
``float``, ``bool``, ``None``, ``dict``, ``list``, ``bytes``, ``datetime`` in UTC,
``decimal.Decimal``, ``uuid.UUID``); the classes here stand for the rest. They are immutable and
compare by value.
"""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 - typing.get_type_hints() reads it (#533)
from dataclasses import dataclass
from typing import Any, ClassVar, Final, Self, override

from bsonic._core import ObjectId

__all__ = ["Binary", "Code", "Int64", "JsonValue", "MaxKey", "MinKey", "ObjectId", "Regex", "Timestamp"]

#: A JSON value. A model field annotated ``Attr[bsonic.JsonValue]`` stores what it is given, as
#: ``Any`` does: documents read back as ``dict``, arrays as ``list``.
type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None


def _object_id_schema(source: Any, handler: Any) -> Any:
    """The pydantic core schema of :class:`ObjectId` (its ``__get_pydantic_core_schema__``).

    Values are ObjectIds, or their 24 hexadecimal digits (a path parameter, a JSON body); JSON
    (``model_dump(mode="json")``, FastAPI responses) and JSON schemas have the digits as text.
    """
    from pydantic_core import core_schema

    from_text = core_schema.chain_schema(
        [
            core_schema.str_schema(pattern=r"^[0-9a-fA-F]{24}$"),
            core_schema.no_info_plain_validator_function(ObjectId),
        ]
    )
    # A value that is neither gets one error of its own, at the value's location, rather than one
    # for each choice with pydantic's names of them in its location: what an API's client sees of
    # a path or query parameter, which FastAPI validates in Python mode.
    either = core_schema.union_schema(
        [core_schema.is_instance_schema(ObjectId), from_text],
        custom_error_type="object_id",
        custom_error_message="Input should be an ObjectId: 24 hexadecimal digits",
    )
    return core_schema.json_or_python_schema(
        json_schema=from_text,
        python_schema=either,
        serialization=core_schema.plain_serializer_function_ser_schema(
            str, return_schema=core_schema.str_schema(), when_used="json"
        ),
    )


class Int64(int):
    """An integer stored as a 64-bit BSON integer whatever its size.

    Plain ``int`` values are stored as 32-bit integers when they fit and as 64-bit ones otherwise;
    MongoDB compares both alike, but ``$type`` queries and other drivers tell them apart. Read
    back, both are plain ``int``.
    """

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return f"Int64({int(self)})"


@dataclass(frozen=True, slots=True)
class Binary:
    """Binary data with a BSON subtype other than 0 (``bytes``) and 4 (``uuid.UUID``).

    Documents without a model read any other subtype as one. A model field of this type
    (``Attr[bsonic.Binary]``) stores and reads every subtype, 0 and 4 included, with
    ``field(subtype=..., min_length=..., max_length=...)`` to constrain them.

    Attributes:
        data: The bytes.
        subtype: The BSON binary subtype (0-255; 3 is the legacy UUID representation, 5 MD5,
            6 encrypted data, 128-255 user defined).
    """

    data: bytes
    subtype: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise TypeError(f"Binary.data must be bytes, got {type(self.data).__name__}")
        if not 0 <= self.subtype <= 255:
            raise ValueError(f"Binary.subtype must be from 0 to 255, got {self.subtype}")


@dataclass(frozen=True, slots=True, order=True)
class Timestamp:
    """A BSON timestamp: a time of MongoDB's own, such as the oplog's.

    ``time`` is in seconds, ``increment`` orders operations within one second. Use ``datetime``
    for times of your own.
    """

    time: int
    increment: int

    def __post_init__(self) -> None:
        for name in ("time", "increment"):
            value = getattr(self, name)
            if not isinstance(value, int) or not 0 <= value < 2**32:
                raise ValueError(f"Timestamp.{name} must be an int from 0 to 2**32 - 1, got {value!r}")


_REGEX_FLAGS: Final = frozenset("ilmsux")


@dataclass(frozen=True, slots=True)
class Regex:
    """A BSON regular expression, as MongoDB runs it (PCRE syntax, which differs from :mod:`re`).

    A compiled ``re.Pattern`` is stored as one too (its flags ``re.I``, ``re.M``, ``re.S`` and
    ``re.X``); read back, it is a :class:`Regex`.

    Attributes:
        pattern: The pattern.
        flags: Option letters, from ``i`` (case insensitive), ``m`` (multiline), ``s`` (dot
            matches newlines), ``x`` (extended), ``l`` and ``u``.
    """

    pattern: str
    flags: str = ""

    def __post_init__(self) -> None:
        unknown = set(self.flags) - _REGEX_FLAGS
        if unknown:
            raise ValueError(f"Regex flags may be i, l, m, s, u and x, got {''.join(sorted(unknown))!r}")
        if "\0" in self.pattern:
            raise ValueError("Regex patterns must not contain NUL characters")

    @classmethod
    def _stored(cls, pattern: str, flags: str) -> Regex:
        """A regular expression as a server returned it, its flags unchecked.

        MongoDB stores any flags, so a read never fails on them; writing the value back refuses
        flags that bsonic does not know.
        """
        regex = object.__new__(cls)
        object.__setattr__(regex, "pattern", pattern)
        object.__setattr__(regex, "flags", flags)
        return regex


@dataclass(frozen=True, slots=True)
class Code:
    """JavaScript code (deprecated by MongoDB in queries; found in old data and ``$function``).

    Attributes:
        code: The code.
        scope: Variables of the code (``None`` for none; deprecated by MongoDB).
    """

    code: str
    scope: Mapping[str, Any] | None = None


class _Bound:
    """The smallest or the largest value: one instance, which compares below or above all others."""

    __slots__ = ()
    _instance: ClassVar[Any] = None
    _rank: ClassVar[int] = 0

    def __new__(cls) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @override
    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    @override
    def __eq__(self, other: object) -> bool:
        return type(other) is type(self)

    @override
    def __hash__(self) -> int:
        return hash(type(self).__name__)

    def __lt__(self, other: object) -> bool:
        return self._rank < 0 and type(other) is not type(self)

    def __gt__(self, other: object) -> bool:
        return self._rank > 0 and type(other) is not type(self)

    def __le__(self, other: object) -> bool:
        return self == other or self < other

    def __ge__(self, other: object) -> bool:
        return self == other or self > other

    @override
    def __reduce__(self) -> tuple[type[Self], tuple[()]]:
        return type(self), ()


class MinKey(_Bound):
    """BSON's min key: sorts before every other value (``MinKey()`` is always the same object)."""

    __slots__ = ()
    _rank = -1


class MaxKey(_Bound):
    """BSON's max key: sorts after every other value (``MaxKey()`` is always the same object)."""

    __slots__ = ()
    _rank = 1
