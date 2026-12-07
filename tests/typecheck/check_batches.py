"""What type checkers infer for batch writers, repositories' batches and their errors (``scripts/check_typing.py``)."""

from __future__ import annotations

from typing import Any, assert_type

import bsonic
from bsonic import Attr, BatchWrite, BatchWriter, BatchWriteResult, FailedWrite, field


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0)
    version: Attr[str] = bsonic.version()


class Cart(bsonic.Model, collection="carts"):
    items: Attr[list[str]] = field(default_factory=list)


async def writers(client: bsonic.Client, account: Account, cart: Cart) -> None:
    batch = client.batch_writer()
    assert_type(batch, BatchWriter)
    assert_type(client.batch_writer(ordered=True, write_concern=bsonic.WriteConcern.majority()), BatchWriter)
    async with client.batch_writer() as writer:
        assert_type(writer, BatchWriter)
        assert_type(writer.create(Cart()), None)
        assert_type(writer.put(cart), None)
        with writer.without_hooks("audit"):
            assert_type(writer.delete(cart), None)
        with writer.without_hooks():
            writer.create(Cart())
        assert_type(writer.save(account, condition=Account.balance >= 0), None)
        assert_type(writer.update(account, Account.balance.decrement(4), condition=Account.owner == "ada"), None)
        assert_type(writer.update(cart, bsonic.raw_pipeline([{"$set": {"items": []}}]), upsert=True), None)
        assert_type(writer.delete(cart), None)
    assert_type(len(batch), int)
    assert_type(await batch.flush(), BatchWriteResult)
    assert_type(batch.result, BatchWriteResult)
    assert_type(batch.ordered, bool)


async def repositories(client: bsonic.Client, account: Account, account_id: bsonic.ObjectId) -> None:
    accounts = client.model(Account)
    assert_type(await accounts.batch_create([Account(owner="ada")]), BatchWriteResult)
    assert_type(await accounts.batch_put((account,), ordered=True), BatchWriteResult)
    assert_type(await accounts.batch_delete([account, account_id]), BatchWriteResult)
    result = await accounts.batch_create([])
    assert_type(result.created + result.replaced + result.updated + result.deleted, int)
    assert_type(result.written, int)
    assert_type(result.found_applied, int)
    assert_type(result + result, BatchWriteResult)


def errors(error: bsonic.BatchWriteError) -> None:
    assert_type(error.failed, tuple[FailedWrite, ...])
    assert_type(error.unsent, tuple[BatchWrite, ...])
    assert_type(error.result, BatchWriteResult)
    assert_type(error.write_concern_error, bsonic.WriteConcernError | None)
    failed = error.failed[0]
    assert_type(failed.error, bsonic.BsonicError)
    assert_type(failed.target, Any)
    assert_type(failed.model, type)
    assert isinstance(failed, BatchWrite)
    if isinstance(failed.error, bsonic.WriteOutcomeUnknownError):
        assert_type(failed.error.document, Any)  # the model's instance as stored, or None


async def refused(client: bsonic.Client, account: Account) -> None:
    batch = client.batch_writer()
    batch.create("ada")  # type: ignore[arg-type]
    batch.update(account, Account.balance.decrement(1), upsert="yes")  # type: ignore[arg-type]
    client.batch_writer(ordered=1)  # type: ignore[arg-type]
    batch.without_hooks(1)  # type: ignore[arg-type]
    client.batch_writer(write_concern="majority")  # type: ignore[arg-type]
    accounts = client.model(Account)
    await accounts.batch_create([Cart()])  # type: ignore[list-item]
    await accounts.batch_put(account)  # type: ignore[arg-type]
