<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/kalaspuff/bsonic/main/docs/assets/logo/bsonic-dark.svg">
    <img src="https://raw.githubusercontent.com/kalaspuff/bsonic/main/docs/assets/logo/bsonic.svg" alt="" width="44" height="44" align="absmiddle">
  </picture>
  bsonic
</h1>

**A typed, async MongoDB ODM (object-document mapper) for Python, with a Rust core.** Declare models with type hints (or
pydantic) and get validated, atomic MongoDB access on the official driver, plus an in-memory
MongoDB for your tests.

<!-- check: script -->
```python
import asyncio
from datetime import datetime

import bsonic
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(min_length=1)
    visits: Attr[int] = field(default=0, ge=0)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017/app") as client:  # or bsonic.testing.memory_client()
        await client.ensure_indexes(User)

        ada = await User.create(client, email="ada@example.com", name="Ada")
        await ada.increment(User.visits)  # atomic; `ada` is refreshed in place
        ada.name = "Ada Lovelace"
        await ada.save()  # sends what changed, only if nobody wrote it meanwhile (version)

        try:
            await User.create(client, email="ada@example.com", name="Imposter")
        except bsonic.UniqueConstraintError as error:
            print(f"{error.field} is taken")

        for user in await User.find(client, User.visits >= 1).sort(User.name).limit(10).all():
            print(user.name, user.visits)


asyncio.run(main())
```

## Highlights

- **Typed end to end.** Fields are values on instances and typed paths on the class
  (`User.visits >= 1`). pyright, mypy, pyrefly and ty catch `User(visits="3")` and
  `User.visits > "3"`, and so does bsonic at runtime.
- **Values never become operators.** Conditions and updates check each value by its field and
  compare with `$eq`, so a request body's `{"$ne": None}` is refused rather than run:

  ```text
  ValidationError: User.email: expected str, got dict
  ```

- **Mistakes refused before they are sent**, with messages that say what to change:

  ```text
  ValidationError: update_one: an update must contain only update operators such as {"$set": {...}}, got the field "name"; to replace the whole document use replace_one()
  ```

- **Writes that mean what they say.** `create()` never overwrites, `save()` sends what changed and
  checks the version, `update()` applies atomic actions whose guards keep fields within their
  bounds on the server (`ValidationError: User.visits: would be above its bound le=100`).
- **Unique fields, indexes and shard keys declared on models**, created by
  `client.ensure_indexes()`; a taken value raises `UniqueConstraintError` naming the field.
- **Honest about failures.** A write sent without an answer raises `WriteOutcomeUnknownError`
  rather than a retryable error, and the instance's next write settles what happened.
- **An in-memory MongoDB for tests.** No server, no Docker. It answers as MongoDB 7.0 or 8.0 does,
  errors included, injects faults, and refuses by name what it does not implement:

  ```python
  async with bsonic.testing.memory_client() as client:
      bsonic.testing.inject_fault(client, commands="insert", error="not_primary")
      with bsonic.collect() as usage:
          await User.create(client, email="grace@example.com", name="Grace")  # retried once
      assert usage.retries == 1
  ```

- **Observable.** Structured events and logs, OpenTelemetry spans and metrics in the database
  conventions, usage records per request, and middleware. Document contents are never logged.
