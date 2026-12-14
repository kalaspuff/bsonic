# Testing

## The pytest plugin

bsonic ships an opt-in pytest plugin, `bsonic.testing.pytest`: a client for each test, in
memory or on a server, with the indexes of your models ensured, and every model call in the test
using it. Enable it in the `conftest.py` at the root of your tests (or give `-p
bsonic.testing.pytest` to pytest):

<!-- check: alone -->
```python
# conftest.py
pytest_plugins = ["bsonic.testing.pytest"]
```

and configure it in `pyproject.toml` (or `pytest.ini`):

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"                      # pytest-asyncio: see "Async tests" below
asyncio_default_fixture_loop_scope = "function"  # without it pytest-asyncio warns on every run
bsonic_use = true                          # run every test inside bsonic.use(its client)
bsonic_index_modules = ["myapp.models"]    # ensure the indexes of these models for each test
```

```python
# test_signup.py: no fixtures of your own, no client in sight
import pytest

import bsonic
from myapp.models import User
from myapp.signup import sign_up


async def test_signup_refuses_a_taken_email() -> None:
    await sign_up("ada@example.com", "Ada")  # calls User.create(...) without a client
    with pytest.raises(bsonic.UniqueConstraintError) as refused:
        await sign_up("ada@example.com", "Bob")
    assert refused.value.field == "email"
    assert await User.find().count() == 1  # a fresh in-memory MongoDB for each test
```

Nothing loads unless you ask for it: bsonic registers no `pytest11` entry point, and pytest is not
a dependency of the package (the plugin imports it, so enable it where pytest is installed).

| Fixture | What it is |
| --- | --- |
| `bsonic_client` | A new client for each test, closed after it: an in-memory MongoDB of its own (below), or a database of its own on a server |
| `bsonic_use` | The same client, with model calls that pass none using it ([`bsonic.use()`](repositories.md#without-passing-the-client)); `bsonic_use = true` makes every test request it |
| `bsonic_store` | The test's in-memory MongoDB (`bsonic.testing.MemoryStore`), for clients that share it; the test is skipped when the tests run on a server |
| `bsonic_client_options` | The keyword arguments of the client (`timeout`, `unsaved_refs`, `collection_prefix`, ...; leave `default_database` out, below), empty unless you override the fixture |

Annotate the fixtures a test takes (`bsonic_client: bsonic.Client`, `bsonic_use: bsonic.Client`,
`bsonic_store: bsonic.testing.MemoryStore`): pytest passes them by name, so a type checker knows
their types only from the annotation, and pyright's strict mode refuses an unknown parameter. What a
test wrote is in the test's own database (on a server, one named `bsonic_test_...`: never
`client["test"]`), which the client's collections are in:

<!-- check-setup
from bsonic import Attr


class Member(bsonic.Model, collection="members"):
    email: Attr[str]
-->
<!-- check: alone -->
```python
async def test_signup_stores_the_email(bsonic_client: bsonic.Client) -> None:
    await Member.create(bsonic_client, email="ada@example.com")
    stored = await bsonic_client.collection("members").find_one({"email": "ada@example.com"})
    assert stored is not None  # the document as stored, without the model
```

The plugin's options:

| Option | Where | What it does |
| --- | --- | --- |
| `bsonic_use` | configuration, or `--bsonic-use` | Run every test inside `bsonic.use(client)` |
| `bsonic_index_modules` | configuration | Ensure the indexes of the models these modules (and their submodules) define for each test's client, one module on each line in a `pytest.ini`: the plugin imports them, and refuses a name that cannot be imported or a module that defines no models; `*` takes every declared model. Without it no indexes are created |
| `bsonic_server_version` | configuration, or `--bsonic-server-version` | The MongoDB release the in-memory MongoDB answers as: `7.0` or `8.0` (the default) |
| `bsonic_topology` | configuration, or `--bsonic-topology` | `replica_set` (the default) or `standalone` |
| `--bsonic-uri` | command line, or the `BSONIC_TEST_URI` environment variable | Run against this MongoDB server instead of in memory |

The command line wins over the configuration. Override `bsonic_client_options` in a module or a
`conftest.py` to give the client options:

<!-- check-setup
import pytest
-->
<!-- check: alone -->
```python
@pytest.fixture
def bsonic_client_options():
    return {"timeout": 5, "collection_prefix": "t_"}
