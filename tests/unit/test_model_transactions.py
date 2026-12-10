"""Transactions of models: what registering refuses, before any request, and what their errors carry."""

from __future__ import annotations

import asyncio
import copy
import pickle
from typing import Any

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, field
from bsonic._core import decode, encode
from tests.waiting import fault_taken

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0)
    version: Attr[str] = bsonic.version()

    __slots__ = ("events",)

    @bsonic.before_update
    def updating(self) -> None:
        self.events = [*getattr(self, "events", []), "before_update"]


class Log(bsonic.Model, collection="logs"):
    text: Attr[str] = field(default="")


class Sharded(bsonic.Model, collection="sharded"):
    region: Attr[str]
    version: Attr[str] = bsonic.version()

    shard_key = bsonic.ShardKey("region")


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def loaded(client: bsonic.Client, **values: Any) -> Account:
    """An Account as a repository reads it (bound, with its stored document)."""
    document = {"_id": bsonic.ObjectId(), "owner": "ada", "balance": 10, "version": "v1", **values}
    return client.model(Account)._load(bytes(encode(document)))


def test_registering_sends_nothing_and_runs_no_hooks(client: bsonic.Client) -> None:
    account = loaded(client)
    tx = client.transaction()
    assert tx.update(account, Account.balance.increment(1)) is tx
    assert tx.check(bsonic.ObjectId(), Account.owner == "ada", model=Account).create(Log()) is tx
    assert len(tx) == 3
    assert not hasattr(account, "events")
    assert repr(tx) == "<bsonic.Transaction of 3 writes>"


def test_each_instance_is_written_once(client: bsonic.Client) -> None:
    account = loaded(client)
    tx = client.transaction().update(account, Account.balance.increment(1))
    for register in (tx.save, tx.put, tx.create, tx.delete, tx.check):
        with pytest.raises(ValueError, match="writes this Account instance already"):
            register(account)
    tx.update(account.id, Account.balance.increment(1), model=Account)  # by id: no instance


def test_a_check_and_a_write_of_one_instance_are_refused_with_condition_as_the_way(client: bsonic.Client) -> None:
    # #516: the message suggested combining the changes into one write, which a check has none of.
    account = loaded(client)
    tx = client.transaction().check(account, Account.owner == "ada")
    with pytest.raises(ValueError, match=r"already \(tx\.check\(\)\).*pass the check's condition to it \(condition=\)"):
        tx.update(account, Account.balance.increment(1))
    tx = client.transaction().save(account)
    with pytest.raises(ValueError, match=r"tx\.check\(\): .*already \(tx\.save\(\)\).*that tx\.save\(\) writes"):
        tx.check(account, Account.owner == "ada")
    tx = client.transaction().create(account)
    with pytest.raises(ValueError, match=r"combine the changes into one write"):  # create() takes no condition=
        tx.check(account, Account.owner == "ada")


def test_writes_by_id_need_their_model(client: bsonic.Client) -> None:
    tx = client.transaction()
    with pytest.raises(TypeError, match=r"tx\.update\(\) of an id needs its model"):
        tx.update(bsonic.ObjectId(), Account.balance.increment(1))
    with pytest.raises(TypeError, match=r"tx\.delete\(\) of an id needs its model"):
        tx.delete(bsonic.ObjectId())
    with pytest.raises(TypeError, match="model= takes a model class"):
        tx.check(bsonic.ObjectId(), model=dict)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="got model=Log"):
        tx.update(loaded(client), Account.balance.increment(1), model=Log)
    with pytest.raises(TypeError, match="takes an instance of a model"):
        tx.create("ada")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes its shard key from the instance"):
        tx.check(
            client.model(Sharded)._load(bytes(encode({"_id": bsonic.ObjectId(), "region": "eu", "version": "v"}))),
            region="eu",
        )
    assert len(tx) == 0


def test_actions_and_conditions_are_checked_as_they_are_registered(client: bsonic.Client) -> None:
    tx = client.transaction()
    account = loaded(client)
    with pytest.raises(TypeError):
        tx.update(account, Log.text.set("x"))
    with pytest.raises(TypeError):
        tx.save(account, condition=Log.text == "x")
    with pytest.raises(ValueError, match="condition= is for documents that exist"):
        tx.save(Account(owner="new"), condition=Account.balance > 0)
    with pytest.raises(ValueError, match="needs an action"):
        tx.update(Log(), model=Log)
    assert len(tx) == 0


