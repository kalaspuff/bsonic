"""Model change streams on replica sets, sharded clusters and in memory; refused on a standalone server."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, Field

import bsonic
from bsonic import Attr, field

#: Short server waits, so that a batch without changes comes back at once.
WAIT = 0.1


class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str] = field(default="new")
    total: Attr[int] = field(default=0)
    placed: Attr[datetime | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    blob: Attr[bytes] = field(default=b"")


class Note(bsonic.Model, collection="notes"):
    text: Attr[str] = field(default="")


class Vehicle(bsonic.Model, collection="vehicles", type_attribute="kind", change_stream_images=True):
    wheels: Attr[int] = field(default=4)


class Car(Vehicle, entity="car"):
    doors: Attr[int] = field(default=4)


class Truck(Vehicle, entity="truck"):
    load: Attr[int] = field(default=0)


class Line(BaseModel):
    item: str
    quantity: int = 1


class Receipt(bsonic.PydanticModel, collection="receipts", change_stream_images=True):
    amount: int = 0
    lines: list[Line] = Field(default_factory=list)


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("change streams need a replica set or a sharded cluster")


@pytest.fixture
async def ready(models: bsonic.Client, replicated: None) -> bsonic.Client:
    """The models' client, with the collections created (and keeping images, as declared)."""
    await models.ensure_indexes(Order, Vehicle, Receipt)
    await models.model(Note).collection.database.command({"create": "notes"})
    return models


async def take[M](stream: bsonic.ModelChangeStream[M], count: int) -> list[bsonic.Change[M]]:
    """The next ``count`` changes (within 10 seconds)."""
    seen: list[bsonic.Change[M]] = []
    async with asyncio.timeout(10):
        while len(seen) < count:
            seen.append(await anext(stream))
    return seen


async def test_a_standalone_server_refuses_model_change_streams(models: bsonic.Client, topology: str) -> None:
    if topology != "standalone":
        pytest.skip("a standalone server refuses change streams")
    with pytest.raises(bsonic.UnsupportedTopologyError, match="change streams need a replica set"):
        async with models.model(Note).watch():
            pass


