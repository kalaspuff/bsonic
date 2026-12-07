# bsonic

> A typed, async MongoDB ODM for Python (3.12+) with a Rust core on the official MongoDB driver: models with `Attr[T]` fields or pydantic, repositories, typed queries (distinct values, ids, partial and projected reads) and update actions, keyset pages, saves with version checks, unique fields and indexes declared on models, batches, transactions, change streams, typed aggregations, OpenTelemetry, and an in-memory MongoDB for tests.

Read the usage guide first; it ships with the package (`bsonic guide usage`) and always matches the installed version. So do the guides, the reference, the skill and this map: `bsonic guide` lists the pages, `bsonic guide <page>` prints one and `bsonic guide <page>#<section>` a section of it, so an agent offline needs no GitHub.

## Usage

- Usage guide (AGENT_GUIDE.md) (`bsonic guide usage`): rules of thumb, a complete program, modeling, queries, reads, writes, batches, transactions, aggregations, change streams, configuration, errors, observability, testing, recipes of a web application (FastAPI, soft delete, versions, filters and pages, job claim, GridFS, GraphQL), limits
- Skill for application repositories (`bsonic guide skill`): non-negotiable rules and a skeleton
- A default client (`bsonic guide getting-started#without-passing-the-client`): model calls without a client use `bsonic.use(client)` (a scope) or `bsonic.set_default_client(client)` (process-wide)
- Stored properties (`bsonic guide modeling#stored-properties`) and what changed (`bsonic guide repositories#what-changed`): `@bsonic.stored` stores a computed value on every write for queries and indexes; `bsonic.changed(instance)` lists the fields `save()` would write
- References between models (`bsonic guide modeling#references-between-models`): `Attr[bsonic.Ref[Customer]]` stores the id; `Order.find(client).fetch(Order.customer)` loads them with the read (`order.customer.value` is the `Customer`, typed) and `.join(Order.customer, Customer.name == "Ada")` filters by a field of the customer in one aggregate (repositories (`bsonic guide repositories#references-loaded-with-the-read`), queries (`bsonic guide queries#through-a-reference`)); `await order.customer.fetch()` reads one when asked; `await bsonic.fetch_refs(orders, Order.customer)` reads many with one query per model; `lookup(Order.customer, into=...)` joins them in aggregations; nothing loads or cascades implicitly, and delete rules (`bsonic guide modeling#delete-rules`) (`field(on_delete="cascade" | "nullify" | "pull" | "deny")`) cascade a delete in one transaction, with `bsonic.import_models()` at start-up
- Hooks (`bsonic guide repositories#hooks`): `@bsonic.before_save`, `after_save`, ... `after_load` on model methods; hooks of the client (`bsonic guide repositories#hooks-of-the-client`) for auditing, cache eviction, outbox writes and metrics across models: `@client.hook("after_save", User)` (or no model: every model) on `(instance, context: bsonic.HookContext)`, run after the model's own; `repo.without_hooks()` skips both for backfills
- Testing (`bsonic guide testing#the-pytest-plugin`): the opt-in pytest plugin (`pytest_plugins = ["bsonic.testing.pytest"]`): a fresh in-memory MongoDB client per test (`bsonic_client`, `bsonic_use`), indexes of the models ensured (`bsonic_index_modules`), the same tests on a server with `--bsonic-uri`; `client.ensure_indexes()` with no models takes every declared model (`bsonic.declared_models()`)
- [Examples](https://github.com/kalaspuff/bsonic/blob/main/examples/README.md): runnable programs (quickstart, models, pydantic models, aggregations, transactions, change streams, read preference, observability, testing)
- Guides (`bsonic guide index`): getting started, modeling, pydantic models, queries and updates, reading and writing models and documents, aggregations, transactions and sessions, files (GridFS), change streams, read preference and concerns, errors and retries, observability, performance, testing
- Files (GridFS) (`bsonic guide gridfs`): `client.gridfs("avatars")`; `await bucket.upload(name, data)` from bytes, a file or an (async) iterable; `async for chunk in bucket.download(id)` (ranges, revisions by name), `read()`, `find()` of `GridFSFile` records, `delete()`, `rename()`; streamed in about 8 MiB batches, a cancelled upload deletes its chunks, files shared with PyMongo's GridFS; typed ids (`id_type=str`)
- Web applications (`bsonic guide web-applications`): FastAPI and Strawberry GraphQL (`bsonic.strawberry`: ids and references as `ID`, a DataLoader over `fetch_refs()`), N+1 reads, list endpoints with filters and sorts from requests, paging
- Application patterns (`bsonic guide patterns`): migrations that run once, job queue, soft deletes, tenants, counters, caches, evolving data
- Constraints and concurrency (`bsonic guide constraints-and-concurrency`): unique values, versions, conditions, immutable fields, idempotency, transactions
- Deployment (`bsonic guide deployment`): clients and forks, pool and timeouts, TLS and Atlas, authentication, limits, production checklist
- Moving from another ODM (`bsonic guide moving-from-another-odm`): mapping table, step-by-step plan and the traps that change results without an error, from PyMongo, Motor or a pydantic-based ODM

## Reference

- Configuration (`bsonic guide configuration`): every option
- Errors (`bsonic guide errors`): every exception and when it is raised
- Events (`bsonic guide events`): every event kind
- BSON types (`bsonic guide bson-types`): how documents convert between BSON and Python
- [Type stubs of the native module](https://github.com/kalaspuff/bsonic/blob/main/python/bsonic/_core.pyi)

## Development

- [AGENTS.md](https://github.com/kalaspuff/bsonic/blob/main/AGENTS.md): how to change bsonic (layers, commands, checklists)
- [Architecture](https://github.com/kalaspuff/bsonic/blob/main/docs/architecture.md): layers, pipelines, invariants
- [Decisions](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/README.md)
