"""Field types: what assignment accepts, how values are stored, and what reads give back."""

from __future__ import annotations

import enum
import struct
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal, override

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, Binary, DocumentDecodeError, InvalidDocumentError, ObjectId, ValidationError, _core, field
from bsonic._schema import schema_of
from bsonic.expressions import compile_filter, compile_update


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Everything(bsonic.Document):
    text: Attr[str] = field(default="")
    number: Attr[int] = field(default=0)
    ratio: Attr[float] = field(default=0.0)
    amount: Attr[Decimal] = field(default=Decimal(0))
    flag: Attr[bool] = field(default=False)
    data: Attr[bytes] = field(default=b"")
    moment: Attr[datetime] = field(default=datetime(2000, 1, 1, tzinfo=UTC))
    day: Attr[date] = field(default=date(2000, 1, 1))
    span: Attr[timedelta] = field(default=timedelta(0))
    key: Attr[uuid.UUID] = field(default=uuid.UUID(int=0))
    ref: Attr[ObjectId] = field(default=ObjectId("0" * 24))
    color: Attr[Color] = field(default=Color.RED)
    level: Attr[Level] = field(default=Level.LOW)
    mode: Attr[Literal["fast", "safe"]] = field(default="safe")
    anything: Attr[Any] = field(default=None)
    names: Attr[list[str]] = field(default_factory=list)
    pair: Attr[tuple[int, ...]] = field(default=())
    unique: Attr[set[str]] = field(default_factory=set)
    frozen: Attr[frozenset[int]] = field(default=frozenset())
    labels: Attr[dict[str, str]] = field(default_factory=dict)
    maybe: Attr[int | None] = field(default=None)
    either: Attr[int | str] = field(default=0)


def round_trip[T: bsonic.Document](instance: T) -> T:
    return instance.from_document(instance.to_document())


def stored(instance: bsonic.Document) -> dict[str, Any]:
    return instance.to_document()


@pytest.mark.parametrize(
    "span", [timedelta.max, timedelta.min, timedelta(days=106_752), timedelta(days=-106_752, microseconds=1)]
)
def test_the_longest_durations_are_stored_in_milliseconds_without_overflow(span: timedelta) -> None:
    # Their microseconds overflow 64 bits (from about 106,751 days); their milliseconds never do.
    millis = span // timedelta(milliseconds=1)
    assert stored(Everything(span=span))["span"] == millis
    assert round_trip(Everything(span=span)).span == timedelta(milliseconds=millis)


@pytest.mark.parametrize(
    "moment",
    [
        datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))),
        datetime(1, 1, 1, 1, tzinfo=timezone(timedelta(hours=5))),
    ],
)
def test_datetimes_outside_the_years_python_holds_in_utc_are_refused(moment: datetime) -> None:
    with pytest.raises(ValidationError, match="moment") as caught:
        Everything(moment=moment)
    assert "years 1 to 9999" in str(caught.value)


@pytest.mark.parametrize("amount", [Decimal("sNaN"), Decimal("-NaN"), Decimal("NaN12")])
def test_decimal_nans_that_decimal128_would_change_are_refused(amount: Decimal) -> None:
    with pytest.raises(ValidationError, match="decimal128"):
        Everything(amount=amount)


def test_every_type_round_trips() -> None:
    value = Everything(
        text="ünï ✓",
        number=-(2**63),
        ratio=1.5,
        amount=Decimal("12.30"),
        flag=True,
        data=b"\x00\x01",
        moment=datetime(2026, 12, 4, 10, 30, 15, 123000, tzinfo=UTC),
        day=date(2026, 12, 4),
        span=timedelta(days=-1, milliseconds=5),
        key=uuid.uuid4(),
        ref=ObjectId(),
        color=Color.BLUE,
        level=Level.HIGH,
        mode="fast",
        anything={"nested": [1, "two"]},
        names=["a", "b"],
        pair=(1, 2),
        unique={"x", "y"},
        frozen=frozenset({3}),
        labels={"de": "Hallo"},
        maybe=5,
        either="five",
    )
    back = round_trip(value)
    assert back == value
    assert type(back.pair) is tuple
    assert type(back.unique) is set
    assert type(back.frozen) is frozenset
    assert back.color is Color.BLUE
    assert back.level is Level.HIGH
    assert back.moment.tzinfo is UTC


def test_values_are_stored_as_their_bson_types() -> None:
    document = stored(Everything(color=Color.BLUE, level=Level.HIGH, day=date(2026, 1, 2), span=timedelta(seconds=2)))
    assert document["color"] == "blue"
    assert type(document["color"]) is str
    assert document["level"] == 2
    assert type(document["level"]) is int
    assert document["day"] == datetime(2026, 1, 2, tzinfo=UTC)
    assert document["span"] == 2000
    assert document["amount"] == Decimal(0)
    assert document["key"] == uuid.UUID(int=0)


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("text", Color.RED, "red"),
        ("number", Level.HIGH, 2),
        ("ratio", 3, 3.0),
        ("amount", 7, Decimal(7)),
        ("data", bytearray(b"ab"), b"ab"),
        ("key", "12345678-1234-5678-1234-567812345678", uuid.UUID("12345678-1234-5678-1234-567812345678")),
        ("ref", "5f1d7f1b2c3a4b5c6d7e8f90", ObjectId("5f1d7f1b2c3a4b5c6d7e8f90")),
        ("color", "blue", Color.BLUE),
        ("level", 2, Level.HIGH),
        ("pair", [1, 2], (1, 2)),
        ("unique", ["a", "a"], {"a"}),
        ("names", ("a", "b"), ["a", "b"]),
        ("either", Level.LOW, 1),
    ],
)
def test_assignment_converts_what_is_stored_the_same(name: str, value: Any, expected: Any) -> None:
    instance = Everything()
    setattr(instance, name, value)
    assert getattr(instance, name) == expected
    assert type(getattr(instance, name)) is type(expected)


