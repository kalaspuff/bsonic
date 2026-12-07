"""Measures GridFS uploads and downloads, in bsonic and in PyMongo's ``AsyncGridFSBucket``.

    python scripts/mongodb.py run -- uv run --with pymongo python scripts/benchmark_gridfs.py

These are the numbers of the GridFS section of docs/guides/performance.md. For each file size (1 MB
and 100 MB, chunks of 255 KiB), the two libraries take turns, each with a bucket of its own whose
indexes a first round, not counted, creates. A round uploads the file from bytes in memory,
downloads it whole (``read()``), downloads it chunk by chunk (``async for``, and PyMongo's
``readchunk()``), and deletes it. For each, the script reports the throughput (megabytes per second
of wall time, round trips to the server included) and the client's CPU time per megabyte
(``time.process_time()``: every thread of the process, bsonic's Rust threads too; the server runs in
another process and does not count), the median of the rounds.

On Linux, it then measures the peak memory of an upload and of a download of a 200 MB file
(``--peak-size``), each in a process of its own: how far the process's peak resident memory
(``VmHWM``) rises above what it held before, with a source that hands out the same 1 MiB block and
a download that drops each chunk, so that what is measured is what the library holds.

Measure the wheel built as it is published (``uv run`` builds a quicker, less optimized extension),
pinned to two CPUs, on an otherwise idle machine:

    rm -rf target/benchmark
    uv venv -p 3.15 target/benchmark/venv
    uv run maturin build --locked --profile dist --out target/benchmark -i target/benchmark/venv/bin/python
    uv pip install --python target/benchmark/venv target/benchmark/bsonic-*.whl pymongo
    python scripts/mongodb.py run -- taskset -c 2,3 target/benchmark/venv/bin/python scripts/benchmark_gridfs.py

The CPU time of a large upload moves between runs with the state of the C library's allocator (each
chunk is a buffer of 255 KiB, above glibc's initial threshold for allocating with ``mmap``): run it
three times and compare the medians.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import os
import platform
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import bsonic

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

MB = 1_000_000
MIB = 1 << 20
DATABASE = "bsonic_benchmark_gridfs"
OPERATIONS = ("upload", "read", "iterate")
LABELS = {"upload": "upload", "read": "download, read whole", "iterate": "download, chunk by chunk"}


@dataclass(frozen=True, slots=True)
class Sample:
    """One operation of one round: its wall time and the process's CPU time, in seconds."""

    wall: float
    cpu: float


async def timed(call: Awaitable[Any]) -> tuple[Sample, Any]:
    wall, cpu = time.perf_counter(), time.process_time()
    result = await call
    return Sample(time.perf_counter() - wall, time.process_time() - cpu), result


