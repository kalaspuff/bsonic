"""What tests wait for, instead of a fixed sleep (which a loaded machine outruns)."""

from __future__ import annotations

import asyncio

from bsonic import Client
from bsonic.testing import MemoryStore


async def fault_taken(target: Client | MemoryStore, timeout: float = 30) -> None:
    """Waits until the commands of the injected faults have started (each fault is spent as its command starts).

    A test that cancels a command held by a fault's ``latency`` needs the command to have been
    sent first: how long that takes (building the request, the transaction before it, a thread
    of the runtime) depends on the machine, which a sleep cannot know. Once a fault is spent its
    latency runs inside the command, so what is cancelled next is a command already sent.
    """
    store = target if isinstance(target, MemoryStore) else target.store
    assert store is not None, "this waits for the faults of an in-memory MongoDB"
    async with asyncio.timeout(timeout):
        while store.pending_faults:  # noqa: ASYNC110 - the store has nothing to wait on
            await asyncio.sleep(0.005)
