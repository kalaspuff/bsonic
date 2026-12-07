"""Property tests of the model layer: every value round-trips exactly through encoding and decoding, or is refused.

The kinds and their values are in tests/properties.py. A value assigned to a field is either
refused with a ``ValidationError`` (bsonic's, or pydantic's for a ``PydanticModel``), or the
instance holds a value that comes back exactly (type, sign of zero, NaN, digits and exponent of a
decimal, key order, time zone) from the encoding that writes send and the decoding that reads
run, or the encoding refuses it with a ``ValidationError``; never a silent change, and never
another exception.
"""

from __future__ import annotations

from typing import Any

import pydantic
import pytest
from hypothesis import given
from hypothesis import strategies as st

import bsonic
from bsonic import ValidationError, _core
from bsonic._schema import schema_of
from bsonic.expressions import compile_filter
from bsonic.repository import _encode
from tests.properties import KINDS, Kind, as_stored, same

NATIVE = [kind for kind in KINDS if kind.annotation is not None]
PYDANTIC = [kind for kind in KINDS if kind.pydantic is not None]


def _round_trip(cls: type[Any], instance: Any) -> Any | None:
    """The instance as a read decodes what a write encodes, or ``None`` when the write refuses it."""
    schema = schema_of(cls)
    try:
        raw = _encode(schema, instance)
    except ValidationError:
        return None
    return _core.decode_model(schema.plan, bytes(raw), keep_raw=False)


@pytest.mark.parametrize("kind", NATIVE, ids=repr)
@given(data=st.data())
def test_native_values_round_trip_exactly_or_are_refused(kind: Kind, data: st.DataObject) -> None:
    cls = kind.native
    assert cls is not None
    try:
        value = data.draw(kind.values, label="value")
        instance = cls(value=value)
    except ValidationError:  # an embedded document of the value refused it as it was built
        return
    held = instance.value
    if kind.expected is not None:
        assert (problem := same(kind.expected(value), held)) is None, f"assigned {value!r}: {problem}"
    back = _round_trip(cls, instance)
    if back is None:
        return
    read = kind.read(held) if kind.read is not None else held
    assert (problem := same(read, back.value)) is None, problem
    assert (problem := same(read, cls.from_document(instance.to_document()).value)) is None, problem
    # Conditions take every value the field holds.
    if kind.equality:
        compile_filter(cls.value == held)


@pytest.mark.parametrize("kind", PYDANTIC, ids=repr)
@given(data=st.data())
def test_pydantic_values_round_trip_exactly_or_are_refused(kind: Kind, data: st.DataObject) -> None:
    cls = kind.pydantic_model
    assert cls is not None
    try:
        instance = cls(value=data.draw(kind.values, label="value"))
    except (pydantic.ValidationError, ValidationError):
        return
    held = instance.value
    back = _round_trip(cls, instance)
    if back is None:
        return
    # A write stores datetimes and timedeltas to the millisecond, and the instance takes them so.
    assert (problem := same(as_stored(held), back.value)) is None, problem
    if kind.equality:
        compile_filter(cls.value == held)


@pytest.mark.parametrize("kind", NATIVE, ids=repr)
@given(data=st.data())
def test_native_assignment_keeps_what_the_field_holds(kind: Kind, data: st.DataObject) -> None:
    """Assigning a value the field holds (what a read returns) keeps it as it is."""
    cls = kind.native
    assert cls is not None
    try:
        instance = cls(value=data.draw(kind.values, label="value"))
    except ValidationError:
        return
    held = instance.value
    instance.value = held
    assert (problem := same(held, instance.value)) is None, problem
    assert isinstance(instance, bsonic.Model)
