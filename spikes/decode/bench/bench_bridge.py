"""What an await that crosses into Rust costs: a no-op awaitable (resolved through the socket-pair
port, or by a runtime thread with call_soon_threadsafe, as pyo3-async-runtimes does), one after
another and 100 at a time, against asyncio itself; and a `ping` round trip per driver.

    python bench/bench_bridge.py [--uri mongodb://127.0.0.1:27017]
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import time
from collections.abc import Awaitable, Callable
from typing import Any

import harness
import spike_decode as sd


async def per_await(make: Callable[[], Awaitable[Any]], concurrent: int, rounds: int) -> dict[str, float]:
    for _ in range(50):
        await asyncio.gather(*(make() for _ in range(concurrent)))
    gc.collect()
    cpu = time.process_time_ns()
    threads = harness.python_threads_cpu_ns()
    attached = sd.attached_ns()
    start = time.perf_counter_ns()
    for _ in range(rounds):
        if concurrent == 1:
            await make()
        else:
            await asyncio.gather(*(make() for _ in range(concurrent)))
    wall = time.perf_counter_ns() - start
    count = rounds * concurrent
    return {
        "wall": wall / count / 1e9,
        "cpu": (time.process_time_ns() - cpu) / count / 1e9,
        "gil": (harness.python_cpu_since(threads) + sd.attached_ns() - attached) / count / 1e9,
    }


async def run(uri: str) -> dict[str, Any]:
    from motor.motor_asyncio import AsyncIOMotorClient
    from pymongo import AsyncMongoClient

    loop = asyncio.get_running_loop()

    def plain_future() -> asyncio.Future[None]:
        future = loop.create_future()
        loop.call_soon(future.set_result, None)
        return future

    rust = sd.Client(uri)
    pymongo = AsyncMongoClient(uri)
    motor = AsyncIOMotorClient(uri)
    cases: dict[str, tuple[Callable[[], Awaitable[Any]], int]] = {
        "asyncio.sleep(0)": (lambda: asyncio.sleep(0), 1),
        "asyncio future resolved by call_soon": (plain_future, 1),
        "asyncio run_in_executor (a thread and back)": (lambda: loop.run_in_executor(None, int), 1),
        "Rust no-op, port (one after another)": (lambda: sd.noop("port"), 1),
        "Rust no-op, port (100 at a time)": (lambda: sd.noop("port"), 100),
        "Rust no-op, threadsafe (one after another)": (lambda: sd.noop("threadsafe"), 1),
        "Rust no-op, threadsafe (100 at a time)": (lambda: sd.noop("threadsafe"), 100),
        "ping: Rust driver, port": (lambda: rust.ping("port"), 1),
        "ping: Rust driver, threadsafe": (lambda: rust.ping("threadsafe"), 1),
        "ping: PyMongo async": (lambda: pymongo.admin.command("ping"), 1),
        "ping: Motor": (lambda: motor.admin.command("ping"), 1),
        "ping: Rust driver, port (100 at a time)": (lambda: rust.ping("port"), 100),
        "ping: PyMongo async (100 at a time)": (lambda: pymongo.admin.command("ping"), 100),
        "ping: Motor (100 at a time)": (lambda: motor.admin.command("ping"), 100),
    }
    rows = {}
    for label, (make, concurrent) in cases.items():
        rounds = max(20, 20_000 // concurrent) if "ping" not in label else max(10, 3000 // concurrent)
        rows[label] = await per_await(make, concurrent, rounds)
        r = rows[label]
        print(
            f"{label:<48} wall {r['wall'] * 1e6:8.1f} µs  cpu {r['cpu'] * 1e6:8.1f} µs  gil {r['gil'] * 1e6:8.1f} µs",
            flush=True,
        )
    await pymongo.close()
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--uri", default="mongodb://127.0.0.1:27017")
    args = parser.parse_args()
    rows = asyncio.run(run(args.uri))
    harness.save("bridge", {"bridge": rows})


if __name__ == "__main__":
    main()
