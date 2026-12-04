# 0016: Every operation runs through one path that observes it only when something asks, with names and counts but never values

Status: Accepted

## Context

Applications need to see what bsonic does in production: which operations run, how long they
take, how often the driver retries them, how much they read and write, and where the time goes
inside a request. dynamoxy answers this with OpenTelemetry spans and metrics, `collect()` usage
records, structured events and middleware, and bsonic should feel the same. MongoDB's own
conventions say what spans look like: OpenTelemetry's database semantic conventions for MongoDB
(`db.system.name`, `db.namespace`, `db.collection.name`, `db.operation.name` as the command's name,
spans named `{command} {collection}`) and the drivers' OpenTelemetry specification (a `CLIENT` span
per command, `getMore` spans for the batches a caller asks for, a `transaction` span from the start
of a transaction to its commit or abort).

Three constraints shape it. Documents, filters, updates and the server's error messages (which
quote keys and values) may hold personal data and must never reach logs, events, spans or
metrics. The driver's command monitoring, the usual source of such data, carries the documents.
And most deployments run without an OpenTelemetry SDK, where all of this must cost close to
nothing; with one, the Python SDK spends about 5 µs on each measurement and 5 to 9 µs on each
span, which bsonic pays per operation.

## Decision

* **One path.** Every operation of a collection, database, cursor, change stream and transaction
  calls the core through `Client._call(operation, target, perform)`. When no middleware, collector,
  SDK or listener of `operation.*` is there, it is the plain call (the core gathers nothing). When
  something observes, it passes the call a `CallStats` that the core fills, in a task-local scope,
  with the attempts, documents and bytes of that call, and builds an `OperationRecord` that spans,
  metrics, collectors, events and middleware share.
* **Attempts from connection checkouts.** The driver checks out a connection for each attempt, in
  the operation's task: the core counts `ConnectionCheckoutStarted` events in a task-local counter.
  Command monitoring stays off. The attempts beyond the commands an operation sends without a
  retry are retries: one command, except for an `insert_many` the driver splits into batches (at
  most 100,000 documents or about 48 MB each), whose batches the core counts as the driver splits
  them, erring towards more batches, so that a split is never a retry. Retries emit
  `operation.retried` (info) with the outcome and the server's code, and count as `retries` in
  metrics and records.
* **Spans follow the conventions, per command.** A `CLIENT` span for each command an operation
  sends (`find users`, then `getMore users` for each further batch), `db.operation.name` the
  command, `bsonic.operation` bsonic's name (`find_one`, `insert_many`), `bsonic.model` when a
  repository sends it, `server.address` and `server.port` from the connection string when it names
  one host (the conventions take the configured endpoint). `db.query.text` is never set. A failure
  sets `error.type` (the exception's class) and `db.response.status_code` (the server's code), and
  the status and the `exception` event say the class and code only. A transaction is an
  `INTERNAL` `transaction` span, the parent of its operations and of its commit; `run_transaction()`
  adds a `run_transaction` span around its attempts. A change stream's batches are traced only
  inside a trace the application started, not as a root trace every second.
* **On by default, idle without an SDK.** `Client(telemetry=Telemetry())` is the default; bsonic
  asks the API's global providers whether an SDK is set, by reading the variables the API's own
  proxies read, and builds no span and records no measurement until one is. `telemetry=None` turns
  it off. Instruments are created once per meter provider and shared by its clients (the SDK warns
  about, and drops the callbacks of, instruments created twice).
* **Three measurements per operation.** `db.client.operation.duration` (the conventions' buckets,
  advised to OpenTelemetry 1.30 and later; older ones keep the SDK's)
  with the span's attributes, the documents moved (`db.client.response.returned_rows` for reads,
  `bsonic.client.documents_written` for writes) and `bsonic.client.bytes` by `bsonic.direction`,
  with fewer attributes; `bsonic.client.operation.retries` only when there were retries. The
  connection pools' `db.client.connection.*` instruments are observed from counters the core keeps
  per server from the driver's pool events.
* **Middleware sees, never changes, what is sent.** A `Request` names the operation, its command,
  database, collection, model and session; middleware can refuse, time, repeat or note it, and
  share data in `request.context`, but `call_next` must get the request it was given. Values are
  checked by the layers that build them, and middleware must not get around that.
* **`collect()` is a context variable**: tasks started in its block are collected, nested
  collectors each get every record, and records of other clients in the block are collected too.
* **Levels as in dynamoxy**: `operation.succeeded` debug, `operation.failed` info,
  `operation.retried` and `topology.changed` info, `client.close_timed_out` warning.

## Consequences

* With telemetry off, or on without an SDK, an operation costs about 0.45 µs more Python than
  before (the check and the call through `_call`), measured without I/O, and 2.6 µs more end to
  end on a 150 µs round trip (1.7%, on the sandbox VM). An SDK costs what it costs: about 23 µs
  for tracing and 23 to 25 µs for metrics per operation; `scripts/benchmark_telemetry.py`
  measures it, and the observability guide gives the numbers with how they were taken.
* Model-level operations get spans through `Client._model_span(model, operation)`, a span the
  model layer wraps around `create`, `save` and the like; their commands name the model through
  `Collection._model` already.
* Anything new that sends a command must go through `_call` with a `COMMANDS` entry, or it is
  invisible to spans, metrics, records and middleware.