```

The client's default database keeps tests apart whatever runs them: on a server it is the test's
own (`bsonic_test_<test name>_<8 hex digits>`), or with `bsonic_index_modules` the worker's own
(`bsonic_test_<worker>_<8 hex digits>`), which each test finds as new ([below](#running-against-a-server)). Models that name another database with `database=`
are not isolated; leave it to the client. So is a `default_database` that `bsonic_client_options`
gives: every test uses that database as it is and the plugin never drops it, so tests that run
against a server share (and leave behind) its data, and parallel ones meet each other's. Leave
`default_database` out of the options, except for in-memory runs, where each test has a deployment
of its own anyway.

### Indexes

A model's indexes (`field(unique=True)`, `bsonic.Index(...)`) exist only once
`client.ensure_indexes()` created them, and tests of unique constraints need them.
`bsonic_index_modules` makes the fixture do that before the test starts, for the models of the
modules you name (the fixture imports them, and a name that cannot be imported, or a module that
defines no models, fails the test's setup rather than ensuring nothing; in a `pytest.ini` give one
module on each line, since `bsonic_index_modules = a b` is one module named `a b`): bsonic keeps a registry of the concrete models that have been defined
(`bsonic.declared_models()`), which `client.ensure_indexes()` takes when you give it no models
(`module=` limits it). Your application needs no calls "to make sure the collection exists", and
a collection's indexes are never created lazily, one model at a time. In a test that defines its
own models, name them: `await client.ensure_indexes(Local)`. The registry leaves out models
defined inside functions, which would otherwise take part in every later `ensure_indexes()`.

On the in-memory MongoDB ensuring the indexes of about twenty models takes a few milliseconds.

A test of a unique constraint whose model's indexes were not ensured fails with `DID NOT RAISE
UniqueConstraintError`, since nothing refuses the duplicate: the plugin then adds a `bsonic`
section to the failure that says what it ensured (nothing, when `bsonic_index_modules` is not set,
or the models of the modules it names) and what to change.

### Running against a server

Give the plugin a connection string and the same tests run on a real MongoDB, which catches what
the [in-memory MongoDB](#the-in-memory-mongodb) does not reproduce:

```sh
BSONIC_TEST_URI=mongodb://localhost:27017 pytest
pytest --bsonic-uri mongodb://localhost:27017 tests/integration
```

Each test finds its database as a new one would be, so a server needs no cleaning between tests,
and tests that run in parallel (below) do not meet. Without `bsonic_index_modules`, each test has a
database of its own, dropped after it. With it, each pytest-xdist worker (or the one process) has a
database of its own, `bsonic_test_<worker>_...`, where the models' collections and indexes are made
once, and which is dropped as the run ends: after each test the plugin empties those collections,
drops the ones the test made, and makes again a collection the test dropped or changed (an index
dropped or added, other options), so the next test sees the declared collections, empty, with their
indexes, and nothing an earlier test wrote. That costs a few commands of each collection after each
test (about 4 ms for 40 collections with 4 indexes each, on a local replica set), where making
every index in a new database for each test took about 0.5 s and made each member of a replica set
grow past 2 GiB within a hundred tests.
A test that drops or changes a declared collection makes the next one wait while it is made again.
Models that name another database (`database=`) are not isolated either way.

A replica set keeps what a dropped collection held for its history window (5 minutes by default),
so a suite that drops many collections grows its members for a while. On a deployment that only
runs tests, set the window to zero on each member:

```sh
mongod --replSet rs0 --setParameter minSnapshotHistoryWindowInSeconds=0 ...
```

or, on a running member, `db.adminCommand({setParameter: 1, minSnapshotHistoryWindowInSeconds: 0})`.
A read of an earlier point in time (`atClusterTime`) may then be refused with `SnapshotTooOld`.

`bsonic_server_version` and `bsonic_topology` mean nothing on a server. Mark tests that need what
the in-memory MongoDB refuses:

<!-- check-setup
import pytest
-->
<!-- check: alone -->
```python
@pytest.mark.bsonic_server("uses $facet")
async def test_dashboard_facets(bsonic_use: bsonic.Client) -> None: ...
```

They are skipped unless a connection string is given. The other way round, a test of what only
the in-memory MongoDB does (its refusal of `$near`, `inject_fault()`) takes the `bsonic_store`
fixture, which skips it on a server, as there is no store there; without it such a test fails on
a server (`DID NOT RAISE`).

### Async tests, and parallel runs

The fixtures are plain, synchronous ones. They create the client when the test starts, run the
asynchronous setup (ensuring indexes) and teardown (closing the client, putting the database back) on
an event loop of their own, and leave the event loop of your tests alone: a `Client` works from
any loop. So they work the same with any way of running async tests, and a fixture of yours that
needs the client requests `bsonic_client` or `bsonic_use`:

- **pytest-asyncio**, in `auto` mode (`asyncio_mode = "auto"`) or `strict` mode (mark tests
  `@pytest.mark.asyncio`, and write async fixtures with `@pytest_asyncio.fixture`). The
  `bsonic_use` scope reaches the test, and fixtures that request it.
- **anyio**, with `@pytest.mark.anyio` tests and an `anyio_backend` of `"asyncio"`; the scope of
  `bsonic.use()` reaches the tests there too.
- **pytest-xdist** (`pytest -n auto`): each worker is a process of its own, so every test has its
  own in-memory MongoDB, or a database on a shared server that no other worker uses.
- No async plugin at all, for tests that call `asyncio.run()` themselves (`bsonic_client` is a
  client; `bsonic_use` sets the scope in the thread of the fixture, which a new event loop
  started by the test copies as asyncio does).

bsonic's own tests run the plugin on Python 3.15 with pytest 9.2, pytest-asyncio 1.5 (auto and
strict), anyio 4.16 and pytest-xdist 3.8; by hand it also ran on pytest 8.2, 8.4 and 9.0,
pytest-asyncio 0.24, 1.2 and 1.3, anyio 4.6 and 4.12, and pytest-xdist 3.6. The Trio backend of
anyio is not supported: bsonic runs on asyncio.

## The in-memory MongoDB

`bsonic.testing.memory_client()` returns a `Client` whose deployment runs in the process: an
in-memory MongoDB on bsonic's Rust query engine. It answers what bsonic sends as a MongoDB 7.0 or
8.0 server answers it: the same documents, in the same order and with their fields in the same
order, and the same error codes and messages. Tests need no server, network or Docker, and each gets a deployment of its
own in a fraction of a millisecond.

The plugin above is the way to use it in a test suite. To write the fixtures yourself (or to
see what the plugin does), this is what one test needs:

<!-- check-setup
import bsonic
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]


class Order(bsonic.Model, collection="orders"):
    total: Attr[int] = field(default=0)
-->
<!-- check: script -->
```python
import pytest

