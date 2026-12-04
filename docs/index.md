# bsonic documentation

bsonic is a typed, async MongoDB ORM for Python with a Rust core. This release has the client,
databases, collections, cursors, sessions, transactions and change streams, typed models, and the
typed paths that build their conditions, sort keys and update actions; reading and writing
models through the client comes next. See the [README](../README.md) for what exists so far.

## Guides

- [Getting started](guides/getting-started.md): install, connect, the first documents.
- [Modeling](guides/modeling.md): models, fields and their types, validation, embedded
  documents, unions, polymorphic models, codecs, and documents whose shape changed.
- [Queries and updates](guides/queries.md): typed paths, conditions, sort keys and update
  actions, and values from user input.
- [Reading and writing](guides/reading-and-writing.md): queries, cursors, updates, aggregation,
  indexes, and values from user input.
- [Transactions and sessions](guides/transactions-and-sessions.md): transactions and their
  retries, causally consistent sessions, snapshot reads.
- [Change streams](guides/change-streams.md): changes as they happen, resume tokens, raw batches.
- [Read preference and concerns](guides/read-preference-and-concerns.md): which members serve
  reads, what data they see, how writes are acknowledged, per database, collection and call.
- [Errors and retries](guides/errors-and-retries.md): what fails, and what to do about it.
- [Observability](guides/observability.md): events, logging and metrics.

## Reference

- [Configuration](reference/configuration.md): every setting and option.
- [Errors](reference/errors.md): the exception tree.
- [Events](reference/events.md): every event kind.
- [BSON types](reference/bson-types.md): how documents convert between BSON and Python.

## Design

- [Architecture](architecture.md): layers, pipelines, invariants, extension points.
- [Architecture decision records](adr/README.md): why things are the way they are.
- [Parity of the query engine](parity/README.md): what the in-memory query engine answers as
  MongoDB 7.0 and 8.0 do, and what it refuses.
- [Examples](../examples/README.md): runnable programs, executed by the test suite.
