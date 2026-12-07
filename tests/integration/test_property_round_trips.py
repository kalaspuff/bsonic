"""Property tests of models on the deployment: a value written reads back exactly, and ``==`` on its field matches it.

The kinds and their values are in tests/properties.py. Each example creates a document holding a
generated value (or sees the write refused with a ``ValidationError``), reads it back by id and
by a query, and counts the documents that ``Model.value == held`` matches among its own: on the
in-memory MongoDB and on every server and topology, so that the engine and MongoDB agree on what
an equality of each kind matches.
"""

from __future__ import annotations

from typing import Any

import pydantic
import pytest
from hypothesis import given
from hypothesis import strategies as st

import bsonic
from bsonic import ValidationError
from tests.properties import KINDS, Kind, Target, as_stored, same

NATIVE = [kind for kind in KINDS if kind.annotation is not None]
PYDANTIC = [kind for kind in KINDS if kind.pydantic is not None]


async def _check_written(client: bsonic.Client, kind: Kind, instance: Any, kept: object, held: object) -> None:
    """``kept``: what the instance holds after its write; ``held``: what reads give back."""
    cls = type(instance)
    read = await client.model(cls).get_or_raise(instance.id)
    assert (problem := same(held, read.value)) is None, f"read by id: {problem}"
    if same(held, instance.value) is not None:  # the instance holds what was stored, or what it held
        assert (problem := same(kept, instance.value)) is None, f"the instance after its write: {problem}"
    if kind.equality:
        matched = await cls.find(client, cls.id == instance.id, cls.value == held).all()
        assert [found.id for found in matched] == [instance.id], f"{cls.__name__}.value == {held!r} misses it"


@pytest.mark.parametrize("kind", NATIVE, ids=repr)
@given(data=st.data())
async def test_native_values_written_read_back_and_match(
    models: bsonic.Client, kind: Kind, data: st.DataObject
) -> None:
    cls = kind.native
    assert cls is not None
    try:
        instance = cls(value=data.draw(kind.values, label="value"))
    except ValidationError:
        return
    kept = instance.value
    try:
        await client_target(models, instance)
        await models.model(cls).create(instance)
    except ValidationError:
        return
    await _check_written(models, kind, instance, kept, kind.read(kept) if kind.read is not None else kept)
    # A save() sends the difference between the instance and the document it read (diff_documents).
    read = await models.model(cls).get_or_raise(instance.id)
    try:
        read.value = data.draw(kind.values, label="saved")
    except ValidationError:
        return
    kept = read.value
    try:
        await client_target(models, read)
        await read.save()
    except ValidationError:
        return
    await _check_written(models, kind, read, kept, kind.read(kept) if kind.read is not None else kept)


@pytest.mark.parametrize("kind", PYDANTIC, ids=repr)
@given(data=st.data())
async def test_pydantic_values_written_read_back_and_match(
    models: bsonic.Client, kind: Kind, data: st.DataObject
) -> None:
    cls = kind.pydantic_model
    assert cls is not None
    try:
        instance = cls(value=data.draw(kind.values, label="value"))
    except (pydantic.ValidationError, ValidationError):
        return
    before = instance.value
    try:
        await client_target(models, instance)
        await models.model(cls).create(instance)
    except ValidationError:
        return
    # A write stores datetimes and timedeltas to the millisecond, and the instance takes them so.
    held = as_stored(before)
    await _check_written(models, kind, instance, held, held)


async def client_target(client: bsonic.Client, instance: object) -> None:
    """Writes the target of a reference that is an instance, which a write of the reference needs."""
    target = getattr(instance, "value")  # noqa: B009 - the field of generated classes
    if isinstance(target, bsonic.Ref) and target.fetched and isinstance(target.value, Target):
        await client.model(Target).put(target.value)
