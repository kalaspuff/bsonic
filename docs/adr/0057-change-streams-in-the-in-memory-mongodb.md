# 0057: Change streams in the in-memory MongoDB

Status: Accepted (amends [0019](0019-in-memory-mongodb.md), which left change streams for later)

## Context

`watch()` on a client of `bsonic.testing.memory_client()` raised `UnsupportedFeatureError`, so every
test of an application's change streams, and bsonic's own, needed a replica set. Change streams are
where applications keep caches, search indexes and outboxes in step with their data, and their
tests are the ones that most need to run fast and in parallel. The in-memory MongoDB has one lock
over its data and knows every write it makes ([ADR 0019](0019-in-memory-mongodb.md)), so it can
report them as a replica set does: the question was how, without making writes slower for the
tests that never watch anything, and how close to the server's events the reports must be.

## Decision

* **An oplog per deployment, from its first stream on.** Each `MemoryStore` keeps a log of what its
  writes changed: an insert (the document), an update (the delta MongoDB logs, `$v: 2`'s `diff`), a
  replacement, a deletion, the drop of a collection and of a database. Every write path records
  through the one place that writes records (`State::write`), so `insert`, `update` (operators and
  pipelines), `findAndModify`, `bulkWrite`, deletes, TTL purges, `drop` and `dropDatabase` all do.
  It records nothing until the first `watch()` on the store, so that a write costs a check of a
  flag before then, and goes on recording afterwards, so that a stream resumed after it was closed
  finds the changes it has not read. The update engine computes the delta only while the log
  records.
* **The server's cluster times.** Each entry has a cluster time of its own, but those the server
  writes as one oplog entry share one: a transaction's changes, recorded as it commits with its
  `lsid` and `txnNumber`; a batch of an insert of several documents on MongoDB 8.0 (up to 500
  documents, until they hold 256 KiB, each document of a batch that failed again alone); and a
  batch of a delete of many documents (10 documents, or 2 MiB of them, reported last first), but on
  a collection that keeps pre-images. A transaction that began before the log recorded has its
  changes found as it commits. Time series collections, whose buckets change streams leave out,
  and views record nothing.
* **Bounded.** The log keeps its most recent 64 MiB (documents, deltas and keys, and 96 bytes for
  each entry). A stream whose resume point is older than its oldest entry, or older than the start
  of recording, fails with `ChangeStreamHistoryLost` (286), as on a server whose oplog rolled over;
  so does an open stream that fell that far behind. `MemoryStore.reset()` empties the log the same
  way.
* **Events built as the server builds them.** A stream on a collection, a database or the
  deployment reads the entries after its start point and builds each event in the server's field
  order: `_id` (the resume token), `operationType`, `clusterTime`, `wallTime`, `fullDocument`, `ns`,
  `documentKey`, `updateDescription` (`updatedFields`, `removedFields`, `truncatedArrays`, parsed
  from the delta as the server parses it), `fullDocumentBeforeChange`, and `txnNumber` and `lsid`
  first for a transaction's. `fullDocument: "updateLookup"` reads the document as it is when the
  event is read; `whenAvailable` and `required` read the post- and pre-images that a collection
  with `changeStreamPreAndPostImages` keeps from when they were turned on, and `required` fails
  with the server's error 47 where there is none. A drop of the watched collection, or a
  `dropDatabase` of the watched database, ends the stream with an `invalidate` event; a deployment
  stream goes on.
* **Our own resume tokens.** A token is `{_data: "82…"}`: a hex string of the cluster time and the
  entry's place in the log, which sorts in the order of the events as the server's do. Clients
  treat tokens as opaque, and a token of a server means nothing in memory (nor one of memory on a
  server). `resumeAfter`, `startAfter` (also after an invalidation, which `resumeAfter` refuses with
  260) and `startAtOperationTime` are honoured; a batch that read to the end carries a token of
  that point (`postBatchResumeToken`), so that resuming from it skips nothing and repeats nothing.
* **The server's pipelines and refusals.** The stages after `$changeStream` run on the query engine
  ([ADR 0019](0019-in-memory-mongodb.md)): `$match` (on any field of the event, `$expr` too),
  `$project`, `$addFields`, `$set`, `$unset`, `$replaceRoot` and `$replaceWith`, with the server's
  error 280 when they change `_id`; other stages are refused with the server's code and message
  (20, under the name of the first stage they stand for, `$count` as `$group`), and `$redact`,
  which the engine does not run, by name. `$changeStreamSplitLargeEvent` splits an event over 16 MiB
  as the server does, and without it such an event fails the batch with 10334. Batches end at the
  stream's batch size or 16 MiB, and a read that finds nothing waits up to `max_await_time` for a
  write.
* **Options honoured or refused by name.** Every option of `Backend::watch()` is honoured but
  `showExpandedEvents=True` (the events of creations, indexes and `collMod`), which is refused with
  `UnsupportedFeatureError` until it is built, and a collation other than the simple one, as
  everywhere in memory ([ADR 0025](0025-in-memory-collations.md)). A standalone in-memory
  deployment refuses change streams as a standalone server does (40573), and faults meet the
  stream's `aggregate` and `getMore` as they meet a server's, so the resumption after resumable
  errors is tested in memory too.
* **Checked against servers.** The differential cases of `tests/mql_differential` (the `stream/`
  group) open the same stream on a replica set of 7.0 and of 8.0 and on the in-memory MongoDB,
  make the same writes, and compare the events and errors, with tokens, cluster times (numbered by
  first appearance, so that events that share one must still share it), wall clock times and
  session ids normalised. The parity job of CI runs them on replica sets.

## Consequences

* Tests of change streams run without a server: the integration tests of change streams and of
  models' change streams now run on the in-memory MongoDB too.
* Nobody watching costs nothing measurable, and an open stream little. Measured on the sandbox VM
  (release build, `taskset -c 2,3`, CPU time per write through `Collection`, median of 8 fresh
  processes of 20,000 writes each): `insert_one` 42.7 µs on main and 42.9 µs with this change and
  no stream, 43.6 µs with one stream open; `update_one` 52.2, 52.2 and 55.0 µs; `delete_one` 44.0,
  44.3 and 45.4 µs.
* The log holds documents a test wrote after its streams closed, up to 64 MiB per store; a test
  that writes much more and resumes far back gets `ChangeStreamHistoryLost`, as it would on a
  server with a small oplog.
* Left for later: `showExpandedEvents` (and with it `collectionUUID`, `disambiguatedPaths` and the
  DDL events), `renameCollection`, which the in-memory MongoDB does not run at all, and the batches
  that the server cuts short by time (a batch of deletes after 5 ms).
