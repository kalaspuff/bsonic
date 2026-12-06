"""Change streams: react to inserts and updates as they happen, and resume after a restart.

First a model's changes, typed (``client.model(Order).watch()``): the documents before and after
each change as ``Order`` instances, and an update's changed fields. Then a collection's change
events as dicts (``collection.watch()``).

This example needs a server: the in-memory MongoDB has no change streams, so without a client
or ``BSONIC_TEST_URI`` it stops with a message that says so. Change streams need a replica set
or a sharded cluster; on a standalone server this example shows the error that says so. Run it
against a replica set:
``python scripts/mongodb.py run --topology replset -- uv run python examples/change_streams.py``.
"""

from __future__ import annotations

import asyncio
import os

import bsonic
from bsonic import Attr, field


class Order(bsonic.Model, collection="orders", change_stream_images=True):
    """An order; its collection keeps the documents before and after each change (images)."""

    status: Attr[str] = field(default="new")
    total: Attr[int] = field(default=0)


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> list[str] | None:
    """Runs on the server of ``BSONIC_TEST_URI`` unless a client is given (there is no in-memory default).

    Models are stored in the client's default database: ``Client(default_database=...)``.
    Returns what the streams reported, or ``None`` on a standalone server.
    """
    uri = os.environ.get("BSONIC_TEST_URI")
    if client is None:
        if not uri:
            raise RuntimeError(
                "this example needs a server (the in-memory MongoDB has no change streams): set BSONIC_TEST_URI, "
                "or run python scripts/mongodb.py run --topology replset -- uv run python examples/change_streams.py"
            )
        client = bsonic.Client(uri, default_database=database)
    async with client as app:
        reported: list[str] = []
        await app.ensure_indexes(Order)  # creates the collection, keeping images as Order declares
        orders = app.model(Order)

        # The changes of new orders and of status changes, with the order before and after.
        stream = orders.watch(
            operations=("insert", "update"), full_document_before_change="when_available", max_await_time=0.2
        )
        try:
            await stream.start()  # changes from now on are reported
        except bsonic.UnsupportedTopologyError as error:
            print(f"no change streams here: {error}")
            await orders.collection.drop()
            return None

        async with stream:
            order = await orders.create(Order(total=30))
            await orders.update(order, Order.status.set("shipped"))
            for _ in range(2):
                change = await anext(stream)
                if change.operation_type == "insert" and change.new is not None:
                    reported.append(f"insert {change.new.status} {change.new.total}")
                elif change.update is not None and change.update.touches(Order.status) and change.old is not None:
                    reported.append(f"update {change.old.status} -> {change.update.get(Order.status)}")
                print(f"order {change.id}: {reported[-1]}")
            checkpoint = stream.resume_token  # store it to go on from here after a restart
            assert checkpoint is not None
            stored = checkpoint.to_text()  # as text, in a database or a file

        # Later (after a restart, say): the changes after the checkpoint, none lost.
        await orders.create(Order(total=12))
        token = bsonic.ResumeToken.from_text(stored)
        async with orders.watch(resume_after=token, max_await_time=0.2) as resumed:
            change = await anext(resumed)
            assert change.new is not None
            reported.append(f"{change.operation_type} {change.new.total} resumed")
            print(f"resumed: order {change.id} {change.operation_type}")

        # Without a model: a collection's change events as dicts, filtered by a pipeline.
        events = app.collection("events")
        await events.insert_one({"_id": 0})  # the collection exists before the stream
        pipeline = [{"$match": {"operationType": {"$in": ["insert", "update"]}}}]
        async with events.watch(pipeline, full_document="update_lookup", max_await_time=0.2) as raw:
            await events.insert_one({"_id": 1, "kind": "login"})
            event = await anext(raw)
            reported.append(f"{event['operationType']} {event['fullDocument']['kind']}")

        await orders.collection.drop()
        await events.drop()
        return reported


if __name__ == "__main__":
    asyncio.run(main())
