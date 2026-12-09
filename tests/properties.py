"""Field kinds and the values Hypothesis generates for them, for the property tests of the model layer.

Each :class:`Kind` is an annotation that bsonic stores (the table of docs/guides/modeling.md), the
model classes that hold it in a field named ``value`` (a native ``bsonic.Model`` and, where pydantic
has the type, a ``bsonic.PydanticModel``), and a strategy of values to assign to it: the values the
field holds, the values at the edges of what BSON stores (the ends of 32- and 64-bit integers, NaN,
-0.0 and infinities, Decimal128's digits and exponents, datetimes at the ends of the years and in
odd time zones, every Unicode plane, lone surrogates) and values it should refuse.

The properties (tests/unit/test_property_round_trips.py, tests/integration/test_property_round_trips.py):
a value is refused with a ``ValidationError`` when it is assigned or written, or the instance holds a
value that the field declares, and that value comes back exactly from every encoding, decoding and
read, and is matched by ``==`` on its own field: never a silent change.

``BSONIC_HYPOTHESIS_EXAMPLES`` sets the number of examples of each property (``--hypothesis-profile``
too: ``ci``, the default, or ``long``).
"""

from __future__ import annotations

import enum
import math
import types
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Any, ClassVar, Literal

from hypothesis import strategies as st

import bsonic
from bsonic import Attr, ObjectId, field
from bsonic._schema import schema_of

# ---- the types of the kinds ----------------------------------------------------------------------


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"
    EMPTY = ""
    ODD = "a.b$"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2
    HUGE = 2**62
    NEGATIVE = -(2**31) - 1


class Switch(enum.Enum):
    ON = True
    OFF = False


class Shade(enum.Enum):
    DARK = "dark"
    LIGHT = "light"


class Inner(bsonic.Document):
    """An embedded document with fields of several kinds."""

    number: Attr[int] = field(default=0)
    text: Attr[str] = field(default="")
    ratio: Attr[float] = field(default=0.0)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    child: Attr[Inner | None] = field(default=None)


class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[int]


class Money:
    """A type with a field's codec."""

    __slots__ = ("cents", "currency")

    def __init__(self, cents: int, currency: str) -> None:
        self.cents = cents
        self.currency = currency

    def __eq__(self, other: object) -> bool:
        return type(other) is Money and (other.cents, other.currency) == (self.cents, self.currency)

    def __hash__(self) -> int:
        return hash((self.cents, self.currency))

    def __repr__(self) -> str:
        return f"Money({self.cents!r}, {self.currency!r})"


class MoneyCodec(bsonic.Codec[Money]):
    def validate(self, value: object) -> Money:
        if type(value) is not Money:
            raise ValueError(f"expected Money, got {type(value).__name__}")
        return value

    def encode(self, value: Money) -> dict[str, Any]:
        return {"cents": value.cents, "currency": value.currency}

    def decode(self, value: object) -> Money:
        if not isinstance(value, dict) or list(value) != ["cents", "currency"]:
            raise ValueError("expected a document of cents and currency")
        return Money(value["cents"], value["currency"])