def test_datetimes_are_aware_utc_milliseconds() -> None:
    instance = Everything()
    instance.moment = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone(timedelta(hours=2)))
    assert instance.moment == datetime(2026, 1, 1, 10, 0, 0, 123000, tzinfo=UTC)
    assert instance.moment.tzinfo is UTC
    with pytest.raises(ValidationError, match="datetimes must be aware"):
        instance.moment = datetime(2026, 1, 1)
    instance.span = timedelta(microseconds=1500)
    assert instance.span == timedelta(milliseconds=1)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("text", 1, "expected str, got int"),
        ("number", True, "expected int, got bool"),
        ("number", 2**63, "integers must fit in 64 bits"),
        ("number", 1.0, "expected int, got float"),
        ("ratio", "1", "expected float, got str"),
        ("amount", 1.5, "expected Decimal, got float"),
        ("amount", Decimal("1" * 35), "cannot be stored exactly as a BSON decimal128"),
        ("flag", 1, "expected bool, got int"),
        ("data", "x", "expected bytes, got str"),
        ("day", datetime(2026, 1, 1, tzinfo=UTC), "expected date, got datetime"),
        ("key", "nope", "expected a UUID"),
        ("ref", "nope", "expected an ObjectId"),
        ("color", "green", r"expected Color \(one of 'red', 'blue'\)"),
        ("mode", "slow", r"expected Literal\['fast', 'safe'\]"),
        ("names", "ab", r"expected list\[str\], got str"),
        ("labels", {"$where": "x"}, "keys must not start with '\\$'"),
        ("labels", {"a.b": "x"}, "keys must not contain '.'"),
        ("labels", {1: "x"}, "keys must be str"),
        ("either", 1.5, "expected int | str, got float"),
    ],
)
def test_assignment_refuses_other_types(name: str, value: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        setattr(Everything(), name, value)


def test_floats_refuse_integers_that_a_double_cannot_hold_exactly() -> None:
    # A double holds every integer up to 2**53, and some beyond: the others would be rounded (#200).
    for exact in (2**53, -(2**53), 2**60, 2**1023):
        assert Everything(ratio=exact).ratio == float(exact)
    for inexact in (2**53 + 1, -(2**53) - 1, 2**63 - 1):
        with pytest.raises(ValidationError, match="ratio: the integer cannot be stored exactly as a float"):
            Everything(ratio=inexact)
        with pytest.raises(ValidationError, match="the integer cannot be stored exactly as a float"):
            compile_filter(Floats.values.contains(inexact))
    with pytest.raises(ValidationError, match="values\\[1\\]: the integer cannot be stored exactly as a float"):
        Floats(values=[1, 2**53 + 1])
    # A list edited in place skips assignment: its write refuses the integer, rather than round it.
    floats = Floats(values=[1.5])
    floats.values.append(2**53 + 1)
    with pytest.raises(InvalidDocumentError, match=r"values\[1\]: the integer cannot be stored exactly as a float"):
        floats.to_document()
    floats.values[1] = 2**60
    assert floats.to_document()["values"] == [1.5, 2.0**60]


def test_enums_take_values_of_the_type_of_their_members_values() -> None:
    # Python's Enum(value) compares with ==: True would find Level.LOW, 1 Switch.ON (#201).
    for name, value in (("level", True), ("level", 1.0), ("level", "1"), ("switch", 1), ("color", b"red")):
        values: dict[str, Any] = {name: value}
        with pytest.raises(ValidationError, match=f"{name}: expected"):
            Flags(**values)
        with pytest.raises(ValidationError, match="expected"):
            compile_filter(getattr(Flags, name) == value)
    flags = Flags(level=2, switch=False, color="blue")  # type: ignore[arg-type]
    assert (flags.level, flags.switch, flags.color) == (Level.HIGH, Switch.OFF, Color.BLUE)
    assert Flags(level=Level.LOW, switch=Switch.ON, color=Color.RED).switch is Switch.ON
    subclasses = Flags(level=Other.ONE, switch=True, color=Text("red"))  # type: ignore[arg-type]
    assert subclasses.level is Level.LOW  # int and str subclasses


class Switch(enum.Enum):
    ON = True
    OFF = False


class Other(enum.IntEnum):
    ONE = 1


class Text(str):
    __slots__ = ()


class Flags(bsonic.Document):
    level: Attr[Level] = field(default=Level.LOW)
    switch: Attr[Switch] = field(default=Switch.OFF)
    color: Attr[Color] = field(default=Color.RED)


class Floats(bsonic.Document):
    values: Attr[list[float]] = field(default_factory=list)


def test_problems_inside_values_name_their_paths_and_mask_keys() -> None:
    with pytest.raises(ValidationError) as caught:
        Everything(labels={"secret-key": 1, "ok": "x"}, names=["a", 1])  # type: ignore[dict-item, list-item]
    paths = [problem.path for problem in caught.value.errors]
    assert paths == ["names[1]", "labels['secret-key']"]
    assert "secret-key" not in str(caught.value)
    assert "labels[…]: expected str, got int" in str(caught.value)


def test_constraints_apply_to_each_kind() -> None:
    class Limits(bsonic.Document):
        code: Attr[str] = field(default="AB", pattern=r"[A-Z]{2}")
        items: Attr[list[int]] = field(default_factory=list, max_length=2)
        score: Attr[float] = field(default=0.5, gt=0, le=1)
        when: Attr[datetime | None] = field(default=None, ge=datetime(2000, 1, 1, tzinfo=UTC))

    limits = Limits()
    with pytest.raises(ValidationError, match="must match the pattern"):
        limits.code = "ABC"  # fullmatch
    with pytest.raises(ValidationError, match="must have a length of at most 2"):
        limits.items = [1, 2, 3]
    with pytest.raises(ValidationError, match="must be > 0"):
        limits.score = 0
    limits.when = None  # constraints skip None
    with pytest.raises(ValidationError, match="must be >= "):
        limits.when = datetime(1999, 1, 1, tzinfo=UTC)


# ---- reading stored documents ---------------------------------------------------------------


def decode(cls: type[bsonic.Document], document: dict[str, Any]) -> Any:
    return cls.from_document(document)


def test_reads_check_each_value_against_its_field() -> None:
    with pytest.raises(DocumentDecodeError) as caught:
        decode(Everything, {"text": 1, "names": ["a", 2], "labels": {"x": 1}, "color": "green"})
    error = caught.value
    assert error.model is Everything
    assert [(problem.path, problem.message) for problem in error.errors] == [
        ("text", "expected str, got BSON int"),
        ("names[1]", "expected str, got BSON int"),
        ("labels['x']", "expected str, got BSON int"),
        ("color", "a value that Color does not declare"),
    ]
    assert "labels[…]: expected str" in str(error)
    assert str(error).startswith("Everything: a stored document does not fit the model: text: expected str")


def test_reads_accept_what_other_writers_store() -> None:
    instance = decode(Everything, {"number": 3.0, "ratio": 2, "amount": 5, "maybe": None})
    assert instance.number == 3
    assert type(instance.number) is int
    assert instance.ratio == 2.0
    assert type(instance.ratio) is float
    assert instance.amount == Decimal(5)
    assert instance.maybe is None
    with pytest.raises(DocumentDecodeError, match="a double that is not a whole number"):
        decode(Everything, {"number": 3.5})


def test_a_date_must_be_midnight() -> None:
    assert decode(Everything, {"day": datetime(2026, 1, 2, tzinfo=UTC)}).day == date(2026, 1, 2)
    with pytest.raises(DocumentDecodeError, match="not at midnight UTC"):
        decode(Everything, {"day": datetime(2026, 1, 2, 3, tzinfo=UTC)})


def test_uuids_and_bytes_check_their_binary_subtypes() -> None:
    with pytest.raises(DocumentDecodeError, match="expected UUID \\(binary subtype 4\\), got binary subtype 3"):
        decode(Everything, {"key": Binary(b"\x00" * 16, 3)})
    with pytest.raises(DocumentDecodeError, match="expected bytes \\(binary subtype 0\\), got binary subtype 4"):
        decode(Everything, {"data": uuid.uuid4()})


def test_a_uuid_of_the_wrong_length_or_the_legacy_subtype_says_what_is_wrong_and_what_reads_it() -> None:
    with pytest.raises(DocumentDecodeError, match=r"a UUID of 16 bytes .* got 15 bytes of binary subtype 4"):
        decode(Everything, {"key": Binary(b"\x00" * 15, 4)})
    with pytest.raises(DocumentDecodeError, match=r"legacy representation .* codec=bsonic\.UUIDCodec\(legacy="):
        decode(Everything, {"key": Binary(b"\x00" * 16, 3)})
    with pytest.raises(DocumentDecodeError, match="got binary subtype 5") as other:
        decode(Everything, {"key": Binary(b"\x00" * 16, 5)})
    assert "UUIDCodec" not in str(other.value)


def element(tag: int, payload: bytes, key: bytes) -> bytes:
    """The bytes of a document with one element, for values Python cannot write."""
    body = bytes([tag]) + key + b"\x00" + payload
    return struct.pack("<i", len(body) + 5) + body + b"\x00"


def read(cls: type[bsonic.Document], data: bytes) -> Any:
    """An instance of ``cls`` decoded from BSON's bytes, as reads decode them."""
    return _core.decode_model(schema_of(cls).plan, data, keep_raw=False)


def test_old_binary_reads_as_its_data() -> None:
    # Subtype 2 repeats the data's length inside the data (MongoDB's drivers strip it).
    old = element(0x05, struct.pack("<i", 7) + b"\x02" + struct.pack("<i", 3) + b"abc", key=b"anything")
    assert read(Everything, old).anything == _core.decode(old)["anything"] == Binary(b"abc", 2)
    assert read(Everything, _core.encode({"anything": Binary(b"abc", 2)})).anything == Binary(b"abc", 2)
    lying = element(0x05, struct.pack("<i", 7) + b"\x02" + struct.pack("<i", 9) + b"abc", key=b"anything")
    with pytest.raises(bsonic.errors.InvalidResponseError, match="old binary"):
        read(Everything, lying)


def test_regular_expressions_keep_the_flags_the_server_stored() -> None:
    # MongoDB stores any flags in a BSON regular expression; bsonic writes only those it knows.
    stored_regex = element(0x0B, b"^a\x00qz\x00", key=b"anything")
    for value in (read(Everything, stored_regex).anything, _core.decode(stored_regex)["anything"]):
        assert (type(value), value.pattern, value.flags) == (bsonic.Regex, "^a", "qz")
    with pytest.raises(ValueError, match="Regex flags may be"):
        bsonic.Regex("^a", "qz")


def test_sets_refuse_duplicates_on_read() -> None:
    with pytest.raises(DocumentDecodeError, match="an array with duplicates"):
        decode(Everything, {"unique": ["a", "a"]})


def test_unions_read_by_the_stored_type() -> None:
    assert decode(Everything, {"either": "x"}).either == "x"
    assert decode(Everything, {"either": 3}).either == 3
    with pytest.raises(DocumentDecodeError, match=r"either: expected int \| str, got BSON double"):
        decode(Everything, {"either": 1.5})


class Shade(enum.Enum):
    LIGHT = "light"
    DARK = "dark"


def test_literals_of_enum_members_store_their_values() -> None:
    class Swatch(bsonic.Document):
        shade: Attr[Literal[Shade.DARK]] = field(default=Shade.DARK)
        either: Attr[Literal[Shade.LIGHT, "auto"]] = field(default="auto")
        maybe: Attr[Literal[Shade.DARK] | int] = field(default=0)

    swatch = Swatch(either=Shade.LIGHT, maybe=Shade.DARK)
    assert stored(swatch) == {"shade": "dark", "either": "light", "maybe": "dark"}
    back = round_trip(swatch)
    assert (back.shade, back.either, back.maybe) == (Shade.DARK, Shade.LIGHT, Shade.DARK)
    # A member stands for its value, as the field's check takes it; another member is refused.
    with pytest.raises(ValidationError, match="either: expected Literal"):
        swatch.either = Shade.DARK  # type: ignore[assignment]
    object.__setattr__(swatch, "either", Shade.DARK)
    with pytest.raises(InvalidDocumentError, match=r"Swatch\.either: expected one of Literal"):
        swatch.to_document()


def test_encoding_refuses_operator_keys_inside_any_values() -> None:
    instance = Everything(anything={"ok": {"$where": "1"}})
    with pytest.raises(InvalidDocumentError, match=r"Everything\.anything\[…\]: keys must not start with '\$'"):
        instance.to_document()
    instance.anything = {"a.b": 1}
    with pytest.raises(InvalidDocumentError, match=r"Everything\.anything: keys must not contain '\.'"):
        instance.to_document()


def test_encoding_checks_values_changed_after_validation() -> None:
    instance = Everything()
    instance.names.append(1)  # type: ignore[arg-type]  # bypasses validation
    with pytest.raises(InvalidDocumentError, match=r"names\[0\]"):
        instance.to_document()


# ---- codecs --------------------------------------------------------------------------------


class Money:
    def __init__(self, cents: int, currency: str) -> None:
        self.cents = cents
        self.currency = currency

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Money) and (self.cents, self.currency) == (other.cents, other.currency)

    __hash__ = None  # type: ignore[assignment]


