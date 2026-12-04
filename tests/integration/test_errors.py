"""How server errors reach Python: classes, codes, labels, retries, time limits.

Most failures here are made with the server's ``failCommand`` fail point (see ``FailPoints`` in
conftest.py), limited to the test client's ``appName``.
"""

from __future__ import annotations

import asyncio

import pytest

import bsonic
from tests.integration.conftest import FailPoints


async def test_command_errors_keep_the_servers_code(collection: bsonic.Collection, fail_points: FailPoints) -> None:
    async with fail_points.fail(["find"], errorCode=2):  # BadValue
        with pytest.raises(bsonic.CommandError) as caught:
            await collection.find_one({})
    error = caught.value
    assert (error.code, error.code_name, error.operation) == (2, "BadValue", "find_one")
    assert not error.retryable
    assert str(error).startswith("find_one: ")


async def test_reads_are_retried_once_after_a_network_error(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    await collection.insert_one({"_id": 1})
    async with fail_points.fail(["find"], closeConnection=True):
        assert await collection.find_one({"_id": 1}) == {"_id": 1}


async def test_a_network_error_that_persists_is_retryable(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    async with fail_points.fail(["find"], times=2, closeConnection=True):
        with pytest.raises(bsonic.NetworkError) as caught:
            await collection.find_one({})
    assert caught.value.retryable


async def test_writes_are_retried_once_where_mongodb_makes_it_safe(
    collection: bsonic.Collection, fail_points: FailPoints, topology: str
) -> None:
    async with fail_points.fail(["insert"], errorCode=6, errorLabels=["RetryableWriteError"]):  # HostUnreachable
        if topology == "standalone":  # no retryable writes without a replica set
            # The driver checks a connection out for the retry before it finds that a standalone
            # server takes none: a retryable error may have ended a retry, so the outcome is unknown.
            with pytest.raises(bsonic.WriteOutcomeUnknownError) as caught:
                await collection.insert_one({"_id": 1})
            assert not caught.value.retryable
            cause = caught.value.__cause__
            assert isinstance(cause, bsonic.ServerError)
            assert cause.retryable
            assert "RetryableWriteError" in cause.labels
        else:
            await collection.insert_one({"_id": 1})
    assert await collection.count_documents({"_id": 1}) == (0 if topology == "standalone" else 1)


async def test_a_write_whose_answer_was_lost_has_an_unknown_outcome(
    collection: bsonic.Collection, fail_points: FailPoints, topology: str
) -> None:
    # The server closes the connection before it runs the command, on the retry too: neither
    # attempt was applied, and nothing tells the client so.
    async with fail_points.fail(["insert", "update", "delete"], times=6, closeConnection=True):
        with pytest.raises(bsonic.WriteOutcomeUnknownError) as caught:
            await collection.insert_one({"_id": 1})
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await collection.update_many({}, {"$inc": {"n": 1}})
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await collection.delete_one({"_id": 1})
    error = caught.value
    assert (error.operation, error.retryable) == ("insert_one", False)
    assert isinstance(error.__cause__, bsonic.NetworkError)
    assert "may have been applied" in str(error)
    assert await collection.count_documents() == 0


async def test_a_write_refused_before_it_was_sent_keeps_its_error(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    async with fail_points.fail(["insert"], errorCode=2):  # BadValue: an answer
        with pytest.raises(bsonic.CommandError):
            await collection.insert_one({"_id": 1})
    with pytest.raises(bsonic.InvalidDocumentError):  # refused before it was sent
        await collection.insert_one({"tags": {"a"}})


async def test_write_concern_errors_say_the_write_was_applied(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    write_concern_error = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}
    async with fail_points.fail(["insert"], writeConcernError=write_concern_error):
        with pytest.raises(bsonic.WriteConcernError) as caught:
            await collection.insert_one({"_id": 1})
    assert caught.value.code == 64
    assert await collection.count_documents({"_id": 1}) == 1


async def test_server_time_limits_raise_operation_timeouts(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    async with fail_points.fail(["find"], errorCode=50):  # MaxTimeMSExpired
        with pytest.raises(bsonic.OperationTimeoutError) as caught:
            await collection.find({}, max_time=5).to_list()
    assert caught.value.code == 50
    assert caught.value.retryable


async def test_the_client_timeout_leaves_a_sent_write_unknown(
    mongodb_uri: str, app_name: str, fail_points: FailPoints, database: bsonic.Database
) -> None:
    await database["items"].insert_one({"_id": 1})
    async with bsonic.Client(mongodb_uri, app_name=app_name, timeout=0.2) as client:
        collection = client[database.name]["items"]
        async with fail_points.fail(["update"], blockConnection=True, blockTimeMS=600):
            with pytest.raises(bsonic.WriteOutcomeUnknownError, match="the client's timeout expired") as caught:
                await collection.update_one({"_id": 1}, {"$inc": {"n": 1}})
        cause = caught.value.__cause__
        assert isinstance(cause, bsonic.OperationTimeoutError)
        assert cause.code is None


async def test_a_cancelled_write_that_was_sent_finishes_and_reports_its_outcome(
    mongodb_uri: str, app_name: str, fail_points: FailPoints, database: bsonic.Database
) -> None:
    await database["items"].insert_one({"_id": 0})
    async with bsonic.Client(mongodb_uri, app_name=app_name) as client:
        reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
        client.on("operation.cancelled", reported.put_nowait)
        collection = client[database.name]["items"]
        async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=400):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):
                    await collection.insert_one({"_id": 1})
            event = await asyncio.wait_for(reported.get(), 10)
        assert event.fields["outcome"] == "applied"
        assert (event.fields["operation"], event.fields["database"]) == ("insert_one", database.name)
        assert event.level == "warning"
        assert await collection.count_documents({"_id": 1}) == 1


async def test_a_cancelled_write_not_sent_yet_is_never_sent(
    mongodb_uri: str, app_name: str, fail_points: FailPoints, database: bsonic.Database
) -> None:
    await database["items"].insert_one({"_id": 0})
    async with bsonic.Client(mongodb_uri, app_name=app_name, max_pool_size=1) as client:
        reported: list[bsonic.Event] = []
        client.on("operation.cancelled", reported.append)
        collection = client[database.name]["items"]
        await collection.find_one({})  # the pool's only connection is open
        async with fail_points.fail(["find"], blockConnection=True, blockTimeMS=400):
            # The find holds the only connection: the insert waits for it, and is cancelled first.
            reading = asyncio.create_task(collection.find_one({}))
            await asyncio.sleep(0.05)
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):
                    await collection.insert_one({"_id": 1})
            await reading
        assert await collection.count_documents({"_id": 1}) == 0
        assert reported == []


async def test_the_client_timeout_interrupts_a_blocked_command(
    mongodb_uri: str, app_name: str, fail_points: FailPoints, database: bsonic.Database
) -> None:
    # Set up without the timeout: a new client's first write (discovering the server, creating
    # the collection) may take longer than it on a loaded machine.
    await database["items"].insert_one({"_id": 1})
    async with bsonic.Client(mongodb_uri, app_name=app_name, timeout=0.5) as client:
        collection = client[database.name]["items"]
        # Turning the fail point off waits for the blocked command: block it no longer than needed.
        async with fail_points.fail(["find"], blockConnection=True, blockTimeMS=1500):
            with pytest.raises(bsonic.OperationTimeoutError, match="client's timeout"):
                await collection.find_one({"_id": 1})
        assert await collection.find_one({"_id": 1}) == {"_id": 1}


async def test_errors_of_cursors_name_get_more(collection: bsonic.Collection, fail_points: FailPoints) -> None:
    await collection.insert_many([{"n": n} for n in range(10)])
    cursor = collection.find({}, batch_size=2)
    assert len(await cursor.to_list(2)) == 2
    async with fail_points.fail(["getMore"], errorCode=2):
        with pytest.raises(bsonic.CommandError) as caught:
            await cursor.to_list()
    assert caught.value.operation == "get_more"


async def test_a_cursor_whose_query_failed_runs_it_again(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    await collection.insert_many([{"n": n} for n in range(5)])
    cursor = collection.find({}, sort={"n": 1}, batch_size=2)
    raw = collection.find_raw_batches({}, sort={"n": 1}, batch_size=2)
    async with fail_points.fail(["find"], times=2, errorCode=2):
        with pytest.raises(bsonic.CommandError):
            await cursor.to_list()
        with pytest.raises(bsonic.CommandError):
            await raw.to_list()
    assert cursor.alive
    assert raw.alive
    # Nothing was read: the next read runs the query again.
    assert [document["n"] for document in await cursor.to_list()] == [0, 1, 2, 3, 4]
    assert [len(batch) for batch in await raw.to_list()] == [2, 2, 1]


async def test_a_cursor_whose_first_read_was_cancelled_runs_the_query_again(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    await collection.insert_many([{"n": n} for n in range(3)])
    cursor = collection.find({}, sort={"n": 1})
    async with fail_points.fail(["find"], blockConnection=True, blockTimeMS=300):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(cursor.to_list(), timeout=0.05)
    assert [document["n"] for document in await cursor.to_list()] == [0, 1, 2]


async def test_values_bson_cannot_store_are_refused_before_sending(collection: bsonic.Collection) -> None:
    with pytest.raises(bsonic.InvalidDocumentError, match=r"document.tags: BSON has no set type"):
        await collection.insert_one({"tags": {"a", "b"}})
    with pytest.raises(bsonic.InvalidDocumentError, match=r"documents\[1\]"):
        await collection.insert_many([{"ok": 1}, {"bad": object()}])
    with pytest.raises(bsonic.InvalidDocumentError, match="filter"):
        await collection.find_one({"$where": {1, 2}})
    assert await collection.count_documents() == 0
