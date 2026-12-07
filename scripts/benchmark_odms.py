"""Compares bsonic with the other Python MongoDB ODMs: client CPU per call, on a real MongoDB.

    python scripts/mongodb.py run -- uv run --with pymongo --with pydantic --with mongoengine --with beanie \\
        --with odmantic python scripts/benchmark_odms.py
    taskset -c 2,3 python scripts/mongodb.py run -- target/benchmark/venv/bin/python scripts/benchmark_odms.py

It runs the workload of ``scripts/benchmark.py`` (a model of 10 fields, one an embedded document,
about 310 bytes of BSON; 100,000 documents to read from) with the same rounds, which take turns
between the libraries, and the same figure, the CPU time of this process per call
(``time.process_time()``: every thread; the server runs in another process and does not count),
next to the time per call. Each library does what its own documentation recommends for each row,
without reaching for PyMongo behind its back:

- bsonic models and bsonic + pydantic (``bsonic.PydanticModel``): a repository, ``client.model(User)``;
  ``bsonic + pydantic, validated`` has pydantic validate every document it reads (``validate_reads``),
  as Beanie and odmantic do;
- MongoEngine (synchronous: its calls block the event loop, and are timed as they are);
- Beanie, on PyMongo's async client (``Document.get()``, ``find()``, ``insert_many()``,
  ``save_changes()`` with state management on; ``set()`` is timed too);
- odmantic, on Motor (``AIOEngine``: ``find()``, ``save()``, ``save_all()``, ``remove()``);
- PyMongo dicts: the floor, with no model at all.

The rows: get one by id; find one by an indexed field (``email``); read 100, 10,000 and 100,000
documents into model instances; insert one; insert 1,000 in one call; change one field of an
instance that was read and save it (reading the instances is not timed); count with a filter;
delete one by id (the documents are inserted before each round and are not timed; bsonic deletes
with ``returning=False``, a ``deleteOne`` as the others send, rather than its default
``findAndModify`` that returns the deleted document).

Run it on the wheel built with ``--profile dist``, as ``scripts/benchmark.py`` says, and pin it to
two CPUs (``taskset -c 2,3``). Without pydantic, PyMongo, MongoEngine, Beanie or odmantic installed,
the variants that need it are skipped.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib
import importlib.metadata
import os
import platform
from datetime import datetime  # noqa: TC003 (the models' annotations are resolved at run time)
from typing import TYPE_CHECKING, Any

import benchmark
import bsonic
from benchmark import BATCH, Call, Timing, compare, installed, values

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

# What a round of the update and delete rows works on, at most: instances that were read, and documents
# that are inserted again before each round. Each library has documents of its own.
WORK = 2_000
LIBRARIES = (
    "bsonic models",
    "bsonic + pydantic",
    "bsonic + pydantic, validated",
    "MongoEngine",
    "Beanie",
    "odmantic",
    "PyMongo dicts",
)
# The table of the guide and the README: the ODMs, and the floor.
SUMMARY = ("bsonic models", "bsonic + pydantic", "MongoEngine", "Beanie", "odmantic", "PyMongo dicts")
THRESHOLD = 65  # the count's filter: age >= 65


def object_id(value: object = None) -> Any:
    """A ``bson.ObjectId`` (what the libraries on PyMongo use), of the id ``value`` when given."""
    bson = importlib.import_module("bson")
    return bson.ObjectId() if value is None else bson.ObjectId(str(value))


class Turns[T]:
    """Hands out the items of a list one after the other, from the start again when told to."""

    def __init__(self, items: Sequence[T] = ()) -> None:
        self.items = list(items)
        self.position = 0

    def __call__(self) -> T:
        item = self.items[self.position % len(self.items)]
        self.position += 1
        return item

    def rewind(self) -> None:
        self.position = 0


class Library:
    """One library's way of doing each row. The calls take what they need from the ``Turns`` they keep."""

    name = ""

    def __init__(self) -> None:
        self.ids: Turns[Any] = Turns()
        self.emails: Turns[str] = Turns()
        self.work: Turns[Any] = Turns()  # ids of the documents that update() works on
        self.doomed: Turns[Any] = Turns()  # ids of the documents that delete() deletes
        self.counter = 1_000_000

    def next_value(self) -> int:
        """An age that no document has, so that every update changes something."""
        self.counter += 1
        return self.counter

    def convert(self, id: bsonic.ObjectId) -> Any:
        return object_id(id)

    async def get(self) -> object:
        raise NotImplementedError

    async def by_email(self) -> object:
        raise NotImplementedError

    async def find(self, size: int) -> list[Any]:
        raise NotImplementedError

    async def insert(self, fields: dict[str, Any]) -> object:
        raise NotImplementedError

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        raise NotImplementedError

    async def load(self) -> None:
        """Reads the instances that ``update()`` changes, one after the other."""
        raise NotImplementedError

    async def update(self) -> object:
        raise NotImplementedError

    async def count(self) -> int:
        raise NotImplementedError

    async def delete(self) -> object:
        raise NotImplementedError

    async def close(self) -> None:
        return None