def test_checks_need_a_versioned_model(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match="Log has no version field; declare one"):
        client.transaction().check(Log())
    with pytest.raises(TypeError, match="Log has no version field"):
        client.transaction().check(1, Log.text == "x", model=Log)


async def test_a_check_replaces_the_version_alone(client: bsonic.Client) -> None:
    account = loaded(client)
    check = client.model(Account)._plan_check(account, Account.owner == "ada", {}, "check")
    assert check.kind == "update"
    assert list(check.update) == ["$set"]
    assert list(check.update["$set"]) == ["version"]
    assert check.update["$set"]["version"] != "v1"
    assert decode(encode(check.filter or {})) == {
        "$and": [{"_id": {"$eq": account.id}, "version": {"$eq": "v1"}}, {"owner": {"$eq": "ada"}}]
    }
    # Once the transaction committed, the instance gets the version: its other fields are as they were.
    account.balance = 99  # an unsaved change stays unsaved
    client.model(Account)._checked(check)
    assert account.version == check.update["$set"]["version"]
    assert account.balance == 99
    assert decode(account._bsonic_raw)["version"] == account.version  # pyrefly: ignore[missing-attribute]
    assert decode(account._bsonic_raw)["balance"] == 10  # pyrefly: ignore[missing-attribute]


def test_options_are_checked_when_the_transaction_is_made(client: bsonic.Client) -> None:
    with pytest.raises(ValueError, match="read_concern is one of"):
        client.transaction(read_concern="available")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="write_concern must be a WriteConcern"):
        client.transaction(write_concern="majority")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout"):
        client.transaction(timeout=-1)
    with pytest.raises(ValueError, match="max_commit_time"):
        client.transaction(max_commit_time=-1)


async def test_an_empty_transaction_sends_nothing(client: bsonic.Client) -> None:
    tx = client.transaction()
    async with tx:
        pass
    assert repr(tx) == "<bsonic.Transaction of 0 writes, done>"
    with pytest.raises(RuntimeError, match="committed already"):
        tx.create(Log())


async def test_a_block_that_raises_sends_nothing(client: bsonic.Client) -> None:
    account = loaded(client)
    tx = client.transaction()

    async def block() -> None:
        async with tx:
            tx.update(account, Account.balance.increment(1))
            raise LookupError

    with pytest.raises(LookupError):
        await block()
    assert len(tx) == 1
    assert not hasattr(account, "events")


def test_cancellation_errors_pickle_and_copy_with_their_reasons() -> None:
    conflict = bsonic.VersionConflictError("stale", expected_version="v1")
    reasons = [
        bsonic.CancellationReason(0, "update Account", "ConditionalCheckFailed", conflict, target="a1"),
        bsonic.CancellationReason(1, "create Log", "None"),
    ]
    error = bsonic.TransactionCanceledError("transaction: aborted", cancellation_reasons=reasons, errors=[conflict])
    assert isinstance(error, bsonic.ServerError)
    assert not error.retryable
    assert [reason.failed for reason in error.cancellation_reasons] == [True, False]
    assert "target" not in repr(reasons[0])
    for twin in (pickle.loads(pickle.dumps(error)), copy.deepcopy(error)):
        assert isinstance(twin, bsonic.TransactionCanceledError)
        assert [(reason.index, reason.operation, reason.code) for reason in twin.cancellation_reasons] == [
            (0, "update Account", "ConditionalCheckFailed"),
            (1, "create Log", "None"),
        ]
        assert twin.cancellation_reasons[0].target == "a1"
        assert isinstance(twin.errors[0], bsonic.VersionConflictError)
        assert twin.errors[0].expected_version == "v1"


def test_writes_by_filter_take_their_model_from_the_paths_and_send_nothing(client: bsonic.Client) -> None:
    tx = client.transaction()
    tx.update_many(Account.owner == "ada", Account.balance.increment(1))
    tx.delete_many(Log.text == "old")
    tx.update_many(bsonic.raw_filter({"owner": "x"}), Account.balance.set(0))  # the actions' paths tell the model
    tx.delete_many(bsonic.raw_filter({}), model=Log)
    assert len(tx) == 4
    assert [step.kind for step in tx._steps] == ["update_many", "delete_many", "update_many", "delete_many"]
    assert [step.model for step in tx._steps] == [Account, Log, Account, Log]
    assert [step.operation for step in tx._steps][:2] == ["update_many Account", "delete_many Log"]
    update, delete = (step.plan for step in tx._steps[:2])
    assert update is not None
    assert delete is not None
    assert update.multi
    request: tuple[Any, ...] = update.request("app", "accounts")
    assert (request[0], request[7]) == ("update", True)  # many
    deletion: tuple[Any, ...] = delete.request("app", "logs")
    assert (deletion[0], deletion[4]) == ("delete", True)


