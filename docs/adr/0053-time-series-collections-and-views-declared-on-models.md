# 0053: Time series collections and views declared on models, created by `ensure_indexes()`

Status: Accepted

## Context

[Section 16](../design/api.md#16-left-out-on-purpose) of the design left time series collections
and views out: "other access patterns, the dict-level API reaches them". It does: a model reads a
view, and writes and reads a time series collection, once a `create` command made it. But an
application moving to bsonic then repeats those commands in its start-up code and in every test
setup, nothing compares them with what the models expect, and a time series collection that the
first insert created implicitly is a plain collection that can never become one
([issue #155](https://github.com/kalaspuff/bsonic/issues/155)). MongoEngine has no time series
collections; Beanie declares both on a model's `Settings` and creates them in `init_beanie()`.

What MongoDB does was measured on 7.0.48, 8.0.38 and 9.0.8, standalone and replica set:

* **Views** hold no documents and no indexes. `create` with `viewOn` and `pipeline` makes one (its
  source may be missing; a pipeline that writes, `$out` or `$merge`, is refused with 167, a cycle
  with 5, more than 20 views deep with 165), `listCollections` lists it as `type: "view"` with the
  pipeline exactly as given, and `collMod` changes `viewOn` and `pipeline` in place. Finds, counts,
  distincts and aggregations run the pipeline over the source; `$lookup` reads a view. Inserts,
  updates and deletes are refused as write errors 166, `findAndModify`, `createIndexes`,
  `listIndexes` and change streams as command errors 166 (`CommandNotSupportedOnView`). This is the
  same on every topology, sharded clusters included.
* **Time series collections** store documents in buckets by a time field (a required UTC
  datetime, 2 otherwise) and an optional meta field. Options: `granularity` (`seconds`, the
  default, `minutes`, `hours`) or `bucketMaxSpanSeconds` with an equal `bucketRoundingSeconds` (up
  to 31,536,000; with a granularity only at its default, else 72), and `expireAfterSeconds`. After
  creation, `collMod` changes `expireAfterSeconds` (or `"off"`), coarsens the granularity
  (seconds to minutes to hours, never back: 72) and lengthens the bucket span (never shortens it);
  the time and meta fields never change. There is no unique index on `_id` (a second document with
  an `_id` is stored), and unique and text indexes are refused (72), sparse indexes of
  measurement fields (72), keys of the time field other than ascending and descending ones (67),
  keys of measurement fields (all but the time and meta fields) other than those and `2dsphere`
  (67), and TTL indexes but those of the time field whose partial filter reads only the meta field,
  through `$and` and `$or` too (72). Change streams are refused (166 on 7.0 and 8.0, 115 on 9.0).
* **Writes to time series collections** are the same on all three releases: inserts and deletes of
  any filter work; an update works only as a multi-update (`updateMany`) whose filter reads only
  the meta field (no `$expr`) and whose operators change only the meta field, without upsert or a
  pipeline (72 otherwise); `replaceOne` is refused. Inside a transaction, inserts, multi-updates
  and multi-deletes are refused (263); a delete of one document is taken. `findAndModify` is
  refused on 7.0 (166) and as a retryable write on 8.0 and later (7314600, 7308305): its delete
  works on 8.0 and 9.0 only without retryable writes, which a replica set has by default.

## Decision

* **Class keywords where the collection is declared**, as `collection=` and
  `change_stream_images=` are: `view_on=Source` and `pipeline=` for a view, and
  `timeseries=bsonic.TimeSeries("taken_at", meta_field=..., granularity=..., bucket_max_span=...,
  expire_after=...)` for a time series collection, whose fields are named by their Python names
  (bsonic sends the stored ones). Indexes and shard keys are class attributes
  because they name fields and there can be several; a collection has one kind, which the class
  statement says next to its name. Subclasses inherit them, and declaring them anywhere but on the
  class of the collection is refused.
* **A view's pipeline is a function of its source's aggregation**, `pipeline=lambda products:
  products.match(Product.active == True)`, or a `bsonic.raw_pipeline([...])`. The function is
  called by the ensure step with `client.model(Source).aggregate()`, so the stages are bsonic's
  typed aggregation (`match()`, `lookup()`, `project()`, `bsonic.expr`), checked as an
  aggregation's are, with the collection names the client maps (a `lookup()` names the physical
  collection) and the scope of a polymorphic source (a view of `Food`, a subclass, sees its
  entities only). A pipeline that sets what a view cannot keep (`let()`, `hint()`, `collation()`)
  is refused. A view is in its source's database, checked when the class is created (logical
  names) and by the ensure step (physical ones).
* **A view of a polymorphic model's subclass stores the entities it reads** (issue #388). A read of
  a subclass matches the entities of the subclass and of the subclasses the process has imported,
  rebuilt for each query; a view's pipeline is stored on the server, where every process compares
  its own with it. So the ensure step refuses (`TypeError`, in `plan_indexes()`, `ensure_indexes()`
  and `verify_indexes()`) a view whose source, or a model its `lookup()` stages read, is a subclass
  with a subclass that declares an entity in another module than its own: the subclasses declared
  in its module are imported with it, so the list is the same in every process that builds the
  pipeline, and the view shows the same documents everywhere. A subtree whose subclasses live in
  several modules is viewed through the collection's model, with the entities named in the
  pipeline. Entities are flat names, so neither a prefix of the type attribute nor a `$nin` of the
  entities outside the subtree (whose other branches may live in modules a process does not import
  either) would describe the subtree without the classes, and ignoring the scope when comparing
  would leave the view with the documents of whichever process created it.
* **Created by `ensure_indexes()`**, not by a sibling `ensure_collections()`: it is the deployment
  step that already creates missing collections with their options (pre- and post-images), its
  `plan_indexes()`, `verify_indexes()` and `bsonic ensure-indexes` already report and refuse what
  differs, and a time series collection must exist before `createIndexes` runs on it, which would
  otherwise create a plain one. Two steps would make the order the application's problem. The
  report gains `created_collections` and `modified_collections` (`bsonic.CollectionEntry`: the
  collection, its kind, the options changed in place), and the command prints them.
* **Differences are reported like those of indexes.** What MongoDB changes in place is changed by
  `ensure_indexes(modify=True)` through `collMod`, and refused without it: a view's source and
  pipeline (compared as BSON, the declared one decoded first as `listCollections` lists it back: a
  `bsonic.Int64` that fits in 32 bits reads back as an int), a time series collection's
  `expire_after`, a coarser granularity or a longer bucket span. What MongoDB cannot change raises
  `bsonic.CollectionMismatchError` (a `ConfigurationError`, naming the collection and the options)
  before anything changes: a collection of another kind under the name, other time or meta fields,
  a finer granularity, a shorter span, or a granularity in place of a bucket span whose own span
  or rounding (60 s, 3600 s, 86400 s) is shorter than the collection's. A `collMod` of the time
  series options and one of the expiry are sent apart, since 8.0 refuses them together (72). `verify_indexes()` raises it at
  start-up for a declared
  view or time series collection that is missing or differs, whatever `strict=` says: writes to a
  missing time series collection would create a plain one.
* **What MongoDB refuses, refused before any I/O.** When the class is created: indexes, a shard
  key and delete rules on a view's model (it has none, and nothing can write its documents),
  `change_stream_images=` on either; on a time series model, unique and text indexes, hashed
  keys of its time and measurement fields (a hashed key of the meta field is taken), TTL indexes
  but those of the time field filtered on the meta field alone (`expire_after=` of the collection
  expires documents), `version()` and `updated_at()` (they need
  updates of one document), a time field that is not a required `datetime` field, a meta field
  that is the id or the time field, or that holds a reference to one of several models (stored
  `{"model", "id"}` in that order, which the sorted meta field would turn round), a shard key (sharding time series collections is left out
  for now), and delete rules other than `"deny"` on a time series model's fields: a cascade or a
  nullify writes many of its documents in the delete's transaction, which MongoDB refuses (263).
  When a write is made: every write through a view's model (`TypeError`, naming the source to
  write through), and change streams of both. On a time series model: `put()`, a `save()` or
  `update()` of a stored document, `find_one_and_update()`, `find_one_and_delete()`,
  `get_or_create()`, a `delete()` that returns the document (a `findAndModify`:
  `delete(returning=False)` sends `deleteOne`), upserts and pipeline updates, an `update_many()`
  whose filter or actions touch other fields than the meta field, and in a transaction every write
  but a delete of one document: also the transaction of `delete_many()` and `find(...).delete()`
  that applies the delete rules of references to the model (`atomic=False` applies them after the
  delete, `rules=False` deletes without them). The rules do not differ by release, so neither do the refusals; `find_one_and_delete()`
  is refused everywhere rather than taken only on 8.0 and later without retryable writes.