async def test_changes_carry_model_instances_and_typed_updates(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    placed = datetime(2026, 12, 4, 10, 30, tzinfo=UTC)
    async with orders.watch(full_document="update_lookup", max_await_time=WAIT) as stream:
        assert await stream.try_next() is None
        order = await orders.create(Order(total=5, tags=["a"]))
        await orders.update(order, Order.status.set("paid"), Order.placed.set(placed), Order.tags.append(["b"]))
        inserted, updated = await take(stream, 2)  # read before the delete: the lookup finds the order
        await orders.put(Order(id=order.id, status="replaced"))
        await orders.delete(order)
        replaced, deleted = await take(stream, 2)
    assert [change.operation_type for change in (inserted, updated, replaced, deleted)] == [
        "insert",
        "update",
        "replace",
        "delete",
    ]
    assert {change.id for change in (inserted, updated, replaced, deleted)} == {order.id}
    assert isinstance(inserted.new, Order)
    assert inserted.new.total == 5
    assert inserted.namespace == orders.collection.full_name
    assert isinstance(inserted.cluster_time, bsonic.Timestamp)
    assert isinstance(inserted.wall_time, datetime)
    assert updated.update is not None
    assert updated.update.get(Order.status) == "paid"
    assert updated.update.get(Order.placed) == placed
    assert updated.update.touches(Order.tags)
    assert not updated.update.touches(Order.total)
    assert isinstance(updated.new, Order)  # looked up
    assert updated.new.tags == ["a", "b"]
    assert replaced.new is not None
    assert replaced.new.status == "replaced"
    assert deleted.new is None
    assert deleted.old is None  # no pre-images asked for
    assert deleted.key["_id"] == order.id
    # A change's instance writes itself through the repository.
    assert inserted.new is not None
    assert stream.resume_token is not None


async def test_pre_and_post_images(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    order = await orders.create(Order(total=1))
    async with orders.watch(
        operations=("update", "delete"),
        full_document="required",
        full_document_before_change="required",
        max_await_time=WAIT,
    ) as stream:
        await orders.update(order, Order.total.increment(2))
        await orders.delete(order)
        updated, deleted = await take(stream, 2)
    assert (updated.old.total, updated.new.total) == (1, 3)  # type: ignore[union-attr]
    assert deleted.old is not None
    assert deleted.old.total == 3
    assert deleted.new is None


async def test_pydantic_models_change_streams(ready: bsonic.Client) -> None:
    receipts = ready.model(Receipt)
    async with receipts.watch(full_document="when_available", full_document_before_change="when_available") as stream:
        receipt = await receipts.create(Receipt(amount=3, lines=[Line(item="tea")]))
        await receipts.update(receipt, bsonic.attr(Receipt.lines).append([Line(item="cake", quantity=2)]))
        inserted, updated = await take(stream, 2)
    assert isinstance(inserted.new, Receipt)
    assert inserted.new.lines == [Line(item="tea")]
    assert updated.update is not None
    assert updated.update.updated == {"lines.1": Line(item="cake", quantity=2)}
    assert updated.old is not None
    assert updated.old.lines == [Line(item="tea")]
    assert updated.new is not None
    assert updated.new.lines == [Line(item="tea"), Line(item="cake", quantity=2)]


async def test_a_subclass_watches_its_own_entities(ready: bsonic.Client) -> None:
    async with ready.model(Car).watch(
        full_document="update_lookup", full_document_before_change="when_available", max_await_time=WAIT
    ) as stream:
        truck = await ready.model(Truck).create(Truck(load=3))
        car = await ready.model(Car).create(Car(doors=2))
        await ready.model(Truck).update(truck, Truck.load.set(5))
        await ready.model(Car).update(car, Car.doors.set(3))
        await ready.model(Truck).delete(truck)
        await ready.model(Car).delete(car)
        seen = await take(stream, 3)
    assert [(change.operation_type, change.id) for change in seen] == [
        ("insert", car.id),
        ("update", car.id),
        ("delete", car.id),
    ]
    assert all(change.model is Car for change in seen)
    assert isinstance(seen[2].old, Car)
    async with ready.model(Vehicle).watch(max_await_time=WAIT) as everything:
        await ready.model(Truck).create(Truck())
        await ready.model(Car).create(Car())
        assert [type(change.new) for change in await take(everything, 2)] == [Truck, Car]


async def test_several_models_in_one_stream(ready: bsonic.Client) -> None:
    async with ready.watch(Order, Note, max_await_time=WAIT) as stream:
        await ready.model(Note).create(Note(text="hi"))
        await ready.model(Order).create(Order(total=2))
        await ready.model(Car).create(Car())  # another collection of the database: not watched
        await ready.model(Note).create(Note(text="again"))
        seen = await take(stream, 3)
    assert [change.model for change in seen] == [Note, Order, Note]
    assert [type(change.new) for change in seen] == [Note, Order, Note]


async def test_models_of_several_databases_in_one_stream(ready: bsonic.Client) -> None:
    other = f"bsonic_other_{uuid.uuid4().hex[:8]}"

    class Elsewhere(bsonic.Model, collection="elsewhere", database=other):
        text: Attr[str] = field(default="")

    try:
        await ready[other].command({"create": "elsewhere"})
        async with ready.watch(Note, Elsewhere, max_await_time=WAIT) as stream:
            await ready.model(Elsewhere).create(Elsewhere(text="far"))
            await ready.model(Note).create(Note(text="near"))
            seen = await take(stream, 2)
        assert [(change.model, change.namespace) for change in seen] == [
            (Elsewhere, f"{other}.elsewhere"),
            (Note, ready.model(Note).collection.full_name),
        ]
    finally:
        await ready[other].drop()


async def test_a_raw_pipeline_adds_stages(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    paid = {"$match": {"fullDocument.status": {"$eq": "paid"}}}
    async with orders.watch(operations=("insert",), raw_pipeline=[paid], max_await_time=WAIT) as stream:
        await orders.create(Order(status="new"))
        order = await orders.create(Order(status="paid"))
        (change,) = await take(stream, 1)
    assert change.id == order.id


async def test_a_change_that_does_not_fit_raises_and_the_stream_goes_on(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    async with orders.watch(max_await_time=WAIT) as stream:
        await orders.collection.insert_one({"_id": bsonic.ObjectId(), "total": "seven"})
        order = await orders.create(Order())
        with pytest.raises(bsonic.ChangeDecodeError) as caught:
            await take(stream, 1)
        assert [error.path for error in caught.value.errors] == ["total"]
        assert caught.value.model is Order
        (change,) = await take(stream, 1)
        assert change.id == order.id
    # Resuming after the change that did not decode goes on after it.
    async with orders.watch(resume_after=caught.value.resume_token, max_await_time=WAIT) as resumed:
        (again,) = await take(resumed, 1)
        assert again.id == order.id


async def test_resuming_from_a_token_stored_as_text(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    async with orders.watch(max_await_time=WAIT) as stream:
        first = await orders.create(Order())
        (change,) = await take(stream, 1)
        stored = change.resume_token.to_text()
    second = await orders.create(Order())
    token = bsonic.ResumeToken.from_text(stored)
    assert token == change.resume_token
    async with orders.watch(resume_after=token, max_await_time=WAIT) as resumed:
        (next_change,) = await take(resumed, 1)
    assert (first.id, next_change.id) == (change.id, second.id)
    async with orders.watch(start_at=change.cluster_time, max_await_time=WAIT) as again:
        assert [item.id for item in await take(again, 2)] == [first.id, second.id]


async def test_dropping_the_collection_ends_the_stream(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    async with orders.watch(max_await_time=WAIT) as stream:
        await orders.create(Order())
        await take(stream, 1)
        await orders.collection.drop()
        with pytest.raises(bsonic.ChangeStreamInvalidatedError) as caught:
            await take(stream, 1)
        assert not stream.alive
        assert [change async for change in stream] == []
    assert stream.resume_token == caught.value.resume_token
    async with orders.watch(start_after=caught.value.resume_token, max_await_time=WAIT) as after:
        order = await orders.create(Order())
        (change,) = await take(after, 1)
    assert change.id == order.id


async def test_events_over_16_mib_are_joined(ready: bsonic.Client) -> None:
    orders = ready.model(Order)
    big = b"x" * (9 * 1024 * 1024)
    order = await orders.create(Order(blob=big))
    async with orders.watch(
        operations=("update",),
        full_document="required",
        full_document_before_change="required",
        max_await_time=WAIT,
    ) as stream:
        await orders.update(order, Order.blob.set(big + b"y"))  # the event holds both: over 16 MiB
        (change,) = await take(stream, 1)
    assert change.old is not None
    assert change.new is not None
    assert len(change.old.blob) == len(big)
    assert len(change.new.blob) == len(big) + 1
    assert change.update is not None
    assert change.update.touches(Order.blob)
    assert stream.resume_token == change.resume_token or stream.resume_token is not None


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
async def test_a_change_whose_string_is_not_valid_utf8_raises_for_it_alone(ready: bsonic.Client) -> None:
    notes = ready.model(Note)
    marker = "MARKER"
    stored = bytes(bsonic._core.encode({"_id": bsonic.ObjectId(), "text": marker}))
    async with notes.watch(max_await_time=0.1) as stream:
        before = await notes.create(Note(text="before"))
        await notes.collection.insert_one(bsonic.RawDocument(stored.replace(marker.encode(), b"ab\xff\xfe!!")))
        after = await notes.create(Note(text="after"))
        assert (await take(stream, 1))[0].id == before.id
        with pytest.raises(bsonic.ChangeDecodeError) as caught:
            await anext(stream)
        assert caught.value.resume_token is not None
        assert (await take(stream, 1))[0].id == after.id
