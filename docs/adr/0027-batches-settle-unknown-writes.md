# 0027: Batches settle an instance's earlier unknown write before they send its new one, and `WriteOutcomeUnknownError.document` is the document found

Status: Accepted

## Context

A model instance remembers a write of it whose outcome is unknown (its answer was lost, or its
call was cancelled), and its next write of its own settles it with one read by id
([ADR 0021](0021-unknown-write-outcomes.md)): a write that was applied is not sent again, and what
a read cannot tell (an `update()` of a model without a version) raises `WriteOutcomeUnknownError`
until `refresh()`. Batches ([ADR 0017](0017-batch-writes.md)) sent their writes without that
read: a versioned write failed as a version conflict and a repeated `create()` as a duplicate, even
when the earlier write was the instance's own, and an `update()` of a model without a version,
sent again, could apply twice; `BatchWriter.update()` refused that last case when it was queued
(#64). The design's error table ([api.md](../design/api.md) section 6.7) gives
`WriteOutcomeUnknownError` a `.document` without saying whether it is the document sent or the
one found while settling.

## Decision

* **A batch settles first.** Before a batch is prepared, each of its instances with an unresolved
  write is settled as the instance's next write of its own would settle it: one read of its
  document by id from the primary, the reads of the batch made together, then each write settled in
  the batch's order (the reads alone run concurrently, so `after_*` hooks of the writes found applied
  run one after another, as a batch's own do). Writes that need no read (`put()`, and `save()`
  without a condition, of a model without a version) are forgotten, as they are for a write of one
  document. The settling shares its code with the write of one document (`Repository._settling`,
  `_settling_read`, `_settled`), so both decide alike: the read of a write whose call was cancelled
  waits until the write, which the core finishes detached, has ended
  ([ADR 0021](0021-unknown-write-outcomes.md); #101).
* **What it finds has a place in the result.** A write found applied leaves the instance as it left
  the document. The batch's write of the same kind (`create()`, `delete()`, or `update()` with the
  same actions) is then done: it is not sent, it counts in `BatchWriteResult` by its kind (as a
  write of one document returns as if it had written), and `BatchWriteResult.found_applied` counts
  how many of those writes an earlier attempt had applied. Another write goes on from there, as a
  write of one document does. A write found not applied lets the batch's write go.
* **A write still unknown is not sent.** When the read cannot tell, the batch's write fails in
  `BatchWriteError.failed` with `WriteOutcomeUnknownError` (no new attribute: `.failed` already
  holds the writes whose outcome is unknown, and the instance needs `refresh()` in both cases), and
  an ordered batch sends nothing after it (`.unsent`). The other writes are sent. This replaces the
  refusal when an update is queued (#64): the batch decides with the read, as a write of one
  document does, rather than refuse without one.
* **`WriteOutcomeUnknownError.document` is the document found.** It is the document as stored when
  bsonic settled the write and the read could not tell, decoded as the model's instance
  (`ConditionalCheckFailedError.document` is decoded the same way), and `None` when nothing was read:
  the error of the write whose answer was lost, or of a batch's request. It is what helps decide
  what to do (whether the increment shows, what another writer left); the document sent is the
  instance itself, which the caller holds.
* **Simpler than a version for every write.** A token written with every write, versioned or not
  (dynamoxy's write ids), would settle updates of models without a version too, but it changes
  what every document stores. A read per unresolved instance keeps the guarantee (nothing applied
  twice behind the caller's back) with what bsonic writes anyway, and costs only the instances that
  have an unresolved write.

## Consequences

* An unversioned `update()` repeated through a batch cannot apply twice: the batch reads, cannot
  tell, and does not send it.
* `BatchWriter.update()` no longer raises when an update is queued; the flush reports it.
* A batch of instances without unresolved writes costs what it did: the check is one slot read per
  instance.
* A batch with unresolved instances costs a read for each of them, made together (about one round
  trip). A read that fails fails the batch before anything is sent (a batch writer keeps the writes queued),
  and what settling one write raises is raised with its place in the batch. A `ValueError` (an update
  found applied changed fields the instance has unsaved changes of) leaves the instance unsettled,
  and its write is dropped, as a write that cannot be prepared is; an `after_*` hook's exception, or
  a cancellation while one runs, comes once the instance is settled, so its write is done or stays
  queued to be sent. The writes found applied are done: a batch writer counts them in its result
  and drops them from its queue, and `batch_create()`, `batch_put()` and `batch_delete()` name them
  in a note on the exception.
