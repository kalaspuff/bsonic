# bsonic documentation

bsonic is a typed, async MongoDB ORM for Python with a Rust core. This release has the client,
databases, collections, cursors, sessions, transactions and change streams, typed models and the
indexes they declare, pydantic models that bsonic stores, the typed paths that build their
conditions, sort keys and update actions, the repositories that read and write models, one
document or a batch at a time, typed aggregations of models, and an in-memory MongoDB for tests. See the [README](../README.md) for what exists so far.

## Guides

- [Getting started](guides/getting-started.md): install, connect, the first documents.
- [Modeling](guides/modeling.md): models, fields and their types, validation, embedded
  documents, unions, polymorphic models, codecs, and documents whose shape changed.
- [Pydantic models](guides/pydantic.md): `bsonic.PydanticModel`, pydantic models that are bsonic
  models too: markers, how their types are stored, exact and validated reads, typed paths.
- [Queries and updates](guides/queries.md): typed paths, conditions, sort keys and update
  actions, and values from user input.
- [Reading and writing models](guides/repositories.md): repositories, reads by id, queries and
  keyset pages, saves of what changed, version checks, updates, upserts, deletes, batches and
  hooks.
- [Aggregations of models](guides/aggregation.md): typed pipelines of a model's documents:
  stages, groups and accumulators, lookups, result models, raw stages and their variables.
- [Reading and writing documents](guides/reading-and-writing.md): collections of dicts: queries,
  cursors, updates, aggregation, indexes, and values from user input.
- [Transactions and sessions](guides/transactions-and-sessions.md): transactions and their
  retries, causally consistent sessions, snapshot reads.
- [Change streams](guides/change-streams.md): changes as they happen, resume tokens, raw batches.
- [Read preference and concerns](guides/read-preference-and-concerns.md): which members serve
  reads, what data they see, how writes are acknowledged, per database, collection and call.
- [Errors and retries](guides/errors-and-retries.md): what fails, and what to do about it.
- [Observability](guides/observability.md): events and logging, OpenTelemetry spans and
  metrics, usage records per request, middleware.
- [Performance](guides/performance.md): what reads and writes cost the client, against PyMongo,
  and how to measure it again.
- [Testing](guides/testing.md): the in-memory MongoDB, what it covers and refuses, faults,
  time to live, events and costs in tests.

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