class Ticks:
    """A type that declares its codec on itself (``__bsonic_codec__``), stored as a 64-bit integer."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Ticks]]
    __slots__ = ("count",)

    def __init__(self, count: int) -> None:
        self.count = count

    def __eq__(self, other: object) -> bool:
        return type(other) is Ticks and other.count == self.count

    def __hash__(self) -> int:
        return hash(self.count)

    def __repr__(self) -> str:
        return f"Ticks({self.count!r})"


class TicksCodec(bsonic.Codec[Ticks]):
    def validate(self, value: object) -> Ticks:
        if type(value) is not Ticks:
            raise ValueError(f"expected Ticks, got {type(value).__name__}")
        return value

    def encode(self, value: Ticks) -> bsonic.Int64:
        return bsonic.Int64(value.count)

    def decode(self, value: object) -> Ticks:
        if type(value) is not int and type(value) is not bsonic.Int64:
            raise ValueError("expected an integer")
        return Ticks(int(value))


Ticks.__bsonic_codec__ = TicksCodec()


class FractionCodec(bsonic.Codec[Fraction]):
    """A registered codec of a class the application does not own."""

    def validate(self, value: object) -> Fraction:
        if type(value) is not Fraction2:
            raise ValueError(f"expected Fraction, got {type(value).__name__}")
        return value

    def encode(self, value: Fraction) -> list[str]:
        return [str(value.numerator), str(value.denominator)]  # as text: numerators beyond 64 bits

    def decode(self, value: object) -> Fraction:
        if not isinstance(value, list) or len(value) != 2 or not all(isinstance(part, str) for part in value):
            raise ValueError("expected [numerator, denominator]")
        numerator, denominator = int(value[0]), int(value[1])  # ValueError for text that is not a number
        if denominator == 0:
            raise ValueError("a denominator of 0")
        return Fraction2(numerator, denominator)


class Fraction2(Fraction):
    """Fraction's own registration is the application's (tests/unit/test_type_codecs.py may hold one)."""


bsonic.register_codec(Fraction2, FractionCodec())  # pyrefly: ignore[bad-argument-type]


class Target(bsonic.Model, collection="property_targets"):
    """What references refer to."""

    name: Attr[str] = field(default="")


class OtherTarget(bsonic.Model, collection="property_other_targets"):
    """What a union of references refers to besides :class:`Target`: a model whose id is an int."""

    id: Attr[int] = bsonic.id_field()


# ---- values -------------------------------------------------------------------------------------

INT32 = 2**31
INT64 = 2**63
EDGE_INTS = [0, 1, -1, INT32 - 1, -INT32, INT32, -INT32 - 1, INT64 - 1, -INT64, INT64, -INT64 - 1, 2**64, 2**53 + 1]


def integers() -> st.SearchStrategy[int]:
    """Integers, most of them in 64 bits, with the edges of 32 and 64 bits."""
    return st.one_of(
        st.sampled_from(EDGE_INTS),
        st.integers(min_value=-INT32 - 2, max_value=INT32 + 1),
        st.integers(min_value=-INT64 - 2, max_value=INT64 + 1),
        st.integers(),
    )


def floats() -> st.SearchStrategy[float]:
    """Every float: NaN (with payloads and signs), -0.0, infinities, subnormals."""
    return st.one_of(
        st.sampled_from([0.0, -0.0, math.inf, -math.inf, math.nan, -math.nan, 5e-324, 1.7976931348623157e308]),
        st.floats(allow_nan=True, allow_infinity=True, allow_subnormal=True),
        st.integers(min_value=0, max_value=2**64 - 1).map(lambda bits: _float_of_bits(bits)),
    )


def _float_of_bits(bits: int) -> float:
    import struct

    return struct.unpack("<d", bits.to_bytes(8, "little"))[0]


def decimals() -> st.SearchStrategy[Decimal]:
    """Decimals inside and outside Decimal128's 34 digits and exponents of -6176 to 6111, and the specials."""
    built = st.builds(
        lambda sign, digits, exponent: Decimal((sign, digits, exponent)),
        st.sampled_from([0, 1]),
        st.lists(st.integers(min_value=0, max_value=9), min_size=1, max_size=40).map(tuple),
        st.one_of(
            st.integers(min_value=-6200, max_value=6200), st.sampled_from([-6176, -6177, 6111, 6112, -6143, 6144])
        ),
    )
    specials = st.sampled_from(
        [
            *map(Decimal, ["NaN", "-NaN", "sNaN", "NaN123", "Infinity", "-Infinity", "-0", "0E-6176", "0E+6111"]),
            *map(Decimal, ["9" * 34, "9" * 35, "1E-6176", "1E+6144", "1" + "0" * 33 + "E+6111", "1E-6177"]),
        ]
    )
    return st.one_of(specials, built, st.decimals(allow_nan=True, allow_infinity=True))


