"""Telemetry without a server: settings, endpoints, collectors and the spans and metrics recorded."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

import bsonic
from bsonic import _core
from bsonic.errors import DuplicateKeyError, NetworkError
from bsonic.results import OperationRecord
from bsonic.telemetry import (
    COMMANDS,
    READS,
    TelemetryRecorder,
    command_name,
    endpoint,
    error_description,
    operation_record,
    record_fields,
)


def record(**overrides: Any) -> OperationRecord:
    fields: dict[str, Any] = {
        "operation": "find",
        "command": "find",
        "database": "app",
        "collection": "users",
        "model": None,
        "duration": 0.002,
        "attempts": 1,
        "retries": 0,
        "documents_read": 3,
        "bytes_read": 120,
        "documents_written": 0,
        "bytes_written": 0,
        "error": None,
        "code": None,
        "timestamp": 0.0,
    }
    return OperationRecord(**(fields | overrides))


def takes_bucket_advice() -> bool:
    """Whether the installed OpenTelemetry takes histogram bucket boundaries as advice (1.30 and later)."""
    from opentelemetry.sdk.version import __version__

    return tuple(int(part) for part in __version__.split(".")[:2]) >= (1, 30)


def tracing() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def metering() -> tuple[MeterProvider, InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    return MeterProvider(metric_readers=[reader]), reader


def points(reader: InMemoryMetricReader) -> dict[str, list[Any]]:
    """Each metric's data points, by name."""
    found: dict[str, list[Any]] = {}
    data = reader.get_metrics_data()
    if data is None:
        return found
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                found.setdefault(metric.name, []).extend(metric.data.data_points)
    return found


# ---- settings ----------------------------------------------------------------------------------


def test_telemetry_is_on_by_default_and_none_turns_it_off() -> None:
    assert bsonic.Client().telemetry == bsonic.Telemetry()
    assert bsonic.Client(telemetry=None).telemetry is None
    assert bsonic.Telemetry.disabled() == bsonic.Telemetry(tracing=False, metrics=False)


def test_telemetry_of_the_wrong_type_is_refused() -> None:
    with pytest.raises(TypeError, match=r"telemetry must be a bsonic.Telemetry or None, got dict"):
        bsonic.Client(telemetry={"tracing": True})  # type: ignore[arg-type]


def test_every_operation_names_its_command() -> None:
    assert COMMANDS.keys() >= READS
    assert all(command.isalnum() for command in COMMANDS.values())


# ---- what is reported of a connection string and a command -------------------------------------


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("mongodb://localhost", ("localhost", None)),
        ("mongodb://localhost:27017", ("localhost", None)),
        ("mongodb://db.example.com:27018/app?tls=true", ("db.example.com", 27018)),
        ("mongodb://user:secret@db.example.com:27018/app", ("db.example.com", 27018)),
        ("mongodb://us%40er:p%40ss@db.example.com", ("db.example.com", None)),
        ("mongodb://[::1]:27018", ("::1", 27018)),
        ("mongodb://[::1]", ("::1", None)),
        ("mongodb+srv://user:secret@cluster0.example.net/app", ("cluster0.example.net", None)),
        ("mongodb://%2Ftmp%2Fmongodb-27017.sock", ("/tmp/mongodb-27017.sock", None)),
        ("mongodb://a.example.com,b.example.com/app", None),
        ("localhost:27017", None),
        ("mongodb:///app", None),
    ],
)
def test_the_endpoint_is_the_one_host_named_without_credentials(uri: str, expected: tuple[str, int | None]) -> None:
    assert endpoint(uri) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ({"collStats": "users"}, "collStats"),
        ({"dbStats": 1, "scale": 1024}, "dbStats"),
        ({"$where": "sleep(1000)"}, "command"),
        ({"secret value": 1}, "command"),
        ({"x" * 65: 1}, "command"),
        ({}, "command"),
        ([("ping", 1)], "command"),
    ],
)
def test_a_command_is_named_by_its_first_key_when_it_is_a_name(command: Any, expected: str) -> None:
    assert command_name(command) == expected


def test_errors_are_described_by_class_and_code_never_by_message() -> None:
    error = DuplicateKeyError('E11000 duplicate key error: { email: "secret@example.com" }')
    error.code = 11000
    error.code_name = "DuplicateKey"
    described = error_description("insert_one users", error)
    assert described == "insert_one users failed: DuplicateKeyError (DuplicateKey, code 11000)"
    assert "secret" not in described
    assert error_description("ping", NetworkError("connection reset by 10.0.0.1")) == "ping failed: NetworkError"