import bsonic
from bsonic import testing


@pytest.fixture
async def client():
    async with testing.memory_client() as client:
        await client.ensure_indexes(User, Order)
        yield client


async def test_signup_refuses_a_taken_email(client: bsonic.Client) -> None:
    users = client.model(User)
    await users.create(User(email="ada@example.com", name="Ada"))
    with pytest.raises(bsonic.UniqueConstraintError) as refused:
        await users.create(User(email="ada@example.com", name="Bob"))
    assert refused.value.field == "email"
```

Configure pytest with `asyncio_mode = "auto"` (pytest-asyncio) for async tests.

`memory_client(server_version="7.0")` answers as MongoDB 7.0 (the default is 8.0), and
`memory_client(topology="standalone")` as a standalone server, which has no transactions,
snapshot reads or retryable writes (the default is a replica set of one member). Every other
`Client` option applies: `app_name`, `timeout`, `retry_reads` and `retry_writes`, concerns,
telemetry, `collection_prefix`; hooks registered with `client.on()` see its events. Models whose
class names no database go to `"test"` (`default_database=`).

Each memory client has a deployment of its own unless clients share one: a
`bsonic.testing.MemoryStore`, given as `store=` (to `memory_client()` or to `bsonic.Client`),
for example between the application under test and the test's assertions. `store.reset()` drops
every database. A store belongs to the process that created it: a child forked after that raises
`ShutdownError` when it uses it, and creates its own.

<!-- check-setup
import pytest

from bsonic import testing
-->
<!-- check: script -->
```python
@pytest.fixture(scope="session")
def store() -> testing.MemoryStore:
    return testing.MemoryStore(server_version="8.0")


@pytest.fixture
async def client(store: testing.MemoryStore):
    store.reset()
    async with testing.memory_client(store=store) as client:
        yield client
```

### A default client per test

Code that calls models without a client (`await User.get(user_id)`) gets one from
`bsonic.use(client)` ([without passing the client](repositories.md#without-passing-the-client)).
A fixture that wraps each test in a block keeps the tests apart: the block is a context variable,
so each test, and the tasks it creates, sees only its own client.

<!-- check-setup
import pytest

import bsonic
from bsonic import Attr, field, testing


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]


class Order(bsonic.Model, collection="orders"):
    total: Attr[int] = field(default=0)


async def sign_up(email: str, name: str) -> None:
    await User.create(email=email, name=name)
-->
<!-- check: script -->
```python
@pytest.fixture
async def client():
    async with testing.memory_client() as client:
        await client.ensure_indexes(User, Order)
        with bsonic.use(client):
            yield client


async def test_signup(client: bsonic.Client) -> None:
    await sign_up("ada@example.com", "Ada")  # calls User.create(...) without a client
    assert await User.find(User.email == "ada@example.com").exists()
