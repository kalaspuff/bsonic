# Architecture decision records

An ADR records a decision that shapes bsonic, with its context and consequences. Write one when a
change alters a layer boundary, a stored or wire format, a default with behavioural impact, or a
guarantee (an invariant in [architecture.md](../architecture.md)). Number them in order
(`NNNN-short-title.md`) and list them below; `scripts/check_consistency.py` checks the list.

Status values: **Accepted** (or **Accepted, amended by NNNN** when a later ADR adjusts it),
**Superseded by NNNN**, **Deprecated**.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-rust-core-python-api.md) | Rust core for protocol, timing and I/O; Python for models and application objects | Accepted |
| [0002](0002-official-driver-transport.md) | The official Rust driver as the transport, behind a backend port | Accepted |
| [0003](0003-real-mongod-without-docker.md) | Tests run against real mongod processes, downloaded and started without Docker | Accepted, amended by 0007 |
| [0004](0004-asyncio-bridge.md) | An own asyncio bridge: results delivered through per-loop ports | Accepted, amended by 0021 |
| [0005](0005-bson-type-mapping.md) | Every BSON type maps to one Python type bsonic owns, without pymongo | Accepted |
| [0006](0006-version-specific-wheels.md) | Version-specific wheels for CPython 3.12 to 3.15 and free-threaded 3.14t and 3.15t, not abi3 | Accepted |
| [0007](0007-mongodb-versions.md) | MongoDB 7.0 and later, tested on each supported series, and the version reported up | Accepted |
| [0008](0008-query-engine-differential-tests.md) | An own query engine in the core, held to real servers by differential tests | Accepted |
| [0009](0009-sessions-and-transactions.md) | Sessions that run one operation at a time, and transactions retried as MongoDB's drivers do, never re-running after an unknown commit | Accepted |
| [0010](0010-models-in-slots-built-by-rust-plans.md) | Model values in slots, read and written by a Rust plan per class | Accepted |
| [0011](0011-change-streams.md) | Change streams read as raw batches, resumed by bsonic as MongoDB's drivers resume them | Accepted |
| [0012](0012-typed-paths-compiled-against-the-schema.md) | Typed paths build conditions and updates, compiled against the model's schema | Accepted |
| [0013](0013-read-preference-and-concerns.md) | Read preference, read concern and write concern per client, database, collection and call, checked before anything is sent | Accepted |
| [0014](0014-repositories.md) | Repositories read and write models, with conditional writes of one document explained on failure | Accepted, amended by 0026 |
| [0015](0015-indexes-declared-on-models.md) | Indexes and shard keys declared on models, named as MongoDB names them, created and never dropped by `ensure_indexes()` | Accepted |
| [0016](0016-observability.md) | Every operation runs through one path that observes it only when something asks: spans per command in OpenTelemetry's conventions, three measurements, retries from connection checkouts, never values | Accepted |
| [0017](0017-batch-writes.md) | Batches give each write its own outcome on every MongoDB version: one `bulkWrite` on 8.0, a request per conditional write before | Accepted |
| [0018](0018-no-unsafe-code.md) | No `unsafe` code in either crate: instances are built with safe PyO3 calls, since a bug must raise rather than crash | Accepted |
| [0019](0019-in-memory-mongodb.md) | An in-memory MongoDB behind the backend port, answering what bsonic sends and refusing the rest by name | Accepted, amended by 0025 |
| [0020](0020-pydantic-models.md) | Pydantic models built in Rust as `model_construct()` builds them when that gives what validation would, and validated by pydantic per document otherwise | Accepted |
| [0021](0021-unknown-write-outcomes.md) | A write sent without an answer is never sent again: it raises `WriteOutcomeUnknownError`, a cancelled one finishes detached, and a model instance settles it with a read | Accepted, amended by 0027 |
| [0022](0022-model-change-streams.md) | Model change streams decode raw events by route and entity, join split events, and move their token only past whole changes | Accepted |
| [0023](0023-model-transactions.md) | Model transactions send prepared writes again rather than run code again, checks write a version, and sessions go where clients go | Accepted |
| [0024](0024-model-aggregations.md) | Model aggregations are immutable builders whose paths follow the documents of each stage, with results decoded by result models' plans | Accepted, amended by 0025 and 0026 |
| [0025](0025-in-memory-collations.md) | The in-memory MongoDB keeps refusing collations other than the simple one, since a server's come from ICU 57.1 | Accepted |
| [0026](0026-a-default-client-for-model-calls.md) | A default client for model calls: `bsonic.use(client)` (a scope of the current context) and `bsonic.set_default_client(client)` (process-wide); a client passed explicitly wins | Accepted |
| [0027](0027-batches-settle-unknown-writes.md) | Batches settle an instance's earlier unknown write before they send its new one, and `WriteOutcomeUnknownError.document` is the document found | Accepted |
| [0028](0028-distinct-values-ids-and-empty-queries.md) | `Query.distinct()` follows MongoDB's `distinct`, typed by the path and decoded with the field's type; `Query.ids()` reads the ids; `limit(0)` is no documents and sends nothing | Accepted |
| [0029](0029-partial-and-shaped-reads.md) | Partial instances (`only()`, `exclude()`) take top-level fields and remember how they were read; `read_only()` keeps no bytes; `project()` and `raw()` return a `ProjectedQuery`; `RawDocument` is a read-only mapping | Accepted |
| [0030](0030-the-id-under-any-name.md) | Any one field may be the id (`id_field()`, `field(stored_name="_id")`, `bsonic.Id()`); a model whose id is another field has no `id` and no alias, and a field named `id` is then ordinary | Accepted, amended by 0031 |
| [0031](0031-inferred-discriminators-and-typed-ids.md) | A union of documents without `discriminator=` takes the one field that each member declares as a `Literal` of a value of its own; `Query.ids()` is typed `list[Any]`, and `ids(path)` by the id's path | Accepted |
| [0032](0032-datetimes-as-epoch-milliseconds.md) | `bsonic.EpochMillisCodec()` stores datetimes as 64-bit epoch milliseconds, exactly; `created_at()`/`updated_at()` take it, TTL indexes refuse it | Accepted |
| [0033](0033-stored-properties-and-change-tracking.md) | `@bsonic.stored` stores a computed property on every write (reads compute it again; `update()` of an instance computes it in the same write; writes without the document are refused); `bsonic.changed()` is the diff `save()` sends | Accepted |
| [0034](0034-references-between-models.md) | `bsonic.Ref[M]` fields store the target's id in its exact type (a Rust kind that holds an ObjectId by its bytes); `fetch()` reads when asked and keeps a snapshot as `value`; `bsonic.fetch_refs()` reads many with one `batch_get()` per model; nothing loads or cascades implicitly | Accepted, amended by 0038 and 0042 |
| [0035](0035-a-pytest-plugin-and-a-registry-of-models.md) | An opt-in pytest plugin (`bsonic.testing.pytest`, synchronous fixtures that work under pytest-asyncio, anyio and xdist; a fresh in-memory client per test, or a database per test on a server) and `bsonic.declared_models()`, the registry that `ensure_indexes()` takes when given no models | Accepted |
| [0036](0036-an-index-lint-in-plan-indexes.md) | `plan_indexes()` and `ensure_indexes()` warn (`IndexWarning`, `report.warnings`) about declared indexes that start with the id or that another index starts with; they are created all the same, and `Index(allow=...)` or a warnings filter silences them | Accepted |
| [0037](0037-rules-across-fields-before-updates-of-instances.md) | `update()` of an instance whose actions all set or remove fields runs the rules across fields on the instance with those values applied, and refuses as `save()` would, before anything is sent (batches and transactions too); other updates cannot run them; a document an applied update returned that does not fit says the update was applied | Accepted |
| [0038](0038-delete-rules-of-references.md) | `field(on_delete="cascade" \| "nullify" \| "pull" \| "deny")` on references: every delete applies the rules of the model classes that exist (`bsonic.import_models()` at start-up) in one transaction with it, or refuses before any I/O (batches); `rules=False` and `atomic=False` opt out; `ReferencedError`; an index lint for their fields | Accepted |
| [0039](0039-gridfs-buckets.md) | GridFS buckets on the client (`client.gridfs(...)`), as the specification stores files: streamed in the core in batches of about 8 MiB per command, the files document written last, a cancelled upload deleting its chunks (a failed write's stay, invisible), typed ids matched with `$eq` | Accepted |
| [0040](0040-codecs-declared-once-per-type.md) | A type's codec is declared once: `__bsonic_codec__` on the class, or `bsonic.register_codec()` (module state) for a class the application does not own, before the model classes that hold it; fields at any depth, conditions, updates, and documents without a model (raw filters, `client.collection()`, pipelines) use it; a codec's value is never an operator | Accepted |
| [0041](0041-a-subclass-keeps-its-bases-collection.md) | A subclass of a stored model keeps its base's collection (naming another is refused, with the abstract-base pattern in the error): the same shape in two collections is an abstract base with a model of each, so that a `Draft` is never an `Article` to queries, references, delete rules or `isinstance` | Accepted |
| [0042](0042-references-loaded-with-the-read.md) | `Query.fetch(*paths)` loads references with the read (one `$in` per target model per batch; `first()`/`one()` one `aggregate`), `ref.value` the loaded target; `Query.join(path, *conditions)` is one `aggregate` with a `$lookup` and an `$elemMatch` of typed conditions on the target, ordered and paged by the model's fields; `RawBatch.split()` decodes each target once; chosen by measurement | Accepted |
| [0043](0043-schema-of-describes-what-a-model-declares.md) | `bsonic.schema_of(model)` returns a frozen, read-only `ModelSchema` (fields with stored name, type, default, constraints and options; stored properties; indexes; shard key; polymorphic entities), the same for native and pydantic models, built on each call, without I/O or private objects; `repr()` is a readable table | Accepted |
| [0044](0044-the-documentation-ships-in-the-package.md) | The guides, the reference, the skill, `llms.txt` and the map of the docs ship in the wheels and the sdist, copied from their sources at build time (`scripts/stage_docs.py`, links rewritten to `bsonic guide <page>`); `bsonic guide --list` lists the pages, `bsonic guide <page>[#section]` prints one; a bare `bsonic guide` is still the usage guide | Accepted |
| [0045](0045-leave-none-out-of-stored-documents.md) | `store_none=False` (class keyword, `field(store_none=...)`, `bsonic.StoreNone`) leaves a `None` out of stored documents: refused at class creation for fields whose default is not `None`, `save()` and `set(None)` `$unset`, reads and `== None` see no difference | Accepted |
