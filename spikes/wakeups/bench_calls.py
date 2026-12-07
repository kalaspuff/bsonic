"""Client CPU per call of the commands the wake-up spike looks at, with the split between threads.

    taskset -c 2,3 python bench_calls.py --uri mongodb://127.0.0.1:PORT/ [--rounds 7] [--json out.json]

Measures, through ``bsonic.Collection`` (dicts): ``find_one({"_id": id})``, ``insert_one`` of a
small document, ``find({}, limit=100).to_list()``, ``find({}, limit=10_000).to_list()``, and 200
``find_one`` calls at once (``asyncio.gather``), the last per call. Each figure is the median over
``--rounds`` rounds (the variants take turns) of the CPU time of this process per call
(``time.process_time()``: every thread), the event loop's thread's share of it and the other
threads' (from ``/proc/self/task/*/stat``, 10 ms resolution, so rounds are long), the time per
call, and the voluntary context switches per call of each side (``/proc/self/task/*/status``).
``--pymongo`` adds PyMongo's ``AsyncMongoClient`` for the same calls, as a control.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import random
import statistics
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import bsonic

CLK = os.sysconf("SC_CLK_TCK")


def threads() -> dict[int, tuple[float, int]]:
    """CPU seconds and voluntary context switches of each thread of this process."""
    out = {}
    for tid in os.listdir("/proc/self/task"):
        try:
            with open(f"/proc/self/task/{tid}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            with open(f"/proc/self/task/{tid}/status") as f:
                switches = next(int(line.split()[1]) for line in f if line.startswith("voluntary_ctxt_switches"))
        except (FileNotFoundError, ProcessLookupError):
            continue
        out[int(tid)] = ((int(fields[11]) + int(fields[12])) / CLK, switches)
    return out


def steal() -> float:
    """Seconds the hypervisor took from this process's CPUs (``steal`` in ``/proc/stat``)."""
    mine = {f"cpu{cpu}" for cpu in os.sched_getaffinity(0)}
    with open("/proc/stat") as f:
        return sum(int(line.split()[8]) for line in f if line.split()[0] in mine) / CLK


def document(i: int) -> dict[str, Any]:
    return {
        "name": f"user {i}",
        "email": f"user{i}@example.com",
        "age": 20 + i % 50,
        "score": i * 0.5,
        "active": i % 2 == 0,
        "status": "active",
        "tags": ["a", "b", "c"],
        "balance": i * 10,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "address": {"street": f"{i} Main St", "city": "Stockholm", "postcode": "11122", "country": "SE"},
    }


Call = Callable[[], Awaitable[object]]


async def measure(call: Call, calls: int, per: int) -> dict[str, float]:
    gc.collect()
    me = threading.get_native_id()
    before = threads()
    cpu, wall = time.process_time(), time.perf_counter()
    for _ in range(calls):
        await call()
    cpu, wall = time.process_time() - cpu, time.perf_counter() - wall
    after = threads()
    n = calls * per
    loop_cpu = after[me][0] - before[me][0]
    loop_sw = after[me][1] - before[me][1]
    other_cpu = sum(v[0] - before.get(t, (0.0, 0))[0] for t, v in after.items() if t != me)
    other_sw = sum(v[1] - before.get(t, (0.0, 0))[1] for t, v in after.items() if t != me)
    return {
        "cpu": cpu / n,
        "wall": wall / n,
        "loop_cpu": loop_cpu / n,
        "other_cpu": other_cpu / n,
        "loop_switches": loop_sw / n,
        "other_switches": other_sw / n,
    }


async def calls_in(call: Call, seconds: float) -> int:
    count, start = 0, time.perf_counter()
    while (elapsed := time.perf_counter() - start) < 0.2:
        await call()
        count += 1
    return max(1, round(count * seconds / elapsed))


