# Getting started

bsonic is a typed, async MongoDB ODM for Python with a Rust core. This release has the client,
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
alpha (0.x): minor versions may change the API, and the [changelog](https://github.com/kalaspuff/bsonic/blob/main/CHANGELOG.md) says how.
What this release does not do yet is listed in the documentation's index (`bsonic guide index#what-bsonic-does-not-do-yet`).

## Connect

<!-- check: script -->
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
  configuration reference (`bsonic guide configuration`).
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

<!-- check -->
```python
version = await client.server_version()  # ServerVersion(major=8, minor=0, patch=4); str(): "8.0.4"
if version >= (8, 0):
    ...
```

It is the version of the primary (or, during an election, of another member), or of the
`mongos` of a sharded cluster. The first call asks the server and the client keeps the answer,
so a client created before an upgrade reports the old version until it is created again.

## Databases and collections

<!-- check -->
```python
users = client["app"]["users"]  # or client.database("app").collection("users")
await users.insert_one({"email": "ada@example.com", "name": "Ada"})
document = await users.find_one({"email": "ada@example.com"})
```

Databases and collections are created by MongoDB when something is written to them; creating
the objects sends nothing. Documents are plain dicts; BSON types (`bsonic guide bson-types`)
says how each BSON type reads and stores. Datetimes must be aware (`datetime.now(UTC)`): BSON
stores UTC, and bsonic refuses naive ones rather than guess their time zone.

## Models

<!-- check -->
```python
from datetime import datetime

from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(min_length=1)
    created_at: Attr[datetime] = bsonic.created_at()


async with bsonic.Client("mongodb://localhost:27017/app") as app:
    ada = await User.create(app, email="ada@example.com", name="Ada")
    ada.name = "Ada Lovelace"
    await ada.save()
    found = await User.find(app, User.name == "Ada Lovelace").first()
```

A model's collection is in the database of the connection string (`/app`) or of
`Client(default_database="app")`, unless its class names one (`database="app"`). Its fields are checked when they are set, and documents that do
not fit are refused when they are read.

## Without passing the client

Every model call above takes the client first. It is optional: a call without one uses the
client of the innermost `bsonic.use(client)` block of the current context, else the
process-wide default that `bsonic.set_default_client(client)` sets:

<!-- check -->
```python
with bsonic.use(client):  # this block, and the tasks created in it
    ada = await User.create(email="ada@example.com", name="Ada")
    same = await User.get(ada.id)  # User | None, as User.get(client, ada.id)
    found = await User.find(User.name == "Ada").first()
    await User(email="bo@example.com", name="Bo").create()

bsonic.set_default_client(client)  # everywhere else in the process
bsonic.set_default_client(None)  # clears it
```

* A client (or a session) passed explicitly always wins over a `use()` block, and a block over
  the process-wide default. Without any of them, the call raises `TypeError` before any I/O.
* Blocks nest (the innermost wins), and concurrent tasks do not see each other's. A thread sees
  a block only when it runs in a copy of the context: `asyncio.to_thread` copies it, and so does
  `threading.Thread` on free-threaded Python 3.14+ (`sys.flags.thread_inherit_context`).
* Instances read or written without a client are bound to the client that did it, like any
  other: their `save()`, `update()` and `delete()` go there, also after the block. A new
  instance that nothing read or wrote writes through the current client
  (`await User(...).save()`).
* `bsonic.current_client()` returns the client a call without one would use, for what is not a
  model call: `async with bsonic.current_client().transaction() as tx: ...`.
* `use()` takes a client, not a session: in a transaction's function, pass the session to each
  call (`await User.get(session, user_id)`); a call without one is not in the transaction.
* Applications with several clients keep passing them, and so do repository subclasses
  (`UserRepository(client)`).

### Web applications

A `bsonic.use(client)` block in a web framework's lifespan does not reach request handlers: ASGI
servers such as Uvicorn run the lifespan in a task of its own, and requests in other tasks, which
never see the lifespan's context. Set the process-wide default there instead, and clear it before
the client closes:

```python
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with bsonic.Client(settings.mongodb_uri) as client:
        bsonic.set_default_client(client)
        try:
            yield
        finally:
            bsonic.set_default_client(None)
```

Or wrap each request in `use()` with a middleware, for example to pick a client per request:

```python
class DefaultClient:
    def __init__(self, app: ASGIApp, client: bsonic.Client) -> None:
        self.app, self.client = app, client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with bsonic.use(self.client):
            await self.app(scope, receive, send)
```

Set the default in each worker process, after any `fork()`, as the client itself is created
there. In tests, wrap each test in `with bsonic.use(memory_client):`, in a fixture that yields
inside the block (a default client per test (`bsonic guide testing#a-default-client-per-test`)): tests stay
apart, while the process-wide default would be shared by every test of the process.

## Next

* Modeling (`bsonic guide modeling`): fields and their types, validation, embedded documents, polymorphic
  models.
* Pydantic models (`bsonic guide pydantic`): pydantic models that bsonic stores, with the same repositories.
* Queries and updates (`bsonic guide queries`) and Reading and writing models (`bsonic guide repositories`):
  conditions, update actions, repositories.
* Aggregations of models (`bsonic guide aggregation`): typed pipelines and their result models.
* Reading and writing documents (`bsonic guide reading-and-writing`): collections of dicts: queries,
  cursors, updates, indexes, and how to keep values from user input from being read as
  operators.
* Transactions and sessions (`bsonic guide transactions-and-sessions`): writes that apply together, and
  reads that see a session's own writes.
* Change streams (`bsonic guide change-streams`): the changes to a collection, a database or a deployment
  as they happen.
* Read preference, read concern and write concern (`bsonic guide read-preference-and-concerns`): which
  members serve reads, what reads see, and how many members acknowledge a write.
* Errors and retries (`bsonic guide errors-and-retries`): what fails, how, and what to do about it.
* Observability (`bsonic guide observability`): events, logging and metrics.
* Testing (`bsonic guide testing`): `bsonic.testing.memory_client()`, an in-memory MongoDB for tests, and
  failures it simulates.
* [Examples](https://github.com/kalaspuff/bsonic/blob/main/examples/README.md): runnable programs.
