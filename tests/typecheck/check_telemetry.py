"""What type checkers infer for telemetry, usage records and middleware (``scripts/check_typing.py``).

Each ``assert_type`` must hold for pyright, mypy, pyrefly and ty, and each line marked
``# type: ignore[<mypy's code>]`` must be refused by all four.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, assert_type

import bsonic
from bsonic import CallNext, Client, Collector, OperationRecord, Request, Response, Telemetry


def settings() -> None:
    Client(telemetry=Telemetry())
    Client(telemetry=Telemetry(tracing=False, metrics=True))
    Client(telemetry=Telemetry.disabled())
    Client(telemetry=None)
    Client(telemetry=True)  # type: ignore[arg-type]
    Telemetry(tracing="yes")  # type: ignore[arg-type]
    Telemetry().tracing = False  # type: ignore[misc]


async def collecting(client: Client, users: bsonic.Collection) -> None:
    with bsonic.collect() as usage:
        await users.find_one({})
    assert_type(usage, Collector)
    assert_type(usage.records, list[OperationRecord])
    assert_type(usage.calls, int)
    assert_type(usage.duration, float)
    assert_type(usage.retries, int)
    assert_type(usage.documents_read, int)
    assert_type(usage.bytes_written, int)
    assert_type(usage.by_operation(), dict[str, int])
    assert_type(usage.summary(), dict[str, Any])
    with client.collect() as mine:
        assert_type(mine, Collector)
    record = usage.records[0]
    assert_type(record.operation, str)
    assert_type(record.collection, str | None)
    assert_type(record.code, int | None)
    assert_type(record.retries, int)
    record.duration = 0.0  # type: ignore[misc]


async def audit(request: Request, call_next: CallNext) -> Response:
    assert_type(request.operation, str)
    assert_type(request.database, str | None)
    assert_type(request.model, type | None)
    assert_type(request.session, bsonic.Session | None)
    request.context["user"] = "ada"
    request.collection = "admin"  # type: ignore[misc]
    response = await call_next(request)
    assert_type(response.record, OperationRecord)
    return response


def not_middleware(request: Request) -> Response:
    raise NotImplementedError


def middleware(client: Client) -> None:
    remove = client.use(audit)
    assert_type(remove, Callable[[], None])
    remove()
    client.use(not_middleware)  # type: ignore[arg-type]


def pools(client: Client) -> None:
    pool = client.metrics().pools[0]
    assert_type(pool, bsonic.PoolMetrics)
    assert_type(pool.address, str)
    assert_type(pool.wait_time, float)
    assert_type(client.metrics().operations["find"].retries, int)
