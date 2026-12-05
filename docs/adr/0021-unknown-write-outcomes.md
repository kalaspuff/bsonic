# 0021: A write sent without an answer is never sent again: it raises `WriteOutcomeUnknownError`, a cancelled one finishes detached, and a model instance settles it with a read

Status: Accepted, amended by [0027](0027-batches-settle-unknown-writes.md) (batches settle an
instance's earlier write too, and the error's `.document`)

## Context

A write can reach the server and its answer never come back: the connection breaks, the client's
`timeout` expires, or the driver's one retry of a retryable write fails too. The client then
cannot know whether the write was applied. bsonic raised the failure itself (`NetworkError`,
`OperationTimeoutError`), whose `.retryable` invited the caller to send the write again, which
applies an `$inc` twice. Cancelling the call (`task.cancel()`, `asyncio.timeout()`) aborted its
Tokio task ([ADR 0004](0004-asyncio-bridge.md)), possibly with the request on the wire, and
nobody learnt what it did. The design of the model layer ([api.md](../design/api.md) section
6.7) promised `WriteOutcomeUnknownError` for such writes, and instances that settle them.

## Decision

* The core counts the connections each write checks out, in a counter that outlives the write's
  future: the driver backend from its pool's `ConnectionCheckedOut` events, which run in the
  operation's task and carry nothing (command monitoring would copy every command's documents),
  and the in-memory MongoDB for each attempt ([ADR 0019](0019-in-memory-mongodb.md)). A write that
  checked one out and fails, outside a transaction (which applies its writes as it commits),
  fails with `OutcomeUnknown` (`WriteOutcomeUnknownError`, not retryable, the failure as its
  `__cause__`) when nothing answered it: the connection failed, the client's `timeout` expired,
  the client was closed, or the reply could not be read. A server's answer keeps its error,
  unless it is a retryable error after a retry: only the last error reaches bsonic, and it says
  nothing of the attempt before it. A write concern error says the write was applied, and a
  refusal before the write was sent (by bsonic, or by the driver once it has a connection, such
  as a document over 16 MiB) says it was not: both keep their errors. A standalone server takes
  no retries, so the connection the driver checks out for a retry it then cannot send does not
  count there (`Backend::retries_writes`).
* A cancelled write of one command that may have been sent is not cut off: the dropped future
  hands its request to the runtime, where it finishes within the client's `timeout` and reports
  its outcome (applied, refused with its error and code, or unknown) as an `operation.cancelled`
  event. A write not sent yet is dropped and never sent. A write of several commands (an
  `insert_many()` over the server's limits, a batch) is split into its commands by bsonic, at or
  under the limits the driver splits at (100,000 writes, 48 MB less the command's room), so that
  the core knows which it sent: each command counts the connections it checks out
  (`bulk::Commands`), and as the write is dropped, the commands that checked out none are dropped
  and never sent, and those that did finish detached. Its event counts what its writes did
  (`applied`, `refused`, `unknown`, `unsent`), and the instances of a cancelled batch remember the
  writes of the requests it started, as a cancelled write of one document does.
* A write that finished before its caller took the outcome reports it the same way: the
  cancellation came after the native call ended on the runtime, before its task resumed. The core
  leaves the outcome's report with the call (`bsonic_core::Undelivered`, from `delivering()`), and
  the binding keeps it with the outcome until the event loop hands the outcome over: a call whose
  asyncio future was cancelled meanwhile drops it unbuilt, which emits the event. A future the
  loop resolved before the task was cancelled (a timer that expires in the same iteration of the
  loop) holds the outcome, which the core never learns was not taken: `Client._call` reports a
  write that its cancelled task never took from it, with the same fields.
* A model instance remembers a write of it whose outcome is unknown, or that was cancelled, and
  its next write first settles it with one read by id from the primary. A version token the
  write set, the document a create sent, or a document gone after a delete says that it was
  applied: the instance becomes what the write left (an update keeps the fields changed on the
  instance since, unless the update changed them too, which is refused), its `after_*` hooks run,
  and a call that is the same write is not sent again. A write that was not applied lets the call
  go on. What one read cannot tell (an update or a conditional save of a model without a
  version, an update of an instance that was not read, a create whose stored document is not the
  one it sent) raises `WriteOutcomeUnknownError` again until `refresh()`, or until the document
  is gone.
* The read that settles a cancelled write, and `refresh()`, wait first for the write to end: a
  write that was sent goes on detached until the server answers, and a read before that can find
  it not applied, so that the call sends it again (#101). The core counts the writes it finishes
  detached (`bsonic_core::tracker::detached_writes`), and the binding the Rust tasks of cancelled
  calls that have not stopped yet (a task aborted on the event loop's thread stops at its next
  await point, on a thread of the runtime, and a detached write begins there);
  `_core.cancelled_writes_ended()` waits for those begun before it, and the instance's unresolved
  write records whether its call was cancelled, so that only such a read waits. The wait ends
  within the client's `timeout`, as the detached write does, and waits for every write the process
  is finishing detached, not only the instance's: they are rare, and a read that waited for too few
  would be wrong.

## Consequences

* A retryable error of a write says that it was not applied, and `WriteOutcomeUnknownError` that
  the document must be read before the write is sent again. An error that says that a write was
  applied (a write concern error, or that of an `insert_many` that inserted documents) is not
  retryable, whatever its code and labels say: the driver retries such a write as a retry the
  server recognizes, but a new call would apply it a second time.
* A retry that fails with a retryable error is reported as unknown even when both attempts were
  answered (two `NotWritablePrimary` answers during an election): a false alarm rather than an
  invitation to apply a write twice.
* The caller of a cancelled write does not wait for it; its session stays busy, and the client's
  `timeout` bounds it.
* Settling costs one read, and only instances with an unresolved write pay it.
* A cancelled batch costs a read for each instance whose request had started, as its next write
  settles it, even when the request was never sent.
* Batches settle an instance's earlier unresolved write before they send a new one, and
  `WriteOutcomeUnknownError.document` is the document a read found
  ([ADR 0027](0027-batches-settle-unknown-writes.md)).