def payload(length: int) -> bytes:
    block = os.urandom(1 << 16)
    return (block * (length // len(block) + 1))[:length]


async def bsonic_round(bucket: bsonic.GridFSBucket[bsonic.ObjectId], data: bytes) -> dict[str, Sample]:
    upload, file_id = await timed(bucket.upload("file.bin", data))
    read, content = await timed(bucket.read(file_id))
    assert len(content) == len(data)

    async def iterate() -> int:
        return sum([len(chunk) async for chunk in bucket.download(file_id)])

    chunks, length = await timed(iterate())
    assert length == len(data)
    await bucket.delete(file_id)
    return {"upload": upload, "read": read, "iterate": chunks}


async def pymongo_round(bucket: Any, data: bytes) -> dict[str, Sample]:
    upload, file_id = await timed(bucket.upload_from_stream("file.bin", data))

    async def read_all() -> bytes:
        stream = await bucket.open_download_stream(file_id)
        return await stream.read()

    read, content = await timed(read_all())
    assert len(content) == len(data)

    async def iterate() -> int:
        stream = await bucket.open_download_stream(file_id)
        length = 0
        while chunk := await stream.readchunk():
            length += len(chunk)
        return length

    chunks, length = await timed(iterate())
    assert length == len(data)
    await bucket.delete(file_id)
    return {"upload": upload, "read": read, "iterate": chunks}


type Results = dict[tuple[int, str, str], list[Sample]]


async def measure(uri: str, sizes: list[tuple[int, int]]) -> Results:
    import gridfs  # PyMongo is needed only here
    import pymongo

    results: Results = {}
    theirs = pymongo.AsyncMongoClient(uri)
    try:
        async with bsonic.Client(uri) as client:
            database = theirs[DATABASE]
            for size, rounds in sizes:
                ours = client.database(DATABASE).gridfs(f"bsonic_{size}")
                await ours.drop()
                await database.drop_collection(f"pymongo_{size}.files")
                await database.drop_collection(f"pymongo_{size}.chunks")
                their_bucket = gridfs.AsyncGridFSBucket(database, bucket_name=f"pymongo_{size}")
                data = payload(size)
                runs: list[tuple[str, Callable[[], Awaitable[dict[str, Sample]]]]] = [
                    ("bsonic", partial(bsonic_round, ours, data)),
                    ("PyMongo", partial(pymongo_round, their_bucket, data)),
                ]
                for _, run in runs:  # creates the indexes; not counted
                    await run()
                for round_ in range(rounds):
                    for library, run in runs if round_ % 2 == 0 else runs[::-1]:
                        for operation, sample in (await run()).items():
                            results.setdefault((size, library, operation), []).append(sample)
                print(f"{size // MB} MB: {rounds} rounds measured", flush=True)
                await ours.drop()
                await database.drop_collection(f"pymongo_{size}.files")
                await database.drop_collection(f"pymongo_{size}.chunks")
    finally:
        await theirs.close()
    return results


# ---- peak memory, in a process of its own -------------------------------------------------------


class Repeat:
    """A source of ``length`` bytes that hands out the same block, so that it holds 1 MiB."""

    block = os.urandom(MIB)

    def __init__(self, length: int) -> None:
        self.left = length

    def read(self, size: int = -1) -> bytes:
        size = min(MIB if size < 0 else size, MIB, self.left)
        self.left -= size
        return self.block[:size]


def status(field: str) -> int:
    """A field of ``/proc/self/status``, in KiB."""
    with open("/proc/self/status") as lines:
        return int(next(line for line in lines if line.startswith(field)).split()[1])


class BsonicFiles:
    """The bucket of the peak memory measurement, in bsonic."""

    def __init__(self, uri: str) -> None:
        self.client = bsonic.Client(uri)
        self.bucket = self.client.database(DATABASE).gridfs("peak")

    async def upload(self, length: int, name: str) -> Any:
        return await self.bucket.upload(name, Repeat(length))

    async def download(self, file_id: Any) -> None:
        async for chunk in self.bucket.download(file_id):
            del chunk

    async def stored(self) -> Any:
        return (await self.bucket.find(filename="big").to_list())[0].id

    async def drop(self) -> None:
        await self.bucket.drop()

    async def close(self) -> None:
        await self.client.close()


class PyMongoFiles:
    """The bucket of the peak memory measurement, in PyMongo."""

    def __init__(self, uri: str) -> None:
        import gridfs
        import pymongo

        self.client: Any = pymongo.AsyncMongoClient(uri)
        self.bucket: Any = gridfs.AsyncGridFSBucket(self.client[DATABASE], bucket_name="peak")

    async def upload(self, length: int, name: str) -> Any:
        return await self.bucket.upload_from_stream(name, Repeat(length))

    async def download(self, file_id: Any) -> None:
        stream = await self.bucket.open_download_stream(file_id)
        while chunk := await stream.readchunk():
            del chunk

    async def stored(self) -> Any:
        async for file in self.bucket.find({"filename": "big"}):
            return file._id
        raise LookupError("no file named big")

    async def drop(self) -> None:
        await self.client[DATABASE].drop_collection("peak.files")
        await self.client[DATABASE].drop_collection("peak.chunks")

    async def close(self) -> None:
        await self.client.close()


def reset_peak() -> None:
    """Resets the process's peak resident memory (``VmHWM``) to what it holds now."""
    with open("/proc/self/clear_refs", "w") as clear:
        clear.write("5")


async def peak(uri: str, library: str, operation: str, size: int) -> None:
    """Prints how far the process's peak memory rose over an upload or download of ``size`` bytes."""
    files = BsonicFiles(uri) if library == "bsonic" else PyMongoFiles(uri)
    try:
        if operation == "setup":
            await files.drop()
            await files.upload(size, "big")
            return
        await files.download(await files.upload(2 * MB, "small"))  # connections, indexes, buffers
        big = await files.stored() if operation == "download" else None
        before = status("VmRSS")
        reset_peak()
        if operation == "upload":
            await files.upload(size, "big")
        else:
            await files.download(big)
        print(f"{(status('VmHWM') - before) / 1024:.1f}")
        await files.drop()
    finally:
        await files.close()


def peaks(uri: str, size: int) -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for library in ("bsonic", "PyMongo"):
        for operation in ("upload", "download"):
            command = [
                sys.executable,
                *(["-I"] if sys.flags.isolated else []),
                __file__,
                "--uri",
                uri,
                "--peak",
                library,
            ]
            if operation == "download":
                subprocess.run([*command, "setup", str(size)], check=True)
            done = subprocess.run([*command, operation, str(size)], check=True, capture_output=True, text=True)
            found[library, operation] = done.stdout.strip()
    return found


# ---- the report ---------------------------------------------------------------------------------


def environment() -> str:
    versions = [f"bsonic {bsonic.__version__}", f"pymongo {importlib.metadata.version('pymongo')}"]
    system = f"Python {platform.python_version()} on {platform.system()} {platform.machine()}"
    lines = [f"{', '.join(versions)}; {system}"]
    if hasattr(os, "getloadavg"):
        cpus = os.cpu_count() or 1
        load = os.getloadavg()[0]
        lines.append(f"{cpus} CPUs, load average {load:.2f}")
        if load > max(1.0, cpus / 4):
            lines.append("warning: the machine is busy, so the numbers will be noisy and too high")
    return "\n".join(lines)


def report(results: Results, sizes: list[int], memory: dict[tuple[str, str], str], peak_size: int) -> str:
    lines = ["| | bsonic | PyMongo | bsonic | PyMongo |", "| --- | ---: | ---: | ---: | ---: |"]
    for size in sizes:
        for operation in OPERATIONS:
            cells = []
            for clock in ("wall", "cpu"):
                for library in ("bsonic", "PyMongo"):
                    median = statistics.median(getattr(sample, clock) for sample in results[size, library, operation])
                    megabytes = size / MB
                    cells.append(
                        f"{megabytes / median:,.0f} MB/s" if clock == "wall" else f"{median * 1e3 / megabytes:.2f} ms"
                    )
            lines.append(f"| {LABELS[operation]}, {size // MB} MB | " + " | ".join(cells) + " |")
    header = "Throughput (first two columns) and client CPU per MB (last two), the median of the rounds:"
    text = [header, "", *lines]
    if memory:
        text += ["", f"Peak memory above the process's own, for a file of {peak_size // MB} MB (MiB):", ""]
        text += ["| | bsonic | PyMongo |", "| --- | ---: | ---: |"]
        for operation in ("upload", "download"):
            text.append(f"| {operation} | {memory['bsonic', operation]} | {memory['PyMongo', operation]} |")
    return "\n".join(text)


async def run(arguments: argparse.Namespace) -> int:
    print(environment())
    sizes = [(MB, arguments.small_rounds), (100 * MB, arguments.large_rounds)]
    results = await measure(arguments.uri, sizes)
    memory: dict[tuple[str, str], str] = {}
    if sys.platform == "linux" and arguments.peak_size > 0:
        memory = peaks(arguments.uri, arguments.peak_size * MB)
    print()
    print(report(results, [size for size, _ in sizes], memory, arguments.peak_size * MB))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measures GridFS uploads and downloads in bsonic and PyMongo.")
    parser.add_argument(
        "--uri",
        default=os.environ.get("BSONIC_TEST_URI", "mongodb://127.0.0.1:27017"),
        help="the deployment (default: $BSONIC_TEST_URI, which scripts/mongodb.py run sets, or localhost)",
    )
    parser.add_argument("--small-rounds", type=int, default=100, help="rounds of the 1 MB file (default: 100)")
    parser.add_argument("--large-rounds", type=int, default=10, help="rounds of the 100 MB file (default: 10)")
    parser.add_argument(
        "--peak-size", type=int, default=200, help="megabytes of the file whose peak memory is measured (0: none)"
    )
    parser.add_argument("--peak", nargs=3, metavar=("LIBRARY", "OPERATION", "BYTES"), help=argparse.SUPPRESS)
    arguments = parser.parse_args(argv)
    if arguments.peak:
        library, operation, size = arguments.peak
        asyncio.run(peak(arguments.uri, library, operation, int(size)))
        return 0
    return asyncio.run(run(arguments))


if __name__ == "__main__":
    raise SystemExit(main())
