# 0011: Change streams read as raw batches, resumed by bsonic as MongoDB's drivers resume them

Status: Accepted

## Context

The low-level API needs change streams on collections, databases and the deployment, before the
model layer's typed changes ([docs/design/api.md, section 8](../design/api.md#8-change-streams))
build on them. They should reach Python as batches, decoded in steps like a cursor's or kept as
`RawBatch`es, and survive failovers as MongoDB's drivers make them do
([change streams specification][spec]): after a resumable error, the stream is opened again from
its last resume token.

The driver (`mongodb` 3.10) has change streams that resume, but they hand over one event at a
time, deserialized one by one, and keep the token of the server's empty batches
(`postBatchResumeToken`) to themselves between events. Its raw batch cursor hands over the
server's replies as they came, but does not resume.

Several behaviours were open: what a stream does after an invalidation and after an error it
cannot resume after, what `resume_token` means when a batch is handed out one change at a time,
whether a stream can run in a session, and whether a standalone server is refused before I/O.

## Decision

* **Raw batches, and bsonic's own resume rules.** The driver backend opens a change stream as an
  `aggregate` with a `$changeStream` stage through the driver's raw batch cursor, and implements
  the specification's rules in `backend/driver/change_stream.rs`: an error is resumable when it is
  not the server's (a network error, no server to select), when it is `CursorNotFound`, when the
  server labels it `ResumableChangeStreamError`, or when its code is one of the specification's
  resumable codes (a failover, a shutdown, a stale shard version, a network error), labelled or
  not. The specification reads that list only for servers before 4.4, which label the errors
  themselves; bsonic reads it on every server version, since MongoDB 9.0 answers the `getMore` of
  a stream on a primary that stepped down with `InterruptedDueToReplStateChange` (11602) and no
  label (#209), and a stream that ended there would end at every failover. The codes all say the
  server's state changed under the cursor, so resuming after them repeats nothing. The stream is then opened again once, within
  the same read, from the last token (`startAfter` while the stream started with it and has
  returned no change, else `resumeAfter`), or from the cluster time it started at. The token is the
  server's `postBatchResumeToken` of each batch, else the `_id` of its last change. A read
  cancelled midway leaves the stream usable: a resume that did not finish is done by the next
  read. So does a resume that fails with a resumable error (no server to select yet): the read
  raises it, and the next read tries again, where the drivers end the stream.
* **The port is additive.** `Backend::watch` returns a `ChangeStreamPort`; its default refuses
  with "change streams are not supported by the ... backend", so that the in-memory backend and
  other backends need no code until they have change streams. Each `ChangeBatch` carries the
  errors the stream resumed after, from which the core emits `change_stream.resumed`.
* **The resume token follows each change handed out.** `ChangeStream` hands a batch out one change
  at a time: `resume_token` is the `_id` of the last change returned while others of its batch are
  buffered, and the batch's token once the batch is read; an empty batch moves it on. Storing it
  after each change's effect never loses or repeats a change. `RawBatchChangeStream.resume_token`
  is the token after the last batch.
* **Invalidations and other errors end the stream.** An invalidation (the collection or database
  dropped or renamed) is the last change, and iteration then ends; an error that is not
  resumable is raised and ends the stream too. Either way `resume_token` says where to go on
  (`start_after=` after an invalidation, `resume_after=` after an error). The model layer can
  turn the invalidation into `ChangeStreamInvalidatedError`, as the design describes.
* **Streams start when entered.** `watch()` sends nothing; `async with`, `start()` or the first read
  opens the stream, and `start()` takes in the opening's batch (no I/O), so `resume_token` is the
  start's token right away. Changes are reported from the opening on, so that a program that
  starts the stream before its writes sees them.
* **No sessions.** Change streams take no `session=`: MongoDB refuses `$changeStream` in a
  transaction, and the causal consistency of a session adds nothing to a stream that reads the
  oplog in order.
* **Standalone servers are refused** with `UnsupportedTopologyError` and the code a standalone
  server answers `$changeStream` with (40573), before I/O when the driver's monitoring has said
  so, else as the server refuses.
* **Waiting is neither slow nor late.** A batch waits for changes up to `max_await_time`, so
  `watch_get_more` is measured, but never reported as `operation.slow`, and the client's `timeout`
  limits the time a batch takes beyond that wait (the server's 1 s when it is not set).

## Consequences

* Batches reach Python as the server sent them, and `try_next()` returns after each of the
  server's waits, so a loop can store the token and check for shutdown while nothing changes.
* bsonic keeps code that the driver also has: a fix to the drivers' resume rules has to be made
  here too. The unit tests cover where a stream resumes from, and the integration tests a resume
  after a fail point.
* A stream does not resume after any other server error (one without the label whose code is not
  in the list); the caller opens a new one from `resume_token`. A code that a later server sends
  without the label after a failover has to be added to the list; the failover tests
  (`tests/integration/test_failover.py`) step a primary down and kill it under a stream.
* Large events (over 16 MiB) fail as MongoDB fails them, unless the pipeline adds
  `$changeStreamSplitLargeEvent`; joining the fragments is left to the model layer.

[spec]: https://specifications.readthedocs.io/en/latest/change-streams/change-streams/
