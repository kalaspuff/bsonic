"""BSON to Python and back (``bsonic._core.encode`` and ``decode``, which the client uses)."""

from __future__ import annotations

import base64
import re
import struct
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

import bsonic
from bsonic import (
    Attr,
    Binary,
    Code,
    Int64,
    InvalidDocumentError,
    MaxKey,
    MinKey,
    ObjectId,
    Regex,
    ResumeToken,
    Timestamp,
    _core,
    field,
)
from bsonic.errors import InvalidResponseError, ValidationError


def round_trip(value: Any) -> Any:
    return _core.decode(_core.encode({"v": value}))["v"]


def element(tag: int, payload: bytes, key: bytes = b"v") -> bytes:
    """The bytes of a document with one element, for values Python cannot write."""
    body = bytes([tag]) + key + b"\x00" + payload
    return struct.pack("<i", len(body) + 5) + body + b"\x00"


@pytest.mark.parametrize(
    "value",
    [
        "text",
        "",
        "ünïcødé ✓",
        0,
        -1,
        2**31 - 1,
        -(2**31),
        2**31,
        2**63 - 1,
        -(2**63),
        1.5,
        float("inf"),
        True,
        False,
        None,
        {"nested": {"deeper": [1, 2, {"x": None}]}},
        [],
        [1, "two", 3.0, [4]],
        b"\x00\x01binary",
        b"",
        uuid.UUID("12345678-1234-5678-1234-567812345678"),
        Decimal("1.10"),
        Decimal("-0"),
        Decimal("NaN"),
        Decimal("1E+6111"),
        # The limits of what decimal128 holds exactly: 34 digits, exponents -6176 to 6111.
        Decimal("Infinity"),
        Decimal("-Infinity"),
        Decimal("9" * 34),
        Decimal("1." + "0" * 33),
        Decimal("1E-6176"),
        Decimal("-" + "9" * 34 + "E+6111"),
        ObjectId("0123456789abcdef01234567"),
        Binary(b"\x01\x02", 5),
        Binary(b"old", 2),
        Binary(b"user", 200),
        Regex("^a.*z$", "im"),
        Timestamp(1_700_000_000, 7),
        Code("function () { return 1; }"),
        Code("function () { return x; }", {"x": 1}),
        MinKey(),
        MaxKey(),
    ],
    ids=repr,
)
def test_values_round_trip(value: Any) -> None:
    decoded = round_trip(value)
    if isinstance(value, Decimal) and value.is_nan():
        assert decoded.is_nan()
        return
    assert decoded == value
    assert type(decoded) is type(value)


def test_documents_keep_their_key_order() -> None:
    document = {"z": 1, "a": 2, "m": {"y": 1, "b": 2}}
    decoded = _core.decode(_core.encode(document))
    assert list(decoded) == ["z", "a", "m"]
    assert list(decoded["m"]) == ["y", "b"]


def test_integers_take_the_smallest_bson_type() -> None:
    assert _core.encode({"v": 1})[4] == 0x10
    assert _core.encode({"v": 2**31})[4] == 0x12
    assert _core.encode({"v": Int64(1)})[4] == 0x12
    assert type(round_trip(Int64(5))) is int


def test_tuples_and_other_mappings_encode_as_arrays_and_documents() -> None:
    class Settings(Mapping[str, Any]):
        def __init__(self, **values: Any) -> None:
            self._values = values

        def __getitem__(self, key: str) -> Any:
            return self._values[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._values)

        def __len__(self) -> int:
            return len(self._values)

    assert round_trip((1, 2)) == [1, 2]
    assert round_trip(OrderedDict(a=1)) == {"a": 1}
    assert round_trip(Settings(a=1, b=[2])) == {"a": 1, "b": [2]}
    assert _core.decode(_core.encode(Settings(top=True))) == {"top": True}


def test_bytes_like_values_are_binary() -> None:
    assert round_trip(bytearray(b"ab")) == b"ab"
    assert round_trip(memoryview(b"cd")) == b"cd"


def test_subclasses_of_builtins_are_stored_as_their_base() -> None:
    class Name(str):
        pass

    class Count(int):
        pass

    assert round_trip(Name("ada")) == "ada"
    assert type(round_trip(Count(3))) is int


