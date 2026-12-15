"""Cursors: batches, partial reads, closing, concurrency."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

import bsonic
from tests.integration.conftest import Connect, FailPoints, cancel_once_answered


@pytest.fixture
async def hundred(collection: bsonic.Collection) -> bsonic.Collection:
    await collection.insert_many([{"_id": n, "n": n} for n in range(100)])
    return collection


async def test_nothing_is_sent_until_the_cursor_is_read(hundred: bsonic.Collection, client: bsonic.Client) -> None:
    client.reset_metrics()
    cursor = hundred.find({})
    assert "find" not in client.metrics().operations
    assert repr(cursor) == "<bsonic.Cursor not started>"
    assert cursor.alive
    assert (await anext(cursor))["n"] == 0
    assert client.metrics().operations["find"].calls == 1


async def test_cursors_fetch_the_rest_in_batches(hundred: bsonic.Collection, client: bsonic.Client) -> None:
    client.reset_metrics()
    seen = [document["n"] async for document in hundred.find({}, sort={"n": 1}, batch_size=30)]
    assert seen == list(range(100))
    operations = client.metrics().operations
    assert operations["find"].calls == 1
    assert operations["get_more"].calls == 3


async def test_batches_come_as_the_server_returns_them(hundred: bsonic.Collection) -> None:
    sizes = [len(batch) async for batch in hundred.find({}, batch_size=40).batches()]
    assert sizes == [40, 40, 20]


async def test_to_list_takes_a_length_and_leaves_the_rest(hundred: bsonic.Collection) -> None:
    cursor = hundred.find({}, sort={"n": 1}, batch_size=30)
    first = await cursor.to_list(45)
    assert [document["n"] for document in first] == list(range(45))
    assert (await anext(cursor))["n"] == 45
    rest = await cursor.to_list()
    assert [document["n"] for document in rest] == list(range(46, 100))
    assert await cursor.to_list() == []
    assert not cursor.alive
    assert await hundred.find({}).to_list(0) == []


async def test_skip_limit_and_sort(hundred: bsonic.Collection) -> None:
    found = await hundred.find({"n": {"$lt": 50}}, sort=[("n", -1)], skip=5, limit=3).to_list()
    assert [document["n"] for document in found] == [44, 43, 42]
    everything = await hundred.find({}, limit=0).to_list()
    assert len(everything) == 100


async def test_cursors_of_find_take_sort_skip_and_limit_until_they_are_read(hundred: bsonic.Collection) -> None:
    # As PyMongo's: what the query asks for, chained after find(), before the first read.
    found = await hundred.find({"n": {"$lt": 50}}).sort("n", -1).skip(5).limit(3).to_list()
    assert [document["n"] for document in found] == [44, 43, 42]
    ordered = hundred.find({"n": {"$lt": 4}}, ["n"]).sort([("n", -1)]).sort({"n": 1})  # the last order replaces
    # PyMongo's lists: names alone (ascending), and [name, direction] lists.
    names = await hundred.find({"n": {"$lt": 3}}, ["n"]).sort(["n"]).to_list()
    assert [document["n"] for document in names] == [0, 1, 2]
    listed = hundred.find({"n": {"$lt": 3}}, ["n"]).sort([["n", -1]])  # type: ignore[list-item]  # pyright: ignore[reportArgumentType]
    assert [document["n"] for document in await listed.to_list()] == [2, 1, 0]
    assert await ordered.to_list() == [{"_id": 0, "n": 0}, {"_id": 1, "n": 1}, {"_id": 2, "n": 2}, {"_id": 3, "n": 3}]
    assert [document["n"] for document in await hundred.find({}, sort={"n": 1}).limit(2).to_list()] == [0, 1]
    batches = [batch async for batch in hundred.find_raw_batches({}).sort("n", -1).limit(2)]
    assert [document["n"] for batch in batches for document in batch.decode()] == [99, 98]

    cursor = hundred.find({}).sort("n")
    assert (await anext(cursor))["n"] == 0
    with pytest.raises(RuntimeError, match=r"limit\(\) sets what the query asks for, which was sent when the cursor"):
        cursor.limit(1)
    await cursor.close()
    with pytest.raises(TypeError, match=r"limit\(\) is for the cursors of find\(\).*a \$limit stage"):
        hundred.aggregate([]).limit(1)


async def test_cursor_sort_takes_field_names_and_directions_only(hundred: bsonic.Collection) -> None:
    # A name or a direction from a request is never read as an operator: find(sort=...) takes those.
    cursor = hundred.find({})
    with pytest.raises(ValueError, match=r"sort\(\) takes 1 \(ascending\) or -1 \(descending\) for 'n'"):
        cursor.sort("n", {"$meta": "textScore"})  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError, match=r"sort\(\) takes 1 \(ascending\) or -1"):
        cursor.sort("n", True)
    with pytest.raises(ValueError, match=r"sort\(\) takes field names, got '\$natural'"):
        cursor.sort("$natural", 1)
    with pytest.raises(TypeError, match=r"sort\(\) takes field names, or \(field, direction\) pairs, got 1"):
        cursor.sort(["n", 1])  # type: ignore[list-item]  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match=r"a list or mapping has its own"):
        cursor.sort([("n", 1)], -1)
    with pytest.raises(ValueError, match="limit must be from 0"):
        cursor.limit(-1)
    with pytest.raises(TypeError, match="skip must be an int"):
        cursor.skip("2")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    assert len(await cursor.to_list()) == 100  # what was refused changed nothing


async def test_closing_a_cursor_stops_it(hundred: bsonic.Collection) -> None:
    async with hundred.find({}, batch_size=10) as cursor:
        assert (await anext(cursor))["n"] == 0
    assert not cursor.alive
    assert repr(cursor) == "<bsonic.Cursor closed>"
    assert await cursor.to_list() == []
    with pytest.raises(StopAsyncIteration):
        await anext(cursor)
    await cursor.close()


async def test_a_cursor_closed_before_it_starts_sends_nothing(
    hundred: bsonic.Collection, client: bsonic.Client
) -> None:
    client.reset_metrics()
    cursor = hundred.find({})
    await cursor.close()
    assert await cursor.to_list() == []
    assert "find" not in client.metrics().operations


async def test_tasks_reading_one_cursor_get_each_document_once(hundred: bsonic.Collection) -> None:
    cursor = hundred.find({}, batch_size=7)

    async def drain() -> list[int]:
        return [document["n"] async for document in cursor]

    parts = await asyncio.gather(*(drain() for _ in range(4)))
    assert sorted(n for part in parts for n in part) == list(range(100))


async def test_a_read_cancelled_once_its_batch_came_loses_nothing(hundred: bsonic.Collection) -> None:
    cursor = hundred.find({}, sort={"n": 1}, batch_size=10)
    assert len(await cursor.to_list(10)) == 10  # the first batch: the next read fetches one
    await cancel_once_answered(anext(cursor))
    assert [document["n"] async for document in cursor] == list(range(10, 100))
    raw = hundred.find_raw_batches({}, sort={"n": 1}, batch_size=10)
    first = await anext(raw)
    await cancel_once_answered(anext(raw))
    rest = [document["n"] for batch in await raw.to_list() for document in batch.decode()]
    assert [document["n"] for document in first.decode()] + rest == list(range(100))


async def test_a_cancelled_read_leaves_its_batch_to_the_next_read(hundred: bsonic.Collection) -> None:
    cursor = hundred.find({}, sort={"n": 1}, batch_size=10)
    assert len(await cursor.to_list(10)) == 10
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await anext(cursor)
    assert [document["n"] async for document in cursor] == list(range(10, 100))


async def test_closing_a_cursor_while_a_read_waits_ends_the_read(hundred: bsonic.Collection) -> None:
    cursor = hundred.find({}, sort={"n": 1}, batch_size=10)
    raw = hundred.find_raw_batches({}, sort={"n": 1}, batch_size=10)
    assert len(await cursor.to_list(10)) == 10
    assert len((await anext(raw)).decode()) == 10
    reads = [asyncio.create_task(anext(cursor)), asyncio.create_task(anext(raw))]
    await asyncio.sleep(0)  # the reads wait for their batches
    await cursor.close()
    await raw.close()
    for read in reads:
        with pytest.raises(StopAsyncIteration):
            await read


@pytest.mark.server("connection pools: the in-memory MongoDB has none")
async def test_closing_a_cursor_while_its_batch_comes_gives_its_connection_back(
    hundred: bsonic.Collection, client: bsonic.Client, fail_points: FailPoints, caplog: pytest.LogCaptureFixture
) -> None:
    def in_use() -> int:
        return sum(pool.in_use for pool in client.metrics().pools)

    cursor = hundred.find({}, sort={"n": 1}, batch_size=10)
    raw = hundred.find_raw_batches({}, sort={"n": 1}, batch_size=10)
    assert len(await cursor.to_list(10)) == 10  # the first batch: the next read fetches one
    assert len((await anext(raw)).decode()) == 10
    for reading in (cursor, raw):
        # Long enough that the close comes while the server holds the getMore, on a loaded machine too.
        async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=1000):
            read = asyncio.create_task(anext(reading))
            await fail_points.entered()  # the server holds the getMore, and the read its connection
            assert in_use() == 1
            await reading.close()  # cancels the fetch of the batch
            with pytest.raises(StopAsyncIteration):
                await read
            # The cancelled getMore ends with the cursor, rather than holding its connection until
            # the cursor is garbage collected (and the client's close() waiting for it).
            async with asyncio.timeout(10):
                while in_use():  # noqa: ASYNC110 - the pool has nothing to wait on
                    await asyncio.sleep(0.01)
    await hundred.database.drop()
    with caplog.at_level(logging.WARNING, logger="bsonic.client"):
        await client.close()
    # The driver stopped: close() did not wait 5 s for that connection and give up on it.
    assert not [record for record in caplog.records if "did not stop within" in record.getMessage()]


def test_a_batch_lost_as_its_event_loop_stopped_is_reported(connect: Connect) -> None:
    client = connect()
    database = f"bsonic_lost_batch_{bsonic.ObjectId()}"
    items = client[database]["items"]
    reads: list[asyncio.Task[Any]] = []

    async def leave() -> bsonic.Cursor:
        await items.insert_many([{"_id": n} for n in range(30)])
        cursor = items.find({}, sort={"_id": 1}, batch_size=10)
        assert len(await cursor.to_list(10)) == 10
        reads.append(asyncio.create_task(anext(cursor)))
        await asyncio.sleep(0)  # the read starts the fetch of its batch
        return cursor  # stopping the loop cancels the read and its fetch

    cursor = asyncio.run(leave())
    assert reads[0].cancelled()

    async def read_again() -> None:
        try:
            for _ in range(2):
                with pytest.raises(RuntimeError, match="the cursor lost a batch"):
                    await anext(cursor)
        finally:
            await cursor.close()
            await client.drop_database(database)
            await client.close()

    asyncio.run(read_again())


@pytest.mark.server("$currentOp, which lists the open cursors")
async def test_closed_cursors_are_closed_on_the_server(hundred: bsonic.Collection) -> None:
    admin = hundred.database.client["admin"]

    async def open_cursors() -> int:
        pipeline = [
            {"$currentOp": {"idleCursors": True, "allUsers": True}},
            {"$match": {"type": "idleCursor", "ns": hundred.full_name}},
        ]
        reply = await admin.command({"aggregate": 1, "pipeline": pipeline, "cursor": {}})
        return len(reply["cursor"]["firstBatch"])

    cursor = hundred.find({}, batch_size=10)
    await anext(cursor)
    assert await open_cursors() == 1
    await cursor.close()
    async with asyncio.timeout(10):
        while await open_cursors():  # noqa: ASYNC110 - the server forgets it in the background
            await asyncio.sleep(0.01)


async def test_large_batches_decode_without_blocking_the_loop(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n, "text": "x" * 100, "tags": ["a", "b"]} for n in range(20_000)])
    ticks = 0
    running = True

    async def heartbeat() -> None:
        nonlocal ticks
        while running:
            ticks += 1
            await asyncio.sleep(0)

    task = asyncio.get_running_loop().create_task(heartbeat())
    try:
        documents = await collection.find({}, batch_size=20_000).to_list()
    finally:
        running = False
    await task
    assert len(documents) == 20_000
    assert ticks > 1, "the decoding of the batch yielded to other tasks"


async def test_aggregate_cursors_and_index_listings(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n} for n in range(250)])
    cursor = collection.aggregate([{"$match": {"n": {"$gte": 50}}}, {"$sort": {"n": 1}}], batch_size=100)
    assert len(await cursor.to_list()) == 200
    assert [index["name"] for index in await collection.list_indexes()] == ["_id_"]


async def test_raw_batches_are_the_servers_documents(hundred: bsonic.Collection, client: bsonic.Client) -> None:
    client.reset_metrics()
    cursor = hundred.find_raw_batches({"n": {"$lt": 50}}, sort={"n": 1}, batch_size=20)
    assert repr(cursor) == "<bsonic.RawBatchCursor not started>"
    batches = await cursor.to_list()
    assert [len(batch) for batch in batches] == [20, 20, 10]
    assert client.metrics().operations["get_more"].calls == 2
    assert repr(cursor) == "<bsonic.RawBatchCursor exhausted>"
    assert not cursor.alive

    first = batches[0]
    assert isinstance(first, bsonic.RawBatch)
    assert first.decode() == [{"_id": n, "n": n} for n in range(20)]
    documents = first.documents()
    assert [bsonic._core.decode(document) for document in documents] == first.decode()
    assert bytes(first) == b"".join(documents)
    assert first.nbytes == len(bytes(first))
    assert repr(first) == f"<bsonic.RawBatch of 20 documents, {first.nbytes} bytes>"


async def test_raw_batches_of_an_empty_result_and_of_aggregations(hundred: bsonic.Collection) -> None:
    assert await hundred.find_raw_batches({"n": {"$gt": 1000}}).to_list() == []
    pipeline = [{"$match": {"n": {"$gte": 90}}}, {"$project": {"_id": 0, "double": {"$multiply": ["$n", 2]}}}]
    batches = await hundred.aggregate_raw_batches(pipeline, batch_size=4).to_list()
    assert [len(batch) for batch in batches] == [4, 4, 2]
    assert [row["double"] for batch in batches for row in batch.decode()] == list(range(180, 200, 2))
    with pytest.raises(TypeError, match="pipeline must be a list of stages"):
        hundred.aggregate_raw_batches({"$match": {}})  # type: ignore[arg-type]


async def test_raw_batch_cursors_close(hundred: bsonic.Collection) -> None:
    async with hundred.find_raw_batches({}, batch_size=10) as cursor:
        first = await anext(cursor)
        assert len(first) == 10
        assert cursor.alive
    assert repr(cursor) == "<bsonic.RawBatchCursor closed>"
    assert [batch async for batch in cursor] == []
    never = hundred.find_raw_batches({})
    await never.close()
    assert await never.to_list() == []
