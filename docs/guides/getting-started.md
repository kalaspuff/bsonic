# Getting started

bsonic is a typed, async MongoDB client for Python with a Rust core. This release has the
client, databases, collections and cursors; typed models come next.

## Install

```sh
pip install bsonic        # or: uv add bsonic
```

Wheels need no other package: no pymongo, no driver to install. Python 3.12 or newer.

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

## Next

* [Reading and writing](reading-and-writing.md): queries, cursors, updates, indexes, and how to
  keep values from user input from being read as operators.
* [Errors and retries](errors-and-retries.md): what fails, how, and what to do about it.
* [Observability](observability.md): events, logging and metrics.
* [Examples](../../examples/README.md): runnable programs.
