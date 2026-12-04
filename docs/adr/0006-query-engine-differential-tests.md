# 0006: An own query engine in the core, held to real servers by differential tests

Status: Accepted

## Context

bsonic is to have an in-memory backend, so that applications test their code without a server
(`bsonic.testing.memory_client()`), and so that the model layer's tests run in milliseconds. A
backend that answers differently from MongoDB is worse than none: tests pass that fail in
production, or the other way round. MongoDB's query language is large and its edges are subtle:
how values of different types compare, how paths go through arrays, which documents an upsert
builds, how many documents an update reports as modified, in which order equal sort keys come
out, and the code and wording of every error. The edges also move between releases.

Running a real `mongod` in-process is not possible, and translating queries into another
database's language moves the problem rather than solving it.

## Decision

* The Rust core has its own query engine, `bsonic_core::mql`: filters, updates, sorts, and later
  projections and aggregation pipelines, evaluated over BSON documents (owned or raw). It does no
  I/O and knows nothing of Python; the in-memory backend calls it.
* It follows a release, `mql::Version` (7.0 or 8.0), and gives that release's answers, errors
  included: the same code and message. Where an algorithm of the server shows in the answers, the
  engine does what the server does, step for step: its sorts (introsort, the heap of a limit, 7.0's
  stable sort) so that equal keys end up where the server puts them, its query optimizer's rewrites
  where they decide what an upsert inserts, and its rule for when an update modified a document.
* What it does not implement it refuses with `Error::NotImplemented`, naming the operator or
  feature. It never answers with a guess.
* Differential tests (`crates/bsonic-core/tests/mql_differential`) run every case on the engine and
  on a real server, started by `scripts/mongodb.py` ([ADR 0003](0003-real-mongod-without-docker.md)),
  and require the same answer. Hand-written cases are named for the rule they show; generated cases
  (proptest) add random filters and updates. CI runs them against each release the engine follows,
  and [docs/parity](../parity/README.md) records what the servers answered.

## Consequences

* A new MongoDB release takes a run of the differential tests against it, and a `Version` where
  its answers differ. Releases the engine does not follow are not tested (the tests skip them).
* The server's source is the reference for how an answer comes about; the differential tests are
  the reference for what the answer is. A change to the engine comes with cases that show the rule.
* The engine's regular expressions are not PCRE: patterns that use what only PCRE has are refused
  rather than run with another meaning.
* The engine is fast enough for tests at scale. Measured with `cargo bench -p bsonic-core --bench
  mql` (criterion, in a 4-CPU VM on Apple silicon): a filter over 100,000 raw documents takes 7 to
  36 ms, sorting them by a field 44 ms (the top 10: 33 ms), and an update of one document 1 to
  3.5 µs. Owned `Document`s filter faster while they fit in the CPU's caches (34 ns a document
  against 68 ns for an equality, over 1,000), but 5 to 7 times slower over 100,000 (46 ms
  against 8 ms), since each of their fields is an allocation of its own: the in-memory backend is
  to keep documents as raw BSON.
