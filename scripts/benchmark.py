"""Reproduces the performance numbers in the README: client CPU per call, against PyMongo.

    python scripts/mongodb.py run -- uv run --with pymongo --with pydantic python scripts/benchmark.py
    uv run --with pymongo python scripts/benchmark.py --uri mongodb://127.0.0.1:27017 --rounds 3

It fills a collection with 100,000 documents of a model of 10 fields, one of them an embedded
document (about 310 bytes of BSON each), and measures the reads of one document by id, of 100,
10,000 and 100,000 documents, the update of one field of a document by id (by an update operator,
and by the value MongoDB computes from the document), the insert of one document, and the insert of
1,000 in one call, done by:

- bsonic models: a repository (``client.model(User)``), which validates what it writes and reads
  documents straight into instances;
- bsonic + pydantic: the same with a ``bsonic.PydanticModel``, when pydantic is installed; its
  reads build instances as ``model_construct()`` does;
- bsonic + pydantic, validated: the same model with ``validate_reads=True``, which has pydantic
  validate each document it reads (as a model with validators does);
- bsonic dicts: a ``bsonic.Collection``;
- PyMongo dicts: PyMongo's ``AsyncMongoClient``, when it is installed;
- PyMongo + dataclasses: the same dicts turned into slots dataclasses, and back with ``asdict()``;
- PyMongo + pydantic: the same dicts validated into pydantic models (``model_validate()``), and
  back with ``model_dump()``, when pydantic is installed too.

The figure of each is the CPU time of this process per call (``time.process_time()``: every thread,
bsonic's Rust threads too; the server runs in another process and does not count), with the
garbage collector on and the results freed: the median of the mean over each round. Rounds take
turns between the libraries, so that a burst of other work slows one round of each rather than all
of one. Time per call, which includes the round trips, is reported too. The summary at the end has
the README's format.

The README's numbers come from the extension built as it is published (``uv run`` builds a quicker,
less optimized one) on an otherwise idle machine; the script warns when the load is high. The wheel
is built for the interpreter of the environment it goes into (``-i``), since wheels are made for
one Python version each:

    rm -rf target/benchmark
    uv venv -p 3.15 target/benchmark/venv
    uv run maturin build --locked --profile dist --out target/benchmark -i target/benchmark/venv/bin/python
    uv pip install --python target/benchmark/venv target/benchmark/bsonic-*.whl pymongo pydantic
    python scripts/mongodb.py run -- target/benchmark/venv/bin/python scripts/benchmark.py
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import gc
import importlib
import importlib.metadata
import importlib.util
import os
import platform
import random
import statistics
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import bsonic
from bsonic import Attr, field

DOCUMENTS = 100_000
SIZES = (100, 10_000, 100_000)
BATCH = 1_000
VARIANTS = (
    "bsonic models",
    "bsonic + pydantic",
    "bsonic + pydantic, validated",
    "bsonic dicts",
    "PyMongo dicts",
    "PyMongo + dataclasses",
    "PyMongo + pydantic",
)
# The README's columns.
SUMMARY = ("bsonic models", "bsonic + pydantic", "PyMongo dicts", "PyMongo + dataclasses", "PyMongo + pydantic")

type Call = Callable[[], Awaitable[object]]


# ---- the model, as each library declares it ------------------------------------------------------


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str]
    postcode: Attr[str]
    country: Attr[str]


class UserFields(bsonic.Model, abstract=True):
    name: Attr[str]
    email: Attr[str]
    age: Attr[int]
    score: Attr[float]
    active: Attr[bool]
    status: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)
    balance: Attr[int] = field(default=0)
    created_at: Attr[datetime]
    address: Attr[Address]


class User(UserFields, collection="users"):
    """The documents that the reads read."""


class Written(UserFields, collection="writes"):
    """The same fields, in the collection that the inserts fill."""


@dataclasses.dataclass(slots=True)
class AddressData:
    street: str
    city: str
    postcode: str
    country: str


@dataclasses.dataclass(slots=True)
class UserData:
    id: Any  # bson.ObjectId
    name: str
    email: str
    age: int
    score: float
    active: bool
    status: str
    tags: list[str]
    balance: int
    created_at: datetime
    address: AddressData


def user_data(document: dict[str, Any]) -> UserData:
    """The dataclass of a document that PyMongo read, built as an application would build it."""
    address = document.pop("address")
    return UserData(id=document.pop("_id"), address=AddressData(**address), **document)


def data_document(user: UserData) -> dict[str, Any]:
    document = dataclasses.asdict(user)
    document["_id"] = document.pop("id")
    return document


def pydantic_models() -> Any:
    """The pydantic model of the documents (pydantic is optional)."""
    pydantic = importlib.import_module("pydantic")
    object_id = importlib.import_module("bson").ObjectId

    class AddressModel(pydantic.BaseModel):
        street: str
        city: str
        postcode: str
        country: str

    class UserModel(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True, populate_by_name=True)

        id: object_id = pydantic.Field(alias="_id")
        name: str
        email: str
        age: int
        score: float
        active: bool
        status: str
        tags: list[str]
        balance: int
        created_at: datetime
        address: AddressModel

    return UserModel


@dataclasses.dataclass
class PydanticModels:
    """The ``bsonic.PydanticModel`` s of the documents: read as built, read validated, and inserted."""

    user: Any
    validated: Any
    written: Any


def bsonic_pydantic_models() -> PydanticModels:
    """The models of the documents as ``bsonic.PydanticModel`` s (pydantic is optional)."""
    pydantic = importlib.import_module("pydantic")

    class PydanticAddress(pydantic.BaseModel):
        street: str
        city: str
        postcode: str
        country: str

    class PydanticFields(bsonic.PydanticModel, abstract=True):
        name: str
        email: str
        age: int
        score: float
        active: bool
        status: str
        tags: list[str] = pydantic.Field(default_factory=list)
        balance: int = 0
        created_at: datetime
        address: PydanticAddress

    class PydanticUser(PydanticFields, collection="users"):
        pass

    class ValidatedUser(PydanticFields, collection="users", validate_reads=True):
        pass

    class PydanticWritten(PydanticFields, collection="writes"):
        pass

    return PydanticModels(PydanticUser, ValidatedUser, PydanticWritten)


# ---- documents ----------------------------------------------------------------------------------

FIRST = ["Anna", "Erik", "Maria", "Lars", "Karin", "Johan", "Åsa", "Björn", "Zoë", "Mikael", "Elin", "Chloé"]
LAST = ["Andersson", "Johansson", "Karlsson", "Nilsson", "Eriksson", "Larsson", "Öberg", "Müller", "Svensson"]
STREETS = ["Storgatan", "Kungsgatan", "Drottninggatan", "Vasagatan", "Sveavägen", "Götgatan", "Hornsgatan"]
CITIES = ["Stockholm", "Göteborg", "Malmö", "Uppsala", "Västerås", "Örebro", "Linköping", "Lund"]
TAGS = ["new", "vip", "beta", "newsletter", "enterprise", "trial", "referral", "mobile", "eu", "support"]
STATUSES = ["active", "pending", "suspended"]


def values(count: int, seed: int = 1) -> list[dict[str, Any]]:
    """The fields of ``count`` users, without ids, the same in every run."""
    rng = random.Random(seed)
    users = []
    for number in range(count):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        users.append(
            {
                "name": f"{first} {last}",
                "email": f"{first.lower()}.{last.lower()}.{number}@example.com",
                "age": rng.randint(18, 90),
                "score": round(rng.uniform(0, 100), 3),
                "active": rng.random() < 0.8,
                "status": rng.choice(STATUSES),
                "tags": rng.sample(TAGS, rng.randint(0, 4)),
                "balance": rng.randint(-10_000, 1_000_000),
                "created_at": datetime.fromtimestamp(rng.randint(1_577_836_800_000, 1_767_225_600_000) / 1000, UTC),
                "address": {
                    "street": f"{rng.choice(STREETS)} {rng.randint(1, 120)}",
                    "city": rng.choice(CITIES),
                    "postcode": f"{rng.randint(10_000, 99_999)}",
                    "country": "SE",
                },
            }
        )
    return users


def model[M: UserFields](cls: type[M], fields: dict[str, Any]) -> M:
    arguments: dict[str, Any] = {**fields, "address": Address(**fields["address"])}
    return cls(**arguments)


def plain(fields: dict[str, Any]) -> dict[str, Any]:
    """A new dict of the fields (PyMongo adds the ``_id`` to the dict it inserts)."""
    return {**fields, "address": dict(fields["address"])}


# ---- measuring ----------------------------------------------------------------------------------


@dataclasses.dataclass
class Timing:
    cpu: float  # seconds of CPU per call
    wall: float  # seconds per call


async def calls_in(seconds: float, call: Call) -> int:
    """About how many calls take ``seconds`` (at least one), after warming up."""
    await call()
    count, start = 0, time.perf_counter()
    while (elapsed := time.perf_counter() - start) < min(seconds, 0.1):
        await call()
        count += 1
    return max(1, round(count * seconds / elapsed))


async def one_round(call: Call, calls: int) -> Timing:
    gc.collect()
    cpu, wall = time.process_time(), time.perf_counter()
    for _ in range(calls):
        await call()
    return Timing((time.process_time() - cpu) / calls, (time.perf_counter() - wall) / calls)


async def compare(
    name: str,
    variants: dict[str, Call],
    rounds: int,
    seconds: float,
    before_round: Call | None = None,
    max_calls: int | None = None,
) -> dict[str, Timing]:
    """The median CPU and time per call of each variant, over ``rounds`` rounds that take turns.

    ``before_round`` runs, outside the measuring, before each round and before the calls that count
    how many a round makes; ``max_calls`` caps that count (for calls that use up what they work on).
    """
    if before_round is not None:
        await before_round()
    counts = {label: min(await calls_in(seconds, call), max_calls or 1 << 62) for label, call in variants.items()}
    timings: dict[str, list[Timing]] = {label: [] for label in variants}
    for _ in range(rounds):
        if before_round is not None:
            await before_round()
        for label, call in variants.items():
            timings[label].append(await one_round(call, counts[label]))
    results = {}
    for label, measured in timings.items():
        cpu = statistics.median(timing.cpu for timing in measured)
        wall = statistics.median(timing.wall for timing in measured)
        results[label] = Timing(cpu, wall)
        print(f"{name:<24} {label:<22} {duration(cpu)} CPU {duration(wall)} per call", flush=True)
    return results


# ---- the benchmark ------------------------------------------------------------------------------


@dataclasses.dataclass
class Setup:
    client: bsonic.Client
    database: str
    pymongo: Any  # an AsyncMongoClient, or None
    user_model: Any  # the pydantic model, or None
    pydantic: PydanticModels | None  # bsonic's pydantic models, or None


async def seed(setup: Setup, documents: int) -> list[bsonic.ObjectId]:
    """The read collection, filled once with ``documents`` users; the ids of 1,000 of them."""
    collection = setup.client.database(setup.database)["users"]
    if await collection.count_documents({}) != documents:
        await collection.drop()
        users = setup.client.model(User)
        fields = values(documents)
        for start in range(0, documents, 10_000):
            await users.batch_create([model(User, each) for each in fields[start : start + 10_000]])
    ids = [document["_id"] for document in await collection.find({}, projection=["_id"], limit=1_000).to_list()]
    random.Random(2).shuffle(ids)
    return ids


async def reads(
    setup: Setup, ids: list[bsonic.ObjectId], sizes: tuple[int, ...], rounds: int, seconds: float
) -> dict[str, dict[str, Timing]]:
    users = setup.client.model(User)
    documents = setup.client.database(setup.database)["users"]
    turn = iter(range(1 << 62))

    def next_id() -> bsonic.ObjectId:
        return ids[next(turn) % len(ids)]

    one: dict[str, Call] = {
        "bsonic models": lambda: users.get(next_id()),
        "bsonic dicts": lambda: documents.find_one({"_id": next_id()}),
    }
    many: dict[int, dict[str, Call]] = {
        size: {"bsonic models": lambda size=size: users.find().limit(size).all()} for size in sizes
    }
    if setup.pydantic is not None:
        exact = setup.client.model(setup.pydantic.user)
        validated = setup.client.model(setup.pydantic.validated)
        one |= {
            "bsonic + pydantic": lambda: exact.get(next_id()),
            "bsonic + pydantic, validated": lambda: validated.get(next_id()),
        }
        for size, variants in many.items():
            variants |= {
                "bsonic + pydantic": lambda size=size: exact.find().limit(size).all(),
                "bsonic + pydantic, validated": lambda size=size: validated.find().limit(size).all(),
            }
    one["bsonic dicts"] = one.pop("bsonic dicts")  # in the order of the tables
    for size, variants in many.items():
        variants["bsonic dicts"] = lambda size=size: documents.find({}, limit=size).to_list()
    if setup.pymongo is not None:
        collection = setup.pymongo[setup.database]["users"]
        object_id = importlib.import_module("bson").ObjectId
        pymongo_ids = [object_id(str(each)) for each in ids]
        user_model = setup.user_model

        async def get() -> dict[str, Any]:
            document = await collection.find_one({"_id": pymongo_ids[next(turn) % len(pymongo_ids)]})
            assert document is not None
            return document

        async def get_data() -> UserData:
            return user_data(await get())

        async def get_model() -> object:
            return user_model.model_validate(await get())

        one |= {"PyMongo dicts": get, "PyMongo + dataclasses": get_data}
        if user_model is not None:
            one["PyMongo + pydantic"] = get_model
        for size, variants in many.items():

            async def find(size: int = size) -> list[dict[str, Any]]:
                return await collection.find({}, limit=size).to_list()

            async def find_data(size: int = size) -> list[UserData]:
                return [user_data(document) for document in await find(size)]

            async def find_models(size: int = size) -> list[object]:
                return [user_model.model_validate(document) for document in await find(size)]

            variants |= {"PyMongo dicts": find, "PyMongo + dataclasses": find_data}
            if user_model is not None:
                variants["PyMongo + pydantic"] = find_models
    results = {"get one by id": await compare("get one by id", one, rounds, seconds)}
    for size, variants in many.items():
        results[f"find {size:,}"] = await compare(f"find {size:,}", variants, rounds, seconds)
    return results


async def updates(
    setup: Setup, ids: list[bsonic.ObjectId], rounds: int, seconds: float
) -> dict[str, dict[str, Timing]]:
    """An update of one field of a document by id, without reading it back (``returning=False``).

    Once as an update operator (``$inc``), and once as the value MongoDB computes from the document
    (``set(User.balance + 1)``, a pipeline update), when this build of bsonic has expressions.
    """
    users = setup.client.model(User)
    documents = setup.client.database(setup.database)["users"]
    turn = iter(range(1 << 62))

    def next_id() -> bsonic.ObjectId:
        return ids[next(turn) % len(ids)]

    increment: dict[str, Call] = {
        "bsonic models": lambda: users.update(next_id(), User.balance.increment(1), returning=False),
        "bsonic dicts": lambda: documents.update_one({"_id": next_id()}, {"$inc": {"balance": 1}}),
    }
    pipeline = [{"$set": {"balance": {"$add": ["$balance", {"$literal": 1}]}}}]
    computed: dict[str, Call] = {}
    if "Expression" in bsonic.__all__:  # a build of bsonic from before expressions has no such row
        balance: Any = User.balance
        computed["bsonic models"] = lambda: users.update(next_id(), balance.set(balance + 1), returning=False)
        computed["bsonic dicts"] = lambda: documents.update_one({"_id": next_id()}, pipeline)
    if setup.pymongo is not None:
        collection = setup.pymongo[setup.database]["users"]
        object_id = importlib.import_module("bson").ObjectId
        pymongo_ids = [object_id(str(each)) for each in ids]

        def next_pymongo_id() -> Any:
            return pymongo_ids[next(turn) % len(pymongo_ids)]

        increment["PyMongo dicts"] = lambda: collection.update_one({"_id": next_pymongo_id()}, {"$inc": {"balance": 1}})
        if computed:
            computed["PyMongo dicts"] = lambda: collection.update_one({"_id": next_pymongo_id()}, pipeline)
    results = {"update one by id": await compare("update one by id", increment, rounds, seconds)}
    if computed:
        results["update one by id, computed"] = await compare("update one by id, computed", computed, rounds, seconds)
    return results


async def writes(setup: Setup, rounds: int, seconds: float) -> dict[str, dict[str, Timing]]:
    written = setup.client.model(Written)
    documents = setup.client.database(setup.database)["writes"]
    fields = values(BATCH, seed=3)
    first = fields[0]
    one: dict[str, Call] = {
        "bsonic models": lambda: written.create(model(Written, first)),
        "bsonic dicts": lambda: documents.insert_one(plain(first)),
    }
    batch: dict[str, Call] = {
        "bsonic models": lambda: written.batch_create([model(Written, each) for each in fields]),
    }
    if setup.pydantic is not None:
        written_class = setup.pydantic.written
        written_pydantic = setup.client.model(written_class)
        # Built from the fields as a request's body is, which pydantic validates.
        one["bsonic + pydantic"] = lambda: written_pydantic.create(written_class(**first))
        batch["bsonic + pydantic"] = lambda: written_pydantic.batch_create([written_class(**each) for each in fields])
    one["bsonic dicts"] = one.pop("bsonic dicts")  # in the order of the tables
    batch["bsonic dicts"] = lambda: documents.insert_many([plain(each) for each in fields])
    if setup.pymongo is not None:
        collection = setup.pymongo[setup.database]["writes"]
        object_id = importlib.import_module("bson").ObjectId
        user_model = setup.user_model

        def data(each: dict[str, Any]) -> UserData:
            arguments: dict[str, Any] = {**each, "address": AddressData(**each["address"])}
            return UserData(id=object_id(), **arguments)

        def dumped(each: dict[str, Any]) -> dict[str, Any]:
            return user_model(_id=object_id(), **each).model_dump(by_alias=True)

        one |= {
            "PyMongo dicts": lambda: collection.insert_one(plain(first)),
            "PyMongo + dataclasses": lambda: collection.insert_one(data_document(data(first))),
        }
        batch |= {
            "PyMongo dicts": lambda: collection.insert_many([plain(each) for each in fields]),
            "PyMongo + dataclasses": lambda: collection.insert_many([data_document(data(each)) for each in fields]),
        }
        if user_model is not None:
            one["PyMongo + pydantic"] = lambda: collection.insert_one(dumped(first))
            batch["PyMongo + pydantic"] = lambda: collection.insert_many([dumped(each) for each in fields])
    try:
        return {
            "insert one": await compare("insert one", one, rounds, seconds, documents.drop),
            f"insert {BATCH:,} in one call": await compare(
                f"insert {BATCH:,} in one call", batch, rounds, seconds, documents.drop
            ),
        }
    finally:
        await documents.drop()


# ---- output -------------------------------------------------------------------------------------


def duration(seconds: float) -> str:
    if seconds < 0.001:
        return f"{seconds * 1e6:9.1f} \N{MICRO SIGN}s"
    return f"{seconds * 1e3:9.2f} ms"


def rounded(seconds: float) -> str:
    """A duration as the README gives it: whole microseconds, or milliseconds from 1 ms."""
    if seconds < 0.001:
        return f"{seconds * 1e6:.0f} \N{MICRO SIGN}s"
    return f"{seconds * 1e3:.1f} ms" if seconds < 0.1 else f"{seconds * 1e3:,.0f} ms"


def installed(library: str) -> bool:
    return importlib.util.find_spec(library) is not None


def environment(server: bsonic.ServerVersion) -> str:
    versions = [f"bsonic {bsonic.__version__}"]
    versions += [f"{name} {importlib.metadata.version(name)}" for name in ("pymongo", "pydantic") if installed(name)]
    system = f"Python {platform.python_version()} on {platform.system()} {platform.machine()}"
    lines = [f"{', '.join(versions)}; {system}; MongoDB {'.'.join(map(str, server))}"]
    cpus = os.cpu_count() or 1
    if hasattr(os, "getloadavg"):
        load = os.getloadavg()[0]
        lines.append(f"{cpus} CPUs, load average {load:.2f}")
        if load > max(1.0, cpus / 4):
            lines.append("warning: the machine is busy, so the numbers will be noisy and too high")
    return "\n".join(lines)


def table(results: dict[str, dict[str, Timing]], columns: tuple[str, ...], clock: str) -> list[str]:
    present = [column for column in columns if any(column in row for row in results.values())]
    lines = ["| | " + " | ".join(present) + " |", "| --- |" + " ---: |" * len(present)]
    for name, row in results.items():
        cells = [rounded(getattr(row[column], clock)) if column in row else "" for column in present]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return lines


def summary(results: dict[str, dict[str, Timing]]) -> str:
    lines = ["", "Client CPU per call, in the README's format:", "", *table(results, SUMMARY, "cpu")]
    lines += ["", "Every variant, CPU per call:", "", *table(results, VARIANTS, "cpu")]
    lines += ["", "Every variant, time per call (round trips included):", "", *table(results, VARIANTS, "wall")]
    return "\n".join(lines)


async def run(arguments: argparse.Namespace) -> int:
    pymongo = importlib.import_module("pymongo").AsyncMongoClient(arguments.uri) if installed("pymongo") else None
    user_model = pydantic_models() if pymongo is not None and installed("pydantic") else None
    # A build of bsonic from before PydanticModel (to compare against) is measured without it.
    with_pydantic = installed("pydantic") and "PydanticModel" in bsonic.__all__
    client = bsonic.Client(arguments.uri, default_database=arguments.database)
    try:
        print(environment(await client.server_version()))
        if pymongo is None:
            print("PyMongo is not installed: only bsonic is measured (uv run --with pymongo --with pydantic ...)")
        if not installed("pydantic"):
            print("pydantic is not installed: the pydantic variants are skipped (uv run --with pydantic ...)")
        pydantic = bsonic_pydantic_models() if with_pydantic else None
        setup = Setup(client, arguments.database, pymongo, user_model, pydantic)
        sizes = tuple(size for size in arguments.sizes if size <= arguments.documents)
        ids = await seed(setup, arguments.documents)
        results = await reads(setup, ids, sizes, arguments.rounds, arguments.seconds)
        results |= await updates(setup, ids, arguments.rounds, arguments.seconds)
        results |= await writes(setup, arguments.rounds, arguments.seconds)
    finally:
        await client.close()
        if pymongo is not None:
            await pymongo.close()
    print(summary(results))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reproduces the performance numbers in the README.")
    parser.add_argument(
        "--uri",
        default=os.environ.get("BSONIC_TEST_URI", "mongodb://127.0.0.1:27017"),
        help="the deployment (default: $BSONIC_TEST_URI, which scripts/mongodb.py run sets, or localhost)",
    )
    parser.add_argument(
        "--database", default="bsonic_benchmark", help="the database it fills (default: bsonic_benchmark)"
    )
    parser.add_argument("--documents", type=int, default=DOCUMENTS, help="documents to read from (default: 100,000)")
    parser.add_argument(
        "--sizes", type=int, nargs="+", default=SIZES, help="documents per find (default: 100 10000 100000)"
    )
    parser.add_argument("--rounds", type=int, default=7, help="rounds per measurement (default: 7)")
    parser.add_argument("--seconds", type=float, default=0.5, help="seconds per round (default: 0.5)")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