def texts() -> st.SearchStrategy[str]:
    """Strings of every plane, with NUL, lone surrogates and the characters of operators and paths."""
    return st.one_of(
        st.text(st.characters(codec=None, exclude_categories=()), max_size=20),
        st.lists(
            st.sampled_from(["\x00", "$", ".", "\ud800", "\udfff", "\U0010ffff", "\ufeff", "\u00e9", "e\u0301"]),
            max_size=6,
        ).map("".join),
        st.text(st.characters(min_codepoint=0x10000, max_codepoint=0x10FFFF), max_size=6),
    )


def keys() -> st.SearchStrategy[str]:
    """Keys of dicts: ordinary ones, and those MongoDB would read as operators or paths."""
    return st.one_of(
        st.text(st.characters(codec="utf-8", exclude_characters="\x00$."), min_size=1, max_size=8),
        st.sampled_from(["", "$", "$set", "a.b", ".", "a$", "\x00", "a\x00b", "_id", "\ud800", "é"]),
        texts(),
    )


def timezones() -> st.SearchStrategy[tzinfo | None]:
    return st.one_of(
        st.none(),
        st.just(UTC),
        st.integers(min_value=-(24 * 60 - 1), max_value=24 * 60 - 1).map(lambda m: timezone(timedelta(minutes=m))),
        st.integers(min_value=-86399999999, max_value=86399999999).map(lambda us: timezone(timedelta(microseconds=us))),
        st.timezones(),
    )


def datetimes() -> st.SearchStrategy[datetime]:
    """Datetimes of every year, naive and aware, around the epoch and the ends of the range."""
    epoch = datetime(1970, 1, 1)
    near_epoch = st.integers(min_value=-5_000_000, max_value=5_000_000).map(
        lambda us: epoch + timedelta(microseconds=us)
    )
    edges = st.sampled_from(
        [datetime.min, datetime.max, datetime(1, 1, 1, 0, 0, 0, 999), datetime(9999, 12, 31, 23, 59, 59, 999000)]
    )
    naive = st.one_of(st.datetimes(), near_epoch, edges)
    return st.builds(
        lambda moment, zone, fold: moment.replace(tzinfo=zone, fold=fold), naive, timezones(), st.sampled_from([0, 1])
    )


#: What MongoDB replaces with the time of the insert when a document holds it at its top level (a field of a
#: model holds it there), so that the field would not read back as written (docs/reference/bson-types.md).
EMPTY_TIMESTAMP = bsonic.Timestamp(0, 0)
#: A BSON column (binary subtype 7) that MongoDB accepts: no columns, ended (a server validates them).
EMPTY_COLUMN = b"\x00"
#: The binary subtypes a server stores whatever their data: it validates subtype 7 (BSON columns), and
#: the data of the others is the application's.
SUBTYPES = [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 0x7F, 0x80, 0xFE, 0xFF]


def binaries() -> st.SearchStrategy[bsonic.Binary]:
    """Binary values of every subtype, short and long, with the data that readers might mistake: UUIDs, empty."""
    data = st.one_of(
        st.binary(max_size=8),
        st.binary(min_size=16, max_size=16),
        st.sampled_from([b"", b"\x00", b"\x00" * 4, b"\xff" * 300]),
    )
    return st.one_of(
        st.builds(bsonic.Binary, data, st.sampled_from(SUBTYPES)),
        st.builds(bsonic.Binary, st.just(EMPTY_COLUMN), st.just(7)),
    )


def bson_values(depth: int = 2) -> st.SearchStrategy[Any]:
    """Values of ``Any`` fields: what the client decodes, nested, with odd keys among them."""
    scalars = st.one_of(
        st.none(),
        st.booleans(),
        integers(),
        floats(),
        texts(),
        st.binary(max_size=16),
        decimals(),
        datetimes(),
        st.builds(ObjectId),
        st.uuids(),
        integers().map(lambda value: bsonic.Int64(value) if -INT64 <= value < INT64 else value),
        st.builds(bsonic.Timestamp, st.integers(0, 2**32 - 1), st.integers(0, 2**32 - 1)),
        st.just(bsonic.MinKey()),
        st.just(bsonic.MaxKey()),
        binaries(),
    )
    if depth == 0:
        return scalars
    inner = bson_values(depth - 1)
    return st.one_of(
        scalars,
        st.lists(inner, max_size=4),
        st.dictionaries(keys(), inner, max_size=4),
    )


