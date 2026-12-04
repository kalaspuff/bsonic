# Errors and retries

Every failure of an operation raises a subclass of `bsonic.BsonicError`; the
[errors reference](../reference/errors.md) lists them all with what to do. This guide covers the
decisions an application makes.

## What bsonic retries

The driver retries a read, and a write where MongoDB makes it safe (replica sets and sharded
clusters, with retryable writes), once after a network error or a failover. bsonic retries
nothing else: an error you see is the outcome after that one retry.

`.retryable` says whether the same call may succeed when made again later: network errors,
server selection, time limits, and errors the server labels as retryable. Writes are not
idempotent in general: an `OperationTimeoutError` or a `NetworkError` of a write means that the
write may have been applied.

```python
try:
    await orders.insert_one(order)
except bsonic.DuplicateKeyError as error:
    if error.index_name == "_id_":
        ...  # already inserted (a retry of ours, say)
    raise
except bsonic.BsonicError as error:
    if error.retryable:
        ...  # try again later; check first whether the write happened
    raise
```

## Duplicate keys

`DuplicateKeyError` names the unique index (`.index_name`, `.key_pattern`) and carries the key
(`.key_value`) for updates, replacements and `find_one_and_*()`; inserts and the writes of a batch
only name the index (the driver does not keep the server's reply for them). Messages never quote the key: it may be personal data.

## Time limits

* `max_time=` on a query or an aggregation is the server's limit (`OperationTimeoutError`, code
  50).
* `Client(timeout=...)` limits every operation on the client, waiting for a server and a
  connection included; the error says that a write may have been applied.
* `server_selection_timeout` limits the wait for a suitable server (`ServerSelectionError`):
  during a failover, writes wait for the new primary up to it.

## Write concerns

`WriteConcernError` means that the server applied the write but could not get the
acknowledgments the write concern asks for in time. The write stays applied: do not insert it
again blindly. bsonic refuses `w=0` (unacknowledged writes), so every write's outcome is known.
Its `.code` is the server's: `UnsatisfiableWriteConcern` (100) when the deployment has fewer
members than `w` asks for, for one. A sharded cluster before MongoDB 9.0 reports two or more
write concern errors of one write as one `WriteConcernFailed` (64): those of the shards it wrote
to, or of an insert and of the collection it created.
The write concern is set on the client, a database, a collection or a call
([read preference and concerns](read-preference-and-concerns.md#write-concern)).

## Transactions

`run_transaction` retries what MongoDB says is safe to retry in a transaction: the whole
transaction after `TransientTransactionError` (a write conflict, a failover; nothing was
applied), and only the commit after `UnknownTransactionCommitResult`. When it gives up, it
raises `TransactionConflictError` (nothing was applied; `.retryable`) or
`WriteOutcomeUnknownError` (the transaction may have been applied; check before running it
again). See [transactions and sessions](transactions-and-sessions.md#retries).

## Errors as values

Errors pickle and copy with their attributes, so they cross `multiprocessing` and task queues
intact, and their messages start with the operation (`insert_one: ...`).
