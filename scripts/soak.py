"""A soak test: about a million mixed operations, and checks that the process returns to a steady state.

Runs model writes and reads, queries whose cursors are left unfinished, cancelled calls, change
streams opened and closed, transactions, GridFS uploads and downloads, and batches, from several
tasks at once, against the in-memory MongoDB or a deployment. At checkpoints it lets every call
end, collects garbage and samples what a leak would grow: the resident memory, Python's objects
(``gc``), open file descriptors, threads, asyncio tasks, and the client's own gauges (calls in
flight, connections checked out). After a warm-up, each must stay within a bound of what it was
at the first checkpoint after the warm-up; the script prints the samples and exits with 1 when one
does not.

Threads are the exception: the runtime's blocking pool (Tokio's, whose threads are named
``bsonic-worker`` like its workers) grows with the work it was handed at once and keeps an idle
thread for ten seconds, so the count may plateau above the baseline while operations run. A thread
count that grows at every checkpoint of the second half fails if the threads it gained are still
there once the operations end and the pool's idle threads had time to end (up to 15 seconds), and
the count must then fall back within the bound of the fewest threads of any checkpoint: a thread
that leaked never ends, where pool threads that started late (a short run's half is three samples)
do. (The baseline itself may count pool threads, which would hide as many leaked ones.)

On the in-memory MongoDB, the first change stream starts the store's record of changes, which grows
to 64 MiB (about 80 MiB of resident memory) and then holds: a full run reaches it in the warm-up,
while a short run counts what it records against the RSS bound (about 45 MiB of 64 in CI's run).

    # On the in-memory MongoDB:
    uv run python scripts/soak.py
    # On a replica set:
    python scripts/mongodb.py run --topology replset -- uv run python scripts/soak.py
    # Short runs, as CI does (on the in-memory MongoDB, and on a replica set):
    uv run python scripts/soak.py --operations 50000 --checkpoints 10
    python scripts/mongodb.py run --topology replset -- uv run python scripts/soak.py --operations 20000 --checkpoints 8

The deployment is ``--uri``, else ``BSONIC_TEST_URI`` (which ``scripts/mongodb.py run`` sets),
else the in-memory MongoDB. The script writes to a database of its own (``bsonic_soak_<pid>``) and
drops it at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import itertools
import os
import random
import sys
import threading
import time
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime  # noqa: TC003 - the models' annotations are resolved at run time
from pathlib import Path
from typing import Annotated, Any

import bsonic
import bsonic.testing
from bsonic import Attr, field

# ---- models -------------------------------------------------------------------------------------


class Line(bsonic.Document):
    sku: Attr[str]
    quantity: Attr[int] = field(default=1, ge=0)


class Order(bsonic.Model, collection="soak_orders"):
    customer: Attr[str] = field(index=True)
    total: Attr[float] = field(default=0.0)
    lines: Attr[list[Line]] = field(default_factory=list)
    tags: Attr[set[str]] = field(default_factory=set)
    at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


def _pydantic_model() -> type[Any]:
    import pydantic

    class Note(bsonic.PydanticModel, collection="soak_notes"):
        author: Annotated[str, bsonic.Indexed()]
        text: str = ""
        score: int = pydantic.Field(default=0, ge=0)

    return Note


# ---- samples ------------------------------------------------------------------------------------


@dataclass
class Sample:
    """What a leak would grow, at one checkpoint."""

    operations: int
    seconds: float
    rss_mib: float
    objects: int
    fds: int
    threads: int
    tasks: int
    in_flight: int
    connections_in_use: int
    connections: int
    #: How many threads have each name (``/proc``; empty where it does not exist).
    thread_names: dict[str, int] = dataclass_field(default_factory=dict)


def _rss_mib() -> float:
    for line in Path("/proc/self/status").read_text().splitlines() if Path("/proc/self/status").exists() else ():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    import resource  # not Linux: the peak, which only grows (bytes on macOS, KiB elsewhere)

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def _fds() -> int:
    for directory in ("/proc/self/fd", "/dev/fd"):
        with contextlib.suppress(OSError):
            return len(os.listdir(directory))
    return -1


async def _sample(client: bsonic.Client, operations: int, started: float) -> Sample:
    """Lets every call end, collects garbage, and samples."""
    await asyncio.sleep(0.05)
    await bsonic._core.cancelled_writes_ended()
    for _ in range(3):
        gc.collect()
        await asyncio.sleep(0.02)  # cursors closed by garbage collection are killed in the background
    metrics = client.metrics()
    return Sample(
        operations=operations,
        seconds=time.monotonic() - started,
        rss_mib=_rss_mib(),
        objects=len(gc.get_objects()),
        fds=_fds(),
        threads=_threads(),
        tasks=len(asyncio.all_tasks()),
        in_flight=metrics.in_flight,
        connections_in_use=sum(pool.in_use for pool in metrics.pools),
        connections=sum(pool.connections for pool in metrics.pools),
        thread_names=_thread_names(),
    )


def _threads() -> int:
    return threading.active_count() + _native_threads()


def _thread_names() -> dict[str, int]:
    """How many threads have each name, from /proc where it exists."""
    names: dict[str, int] = {}
    with contextlib.suppress(OSError):
        for task in os.listdir("/proc/self/task"):
            with contextlib.suppress(OSError):
                name = Path(f"/proc/self/task/{task}/comm").read_text().strip()
                names[name] = names.get(name, 0) + 1
    return dict(sorted(names.items()))


async def _settled_threads(limit: int, timeout: float = 15.0) -> tuple[int, float]:
    """The thread count once it is at most ``limit``, or after ``timeout``, and the seconds waited.

    The idle threads of the runtime's blocking pool end ten seconds after their last work.
    """
    started = time.monotonic()
    while (count := _threads()) > limit and time.monotonic() - started < timeout:  # noqa: ASYNC110 - threads end on their own
        await asyncio.sleep(0.25)
    return count, time.monotonic() - started


def _native_threads() -> int:
    """Threads Python does not know of (the runtime's), from /proc where it exists."""
    with contextlib.suppress(OSError):
        return len(os.listdir("/proc/self/task")) - threading.active_count()
    return 0


# ---- the workload -------------------------------------------------------------------------------


@dataclass
class Workload:
    client: bsonic.Client
    note: type[Any]
    transactions: bool
    change_streams: bool
    rng: random.Random
    ids: list[Any] = dataclass_field(default_factory=list)
    files: list[Any] = dataclass_field(default_factory=list)
    counts: dict[str, int] = dataclass_field(default_factory=dict)
    errors: dict[str, int] = dataclass_field(default_factory=dict)

    def _order(self) -> Order:
        return Order(
            customer=f"c{self.rng.randrange(50)}",
            total=self.rng.random() * 100,
            lines=[Line(sku=f"s{n}", quantity=n) for n in range(self.rng.randrange(4))],
            tags={f"t{self.rng.randrange(5)}" for _ in range(self.rng.randrange(3))},
        )

    def _known(self) -> Any | None:
        return self.rng.choice(self.ids) if self.ids else None

    async def create(self) -> None:
        order = await self.client.model(Order).create(self._order())
        self.ids.append(order.id)
        while len(self.ids) > 2000:  # a bounded collection: the oldest go
            oldest = self.ids.pop(0)
            try:
                await self.client.model(Order).delete(oldest)
            except BaseException:  # perhaps never sent: deleted later
                self.ids.append(oldest)
                raise

    async def get(self) -> None:
        if (known := self._known()) is not None:
            await self.client.model(Order).get(known)

    async def save(self) -> None:
        if (known := self._known()) is None:
            return
        order = await self.client.model(Order).get(known)
        if order is not None:
            order.total += 1
            order.lines.append(Line(sku="extra"))
            with contextlib.suppress(bsonic.VersionConflictError, bsonic.DocumentNotFoundError):
                await order.save()

    async def update(self) -> None:
        if (known := self._known()) is not None:
            with contextlib.suppress(bsonic.DocumentNotFoundError):
                await self.client.model(Order).update(known, Order.total.increment(1), Order.tags.add(["updated"]))

    async def query(self) -> None:
        customer = f"c{self.rng.randrange(50)}"
        await Order.find(self.client, Order.customer == customer).sort(Order.total.desc()).limit(20).all()

    async def unfinished_cursor(self) -> None:
        """A query read in batches, left after its first documents (closed by garbage collection)."""
        async for _ in Order.find(self.client).batch_size(5):
            break

    async def cancelled(self) -> None:
        """A write or a read, cancelled after it started."""
        order = self._order() if self.rng.random() < 0.5 else None
        call = self.client.model(Order).create(order) if order is not None else self.query()
        task = asyncio.ensure_future(call)
        for _ in range(self.rng.randrange(3)):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        if order is not None:
            # A create cancelled after it was sent is still written (one cancelled before is
            # never sent): once it ended, its id is kept like any other, so that the bounded
            # collection deletes the document if it was written. Dropping it left the document for
            # good (on the in-memory MongoDB, in this process: ~15 MiB a million operations).
            await bsonic._core.cancelled_writes_ended()
            self.ids.append(order.id)

    async def pydantic(self) -> None:
        note = await self.client.model(self.note).create(self.note(author=f"a{self.rng.randrange(20)}", text="x" * 40))
        read = await self.client.model(self.note).get_or_raise(note.id)
        await self.client.model(self.note).delete(read)

    async def batch(self) -> None:
        orders = [self._order() for _ in range(self.rng.randrange(1, 20))]
        await self.client.model(Order).batch_create(orders)
        async with self.client.batch_writer() as batch:
            for order in orders[: len(orders) // 2]:
                batch.update(order, Order.total.increment(2))
            for order in orders[len(orders) // 2 :]:
                batch.delete(order)
        # By id: a batch's update leaves its instance as it was (its version is the old one).
        await self.client.model(Order).batch_delete([order.id for order in orders[: len(orders) // 2]])

    async def transaction(self) -> None:
        if not self.transactions:
            return await self.batch()
        first, second = self._order(), self._order()
        try:
            async with self.client.transaction() as tx:
                tx.create(first)
                tx.create(second)
            async with self.client.transaction() as tx:
                tx.delete(first)
                tx.delete(second)
        except bsonic.TransactionConflictError:
            key = "transaction: TransactionConflictError"
            self.errors[key] = self.errors.get(key, 0) + 1
        return None

    async def gridfs(self) -> None:
        bucket = self.client.gridfs("soak_files")
        size = self.rng.choice([0, 100, 4096, 300_000])
        data = self.rng.randbytes(size)
        file_id = await bucket.upload(f"f{self.rng.randrange(100)}", data)
        assert await bucket.read(file_id) == data
        if self.rng.random() < 0.5:  # a download left after its first chunk
            async for _ in bucket.download(file_id):
                break
        await bucket.delete(file_id)

    async def change_stream(self) -> None:
        if not self.change_streams:
            return await self.unfinished_cursor()
        async with self.client.model(Order).watch(max_await_time=0.01) as stream:
            order = await self.client.model(Order).create(self._order())
            async for _change in stream:
                break  # the change of the create, or a later one
            await self.client.model(Order).delete(order)
        return None


#: Operations and their weights.
MIX: list[tuple[str, int]] = [
    ("create", 20),
    ("get", 25),
    ("save", 8),
    ("update", 10),
    ("query", 12),
    ("unfinished_cursor", 6),
    ("cancelled", 6),
    ("pydantic", 5),
    ("batch", 3),
    ("transaction", 2),
    ("gridfs", 1),
    ("change_stream", 1),
]


async def _worker(workload: Workload, budget: list[int], step: asyncio.Event) -> None:
    names = [name for name, _ in MIX]
    weights = [weight for _, weight in MIX]
    while budget[0] > 0:
        if step.is_set():  # a checkpoint: wait until it is taken
            await asyncio.sleep(0.01)
            continue
        budget[0] -= 1
        name = workload.rng.choices(names, weights)[0]
        try:
            await getattr(workload, name)()
        except bsonic.BsonicError as error:
            key = f"{name}: {type(error).__name__}"
            workload.errors[key] = workload.errors.get(key, 0) + 1
        workload.counts[name] = workload.counts.get(name, 0) + 1


# ---- the run ------------------------------------------------------------------------------------


@dataclass
class Bounds:
    """How far a sample may move from the first one after the warm-up."""

    rss_mib: float = 64.0
    objects: int = 5_000
    fds: int = 8
    threads: int = 2
    tasks: int = 0


def _idle_threads(samples: list[Sample]) -> int:
    """The fewest threads of any checkpoint: those that never end (the runtime's workers), and no more."""
    return min(sample.threads for sample in samples)


def _second_half(samples: list[Sample], warmup: int) -> list[Sample]:
    """The checkpoints of the second half of the run after the warm-up, where growth beyond noise is a leak."""
    return samples[(warmup + len(samples)) // 2 :]


def _threads_climbed(half: list[Sample]) -> bool:
    """Whether the thread count grew at every checkpoint of ``half`` (three of them at least)."""
    return len(half) >= 3 and all(later.threads > earlier.threads for earlier, later in itertools.pairwise(half))


def _settle_limit(samples: list[Sample], warmup: int, bounds: Bounds) -> int:
    """The thread count to wait for once the operations end (see the docstring).

    It is within the bound of the fewest threads of any checkpoint and, when the count grew at every
    checkpoint of the second half, no more than at its start: pool threads that started late end
    within the pool's idle timeout, leaked ones never do.
    """
    limit = _idle_threads(samples) + bounds.threads
    half = _second_half(samples, warmup)
    if _threads_climbed(half):
        limit = min(limit, half[0].threads)
    return limit


def _check(samples: list[Sample], warmup: int, bounds: Bounds, settled: int | None = None) -> list[str]:
    """What moved beyond its bound; ``settled`` is the thread count once the operations ended (see the docstring)."""
    problems = []
    base = samples[warmup]
    for sample in samples[warmup + 1 :]:
        at = f"after {sample.operations:,} operations"
        if sample.rss_mib - base.rss_mib > bounds.rss_mib:
            problems.append(f"{at}: RSS grew by {sample.rss_mib - base.rss_mib:.1f} MiB")
        if sample.objects - base.objects > bounds.objects:
            problems.append(f"{at}: {sample.objects - base.objects:,} more Python objects")
        # Connections come and go with the pool's size: the descriptors that are not theirs stay.
        grown = (sample.fds - sample.connections) - (base.fds - base.connections)
        if grown > bounds.fds:
            problems.append(f"{at}: {grown} more open file descriptors (besides the pool's connections)")
        if sample.tasks - base.tasks > bounds.tasks:
            problems.append(f"{at}: {sample.tasks - base.tasks} more asyncio tasks")
    problems.extend(
        f"after {sample.operations:,} operations: {sample.in_flight} calls in flight, "
        f"{sample.connections_in_use} connections checked out, with every call ended"
        for sample in samples
        if sample.in_flight or sample.connections_in_use
    )
    # Growth in the second half, beyond noise, is a leak even within the bounds.
    half = _second_half(samples, warmup)
    if len(half) >= 3 and all(later.objects - earlier.objects > 100 for earlier, later in itertools.pairwise(half)):
        problems.append("Python objects grew at every checkpoint of the second half: " + str([s.objects for s in half]))
    # Threads the runtime's pool started late end once it idles; a leaked thread never does.
    if _threads_climbed(half) and (settled is None or settled > half[0].threads):
        problems.append(
            f"threads grew at every checkpoint of the second half: {[s.threads for s in half]} "
            f"({samples[-1].thread_names or 'names unknown'})"
            + ("" if settled is None else f", and {settled} were left once the runtime's idle threads had time to end")
        )
    idle = _idle_threads(samples)
    if settled is not None and settled - idle > bounds.threads:
        problems.append(
            f"{settled - idle} more threads than the fewest of any checkpoint ({idle}) once the operations ended and "
            f"the runtime's idle threads had time to end ({_thread_names() or 'names unknown'})"
        )
    return problems


def _print(samples: list[Sample]) -> None:
    print(
        f"{'operations':>11} {'seconds':>8} {'RSS MiB':>8} {'objects':>9} {'fds':>4} {'threads':>7} "
        f"{'tasks':>5} {'in flight':>9} {'in use':>6} {'conns':>5}"
    )
    for s in samples:
        print(
            f"{s.operations:>11,} {s.seconds:>8.1f} {s.rss_mib:>8.1f} {s.objects:>9,} {s.fds:>4} {s.threads:>7} "
            f"{s.tasks:>5} {s.in_flight:>9} {s.connections_in_use:>6} {s.connections:>5}"
        )


async def run(arguments: argparse.Namespace) -> int:
    uri = arguments.uri or os.environ.get("BSONIC_TEST_URI")
    database = f"bsonic_soak_{os.getpid()}"
    if uri:
        client = bsonic.Client(uri, default_database=database, timeout=30)
    else:
        client = bsonic.testing.memory_client(default_database=database)
    async with client:
        topology = os.environ.get("BSONIC_TEST_TOPOLOGY", "memory" if not uri else "unknown")
        transactions = not uri or topology in ("replset", "sharded", "unknown")
        change_streams = topology in ("memory", "replset", "sharded", "unknown")
        if uri and topology == "unknown":
            hello = await client.database("admin").command({"hello": 1})
            transactions = change_streams = "setName" in hello or hello.get("msg") == "isdbgrid"
        await client.ensure_indexes(Order)
        workload = Workload(client, _pydantic_model(), transactions, change_streams, random.Random(arguments.seed))
        print(
            f"soak: {arguments.operations:,} operations, {arguments.tasks} tasks, "
            f"{'the in-memory MongoDB' if not uri else topology}, transactions {transactions}, "
            f"change streams {change_streams}",
            flush=True,
        )
        try:
            budget = [0]
            step = asyncio.Event()
            started = time.monotonic()
            samples = [await _sample(client, 0, started)]
            per_checkpoint = max(1, arguments.operations // arguments.checkpoints)
            done = 0
            for _ in range(arguments.checkpoints):
                budget[0] = per_checkpoint
                step.clear()
                await asyncio.gather(*(_worker(workload, budget, step) for _ in range(arguments.tasks)))
                done += per_checkpoint
                samples.append(await _sample(client, done, started))
                if arguments.verbose:
                    _print(samples[-1:])
            for known in workload.ids:
                with contextlib.suppress(bsonic.BsonicError):
                    await client.model(Order).delete(known)
            warmup = min(arguments.warmup, len(samples) - 2)
            settled, waited = await _settled_threads(_settle_limit(samples, warmup, Bounds()))
        finally:  # the data goes, whatever ended the run
            if uri:
                with contextlib.suppress(bsonic.BsonicError):
                    await client.drop_database(database)
    _print(samples)
    print("operations:", ", ".join(f"{name} {count:,}" for name, count in sorted(workload.counts.items())))
    if workload.errors:
        print("errors (expected under contention):", workload.errors)
    unexpected = {name: count for name, count in workload.errors.items() if not name.endswith("ConflictError")}
    print(f"threads once the operations ended: {settled} (after {waited:.1f} s; {samples[-1].thread_names} at the end)")
    problems = _check(samples, warmup, Bounds(), settled)
    if unexpected:
        problems.append(f"operations failed: {unexpected}")
    for problem in problems:
        print("FAIL:", problem, file=sys.stderr)
    seconds = samples[-1].seconds
    print(f"{done:,} operations in {seconds:.1f} s ({done / seconds:,.0f} per second): {'FAIL' if problems else 'OK'}")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--operations", type=int, default=1_000_000, help="operations in all (default 1,000,000)")
    parser.add_argument("--tasks", type=int, default=16, help="tasks running operations at once (default 16)")
    parser.add_argument("--checkpoints", type=int, default=20, help="samples taken (default 20)")
    parser.add_argument("--warmup", type=int, default=3, help="checkpoints before the baseline (default 3)")
    parser.add_argument("--seed", type=int, default=1, help="the seed of the operations' choices")
    parser.add_argument("--uri", help="a MongoDB connection string (default: BSONIC_TEST_URI, else in memory)")
    parser.add_argument("--verbose", action="store_true", help="print each sample as it is taken")
    arguments = parser.parse_args()
    return asyncio.run(run(arguments))


if __name__ == "__main__":
    raise SystemExit(main())
