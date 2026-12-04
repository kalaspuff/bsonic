# bsonic

**A typed, async MongoDB ORM for Python, with a Rust core.** bsonic is modelled on
[dynamoxy](https://github.com/kalaspuff/dynamoxy), the typed async DynamoDB ORM: the same layers
(a Rust core, a thin PyO3 binding, a typed Python API), the same tooling and the same conventions.

> Status: **pre-alpha**. What exists: an async client of databases, collections and cursors on
> the official MongoDB Rust driver, BSON conversion in Rust, typed errors, events, metrics and
> OpenTelemetry, typed models, repositories that read and write them, indexes declared on models,
> and an in-memory MongoDB for tests. Batch writes of models come next. Nothing is published to
> PyPI yet.

```python
import asyncio

import bsonic


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017") as client:
        users = client["app"]["users"]
        await users.create_index("email", unique=True)

        await users.insert_one({"email": "ada@example.com", "name": "Ada", "logins": 0})
        await users.update_one({"email": {"$eq": "ada@example.com"}}, {"$inc": {"logins": 1}})

        async for user in users.find({"logins": {"$gte": 1}}, sort={"name": 1}, limit=10):
            print(user["_id"], user["name"])

        try:
            await users.insert_one({"email": "ada@example.com"})
        except bsonic.DuplicateKeyError as error:
            print(f"{error.index_name} is unique")


asyncio.run(main())
```

## What there is

- **An async client** of standalone servers, replica sets and sharded clusters: `insert_one`,
  `insert_many`, `find_one`, `find` (cursors read in batches, or raw batches of BSON),
  `update_one`, `update_many`, `replace_one`, `delete_one`, `delete_many`, `count_documents`,
  `aggregate`, indexes and commands. Every topology, authentication mechanism, TLS and retryable reads and writes come
  from the [official Rust driver](https://www.mongodb.com/docs/drivers/rust/).
- **Transactions and sessions:** `client.run_transaction(function)` retries as MongoDB's drivers
  do and never runs the function again after a commit whose outcome is unknown; causally
  consistent sessions and snapshot reads.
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
- **Typed models** ([modeling guide](docs/guides/modeling.md)): fields annotated `Attr[T]`,
  validated on construction and assignment, stored as their annotations say, embedded documents,
  unions, enums, polymorphic models and codecs; a Rust plan per class reads documents straight
  into instances.
- **Repositories** ([reading and writing models](docs/guides/repositories.md)): `client.model(User)`
  creates, reads and finds instances with typed conditions ([queries](docs/guides/queries.md)),
  iterates with the next batch read ahead, pages with keyset cursors, saves only what changed with
  a version check, and applies typed updates whose guards keep fields within their bounds;
  instances it read write themselves (`await user.save()`).
- **An in-memory MongoDB for tests** ([testing guide](docs/guides/testing.md)):
  `bsonic.testing.memory_client()` runs what bsonic sends in the process, answered as MongoDB 7.0
  or 8.0 answers it (errors included) by a query engine that differential tests hold to real
  servers: documents, models, unique and partial indexes, cursors, sessions and transactions,
  with faults to inject. What it does not implement it refuses by name, never with a guess.
- **Typed** for pyright, mypy and pyrefly, and **no required dependencies**.
- **CPython 3.12 to 3.15, and free-threaded 3.14t and 3.15t** without the GIL: the native module
  is built for each interpreter, which encodes in less than half the time the stable ABI takes
  ([ADR 0006](docs/adr/0006-version-specific-wheels.md)).

## Documentation

| | |
| --- | --- |
| [Getting started](docs/guides/getting-started.md) | Connecting, the first documents |
| [Guides](docs/index.md) | Modeling, queries and updates, reading and writing models and documents, transactions and sessions, change streams, read preference and concerns, errors and retries, observability, testing |
| [Examples](examples/README.md) | Runnable programs |
| [Reference](docs/reference/configuration.md) | Configuration, [errors](docs/reference/errors.md), [events](docs/reference/events.md), [BSON types](docs/reference/bson-types.md) |
| [Architecture](docs/architecture.md) | How it works, invariants, [decisions](docs/adr/README.md) |
| [Changelog](CHANGELOG.md) | Release notes |

## Development

Requirements: Rust (stable, see `rust-toolchain.toml`) and [uv](https://docs.astral.sh/uv/). No
Docker: the tests download MongoDB and start their own servers.

```bash
uv sync        # install the dependencies and build the native extension
make check     # everything CI runs: lint, types, consistency checks, Rust and Python tests
python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration
python scripts/mongodb.py run --server-version 7.0 -- uv run pytest tests/integration
```

[AGENTS.md](AGENTS.md) is the guide to working on bsonic, for humans and agents alike, and
[CONTRIBUTING.md](CONTRIBUTING.md) the short version.

## License

MIT
