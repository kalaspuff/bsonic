"""Read preferences, read concerns and write concerns reach the server, on every topology."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

import bsonic
from bsonic import ReadPreference, WriteConcern
from tests.integration.conftest import direct_uri

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

#: More members than any test deployment has: the server cannot satisfy it.
UNSATISFIABLE = WriteConcern(w=5, timeout=1)


#: How many times a read runs, at most, until a profiler records it.
ATTEMPTS = 20


async def profiled(
    read: Callable[[str], Awaitable[object]], comment: str, *databases: bsonic.Database
) -> tuple[int, dict[str, Any]]:
    """The command that ``read(comment)`` sent, and which of ``databases`` profiled it (its index).

    The profiler is best effort: a loaded server drops an entry when it cannot get a storage
    ticket within a millisecond (its log says "Caught Assertion while trying to profile operation"
    and "LockTimeout: Unable to acquire ticket"). So the read runs again, with a comment of its
    own each time, until a profiler has recorded it.
    """
    for attempt in range(ATTEMPTS):
        tagged = f"{comment} ({attempt})"
        await read(tagged)
        for _ in range(10):  # recorded as the command ends: give it a moment
            for index, database in enumerate(databases):
                entry = await database["system.profile"].find_one({"command.comment": {"$eq": tagged}})
                if entry is not None:
                    return index, entry["command"]
            await asyncio.sleep(0.02)
    raise AssertionError(f"no profiler recorded any of {ATTEMPTS} runs of the read {comment!r}")


def hosts(uri: str) -> list[str]:
    """The hosts of a ``mongodb://`` connection string."""
    return uri.removeprefix("mongodb://").split("/", 1)[0].rpartition("@")[2].split(",")


@pytest.mark.server("the profiler, which records the commands")
async def test_read_concerns_reach_the_server(database: bsonic.Database, topology: str) -> None:
    if topology == "sharded":
        pytest.skip("mongos does not profile: the shards would")
    await database.command({"profile": 2})
    items = database.with_options(read_concern="local")["items"]
    await items.insert_one({"_id": 1})
    majority = items.with_options(read_concern="majority")
    reads: dict[str, Callable[[str], Awaitable[object]]] = {
        "database's": lambda comment: items.find_one({}, comment=comment),
        "collection's": lambda comment: majority.find_one({}, comment=comment),
        "call's": lambda comment: majority.find({}, read_concern="available", comment=comment).to_list(),
        "count": lambda comment: majority.count_documents({}, comment=comment),
        "distinct": lambda comment: majority.distinct("_id", {}, comment=comment),
        "aggregate": lambda comment: items.aggregate(
            [{"$match": {}}], read_concern="majority", comment=comment
        ).to_list(),
    }
    levels = {}
    for comment, read in reads.items():
        _, command = await profiled(read, comment, database)
        levels[comment] = command.get("readConcern", {}).get("level")
    await database.command({"profile": 0})
    assert levels == {
        "database's": "local",
        "collection's": "majority",
        "call's": "available",
        "count": "majority",
        "distinct": "majority",
        "aggregate": "majority",
    }


async def test_write_concerns_reach_the_server(client: bsonic.Client, database: bsonic.Database, topology: str) -> None:
    items = database["items"]
    # The first insert creates the collection, and its shard reports a write concern error for the
    # creation and one for the insert. mongos before 9.0 merges several errors into one
    # WriteConcernFailed (64); from 9.0 it keeps the first one's code (src/mongo/s/write_ops).
    merged = 64 if topology == "sharded" and await client.server_version() < (9, 0) else 100
    writes = [
        ("insert_one", merged, lambda: items.insert_one({"_id": 1}, write_concern=UNSATISFIABLE)),
        (
            "update_one",
            100,
            lambda: items.with_options(write_concern=UNSATISFIABLE).update_one({}, {"$set": {"n": 1}}),
        ),
        ("delete_many", 100, lambda: database.with_options(write_concern=UNSATISFIABLE)["items"].delete_many({})),
    ]
    for operation, code, write in writes:
        if topology == "standalone":
            # A standalone server refuses a w it cannot have before it writes.
            with pytest.raises(bsonic.CommandError, match="cannot use 'w' > 1") as refused:
                await write()
            assert refused.value.code == 2
            assert refused.value.operation == operation
            await items.insert_one({"_id": 1}) if operation == "insert_one" else None
        else:
            # A replica set (or each shard) applies the write, then says it could not satisfy w.
            with pytest.raises(bsonic.WriteConcernError) as caught:
                await write()
            assert caught.value.code == code  # 100: UnsatisfiableWriteConcern
            assert caught.value.operation == operation
    assert await items.count_documents({}) == (1 if topology == "standalone" else 0)  # inserted, then deleted