def test_writes_by_filter_refuse_what_they_cannot_place_or_send(client: bsonic.Client) -> None:
    tx = client.transaction()
    with pytest.raises(TypeError, match=r"tx\.delete_many\(\) cannot tell the model of a filter that has no path"):
        tx.delete_many(bsonic.raw_filter({}))
    with pytest.raises(TypeError, match=r"tx\.update_many\(\) cannot tell the model"):
        tx.update_many(bsonic.raw_filter({}), bsonic.raw_update({"$set": {"a": 1}}))
    with pytest.raises(TypeError, match="paths of its filter and actions are of Account, Log models"):
        tx.update_many(Account.owner == "ada", Log.text.set("x"))
    with pytest.raises(TypeError, match="paths of its filter and actions are of Account, Log models"):
        tx.delete_many((Account.owner == "ada") | (Log.text == "x"))
    with pytest.raises(TypeError, match="a path of Account, not of Log"):
        tx.delete_many(Account.owner == "ada", model=Log)
    with pytest.raises(TypeError, match="a path of Log, not of Account"):
        tx.update_many(Account.owner == "ada", Log.text.set("x"), model=Account)
    with pytest.raises(TypeError, match="model= takes a model class"):
        tx.delete_many(Account.owner == "ada", model=dict)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="not a boolean"):
        tx.delete_many(Account.owner == "ada" and Account.balance > 1)
    with pytest.raises(ValueError, match="needs an action"):
        tx.update_many(Log.text == "x")
    with pytest.raises(ValueError, match="without owner, which has no default"):
        tx.update_many(Account.balance == 1, Account.balance.set(2), upsert=True)
    with pytest.raises(TypeError, match="not a pipeline"):
        tx.update_many(Account.owner == "a", bsonic.raw_pipeline([{"$set": {"a": 1}}]), upsert=True)
    assert len(tx) == 0


async def test_writes_by_filter_refuse_a_committed_transaction(client: bsonic.Client) -> None:
    tx = client.transaction()
    await tx.commit()  # nothing registered: nothing sent
    with pytest.raises(RuntimeError, match=r"tx\.update_many\(\): this transaction was committed already"):
        tx.update_many(Log.text == "x", Log.text.set("y"))
    with pytest.raises(RuntimeError, match=r"tx\.delete_many\(\): this transaction was committed already"):
        tx.delete_many(Log.text == "x")


def test_an_upsert_by_filter_in_a_transaction_holds_the_defaults_an_insert_needs(client: bsonic.Client) -> None:
    tx = client.transaction()
    tx.update_many(Account.owner == "ada", Account.balance.increment(5), upsert=True)
    plan = tx._steps[0].plan
    assert plan is not None
    assert plan.upsert
    inserts = plan.update["$setOnInsert"]
    assert "owner" not in inserts  # the filter's equality gives it
    assert "balance" not in inserts  # the update gives it
    assert set(inserts) == {"_id"}


async def test_a_transaction_cancelled_while_its_commit_runs_waits_for_the_commit_before_it_settles() -> None:
    async with bsonic.testing.memory_client() as memory:
        accounts = memory.model(Account)
        account = await accounts.create(Account(owner="a"))
        log = Log(text="opened")
        # The commit is sent and takes a while; the task is cancelled meanwhile, and the core
        # finishes the commit on its own.
        bsonic.testing.inject_fault(memory, commands="commitTransaction", latency=0.5)
        transaction = memory.transaction().update(account, Account.balance.increment(5)).create(log)
        task = asyncio.ensure_future(transaction.commit())
        await fault_taken(memory)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        bsonic.testing.clear_faults(memory)
        for instance, kind in ((account, "update"), (log, "create")):
            unresolved = instance._bsonic_unresolved  # pyright: ignore[reportAttributeAccessIssue]
            assert (unresolved.kind, unresolved.cancelled) == (kind, True)
        # The next write waits for the commit before the read that settles it: applied, once.
        await account.update(Account.balance.increment(1))
        assert account.balance == 6
        await memory.model(Log).create(log)  # found applied: written once
        assert await memory.model(Log).find().count() == 1