```

pytest-asyncio runs a test in the context its fixtures set up, sync and async fixtures alike.
Prefer `use()` to `bsonic.set_default_client()` in tests: the process-wide default outlives the
test unless a fixture clears it, and every test of the process shares it.

## What it covers

What bsonic sends, the way a server answers it:

- **Documents**: `insert_one` and `insert_many` (ordered or not), `find` with filters, sorts,
  projections, `skip`, `limit`, `batch_size`, hints and `max_time` (which, as the client's
  `timeout`, stops the engine's work on a filter: `MaxTimeMSExpired`, 50), cursors read batch by batch,
  `find_one`, `update_one` and `update_many` with every update operator but `$bit`, array
  filters and pipelines (`$set`, `$project`, `$unset`, `$replaceWith`), `replace_one`, upserts, `delete_one` and `delete_many`, `find_one_and_update`,
  `find_one_and_replace` and `find_one_and_delete`, `count_documents`, `distinct` (a hint from
  8.0, as 7.0 has none), and aggregation pipelines. The query engine and its parity with MongoDB are described in
  [Parity of the query engine](../parity/README.md): query operators (`$expr` included), update
  operators, projections, aggregation expressions and the stages `$match`, `$sort`, `$skip`,
  `$limit`, `$project`, `$unset`, `$set`, `$addFields`, `$replaceRoot`, `$replaceWith`,
  `$unwind`, `$group`, `$count` and `$lookup`, and the `let` variables of `aggregate()`, each
  evaluated once before any document is read and read as `$$name` by every stage.
- **Models**: everything repositories and instances do (`create`, `get`, `find` and its
  queries and keyset pages, `save` of what changed, `update`, `put`, `delete`,
  `get_or_create`, version checks), of `bsonic.Model` and [`bsonic.PydanticModel`](pydantic.md)
  alike, since they send the commands above, and every stage and accumulator of
  [aggregations of models](aggregation.md), their `let()` variables included (but their
  collations).
- **Batches**: `batch_create()`, `batch_put()`, `batch_delete()` and `client.batch_writer()`,
  as one `bulkWrite` command as MongoDB 8.0 (an outcome for each write, ordered or not), and as
  a request per write as 7.0, which has no `bulkWrite`; a batch of inserts alone goes as `insert`
  commands on both.
- **Indexes**: `ensure_indexes()` and `create_indexes()` with unique, compound, partial,
  sparse, hashed, hidden and TTL indexes; the duplicate key errors of unique indexes
  (`DuplicateKeyError`, `UniqueConstraintError`) as the driver reports a server's, with the
  index's name, and its key pattern and the key for updates, replacements and
  `find_one_and_*()`; the server's refusals of conflicting indexes (codes 85 and 86); `collMod`
  of an index; text and 2dsphere indexes, listed as a server lists them, with the server's
  refusals of the documents they cannot hold (a language override that is no language MongoDB
  knows; a value at a 2dsphere key that is no GeoJSON geometry or legacy pair, or out of bounds)
  and of a second text index.
- **Places**: `within()`, `within_distance()` and `intersects()` (`$geoWithin` of a `$geometry`
  polygon or multipolygon or of a `$centerSphere`, and `$geoIntersects` of a polygon or
  multipolygon) on stored points: GeoJSON points and multipoints, and legacy pairs, with or
  without a 2dsphere index, their edges great circles as on a server
  ([ADR 0048](../adr/0048-text-and-geospatial-indexes-on-models.md)). A point within a centimeter
  of the region's boundary, whose side only S2's exact arithmetic tells, is refused rather than
  guessed. A polygon the server refuses (a ring that crosses itself or has a vertex twice, a hole
  outside its polygon) fails with the server's `CommandError` (code 2, the same message), and a
  vertex repeated in a row counts once, as on a server.
- **Views and time series collections** that models declare (`view_on=`, `timeseries=`) and
  `ensure_indexes()` creates: a view reads its source (a collection or another view) through its
  pipeline for finds, counts, distincts, aggregations and `$lookup`, and refuses writes and
  index commands with a server's codes; a time series collection keeps its options, lists them as
  a server does, creates the index of its meta and time fields, and refuses the writes a server
  refuses on one, in transactions too. `create` and `collMod` check their options as a server
  does (a view's pipeline that writes or leads back to itself, a finer granularity).
- **Sessions and transactions**: snapshot isolation, write conflicts (`WriteConflict`, labelled
  `TransientTransactionError`, which `run_transaction` retries), writes outside a transaction
  that wait for the transaction holding their document, as MongoDB's do, and transactions that
  run past the store's `transaction_lifetime` (60 s, as MongoDB's default), which it aborts; an
  operation that fails aborts its transaction, whose later operations and commit fail with
  `NoSuchTransaction` (251), while a fault fails only the operation, as a server's fail point
  does (but for the first of a transaction, which then never starts); snapshot reads; retryable
  reads and writes, which retry after the faults below as the driver does; causally consistent
  sessions.
- **Change streams**: `watch()` of a collection, a database or the deployment, as a replica set of
  its release (7.0 or 8.0) answers it: the events of every write, in transactions too, in the
  server's order and shapes and with its cluster times, full documents and pre- and post-images,
  pipelines, expanded events (`show_expanded_events=True`: the creations, indexes and `collMod`s of
  collections, views and time series collections, with `collectionUUID`), resuming and the server's
  errors, checked against both releases ([ADR
  0057](../adr/0057-change-streams-in-the-in-memory-mongodb.md)). A store created with
  `topology="standalone"` refuses them as a standalone server does.
- **What a server refuses**: collection names that start with `.` (73), writes to `system.*`
  collections, to names with a `.system.` part and to namespaces longer than 255 bytes (73, 2
  and 73), the creation of a
  `system.buckets.*` collection by a write on 8.0 (20), what a transaction may not touch
  (`system.profile` and `system.views`, 263; writes to `system.*`, 50791; 7.0's codes for
  `system.views`), the commands a transaction does not run (`drop`, `collMod`, `count`,
  `listCollections`, `explain`, `ping` and the like, 263), the aggregation stages it does not
  run (`$out`, `$merge`, `$collStats`, `$currentOp` and the like, 263, which aborts it), the
  creation in a transaction of a view or a time series collection (263) and of indexes on a
  collection it did not create or that holds documents (263), a write concern of a command in
  a transaction (72), `create` and `createIndexes` in a transaction whose read concern is not
  `"local"` (72, which aborts it: bsonic's default, `"snapshot"`, refuses them), the read
  concerns `linearizable` and `snapshot` on a standalone topology (123), documents to insert
  nested deeper than the 200 levels a server parses (the whole command, 15) or with elements
  deeper than the 180 levels it stores (a write error, 15), and results of an aggregation or a
  pipeline update nested deeper than the 200 levels a server returns (15; what a stage builds
  past 500 levels is refused before the next stage reads it), results of an aggregation larger
  than the 16 MiB and 16 KiB a server returns (10334, naming the first element), what a server
  holds in memory for one stage (100 MiB): a `$sort` or a `$group` with `allow_disk_use=False`
  (292), the array of a `$push` or the set of an `$addToSet` (146), and the matches of a
  `$lookup` (4568; 146 where MongoDB 8.0's slot-based engine runs it), each with the error class
  of a server's refusal.
- **Write concerns**: as a replica set of one member answers them (`w` above 1 is applied, then
  reported as `UnsatisfiableWriteConcern`; an unknown tag as `UnknownReplWriteConcern`), or as a
  standalone server refuses them.
- **Commands** through `database.command()`: `ping`, `hello`, `buildInfo`, `count`, `distinct`, `create`
  (of a collection that keeps change stream images, `changeStreamPreAndPostImages`, of a view,
  `viewOn` and `pipeline`, of a time series collection, `timeseries` and `expireAfterSeconds`, or
  of none), `drop`, `dropDatabase`, `listCollections`, `listDatabases`, `listIndexes`, `collMod`
  (of `changeStreamPreAndPostImages`, of a view's `viewOn` and `pipeline`, of a time series
  collection's `expireAfterSeconds`, granularity and bucket span, and of an index by `name` or
  `keyPattern`: its `hidden` and `expireAfterSeconds`), `createIndexes`, `dbStats`, `killCursors`, `endSessions` and `configureFailPoint` with
  MongoDB's `failCommand` fail point. An unknown command fails with `CommandNotFound` (59), as on
  a server.
- **Telemetry**: events, spans, metrics, `bsonic.collect()` and middleware see its operations as
  they see a server's.

## What it refuses

What it does not implement, it refuses with `bsonic.UnsupportedFeatureError` (also a
`NotImplementedError`), whose message names the operator, stage, option or command. It never
answers with a guess.

- Collations other than the simple one in queries, updates and pipelines; unique indexes with
  one, TTL indexes with one and a partial filter, and hints of indexes with one. Other indexes may
  have one, since no query uses it. A server compares strings with ICU 57.1, whose ordering of
  about 100 locales the engine would have to reproduce exactly; [ADR
  0025](../adr/0025-in-memory-collations.md) says why it refuses them instead.
- The `$bit` update operator, positional (`$`) updates and projections, and sorts by `$meta`.
- A hint of `{"$natural": -1}` in a read of a view (a server reads the view's source backwards).
- The query operators `$where`, `$text` (`bsonic.text_search()`: stemming and stop words in 15
  languages), `$jsonSchema`, `$sampleRate` and the bitwise ones; `$near` and `$nearSphere`
  (`near()`, whose order by distance every command would have to follow); `$geoWithin` and
  `$geoIntersects` of stored lines and polygons, of polygons larger than a hemisphere, and the
  legacy `$box`, `$polygon` and `$center`; `2d` and wildcard indexes, and hints of text and
  2dsphere indexes. A server also refuses stored polygons whose edges cross, which the in-memory
  MongoDB stores. Unique, TTL and collated text and 2dsphere indexes are refused.
- Stages other than those [above](#what-it-covers): among them `$facet`, `$bucket`,
  `$bucketAuto`, `$sortByCount`, `$sample`, `$out`, `$merge`, `$unionWith`, `$graphLookup`,
  `$geoNear`, `$setWindowFields`, `$densify`, `$fill`, `$redact`, `$search` and
  `$vectorSearch`; and `$lookup` with a `pipeline` (and so with `let`), without `from`, or from
  another database.
- Accumulators other than `$sum`, `$avg`, `$min`, `$max`, `$first`, `$last`, `$push`,
  `$addToSet` and `$mergeObjects`: `$count`, `$firstN`, `$lastN`, `$minN`, `$maxN`, `$top`,
  `$topN`, `$bottom`, `$bottomN`, `$median`, `$percentile`, `$stdDevPop`, `$stdDevSamp` and
  `$accumulator`.
- Expression operators, in pipelines and in `$expr` filters alike: every date operator
  (`$year`, `$dateToString`, `$dateAdd`, ...); type conversions (`$convert`, `$toString`,
  `$toDate`, `$toInt`, ...); `$round`, `$trunc`, `$pow`, `$sqrt`, `$exp`, `$ln`, `$log` and the
  trigonometric ones; the string operators `$split`, `$substr`, `$substrBytes`, `$substrCP`,
  `$trim`, `$ltrim`, `$rtrim`, `$regexMatch`, `$regexFind`, `$regexFindAll`, `$replaceOne`,
  `$replaceAll`, `$indexOfBytes`, `$indexOfCP` and `$strcasecmp`; the set operators (`$setUnion`,
  `$setIntersection`, ...); and `$arrayToObject`, `$zip`, `$range`, `$reduce`, `$sortArray`,
  `$indexOfArray`, `$getField`, `$setField`, `$rand` and `$function`.
- Regular expressions that use what PCRE has and the engine does not: `\C`, `\G`, `\K`,
  `\X`, recursion, subroutine calls, conditional groups, backtracking control verbs, branch
  reset groups, the inline options `(?n)`, `(?U)`, `(?J)` and `(?xx)`, and more than about 60
  nested groups; a match that takes more than 10 million backtracking steps, which depends on
  the text matched as well as the pattern; and patterns past what the engine lets compiled
  patterns take at once (512 MiB, each automaton a pattern compiles to counted as 16 KiB,
  256 KiB, 4 MiB or 64 MiB by its size, and a lookaround, atomic group or backreference other
  than the `$` that ends a pattern, and then each `|`, adding two: an `$in` or `$or` of many
  large patterns).
- Values larger than the engine keeps in memory: `$concatArrays` of arrays that take more than 64
  MiB as a server counts them (about 16 bytes an element, and what its strings, binary data,
  documents and other values hold; a server takes up to 2 GiB), and, in MongoDB 8.0's slot-based
  engine (a leading `$group`), `$concat` of strings longer than 64 MiB, which servers make of any
  length. (`$concat` of 16 MiB or more in the classic engine is refused with a server's `16493`.)
  Expressions that keep more than 256 MiB of values to build one document, counted as the engine
  holds them (64 bytes a value, and what its strings and other data hold; an array of small values
  reaches it before `$concatArrays` reaches its 64 MiB as a server counts them): what array and
  object literals and `$map` hold, and what a stage keeps of each expression (the fields of a
  `$project` or `$set`, every field and array element of one document together; a new root; an
  accumulator's argument), so `$map`, literals and `$let` variables that repeat a value add up.
  What an expression only reads (`$filter`, `$size`, comparisons) is not counted. And `$unwind` of
  an array whose copies of the rest of the document take more than 256 MiB together (the elements
  after the first times what the other fields take). Servers stream what stages make and take
  intermediate documents of any size; the in-memory MongoDB makes them at once.
- Commands that hold more than 1 GiB of documents at once: the results of a find or an
  aggregation before they are returned, the documents a `$sort` sorts and the groups of a `$group`
  (servers write those to disk past 100 MiB, unless `allow_disk_use=False`), counted as the engine
  holds them (a stored document its BSON, a document a stage built 64 bytes a value and what its
  data holds). A document of more than 512 MiB between two stages is refused too, and so is a
  `$lookup` with the `$unwind` after it whose copies of one document take more than 256 MiB.
  Servers return results in batches and spill large sorts and groups to disk; the in-memory
  MongoDB holds what a command makes in the test's process, and these bounds keep one command
  from taking all its memory and ending the process. The message says what was too large, never
  what the documents hold: match fewer documents, `$project` only the fields you need before a
  `$sort` or a `$group`, or page through the results with a `$limit`.
- Strings and field names that are not valid UTF-8, which only a document built from bytes
  (`bsonic.RawDocument`) can hold: a command that brings one (a document to write, an update, a
  filter, a pipeline) is refused before it runs. A server stores their bytes as they are and
  compares them byte by byte, where the engine reads strings and names as UTF-8 text.
- Through `database.command()`: the commands bsonic sends through its own methods (`find`,
  `insert`, `update`, `aggregate`, `dropIndexes`, ...), the options of `create` and `collMod`
  other than those above (`validator`, `capped`, `clusteredIndex`, `collation`, ...), and other
  commands such as `mapReduce`, `explain`, `collStats`, `dataSize`, `validate`,
  `renameCollection`, `serverStatus`, `getParameter`, `replSetGetStatus`, `currentOp`, `profile`,
  and the commands of users and roles, which a transaction refuses as a server does (263).
- Fail points other than `failCommand`, and modes other than `"off"`, `"alwaysOn"`, `{times: n}`
  and `{skip: n}`.

## Where it differs from a server

- **Time**: nothing takes time unless a fault says so (`latency=`). Reads see the latest data
  whatever their read preference and read concern: the deployment has one copy of it.
- **Cursors** close as soon as their last batch is read; a server may need one more `getMore`,
  which returns nothing. A find reads every document it returns when it is sent (up to its
  limit, as a server stops there too), where a server reads them a batch at a time: a filter that
  fails on a document of a later batch (through `$expr`) fails the find rather than a `getMore`.
  An aggregation reports such an error in the batch a server reports it in.
- **TTL indexes** delete documents only when `testing.purge_expired()` is called (below).
- **Time series collections** are stored as plain collections that keep their options: their
  documents are not bucketed (their fields keep their order), and the collection's own
  `expire_after=` (`expireAfterSeconds`) never deletes any; a TTL index whose partial filter reads
  the meta field does, when `testing.purge_expired()` is called. `list_collection_names()` lists the
  collections that MongoDB 7.0 and 8.0 list besides them (`system.buckets.<name>` and
  `system.views`, which exists from the first view or time series collection on), with options but
  no UUIDs.
- **Change streams**: resume tokens are its own (a server's means nothing to it), and it keeps what
  the writes changed from the first stream opened on the store on, the most recent 64 MiB of it: an
  older resume point fails with `ChangeStreamHistoryLost` (286), as on a server whose oplog rolled
  over ([Change streams](change-streams.md#testing)). A token of another store is read as a server
  reads another deployment's: an event's fails with `ChangeStreamFatalError` (280) at the first
  event after its cluster time, and a batch's resumes from that time on. Beyond that:
  - the `txnNumber` of a transaction's events counts the session's transactions only (1, 2, ...),
    where a server's driver also spends a number on each retryable write of the session (3, 5,
    ...);
  - `testing.purge_expired()` deletes expired documents one by one, each delete with a cluster
    time of its own, where a server's TTL monitor may delete them in batches that share one.
- **Databases**: `list_database_names()` leaves out `admin`, `config` and `local`, which a
  server lists.
- **Indexes with a collation**: `list_indexes()` shows the collation as it was given (a server
  adds the defaults of its locale), and the locale is not checked against the ones a server
  knows.
- **Partial indexes**: it accepts filters that a server refuses in a partial index (operators
  other than the equalities, comparisons, `$exists`, `$type`, `$and`, `$or` and `$in` a server
  allows there). bsonic checks the filters of indexes declared on models before it sends them.
- **Connections**: no authentication, TLS or pool; the connection string and its settings are
  not used.
- **Order of what an index finds**: a find without a sort, and the matches of a `$lookup`, come
  in the order the documents were inserted, where a server that reads them through an index (of
  `_id`, of the filter's field, of `foreignField`) may return them in the order of its keys, or of
  the values of `localField`: sort them where the order matters.
- **Sorts of a find**: a find with `allow_disk_use=False` whose sort no index gives is refused past
  100 MiB of the documents it sorts (292), as on a server, but counted as their BSON, where a server
  counts a little more of each (about 1% of a document of 1 MiB): a sort just under 100 MiB may be
  refused by a server only. Where an index could give the order, a server's planner may still
  choose to sort in memory; the in-memory MongoDB then sorts any number. A find of a view is not
  counted.
- **Documents over 16 MiB**: bsonic refuses a document, or an update document, over 16 MiB before
  it is sent, the same way on both (`DocumentTooLargeError` without a `.code`). An update that fits
  but would grow its document past the limit is refused by the deployment, with a server's code
  on both (17419, or 17420 for an upsert, before 9.0; 10334 from 9.0).

A test suite that runs against both catches what these differences hide: bsonic's own
integration tests run on a server and on the in-memory MongoDB (`BSONIC_TEST_BACKEND=memory`),
and mark the few that need a server.

## Simulating failures

`testing.inject_fault()` makes the next commands fail, wait or lose their answer:

<!-- check-setup
from bsonic import testing
-->
<!-- check: alone -->
```python
testing.inject_fault(client, commands="insert", error="not_primary")       # retried once, then succeeds
testing.inject_fault(client, commands="insert", error=10107, times=2)      # the retry fails too
testing.inject_fault(client, commands="find", collection="orders", error="internal")
testing.inject_fault(client, commands="update", close_connection=True)     # not applied, retried once
testing.inject_fault(client, commands="update", lose_response=True)        # applied, the answer lost
testing.inject_fault(client, commands="insert", write_concern_error=64)    # applied, not acknowledged
testing.inject_fault(client, commands="find", latency=0.5)                 # with Client(timeout=0.1)
testing.inject_fault(client, commands="commitTransaction", error="write_conflict")
```

A fault applies to the next `times` matching commands (`None`: until `testing.clear_faults()`),
after letting `skip` of them through. Every attempt is a command: a retryable read or write
meets the fault again on its retry while it has `times` left. `error=` takes a code, MongoDB's
name of one (`"NotWritablePrimary"`) or a short name (`"not_primary"`, `"shutdown"`, ...); the
error gets the labels MongoDB and the driver give it (`RetryableWriteError` for a retryable
write's retryable error, `TransientTransactionError` in a transaction), unless `labels=` gives
others. `lose_response=True` applies the write and loses its answer as a dropped connection does:
the client's retry is answered with the outcome of the write, which is not applied twice. Without
a retry (`retry_writes=False`, a standalone deployment), or when the retry fails too, the write
raises `WriteOutcomeUnknownError`, as against a server, and so does a write whose connection
`close_connection=True` closed twice. Use them to test how your code handles
[writes whose outcome is unknown](errors-and-retries.md#writes-whose-outcome-is-unknown).

Faults match `commands`, `database`, `collection` and `app_name` (of the client), and apply to
every client of the store. A batch of writes is one `bulkWrite` command as MongoDB 8.0, which a
fault's `database` and `collection` match when every write of the batch goes to them; a batch of
inserts alone is `insert` commands, as on 7.0. MongoDB's `failCommand` fail point works too,
through the `admin` database, as tests against a server set it:

<!-- check: alone -->
```python
await client["admin"].command({
    "configureFailPoint": "failCommand",
    "mode": {"times": 1},
    "data": {"failCommands": ["insert"], "errorCode": 91, "appName": "my-app"},
})
```

## Time to live

MongoDB's TTL monitor deletes expired documents every 60 seconds; the in-memory MongoDB deletes
them when `testing.purge_expired(client, at=datetime)` is called (now by default), and returns
how many it deleted. A document expires when the field of a TTL index holds a date (in an array,
the earliest) at least the index's `expire_after` before `at`, an aware datetime (such as
`datetime.now(UTC) + timedelta(hours=1)`; a naive one raises `ValueError`, as bsonic's fields do)
or seconds since the epoch.

## Events and costs

<!-- check-setup
from types import SimpleNamespace

from bsonic import Attr, field, testing


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]


class Order(bsonic.Model, collection="orders"):
    total: Attr[int] = field(default=0)


users = client.model(User)
user = User(email="ada@example.com", name="Ada")
user_id = bsonic.ObjectId()


async def dashboard(user_id: object) -> None:
    await users.get(user_id)


service = SimpleNamespace(dashboard=dashboard)
-->
<!-- check: alone -->
```python
with testing.capture_events(client, "operation.*") as events:
    await users.create(user)