class MoneyCodec(bsonic.Codec[Money]):
    def validate(self, value: object) -> Money:
        if not isinstance(value, Money):
            raise ValueError(f"expected Money, got {type(value).__name__}")
        return value

    def encode(self, value: Money) -> dict[str, object]:
        return {"cents": value.cents, "currency": value.currency}

    def decode(self, value: object) -> Money:
        if not isinstance(value, dict):
            raise ValueError("expected a document")
        return Money(value["cents"], value["currency"])


class Invoice(bsonic.Model, collection="invoices"):
    total: Attr[Money] = field(codec=MoneyCodec())
    legacy: Attr[uuid.UUID | None] = field(default=None, codec=bsonic.UUIDCodec(legacy="java"))


def test_codecs_convert_values() -> None:
    key = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
    invoice = Invoice(total=Money(500, "SEK"), legacy=key)
    document = invoice.to_document()
    assert document["total"] == {"cents": 500, "currency": "SEK"}
    assert document["legacy"] == Binary(bytes.fromhex("7766554433221100ffeeddccbbaa9988"), 3)
    assert Invoice.from_document(document) == invoice
    with pytest.raises(ValidationError, match="total: expected Money, got int"):
        invoice.total = 5  # type: ignore[assignment]
    with pytest.raises(DocumentDecodeError, match="total: Money cannot read the stored value: expected a document"):
        Invoice.from_document({**document, "total": 5})


class StrictMoneyCodec(MoneyCodec):
    """Reads documents without checking them first, as the example of the codecs module does."""

    @override
    def decode(self, value: object) -> Money:
        return Money(value["cents"], value["currency"])  # type: ignore[index]


class StrictInvoice(bsonic.Model, collection="strict_invoices"):
    name: Attr[str]
    total: Attr[Money] = field(codec=StrictMoneyCodec())


