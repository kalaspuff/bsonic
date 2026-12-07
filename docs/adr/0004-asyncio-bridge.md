# 0004: An own asyncio bridge: results delivered through per-loop ports

Status: Accepted, amended by 0021

## Context

Every native call returns an awaitable, and its result must become Python objects: for a query,
thousands of documents. dynamoxy measured that bridging through `pyo3-async-runtimes` (two
Tokio tasks per call, a blocking-pool thread that takes the GIL to call
`loop.call_soon_threadsafe`) cost more than the work itself, and replaced it with a bridge of
its own ([dynamoxy's ADR 0010](https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0010-asyncio-bridge.md)).
bsonic has the same needs, and documents larger than DynamoDB's items.

## Decision

* `crates/bsonic-py/src/runtime.rs` is dynamoxy's bridge: runtime threads never attach to
  Python; a call's future produces a `Deferred` (a closure that builds the Python result or
  exception), queued on the event loop's `Port`.
* A `Port` per event loop owns the completion queue and a pipe whose read end the loop watches
  (`loop.add_reader`; a socket pair until [#138](https://github.com/kalaspuff/bsonic/issues/138),
  which cost each wake-up about 1 µs more CPU); loops without `add_reader` (the Windows proactor
  loop) are woken with `call_soon_threadsafe` from a blocking thread instead. The pipe belongs to
  the reader callback the loop holds (`Reader`), and closes when the loop lets go of it: as it
  closes, on its own thread, or when it is freed. A loop says it is closed as its `close()`
  starts (uvloop before it stops polling), so no other thread may close it, nor free the futures
  of a closed loop, whose tasks could then call the loop while it closes: a thread releases the
  pending calls of the closed loops it ran when it registers another loop, and those of loops
  whose thread exited (#65).
* Results are built on the loop's thread for about 5 ms at a time (`STEP_BUDGET`): the
  documents of a batch decode in steps (`Deferred::in_steps`, `BatchDecoder`), and the loop
  runs other tasks between the steps. dynamoxy's 1 ms steps cost more here: CPython's garbage
  collector runs between steps and walks the new objects again. Reading 100,000 documents of 11
  fields with `find().to_list()` from a local mongod, with a task sleeping 1 ms at a time beside
  it (CPython 3.15, the median of five runs): 1 ms steps ran 206 collections (84 ms), 5 ms steps
  45 (57 ms); the longest pause of the other task was 40 ms and 26 ms, and the whole read took
  341 ms and 319 ms (the runs overlap, from 296 to 360 ms). The decoding and encoding spike
  ([docs/design/performance.md](../design/performance.md)) measured the same with dataclasses.
* Cancelling the awaitable aborts the Tokio task, or drops a result being converted. (A write
  that may have been sent finishes instead: [ADR 0021](0021-unknown-write-outcomes.md).) The
  runtime is reset in a forked child and stopped at interpreter exit.

## Consequences

* A call costs no thread handoff with the GIL held; the only GIL holder converting results is
  the loop's thread, which holds it anyway.
* A large batch stalls the loop for about 5 ms at a time instead of for its whole conversion.
* A raw batch (`find_raw_batches`) is handed over at once, whatever its size: it is not decoded.
* The bridge works the same under asyncio and uvloop (the test suite runs on both:
  `BSONIC_TEST_EVENT_LOOP=uvloop`).
