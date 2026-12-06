"""Cursors and aggregation: read large results in batches, group and count on the server.

Run it: uv run python examples/aggregation.py (it needs no server).
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import bsonic
from bsonic import testing


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> list[dict[str, Any]]:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server."""
    uri = os.environ.get("BSONIC_TEST_URI")
    async with client or (bsonic.Client(uri) if uri else testing.memory_client()) as db:
        orders = db[database]["orders"]
        countries = ["SE", "NO", "DK", "FI"]
        await orders.insert_many(
            {"number": number, "country": countries[number % 4], "total": number % 50} for number in range(1000)
        )

        # A cursor fetches its documents in batches as it is read, decoded in Rust.
        cursor = orders.find({"total": {"$gte": 45}}, sort={"number": 1}, batch_size=100)
        first = await cursor.to_list(3)  # the first three; the rest stay to be read
        print(f"first large orders: {[order['number'] for order in first]}")
        rest = 0
        async for batch in cursor.batches():
            rest += len(batch)
        print(f"and {rest} more")

        # Grouping runs on the server. In expressions, strings that start with $ are field
        # paths: a value from user input goes in {"$literal": ...}.
        label = "$total"  # imagine this came from a request
        pipeline: list[dict[str, Any]] = [
            {"$match": {"total": {"$gt": 0}}},
            {"$group": {"_id": "$country", "orders": {"$sum": 1}, "revenue": {"$sum": "$total"}}},
            {"$set": {"label": {"$literal": label}}},
            {"$sort": {"_id": 1}},
        ]
        totals = await orders.aggregate(pipeline).to_list()
        for row in totals:
            print(f"{row['_id']}: {row['orders']} orders, {row['revenue']} in revenue ({row['label']})")
        await orders.drop()
        return totals


if __name__ == "__main__":
    asyncio.run(main())
