# Observability

bsonic reports what it does in five ways: structured events (logging and hooks), OpenTelemetry
spans and metrics, usage records per request (`bsonic.collect()`), middleware around every
operation, and a metrics snapshot kept by the core. None of them carries document contents,
filter or update values, the server's error messages (which can quote values) or credentials.

## Events and logging

Every event has a kind (`category.action`), a message, structured fields and a level. Events go
to the `bsonic.<category>` loggers (`bsonic.operation`, `bsonic.server`, `bsonic.pool`, ...) and
to hooks. The [events reference](../reference/events.md) lists every kind with its level.

<!-- check-setup
uri = "mongodb://localhost:27017"
-->
<!-- check: alone -->
```python
import logging

logging.getLogger("bsonic").setLevel(logging.INFO)

client = bsonic.Client(
    uri,
    slow_operation_threshold=0.5,  # operations slower than this emit operation.slow
    logging=bsonic.LoggingConfig(
        levels={"operation.succeeded": "info", "server.*": "debug"},
        disabled=("pool.*",),
        include_fields=True,  # "... operation=find_one collection=users attempts=2"
    ),
)
```

`levels` takes kinds and globs; an exact kind wins over globs, and the longest glob over shorter
ones. Log records carry the event as `record.bsonic` (kind, message, fields, level), so JSON
formatters can emit structured logs.

