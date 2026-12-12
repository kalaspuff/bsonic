"""What type checkers infer for model change streams (``scripts/check_typing.py``)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, assert_type

import bsonic
from bsonic import Attr, Change, ModelChangeStream, ResumeToken, UpdateDescription, field


class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str] = field(default="new")
    total: Attr[int] = field(default=0)


class Payment(bsonic.PydanticModel, collection="payments"):
    amount: int = 0


class Vehicle(bsonic.Model, collection="vehicles", type_attribute="kind"):
    wheels: Attr[int] = field(default=4)


class Car(Vehicle, entity="car"):
    doors: Attr[int] = field(default=4)


async def model_streams(client: bsonic.Client, at: bsonic.Timestamp) -> None:
    stream = client.model(Order).watch(full_document="update_lookup", max_await_time=timedelta(seconds=1))
    assert_type(stream, ModelChangeStream[Order])
    async with stream:
        async for change in stream:
            assert_type(change, Change[Order])
            assert_type(change.operation_type, bsonic.OperationType)
            assert_type(change.new, Order | None)
            assert_type(change.old, Order | None)
            assert_type(change.model, type[Order])
            assert_type(change.update, UpdateDescription | None)
            assert_type(change.resume_token, ResumeToken)
            assert_type(change.cluster_time, bsonic.Timestamp | None)
            assert_type(change.wall_time, datetime | None)
            assert_type(change.namespace, str)
            assert_type(change.key, Mapping[str, Any])
            if change.update is not None:
                assert_type(change.update.touches(Order.status), bool)
                assert_type(change.update.touches("status"), bool)
                assert_type(change.update.get(Order.status), str | None)
                assert_type(change.update.get(Order.total, 0), int)
                assert_type(f"{change.update.get(Order.status)}", str)  # no context to infer from
                # ty narrows `x or ""` to an intersection that assert_type cannot spell.
                assert_type(change.update.get(Order.status) or "", str)  # ty: ignore[assert-type-unspellable-subtype]
                assert_type(change.update.updated, Mapping[str, Any])
                assert_type(change.update.removed, tuple[str, ...])
                assert_type(change.update.truncated, Mapping[str, int])
        assert_type(await stream.try_next(), Change[Order] | None)
        assert_type(stream.resume_token, ResumeToken | None)
        assert_type(stream.alive, bool)
    token = ResumeToken.from_text("AA")
    assert_type(token.to_text(), str)
    assert_type(client.model(Order).watch(resume_after=token, operations=("insert",)), ModelChangeStream[Order])
    assert_type(
        client.model(Order).watch(start_at=at, raw_pipeline=[{"$project": {"wallTime": 0}}]), ModelChangeStream[Order]
    )
    assert_type(client.model(Car).watch(full_document_before_change="when_available"), ModelChangeStream[Car])
    assert_type(client.model(Payment).watch(), ModelChangeStream[Payment])

    client.model(Order).watch(operations=("drop",))  # type: ignore[arg-type]
    client.model(Order).watch(full_document="updateLookup")  # type: ignore[arg-type]
    client.model(Order).watch(start_at=5)  # type: ignore[arg-type]
    client.model(Order).watch(show_expanded_events=True)  # type: ignore[call-arg]


async def client_streams(client: bsonic.Client) -> None:
    assert_type(client.watch(Order), ModelChangeStream[Order])
    assert_type(client.watch(Order, Payment), ModelChangeStream[Order | Payment])
    assert_type(
        client.watch(Order, Payment, Car, full_document="update_lookup"), ModelChangeStream[Order | Payment | Car]
    )
    assert_type(client.watch(), bsonic.ChangeStream)
    assert_type(client.watch([{"$match": {"operationType": "insert"}}]), bsonic.ChangeStream)
    async with client.watch(Order, Payment) as stream:
        async for change in stream:
            assert_type(change, Change[Order | Payment])
            if isinstance(change.new, Order):
                assert_type(change.new, Order)

    client.watch(Order, comment=3)  # type: ignore[call-overload]
    # ty does not refuse a keyword that an Unpack[TypedDict] does not declare.
    client.watch(Order, pipeline=[])  # type: ignore[call-overload]  # mypy, pyright, pyrefly only
