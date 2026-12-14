"""Telemetry on a real server: spans, metrics, usage records, events and middleware, and what they never carry."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

import bsonic
from bsonic import Attr, _core
from bsonic.telemetry import endpoint
from tests.integration.conftest import FailPoints, with_database


class Gadget(bsonic.Model, collection="gadgets"):
    name: Attr[str]


class Telemetry:
    """A tracer provider and a meter provider whose spans and metrics the test reads."""

    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.tracer_provider = TracerProvider()
        self.tracer_provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.reader = InMemoryMetricReader()
        self.meter_provider = MeterProvider(metric_readers=[self.reader])
        self.settings = bsonic.Telemetry(tracer_provider=self.tracer_provider, meter_provider=self.meter_provider)

    def spans(self) -> list[ReadableSpan]:
        return list(self.exporter.get_finished_spans())

    def operations(self) -> list[tuple[str, str]]:
        """Each operation span's name and ``bsonic.operation``, in the order they ended."""
        return [
            (span.name, str((span.attributes or {})["bsonic.operation"]))
            for span in self.spans()
            if span.kind is SpanKind.CLIENT
        ]

    def metrics(self) -> dict[str, list[Any]]:
        found: dict[str, list[Any]] = {}
        data = self.reader.get_metrics_data()
        if data is not None:
            for resource in data.resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        found.setdefault(metric.name, []).extend(metric.data.data_points)
        return found


@pytest.fixture
def telemetry() -> Iterator[Telemetry]:
    found = Telemetry()
    yield found
    found.tracer_provider.shutdown()
    found.meter_provider.shutdown()


@pytest.fixture
async def traced(
    mongodb_uri: str, app_name: str, database: bsonic.Database, telemetry: Telemetry
) -> AsyncIterator[bsonic.Client]:
    """A client of the test's database that records spans and metrics in ``telemetry``."""
    uri = with_database(mongodb_uri, database.name)
    async with bsonic.Client(uri, app_name=app_name, telemetry=telemetry.settings) as client:
        yield client


@pytest.fixture
def items(traced: bsonic.Client, database: bsonic.Database) -> bsonic.Collection:
    return traced[database.name]["items"]


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions and change streams need a replica set or a sharded cluster")


def size(document: dict[str, Any]) -> int:
    return len(_core.encode(document))


def span_id(span: ReadableSpan) -> int:
    context = span.context
    assert context is not None
    return context.span_id


# ---- spans --------------------------------------------------------------------------------------