# ---- kinds --------------------------------------------------------------------------------------


class Kind:
    """A field kind: its annotation, the models that hold it, and the values to try.

    Attributes:
        name: The kind's name (test ids, model and collection names).
        annotation: The annotation of a native model's field (in ``Attr[...]``), or ``None``.
        values: The values to assign.
        options: The ``field(...)`` options of the native field.
        pydantic: The annotation of a ``PydanticModel`` field, if pydantic has the type.
        expected: What the field holds when it takes a value (a documented conversion), or
            ``None`` to check only that what it holds comes back as it is.
        read: What reads give back for a value the field holds, where they give another type
            (``Any``).
        equality: Whether ``==`` on the field is checked.
    """

    def __init__(
        self,
        name: str,
        annotation: Any,
        values: st.SearchStrategy[Any],
        *,
        options: Mapping[str, Any] | None = None,
        pydantic: Any = None,
        expected: Callable[[Any], Any] | None = None,
        read: Callable[[Any], Any] | None = None,
        equality: bool = True,
    ) -> None:
        self.name = name
        self.annotation = annotation
        self.values = values
        self.options = dict(options or {})
        self.pydantic = pydantic
        self.expected = expected
        self.read = read
        self.equality = equality

    def __repr__(self) -> str:
        return self.name

    @property
    def native(self) -> type[Any] | None:
        return _native(self) if self.annotation is not None else None

    @property
    def pydantic_model(self) -> type[Any] | None:
        return _pydantic(self) if self.pydantic is not None else None


_NATIVE: dict[str, type[Any]] = {}
_PYDANTIC: dict[str, type[Any]] = {}


def _native(kind: Kind) -> type[Any]:
    if kind.name not in _NATIVE:
        namespace: dict[str, Any] = {
            "__annotations__": {"value": Attr[kind.annotation]},
            "__module__": __name__,
            "__qualname__": f"Native_{kind.name}",
        }
        if kind.options:
            namespace["value"] = field(**kind.options)
        _NATIVE[kind.name] = types.new_class(
            f"Native_{kind.name}",
            (bsonic.Model,),
            {"collection": f"property_{kind.name}"},
            lambda ns: ns.update(namespace),
        )
    return _NATIVE[kind.name]


def _pydantic(kind: Kind) -> type[Any]:
    if kind.name not in _PYDANTIC:
        namespace: dict[str, Any] = {
            "__annotations__": {"value": kind.pydantic},
            "__module__": __name__,
            "__qualname__": f"Pydantic_{kind.name}",
            "model_config": __import__("pydantic").ConfigDict(arbitrary_types_allowed=True),
        }
        _PYDANTIC[kind.name] = types.new_class(
            f"Pydantic_{kind.name}",
            (bsonic.PydanticModel,),
            {"collection": f"property_pydantic_{kind.name}"},
            lambda ns: ns.update(namespace),
        )
    return _PYDANTIC[kind.name]


def _pydantic_documents() -> tuple[type[Any], type[Any], type[Any]]:
    from pydantic import BaseModel, Field

    class PInner(BaseModel):
        number: int = 0
        text: str = ""
        ratio: float = 0.0
        labels: dict[str, int] = Field(default_factory=dict)

    class PCircle(BaseModel):
        kind: Literal["circle"] = "circle"
        radius: float

    class PSquare(BaseModel):
        kind: Literal["square"] = "square"
        side: int

    return PInner, PCircle, PSquare


PInner, PCircle, PSquare = _pydantic_documents()


