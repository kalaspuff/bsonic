"""bsonic.testing: the in-memory MongoDB, its faults and its helpers (no server needed)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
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
    # Durations past what a clock can count mean no limit in practice, as bsonic's timeouts do.
    assert MemoryStore(transaction_lifetime=1e30).transaction_lifetime == 1e9
    store = MemoryStore()
    inject_fault(store, commands="find", latency=1e30)
    assert store.pending_faults == 1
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
        # As against a server, the retry's answer says nothing of the first attempt.
        with pytest.raises(bsonic.WriteOutcomeUnknownError) as raised:
            await items.insert_one({"_id": 2})
        assert raised.value.code == 10107
        cause = raised.value.__cause__
        assert isinstance(cause, bsonic.ServerError)
        assert "RetryableWriteError" in cause.labels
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


async def test_a_write_retries_after_a_closed_connection_and_is_unknown_when_it_sticks() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        inject_fault(client, commands="insert", close_connection=True)
        await items.insert_one({"_id": 1})
        inject_fault(client, commands="insert", close_connection=True, times=2)
        # Nothing tells the client that the server closed the connection before running it.
        with pytest.raises(bsonic.WriteOutcomeUnknownError) as raised:
            await items.insert_one({"_id": 2})
        assert isinstance(raised.value.__cause__, bsonic.NetworkError)
        assert await items.find({}).to_list() == [{"_id": 1}]
        inject_fault(client, commands="find", close_connection=True, times=2)
        with pytest.raises(bsonic.NetworkError):
            await items.find_one({})


async def test_a_lost_answer_is_retried_and_the_write_applied_once() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "n": 0})
        inject_fault(client, commands="update", lose_response=True)
        result = await items.update_one({"_id": 1}, {"$inc": {"n": 1}})
        assert (result.matched_count, result.modified_count) == (1, 1)
        assert await items.find_one({"_id": 1}) == {"_id": 1, "n": 1}
        # Without retries, the client cannot tell that the write was applied.
        async with memory_client(store=client.store, retry_writes=False) as once:
            inject_fault(once, commands="update", lose_response=True)
            with pytest.raises(bsonic.WriteOutcomeUnknownError) as raised:
                await once["db"]["items"].update_one({"_id": 1}, {"$inc": {"n": 1}})
            assert isinstance(raised.value.__cause__, bsonic.NetworkError)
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
        # A naive datetime does not say which time it is (the local time would move with the machine).
        with pytest.raises(ValueError, match="aware"):
            purge_expired(store, at=datetime.now())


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
            (items.aggregate([{"$sort": {"name": 1}}], collation={"locale": "en"}).to_list(), "collations"),
            (items.count_documents({}, collation={"locale": "en", "strength": 2}), "collations"),
            (items.update_one({}, [{"$set": {"a": {"$arrayToObject": [[["k", 1]]]}}}]), "$arrayToObject"),
            (items.aggregate([{"$facet": {}}]).to_list(), "$facet"),
            (items.create_indexes([bsonic.Index("name", unique=True, collation={"locale": "en"})]), "unique indexes"),
            (items.create_indexes([bsonic.Index("$**")]), "wildcard indexes"),
            (items.create_indexes([bsonic.Index("name", "tags.$**")]), "wildcard indexes"),
            (client["db"].command({"explain": {"find": "items"}}), "explain"),
        ]
        for call, named in refusals:
            with pytest.raises(bsonic.UnsupportedFeatureError, match=named.replace("$", r"\$")) as raised:
                await call
            assert isinstance(raised.value, NotImplementedError)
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


async def test_a_batch_write_it_refuses_is_not_sent() -> None:
    refused = bsonic.raw_filter({"$where": "this.n == 0"})
    for version in ("8.0", "7.0"):
        async with memory_client(server_version=version) as client:
            counters = client.model(Counter)
            first = await counters.create(Counter())
            # Alone, it raises what refused it: nothing was written.
            with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\$where"):
                async with client.batch_writer() as batch:
                    batch.update(first, Counter.n.increment(1), condition=refused)
            batch = client.batch_writer()
            batch.create(Counter())
            batch.update(first, Counter.n.increment(1), condition=refused)
            if version == "8.0":
                # One bulkWrite command: refused before any of its writes is applied.
                with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\$where"):
                    await batch.flush()
                assert await counters.find().count() == 1
            else:
                # A request per write (7.0): the others are written, and the refused one is unsent.
                with pytest.raises(bsonic.BatchWriteError) as raised:
                    await batch.flush()
                assert (raised.value.result.created, raised.value.failed, len(raised.value.unsent)) == (1, (), 1)
                assert isinstance(raised.value.__cause__, bsonic.UnsupportedFeatureError)
            assert (await counters.get_or_raise(first.id)).n == 0


async def test_an_operation_that_fails_aborts_its_transaction_as_on_a_server() -> None:
    async with memory_client() as client:
        items = client["db"]["items"]
        await items.insert_one({"_id": 1, "a": 1})
        failing = {
            "a bad operator": lambda session: items.find_one({"a": {"$bad": 1}}, session=session),
            "a bad modifier": lambda session: items.update_one({"_id": 1}, {"$bad": {"a": 1}}, session=session),
            "a run-time error": lambda session: items.find_one(
                {"$expr": {"$gt": [{"$size": "$a"}, 0]}}, session=session
            ),
            "a duplicate key": lambda session: items.insert_one({"_id": 1}, session=session),
            "a refusal": lambda session: items.find_one({"$text": {"$search": "x"}}, session=session),
        }
        for name, operation in failing.items():
            for first in (True, False):
                async with client.start_session() as session:
                    await session.start_transaction()
                    if not first:
                        await items.update_one({"_id": 1}, {"$inc": {"n": 1}}, session=session)
                    with pytest.raises(bsonic.BsonicError):
                        await operation(session)
                    # The deployment aborted the transaction, whether the failed operation was its
                    # first (which started it) or not.
                    with pytest.raises(bsonic.ServerError) as raised:
                        await items.insert_one({"name": name}, session=session)
                    assert raised.value.code == 251, (name, first)
                    assert "TransientTransactionError" in raised.value.labels
                    with pytest.raises(bsonic.ServerError) as commit:
                        await session.commit_transaction()
                    assert commit.value.code == 251
        assert await items.find({}).to_list() == [{"_id": 1, "a": 1}]

        # A fault fails an operation as a fail point does, and a server refuses a pipeline stage it
        # does not know as it parses the command, before it runs in the transaction: the
        # transaction of a first operation never starts (though the client sent startTransaction),
        # and that of a later one goes on.
        def faulted(session: bsonic.Session) -> Awaitable[object]:
            inject_fault(client, commands="find", error=2)
            return items.find_one({}, session=session)

        refused = {
            "a fault": faulted,
            "an unknown stage": lambda session: items.aggregate([{"$bad": {}}], session=session).to_list(),
        }
        for name, operation in refused.items():
            for first in (True, False):
                async with client.start_session() as session:
                    await session.start_transaction()
                    if not first:
                        await items.update_one({"_id": 1}, {"$inc": {"n": 1}}, session=session)
                    with pytest.raises(bsonic.ServerError):
                        await operation(session)
                    if first:
                        with pytest.raises(bsonic.ServerError) as raised:
                            await items.insert_one({"name": name}, session=session)
                        assert raised.value.code == 251, name
                    else:
                        await items.insert_one({"name": name}, session=session)
                        await session.commit_transaction()
        assert await items.find({}, projection={"_id": 0}).to_list() == [
            {"a": 1, "n": 2},
            {"name": "a fault"},
            {"name": "an unknown stage"},
        ]


# A pattern whose lookahead keeps the engine backtracking: a fraction of a second on each text.
_SLOW = {"s": {"$regex": r"^((?=\w)\w+)+$"}}


async def _slow_items(client: bsonic.Client) -> bsonic.Collection:
    # Each match takes ~15 ms (~60 ms for 20 "a"s, ~250 ms for 22): the engine reads the clock
    # after each match, so a call overruns its limit by up to one match, which a loaded runner
    # makes several times longer (a single match took 2.6 s on a Windows runner). Many cheap
    # matches keep the overrun small, and the whole call, unbounded, at seconds.
    items = client["shop"]["items"]
    await items.insert_many([{"_id": i, "s": "a" * 18 + "!"} for i in range(150)])
    # One document whose matches alone take seconds (beyond the bounds the tests check): the limit
    # stops them too.
    await items.insert_one({"_id": "many", "s": ["a" * 18 + "!"] * 300})
    return items


async def test_a_command_stops_at_its_time_limit_with_the_servers_code() -> None:
    # #570: the engine ran a command to its end, whatever its max_time: this find took seconds.
    async with memory_client() as client:
        items = await _slow_items(client)
        started = time.perf_counter()
        with pytest.raises(bsonic.OperationTimeoutError, match="operation exceeded time limit") as caught:
            await items.find(_SLOW, max_time=0.05).to_list()
        assert (caught.value.code, caught.value.code_name) == (50, "MaxTimeMSExpired")
        __import__("warnings").warn(f"TIMING tests/unit/test_testing.py:1 {time.perf_counter() - started:.3f}"); assert time.perf_counter() - started < 2.5
        started = time.perf_counter()
        with pytest.raises(bsonic.OperationTimeoutError):
            await items.find({"_id": "many", **_SLOW}, max_time=0.05).to_list()
        __import__("warnings").warn(f"TIMING tests/unit/test_testing.py:2 {time.perf_counter() - started:.3f}"); assert time.perf_counter() - started < 2.5
        async with client.start_session() as session:
            await session.start_transaction()
            with pytest.raises(bsonic.OperationTimeoutError):
                await items.count_documents(_SLOW, max_time=0.05, session=session)
            # As on a server, the error aborts the transaction.
            with pytest.raises(bsonic.CommandError) as aborted:
                await items.insert_one({"_id": "next"}, session=session)
            assert aborted.value.code == 251


async def test_a_command_stops_at_the_clients_timeout() -> None:
    # #570: the engine held the runtime's thread past the client's timeout, which then never cut
    # the call short: these calls took seconds and answered.
    async with memory_client(timeout=0.1) as client:
        items = await _slow_items(client)
        calls: list[Callable[[], Awaitable[object]]] = [
            lambda: items.find(_SLOW).to_list(),
            lambda: items.count_documents(_SLOW),
        ]
        for call in calls:
            started = time.perf_counter()
            with pytest.raises(bsonic.OperationTimeoutError, match="client's timeout"):
                await call()
            __import__("warnings").warn(f"TIMING tests/unit/test_testing.py:3 {time.perf_counter() - started:.3f}"); assert time.perf_counter() - started < 2.5
        started = time.perf_counter()
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await items.update_many(_SLOW, {"$set": {"seen": True}})
        __import__("warnings").warn(f"TIMING tests/unit/test_testing.py:4 {time.perf_counter() - started:.3f}"); assert time.perf_counter() - started < 2.5
        assert await items.count_documents({"seen": True}) == 0


async def test_the_compiled_patterns_of_commands_are_bounded() -> None:
    # #570: each pattern could take 64 MiB compiled, and an $or of a hundred aborted the process.
    # This pattern takes more than 256 KiB, so it counts for 4 MiB of the 512 MiB.
    async with memory_client() as client:
        items = client["shop"]["items"]
        await items.insert_one({"s": "x"})
        many = {"$or": [{"s": {"$regex": "[\\x{0}-\\x{10FFFF}]{300}" + "x" * i}} for i in range(130)]}
        with pytest.raises(bsonic.UnsupportedFeatureError, match="512 MiB"):
            await items.find(many).to_list()
        # What the command compiled is given back once it ends.
        fewer = {"$or": many["$or"][:100]}
        assert await items.find(fewer).to_list() == []
        # A small pattern counts for little: an $in of thousands of them runs.
        small = [bsonic.Regex(f"^x{i}$") for i in range(5000)]
        assert await items.find({"s": {"$in": small}}).to_list() == []
        # An alternation stays one automaton beside the lookahead its `$` becomes, and the words
        # between lookarounds are small automata.
        listed = "|".join(f"word{i}" for i in range(500))
        for words in (f"^(?:{listed})$", f"\\b(?:{listed})\\b"):
            assert await items.find({"$or": [{"s": {"$regex": words + "x" * i}} for i in range(20)]}).to_list() == []