async def test_any_exception_a_codec_raises_on_a_stored_value_is_a_problem_of_the_field() -> None:
    # A KeyError (or any exception but ValueError and TypeError) names the field, the codec and
    # the exception's class, and on_decode_error() skips the document as it does any other problem.
    # Its text may quote the stored value (a KeyError quotes a key): it is the error's __cause__.
    expected = r"total: StrictMoney cannot read the stored value: it raised KeyError$"
    with pytest.raises(DocumentDecodeError, match=expected) as caught:
        StrictInvoice.from_document({"_id": ObjectId(), "name": "bad", "total": {"no": "cents"}})
    assert isinstance(caught.value.__cause__, KeyError)
    assert "cents" not in str(caught.value)
    async with bsonic.testing.memory_client() as client:
        invoices = client.model(StrictInvoice)
        await invoices.create(StrictInvoice(name="good", total=Money(5, "SEK")))
        await invoices.collection.insert_one({"name": "bad", "total": {"no": "cents"}})
        with pytest.raises(DocumentDecodeError, match="it raised KeyError") as caught:
            await invoices.find().all()
        assert isinstance(caught.value.__cause__, KeyError)
        assert [invoice.name for invoice in await invoices.find().on_decode_error("skip").all()] == ["good"]


class LookupCodec(MoneyCodec):
    @override
    def encode(self, value: Money) -> dict[str, object]:
        raise KeyError(f"s3ntinel-572 {value.currency}")


class LookupInvoice(bsonic.Model, collection="lookup_invoices"):
    total: Attr[Money] = field(codec=LookupCodec())


def test_an_exception_a_codec_raises_on_a_write_is_named_by_its_class() -> None:
    # A ValueError or a TypeError says what the value may be (bsonic.Codec asks it not to quote it);
    # any other exception's text is incidental, and may quote the value: the error's __cause__.
    with pytest.raises(InvalidDocumentError, match=r"total: its codec raised KeyError$") as caught:
        LookupInvoice(total=Money(5, "s3ntinel-572")).to_document()
    assert "s3ntinel-572" not in str(caught.value)
    assert isinstance(caught.value.__cause__, KeyError)


class Stop(BaseException):
    """Not an ``Exception``, as ``KeyboardInterrupt`` and ``SystemExit`` are not."""


class FailingCodec(MoneyCodec):
    def __init__(self, error: BaseException) -> None:
        self.error = error

    @override
    def decode(self, value: object) -> Money:
        raise self.error


@pytest.mark.parametrize("error", [MemoryError(), Stop()], ids=["MemoryError", "BaseException"])
async def test_memory_errors_and_what_is_not_an_exception_stop_a_read_whatever_on_decode_error_says(
    error: BaseException,
) -> None:
    class Failing(bsonic.Model, collection="failing"):
        total: Attr[Money] = field(codec=FailingCodec(error))

    with pytest.raises(type(error)):
        Failing.from_document({"_id": ObjectId(), "total": {"cents": 1, "currency": "SEK"}})
    async with bsonic.testing.memory_client() as client:
        failing = client.model(Failing)
        await failing.collection.insert_one({"total": {"cents": 1, "currency": "SEK"}})
        with pytest.raises(type(error)):
            await failing.find().on_decode_error("skip").all()


class FailingEncodeCodec(MoneyCodec):
    def __init__(self, error: BaseException) -> None:
        self.error = error

    @override
    def encode(self, value: Money) -> dict[str, object]:
        raise self.error


@pytest.mark.parametrize("error", [MemoryError(), Stop()], ids=["MemoryError", "BaseException"])
def test_memory_errors_and_what_is_not_an_exception_stop_a_write_as_they_are(error: BaseException) -> None:
    class Failing(bsonic.Model, collection="failing_writes"):
        total: Attr[Money] = field(codec=FailingEncodeCodec(error))

    with pytest.raises(type(error)) as caught:
        Failing(total=Money(1, "SEK")).to_document()
    assert caught.value is error


class Sealed:
    """A class whose codec (``__bsonic_codec__``) raises what each instance says."""

    def __init__(self, error: BaseException) -> None:
        self.error = error


class SealedCodec(bsonic.Codec[Sealed]):
    @override
    def validate(self, value: Any) -> Sealed:
        if isinstance(value.error, KeyError):
            raise value.error
        return value

    @override
    def encode(self, value: Sealed) -> Any:
        raise value.error

    @override
    def decode(self, value: Any) -> Sealed:
        return Sealed(ValueError())


Sealed.__bsonic_codec__ = SealedCodec()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (KeyError("s3ntinel-572"), r"document\.v: its codec raised KeyError$"),
        (AttributeError("s3ntinel-572"), r"document\.v: its codec raised AttributeError$"),
        (ValueError("expected a sealed value"), r"document\.v: Sealed: expected a sealed value$"),
    ],
)
def test_a_type_codec_that_raises_is_named_by_its_class_unless_it_says_what_is_wrong(
    error: BaseException, message: str
) -> None:
    # validate() raises the KeyError, encode() the others: either way, the incidental text of
    # what is not a ValueError or a TypeError stays out of the message, in __cause__.
    with pytest.raises(InvalidDocumentError, match=message) as caught:
        _core.encode({"v": Sealed(error)})
    assert "s3ntinel-572" not in str(caught.value)
    if not isinstance(error, ValueError):
        assert caught.value.__cause__ is error
    for stop in (MemoryError(), Stop()):
        with pytest.raises(type(stop)):
            _core.encode({"v": Sealed(stop)})


def test_uuid_codec_reads_both_representations() -> None:
    codec = bsonic.UUIDCodec(legacy="csharp")
    key = uuid.uuid4()
    assert codec.decode(codec.encode(key)) == key
    assert codec.decode(key) == key
    assert codec.describe() == "UUID (legacy csharp)"
    with pytest.raises(ValueError, match='legacy must be "python", "java" or "csharp"'):
        bsonic.UUIDCodec(legacy="ruby")  # type: ignore[arg-type]


# ---- datetimes stored as epoch milliseconds ---------------------------------------------------


MILLIS = bsonic.EpochMillisCodec()


class Reading(bsonic.Model, collection="readings"):
    at: Attr[datetime] = field(codec=MILLIS)
    until: Attr[datetime | None] = field(default=None, codec=MILLIS, ge=datetime(2000, 1, 1, tzinfo=UTC))
    created: Attr[datetime] = bsonic.created_at(codec=MILLIS)
    updated: Attr[datetime] = bsonic.updated_at(codec=MILLIS)


def test_epoch_millis_store_datetimes_as_64_bit_integers_of_milliseconds() -> None:
    at = datetime(2024, 5, 1, 12, 30, 15, 123000, tzinfo=timezone(timedelta(hours=2)))
    reading = Reading(at=at)
    assert reading.at == at
    assert reading.at.tzinfo is UTC  # held as a read returns it
    document = reading.to_document()
    assert document["at"] == 1714559415123
    assert b"\x12at\x00" in bytes(_core.encode_model(Reading.__bsonic_plan__, reading))  # BSON int64
    assert Reading.from_document(document) == reading
    epoch = Reading(at=datetime(1970, 1, 1, tzinfo=UTC))
    assert epoch.to_document()["at"] == 0
    assert b"\x12at\x00" in bytes(_core.encode_model(Reading.__bsonic_plan__, epoch))  # 64 bits, whatever its size
    before = Reading.from_document({**document, "at": -1}).at
    assert before == datetime(1969, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)