def test_datetimes_are_stored_in_utc_with_millisecond_precision() -> None:
    stockholm = timezone(timedelta(hours=2))
    moment = datetime(2026, 6, 1, 12, 30, 15, 123_987, tzinfo=stockholm)
    decoded = round_trip(moment)
    assert decoded == datetime(2026, 6, 1, 10, 30, 15, 123_000, tzinfo=UTC)
    assert decoded.tzinfo is UTC
    assert round_trip(datetime(1969, 12, 31, 23, 59, 59, 999_000, tzinfo=UTC)) == datetime(
        1969, 12, 31, 23, 59, 59, 999_000, tzinfo=UTC
    )
    assert round_trip(datetime(1, 1, 1, tzinfo=UTC)) == datetime(1, 1, 1, tzinfo=UTC)
    assert round_trip(datetime(9999, 12, 31, 23, 59, 59, 999_000, tzinfo=UTC)).year == 9999


def test_datetimes_out_of_pythons_range_are_refused_when_read() -> None:
    year_10000 = 253_402_300_800_000
    with pytest.raises(InvalidResponseError, match="9999"):
        _core.decode(element(0x09, struct.pack("<q", year_10000)))


def test_compiled_patterns_are_stored_as_regular_expressions() -> None:
    assert round_trip(re.compile("^ab", re.IGNORECASE | re.MULTILINE)) == Regex("^ab", "im")
    assert round_trip(re.compile("x", re.DOTALL | re.VERBOSE)) == Regex("x", "sx")
    assert round_trip(Regex("a", "xi")) == Regex("a", "ix")


def test_deprecated_bson_types_are_read_as_their_python_equivalents() -> None:
    assert _core.decode(element(0x0E, struct.pack("<i", 4) + b"sym\x00")) == {"v": "sym"}
    assert _core.decode(element(0x06, b"")) == {"v": None}
    pointer = struct.pack("<i", 5) + b"coll\x00" + bytes(12)
    with pytest.raises(InvalidResponseError, match="DBPointer"):
        _core.decode(element(0x0C, pointer))


def test_uuids_in_other_representations_stay_binary() -> None:
    legacy = struct.pack("<i", 16) + b"\x03" + bytes(range(16))
    assert _core.decode(element(0x05, legacy)) == {"v": Binary(bytes(range(16)), 3)}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (datetime(2026, 1, 1), "aware"),
        (date(2026, 1, 1), "no date type"),
        ({1, 2}, "no set type"),
        (frozenset(), "no set type"),
        (2**63, "64 bits"),
        (-(2**63) - 1, "64 bits"),
        (Int64(2**63), "64 bits"),
        (Decimal("1E+7000"), "decimal128"),
        # Values decimal128 would change: a NaN that is signaling, negative or has a payload, more
        # than 34 digits (if only zeros), an exponent beyond its range (if only clamped).
        (Decimal("sNaN"), "decimal128"),
        (Decimal("-NaN"), "decimal128"),
        (Decimal("NaN12"), "decimal128"),
        (Decimal("1." + "0" * 34), "decimal128"),
        (Decimal("9" * 35), "decimal128"),
        (Decimal("1E-6177"), "decimal128"),
        (Decimal("1E+6144"), "decimal128"),
        (Decimal("0E+9999"), "decimal128"),
        # Instants Python's datetime cannot hold in UTC, which bsonic could not read back.
        (datetime.max.replace(tzinfo=timezone(timedelta(hours=-1))), "years 1 to 9999"),
        (datetime(1, 1, 1, 1, tzinfo=timezone(timedelta(hours=5))), "years 1 to 9999"),
        (object(), "cannot store a value of type object"),
        (re.compile(b"bytes"), "str pattern"),
        ({"bad\0key": 1}, "NUL"),
        (complex(1, 2), "complex"),
    ],
    ids=lambda parameter: parameter if isinstance(parameter, str) else type(parameter).__name__,
)
def test_values_bson_cannot_store_are_refused(value: Any, message: str) -> None:
    with pytest.raises(InvalidDocumentError, match=message):
        _core.encode({"v": value})


def test_the_first_and_last_instants_python_holds_are_stored() -> None:
    first, last = datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)
    assert round_trip(first) == first
    assert round_trip(last) == last.replace(microsecond=999000)
    assert round_trip(datetime(1, 1, 1, 1, tzinfo=timezone(timedelta(hours=1)))) == first


def test_refusals_name_the_path_of_the_value() -> None:
    with pytest.raises(InvalidDocumentError) as caught:
        _core.encode({"user": {"tags": ["a", {1, 2}]}})
    assert str(caught.value).startswith("document.user.tags[1]: ")
    assert isinstance(caught.value, ValidationError)


