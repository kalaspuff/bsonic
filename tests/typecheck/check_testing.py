"""What type checkers infer for the helpers of ``bsonic.testing`` (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import assert_type

import bsonic
from bsonic import testing


async def clients() -> None:
    store = testing.MemoryStore(server_version="7.0", topology="standalone", transaction_lifetime=5)
    assert_type(store, testing.MemoryStore)
    assert_type(store.server_version, str)
    assert_type(store.pending_faults, int)
    async with testing.memory_client(store=store, app_name="tests") as client:
        assert_type(client, bsonic.Client)
        assert_type(client.store, testing.MemoryStore | None)
        assert_type(testing.purge_expired(client, at=datetime.now(UTC)), int)
        with testing.capture_events(client, bsonic.EventKind.OPERATION_SUCCEEDED) as events:
            assert_type(events, list[bsonic.Event])
    assert_type(testing.memory_client(server_version="8.0"), bsonic.Client)
    assert_type(bsonic.Client(store=store), bsonic.Client)
    testing.memory_client(store="memory")  # type: ignore[arg-type]


def faults(client: bsonic.Client, store: testing.MemoryStore) -> None:
    testing.inject_fault(client, commands=["insert", "update"], error="not_primary", times=2)
    testing.inject_fault(store, commands="find", latency=timedelta(milliseconds=50), skip=1)
    testing.inject_fault(client, write_concern_error={"code": 64, "errmsg": "waiting for replication timed out"})
    testing.inject_fault(client, commands="update", lose_response=True, times=None)
    testing.inject_fault(client, error=1.5)  # type: ignore[arg-type]
    testing.inject_fault(client, "insert")  # type: ignore[call-arg]
    testing.clear_faults(store)
