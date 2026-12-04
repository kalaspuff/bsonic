# bsonic

**A typed, async MongoDB ORM for Python, with a Rust core.** bsonic is modelled on
[dynamoxy](https://github.com/kalaspuff/dynamoxy), the typed async DynamoDB ORM: the same layers
(a Rust core, a thin PyO3 binding, a typed Python API), the same tooling and the same conventions.

> Status: **pre-alpha**. What exists: an async client of databases, collections and cursors on
> the official MongoDB Rust driver, BSON conversion in Rust, typed errors, events, metrics and
> OpenTelemetry, typed models with the indexes they declare, pydantic models stored the same way,
> repositories that read and write them, one document or a batch at a time, and an in-memory
> MongoDB for tests. Nothing is published to PyPI yet.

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
    async with bsonic.Client("mongodb://localhost:27017/app") as client:
        await client.ensure_indexes(User)
        users = client.model(User)

        ada = await users.create(User(email="ada@example.com", name="Ada"))
        await ada.increment(User.visits)  # atomic; `ada` is refreshed in place
        ada.name = "Ada Lovelace"
        await ada.save()  # sends what changed, only if nobody wrote it meanwhile (version)

        try:
            await users.create(User(email="ada@example.com", name="Imposter"))
        except bsonic.UniqueConstraintError as error:
            print(f"{error.field} is taken")

        for user in await users.find(User.visits >= 1).sort(User.name).limit(10).all():
            print(user.name, user.visits)


asyncio.run(main())
```

Collections of dicts are there too (`client["app"]["users"].find(...)`), with the same checks of
what is sent. A pydantic model is stored the same way, and stays a pydantic model for an API's
requests and responses (`uv add 'bsonic[pydantic]'`):

```python
from typing import Annotated

from pydantic import Field


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    visits: int = Field(default=0, ge=0)


ada = await Customer.create(client, email="ada@example.com", name="Ada")
await ada.increment(bsonic.attr(Customer.visits))  # bsonic.attr() types the path for type checkers
ada.model_dump_json()  # '{"id":"…","email":"ada@example.com","name":"Ada","visits":1}'
```

## What there is

- **An async client** of standalone servers, replica sets and sharded clusters: `insert_one`,
  `insert_many`, `find_one`, `find` (cursors read in batches, or raw batches of BSON),
  `update_one`, `update_many`, `replace_one`, `delete_one`, `delete_many`, `count_documents`,
  `aggregate`, indexes and commands. Every topology, authentication mechanism, TLS and retryable reads and writes come
  from the [official Rust driver](https://www.mongodb.com/docs/drivers/rust/).
- **Transactions and sessions:** `async with client.transaction() as tx:` writes model instances
  together, with checks that make concurrent writers conflict, and retries by sending the same
  writes again; `client.run_transaction(function)` retries as MongoDB's drivers do and never runs
  the function again after a commit whose outcome is unknown, and a session goes wherever a
  client goes (`Account.get(session, id)`); causally consistent sessions and snapshot reads.
- **Change streams** of collections, databases and the deployment, with resume tokens that follow
  each change read, resumed by themselves after failovers; changes decoded in Rust, or raw
  batches.
- **MongoDB 7.0 and later**, tested on 7.0, 8.0 and 9.0 (every topology on the newest, standalone
  servers and replica sets on the others); `await client.server_version()` says which one a client
  talks to.
- **BSON in Rust.** Documents convert straight between Python objects and BSON bytes; a batch
  of a cursor is decoded in steps that leave the event loop free. Every BSON type maps to one
  Python type, and nothing needs pymongo.
- **Mistakes refused before they are sent:** an update without operators (which would replace a
  document), a replacement with them, values BSON cannot store faithfully (naive datetimes,
  sets, integers over 64 bits), with messages that say what to change.
- **Errors you can act on:** `DuplicateKeyError` names its index, every error keeps the
  server's code and says whether a retry may succeed; messages never quote document values.
- **Observable:** OpenTelemetry spans and metrics in the database conventions (`bsonic[otel]`),
  usage records per request (`bsonic.collect()`), middleware around every operation, and events
  for retries, slow operations, connection pools and topology changes, logged to `bsonic.*`
  loggers and delivered to hooks; never document contents.
- **Typed models** ([modeling guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/modeling.md)): fields annotated `Attr[T]`,
  validated on construction and assignment, stored as their annotations say, embedded documents,
  unions, enums, polymorphic models and codecs; a Rust plan per class reads documents straight
  into instances.
- **Pydantic models** ([pydantic guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/pydantic.md)): `bsonic.PydanticModel` is a
  pydantic model and a bsonic model, with field options as `Annotated` markers
  (`bsonic.Unique()`, `bsonic.StoredName(...)`, ...); reads build instances in Rust as
  `model_construct()` does, or have pydantic validate them when the model's validators must run.
- **Repositories** ([reading and writing models](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/repositories.md)): `client.model(User)`
  creates, reads and finds instances with typed conditions ([queries](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/queries.md)),
  iterates with the next batch read ahead, pages with keyset cursors, saves only what changed with
  a version check, and applies typed updates whose guards keep fields within their bounds;
  instances it read write themselves (`await user.save()`). Batches of writes, of any models, go
  in one request, and each write gets its own outcome (`client.batch_writer()`).
- **Typed aggregations** ([aggregation guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/aggregation.md)):
  `User.aggregate(client).match(...).group(User.address.city, users=bsonic.count()).into(CityStats)`
  builds a pipeline with typed paths and accumulators, checks before sending that the groups fill
  the result model, and decodes the results into it in Rust; lookups between models, unwinds,
  projections, and raw stages for the rest.
- **An in-memory MongoDB for tests** ([testing guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/testing.md)):
  `bsonic.testing.memory_client()` runs what bsonic sends in the process, answered as MongoDB 7.0
  or 8.0 answers it (errors included) by a query engine that differential tests hold to real
  servers: documents, models, unique and partial indexes, cursors, sessions and transactions,
  with faults to inject. What it does not implement it refuses by name, never with a guess.
- **Fast:** reading 100,000 documents into models takes 251 ms of the client's CPU (388 ms into
  pydantic models), against 373 ms for PyMongo's dicts and 1.07 s for PyMongo with pydantic's
  `model_validate()`, in safe Rust ([performance](#performance)).
- **Typed** for pyright, mypy and pyrefly, and **no required dependencies**.
- **CPython 3.12 to 3.15, and free-threaded 3.14t and 3.15t** without the GIL: the native module
  is built for each interpreter, which encodes in less than half the time the stable ABI takes
  ([ADR 0006](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0006-version-specific-wheels.md)).

## Performance

The CPU time of the client per call, against PyMongo's async client on the same server, with
documents of 10 fields and an embedded document (`scripts/benchmark.py`):

| | bsonic models | bsonic + pydantic | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: |
| get one by id | 99 µs | 98 µs | 139 µs | 139 µs | 142 µs |
| find 100 | 296 µs | 321 µs | 335 µs | 456 µs | 520 µs |
| find 10,000 | 21.1 ms | 30.7 ms | 26.1 ms | 41.3 ms | 60.4 ms |
| find 100,000 | 251 ms | 388 ms | 373 ms | 518 ms | 1,066 ms |
| insert one | 102 µs | 107 µs | 129 µs | 146 µs | 139 µs |
| insert 1,000 in one call | 6.0 ms | 7.6 ms | 3.8 ms | 11.9 ms | 7.6 ms |

Writes include building the objects, which bsonic's models and pydantic's check as they are made.
"bsonic + pydantic" reads `bsonic.PydanticModel`s that bsonic builds as `model_construct()` does;
those that pydantic validates on reads take 470 ms for 100,000.
Python 3.15, MongoDB 9.0, bsonic built as it is published, on a VM on Apple silicon with 4 CPUs.
The [performance guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/performance.md) says how it is measured, and how to measure
it again.

## Documentation

| | |
| --- | --- |
| [Getting started](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/getting-started.md) | Connecting, the first documents |
| [Guides](https://github.com/kalaspuff/bsonic/blob/main/docs/index.md) | Modeling, queries and updates, reading and writing models and documents, transactions and sessions, change streams, read preference and concerns, errors and retries, observability, performance, testing |
| [Examples](https://github.com/kalaspuff/bsonic/blob/main/examples/README.md) | Runnable programs |
| [Reference](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/configuration.md) | Configuration, [errors](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/errors.md), [events](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/events.md), [BSON types](https://github.com/kalaspuff/bsonic/blob/main/docs/reference/bson-types.md) |
| [Architecture](https://github.com/kalaspuff/bsonic/blob/main/docs/architecture.md) | How it works, invariants, [decisions](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/README.md) |
| [Changelog](https://github.com/kalaspuff/bsonic/blob/main/CHANGELOG.md) | Release notes |

## Development

Requirements: Rust (stable, see `rust-toolchain.toml`) and [uv](https://docs.astral.sh/uv/). No
Docker: the tests download MongoDB and start their own servers.

```bash
uv sync        # install the dependencies and build the native extension
make check     # everything CI runs: lint, types, consistency checks, Rust and Python tests
python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration
python scripts/mongodb.py run --server-version 7.0 -- uv run pytest tests/integration
```

[AGENTS.md](https://github.com/kalaspuff/bsonic/blob/main/AGENTS.md) is the guide to working on bsonic, for humans and agents alike, and
[CONTRIBUTING.md](https://github.com/kalaspuff/bsonic/blob/main/CONTRIBUTING.md) the short version.

## License

MIT
