"""What type checkers infer for the package's public names (``scripts/check_typing.py``).

Each ``assert_type`` must hold for pyright, mypy, pyrefly and ty, and each line marked
``# type: ignore[<mypy's code>]`` must be refused by all four.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from datetime import timedelta
from typing import Any, Literal, assert_type

import bsonic
from bsonic import Client, Collection, Cursor, Database, Index, Session, WriteConcern

assert_type(bsonic.__version__, str)
version: int = bsonic.__version__  # type: ignore[assignment]


async def client_api(client: Client) -> None:
    assert_type(await client.ping(), None)
    assert_type(client["app"], Database)
    assert_type(client.database("app"), Database)
    assert_type(await client.list_database_names(), list[str])
    assert_type(client.metrics(), bsonic.MetricsSnapshot)
    assert_type(client.metrics().operations["find"].calls, int)
    assert_type(client.closed, bool)
    async with client as entered:
        assert_type(entered, Client)
    await client.ping(1)  # type: ignore[call-arg]
    strict = Client(unsaved_refs="raise")
    assert_type(strict.unsaved_refs, Literal["raise", "warn"] | None)
    Client(unsaved_refs="always")  # type: ignore[arg-type]
    assert_type(bsonic.UnsavedRefWarning("x"), bsonic.UnsavedRefWarning)
    server = await client.server_version()
    assert_type(server, bsonic.ServerVersion)
    assert_type(server.major, int)
    assert_type(server >= (8, 0), bool)
    server.major = 9  # type: ignore[misc]


def settings() -> None:
    Client("mongodb://localhost", timeout=timedelta(seconds=2), read_preference="nearest")
    Client(write_concern=WriteConcern.majority(timeout=5), compressors=["zlib"])
    Client(timeout="2")  # type: ignore[arg-type]
    Client(read_preference="secondaries")  # type: ignore[arg-type]
    Client(compressors=["zstd"])  # type: ignore[list-item]
    WriteConcern(w=1.5)  # type: ignore[arg-type]


async def read_preference_and_concerns(client: Client, users: Collection, session: Session) -> None:
    nearby = bsonic.ReadPreference.secondary(tags=[{"region": "eu"}, {}], max_staleness=timedelta(minutes=2))
    assert_type(nearby, bsonic.ReadPreference)
    assert_type(nearby.mode, bsonic.ReadPreferenceMode)
    Client(read_preference=nearby, read_concern="majority")
    reports = client.database("app", read_preference="secondaryPreferred", read_concern="majority")
    assert_type(reports.with_options(write_concern=WriteConcern(w=2)), Database)
    assert_type(reports.collection("users", read_preference=nearby), Collection)
    assert_type(users.with_options(read_concern="local"), Collection)
    assert_type(users.read_preference, bsonic.ReadPreference | None)
    assert_type(users.read_concern, bsonic.ReadConcern | None)
    assert_type(users.write_concern, WriteConcern | None)
    assert_type(await users.find_one({}, read_preference=nearby, read_concern="majority"), dict[str, Any] | None)
    assert_type(users.find({}, read_preference="nearest", session=session), Cursor)
    assert_type(users.aggregate([], read_concern="majority", write_concern=WriteConcern.majority()), Cursor)
    assert_type(await users.insert_one({}, write_concern=WriteConcern(w=1)), bsonic.InsertOneResult)
    assert_type(await users.count_documents({}, read_preference=bsonic.ReadPreference.nearest()), int)
    bsonic.ReadPreference("secondaries")  # type: ignore[arg-type]
    bsonic.ReadPreference.primary(max_staleness=90)  # type: ignore[call-arg]
    users.with_options(read_concern="strong")  # type: ignore[arg-type]
    users.find({}, write_concern=WriteConcern(w=1))  # type: ignore[call-arg]
    await users.insert_one({}, write_concern="majority")  # type: ignore[arg-type]
    await users.find_one({}, read_preference="any")  # type: ignore[arg-type]
    nearby.mode = "primary"  # type: ignore[misc]


async def database_api(database: Database) -> None:
    assert_type(database["users"], Collection)
    assert_type(await database.command({"ping": 1}), dict[str, Any])
    assert_type(await database.list_collection_names(), list[str])


async def collection_api(users: Collection) -> None:
    assert_type(await users.insert_one({"name": "Ada"}), bsonic.InsertOneResult)
    assert_type((await users.insert_many([{"n": 1}])).inserted_ids, tuple[Any, ...])
    assert_type(await users.find_one({"name": "Ada"}), dict[str, Any] | None)
    assert_type(users.find({}, sort={"age": -1}, projection=["name"], limit=10), Cursor)
    assert_type(users.find(sort=[("age", -1), ("name", 1)]), Cursor)
    assert_type(await users.find().to_list(), list[dict[str, Any]])
    assert_type(await users.find_one({"name": "Ada"}, {"name": 1}), dict[str, Any] | None)  # PyMongo's order
    assert_type(users.find({}, ["name"]).sort("age", -1).skip(10).limit(5), Cursor)
    assert_type(users.find().sort([("age", -1), ("name", 1)]), Cursor)
    assert_type(users.find_raw_batches({}, {"name": 1}).sort({"age": 1}).limit(1), bsonic.RawBatchCursor)
    assert_type(await users.find_one_and_delete({}, {"name": 1}), dict[str, Any] | None)
    users.find().sort("age", "desc")  # type: ignore[arg-type]
    users.find().limit(None)  # type: ignore[arg-type]
    assert_type(users.aggregate([{"$match": {}}]), Cursor)
    assert_type(await users.update_one({}, {"$set": {"a": 1}}), bsonic.UpdateResult)
    assert_type(await users.update_many({}, [{"$set": {"a": 1}}]), bsonic.UpdateResult)
    assert_type(await users.replace_one({}, {"a": 1}), bsonic.UpdateResult)
    assert_type((await users.delete_many({})).deleted_count, int)
    assert_type(await users.count_documents(), int)
    assert_type(await users.create_index("email", unique=True), str)
    assert_type(await users.create_indexes([Index([("a", 1), ("b", -1)])]), list[str])
    assert_type(await users.list_indexes(), list[dict[str, Any]])
    await users.update_one({})  # type: ignore[call-arg]
    await users.delete_many()  # type: ignore[call-arg]
    users.find(limit="10")  # type: ignore[arg-type]
    await users.insert_one([("name", "Ada")])  # type: ignore[arg-type]


async def cursor_api(cursor: Cursor) -> None:
    async for document in cursor:
        assert_type(document, dict[str, Any])
    assert_type(cursor.batches(), AsyncIterator[list[dict[str, Any]]])
    async with cursor as opened:
        assert_type(opened, Cursor)


async def raw_batches(users: Collection) -> None:
    cursor = users.find_raw_batches({"active": True}, sort={"name": 1}, batch_size=1000)
    assert_type(cursor, bsonic.RawBatchCursor)
    assert_type(users.aggregate_raw_batches([{"$match": {}}]), bsonic.RawBatchCursor)
    async for batch in cursor:
        assert_type(batch, bsonic.RawBatch)
        assert_type(len(batch), int)
        assert_type(bytes(batch), bytes)
        assert_type(batch.nbytes, int)
        assert_type(batch.documents(), list[bytes])
        assert_type(batch.decode(), list[dict[str, Any]])
    assert_type(await cursor.to_list(), list[bsonic.RawBatch])
    users.find_raw_batches(skip="1")  # type: ignore[arg-type]


async def sessions(client: Client, users: Collection) -> None:
    async with client.start_session() as session:
        assert_type(session, Session)
        assert_type(session.in_transaction, bool)
        assert_type(await users.insert_one({"name": "Ada"}, session=session), bsonic.InsertOneResult)
        assert_type(users.find({}, session=session), Cursor)
        assert_type(await users.count_documents({}, session=session), int)
        assert_type(await client["app"].command({"ping": 1}, session=session), dict[str, Any])
        started = await session.start_transaction(read_concern="majority", write_concern=WriteConcern.majority())
        assert_type(started, bsonic.SessionTransaction)
        await session.commit_transaction()
        async with session.start_transaction(max_commit_time=5) as transaction:  # PyMongo's form
            assert_type(transaction, bsonic.SessionTransaction)
        async with await session.start_transaction():  # PyMongo's async API
            pass
    client.start_session(snapshot=True, causal_consistency=False)
    client.start_session(snapshot="yes")  # type: ignore[arg-type]
    await users.find_one({}, session="session")  # type: ignore[arg-type]
    await session.start_transaction(read_concern="linearizable")  # type: ignore[arg-type]


async def transactions(client: Client, session: Session, accounts: Collection) -> None:
    async def transfer(session: Session) -> int:
        await accounts.update_one({"_id": "a"}, {"$inc": {"balance": -10}}, session=session)
        return 90

    assert_type(await client.run_transaction(transfer), int)
    assert_type(await session.run_transaction(transfer, timeout=timedelta(seconds=30)), int)
    assert_type(
        await client.run_transaction(
            lambda session: accounts.find_one({}, session=session),
            read_concern="majority",
            write_concern=WriteConcern(w="majority", journal=True),
            max_commit_time=5,
        ),
        dict[str, Any] | None,
    )

    def not_async(session: Session) -> int:
        return 1

    async def takes_no_session() -> int:
        return 1

    await client.run_transaction(not_async)  # type: ignore[arg-type]
    await client.run_transaction(takes_no_session)  # type: ignore[arg-type]
    await client.run_transaction(transfer, retries=3)  # type: ignore[call-arg]
    await client.run_transaction(transfer, write_concern={"w": 1})  # type: ignore[arg-type]


async def change_streams(client: Client, users: Collection) -> None:
    async with users.watch([{"$match": {"operationType": "insert"}}], full_document="update_lookup") as stream:
        assert_type(stream, bsonic.ChangeStream)
        async for change in stream:
            assert_type(change, dict[str, Any])
        assert_type(await stream.try_next(), dict[str, Any] | None)
        assert_type(stream.resume_token, bsonic.ResumeToken | None)
        token = stream.resume_token
    assert_type(users.database.watch(resume_after=token), bsonic.ChangeStream)
    assert_type(client.watch(start_at_operation_time=bsonic.Timestamp(1, 0)), bsonic.ChangeStream)
    raw = users.watch_raw_batches(full_document_before_change="when_available", max_await_time=timedelta(seconds=1))
    assert_type(raw, bsonic.RawBatchChangeStream)
    async for batch in raw:
        assert_type(batch, bsonic.RawBatch)
    assert_type(await raw.try_next(), bsonic.RawBatch | None)
    users.watch(full_document="updateLookup")  # type: ignore[arg-type]
    users.watch(start_at_operation_time=5)  # type: ignore[arg-type]
    client.watch(batch_size="10")  # type: ignore[call-overload]


def errors(error: bsonic.DuplicateKeyError, bulk: bsonic.BulkWriteError) -> None:
    assert_type(error.code, int | None)
    assert_type(error.index_name, str | None)
    assert_type(error.key_value, dict[str, Any] | None)
    assert_type(error.retryable, bool)
    assert_type(bulk.inserted, tuple[int, ...])
    assert_type(bulk.write_errors, tuple[bsonic.WriteError, ...])


def types() -> None:
    assert_type(bsonic.ObjectId().generation_time.year, int)
    assert_type(bsonic.ObjectId("0123456789abcdef01234567") < bsonic.ObjectId(), bool)
    assert_type(bsonic.Int64(5) + 1, int)
    bsonic.ObjectId(5)  # type: ignore[arg-type]
    bsonic.Timestamp(1)  # type: ignore[call-arg]


def events(client: Client) -> None:
    @client.on("server.changed")
    def hook(event: bsonic.Event) -> None:
        assert_type(event.kind, bsonic.EventKind)
        assert_type(event.fields, Mapping[str, Any])

    unsubscribe = client.on(bsonic.EventKind.POOL_CLEARED, hook)
    assert_type(unsubscribe, Callable[[], None])
