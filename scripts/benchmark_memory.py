"""Measures the in-memory MongoDB on large collections: reads and writes by a long ``$in``, and a large cascade.

    uv run python scripts/benchmark_memory.py
    uv run python scripts/benchmark_memory.py --sizes 10000 --rounds 5 --cascade 0

It fills a collection of the in-memory MongoDB (``bsonic.testing.memory_client()``) with
``--sizes`` documents (10,000 and 100,000 by default), each with an ``_id``, a ``key`` that an
index holds and a ``plain`` copy of it that no index holds, and times the commands that carry a
``$in`` of 1,000 values (``--ids``) on each of the three fields:

- ``find``: ``collection.find({field: {"$in": values}}).to_list()``;
- ``update``: ``update_many({field: {"$in": values}}, {"$inc": {"n": 1}})``;
- ``delete``: ``delete_many({field: {"$in": values}})``, after which the documents are inserted
  again (not timed).

Then the delete of one document that ``--cascade`` documents (50,000 by default; 0 leaves it out)
refer to with ``on_delete="cascade"``, through bsonic's models (``max_cascade=None``), without a
transaction (``atomic=False``) and in one (the default).

Each figure is the median wall-clock time of ``--rounds`` calls (one for the cascade). The
in-memory MongoDB runs in the client's process, so the time is its CPU time too. ``uv run`` builds
the extension that the tests use with Cargo's ``release`` profile (without link-time
optimization); the wheel built with ``--profile dist`` (see ``scripts/benchmark.py``) shows what
an installed bsonic does.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from collections.abc import Awaitable, Callable
from typing import Any

import bsonic
from bsonic import Attr, Ref, field
from bsonic.testing import memory_client

DATABASE = "bsonic_benchmark_memory"


class Writer(bsonic.Model, collection="writers", database=DATABASE):
    name: Attr[str] = field(default="")


class Novel(bsonic.Model, collection="novels", database=DATABASE):
    writer: Attr[Ref[Writer]] = field(on_delete="cascade", index=True)
    title: Attr[str] = field(default="")


type Call = Callable[[], Awaitable[object]]


async def timed(call: Call, rounds: int, after: Call | None) -> float:
    """The median time of ``rounds`` calls, in seconds; ``after`` runs after each, untimed."""
    times = []
    for _ in range(rounds):
        started = time.perf_counter()
        await call()
        times.append(time.perf_counter() - started)
        if after is not None:
            await after()
    return statistics.median(times)


async def operations(size: int, ids: int, rounds: int) -> None:
    client = memory_client()
    collection = client.database(DATABASE).collection(f"documents_{size}")
    await collection.create_index({"key": 1})
    documents = [{"_id": number, "key": number, "plain": number, "n": 0} for number in range(size)]
    for start in range(0, size, 10_000):
        await collection.insert_many(documents[start : start + 10_000])
    # Values spread over the whole collection, as the ids of a cascade are.
    step = max(1, size // ids)
    values = list(range(0, size, step))[:ids]
    chosen = [documents[value] for value in values]

    async def reinsert() -> None:
        await collection.insert_many(chosen)

    for name in ("_id", "key", "plain"):
        condition: dict[str, Any] = {name: {"$in": values}}

        async def find_all(condition: dict[str, Any] = condition) -> object:
            return await collection.find(condition).to_list()

        async def update_all(condition: dict[str, Any] = condition) -> object:
            return await collection.update_many(condition, {"$inc": {"n": 1}})

        async def delete_all(condition: dict[str, Any] = condition) -> object:
            return await collection.delete_many(condition)

        find = await timed(find_all, rounds, None)
        update = await timed(update_all, rounds, None)
        delete = await timed(delete_all, rounds, reinsert)
        print(
            f"{size:>9,} documents  $in of {len(values):,} on {name:<6} "
            f"find {find * 1000:>10.1f} ms  update {update * 1000:>10.1f} ms  delete {delete * 1000:>10.1f} ms",
            flush=True,
        )


async def cascade(count: int, atomic: bool) -> None:
    client = memory_client()
    with bsonic.use(client):
        writer = await Writer.create(name="w")
        novels = client.model(Novel)
        for start in range(0, count, 10_000):
            numbers = range(start, min(count, start + 10_000))
            await novels.batch_create([Novel(writer=Ref(writer), title=str(number)) for number in numbers])
        started = time.perf_counter()
        await client.model(Writer).delete(writer, atomic=atomic, max_cascade=None)
        elapsed = time.perf_counter() - started
        left = await novels.find().count()
    assert left == 0, left
    print(f"cascade of {count:,} documents, atomic={atomic}: {elapsed * 1000:,.0f} ms", flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000])
    parser.add_argument("--ids", type=int, default=1_000)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--cascade", type=int, default=50_000)
    arguments = parser.parse_args()
    for size in arguments.sizes:
        await operations(size, arguments.ids, arguments.rounds)
    if arguments.cascade:
        for atomic in (False, True):
            await cascade(arguments.cascade, atomic)


if __name__ == "__main__":
    asyncio.run(main())
