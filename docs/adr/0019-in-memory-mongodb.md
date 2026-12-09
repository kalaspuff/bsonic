# 0019: An in-memory MongoDB behind the backend port, answering what bsonic sends and refusing the rest by name

Status: Accepted, amended by [0025](0025-in-memory-collations.md), [0047](0047-in-memory-queries-read-through-indexes.md), [0051](0051-pipeline-updates-of-computed-values.md) and [0057](0057-change-streams-in-the-in-memory-mongodb.md)

## Context

Applications that use bsonic need to test their code, and a MongoDB server per test run is slow
to start, needs a download for each platform and shares its state between tests. dynamoxy gives
its users an in-memory DynamoDB for this, and bsonic's own model layer has hundreds of tests that
would run in milliseconds without a server. [ADR 0008](0008-query-engine-differential-tests.md)
built the query engine for such a backend, and holds it to real servers.

A test double that answers differently from MongoDB is worse than none: tests pass that fail in
production. MongoDB is also far larger than what bsonic sends, and a backend that guesses at the
rest hides the difference. The guarantee has to cover what bsonic sends (documents, models,
indexes, cursors, sessions and transactions) and say so wherever it does not.

## Decision

* `bsonic_core::backend::memory` has a `MemoryStore`, a deployment held in memory (databases,
  collections, indexes, sessions and faults), and a `MemoryBackend` per client, which implements
  the `Backend` port ([ADR 0002](0002-official-driver-transport.md)) as the driver backend does.
  `bsonic.Client(store=...)` connects to a store, and `bsonic.testing.memory_client()` makes a
  client of a new one. Everything above the port is the code that runs against a server: the
  core's client (validation, timeouts, metrics, events), and the Python layer (models,
  repositories, hooks, middleware, telemetry).
* A store follows a MongoDB release (7.0 or 8.0) and a topology (a replica set of one member, or a
  standalone server), and answers as they do: the query engine's answers, the server's codes,
  messages and labels, and the driver's kinds of errors and its retries of reads, writes and
  commits, so that callers see the errors a server and the driver give (a duplicate key of an
  insert names only its index, as the driver reports it). As 8.0, a batch is one `bulkWrite`
  command, as on a server.
* Documents are kept as raw BSON. Each one is a record of its versions, which gives transactions
  snapshot isolation; a transaction's write holds its record until the transaction ends, another
  transaction's write of it conflicts (`WriteConflict`, labelled `TransientTransactionError`),
  and a write outside a transaction waits for it, as MongoDB's storage engine does. A transaction
  that runs past the store's lifetime (60 s, as MongoDB's default) is aborted. One lock guards a
  store's data and is never held across an `.await`: every command is atomic.
* Queries scan their collection. Indexes are kept for what they refuse (a second document with a
  unique key, arrays that a compound or hashed index cannot hold) and for the order of a hinted
  index.
* What it does not implement it refuses with `ErrorKind::Unsupported`
  (`bsonic.UnsupportedFeatureError`, a `NotImplementedError`), naming the operator, stage, option
  or command. It never answers with a guess, and unknown commands fail as a server fails them.
* Faults make commands fail as MongoDB's `failCommand` fail point does, which `configureFailPoint`
  sets as on a server, and `bsonic.testing.inject_fault()` adds what the fail point cannot do: a
  write whose answer is lost after it was applied, and latency for any command. Each attempt is a
  command, so that retries meet faults as they meet the fail point.
* TTL indexes delete documents when `bsonic.testing.purge_expired()` is called, at the time it is
  given: the test decides when time passes, and no timer runs outside the client's runtime.
* bsonic's Python integration tests run on both backends (`BSONIC_TEST_BACKEND=memory`), and CI
  runs them on stores of both releases and both topologies. A test that needs what the in-memory
  MongoDB does not implement is marked `server` with the reason.

## Consequences

* Tests need no server. On the sandbox VM, an insert takes about 66 µs in memory against 315 µs on
  a local `mongod` 8.0, and the 159 integration tests that run on both take 1.6 s against 3.7 s
  on a replica set ([Testing](../guides/testing.md) has the measurements).
* A change that makes bsonic send something new implements it in the in-memory MongoDB too, or
  refuses it there by name: the integration tests on memory fail otherwise.
* Some differences remain, listed in the [testing guide](../guides/testing.md): the deployment has
  one copy of its data (read preferences and read concerns change nothing), cursors close as soon
  as their last batch is read, TTL deletes wait for `purge_expired()`, and the collations of
  indexes and the operators of partial filters are not checked as a server checks them.
* Left for later releases: change streams (since answered: [ADR 0057](0057-change-streams-in-the-in-memory-mongodb.md)), pipeline-style updates (since run: [ADR 0051](0051-pipeline-updates-of-computed-values.md)), the stages and operators the
  engine does not have yet, `$lookup` with a pipeline, positional updates and projections, and
  `explain`. `let` variables of `aggregate` run since [issue
  #44](https://github.com/kalaspuff/bsonic/issues/44); collations other than the simple one stay
  refused ([ADR 0025](0025-in-memory-collations.md)).