* **The in-memory MongoDB answers views**: a view is its pipeline over its source's documents (a
  view of a view too), for finds, counts, distincts, aggregations and `$lookup`, with the server's
  refusals of writes, of index commands, and of `create` and `collMod` (codes and messages of 7.0
  and 8.0). A time series collection is stored as a plain collection that keeps its options, lists
  them as a server does, and checks `create` and `collMod` as a server checks them; it refuses the
  writes a server refuses on one (with the server's codes), so that a test on the in-memory MongoDB
  fails where the server would; it creates the index of the meta and time fields that MongoDB
  creates. As a server does, an insert stores the embedded documents of the meta field with their
  fields sorted by name (bytewise, at every level), and it refuses an update whose filter compares
  with a document inside a list (below). It does not bucket documents (the absence of a unique
  `_id` is not modelled), nor expire them.
* **The meta field's documents, sorted as they are stored** (issue #412). MongoDB 7.0-9.0 store the
  embedded documents of the meta field with their fields sorted by name, byte by byte, at every
  level, when a document is inserted, while an `updateMany` that `$set`s the meta field stores the
  order given. bsonic sorts the documents of its own conditions on the meta field or on what it
  holds (queries, filters of updates and deletes, an aggregation's `match()` on the model's
  documents, a join's conditions on a time series target, and the same of a view of a time
  series collection, on its field of the meta field's stored name), of the constants that its
  expressions compare with a value that may be the meta field's or give in its place (`$literal`s
  beside a path of it, an `$ifNull` or a `$cond` of one; issue #450), and of the values its updates
  set there, so that its writes always store the sorted order and its equalities find what was inserted.
  A comparison of the meta field's documents with another field's, which keeps the order its class
  declares and which nothing can sort, is refused when it is built (issue #466): its fields compare
  one by one. Only
  bsonic's encoded values are sorted: `raw_filter()` and `raw_update()` go as given. The cost falls
  on time series models and views alone (one check of the model's options when a filter or an update is
  compiled). Documents that other tools wrote in another order are not found by an equality with
  the whole document; refusing those equalities instead would have refused the common case,
  which sorting makes work. MongoDB also refuses (72, as if the filter read another field than the
  meta field) an update whose filter compares with a value that holds a document inside an array:
  `$in` or `$nin` of documents, `$eq` of a list of documents or of a document holding one, an
  `$elemMatch` of `$or` (a `$all` of `$elemMatch` conditions is taken; deletes and reads take all of
  them): `update_many()` refuses such a filter before any request, and the in-memory MongoDB as the
  server does.

## Consequences

* A model declares everything about its collection, and the deployment step and test setups
  (`ensure_indexes()`, or the pytest plugin's `bsonic_index_modules`) create it.
* A view's model is read-only by construction: its instances' `save()` and `delete()` raise, which
  is what MongoDB would answer, earlier and with the model to write through.
* A time series model is mostly append-only, as MongoDB makes it: changing a reading means deleting
  it and inserting another, and only the meta field changes in place (`update_many()`).
* Section 16 of the design no longer leaves views and time series collections out; capped
  collections stay out (the dict-level API creates them).