def test_keys_must_be_strings() -> None:
    with pytest.raises(InvalidDocumentError, match=r"keys must be str, got int$"):
        _core.encode({1: "one"})  # type: ignore[dict-item]


SENTINEL = "s3ntinel-9c1f"


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"a": {SENTINEL + "\0": 1}}, "document.a: keys must not contain NUL characters"),
        ({"a": {(SENTINEL,): 1}}, "document.a: document keys must be str, got tuple"),
        ({"a": Decimal("4" * 40 + ".1")}, "document.a: the Decimal cannot be stored exactly"),
    ],
)
def test_refusals_never_quote_the_value_or_the_key(document: dict[str, Any], message: str) -> None:
    # Keys and values may be personal data, and messages end up in logs.
    with pytest.raises(InvalidDocumentError) as caught:
        _core.encode(document)
    assert str(caught.value).startswith(message)
    assert SENTINEL not in str(caught.value)
    assert "4444" not in str(caught.value)


def test_the_keys_of_a_document_a_model_writes_are_masked_in_paths() -> None:
    # A strict document (what models write, what from_document() is given) holds data in its keys;
    # one sent as it is (a raw document) shows them, as the application wrote it.
    document = {"scores": {SENTINEL: {"ok": {"$where": 1}}}}
    with pytest.raises(InvalidDocumentError) as caught:
        _core.encode(document, strict=True)
    assert str(caught.value) == "document.scores[…][…]: keys must not start with '$' (MongoDB reads them as operators)"
    with pytest.raises(InvalidDocumentError) as caught:
        _core.encode({"scores": {SENTINEL: {1, 2}}})
    assert str(caught.value).startswith(f"document.scores.{SENTINEL}: ")


def test_an_object_id_refused_never_quotes_the_text() -> None:
    with pytest.raises(ValueError, match="an ObjectId is 24 hexadecimal digits, got a str of 13 characters") as caught:
        ObjectId(SENTINEL)
    assert SENTINEL not in str(caught.value)


def test_nesting_is_limited() -> None:
    deep: dict[str, Any] = {}
    current = deep
    for _ in range(150):
        current["d"] = {}
        current = current["d"]
    with pytest.raises(InvalidDocumentError, match="nest more than 100 levels"):
        _core.encode(deep)


def nested_arrays(levels: int) -> bytes:
    """``{"a": [[[...]]]}`` with ``levels`` arrays, built in linear time (a server stores up to 180 levels)."""
    lengths = [5]  # the innermost array, empty
    for _ in range(levels - 1):
        lengths.append(lengths[-1] + 8)  # its length, the element's type and key ("0"), its terminator
    body = b"".join(struct.pack("<i", length) + b"\x04" + b"0\x00" for length in reversed(lengths[1:]))
    array = body + b"\x05\x00\x00\x00\x00" + b"\x00" * (levels - 1)
    return element(0x04, array, key=b"a")


@pytest.mark.parametrize("levels", [199, 100_000])
def test_arrays_nested_deeper_than_bson_allows_are_refused_when_read(levels: int) -> None:
    # Each level of arrays took stack space without a bound: 100,000 overflowed the stack (a crash).
    data = nested_arrays(levels)
    decoders = [
        _core.decode,
        lambda data: _core.RawDocument(data).decode(),
        lambda data: _core.RawBatch.from_documents([data]).decode()[0],
    ]
    for decode in decoders:
        if levels < 200:
            value = decode(data)["a"]
            for _ in range(levels - 1):
                (value,) = value
            assert value == []
        elif decode is decoders[1]:  # a raw document refuses such bytes when it is made
            with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
                decode(data)
        else:
            with pytest.raises(InvalidResponseError, match="nest too deep"):
                decode(data)


def nested_documents(levels: int, key: bytes = b"a") -> bytes:
    """``{"a": {"a": ... {}}}`` with ``levels`` documents below the root, built without recursion."""
    inner = b"\x05\x00\x00\x00\x00"
    prefix = b"\x03" + key + b"\x00"
    lengths = [len(inner)]
    for _ in range(levels - 1):
        lengths.append(lengths[-1] + 4 + len(prefix) + 1)
    body = b"".join(struct.pack("<i", length) + prefix for length in reversed(lengths[1:]))
    return element(0x03, body + inner + b"\x00" * (levels - 1), key=key)


