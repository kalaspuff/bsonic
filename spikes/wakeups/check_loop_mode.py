"""What the loop-driven prototype keeps and breaks: ``BSONIC_SPIKE_MODE=loop python check_loop_mode.py URI``.

Each check prints ok or what went wrong: calls on uvloop, a cancelled read and a cancelled write
(the write's ``operation.cancelled`` event), the client's ``timeout`` on a command the server holds,
one client used from two event loops in two threads at once, a forked child, a write cancelled as
its event loop closes (does it finish with no loop running?), and the CPU an idle process spends.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

import bsonic

URI = sys.argv[1]


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}", flush=True)


async def basic(label: str) -> None:
    client = bsonic.Client(URI)
    coll = client.database("wakeups")["checks"]
    await coll.insert_one({"_id": label, "n": 1})
    found = await coll.find_one({"_id": label})
    await coll.delete_one({"_id": label})
    check(f"calls on {label}", found == {"_id": label, "n": 1}, repr(found))
    await client.close()


async def cancelled() -> None:
    events: list[object] = []
    client = bsonic.Client(URI, app_name="spike-cancel")
    client.on("operation.cancelled", events.append)
    coll = client.database("wakeups")["checks"]
    await coll.delete_many({})
    admin = client.database("admin")
    # The server holds the next insert for 300 ms.
    await admin.command(
        {
            "configureFailPoint": "failCommand",
            "mode": {"times": 1},
            "data": {"failCommands": ["insert"], "blockConnection": True, "blockTimeMS": 300, "appName": "spike-cancel"},
        }
    )
    task = asyncio.ensure_future(coll.insert_one({"_id": "cancelled"}))
    await asyncio.sleep(0.1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    started = time.perf_counter()
    while not events and time.perf_counter() - started < 3:
        await asyncio.sleep(0.01)
    stored = await coll.find_one({"_id": "cancelled"})
    check("cancelled write reports operation.cancelled", bool(events), f"{len(events)} events, stored={stored}")
    # A cancelled read.
    read = asyncio.ensure_future(coll.find_one({"$where": "sleep(200) || true"}))
    await asyncio.sleep(0.05)
    read.cancel()
    try:
        await read
        check("cancelled read", False, "not cancelled")
    except asyncio.CancelledError:
        check("cancelled read", True)
    await admin.command({"configureFailPoint": "failCommand", "mode": "off"})
    await client.close()


async def timeout() -> None:
    client = bsonic.Client(URI, timeout=0.1)
    coll = client.database("wakeups")["checks"]
    await coll.insert_one({"_id": "t"})
    started = time.perf_counter()
    try:
        await coll.find_one({"$where": "sleep(1000) || true"})
        check("client timeout fires", False, "no timeout")
    except bsonic.OperationTimeoutError:
        elapsed = time.perf_counter() - started
        check("client timeout fires", elapsed < 0.5, f"after {elapsed * 1000:.0f} ms (timeout 100 ms)")
    await coll.delete_many({})
    await client.close()


def two_loops() -> None:
    client = bsonic.Client(URI)
    errors: list[BaseException] = []
    counts = [0, 0]

    def run(index: int) -> None:
        async def work() -> None:
            coll = client.database("wakeups")["reads"]
            deadline = time.perf_counter() + 1.0
            while time.perf_counter() < deadline:
                await coll.find_one({})
                counts[index] += 1

        try:
            asyncio.run(work())
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    alive = [thread.is_alive() for thread in threads]
    check("one client, two event loops in two threads", not errors and not any(alive), f"calls {counts}, errors {errors}, stuck {alive}")


def forked() -> None:
    async def parent_call() -> None:
        client = bsonic.Client(URI)
        await client.database("wakeups")["reads"].find_one({})

    asyncio.run(parent_call())
    pid = os.fork()
    if pid == 0:
        try:
            asyncio.run(basic("forked child"))
        finally:
            os._exit(0)
    _, status = os.waitpid(pid, 0)
    check("forked child exits", status == 0, f"status {status}")


def cancelled_as_loop_closes() -> None:
    """A write cancelled as its loop ends: does it finish while no event loop runs?

    Events reach Python only on an event loop, so this reads the client's gauges instead, which a
    thread without a loop can: the write's connection is in use until its reply is read.
    """
    client = bsonic.Client(URI, app_name="spike-closing")

    async def start() -> None:
        admin = client.database("admin")
        await admin.command(
            {
                "configureFailPoint": "failCommand",
                "mode": {"times": 1},
                "data": {"failCommands": ["insert"], "blockConnection": True, "blockTimeMS": 300, "appName": "spike-closing"},
            }
        )
        task = asyncio.ensure_future(client.database("wakeups")["checks"].insert_one({"_id": "closing"}))
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(start())
    time.sleep(0.6)  # no event loop runs meanwhile: the server answered the write 400 ms ago
    in_use = sum(pool.in_use for pool in client.metrics().pools)

    async def later() -> None:
        await client.database("admin").command({"configureFailPoint": "failCommand", "mode": "off"})
        await client.database("wakeups")["checks"].delete_many({})

    asyncio.run(later())
    check("write cancelled as its loop closed ends while no loop runs", in_use == 0, f"connections in use 400 ms after the reply: {in_use}")


async def idle_cpu() -> None:
    client = bsonic.Client(URI)
    await client.database("wakeups")["reads"].find_one({})
    cpu, wall = time.process_time(), time.perf_counter()
    await asyncio.sleep(3)
    used = time.process_time() - cpu
    check("idle process CPU", True, f"{used / (time.perf_counter() - wall) * 1000:.2f} ms of CPU per second while idle")
    await client.close()


if __name__ == "__main__":
    print(f"# mode={os.environ.get('BSONIC_SPIKE_MODE', 'threaded')}")
    asyncio.run(basic("asyncio"))
    try:
        import uvloop

        uvloop.run(basic("uvloop"))
    except ImportError:
        print("skip uvloop")
    asyncio.run(cancelled())
    asyncio.run(timeout())
    two_loops()
    forked()
    cancelled_as_loop_closes()
    asyncio.run(idle_cpu())
