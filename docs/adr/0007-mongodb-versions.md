# 0007: MongoDB 7.0 and later, tested on each supported series, and the version reported up

Status: Accepted

## Context

The model layer ([docs/design/api.md](../design/api.md)) relies on behaviour that differs between
MongoDB versions. Before 7.1, `findAndModify` on a sharded collection needs an equality on the
full shard key; from 8.0, the `bulkWrite` command reports the result of each write across
collections, where 7.0's `update` and `delete` commands report totals. bsonic has to know which
version it talks to, and its tests have to run on each version whose behaviour it depends on.

The test harness ([ADR 0003](0003-real-mongod-without-docker.md)) pinned one release, 9.0.8,
while MongoDB still publishes releases of 7.0 and 8.0 (7.0.48 and 8.0.38 in the autumn of 2026),
which deployments run. A test job per topology and series would be nine jobs, each of which
builds bsonic and starts its deployment three times.

## Decision

* bsonic supports **MongoDB 7.0 and later**.
* `scripts/mongodb.py` pins one release per supported series, the latest when it was pinned
  (`RELEASES`: 7.0.48, 8.0.38 and 9.0.8), each archive with its SHA-256. `--server-version 8.0`
  (or `BSONIC_MONGODB_VERSION=8.0`) picks one; the newest is the default. 7.0 has no build for
  Ubuntu 24.04, and its Ubuntu 22.04 build runs there. `run` exports what the deployment's
  `buildInfo` reports as `BSONIC_TEST_SERVER_VERSION`.
* CI tests every topology on the newest series, and standalone servers and replica sets on the
  older ones: seven integration jobs. The replica set is where retryable writes, transactions
  and failovers differ, and the sharded cluster is where routing differs; routing on the older
  series is left to `make test-topologies SERVER_VERSION=7.0` until the model layer depends on
  it. The other test jobs run on the newest series. `scripts/check_consistency.py` keeps the CI
  matrix, the Makefile and the pinned series together.
* The core reports the version to the layers above: `Backend::server_version`, which the
  driver backend answers with `buildInfo` (the primary, or another member during an election,
  or the `mongos`), and `Client::server_version`, which asks once per client and keeps the
  answer. Python has it as `await client.server_version()`, a `ServerVersion` named tuple that
  compares with tuples (`version >= (8, 0)`).

## Consequences

* Behaviour that differs between versions is tested on each of them; the model layer can choose
  per version (`bulkWrite` from 8.0) and say so in its errors.
* A client keeps the version it found: across a rolling upgrade, it reports the old version
  until it is created again, so code that decides by it keeps to what the old version can do.
  The version is the binary's: a deployment upgraded without raising its feature compatibility
  version reports the new version while it still refuses some of the new behaviour.
* A new series (9.1, 10.0) is a new line in `RELEASES` and the CI matrix; dropping 7.0 changes
  what bsonic supports and goes in the changelog.
* CI runs four more integration jobs than before, without uvloop (the event loop does not
  depend on the server's version: the jobs on the newest series run under both).