def _millis(moment: datetime) -> datetime:
    """A datetime as a field holds it: in UTC, to the millisecond."""
    moment = moment.astimezone(UTC)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def as_stored(value: Any) -> Any:
    """A value of a pydantic field as a write stores it: datetimes and timedeltas to the millisecond."""
    if isinstance(value, datetime):
        return _millis(value)
    if isinstance(value, timedelta):
        return value // timedelta(milliseconds=1) * timedelta(milliseconds=1)
    if isinstance(value, list | tuple | set | frozenset):
        return type(value)(as_stored(item) for item in value)
    if isinstance(value, dict):
        return {key: as_stored(item) for key, item in value.items()}
    return value


def as_read(value: Any) -> Any:
    """A value of an ``Any`` field as the client reads it back (docs/reference/bson-types.md)."""
    if isinstance(value, bsonic.Int64):
        return int(value)
    if isinstance(value, bytearray | memoryview):
        return bytes(value)
    if isinstance(value, bsonic.Binary) and value.subtype == 0:
        return value.data
    if isinstance(value, bsonic.Binary) and value.subtype == 4 and len(value.data) == 16:
        return uuid.UUID(bytes=value.data)
    if isinstance(value, datetime):
        return _millis(value)
    if isinstance(value, list | tuple):
        return [as_read(item) for item in value]
    if isinstance(value, Mapping):
        return {key: as_read(item) for key, item in value.items()}
    return value


def _floor_millis(span: timedelta) -> timedelta:
    """A timedelta as a field holds it: whole milliseconds, rounded down."""
    return span // timedelta(milliseconds=1) * timedelta(milliseconds=1)


def _inner(depth: int) -> st.SearchStrategy[Inner]:
    child: st.SearchStrategy[Inner | None] = st.none() if depth == 0 else st.one_of(st.none(), _inner(depth - 1))
    return st.builds(
        Inner,
        number=integers(),
        text=texts(),
        ratio=floats(),
        labels=st.dictionaries(keys(), integers(), max_size=3),
        child=child,
    )


def _pinner() -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries(
        {
            "number": integers(),
            "text": texts(),
            "ratio": floats(),
            "labels": st.dictionaries(keys(), integers(), max_size=3),
        }
    )


def _shapes() -> st.SearchStrategy[Circle | Square]:
    return st.one_of(st.builds(Circle, radius=floats()), st.builds(Square, side=integers()))


def _pshapes() -> st.SearchStrategy[dict[str, Any]]:
    return st.one_of(
        st.builds(lambda radius: {"kind": "circle", "radius": radius}, floats()),
        st.builds(lambda side: {"kind": "square", "side": side}, integers()),
    )


def _ref_unions() -> st.SearchStrategy[Any]:
    """References to one of two models, instances, their stored form, and what the field refuses (an id alone)."""
    names = st.one_of(st.sampled_from(["Target", "OtherTarget"]), texts())
    ids = st.one_of(st.builds(ObjectId), integers(), texts())
    return st.one_of(
        st.builds(ObjectId).map(lambda oid: bsonic.Ref(Target, oid)),
        st.integers(-(2**63), 2**63 - 1).map(lambda value: bsonic.Ref(OtherTarget, value)),
        st.builds(Target, name=texts()),
        st.builds(lambda model, id: {"model": model, "id": id}, names, ids),
        ids,
    )


def _refs() -> st.SearchStrategy[Any]:
    return st.one_of(
        st.builds(ObjectId), st.builds(ObjectId).map(lambda oid: str(oid)), st.builds(Target, name=texts())
    )


