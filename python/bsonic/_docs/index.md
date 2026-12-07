# bsonic documentation

bsonic is a typed, async MongoDB ODM (object-document mapper) for Python with a Rust core. Start with
Getting started (`bsonic guide getting-started`); the compact all-in-one reference is the
usage guide (`bsonic guide usage`) (also printed by `bsonic guide usage`).

The guides' snippets show the body of an async function, with a `client` and the models of the
page: `await` works there, not at the top of a script, where it is a `SyntaxError`. Run them in
`async def main()` with `asyncio.run(main())`, as Getting started (`bsonic guide getting-started#connect`)
does, or paste them into `python -m asyncio`, Python's REPL that takes `await` at its prompt.
`bsonic.testing.memory_client()` gives a client without a server. The blocks marked for it in the
source of each page are run and type-checked in CI (`scripts/check_guides.py`).

## Guides

| Guide | Covers |
| --- | --- |
| Getting started (`bsonic guide getting-started`) | Install, connect, the first documents and models |
| Modeling (`bsonic guide modeling`) | Models, fields and their types, validation, embedded documents, unions, polymorphic models, codecs, indexes and shard keys, documents whose shape changed |
| Pydantic models (`bsonic guide pydantic`) | `bsonic.PydanticModel`: markers, how their types are stored, exact and validated reads, typed paths |
| Queries and updates (`bsonic guide queries`) | Typed paths, conditions, sort keys, update actions and their guards, values from user input |
| Reading and writing models (`bsonic guide repositories`) | Repositories, reads by id, queries and keyset pages, saves of what changed, version checks, updates, upserts, deletes, batches, hooks |
| Aggregations of models (`bsonic guide aggregation`) | Typed pipelines: stages, groups and accumulators, lookups, result models, raw stages and their variables |
| Reading and writing documents (`bsonic guide reading-and-writing`) | Collections of dicts: queries, cursors, updates, aggregation, indexes, commands |
| Transactions and sessions (`bsonic guide transactions-and-sessions`) | Transactions of models and of functions, their retries, causally consistent sessions, snapshot reads |
| Files (GridFS) (`bsonic guide gridfs`) | Files of any size in a bucket: uploads and downloads streamed in batches, ranges and revisions, typed ids, cancelled uploads, files of models, indexes, transactions, PyMongo's GridFS |
| Change streams (`bsonic guide change-streams`) | Changes as they happen, of collections and of models, resume tokens, images, raw batches |
| Read preference and concerns (`bsonic guide read-preference-and-concerns`) | Which members serve reads, what data they see, how writes are acknowledged |
| Errors and retries (`bsonic guide errors-and-retries`) | What fails, retries, timeouts, cancellations, writes whose outcome is unknown |
| Observability (`bsonic guide observability`) | Events and logging, OpenTelemetry spans and metrics, usage records per request, middleware |
| Performance (`bsonic guide performance`) | What reads and writes cost the client, against PyMongo, and how to measure it again |
| Testing (`bsonic guide testing`) | The pytest plugin (a client for each test, in memory or on a server), the in-memory MongoDB, what it covers and refuses, faults, time to live, events in tests |
| Web applications (`bsonic guide web-applications`) | FastAPI and GraphQL: a client per process, models in responses, Strawberry on pydantic models (ids and references as `ID`, a DataLoader of references), N+1 reads, list endpoints with filters and sorts from the request, paging |
| Application patterns (`bsonic guide patterns`) | Migrations that run once, a job queue, soft deletes, tenants and access filters, counters and read models, caches, evolving data |
| Constraints and concurrency (`bsonic guide constraints-and-concurrency`) | Unique values, versions, conditions as business rules, immutable fields, idempotency, when a transaction is needed |
| Deployment (`bsonic guide deployment`) | Clients and forking servers, pool and timeouts, TLS and Atlas, authentication, concerns, limits, observability, a production checklist |
| Moving from another ODM (`bsonic guide moving-from-another-odm`) | From PyMongo, Motor or a pydantic-based ODM: a mapping table and a step-by-step plan |

## Reference

| Page | Contents |
| --- | --- |
| Configuration (`bsonic guide configuration`) | Every option of `Client`, the testing helpers, field and index options (checked against the code) |
| Errors (`bsonic guide errors`) | Every exception and when it is raised (checked) |
| Events (`bsonic guide events`) | Every event kind with its logger and level (generated) |
| BSON types (`bsonic guide bson-types`) | How documents convert between BSON and Python |

## What bsonic does not do yet

bsonic is alpha: the API may change in 0.x minor versions, and the
[changelog](https://github.com/kalaspuff/bsonic/blob/main/CHANGELOG.md) says what changed. Known limits of this release:

- Authentication is SCRAM-SHA-256 and SCRAM-SHA-1, MONGODB-X509, PLAIN (LDAP) or MONGODB-OIDC on
  Kubernetes (`ENVIRONMENT:k8s`). The driver is built without MONGODB-AWS, GSSAPI (Kerberos) and
  Azure or GCP OIDC authentication, SOCKS5 proxies, password-protected client keys and zstd
  compression: a connection string that asks for one fails at first use with
  `ConfigurationError`, which says what to use instead
  (configuration (`bsonic guide configuration`)).
- No client-side field level encryption or queryable encryption.
- The in-memory MongoDB refuses by name what it does not implement: change streams, collations
  other than the simple one ([ADR 0025](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0025-in-memory-collations.md) says why),
  pipeline-style updates, text, geospatial and wildcard indexes, and many aggregation stages and
  expression operators (Testing (`bsonic guide testing`) lists them).
- Free-threaded Python (3.14t, 3.15t) is beta: the test suite passes without the GIL, but it has
  seen less use, and uvloop's event loop crashed once on 3.15t as it closed
  ([issue #65](https://github.com/kalaspuff/bsonic/issues/65)).

## Design

- [Architecture](https://github.com/kalaspuff/bsonic/blob/main/docs/architecture.md): layers, pipelines, invariants, extension points.
- [Architecture decision records](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/README.md): why things are the way they are.
- [Parity of the query engine](https://github.com/kalaspuff/bsonic/blob/main/docs/parity/README.md): what the in-memory query engine answers as
  MongoDB 7.0 and 8.0 do, and what it refuses.
- [Examples](https://github.com/kalaspuff/bsonic/blob/main/examples/README.md): runnable programs, executed by the test suite.
