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
│  __init__.py   the public names                                              │
│  __main__.py   the `bsonic` command (`bsonic version`)                       │
├──────────────────────────────────────────────────────────────────────────────┤
│ Binding  crates/bsonic-py → bsonic._core (abi3, CPython ≥ 3.12)              │
│  lib.rs        the module                                                    │
├──────────────────────────────────────────────────────────────────────────────┤
│ Core  crates/bsonic-core (no Python)                                         │
│  client.rs     Client, Session: validation, timeouts, metrics, slow ops      │
│  backend/      the Backend port; driver/ implements it on the official driver│
│  validate.rs   updates, pipelines and replacements checked before sending    │
│  error.rs      Error, ErrorKind: a small typed set of failures               │
│  config.rs     ClientConfig (from Client's settings)                         │
│  events.rs     EventKind, EventBus (bounded)                                 │
│  metrics.rs    lock-free counters and latency histograms per operation       │
│  oid.rs        ObjectId generation (fork-safe)                               │
│  datetime.rs   BSON datetimes as civil dates                                 │
└──────────────────────────────────────────────────────────────────────────────┘
```

The core can be used and tested from Rust alone: `crates/bsonic-core/tests/driver.rs` runs it
against a real deployment. The binding contains conversions and the asyncio bridge only: no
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
  (`start_transaction`, `commit_transaction`, `abort_transaction`). The core's `Session` hands a
  session to one operation at a time and refuses a session of another client.
* **Errors** keep MongoDB's codes and labels. A backend builds them with `Error::server` (the
  kind follows the code) and `Error::duplicate_key`, so callers see the same errors from every
  backend.

`DriverBackend` (`backend/driver/`) implements the port on the official `mongodb` crate
([ADR 0002](adr/0002-official-driver-transport.md)): its raw batch cursors, its sessions and
transactions, and its error types, which `backend/driver/errors.rs` classifies and which never
leave that module. An in-memory backend for tests implements the same port.

## Invariants

1. **Values never become operators.** The core refuses an update whose top-level keys are not
   all update operators, a pipeline stage that is not one `$stage` key, and a replacement with
   `$` keys, so that data is never read as an update and an update never replaces a document.
2. **Fail fast before I/O.** Requests and settings are checked locally, with messages that say
   what to change.
3. **No hidden I/O on import or construction.** Importing bsonic does nothing but load the
   native module; a client creates its connection pool without waiting for a server.
4. **Everything is bounded.** The event buffer, the connection pool (100 connections per server
   by default) and each operation (`timeout`, `server_selection_timeout`) have limits; overflow
   is reported, never silent.
5. **Writes are acknowledged.** `w=0` is refused: every write's outcome is reported. A write
   that ran out of the client's `timeout` may have been applied, and its error says so.
6. **Errors are actionable and keep the server's code.** Errors carry the code, its name, the
   labels and whether a retry may succeed; messages name the operation and the index of a
   duplicate key, never document values.
7. **Fork safety.** ObjectIds get new randomness in a forked child.
8. **Secrets and payloads are never logged.** Events carry operation names, namespaces,
   addresses, codes and durations; configuration errors hide passwords.
9. **One version.** The workspace version in `Cargo.toml` is the version of both crates and of
   the Python package (`scripts/check_consistency.py`).

## Extension points

* **Backends:** implement `bsonic_core::backend::Backend` (with `CursorPort` and `SessionPort`)
  and create a client with `Client::with_backend`.
* **Events:** add a kind to `event_kinds!` in `crates/bsonic-core/src/events.rs`.
* **Operations:** add a `Backend` method, a `Client` method (with its `Operation` for metrics in
  `metrics.rs`), and tests in `crates/bsonic-core/tests/driver.rs`.

## Where things live

| Concern | Place |
| --- | --- |
| Settings and their validation | `crates/bsonic-core/src/config.rs` |
| Error classification | `crates/bsonic-core/src/backend/driver/errors.rs` |
| Request validation | `crates/bsonic-core/src/validate.rs` |
| Test deployments | `scripts/mongodb.py` ([ADR 0003](adr/0003-real-mongod-without-docker.md)) |
