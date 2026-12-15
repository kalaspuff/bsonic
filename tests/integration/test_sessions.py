"""Sessions: causal consistency, snapshot reads, cursors, and one operation at a time."""

from __future__ import annotations

import asyncio

import pytest

import bsonic
from tests.integration.conftest import FailPoints


async def test_a_session_reads_its_own_writes(client: bsonic.Client, collection: bsonic.Collection) -> None:
    async with client.start_session() as session:
        assert repr(session) == "<bsonic.Session causally consistent>"
        await collection.insert_one({"_id": 1, "name": "Ada"}, session=session)
        await collection.update_one({"_id": 1}, {"$set": {"name": "Ada Lovelace"}}, session=session)
        assert await collection.find_one({"_id": 1}, session=session) == {"_id": 1, "name": "Ada Lovelace"}
        assert await collection.count_documents({}, session=session) == 1
        await collection.replace_one({"_id": 1}, {"name": "Grace"}, session=session)
        await collection.insert_many([{"_id": 2}, {"_id": 3}], session=session)
        await collection.delete_many({"_id": {"$gt": 1}}, session=session)
        pipeline = [{"$project": {"_id": 0, "name": 1}}]
        assert await collection.aggregate(pipeline, session=session).to_list() == [{"name": "Grace"}]
        reply = await collection.database.command({"count": collection.name}, session=session)
        assert reply["n"] == 1
    assert session.ended


async def test_cursors_fetch_their_batches_in_the_session(client: bsonic.Client, collection: bsonic.Collection) -> None:
    await collection.insert_many([{"_id": index} for index in range(10)])
    async with client.start_session() as session:
        cursor = collection.find({}, sort={"_id": 1}, batch_size=3, session=session)
        seen = [document["_id"] async for document in cursor]
        assert seen == list(range(10))
        batches = [batch async for batch in collection.find_raw_batches({}, batch_size=4, session=session)]
        assert len(batches) == 3
        # Between batches the session is free for other operations.
        cursor = collection.find({}, batch_size=2, session=session)
        first = await anext(cursor)
        assert await collection.count_documents({}, session=session) == 10
        assert len([first, *await cursor.to_list()]) == 10


async def test_a_session_runs_one_operation_at_a_time(
    client: bsonic.Client, collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    async with client.start_session() as session:
        await collection.insert_one({"_id": 1}, session=session)
        # The first count holds the session while the server keeps it waiting; the second is refused at once.
        async with fail_points.fail(["aggregate"], blockConnection=True, blockTimeMS=800):
            first = asyncio.ensure_future(collection.count_documents({}, session=session))
            await fail_points.entered()  # the server holds the first count
            with pytest.raises(bsonic.ValidationError) as caught:
                await collection.count_documents({}, session=session)
            assert not first.done()
            assert await first == 1
        message = str(caught.value)
        assert "the session is in use by another operation" in message
        assert "give each task a session of its own" in message
        # The session is free again.
        assert await collection.count_documents({}, session=session) == 1


async def test_a_cancelled_read_leaves_its_batch_and_the_session_waits_for_it(
    client: bsonic.Client, collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    await collection.insert_many([{"_id": index} for index in range(20)])
    async with client.start_session() as session:
        cursor = collection.find({}, sort={"_id": 1}, batch_size=5, session=session)
        other = collection.find({}, sort={"_id": 1}, batch_size=5, session=session)
        assert len(await cursor.to_list(5)) == 5
        assert len(await other.to_list(5)) == 5
        for start, after in (
            (5, lambda: collection.count_documents({}, session=session)),  # an operation
            (10, lambda: other.to_list(5)),  # another cursor's batch
        ):
            # The server keeps the batch waiting; the read is cancelled meanwhile.
            # The block outlasts the read's 50 ms by 0.75 s, which a stalled event loop cannot make up.
            async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=800):
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.05):
                        await anext(cursor)
                # The batch on its way holds the session: what comes next waits for it.
                assert await after() in (20, [{"_id": index} for index in range(5, 10)])
            # The next read takes the batch.
            assert [document["_id"] for document in await cursor.to_list(5)] == list(range(start, start + 5))
        assert [document["_id"] async for document in cursor] == list(range(15, 20))


async def test_an_ended_session_is_refused(client: bsonic.Client, collection: bsonic.Collection) -> None:
    session = client.start_session()
    await collection.insert_one({"_id": 1}, session=session)
    await session.end()
    with pytest.raises(bsonic.ValidationError, match="the session has ended"):
        await collection.find_one({}, session=session)


async def test_snapshot_sessions_read_one_point_in_time(
    client: bsonic.Client, collection: bsonic.Collection, topology: str
) -> None:
    await collection.insert_one({"_id": 1})
    async with client.start_session(snapshot=True) as session:
        assert repr(session) == "<bsonic.Session snapshot>"
        if topology == "standalone":
            with pytest.raises(bsonic.UnsupportedTopologyError, match="snapshot reads need a replica set") as caught:
                await collection.find_one({}, session=session)
            assert caught.value.code == 123
            return
        assert await collection.count_documents({}, session=session) == 1
        await collection.insert_one({"_id": 2})  # after the snapshot's point in time
        assert await collection.count_documents({}, session=session) == 1
        assert await collection.find({}, session=session).to_list() == [{"_id": 1}]
        with pytest.raises(bsonic.ValidationError, match="a snapshot session only reads"):
            await collection.insert_one({"_id": 3}, session=session)
    assert await collection.count_documents({}) == 2