bsonic logs nothing until the application configures logging. As Python's [logging
HOWTO](https://docs.python.org/3/howto/logging.html#configuring-logging-for-a-library) asks of
libraries, the `bsonic` logger has a `logging.NullHandler`, so that Python's last-resort handler
does not print its warnings to stderr; once the application configures logging
(`logging.basicConfig()`, a handler on the root logger or on `bsonic`), the records go where it
says, at the levels below. Errors are raised, never only logged: a client that cannot reach its
servers fails its operations with `ServerSelectionError`, whose message says what each server was
found to be, or why it could not be reached:

```text
ServerSelectionError: ping: no suitable server was found within server_selection_timeout:
127.0.0.1:1 could not be reached (network error: Connection refused (os error 111)); is each server
running and reachable from here, and are the connection string's hosts and ports right?
```

A server that cannot be reached fails a heartbeat every half second while operations wait for it,
and every `heartbeatFrequencyMS` of the connection string (10 s) otherwise: `server.heartbeat_failed` is a debug event, one
for each check. The change of state is the warning: `server.changed` is logged at warning level
when a server becomes unreachable (`Unknown`), and at info level for the other changes (a new
primary, a member back). A level in `LoggingConfig(levels=...)` replaces both.

| Category | Kinds | Why you care |
| --- | --- | --- |
| `operation` | `succeeded` (debug), `failed` and `retried` (info), `slow` and `cancelled` (warning) | every operation, with its duration, attempts, documents and bytes; retries after network errors and failovers; latency; a write cancelled after it was sent, and what it did |
| `server`, `topology` | `server.changed` (info; warning when a server becomes unreachable), `server.heartbeat_failed` (debug), `topology.changed` (info) | a new primary, a member that stopped answering, a replica set that lost its primary |
| `pool` | `cleared`, `checkout_failed` | connections dropped after errors, a pool that cannot give a connection |
| `transaction`, `change_stream` | `transaction.retry`, `change_stream.resumed` | transactions run again, streams that resumed after a failover |
| `document` | `skipped` | documents a query left out because they do not fit their model |
| `gridfs` | `files_left` (warning) | files that a delete of documents that own them (`owns_files=`) left behind: their delete failed or was cancelled after the documents' delete was applied, or the commit of the delete's transaction has an unknown outcome |
| `client` | `connected`, `closed`, `close_timed_out`, `hooks_timed_out` | lifecycle; a driver that did not stop within `close()`'s 5 s; async hooks `close()` stopped waiting for |
| `hook`, `events` | `hook.failed`, `events.dropped` | problems in your hooks, or an overloaded event buffer |

`close()` waits up to 5 s for the MongoDB driver to stop; a driver that has not stopped by then
(a race in the driver can deadlock its shutdown) is reported as `client.close_timed_out`, a
warning on `bsonic.client`: the client is closed, and the driver's tasks are left behind with
their connections.

## Hooks

<!-- check-setup
class Pager:
    async def notify(self, message: str, fields: object) -> None: ...


pager = Pager()
-->
<!-- check -->
```python
@client.on("operation.slow")
def slow(event: bsonic.Event) -> None:
    print(event.message, event.fields)  # "find took 0.734 s", {"operation": "find", ...}


@client.on("operation.failed")
async def alert(event: bsonic.Event) -> None:  # async hooks run as tasks
    await pager.notify(event.message, event.fields)
```

`client.on(pattern, hook)` takes a kind or a glob (a typo raises `ValueError`) and returns a
function that unsubscribes the hook; as a decorator it returns the hook. A hook that raises emits
`hook.failed` and never breaks an operation: its message and log line name the exception's class
and the frames it was raised in, never the exception's own message, which may quote a document or
the server's error message. A call's events reach hooks before the call returns;
events of the connection pool and server monitoring arrive in the background while the client is
in `async with` (otherwise with the next call). Hooks registered before the client connects see
its first events too, such as each server's discovery (`server.changed` from `Unknown`).
`await client.close()` waits for the async hooks still running, for up to 5 seconds (and for
those of `client.closed` up to 5 seconds more): then it goes on without them, and says so with
`client.hooks_timed_out`. The core records only the event kinds that logging or a hook wants, so
unused kinds cost nothing.

## OpenTelemetry

Install the API with the extra, and configure an OpenTelemetry SDK as the application does for
everything else; bsonic records into it, with nothing to pass:

```sh
pip install 'bsonic[otel]' opentelemetry-sdk opentelemetry-exporter-otlp
```

```python
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)

client = bsonic.Client(uri)  # telemetry=bsonic.Telemetry() is the default
```

`bsonic.Telemetry(tracing=..., metrics=..., tracer_provider=..., meter_provider=...)` turns either
part off or records into providers of its own (the global ones by default); `telemetry=None` turns
both off. Without `opentelemetry-api`, or until an SDK is configured, bsonic builds no span and
records no measurement.

### Spans

Each command an operation sends is a `CLIENT` span named `{command} {collection}`, with the
database semantic conventions for MongoDB. A [batch](repositories.md#batches) is one span,
`bulkWrite {collection}`, on every MongoDB version, whatever commands carry its writes (on 7.0,
which has no `bulkWrite` command, `insert`, `update` and `delete`), and its usage record and
middleware request name the command `bulkWrite` too:

| Attribute | Value |
| --- | --- |
| `db.system.name` | `mongodb` |
| `db.namespace` | the database |
| `db.collection.name` | the collection |
| `db.operation.name` | the command: `find`, `getMore`, `insert`, `update`, `delete`, `findAndModify`, `aggregate`, `bulkWrite` (a batch), ... |
| `server.address`, `server.port` | the host of the connection string, when it names one (not a replica set's seed list); the port unless it is 27017 |
| `db.response.returned_rows` | documents a read returned |
| `db.response.status_code`, `error.type` | the server's code and the exception's class, when it failed |
| `bsonic.operation` | bsonic's name: `find_one`, `insert_many`, `get_more`, `commit_transaction`, ... |
| `bsonic.model` | the model class, when a repository sent it |
| `bsonic.attempts`, `bsonic.documents_written` | commands sent (retries included; the driver sends an `insert_many` of over 100,000 documents or about 48 MB in several), documents written |

A query is a `find` span for its first batch and a `getMore` span for each further batch, each
the child of whatever span was current when the batch was read. A failed span's status and its
`exception` event say the exception's class and the server's code
(`insert_one failed: DuplicateKeyError (code 11000)`), never the message. `db.query.text` is never
set: filters, updates and pipelines are not reported.

A transaction is an `INTERNAL` span named `transaction` from `start_transaction()` to its commit
or abort (`bsonic.transaction.outcome`), the parent of its operations and of the
`commitTransaction` or `abortTransaction` span; `run_transaction()` adds a `run_transaction` span
around its attempts. A change stream's opening is an `aggregate` span; its batches, which wait for
changes, are traced only inside a span of the application, so that a stream does not start a trace
every second.

The commands of a repository name their model in `bsonic.model`. A model operation that may send
several commands is an `INTERNAL` span named `{model}.{operation}` (`User.save`), the parent of
their spans: `create()`, `put()`, `save()`, `update()` and `delete()` (which read why a write was
refused), `get_or_create()`, `find_one_and_update()`, `find_one_and_delete()`, `batch_get()`, the
batches (`User.batch_create`; a batch writer's is `batch_write`, or `User.batch_write` when it
writes one model's instances), a transaction of `client.transaction()` (`transact`, or
`User.transact` when it writes one model's instances: the parent of the `run_transaction` span), a query's
`all()` (`User.find`), a typed aggregation's `all()` (`User.aggregate`), `plan_indexes()`,
`verify_indexes()` and `ensure_indexes()`. With tracing off, it costs about 0.2 µs (Python 3.15 on the sandbox VM).

### Metrics

| Metric | Kind | What |
| --- | --- | --- |
| `db.client.operation.duration` | histogram (s) | every operation, with `db.system.name`, `db.namespace`, `db.collection.name`, `db.operation.name`, `bsonic.operation`, `server.address` and `server.port` (not the span's `bsonic.model`, `bsonic.attempts` or counts), and `error.type` and `db.response.status_code` when it failed; the conventions' buckets with OpenTelemetry 1.30 and later |
| `db.client.response.returned_rows` | histogram | documents each read returned (the conventions' buckets with OpenTelemetry 1.30 and later) |
| `bsonic.client.documents_written` | counter | documents inserted, modified, replaced, upserted or deleted |
| `bsonic.client.bytes` | counter (By) | BSON bytes read and sent to be written, by `bsonic.direction` (`read`, `write`) |
| `bsonic.client.operation.retries` | counter | commands sent again after a retryable error |
| `db.client.connection.count` | up-down counter | connections open, by `db.client.connection.state` (`idle`, `used`) and pool (`host:port`) |
| `db.client.connection.max` | up-down counter | the most connections each pool opens |
| `db.client.connection.pending_requests` | up-down counter | operations waiting for a connection |
| `db.client.connection.timeouts` | counter | checkouts that got no connection in time |

Clients that share a meter provider share its instruments. The pool instruments report every open
client's pools, summed per server.

### What it costs

Measured on the development sandbox (a 4-CPU arm64 VM, Python 3.15, MongoDB 9.0 on the same
machine) with `find_one` by `_id` and `insert_one` of a small document, about 150 µs each end to
end: medians of 5 rounds of 2000 calls in each of 4 processes per mode, the modes alternating, on
one server. `scripts/benchmark_telemetry.py` runs it:

```sh
python scripts/mongodb.py run -- uv run python scripts/benchmark_telemetry.py
```

| Mode (difference per call from the default) | `find_one` | `insert_one` |
| --- | --- | --- |
| telemetry on, no SDK configured (the default) | 152.3 µs | 152.4 µs |
| `telemetry=None` | −0.1 µs | −0.4 µs |
| inside `bsonic.collect()` | +2.3 µs | +1.8 µs |
| one pass-through middleware | +2.6 µs | +2.2 µs |
| SDK, tracing (batch span processor) | +23.8 µs | +22.6 µs |
| SDK, metrics | +25.2 µs | +22.6 µs |
| SDK, tracing and metrics | +50.0 µs | +47.4 µs |

Against the release before these features, on the same server (`--modes plain` with each build,
alternating), the default costs 2.6 µs more per call (149.6 µs to 152.2 µs for `find_one`,
149.1 µs to 151.6 µs for `insert_one`): about 0.45 µs of Python per operation, measured without
I/O, which runs slower on the caches a network round trip leaves cold. With an SDK most of the
time is the SDK's: about 5 µs per span, and 5 µs per measurement for cleaning and hashing its
attributes, of which an operation records three.

## Usage per request

<!-- check-setup
import logging

logger = logging.getLogger(__name__)
users = client["app"]["users"]
orders = client["app"]["orders"]
email = "ada@example.com"
await users.insert_one({"email": email})
-->
<!-- check -->
```python
with bsonic.collect() as usage:
    user = await users.find_one({"email": {"$eq": email}})
    assert user is not None
    await orders.find({"user": {"$eq": user["_id"]}}).to_list()
logger.info("mongodb usage", extra=usage.summary())
# {"calls": 3, "duration_ms": 1.92, "errors": 0, "retries": 0, "documents_read": 41,
#  "bytes_read": 9180, "documents_written": 0, "bytes_written": 0,
#  "operations": {"find_one": 1, "find": 1, "get_more": 1}}
```

`collect()` records every operation in the block, and in the tasks it starts, of every client:
one `OperationRecord` per command (a query's first batch is `find`, each further one `get_more`),
with its operation, command, database, collection, model, duration, attempts, documents and
bytes read and written, and the exception's class and code when it failed. Collectors nest, each
getting every record. `client.collect()` is the same.

## Middleware

<!-- check-setup
import logging

audit = logging.getLogger("audit")


def current_tenant_database() -> str:
    return "app"
-->
<!-- check: alone -->
```python
async def tenant_guard(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
    if request.database is not None and request.database != current_tenant_database():
        raise PermissionError(f"{request.operation} on {request.database}")
    response = await call_next(request)
    if response.record.duration > 0.1:
        audit.warning("slow %s on %s", request.operation, request.collection)
    return response


remove = client.use(tenant_guard)
```

Middleware runs around each command an operation sends, in the order added (the first is
outermost), with the middleware registered when the command starts. A `Request` names the
operation, its command, database, collection, model and session, never the documents, filters or
updates; `request.context` is a dict the middleware of one request share. Middleware can refuse a
command before it is sent, time it, note what it did (`response.record`), or call `call_next`
again to send it again (a `get_more` then fetches the next batch). It cannot change what is
sent: `call_next` takes the request it was given, else it raises `ValueError`. It returns a
`Response`, usually the one `call_next` returned; anything else makes the operation raise
`TypeError` that names the middleware (after the command was sent, if it called `call_next`). An
exception raised after `call_next` returned reaches the operation's caller once the command was
applied.

A [batch](repositories.md#batches) is a `bulk_write` operation for its writes to the collections of
one database: `request.database` names the database, and `request.collection` and `request.model`
the collection and the model when the writes are to one. A batch writer that writes to several
databases makes an operation for each: the writes of one that middleware refuses are not sent
(`BatchWriteError.unsent`), and the others are written. Writes that the server answered are
settled from its answer even when middleware raises afterwards, and are never sent again.

## Metrics snapshot

<!-- check-setup
await client["app"]["users"].find({}).to_list()
-->
<!-- check -->
```python
snapshot = client.metrics()
snapshot.operations["find"].calls, snapshot.operations["find"].errors
snapshot.operations["find"].average_latency       # seconds
snapshot.operations["find"].retries               # commands sent again
snapshot.operations["find"].latency_buckets       # calls per bucket of snapshot.latency_buckets_ms
snapshot.in_flight
for pool in snapshot.pools:                       # one per server
    pool.address, pool.connections, pool.in_use, pool.pending, pool.checkouts, pool.timeouts
client.reset_metrics()                            # counters restart; the pools' gauges stay
```

The counters are kept in Rust without locks and read on demand, with or without OpenTelemetry.
Each operation has its own: `ping`, `server_version` (its first call; later ones answer without a
request), `command`, `list_database_names`, `drop_database`, `list_collection_names`,
`insert_one`, `insert_many`, `bulk_write` (the batch writes of models), `find_one`, `find` (the
first batch of a query), `get_more` (each further batch), `update_one`, `update_many`,
`replace_one`, `delete_one`, `delete_many`, `find_one_and_update`, `find_one_and_replace`,
`find_one_and_delete`, `count_documents`, `distinct`, `aggregate`, `create_indexes`, `list_indexes`,
`drop_index` and `drop`, the session operations of the core, `start_session`,
`commit_transaction` and `abort_transaction`, and change streams: `watch` (opening one) and
`watch_get_more` (each batch, which waits for changes up to `max_await_time`, so it never emits
`operation.slow`). A change stream that resumes after a failover or a network error emits
`change_stream.resumed`.