async def test_each_operation_is_a_client_span_with_the_database_conventions(
    traced: bsonic.Client, items: bsonic.Collection, telemetry: Telemetry, mongodb_uri: str
) -> None:
    database = items.database
    await items.insert_one({"_id": 1, "n": 1})
    await items.insert_many([{"_id": n, "n": n} for n in range(2, 6)])
    await items.find_one({"_id": 1})
    assert len(await items.find({}, batch_size=2).to_list()) == 5
    await items.update_one({"_id": 1}, {"$set": {"n": 10}})
    await items.update_many({}, {"$inc": {"n": 1}})
    await items.replace_one({"_id": 2}, {"n": 2})
    await items.find_one_and_update({"_id": 3}, {"$set": {"n": 3}})
    await items.count_documents({})
    await items.aggregate([{"$match": {}}]).to_list()
    await items.create_index("n")
    await items.list_indexes()
    await items.drop_index("n_1")
    await items.delete_one({"_id": 1})
    await items.delete_many({})
    await database.command({"dbStats": 1})
    await database.list_collection_names()
    await traced.ping()
    await items.drop()
    assert telemetry.operations() == [
        ("insert items", "insert_one"),
        ("insert items", "insert_many"),
        ("find items", "find_one"),
        ("find items", "find"),
        ("getMore items", "get_more"),
        ("getMore items", "get_more"),
        ("update items", "update_one"),
        ("update items", "update_many"),
        ("update items", "replace_one"),
        ("findAndModify items", "find_one_and_update"),
        ("aggregate items", "count_documents"),
        ("aggregate items", "aggregate"),
        ("createIndexes items", "create_indexes"),
        ("listIndexes items", "list_indexes"),
        ("dropIndexes items", "drop_index"),
        ("delete items", "delete_one"),
        ("delete items", "delete_many"),
        (f"dbStats {database.name}", "command"),
        (f"listCollections {database.name}", "list_collection_names"),
        ("ping", "ping"),
        ("drop items", "drop"),
    ]
    server = endpoint(mongodb_uri)
    for span in telemetry.spans():
        attributes = dict(span.attributes or {})
        assert span.kind is SpanKind.CLIENT
        assert span.status.status_code is StatusCode.UNSET
        assert attributes["db.system.name"] == "mongodb"
        assert attributes["bsonic.attempts"] == 1
        assert not any(key.startswith("db.query") for key in attributes)
        if attributes["bsonic.operation"] != "ping":
            assert attributes["db.namespace"] == database.name
        assert attributes.get("server.address") == (server[0] if server else None)
    find, first, second = [span for span in telemetry.spans() if span.name.split()[0] in {"find", "getMore"}][1:]
    rows = [dict(span.attributes or {})["db.response.returned_rows"] for span in (find, first, second)]
    assert rows == [2, 2, 1]
    attributes = [dict(span.attributes or {}) for span in telemetry.spans()]
    written = {each["bsonic.operation"]: each.get("bsonic.documents_written") for each in attributes}
    assert written["insert_many"] == 4
    assert written["update_many"] == 5
    assert written["delete_many"] == 4


async def test_a_failed_operation_span_has_its_error_class_and_code(
    items: bsonic.Collection, telemetry: Telemetry
) -> None:
    await items.insert_one({"_id": "ada@example.com"})
    with pytest.raises(bsonic.DuplicateKeyError):
        await items.insert_one({"_id": "ada@example.com"})
    failed = telemetry.spans()[-1]
    attributes = dict(failed.attributes or {})
    assert attributes["error.type"] == "DuplicateKeyError"
    assert attributes["db.response.status_code"] == "11000"
    assert failed.status.status_code is StatusCode.ERROR
    assert failed.status.description == "insert_one failed: DuplicateKeyError (code 11000)"
    assert "ada@example.com" not in failed.to_json()


async def test_operation_spans_are_children_of_the_current_span(items: bsonic.Collection, telemetry: Telemetry) -> None:
    tracer = telemetry.tracer_provider.get_tracer("app")
    with tracer.start_as_current_span("handle request") as parent:
        await items.insert_one({"_id": 1})
    operation, request = telemetry.spans()
    assert request.name == "handle request"
    assert operation.parent is not None
    assert operation.parent.span_id == parent.get_span_context().span_id


