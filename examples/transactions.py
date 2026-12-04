"""Transactions: a transfer between accounts, applied together or not at all, and retried.

Transactions need a replica set or a sharded cluster; on a standalone server this example shows
the error that says so. Run it against a replica set:
``python scripts/mongodb.py run --topology replset -- uv run python examples/transactions.py``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable

import bsonic


class InsufficientFundsError(Exception):
    """The source account cannot cover the amount."""


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, int] | None:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given.

    Returns the balances after the transfers, or ``None`` on a standalone server.
    """
    async with client or bsonic.Client(os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")) as db:
        accounts = db[database]["accounts"]
        await accounts.insert_many([{"_id": "ada", "balance": 100}, {"_id": "grace", "balance": 20}])

        def transfer(source: str, target: str, amount: int) -> Callable[[bsonic.Session], Awaitable[int]]:
            # run_transaction() passes the session alone: the other arguments come from here.
            async def run(session: bsonic.Session) -> int:
                # Values from user input go in {"$eq": ...}, so that they are never read as operators.
                found = await accounts.find_one({"_id": {"$eq": source}}, session=session)
                if found is None or found["balance"] < amount:
                    raise InsufficientFundsError(source)  # aborts the transaction, and is raised
                await accounts.update_one({"_id": {"$eq": source}}, {"$inc": {"balance": -amount}}, session=session)
                await accounts.update_one({"_id": {"$eq": target}}, {"$inc": {"balance": amount}}, session=session)
                return found["balance"] - amount

            return run

        try:
            # Retried when MongoDB aborts it (a write conflict, a failover), for up to 120 s.
            left = await db.run_transaction(transfer("ada", "grace", 30))
            print(f"ada has {left} left")
        except bsonic.UnsupportedTopologyError as error:
            print(f"no transactions here: {error}")
            await accounts.drop()
            return None

        try:
            await db.run_transaction(transfer("grace", "ada", 500))
        except InsufficientFundsError as error:
            print(f"refused: {error} cannot cover it; nothing was applied")

        # A session orders operations outside transactions too: its reads see its writes.
        async with db.start_session() as session:
            await accounts.update_one({"_id": "grace"}, {"$set": {"vip": True}}, session=session)
            grace = await accounts.find_one({"_id": "grace"}, session=session)
            print(f"grace is a vip: {grace is not None and grace['vip']}")

        balances = {account["_id"]: account["balance"] async for account in accounts.find({}, sort={"_id": 1})}
        print(f"balances: {balances}")
        await accounts.drop()
        return balances


if __name__ == "__main__":
    asyncio.run(main())
