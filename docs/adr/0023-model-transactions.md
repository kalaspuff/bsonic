# 0023: Model transactions send prepared writes again rather than run code again, checks write a version, and sessions go where clients go

Status: Accepted

## Context

[ADR 0009](0009-sessions-and-transactions.md) gave bsonic sessions and `run_transaction`, which
runs a function of the session again when MongoDB aborts the transaction, as MongoDB's drivers
do. Models had none of it: a repository wrote outside any session, and nothing let a model's
writes succeed or fail together. The design ([api.md](../design/api.md) section 7) promised two
forms. One is dynamoxy's: a block registers writes and checks, and they are applied when it
ends, retried without running the code again, with `TransactionCanceledError` and
`.cancellation_reasons` when a condition fails. The other is interactive: a function of a
session in `run_transaction`, where the session is accepted wherever a client is. It left open
how the registered writes are sent and retried, what a check is on MongoDB (which has no
condition check), how a failure is explained when the failure itself aborted the transaction,
and what instances hold after a commit, a cancellation or an unknown outcome.

## Decision

* **The block registers, the commit prepares once.** `tx.create`, `put`, `save`, `update`,
  `delete` and `check` check what can be checked without I/O (the actions and conditions against
  the model, a check's model has a version, each instance once) and record the write. The commit
  runs `client.run_transaction` with a function that prepares the writes on its first run (the
  `before_*` hooks, model validators, encodings, version tokens: the repository's `_prepare_*`
  methods, as batches use them) and sends the prepared writes on every run. A transient abort
  therefore sends the same requests again, with the same tokens; the block's code and the hooks
  never run twice. Preparing inside the first attempt lets a standalone server refuse the
  transaction before any hook runs, when the client knows its topology.
* **One ordered `bulk_write` per database.** The writes to each database go in one request in
  the session, ordered: on 8.0 and later one `bulkWrite` command, before 8.0 the core's
  sequential requests. A batch must end its requests at a write that may match nothing, since
  MongoDB applies the writes after it; a transaction need not, since it aborts anyway, so a
  transaction of several updates costs one round trip on 8.0, not one each.
* **Failures cancel, explained where they can be read.** A write that matched nothing leaves
  the transaction in progress: one read in the transaction (its snapshot, its own writes) tells
  which error the repository's method would raise. A write that MongoDB refused (a duplicate
  key, validation) aborted the transaction, and a read in it would fail with
  `NoSuchTransaction`: that read goes outside it, as committed. A delete of a document gone is
  no error, as with `delete()`. Any failure raises `TransactionCanceledError` from inside the
  function, which aborts. Its `.cancellation_reasons` hold one `CancellationReason` per
  registered write (in their order, with `"ConditionalCheckFailed"`, `"DuplicateKey"`, MongoDB's
  code name, `"None"` or `"NotSent"`), and `.errors` the errors of the writes that failed, so
  that a caller handles them as the writes of one document. A transient error of a write is
  raised as it is, and `run_transaction` retries.
* **A check is a write of the version.** A transaction is aborted only by a conflicting write,
  so a check that only read would let a concurrent writer and the transaction both commit. A
  check is an update that sets a new version token and nothing else, filtered on the id, the
  version read and the condition: a writer of the document then conflicts with the transaction.
  It needs a versioned model (`TypeError` at registration otherwise), runs no hooks and leaves
  `updated_at` alone. After the commit the instance takes the new version in its fields and its
  stored bytes, and keeps its other fields (unsaved changes too), so that its next write checks
  the right version.
* **Instances change only after the commit.** Created, put and saved instances are bound with
  the document their write sent; deleted ones are unloaded; updated instances are filled with
  the document read in the transaction after its writes (one `find` by `_id` per collection);
  then the `after_*` hooks run, each once, every instance final before the first. A cancelled
  or aborted transaction leaves every instance as it was, but for the `before_*` hooks that ran.
  When the commit's outcome is unknown (`WriteOutcomeUnknownError`, or cancellation after the
  commit was sent), every instance remembers its write ([ADR 0021](0021-unknown-write-outcomes.md)),
  and its next write settles it with a read.
* **Sessions go where clients go.** `Repository(session, Model)`, `session.model(Model)` and the
  model methods that take a client (`Model.get(session, ...)`) build a repository whose
  collection runs every operation in the session, and in its transaction. Instances it reads or
  writes are bound to it until the session ends, and to its clone without the session after.
  Reads that must see the last write use the primary outside transactions and no read
  preference inside (where the transaction's apply). Batches are refused in a transaction with
  a `ValueError` (their writes each have their own outcome), and change streams in any session,
  where MongoDB's drivers do not run them either. Queries in a session read no batch ahead, since a session runs one operation
  at a time. Duplicate-key explanations read outside the session, which MongoDB aborted.
* **Batches stay outside sessions.** A batch writer, and a batch of a repository outside a
  transaction, write through the client's repository of the instance even when a session's
  repository bound it: a batch's writes each have their outcome, a transaction's succeed or fail
  together.

## Consequences

* Code in the block runs once, so it may have effects outside the database; code in a function
  of `run_transaction` must not, as before.
* A transaction of model writes holds its documents' locks for one round trip per database
  (plus one read per collection of updated instances), which keeps conflicts short.
* `TransactionCanceledError` is a `ServerError` that carries MongoDB's code only when MongoDB
  refused a write (11000 for a duplicate key); a condition that did not hold has none.
* An interactive transaction that wrote an instance and was then aborted leaves the instance
  holding the unapplied write. Its next write fails its version check rather than overwrite
  another writer, and the guide says to read it again. Rolling instances back would mean
  copying every instance before each write in a transaction.
* Instances bound to a session's repository keep a reference to the session until they are
  written again after it ended.
