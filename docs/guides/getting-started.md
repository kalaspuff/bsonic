# Getting started

bsonic is a typed, async MongoDB ORM for Python with a Rust core. This release has the client,
databases, collections and cursors; typed models, native or pydantic, that repositories read and
write; typed aggregations, sessions and transactions, change streams, read preferences and
concerns; and an in-memory MongoDB for tests.

## Install

```sh
pip install bsonic        # or: uv add bsonic
```

Wheels need no other package: no pymongo, no driver to install. Python 3.12 or newer, and
MongoDB 7.0 and later: bsonic is tested on 7.0, 8.0 and 9.0.

There are wheels for CPython 3.12 to 3.15 on Linux (glibc and musl, x86_64 and aarch64), macOS and
Windows, and for the free-threaded 3.14t and 3.15t, on which bsonic runs without the GIL. Treat
free-threaded Python as beta: the test suite passes on it, but it has seen less use, and
uvloop's event loop crashed once on 3.15t as it closed ([issue #65](https://github.com/kalaspuff/bsonic/issues/65)). bsonic is
alpha (0.x): minor versions may change the API, and the [changelog](../../CHANGELOG.md) says how.
What this release does not do yet is listed in the [documentation's index](../index.md#what-010-does-not-do).

## Connect

```python
import asyncio

import bsonic


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017", app_name="billing") as client:
        await client.ping()
        print(await client.list_database_names())


asyncio.run(main())
```

* One `Client` per process, shared by every task: it holds the connection pool (100
  connections per server by default). Create it after any `fork()`; a forked child must create
  its own.
* The connection string says what MongoDB's format defines (hosts, `replicaSet`, TLS,
  credentials, `mongodb+srv://` hosts). Keyword arguments override it: see the
  [configuration reference](../reference/configuration.md).
* Keyword arguments are checked when the client is created, the connection string's scheme
  too; the connection string itself is parsed at first use (`await client.connect()` or the first
  operation), which raises `ConfigurationError` for a bad host, port, option or credentials.
  Servers are contacted in the background once the client is used; an operation waits up to
  `server_selection_timeout` (30 s) for a suitable server, then raises `ServerSelectionError`.
* `async with` closes the client at the end (`await client.close()` does too). A client can
  also be used without it, and from several event loops (one per thread, say).

The snippets from here on, and in the other guides, show the body of such an async function: put
them in `main()` above, or paste them into `python -m asyncio`, whose prompt takes `await` (at
the top of a script, `await` is a `SyntaxError`).

## The server's version

bsonic supports MongoDB 7.0 and later. `await client.server_version()` says which version a
client talks to, for code that depends on it: a `ServerVersion`, which compares with tuples.

```python
version = await client.server_version()  # ServerVersion(major=8, minor=0, patch=4); str(): "8.0.4"
if version >= (8, 0):
    ...
```

It is the version of the primary (or, during an election, of another member), or of the
`mongos` of a sharded cluster. The first call asks the server and the client keeps the answer,
so a client created before an upgrade reports the old version until it is created again.

## Databases and collections

```python
users = client["app"]["users"]            # or client.database("app").collection("users")
await users.insert_one({"email": "ada@example.com", "name": "Ada"})
ada = await users.find_one({"email": "ada@example.com"})
```

Databases and collections are created by MongoDB when something is written to them; creating
the objects sends nothing. Documents are plain dicts; [BSON types](../reference/bson-types.md)
says how each BSON type reads and stores. Datetimes must be aware (`datetime.now(UTC)`): BSON
stores UTC, and bsonic refuses naive ones rather than guess their time zone.

## Models

```python
from datetime import datetime

from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(min_length=1)
    created_at: Attr[datetime] = bsonic.created_at()


async with bsonic.Client("mongodb://localhost:27017/app") as client:
    ada = await User.create(client, email="ada@example.com", name="Ada")
    ada.name = "Ada Lovelace"
    await ada.save()
    found = await User.find(client, User.name == "Ada Lovelace").first()
```

A model's collection is in the database of the connection string (`/app`) or of
`Client(default_database="app")`, unless its class names one (`database="app"`). Its fields are checked when they are set, and documents that do
not fit are refused when they are read.

## Next

* [Modeling](modeling.md): fields and their types, validation, embedded documents, polymorphic
  models.
* [Pydantic models](pydantic.md): pydantic models that bsonic stores, with the same repositories.
* [Queries and updates](queries.md) and [Reading and writing models](repositories.md):
  conditions, update actions, repositories.
* [Aggregations of models](aggregation.md): typed pipelines and their result models.
* [Reading and writing documents](reading-and-writing.md): collections of dicts: queries,
  cursors, updates, indexes, and how to keep values from user input from being read as
  operators.
* [Transactions and sessions](transactions-and-sessions.md): writes that apply together, and
  reads that see a session's own writes.
* [Change streams](change-streams.md): the changes to a collection, a database or a deployment
  as they happen.
* [Read preference, read concern and write concern](read-preference-and-concerns.md): which
  members serve reads, what reads see, and how many members acknowledge a write.
* [Errors and retries](errors-and-retries.md): what fails, how, and what to do about it.
* [Observability](observability.md): events, logging and metrics.
* [Testing](testing.md): `bsonic.testing.memory_client()`, an in-memory MongoDB for tests, and
  failures it simulates.
* [Examples](../../examples/README.md): runnable programs.