# ---- bsonic -------------------------------------------------------------------------------------


class Bsonic(Library):
    def __init__(
        self,
        name: str,
        client: bsonic.Client,
        user: Any,
        written: Any,
        build: Callable[[Any, dict[str, Any]], Any],
    ) -> None:
        super().__init__()
        self.name = name
        self.users = client.model(user)
        self.written = client.model(written)
        self.user, self.written_class, self.build = user, written, build
        self.loaded: Turns[Any] = Turns()

    def convert(self, id: bsonic.ObjectId) -> Any:
        return id

    async def get(self) -> object:
        return await self.users.get(self.ids())

    async def by_email(self) -> object:
        return await self.users.find(self.user.email == self.emails()).first()

    async def find(self, size: int) -> list[Any]:
        return await self.users.find().limit(size).all()

    async def insert(self, fields: dict[str, Any]) -> object:
        return await self.written.create(self.build(self.written_class, fields))

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        return await self.written.batch_create([self.build(self.written_class, each) for each in fields])

    async def load(self) -> None:
        self.loaded = Turns(await self.users.batch_get(self.work.items))

    async def update(self) -> object:
        instance = self.loaded()
        instance.age = self.next_value()
        return await self.users.save(instance)

    async def count(self) -> int:
        return await self.users.find(self.user.age >= THRESHOLD).count()

    async def delete(self) -> object:
        # deleteOne, as the others send: returning=False is what bsonic recommends when the deleted
        # document is not needed (delete() returns it by default, through findAndModify)
        return await self.written.delete(self.doomed(), returning=False)


def native(cls: Any, fields: dict[str, Any]) -> Any:
    return benchmark.model(cls, fields)


def validated(cls: Any, fields: dict[str, Any]) -> Any:
    # Built from the fields as a request's body is, which pydantic validates.
    return cls(**fields)


# ---- PyMongo ------------------------------------------------------------------------------------


class PyMongoDicts(Library):
    name = "PyMongo dicts"

    def __init__(self, database: Any) -> None:
        super().__init__()
        self.users = database["users"]
        self.writes = database["writes"]

    async def get(self) -> object:
        return await self.users.find_one({"_id": self.ids()})

    async def by_email(self) -> object:
        return await self.users.find_one({"email": self.emails()})

    async def find(self, size: int) -> list[Any]:
        return await self.users.find({}, limit=size).to_list()

    async def insert(self, fields: dict[str, Any]) -> object:
        return await self.writes.insert_one(benchmark.plain(fields))

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        return await self.writes.insert_many([benchmark.plain(each) for each in fields])

    async def load(self) -> None:
        return None

    async def update(self) -> object:
        return await self.users.update_one({"_id": self.work()}, {"$set": {"age": self.next_value()}})

    async def count(self) -> int:
        return await self.users.count_documents({"age": {"$gte": THRESHOLD}})

    async def delete(self) -> object:
        return await self.writes.delete_one({"_id": self.doomed()})


# ---- MongoEngine --------------------------------------------------------------------------------