# ---- collectors ---------------------------------------------------------------------------------


def test_collectors_sum_their_records() -> None:
    with bsonic.collect() as usage:
        usage.records.extend(
            [
                record(),
                record(operation="get_more", command="getMore", documents_read=2, bytes_read=80, attempts=2, retries=1),
                record(
                    operation="insert_one",
                    command="insert",
                    documents_read=0,
                    bytes_read=0,
                    documents_written=1,
                    bytes_written=40,
                ),
                record(operation="insert_one", command="insert", error="DuplicateKeyError", code=11000),
            ]
        )
    assert usage.calls == 4
    assert usage.errors == 1
    assert usage.attempts == 5
    assert usage.retries == 1
    assert usage.documents_read == 8
    assert usage.bytes_read == 320
    assert usage.documents_written == 1
    assert usage.bytes_written == 40
    assert usage.duration == pytest.approx(0.008)
    assert usage.by_operation() == {"find": 1, "get_more": 1, "insert_one": 2}
    assert usage.summary() == {
        "calls": 4,
        "duration_ms": 8.0,
        "errors": 1,
        "retries": 1,
        "documents_read": 8,
        "bytes_read": 320,
        "documents_written": 1,
        "bytes_written": 40,
        "operations": {"find": 1, "get_more": 1, "insert_one": 2},
    }


def test_collectors_nest_and_end_with_their_block() -> None:
    from bsonic.telemetry import active_collectors

    assert active_collectors() == ()
    with bsonic.collect() as outer:
        with bsonic.collect() as inner:
            assert active_collectors() == (outer, inner)
        assert active_collectors() == (outer,)
    assert active_collectors() == ()


async def test_tasks_started_in_the_block_are_collected_and_others_are_not() -> None:
    from bsonic.telemetry import active_collectors

    seen: list[tuple[Any, ...]] = []

    async def observe() -> None:
        seen.append(active_collectors())

    with bsonic.collect() as usage:
        await asyncio.create_task(observe())
    await asyncio.create_task(observe())
    assert seen == [(usage,), ()]


def test_a_record_counts_retries_and_reports_no_values() -> None:
    stats = _core.CallStats()
    error = DuplicateKeyError('E11000 duplicate key { _id: "secret" }')
    error.code = 11000
    error.code_name = "DuplicateKey"
    finished = operation_record("insert_one", "insert", "app", "users", "User", stats, 0.25, error)
    assert finished.duration == 0.25  # the core measured nothing (no call ran): the wall time
    assert finished.attempts == 0
    assert finished.retries == 0
    assert (finished.error, finished.code) == ("DuplicateKeyError", 11000)
    fields = record_fields(finished, error)
    assert fields == {
        "operation": "insert_one",
        "command": "insert",
        "database": "app",
        "collection": "users",
        "model": "User",
        "duration_ms": 250.0,
        "attempts": 0,
        "error": "DuplicateKeyError",
        "code": 11000,
        "code_name": "DuplicateKey",
    }
    assert "secret" not in repr(finished) + repr(fields)
    assert record_fields(record(attempts=3, retries=2))["retries"] == 2


# ---- spans and metrics ------------------------------------------------------------------------


def test_nothing_is_built_when_telemetry_is_off() -> None:
    for settings in (None, bsonic.Telemetry.disabled()):
        recorder = TelemetryRecorder(settings, "mongodb://localhost")
        assert not recorder.active()
        assert recorder.recording_tracer() is None
        assert not recorder.recording_metrics()
        assert recorder.start_internal("transaction") is None


def test_an_operation_span_follows_the_database_conventions() -> None:
    provider, exporter = tracing()
    recorder = TelemetryRecorder(bsonic.Telemetry(tracer_provider=provider, metrics=False), "mongodb://db:27018/app")
    tracer = recorder.recording_tracer()
    assert tracer is not None
    span = recorder.start_span(tracer, "find_one", "find", "app", "users", "User")
    recorder.finish_span(span, record(operation="find_one", documents_read=1, model="User"), None)
    (finished,) = exporter.get_finished_spans()
    assert finished.name == "find users"
    assert finished.kind is SpanKind.CLIENT
    assert dict(finished.attributes or {}) == {
        "db.system.name": "mongodb",
        "db.operation.name": "find",
        "db.namespace": "app",
        "db.collection.name": "users",
        "server.address": "db",
        "server.port": 27018,
        "bsonic.operation": "find_one",
        "bsonic.model": "User",
        "bsonic.attempts": 1,
        "db.response.returned_rows": 1,
    }
    assert finished.status.status_code is StatusCode.UNSET