def fmt(seconds: float) -> str:
    return f"{seconds * 1e6:9.1f} µs" if seconds < 1e-3 else f"{seconds * 1e3:9.2f} ms"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--uri", default=os.environ.get("BSONIC_TEST_URI", "mongodb://127.0.0.1:27017/"))
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--seconds", type=float, default=1.0, help="length of a round of each call")
    parser.add_argument("--only", nargs="*", help="names of the calls to measure")
    parser.add_argument("--pymongo", action="store_true")
    parser.add_argument("--json", help="write the medians here")
    parser.add_argument("--label", default=os.environ.get("BENCH_LABEL", ""))
    parser.add_argument("--uvloop", action="store_true", help="(given to the script's runner)")
    args = parser.parse_args()

    client = bsonic.Client(args.uri)
    db = client.database("wakeups")
    reads, writes = db["reads"], db["writes"]
    if await reads.count_documents({}) != 10_000:
        await reads.drop()
        await reads.insert_many([document(i) for i in range(10_000)])
    ids = [d["_id"] for d in await reads.find({}, projection=["_id"], limit=1_000).to_list()]
    random.Random(1).shuffle(ids)
    turn = iter(range(1 << 62))

    def next_id() -> Any:
        return ids[next(turn) % len(ids)]

    small = {"name": "x", "n": 1}

    async def gather200() -> None:
        await asyncio.gather(*(reads.find_one({"_id": next_id()}) for _ in range(200)))

    variants: dict[str, tuple[Call, int]] = {
        "find_one": (lambda: reads.find_one({"_id": next_id()}), 1),
        "insert_one": (lambda: writes.insert_one(dict(small)), 1),
        "find 100": (lambda: reads.find({}, limit=100).to_list(), 1),
        "find 10,000": (lambda: reads.find({}, limit=10_000).to_list(), 1),
        "200 find_one at once": (gather200, 200),
    }
    if args.pymongo:
        from pymongo import AsyncMongoClient  # noqa: PLC0415

        pm = AsyncMongoClient(args.uri)
        preads, pwrites = pm["wakeups"]["reads"], pm["wakeups"]["writes"]
        pids = [d["_id"] for d in await preads.find({}, {"_id": 1}).limit(1_000).to_list()]
        pturn = iter(range(1 << 62))

        def pnext() -> Any:
            return pids[next(pturn) % len(pids)]

        async def pgather200() -> None:
            await asyncio.gather(*(preads.find_one({"_id": pnext()}) for _ in range(200)))

        variants |= {
            "pymongo find_one": (lambda: preads.find_one({"_id": pnext()}), 1),
            "pymongo insert_one": (lambda: pwrites.insert_one(dict(small)), 1),
            "pymongo find 100": (lambda: preads.find({}).limit(100).to_list(), 1),
            "pymongo find 10,000": (lambda: preads.find({}).limit(10_000).to_list(), 1),
            "pymongo 200 find_one at once": (pgather200, 200),
        }
    if args.only:
        variants = {k: v for k, v in variants.items() if k in args.only}
    counts = {name: await calls_in(call, args.seconds) for name, (call, _) in variants.items()}
    stolen, started = steal(), time.perf_counter()
    results: dict[str, list[dict[str, float]]] = {name: [] for name in variants}
    for _ in range(args.rounds):
        for name, (call, per) in variants.items():
            results[name].append(await measure(call, counts[name], per))
    stolen = (steal() - stolen) / (time.perf_counter() - started) / len(os.sched_getaffinity(0))
    await writes.delete_many({})
    medians = {}
    print(
        f"# {args.label} mode={os.environ.get('BSONIC_SPIKE_MODE', 'threaded')}"
        f" loop={type(asyncio.get_running_loop()).__module__} steal={stolen:.1%}"
    )
    for name, rounds in results.items():
        m = {key: statistics.median(r[key] for r in rounds) for key in rounds[0]}
        spread = (min(r["cpu"] for r in rounds), max(r["cpu"] for r in rounds))
        m["cpu_min"], m["cpu_max"] = spread
        medians[name] = m
        print(
            f"{name:<30} CPU {fmt(m['cpu'])} (loop {fmt(m['loop_cpu'])}, other threads {fmt(m['other_cpu'])})"
            f"  time {fmt(m['wall'])}  switches/call loop {m['loop_switches']:.2f} other {m['other_switches']:.2f}"
            f"  [{fmt(spread[0]).strip()} - {fmt(spread[1]).strip()}]",
            flush=True,
        )
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"label": args.label, "steal": stolen, "results": medians}, f, indent=1)


if __name__ == "__main__":
    import sys

    if "--uvloop" in sys.argv:
        import uvloop  # noqa: PLC0415

        uvloop.run(main())
    else:
        asyncio.run(main())