class MongoEngine(Library):
    """MongoEngine, which is synchronous: each call does its I/O inside the coroutine."""

    name = "MongoEngine"

    def __init__(self, uri: str, database: str) -> None:
        super().__init__()
        mongoengine = importlib.import_module("mongoengine")
        self.connection = mongoengine.connect(db=database, host=uri, alias="benchmark")

        class Address(mongoengine.EmbeddedDocument):
            street = mongoengine.StringField(required=True)
            city = mongoengine.StringField(required=True)
            postcode = mongoengine.StringField(required=True)
            country = mongoengine.StringField(required=True)

        class Fields:
            name = mongoengine.StringField(required=True)
            email = mongoengine.StringField(required=True)
            age = mongoengine.IntField(required=True)
            score = mongoengine.FloatField(required=True)
            active = mongoengine.BooleanField(required=True)
            status = mongoengine.StringField(required=True)
            tags = mongoengine.ListField(mongoengine.StringField())
            balance = mongoengine.IntField(default=0)
            created_at = mongoengine.DateTimeField(required=True)
            address = mongoengine.EmbeddedDocumentField(Address, required=True)

        class User(Fields, mongoengine.Document):
            meta = {"db_alias": "benchmark", "collection": "users"}  # noqa: RUF012

        class Written(Fields, mongoengine.Document):
            meta = {"db_alias": "benchmark", "collection": "writes"}  # noqa: RUF012

        self.Address, self.User, self.Written = Address, User, Written
        self.loaded: Turns[Any] = Turns()

    def make(self, fields: dict[str, Any]) -> Any:
        return self.Written(**{**fields, "address": self.Address(**fields["address"])})

    async def get(self) -> object:
        return self.User.objects.with_id(self.ids())

    async def by_email(self) -> object:
        return self.User.objects(email=self.emails()).first()

    async def find(self, size: int) -> list[Any]:
        return list(self.User.objects.no_cache().limit(size))

    async def insert(self, fields: dict[str, Any]) -> object:
        return self.make(fields).save()

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        return self.Written.objects.insert([self.make(each) for each in fields], load_bulk=False)

    async def load(self) -> None:
        by_id = {document.id: document for document in self.User.objects(id__in=self.work.items)}
        self.loaded = Turns([by_id[id] for id in self.work.items])

    async def update(self) -> object:
        document = self.loaded()
        document.age = self.next_value()
        return document.save()

    async def count(self) -> int:
        return self.User.objects(age__gte=THRESHOLD).count()

    async def delete(self) -> object:
        return self.Written.objects(id=self.doomed()).delete()

    async def close(self) -> None:
        importlib.import_module("mongoengine").disconnect("benchmark")


# ---- Beanie -------------------------------------------------------------------------------------


class Beanie(Library):
    name = "Beanie"

    def __init__(self, client: Any, database: str, models: Beanie | None = None, *, use_set: bool = False) -> None:
        super().__init__()
        self.client, self.database, self.use_set = client, database, use_set
        self.loaded: Turns[Any] = Turns()
        if models is not None:
            self.User, self.Tracked, self.Written = models.User, models.Tracked, models.Written
        if use_set:
            self.name = "Beanie, set()"

    async def setup(self) -> None:
        pydantic = importlib.import_module("pydantic")
        beanie = importlib.import_module("beanie")

        class Address(pydantic.BaseModel):
            street: str
            city: str
            postcode: str
            country: str

        class User(beanie.Document):
            name: str
            email: str
            age: int
            score: float
            active: bool
            status: str
            tags: list[str] = pydantic.Field(default_factory=list)
            balance: int = 0
            created_at: datetime
            address: Address

            class Settings:
                name = "users"

        class Tracked(beanie.Document):
            """The same documents, read with state management on (what ``save_changes()`` needs)."""

            name: str
            email: str
            age: int
            score: float
            active: bool
            status: str
            tags: list[str] = pydantic.Field(default_factory=list)
            balance: int = 0
            created_at: datetime
            address: Address

            class Settings:
                name = "users"
                use_state_management = True

        class Written(beanie.Document):
            name: str
            email: str
            age: int
            score: float
            active: bool
            status: str
            tags: list[str] = pydantic.Field(default_factory=list)
            balance: int = 0
            created_at: datetime
            address: Address

            class Settings:
                name = "writes"

        self.User, self.Tracked, self.Written = User, Tracked, Written
        await beanie.init_beanie(database=self.client[self.database], document_models=[User, Tracked, Written])

    async def get(self) -> object:
        return await self.User.get(self.ids())

    async def by_email(self) -> object:
        return await self.User.find_one(self.User.email == self.emails())

    async def find(self, size: int) -> list[Any]:
        return await self.User.find().limit(size).to_list()

    async def insert(self, fields: dict[str, Any]) -> object:
        return await self.Written(**fields).insert()

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        return await self.Written.insert_many([self.Written(**each) for each in fields])

    async def load(self) -> None:
        by_id = {
            document.id: document for document in await self.Tracked.find({"_id": {"$in": self.work.items}}).to_list()
        }
        self.loaded = Turns([by_id[id] for id in self.work.items])

    async def update(self) -> object:
        document = self.loaded()
        if self.use_set:
            return await document.set({self.Tracked.age: self.next_value()})
        document.age = self.next_value()
        return await document.save_changes()

    async def count(self) -> int:
        return await self.User.find(self.User.age >= THRESHOLD).count()

    async def delete(self) -> object:
        return await self.Written.find_one(self.Written.id == self.doomed()).delete()