def test_a_failed_operation_span_has_the_error_class_and_code_but_not_the_message() -> None:
    provider, exporter = tracing()
    recorder = TelemetryRecorder(bsonic.Telemetry(tracer_provider=provider, metrics=False), "mongodb://localhost")
    tracer = recorder.recording_tracer()
    error = DuplicateKeyError('E11000 duplicate key { email: "secret@example.com" }')
    error.code = 11000
    error.code_name = "DuplicateKey"
    span = recorder.start_span(tracer, "insert_one", "insert", "app", "users", None)
    recorder.finish_span(span, record(operation="insert_one", error="DuplicateKeyError", code=11000), error)
    (finished,) = exporter.get_finished_spans()
    attributes = dict(finished.attributes or {})
    assert attributes["error.type"] == "DuplicateKeyError"
    assert attributes["db.response.status_code"] == "11000"
    assert "db.response.returned_rows" not in attributes
    assert finished.status.status_code is StatusCode.ERROR
    assert finished.status.description == "insert_one failed: DuplicateKeyError (DuplicateKey, code 11000)"
    (event,) = finished.events
    assert event.name == "exception"
    assert dict(event.attributes or {}) == {
        "exception.type": "bsonic.errors.DuplicateKeyError",
        "exception.message": "insert_one failed: DuplicateKeyError (DuplicateKey, code 11000)",
    }
    assert "secret" not in repr(finished.to_json())


def test_operations_without_a_collection_are_named_by_their_database_or_command() -> None:
    provider, exporter = tracing()
    recorder = TelemetryRecorder(bsonic.Telemetry(tracer_provider=provider), "mongodb://a,b/")
    tracer = recorder.recording_tracer()
    for target in ("app", None):
        recorder.finish_span(recorder.start_span(tracer, "command", "dbStats", target, None, None), record(), None)
    names = [span.name for span in exporter.get_finished_spans()]
    assert names == ["dbStats app", "dbStats"]
    assert "server.address" not in (exporter.get_finished_spans()[0].attributes or {})


def test_metrics_record_durations_rows_documents_bytes_and_retries() -> None:
    provider, reader = metering()
    recorder = TelemetryRecorder(bsonic.Telemetry(meter_provider=provider, tracing=False), "mongodb://db")
    assert recorder.recording_metrics()
    recorder.record_metrics(record(attempts=2, retries=1))
    recorder.record_metrics(  # two batches, no retry
        record(
            operation="insert_many",
            command="insert",
            attempts=2,
            documents_read=0,
            bytes_read=0,
            documents_written=1,
            bytes_written=40,
        )
    )
    recorder.record_metrics(
        record(
            operation="insert_one",
            command="insert",
            documents_read=0,
            bytes_read=0,
            error="DuplicateKeyError",
            code=11000,
        )
    )
    found = points(reader)
    durations = found["db.client.operation.duration"]
    assert sorted(point.count for point in durations) == [1, 1, 1]
    failed = next(point for point in durations if "error.type" in point.attributes)
    assert dict(failed.attributes) == {
        "db.system.name": "mongodb",
        "db.operation.name": "insert",
        "db.namespace": "app",
        "db.collection.name": "users",
        "server.address": "db",
        "bsonic.operation": "insert_one",
        "error.type": "DuplicateKeyError",
        "db.response.status_code": "11000",
    }
    if takes_bucket_advice():
        assert list(durations[0].explicit_bounds) == [0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0]
    (rows,) = found["db.client.response.returned_rows"]  # reads that succeeded
    assert (rows.count, rows.sum) == (1, 3)
    assert dict(rows.attributes) == {
        "db.system.name": "mongodb",
        "db.operation.name": "find",
        "db.namespace": "app",
        "db.collection.name": "users",
    }
    (retries,) = found["bsonic.client.operation.retries"]  # only operations that were retried
    assert retries.value == 1
    assert retries.attributes["bsonic.operation"] == "find"
    (written,) = found["bsonic.client.documents_written"]
    assert written.value == 1
    sizes = {point.attributes["bsonic.direction"]: point.value for point in found["bsonic.client.bytes"]}
    assert sizes == {"read": 120, "write": 40}


