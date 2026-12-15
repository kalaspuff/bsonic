# bsonic documentation

bsonic is a typed, async MongoDB ODM (object-document mapper) for Python with a Rust core. Start with
[Getting started](guides/getting-started.md); the compact all-in-one reference is the
[usage guide](../python/bsonic/AGENT_GUIDE.md) (also printed by `bsonic guide`).

The guides' snippets show the body of an async function, with a `client` and the models of the
page: `await` works there, not at the top of a script, where it is a `SyntaxError`. Run them in
`async def main()` with `asyncio.run(main())`, as [Getting started](guides/getting-started.md#connect)
does, or paste them into `python -m asyncio`, Python's REPL that takes `await` at its prompt.
`bsonic.testing.memory_client()` gives a client without a server. The blocks marked for it in the
source of each page are run and type-checked in CI (`scripts/check_guides.py`).

## Guides

| Guide | Covers |
| --- | --- |
| [Getting started](guides/getting-started.md) | Install, connect, the first documents and models |
| [Modeling](guides/modeling.md) | Models, fields and their types, validation, embedded documents, unions, polymorphic models, codecs, indexes and shard keys, documents whose shape changed |
| [Pydantic models](guides/pydantic.md) | `bsonic.PydanticModel`: markers, how their types are stored, exact and validated reads, typed paths |
| [Queries and updates](guides/queries.md) | Typed paths, conditions, sort keys, update actions and their guards, values from user input |
| [Reading and writing models](guides/repositories.md) | Repositories, reads by id, queries and keyset pages, saves of what changed, version checks, updates, upserts, deletes, batches, hooks |
| [Aggregations of models](guides/aggregation.md) | Typed pipelines: stages, groups and accumulators, lookups, result models, raw stages and their variables |
| [Reading and writing documents](guides/reading-and-writing.md) | Collections of dicts: queries, cursors, updates, aggregation, indexes, commands |
| [Transactions and sessions](guides/transactions-and-sessions.md) | Transactions of models and of functions, their retries, causally consistent sessions, snapshot reads |
| [Files (GridFS)](guides/gridfs.md) | Files of any size in a bucket: uploads and downloads streamed in batches, ranges and revisions, typed ids, cancelled uploads, files of models, indexes, transactions, PyMongo's GridFS |
| [Change streams](guides/change-streams.md) | Changes as they happen, of collections and of models, resume tokens, images, raw batches |
| [Read preference and concerns](guides/read-preference-and-concerns.md) | Which members serve reads, what data they see, how writes are acknowledged |
| [Errors and retries](guides/errors-and-retries.md) | What fails, retries, timeouts, cancellations, writes whose outcome is unknown |
| [Observability](guides/observability.md) | Events and logging, OpenTelemetry spans and metrics, usage records per request, middleware |
| [Performance](guides/performance.md) | What reads and writes cost the client, against PyMongo, and how to measure it again |
| [Testing](guides/testing.md) | The pytest plugin (a client for each test, in memory or on a server), the in-memory MongoDB, what it covers and refuses, faults, time to live, events in tests |
| [Web applications](guides/web-applications.md) | FastAPI and GraphQL: a client per process, models in responses, Strawberry on pydantic models (ids and references as `ID`, a DataLoader of references), N+1 reads, list endpoints with filters and sorts from the request, paging |
| [Application patterns](guides/patterns.md) | Migrations that run once, a job queue, soft deletes, tenants and access filters, counters and read models, caches, evolving data |
| [Constraints and concurrency](guides/constraints-and-concurrency.md) | Unique values, versions, conditions as business rules, immutable fields, idempotency, when a transaction is needed |
| [Deployment](guides/deployment.md) | Clients and forking servers, pool and timeouts, TLS and Atlas, authentication, concerns, limits, observability, a production checklist |
| [Moving from another ODM](guides/moving-from-another-odm.md) | From PyMongo, Motor or a pydantic-based ODM: a mapping table and a step-by-step plan |

## Reference

| Page | Contents |
| --- | --- |
| [Configuration](reference/configuration.md) | Every option of `Client`, the testing helpers, field and index options (checked against the code) |
| [Errors](reference/errors.md) | Every exception and when it is raised (checked) |
| [Events](reference/events.md) | Every event kind with its logger and level (generated) |
| [BSON types](reference/bson-types.md) | How documents convert between BSON and Python |

## What bsonic does not do yet

bsonic is alpha: the API may change in 0.x minor versions, and the
[changelog](../CHANGELOG.md) says what changed. Known limits of this release:

- Authentication is SCRAM-SHA-256 and SCRAM-SHA-1, MONGODB-X509 (with no user named: the server takes it
  from the client certificate), PLAIN (LDAP) or MONGODB-OIDC on
  Kubernetes (`ENVIRONMENT:k8s`). The driver is built without MONGODB-AWS, GSSAPI (Kerberos) and
  Azure or GCP OIDC authentication, SOCKS5 proxies, password-protected client keys and zstd
  compression: a connection string that asks for one fails at first use with
  `ConfigurationError`, which says what to use instead
  ([configuration](reference/configuration.md)).
- No client-side field level encryption or queryable encryption.
- The in-memory MongoDB refuses by name what it does not implement: collations
  other than the simple one ([ADR 0025](adr/0025-in-memory-collations.md) says why),
  text search, `$near` and geospatial queries of lines and polygons, wildcard indexes, and many aggregation stages and
  expression operators ([Testing](guides/testing.md) lists them).
- Free-threaded Python (3.14t, 3.15t) is beta: the test suite passes without the GIL, but it has
  seen less use, and uvloop's event loop crashed once on 3.15t as it closed
  ([issue #65](https://github.com/kalaspuff/bsonic/issues/65)).

## Design

- [Architecture](architecture.md): layers, pipelines, invariants, extension points.
- [Architecture decision records](adr/README.md): why things are the way they are.
- [Parity of the query engine](parity/README.md): what the in-memory query engine answers as
  MongoDB 7.0 and 8.0 do, and what it refuses.
- [Examples](../examples/README.md): runnable programs, executed by the test suite.
