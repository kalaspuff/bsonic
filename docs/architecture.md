# Architecture

bsonic has three layers, as [dynamoxy](https://github.com/kalaspuff/dynamoxy) has: a Rust core
(`crates/bsonic-core`), a thin PyO3 binding (`crates/bsonic-py`, built into `bsonic._core`) and
the Python API (`python/bsonic`). The core owns protocol, timing and I/O; Python owns
application objects. Read this document before any non-trivial change. Decisions behind it are
recorded in [docs/adr](adr/README.md).

## Layers

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ Python API  python/bsonic                                                    │
│  models.py     Model, Document, ModelMeta: slots, paths, validation, hooks   │
│  _pydantic.py  PydanticModel: pydantic models with the same persistence;     │
│                imported only when bsonic.PydanticModel is first used         │
│  attributes.py field(), id_field(), created_at(), ...: field specifiers      │
│  expressions.py Path, Attr, Condition, UpdateAction: typed paths, filters,   │
│                sort keys and updates, compiled against the model's schema    │
│  _schema.py    each field's type and checks, and the class's plan            │
│  schema.py     schema_of(): a read-only description of a class (ADR 0043)    │
│  repository.py Repository: a model's reads and writes, conditional by id     │
│  batch.py      BatchWriter: many writes in one call, an outcome each         │
│  transactions.py Transaction: writes of models, sent in one transaction      │
│  query.py      Query, QueryCursor, Page: typed finds, read-ahead, pages      │
│  aggregation.py Aggregation, accumulators: typed pipelines, result models    │
│  indexes.py    ShardKey, the indexes a model declares, ensure_indexes()      │
│  codecs.py     Codec, UUIDCodec, register_codec: types bsonic doesn't store  │
│  refs.py       Ref's checks, fetch(), fetch_refs(), its pydantic schema      │
│  hooks.py      HookContext, the client's lifecycle hooks (Client.hook)       │
│  _delete_rules.py on_delete= of references: checked, found, applied          │
│  client.py     Client: settings, lazy connection, event pump, metrics; the   │
│                path of every operation (_call): middleware, spans, records;  │
│                use(), set_default_client(): the default client of models     │
│  database.py   Database: collections, commands                               │
│  collection.py Collection: reads, writes, indexes; Index                     │
│  cursor.py     Cursor, RawBatchCursor: batches read on demand                │
│  gridfs.py     GridFSBucket: files in chunks, uploads, downloads, records    │
│  session.py    Session: transactions and their retries                       │
│  concerns.py   ReadPreference, WriteConcern: settings per level and call     │
│  change_stream.py ChangeStream, RawBatchChangeStream: changes as they happen │
│  changes.py    Change, ModelChangeStream: models' changes, typed             │
│  results.py    InsertOneResult, UpdateResult, ..., MetricsSnapshot           │
│  events.py     EventKind, Event, LoggingConfig, EventDispatcher              │
│  telemetry.py  Telemetry, collect(): OpenTelemetry spans and metrics, usage  │
│  middleware.py Request, Response: what middleware sees of an operation       │
│  errors.py     the exception tree (native classes, pickling)                 │
│  types.py      Int64, Binary, Timestamp, Regex, Code, MinKey, MaxKey         │
│  testing.py    memory_client(), inject_fault(), purge_expired(): for tests   │
│  __main__.py   the `bsonic` command (`bsonic guide | version | events`)      │
│  AGENT_GUIDE.md the usage guide; _docs.py + _docs/ the other pages (ADR 0044)│
├──────────────────────────────────────────────────────────────────────────────┤
│ Binding  crates/bsonic-py → bsonic._core (built per CPython, 3.14t+ too)     │
│  client.rs     CoreClient, CoreCursor, CoreSession, CoreChangeStream         │
│  codec.rs      Python ⇄ BSON, straight from and into raw bytes               │
│  memory.rs     MemoryStore: an in-memory deployment, its faults              │
│  gridfs.rs     CoreGridFSUpload, CoreGridFSDownload: a file's bytes ⇄ chunks │
│  raw.rs        RawBatch: a batch of a cursor as the server sent it           │
│  change.rs     change events split for the model layer                       │
│  plan.rs       DocumentPlan: how one model class is stored, field by field   │
│  decoder.rs    raw BSON → model instances, checked against the plan          │
│  encoder.rs    instances, and values of a kind → BSON (keys checked); diffs  │
│  instance.rs   the four calls that build and read instances                  │
│  reader.rs     reads BSON elements in place                                  │
│  types.rs      ObjectId                                                      │
│  reference.rs  Ref: a reference to a model, its id kept as bytes             │
│  errors.rs     the exception classes and their attributes                    │
│  runtime.rs    the Tokio runtime and the asyncio bridge                      │
├──────────────────────────────────────────────────────────────────────────────┤
│ Core  crates/bsonic-core (no Python)                                         │
│  client.rs     Client, Session: validation, timeouts, metrics, slow ops      │
│  backend/      the Backend port; bulk.rs its default bulk_write (inserts by  │
│                collection, a request per other write); driver/ implements it │
│                on the official driver, memory/ on the query engine (tests)   │
│  mql/          the query engine: finds, updates, pipelines, distinct         │
│  validate.rs   updates, pipelines and replacements checked before sending    │
│  error.rs      Error, ErrorKind: a small typed set of failures               │
│  config.rs     ClientConfig (from Client's settings)                         │
│  events.rs     EventKind, EventBus (bounded)                                 │
│  metrics.rs    lock-free counters and latency histograms per operation and   │
│                pool; attempts, documents and bytes of an observed call       │
│  oid.rs        ObjectId generation (fork-safe)                               │
│  fork.rs       PerProcess: state a fork() child replaces, never locks        │
│  tracker.rs    detached writes, which reads that settle them wait for        │
│  gridfs/       Bucket, Upload, Download: GridFS files in batches of chunks   │
│  datetime.rs   BSON datetimes as civil dates                                 │
└──────────────────────────────────────────────────────────────────────────────┘
```

The core can be used and tested from Rust alone (`crates/bsonic-core/tests/driver.rs` runs
against a real deployment). The binding contains conversions and the asyncio bridge only: no
logic.

### The core and its backend port

`bsonic_core::Client` is what both the binding and Rust tests call. It refuses invalid requests
(an update without operators, an empty `insert_many`), applies the client's `timeout` to each
operation, records metrics and emits `operation.slow`, and names the operation in every error.
It talks to MongoDB through the `Backend` trait (`backend/mod.rs`), whose requests and results
are plain Rust types and raw BSON (`RawDocumentBuf`):

* **Cursors** are `CursorPort`s that return whole batches, each a raw BSON array as the server
  sent it, so that the binding decodes a batch in place (into dicts, and later into models).
* **Sessions** are `SessionPort`s. Operations on documents, commands and the batches of their
  cursors take an optional session, and a session runs one transaction at a time
  (`start_transaction`, `commit_transaction`, `abort_transaction`). The core's `Session` gives
  the session to one operation at a time: an operation that finds it in use is refused at once
  (`InvalidArgument`) rather than queued, so that two tasks sharing a session fail instead of
  waiting on each other. An operation dropped or cancelled midway gives the session back when
  its Tokio task stops (a write that may have been sent, when it finishes); `abort_transaction`
  and `end_session` wait for that, and `commit_transaction` runs on a task of its own, so that a
  commit once sent always finishes. It refuses a session of another client, and writes in a
  snapshot session ([ADR 0009](adr/0009-sessions-and-transactions.md)).
* **Change streams** are `ChangeStreamPort`s (`Backend::watch`, which refuses by default, so
  that a backend without them needs no code). They hand over whole batches with the token to
  resume after each, and resume by themselves after resumable errors; the core counts each batch
  as `watch_get_more` and emits `change_stream.resumed`. The in-memory backend answers them from
  an oplog that each store keeps from its first stream on
  ([ADR 0057](adr/0057-change-streams-in-the-in-memory-mongodb.md)).
* **Read preference, read concern and write concern** are the client's, unless a database, a
  collection or a call gives its own: the core's `Client::with_concerns` returns a view of the
  client (the same pool, events and metrics) whose operations run on the backend that
  `Backend::with_concerns` returns. Its default returns none, which suits a backend with one copy
  of the data; the driver backend returns one that shares the driver's client and builds each
  collection with the settings. The view checks the settings first, and refuses the read
  concerns a causally consistent session cannot read with before anything is sent. In a
  transaction the transaction's settings apply, and a snapshot session reads through a backend
  with read concern `"snapshot"` ([ADR 0013](adr/0013-read-preference-and-concerns.md)).
* **Errors** keep MongoDB's codes and labels. A backend builds them with `Error::server` (the
  kind follows the code) and `Error::duplicate_key`, so callers see the same errors from every
  backend.
* **The server's version** (`server_version`, a `ServerVersion` that compares in release order)
  is what the layers above decide by where MongoDB versions differ. The driver backend asks
  `buildInfo` (the primary, or another member during an election, or the `mongos`); a backend
  that is not a server reports the version whose behaviour it follows. The core's `Client` asks
  once and keeps the answer ([ADR 0007](adr/0007-mongodb-versions.md)).

`DriverBackend` (`backend/driver/`) implements the port on the official `mongodb` crate
([ADR 0002](adr/0002-official-driver-transport.md)): its raw batch cursors, its sessions and
transactions, and its error types, which `backend/driver/errors.rs` classifies and which never
leave that module. It follows the driver's server monitoring to know whether it is connected to
a standalone server, and refuses transactions and snapshot sessions there
(`ErrorKind::UnsupportedTopology`, with MongoDB's code); before monitoring has said so, it
classifies the server's refusal the same way. Transactions always read from the primary,
whatever the client's read preference. Its change streams (`backend/driver/change_stream.rs`)
are `aggregate`s with a `$changeStream` stage read through the driver's raw batch cursor, with
the resume rules of MongoDB's drivers implemented there, since the driver's own change stream
hands over one event at a time ([ADR 0011](adr/0011-change-streams.md)).

`MemoryBackend` (`backend/memory/`) implements the port in memory, for tests
(`bsonic.testing.memory_client()`; [ADR 0019](adr/0019-in-memory-mongodb.md)). A `MemoryStore`
is a deployment that follows a MongoDB release (7.0 or 8.0) and a topology (a replica set of one
member, or a standalone server); each client gets a backend of it, and `Client(store=...)` in
Python connects to one. It runs each command on the query engine under one lock of the store's
data, never held across an `.await`, so that commands are atomic, and answers as the server and
the driver answer: the server's codes, messages and labels, and the driver's retries of reads,
writes and commits. Documents are raw BSON in records that keep their versions: transactions
read a snapshot, their writes hold their records until they end (another transaction's write
conflicts, a write outside one waits), and queries read the documents that the index of `_id`, or
another index of the path, holds for the values of their equalities and `$in`s (and so do the
equality joins of `$lookup`), and scan their collections otherwise ([ADR 0047](adr/0047-in-memory-queries-read-through-indexes.md)); indexes are
also kept for what they refuse and for the order of a hinted one. From the first change stream
opened on it, a store records what its writes change in an oplog of 64 MiB (`oplog.rs`), which its
change streams read (`change_stream.rs`) and build events from as the server builds them
([ADR 0057](adr/0057-change-streams-in-the-in-memory-mongodb.md)). Faults (`failCommand`, and
`inject_fault()` for lost answers and latency) apply to each attempt. What it does not implement
it refuses with `ErrorKind::Unsupported`, naming it.

### The query engine

`bsonic_core::mql` evaluates MongoDB's query language over BSON documents, owned (`Document`)
or raw (`RawDocument`), without I/O: filters (`filter`), update operators, replacements and
upserts (`update`), the sorts, skips and limits of finds (`find`, `order`), projections
(`projection`), aggregation expressions (`expression`) with their accumulators
(`accumulator`), aggregation pipelines (`pipeline`), and the values of `distinct`
(`distinct`). The in-memory backend is built on it
([ADR 0008](adr/0008-query-engine-differential-tests.md)).

* It answers as the MongoDB release it follows (`mql::Version`, 7.0 or 8.0), errors included:
  the server's code and message (`mql::Error::Server`).
* What it does not implement it refuses with `mql::Error::NotImplemented`, naming the operator.
* Values compare in the server's order of types (`compare`), with the server's numeric
  comparisons and decimal arithmetic (`decimal`) and through a `Collator`. Where the server's
  algorithms show in its answers (the order of equal sort keys, the modified count of an
  update), the engine runs the same algorithms (`sort`), and it optimizes expressions before
  they run as the server does, so that errors in their constant parts are errors of the request.
* Documents a projection or a stage changed keep the places of the fields it removed
  (`document`), as the server's documents do until they are written out: a later stage that
  sets such a field puts it back in its place.
* Pipelines run as the server runs them: parsed in its passes, optimized by its rules (a
  `$match` moves ahead, a `$sort` takes in a `$limit`, ...), their first stages handed to the
  query layer, and the documents pulled through the other stages one at a time, so that a
  failing pipeline fails on the same document with the same error. Stored documents are read in
  place until a stage changes them (`dependencies` works out which fields the stages read).
* MongoDB 8.0 runs the `$group` and `$lookup` stages at the front of most pipelines in its
  slot-based engine, whose answers differ from the classic engine's in arithmetic, errors and
  accumulators: the engine decides as 8.0 does which stages run there, and answers as that
  engine does (`expression::slots`, `Engine`).
* Differential tests (`crates/bsonic-core/tests/mql_differential`) hold it to real 7.0 and 8.0
  servers, and [docs/parity](parity/README.md) records their answers.

## Pipelines

### A write (`collection.insert_one(document)`)

1. Python: `Collection.insert_one` gets the native client (connecting on first use) and calls
   `CoreClient.insert_one(database, collection, document)`.
2. Binding, on the calling thread: `codec::encode` writes the mapping straight into a BSON
   buffer, an `_id` first when the document has none (a new ObjectId; the caller's dict is not
   changed). Values BSON cannot store raise `InvalidDocumentError` naming their path
   (`document.tags[1]`) before anything is sent.
3. The future runs on the Tokio runtime: the core checks the client is open, starts the
   operation's metrics, and calls the backend under the client's `timeout`.
4. The driver selects a server, checks out a connection, sends the command (retrying once
   after a network error or failover where MongoDB makes that safe).
5. The outcome becomes a `Deferred` (a closure that builds the Python result or exception),
   queued on the event loop's port; the loop's thread builds the `InsertOneResult`'s id, or
   the exception with its attributes (`.code`, `.index_name`, ...).
6. Python delivers the events the call caused (`operation.slow`) before it returns.

Every operation enters the core through `Client._call(operation, target, perform)`. When nothing
observes operations (no middleware, collector, OpenTelemetry SDK or listener of `operation.*`), it
is step 1's plain call. Otherwise it runs the middleware, starts a span, and passes the call a
`CallStats` that the core fills in a task-local scope (attempts counted from the driver's
connection checkouts, documents and bytes from what the call sent and read); the resulting
`OperationRecord` goes to the span, the metrics, the active collectors and `operation.succeeded`
or `operation.failed` ([ADR 0016](adr/0016-observability.md)).

### A query (`collection.find(filter, ...)`)

1. `find()` checks its arguments and returns a `Cursor` at once; nothing is sent until the first
   document is read.
2. The first read runs `CoreClient.find`: the driver's raw batch cursor returns the server's
   first reply, whose `firstBatch` is handed over as one raw BSON array.
3. The binding decodes the batch on the loop's thread, in steps of about 5 ms (`BatchDecoder`):
   key strings are created once per batch and shared by its documents. The loop runs other
   tasks between the steps. `find_raw_batches()` skips the decoding: each batch reaches Python
   as a `RawBatch`, the server's reply as it came.
4. Each further batch is a `get_more` (`CoreCursor.next_batch`). An exhausted cursor is closed
   on the server already; a cursor closed early (`close()`, `async with`, garbage collection)
   is killed on the server in the background.

### A transaction (`client.run_transaction(function)`)

1. Python: `run_transaction` starts a `Session` (nothing is sent yet), checks its options, and
   starts the native session (`CoreClient.start_session`) and a transaction on it
   (`CoreSession.start_transaction`): the driver backend refuses it on a standalone server.
2. `function(session)` runs; each operation given `session=` takes the session's turn in the
   core and passes its `SessionPort` to the backend, which sends it with the transaction's
   number (the first one with `startTransaction`).
3. The commit runs on a Tokio task of its own. Python applies MongoDB's retry rules
   (`python/bsonic/session.py`): the function again after `TransientTransactionError`, only the
   commit again after `UnknownTransactionCommitResult`, until `timeout`; each retry emits
   `transaction.retry`. An exception, or cancellation, aborts the transaction.
4. Leaving the session ends it in the core: the driver's server session goes back to its pool.

### A transaction of models (`async with client.transaction() as tx:`)

1. Python: each `tx.*` call checks its write (actions, conditions, the model) and registers it;
   nothing is sent.
2. When the block ends, `commit()` runs `client.run_transaction` with a function that prepares
   the writes on its first run (hooks, validators, encodings, version tokens) and sends them on
   each: one `bulk_write` per database, ordered, in the session. A write that matched nothing is
   explained by a read in the transaction; one that MongoDB refused (which aborted the
   transaction), by a read outside it. Either raises `TransactionCanceledError`, which aborts.
   Then the updated instances are read in the transaction, one `find` per collection.
3. The retries are `run_transaction`'s, and run the function again: it sends the same prepared
   writes, so no hook runs twice. After the commit, each instance takes what its write left it,
   then the `after_*` hooks run; when the commit's outcome is unknown, each instance remembers
   its write for its next write to settle.

### A change stream (`collection.watch()`)

1. `watch()` checks its arguments and returns a `ChangeStream` at once. Entering it (or its first
   read) runs `CoreClient.watch`: the driver backend sends an `aggregate` with a `$changeStream`
   stage and keeps the first reply, which holds the token of the start.
2. Each read takes a batch (`CoreChangeStream.next_batch`, a `getMore` that the server answers
   when changes come or `max_await_time` ends), decoded in steps like a cursor's, with the
   token after it. Python hands the changes out one at a time and moves `resume_token` past
   each: the change's `_id`, then the batch's token once the batch is read.
3. After a resumable error the backend sends the `aggregate` again from the last token, inside
   the same read. An invalidation, or another error, ends the stream.

### A model's change stream (`client.model(Order).watch()`)

1. `watch()` (`python/bsonic/changes.py`) checks what the model's documents can tell (images
   declared with `change_stream_images=True`, entities of a subclass) and returns a
   `ModelChangeStream`, which reads raw batches as `watch_raw_batches()` does, with bsonic's
   `$match` first and `$changeStreamSplitLargeEvent` last. `client.watch(Order, Payment)` opens
   the stream of their collection, database or deployment, and routes events by namespace.
2. Each event is split by `change.rs`: the event decoded without its documents, and the bytes of
   its images, key and updated fields. A subclass's stream peeks at the image's type attribute
   and drops other entities' changes; the repository's plan decodes the images, and the fields'
   value kinds the key and the updated fields, by stored path (`decoder.rs`, `decode_fields`).
   Fragments of a split event are joined before the change is handed out, and the resume token
   moves only past whole changes ([ADR 0022](adr/0022-model-change-streams.md)).

### A GridFS upload and download (`bucket.upload(name, data)`, `bucket.download(id)`)

1. `upload()` (`python/bsonic/gridfs.py`) reads the source a piece of 1 MiB at a time and hands
   each to `CoreGridFSUpload.take`, which cuts it into chunks whose documents the core builds
   straight into BSON (`bsonic_core::gridfs::Upload`). Once about 8 MiB of them are ready,
   `flush()` writes them (`insert_many`, ordered), and at the end `insert_file()` writes the files
   document, which makes the file visible. Each write runs in a task of the core's own, so that a
   cancelled caller leaves it running and the upload knows what it stored: an abort (a
   cancellation, or a source that raised) waits for it, then deletes the chunks and a files
   document that may have been written. Before a bucket's first write in the process, the bucket
   creates its indexes when its files collection is empty.
2. `download()` reads the files document, then `CoreGridFSDownload.open` sends a `find` of the
   chunks it needs, in batches of about 8 MiB; each batch is checked against the files document
   (each chunk's `n` and size) and handed to Python as a list of `bytes`, sliced from the batch
   the server sent. Outside a session, the next batch is read (`getMore`) while the caller handles
   one ([ADR 0039](adr/0039-gridfs-buckets.md)).

### Conversion

The binding converts between Python and BSON through `codec.rs`'s interface only: `encode`,
`decode_document`, `decode_value`, and batches with `BatchDecoder` (in steps) or `decode_batch`
(at once). The client and the bridge do not know how documents become Python objects. `RawBatch`
(`raw.rs`) keeps a batch as the server sent it, for Python code that wants the bytes.

### Models

A model class's schema (`_schema.py`) resolves each field's annotation once, when the class is
created: the check that assignments run, and the *kind* that Rust stores the values as. It
defines the class's `DocumentPlan` (`plan.rs`) with the fields' stored names, kinds and
defaults, and the plans of the documents it embeds ([ADR 0010](adr/0010-models-in-slots-built-by-rust-plans.md)):

* **Decoding** (`decoder.rs`) reads a document's bytes in place and builds the instance: each
  value is checked against its field's kind as it is converted, defaults fill missing fields,
  undeclared keys go to a slot of their own, and the entity of a polymorphic model picks the
  class. Neither `__init__` nor validation runs. A document that does not fit raises
  `DocumentDecodeError` naming every field that does not, without values.
* **Encoding** (`encoder.rs`) writes an instance's fields in declaration order, the id first,
  checking each value against its kind (lists appended to after validation, say) and refusing
  keys that MongoDB would read as operators or paths.
* **Constructors** (`models.py`): a concrete class compiles an `__init__` of its own as its
  first instance is built, written out for its fields (keyword parameters, as `dataclasses`
  writes them): the same steps and checks as the generic one, except that a value its field's
  check would return as it is (`_schema.exact_test`: an exact `str` for a `str` field, say) is
  set without calling the check. A class that defines `__init__` keeps it. The metaclass answers
  `inspect.signature()` from the schema (keyword-only fields, their defaults and types), so a class
  shows the same signature before its first instance as after.
* **Instances** are built and read through `instance.rs` only: `object.__new__`,
  `object.__setattr__` and `object.__delattr__` on the instance's slots, and attribute reads. No
  `unsafe` code touches objects: both crates forbid it ([ADR 0018](adr/0018-no-unsafe-code.md)).
* **Pydantic models** (`_pydantic.py`) have the same plans, built from pydantic's fields and
  their `Annotated` markers ([ADR 0020](adr/0020-pydantic-models.md)). The decoder builds an
  *exact* model as `model_construct()` does (its `__dict__`, fields set, extra values and
  private attributes); for the others it hands pydantic's validator a dict of the values it
  decoded, one document at a time. Their values live in `__dict__`, and bsonic's own state in
  slots of `PydanticModel`. Types that bsonic does not store itself, and that have no codec of
  their type, are codecs that store pydantic's JSON form of the value.
* **Codecs of types** (`__bsonic_codec__` on a class, `bsonic.register_codec()`;
  [ADR 0040](adr/0040-codecs-declared-once-per-type.md)): the schema gives a field of such a
  class, at any depth, the spec that a field's own codec makes, so the plans encode and decode it
  and typed conditions encode their values through it. `codec.rs` calls `codecs.encoding_codec()` for
  a value that it would otherwise refuse (documents without a model, `Any` values), and encodes
  what the codec returns with keys checked. The registry (`_registered` in `codecs.py`) is the
  third piece of module state bsonic keeps on purpose, after the default client and the delete
  rules' cache.
* **Lifetime**: a plan holds its class, and the class holds its plan through its schema. Plans
  show Python's garbage collector every object they hold (`__traverse__`), so a model class that
  nothing else refers to (one defined in a function, say) is freed with its plan. The class is
  in every such cycle, so the collector breaks it by clearing the class: plans need no `__clear__`.

### Queries and updates

A model's class attributes are `Path`s (`expressions.py`), which know their field and its
`TypeSpec`. Comparing a path or calling one of its methods checks the value at once, with the
field's type (conditions) or its type, constraints and validators (update actions), and encodes
it with the field's kind (`ValueKind` in `encoder.rs`) into an `EncodedValue`: one BSON value,
stored exactly as a document of the model stores it (sets sorted, timedeltas in milliseconds,
dates at midnight UTC), which `codec.rs` writes as it is wherever it lands in a command.

Conditions are trees (`&`, `|`, `~`, `elem_match()`) compiled into a filter only when one is
needed, in a context that knows whether paths are absolute, relative to the elements of an array
(`elem_match()`, `pull()`, `where()`) or part of an update. Filters always use explicit operators
(`$eq` for equality), and a constant in an expression is a `$literal`. Update actions compile
into the update document, its `arrayFilters` (one per `where()`, named `l0`, `l1`, ...) and its
*guards*: conditions that keep a field within bounds that depend on the stored value, which the
update adds to its filter.

### Repositories

`client.model(User)` (`repository.py`) is the repository of a model on a client. It resolves the
collection once and reads and writes through the `Collection`'s methods, so what applies to
collections (concerns, events, metrics, sessions) applies to models too
([ADR 0014](adr/0014-repositories.md)). A repository of a session (`session.model(User)`) has a
collection that runs every operation in the session, and binds what it reads and writes to
itself until the session ends; instances bound to it then write through its clone without the
session (`_outside()`).

`User.get(client, ...)`, `User.find(client, ...)`, `User.aggregate(client)` and
`User.create(client, ...)` call `client.model(User)`. Called without a client, they take the
innermost `bsonic.use(client)` scope (a `ContextVar` in `client.py`), else the process-wide
`bsonic.set_default_client(client)` (one module-level reference, the only global mutable state
bsonic keeps on purpose), and raise `TypeError` before any I/O without either
([ADR 0026](adr/0026-a-default-client-for-model-calls.md)). The methods of unbound instances go
through `client.model()` of that client, which binds them; a default never replaces the
repository an instance is bound to.

* **Reads** fetch raw BSON (`find_raw_batches()`, `find_one` of raw bytes) and decode it with the
  class's plan, which binds each instance to the repository and keeps the document's bytes in
  slots. A query (`query.py`) compiles its conditions into one filter when it is read; its cursor
  keeps the next batch in flight in a task of its own (`_ReadAhead`). `only()` and `exclude()`
  send a projection and decode partially (fields not read stay empty), `read_only()` decodes
  without keeping the bytes, and each instance records how it was read in its `_bsonic_read`
  slot, which `save()`, `put()`, `create()` and `update()` consult; `project()` and `raw()` read
  into a smaller class's plan or into `RawDocument`s (`ProjectedQuery`;
  [ADR 0029](adr/0029-partial-and-shaped-reads.md)).
* **Writes of one document** run the hooks and validators, set the automatic fields, encode the
  instance in Rust and send one command, whose filter holds the id, the version read, the
  condition and the guards. `save()` sends the difference that `diff_documents()` (`encoder.rs`)
  computes between the new encoding and the stored bytes. When a filter matches nothing, one
  read by id from the primary tells which error to raise.
* **Aggregations** (`aggregation.py`) are immutable builders of a pipeline. Each stage is
  compiled when it is added, against the shape of the documents there: the model's, a lookup's
  model under the field it added, the result model of `into()` or `project()`, or none after a
  `group()` (`F()` paths only). Results are read as raw batches and decoded by the result
  model's plan, unbound ([ADR 0024](adr/0024-model-aggregations.md)).
* **Indexes and shard keys** (`indexes.py`) are resolved from the model's declarations into
  stored keys, names and partial filters, checked when the class is created and compared with the
  collections' by `client.ensure_indexes()`. Writes turn duplicate key errors into
  `UniqueConstraintError`s that name the declared fields, and filter writes of an instance on its
  shard key ([ADR 0015](adr/0015-indexes-declared-on-models.md)).
* **Delete rules** (`_delete_rules.py`) are checked when the schema of the class that declares
  them is built, and found by walking the model classes that exist (the registry of
  `declared_models()`), again once a model class was created. A delete whose model they refer to
  (the repository's, a query's, a transaction's) plans them by reading what they reach and sends
  their writes through the repositories of the models that hold the references, in a transaction
  with the delete; batches refuse them ([ADR 0038](adr/0038-delete-rules-of-references.md)).
  Fields that own GridFS files (`owns_files=`) are rules of their own model: a delete reads the
  ids of the files with those of the documents it deletes, and deletes the files once the delete
  is applied, after the commit of its transaction (`Session._on_commit`), reporting a failure
  with an event rather than raising ([ADR 0058](adr/0058-files-that-documents-own.md)). A rule
  with `hooks=True` reads the documents it reaches whole, runs their `before_*` hooks as it is
  planned and keeps their `after_*` hooks for when the delete applied (`Applying.run_after`)
  ([ADR 0059](adr/0059-hooks-of-the-documents-a-delete-rule-reaches.md)).
* **Batches and transactions** (`batch.py`, `transactions.py`) take the same prepared writes
  (`_Prepared`: the request and what its answer means) and send many in one `bulk_write`: a
  batch outside any session, each write with its outcome; a transaction in its session, where
  a write that fails aborts the rest ([ADR 0023](adr/0023-model-transactions.md)).

### Events

The core records events in a bounded buffer (`EventBus`), only of the kinds some hook or logger
wants (one atomic load for the others). The driver's connection pool and server monitoring
events become `pool.*`, `server.*` and `topology.changed` events, and per-server pool counters;
command monitoring is never enabled, since commands carry documents. A connection checkout starts
each attempt of an operation, in its task: the core counts them, and reports the attempts beyond
the commands an operation sends without a retry (one, or each command bsonic splits a large
`insert_many` or bulk write into) as `operation.retried`. Python drains the buffer after every call and, inside `async with`,
from a task woken by `wait_events`. Rust threads never call into Python.

## Invariants

These are relied upon across layers; tests cover each of them.

1. **Values never become operators.** The core refuses an update whose top-level keys are not
   all update operators, a pipeline stage that is not one `$stage` key, and a replacement with
   `$` keys, so that data is never read as an update and an update never replaces a document.
   Filters, updates and pipelines are MongoDB's syntax, sent as given: values from user input
   go in `{"$eq": value}` (filters) or `{"$literal": value}` (expressions), as the guides and
   examples show. Models refuse keys that start with `$` or contain `.` in every value they
   write (except the keys of a document another writer stored, which a write of the instance
   that read it leaves as they are), and typed paths build their filters and updates themselves, with every value checked
   by its field. The keyset cursors of pages, which API clients hand back, supply operands only.
2. **Fail fast before I/O.** Arguments (types, ranges, names of databases and collections),
   documents (BSON types, NUL characters, nesting, 64-bit integers) and settings are checked
   locally, with messages that say what to change.
3. **No hidden I/O on import or construction.** Importing does nothing but load the native
   module; a `Client` checks its settings and creates its connection pool on first use.
4. **Everything is bounded.** The event buffer (`event_buffer`), the connection pool
   (`max_pool_size`), each operation (`timeout`, `server_selection_timeout`), closing a client
   (5 s for async event hooks, and 5 s for the backend to stop, `SHUTDOWN_WAIT`), nesting (100
   levels) and the key cache of a batch (4096 keys) have limits; overflow is reported
   (`events.dropped`, `client.hooks_timed_out` for hooks still running, and
   `client.close_timed_out` for a backend still stopping), never silent.
   Time is bounded too: the keys of documents are data, which users may choose, so what looks
   them up hashes them with a random key (std's `RandomState`; `plan::FxMap` is for names that code
   declares) and compares them whole, and takes time in proportion to the document
   (`tests/unit/test_hostile_keys.py`).
5. **Writes are acknowledged.** `w=0` is refused: every write's outcome is reported. A write
   that was sent and got no answer (a broken connection, the client's `timeout`, a retry that
   failed too) raises `WriteOutcomeUnknownError`, and bsonic never sends it again by itself
   ([ADR 0021](adr/0021-unknown-write-outcomes.md)).
6. **Errors are actionable and keep the server's code.** Errors carry `.code`, `.code_name`,
   `.labels` and `.retryable`; messages name the operation and the index of a duplicate key, and
   bsonic's own text never quotes document values other than an `ObjectId` `_id`, which is never
   personal data and names the document (`.key_value` carries the key, `.id` any other id). The server's
   message, kept in the errors it returned, may quote them; events and telemetry never carry it.
   An exception of the application's own code that a refusal reports (a discriminator function's,
   a codec's other than a `ValueError` or `TypeError`) is named by its class and chained as the
   error's `__cause__`, which tracebacks (`logger.exception()`, error trackers) print with its text.
7. **Documents read back as stored.** Every BSON type maps to one Python type and back
   ([ADR 0005](adr/0005-bson-type-mapping.md)); key order is kept; datetimes are aware and in
   UTC. A model instance holds what its annotations declare: values are checked when they are
   assigned and when they are read, and keys no field declares are kept and written back.
8. **Events and telemetry are cheap when unused.** A disabled kind costs one atomic load in
   Rust; Python builds an event only when logging or a hook wants it (`EventDispatcher.wants`).
   An operation nothing observes gathers no statistics and builds no record or span (`_call`),
   and without an OpenTelemetry SDK bsonic builds nothing for it.
9. **Fork safety.** One Tokio runtime per process; a forked child gets a fresh runtime and new
   ObjectId randomness, and clients that connected before the fork (a client connects on its
   first use: one the parent created and never used connects in the child), cursors opened
   before it and in-memory stores created before it refuse to work in the child (closing them
   there closes nothing: the connections are the parent's). A
   child never waits for a lock that a thread of the parent may have held at the moment of fork():
   that thread is not in the child, and the lock stays held for good. What the runtime's threads
   lock, the child replaces instead of resetting (`bsonic_core::fork::PerProcess`: the trackers of
   cancelled calls and detached writes, and the registry of event loops, a Python object: on
   free-threaded Python a thread waiting for an object's lock may be handed it and not yet run as
   fork() comes), and the runtime's lock is taken only by threads attached
   to Python, which fork() leaves with nothing held. The binding's caches of Python objects and
   interned strings are `once::Cache`s and its `intern!` (`crates/bsonic-py/src/once.rs`), never
   PyO3's `PyOnceLock` or `intern!`, which mark a cell as being filled while they wait for the GIL,
   so that a fork in between leaves the child waiting for it forever. The Python locks of the
   codec registry and of schema builds (`codecs._REGISTERING`, `_schema._BUILD_LOCK`) are taken
   before fork() and released after it in both processes (`os.register_at_fork`), in the order
   `register_codec()` takes them.
   `tests/unit/test_runtime.py` forks while cancelled writes end, while other threads register
   event loops, while the first call runs and while another thread registers a codec.
10. **Clean interpreter exit.** An `atexit` hook stops the runtime before finalization; later
    awaitables raise `ShutdownError` (`tests/integration/test_lifecycle.py`).
11. **Secrets and payloads are never logged.** Events, spans, metrics, usage records and
    middleware requests carry operation and command names, namespaces, addresses, codes, counts
    and durations, never documents, filters, updates, pipelines or the server's error messages
    (which quote values); `repr(client)`, events and configuration errors hide passwords and
    secret options of the connection string (`tests/integration/test_telemetry.py` searches all
    of them for a sentinel value).
12. **One version.** The workspace version in `Cargo.toml` is the version of both crates and of
    the Python package (`scripts/check_consistency.py`).

## Concurrency model

* One Tokio runtime per process (`runtime.rs`), created on first use, with
  `BSONIC_WORKER_THREADS` worker threads: by default one while the GIL is enabled, and the number of
  CPUs (from 2 to 4) on free-threaded Python without it. With more than one, Tokio wakes another idle
  worker for each call that comes from an event loop, which costs every command more CPU than a
  second worker saves when the event loops take turns
  ([#138](https://github.com/kalaspuff/bsonic/issues/138)). Clients share it; each client has the
  driver's connection pool (100 connections per server by default).
* Runtime threads never attach to Python. Results are built on the event loop's thread
  ([ADR 0004](adr/0004-asyncio-bridge.md)), for about 5 ms at a time.
* A client is used from any number of tasks and event loops (one per thread, say): asyncio
  primitives of the Python layer are per loop (`LoopLocal`), and what threads change together
  (the native client, the event filter and routes) changes under a `threading.Lock`. The
  process-wide default client is one reference that an assignment replaces; `bsonic.use()`
  scopes are per context, which threads see only when they start in a copy of it.
* Free-threaded Python (3.14t, 3.15t) runs bsonic without the GIL
  ([ADR 0006](adr/0006-version-specific-wheels.md)): the binding's classes are frozen and what
  threads share is behind locks and atomics, so loops on several threads run in parallel. The
  native module is built for each interpreter, not for the stable ABI, under which encoding took
  2.3 times as long and decoding batches a quarter longer.
* Cancelling an awaitable aborts its Tokio task, except a write that may have been sent: that one
  finishes on a task of its own, within the client's `timeout`, and reports its outcome as an
  `operation.cancelled` event ([ADR 0021](adr/0021-unknown-write-outcomes.md)); a write of several
  commands (a bulk write, a large `insert_many`) finishes those it sent and drops the others
  (`bulk::Commands`). A write that
  finished before its caller took the outcome reports it too: the core keeps its report with the
  outcome (`Undelivered`) until the event loop hands it over, and `Client._call` reports one that
  the loop handed over to a task cancelled before it resumed. Until a cancelled call's task has
  stopped and its detached write has ended, both are tracked (`tracker::detached_writes` in the core,
  the cancelled calls in the binding): the read that settles an instance's cancelled write waits
  for them (`_core.cancelled_writes_ended()`), so that it sees what the write did. A cursor read by
  several tasks fetches one batch at a time and hands each document to one task. Cursors and
  change streams fetch each batch in a task of their own, which a read waits for with
  `asyncio.wait()`: a cancelled read leaves it to the next read (the server has moved past the
  batch, which aborting it would lose), and the next operation in the cursor's session waits
  for it.

## Extension points

* **Backends:** implement `bsonic_core::backend::Backend` (and `CursorPort` for cursors) and
  create a client with `Client::with_backend`, as the in-memory backend does.
* **Events:** add a kind to `event_kinds!` in `crates/bsonic-core/src/events.rs` and to
  `EventKind` in `python/bsonic/events.py`, then run `scripts/generate_reference.py`. A kind that
  only the Python layer emits goes after the Rust ones in `EventKind`, and in `PYTHON_EVENT_KINDS`
  (`python/bsonic/events.py`) with its level and description; `scripts/check_consistency.py`
  checks both.
* **Field types:** a `Kind` in `crates/bsonic-py/src/plan.rs` (parsed from what `_schema.py`
  builds), its decoding and encoding, and its check and spec in `_schema.py` (AGENTS.md has the
  checklist). Types that need no Rust go through a codec (`bsonic.Codec`).
* **Operations:** add a `Backend` method, a `Client` method (with its `Operation` for metrics,
  and `metrics::read`, `sent` and `written` for what it moves), the binding method (with
  `stats=None`), the stub, the Python wrapper (through `Client._call`, with its command in
  `telemetry.COMMANDS`), tests and docs (AGENTS.md has the checklist).
* **Model operations:** the model layer wraps an operation that sends several commands in
  `client._model_span(Model, "save")`, the parent span of their commands; a repository's
  collection names the model on every command (`Collection._model`).

## Where things live

| Concern | Place |
| --- | --- |
| Settings and their validation | `crates/bsonic-core/src/config.rs`, `python/bsonic/client.py` |
| Error classification | `crates/bsonic-core/src/backend/driver/errors.rs` |
| Request validation | `crates/bsonic-core/src/validate.rs`, `python/bsonic/collection.py` (arguments) |
| BSON ⇄ Python | `crates/bsonic-py/src/codec.rs`, `python/bsonic/types.py` |
| Model classes, fields and validation | `python/bsonic/models.py`, `python/bsonic/attributes.py`, `python/bsonic/_schema.py` |
| The public description of a model class (`bsonic.schema_of()`) | `python/bsonic/schema.py` |
| Pydantic models | `python/bsonic/_pydantic.py` (and the `pydantic` parts of the plan, decoder and encoder) |
| Model documents ⇄ instances | `crates/bsonic-py/src/{plan,decoder,encoder,instance}.rs` |
| Typed paths, conditions, sort keys and update actions | `python/bsonic/expressions.py` |
| Repositories, queries and pages | `python/bsonic/repository.py`, `python/bsonic/query.py` |
| Aggregations of models | `python/bsonic/aggregation.py` |
| Change streams of models | `python/bsonic/changes.py`, `crates/bsonic-py/src/change.rs`; in the in-memory MongoDB, `crates/bsonic-core/src/backend/memory/oplog.rs` and `change_stream.rs`, and their stages in `crates/bsonic-core/src/mql/pipeline/change_stream.rs` |
| Indexes, shard keys, views and time series collections of models | `python/bsonic/indexes.py`; in the in-memory MongoDB, `crates/bsonic-core/src/backend/memory/views.rs` and `timeseries.rs` |
| GeoJSON values (`bsonic.geo`) | `python/bsonic/geo.py`; the server's reading of stored geometries in the in-memory MongoDB, `crates/bsonic-core/src/mql/geo.rs` |
| Delete rules of references | `python/bsonic/_delete_rules.py` |
| GridFS buckets | `python/bsonic/gridfs.py`, `crates/bsonic-py/src/gridfs.rs`, `crates/bsonic-core/src/gridfs/` |
| The test deployments, and the MongoDB releases they run | `scripts/mongodb.py`, `tests/conftest.py`, `tests/integration/conftest.py` |
| The query engine and its parity | `crates/bsonic-core/src/mql/`, `crates/bsonic-core/tests/mql_differential/`, `docs/parity/` |
| The in-memory MongoDB | `crates/bsonic-core/src/backend/memory/`, `crates/bsonic-py/src/memory.rs`, `python/bsonic/testing/` |
| The `bsonic` command, the usage guide and the other pages of the documentation in the package ([ADR 0044](adr/0044-the-documentation-ships-in-the-package.md)) | `python/bsonic/__main__.py` (`[project.scripts]` in `pyproject.toml`), `python/bsonic/AGENT_GUIDE.md`, `python/bsonic/_docs.py`, `scripts/stage_docs.py` |