def test_epoch_millis_refuse_what_they_cannot_hold_exactly() -> None:
    reading = Reading(at=datetime(2024, 1, 1, tzinfo=UTC))
    with pytest.raises(ValidationError, match="has microseconds that milliseconds cannot hold"):
        reading.at = datetime(2024, 1, 1, 0, 0, 0, 1500, tzinfo=UTC)
    with pytest.raises(ValidationError, match="datetimes must be aware"):
        reading.at = datetime(2024, 1, 1)
    with pytest.raises(ValidationError, match="at: expected datetime, got int"):
        reading.at = 1714559415123  # type: ignore[assignment]
    with pytest.raises(ValidationError, match="until: must be >= "):
        reading.until = datetime(1999, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="has microseconds"):
        MILLIS.encode(datetime(2024, 1, 1, 0, 0, 0, 1, tzinfo=UTC))
    document = reading.to_document()
    for stored, message in (
        (1.5, "a double that is not a whole number of milliseconds"),
        (2.0**60, "a double that is not a whole number of milliseconds"),
        ("1714559415123", "expected an integer of milliseconds, got str"),
        (True, "expected an integer of milliseconds, got bool"),
        (2**62, "milliseconds outside the years 1 to 9999"),
        (datetime(2024, 1, 1, tzinfo=UTC), "expected an integer of milliseconds, got datetime"),
    ):
        with pytest.raises(DocumentDecodeError, match=f"at: datetime \\(epoch milliseconds\\) cannot read .*{message}"):
            Reading.from_document({**document, "at": stored})


def test_epoch_millis_check_the_milliseconds_of_the_time_in_utc() -> None:
    # Time zones may have offsets of microseconds: whole milliseconds there are not in UTC (#202).
    odd = timezone(timedelta(microseconds=1))
    with pytest.raises(ValidationError, match="has microseconds that milliseconds cannot hold"):
        Reading(at=datetime(1970, 1, 1, tzinfo=odd))
    with pytest.raises(ValueError, match="has microseconds"):
        MILLIS.encode(datetime(2024, 1, 1, tzinfo=odd))
    whole = timezone(timedelta(hours=1, milliseconds=5))
    assert Reading(at=datetime(2024, 1, 1, 1, 0, 0, 5000, tzinfo=whole)).at == datetime(2024, 1, 1, tzinfo=UTC)


def test_epoch_millis_read_the_numbers_other_writers_store() -> None:
    document = Reading(at=datetime(2024, 1, 1, tzinfo=UTC)).to_document()
    expected = datetime(2024, 5, 1, 10, 30, 15, 123000, tzinfo=UTC)
    for stored in (1714559415123, bsonic.Int64(1714559415123), 1714559415123.0):  # JavaScript stores a double
        assert Reading.from_document({**document, "at": stored}).at == expected
    assert Reading.from_document({**document, "at": 86_400_000}).at == datetime(1970, 1, 2, tzinfo=UTC)  # an int32
    assert MILLIS.describe() == "datetime (epoch milliseconds)"
    assert bsonic.EpochMillisCodec() == MILLIS
    assert repr(MILLIS) == "EpochMillisCodec()"


def test_conditions_and_sorts_on_epoch_millis_compare_milliseconds() -> None:
    since = datetime(2024, 5, 1, 12, 30, 15, 123000, tzinfo=timezone(timedelta(hours=2)))
    assert _core.decode(_core.encode(compile_filter(Reading.at >= since, Reading))) == {"at": {"$gte": 1714559415123}}
    assert _core.decode(_core.encode(compile_filter(Reading.until == None, Reading))) == {"until": {"$eq": None}}  # noqa: E711
    within = Reading.at.between(since, since + timedelta(seconds=1))
    assert _core.decode(_core.encode(compile_filter(within, Reading))) == {
        "at": {"$gte": 1714559415123, "$lte": 1714559416123}
    }
    update = compile_update([Reading.at.set(since)], Reading).update
    assert isinstance(update, dict)
    assert _core.decode(_core.encode(update)) == {"$set": {"at": 1714559415123}}
    with pytest.raises(ValidationError, match="has microseconds"):
        _ = Reading.at > datetime(2024, 1, 1, 0, 0, 0, 1, tzinfo=UTC)
    now = datetime.now(UTC)
    _ = Reading.at > now.replace(microsecond=now.microsecond // 1000 * 1000)  # whole milliseconds, as documented
    assert schema_of(Reading).fields["until"].type.bson == {"int", "long", "double", "null"}  # pages sort on it


class Visit(bsonic.Model, collection="visits"):
    path: Attr[str]
    at: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=MILLIS)
    created: Attr[datetime] = bsonic.created_at(codec=MILLIS)
    updated: Attr[datetime] = bsonic.updated_at(codec=MILLIS)


def test_epoch_millis_now_is_the_time_in_utc_to_the_millisecond() -> None:
    for _ in range(200):  # datetime.now(UTC) has microseconds nearly always: one of these would show them
        before = datetime.now(UTC)
        now = bsonic.EpochMillisCodec.now()
        after = datetime.now(UTC)
        assert now.tzinfo is UTC
        assert now.microsecond % 1000 == 0
        assert before - timedelta(milliseconds=1) < now <= after
        assert MILLIS.validate(now) == now  # what the codec takes as it is
    assert MILLIS.now().tzinfo is UTC  # an instance's too
    since = bsonic.EpochMillisCodec.now() - timedelta(hours=1)
    assert _core.decode(_core.encode(compile_filter(Reading.at >= since, Reading))) == {
        "at": {"$gte": MILLIS.encode(since)}
    }
    assert Visit(path="/").at.microsecond % 1000 == 0  # a default


async def test_epoch_millis_defaults_and_automatic_datetimes_are_whole_milliseconds() -> None:
    async with bsonic.testing.memory_client() as client:
        for number in range(50):  # each write takes the time anew: one would show microseconds
            visit = await Visit.create(client, path=f"/{number}")
            visit.path = f"/{number}/again"
            await visit.save()
            await visit.update(Visit.path.set(f"/{number}/updated"))
            await client.model(Visit).update(visit.id, Visit.at.set(bsonic.EpochMillisCodec.now()))
        collection = client.model(Visit).collection
        for key in ("at", "created", "updated"):
            assert await collection.count_documents({key: {"$type": "long"}}) == 50, key
        since = bsonic.EpochMillisCodec.now() - timedelta(minutes=1)
        assert await Visit.find(client, Visit.at >= since, Visit.updated >= since).count() == 50


# ---- nested documents and discriminated unions -----------------------------------------------


class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Drawing(bsonic.Model, collection="drawings"):
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")
    main: Attr[Circle | Square | None] = field(default=None, discriminator="kind")


