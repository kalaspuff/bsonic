# 0003: Tests run against real mongod processes, downloaded and started without Docker

Status: Accepted, amended by [0007](0007-mongodb-versions.md) (a pinned release per supported MongoDB series)

## Context

Most of what can go wrong between bsonic and MongoDB only shows against a real server: error
codes and labels, cursor batches, retryable writes on replica sets, routing through `mongos`,
fail points. Docker is not available everywhere bsonic is developed (agents' sandboxes, macOS
runners), and a service container per CI job pins one topology. MongoDB publishes release
archives of `mongod` and `mongos` for Linux and macOS that start in a fraction of a second.

## Decision

* `scripts/mongodb.py` (standard library only) downloads a pinned MongoDB Community release
  for the machine (Linux x86_64 and aarch64 on Ubuntu 22.04/24.04 builds, macOS), checks its
  SHA-256, and keeps only `mongod` and `mongos` in a cache outside the repository
  (`~/.cache/bsonic/mongodb`, or `BSONIC_MONGODB_CACHE`).
* It starts a standalone server, a three-member replica set or a sharded cluster (a config
  server replica set, two shards and a `mongos`) on free ports with small caches, and stops
  them and deletes their data afterwards. `run --topology T -- command` runs a command with
  `BSONIC_TEST_URI` and `BSONIC_TEST_TOPOLOGY` set.
* Tests that need a server use the deployment `BSONIC_TEST_URI` names. pytest starts a
  standalone server once per run (shared by the xdist workers) when no `BSONIC_TEST_URI` is
  given and the run includes the integration tests; `make test-rust` runs the Rust driver tests
  on one. CI runs the integration tests and the Rust driver tests once per topology (and, since
  [ADR 0007](0007-mongodb-versions.md), per supported MongoDB series).
* Tests that need the server to fail use its `failCommand` fail point, limited to the test
  client's `appName`, and take turns (across processes, for pytest's workers), since a fail
  point is a setting of the whole server.

## Consequences

* `make check` runs everything, the integration tests included, on a machine with only Rust and
  uv; the first run downloads about 150 MB (about 500 MB unpacked in the cache).
* Windows has no harness: tests that need a server skip there unless `BSONIC_TEST_URI` names a
  deployment.
* Signalled `mongod` and `mongos` processes would wait 15 s each for clients to go away; the
  harness turns that off (`shutdownTimeoutMillisForSignaledShutdown=0`), so that a replica set
  stops in a second rather than 45.
* The pinned releases are updated in one place (`RELEASES` and the checksums in
  `scripts/mongodb.py`). No MongoDB binary is ever committed (`scripts/check_consistency.py`).
