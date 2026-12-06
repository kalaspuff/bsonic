"""Observability: event hooks, logging, usage records, middleware, OpenTelemetry spans and metrics.

Run it: uv run python examples/observability.py (it needs no server).
(OpenTelemetry needs ``pip install 'bsonic[otel]' opentelemetry-sdk``.)
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import bsonic
from bsonic import testing

audit = logging.getLogger("app.audit")


async def guard(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
    """Middleware: refuses to drop databases, and notes what each write changed."""
    if request.operation == "drop_database":
        raise PermissionError(f"this application never drops a database ({request.database})")
    response = await call_next(request)
    record = response.record
    if record.documents_written:
        audit.info("%s wrote %d documents in %s", request.operation, record.documents_written, request.collection)
    return response


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, Any]:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server.

    Spans and metrics are kept in memory here to print them. An application configures its
    OpenTelemetry SDK once (``trace.set_tracer_provider(...)``, exporting to a collector) and
    every client records into it, with nothing to pass to bsonic.
    """
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    readings = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[readings])
    uri = os.environ.get("BSONIC_TEST_URI")
    options: dict[str, Any] = {
        "app_name": "observability-example",
        "slow_operation_threshold": 0.5,  # operations slower than this emit operation.slow
        "logging": bsonic.LoggingConfig(levels={"server.*": "debug"}),  # server changes at DEBUG
        "telemetry": bsonic.Telemetry(tracer_provider=tracer_provider, meter_provider=meter_provider),
    }
    db = client or (bsonic.Client(uri, **options) if uri else testing.memory_client(**options))
    slow: list[bsonic.Event] = []

    @db.on("operation.slow")
    def remember(event: bsonic.Event) -> None:  # hooks may be async too
        slow.append(event)

    remove_guard = db.use(guard)
    tracer = tracer_provider.get_tracer("example")
    async with db:
        notes = db[database]["notes"]
        # One "request" of an application: its span is the parent of bsonic's, and collect()
        # gathers what it cost.
        with tracer.start_as_current_span("import notes"), bsonic.collect() as usage:
            await notes.insert_many([{"n": n} for n in range(250)])
            await notes.find({}, batch_size=100).to_list()
        print(f"the import: {usage.summary()}")
        try:
            await db.drop_database(database)
        except PermissionError as refused:
            print(f"refused: {refused}")
        remove_guard()
        await notes.drop()

        metrics = db.metrics()
        calls = {name: operation.calls for name, operation in metrics.operations.items()}
        for name, operation in sorted(metrics.operations.items()):
            print(f"{name}: {operation.calls} calls, {operation.average_latency * 1000:.2f} ms on average")
        for pool in metrics.pools:
            print(f"pool {pool.address}: {pool.connections} connections, {pool.checkouts} checkouts")
        print(f"slow operations: {len(slow)}")
        # What the SDK exports now and then (the pools' gauges while the client is open).
        data = readings.get_metrics_data()
        measured = sorted(
            {
                metric.name
                for resource in data.resource_metrics
                for scope in resource.scope_metrics
                for metric in scope.metrics
            }
            if data is not None
            else set()
        )
        print(f"metrics: {measured}")

    traced = [span.name for span in spans.get_finished_spans()]
    print(f"spans: {traced}")
    tracer_provider.shutdown()
    meter_provider.shutdown()
    return {"calls": calls, "collected": usage.by_operation(), "spans": traced, "metrics": measured}


if __name__ == "__main__":
    # Events are logged to the bsonic.<category> loggers (bsonic.operation, bsonic.server, ...).
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    asyncio.run(main())