def test_discriminated_unions_read_each_document_as_its_class() -> None:
    drawing = Drawing(shapes=[Circle(radius=1), Square(side=2)], main=Square(side=3))
    document = drawing.to_document()
    assert document["shapes"] == [{"kind": "circle", "radius": 1.0}, {"kind": "square", "side": 2.0}]
    back = Drawing.from_document(document)
    assert back == drawing
    assert isinstance(back.shapes[1], Square)
    with pytest.raises(DocumentDecodeError, match=r"a discriminator value that Circle \| Square does not declare"):
        Drawing.from_document({**document, "main": {"kind": "hexagon"}})
    with pytest.raises(DocumentDecodeError, match="without the discriminator"):
        Drawing.from_document({**document, "main": {"side": 1.0}})


def test_union_members_must_have_distinct_discriminators() -> None:
    with pytest.raises(TypeError, match="has no field 'shape' declared as a Literal of one value"):

        class Bad(bsonic.Document):
            item: Attr[Circle | Square] = field(discriminator="shape")


class Point(bsonic.Document):
    x: Attr[float]


class Line(bsonic.Document):
    length: Attr[float]


def test_ambiguous_unions_of_documents_are_refused() -> None:
    # Both forms of the discriminator are named (#371).
    with pytest.raises(
        TypeError,
        match=(
            r"^Bad\.item: Point \| Line: Point and Line are both stored as BSON object, so a stored value cannot tell "
            r"them apart\. Give the field a discriminator: field\(discriminator=\"kind\"\) names a Literal field that "
            r"each member declares with a value of its own, and field\(discriminator=function\) takes a function that "
            r"returns the class of a stored document, given it as a dict; or, when another field of the model says "
            r"which member it is \(a version number\), let it choose: field\(chosen_by=\(\"version\", \{1: Point, 2: "
            r"Line\}\)\) \(an int, a str, a Literal or an enum declared before the union; bsonic guide modeling, "
            r"Unions\); or store one of them differently \(codec=\)$"
        ),
    ):

        class Bad(bsonic.Document):
            item: Attr[Point | Line]

    with pytest.raises(TypeError, match="Circle and Line are both stored as BSON object"):

        class Bad2(bsonic.Document):
            item: Attr[Circle | Line]  # Line has no kind


def test_a_union_of_values_stored_alike_is_refused_without_naming_a_discriminator() -> None:
    with pytest.raises(
        TypeError,
        match=(
            r"^Bad\.span: int \| timedelta: int and timedelta are both stored as BSON int, so a stored value cannot "
            r"tell them apart: store one of them differently \(codec=\)$"
        ),
    ):

        class Bad(bsonic.Document):
            span: Attr[int | timedelta]

    # Members that hold documents without being documents take no discriminator either.
    for annotation in ("list[Point] | list[Line]", "Point | dict[str, Point]"):
        with pytest.raises(TypeError, match=r"so a stored value cannot tell them apart: store one of them differently"):
            exec(f"class Bad2(bsonic.Document):\n    item: Attr[{annotation}]\n", globals())


def test_pydantics_discriminator_in_a_native_model_is_named_in_the_refusal() -> None:
    # A trial agent wrote pydantic's form in a native model, which reads no Discriminator (#371).
    pydantic = pytest.importorskip("pydantic")
    from typing import Annotated

    def kind(document: dict[str, Any]) -> str:
        return "point" if "x" in document else "line"

    tagged = Annotated[
        Annotated[Point, pydantic.Tag("point")] | Annotated[Line, pydantic.Tag("line")],
        pydantic.Discriminator(kind),
    ]
    with pytest.raises(
        TypeError,
        match=(
            r"^Bad\.item: Point \| Line: Point and Line are both stored as BSON object, so a stored value cannot tell "
            r"them apart\. A native model reads no pydantic Discriminator: give the field "
            r"field\(discriminator=function\) with a function that returns the member's class \(Point\), not its tag, "
            r"or declare the model a bsonic\.PydanticModel$"
        ),
    ):

        class Bad(bsonic.Document):
            item: Attr[tagged]  # pyright: ignore[reportInvalidTypeForm]  # pyrefly: ignore[not-a-type]

    with pytest.raises(TypeError, match=r'no pydantic Discriminator: give the field field\(discriminator="kind"\) or'):

        class Bad2(bsonic.Document):
            item: Attr[Annotated[Point | Line, pydantic.Field(discriminator="kind")]]


# ---- discriminators inferred from Literal tags ------------------------------------------------


class Sketch(bsonic.Model, collection="sketches"):
    """``Drawing`` without ``discriminator=``: its documents' ``kind`` tells them apart all the same."""

    shapes: Attr[list[Circle | Square]] = field(default_factory=list)
    main: Attr[Circle | Square | None] = field(default=None)
    labels: Attr[dict[str, Circle | Square]] = field(default_factory=dict)


def test_a_union_of_documents_with_literal_tags_infers_its_discriminator() -> None:
    explicit = schema_of(Drawing).fields
    inferred = schema_of(Sketch).fields
    for name in ("shapes", "main"):
        assert inferred[name].type.name == explicit[name].type.name
        assert inferred[name].type.bson == explicit[name].type.bson
    assert inferred["main"].type.inner is not None
    assert inferred["main"].type.inner.form == "tagged"
    assert inferred["labels"].type.element is not None
    assert inferred["labels"].type.element.form == "tagged"
    sketch = Sketch(shapes=[Circle(radius=1), Square(side=2)], main=Square(side=3), labels={"a": Circle(radius=4)})
    document = sketch.to_document()
    assert document["shapes"] == [{"kind": "circle", "radius": 1.0}, {"kind": "square", "side": 2.0}]
    back = Sketch.from_document(document)
    assert back == sketch
    assert isinstance(back.shapes[1], Square)
    assert isinstance(back.labels["a"], Circle)


def test_an_inferred_discriminator_reads_and_refuses_as_an_explicit_one() -> None:
    document = {"_id": ObjectId(), "main": {"kind": "hexagon"}}
    for model in (Drawing, Sketch):
        with pytest.raises(DocumentDecodeError, match=r"a discriminator value that Circle \| Square does not declare"):
            model.from_document(document)
        with pytest.raises(DocumentDecodeError, match="without the discriminator"):
            model.from_document({**document, "main": {"side": 1.0}})
    with pytest.raises(bsonic.ValidationError, match=r"expected Circle \| Square"):
        Sketch(main=Point(x=1))  # type: ignore[arg-type]


def test_conditions_on_an_inferred_union_compile_as_on_an_explicit_one() -> None:
    for explicit, inferred in (
        (Drawing.main == Square(side=3), Sketch.main == Square(side=3)),
        (Drawing.shapes.contains(Circle(radius=1)), Sketch.shapes.contains(Circle(radius=1))),
        (Drawing.main.radius > 1, Sketch.main.radius > 1),
    ):
        assert compile_filter(explicit, Drawing) == compile_filter(inferred, Sketch)
    explicit_update = compile_update([Drawing.shapes.append([Square(side=1)])], Drawing).update
    assert compile_update([Sketch.shapes.append([Square(side=1)])], Sketch).update == explicit_update