async def test_model_operations_name_their_model(
    mongodb_uri: str, app_name: str, database: bsonic.Database, telemetry: Telemetry
) -> None:
    models: list[type | None] = []

    async def note(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        models.append(request.model)
        return await call_next(request)

    async with bsonic.Client(
        mongodb_uri, app_name=app_name, default_database=database.name, telemetry=telemetry.settings
    ) as client:
        client.use(note)
        gadgets = client.model(Gadget)
        with bsonic.collect() as usage:
            created = await gadgets.create(Gadget(name="lamp"))
            assert await gadgets.get(created.id) is not None
            assert len(await gadgets.find().all()) == 1
    assert models == [Gadget, Gadget, Gadget]
    assert [record.model for record in usage.records] == ["Gadget", "Gadget", "Gadget"]
    assert {dict(span.attributes or {}).get("bsonic.model") for span in telemetry.spans()} == {"Gadget"}


# ---- usage records ------------------------------------------------------------------------------


async def test_records_count_the_documents_and_bytes_read_and_written(items: bsonic.Collection) -> None:
    documents = [{"_id": n, "name": "x" * n} for n in range(1, 6)]
    with bsonic.collect() as usage:
        await items.insert_many(documents)
        found = await items.find({}, sort={"_id": 1}, batch_size=2).to_list()
        await items.update_many({"_id": {"$gt": 3}}, {"$set": {"seen": True}})
        await items.update_one({"_id": 99}, {"$set": {"seen": True}}, upsert=True)
        await items.delete_many({"_id": {"$lte": 2}})
    assert found == documents
    insert, find, first, second, update, upsert, delete = usage.records
    assert (insert.documents_written, insert.bytes_written) == (5, sum(map(size, documents)))
    assert [record.operation for record in (find, first, second)] == ["find", "get_more", "get_more"]
    assert [record.documents_read for record in (find, first, second)] == [2, 2, 1]
    assert sum(record.bytes_read for record in (find, first, second)) == sum(map(size, documents))
    assert (update.documents_written, upsert.documents_written, delete.documents_written) == (2, 1, 2)
    assert update.bytes_written == size({"$set": {"seen": True}})
    assert all(record.attempts == 1 and record.error is None for record in usage.records)
    assert usage.documents_read == 5
    assert usage.documents_written == 10


async def test_distinct_is_recorded_with_the_values_it_read(items: bsonic.Collection) -> None:
    await items.insert_many([{"_id": n, "kind": "ab"[n % 2]} for n in range(5)])
    with bsonic.collect() as usage:
        assert await items.distinct("kind") == ["a", "b"]
    (record,) = usage.records
    assert (record.operation, record.command, record.collection) == ("distinct", "distinct", items.name)
    assert record.documents_read == 2
    assert record.bytes_read == size({"0": "a", "1": "b"}) - 5


async def test_retries_are_counted_and_reported(
    traced: bsonic.Client, items: bsonic.Collection, fail_points: FailPoints
) -> None:
    retried: list[bsonic.Event] = []
    traced.events.subscribe("operation.retried", retried.append)
    await items.insert_one({"_id": 1})
    with bsonic.collect() as usage:
        async with fail_points.fail(["find"], errorCode=6):  # HostUnreachable: a retryable read
            assert await items.find_one({"_id": 1}) == {"_id": 1}
    (record,) = [record for record in usage.records if record.collection == "items"]
    assert (record.attempts, record.retries, record.error) == (2, 1, None)
    (event,) = retried
    assert event.level == "info"
    assert event.fields["operation"] == "find_one"
    assert event.fields["outcome"] == "succeeded"
    assert str(event.fields["attempts"]) == "2"
    assert event.fields["collection"] == "items"
    metrics = traced.metrics().operations["find_one"]
    assert (metrics.attempts, metrics.retries) == (2, 1)


async def test_the_commands_of_a_large_insert_are_not_retries(traced: bsonic.Client, items: bsonic.Collection) -> None:
    retried: list[bsonic.Event] = []
    traced.events.subscribe("operation.retried", retried.append)
    with bsonic.collect() as usage:
        # The driver sends at most 100,000 documents in a command.
        await items.insert_many([{"_id": index} for index in range(100_001)])
    (record,) = [record for record in usage.records if record.collection == "items"]
    assert (record.attempts, record.retries, record.documents_written) == (2, 0, 100_001)
    assert retried == []
    metrics = traced.metrics().operations["insert_many"]
    assert (metrics.attempts, metrics.retries) == (2, 0)


async def test_an_operation_that_fails_after_its_retry_reports_both_attempts(
    traced: bsonic.Client, items: bsonic.Collection, fail_points: FailPoints, telemetry: Telemetry
) -> None:
    retried: list[bsonic.Event] = []
    traced.events.subscribe("operation.retried", retried.append)
    with bsonic.collect() as usage:
        async with fail_points.fail(["find"], times=2, errorCode=6):
            with pytest.raises(bsonic.ServerError):
                await items.find_one({})
    (record,) = [record for record in usage.records if record.collection == "items"]
    assert (record.attempts, record.error, record.code) == (2, "CommandError", 6)
    (event,) = retried
    assert event.fields["outcome"] != "succeeded"
    assert str(event.fields["code"]) == "6"
    (span,) = telemetry.spans()
    assert dict(span.attributes or {})["bsonic.attempts"] == 2


# ---- metrics ------------------------------------------------------------------------------------


async def test_operation_metrics_follow_the_database_conventions(
    items: bsonic.Collection, telemetry: Telemetry
) -> None:
    await items.insert_many([{"_id": 1}, {"_id": 2}])
    await items.find({}).to_list()
    found = telemetry.metrics()
    durations = {point.attributes["bsonic.operation"]: point for point in found["db.client.operation.duration"]}
    assert durations.keys() == {"insert_many", "find"}
    assert durations["find"].count == 1
    assert durations["find"].attributes["db.operation.name"] == "find"
    assert durations["find"].attributes["db.collection.name"] == "items"
    (rows,) = found["db.client.response.returned_rows"]
    assert rows.sum == 2
    (written,) = found["bsonic.client.documents_written"]
    assert written.value == 2
    sizes = {point.attributes["bsonic.direction"]: point.value for point in found["bsonic.client.bytes"]}
    assert sizes == {"read": 2 * size({"_id": 1}), "write": 2 * size({"_id": 1})}
    assert "bsonic.client.operation.retries" not in found


async def checked_in(client: bsonic.Client) -> tuple[bsonic.PoolMetrics, ...]:
    """The client's pools once its operations gave their connections back.

    An operation returns its connection as it ends, and the pool's own task checks it in (and
    reports it) a moment later, so ``in_use`` can still count it right after the operation.
    """
    pools = client.metrics().pools
    for _ in range(200):
        if all(pool.in_use == 0 for pool in pools):
            break
        await asyncio.sleep(0.01)
        pools = client.metrics().pools
    return pools


async def test_connection_pools_are_measured(
    traced: bsonic.Client, items: bsonic.Collection, telemetry: Telemetry
) -> None:
    await asyncio.gather(*(items.insert_one({"_id": n}) for n in range(8)))
    pools = await checked_in(traced)
    assert pools
    assert sum(pool.checkouts for pool in pools) >= 8
    assert all(pool.max_size == 100 and pool.in_use == 0 for pool in pools)
    assert any(pool.connections >= 1 for pool in pools)  # a replica set's secondaries served nothing
    found = telemetry.metrics()
    states = {point.attributes["db.client.connection.state"] for point in found["db.client.connection.count"]}
    assert states == {"idle", "used"}
    assert {point.value for point in found["db.client.connection.max"]} == {100}
    names = {point.attributes["db.client.connection.pool.name"] for point in found["db.client.connection.max"]}
    assert names == {pool.address for pool in pools}
    traced.reset_metrics()
    after = traced.metrics().pools
    assert all(pool.checkouts == 0 for pool in after)
    assert [pool.connections for pool in after] == [pool.connections for pool in pools]  # gauges stay


# ---- events -------------------------------------------------------------------------------------


async def test_topology_changes_are_reported(mongodb_uri: str, topology: str) -> None:
    changes: list[bsonic.Event] = []
    expected = {"standalone": "Single", "replset": "ReplicaSetWithPrimary", "sharded": "Sharded"}[topology]
    async with bsonic.Client(mongodb_uri) as client:
        client.events.subscribe("topology.changed", changes.append)
        await client.ping()
        for _ in range(100):
            if changes and changes[-1].fields["new"] == expected:
                break
            await asyncio.sleep(0.05)
    assert changes[0].fields["previous"] == "Unknown"
    assert changes[-1].fields["new"] == expected
    assert changes[-1].message == f"the topology is now {expected} (was {changes[-1].fields['previous']})"


# ---- transactions and change streams --------------------------------------------------------------


@pytest.mark.usefixtures("replicated")
async def test_a_transaction_is_a_span_around_its_operations_and_commit(
    traced: bsonic.Client, items: bsonic.Collection, telemetry: Telemetry
) -> None:
    await items.insert_one({"_id": 0})  # the collection exists before the transaction

    async def transfer(session: bsonic.Session) -> None:
        await items.insert_one({"_id": 1}, session=session)
        await items.update_one({"_id": 0}, {"$set": {"n": 1}}, session=session)

    telemetry.exporter.clear()
    async with traced.start_session() as session:
        await session.run_transaction(transfer)
    spans = {span.name: span for span in telemetry.spans()}
    outer, transaction = spans["run_transaction"], spans["transaction"]
    assert outer.kind is transaction.kind is SpanKind.INTERNAL
    assert transaction.parent is not None
    assert transaction.parent.span_id == span_id(outer)
    assert dict(transaction.attributes or {})["bsonic.transaction.outcome"] == "committed"
    assert dict(outer.attributes or {})["bsonic.transaction.attempts"] == 1
    for name in ("insert items", "update items", "commitTransaction"):
        parent = spans[name].parent
        assert parent is not None, name
        assert parent.span_id == span_id(transaction), name


@pytest.mark.usefixtures("replicated")
async def test_a_transaction_started_by_hand_is_the_parent_of_its_operations(
    traced: bsonic.Client, items: bsonic.Collection, telemetry: Telemetry
) -> None:
    await items.insert_one({"_id": 0})
    telemetry.exporter.clear()
    async with traced.start_session() as session:
        await session.start_transaction()
        await items.insert_one({"_id": 1}, session=session)
        await session.abort_transaction()
        await items.find_one({"_id": 0}, session=session)  # after the transaction: not its child
    spans = {span.name: span for span in telemetry.spans()}
    transaction = spans["transaction"]
    assert dict(transaction.attributes or {})["bsonic.transaction.outcome"] == "aborted"
    for name in ("insert items", "abortTransaction"):
        parent = spans[name].parent
        assert parent is not None, name
        assert parent.span_id == span_id(transaction), name
    assert spans["find items"].parent is None


@pytest.mark.usefixtures("replicated")
async def test_change_stream_batches_are_traced_only_within_a_trace(
    items: bsonic.Collection, telemetry: Telemetry
) -> None:
    tracer = telemetry.tracer_provider.get_tracer("app")
    async with items.watch(max_await_time=0.05) as stream:
        await stream.try_next()
        await stream.try_next()
        assert telemetry.operations() == [("aggregate items", "watch")]
        with tracer.start_as_current_span("poll"):
            await stream.try_next()
    assert telemetry.operations() == [("aggregate items", "watch"), ("getMore items", "watch_get_more")]


# ---- what telemetry never carries -----------------------------------------------------------------

SENTINEL = "s3ntinel-9c1f"


async def test_no_document_value_or_credential_reaches_logs_events_spans_metrics_or_records(
    mongodb_uri: str, app_name: str, database: bsonic.Database, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry = Telemetry()
    events: list[bsonic.Event] = []
    captured: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="bsonic"), bsonic.collect() as usage:
        async with bsonic.Client(
            mongodb_uri, app_name=app_name, telemetry=telemetry.settings, slow_operation_threshold=1e-9
        ) as client:
            client.events.subscribe("*", events.append)
            failing = {"sync": True, "async": True, "failure": True}

            def failing_hook(event: bsonic.Event) -> None:  # the hook's own error quotes a value
                if failing.pop("sync", False):
                    raise ValueError(f"no such user {SENTINEL!r}")

            async def failing_async_hook(event: bsonic.Event) -> None:
                if failing.pop("async", False):
                    raise ValueError(f"no such user {SENTINEL!r}")

            def failing_failure_hook(event: bsonic.Event) -> None:
                if failing.pop("failure", False):
                    raise ValueError(f"no such user {SENTINEL!r}")

            client.events.subscribe("operation.succeeded", failing_hook)
            client.events.subscribe("operation.succeeded", failing_async_hook)
            client.events.subscribe("hook.failed", failing_failure_hook)

            async def note(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
                response = await call_next(request)
                captured.append(repr(request) + repr(response))
                return response

            client.use(note)
            items = client[database.name]["items"]
            await items.insert_one({"_id": SENTINEL, "secret": SENTINEL})
            with pytest.raises(bsonic.DuplicateKeyError):
                await items.insert_one({"_id": SENTINEL})
            await items.find_one({"secret": {"$eq": SENTINEL}})
            await items.find({"secret": {"$eq": SENTINEL}}, batch_size=1).to_list()
            await items.update_one({"secret": {"$eq": SENTINEL}}, {"$set": {"other": SENTINEL}})
            await items.find_one_and_replace({"_id": SENTINEL}, {"secret": SENTINEL})
            await items.count_documents({"secret": SENTINEL})
            await items.aggregate([{"$match": {"secret": SENTINEL}}]).to_list()
            with pytest.raises(bsonic.BsonicError) as conversion:
                await items.aggregate([{"$project": {"n": {"$toInt": SENTINEL}}}]).to_list()
            assert SENTINEL in str(conversion.value)
            await client[database.name].command({"count": "items", "query": {"secret": SENTINEL}})
            await items.delete_many({"secret": {"$eq": SENTINEL}})
            await client.events.drain()
        assert failing == {}
        # Credentials in the connection string, refused by the server.
        scheme, _, rest = mongodb_uri.partition("://")
        authority, slash, path = rest.partition("/")
        with_credentials = f"{scheme}://bsonic-user:{SENTINEL}@{authority.rpartition('@')[2]}{slash}{path}"
        async with bsonic.Client(
            with_credentials, app_name=app_name, telemetry=telemetry.settings, server_selection_timeout=5
        ) as refused:
            refused.events.subscribe("*", events.append)
            with pytest.raises(bsonic.BsonicError):
                await refused.ping()
            captured.append(repr(refused) + repr(refused.metrics()))
    assert len(usage.records) >= 12
    assert any(event.kind is bsonic.EventKind.OPERATION_SLOW for event in events)
    assert any(event.kind is bsonic.EventKind.OPERATION_FAILED for event in events)
    assert sum(event.kind is bsonic.EventKind.HOOK_FAILED for event in events) == 2
    texts = [
        *(repr(record.__dict__) + record.getMessage() for record in caplog.records),
        *(repr(event) for event in events),
        *(span.to_json() for span in telemetry.spans()),
        telemetry.reader.get_metrics_data().to_json() if telemetry.reader.get_metrics_data() else "",  # type: ignore[union-attr]
        *(repr(record) for record in usage.records),
        *captured,
    ]
    assert len(caplog.records) > 0
    assert len(telemetry.spans()) >= 12
    leaks = [text for text in texts if SENTINEL in text]
    assert leaks == []


# ---- the model layer's hook ----------------------------------------------------------------------


async def test_a_model_operation_span_is_the_parent_of_its_commands(
    mongodb_uri: str, app_name: str, database: bsonic.Database, telemetry: Telemetry
) -> None:
    async with bsonic.Client(
        mongodb_uri, app_name=app_name, default_database=database.name, telemetry=telemetry.settings
    ) as client:
        gadgets = client.model(Gadget)
        with client._model_span(Gadget, "save"):
            await gadgets.collection.insert_one({"_id": "lamp", "name": "lamp"})
        await gadgets.collection.insert_one({"_id": "a", "name": "secret"})
        with pytest.raises(bsonic.DuplicateKeyError), client._model_span(Gadget, "import"):
            await gadgets.collection.insert_one({"_id": "a", "name": "secret"})
    spans = {span.name: span for span in telemetry.spans()}
    save = spans["Gadget.save"]
    assert save.kind is SpanKind.INTERNAL
    assert dict(save.attributes or {}) == {
        "db.system.name": "mongodb",
        "bsonic.model": "Gadget",
        "bsonic.operation": "save",
    }
    inserts = [span for span in telemetry.spans() if span.name == "insert gadgets"]
    assert inserts[0].parent is not None
    assert inserts[0].parent.span_id == span_id(save)
    failed = spans["Gadget.import"]
    assert failed.status.status_code is StatusCode.ERROR
    assert dict(failed.attributes or {})["error.type"] == "DuplicateKeyError"
    assert "secret" not in failed.to_json()


async def test_model_operations_that_send_several_commands_are_their_parent_span(
    mongodb_uri: str, app_name: str, database: bsonic.Database, telemetry: Telemetry
) -> None:
    async with bsonic.Client(
        mongodb_uri, app_name=app_name, default_database=database.name, telemetry=telemetry.settings
    ) as client:
        gadgets = client.model(Gadget)
        lamp = await gadgets.create(Gadget(name="lamp"))
        lamp.name = "desk lamp"
        with pytest.raises(bsonic.ConditionalCheckFailedError):
            await gadgets.save(lamp, condition=Gadget.name == "chair")  # matches nothing: a read says why
        _, created = await gadgets.get_or_create(Gadget.id == bsonic.ObjectId(), name="chair")
        assert created
        await gadgets.batch_create([Gadget(name="a"), Gadget(name="b")])
        async with client.batch_writer() as batch:
            batch.create(Gadget(name="c"))
        assert len(await gadgets.find().batch_size(2).all()) == 5
    spans = telemetry.spans()

    def children(name: str) -> list[str]:
        (parent,) = [span for span in spans if span.name == name]
        assert parent.kind is SpanKind.INTERNAL
        return [span.name for span in spans if span.parent is not None and span.parent.span_id == span_id(parent)]

    # The update matched nothing: a read by id, and one of the condition, say why.
    assert children("Gadget.save") == ["update gadgets", "find gadgets", "find gadgets"]
    assert children("Gadget.get_or_create") == ["findAndModify gadgets"]
    assert children("Gadget.batch_create") == ["bulkWrite gadgets"]
    assert children("Gadget.batch_write") == ["bulkWrite gadgets"]
    assert children("Gadget.find") == ["find gadgets", "getMore gadgets", "getMore gadgets"]
    (save,) = [span for span in spans if span.name == "Gadget.save"]
    assert save.status.status_code is StatusCode.ERROR
    assert dict(save.attributes or {})["error.type"] == "ConditionalCheckFailedError"
    # Each command is in one model operation's span, or none.
    commands = [span for span in spans if span.kind is SpanKind.CLIENT]
    internal = {span_id(span) for span in spans if span.kind is SpanKind.INTERNAL}
    assert all(span.parent is None or span.parent.span_id in internal for span in commands)


async def test_a_model_operation_span_costs_nothing_without_tracing(client: bsonic.Client) -> None:
    with client._model_span(Gadget, "save"):
        pass
    assert client._recorder.start_internal("x") is None


@pytest.mark.usefixtures("replicated")
async def test_a_transaction_of_models_is_the_parent_of_its_attempts(
    mongodb_uri: str, app_name: str, database: bsonic.Database, telemetry: Telemetry
) -> None:
    async with bsonic.Client(
        mongodb_uri, app_name=app_name, default_database=database.name, telemetry=telemetry.settings
    ) as client:
        gadgets = client.model(Gadget)
        lamp = await gadgets.create(Gadget(name="lamp"))
        async with client.transaction() as tx:
            tx.update(lamp, Gadget.name.set("desk lamp"))
            tx.create(Gadget(name="chair"))
    spans = telemetry.spans()

    def children(name: str) -> list[str]:
        (parent,) = [span for span in spans if span.name == name]
        return [span.name for span in spans if span.parent is not None and span.parent.span_id == span_id(parent)]

    assert children("Gadget.transact") == ["run_transaction"]
    assert children("run_transaction") == ["transaction"]
    # The writes in one operation (on 8.0 one command), and the updated instance read back.
    assert children("transaction") == ["bulkWrite gadgets", "find gadgets", "commitTransaction"]