def test_metrics_never_change_the_attributes_they_were_given() -> None:
    # SDKs before 1.42 keep the dict a new series was recorded with.
    given: list[tuple[dict[str, Any], dict[str, Any]]] = []

    class Instrument:
        def record(self, value: float, attributes: dict[str, Any]) -> None:
            given.append((attributes, dict(attributes)))

        add = record

    provider, _ = metering()
    recorder = TelemetryRecorder(bsonic.Telemetry(meter_provider=provider, tracing=False), "mongodb://db")
    assert recorder.recording_metrics()
    recorder._instruments = dict.fromkeys(("duration", "rows", "retries", "written", "bytes"), Instrument())
    recorder.record_metrics(record(attempts=2, retries=1))
    recorder.record_metrics(record(operation="update_one", command="update", documents_written=1, bytes_written=40))
    assert len(given) == 8
    for attributes, when_given in given:
        assert attributes == when_given


def test_histograms_keep_the_default_buckets_where_opentelemetry_takes_no_advice() -> None:
    from bsonic.telemetry import _histogram

    class OldMeter:  # opentelemetry-api and -sdk before 1.30
        def __init__(self) -> None:
            self.created: list[tuple[str, str, str]] = []

        def create_histogram(self, name: str, unit: str = "", description: str = "") -> str:
            self.created.append((name, unit, description))
            return name

    meter = OldMeter()
    assert _histogram(meter, "db.client.operation.duration", "s", "Duration.", (0.001, 1.0)) == (
        "db.client.operation.duration"
    )
    assert meter.created == [("db.client.operation.duration", "s", "Duration.")]


def test_clients_of_one_meter_provider_share_its_instruments() -> None:
    provider, reader = metering()
    settings = bsonic.Telemetry(meter_provider=provider, tracing=False)
    first = TelemetryRecorder(settings, "mongodb://db")
    second = TelemetryRecorder(settings, "mongodb://db")
    assert first._instruments is second._instruments
    first.record_metrics(record())
    second.record_metrics(record())
    (point,) = points(reader)["db.client.operation.duration"]
    assert point.count == 2


def test_spans_and_metrics_wait_for_an_sdk_and_start_once_one_is_set() -> None:
    # The global providers can be set once per process: in a process of its own.
    script = textwrap.dedent(
        """
        from opentelemetry import metrics, trace
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.trace import TracerProvider

        import bsonic
        from bsonic.telemetry import TelemetryRecorder

        recorder = TelemetryRecorder(bsonic.Telemetry(), "mongodb://localhost")
        assert recorder.recording_tracer() is None
        assert not recorder.recording_metrics()
        assert not recorder.active()
        trace.set_tracer_provider(TracerProvider())
        assert recorder.recording_tracer() is not None
        assert not recorder.recording_metrics()
        metrics.set_meter_provider(MeterProvider())
        assert recorder.recording_metrics()
        print("ok")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_without_opentelemetry_nothing_is_recorded() -> None:
    script = textwrap.dedent(
        """
        import sys

        sys.modules["opentelemetry"] = None  # as if it were not installed

        import bsonic
        from bsonic.telemetry import TelemetryRecorder

        recorder = TelemetryRecorder(bsonic.Telemetry(), "mongodb://localhost")
        assert not recorder.active()
        assert recorder.current_span() is None
        with recorder.use(None):
            pass
        print("ok")
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


async def test_a_cancelled_write_the_server_refused_as_too_large_is_reported_as_refused() -> None:
    from bsonic.telemetry import handed_over

    def answered(error: BaseException) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        future.set_exception(error)
        return future

    refused = bsonic.DocumentTooLargeError("update_one: too large")
    refused.code, refused._event_kind = 17419, "write"  # type: ignore[attr-defined]  # as the core's conversion sets them
    event = handed_over("update_one", "db", "items", answered(refused))
    assert event is not None
    message, fields = event
    assert "(refused)" in message
    assert (fields["error"], fields["code"]) == ("write", "17419")
    # Refused by bsonic before it was sent (no code): nothing was sent, so there is nothing to report.
    assert handed_over("insert_one", "db", "items", answered(bsonic.DocumentTooLargeError("too large"))) is None
