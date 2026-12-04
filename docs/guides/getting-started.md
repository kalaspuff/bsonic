# Getting started

bsonic is a typed, async MongoDB ORM for Python with a Rust core. This release has the client,
databases, collections and cursors, and typed models that repositories read and write.

## Install

```sh
pip install bsonic        # or: uv add bsonic
```

Wheels need no other package: no pymongo, no driver to install. Python 3.12 or newer, and
MongoDB 7.0 and later: bsonic is tested on 7.0, 8.0 and 9.0.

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
* Settings are checked when the client is created. Servers are contacted in the background
  once the client is used; an operation waits up to `server_selection_timeout` (30 s) for a
  suitable server, then raises `ServerSelectionError`.
* `async with` closes the client at the end (`await client.close()` does too). A client can
  also be used without it, and from several event loops (one per thread, say).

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
* [Queries and updates](queries.md) and [Reading and writing models](repositories.md):
  conditions, update actions, repositories.
* [Reading and writing documents](reading-and-writing.md): collections of dicts: queries,
  cursors, updates, indexes, and how to keep values from user input from being read as
  operators.
* [Errors and retries](errors-and-retries.md): what fails, how, and what to do about it.
* [Observability](observability.md): events, logging and metrics.
* [Examples](../../examples/README.md): runnable programs.
