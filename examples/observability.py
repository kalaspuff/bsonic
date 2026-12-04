"""Observability: event hooks, logging and metrics.

Run against a local server: uv run python examples/observability.py
"""

from __future__ import annotations

import asyncio
import logging
import os

import bsonic


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, int]:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given."""
    uri = os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")
    db = client or bsonic.Client(
        uri,
        app_name="observability-example",
        slow_operation_threshold=0.5,  # operations slower than this emit operation.slow
        logging=bsonic.LoggingConfig(levels={"server.*": "debug"}),  # topology changes at DEBUG
    )
    slow: list[bsonic.Event] = []

    @db.on("operation.slow")
    def remember(event: bsonic.Event) -> None:  # hooks may be async too
        slow.append(event)

    async with db:
        notes = db[database]["notes"]
        await notes.insert_many([{"n": n} for n in range(250)])
        await notes.find({}, batch_size=100).to_list()
        await notes.drop()

        metrics = db.metrics()
        calls = {name: operation.calls for name, operation in metrics.operations.items()}
        for name, operation in sorted(metrics.operations.items()):
            print(f"{name}: {operation.calls} calls, {operation.average_latency * 1000:.2f} ms on average")
        print(f"slow operations: {len(slow)}")
        return calls


if __name__ == "__main__":
    # Events are logged to the bsonic.<category> loggers (bsonic.operation, bsonic.server, ...).
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    asyncio.run(main())