# ---- odmantic -----------------------------------------------------------------------------------


class Odmantic(Library):
    name = "odmantic"

    def __init__(self, uri: str, database: str) -> None:
        super().__init__()
        odmantic = importlib.import_module("odmantic")
        motor = importlib.import_module("motor.motor_asyncio")
        self.client = motor.AsyncIOMotorClient(uri)
        self.engine = odmantic.AIOEngine(client=self.client, database=database)

        class Address(odmantic.EmbeddedModel):
            street: str
            city: str
            postcode: str
            country: str

        class User(odmantic.Model):
            name: str
            email: str
            age: int
            score: float
            active: bool
            status: str
            tags: list[str] = odmantic.Field(default_factory=list)
            balance: int = 0
            created_at: datetime
            address: Address

            model_config = {"collection": "users"}  # noqa: RUF012

        class Written(odmantic.Model):
            name: str
            email: str
            age: int
            score: float
            active: bool
            status: str
            tags: list[str] = odmantic.Field(default_factory=list)
            balance: int = 0
            created_at: datetime
            address: Address

            model_config = {"collection": "writes"}  # noqa: RUF012

        for model in (User, Written):  # this module's annotations are strings, and Address is local
            model.model_rebuild(_types_namespace={"Address": Address})
        self.User, self.Written = User, Written
        self.loaded: Turns[Any] = Turns()

    async def get(self) -> object:
        return await self.engine.find_one(self.User, self.User.id == self.ids())

    async def by_email(self) -> object:
        return await self.engine.find_one(self.User, self.User.email == self.emails())

    async def find(self, size: int) -> list[Any]:
        return await self.engine.find(self.User, limit=size)

    async def insert(self, fields: dict[str, Any]) -> object:
        return await self.engine.save(self.Written(**fields))

    async def insert_many(self, fields: list[dict[str, Any]]) -> object:
        return await self.engine.save_all([self.Written(**each) for each in fields])

    async def load(self) -> None:
        by_id = {
            document.id: document for document in await self.engine.find(self.User, self.User.id.in_(self.work.items))
        }
        self.loaded = Turns([by_id[id] for id in self.work.items])

    async def update(self) -> object:
        document = self.loaded()
        document.age = self.next_value()
        return await self.engine.save(document)

    async def count(self) -> int:
        return await self.engine.count(self.User, self.User.age >= THRESHOLD)

    async def delete(self) -> object:
        return await self.engine.remove(self.Written, self.Written.id == self.doomed(), just_one=True)

    async def close(self) -> None:
        self.client.close()


# ---- the rows -----------------------------------------------------------------------------------


@dataclasses.dataclass
class Fixture:
    libraries: list[Library]
    pymongo: Any  # the AsyncMongoClient
    database: str
    emails: list[str]
    ids: list[bsonic.ObjectId]  # for the reads
    work: list[bsonic.ObjectId]  # for the updates: ``size`` for each library
    size: int  # the instances of a round of the update and delete rows: WORK, fewer in a small collection