async def test_read_preferences_choose_the_members(mongodb_uri: str, database: bsonic.Database, topology: str) -> None:
    items = database["items"]
    await items.insert_one({"_id": 1}, write_concern=WriteConcern(w="majority"))
    if topology == "standalone":
        # A standalone server serves every read preference.
        assert await items.find_one({}, read_preference="secondary") == {"_id": 1}
        return
    if topology == "sharded":
        # mongos passes it on to the shards, which here have no secondaries: it waits for one
        # (then fails with FailedToSatisfyReadPreference, 133), until max_time runs out.
        with pytest.raises(bsonic.OperationTimeoutError) as caught:
            await items.find_one({}, read_preference=ReadPreference.secondary(), max_time=0.5)
        assert caught.value.code == 50  # MaxTimeMSExpired
        assert await items.find_one({}, read_preference="primary", max_time=0.5) == {"_id": 1}
        assert await items.with_options(read_preference="secondaryPreferred").find_one({}) == {"_id": 1}
        return
    # A replica set: each member's profiler says which one served the read.
    members = {host: bsonic.Client(direct_uri(mongodb_uri, host)) for host in hosts(mongodb_uri)}
    try:
        primaries = set()
        for host, member in members.items():
            hello = await member["admin"].command({"hello": 1})
            if hello.get("isWritablePrimary"):
                primaries.add(host)
            await member[database.name].command({"profile": 2})
        nearby = items.with_options(read_preference=ReadPreference.secondary(max_staleness=90))
        names = list(members)
        profilers = [members[host][database.name] for host in names]
        secondary, _ = await profiled(
            lambda comment: nearby.find_one({}, comment=comment), "from a secondary", *profilers
        )
        primary, _ = await profiled(
            lambda comment: nearby.find({}, read_preference="primary", comment=comment).to_list(),
            "from the primary",
            *profilers,
        )
        for profiler in profilers:
            await profiler.command({"profile": 0})
        assert names[primary] in primaries
        assert names[secondary] not in primaries
    finally:
        for member in members.values():
            await member.close()


async def test_tag_sets_choose_among_the_secondaries(
    mongodb_uri: str, database: bsonic.Database, topology: str
) -> None:
    if topology != "replset":
        pytest.skip("a replica set's members are chosen by their tags")
    items = database["items"]
    await items.insert_one({"_id": 1}, write_concern=WriteConcern(w=3))
    async with bsonic.Client(mongodb_uri, server_selection_timeout=0.5) as client:
        nowhere = client[database.name]["items"].with_options(
            read_preference=ReadPreference.secondary(tags=[{"region": "nowhere"}])
        )
        with pytest.raises(bsonic.ServerSelectionError, match=r"none of .*\(RsSecondary\).* suits the operation"):
            await nowhere.find_one({})
        # The empty tag set matches every secondary, as a last resort.
        anywhere = ReadPreference.secondary(tags=[{"region": "nowhere"}, {}])
        assert await nowhere.find_one({}, read_preference=anywhere) == {"_id": 1}