- **Fast.** Reading 100,000 documents into models takes about 30% less client CPU than PyMongo's
  dicts of them, and under a quarter of what pydantic's validation takes. Every read, update and
  single insert measured costs less than PyMongo's dicts; inserting 1,000 checked models costs more
  than inserting dicts, and less than PyMongo with dataclasses ([numbers](#performance)).
- **No required dependencies.** pydantic and OpenTelemetry are optional extras.

Also covered: references between models, loaded with the read (`fetch()`, `join()`) and declaring
what a delete does to what refers to it (`on_delete=`); typed aggregations, transactions of models
and of functions, sessions, change streams of models, batches with an outcome for each write,
keyset pages, polymorphic models, lifecycle hooks of models and of the client, a repository class
per model, codecs for types bsonic does not know, `bsonic.schema_of()`, Strawberry GraphQL types,
read preference and concerns, collections of plain dicts, and files in GridFS buckets, streamed in
the Rust core and shared with every driver's GridFS ([files](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/gridfs.md)).
The guides ship in the package: `bsonic guide --list`.

## Already using pydantic?

Inherit from `bsonic.PydanticModel` instead of `BaseModel` and mark what bsonic needs. Pydantic
keeps validating, and the class stays a pydantic model, so the same `Customer` can be a FastAPI
request or response model and a MongoDB collection (`uv add 'bsonic[pydantic]'`). Like the
snippets of the guides, the code below is the body of an async function such as `main()` above,
with its `client`; `python -m asyncio` is a prompt that takes `await` too:

<!-- check -->
```python
from typing import Annotated

from pydantic import BaseModel, Field

import bsonic


class Address(BaseModel):  # plain pydantic models nest as embedded documents
    street: str
    city: str


class Customer(bsonic.PydanticModel, collection="customers"):  # instead of BaseModel
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    visits: int = Field(default=0, ge=0)
    address: Address | None = None


ada = await Customer.create(client, email="ada@example.com", name="Ada")
await ada.increment(bsonic.attr(Customer.visits))  # bsonic.attr() types the path for type checkers
ada.model_dump_json()  # '{"id":"…","email":"ada@example.com","name":"Ada","visits":1,"address":null}'
```

## Install

```bash
uv add bsonic               # or: pip install bsonic
uv add 'bsonic[pydantic]'   # pydantic models
uv add 'bsonic[otel]'       # OpenTelemetry
uv add 'bsonic[strawberry]' # Strawberry GraphQL types of models (bsonic.strawberry)
```

Wheels for CPython 3.12 to 3.15, and the free-threaded 3.14t and 3.15t (beta), on Linux (x86_64
and aarch64, glibc and musl), macOS and Windows. bsonic supports MongoDB 7.0 and later, and is tested
on 7.0, 8.0 and 9.0: standalone servers, replica sets and sharded clusters. What bsonic does not
do yet is listed in the
[documentation](https://github.com/kalaspuff/bsonic/blob/main/docs/index.md#what-bsonic-does-not-do-yet).

## Documentation

| | |
| --- | --- |
| [Getting started](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/getting-started.md) | Install, connect, the first documents and models |
| [Usage guide](https://github.com/kalaspuff/bsonic/blob/main/python/bsonic/AGENT_GUIDE.md) | The compact reference (`bsonic guide`; `bsonic guide --list` lists every page that ships with the package) |
| [Guides](https://github.com/kalaspuff/bsonic/blob/main/docs/index.md) | Modeling, pydantic models, queries and updates, reading and writing, aggregations, transactions, change streams, errors and retries, observability, performance, testing, [web applications](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/web-applications.md), [patterns](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/patterns.md), [constraints and concurrency](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/constraints-and-concurrency.md), [deployment](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/deployment.md), [moving from another ODM](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/moving-from-another-odm.md) |
| [Examples](https://github.com/kalaspuff/bsonic/blob/main/examples/README.md) | Runnable programs |
| [Reference](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/configuration.md) | Configuration, [errors](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/errors.md), [events](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/events.md), [BSON types](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/bson-types.md) |
| [Architecture](https://github.com/kalaspuff/bsonic/blob/main/docs/architecture.md) | How it works, invariants, [decisions](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/README.md) |
| [Parity with MongoDB](https://github.com/kalaspuff/bsonic/blob/main/docs/parity/README.md) | The in-memory query engine's answers next to MongoDB 7.0's and 8.0's |
| [Changelog](https://github.com/kalaspuff/bsonic/blob/main/CHANGELOG.md) | Release notes, and what this release does not do yet |

**AI agents**: run `bsonic guide` (or read [AGENT_GUIDE.md](https://github.com/kalaspuff/bsonic/blob/main/python/bsonic/AGENT_GUIDE.md))
before writing code with bsonic (it works offline: the guides, the reference and the skill ship in the package, `bsonic guide --list` lists them); application repositories can copy the skill in
[skills/bsonic](https://github.com/kalaspuff/bsonic/blob/main/skills/bsonic/SKILL.md). Agents changing bsonic itself start with
[AGENTS.md](https://github.com/kalaspuff/bsonic/blob/main/AGENTS.md).

## Tested against MongoDB

The in-memory MongoDB runs on bsonic's own query engine, written in Rust, and differential tests
hold it to real servers: each case runs against MongoDB 7.0 and 8.0 and against the engine, and
compares the documents, their order and the errors, codes and messages included. So a query that
MongoDB would refuse fails in your tests too, and what the engine does not implement (change
streams, collations, `$lookup` with a pipeline, text search, `near()`, ...) raises
`UnsupportedFeatureError` instead of a guess. Every answer is in
[docs/parity](https://github.com/kalaspuff/bsonic/blob/main/docs/parity/README.md). bsonic's own
integration tests run on both, and on every topology of a real deployment.

## How it works

A Rust core speaks MongoDB through the [official Rust driver](https://www.mongodb.com/docs/drivers/rust/)
(connection strings, SRV, TLS, authentication, server selection, pooling, sessions, retryable
reads and writes), and converts BSON. It authenticates with SCRAM-SHA-256 and SCRAM-SHA-1,
MONGODB-X509, PLAIN (LDAP) and MONGODB-OIDC on Kubernetes; it is built without AWS, Kerberos
(GSSAPI) and Azure or GCP OIDC authentication, SOCKS5 proxies, encrypted client keys and zstd
compression, and a connection string that asks for one raises `ConfigurationError`, saying what
to use instead. Python owns what you touch: models, validation,
repositories, hooks and telemetry. A few choices worth knowing:

- **Instances are built in Rust.** A cursor's batch arrives as raw BSON, and a plan made once per
  model class turns each document into an instance, with no dict in between and no Python code
  per field.
- **No second validation.** Values are checked when they are set, so a read decodes exactly,
  refusing what does not fit the model, instead of validating again.
- **Models hold no client**, so one model works with several deployments, sessions or test
  stores; a [default client](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/getting-started.md#without-passing-the-client)
  (`bsonic.use(client)`, `bsonic.set_default_client(client)`) fills in calls that pass none.
- **Safe Rust only.** Both crates forbid `unsafe` code.

The [architecture](https://github.com/kalaspuff/bsonic/blob/main/docs/architecture.md) and the
[decision records](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/README.md) have the
details.

## Performance

Round trips cost every client the same. What a library adds is CPU time per call, spent holding
the GIL (or a core, without it). Client CPU time per call against PyMongo's async client on the
same server, with documents of 10 fields and an embedded document:

| | bsonic models | bsonic + pydantic | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: |
| get one by id | 81 µs | 81 µs | 137 µs | 139 µs | 143 µs |
| find 100 | 265 µs | 297 µs | 338 µs | 459 µs | 522 µs |
| find 10,000 | 20.7 ms | 29.8 ms | 26.1 ms | 41.8 ms | 61.2 ms |
| find 100,000 | 245 ms | 389 ms | 358 ms | 524 ms | 1,069 ms |
| update one by id | 91 µs |  | 121 µs |  |  |
| update one by id, computed | 120 µs |  | 122 µs |  |  |
| insert one | 83 µs | 89 µs | 126 µs | 144 µs | 136 µs |
| insert 1,000 in one call | 6.2 ms | 8.3 ms | 3.8 ms | 12.0 ms | 7.6 ms |

"bsonic + pydantic" reads `bsonic.PydanticModel`s that bsonic builds as `model_construct()` does
(those that pydantic validates on reads take 523 ms for 100,000); writes include building the
objects, which bsonic's models and pydantic's check as they are made. An update changes one field by
its id, with `$inc` or with a value MongoDB computes from the document (an update pipeline).

Against the other ODMs, on the same documents and server, client CPU per call (the
[performance guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/performance.md#against-other-odms)
has every row, the versions and how to measure it again):

| | bsonic models | MongoEngine (sync) | Beanie | odmantic |
| --- | ---: | ---: | ---: | ---: |
| get one by id | 81 µs | 181 µs | 226 µs | 209 µs |
| find 100,000 | 239 ms | 3,351 ms | 1,715 ms | 2,103 ms |
| insert one | 83 µs | 154 µs | 231 µs | 236 µs |
| insert 1,000 in one call | 6.3 ms | 36.3 ms | 26.7 ms | 171 ms |
| change a field, save | 100 µs | 148 µs | 316 µs | 229 µs |

Measured on 14 December 2026 with bsonic's main after the 0.7.3 release (after [#650](https://github.com/kalaspuff/bsonic/pull/650), [#652](https://github.com/kalaspuff/bsonic/pull/652) and [#656](https://github.com/kalaspuff/bsonic/pull/656)), PyMongo 4.20.3 and pydantic 2.14.4 on Python 3.15,
against a standalone MongoDB 9.0.8 on the same machine (a VM on Apple silicon with 4 CPUs), with
bsonic built as it is published. Your hardware will differ:
[`scripts/benchmark.py`](https://github.com/kalaspuff/bsonic/blob/main/scripts/benchmark.py)
measures it on yours, and the
[performance guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/performance.md) says
how.

## Contributing

See [CONTRIBUTING.md](https://github.com/kalaspuff/bsonic/blob/main/CONTRIBUTING.md). The project
is young (0.x, alpha): breaking changes are possible in minor versions and are called out in the
changelog.

## License

[MIT](https://github.com/kalaspuff/bsonic/blob/main/LICENSE)
