"""Tests without a server: bsonic's in-memory MongoDB, faults the client retries, and expiry.

Run it: uv run python examples/testing.py (it needs no server). In a test suite, the pytest plugin
(`bsonic.testing.pytest`) makes the client of each test: see docs/guides/testing.md.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import bsonic
from bsonic import Attr, field, testing


class Account(bsonic.Model, collection="accounts"):
    email: Attr[str] = field(unique=True)
    balance: Attr[int] = field(default=0, ge=0)
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, Any]:
    """Runs on an in-memory MongoDB of its own, since faults need one (``client`` is not used)."""
    del client
    store = testing.MemoryStore(server_version="8.0")  # as MongoDB 8.0, a replica set of one member
    async with testing.memory_client(store=store, default_database=database) as app:
        accounts = app.model(Account)
        await app.ensure_indexes(Account)
        ada = await accounts.create(Account(email="ada@example.com", balance=10))

        # The unique index refuses a second account with the email, as a server does.
        taken = None
        try:
            await accounts.create(Account(email="ada@example.com"))
        except bsonic.UniqueConstraintError as error:
            taken = error.field

        # A failover in the middle of a write: the client retries it once, as against a server.
        testing.inject_fault(app, commands="findAndModify", error="not_primary")
        await ada.increment(Account.balance, 5)

        # A write whose answer was lost: the retry gets its outcome, and it is not applied twice.
        testing.inject_fault(app, commands="findAndModify", lose_response=True)
        await ada.increment(Account.balance, 5)

        # Without retries, the application cannot tell whether such a write was applied.
        unknown = False
        async with testing.memory_client(store=store, default_database=database, retry_writes=False) as once:
            testing.inject_fault(once, commands="update", lose_response=True)
            try:
                await once.model(Account).update(ada.id, Account.balance.increment(5), returning=False)
            except bsonic.WriteOutcomeUnknownError:
                unknown = True  # it was applied: read the account again before trying anew

        # MongoDB deletes expired documents every 60 seconds; the in-memory one when told to.
        yesterday = datetime.now(UTC) - timedelta(days=1)
        await accounts.create(Account(email="old@example.com", expires_at=yesterday))
        expired = testing.purge_expired(app)

        # What a piece of code costs: here, one read.
        with bsonic.collect() as usage:
            stored = await accounts.get_or_raise(ada.id)
        return {
            "taken": taken,
            "balance": stored.balance,
            "unknown": unknown,
            "expired": expired,
            "calls": usage.calls,
            "accounts": await accounts.find().count(),
        }


if __name__ == "__main__":
    print(asyncio.run(main()))