@pytest.mark.parametrize("levels", [201, 3_000, 100_000])
def test_raw_documents_nested_deeper_than_a_server_reads_are_refused_when_made(levels: int) -> None:
    # Such a document took a few kilobytes and crashed the process (a stack overflow) when the
    # driver converted it for a command; a server refuses more than 200 levels anyway.
    with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
        _core.RawDocument(nested_documents(levels))
    raw = _core.RawDocument(nested_documents(200))
    assert bytes(raw) == nested_documents(200)


def test_a_code_with_scope_counts_as_two_levels_of_a_raw_document() -> None:
    # As a server counts them: the code with scope, and its scope.
    def chained(count: int) -> bytes:
        document = element(0x10, struct.pack("<i", 1), key=b"z")
        for _ in range(count):
            code = struct.pack("<i", 2) + b"x\x00"
            value = code + document
            document = element(0x0F, struct.pack("<i", 4 + len(value)) + value, key=b"f")
        return document

    assert bytes(_core.RawDocument(chained(100))) == chained(100)  # 200 levels
    with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
        _core.RawDocument(chained(101))


def test_raw_documents_inside_documents_count_their_levels() -> None:
    # A raw document is written as its bytes: its levels add to those of what holds it, and the
    # whole may not nest deeper than a server reads.
    raw = _core.RawDocument(nested_documents(198))
    assert len(_core.encode({"filter": {"x": raw}})) > raw.nbytes  # 200 levels: written as it is
    for document in ({"filter": {"x": {"$eq": raw}}}, {"filter": {"$and": [{"x": raw}]}}):
        with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
            _core.encode(document)
    with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
        _core.encode([{"a": {"b": {"c": raw}}}][0])


def test_raw_documents_of_any_origin_count_their_levels() -> None:
    # Whether its depth is known when it is made (RawDocument(data) walks it), or not (a document
    # read, walked as it is written), or bounded by what bsonic encoded (a model's document): a
    # raw document never nests the whole deeper than a server reads.
    made = _core.RawDocument(nested_documents(198))
    (read,) = _core.RawBatch.from_documents([nested_documents(198)]).raw_documents()
    for raw in (made, read):
        assert len(_core.encode({"filter": {"x": raw}})) > raw.nbytes
        with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
            _core.encode({"filter": {"$and": [{"x": raw}]}})

    # A model's document: bounded by the encoder's own limit (which walks a raw document it holds),
    # unless it holds what that does not bound: codes with scope, two levels each to a server.
    class Holder(bsonic.Model, collection="unit_depth_holders"):
        value: Attr[Any] = field(default=None)

    scoped: Any = 1
    for _ in range(98):
        scoped = Code("x", {"s": scoped})
    encoded = _core.encode_model(Holder.__bsonic_plan__, Holder(value=scoped))  # 196 levels
    assert _core.encode({"filter": {"a": encoded}})
    with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
        _core.encode({"a": {"b": {"c": {"d": {"e": encoded}}}}})
    # Its known depth counts with the levels of the dicts that hold it.
    for levels, fits in ((101, True), (102, False)):
        holder: dict[str, Any] = {"x": _core.RawDocument(nested_documents(levels))}
        for _ in range(98):
            holder = {"x": holder}
        if fits:
            assert _core.encode(holder)
        else:
            with pytest.raises(InvalidDocumentError, match="nest more than 200 levels deep"):
                _core.encode(holder)


def test_resume_tokens_from_text_nested_too_deep_are_refused() -> None:
    text = base64.urlsafe_b64encode(nested_arrays(100_000)).decode().rstrip("=")
    with pytest.raises(ValueError, match="not the text of a resume token"):
        ResumeToken.from_text(text)


def test_only_mappings_are_documents() -> None:
    with pytest.raises(InvalidDocumentError, match="must be a dict"):
        _core.encode([("a", 1)])  # type: ignore[arg-type]


def test_invalid_bson_is_refused() -> None:
    with pytest.raises(InvalidDocumentError, match="invalid BSON"):
        _core.decode(b"\x05\x00\x00\x00")
    with pytest.raises((InvalidDocumentError, InvalidResponseError)):
        _core.decode(element(0x02, struct.pack("<i", 100) + b"short\x00"))


def test_a_stored_datetime_python_cannot_hold_is_not_quoted() -> None:
    # A stored value: the message says what is wrong without its instant.
    millis = 2**62 + 572
    element = b"\x09at\x00" + struct.pack("<q", millis)
    data = struct.pack("<i", 4 + len(element) + 1) + element + b"\x00"
    with pytest.raises(InvalidResponseError, match="a datetime outside the years 1 to 9999") as caught:
        _core.decode(data)
    assert str(millis) not in str(caught.value)
