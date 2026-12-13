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
async def test_commands_refused_as_they_parse_never_start_a_transaction_and_leave_one_running(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #583, #588: the in-memory MongoDB refused an unknown option of create as unsupported, and
    # getParameter on another database than admin in a 7.0 transaction with 263.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    seven = await client.server_version() < (8, 0)
    parameter = {"getParameter": 1, "featureCompatibilityVersion": 1}
    renamed = {"renameCollection": f"{database.name}.items", "to": f"{database.name}.other"}
    refused: list[tuple[dict[str, Any], int, str]] = [
        ({"create": "created", "bogus": 1}, 40415, "BSON field 'create.bogus' is an unknown field."),
        (
            {"create": "created", "writeConcern": {"w": 1}, "bogus": 1},
            40415,
            "BSON field 'create.bogus' is an unknown field.",
        ),
        # MongoDB 7.0 checks the database first, 8.0 what a transaction does not run.
        (
            parameter,
            13 if seven else 263,
            "getParameter may only be run against the admin database."
            if seven
            else "Cannot run 'getParameter' in a multi-document transaction.",
        ),
    ]
    if seven:
        refused.append((renamed, 13, "renameCollection may only be run against the admin database."))
    for command, code, message in refused:
        # The first command: the transaction never starts.
        async with client.start_session() as session:
            await session.start_transaction()
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                await database.command(command, session=session)
            assert caught.value.code == code, command
            with pytest.raises(bsonic.CommandError) as caught:
                await items.insert_one({"x": 1}, session=session)
            assert caught.value.code == 251, command  # NoSuchTransaction
        # A later one: the transaction goes on.
        async with client.start_session() as session:
            await session.start_transaction()
            await items.insert_one({"x": 2}, session=session)
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                await database.command(command, session=session)
            assert caught.value.code == code, command
            await items.insert_one({"x": 3}, session=session)
            await session.commit_transaction()
    assert await items.count_documents({}) == 1 + 2 * len(refused)
    assert await database.list_collection_names() == ["items"]


@pytest.mark.usefixtures("replicated")
async def test_a_collectionless_list_catalog_outside_the_admin_database_is_refused_and_aborts_the_transaction(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #588: the in-memory MongoDB refused it with 263, as a $listCatalog of a collection.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    message = "Collectionless $listCatalog must be run against the 'admin' database with {aggregate: 1}"
    for pipeline in ([{"$listCatalog": {}}], [{"$match": {}}, {"$listCatalog": {}}]):
        raw = {"aggregate": 1, "pipeline": pipeline, "cursor": {}}
        with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
            await database.command(raw)
        assert caught.value.code == 73
        for first in (True, False):
            async with client.start_session() as session:
                await session.start_transaction()
                if not first:
                    await items.insert_one({"x": 0}, session=session)
                await _refused_and_aborted(items, session, database.command(raw, session=session), 73, message)
        # In a transaction that was aborted, the transaction answers first.
        async with client.start_session() as session:
            await session.start_transaction()
            with pytest.raises(bsonic.CommandError):
                await items.aggregate([{"$listCatalog": {}}], session=session).to_list()
            with pytest.raises(bsonic.CommandError) as caught:
                await database.command(raw, session=session)
            assert caught.value.code == 251
    assert await items.count_documents({}) == 1


async def _refused_and_aborted(
    items: bsonic.Collection, session: bsonic.Session, run: Awaitable[Any], code: int, message: str
) -> None:
    """``run`` is refused with ``code`` and ``message``, and the transaction aborted (251 next)."""
    with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
        await run
    assert caught.value.code == code, message
    with pytest.raises(bsonic.CommandError) as next_one:
        await items.insert_one({"x": 1}, session=session)
    assert next_one.value.code == 251  # NoSuchTransaction


@pytest.mark.usefixtures("replicated")
async def test_create_in_a_transaction_refuses_what_exists_views_and_time_series_and_aborts_it(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #552: the in-memory MongoDB took a create of an existing collection (48 on servers), and of
    # views and time series collections (263), and kept the transaction going.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    await database.command({"create": "view", "viewOn": "items", "pipeline": []})
    await database.command({"create": "series", "timeseries": {"timeField": "t"}})
    nine = await client.server_version() >= (9, 0)
    name = database.name
    cases: list[tuple[list[dict[str, Any]], int, str]] = [
        ([{"create": "items"}], 48, f"Collection {name}.items already exists."),
        ([{"create": "fresh"}, {"create": "fresh"}], 48, f"Collection {name}.fresh already exists."),
        ([{"create": "view"}], 48, f"A view already exists. NS: {name}.view"),
        ([{"create": "series"}], 48, f"A timeseries collection already exists. NS: {name}.series"),
        (
            [{"create": "v2", "viewOn": "items", "pipeline": []}],
            263,
            "Cannot create a view in a multi-document transaction.",
        ),
        (
            [{"create": "items", "viewOn": "x", "pipeline": []}],
            263,
            "Cannot create a view in a multi-document transaction.",
        ),
        (
            [{"create": "s2", "timeseries": {"timeField": "t"}}],
            263,
            "Cannot create a time-series collection in a multi-document transaction.",
        ),
    ]
    if nine:
        # 9.0 finds an existing collection before it refuses a view in a transaction, and keeps
        # time series collections as collections of their own.
        cases[3] = (cases[3][0], 48, f"Collection {name}.series already exists.")
        cases[5] = (cases[5][0], 48, f"Collection {name}.items already exists.")
    for first in (True, False):
        for commands, code, message in cases:
            *before, refused = commands
            async with client.start_session() as session:
                await session.start_transaction(read_concern="local")
                if not first:
                    await items.insert_one({"x": 0}, session=session)
                for command in before:
                    await database.command(command, session=session)
                await _refused_and_aborted(items, session, database.command(refused, session=session), code, message)
    names = await database.list_collection_names()
    assert sorted(name for name in names if not name.startswith("system.")) == ["items", "series", "view"]
    assert await items.count_documents({}) == 1


@pytest.mark.usefixtures("replicated")
async def test_more_commands_a_transaction_does_not_run_are_refused_and_leave_it_running(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #552: the in-memory MongoDB refused these as unsupported, with no code.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    admin = client["admin"]
    seven = await client.server_version() < (8, 0)

    def cannot(name: str) -> str:
        return f"Cannot run '{name}' in a multi-document transaction."

    unsupported = "This command is not supported in transactions"
    commands: list[tuple[bsonic.Database, dict[str, Any], str]] = [
        (database, {"explain": {"find": "items"}}, cannot("explain")),
        (
            admin,
            {"renameCollection": f"{database.name}.items", "to": f"{database.name}.other"},
            cannot("renameCollection"),
        ),
        (database, {"validate": "items"}, cannot("validate")),
        (database, {"collStats": "items"}, cannot("collStats")),
        (admin, {"listDatabases": 1}, cannot("listDatabases")),
        (admin, {"endSessions": []}, cannot("endSessions")),
        (admin, {"serverStatus": 1}, cannot("serverStatus")),
        (database, {"dataSize": f"{database.name}.items"}, cannot("dataSize")),
        (database, {"dbHash": 1}, cannot("dbHash")),
        (admin, {"configureFailPoint": "failCommand", "mode": "off"}, unsupported),
        (admin, {"connectionStatus": 1}, unsupported),
        (admin, {"listCommands": 1}, unsupported),
    ]
    async with client.start_session() as session:
        await session.start_transaction()
        await items.insert_one({"_id": 1}, session=session)
        for target, command, message in commands:
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                await target.command(command, session=session)
            assert (caught.value.code, caught.value.code_name) == (263, "OperationNotSupportedInTransaction"), command
        # MongoDB 7.0 takes renameCollection on the admin database only, which it checks first.
        renamed = {"renameCollection": f"{database.name}.items", "to": f"{database.name}.other"}
        with pytest.raises(bsonic.CommandError) as caught:
            await database.command(renamed, session=session)
        assert caught.value.code == (13 if seven else 263)
        await session.commit_transaction()
    assert await items.count_documents({}) == 2


@pytest.mark.usefixtures("replicated")
async def test_aggregations_a_transaction_does_not_run_are_refused_and_abort_it(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #552: the in-memory MongoDB refused them as unsupported, with no code, and kept the transaction going.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    admin = client["admin"]

    def not_permitted(stage: str) -> str:
        return (
            "Operation not permitted in transaction :: caused by :: Aggregation stage "
            f"{stage} cannot run within a multi-document transaction."
        )

    def statistics(stage: str) -> str:
        return f"Stage not supported inside of a multi-document transaction: {stage}"

    lookup_out = {"$lookup": {"from": "items", "pipeline": [{"$out": "o"}], "as": "x"}}
    lookup_stats = {"$lookup": {"from": "items", "pipeline": [{"$collStats": {}}], "as": "x"}}
    pipelines: list[tuple[list[dict[str, Any]], str]] = [
        ([{"$out": "o"}], "$out cannot be used in a transaction"),
        ([{"$merge": {"into": "o"}}], "$merge cannot be used in a transaction"),
        ([{"$out": "o"}, {"$match": {}}], "$out cannot be used in a transaction"),
        ([lookup_out], "$out cannot be used in a transaction"),
        ([{"$facet": {"a": [{"$out": "o"}]}}], "$out cannot be used in a transaction"),
        ([{"$collStats": {"count": {}}}], statistics("$collStats")),
        ([{"$indexStats": {}}], statistics("$indexStats")),
        ([{"$collStats": {}}, {"$out": "o"}], "$out cannot be used in a transaction"),
        ([lookup_stats], statistics("$collStats")),
        ([{"$listLocalSessions": {}}], not_permitted("$listLocalSessions")),
        ([{"$changeStream": {}}], not_permitted("$changeStream")),
        ([{"$merge": {"into": "o"}}, {"$currentOp": {}}], not_permitted("$currentOp")),
    ]
    for pipeline, message in pipelines:
        async with client.start_session() as session:
            await session.start_transaction()
            await items.insert_one({"x": 0}, session=session)
            await _refused_and_aborted(
                items, session, items.aggregate(pipeline, session=session).to_list(), 263, message
            )
    # The aggregate command too, and as a transaction's first operation.
    raw = {"aggregate": 1, "pipeline": [{"$currentOp": {}}], "cursor": {}}
    async with client.start_session() as session:
        await session.start_transaction()
        await _refused_and_aborted(
            items, session, admin.command(raw, session=session), 263, not_permitted("$currentOp")
        )
    # A pipeline that does not parse is refused as it parses, and the transaction goes on.
    async with client.start_session() as session:
        await session.start_transaction()
        await items.insert_one({"x": 1}, session=session)
        with pytest.raises(bsonic.CommandError) as caught:
            await items.aggregate([{"$nope": {}}, {"$out": "o"}], session=session).to_list()
        assert caught.value.code == 40324
        await session.commit_transaction()
    assert sorted(await database.list_collection_names()) == ["items"]
    assert await items.count_documents({}) == 2


@pytest.mark.usefixtures("replicated")
async def test_create_indexes_runs_in_a_transaction_on_the_collections_it_creates(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # #552: the in-memory MongoDB refused createIndexes as unsupported, where servers run it on a
    # collection the transaction creates and refuse it (263, aborting) on others.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    await database.command({"create": "empty"})
    name = database.name
    by_a = {"key": {"a": 1}, "name": "a_1", "unique": True}

    def create(collection: str, *indexes: dict[str, Any]) -> dict[str, Any]:
        return {"createIndexes": collection, "indexes": list(indexes)}

    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        # A collection it creates (by the command, or before), which then holds the index.
        reply = await database.command(create("fresh", by_a), session=session)
        assert (reply["numIndexesBefore"], reply["numIndexesAfter"], reply["createdCollectionAutomatically"]) == (
            1,
            2,
            True,
        )
        await database.command({"create": "made"}, session=session)
        reply = await database.command(create("made", by_a, {"key": {"b": 1}, "name": "b_1"}), session=session)
        assert (reply["numIndexesAfter"], reply["createdCollectionAutomatically"]) == (3, True)
        reply = await database.command(create("made", by_a), session=session)
        assert reply["note"] == "all indexes already exist"
        await database["fresh"].insert_one({"a": 1}, session=session)
        with pytest.raises(bsonic.DuplicateKeyError):
            await database["fresh"].insert_one({"a": 1}, session=session)
    # That duplicate aborted the transaction, and its collections went with it.
    assert sorted(await database.list_collection_names()) == ["empty", "items"]

    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        await database.command(create("fresh", by_a), session=session)
        await database["fresh"].insert_one({"a": 1}, session=session)
        await session.commit_transaction()
    names = [index["name"] for index in await database["fresh"].list_indexes()]
    assert names == ["_id_", "a_1"]

    # A collection that existed before, empty or not, unless every index exists; one the
    # transaction created and wrote to.
    refusals: list[tuple[list[dict[str, Any]], str]] = [
        ([create("items", by_a)], f"Cannot create new indexes on existing collection {name}.items"),
        ([create("empty", by_a)], f"Cannot create new indexes on existing collection {name}.empty"),
        (
            [create("items", {"key": {"_id": 1}, "name": "_id_"}, by_a)],
            f"Cannot create new indexes on existing collection {name}.items",
        ),
        (
            [{"insert": "new", "documents": [{"_id": 1}]}, create("new", by_a)],
            "Cannot create new indexes on non-empty collection",
        ),
    ]
    for commands, message in refusals:
        *before, refused = commands
        async with client.start_session() as session:
            await session.start_transaction(read_concern="local")
            for command in before:
                if "insert" in command:
                    await database[command["insert"]].insert_many(command["documents"], session=session)
                else:
                    await database.command(command, session=session)
            await _refused_and_aborted(items, session, database.command(refused, session=session), 263, message)
    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        reply = await database.command(create("items", {"key": {"_id": 1}, "name": "_id_"}), session=session)
        assert reply["note"] == "all indexes already exist"
        await session.commit_transaction()
    assert sorted(await database.list_collection_names()) == ["empty", "fresh", "items"]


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


@pytest.mark.usefixtures("replicated")
async def test_concerns_and_cursors_of_commands_in_a_transaction_are_refused_as_on_a_server(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # The in-memory MongoDB ran a command's own read concern in a transaction (which the driver
    # refuses) and its write concern (which servers refuse), ran killCursors with a session, and
    # kept a transaction going after a getMore of a cursor that does not exist.
    if topology == "sharded":
        pytest.skip("probed on replica sets")
    items = database["items"]
    await items.insert_one({"_id": 0})
    no_concern = "Command does not support writeConcern"
    not_allowed = "writeConcern is not allowed within a multi-statement transaction"
    concern = {"w": 1}
    refused: list[tuple[dict[str, Any], int, str]] = [
        ({"distinct": "items", "key": "_id", "writeConcern": concern}, 72, no_concern),
        # Before the collection that exists (48).
        ({"create": "items", "writeConcern": concern}, 72, not_allowed),
        # Before the indexes of a collection the transaction did not create (263).
        (
            {"createIndexes": "items", "indexes": [{"key": {"a": 1}, "name": "a_1"}], "writeConcern": concern},
            72,
            not_allowed,
        ),
        # After what a transaction does not run.
        ({"drop": "items", "writeConcern": concern}, 263, "Cannot run 'drop' in a multi-document transaction."),
    ]
    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        await items.insert_one({"_id": 1}, session=session)
        with pytest.raises(bsonic.ValidationError, match="Cannot set read concern after starting a transaction"):
            await database.command(
                {"distinct": "items", "key": "_id", "readConcern": {"level": "local"}}, session=session
            )
        for command, code, message in refused:
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
                await database.command(command, session=session)
            assert caught.value.code == code, command
        with pytest.raises(bsonic.ValidationError, match="killCursors does not support sessions"):
            await database.command({"killCursors": "items", "cursors": []}, session=session)
        await session.commit_transaction()
    assert await items.count_documents({}) == 2
    # As the transaction's first command: a server's refusal of the write concern never starts the
    # transaction, whose later commands fail with 251, and a getMore that fails aborts it.
    first: list[tuple[dict[str, Any], int, str]] = [
        *refused[:2],
        ({"getMore": 2**40, "collection": "items"}, 43, f"cursor id {2**40} not found"),
    ]
    for command, code, message in first:
        async with client.start_session() as session:
            await session.start_transaction(read_concern="local")
            await _refused_and_aborted(items, session, database.command(command, session=session), code, message)
    # A getMore in a transaction that was aborted answers for the transaction first.
    get_more = {"getMore": 2**40, "collection": "items"}
    async with client.start_session() as session:
        await session.start_transaction(read_concern="local")
        await items.insert_one({"x": 0}, session=session)
        with pytest.raises(bsonic.CommandError) as caught:
            await database.command({"create": "items"}, session=session)
        assert caught.value.code == 48
        with pytest.raises(bsonic.CommandError) as caught:
            await database.command(get_more, session=session)
        assert caught.value.code == 251  # NoSuchTransaction
    # The driver refuses a read concern before anything else: the transaction starts with the next
    # command. It refuses killCursors with a session once it has counted the transaction as started,
    # which the server never started.
    async with client.start_session() as session:
        await session.start_transaction()
        with pytest.raises(bsonic.ValidationError, match="Cannot set read concern after starting a transaction"):
            await database.command({"find": "items", "readConcern": {"level": "local"}}, session=session)
        await items.insert_one({"_id": 2}, session=session)
        await session.commit_transaction()
    assert await items.count_documents({}) == 3
    async with client.start_session() as session:
        await session.start_transaction()
        with pytest.raises(bsonic.ValidationError, match="killCursors does not support sessions"):
            await database.command({"killCursors": "items", "cursors": []}, session=session)
        with pytest.raises(bsonic.CommandError) as caught:
            await items.insert_one({"_id": 3}, session=session)
        assert caught.value.code == 251  # NoSuchTransaction
