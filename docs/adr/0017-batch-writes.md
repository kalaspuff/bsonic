# 0017: Batches give each write its own outcome, on every MongoDB version

Status: Accepted

## Context

[docs/design/api.md](../design/api.md) section 6.6 asks for batches of model writes
(`batch_create()`, `batch_put()`, `batch_delete()` and a batch writer across collections) that
are not atomic, but say which writes failed and why, with the error the write of one document
raises: a duplicate key is a `UniqueConstraintError`, a stale version a `VersionConflictError`.
MongoDB 8.0's `bulkWrite` command writes on any collections and reports the outcome of each write
([`bulkWrite`](https://www.mongodb.com/docs/v8.0/reference/command/bulkwrite/)). Before 8.0 there
is a command per kind of write and collection, and the `update` and `delete` commands report the
totals of all their statements (`n`, `nModified`), so a request of several conditional writes
cannot say which matched nothing. bsonic supports 7.0 ([ADR 0007](0007-mongodb-versions.md)). A
write's answer can also be lost after the server applied it.

## Decision

* **One outcome per write, on every version.** The core's `bulk_write` returns an outcome for
  each write: applied (with its counts), refused (with its error), not sent, or unknown. On 8.0 and
  later it is a `bulkWrite` command with verbose results. Before 8.0, the inserts into each
  collection go as an `insert_many` (which reports each refused document), and every other write
  as a request of its own, sent concurrently
  (16 at a time; one after another in order or in a session). That costs a round trip per update
  or delete, until 7.0 is dropped. Inserts alone go as one `insert_many` per collection on every
  version: on 9.0, the driver spent 5.3 ms of the client's CPU on a `bulkWrite` command of 1,000
  inserts and its verbose results, and 1.1 ms on an `insert_many` of them, which answers each
  document too.
* **bsonic splits the commands.** The core splits a batch into the commands it sends, at or under
  the server's limits, where the driver would split them (100,000 writes; 48 MB, less room for the
  command): a `bulkWrite` command for each such part, one after another, and an `insert_many` for
  each part of the inserts into a collection, one after another as the driver sends them (so that
  a large insert holds one connection and one message at a time, beside the other requests of an
  unordered batch). So each request is one command, and a cancelled batch
  finishes the commands it sent and never sends the others
  ([ADR 0021](0021-unknown-write-outcomes.md)).
* **A write is the write of one document.** Each write of a batch is prepared by the repository's
  method of the same name (hooks before the write, model validators, automatic fields, the filter
  with the id, the shard key, the version read, conditions and guards), and its outcome is
  explained as that method explains it: a write that matched nothing gets one read by id, and a
  duplicate key is named by the model's declared indexes. Since the bulk replies carry no key
  pattern or key, the value of a `UniqueConstraintError` comes from the document the write sent
  (none for update actions).
* **Not atomic, and nothing sent twice.** Writes that succeeded bind their instances and run their
  `after_*` hooks; `BatchWriteError` lists the others (`.failed`, each with its error, and
  `.unsent`) with what was written (`.result`). A write whose request lost its answer, or that the
  client's timeout cut short, is `WriteOutcomeUnknownError`, and bsonic does not send it again. The
  core raises only when no write was sent, so a batch writer keeps such writes queued.
* **Prepared before sending.** Every write of a batch is prepared before the first is sent: a
  hook or validator that raises stops the batch with its error, and nothing is sent.
* **Unordered by default**, as MongoDB's bulk writes are; `ordered=True` stops at the first
  failure. MongoDB stops an ordered bulk write only at a write it refuses, and a write that matched
  nothing (a stale version, a condition that does not hold) is no error to it, so in an ordered
  batch each write that may match nothing ends a request, and the next request goes only if that
  write did not fail. A batch writes each instance once.
* **An operation per database.** Middleware and spans see what each operation acts on, never its
  values ([ADR 0016](0016-observability.md)), and a guard of the database (`request.database`) must
  see every write. So the writes of a batch writer to the collections of one database go in one
  operation, which names the database, and the collection and the model when there is one of
  each; a batch that writes to several databases sends an operation for each, one after another
  (in an ordered batch, a request ends before a write to another database). An operation that
  middleware refuses sends nothing: its writes are `.unsent`, and the other databases' are written.

## Consequences

* An application writes many models in one call and handles each failure as it would handle the
  write of one document; on 8.0 that is one round trip, on 7.0 one per update or delete.
* Updates in a batch send `updateOne` and leave their instances as they were, as
  `update(returning=False)` does.
* A batch writer uses the client's write concern or its own, since its writes span collections;
  the batches of a repository use its collection's.
* A batch writer that writes to several databases costs a round trip per database.
* Batches in a transaction, and writes by id in a batch writer, come later.