class Numbered(bsonic.Document):
    version: Attr[Literal[1]] = field(default=1)
    kind: Attr[Literal["numbered"]] = field(default="numbered")


class Lettered(bsonic.Document):
    version: Attr[Literal[1]] = field(default=1)  # the same value as Numbered's: it tells nothing apart
    kind: Attr[Literal["lettered"]] = field(default="lettered")


class Abbreviated(bsonic.Document):
    version: Attr[Literal[1]] = field(default=1)
    kind: Attr[Literal["abbreviated"]] = field(default="abbreviated", stored_name="k")


class Bulleted(bsonic.Document):
    version: Attr[Literal[2]] = field(default=2)
    kind: Attr[Literal["bulleted"]] = field(default="bulleted")


def test_only_a_field_with_a_value_of_its_own_in_each_member_is_inferred() -> None:
    class Listing(bsonic.Document):
        items: Attr[Numbered | Lettered | None] = field(default=None)  # kind, not version

    assert Listing.from_document({"items": {"version": 1, "kind": "lettered"}}).items == Lettered()
    with pytest.raises(TypeError, match=r"Numbered and Abbreviated are both stored as BSON object"):

        class Bad(bsonic.Document):
            items: Attr[Numbered | Abbreviated]  # kind is stored under another name in each


def test_several_fields_that_tell_the_members_apart_are_refused() -> None:
    with pytest.raises(
        TypeError,
        match=r"the fields 'version' and 'kind' each tell the members apart .* field\(discriminator=\.\.\.\)",
    ):

        class Listing(bsonic.Document):
            items: Attr[Numbered | Bulleted]

    class Named(bsonic.Document):
        items: Attr[Numbered | Bulleted] = field(discriminator="kind")

    assert Named(items=Bulleted()).to_document() == {"items": {"version": 2, "kind": "bulleted"}}


def test_nested_problems_name_their_path() -> None:
    with pytest.raises(DocumentDecodeError) as caught:
        Drawing.from_document({"_id": ObjectId(), "shapes": [{"kind": "circle", "radius": "big"}]})
    assert [problem.path for problem in caught.value.errors] == ["shapes[0].radius"]


def test_raw_bytes_that_are_not_bson_are_refused() -> None:
    plan = Drawing.__bsonic_plan__
    with pytest.raises(bsonic.InvalidResponseError):
        _core.decode_model(plan, struct.pack("<i", 4))


class Nested(bsonic.Document):
    data: Attr[Any] = field(default=None)
    items: Attr[list[Any]] = field(default_factory=list)


class Shelf(bsonic.Model, collection="shelves"):
    top: Attr[Any] = field(default=None)
    nested: Attr[Nested | None] = field(default=None)
    rows: Attr[list[Nested]] = field(default_factory=list)
    grid: Attr[list[list[Any]]] = field(default_factory=list)
    labels: Attr[dict[str, Any]] = field(default_factory=dict)


def _levels(count: int) -> dict[str, Any]:
    value: dict[str, Any] = {"a": 1}
    for _ in range(count - 1):
        value = {"a": value}
    return value


def _deepest(write: Any) -> int:
    """The most levels of ``_levels()`` that ``write`` takes."""
    taken = 0
    for count in range(90, 105):
        try:
            write(_levels(count))
        except InvalidDocumentError as error:
            if "nest more than 100 levels deep" not in str(error):
                raise
            return taken
        taken = count
    raise AssertionError("no limit")


def test_an_update_never_stores_a_value_nested_deeper_than_a_write_of_the_document_would() -> None:
    # An update action's value is stored at its path's level: its nesting is limited as a write
    # of the whole document limits it, or it would store a document that no model read takes
    # (from one request's value).
    def update(action: bsonic.UpdateAction) -> None:
        compile_update([action], Shelf)

    cases = [
        (lambda v: Shelf(top=v).to_document(), lambda v: update(Shelf.top.set(v))),
        (lambda v: Shelf(nested=Nested(data=v)).to_document(), lambda v: update(Shelf.nested.data.set(v))),
        (lambda v: Shelf(labels={"k": v}).to_document(), lambda v: update(Shelf.labels["k"].set(v))),
        (lambda v: Shelf(top={"k": v}).to_document(), lambda v: update(Shelf.top["k"].set(v))),
        (lambda v: Shelf(rows=[Nested(data=v)]).to_document(), lambda v: update(Shelf.rows[0].data.set(v))),
        (lambda v: Shelf(rows=[Nested(data=v)]).to_document(), lambda v: update(Shelf.rows.each().data.set(v))),
        (
            lambda v: Shelf(rows=[Nested(data=v)]).to_document(),
            lambda v: update(Shelf.rows.where(Nested.data == 1).data.set(v)),
        ),
        (lambda v: Shelf(rows=[Nested(data=v)]).to_document(), lambda v: update(Shelf.rows[0].data.set_on_insert(v))),
        (lambda v: Shelf(nested=Nested(items=[v])).to_document(), lambda v: update(Shelf.nested.items.append([v]))),
        (lambda v: Shelf(grid=[[v]]).to_document(), lambda v: update(Shelf.grid.each().append([v]))),
        (lambda v: Shelf(grid=[[v]]).to_document(), lambda v: update(Shelf.grid.append([[v]]))),
        (lambda v: Shelf(top=[v]).to_document(), lambda v: update(Shelf.top.append([v]))),
        (
            lambda v: Shelf(nested=Nested(data=v)).to_document(),
            lambda v: update(Shelf.nested.data.set(Shelf.top.if_null(v))),
        ),
    ]
    for create, write in cases:
        assert _deepest(write) == _deepest(create) < 100


def test_a_stored_document_nested_deeper_than_models_read_is_that_documents_decode_error() -> None:
    # Another writer's document (a raw update of a dotted path, say) too deep for a model read:
    # a DocumentDecodeError of that document, which on_decode_error() applies to, rather than an
    # error of the whole read.
    def document(element: bytes) -> bytes:
        return struct.pack("<i", len(element) + 5) + element + b"\0"

    value = document(b"\x10a\0" + struct.pack("<i", 1))
    for _ in range(110):
        value = document(b"\x03a\0" + value)
    data = document(b"\x07_id\0" + ObjectId().binary + b"\x03nested\0" + document(b"\x03data\0" + value))
    with pytest.raises(DocumentDecodeError, match=r"nested\.data.*nest more than 100 levels deep"):
        _core.decode_model(Shelf.__bsonic_plan__, data)


class Deep(bsonic.Document):
    count: Attr[int] = field(default=0)
    children: Attr[list[Deep]] = field(default_factory=list)


