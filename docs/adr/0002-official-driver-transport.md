# 0002: The official Rust driver as the transport, behind a backend port

Status: Accepted

## Context

A MongoDB client needs much more than a socket: server discovery and monitoring across
standalone servers, replica sets and sharded clusters, server selection by read preference,
connection pools, authentication (SCRAM, X.509, AWS, OIDC), TLS, SRV lookups, compression,
retryable reads and writes, sessions and transactions. MongoDB specifies all of it and tests
its official drivers against the specifications. bsonic wants its Rust core to own the
protocol and I/O ([ADR 0001](0001-rust-core-python-api.md)), and its own value lies in what
sits on top: typed models, fast conversion to Python objects, errors and events that say what
to do.

## Decision

* The core uses the official `mongodb` crate (3.x, with `bson` 3) for every exchange with the
  server, built with rustls (no OpenSSL), DNS resolution for `mongodb+srv://`, and the snappy
  and zlib compressors.
* bsonic reads results as raw BSON (`RawDocumentBuf`, and the driver's raw batch cursors), so
  the binding decodes server replies straight into Python objects without an intermediate
  Rust document model.
* Everything bsonic needs from the driver goes through the `Backend` trait
  (`crates/bsonic-core/src/backend/mod.rs`): requests and results are bsonic's own types and
  raw BSON. Only `backend/driver/` imports `mongodb`.
* Driver errors are classified into bsonic's small set of kinds there (duplicate key, write,
  write concern, command, network, server selection, timeout, authentication, ...), keeping the
  server's code, code name, labels and details.
* Defaults follow the other official drivers where the Rust driver differs: a pool of 100
  connections per server (the driver's own default is 10). Unacknowledged writes (`w=0`) are
  refused.

## Consequences

* bsonic gets every topology, authentication mechanism and the retry rules of the
  specifications without reimplementing them, and follows the driver's releases.
* The backend port lets an in-memory backend, and test doubles, replace the driver without
  touching the client, the binding or Python.
* The driver keeps no server reply for errors of `insert` commands: a duplicate key of an
  insert names its index (parsed from the message) but has no `key_value`; those of updates and
  replacements have both.
* Command monitoring is never enabled (commands carry documents); pool and server monitoring
  events become bsonic events.
