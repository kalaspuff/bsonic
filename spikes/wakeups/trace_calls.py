"""A fixed number of one kind of call, for strace: ``python trace_calls.py URI KIND N``.

KIND is ``find_one``, ``insert_one``, ``find100``, ``find10k`` or ``gather200``; the calls run after
a warm-up of 200, between two ``os.getppid()`` system calls that mark where they start and end in a trace.
"""

import asyncio
import os
import sys

import bsonic


async def main() -> None:
    uri, kind, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
    client = bsonic.Client(uri)
    reads = client.database("wakeups")["reads"]
    writes = client.database("wakeups")["writes"]
    ids = [d["_id"] for d in await reads.find({}, projection=["_id"], limit=1_000).to_list()]

    async def one(i: int) -> None:
        if kind == "find_one":
            await reads.find_one({"_id": ids[i % len(ids)]})
        elif kind == "insert_one":
            await writes.insert_one({"name": "x", "n": i})
        elif kind == "find100":
            await reads.find({}, limit=100).to_list()
        elif kind == "find10k":
            await reads.find({}, limit=10_000).to_list()
        elif kind == "gather200":
            await asyncio.gather(*(reads.find_one({"_id": ids[(i + j) % len(ids)]}) for j in range(200)))

    for i in range(200):
        await one(i)
    os.getppid()
    for i in range(n):
        await one(i)
    os.getppid()


asyncio.run(main())
