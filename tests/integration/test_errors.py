"""How server errors reach Python: classes, codes, labels, retries, time limits.

Most failures here are made with the server's ``failCommand`` fail point (see ``FailPoints`` in
conftest.py), limited to the test client's ``appName``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import pickle
import re

import pytest

import bsonic
from tests.integration.conftest import (
    FailPoints,
    cancel_once_answered,
    cancel_once_handed_over,
    cancel_once_held,
    cancelled_event,
)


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
        if topology == "standalone":  # no retryable writes without a replica set: the answer says what happened
            with pytest.raises(bsonic.ServerError) as caught:
                await collection.insert_one({"_id": 1})
            assert caught.value.retryable
            assert "RetryableWriteError" in caught.value.labels
        else:
            await collection.insert_one({"_id": 1})
    assert await collection.count_documents({"_id": 1}) == (0 if topology == "standalone" else 1)
    if topology != "standalone":
        # The answer to a retry that failed too says nothing of the attempt before it.
        async with fail_points.fail(["insert"], times=2, errorCode=6, errorLabels=["RetryableWriteError"]):
            with pytest.raises(bsonic.WriteOutcomeUnknownError) as unknown:
                await collection.insert_one({"_id": 2})
        assert (unknown.value.code, unknown.value.retryable) == (6, False)
        assert isinstance(unknown.value.__cause__, bsonic.ServerError)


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


#: The largest document MongoDB stores (`maxBsonObjectSize`).
MAX_DOCUMENT = 16 * 1024 * 1024


async def test_a_document_too_large_for_the_server_is_refused_before_it_is_sent(collection: bsonic.Collection) -> None:
    # bsonic refuses it once the document is encoded (the driver would, once it has a connection): nothing was sent.
    with pytest.raises(bsonic.DocumentTooLargeError, match="must be within 16777216 bytes") as caught:
        await collection.insert_one({"blob": b"x" * MAX_DOCUMENT})
    assert caught.value.__cause__ is None
    assert isinstance(caught.value, bsonic.ValidationError)
    assert caught.value.operation == "insert_one"
    assert caught.value._event_kind == "invalid_argument"  # type: ignore[attr-defined]
    assert "maxBsonObjectSize" in str(caught.value)
    assert "keep a reference" in str(caught.value)
    # {"_id": 1, "blob": b"..."}: 4 bytes of length, 9 of the id, 11 of the blob's header and a NUL.
    with pytest.raises(bsonic.DocumentTooLargeError, match="the document is 16777217 bytes"):
        await collection.insert_one({"_id": 1, "blob": b"x" * (MAX_DOCUMENT - 4 - 9 - 11 - 1 + 1)})
    with pytest.raises(bsonic.DocumentTooLargeError, match="16777216 bytes") as many:
        await collection.insert_many([{"_id": 2}, {"_id": 3, "blob": b"x" * MAX_DOCUMENT}, {"_id": 4}], ordered=False)
    assert many.value.operation == "insert_many"
    with pytest.raises(bsonic.DocumentTooLargeError, match="replacement document must be within 16777216 bytes"):
        await collection.replace_one({"_id": {"$eq": 1}}, {"blob": b"x" * MAX_DOCUMENT})
    with pytest.raises(bsonic.DocumentTooLargeError, match="replacement document must be within 16777216 bytes"):
        await collection.find_one_and_replace({"_id": {"$eq": 1}}, {"blob": b"x" * MAX_DOCUMENT})
    # An update whose own document is over the limit could never be stored either (#601).
    with pytest.raises(bsonic.DocumentTooLargeError, match="update document must be within 16777216 bytes") as update:
        await collection.update_one({"_id": {"$eq": 1}}, {"$set": {"blob": b"x" * MAX_DOCUMENT}}, upsert=True)
    assert (update.value.operation, update.value.code) == ("update_one", None)
    with pytest.raises(bsonic.DocumentTooLargeError, match="update document must be within 16777216 bytes"):
        await collection.update_many({}, [{"$set": {"blob": b"x" * MAX_DOCUMENT}}])
    with pytest.raises(bsonic.DocumentTooLargeError, match="update document must be within 16777216 bytes"):
        await collection.find_one_and_update({"_id": {"$eq": 1}}, {"$set": {"blob": b"x" * MAX_DOCUMENT}}, upsert=True)
    assert await collection.count_documents() == 0


async def test_the_message_of_a_document_too_large_never_holds_its_values(collection: bsonic.Collection) -> None:
    secret = "ada@example.com"
    with pytest.raises(bsonic.DocumentTooLargeError) as caught:
        await collection.insert_one({"email": secret, "blob": b"x" * MAX_DOCUMENT})
    assert secret not in str(caught.value)
    assert secret not in repr(caught.value)


async def test_a_document_too_large_lists_its_problem_in_errors(collection: bsonic.Collection) -> None:
    # A handler that answers with .errors has a reason (#600): the whole document's.
    with pytest.raises(bsonic.DocumentTooLargeError) as caught:
        await collection.insert_one({"blob": b"x" * MAX_DOCUMENT})
    (problem,) = caught.value.errors
    assert problem == bsonic.FieldError("__model__", str(caught.value).removeprefix("insert_one: "))
    assert problem.message.startswith("insert document must be within 16777216 bytes")
    with pytest.raises(bsonic.ValidationError) as refused:
        await collection.update_one({}, {"name": "x"})
    assert [problem.path for problem in refused.value.errors] == ["__model__"]
    assert refused.value.errors[0].message.startswith("an update must contain only update operators")


async def test_a_document_too_large_error_pickles_like_the_other_errors(collection: bsonic.Collection) -> None:
    with pytest.raises(bsonic.DocumentTooLargeError) as caught:
        await collection.insert_one({"blob": b"x" * MAX_DOCUMENT})
    for copied in (pickle.loads(pickle.dumps(caught.value)), copy.copy(caught.value), copy.deepcopy(caught.value)):
        assert type(copied) is bsonic.DocumentTooLargeError
        assert str(copied) == str(caught.value)
        assert (copied.operation, copied.retryable, copied.index) == ("insert_one", False, None)


async def test_inserts_refuse_ids_that_are_not_valid_for_storage(collection: bsonic.Collection) -> None:
    # An _id is stored as given: no operators at any depth (but a DBRef's fields), no arrays or regexes.
    refused = [
        ({"$gt": 1}, 52, "$gt is not valid for storage"),
        ({"a": [[{"$b": 1}]]}, 52, "$b is not valid for storage"),
        ({"$ref": "c", "$id": 1, "$where": 1}, 52, "$where is not valid for storage"),
        ({"$id": 1, "$ref": "c"}, 52, "$id is not valid for storage"),
        ({"a": 1, "$ref": "c", "$id": 1}, 52, "$ref is not valid for storage"),
        ({"$ref": "c", "$id": 1, "$db": 1}, 52, "$db is not valid for storage"),
        ([1], 53, "The '_id' value cannot be of type array"),
        (bsonic.Regex("x"), 53, "The '_id' value cannot be of type regex"),
    ]
    for value, code, message in refused:
        with pytest.raises(bsonic.WriteError, match=re.escape(message)) as caught:
            await collection.insert_one({"_id": value})
        assert caught.value.code == code
        with pytest.raises(bsonic.BulkWriteError) as many:
            await collection.insert_many([{"_id": "before"}, {"_id": value}, {"_id": "after"}], ordered=False)
        (error,) = many.value.write_errors
        assert (error.index, error.code) == (1, code)
        await collection.delete_many({})
    # A DBRef is a valid _id, and so is a document whose fields hold one; the server does not look into $id.
    for value in (
        {"$ref": "c", "$id": 1},
        {"$ref": "c", "$id": 1, "$db": "d"},
        {"a": {"$ref": "c", "$id": 1}},
        {"$ref": "c", "$id": {"$x": 1}},
    ):
        await collection.insert_one({"_id": value})
    assert await collection.count_documents() == 4


async def test_updates_whose_document_would_be_too_large_are_refused_by_the_server(
    client: bsonic.Client, collection: bsonic.Collection
) -> None:
    # (Documents near 16 MiB don't fit the small storage cache of the test replica sets: none is stored.)
    # (An update whose own document is over 16 MiB is refused before it is sent: these fit, and grow it past that.)
    await collection.insert_one({"_id": 1, "padding": b"x" * 1024})
    blob = b"x" * (MAX_DOCUMENT - 512)
    newer = await client.server_version() >= (9, 0)  # the plan executor reports it, as BSONObjectTooLarge
    code, prefix = (10334, "Plan executor error during update :: caused by :: ") if newer else (17419, "")
    with pytest.raises(bsonic.DocumentTooLargeError) as updated:
        await collection.update_one({"_id": {"$eq": 1}}, {"$set": {"blob": blob}})
    assert isinstance(updated.value, bsonic.ValidationError)
    assert not isinstance(updated.value, bsonic.WriteError)
    assert updated.value._event_kind == "write"  # type: ignore[attr-defined]  # what telemetry names it
    assert updated.value.code == code
    assert str(updated.value) == f"update_one: {prefix}Resulting document after update is larger than 16777216"
    with pytest.raises(bsonic.DocumentTooLargeError) as upserted:
        await collection.update_one(
            {"_id": {"$eq": 2}, "padding": {"$eq": b"x" * 1024}}, {"$set": {"blob": blob}}, upsert=True
        )
    assert upserted.value.code == (10334 if newer else 17420)
    assert str(upserted.value) == f"update_one: {prefix}Document to upsert is larger than 16777216"
    with pytest.raises(bsonic.DocumentTooLargeError) as found:
        await collection.find_one_and_update({"_id": {"$eq": 1}}, {"$set": {"blob": blob}})
    assert str(found.value) == (
        "find_one_and_update: Plan executor error during findAndModify :: caused by :: "
        "Resulting document after update is larger than 16777216"
    )
    assert await collection.find({}, projection={"padding": False}).to_list() == [{"_id": 1}]


async def test_errors_of_find_and_modify_as_it_runs_name_its_plan_executor(collection: bsonic.Collection) -> None:
    await collection.insert_one({"_id": 1, "name": "Ada"})
    with pytest.raises(bsonic.CommandError) as caught:
        await collection.find_one_and_update({"_id": {"$eq": 1}}, {"$inc": {"name": 1}})
    assert caught.value.code == 14
    assert str(caught.value).startswith(
        "find_one_and_update: Plan executor error during findAndModify :: caused by :: Cannot apply $inc to a value"
    )
    with pytest.raises(bsonic.CommandError) as upserted:
        await collection.find_one_and_update({"_id": {"$eq": 2}, "name": "Bo"}, {"$inc": {"name": 1}}, upsert=True)
    assert str(upserted.value).startswith(
        "find_one_and_update: Plan executor error during findAndModify :: caused by :: Cannot apply $inc to a value"
    )


async def test_write_concern_errors_say_the_write_was_applied(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    write_concern_error = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}
    async with fail_points.fail(["insert"], writeConcernError=write_concern_error):
        with pytest.raises(bsonic.WriteConcernError) as caught:
            await collection.insert_one({"_id": 1})
    assert caught.value.code == 64
    assert await collection.count_documents({"_id": 1}) == 1


async def test_write_concern_errors_are_not_retryable_whatever_their_code(
    collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    # The driver retries a write on ExceededTimeLimit (the server recognizes its retry), so the
    # error comes twice; a call made again would apply the write a second time.
    write_concern_error = {"code": 262, "codeName": "ExceededTimeLimit", "errmsg": "waiting for replication"}
    async with fail_points.fail(["insert"], times=2, writeConcernError=write_concern_error):
        with pytest.raises(bsonic.WriteConcernError) as caught:
            await collection.insert_one({"_id": 1})
    assert caught.value.code == 262
    assert not caught.value.retryable
    async with fail_points.fail(["insert"], times=2, writeConcernError=write_concern_error):
        with pytest.raises(bsonic.BulkWriteError) as bulk:
            await collection.insert_many([{"_id": 2}, {"_id": 3}])
    assert bulk.value.write_concern_error is not None
    assert bulk.value.write_concern_error.code == 262
    assert not bulk.value.retryable
    assert await collection.count_documents() == 3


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
    async with bsonic.Client(mongodb_uri, app_name=app_name, timeout=0.5) as client:
        collection = client[database.name]["items"]
        # Connected first: a new client's first call (discovering the server, opening a connection)
        # may outlast the timeout on a loaded machine, before the write is sent, and so may this read,
        # which the client's discovery outlives: it is read again. The block outlasts the timeout by a
        # second, which a stalled runner cannot make up.
        for _ in range(20):
            with contextlib.suppress(bsonic.OperationTimeoutError):
                assert await collection.find_one({"_id": 1}) == {"_id": 1}
                break
        else:
            pytest.fail("the client did not connect within 20 attempts")
        async with fail_points.fail(["update"], blockConnection=True, blockTimeMS=1500):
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
        # Long enough that the cancellation comes while the server holds the write, on a loaded machine too.
        async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=1000):
            await cancel_once_held(collection.insert_one({"_id": 1}), fail_points)
            event = await cancelled_event(reported)
        assert event.fields["outcome"] == "applied"
        assert (event.fields["operation"], event.fields["database"]) == ("insert_one", database.name)
        assert event.level == "warning"
        assert await collection.count_documents({"_id": 1}) == 1


async def test_a_write_cancelled_once_it_finished_reports_its_outcome(
    client: bsonic.Client, collection: bsonic.Collection
) -> None:
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    client.on("operation.cancelled", reported.put_nowait)
    await collection.insert_one({"_id": 1})
    for cancel in (cancel_once_answered, cancel_once_handed_over):
        await cancel(collection.insert_one({"_id": cancel.__name__}), client)
        applied = await asyncio.wait_for(reported.get(), 10)
        assert (applied.fields["outcome"], applied.fields["operation"]) == ("applied", "insert_one"), cancel
        assert (applied.fields["database"], applied.fields["collection"]) == (collection.database.name, "items")
        assert applied.level == "warning"
        await cancel(collection.insert_one({"_id": 1}), client)
        refused = await asyncio.wait_for(reported.get(), 10)
        assert (refused.fields["outcome"], refused.fields["error"], refused.fields["code"]) == (
            "refused",
            "duplicate_key",
            "11000",
        ), cancel
        await cancel(collection.update_one({"_id": 1}, {"$inc": {"n": 1}}), client)
        updated = await asyncio.wait_for(reported.get(), 10)
        assert (updated.fields["outcome"], updated.fields["operation"]) == ("applied", "update_one"), cancel
    assert await collection.count_documents() == 3
    assert (await collection.find_one({"_id": 1}) or {}).get("n") == 2
    assert reported.empty()


async def test_a_cancelled_write_not_sent_yet_is_never_sent(
    mongodb_uri: str, app_name: str, fail_points: FailPoints, database: bsonic.Database
) -> None:
    await database["items"].insert_one({"_id": 0})
    async with bsonic.Client(mongodb_uri, app_name=app_name, max_pool_size=1) as client:
        reported: list[bsonic.Event] = []
        client.on("operation.cancelled", reported.append)
        collection = client[database.name]["items"]
        await collection.find_one({})  # the pool's only connection is open
        # The find holds the only connection: the insert waits for it, and is cancelled first. It
        # is cancelled once it waits, not after a fixed time: on a loaded runner the wait for the
        # fail point ended so late that the find's block ended within the insert's 100 ms.
        async with fail_points.fail(["find"], blockConnection=True, blockTimeMS=1000):
            reading = asyncio.create_task(collection.find_one({}))
            await fail_points.entered()
            inserting = asyncio.create_task(collection.insert_one({"_id": 1}))
            async with asyncio.timeout(30):
                while not any(pool.pending for pool in client.metrics().pools):
                    if reading.done():
                        break
                    await asyncio.sleep(0.001)
            assert not reading.done(), "the find no longer holds the connection: the insert did not wait for it"
            inserting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await inserting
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
    # The block outlasts the wait by 0.75 s: a stalled event loop could otherwise hand the answer
    # over before the expired wait cancels the read.
    async with fail_points.fail(["find"], blockConnection=True, blockTimeMS=800):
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
