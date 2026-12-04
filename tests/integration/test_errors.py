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


async def test_duplicate_keys_carry_the_key_where_the_servers_reply_reaches_bsonic(
    collection: bsonic.Collection,
) -> None:
    await collection.create_index("email", unique=True)
    await collection.insert_many([{"_id": 1, "email": "a@example.com"}, {"_id": 2, "email": "b@example.com"}])
    # Inserts name the index only: the driver keeps nothing else of the server's reply to them.
    with pytest.raises(bsonic.DuplicateKeyError) as inserted:
        await collection.insert_one({"_id": 3, "email": "a@example.com"})
    assert (inserted.value.index_name, inserted.value.key_pattern, inserted.value.key_value) == ("email_1", None, None)
    with pytest.raises(bsonic.BulkWriteError) as many:
        await collection.insert_many([{"_id": 3, "email": "a@example.com"}])
    (refused,) = many.value.write_errors
    assert isinstance(refused, bsonic.DuplicateKeyError)
    assert (refused.index_name, refused.key_pattern, refused.key_value) == ("email_1", None, None)
    # Updates, replacements and findAndModify carry the key pattern and the key.
    changes = [
        lambda: collection.update_one({"_id": 2}, {"$set": {"email": "a@example.com"}}),
        lambda: collection.replace_one({"_id": 2}, {"email": "a@example.com"}),
        lambda: collection.find_one_and_update({"_id": 2}, {"$set": {"email": "a@example.com"}}),
    ]
    for change in changes:
        with pytest.raises(bsonic.DuplicateKeyError) as changed:
            await change()
        assert (changed.value.index_name, changed.value.key_pattern) == ("email_1", {"email": 1})
        assert changed.value.key_value == {"email": "a@example.com"}
        assert "a@example.com" not in str(changed.value)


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
            with pytest.raises(bsonic.ServerError) as caught:
                await collection.insert_one({"_id": 1})
            assert caught.value.retryable
            assert "RetryableWriteError" in caught.value.labels
        else:
            await collection.insert_one({"_id": 1})
    assert await collection.count_documents({"_id": 1}) == (0 if topology == "standalone" else 1)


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
