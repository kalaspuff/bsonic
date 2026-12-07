"""What type checkers infer for model transactions and sessions in place of clients (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, assert_type

import bsonic
from bsonic import Attr, CancellationReason, Transaction, field


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0)
    version: Attr[str] = bsonic.version()


class Log(bsonic.Model, collection="logs"):
    text: Attr[str] = field(default="")


async def transactions(client: bsonic.Client, account: Account, account_id: bsonic.ObjectId) -> None:
    tx = client.transaction()
    assert_type(tx, Transaction)
    assert_type(client.transaction(timeout=timedelta(seconds=30), read_concern="majority"), Transaction)
    assert_type(client.transaction(write_concern=bsonic.WriteConcern.majority(), max_commit_time=5), Transaction)
    async with client.transaction() as block:
        assert_type(block, Transaction)
        assert_type(block.create(Log(text="a")), Transaction)
        assert_type(block.put(Log()), Transaction)
        with block.without_hooks("audit"):
            assert_type(block.create(Log()), Transaction)
        with block.without_hooks():
            block.save(account)
        assert_type(block.save(account, condition=Account.balance >= 0), Transaction)
        assert_type(block.update(account, Account.balance.decrement(4), condition=Account.balance >= 4), Transaction)
        assert_type(block.update(account_id, Account.balance.increment(4), model=Account, upsert=True), Transaction)
        assert_type(block.delete(account_id, model=Account, condition=Account.balance == 0), Transaction)
        assert_type(block.check(account, Account.owner == "ada"), Transaction)
        assert_type(block.check(account_id, model=Account), Transaction)
        assert_type(block.update_many(Account.owner == "ada", Account.balance.increment(1), upsert=True), Transaction)
        assert_type(block.update_many(bsonic.raw_filter({}), Account.balance.set(0), model=Account), Transaction)
        assert_type(block.delete_many(Log.text == "old"), Transaction)
        assert_type(block.delete_many(bsonic.raw_filter({}), model=Log), Transaction)
    assert_type(tx.update(account, Account.balance.increment(1)).check(account).create(Log()), Transaction)
    assert_type(len(tx), int)
    assert_type(await tx.commit(), None)


def errors(error: bsonic.TransactionCanceledError) -> None:
    assert_type(error.cancellation_reasons, tuple[CancellationReason, ...])
    assert_type(error.errors, tuple[bsonic.BsonicError, ...])
    assert isinstance(error, bsonic.ServerError)
    reason = error.cancellation_reasons[0]
    assert_type(reason.index, int)
    assert_type(reason.operation, str)
    assert_type(reason.code, str)
    assert_type(reason.error, bsonic.BsonicError | None)
    assert_type(reason.failed, bool)
    assert_type(reason.target, Any)


async def sessions(client: bsonic.Client, account_id: bsonic.ObjectId) -> None:
    async def transfer(session: bsonic.Session) -> Account:
        read = await Account.get(session, account_id)
        assert_type(read, Account | None)
        assert read is not None
        assert_type(await read.update(Account.balance.decrement(1)), Account)
        assert_type(session.model(Account), bsonic.Repository[Account])
        assert_type(await session.model(Account).update(account_id, Account.balance.increment(1)), Account)
        assert_type(await Account.find(session, Account.balance > 0).all(), list[Account])
        assert_type(await Log.create(session, text="moved"), Log)
        assert_type(bsonic.Repository(session, Account), bsonic.Repository[Account])
        return read

    assert_type(await client.run_transaction(transfer), Account)


async def refused(client: bsonic.Client, account: Account) -> None:
    tx = client.transaction()
    tx.create("ada")  # type: ignore[arg-type]
    tx.update(account, Account.balance.decrement(1), upsert="yes")  # type: ignore[arg-type]
    tx.delete(account, model="Account")  # type: ignore[arg-type]
    client.transaction(read_concern="available")  # type: ignore[arg-type]
    client.transaction(timeout="soon")  # type: ignore[arg-type]
    client.transaction(write_concern="majority")  # type: ignore[arg-type]
