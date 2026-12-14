"""Change streams on replica sets, sharded clusters and the in-memory MongoDB; refused on a standalone server."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import bsonic
from tests.integration.conftest import Connect, FailPoints, cancel_once_answered

#: Short server waits, so that a batch without changes comes back at once.
WAIT = 0.1


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("change streams need a replica set or a sharded cluster")


@pytest.fixture
async def items(collection: bsonic.Collection) -> bsonic.Collection:
    """The test's collection, created before the streams open."""
    await collection.insert_one({"_id": 0})
    return collection


async def changes(stream: bsonic.ChangeStream, count: int) -> list[dict[str, Any]]:
    """The next ``count`` changes (within 10 seconds)."""
    seen: list[dict[str, Any]] = []
    async with asyncio.timeout(10):
        while len(seen) < count:
            seen.append(await anext(stream))
    return seen


def kinds(events: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    return [(event["operationType"], event.get("documentKey", {}).get("_id")) for event in events]


async def test_a_standalone_server_refuses_change_streams(items: bsonic.Collection, topology: str) -> None:
    if topology != "standalone":
        pytest.skip("a standalone server refuses change streams")
    for stream in (items.watch(), items.database.watch(), items.database.client.watch_raw_batches()):
        with pytest.raises(bsonic.UnsupportedTopologyError, match="change streams need a replica set") as caught:
            async with stream:
                pass
        assert caught.value.code == 40573
        assert not caught.value.retryable


@pytest.mark.usefixtures("replicated")
async def test_a_collection_stream_reports_its_changes(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        assert repr(stream) == "<bsonic.ChangeStream open>"
        start = stream.resume_token
        assert isinstance(start, bsonic.ResumeToken)
        assert await stream.try_next() is None  # nothing changed yet
        await items.insert_one({"_id": 1, "name": "Ada"})
        await items.update_one({"_id": 1}, {"$set": {"name": "Ada Lovelace"}})
        await items.replace_one({"_id": 1}, {"name": "Grace"})
        await items.delete_one({"_id": 1})
        seen = await changes(stream, 4)
        assert kinds(seen) == [("insert", 1), ("update", 1), ("replace", 1), ("delete", 1)]
        assert seen[0]["fullDocument"] == {"_id": 1, "name": "Ada"}
        assert seen[1]["updateDescription"]["updatedFields"] == {"name": "Ada Lovelace"}
        assert "fullDocument" not in seen[1]
        assert seen[0]["ns"] == {"db": items.database.name, "coll": items.name}
        assert isinstance(seen[0]["clusterTime"], bsonic.Timestamp)
        assert stream.resume_token not in (None, start)
    assert not stream.alive
    assert repr(stream) == "<bsonic.ChangeStream closed>"


@pytest.mark.usefixtures("replicated")
async def test_pipelines_filter_and_reshape_the_events(items: bsonic.Collection) -> None:
    pipeline = [
        {"$match": {"operationType": "insert", "fullDocument.kind": {"$eq": "order"}}},
        {"$project": {"operationType": 1, "documentKey": 1}},
    ]
    async with items.watch(pipeline, max_await_time=WAIT) as stream:
        await items.insert_many([{"_id": 1, "kind": "note"}, {"_id": 2, "kind": "order"}])
        [change] = await changes(stream, 1)
        assert kinds([change]) == [("insert", 2)]
        assert set(change) == {"_id", "operationType", "documentKey"}


@pytest.mark.usefixtures("replicated")
async def test_full_documents_and_images(items: bsonic.Collection) -> None:
    # Pre- and post-images need the collection to keep them.
    images = items.database["with_images"]
    await items.database.command({"create": images.name, "changeStreamPreAndPostImages": {"enabled": True}})
    await images.insert_one({"_id": 1, "n": 1})
    await items.insert_one({"_id": 1, "n": 1})
    lookup = items.watch(full_document="update_lookup", max_await_time=WAIT)
    both = images.watch(full_document="required", full_document_before_change="required", max_await_time=WAIT)
    async with lookup, both:
        await items.update_one({"_id": 1}, {"$inc": {"n": 1}})
        await images.update_one({"_id": 1}, {"$inc": {"n": 1}})
        [looked_up] = await changes(lookup, 1)
        assert looked_up["fullDocument"] == {"_id": 1, "n": 2}
        [imaged] = await changes(both, 1)
        assert imaged["fullDocumentBeforeChange"] == {"_id": 1, "n": 1}
        assert imaged["fullDocument"] == {"_id": 1, "n": 2}


@pytest.mark.usefixtures("replicated")
async def test_streams_resume_after_a_token_start_after_it_or_at_a_time(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        start = stream.resume_token
        await items.insert_many([{"_id": 1}, {"_id": 2}, {"_id": 3}])
        inserted = await changes(stream, 3)
    assert start is not None
    async with items.watch(resume_after=start, max_await_time=WAIT) as resumed:
        assert kinds(await changes(resumed, 3)) == [("insert", 1), ("insert", 2), ("insert", 3)]
    async with items.watch(start_after=inserted[0]["_id"], max_await_time=WAIT) as resumed:
        assert kinds(await changes(resumed, 2)) == [("insert", 2), ("insert", 3)]
    # From a cluster time: the changes at that time and after (inserts of one batch may share one).
    at = inserted[1]["clusterTime"]
    expected = [change for change in inserted if (change["clusterTime"].time, change["clusterTime"].increment) >= (
        at.time, at.increment)]  # fmt: skip
    async with items.watch(start_at_operation_time=at, max_await_time=WAIT) as resumed:
        assert kinds(await changes(resumed, len(expected))) == kinds(expected)


@pytest.mark.usefixtures("replicated")
async def test_the_resume_token_follows_each_change_read(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        await items.insert_many([{"_id": 1}, {"_id": 2}, {"_id": 3}])
        first = await anext(stream)
        token = stream.resume_token
    # A stream resumed from the token after the first change sees the others.
    async with items.watch(resume_after=token, max_await_time=WAIT) as resumed:
        assert kinds(await changes(resumed, 2)) == [("insert", 2), ("insert", 3)]
    assert first["documentKey"] == {"_id": 1}


@pytest.mark.usefixtures("replicated")
async def test_a_transaction_open_as_a_stream_starts_reports_each_of_its_writes(
    client: bsonic.Client, items: bsonic.Collection
) -> None:
    # Its writes come before the stream (on the in-memory MongoDB, before the first stream of the
    # store), its commit after: each write is an event, an update an update.
    async with client.start_session() as session:
        await session.start_transaction()
        await items.update_one({"_id": 0}, {"$set": {"a": 1}}, session=session)
        await items.insert_one({"_id": 1}, session=session)
        await items.update_one({"_id": 1}, {"$set": {"b": 2}}, session=session)
        async with items.watch(max_await_time=WAIT) as stream:
            await session.commit_transaction()
            seen = await changes(stream, 3)
    assert kinds(seen) == [("update", 0), ("insert", 1), ("update", 1)]
    assert seen[0]["updateDescription"]["updatedFields"] == {"a": 1}
    assert seen[1]["fullDocument"] == {"_id": 1}
    assert seen[2]["updateDescription"]["updatedFields"] == {"b": 2}
    assert len({change["clusterTime"] for change in seen}) == 1
    assert all("lsid" in change and "txnNumber" in change for change in seen)


@pytest.mark.usefixtures("replicated")
async def test_database_and_deployment_streams(items: bsonic.Collection) -> None:
    database = items.database
    client = database.client
    other = database["other"]
    # The deployment's stream sees the changes of every test that runs at once, and the documents that
    # some of them write on purpose (invalid UTF-8 among them): this one reads this test's database only.
    only_ours = [{"$match": {"ns.db": database.name}}]
    async with (
        database.watch(max_await_time=WAIT) as of_database,
        client.watch(only_ours, max_await_time=WAIT) as of_all,
    ):
        await items.insert_one({"_id": 1})
        await other.insert_one({"_id": 2})
        seen = await changes(of_database, 2)
        assert {(event["ns"]["coll"], event["documentKey"]["_id"]) for event in seen} == {(items.name, 1), ("other", 2)}
        everywhere = await changes(of_all, 2)
        assert {(event["ns"]["db"], event["ns"]["coll"], event["documentKey"]["_id"]) for event in everywhere} == {
            (database.name, items.name, 1),
            (database.name, "other", 2),
        }


@pytest.mark.usefixtures("replicated")
async def test_expanded_events_report_creations_indexes_and_collmod(database: bsonic.Database) -> None:
    """``show_expanded_events=True`` adds a collection's creation, its indexes and its ``collMod``s, with its UUID."""
    items = database["items"]
    async with database.watch(show_expanded_events=True, max_await_time=WAIT) as stream:
        await items.insert_one({"_id": 1, "a": {"1": 1}})
        await items.update_one({"_id": 1}, {"$set": {"a.1": 2}})
        await items.create_indexes([bsonic.Index("name")])
        await database.command({"collMod": "items", "index": {"name": "name_1", "hidden": True}})
        await items.drop_index("name_1")
        await items.drop()
        seen = await changes(stream, 7)
    assert [event["operationType"] for event in seen] == [
        "create",
        "insert",
        "update",
        "createIndexes",
        "modify",
        "dropIndexes",
        "drop",
    ]
    assert len({event["collectionUUID"] for event in seen}) == 1
    assert seen[0]["operationDescription"] == {"idIndex": {"v": 2, "key": {"_id": 1}, "name": "_id_"}}
    assert seen[2]["updateDescription"]["disambiguatedPaths"] == {"a.1": ["a", "1"]}
    assert seen[3]["operationDescription"] == {"indexes": [{"v": 2, "key": {"name": 1}, "name": "name_1"}]}
    assert seen[4]["operationDescription"] == {"index": {"name": "name_1", "hidden": True}}
    assert seen[4]["stateBeforeChange"]["indexOptions"] == {"hidden": False}
    hidden = {"v": 2, "key": {"name": 1}, "name": "name_1", "hidden": True}
    assert seen[5]["operationDescription"] == {"indexes": [hidden]}


@pytest.mark.usefixtures("replicated")
async def test_streams_without_expanded_events_leave_them_out(database: bsonic.Database) -> None:
    items = database["items"]
    async with database.watch(max_await_time=WAIT) as stream:
        await items.insert_one({"_id": 1, "a": {"1": 1}})
        await items.update_one({"_id": 1}, {"$set": {"a.1": 2}})
        await items.create_indexes([bsonic.Index("name")])
        await database.command({"create": "names", "viewOn": "items", "pipeline": []})
        await database["names"].drop()
        await items.drop()
        seen = await changes(stream, 3)
        assert await stream.try_next() is None
    assert [event["operationType"] for event in seen] == ["insert", "update", "drop"]
    assert all("collectionUUID" not in event for event in seen)
    assert "disambiguatedPaths" not in seen[1]["updateDescription"]


def invalid_utf8(id: int) -> bsonic.RawDocument:
    """A document with a string that is not valid UTF-8, as another writer's driver may store one."""
    data = bytes(bsonic._core.encode({"_id": id, "title": "MARKER"}))
    return bsonic.RawDocument(data.replace(b"MARKER", b"ab\xff\xfe!!"))


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
@pytest.mark.usefixtures("replicated")
async def test_an_event_that_is_not_valid_utf8_fails_its_own_read_in_every_stream(items: bsonic.Collection) -> None:
    database, client = items.database, items.database.client
    ours = [{"$match": {"ns.db": database.name}}]
    streams = [
        items.watch(max_await_time=WAIT),
        database.watch(max_await_time=WAIT),
        client.watch(ours, max_await_time=WAIT),
    ]
    for stream in streams:
        await stream.start()
    await items.insert_many([{"_id": 1}])
    await items.insert_one(invalid_utf8(2))
    await items.insert_one({"_id": 3})
    try:
        for stream in streams:
            seen: list[Any] = []
            async with asyncio.timeout(10):
                while len(seen) < 3:
                    try:
                        seen.append((await anext(stream))["documentKey"]["_id"])
                    except bsonic.InvalidResponseError:
                        seen.append("unreadable")
            assert seen == [1, "unreadable", 3], stream  # the events around it are read, whatever the batches
            assert stream.alive
    finally:
        for stream in streams:
            await stream.close()


@pytest.mark.usefixtures("replicated")
async def test_raw_batches_and_their_resume_token(items: bsonic.Collection) -> None:
    async with items.watch_raw_batches(max_await_time=WAIT) as stream:
        assert repr(stream) == "<bsonic.RawBatchChangeStream open>"
        start = stream.resume_token
        assert await stream.try_next() is None
        await items.insert_many([{"_id": 1}, {"_id": 2}])
        events: list[dict[str, Any]] = []
        async with asyncio.timeout(10):
            async for batch in stream:
                assert isinstance(batch, bsonic.RawBatch)
                assert len(batch) > 0
                events.extend(batch.decode())
                if len(events) >= 2:
                    break
        assert kinds(events) == [("insert", 1), ("insert", 2)]
        assert stream.resume_token not in (None, start)


@pytest.mark.usefixtures("replicated")
async def test_dropping_the_collection_ends_its_stream(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        await items.drop()
        seen = await changes(stream, 2)
        assert [change["operationType"] for change in seen] == ["drop", "invalidate"]
        assert not stream.alive  # without another read, on a sharded cluster too
        assert [change async for change in stream] == []
        assert await stream.try_next() is None
        invalidated = stream.resume_token
    # start_after goes on after an invalidation: the collection created again.
    async with items.watch(start_after=invalidated, max_await_time=WAIT) as after:
        await items.insert_one({"_id": 5})
        assert kinds(await changes(after, 1)) == [("insert", 5)]


@pytest.mark.usefixtures("replicated")
async def test_dropping_a_database_without_collections_left_ends_its_stream(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # A server keeps a database whose last collection was dropped, or whose collection a transaction
    # created and then aborted, until the database is dropped: that drop is an event.
    await database["items"].insert_one({"_id": 1})
    await database["items"].drop()
    dropping = [database]
    aborted = client[f"{database.name}_aborted"]
    if topology != "sharded":  # a sharded cluster creates no database in a transaction
        async with client.start_session() as session:
            await session.start_transaction()
            await aborted["items"].insert_one({"_id": 1}, session=session)
            await session.abort_transaction()
        dropping.append(aborted)
    try:
        for dropped in dropping:
            async with dropped.watch(max_await_time=WAIT) as stream:
                await dropped.drop()
                seen = await changes(stream, 2)
                assert [change["operationType"] for change in seen] == ["dropDatabase", "invalidate"]
                assert seen[0]["ns"] == {"db": dropped.name}
                assert not stream.alive
    finally:
        await aborted.drop()


@pytest.mark.usefixtures("replicated")
async def test_resumable_errors_are_resumed_without_losing_changes(
    client: bsonic.Client, items: bsonic.Collection, fail_points: FailPoints
) -> None:
    resumed: list[bsonic.Event] = []
    client.on("change_stream.resumed", resumed.append)
    async with items.watch(max_await_time=WAIT) as stream:
        await items.insert_one({"_id": 1})
        assert kinds(await changes(stream, 1)) == [("insert", 1)]
        await items.insert_one({"_id": 2})
        async with fail_points.fail(["getMore"], errorCode=6, errorLabels=["ResumableChangeStreamError"]):
            await items.insert_one({"_id": 3})
            assert kinds(await changes(stream, 2)) == [("insert", 2), ("insert", 3)]
    assert len(resumed) == 1
    assert resumed[0].fields["code"] == "6"
    assert resumed[0].fields["code_name"] == "HostUnreachable"


@pytest.mark.usefixtures("replicated")
async def test_a_stream_that_cannot_be_opened_again_yet_raises_and_tries_again(
    items: bsonic.Collection, fail_points: FailPoints
) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        await items.insert_one({"_id": 1})
        assert kinds(await changes(stream, 1)) == [("insert", 1)]
        await items.insert_one({"_id": 2})
        # The read fails, and so does opening the stream again (a failover that outlasts it): the
        # getMore, the aggregate and the driver's retry of it (a retryable read).
        resumable = {"errorCode": 6, "errorLabels": ["ResumableChangeStreamError"]}
        async with fail_points.fail(["getMore", "aggregate"], times=3, **resumable):
            with pytest.raises(bsonic.BsonicError) as caught:
                await stream.try_next()
        assert caught.value.code == 6
        assert stream.alive
        # The next read opens it again where it was.
        assert kinds(await changes(stream, 1)) == [("insert", 2)]


async def test_the_client_timeout_leaves_out_the_wait_for_changes(
    mongodb_uri: str, items: bsonic.Collection, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("change streams need a replica set or a sharded cluster")
    # The timeout leaves room for a new client's first command on a loaded machine.
    async with bsonic.Client(mongodb_uri, timeout=1) as client:
        collection = client[items.database.name][items.name]
        async with collection.watch(max_await_time=1.5) as stream:
            assert await stream.try_next() is None  # waited 1.5 s for changes, beyond the timeout


@pytest.mark.usefixtures("replicated")
async def test_other_errors_end_the_stream(items: bsonic.Collection, fail_points: FailPoints) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        await items.insert_one({"_id": 1})
        await changes(stream, 1)
        async with fail_points.fail(["getMore"], errorCode=280):  # ChangeStreamFatalError
            with pytest.raises(bsonic.CommandError) as caught:
                await stream.try_next()
        assert caught.value.code == 280
        assert not stream.alive
        token = stream.resume_token
    # The token goes on where the failed stream stopped.
    await items.insert_one({"_id": 2})
    async with items.watch(resume_after=token, max_await_time=WAIT) as resumed:
        assert kinds(await changes(resumed, 1)) == [("insert", 2)]


@pytest.mark.usefixtures("replicated")
async def test_a_read_cancelled_once_its_changes_came_loses_none(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=WAIT) as stream:
        token = stream.resume_token
        await items.insert_many([{"_id": n} for n in range(1, 6)])
        await cancel_once_answered(anext(stream))
        assert stream.resume_token == token  # nothing was read yet
        assert kinds(await changes(stream, 5)) == [("insert", n) for n in range(1, 6)]
    async with items.watch_raw_batches(max_await_time=WAIT) as raw:
        await items.insert_many([{"_id": n} for n in range(6, 9)])
        await cancel_once_answered(anext(raw))
        seen: list[Any] = []
        async with asyncio.timeout(10):
            while len(seen) < 3:
                seen.extend(kinds((await anext(raw)).decode()))
        assert seen == [("insert", n) for n in range(6, 9)]


@pytest.mark.usefixtures("replicated")
async def test_closing_a_stream_while_a_read_waits_ends_the_read(items: bsonic.Collection) -> None:
    for stream in (items.watch(max_await_time=0.5), items.watch_raw_batches(max_await_time=0.5)):
        await stream.start()
        read = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.05)  # the read waits for changes
        await stream.close()
        with pytest.raises(StopAsyncIteration):
            await read


@pytest.mark.usefixtures("replicated")
@pytest.mark.server("connection pools: the in-memory MongoDB has none")
async def test_closing_a_stream_while_a_read_waits_gives_its_connection_back(
    client: bsonic.Client, items: bsonic.Collection
) -> None:
    def in_use() -> int:
        return sum(pool.in_use for pool in client.metrics().pools)

    for stream in (items.watch(max_await_time=1), items.watch_raw_batches(max_await_time=1)):
        await stream.start()
        # Held, as a reference to the stream may be: close() must not need it freed.
        core = stream._core
        read = asyncio.create_task(anext(stream))
        async with asyncio.timeout(10):
            while not in_use():  # noqa: ASYNC110 - the read's getMore checks out a connection
                await asyncio.sleep(0.005)
        await stream.close()  # cancels the read's getMore, which the server holds while no change comes
        with pytest.raises(StopAsyncIteration):
            await read
        async with asyncio.timeout(10):
            while in_use():  # noqa: ASYNC110 - the pool has nothing to wait on
                await asyncio.sleep(0.01)
        assert core is not None


def test_a_batch_lost_as_its_event_loop_stopped_is_reported(connect: Connect, topology: str) -> None:
    if topology == "standalone":
        pytest.skip("change streams need a replica set or a sharded cluster")
    client = connect()
    database = f"bsonic_lost_changes_{bsonic.ObjectId()}"
    items = client[database]["items"]
    reads: list[asyncio.Task[Any]] = []

    async def leave() -> bsonic.ChangeStream:
        await items.insert_one({"_id": 0})
        stream = await items.watch(max_await_time=0.5).start()
        reads.append(asyncio.create_task(anext(stream)))
        await asyncio.sleep(0.05)  # the read waits for changes
        return stream  # stopping the loop cancels the read and its fetch

    stream = asyncio.run(leave())
    assert reads[0].cancelled()

    async def read_again() -> None:
        try:
            for _ in range(2):
                with pytest.raises(RuntimeError, match="the change stream lost a batch"):
                    await anext(stream)
        finally:
            await stream.close()
            await client.drop_database(database)
            await client.close()

    asyncio.run(read_again())


@pytest.mark.usefixtures("replicated")
async def test_cancelling_a_read_leaves_the_stream_usable(items: bsonic.Collection) -> None:
    async with items.watch(max_await_time=0.5) as stream:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await anext(stream)
        await items.insert_one({"_id": 1})
        assert kinds(await changes(stream, 1)) == [("insert", 1)]
