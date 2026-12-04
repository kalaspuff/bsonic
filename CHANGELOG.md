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
- An in-memory query engine in the Rust core (`bsonic_core::mql`), for the in-memory backend to
  come: filters, update operators, replacements and upserts, and the sorts, skips and limits of
  finds, answering as MongoDB 7.0 or 8.0 does (errors included) and refusing what it does not
  implement. Differential tests hold it to real servers of both releases
  ([docs/parity](docs/parity/README.md)).

## [0.1.0] - Unreleased

The first release: the package, its native module and the tooling around them.
