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
  ([ADR 0010](docs/adr/0010-change-streams.md)).

## [0.1.0] - Unreleased

The first release: the package, its native module and the tooling around them.
