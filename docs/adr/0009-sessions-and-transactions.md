# 0009: Sessions that run one operation at a time, and transactions retried as MongoDB's drivers do

Status: Accepted

## Context

The low-level API needs sessions and transactions before the model layer builds on them
([docs/design/api.md, section 7](../design/api.md#7-transactions-and-sessions)). The design
settled the shape: `client.start_session()`, `session=` on operations, and
`run_transaction(function)` that takes a function of the session alone, retries for 120 seconds,
and raises `TransactionConflictError` or `WriteOutcomeUnknownError` when it gives up. Several
behaviours were left open:

* MongoDB requires a session to run one operation at a time. The core's session was a mutex, so
  two tasks that shared a session by mistake waited on each other, and a task that awaited a
  cursor's batch while another used the session for a transaction's write could deadlock.
* MongoDB's drivers' convenient transaction API retries the whole callback after
  `TransientTransactionError`, also when the commit was retried after
  `UnknownTransactionCommitResult` and MongoDB then answered that the transaction was aborted.
  A commit whose outcome is unknown may have been applied by the time the retry runs.
* The driver accepts a transaction on a standalone server (it counts as supporting them) and
  lets the server refuse its first operation, with a message it rewrites to a hint about
  retryable writes (code 20).
* The driver gives a transaction the client's read preference, and MongoDB refuses reads in a
  transaction from anything but the primary.
* Cancelling a task in the middle of a transaction leaves the session with an operation in
  flight on a Tokio task.

## Decision

* **One operation at a time, refused rather than queued.** The core's `Session` marks itself
  busy for the length of each operation (a cursor's batch included). An operation that finds it
  busy fails at once with `InvalidArgument` (`ValidationError` in Python), whose message says to
  await each operation or give each task a session of its own. A dropped or cancelled operation
  gives the session back when its Tokio task stops; `abort_transaction` and `end_session` wait
  for that instead of being refused, so that cancellation can always abort.
* **The commit runs detached.** `commit_transaction` runs on a Tokio task of its own: a commit
  once sent finishes even when the caller is cancelled, as a write does. Cancelling
  `run_transaction` before the commit aborts the transaction (in the background, so that the
  cancelled task does not wait).
* **The function never runs again after an unknown commit.** `run_transaction` (in Python,
  `python/bsonic/session.py`) follows the drivers' rules: it runs the function again after a
  `TransientTransactionError` (from the function or the commit) and commits again after an
  `UnknownTransactionCommitResult`, until `timeout`, waiting between attempts as the drivers do
  (a random fraction of 5 ms × 1.5ⁿ, at most 500 ms; commits again after the same wait). But
  once a commit's outcome was unknown, it does not run the function again: when MongoDB then
  reports the transaction aborted, it raises `TransactionConflictError` saying that nothing was
  applied and the function was not run again; any other error after an unknown outcome, and an
  outcome still unknown at `timeout`, raise `WriteOutcomeUnknownError`. A commit that ran out of
  `max_commit_time` (`MaxTimeMSExpired`) is not committed again, as in the drivers, and raises
  `WriteOutcomeUnknownError`. Each retry emits `transaction.retry`.
* **Standalone servers are refused with a reason, before or as the server refuses.** The driver
  backend follows the driver's server monitoring (topology events) to know when it is connected
  to a standalone server. `start_transaction` is then refused with `UnsupportedTopologyError`
  (code 20, `IllegalOperation`), whose message says to run a replica set; before monitoring has
  said so, the server's refusal (code 20, original or rewritten by the driver) is classified the
  same way. Snapshot sessions are refused the same way, with the code a standalone server
  answers snapshot reads with (123, `NotAReplicaSet`).
* **Transactions read from the primary**, whatever the client's read preference: their read
  preference is set to `primary`, as MongoDB requires. They default to read concern
  `"snapshot"` and the client's write concern; their read concern is one of `"snapshot"`,
  `"majority"` and `"local"` (typed as `TransactionReadConcern`).
* **Snapshot sessions only read.** A write given a snapshot session is refused before it is
  sent (the server refuses it with a message about read concerns), and a snapshot session runs
  no transactions.
* **The port changes are additive.** `SessionOptions` gains `snapshot` (default `None`), and
  `ErrorKind` gains `UnsupportedTopology` (it is `non_exhaustive`). Backends that do not support
  transactions refuse `start_transaction` as before.

## Consequences

* A program that shares a session between tasks fails with a message that says what to change,
  instead of hanging; programs that await each operation in turn see no difference.
* `run_transaction` never applies a transaction twice by running its function again; in the rare
  case of an unknown commit followed by an abort, the caller decides whether to run it again.
  This is stricter than the drivers' convenient API.
* A client with a non-primary read preference can run transactions.
* Code that catches `CommandError` for code 20 on a standalone server now gets
  `UnsupportedTopologyError`, a `ConfigurationError`.
* The model layer's transactions (the design's `client.transaction()` block and models in
  `run_transaction`) build on `Session` and its runner.
