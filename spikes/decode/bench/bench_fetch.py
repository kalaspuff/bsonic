"""Fetching from a local mongod: PyMongo's AsyncMongoClient and Motor against the Rust driver's
raw batches (decoded on the event loop's thread, or on runtime threads attached to Python).

For each call: wall time, CPU time of the whole process, and CPU time of the threads that run
Python (the event loop's thread, Motor's executor threads), which hold the GIL while they run
Python code, plus the time runtime threads spent attached to Python (the `threadsafe` wake).

    python bench/bench_fetch.py [--uri mongodb://127.0.0.1:27017] [--quick] [--only SUBSTRING]
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

import harness
import models
import spike_decode as sd
from bson.raw_bson import RawBSONDocument

DB, COLL = "bsonic_spike", "users"


async def measure(call: Callable[[], Awaitable[Any]], n: int) -> dict[str, float]:
    await call()  # warm-up (connections, executor threads)
    await call()
    reps = 5 if n >= 100_000 else 7 if n >= 10_000 else 50 if n >= 100 else 300
    gc.collect()
    walls = []
    before_threads = harness.python_threads_cpu_ns()
    before_cpu = time.process_time_ns()
    before_attached = sd.attached_ns()
    for _ in range(reps):
        start = time.perf_counter_ns()
        result = await call()
        walls.append(time.perf_counter_ns() - start)
        del result
    cpu = time.process_time_ns() - before_cpu
    python_cpu = harness.python_cpu_since(before_threads)
    attached = sd.attached_ns() - before_attached
    return {
        "wall": statistics.median(walls) / 1e9,
        "cpu": cpu / reps / 1e9,
        "python_cpu": python_cpu / reps / 1e9,
        "attached": attached / reps / 1e9,
        "gil": (python_cpu + attached) / reps / 1e9,
    }


def variants(uri: str) -> dict[str, Callable[[], Callable[[int], Callable[[], Awaitable[Any]]]]]:
    """Label to a setup (made inside the event loop) returning a factory of calls by size."""
    from motor.motor_asyncio import AsyncIOMotorClient
    from pymongo import AsyncMongoClient

    def pymongo(document_class: Any = dict, then: Callable[[list[Any]], Any] | None = None):
        def setup():
            client = AsyncMongoClient(uri, tz_aware=True, document_class=document_class)
            coll = client[DB][COLL]

            def make(n: int):
                async def call():
                    docs = await coll.find({}).limit(n).to_list()
                    return then(docs) if then else docs

                return call

            return make

        return setup

    def motor(then: Callable[[list[Any]], Any] | None = None):
        def setup():
            client = AsyncIOMotorClient(uri, tz_aware=True)
            coll = client[DB][COLL]

            def make(n: int):
                async def call():
                    docs = await coll.find({}).limit(n).to_list(None)
                    return then(docs) if then else docs

                return call

            return make

        return setup

    def rust(mode: str, plan: Any = None, wake: str = "port"):
        def setup():
            client = sd.Client(uri)

            def make(n: int):
                return lambda: client.find(DB, COLL, n, mode, plan, wake)

            return make

        return setup

    sd.configure()
    user = sd.plan_for(models.User)
    slots = sd.plan_for(models.SlotsUser)
    pydantic = sd.plan_for(models.NUser)
    return {
        "PyMongo async: dicts": pymongo(),
        "PyMongo async: RawBSONDocument (no decoding)": pymongo(RawBSONDocument),
        "PyMongo async: dicts + dataclasses in Python": pymongo(
            then=lambda docs: [models.user_from_dict(d) for d in docs]
        ),
        "PyMongo async: dicts + pydantic model_validate": pymongo(
            then=lambda docs: [models.PUser.model_validate(d) for d in docs]
        ),
        "Motor: dicts": motor(),
        "Rust: raw batches, counted (no Python objects)": rust("count"),
        "Rust: Cursor<RawDocumentBuf>, counted": rust("count_owned"),
        "Rust: dicts, built on the loop thread": rust("dicts"),
        "Rust: dataclasses, built on the loop thread": rust("models", user),
        "Rust: slots dataclasses, built on the loop thread": rust("models", slots),
        "Rust: pydantic, built on the loop thread": rust("models", pydantic),
        "Rust: dicts, built on a runtime thread (threadsafe)": rust("dicts", wake="threadsafe"),
        "Rust: dataclasses, built on a runtime thread (threadsafe)": rust("models", user, "threadsafe"),
    }


async def run(uri: str, sizes: tuple[int, ...], only: str) -> dict[str, Any]:
    rows: dict[str, dict[str, dict[str, float]]] = {}
    for label, setup in variants(uri).items():
        if only not in label:
            continue
        make = setup()
        rows[label] = {}
        for n in sizes:
            result = await measure(make(n), n)
            rows[label][str(n)] = result
            print(
                f"{label:<58} n={n:<7} wall {harness.fmt(result['wall']):>10}  cpu {harness.fmt(result['cpu']):>10}"
                f"  gil {harness.fmt(result['gil']):>10}",
                flush=True,
            )
        gc.collect()
    return rows


async def stall(uri: str) -> dict[str, Any]:
    """While 100,000 documents are fetched, a ticker task sleeps 1 ms at a time: the gaps between
    its ticks show how long the event loop runs nothing else. Built in one go, or in steps of a
    budget (the loop runs other tasks between them); GC collections are counted with gc.callbacks."""
    from pymongo import AsyncMongoClient

    sd.configure()
    user = sd.plan_for(models.User)
    rust = sd.Client(uri)
    pymongo = AsyncMongoClient(uri, tz_aware=True)
    collected: dict[str, float] = {"count": 0, "seconds": 0.0}
    started: list[float] = []

    def on_gc(phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            started.append(time.perf_counter())
        elif started:
            collected["count"] += 1
            collected["seconds"] += time.perf_counter() - started.pop()

    def rust_call(budget_us: int | None) -> Callable[[], Awaitable[Any]]:
        def call() -> Awaitable[Any]:
            if budget_us is None:
                return rust.find(DB, COLL, 100_000, "models", user)
            sd.set_step_budget(budget_us)
            return rust.find(DB, COLL, 100_000, "models", user, steps=True)

        return call

    calls: dict[str, Callable[[], Awaitable[Any]]] = {
        "PyMongo async: dicts": lambda: pymongo[DB][COLL].find({}).limit(100_000).to_list(),
        "Rust: dataclasses, built in one go": rust_call(None),
        "Rust: dataclasses, built in 1 ms steps": rust_call(1000),
        "Rust: dataclasses, built in 2 ms steps": rust_call(2000),
        "Rust: dataclasses, built in 5 ms steps": rust_call(5000),
        "Rust: dataclasses, built in 10 ms steps": rust_call(10_000),
        "Rust: dataclasses, built in 20 ms steps": rust_call(20_000),
        "Rust: dataclasses, built in 50 ms steps": rust_call(50_000),
    }
    gc.callbacks.append(on_gc)
    out: dict[str, Any] = {}
    for label, call in calls.items():
        runs = []
        for _ in range(4):
            result = await call()
            del result
            gc.collect()
            gaps: list[float] = []
            done = False

            async def ticker() -> None:
                last = time.perf_counter()
                while not done:
                    await asyncio.sleep(0.001)
                    now = time.perf_counter()
                    gaps.append(now - last)
                    last = now

            task = asyncio.create_task(ticker())
            await asyncio.sleep(0.01)
            collected.update(count=0, seconds=0.0)
            start = time.perf_counter()
            result = await call()
            wall = time.perf_counter() - start
            done = True
            await task
            gc_count, gc_seconds = collected["count"], collected["seconds"]
            del result
            gaps.sort()
            runs.append(
                {
                    "wall": wall,
                    "median_gap": gaps[len(gaps) // 2],
                    "p99_gap": gaps[min(len(gaps) - 1, int(len(gaps) * 0.99))],
                    "max_gap": gaps[-1],
                    "gc_count": gc_count,
                    "gc_seconds": gc_seconds,
                }
            )
        best = {key: statistics.median(run[key] for run in runs[1:]) for key in runs[0]}
        out[label] = best
        print(
            f"stall {label:<42} wall {harness.fmt(best['wall']):>10}  gaps: median {harness.fmt(best['median_gap'])},"
            f" p99 {harness.fmt(best['p99_gap'])}, max {harness.fmt(best['max_gap'])};"
            f" GC {best['gc_count']:.0f} collections, {harness.fmt(best['gc_seconds'])}",
            flush=True,
        )
    gc.callbacks.remove(on_gc)
    sd.set_step_budget(1000)
    await pymongo.close()
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--uri", default="mongodb://127.0.0.1:27017")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--only", default="")
    parser.add_argument("--stall-only", action="store_true")
    args = parser.parse_args()
    if args.stall_only:
        harness.save("stall", {"stall": asyncio.run(stall(args.uri))})
        return
    sizes = (1, 100, 10_000) if args.quick else harness.SIZES
    print(f"Python {sys.version.split()[0]}")
    rows = asyncio.run(run(args.uri, sizes, args.only))
    stalls = asyncio.run(stall(args.uri)) if not args.only else None
    harness.save("fetch" + ("-quick" if args.quick else ""), {"fetch": rows, "stall": stalls})


if __name__ == "__main__":
    main()
