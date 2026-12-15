# Configuration reference

Every option of the public configuration surface. `scripts/check_consistency.py` verifies that
each parameter listed here exists in the code and that every parameter in the code is listed.
Durations accept seconds (`float`) or `timedelta`; durations longer than about 31 years
(1e9 seconds) mean no limit and are capped there. Counts are `int`s (not `float`s or `bool`s);
other types raise `TypeError`, values out of range `ValueError`, and settings the core checks
`ConfigurationError`, when the object is created. A `Client`'s connection string is the
exception: only its scheme is checked then, and it is parsed at first use (`connect()` or the
first operation), which raises `ConfigurationError` for a bad host or port, an unknown or invalid
option, or credentials that do not hold together (`auth_source` without a username).

## `Client(...)`

The connection string can say what MongoDB's
[connection string format](https://www.mongodb.com/docs/manual/reference/connection-string/)
defines, but for the options of features bsonic is built without (listed below the table); a
keyword argument given overrides it, `None` keeps what it says (else the default).

| Parameter | Default | Description |
| --- | --- | --- |
| `uri` | `"mongodb://localhost:27017"` | The connection string (`mongodb://` or `mongodb+srv://`): hosts, TLS, credentials, `replicaSet`, read and write concerns, ...; its database (`mongodb://host/app`) holds the collections of models whose class names none |
| `app_name` | `None` | The application name the server shows in its logs, `currentOp` and the profiler: at most 128 bytes of UTF-8, as MongoDB takes (a longer one, here or as the connection string's `appName`, is refused) |
| `username` | `None` | The user to authenticate as (instead of the connection string's), with the string's `authMechanism` and `authMechanismProperties`; not with `authMechanism=MONGODB-X509`, which takes the user from the client certificate (a user named is a `ConfigurationError` at first use) |
| `password` | `None` | The user's password; needs `username`; never shown by `repr()` or in messages |
| `auth_source` | `None` | The database that holds the user's credentials (default: the connection string's `authSource`, else, for a user of the string, its database, and for `username=`, `admin`, or `$external` with the string's `authMechanism=PLAIN` or `MONGODB-OIDC`; the `authSource` of a `mongodb+srv://` cluster's DNS TXT record applies to a user of the string alone, so a keyword user of another database names it here); needs a username, which is checked at first use |
| `connect_timeout` | `None` (10 s) | Time limit to establish a connection |
| `server_selection_timeout` | `None` (30 s) | How long an operation waits for a suitable server (a primary during a failover, say); then `ServerSelectionError` |
| `timeout` | `None` (no limit) | Time limit of each operation, waiting for a server included (a change stream's read: beyond its `max_await_time`); then `OperationTimeoutError`, or `WriteOutcomeUnknownError` for a write that was sent |
| `max_pool_size` | `None` (100) | Connections per server, at most |
| `min_pool_size` | `None` (0) | Connections per server kept open |
| `max_idle_time` | `None` (no limit) | How long a connection may stay idle in the pool |
| `retry_reads` | `None` (`True`) | Retry a read once after a network error or a failover |
| `retry_writes` | `None` (`True`) | Retry a write once after a network error or a failover, where MongoDB makes it safe (replica sets and sharded clusters) |
| `direct_connection` | `None` | Connect to the one host given, whatever its role in a replica set |
| `read_preference` | `None` (`"primary"`) | A `ReadPreference`, or a mode's name: `"primary"`, `"primaryPreferred"`, `"secondary"`, `"secondaryPreferred"` or `"nearest"` |
| `read_concern` | `None` (the server's: `"local"`) | `"local"`, `"majority"`, `"linearizable"`, `"available"` or `"snapshot"` |
| `write_concern` | `None` (the server's: `"majority"` on replica sets) | A `WriteConcern` |
| `compressors` | `None` (none) | Wire compressors to offer, in order of preference: `"snappy"`, `"zlib"` |
| `slow_operation_threshold` | `None` (off) | Operations slower than this emit `operation.slow` |
| `logging` | `None` | `LoggingConfig`; default: every event to the `bsonic.*` loggers at its default level |
| `telemetry` | `Telemetry()` | OpenTelemetry spans and metrics, recorded once the application configures an OpenTelemetry SDK; `None` turns them off (see `Telemetry(...)`) |
| `event_buffer` | `10000` | Core events buffered for hooks and logging before new ones are dropped (`events.dropped`) |
| `default_database` | `None` (the connection string's) | The database of models whose class names none, and of `client.collection(name)` |
| `collection_prefix` | `""` | Put before the collection name of every model and of `client.collection(name)` (`"dev_"`), to keep environments that share a deployment apart |
| `collection_names` | `None` | Collection names in place of the ones models declare (`{"users": "users_v2"}`); they take no prefix |
| `store` | `None` | A `bsonic.testing.MemoryStore`: the client uses that in-memory MongoDB instead of a server, and ignores the connection's settings (see [Testing](../guides/testing.md)) |
| `unsaved_refs` | `None` | `"raise"`: a write that stores an instance (`create()`, `put()` and `save()`, of repositories, instances, batches and transactions) and that holds a fetched reference whose instance has unsaved changes (`bsonic.changed(ref.value)`) is refused with a `ValidationError` naming the field; `"warn"`: a `bsonic.UnsavedRefWarning`, and the write goes on; `None`: no check, at no cost. `update()` is not checked: it writes its actions' values, not the instance. An instance that the same batch or `client.transaction()` stores (creates, puts or saves; not a delete or an update of it) counts as saved, whatever the order of the writes, and so does the instance being written, for references to itself; a session's transaction (`start_session()`, `run_transaction()`) sends each write as it is made, so there save the referenced instance first (see [Moving from another ODM](../guides/moving-from-another-odm.md#cascading-saves-become-explicit-saves-and-saving-the-holder-loses-the-changes-of-what-it-refers-to)) |

The connection string takes the options of MongoDB's connection string specification, as the
official Rust driver reads them, except those of features bsonic is built without, which raise
`ConfigurationError` on first use: `authMechanism=MONGODB-AWS` and `authMechanism=GSSAPI`
(Kerberos), `authMechanism=MONGODB-OIDC` in Azure and GCP environments
(`authMechanismProperties=ENVIRONMENT:azure` or `gcp`; `ENVIRONMENT:k8s` works), SOCKS5 proxies
(`proxyHost`, `proxyPort`, `proxyUsername`, `proxyPassword`), encrypted client keys
(`tlsCertificateKeyFilePassword`), `zstd` compression, and `tlsAllowInvalidHostnames` and
`tlsDisableOCSPEndpointCheck` (bsonic's TLS always checks that the server's certificate names the
host, and contacts no OCSP endpoint). TLS is on with
`tls=true`, and with `mongodb+srv://` unless the string says `tls=false`; `tlsInsecure=true` and
`tlsAllowInvalidCertificates=true` turn the check of the server's certificate off, which only a
test deployment should do.

## `bsonic.testing.MemoryStore(...)`

An in-memory MongoDB, which the clients given it share. See [Testing](../guides/testing.md).

| Parameter | Default | Description |
| --- | --- | --- |
| `server_version` | `"8.0"` | The release whose answers it gives: `"7.0"` or `"8.0"` |
| `topology` | `"replica_set"` | `"replica_set"` (a replica set of one member) or `"standalone"` (no transactions, snapshot reads or retryable writes, as a standalone server) |
| `transaction_lifetime` | `60.0` | Seconds a transaction may run before the deployment aborts it (MongoDB's `transactionLifetimeLimitSeconds`) |

## `bsonic.testing.memory_client(...)`

A `Client` of an in-memory MongoDB.

| Parameter | Default | Description |
| --- | --- | --- |
| `store` | `None` (a new one) | The `MemoryStore` to use; clients of one store see the same data |
| `server_version` | `None` (`"8.0"`) | The release a new store follows (with `store`, refused: it is the store's) |
| `topology` | `None` (`"replica_set"`) | The topology of a new store (with `store`, refused) |
| `default_database` | `"test"` | The database of models whose class names none |
| `options` | | Every other `Client` option (`app_name`, `timeout`, `retry_writes`, concerns, `telemetry`, ...); those of connections are not used |

## `bsonic.testing.inject_fault(...)`

Makes the next commands of an in-memory MongoDB fail, wait or lose their answer. Each attempt is a
command: a read or a write the client retries meets the fault again while it has `times` left.

| Parameter | Default | Description |
| --- | --- | --- |
| `target` | | A client of an in-memory MongoDB, or its `MemoryStore` (a fault applies to every client of the store) |
| `commands` | `None` (every command) | The commands it applies to, by the name of the command sent: `"insert"`, `"find"`, `"getMore"`, `"update"`, `"delete"`, `"findAndModify"`, `"aggregate"`, `"bulkWrite"` (a batch, as MongoDB 8.0; a batch of inserts alone sends `"insert"`), `"count"`, `"createIndexes"`, `"commitTransaction"`, ... `count_documents()` sends an `"aggregate"` (`"count"` matches only `database.command({"count": ...})`), and the writes of a model that return its document (`update()`, `increment()`, `delete()`, ...) a `"findAndModify"`, which `"update"` and `"delete"` miss |
| `database` | `None` | Only commands on this database |
| `collection` | `None` | Only commands on this collection |
| `app_name` | `None` | Only commands of clients with this `app_name` |
| `error` | `None` | Fail the command, without running it, with this code (`10107`), its name (`"NotWritablePrimary"`) or a short name (`"not_primary"`, `"primary_stepped_down"`, `"shutdown"`, `"interrupted"`, `"network_timeout"`, `"host_unreachable"`, `"exceeded_time_limit"`, `"max_time_expired"`, `"write_conflict"`, `"duplicate_key"`, `"unauthorized"`, `"internal"`) |
| `message` | `None` (MongoDB's own) | The error's message |
| `labels` | `None` (those MongoDB and the driver give it) | The error's labels |
| `close_connection` | `False` | Close the connection before the command runs: nothing is applied, and the client retries (with `times=1`, the retry succeeds). When the retry fails too, a read raises `NetworkError`, and a write `WriteOutcomeUnknownError` |
| `lose_response` | `False` | Run the command, then lose its answer as a dropped connection does: a retry is answered with the write's outcome, and not applied twice. Without one (`retry_writes=False`, a standalone deployment) or when it fails too, the write raises `WriteOutcomeUnknownError` although it was applied |
| `write_concern_error` | `None` | Run the write, then report this write concern error: a code, a name, or `{"code": ..., "codeName": ..., "errmsg": ...}` |
| `latency` | `None` | Seconds (or a `timedelta`) to wait before the command runs |
| `times` | `1` | How many matching commands it applies to; `None`: every one until `clear_faults()` |
| `skip` | `0` | How many matching commands to let through first |

## `WriteConcern(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `w` | `None` (the server's: `"majority"` on replica sets) | Members that acknowledge a write (`1`, `2`, ...), `"majority"`, or a custom write concern's name; `0` is refused |
| `journal` | `None` | Acknowledge writes only once they are in the on-disk journal |
| `timeout` | `None` | How long the server waits for the acknowledgments; then `WriteConcernError` (the write stays applied) |

`WriteConcern.majority(journal=..., timeout=...)` is `WriteConcern(w="majority", ...)`.

## `ReadPreference(...)`

Which members of a replica set serve reads; a sharded cluster's `mongos` passes it on to the
shards, and a standalone server serves every read preference. Checked when it is built
(`ValueError`, `TypeError`). `ReadPreference.primary()`, `.primary_preferred(...)`,
`.secondary(...)`, `.secondary_preferred(...)` and `.nearest(...)` take `tags` and
`max_staleness` as keywords; a mode's name is accepted wherever a `ReadPreference` is.

| Parameter | Default | Description |
| --- | --- | --- |
| `mode` | `"primary"` | `"primary"`, `"primaryPreferred"`, `"secondary"`, `"secondaryPreferred"` or `"nearest"` |
| `tags` | `()` | Tag sets in order of preference: members that have every tag of the first set any member matches; `{}` matches every member (`[{"region": "eu"}, {}]`); not with `"primary"` |
| `max_staleness` | `None` (no limit) | How far behind the primary a secondary may be, at least 90 seconds; not with `"primary"` |

## `Collection.with_options(...)`

A database's or a collection's own settings, in place of those above it (the client's, then the
database's); those not given stay as they are. `Database.with_options(...)`,
`client.database(name, ...)` and `database.collection(name, ...)` take the same, and a
collection takes its database's. Reads take `read_preference=` and `read_concern=` of their own,
writes `write_concern=`, and aggregations all three: the narrowest one given applies. Operations
in a transaction use the transaction's settings: a collection's give way, and a call's are
refused (`ValueError`). See [read preference and concerns](../guides/read-preference-and-concerns.md).

| Parameter | Default | Description |
| --- | --- | --- |
| `read_preference` | `None` (the level above's) | A `ReadPreference` or a mode's name: which members serve reads (`find`, `find_one`, `count_documents`, `distinct`, `aggregate`, change streams) |
| `read_concern` | `None` (the level above's) | The read concern level of those reads (and of change streams) |
| `write_concern` | `None` (the level above's) | A `WriteConcern`: inserts, updates, replaces, deletes, `$out` and `$merge`, index operations and drops |

## `LoggingConfig(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `enabled` | `True` | Log events at all |
| `levels` | `{}` | Level overrides by kind or glob (`{"server.changed": "debug", "pool.*": "info"}`); an exact kind wins over globs, the longest glob over shorter ones |
| `disabled` | `()` | Kinds or globs never logged |
| `include_fields` | `True` | Append `key=value` fields to the message |

## `Telemetry(...)`

OpenTelemetry settings of a client ([observability guide](../guides/observability.md)). Needs the `otel` extra (`opentelemetry-api`); without an SDK configured, nothing is built or recorded.

| Parameter | Default | Description |
| --- | --- | --- |
| `tracing` | `True` | A span per operation (`insert_one`, `find`, each `getMore`, ...) and per transaction |
| `metrics` | `True` | The operations' instruments (`db.client.operation.duration`, `db.client.response.returned_rows`, `bsonic.client.operation.retries`, `bsonic.client.documents_written`, `bsonic.client.bytes`) and the connection pools' (`db.client.connection.*`); see [Metrics](../guides/observability.md#metrics) |
| `tracer_provider` | `None` (the global one) | The tracer provider to create spans with |
| `meter_provider` | `None` (the global one) | The meter provider to record metrics with |

## `Index(...)`

An index of a collection (`Collection.create_indexes()`; `Collection.create_index(keys, **options)`
takes the same options), or declared on a model as a class attribute
([modeling guide](../guides/modeling.md#indexes)).

| Parameter | Default | Description |
| --- | --- | --- |
| `keys` | required | Positional: field names (ascending), `bsonic.desc("f")`, `bsonic.hashed("f")`, `bsonic.text("f")`, `bsonic.geosphere("f")`, `(field, kind)` pairs, or one mapping or list of pairs. Kinds: `1`, `-1`, `"hashed"`, `"text"`, `"2dsphere"`, and on collections `"2d"`. On a model, field names or dotted paths, which bsonic translates to stored names; text keys are on `str` fields (or lists of them) and side by side, `2dsphere` keys on [`bsonic.geo`](../guides/modeling.md#geojson-values) fields, one text index per collection |
| `name` | `None` | The index's name (default: MongoDB's, made of its keys, `email_1`; on a model, an index with a partial filter or a collation adds 8 hex digits of their hash) |
| `unique` | `None` | Refuse a second document with the same key (`DuplicateKeyError`; for a model, `UniqueConstraintError`) |
| `sparse` | `None` | Leave out documents that lack the indexed fields (not on models: a partial filter does more) |
| `expire_after` | `None` | A TTL index: delete documents this long (whole seconds, or a `timedelta`) after the date in the field |
| `partial_filter` | `None` | Index only the documents this filter matches: a filter, sent as given (as `bsonic.raw_filter()`'s), or a condition (`bsonic.F("kind") == "open"`) |
| `hidden` | `None` | Hide the index from the query planner (it is still maintained) |
| `collation` | `None` | The index's collation (language-aware string comparison) |
| `allow` | `()` | Models only: the index lint warnings to silence for this index, `"id_prefix"` and `"redundant"`, one or several ([the lint](../guides/modeling.md#the-index-lint)) |
| `weights` | `None` | Text indexes: the weight of each text field, a whole number from 1 to 99,999 (`{"title": 10}`; 1 for the others): a search's score adds up each field's matches times its weight |
| `default_language` | `None` (`"english"`) | Text indexes: the language that stems words and drops stop words (`"none"`, `"english"`, `"french"`, ..., or their two-letter codes) |
| `language_override` | `None` (`"language"`) | Text indexes: the top-level field of a document that names its own language. MongoDB refuses to store a document whose value there is no language it knows (`"en-US"`); on a model, a field stored there must be a `Literal` of MongoDB's languages |

## `ShardKey(...)`

The shard key of a model, a class attribute of the class that declares its collection
([modeling guide](../guides/modeling.md#shard-keys)).

| Parameter | Default | Description |
| --- | --- | --- |
| `keys` | required | Positional: the fields in order, names (ranged) or `bsonic.hashed("f")`, at most one hashed |

## `bsonic.OnDelete(...)`

The marker of a pydantic model's field of references that declares its delete rule,
`Annotated[Ref[Author], bsonic.OnDelete("cascade")]`; a `bsonic.Model` says
`field(on_delete="cascade", hooks=...)` ([Delete rules](../guides/modeling.md#delete-rules)).

| Parameter | Default | Description |
| --- | --- | --- |
| `rule` | required | What a delete of the document referred to does to the documents that hold the reference: `"cascade"`, `"nullify"`, `"pull"`, `"deny"` or `"ignore"` |
| `hooks` | `False` | With `"cascade"`, `"nullify"` or `"pull"`: run the hooks of the documents the rule deletes (`before_delete`, `after_delete`) or changes (`before_update`, `after_update`), which it then reads whole ([Hooks of the documents a rule reaches](../guides/modeling.md#hooks-of-the-documents-a-rule-reaches)) |

## `bsonic.OwnsFiles(...)`

The marker of a pydantic model's field of GridFS file ids whose documents own the files,
`Annotated[list[ObjectId], bsonic.OwnsFiles("attachments")]`; a `bsonic.Model` says
`field(owns_files="attachments")` ([Files that documents own](../guides/modeling.md#files-that-documents-own)).

| Parameter | Default | Description |
| --- | --- | --- |
| `bucket` | required | The logical name of the files' bucket (`client.gridfs(name)`'s, in the model's database): every delete of the model layer, the cascades of delete rules included, deletes the files of the documents it deletes once it is applied |

## `Client.ensure_indexes(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `models` | every declared model | Positional: model classes; the classes of one collection stand for each other. Given none, it takes every concrete model defined so far (`bsonic.declared_models()`; not those defined inside functions) |
| `module` | `None` | A module's name, or several: with no `models`, only the models these modules (and their submodules) define; refused together with `models` |
| `modify` | `False` | Change a TTL and `hidden` of an existing index, a view's source and pipeline, and a time series collection's expiry, a coarser granularity or a longer bucket span, in place (`collMod`) rather than raise `IndexConflictError` or `CollectionMismatchError` |

It returns an `IndexReport`: `created`, `adopted` (the declared keys and options under another
name), `modified`, `unchanged` and `undeclared` (left alone), each a tuple of `IndexEntry`
(`.collection`, `.name`, `.keys`), and `change_stream_images`, the collections (full names) it
made keep pre- and post-images for change streams, as models declared with
`change_stream_images=True` ask (creating them first if they did not exist),
`created_collections` and `modified_collections`, the views and time series collections it
created or changed in place, as models declared with `view_on=` and `pipeline=`, or with
`timeseries=`, ask (`CollectionEntry`: `.collection`, `.kind`, `"view"` or `"timeseries"`,
`.options`, the options changed; a time series collection is created before its indexes), and
`warnings`, a
tuple of `IndexLint` (`.collection`, `.index`, `.code`, `.message`, `.other`): what the
[index lint](../guides/modeling.md#the-index-lint) found, also given as `bsonic.IndexWarning`
warnings. `client.plan_indexes(*models, module=None)` returns the report of what it would do, and changes
nothing. `client.verify_indexes(*models, module=None, strict=False)` returns the same report, after raising
`MissingIndexError` for each declared unique or TTL index that is missing (any declared index with
`strict=True`), and `CollectionMismatchError` for a declared view or time series collection that is
missing or differs; it is meant for a start-up or readiness check. A collection of another kind
under the name, and what MongoDB cannot change of a time series collection (its time and meta
fields, a finer granularity, a shorter bucket span), raise `CollectionMismatchError` in all three,
before anything changes ([views](../guides/modeling.md#views),
[time series collections](../guides/modeling.md#time-series-collections)).

## `bsonic.declared_models(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `module` | `None` | A module's name, or several: only the models these modules and their submodules define |
| `local` | `False` | Include the models defined inside functions, which the list leaves out |

It lists the concrete models, native and pydantic, defined so far in the order of their
definition: what `ensure_indexes()` and `plan_indexes()` take when given no models. Abstract
models and embedded documents are not in it.

## `bsonic.schema_of(model)`

| Parameter | Default | Description |
| --- | --- | --- |
| `model` | (required) | A model or document class, native or pydantic (not an instance) |

Returns a `bsonic.ModelSchema`, a frozen and read-only description of a model or document class: its
collection and database, id, fields (stored name, type, default, constraints, options, references
and delete rules), stored properties, indexes, shard key and polymorphic entities. It does no I/O
and works the same for native and pydantic models; it raises `TypeError` for a class that is not a
model or document and `NameError` for an annotation that names a class that does not exist yet. See
[Describing a model](../guides/modeling.md#describing-a-model) and
[ADR 0043](../adr/0043-schema-of-describes-what-a-model-declares.md).

## `bsonic.import_models(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `modules` | (required) | Positional: module names. A package is imported with every module and package under it |

It imports the modules, so that their models exist, and returns them (`declared_models(module=...)`
of those modules). The [delete rules](../guides/modeling.md#delete-rules) of references are those of
the models that exist, and `ensure_indexes()` without models takes those: call it as each process
starts ([Deployment](../guides/deployment.md#models-and-their-modules)). It raises the module's
`ImportError`, and `ConfigurationError` when no module is given or one defines no models.

## The `bsonic` command

Installed with the package as `bsonic`, and also run as `python -m bsonic`.
`scripts/check_consistency.py` checks that every command and option is listed here.

| Command | What it does |
| --- | --- |
| `bsonic guide [PAGE[#SECTION]]` | Prints the usage guide, or a page or one section of the documentation that ships with this version; `--list` lists the pages |
| `bsonic version` | Prints the versions of bsonic, Python and the platform |
| `bsonic events` | Lists the event kinds, with their loggers' default levels |
| `bsonic ensure-indexes MODULE... [--plan \| --verify] [--modify] [--strict] [--uri URI]` | Imports the modules (`bsonic.import_models()`), then creates the views, time series collections and indexes their models declare that are missing (`client.ensure_indexes()`), plans them, or verifies them; a deployment step ([Deployment](../guides/deployment.md#indexes-as-a-deployment-step)) |

| Option | Of | Description |
| --- | --- | --- |
| `--list` | `guide` | List the pages, one line each |
| `--uri` | `ensure-indexes` | The connection string (default: the `MONGODB_URI` environment variable, which keeps credentials out of the process list); its database holds the collections of models that name none. Printed with its password replaced by `***`, and never in messages |
| `--plan` | `ensure-indexes` | Print what would change (`client.plan_indexes()`), and change nothing |
| `--verify` | `ensure-indexes` | Check that the declared views, time series collections and unique and TTL indexes exist (`client.verify_indexes()`), and change nothing; with `--strict`, every declared index |
| `--modify` | `ensure-indexes` | Change a TTL, `hidden`, a view's pipeline or a time series collection's expiry, granularity or bucket span that differs in place (`collMod`), which otherwise raises `IndexConflictError` or `CollectionMismatchError` |
| `--strict` | `ensure-indexes` | With `--verify`: every declared index must exist, not only the unique and TTL ones |

`bsonic ensure-indexes` imports the modules from the directory it runs in, as `python -m` does. It
prints one line per index to standard output (`create`, `created`, `modify`, `modified`, `missing`,
`adopted`, `undeclared`, with the collection, the name and the keys) and per view or time series
collection (`create`, `created`, `modify`, `modified`, with the collection, `(view)` or
`(timeseries)` and what changes), and the summary, the lint's
warnings and errors to standard error. It drops nothing, and its exit status is:

| Status | When |
| --- | --- |
| `0` | In sync: nothing to do (`--plan`), the indexes exist (`--verify`), or they were created |
| `1` | Something differs: `--plan` found something to do, `--verify` a missing index (`MissingIndexError`), or an index exists with other keys or options than declared (`IndexConflictError`, with or without `--plan`) |
| `2` | It could not run: arguments that do not go together, no connection string, a module that does not import or defines no models, a server that cannot be reached or refuses |

## `Collection.find(...)`

`find_one` takes the same options but `limit`, `batch_size` and `allow_disk_use`;
`count_documents` takes `filter`, `skip`, `limit`, `max_time`, `hint`, `collation`, `comment`,
`session`, `read_preference` and `read_concern`; `distinct` takes the field's dotted path (`key`),
then `filter`, `max_time`, `hint` (MongoDB 7.1 and later), `collation`, `comment`, `session`,
`read_preference` and `read_concern`.

| Parameter | Default | Description |
| --- | --- | --- |
| `filter` | `None` (all) | A query filter (`{"age": {"$gte": 18}}`); values from user input go in `{"$eq": value}` |
| `projection` | `None` (all fields) | A mapping (`{"name": 1, "_id": 0}`) or a list of field names to include |
| `sort` | `None` | Fields and directions (`1`, `-1`, `{"$meta": "textScore"}`) as a mapping or `(field, direction)` pairs |
| `skip` | `None` | Documents to skip first |
| `limit` | `None` | The most documents to return (`0`: no limit) |
| `batch_size` | `None` (the server's) | Documents per batch |
| `hint` | `None` | The index to use: its name or its keys |
| `max_time` | `None` | The server's time limit for the query; then `OperationTimeoutError` (code 50) |
| `allow_disk_use` | `None` | Let a large sort use temporary files on the server |
| `collation` | `None` | Language-aware string comparison for the filter and the sort |
| `comment` | `None` | Shown with the query in the server's logs and profiler |
| `session` | `None` | A `Session` to run the query in (its batches too); see [transactions and sessions](../guides/transactions-and-sessions.md) |
| `read_preference` | `None` (the collection's) | Which members serve this read; refused in a transaction |
| `read_concern` | `None` (the collection's) | The read concern level of this read; refused in a transaction |

## `Collection.aggregate(...)`

| Parameter | Default | Description |
| --- | --- | --- |
| `pipeline` | required | The stages, each a mapping with one `$stage` key; values from user input go in `{"$literal": value}` in expressions |
| `batch_size` | `None` (the server's) | Documents per batch |
| `max_time` | `None` | The server's time limit for the pipeline |
| `allow_disk_use` | `None` | Let large stages use temporary files on the server |
| `let` | `None` | Variables for the pipeline (`$$name` in expressions); their values are expressions too, so a value from user input goes in `{"$literal": value}` |
| `hint` | `None` | The index to use: its name or its keys |
| `collation` | `None` | Language-aware string comparison |
| `comment` | `None` | Shown with the operation in the server's logs and profiler |
| `session` | `None` | A `Session` to run the pipeline in (its batches too) |
| `read_preference` | `None` (the collection's) | Which members serve the pipeline (one with `$out` or `$merge` may read from a secondary; it writes on the primary) |
| `read_concern` | `None` (the collection's) | The read concern level of the pipeline's reads |
| `write_concern` | `None` (the collection's) | How the writes of `$out` and `$merge` are acknowledged |

Every operation on documents takes `session=` (inserts, updates, replaces, deletes, `find_one`,
`count_documents`, `distinct`, the raw batch cursors) and so does `Database.command`; index operations and
drops do not. Inserts, updates, replaces and deletes take `write_concern=`, a `WriteConcern`
(default: the collection's; refused in a transaction).

## `Aggregation` options

A model's aggregation (`User.aggregate(client)`, `client.model(User).aggregate()`) takes its
options as methods of the same names, each returning a new aggregation; see
[aggregations of models](../guides/aggregation.md).

| Method | Default | Description |
| --- | --- | --- |
| `allow_disk_use` | the server's | `allow_disk_use()`: let stages that outgrow their memory limit write temporary files |
| `batch_size` | `None` (the server's) | Results per batch |
| `prefetch` | `1` | Batches read ahead while iterating (`0`: each when it is needed) |
| `hint` | `None` | An `Index` declared on the model, its name, or its keys |
| `collation` | `None` (the collection's) | Language-aware string comparison |
| `timeout` | `None` | The server's time limit for each request (seconds or a `timedelta`); then `OperationTimeoutError` |
| `comment` | `None` | Shown in the server's logs and profiler |
| `let` | none | Variables of raw stages (`$$name`), as keywords, each sent as a `$literal` |
| `read_preference` | the repository's | Which members serve the aggregation |
| `read_concern` | the repository's | The read concern level of its reads |
| `on_decode_error` | the result model's, else `"raise"` | `"raise"`, `"skip"`, or a function that returns an instance or `None` |

## `Client.start_session(...)`

A session: operations given it see each other's writes, in order. Nothing is sent until its first
operation; `async with` ends it. See [transactions and sessions](../guides/transactions-and-sessions.md).

| Parameter | Default | Description |
| --- | --- | --- |
| `causal_consistency` | `None` (`True`; `False` with `snapshot`) | Reads see the session's earlier writes and reads, whichever member serves them |
| `snapshot` | `False` | Every read sees the data as of one point in time (its first read's); reads only, no transactions; needs a replica set or a sharded cluster |

## `Client.run_transaction(...)`

Runs an async function of the session in a transaction, commits it and returns its result,
retrying as MongoDB's drivers do. `Session.run_transaction` takes the same parameters, and
`Session.start_transaction` takes `read_concern`, `write_concern` and `max_commit_time`.

| Parameter | Default | Description |
| --- | --- | --- |
| `function` | required | An async function of the `Session`, positional; it may run more than once (never after a commit whose outcome was unknown) |
| `timeout` | `120` | Seconds (or a `timedelta`) during which conflicts are retried and unknown commits committed again; then `TransactionConflictError` or `WriteOutcomeUnknownError` |
| `read_concern` | `"snapshot"` | What the transaction's reads see: `"snapshot"`, `"majority"` or `"local"` |
| `write_concern` | `None` (the client's, else the server's: `"majority"`) | A `WriteConcern` for the commit; `w=0` is refused |
| `max_commit_time` | `None` | The server's time limit for each commit (seconds or a `timedelta`) |

## `Client.transaction(...)`

A transaction of model writes: `tx.create`, `tx.put`, `tx.save`, `tx.update`, `tx.delete` and
`tx.check` register writes, which are sent in one transaction when the `async with` block ends
(or by `await tx.commit()`), and sent again when MongoDB aborts it. See [transactions of
models](../guides/transactions-and-sessions.md#transactions-of-models).

| Parameter | Default | Description |
| --- | --- | --- |
| `timeout` | `120` | Seconds (or a `timedelta`) during which conflicts are retried and unknown commits committed again; then `TransactionConflictError` or `WriteOutcomeUnknownError` |
| `read_concern` | `"snapshot"` | What the transaction's reads see: `"snapshot"`, `"majority"` or `"local"` |
| `write_concern` | `None` (the client's, else the server's: `"majority"`) | A `WriteConcern` for the commit; `w=0` is refused |
| `max_commit_time` | `None` | The server's time limit for each commit (seconds or a `timedelta`) |

## `Client.hook(...)`

Registers a lifecycle hook of the client, which runs after the model's own hooks at the same
points, in every repository of the client. As a decorator (`@client.hook("after_save", User)`), or
given the hook, when it returns a function that removes it. See [hooks of the
client](../guides/repositories.md#hooks-of-the-client).

| Parameter | Default | Description |
| --- | --- | --- |
| `point` | required | `"before_save"`, `"after_save"`, `"before_update"`, `"after_update"`, `"before_delete"`, `"after_delete"` or `"after_load"`, positional only |
| `model` | `None` (every model) | The class whose models the hook runs for, tested with `issubclass()`: a model class (and its subclasses), or a mixin that models inherit (every model that inherits it); positional or `model=` (dynamoxy's form). A final class that is no model, or a protocol that `issubclass()` cannot test, is refused |
| `hook` | `None` (a decorator) | A function of `(instance, context)`, sync or async (`after_load`: sync), checked to take them when it is registered; positional or `hook=` |
| `name` | `None` (the function's `__name__`) | The name `without_hooks()` skips it by |

## `HookContext`

What a hook of the client is told, as its second argument (frozen).

| Parameter | Default | Description |
| --- | --- | --- |
| `operation` | required | What the write does: `"create"` (also `save()` of a new instance), `"put"`, `"save"`, `"update"`, `"delete"`, the same in batches and transactions; `"load"` for `after_load` |
| `model` | required | The model class of the repository that runs the operation (for `after_load` on an aggregation's results `into()` another model, that model) |
| `client` | required | The client |
| `session` | `None` | The session of a repository from `session.model()`, in which the hook can write; `None` outside one, and for batch writers and `client.transaction()` blocks |

## `Collection.watch(...)`

A change stream of the collection: a `ChangeStream` of change events (dicts).
`Collection.watch_raw_batches`, `Database.watch`, `Database.watch_raw_batches`, `Client.watch` and
`Client.watch_raw_batches` take the same parameters. See [change streams](../guides/change-streams.md).

| Parameter | Default | Description |
| --- | --- | --- |
| `pipeline` | `()` | Stages after `$changeStream` (`$match`, `$project`, `$addFields`, ...), each a mapping with one `$stage` key; they must keep `_id`, the resume token |
| `full_document` | `None` (`"default"`) | What update events carry as `fullDocument`: `"default"` (nothing), `"update_lookup"` (the document when the event is read), `"when_available"` or `"required"` (the post-image) |
| `full_document_before_change` | `None` (`"off"`) | `"when_available"` or `"required"`: update, replace and delete events carry the pre-image as `fullDocumentBeforeChange` |
| `resume_after` | `None` | A resume token (`stream.resume_token`, a change's `_id`): start after its change |
| `start_after` | `None` | As `resume_after`, and also after an invalidation |
| `start_at_operation_time` | `None` | A `Timestamp`: start at that cluster time |
| `batch_size` | `None` (the server's) | Changes per batch |
| `max_await_time` | `None` (the server's: 1 s) | How long the server waits for changes before it answers with none (seconds or a `timedelta`); `try_next()` returns `None` then |
| `show_expanded_events` | `None` | Report DDL events too (`create`, `createIndexes`, ...) |
| `collation` | `None` | Language-aware string comparison for the pipeline |
| `comment` | `None` | Shown with the operation in the server's logs and profiler |

At most one of `resume_after`, `start_after` and `start_at_operation_time`.

## `Repository.watch(...)`

A change stream of the model's documents: a `ModelChangeStream` of `Change` objects.
`client.watch(Order, Payment, ...)` takes the same keyword arguments for several models. See
[change streams](../guides/change-streams.md#models).

| Parameter | Default | Description |
| --- | --- | --- |
| `operations` | all four | The operations reported: `"insert"`, `"update"`, `"replace"`, `"delete"` |
| `full_document` | `None` | What an update's `change.new` holds: `"update_lookup"` (the document when the change is read), `"when_available"` or `"required"` (the post-image; the model needs `change_stream_images=True`) |
| `full_document_before_change` | `None` | `"when_available"` or `"required"`: `change.old` holds the pre-image of updates, replaces and deletes (the model needs `change_stream_images=True`) |
| `resume_after` | `None` | A `ResumeToken` (`change.resume_token`, `stream.resume_token`): start after its change |
| `start_after` | `None` | As `resume_after`, and also after an invalidation (`ChangeStreamInvalidatedError.resume_token`) |
| `start_at` | `None` | A `Timestamp` (`change.cluster_time`): start at that cluster time |
| `raw_pipeline` | `()` | Stages after bsonic's `$match`, raw MongoDB sent as given (values from user input go in `{"$eq": value}` in a `$match` and in `{"$literal": value}` in expressions); they must keep `_id` |
| `batch_size` | `None` (the server's) | Changes per batch |
| `max_await_time` | `None` (the server's: 1 s) | How long the server waits for changes before it answers with none; `try_next()` returns `None` then |
| `comment` | `None` | Shown with the operation in the server's logs and profiler |

At most one of `resume_after`, `start_after` and `start_at`. A subclass of a polymorphic model
needs `full_document=` or `full_document_before_change=` for updates, and
`full_document_before_change=` for deletes (or leaves them out of `operations`); otherwise, and
for images asked of a model without `change_stream_images=True`, `watch()` raises
`ConfigurationError` before anything is sent.
