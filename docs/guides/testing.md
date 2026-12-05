# Testing

## The in-memory MongoDB

`bsonic.testing.memory_client()` returns a `Client` whose deployment runs in the process: an
in-memory MongoDB on bsonic's Rust query engine. It answers what bsonic sends as a MongoDB 7.0 or
8.0 server answers it: the same documents, in the same order and with their fields in the same
order, and the same error codes and messages. Tests need no server, network or Docker, and each gets a deployment of its
own in a fraction of a millisecond.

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
every database.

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
  projections, `skip`, `limit`, `batch_size`, hints and `max_time`, cursors read batch by batch,
  `find_one`, `update_one` and `update_many` with every update operator but `$bit`, and array
  filters, `replace_one`, upserts, `delete_one` and `delete_many`, `find_one_and_update`,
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
  of an index.
- **Sessions and transactions**: snapshot isolation, write conflicts (`WriteConflict`, labelled
  `TransientTransactionError`, which `run_transaction` retries), writes outside a transaction
  that wait for the transaction holding their document, as MongoDB's do, and transactions that
  run past the store's `transaction_lifetime` (60 s, as MongoDB's default), which it aborts; an
  operation that fails aborts its transaction, whose later operations and commit fail with
  `NoSuchTransaction` (251), while a fault fails only the operation, as a server's fail point
  does (but for the first of a transaction, which then never starts); snapshot reads; retryable
  reads and writes, which retry after the faults below as the driver does; causally consistent
  sessions.
- **What a server refuses**: collection names that start with `.` (73), writes to `system.*`
  collections, to names with a `.system.` part and to namespaces longer than 255 bytes (73, 2
  and 73), the creation of a
  `system.buckets.*` collection by a write on 8.0 (20), what a transaction may not touch
  (`system.profile` and `system.views`, 263; writes to `system.*`, 50791; 7.0's codes for
  `system.views`), the read concerns `linearizable` and `snapshot` on a standalone topology
  (123), and results nested deeper than the 200 levels a server returns (15), each with the
  error class of a server's refusal.
- **Write concerns**: as a replica set of one member answers them (`w` above 1 is applied, then
  reported as `UnsatisfiableWriteConcern`; an unknown tag as `UnknownReplWriteConcern`), or as a
  standalone server refuses them.
- **Commands** through `database.command()`: `ping`, `hello`, `buildInfo`, `count`, `distinct`, `create`
  (of a collection that keeps change stream images, `changeStreamPreAndPostImages`, or of none),
  `drop`, `dropDatabase`, `listCollections`, `listDatabases`, `listIndexes`, `collMod` (of
  `changeStreamPreAndPostImages`, and of an index by `name` or `keyPattern`: its `hidden` and
  `expireAfterSeconds`), `dbStats`, `killCursors`, `endSessions` and `configureFailPoint` with
  MongoDB's `failCommand` fail point. An unknown command fails with `CommandNotFound` (59), as on
  a server.
- **Telemetry**: events, spans, metrics, `bsonic.collect()` and middleware see its operations as
  they see a server's.

## What it refuses

What it does not implement, it refuses with `bsonic.UnsupportedFeatureError` (also a
`NotImplementedError`), whose message names the operator, stage, option or command. It never
answers with a guess.

- Change streams (`watch()`).
- Collations other than the simple one in queries, updates and pipelines; unique indexes with
  one, TTL indexes with one and a partial filter, and hints of indexes with one. Other indexes may
  have one, since no query uses it. A server compares strings with ICU 57.1, whose ordering of
  about 100 locales the engine would have to reproduce exactly; [ADR
  0025](../adr/0025-in-memory-collations.md) says why it refuses them instead.
- Pipeline-style updates (an update given as a list of stages), the `$bit` update operator,
  positional (`$`) updates and projections, and sorts by `$meta`.
- The query operators `$where`, `$text`, `$jsonSchema`, `$sampleRate`, the geospatial and the
  bitwise ones; text, geospatial and wildcard indexes.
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
  `$setIntersection`, ...); and `$objectToArray`, `$arrayToObject`, `$zip`, `$range`, `$reduce`,
  `$sortArray`, `$indexOfArray`, `$getField`, `$setField`, `$rand` and `$function`.
- Regular expressions that use what PCRE has and the engine does not: `\C`, `\G`, `\K`,
  `\X`, recursion, subroutine calls, conditional groups, backtracking control verbs, branch
  reset groups, the inline options `(?n)`, `(?U)`, `(?J)` and `(?xx)`, and more than about 60
  nested groups; and a match that takes more than 10 million backtracking steps, which depends on
  the text matched as well as the pattern.
- Through `database.command()`: the commands bsonic sends through its own methods (`find`,
  `insert`, `update`, `aggregate`, `createIndexes`, `dropIndexes`, ...), the options of `create`
  and `collMod` other than those above (`validator`, `capped`, `timeseries`, `viewOn`, ...), and
  other commands such as `mapReduce`, `explain`, `collStats`, `dataSize`, `validate`,
  `renameCollection`, `serverStatus`, `getParameter`, `replSetGetStatus`, `currentOp`, `profile`,
  and the commands of users and roles.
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
- **Documents over 16 MiB** are refused as a server and the driver refuse them, except in a
  command too large for a server to read (an update or replacement document over 16 MiB and
  16 KiB): a server refuses the whole command (`CommandError`, code 10334), where the in-memory
  MongoDB refuses the update as one whose document would be too large (`WriteError`, 17419).

A test suite that runs against both catches what these differences hide: bsonic's own
integration tests run on a server and on the in-memory MongoDB (`BSONIC_TEST_BACKEND=memory`),
and mark the few that need a server.

## Simulating failures

`testing.inject_fault()` makes the next commands fail, wait or lose their answer:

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
makes, as it does to a server. bsonic's integration tests take about 3.5 s on the in-memory
MongoDB (`pytest -n 4`: 224 passed, and 76 that need a server or another topology skipped).

## Testing models without I/O

Models validate their fields when instances are built and when `instance.validate()` is called,
and `instance.to_document()` and `Model.from_document()` convert them to and from the documents
bsonic stores (`@bsonic.upgrade` methods included): test validators, codecs and upgrades with
plain unit tests, without a client. Hooks (`@bsonic.before_save`, ...) run in a repository's
operations: test them with a memory client.
