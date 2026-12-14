"""Collection names the server refuses, or keeps for itself, on servers and the in-memory MongoDB."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest

import bsonic
from tests.integration.conftest import AUTH

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def writes(collection: bsonic.Collection) -> dict[str, Callable[[], Awaitable[Any]]]:
    """The writes of one document to `collection`, by the command each sends."""
    return {
        "insert": lambda: collection.insert_one({"_id": 1}),
        "update": lambda: collection.update_one({"_id": 1}, {"$set": {"a": 1}}, upsert=True),
        "delete": lambda: collection.delete_many({}),
        "findAndModify": lambda: collection.find_one_and_update({"_id": 1}, {"$set": {"a": 1}}, upsert=True),
        "createIndexes": lambda: collection.create_indexes([bsonic.Index({"a": 1})]),
    }


async def refused(write: Callable[[], Awaitable[Any]], command: str, topology: str, message: str) -> int | None:
    """Runs a write the server refuses with `message`, and returns the code of the error. mongos
    reports the refusal of an insert, an update or a delete as the write error of a shard."""
    sharded = topology == "sharded" and command in {"insert", "update", "delete"}
    with pytest.raises(bsonic.WriteError if sharded else bsonic.CommandError, match=f"{re.escape(message)}$") as caught:
        await write()
    return caught.value.code


async def test_collection_names_may_not_start_with_a_dot(database: bsonic.Database) -> None:
    dotted = database[".items"]
    reads: list[Callable[[], Awaitable[Any]]] = [
        lambda: dotted.find_one({}),
        lambda: dotted.aggregate([]).to_list(),
        lambda: dotted.count_documents({}),
    ]
    for operation in [*reads, *writes(dotted).values()]:
        with pytest.raises(
            bsonic.CommandError, match=r"^\w+: Collection names cannot start with '\.': \.items$"
        ) as caught:
            await operation()
        assert caught.value.code == 73


async def test_system_collections_may_be_read_but_not_written(database: bsonic.Database, topology: str) -> None:
    if AUTH:
        pytest.skip("a deployment with users refuses even its root user system collections (Unauthorized) first")
    system = database["system.items"]
    assert await system.find_one({}) is None
    assert await system.aggregate([]).to_list() == []
    assert await system.count_documents({}) == 0
    message = f"Invalid system namespace: {database.name}.system.items"
    for command, write in writes(system).items():
        assert await refused(write, command, topology, message) == 73, command
    # Through mongos, a batch of writes reports it as the error of each write (BulkWriteError).
    await refused(lambda: system.insert_many([{"_id": 1}]), "insert", topology, message)
    assert await database.list_collection_names() == []


async def test_the_servers_own_system_collections_are_not_written(database: bsonic.Database, topology: str) -> None:
    if AUTH:
        pytest.skip("a deployment with users refuses even its root user system collections (Unauthorized) first")
    for collection in ("system.profile", "system.views"):
        protected = database[collection]
        assert await protected.find_one({}) is None
        message = f"cannot write to {database.name}.{collection}"
        for command, write in writes(protected).items():
            assert await refused(write, command, topology, message) == 73, (collection, command)
    # system.js holds stored functions, which applications may write.
    scripts = database["system.js"]
    await scripts.insert_one({"_id": "add", "value": "function (a, b) { return a + b; }"})
    assert await scripts.count_documents({}) == 1


async def test_time_series_buckets_are_created_with_their_collection_only(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    version = await client.server_version()
    if version >= (9, 0):
        pytest.skip("MongoDB 9.0 refuses every command on a buckets collection (491)")
    buckets = database["system.buckets.events"]
    assert await buckets.find_one({}) is None
    if version < (8, 0):
        # 7.0 creates them as plain collections.
        await buckets.insert_one({"_id": 1})
        assert await buckets.count_documents({}) == 1
        return
    message = "Creation of a timeseries bucket collection without timeseries options is not allowed"
    # An insert or an upsert creates the collection: the refusal is the write's.
    with pytest.raises(bsonic.WriteError, match=message) as caught:
        await buckets.insert_one({"_id": 1})
    assert caught.value.code == 20
    with pytest.raises(bsonic.CommandError, match=message):
        await buckets.create_indexes([bsonic.Index({"a": 1})])
    assert (await buckets.delete_many({})).deleted_count == 0


async def test_names_with_a_system_part_are_refused(database: bsonic.Database, topology: str) -> None:
    named = database["items.system.js"]
    assert await named.find_one({}) is None
    message = f"Invalid namespace: {database.name}.items.system.js"
    for command, write in writes(named).items():
        assert await refused(write, command, topology, message) == 2, command
    # Names that only start with "system" are not system names.
    await database["systems"].insert_one({"_id": 1})
    assert await database["systems"].count_documents({}) == 1


async def test_system_collections_are_refused_in_transactions(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    items = database["items"]
    await items.insert_one({"_id": 0})
    async with client.start_session() as session:
        await session.start_transaction()
        await items.insert_one({"_id": 1}, session=session)
        with pytest.raises(
            bsonic.CommandError,
            match=r"Cannot run command against the '.*\.system\.profile' collection in a transaction",
        ) as caught:
            await database["system.profile"].find_one({}, session=session)
        assert caught.value.code == 263
        # The refusal leaves the transaction running.
        await items.insert_one({"_id": 2}, session=session)
        await session.commit_transaction()
    assert await items.count_documents({}) == 3
    # A write to a system collection aborts it, as 7.0's refusal to read system.views does.
    old = await client.server_version() < (8, 0)
    refusals: list[tuple[Callable[[bsonic.Session], Awaitable[Any]], str, int, str]] = [
        (
            lambda session: database["system.js"].insert_one({"_id": "f"}, session=session),
            "insert",
            50791,
            f"Cannot write to system collection {database.name}.system.js within a transaction.",
        ),
        (
            lambda session: database["system.views"].find_one({}, session=session),
            "find",
            51071 if old else 263,
            "Cannot query system.views within a transaction"
            if old
            else f"Cannot run command against the '{database.name}.system.views' collection in a transaction.",
        ),
    ]
    for refused_in, command, code, message in refusals:
        async with client.start_session() as session:
            await session.start_transaction()
            await items.insert_one({"_id": 3}, session=session)
            assert await refused(lambda: refused_in(session), command, topology, message) == code  # noqa: B023
            if code == 263:
                await session.abort_transaction()
                continue
            with pytest.raises(bsonic.CommandError) as caught:
                await items.insert_one({"_id": 4}, session=session)
            assert caught.value.code == 251  # NoSuchTransaction
    assert await items.count_documents({}) == 3


async def test_writes_name_at_most_255_bytes_of_namespace(database: bsonic.Database, topology: str) -> None:
    longest = database["x" * (255 - len(database.name) - 1)]
    await longest.insert_one({"_id": 1})
    assert await longest.count_documents({}) == 1
    longer = database["x" * (256 - len(database.name) - 1)]
    # Reads of a collection that cannot exist find nothing.
    assert await longer.find_one({}) is None
    message = f"Fully qualified namespace is too long. Namespace: {database.name}.{longer.name} Max: 255"
    for command, write in writes(longer).items():
        assert await refused(write, command, topology, message) == 73, command