async def fixture(arguments: argparse.Namespace, client: bsonic.Client) -> Fixture:
    pymongo = importlib.import_module("pymongo").AsyncMongoClient(arguments.uri)
    database = pymongo[arguments.database]
    setup = benchmark.Setup(client, arguments.database, pymongo, None, None)
    ids = await benchmark.seed(setup, arguments.documents)
    await database["users"].create_index("email")
    libraries: list[Library] = []
    pydantic = (
        benchmark.bsonic_pydantic_models() if installed("pydantic") and "PydanticModel" in bsonic.__all__ else None
    )
    libraries.append(Bsonic("bsonic models", client, benchmark.User, benchmark.Written, native))
    if pydantic is not None:
        libraries.append(Bsonic("bsonic + pydantic", client, pydantic.user, pydantic.written, validated))
        libraries.append(
            Bsonic("bsonic + pydantic, validated", client, pydantic.validated, pydantic.written, validated)
        )
    if installed("mongoengine"):
        libraries.append(MongoEngine(arguments.uri, arguments.database))
    if installed("beanie"):
        beanie = Beanie(pymongo, arguments.database)
        await beanie.setup()
        libraries += [beanie, Beanie(pymongo, arguments.database, beanie, use_set=True)]
    if installed("odmantic") and installed("motor"):
        libraries.append(Odmantic(arguments.uri, arguments.database))
    libraries.append(PyMongoDicts(database))
    users = database["users"]
    size = min(WORK, arguments.documents // len(libraries))
    if size < 1:
        raise SystemExit(f"--documents {arguments.documents} is too few: the update row needs one for each library")
    first = await users.find({}, projection=["_id"], limit=len(libraries) * size).to_list()
    work = [bsonic.ObjectId(str(document["_id"])) for document in first]
    # The emails of the documents that the reads read.
    by_id = {
        document["_id"]: document["email"]
        for document in await users.find(
            {"_id": {"$in": [object_id(each) for each in ids]}}, projection=["email"]
        ).to_list()
    }
    emails = [by_id[object_id(each)] for each in ids]
    return Fixture(libraries, pymongo, arguments.database, emails, ids, work, size)


def assign(fixture: Fixture) -> None:
    for number, library in enumerate(fixture.libraries):
        library.ids = Turns([library.convert(each) for each in fixture.ids])
        library.emails = Turns(fixture.emails)
        mine = fixture.work[number * fixture.size : (number + 1) * fixture.size]
        library.work = Turns([library.convert(each) for each in mine])


async def run_rows(arguments: argparse.Namespace, fixture: Fixture) -> dict[str, dict[str, Timing]]:
    libraries = fixture.libraries
    rounds, seconds = arguments.rounds, arguments.seconds
    database = fixture.pymongo[fixture.database]
    writes = database["writes"]
    results: dict[str, dict[str, Timing]] = {}
    fields = values(BATCH, seed=3)
    first = fields[0]

    results["get one by id"] = await compare(
        "get one by id", {each.name: each.get for each in libraries}, rounds, seconds
    )
    results["find one by email"] = await compare(
        "find one by email", {each.name: each.by_email for each in libraries}, rounds, seconds
    )
    for size in tuple(size for size in arguments.sizes if size <= arguments.documents):
        results[f"find {size:,}"] = await compare(
            f"find {size:,}",
            {each.name: (lambda each=each, size=size: each.find(size)) for each in libraries},
            rounds,
            seconds,
        )

    try:
        results["insert one"] = await compare(
            "insert one",
            {each.name: (lambda each=each: each.insert(first)) for each in libraries},
            rounds,
            seconds,
            writes.drop,
        )
        results[f"insert {BATCH:,} in one call"] = await compare(
            f"insert {BATCH:,} in one call",
            {each.name: (lambda each=each: each.insert_many(fields)) for each in libraries},
            rounds,
            seconds,
            writes.drop,
        )
    finally:
        await writes.drop()

    async def reload() -> None:
        for each in libraries:
            each.work.rewind()
            await each.load()

    updaters: dict[str, Call] = {each.name: each.update for each in libraries}
    results["change a field, save"] = await compare(
        "change a field, save", updaters, rounds, seconds, reload, fixture.size
    )

    results["count with a filter"] = await compare(
        "count with a filter", {each.name: each.count for each in libraries}, rounds, seconds
    )

    doomed = [[object_id() for _ in range(fixture.size)] for _ in libraries]
    document = {**benchmark.plain(first)}

    async def refill() -> None:
        await writes.drop()
        await writes.insert_many([{**document, "_id": id} for ids in doomed for id in ids])
        for each, ids in zip(libraries, doomed, strict=True):
            each.doomed = Turns([each.convert(bsonic.ObjectId(str(id))) for id in ids])

    try:
        results["delete one by id"] = await compare(
            "delete one by id", {each.name: each.delete for each in libraries}, rounds, seconds, refill, fixture.size
        )
    finally:
        await writes.drop()
    return results


# ---- output -------------------------------------------------------------------------------------


def versions(server: bsonic.ServerVersion) -> list[str]:
    names = ("pymongo", "pydantic", "mongoengine", "beanie", "odmantic", "motor")
    lines = [
        f"bsonic {bsonic.__version__}, "
        + ", ".join(f"{name} {importlib.metadata.version(name)}" for name in names if installed(name))
    ]
    system = f"Python {platform.python_version()} on {platform.system()} {platform.machine()}"
    lines.append(f"{system}; MongoDB {'.'.join(map(str, server))}")
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    lines.append(f"{cpus} CPUs available to the process")
    if hasattr(os, "getloadavg") and (load := os.getloadavg()[0]) > max(1.0, (cpus or 1) / 4):
        lines.append(f"load average {load:.2f}: the machine is busy, so the numbers will be noisy and too high")
    return lines


def summary(results: dict[str, dict[str, Timing]]) -> str:
    every = (*LIBRARIES, "Beanie, set()")
    lines = ["", "Client CPU per call:", "", *benchmark.table(results, SUMMARY, "cpu")]
    lines += ["", "Every variant, CPU per call:", "", *benchmark.table(results, every, "cpu")]
    lines += ["", "Every variant, time per call (round trips included):", "", *benchmark.table(results, every, "wall")]
    return "\n".join(lines)


async def run(arguments: argparse.Namespace) -> int:
    if not installed("pymongo"):
        print("PyMongo is not installed (uv run --with pymongo --with mongoengine --with beanie --with odmantic ...)")
        return 1
    client = bsonic.Client(arguments.uri, default_database=arguments.database)
    prepared: Fixture | None = None
    try:
        print("\n".join(versions(await client.server_version())))
        for name in ("mongoengine", "beanie", "odmantic"):
            if not installed(name):
                print(f"{name} is not installed: its variant is skipped (uv run --with {name} ...)")
        prepared = await fixture(arguments, client)
        assign(prepared)
        results = await run_rows(arguments, prepared)
    finally:
        if prepared is not None:
            for library in prepared.libraries:
                await library.close()
            await prepared.pymongo.close()
        await client.close()
    print(summary(results))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compares bsonic with MongoEngine, Beanie and odmantic.")
    parser.add_argument(
        "--uri",
        default=os.environ.get("BSONIC_TEST_URI", "mongodb://127.0.0.1:27017"),
        help="the deployment (default: $BSONIC_TEST_URI, which scripts/mongodb.py run sets, or localhost)",
    )
    parser.add_argument(
        "--database", default="bsonic_benchmark", help="the database it fills (default: bsonic_benchmark)"
    )
    parser.add_argument(
        "--documents", type=int, default=benchmark.DOCUMENTS, help="documents to read from (default: 100,000)"
    )
    parser.add_argument(
        "--sizes", type=int, nargs="+", default=benchmark.SIZES, help="documents per find (default: 100 10000 100000)"
    )
    parser.add_argument("--rounds", type=int, default=7, help="rounds per measurement (default: 7)")
    parser.add_argument("--seconds", type=float, default=0.5, help="seconds per round (default: 0.5)")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
