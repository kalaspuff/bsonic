"""Malformed BSON into every decoder of the native module: a typed error, never a panic, a hang or a crash.

Reads decode what a server (or another writer, or a cache) hands over: Hypothesis feeds the
decoders arbitrary bytes, and valid documents (of plain values, and of the models of
tests/properties.py) with bits flipped, bytes replaced, inserted and removed, lengths set to the
edges of 32 bits and type tags swapped. Each call either returns, or raises one of the errors
bsonic documents for bytes that are not what it expects (``DocumentDecodeError``,
``InvalidResponseError``, ``InvalidDocumentError``, ``ValueError``): never pyo3's
``PanicException`` (a Rust panic), another exception (``TypeError``, ``IndexError``,
``OverflowError``, ``SystemError``, ...), or a call that does not end (pytest-timeout).
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import bsonic
from bsonic import DocumentDecodeError, InvalidResponseError, ValidationError, _core
from bsonic._schema import schema_of
from bsonic.repository import _encode
from tests.properties import KINDS, Inner, bson_values, keys, same

#: What decoders may raise for bytes that are not what they expect.
TYPED = (DocumentDecodeError, InvalidResponseError, ValidationError, ValueError)


class Nested(bsonic.Model, collection="malformed_nested"):
    """A model with documents, lists and dicts at several depths."""

    inner: bsonic.Attr[Inner] = bsonic.field(default_factory=Inner)
    many: bsonic.Attr[list[Inner]] = bsonic.field(default_factory=list)
    by_key: bsonic.Attr[dict[str, list[int]]] = bsonic.field(default_factory=dict)


class Shape(bsonic.Model, collection="malformed_shapes"):
    """A polymorphic model: reads pick the class from the stored type attribute."""

    size: bsonic.Attr[int] = bsonic.field(default=0)


class Round(Shape, entity="round"):
    radius: bsonic.Attr[float] = bsonic.field(default=1.0)


class Angular(Shape, entity="angular"):
    corners: bsonic.Attr[int] = bsonic.field(default=4)


MODELS: list[type[Any]] = [
    *(kind.native for kind in KINDS if kind.native is not None),
    *(kind.pydantic_model for kind in KINDS if kind.pydantic_model is not None),
    Nested,
    Shape,
    Round,
]

TAGS = [*range(0x15), 0x7F, 0xFF, 0x80, 0xEE]
LENGTHS = [0, 1, 4, 5, -1, -5, 2**31 - 1, -(2**31), 2**24, 2**16, 255, 256]


def _documents() -> st.SearchStrategy[bytes]:
    """Valid documents: of plain values, and as models store them."""
    plain = st.dictionaries(keys(), bson_values(), max_size=5).map(_encode_plain)

    @st.composite
    def model_documents(draw: st.DrawFn) -> bytes:
        kind = draw(st.sampled_from([kind for kind in KINDS if kind.native is not None]))
        cls = kind.native
        assert cls is not None
        try:
            instance = cls(value=draw(kind.values))
            return bytes(_encode(schema_of(cls), instance))
        except ValidationError:
            return bytes(_core.encode({"_id": bsonic.ObjectId(), "value": 1}))

    nested = st.builds(
        lambda inner, many: bytes(_encode(schema_of(Nested), Nested(inner=inner, many=many))),
        st.builds(Inner, number=st.integers(-(2**31), 2**31 - 1), child=st.one_of(st.none(), st.builds(Inner))),
        st.lists(st.builds(Inner, text=st.text(max_size=4)), max_size=3),
    )
    shapes = st.sampled_from([Round(radius=2.5), Angular(corners=3)]).map(
        lambda shape: bytes(_encode(schema_of(type(shape)), shape))
    )
    return st.one_of(plain.filter(bool), model_documents(), nested, shapes)


def _encode_plain(document: dict[str, Any]) -> bytes:
    try:
        return _core.encode(document)
    except ValidationError:
        return b""


@st.composite
def _mutated(draw: st.DrawFn) -> bytes:
    """A valid document with a few mutations."""
    data = bytearray(draw(_documents()))
    for _ in range(draw(st.integers(min_value=1, max_value=4))):
        if not data:
            break
        at = draw(st.integers(min_value=0, max_value=len(data) - 1))
        operation = draw(st.sampled_from(["flip", "byte", "length", "tag", "truncate", "insert", "delete", "zero"]))
        if operation == "flip":
            data[at] ^= 1 << draw(st.integers(min_value=0, max_value=7))
        elif operation == "byte":
            data[at] = draw(st.integers(min_value=0, max_value=255))
        elif operation == "length":
            data[at : at + 4] = struct.pack("<i", draw(st.sampled_from([*LENGTHS, len(data), len(data) - at])))
        elif operation == "tag":
            data[at] = draw(st.sampled_from(TAGS))
        elif operation == "truncate":
            del data[at:]
        elif operation == "insert":
            data[at:at] = draw(st.binary(min_size=1, max_size=8))
        elif operation == "delete":
            del data[at : at + draw(st.integers(min_value=1, max_value=8))]
        else:
            data[at] = 0
    if draw(st.booleans()) and len(data) >= 4:
        data[:4] = struct.pack("<i", len(data))  # a length that matches, so that the walk goes deeper
    return bytes(data)


def _inputs() -> st.SearchStrategy[bytes]:
    return st.one_of(st.binary(max_size=64), _mutated(), _documents())


def _typed(call: Callable[[], Any]) -> Any:
    """Calls ``call``: what it returns, or ``None`` when it raised a typed error."""
    try:
        return call()
    except TYPED:
        return None


@given(data=_inputs())
def test_plain_decoding_raises_a_typed_error(data: bytes) -> None:
    decoded = _typed(lambda: _core.decode(data))
    document = _typed(lambda: _core.RawDocument(data))
    if document is not None:
        _typed(lambda: list(document.items()))
        _typed(lambda: len(document))
        _typed(lambda: document.get("value"))
        _typed(lambda: "_id" in document)
        _typed(document.decode)
    if decoded is not None:  # what decodes encodes again, to the same values
        assert same(decoded, _core.decode(_core.encode(decoded, strict=False))) is None


@settings(max_examples=settings().max_examples * 2)
@given(
    data=_inputs(),
    cls=st.sampled_from(MODELS),
    keep_raw=st.booleans(),
    partial=st.booleans(),
    construct=st.booleans(),
)
def test_model_decoding_raises_a_typed_error(
    data: bytes, cls: type[Any], keep_raw: bool, partial: bool, construct: bool
) -> None:
    plan = schema_of(cls).plan
    _typed(lambda: _core.decode_model(plan, data, keep_raw=keep_raw, partial=partial, construct=construct))
    _typed(lambda: cls.from_document(_core.decode(data)))


@given(documents=st.lists(_inputs(), min_size=1, max_size=5), cls=st.sampled_from(MODELS))
def test_batch_decoding_raises_a_typed_error_or_names_each_document(documents: list[bytes], cls: type[Any]) -> None:
    batch = _typed(lambda: _core.RawBatch.from_documents(documents))
    if batch is None:
        return
    _typed(batch.decode)
    _typed(batch.raw_documents)
    _typed(lambda: batch.split("value", ["_type", "a.b"]))
    errors: list[tuple[int, BaseException]] = []
    decoded = _typed(lambda: _core.decode_models(schema_of(cls).plan, batch, errors=errors))
    if decoded is not None:
        assert len(decoded) + len(errors) == len(documents)
        assert all(isinstance(error, TYPED) for _, error in errors), errors


@given(data=_inputs(), key=st.sampled_from(["_type", "value", "", "a.b"]))
def test_change_and_field_decoding_raise_a_typed_error(data: bytes, key: str) -> None:
    _typed(lambda: _core.decode_change(data))
    _typed(lambda: _core.entity_of(data, key))
    kinds = [_core.ValueKind(spec) for spec in ("int", "str", ("list", "float"), ("dict", "str"))]
    errors: list[tuple[str, str]] = []
    _typed(lambda: _core.decode_fields(data, lambda path: kinds[len(path) % len(kinds)], errors))


def test_a_codec_decodes_a_flipped_denominator_as_an_error() -> None:
    cls = next(kind for kind in KINDS if kind.name == "registered_codec").native
    assert cls is not None
    data = _core.encode({"_id": bsonic.ObjectId(), "value": ["1", "0"]})  # "1" with one bit flipped
    with pytest.raises(DocumentDecodeError):
        _core.decode_model(schema_of(cls).plan, data)


@pytest.mark.parametrize("length", LENGTHS)
def test_lengths_at_the_edges_of_32_bits_are_refused_without_allocating_them(length: int) -> None:
    for tag in (0x02, 0x03, 0x04, 0x05, 0x0C, 0x0D, 0x0F):  # elements with a length of their own
        edited = bytearray(_core.encode({"k": "text"}))
        edited[4] = tag
        edited[7:11] = struct.pack("<i", length)
        data = bytes(edited)
        _typed(lambda: _core.decode(data))  # noqa: B023 - called at once
        _typed(lambda: _core.decode_model(schema_of(Nested).plan, data))  # noqa: B023
        _typed(lambda: _core.decode_change(data))  # noqa: B023
