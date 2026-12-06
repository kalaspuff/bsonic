"""Read preference, read concern and write concern: where each is set, and reading your own writes.

Orders are written with write concern "majority", and reports read them from secondaries; a
causally consistent session reads its own writes there too. On a standalone server the same code
runs (it serves every read preference). Run it: uv run python examples/read_preference_and_concerns.py
(it needs no server).
"""

from __future__ import annotations

import asyncio
import os

import bsonic
from bsonic import testing


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, object]:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server.

    Returns what was read, and the settings that applied.
    """
    uri = os.environ.get("BSONIC_TEST_URI")
    async with client or (bsonic.Client(uri) if uri else testing.memory_client()) as db:
        # The database's settings, which its collections take: durable writes, durable reads.
        app = db.database(database, read_concern="majority", write_concern=bsonic.WriteConcern.majority(timeout=5))
        orders = app["orders"]
        # Reports may come from a secondary, at most two minutes behind the primary.
        reports = orders.with_options(read_preference=bsonic.ReadPreference.secondary_preferred(max_staleness=120))

        await orders.insert_one({"_id": 1, "total": 30})
        async with db.start_session() as session:
            # In a causally consistent session, the read sees the update, whichever member serves it.
            await orders.update_one({"_id": 1}, {"$set": {"total": 35}}, session=session)
            order = await reports.find_one({"_id": 1}, session=session)
        # A call's own setting: this count comes from the primary.
        count = await reports.count_documents({}, read_preference="primary")
        print(f"order 1: {order}, {count} order(s)")

        applied = {
            "read_preference": reports.read_preference.mode if reports.read_preference else None,
            "read_concern": reports.read_concern,
            "write_concern": reports.write_concern.w if reports.write_concern else None,
        }
        await orders.drop()
        return {"total": order["total"] if order else None, "count": count, **applied}


if __name__ == "__main__":
    asyncio.run(main())
