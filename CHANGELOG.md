# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/) (0.x: minor versions may contain breaking changes).
Entries are generated from conventional commits with [git-cliff](https://git-cliff.org)
(`cliff.toml`) by the release workflow; edit the generated text if it needs polishing.

## [Unreleased]

### Added

- `bsonic.Client`: an async client of MongoDB deployments (standalone, replica sets, sharded
  clusters) on the official Rust driver, with settings checked at construction, a lazy
  connection pool (100 connections per server by default), `ping()`, databases, collections and
  commands.
- `Collection`: `insert_one`, `insert_many`, `find_one`, `find`, `update_one`, `update_many`,
  `replace_one`, `delete_one`, `delete_many`, `count_documents`, `aggregate`, `create_index`,
  `create_indexes`, `list_indexes`, `drop_index` and `drop`; `Cursor`s read in batches
  (`async for`, `to_list(length)`, `batches()`, `close()`).
- `find_raw_batches()` and `aggregate_raw_batches()`: the server's batches as `RawBatch`es of
  BSON documents, not decoded (`bytes(batch)`, `batch.documents()`, `batch.decode()`).
- BSON conversion in Rust for every BSON type, with `ObjectId`, `Int64`, `Binary`,
  `Timestamp`, `Regex`, `Code`, `MinKey` and `MaxKey`; documents read back as stored.
- Updates without operators, replacements with them and pipeline stages that are not one
  `$stage` key are refused before they are sent.
- Typed errors (`DuplicateKeyError` with its index, `BulkWriteError`, `WriteConcernError`,
  `OperationTimeoutError`, ...) that keep the server's code and labels, say whether a retry may
  succeed and pickle with their attributes.
- Events (`operation.slow`, `pool.*`, `server.*`, `client.*`) logged to `bsonic.*` loggers and
  delivered to hooks with `client.on()`, and metrics per operation (`client.metrics()`).
- `scripts/mongodb.py`: downloads a pinned MongoDB and starts a standalone server, a replica set
  or a sharded cluster for the tests, without Docker. It pins the latest release of each
  supported series (7.0, 8.0 and 9.0; `--server-version 7.0`).
- Support for MongoDB 7.0 and later: CI runs the integration tests on every topology of 9.0 and
  on standalone servers and replica sets of 7.0 and 8.0. `await client.server_version()` returns
  the deployment's version as a `ServerVersion`, which compares with tuples (`>= (8, 0)`).
- Typed models: `bsonic.Model` (a collection's documents) and `bsonic.Document` (embedded
  documents), with fields annotated `Attr[T]` and declared with `field()`, `id_field()`,
  `created_at()`, `updated_at()`, `version()` and `ttl()`. Type checkers (pyright, mypy, pyrefly)
  know the constructor, the values and the paths (`User.age`). Values live in slots, are
  validated on construction and assignment (`ValidationError.errors` lists each `FieldError`;
  each class compiles a constructor for its fields, which takes them as keyword arguments),
  and are stored as their annotations say: `str`, `int`, `float`, `Decimal`, `bool`, `bytes`,
  aware `datetime`, `date`, `timedelta`, `UUID`, `ObjectId`, enums, literals, lists, tuples,
  sets, dicts, embedded documents, optional values, unions told apart by their BSON types, and
  unions of documents told apart by a discriminator. Codecs (`bsonic.Codec`, `UUIDCodec`) store
  other types.
- `Model.from_document()` and `instance.to_document()`: a Rust plan per class reads documents
  straight into instances, checking each value against its field (`DocumentDecodeError` names
  each field that does not fit), and writes them back refusing keys that MongoDB would read as
  operators or paths. Keys no field declares are kept and written back (`bsonic.undeclared()`),
  or refused with `undeclared="forbid"`; renamed fields read their old keys (`read_names=`), and
  `@bsonic.upgrade` classmethods fix documents that do not fit. Polymorphic models (`entity=`,
  `type_attribute=`) read each document as the class its entity names.
- `RawBatch.from_documents()`: a batch of BSON documents, as a cursor returns them.
- Wheels for each interpreter, CPython 3.12 to 3.15 and the free-threaded 3.14t and 3.15t, on
  which bsonic runs without the GIL. Under the stable ABI (abi3), encoding took 2.3 times as long
  and decoding batches a quarter longer, and it has no free-threaded variant before 3.15.
- Sessions and transactions: `client.start_session()` (causally consistent by default;
  `snapshot=True` for snapshot reads) as `async with`, and `session=` on every operation on
  documents, their cursors and `database.command`. A session runs one operation at a time: an
  operation given a session in use raises `ValidationError` at once instead of waiting.
  `session.start_transaction()`, `commit_transaction()` and `abort_transaction()`, and
  `client.run_transaction(function)` (and `session.run_transaction`), typed by the function's
  result, which retries as MongoDB's drivers do for up to `timeout` (120 s): the function again
  after `TransientTransactionError`, only the commit after `UnknownTransactionCommitResult`,
  and never the function after a commit whose outcome was unknown. It raises
  `TransactionConflictError` or `WriteOutcomeUnknownError` when it gives up, emits
  `transaction.retry` for each retry, and aborts the transaction when its task is cancelled.
  Transactions and snapshot reads on a standalone server raise `UnsupportedTopologyError`
  (MongoDB's code 20, or 123 for snapshot reads), which says to run a replica set; transactions
  read from the primary whatever the client's read preference
  ([ADR 0009](docs/adr/0009-sessions-and-transactions.md)).
- Change streams: `collection.watch()`, `database.watch()` and `client.watch()` return a
  `ChangeStream` of change events (`async for`, `try_next()`, `async with`), with a pipeline,
  `full_document` (`"update_lookup"`, post-images), `full_document_before_change`
  (pre-images), `resume_after`, `start_after`, `start_at_operation_time`, `batch_size`,
  `max_await_time` and `show_expanded_events`. `stream.resume_token` moves past each change read
  (and with the server's token while nothing changes). Streams resume by themselves after a
  failover or a network error, as MongoDB's drivers do (`change_stream.resumed`), end with an
  invalidation, and raise `UnsupportedTopologyError` (code 40573) on a standalone server.
  `watch_raw_batches()` hands over the server's batches as `RawBatch`es
  ([ADR 0011](docs/adr/0011-change-streams.md)).
- Read preference, read concern and write concern on a database (`client.database(name,
  read_concern=...)`), a collection (`database.collection(name, ...)`, `with_options(...)`) and a
  call (`find(..., read_preference=...)`, `insert_one(..., write_concern=...)`), the narrowest
  one applying, without another connection pool. `bsonic.ReadPreference` (`.secondary(tags=[...],
  max_staleness=120)`, ...) adds tag sets and a staleness limit to the five modes, whose names
  still work. Everything is checked before anything is sent: an unknown mode or level, a
  staleness under 90 seconds, tags with `"primary"`, `w=0`, a call's settings in a transaction
  (`ValueError`), and read concerns `"available"` and `"linearizable"` in causally consistent
  sessions (`ValidationError`). Snapshot sessions read with `"snapshot"` whatever the client's,
  database's or collection's level, and refuse a call's other level
  ([ADR 0013](docs/adr/0013-read-preference-and-concerns.md)).
- Typed query paths: a model's paths build conditions (`User.age >= 18`, `&`, `|`, `~`,
  `is_in()`, `exists()`, `contains()`, `size()`, `elem_match()`, `starts_with()`, `ends_with()`,
  `contains_text()`, and `regex()` of a `LiteralString`), sort keys (`desc()`, `asc()`) and update
  actions (`set()`, `remove()`, `increment()`, `mul()`, `min()`, `max()`, `append()`, `push()`,
  `pull()`, `pop_first()`, `add()` and `discard()` on sets, `set_on_insert()`, and elements by
  index, `each()` and `where()`). Values are checked by their field when the condition or action
  is built and encoded as the field stores them, equality is always `$eq`, and values never
  become operators. Update actions carry guards, conditions that keep bounds which depend on the
  stored value. `bsonic.F()` names undeclared keys, `bsonic.path()` takes a path an API client
  chooses through an allowlist, and `raw_filter()`, `raw_update()` and `raw_pipeline()` mark raw
  MongoDB ([Queries and updates](docs/guides/queries.md)).
- Repositories: `client.model(User)` reads and writes a model's documents, in the database its
  class names or the client's default (`Client(default_database=...)`, else the connection
  string's), under `Client(collection_prefix=..., collection_names=...)`.
  `get()`, `get_or_raise()`, `exists()`, `refresh()` and `batch_get()` read by id; `find()` builds
  an immutable `Query` (`filter`, `sort`, `limit`, `skip`, `batch_size`, `prefetch`, `hint`,
  `comment`, `timeout`) that iterates with the next batch read ahead, closes its server cursor
  when `async with query.cursor()` ends (a cancelled read leaves the batch on its way to the next), and has `first()`, `one()`,
  `all()`, `count()` and `exists()`. `page()` and `after()` page with keyset cursors that follow
  MongoDB's sort order (nulls included) and refuse sorts whose order no range condition can
  follow. `create()` never overwrites a document (`DocumentAlreadyExistsError`), `put()` replaces
  one, `save()` sends `$set` and `$unset` of what changed, filtered on the version read
  (`VersionConflictError`), `update()` applies typed actions with their guards and returns the
  stored result (`returning=False` sends `updateOne`), upserts complete the documents they create,
  `delete()` returns what it deleted, and every write of one document takes `condition=`
  (`ConditionalCheckFailedError`, with the stored document). `find_one_and_update()`,
  `find_one_and_delete()`, `update_many()` and `delete_many()` write by filter. Automatic fields
  (`created_at()`, `updated_at()`, `version()`) are set on each write, `immutable=True` fields
  cannot change once stored, hooks (`before_save`, `after_load`, ...) run around reads and
  writes, `on_decode_error=` (`"raise"`, `"skip"` with a `document.skipped` event, or a function)
  says what a query does with a document that does not fit, and the repository of a polymorphic
  subclass sees only its entities' documents. Instances that a repository read or wrote write
  themselves (`await user.save()`, `user.increment(User.visits)`), and `User.get(client, id)`,
  `User.find(client, ...)` and `User.create(client, **values)` reach the repository through the
  class. `bsonic.Repository[User]` subclasses hold the queries of an aggregate
  ([Reading and writing models](docs/guides/repositories.md),
  [ADR 0014](docs/adr/0014-repositories.md)).
- Indexes and shard keys declared on models: `field(unique=True)`, `field(index=True)`,
  `bsonic.ttl()` and `bsonic.Index(...)` class attributes (keys by field name or dotted path,
  `bsonic.desc()`, `bsonic.hashed()`, `partial_filter=` as a condition, `collation=`,
  `expire_after=`), checked against MongoDB's rules when the class is created and named as MongoDB
  names them (with a hash of the partial filter and collation where there is one).
  `client.ensure_indexes(*models)` creates what is missing, adopts an index with the declared keys
  and options under another name, leaves undeclared ones alone, and raises `IndexConflictError`
  before any change when an index differs (`modify=True` changes a TTL or `hidden` in place);
  `client.plan_indexes()` reports what it would do. Optional unique fields, and unique keys under
  optional embedded documents or arrays, are unique among the documents that have a value (a partial
  filter on their types, which their equality conditions carry too, so that lookups use the index),
  and a subclass's indexes cover its entities. Writes that a unique index refuses raise
  `UniqueConstraintError`, which names the fields and the index and holds the value in `.value`.
  `get_or_create(filter, **values)` finds or creates a document in one upsert, for filters of
  equality on a unique index's fields. `bsonic.ShardKey(...)` makes its fields immutable and filters
  every write of an instance on them, calls by id take its values as keywords (`get(order_id,
  customer_id=...)`), `findAndModify` without the whole shard key is refused on MongoDB 7.0 before
  any request, unique indexes must start with it, and `client.shard_collection(Model)` shards a
  collection on test clusters. `query.hint()` takes a declared index
  ([Indexes](docs/guides/modeling.md#indexes), [ADR
  0015](docs/adr/0015-indexes-declared-on-models.md)).
- Observability on dynamoxy's model: OpenTelemetry spans and metrics (`pip install
  'bsonic[otel]'`; `Client(telemetry=bsonic.Telemetry(...))`, recorded once the application
  configures an SDK): a `CLIENT` span per command in OpenTelemetry's database conventions for
  MongoDB (`find users`, `getMore users`, ...; never the query's values), `transaction` and
  `run_transaction` spans, a `User.save` span around the commands of each model operation that may
  send several (a write and the read that says why it was refused, a batch, a query's `all()`),
  `db.client.operation.duration`, returned rows, documents written,
  bytes, retries and the connection pools' `db.client.connection.*` metrics.
  `bsonic.collect()` records each operation's duration, attempts, documents and bytes read and
  written, and errors (`usage.summary()`); `client.use(middleware)` runs code around every
  operation (refuse, time, audit, repeat); `client.metrics().pools` reports each server's pool.
  New events: `operation.succeeded` (debug), `operation.failed`, `operation.retried`,
  `topology.changed` and `client.close_timed_out`. None of them carries document contents,
  filter values, the server's error messages or credentials. With telemetry off an operation
  costs about 0.45 µs more Python (2.6 µs end to end on a 150 µs round trip on the sandbox VM;
  `scripts/benchmark_telemetry.py`, [ADR 0016](docs/adr/0016-observability.md)).
- Batches: `batch_create()`, `batch_put()` and `batch_delete()` of a repository, and
  `client.batch_writer()`, which collects `create()`, `put()`, `save()`, `update()` and `delete()`
  of instances of any models and sends them when its `async with` block ends (or at `flush()`).
  Each write is prepared and explained as the repository's method of the same name does it, and
  the batch goes in one call: one `bulkWrite` command on MongoDB 8.0 and later; before 8.0, an
  `insert_many` per collection and a request for each other write, so that every write still gets
  its own outcome. Inserts alone go as an `insert_many` per collection on every version. A batch
  writer that writes to several databases sends an operation for each, so that middleware sees
  the database of every write. Batches are unordered unless `ordered=True`, which stops at the
  first write that fails, one that matched nothing too. They are not atomic: they return a
  `BatchWriteResult` (`.created`, `.replaced`, `.updated`, `.deleted`), or raise `BatchWriteError`
  with each failed write and its error (`.failed`), the writes not sent (`.unsent`), what was
  written (`.result`) and a `.write_concern_error`. A write whose request lost its answer (or that
  the client's timeout cut short) fails with `WriteOutcomeUnknownError` and is not sent again
  ([Batches](docs/guides/repositories.md#batches), [ADR 0017](docs/adr/0017-batch-writes.md)).
- An in-memory query engine in the Rust core (`bsonic_core::mql`), on which the in-memory MongoDB
  runs: filters (`$expr` included), update operators, replacements and upserts, the sorts, skips and
  limits of finds, find projections with the aggregation expressions they compute, and aggregation
  pipelines (`$match`, `$sort`, `$skip`, `$limit`, `$project`, `$unset`, `$set`/`$addFields`,
  `$replaceRoot`/`$replaceWith`, `$unwind`, `$group`, `$count` and `$lookup`), answering as MongoDB
  7.0 or 8.0 does (errors included, and 8.0's slot-based engine where 8.0 uses it) and refusing what
  it does not implement. Differential tests hold it to real servers of both releases
  ([docs/parity](docs/parity/README.md)).
- `scripts/benchmark.py` measures the client's CPU per call against PyMongo's async client, with
  dicts, dataclasses and pydantic models: reading 100,000 documents into models took 241 ms of
  CPU, against 365 ms for PyMongo's dicts and 1.05 s with pydantic's `model_validate()`
  ([Performance](docs/guides/performance.md)). Both crates forbid `unsafe` code, and a contained
  `unsafe` module for building instances was declined ([ADR 0018](docs/adr/0018-no-unsafe-code.md)).
- An in-memory MongoDB for tests: `bsonic.testing.memory_client()` returns a client of a deployment
  that runs in the process on the query engine and answers what bsonic sends as a MongoDB 7.0 or 8.0
  replica set of one member (or a standalone server) answers it: documents, models, repositories and
  batches (one `bulkWrite` command as 8.0), unique, partial, sparse, hashed and TTL indexes with the
  server's duplicate key errors, cursors, sessions, transactions with snapshot isolation and write
  conflicts, snapshot reads, retryable reads and writes, write concerns, and the `failCommand` fail
  point. What it does not implement (change streams, collations in queries, pipeline-style updates,
  ...) it refuses with `UnsupportedFeatureError`, a `NotImplementedError` that names the operator,
  stage, option or command. `bsonic.testing.inject_fault()` makes commands fail, close their
  connection, lose their answer after the write, report a write concern error or wait;
  `purge_expired()` deletes what TTL indexes say expired; clients share a `MemoryStore`
  (`Client(store=...)`); `capture_events()` collects a client's events. An insert takes about 66 µs,
  against 315 µs on a local `mongod` ([Testing](docs/guides/testing.md), [ADR
  0019](docs/adr/0019-in-memory-mongodb.md)).
- Writes whose outcome is unknown: a write whose request was sent and got no answer (the connection
  failed, the client's `timeout` expired, a retry failed too) raises `WriteOutcomeUnknownError`, not
  retryable, with that failure as its `__cause__`, on every topology; it was a `NetworkError` or an
  `OperationTimeoutError`, which said a retry might succeed. A write cancelled (`task.cancel()`,
  `asyncio.timeout()`) after it may have been sent finishes in the background within the client's
  `timeout` and reports what it did as an `operation.cancelled` event; one not sent yet is never
  sent. The in-memory MongoDB's lost answers and closed connections do the same. A model instance
  remembers such a write of it, and its next write reads the document to settle it: a create, save,
  update or delete that was applied is not sent again, and what a read cannot tell raises
  `WriteOutcomeUnknownError` again until `refresh()` ([Unknown
  outcomes](docs/guides/repositories.md#unknown-outcomes-and-cancelled-writes)). A
  `WriteConcernError`, and the `BulkWriteError` of an `insert_many()` that inserted documents, are
  no longer `.retryable`, whatever their code and labels say: their writes were applied.
- Pydantic models (`bsonic[pydantic]`): `bsonic.PydanticModel` is a pydantic model that is also a
  bsonic model, with repositories, typed paths, saves of what changed with a version check, update
  actions, unique errors, indexes, polymorphic subclasses and batches. Field options are
  `Annotated` markers (`bsonic.Id()`, `Unique()`, `Indexed()`, `StoredName()`, `CreatedAt()`,
  `UpdatedAt()`, `Version()`, `TTL()` and `UseCodec()`); `bsonic.attr(Customer.visits)` types a
  class attribute as its path for type checkers. Plain `BaseModel`s nest as embedded documents (in
  native models too), existing models are stored by subclassing them, and types bsonic does not
  know (`HttpUrl`, IP addresses, dataclasses, ...) are stored as pydantic dumps them to JSON.
  Reads build instances in Rust as `model_construct()` does, or have pydantic validate each
  document when validators, `model_post_init()`, `extra="allow"` or configuration would change
  what reading gives: 100,000 documents took 388 ms of CPU, and 470 ms validated, against 1.07 s
  for PyMongo with `model_validate()` ([Pydantic models](docs/guides/pydantic.md), [ADR
  0020](docs/adr/0020-pydantic-models.md)). bsonic imports pydantic only when a program uses
  `bsonic.PydanticModel`.
- `validate_reads=True`, a class keyword of models: each document read is validated as
  constructing the instance would (constraints, validators, embedded documents and model
  validators), for collections that other programs write too; a document that fails is a
  `DocumentDecodeError`, which queries raise, skip or replace as `on_decode_error=` says.
- Change streams of models: `client.model(Order).watch()` and `client.watch(Order, Payment)`
  return a `ModelChangeStream` of typed `Change`s (`operation_type`, `id` typed as the model's,
  `key`, `new` and `old` as instances of the model, `update` with the updated fields typed by
  the model's paths, `touches(path)` and `get(path)`, `resume_token`, `cluster_time`,
  `wall_time`, `namespace`), for `bsonic.Model` and `bsonic.PydanticModel`. `full_document=`
  and `full_document_before_change=` read post- and pre-images, which collections keep when
  their model declares `change_stream_images=True` and `ensure_indexes()` has run (it reports
  them as `IndexReport.change_stream_images`). A subclass of a polymorphic model watches its own
  entities; events over 16 MiB are joined from their fragments; a change that does not decode
  raises `ChangeDecodeError` and the stream goes on, and a dropped collection raises
  `ChangeStreamInvalidatedError`; both carry a resume token ([Change
  streams](docs/guides/change-streams.md#models), [ADR 0022](docs/adr/0022-model-change-streams.md)).
- `bsonic.ResumeToken` is a class: a read-only mapping that equals the token's dict and converts
  to and from text (`to_text()`, `ResumeToken.from_text()`) for storage. It was a `dict` alias:
  use `dict(token)` where a dict is needed.
- Transactions of models: `async with client.transaction() as tx:` registers `tx.create`,
  `tx.put`, `tx.save`, `tx.update`, `tx.delete` and `tx.check` of `bsonic.Model` and
  `bsonic.PydanticModel` instances (or ids with `model=`), and sends them in one transaction when
  the block ends: hooks and validators run once, and when MongoDB aborts the transaction the same
  writes are sent again, never the block's code. `tx.check(instance, condition)` replaces the
  document's version, so that a concurrent writer conflicts with the transaction (versioned
  models only). A write that fails cancels the transaction with `TransactionCanceledError`, whose
  `.cancellation_reasons` (`CancellationReason`) say what each write did and `.errors` are the
  errors the same writes of one document raise ([Transactions of
  models](docs/guides/transactions-and-sessions.md#transactions-of-models), [ADR
  0023](docs/adr/0023-model-transactions.md)).
- A `bsonic.Session` is accepted wherever a client is: `Account.get(session, id)`,
  `Account.find(session, ...)`, `session.model(Account)` and `Repository(session, Account)` read
  and write in the session and its transaction, and bind the instances to it until the session
  ends. A session's repository refuses batches in a transaction, and change streams.
- Aggregations of models: `client.model(User).aggregate()` and `User.aggregate(client)` build a
  pipeline with typed paths (`match`, `sort`, `skip`, `limit`, `group`, `project`, `unwind`,
  `lookup`, and raw stages with `stage(bsonic.raw_pipeline([...]))`) and the accumulators
  `bsonic.count()`, `sum()`, `avg()`, `min()`, `max()`, `first()`, `last()`, `push()` and
  `add_to_set()`, typed by their paths. Results are dicts, or instances of a result model
  (`into(Model)`, `project(Model)`: `bsonic.Document`, `bsonic.Model` or pydantic) decoded in
  Rust from the raw batches, unbound to a repository. Paths are checked against the documents of
  each stage (a looked-up model's name the documents it added; after `group()`, `F()` paths until
  `into()`), `into()` checks before sending that the groups fill the result model's required
  fields with values its fields can hold, and expressions refuse paths through arrays that are
  not unwound. Constants are `$literal`s, and `let()` passes values from user input to raw
  stages. Options: `allow_disk_use`, `batch_size`, `prefetch`, `hint`, `collation`, `timeout`,
  `comment`, `read_preference`, `read_concern` and `on_decode_error`; results are read with
  `async for`, `first()`, `one()`, `all()` and cursors with `batches()`. Models reserve the name
  `aggregate` ([Aggregations of models](docs/guides/aggregation.md), [ADR
  0024](docs/adr/0024-model-aggregations.md)).

## [0.1.0] - Unreleased

The first release: the package, its native module and the tooling around them.
