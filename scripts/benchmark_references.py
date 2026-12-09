"""Measures the ways of reading documents with the documents their references point to.

    python scripts/mongodb.py run -- uv run python scripts/benchmark_references.py
    uv run python scripts/benchmark_references.py --uri mongodb://127.0.0.1:27017 --owners 100

It fills a collection with ``--houses`` documents (10,000 by default), each of which refers to an
owner (``Attr[bsonic.Ref[Owner]]``), ``--owners`` of them (as many as the houses by default, so
that each house refers to an owner of its own; fewer owners make houses share them), and reads 1,
100 and 10,000 houses in order of an indexed field, with their owners, by:

- ``find + fetch_refs()``: the query's ``all()`` (``first()`` for one), then
  ``bsonic.fetch_refs(houses, House.owner)``, two calls;
- ``fetch()``: ``query.fetch(House.owner)``, which reads the owners of each batch with one
  ``batch_get()`` (and ``first()`` with one aggregate);
- ``join()``: ``query.join(House.owner)``, one aggregate with a ``$lookup``;
- ``join() + condition``: ``query.join(House.owner, Owner.age >= 0)``, which every owner meets,
  so it reads the same houses with a ``$match`` on the owners;
- ``lookup() dicts``: the aggregation an application wrote before ``join()``,
  ``aggregate().match(...).sort(...).limit(...).lookup(House.owner, into="owners")``, which
  returns dicts;

and with the region of each owner too (``Owner.region``, one of ``--regions``, a second level):

- ``fetch() + fetch_refs() regions``: ``query.fetch(House.owner)``, then
  ``bsonic.fetch_refs(owners, Owner.region)`` of the owners it loaded, two calls;
- ``fetch(through=) regions``: ``query.fetch(House.owner, through=(Owner.region,))``, one call.

The figures are the time per call and the CPU time of this process per call (``time.process_time()``:
bsonic's Rust threads too; the server runs in another process and does not count), the median of
the mean over each round; rounds take turns between the ways. The published numbers come from the
wheel built with ``--profile dist`` (see ``scripts/benchmark.py``), the client pinned to two CPUs
(``taskset -c 2,3``) and the server to others.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import statistics
import sys
import time
from collections.abc import Awaitable, Callable

import bsonic
from bsonic import Attr, Ref, field

DATABASE = "bsonic_benchmark_references"
SIZES = (1, 100, 10_000)


class Region(bsonic.Model, collection="regions"):
    name: Attr[str] = field(default="")


class Owner(bsonic.Model, collection="owners"):
    name: Attr[str] = field(default="")
    email: Attr[str] = field(default="")
    age: Attr[int] = field(default=0)
    region: Attr[Ref[Region] | None] = field(default=None)


class House(bsonic.Model, collection="houses"):
    number: Attr[int] = field(default=0, index=True)
    street: Attr[str] = field(default="")
    rooms: Attr[int] = field(default=0)
    price: Attr[float] = field(default=0.0)
    owner: Attr[Ref[Owner]]


type Read = Callable[[], Awaitable[object]]


def ways(client: bsonic.Client, size: int) -> dict[str, Read]:
    """The ways of reading ``size`` houses with their owners, each a call that reads them once."""
    query = House.find(client, House.number < size).sort(House.number)

    async def find_and_fetch_refs() -> object:
        if size == 1:
            house = await query.first()
            assert house is not None
            await bsonic.fetch_refs([house], House.owner)
            return house
        houses = await query.all()
        await bsonic.fetch_refs(houses, House.owner)
        return houses

    def read(chosen: bsonic.Query[House]) -> Read:
        async def call() -> object:
            if size == 1:
                return await chosen.first()
            return await chosen.all()

        return call

    async def lookup() -> object:
        aggregation = (
            client.model(House)
            .aggregate()
            .match(House.number < size)
            .sort(House.number)
            .limit(size)
            .lookup(House.owner, into="owners")
        )
        return await aggregation.all()

    async def fetch_and_fetch_regions() -> object:
        loading = query.fetch(House.owner)
        if size == 1:
            house = await loading.first()
            assert house is not None
            houses = [house]
        else:
            houses = await loading.all()
        owners = [house.owner.value for house in houses if house.owner.value is not None]
        await bsonic.fetch_refs(owners, Owner.region)
        return houses[0] if size == 1 else houses

    return {
        "find + fetch_refs()": find_and_fetch_refs,
        "fetch()": read(query.fetch(House.owner)),
        "join()": read(query.join(House.owner)),
        "join() + condition": read(query.join(House.owner, Owner.age >= 0)),
        "lookup() dicts": lookup,
        "fetch() + fetch_refs() regions": fetch_and_fetch_regions,
        "fetch(through=) regions": read(query.fetch(House.owner, through=(Owner.region,))),
    }


async def fill(client: bsonic.Client, houses: int, owners: int, regions: int) -> None:
    await client.model(House).collection.drop()
    await client.model(Owner).collection.drop()
    await client.model(Region).collection.drop()
    await client.ensure_indexes(House, Owner, Region)
    places = [Region(name=f"region {number}") for number in range(regions)]
    await client.model(Region).batch_create(places)
    made = [
        Owner(
            name=f"owner {number}",
            email=f"owner{number}@example.com",
            age=20 + number % 60,
            region=Ref(places[number % regions]),
        )
        for number in range(owners)
    ]
    for start in range(0, owners, 1000):
        await client.model(Owner).batch_create(made[start : start + 1000])
    for start in range(0, houses, 1000):
        await client.model(House).batch_create(
            House(
                number=number,
                street=f"street {number}",
                rooms=number % 7,
                price=number * 1.5,
                owner=Ref(made[number % owners]),
            )
            for number in range(start, min(start + 1000, houses))
        )


async def check(client: bsonic.Client, size: int) -> None:
    """Every way reads the same houses and owners."""
    expected: list[tuple[int, str | None]] | None = None
    regions: list[str | None] | None = None
    for name, call in ways(client, size).items():
        result = await call()
        if name == "lookup() dicts":
            assert isinstance(result, list)
            found: list[tuple[int, str | None]] = [
                (document["number"], document["owners"][0]["name"]) for document in result
            ]
        else:
            houses = [result] if isinstance(result, House) else result
            assert isinstance(houses, list)
            found = [(house.number, house.owner.value.name if house.owner.value else None) for house in houses]
        assert expected is None or found == expected, name
        expected = found
        if name.endswith("regions"):
            houses = [result] if isinstance(result, House) else result
            assert isinstance(houses, list)
            named = [_region(house) for house in houses]
            assert None not in named, name
            assert regions is None or named == regions, name
            regions = named


def _region(house: House) -> str | None:
    owner = house.owner.value
    if owner is None or owner.region is None:
        return None
    region = owner.region.value
    return region.name if region is not None else None


async def measure(
    client: bsonic.Client, sizes: list[int], rounds: int, seconds: float
) -> dict[tuple[int, str], list[tuple[float, float]]]:
    results: dict[tuple[int, str], list[tuple[float, float]]] = {}
    for size in sizes:
        await check(client, size)
        reads = ways(client, size)
        calls: dict[str, int] = {}
        for name, call in reads.items():  # warm up, and size each round to about `seconds`
            started = time.perf_counter()
            await call()
            calls[name] = max(1, int(seconds / max(time.perf_counter() - started, 1e-6)))
        names = list(reads)
        for round_ in range(rounds):
            for name in names if round_ % 2 == 0 else names[::-1]:
                call, count = reads[name], calls[name]
                gc.collect()
                wall, cpu = time.perf_counter(), time.process_time()
                for _ in range(count):
                    await call()
                wall, cpu = time.perf_counter() - wall, time.process_time() - cpu
                results.setdefault((size, name), []).append((wall / count * 1e6, cpu / count * 1e6))
        print(f"{size:,} houses: {rounds} rounds measured", flush=True)
    return results


def table(results: dict[tuple[int, str], list[tuple[float, float]]], sizes: list[int]) -> str:
    names = list(dict.fromkeys(name for _, name in results))
    head = "| | " + " | ".join(f"{size:,}: time / CPU per call" for size in sizes) + " |"
    lines = [head, "| --- |" + " --- |" * len(sizes)]
    for name in names:
        cells = []
        for size in sizes:
            samples = results[(size, name)]
            wall = statistics.median(sample[0] for sample in samples)
            cpu = statistics.median(sample[1] for sample in samples)
            cells.append(f"{_shown(wall)} / {_shown(cpu)}")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _shown(microseconds: float) -> str:
    return f"{microseconds / 1000:,.1f} ms" if microseconds >= 10_000 else f"{microseconds:,.0f} µs"


async def run(arguments: argparse.Namespace) -> None:
    async with bsonic.Client(arguments.uri, default_database=arguments.database) as client:
        await fill(client, arguments.houses, arguments.owners or arguments.houses, arguments.regions)
        sizes = [size for size in arguments.sizes if size <= arguments.houses]
        results = await measure(client, sizes, arguments.rounds, arguments.seconds)
        print()
        print(
            f"{arguments.houses:,} houses, {arguments.owners or arguments.houses:,} owners, {arguments.regions:,} "
            "regions; time / client CPU per call:"
        )
        print(table(results, sizes))
        if not arguments.keep:
            await client.database(arguments.database).drop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--uri", default=None, help="the deployment (default: $BSONIC_TEST_URI)")
    parser.add_argument("--database", default=DATABASE)
    parser.add_argument("--houses", type=int, default=10_000)
    parser.add_argument("--owners", type=int, default=0, help="owners the houses refer to (default: one per house)")
    parser.add_argument("--regions", type=int, default=100, help="regions the owners are in")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--seconds", type=float, default=0.3, help="the length of each round of each way")
    parser.add_argument("--keep", action="store_true", help="keep the database")
    arguments = parser.parse_args(argv)
    if arguments.uri is None:
        import os

        arguments.uri = os.environ.get("BSONIC_TEST_URI")
        if not arguments.uri:
            parser.error("give --uri, or run it under scripts/mongodb.py run")
    asyncio.run(run(arguments))
    return 0


if __name__ == "__main__":
    sys.exit(main())
