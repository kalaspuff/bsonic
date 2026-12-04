"""bsonic.testing: the in-memory MongoDB, its faults and its helpers (no server needed)."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

import bsonic
from bsonic import Attr, field
from bsonic.testing import MemoryStore, capture_events, clear_faults, inject_fault, memory_client, purge_expired


class Counter(bsonic.Model, collection="counters"):
    n: Attr[int] = field(default=0)


async def test_a_memory_client_answers_as_the_release_and_topology_it_follows() -> None:
    async with memory_client() as client:
        assert await client.server_version() == (8, 0, 0)
        assert isinstance(client.store, MemoryStore)
        assert repr(client) == "<bsonic.Client memory>"
        assert repr(client.store) == "<bsonic.testing.MemoryStore MongoDB 8.0 replica_set>"
        items = client["shop"]["items"]
        await items.insert_one({"_id": 1, "name": "pen"})
        assert await items.find_one({"name": "pen"}) == {"_id": 1, "name": "pen"}
        assert await client.list_database_names() == ["shop"]
    async with memory_client(server_version="7.0", topology="standalone") as client:
        assert await client.server_version() == (7, 0, 0)
        store = client.store
        assert store is not None
        assert (store.server_version, store.topology, store.transaction_lifetime) == ("7.0.0", "standalone", 60.0)
        async with client.start_session() as session:
            with pytest.raises(bsonic.UnsupportedTopologyError):
                await session.start_transaction()


async def test_clients_of_one_store_share_its_data_until_it_is_reset() -> None:
    store = MemoryStore()
    async with memory_client(store=store) as first, memory_client(store=store, app_name="second") as second:
        await first["db"]["c"].insert_one({"_id": 1})
        assert await second["db"]["c"].count_documents({}) == 1
        store.reset()
        assert await second["db"]["c"].count_documents({}) == 0
    async with memory_client() as other:
        assert await other.list_database_names() == []


def test_the_store_and_its_options_are_checked() -> None:
    with pytest.raises(ValueError, match="MemoryStore"):
        memory_client(store=MemoryStore(), server_version="7.0")
    with pytest.raises(bsonic.ConfigurationError):
        MemoryStore(server_version="6.0")
    with pytest.raises(bsonic.ConfigurationError, match="topology"):
        MemoryStore(topology="sharded")
    with pytest.raises(bsonic.ConfigurationError, match="transaction_lifetime"):
        MemoryStore(transaction_lifetime=0)
    with pytest.raises(TypeError, match="MemoryStore"):
        bsonic.Client(store="memory")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="in-memory"):
        inject_fault(bsonic.Client("mongodb://localhost:1"), error="not_primary")


async def test_a_retryable_error_is_retried_once_and_sticks_with_times_2() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        inject_fault(client, commands="insert", error="not_primary")
        await items.insert_one({"_id": 1})
        assert client.store is not None
        assert client.store.pending_faults == 0
        inject_fault(client, commands="insert", error="NotWritablePrimary", times=2)
        with pytest.raises(bsonic.BsonicError) as raised:
            await items.insert_one({"_id": 2})
        assert raised.value.code == 10107
        assert "RetryableWriteError" in raised.value.labels
        assert await items.count_documents({}) == 1


async def test_an_error_that_is_not_retryable_fails_the_command_without_running_it() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        inject_fault(client, commands=["update"], error=2, message="refused here")
        with pytest.raises(bsonic.ServerError) as raised:
            await items.update_one({"_id": 1}, {"$set": {"a": 1}}, upsert=True)
        assert (raised.value.code, raised.value.operation) == (2, "update_one")
        assert "refused here" in str(raised.value)
        assert await items.count_documents({}) == 0


async def test_a_closed_connection_is_a_network_error_that_writes_retry_after() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        inject_fault(client, commands="insert", close_connection=True)
        await items.insert_one({"_id": 1})
        inject_fault(client, commands="insert", close_connection=True, times=2)
        with pytest.raises(bsonic.NetworkError):
            await items.insert_one({"_id": 2})
        assert await items.find({}).to_list() == [{"_id": 1}]


async def test_a_lost_answer_is_retried_and_the_write_applied_once() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "n": 0})
        inject_fault(client, commands="update", lose_response=True)
        result = await items.update_one({"_id": 1}, {"$inc": {"n": 1}})
        assert (result.matched_count, result.modified_count) == (1, 1)
        assert await items.find_one({"_id": 1}) == {"_id": 1, "n": 1}
        # Without retries, the client sees the network error, although the write was applied.
        async with memory_client(store=client.store, retry_writes=False) as once:
            inject_fault(once, commands="update", lose_response=True)
            with pytest.raises(bsonic.NetworkError):
                await once["db"]["items"].update_one({"_id": 1}, {"$inc": {"n": 1}})
        assert await items.find_one({"_id": 1}) == {"_id": 1, "n": 2}


async def test_a_write_concern_error_comes_after_the_write() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        inject_fault(client, commands="insert", write_concern_error="WriteConcernFailed")
        with pytest.raises(bsonic.WriteConcernError) as raised:
            await items.insert_one({"_id": 1})
        assert raised.value.code == 64
        assert await items.count_documents({}) == 1
        # A write concern the deployment cannot satisfy: a replica set of one member.
        with pytest.raises(bsonic.WriteConcernError) as raised:
            await items.insert_one({"_id": 2}, write_concern=bsonic.WriteConcern(w=2))
        assert raised.value.code == 100
        assert await items.count_documents({}) == 2


async def test_faults_match_commands_namespaces_and_clients_and_skip_and_wait() -> None:
    store = MemoryStore()
    async with memory_client(store=store, app_name="mine") as mine, memory_client(store=store) as other:
        inject_fault(store, commands="find", collection="items", app_name="mine", error="internal", skip=1)
        await other["db"]["items"].find_one({})  # another client
        await mine["db"]["others"].find_one({})  # another collection
        await mine["db"]["items"].find_one({})  # skipped
        with pytest.raises(bsonic.ServerError) as raised:
            await mine["db"]["items"].find_one({})
        assert raised.value.code == 1
        assert store.pending_faults == 0
        inject_fault(store, commands="find", latency=timedelta(milliseconds=50))
        started = time.monotonic()
        await mine["db"]["items"].find_one({})
        assert time.monotonic() - started >= 0.04
        inject_fault(store, error="internal", times=None)
        clear_faults(store)
        await mine["db"]["items"].find_one({})


def test_faults_that_do_nothing_or_name_no_error_are_refused() -> None:
    store = MemoryStore()
    with pytest.raises(ValueError, match="unknown error"):
        inject_fault(store, error="no_such_error")
    with pytest.raises(bsonic.ValidationError, match="needs an error"):
        inject_fault(store, commands="find")
    with pytest.raises(bsonic.ValidationError, match="times"):
        inject_fault(store, error=1, times=0)
    assert store.pending_faults == 0


async def test_the_fail_command_fail_point_works_as_on_a_server() -> None:
    async with memory_client(app_name="failing") as client:
        await client["admin"].command(
            {
                "configureFailPoint": "failCommand",
                "mode": {"times": 1},
                "data": {"failCommands": ["find"], "errorCode": 2, "appName": "failing"},
            }
        )
        with pytest.raises(bsonic.ServerError) as raised:
            await client["db"]["items"].find_one({})
        assert raised.value.code == 2
        await client["db"]["items"].find_one({})
        with pytest.raises(bsonic.CommandError) as refused:
            await client["db"].command({"configureFailPoint": "failCommand", "mode": "off"})
        assert refused.value.code == 13


async def test_purge_expired_deletes_what_ttl_indexes_say_expired() -> None:
    store = MemoryStore()
    async with memory_client(store=store) as client:
        sessions = client["db"]["sessions"]
        await sessions.create_indexes([bsonic.Index("at", expire_after=60)])
        now = datetime.now(UTC)
        await sessions.insert_many(
            [{"_id": 1, "at": now - timedelta(minutes=5)}, {"_id": 2, "at": now}, {"_id": 3, "at": "not a date"}]
        )
        assert purge_expired(client) == 1
        assert [document["_id"] async for document in sessions.find({})] == [2, 3]
        assert purge_expired(store, at=now + timedelta(minutes=2)) == 1
        assert [document["_id"] async for document in sessions.find({})] == [3]


async def test_capture_events_collects_what_the_client_emits() -> None:
    async with memory_client() as client:
        with capture_events(client, "operation.succeeded") as events:
            await client["db"]["items"].insert_one({"_id": 1})
        assert [event.kind for event in events] == [bsonic.EventKind.OPERATION_SUCCEEDED]
        await client["db"]["items"].insert_one({"_id": 2})
        assert len(events) == 1


async def test_what_it_does_not_implement_it_refuses_naming_it() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "name": "Ada"})
        refusals = [
            (items.find({"$text": {"$search": "ada"}}).to_list(), "$text"),
            (items.find({}, collation={"locale": "en"}).to_list(), "collations"),
            (items.update_one({}, [{"$set": {"a": 1}}]), "pipeline-style updates"),
            (items.aggregate([{"$facet": {}}]).to_list(), "$facet"),
            (items.create_indexes([bsonic.Index("name", unique=True, collation={"locale": "en"})]), "unique indexes"),
            (client["db"].command({"explain": {"find": "items"}}), "explain"),
        ]
        for call, named in refusals:
            with pytest.raises(bsonic.UnsupportedFeatureError, match=named.replace("$", r"\$")) as raised:
                await call
            assert isinstance(raised.value, NotImplementedError)
        with pytest.raises(bsonic.UnsupportedFeatureError, match="change streams"):
            async with items.watch():
                pass
        with pytest.raises(bsonic.CommandError) as unknown:
            await client["db"].command({"noSuchCommand": 1})
        assert unknown.value.code == 59


async def test_a_write_waits_for_the_transaction_that_holds_its_document() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "n": 0})
        async with client.start_session() as holder:
            await holder.start_transaction()
            await items.update_one({"_id": 1}, {"$inc": {"n": 1}}, session=holder)
            waiting = asyncio.ensure_future(items.update_one({"_id": 1}, {"$inc": {"n": 10}}))
            await asyncio.sleep(0.05)
            assert not waiting.done()
            await holder.commit_transaction()
            await asyncio.wait_for(waiting, 5)
        assert await items.find_one({"_id": 1}) == {"_id": 1, "n": 11}


async def test_a_transaction_that_runs_past_its_lifetime_is_aborted() -> None:
    async with memory_client(store=MemoryStore(transaction_lifetime=0.2)) as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "n": 0})
        async with client.start_session() as holder:
            await holder.start_transaction()
            await items.update_one({"_id": 1}, {"$inc": {"n": 1}}, session=holder)
            # The write waits for the transaction, which the deployment aborts after 0.2 s.
            await asyncio.wait_for(items.update_one({"_id": 1}, {"$inc": {"n": 10}}), 5)
            with pytest.raises(bsonic.ServerError) as raised:
                await holder.commit_transaction()
            assert raised.value.code == 251
        assert await items.find_one({"_id": 1}) == {"_id": 1, "n": 10}


async def test_a_batch_is_one_bulk_write_command_as_on_mongodb_8() -> None:
    async with memory_client() as client:
        counters = client.model(Counter)
        first = await counters.create(Counter())
        second = Counter()
        # A failover in the middle of it: the client sends it again, once, as the driver does.
        inject_fault(client, commands="bulkWrite", error="not_primary")
        with bsonic.collect() as usage:
            async with client.batch_writer() as batch:
                batch.create(second)
                batch.update(first, Counter.n.increment(1))
        (record,) = usage.records
        assert (record.attempts, record.retries, record.documents_written) == (2, 1, 2)
        # Its answer lost: the retry is answered with what it did, which is applied once.
        inject_fault(client, commands="bulkWrite", lose_response=True)
        async with client.batch_writer() as batch:
            batch.update(first, Counter.n.increment(1))
            batch.delete(second)
        assert (await counters.get_or_raise(first.id)).n == 2
        assert await counters.get(second.id) is None
        # A fault of a collection applies to a bulk write whose writes all go to it.
        inject_fault(client, commands="bulkWrite", collection="others", error="internal")
        async with client.batch_writer() as batch:
            batch.update(first, Counter.n.increment(1))
        assert client.store is not None
        assert client.store.pending_faults == 1
    # MongoDB 7.0 has no bulkWrite command: an update is a request of its own.
    async with memory_client(server_version="7.0") as client:
        counters = client.model(Counter)
        first = await counters.create(Counter())
        inject_fault(client, commands="bulkWrite", error="internal", times=None)
        async with client.batch_writer() as batch:
            batch.update(first, Counter.n.increment(1))
            batch.create(Counter())
        assert await counters.find().count() == 2
