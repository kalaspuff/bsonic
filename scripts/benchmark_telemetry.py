"""What telemetry costs per operation: find_one by _id and insert_one, in each mode, end to end.

Runs each mode in a process of its own (OpenTelemetry's providers and bsonic's instruments are
per process), alternating the order between repeats, against ``BSONIC_TEST_URI``::

    python scripts/mongodb.py run -- uv run python scripts/benchmark_telemetry.py

and prints the median microseconds per call of each mode, and its difference from the first
mode. ``plain`` works with any bsonic, so running ``--modes plain`` with an older build on the
same server gives the cost of the whole feature (see docs/guides/observability.md).

Modes: ``plain`` (``Client(uri)`` as is: telemetry on, no SDK configured), ``off``
(``telemetry=None``), ``collect`` (inside ``bsonic.collect()``), ``middleware`` (one pass-through
middleware), ``tracing``, ``metrics`` and ``sdk`` (both) into an OpenTelemetry SDK (a batch span
processor whose exporter drops the spans, an in-memory metric reader).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
import uuid
from typing import Any

MODES = ("plain", "off", "collect", "middleware", "tracing", "metrics", "sdk")
OPERATIONS = ("find_one", "insert_one")


def _client(uri: str, mode: str) -> Any:
    import bsonic

    if mode in {"plain", "collect", "middleware"}:
        return bsonic.Client(uri)
    if mode == "off":
        return bsonic.Client(uri, telemetry=None)
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

    class Drop(SpanExporter):
        def export(self, spans: Any) -> SpanExportResult:
            del spans
            return SpanExportResult.SUCCESS

    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(BatchSpanProcessor(Drop()))
    meter_provider = MeterProvider(metric_readers=[InMemoryMetricReader()])
    return bsonic.Client(
        uri,
        telemetry=bsonic.Telemetry(
            tracing=mode in {"sdk", "tracing"},
            metrics=mode in {"sdk", "metrics"},
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
        ),
    )


async def _measure(uri: str, mode: str, rounds: int, calls: int) -> dict[str, float]:
    """Median microseconds per call of each operation, in this process."""
    import bsonic

    client = _client(uri, mode)
    if mode == "middleware":

        async def passthrough(request: Any, call_next: Any) -> Any:
            return await call_next(request)

        client.use(passthrough)
    async with client:
        items = client[f"bsonic_benchmark_{uuid.uuid4().hex[:8]}"]["items"]
        await items.insert_one({"_id": 1, "name": "Ada", "n": 1})

        async def find_one() -> None:
            await items.find_one({"_id": 1})

        async def insert_one() -> None:
            await items.insert_one({"name": "Ada", "n": 1})

        async def timed(call: Any) -> float:
            started = time.perf_counter()
            for _ in range(calls):
                await call()
            return (time.perf_counter() - started) / calls * 1e6

        samples: dict[str, list[float]] = {operation: [] for operation in OPERATIONS}
        for _ in range(2):  # warm up
            await timed(find_one)
            await timed(insert_one)
        for _ in range(rounds):
            for operation, call in (("find_one", find_one), ("insert_one", insert_one)):
                if mode == "collect":
                    with bsonic.collect():
                        samples[operation].append(await timed(call))
                else:
                    samples[operation].append(await timed(call))
        await client.drop_database(items.database.name)
    return {operation: statistics.median(values) for operation, values in samples.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--modes", default=",".join(MODES), help="comma-separated, the first is the baseline")
    parser.add_argument("--repeat", type=int, default=4, help="processes per mode")
    parser.add_argument("--rounds", type=int, default=5, help="rounds per process")
    parser.add_argument("--calls", type=int, default=2000, help="calls per round")
    parser.add_argument("--run", help=argparse.SUPPRESS)  # one mode, in this process
    arguments = parser.parse_args()
    uri = os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")
    if arguments.run:
        print(json.dumps(asyncio.run(_measure(uri, arguments.run, arguments.rounds, arguments.calls))))
        return 0
    modes = [mode.strip() for mode in arguments.modes.split(",") if mode.strip()]
    unknown = sorted(set(modes) - set(MODES))
    if unknown:
        parser.error(f"unknown modes {', '.join(unknown)}; modes: {', '.join(MODES)}")
    results: dict[str, dict[str, list[float]]] = {mode: {op: [] for op in OPERATIONS} for mode in modes}
    for repeat in range(arguments.repeat):
        for mode in modes if repeat % 2 == 0 else reversed(modes):
            command = [sys.executable, __file__, "--run", mode, "--rounds", str(arguments.rounds)]
            output = subprocess.run(
                [*command, "--calls", str(arguments.calls)], check=True, capture_output=True, text=True
            ).stdout
            for operation, value in json.loads(output).items():
                results[mode][operation].append(value)
    baseline = {operation: statistics.median(results[modes[0]][operation]) for operation in OPERATIONS}
    print(f"{'mode':<12}" + "".join(f"{operation:>24}" for operation in OPERATIONS))
    for mode in modes:
        cells = []
        for operation in OPERATIONS:
            median = statistics.median(results[mode][operation])
            cells.append(f"{median:9.2f} us ({median - baseline[operation]:+7.2f})")
        print(f"{mode:<12}" + "".join(f"{cell:>24}" for cell in cells))
    return 0


if __name__ == "__main__":
    sys.exit(main())
