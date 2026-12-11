"""Transactions on replica sets and sharded clusters, and their refusal on a standalone server."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

import bsonic
from tests.integration.conftest import FailPoints

TRANSIENT = "TransientTransactionError"
UNKNOWN = "UnknownTransactionCommitResult"
WRITE_CONCERN_FAILED = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")


@pytest.fixture
async def accounts(collection: bsonic.Collection) -> bsonic.Collection:
    """Two accounts (created before the transactions, as a sharded cluster of MongoDB 7.0 wants)."""
    await collection.insert_many([{"_id": "a", "balance": 100}, {"_id": "b", "balance": 0}])
    return collection


async def balances(accounts: bsonic.Collection) -> dict[str, int]:
    return {account["_id"]: account["balance"] async for account in accounts.find({})}


def transfer(
    accounts: bsonic.Collection, amount: int, runs: list[bsonic.Session] | None = None
) -> Callable[[bsonic.Session], Awaitable[int]]:
    """A transaction's function: moves ``amount`` from account a to b, and returns a's balance."""

    async def transfer(session: bsonic.Session) -> int:
        if runs is not None:
            runs.append(session)
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -amount}}, session=session)
        await accounts.update_one({"_id": "b"}, {"$inc": {"balance": amount}}, session=session)
        source = await accounts.find_one({"_id": "a"}, session=session)
        assert source is not None
        return source["balance"]

    return transfer


@pytest.mark.usefixtures("replicated")
async def test_a_transaction_applies_its_writes_together(client: bsonic.Client, accounts: bsonic.Collection) -> None:
    async def transfer(session: bsonic.Session) -> int:
        assert session.in_transaction
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -30}}, session=session)
        await accounts.insert_one({"_id": "c", "balance": 30}, session=session)
        # Its writes are seen in the transaction, and not outside before the commit.
        assert await accounts.count_documents({}, session=session) == 3
        assert await accounts.find_one({"_id": "c"}) is None
        assert await balances(accounts) == {"a": 100, "b": 0}
        return 70

    assert await client.run_transaction(transfer) == 70
    assert await balances(accounts) == {"a": 70, "b": 0, "c": 30}


@pytest.mark.usefixtures("replicated")
async def test_transactions_read_from_the_primary_whatever_the_clients_read_preference(
    mongodb_uri: str, accounts: bsonic.Collection
) -> None:
    async with bsonic.Client(mongodb_uri, read_preference="secondaryPreferred") as client:
        items = client[accounts.database.name][accounts.name]
        assert await client.run_transaction(transfer(items, 10)) == 90
    assert await balances(accounts) == {"a": 90, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_an_exception_aborts_the_transaction(client: bsonic.Client, accounts: bsonic.Collection) -> None:
    async def fails(session: bsonic.Session) -> None:
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -30}}, session=session)
        raise LookupError("no account c")

    with pytest.raises(LookupError):
        await client.run_transaction(fails)
    assert await balances(accounts) == {"a": 100, "b": 0}


@pytest.mark.usefixtures("replicated")
async def test_an_aborted_transaction_undoes_the_collection_it_created(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    if topology == "sharded":
        pytest.skip("a sharded cluster of MongoDB 7.0 wants collections created before a transaction (see accounts)")
    await database["other"].insert_one({"_id": 0})  # the database exists
    async with client.start_session() as session:
        await session.start_transaction()
        await database["created"].insert_one({"_id": 1}, session=session)
        await session.abort_transaction()
    assert await database.list_collection_names() == ["other"]
    await database["created"].insert_one({"_id": 2})
    assert [document async for document in database["created"].find({})] == [{"_id": 2}]


@pytest.mark.usefixtures("replicated")
async def test_a_collection_a_transaction_creates_is_listed_once_it_commits(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #504: the in-memory MongoDB listed it outside the transaction before the commit (and after an abort).
    if topology == "sharded":
        pytest.skip("a sharded cluster of MongoDB 7.0 wants collections created before a transaction (see accounts)")
    await database["other"].insert_one({"_id": 0})  # the database exists

    async def names(session: bsonic.Session | None = None) -> list[str]:
        if session is None:
            return sorted(await database.list_collection_names())
        listed = await database.command({"listCollections": 1, "nameOnly": True}, session=session)
        return sorted(entry["name"] for entry in listed["cursor"]["firstBatch"])

    for commits in (False, True):
        async with client.start_session() as session:
            # (A server runs create in a transaction of the read concern local only.)
            await session.start_transaction(read_concern="local")
            await database[f"implicit_{commits}"].insert_one({"_id": 1}, session=session)
            await database.command({"create": f"explicit_{commits}"}, session=session)
            await database[f"explicit_{commits}"].insert_one({"_id": 1}, session=session)
            # Not outside the transaction: in the client's own reads, nor in another session's.
            assert await names() == ["other"]
            async with client.start_session() as other:
                assert await names(other) == ["other"]
            if commits:
                await session.commit_transaction()
            else:
                await session.abort_transaction()
    assert await names() == ["explicit_True", "implicit_True", "other"]


@pytest.mark.usefixtures("replicated")
async def test_create_and_create_indexes_run_in_transactions_of_the_read_concern_local_only(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #525: the in-memory MongoDB ran them in a transaction of any read concern (snapshot is bsonic's default).
    if topology == "sharded":
        pytest.skip("a sharded cluster of MongoDB 7.0 wants collections created before a transaction (see accounts)")
    items = database["items"]
    await items.insert_one({"_id": 0})  # the database exists
    commands: list[dict[str, Any]] = [
        {"create": "created"},
        {"create": "items"},  # (refused for the read concern before the collection is found to exist)
        {"createIndexes": "created", "indexes": [{"key": {"a": 1}, "name": "a_1"}]},
    ]
    for level in ("snapshot", "majority"):
        for command in commands:
            name = next(iter(command))
            message = (
                f"Command {name} does not support this transaction's "
                f'{{ readConcern: {{ level: "{level}", provenance: "clientSupplied" }} }} '
                ":: caused by :: read concern not supported"
            )
            async with client.start_session() as session:
                await session.start_transaction(read_concern=level)
                await items.insert_one({"_id": 1}, session=session)
                with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                    await database.command(command, session=session)
                assert (caught.value.code, caught.value.code_name) == (72, "InvalidOptions"), (level, command)
                # The refusal aborts the transaction.
                with pytest.raises(bsonic.CommandError) as caught:
                    await items.insert_one({"_id": 2}, session=session)
                assert caught.value.code == 251  # NoSuchTransaction
    assert await database.list_collection_names() == ["items"]
    assert await items.count_documents({}) == 1
    # The read concern local runs them.
    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        await database.command({"create": "created"}, session=session)
        await session.commit_transaction()
    assert sorted(await database.list_collection_names()) == ["created", "items"]


@pytest.mark.usefixtures("replicated")
async def test_commands_a_transaction_does_not_run_are_refused_and_leave_it_running(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # The in-memory MongoDB ran them in a transaction (a drop at once, outside it) where servers refuse them.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})

    def cannot(name: str) -> str:
        return f"Cannot run '{name}' in a multi-document transaction."

    unsupported = "This command is not supported in transactions"
    nine = await client.server_version() >= (9, 0)
    commands: list[tuple[dict[str, Any], str]] = [
        ({"drop": "items"}, cannot("drop")),
        ({"dropDatabase": 1}, cannot("dropDatabase")),
        ({"collMod": "items"}, cannot("collMod")),
        ({"dropIndexes": "items", "index": "*"}, cannot("dropIndexes")),
        ({"count": "items"}, cannot("count")),
        ({"listCollections": 1}, cannot("listCollections")),
        ({"listIndexes": "items"}, cannot("listIndexes")),
        ({"dbStats": 1}, cannot("dbStats")),
        ({"buildInfo": 1}, cannot("buildInfo") if nine else unsupported),
        ({"ping": 1}, unsupported),
        ({"hello": 1}, unsupported),
    ]
    async with client.start_session() as session:
        await session.start_transaction()
        await items.insert_one({"_id": 1}, session=session)
        for command, message in commands:
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                await database.command(command, session=session)
            assert (caught.value.code, caught.value.code_name) == (263, "OperationNotSupportedInTransaction"), command
        # The transaction goes on: a distinct runs in it.
        reply = await database.command({"distinct": "items", "key": "_id"}, session=session)
        assert sorted(reply["values"]) == [0, 1]
        await session.commit_transaction()
    assert await items.count_documents({}) == 2


@pytest.mark.usefixtures("replicated")
async def test_a_refusal_as_the_first_operation_of_a_transaction_leaves_none_running(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # A refused first operation never starts the transaction (263, which a later one survives) or
    # aborts it (72): either way the next operation finds none.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    refused: list[tuple[dict[str, Any], int]] = [({"drop": "items"}, 263), ({"create": "created"}, 72)]
    for command, code in refused:
        async with client.start_session() as session:
            await session.start_transaction()
            with pytest.raises(bsonic.CommandError) as caught:
                await database.command(command, session=session)
            assert caught.value.code == code, command
            with pytest.raises(bsonic.CommandError) as caught:
                await items.insert_one({"_id": 1}, session=session)
            assert caught.value.code == 251, command  # NoSuchTransaction
    assert await items.count_documents({}) == 1
    assert await database.list_collection_names() == ["items"]


@pytest.mark.usefixtures("replicated")
async def test_transactions_can_be_run_step_by_step(client: bsonic.Client, accounts: bsonic.Collection) -> None:
    async with client.start_session() as session:
        with pytest.raises(bsonic.ValidationError):
            await session.commit_transaction()  # none started
        await session.start_transaction(write_concern=bsonic.WriteConcern(w="majority"), max_commit_time=5)
        assert session.in_transaction
        assert repr(session) == "<bsonic.Session in a transaction>"
        with pytest.raises(bsonic.ValidationError):
            await session.start_transaction()  # one is in progress
        await accounts.update_one({"_id": "a"}, {"$set": {"balance": 1}}, session=session)
        await session.abort_transaction()
        assert not session.in_transaction
        assert await balances(accounts) == {"a": 100, "b": 0}

        await session.start_transaction(read_concern="majority")
        await accounts.update_one({"_id": "a"}, {"$set": {"balance": 2}}, session=session)
        await session.commit_transaction()
        assert await balances(accounts) == {"a": 2, "b": 0}

        # Ending the session aborts the transaction in progress.
        await session.start_transaction()
        await accounts.update_one({"_id": "a"}, {"$set": {"balance": 3}}, session=session)
    assert session.ended
    assert await balances(accounts) == {"a": 2, "b": 0}


@pytest.mark.usefixtures("replicated")
async def test_start_transaction_as_a_context_manager_commits_or_aborts(
    client: bsonic.Client, accounts: bsonic.Collection
) -> None:
    async with client.start_session() as session:
        async with session.start_transaction():  # as PyMongo's: committed when the block ends
            await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -10}}, session=session)
            await accounts.update_one({"_id": "b"}, {"$inc": {"balance": 10}}, session=session)
            assert await balances(accounts) == {"a": 100, "b": 0}  # outside the transaction: not yet
        assert not session.in_transaction
        assert await balances(accounts) == {"a": 90, "b": 10}

        async def fails() -> None:
            async with session.start_transaction(write_concern=bsonic.WriteConcern(w="majority")):
                await accounts.update_one({"_id": "a"}, {"$set": {"balance": 0}}, session=session)
                raise LookupError("aborted: the block raised")

        with pytest.raises(LookupError):
            await fails()
        assert not session.in_transaction
        assert await balances(accounts) == {"a": 90, "b": 10}

        async with await session.start_transaction():  # PyMongo's async API
            await accounts.update_one({"_id": "b"}, {"$set": {"balance": 20}}, session=session)
    assert await balances(accounts) == {"a": 90, "b": 20}


@pytest.mark.usefixtures("replicated")
async def test_write_conflicts_run_the_transaction_again(client: bsonic.Client, accounts: bsonic.Collection) -> None:
    retried = asyncio.Event()
    retries: list[bsonic.Event] = []

    def on_retry(event: bsonic.Event) -> None:
        retries.append(event)
        retried.set()

    client.on("transaction.retry", on_retry)
    runs: list[bsonic.Session] = []
    async with client.start_session() as holder:
        # Another transaction holds a write on account a until it commits.
        await holder.start_transaction()
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -50}}, session=holder)
        conflicting = asyncio.ensure_future(client.run_transaction(transfer(accounts, 10, runs)))
        await asyncio.wait_for(retried.wait(), 10)
        await holder.commit_transaction()
        assert await conflicting == 40
    assert len(runs) >= 2
    assert retries[0].fields["retry"] == "transaction"
    assert retries[0].fields["code_name"] == "WriteConflict"
    assert await balances(accounts) == {"a": 40, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_write_conflicts_until_the_timeout_raise_transaction_conflict(
    client: bsonic.Client, accounts: bsonic.Collection
) -> None:
    async with client.start_session() as holder:
        await holder.start_transaction()
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -50}}, session=holder)
        with pytest.raises(bsonic.TransactionConflictError, match="nothing was applied") as caught:
            await client.run_transaction(transfer(accounts, 10), timeout=0.3)
        await holder.abort_transaction()
    assert caught.value.retryable
    assert caught.value.code_name == "WriteConflict"
    assert TRANSIENT in caught.value.labels
    assert await balances(accounts) == {"a": 100, "b": 0}


@pytest.mark.usefixtures("replicated")
async def test_transient_operation_errors_run_the_transaction_again(
    client: bsonic.Client, accounts: bsonic.Collection, fail_points: FailPoints
) -> None:
    runs: list[bsonic.Session] = []
    async with fail_points.fail(["update"], errorCode=112, errorLabels=[TRANSIENT]):  # WriteConflict
        assert await client.run_transaction(transfer(accounts, 10, runs)) == 90
    assert len(runs) == 2
    assert await balances(accounts) == {"a": 90, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_transient_commit_errors_run_the_transaction_again(
    client: bsonic.Client, accounts: bsonic.Collection, fail_points: FailPoints
) -> None:
    runs: list[bsonic.Session] = []
    async with fail_points.fail(["commitTransaction"], errorCode=251, errorLabels=[TRANSIENT]):  # NoSuchTransaction
        assert await client.run_transaction(transfer(accounts, 10, runs)) == 90
    assert len(runs) == 2
    assert await balances(accounts) == {"a": 90, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_an_unknown_commit_result_is_committed_again_but_never_run_again(
    client: bsonic.Client, accounts: bsonic.Collection, fail_points: FailPoints
) -> None:
    runs: list[bsonic.Session] = []
    retries: list[bsonic.Event] = []
    client.on("transaction.retry", retries.append)
    # The commit is applied, and its reply says it was not acknowledged as asked.
    async with fail_points.fail(["commitTransaction"], writeConcernError=WRITE_CONCERN_FAILED):
        assert await client.run_transaction(transfer(accounts, 10, runs)) == 90
    assert len(runs) == 1
    assert [event.fields["retry"] for event in retries] == ["commit"]
    assert await balances(accounts) == {"a": 90, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_a_commit_outcome_unknown_at_the_timeout_raises_write_outcome_unknown(
    client: bsonic.Client, accounts: bsonic.Collection, fail_points: FailPoints
) -> None:
    runs: list[bsonic.Session] = []
    async with fail_points.fail(["commitTransaction"], times=1000, writeConcernError=WRITE_CONCERN_FAILED):
        with pytest.raises(bsonic.WriteOutcomeUnknownError, match="may have been applied") as caught:
            await client.run_transaction(transfer(accounts, 10, runs), timeout=0.3)
    assert len(runs) == 1
    error = caught.value
    assert not error.retryable
    assert error.code == 64
    assert UNKNOWN in error.labels
    # Here it was applied: the server ran each commit before reporting the write concern error.
    assert await balances(accounts) == {"a": 90, "b": 10}


@pytest.mark.usefixtures("replicated")
async def test_cancelling_aborts_the_transaction(client: bsonic.Client, accounts: bsonic.Collection) -> None:
    updated = asyncio.Event()

    async def waits(session: bsonic.Session) -> None:
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -50}}, session=session)
        updated.set()
        await asyncio.Event().wait()

    task = asyncio.ensure_future(client.run_transaction(waits))
    await asyncio.wait_for(updated.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The aborted transaction holds no write: another one on the same account commits at once.
    assert await client.run_transaction(transfer(accounts, 10), timeout=5) == 90
    assert await balances(accounts) == {"a": 90, "b": 10}


async def test_a_standalone_server_refuses_transactions(
    mongodb_uri: str, app_name: str, collection: bsonic.Collection, topology: str
) -> None:
    if topology != "standalone":
        pytest.skip("a standalone server refuses transactions")
    runs: list[bsonic.Session] = []

    async def inserts(session: bsonic.Session) -> None:
        runs.append(session)
        await collection.insert_one({"_id": 1}, session=session)

    # A client that has not found out what it is connected to: the server refuses the first operation.
    async with bsonic.Client(mongodb_uri, app_name=app_name) as fresh:
        items = fresh[collection.database.name][collection.name]
        with pytest.raises(bsonic.UnsupportedTopologyError) as caught:
            await fresh.run_transaction(lambda session: items.insert_one({"_id": 1}, session=session))
        assert (caught.value.code, caught.value.code_name) == (20, "IllegalOperation")
    # A client that knows: refused when the transaction starts.
    await collection.count_documents({})
    with pytest.raises(bsonic.UnsupportedTopologyError, match="transactions need a replica set") as caught:
        await collection.database.client.run_transaction(inserts)
    assert caught.value.code == 20
    assert not caught.value.retryable
    assert isinstance(caught.value, bsonic.ConfigurationError)
    assert runs == []
    assert await collection.count_documents({}) == 0
