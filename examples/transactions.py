"""Transactions: transfers between accounts, applied together or not at all, and retried.

Transactions need a replica set or a sharded cluster; on a standalone server this example shows
the error that says so. Run it: uv run python examples/transactions.py (the in-memory MongoDB it
uses is a replica set, so it needs no server).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable

import bsonic
from bsonic import Attr, field, testing


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0, ge=0)
    status: Attr[str] = field(default="active")
    version: Attr[str] = bsonic.version()  # checks need one: they replace it


class Transfer(bsonic.Model, collection="transfers"):
    source: Attr[str]
    target: Attr[str]
    amount: Attr[int] = field(gt=0)

    by_source = bsonic.Index("source")


class InsufficientFundsError(Exception):
    """The source account cannot cover the amount."""


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, int] | None:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server.

    Returns the balances after the transfers, or ``None`` on a standalone server.
    """
    uri = os.environ.get("BSONIC_TEST_URI")
    async with client or (
        bsonic.Client(uri, default_database=database) if uri else testing.memory_client(default_database=database)
    ) as app:
        accounts = app.model(Account)
        # Collections are created before transactions write to them (a sharded cluster wants it).
        await app.ensure_indexes(Account, Transfer)
        ada = await accounts.create(Account(owner="ada", balance=100))
        grace = await accounts.create(Account(owner="grace", balance=20))
        bank = await accounts.create(Account(owner="bank"))

        # 1. Writes registered in a block, sent together when it ends. The block runs once:
        #    when MongoDB aborts the transaction (a write conflict), bsonic sends the writes again.
        try:
            async with app.transaction() as tx:
                tx.update(ada, Account.balance.decrement(30), condition=Account.balance >= 30)
                tx.update(grace, Account.balance.increment(30))
                tx.check(bank, Account.status == "active")  # the bank must stay active until the commit
                tx.create(Transfer(source="ada", target="grace", amount=30))
        except bsonic.UnsupportedTopologyError as error:
            print(f"no transactions here: {error}")
            await accounts.collection.drop()
            await app.model(Transfer).collection.drop()
            return None
        print(f"ada has {ada.balance} left")  # the instances hold what the transaction wrote

        # A write that fails cancels the transaction: nothing is applied.
        try:
            async with app.transaction() as tx:
                tx.update(grace, Account.balance.decrement(500), condition=Account.balance >= 500)
                tx.update(ada, Account.balance.increment(500))
        except bsonic.TransactionCanceledError as error:
            failed = [reason for reason in error.cancellation_reasons if reason.failed]
            print(f"refused: {failed[0].operation} ({failed[0].code}); nothing was applied")

        # 2. A function that reads in the transaction and decides: a session goes where a client goes.
        def transfer(source: str, target: str, amount: int) -> Callable[[bsonic.Session], Awaitable[int]]:
            # run_transaction() passes the session alone: the other arguments come from here.
            async def run(session: bsonic.Session) -> int:
                # Values from user input are compared as values, never read as operators.
                found = await Account.find(session, Account.owner == source).first()
                if found is None or found.balance < amount:
                    raise InsufficientFundsError(source)  # aborts the transaction, and is raised
                await found.update(Account.balance.decrement(amount))  # in the transaction too
                to = await Account.find(session, Account.owner == target).first()
                assert to is not None
                await to.update(Account.balance.increment(amount))
                await Transfer.create(session, source=source, target=target, amount=amount)
                return found.balance

            return run

        # Run again when MongoDB aborts it, for up to 120 s: so it must not have other effects.
        left = await app.run_transaction(transfer("grace", "ada", 10))
        print(f"grace has {left} left")
        try:
            await app.run_transaction(transfer("grace", "ada", 500))
        except InsufficientFundsError as error:
            print(f"refused: {error} cannot cover it; nothing was applied")

        transfers = await Transfer.find(app, Transfer.source == "grace").count()
        print(f"grace sent {transfers} transfer")
        balances = {account.owner: account.balance for account in await accounts.find().sort(Account.owner).all()}
        print(f"balances: {balances}")
        await accounts.collection.drop()
        await app.model(Transfer).collection.drop()
        return balances


if __name__ == "__main__":
    asyncio.run(main())
