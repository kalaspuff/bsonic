"""How long a large read stalls the event loop: ``python pauses.py URI``.

A task sleeps 1 ms at a time beside ``find({}, limit=N).to_list()`` of the benchmark's documents
(``scripts/benchmark.py``'s collection, 100,000 documents), as ADR 0004 measured the steps of
decoding; prints the longest and the 99th percentile gap between its wake-ups, and the read's time.
"""

import asyncio
import statistics
import sys
import time

import bsonic


async def main() -> None:
    client = bsonic.Client(sys.argv[1])
    users = client.database("bsonic_benchmark")["users"]
    for size in (10_000, 100_000):
        longest, p99, took = [], [], []
        for _ in range(5):
            gaps: list[float] = []
            done = False

            async def ticker() -> None:
                last = time.perf_counter()
                while not done:
                    await asyncio.sleep(0.001)
                    now = time.perf_counter()
                    gaps.append(now - last)
                    last = now

            task = asyncio.ensure_future(ticker())
            await asyncio.sleep(0.01)
            started = time.perf_counter()
            await users.find({}, limit=size).to_list()
            took.append(time.perf_counter() - started)
            done = True
            await task
            gaps.sort()
            longest.append(gaps[-1])
            p99.append(gaps[int(len(gaps) * 0.99)])
        print(
            f"find {size:>7,}: read {statistics.median(took) * 1000:6.1f} ms, longest pause "
            f"{statistics.median(longest) * 1000:5.1f} ms (runs {min(longest) * 1000:.1f}-{max(longest) * 1000:.1f}), "
            f"99th percentile {statistics.median(p99) * 1000:4.1f} ms",
            flush=True,
        )


asyncio.run(main())