async def test_transactions_use_their_own_settings(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    items = database["items"]
    await items.insert_one({"_id": 0})
    # A collection's settings give way to the transaction's.
    elsewhere = items.with_options(
        read_preference=ReadPreference.secondary(), read_concern="local", write_concern=WriteConcern(w=1)
    )
    async with client.start_session() as session:
        await session.start_transaction()
        await elsewhere.insert_one({"_id": 1}, session=session)
        assert await elsewhere.find_one({"_id": 1}, session=session) == {"_id": 1}
        assert await elsewhere.find({}, session=session).to_list() == [{"_id": 0}, {"_id": 1}]
        # A call's settings are refused, before anything is sent.
        with pytest.raises(ValueError, match="insert_one in a transaction cannot take write_concern"):
            await items.insert_one({"_id": 2}, write_concern=WriteConcern(w=1), session=session)
        with pytest.raises(ValueError, match="find in a transaction cannot take read_preference or read_concern"):
            items.find({}, read_preference="primary", read_concern="majority", session=session)
        with pytest.raises(ValueError, match="count_documents in a transaction cannot take read_concern"):
            await items.count_documents({}, read_concern="snapshot", session=session)
        assert await elsewhere.distinct("_id", {}, session=session) == [0, 1]
        with pytest.raises(ValueError, match="distinct in a transaction cannot take read_preference"):
            await items.distinct("_id", {}, read_preference="secondary", session=session)
        await session.commit_transaction()
    assert await items.count_documents({}) == 2


async def test_sessions_refuse_read_concerns_they_cannot_read_with(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    items = database["items"]
    await items.insert_one({"_id": 1})
    async with client.start_session() as causal:
        await items.find_one({}, session=causal)  # the session now has an operation time
        with pytest.raises(bsonic.ValidationError, match="causally consistent session reads with read concern"):
            await items.find_one({}, read_concern="linearizable", session=causal)
        with pytest.raises(bsonic.ValidationError, match='not "available"'):
            await items.with_options(read_concern="available").count_documents({}, session=causal)
        assert await items.find_one({}, read_concern="majority", session=causal) == {"_id": 1}
    async with client.start_session(causal_consistency=False) as plain:
        assert await items.find_one({}, read_concern="available", session=plain) == {"_id": 1}


async def test_snapshot_sessions_read_with_snapshot_whatever_the_level_around_them(
    mongodb_uri: str, database: bsonic.Database, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("snapshot reads need a replica set or a sharded cluster")
    await database["items"].insert_one({"_id": 1}, write_concern=WriteConcern(w="majority"))
    async with bsonic.Client(mongodb_uri, read_concern="majority") as client:
        items = client[database.name]["items"]
        local = items.with_options(read_concern="local")
        async with client.start_session(snapshot=True) as snapshot:
            # The client's and the collection's levels give way to "snapshot".
            assert await items.find_one({}, session=snapshot, comment="client's") == {"_id": 1}
            assert await local.find({}, session=snapshot, comment="collection's").to_list() == [{"_id": 1}]
            assert await local.count_documents({}, session=snapshot) == 1
            assert await items.find_one({}, read_concern="snapshot", session=snapshot) == {"_id": 1}
            # A call's own is refused, before anything is sent.
            with pytest.raises(ValueError, match='find in a snapshot session cannot take read_concern "majority"'):
                items.find({}, read_concern="majority", session=snapshot)
            with pytest.raises(ValueError, match='aggregate in a snapshot session cannot take read_concern "local"'):
                items.aggregate([], read_concern="local", session=snapshot)
        if topology == "sharded":
            return  # mongos does not profile
        await database.command({"profile": 2})
        async with client.start_session(snapshot=True) as snapshot:
            reads: dict[str, Callable[[str], Awaitable[object]]] = {
                "client's": lambda comment: items.find_one({}, session=snapshot, comment=comment),
                "collection's": lambda comment: local.find({}, session=snapshot, comment=comment).to_list(),
            }
            sent = {comment: (await profiled(read, comment, database))[1] for comment, read in reads.items()}
        await database.command({"profile": 0})
    for comment, command in sent.items():
        concern = command.get("readConcern", {})
        assert concern.get("level") == "snapshot", comment
        # The first read of the session sets the time the later ones read at.
        assert "atClusterTime" in concern or comment == "client's", comment


async def test_standalone_servers_refuse_linearizable_and_snapshot_reads(
    database: bsonic.Database, topology: str
) -> None:
    if topology != "standalone":
        pytest.skip("a replica set or a sharded cluster reads with every read concern")
    items = database["items"]
    await items.insert_one({"_id": 1})
    linearizable = items.with_options(read_concern="linearizable")
    for read in (linearizable.find_one({}), linearizable.aggregate([]).to_list(), linearizable.count_documents({})):
        with pytest.raises(
            bsonic.CommandError, match=r"node needs to be a replica set member to use read concern$"
        ) as caught:
            await read
        assert caught.value.code == 123
    snapshot = items.with_options(read_concern="snapshot")
    for read in (snapshot.find_one({}), snapshot.aggregate([]).to_list()):
        with pytest.raises(bsonic.UnsupportedTopologyError, match="snapshot reads need a replica set") as caught:
            await read
        assert caught.value.code == 123
    # The collection's name is checked first, and writes take no read concern.
    with pytest.raises(bsonic.CommandError, match="Collection names cannot start with"):
        await database[".items"].with_options(read_concern="linearizable").find_one({})
    assert (await linearizable.update_one({"_id": 1}, {"$set": {"a": 1}})).modified_count == 1
    assert await items.find_one({}) == {"_id": 1, "a": 1}
