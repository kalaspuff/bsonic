# Errors and retries

Every failure of an operation raises a subclass of `bsonic.BsonicError`; the
[errors reference](../reference/errors.md) lists them all with what to do. This guide covers the
decisions an application makes.

## What bsonic retries

The driver retries a read, and a write where MongoDB makes it safe (replica sets and sharded
clusters, with retryable writes), once after a network error or a failover. bsonic retries
nothing else: an error you see is the outcome after that one retry.

`.retryable` says whether the same call may succeed when made again later: network errors, server
selection, time limits, and errors the server labels as retryable. A write that may have been
applied raises `WriteOutcomeUnknownError` instead, which is not retryable
([below](#writes-whose-outcome-is-unknown)), and an error that says that a write was applied is not
retryable either, whatever its code and labels say: a `WriteConcernError`
([below](#write-concerns)), or the `BulkWriteError` of an `insert_many()` that inserted documents.
So a retryable error of a write says that it was not applied.

```python
try:
    await orders.insert_one(order)
except bsonic.DuplicateKeyError as error:
    if error.index_name == "_id_":
        ...  # already inserted (by another writer, say)
    raise
except bsonic.WriteOutcomeUnknownError:
    ...  # sent, without an answer: read the document to see whether it was applied
    raise
except bsonic.WriteConcernError:
    ...  # applied, without the acknowledgement the write concern asks for: do not send it again
    raise
except bsonic.BsonicError as error:
    if error.retryable:
        ...  # not applied: try again later
    raise
```

## Writes whose outcome is unknown

A write whose request was sent and got no answer raises `WriteOutcomeUnknownError`, on every
topology: the connection failed (after the driver's retry, where it retries), the client's
`timeout` expired, or a retry failed with an error that says nothing of the attempt before it. Its
`__cause__` is that failure (a `NetworkError`, an `OperationTimeoutError`, ...). The write may have
been applied, so the error is not `.retryable`, and bsonic never sends the write again by itself.
A write that failed before it was sent (no server, no connection in time, refused by bsonic) raises
the error of that failure, and one that the server refused raises the server's error. In a
transaction, which applies its writes as it commits, a write's failure is left as it is:
`run_transaction` decides from its labels ([below](#transactions)).

bsonic knows that a write was sent once a connection was checked out for it. Only the last error
of a write and its retry reaches bsonic, so a retryable error that ends a retry (two
`NotWritablePrimary` answers during an election, say) raises `WriteOutcomeUnknownError` too, with
that error as its cause: it says nothing of the first attempt, which may have been sent without an
answer. A standalone server takes no retries, and there the server's error to the one attempt is
raised as it is.

A model instance remembers such a write of it, and its next write settles it: it reads the
document first, and does not send again a write that was applied
([repositories](repositories.md#unknown-outcomes-and-cancelled-writes)).

## Cancelled writes

A call cancelled by `task.cancel()` or `asyncio.timeout()` raises `CancelledError` at once. A write
that was not sent yet is never sent. A write that may have been sent finishes in the background,
within the client's `timeout`, rather than being cut off halfway, and an `operation.cancelled`
event (a warning) reports what it did: `outcome` is `applied`, `refused` (with the `error` and its
`code`) or `unknown`. A model instance keeps its state from before the call, its `after_*` hooks do
not run, and it remembers the write as unresolved, as after `WriteOutcomeUnknownError`. An
`insert_many()` that the driver splits into several commands (over 100,000 documents, or about
48 MB) and the writes of a batch are dropped where they are instead, so that the commands not sent
yet are never sent.

## Duplicate keys

`DuplicateKeyError` names the unique index (`.index_name`, `.key_pattern`) and carries the key
(`.key_value`) for updates, replacements and `find_one_and_*()`; inserts and the writes of a batch
only name the index (the driver does not keep the server's reply for them). Messages never quote the key: it may be personal data.

## Time limits

* `max_time=` on a query or an aggregation is the server's limit (`OperationTimeoutError`, code
  50).
* `Client(timeout=...)` limits every operation on the client, waiting for a server and a
  connection included. A write that it cuts short after the write was sent raises
  `WriteOutcomeUnknownError`; one still waiting for a server or a connection raises
  `OperationTimeoutError`, and was not sent.
* `server_selection_timeout` limits the wait for a suitable server (`ServerSelectionError`):
  during a failover, writes wait for the new primary up to it.

## Write concerns

`WriteConcernError` means that the server applied the write but could not get the acknowledgments
the write concern asks for in time. The write stays applied: do not insert it again blindly. It is
not `.retryable`, even with a code or a label that the driver retries on (a primary that stepped
down as it waited, say): the driver's retry is one the server recognizes, while a new call would
apply the write a second time. bsonic refuses `w=0` (unacknowledged writes), so every write's
outcome is known. Its `.code` is the server's: `UnsatisfiableWriteConcern` (100) when the deployment
has fewer members than `w` asks for, for one. A sharded cluster before MongoDB 9.0 reports two or
more write concern errors of one write as one `WriteConcernFailed` (64): those of the shards it
wrote to, or of an insert and of the collection it created. The write concern is set on the client,
a database, a collection or a call ([read preference and
concerns](read-preference-and-concerns.md#write-concern)).

## Transactions

`run_transaction` retries what MongoDB says is safe to retry in a transaction: the whole
transaction after `TransientTransactionError` (a write conflict, a failover; nothing was
applied), and only the commit after `UnknownTransactionCommitResult`. When it gives up, it
raises `TransactionConflictError` (nothing was applied; `.retryable`) or
`WriteOutcomeUnknownError` (the transaction may have been applied; check before running it
again). See [transactions and sessions](transactions-and-sessions.md#retries-of-a-function).
`client.transaction()` retries the same way, sending its registered writes again; a write of it
that fails raises `TransactionCanceledError`, whose `.errors` are the errors the same writes of
one document raise ([transactions of models](transactions-and-sessions.md#when-a-write-fails)).

## Errors as values

Errors pickle and copy with their attributes, so they cross `multiprocessing` and task queues
intact, and their messages start with the operation (`insert_one: ...`).