KINDS: list[Kind] = [
    Kind("int", int, st.one_of(integers(), st.booleans(), st.sampled_from(list(Level))), pydantic=int),
    Kind("float", float, st.one_of(floats(), integers(), st.booleans()), pydantic=float),
    Kind("decimal", Decimal, st.one_of(decimals(), integers()), pydantic=Decimal),
    Kind("bool", bool, st.one_of(st.booleans(), st.sampled_from([0, 1, 1.0, Switch.ON])), pydantic=bool),
    Kind("str", str, st.one_of(texts(), st.sampled_from(list(Color))), pydantic=str),
    Kind(
        "bytes",
        bytes,
        st.one_of(st.binary(max_size=64), st.binary(max_size=8).map(bytearray), st.binary(max_size=8).map(memoryview)),
        pydantic=bytes,
    ),
    Kind(
        "binary",
        bsonic.Binary,
        st.one_of(binaries(), st.binary(max_size=8), st.just(None)),
        pydantic=bsonic.Binary,
    ),
    Kind("datetime", datetime, datetimes(), pydantic=datetime, expected=_millis),
    Kind("date", date, st.one_of(st.dates(), datetimes()), pydantic=date),
    Kind("timedelta", timedelta, st.timedeltas(), pydantic=timedelta, expected=_floor_millis),
    Kind("uuid", uuid.UUID, st.one_of(st.uuids(), st.uuids().map(str)), pydantic=uuid.UUID),
    Kind(
        "objectid",
        ObjectId,
        st.one_of(
            st.binary(min_size=12, max_size=12).map(ObjectId),
            st.binary(min_size=12, max_size=12).map(lambda b: b.hex()),
        ),
        pydantic=ObjectId,
    ),
    Kind(
        "str_enum",
        Color,
        st.one_of(st.sampled_from(list(Color)), st.sampled_from(["red", "blue", "", "green"])),
        pydantic=Color,
    ),
    Kind("int_enum", Level, st.one_of(st.sampled_from(list(Level)), integers(), st.booleans()), pydantic=Level),
    Kind(
        "bool_enum",
        Switch,
        st.one_of(st.sampled_from(list(Switch)), st.booleans(), st.sampled_from([0, 1])),
        pydantic=Switch,
    ),
    Kind(
        "literal",
        Literal["a", "b", 1, 2],
        st.sampled_from(["a", "b", 1, 2, True, 1.0, "c", Shade.DARK]),
        pydantic=Literal["a", "b", 1, 2],
    ),
    Kind(
        "literal_enum",
        Literal[Shade.DARK],
        st.sampled_from([Shade.DARK, "dark", Shade.LIGHT]),
        pydantic=Literal[Shade.DARK],
    ),
    Kind("document", Inner, _inner(2), pydantic=None),
    Kind("pydantic_document", None, _pinner(), pydantic=PInner),
    Kind("union", Circle | Square, _shapes(), options={"discriminator": "kind"}),
    Kind(
        "pydantic_union",
        None,
        _pshapes(),
        pydantic=Annotated[PCircle | PSquare, __import__("pydantic").Field(discriminator="kind")],
    ),
    Kind(
        "list",
        list[int],
        st.one_of(st.lists(integers(), max_size=6), st.lists(integers(), max_size=4).map(tuple)),
        pydantic=list[int],
    ),
    Kind("list_of_floats", list[float], st.lists(st.one_of(floats(), integers()), max_size=6), pydantic=list[float]),
    Kind("tuple", tuple[str, ...], st.lists(texts(), max_size=5).map(tuple), pydantic=tuple[str, ...]),
    Kind("set", set[str], st.sets(texts(), max_size=6), pydantic=set[str]),
    Kind("frozenset", frozenset[int], st.frozensets(integers(), max_size=6), pydantic=frozenset[int]),
    Kind("set_of_floats", set[float], st.sets(floats(), max_size=6), pydantic=set[float]),
    Kind("dict", dict[str, int], st.dictionaries(keys(), integers(), max_size=5), pydantic=dict[str, int]),
    Kind(
        "dict_of_lists",
        dict[str, list[datetime]],
        st.dictionaries(keys(), st.lists(datetimes(), max_size=3), max_size=3),
        pydantic=dict[str, list[datetime]],
    ),
    Kind("optional", int | None, st.one_of(st.none(), integers()), pydantic=int | None),
    Kind("int_or_str", int | str, st.one_of(integers(), texts()), pydantic=int | str),
    Kind("ref", bsonic.Ref[Target], _refs(), pydantic=bsonic.Ref[Target]),
    Kind(
        "ref_union",
        bsonic.Ref[Target] | bsonic.Ref[OtherTarget],
        _ref_unions(),
        pydantic=bsonic.Ref[Target] | bsonic.Ref[OtherTarget],
    ),
    Kind("any", Any, bson_values().filter(lambda value: value != EMPTY_TIMESTAMP), read=as_read),
    Kind("field_codec", Money, st.builds(Money, integers(), texts()), options={"codec": MoneyCodec()}),
    Kind(
        "pydantic_field_codec",
        None,
        st.builds(Money, integers(), texts()),
        pydantic=Annotated[Money, bsonic.UseCodec(MoneyCodec())],
    ),
    Kind("type_codec", Ticks, st.builds(Ticks, integers()), pydantic=Ticks),
    Kind("type_codecs", list[Ticks], st.lists(st.builds(Ticks, integers()), max_size=4), pydantic=list[Ticks]),
    Kind(
        "registered_codec",
        Fraction2,
        st.builds(lambda n, d: Fraction2(n, d), integers(), integers().filter(bool)),
        pydantic=Fraction2,
    ),
    Kind("epoch_millis", datetime, datetimes(), options={"codec": bsonic.EpochMillisCodec()}),
    Kind("uuid_legacy", uuid.UUID, st.uuids(), options={"codec": bsonic.UUIDCodec(legacy="java")}),
]