assert [event.kind for event in events] == [bsonic.EventKind.OPERATION_SUCCEEDED]

with bsonic.collect() as usage:
    await service.dashboard(user_id)
assert usage.calls <= 3
```

## How fast

On the 4-CPU Linux VM bsonic is developed on (Apple silicon, Python 3.15, a release build of
bsonic), the medians of 2,000 calls of each, in four runs (a range where the runs differed), were:

| Operation | In memory | `mongod` 8.0 on the same machine (a replica set of one member) |
| --- | --- | --- |
| A new `memory_client()`, its first insert and its close | 229 µs | |
| `insert_one` | 64-66 µs | 314-317 µs |
| `find_one` by `_id` | 66-67 µs | 187-190 µs |
| `update_one` by `_id` | 68 µs | 391-830 µs |
| `find` of 10 of 2,001 documents, by a field without an index | 218-219 µs | 288-303 µs |

Most of the in-memory time is the trip between asyncio and the Rust runtime that every call
makes, as it does to a server. A query with an equality or a `$in` on `_id` or on the first field
of an index reads only the documents the index holds with those values, as a server does: on the
same machine, a `find`, `update_many` or `delete_many` by a `$in` of 1,000 `_id`s takes 1.3 to
5.2 ms of a collection of 100,000 documents (19 to 22 ms by a field without an index; the median of
three calls), and a delete whose delete rules cascade to 50,000 documents about 0.16 s with
`atomic=False` and 0.1 s in a transaction (one call each; `scripts/benchmark_memory.py`, on two
CPUs). bsonic's integration tests take about 3.5 s on the in-memory
MongoDB (`pytest -n 4`: 224 passed, and 76 that need a server or another topology skipped).

## Testing models without I/O

Models validate their fields when instances are built and when `instance.validate()` is called,
and `instance.to_document()` and `Model.from_document()` convert them to and from the documents
bsonic stores (`@bsonic.upgrade` methods included): test validators, codecs and upgrades with
plain unit tests, without a client. Hooks (`@bsonic.before_save`, ...) run in a repository's
operations: test them with a memory client.
