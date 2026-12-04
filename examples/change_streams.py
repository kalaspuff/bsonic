"""Change streams: react to inserts and updates as they happen, and resume after a restart.

Change streams need a replica set or a sharded cluster; on a standalone server this example
shows the error that says so. Run it against a replica set:
``python scripts/mongodb.py run --topology replset -- uv run python examples/change_streams.py``.
"""

from __future__ import annotations

import asyncio
import os

import bsonic


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> list[str] | None:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given.

    Returns what the streams reported, or ``None`` on a standalone server.
    """
    async with client or bsonic.Client(os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")) as db:
        orders = db[database]["orders"]
        await orders.insert_one({"_id": 0, "status": "archived"})  # the collection exists before the stream
        reported: list[str] = []

        # Only new orders and status changes; values from user input go in {"$eq": ...}.
        pipeline = [{"$match": {"operationType": {"$in": ["insert", "update"]}}}]
        stream = orders.watch(pipeline, full_document="update_lookup", max_await_time=0.2)
        try:
            await stream.start()  # changes from now on are reported
        except bsonic.UnsupportedTopologyError as error:
            print(f"no change streams here: {error}")
            await orders.drop()
            return None

        async with stream:
            await orders.insert_one({"_id": 1, "status": "new"})
            await orders.update_one({"_id": 1}, {"$set": {"status": "shipped"}})
            for _ in range(2):
                change = await anext(stream)
                order = change["fullDocument"]
                reported.append(f"{change['operationType']} {order['_id']} {order['status']}")
                print(f"order {order['_id']}: {change['operationType']}, now {order['status']}")
            checkpoint = stream.resume_token  # store it to go on from here after a restart

        # Later (after a restart, say): the changes after the checkpoint, none lost.
        await orders.insert_one({"_id": 2, "status": "new"})
        async with orders.watch(pipeline, resume_after=checkpoint, max_await_time=0.2) as resumed:
            change = await anext(resumed)
            reported.append(f"{change['operationType']} {change['documentKey']['_id']} resumed")
            print(f"resumed: order {change['documentKey']['_id']} {change['operationType']}")

        await orders.drop()
        return reported


if __name__ == "__main__":
    asyncio.run(main())