def kind(name: str) -> Kind:
    return next(kind for kind in KINDS if kind.name == name)


# ---- comparisons --------------------------------------------------------------------------------


def same(a: Any, b: Any, path: str = "value") -> str | None:
    """Where ``b`` differs from ``a`` (types, signs of zeros, NaNs, key order, time zones), or ``None``."""
    if type(a) is not type(b):
        return f"{path}: {type(a).__name__} became {type(b).__name__} ({a!r} -> {b!r})"
    if isinstance(a, float):
        if math.isnan(a) and math.isnan(b):
            return None
        if a == b and math.copysign(1.0, a) == math.copysign(1.0, b):
            return None
        return f"{path}: {a!r} became {b!r}"
    if isinstance(a, Decimal):
        return None if a.as_tuple() == b.as_tuple() else f"{path}: {a!r} became {b!r}"
    if isinstance(a, datetime):
        # fold tells apart only the repeated local times of a time zone: UTC has none.
        if a == b and a.utcoffset() == b.utcoffset():
            return None
        return f"{path}: {a!r} became {b!r}"
    if isinstance(a, list | tuple):
        if len(a) != len(b):
            return f"{path}: {len(a)} elements became {len(b)}"
        for index, (x, y) in enumerate(zip(a, b, strict=True)):
            if (problem := same(x, y, f"{path}[{index}]")) is not None:
                return problem
        return None
    if isinstance(a, set | frozenset):
        if len(a) != len(b):
            return f"{path}: {len(a)} elements became {len(b)}"
        rest = list(b)
        for x in a:
            match = next((y for y in rest if same(x, y) is None), _MISSING)
            if match is _MISSING:
                return f"{path}: {x!r} is missing"
            rest.remove(match)
        return None
    if isinstance(a, dict):
        if list(a) != list(b):
            return f"{path}: keys {list(a)!r} became {list(b)!r}"
        for key in a:
            if (problem := same(a[key], b[key], f"{path}[{key!r}]")) is not None:
                return problem
        return None
    if isinstance(a, bsonic.Ref):
        return same(a.id, b.id, f"{path}.id")
    if isinstance(a, bsonic.Document):
        for name in schema_of(type(a)).fields:
            if (problem := same(getattr(a, name), getattr(b, name), f"{path}.{name}")) is not None:
                return problem
        return None
    if hasattr(type(a), "model_fields"):  # a pydantic model
        for name in type(a).model_fields:
            if (problem := same(getattr(a, name), getattr(b, name), f"{path}.{name}")) is not None:
                return problem
        return None
    if isinstance(a, memoryview):
        return None if a.tobytes() == b.tobytes() else f"{path}: {a!r} became {b!r}"
    return None if a == b else f"{path}: {a!r} became {b!r}"


_MISSING = object()