def test_the_path_of_an_error_in_a_deeply_nested_document_is_cut_in_the_middle() -> None:
    class Holder(bsonic.Model, collection="holders"):
        data: Attr[dict[str, Any]] = field(default_factory=dict)

    nested: dict[str, Any] = {}
    cursor = nested
    for _ in range(101):
        cursor["a"] = {}
        cursor = cursor["a"]
    with pytest.raises(InvalidDocumentError) as refused:
        Holder(data=nested).to_document()
    message = str(refused.value)
    assert message.startswith("Holder.data[…][…][…][…][…]")  # keys of a dict, which may be data
    assert "more levels)…" in message
    assert message.endswith("nest more than 100 levels deep")
    assert len(message) < 150

    document: dict[str, Any] = {"count": "x"}
    for _ in range(40):
        document = {"count": 1, "children": [document]}
    with pytest.raises(DocumentDecodeError) as unread:
        decode(Deep, document)
    assert "more levels)…" in str(unread.value)
    assert len(str(unread.value)) < 200
    assert len(unread.value.errors[0].path) > 200  # the attribute keeps the whole path


class Blobs(bsonic.Document):
    """Binary fields: any subtype, one subtype, a few, and with lengths."""

    any_data: Attr[Binary] = field(default=Binary(b""))
    digest: Attr[Binary] = field(default=Binary(b"\x00" * 16, 5), subtype=5, min_length=16, max_length=16)
    custom: Attr[Binary | None] = field(default=None, subtype=(0, 128, 255))
    many: Attr[list[Binary]] = field(default_factory=list)
    unique: Attr[set[Binary]] = field(default_factory=set)


@pytest.mark.parametrize("subtype", [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 0x80, 0xFF])
@pytest.mark.parametrize("data", [b"", b"x", b"\x00" * 16, b"\xff" * 300])
def test_binary_fields_keep_the_subtype_and_the_data(subtype: int, data: bytes) -> None:
    value = Binary(data, subtype)
    blobs = Blobs(any_data=value, many=[value], unique={value})
    back = round_trip(blobs)
    assert back.any_data == value
    assert type(back.any_data) is Binary
    assert back.many == [value]
    assert back.unique == {value}


def test_a_binary_field_reads_subtypes_that_bytes_and_uuids_would_refuse() -> None:
    document = _core.encode({"any_data": Binary(b"abc", 0), "many": [Binary(b"", 4), Binary(b"\x00" * 16, 4)]})
    read_back = read(Blobs, document)
    assert read_back.any_data == Binary(b"abc", 0)  # a Binary, not bytes: the field's type says what a read gives
    assert read_back.many == [Binary(b"", 4), Binary(b"\x00" * 16, 4)]  # not UUIDs


def test_binary_is_stored_as_binary_data_of_its_subtype() -> None:
    encoded = bytes(_core.encode_model(Blobs.__bsonic_plan__, Blobs(any_data=Binary(b"abc", 128))))
    assert b"\x05any_data\x00\x03\x00\x00\x00\x80abc" in encoded
    old = bytes(_core.encode_model(Blobs.__bsonic_plan__, Blobs(any_data=Binary(b"abc", 2))))
    assert b"\x05any_data\x00\x07\x00\x00\x00\x02\x03\x00\x00\x00abc" in old  # the old subtype repeats its length


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("any_data", b"abc", r"expected Binary, got bytes: wrap it as bsonic\.Binary\(data, subtype\)"),
        ("any_data", bytearray(b"abc"), r"expected Binary, got bytearray"),
        ("any_data", "abc", "expected Binary, got str"),
        ("any_data", None, "expected Binary, got None"),
        ("any_data", uuid.UUID(int=1), "expected Binary, got UUID"),
        ("digest", Binary(b"\x00" * 16, 4), "must have the binary subtype 5, got subtype 4"),
        ("digest", Binary(b"\x00" * 15, 5), "must have a length of at least 16"),
        ("digest", Binary(b"\x00" * 17, 5), "must have a length of at most 16"),
        ("custom", Binary(b"", 5), "must have the binary subtype 0 or 128 or 255, got subtype 5"),
        ("many", [b"abc"], "expected Binary, got bytes"),
    ],
)
def test_binary_assignment_refuses_other_types_subtypes_and_lengths(name: str, value: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Blobs(**{name: value})
    blobs = Blobs()
    with pytest.raises(ValidationError, match=message):
        setattr(blobs, name, value)


def test_a_subclass_of_binary_is_checked_by_its_data_length_and_subtype() -> None:
    class Sub(Binary):
        pass

    with pytest.raises(ValidationError, match="must have a length of at least 16"):
        Blobs(digest=Sub(b"abc", 5))
    with pytest.raises(ValidationError, match="must have the binary subtype 5, got subtype 1"):
        Blobs(digest=Sub(b"\x00" * 16, 1))
    assert Blobs(digest=Sub(b"\x00" * 16, 5)).digest.data == b"\x00" * 16


def test_binary_accepts_what_its_options_allow() -> None:
    blobs = Blobs(digest=Binary(b"\x01" * 16, 5), custom=Binary(b"x", 128))
    assert round_trip(blobs) == blobs
    assert Blobs(custom=None).custom is None


def test_the_subtype_option_is_for_binary_fields_and_takes_subtypes() -> None:
    with pytest.raises(TypeError, match=r"subtype= is for bsonic\.Binary fields"):

        class Wrong(bsonic.Document):
            data: Attr[bytes] = field(subtype=5)

    for bad in (256, -1, "5", (), True, [5, 300]):
        with pytest.raises(TypeError, match="subtype must be an int from 0 to 255"):
            field(subtype=bad)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="max_length must be"):
        bsonic.BinaryOptions(max_length=-1)


def test_reads_do_not_check_subtypes_or_lengths_as_they_do_not_check_other_constraints() -> None:
    document = _core.encode({"digest": Binary(b"\x00", 7)})
    assert read(Blobs, document).digest == Binary(b"\x00", 7)


def test_reads_refuse_binary_fields_that_hold_other_bson_types() -> None:
    for stored_value in ("abc", 5, None):
        with pytest.raises(DocumentDecodeError, match="any_data: expected Binary"):
            decode(Blobs, {"any_data": stored_value})


class BlobModel(bsonic.Model, collection="blob_models"):
    data: Attr[Binary]


def test_conditions_and_updates_on_binary_fields_compare_binary_values() -> None:
    def stored_form(value: Any) -> Any:
        return _core.decode(_core.encode(value))

    assert stored_form(compile_filter(BlobModel.data == Binary(b"abc", 5), BlobModel)) == {
        "data": {"$eq": Binary(b"abc", 5)}
    }
    with pytest.raises(ValidationError, match="expected Binary, got bytes"):
        _ = BlobModel.data == b"abc"  # type: ignore[comparison-overlap]
    update = compile_update([BlobModel.data.set(Binary(b"x", 128))], BlobModel).update
    assert stored_form(update) == {"$set": {"data": Binary(b"x", 128)}}


def test_the_refusal_of_an_indistinguishable_union_pickles() -> None:
    # A worker process that imports such a model sends the error to its parent pickled.
    import copy
    import pickle

    with pytest.raises(TypeError) as refused:

        class Bad(bsonic.Document):
            item: Attr[Point | Line]

    for copied in (copy.copy(refused.value), pickle.loads(pickle.dumps(refused.value))):
        assert str(copied) == str(refused.value)
