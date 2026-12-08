# 0015: Indexes and shard keys are declared on models, and named as MongoDB names them

Status: Accepted

## Context

A model's guarantees depend on its collection's indexes: a unique field is unique only if an index
enforces it, a lookup is fast only if an index serves it, and a TTL field expires documents only
with a TTL index. [docs/design/api.md](../design/api.md) sections 3.10 to 3.12 put the indexes and
the shard key on the model, in dynamoxy's shape, where they are checked once and kept next to the
fields they index. MongoDB names an index after its keys unless told otherwise, refuses a second
index of the same name with other options, and reports a duplicate key by the index's name. A
unique index takes a missing value for null, so an optional unique field allows one document
without a value, and the query planner uses a partial index only for a filter that implies its
partial filter. On a sharded collection, a unique index is enforced across shards only when it
starts with the shard key, and before MongoDB 7.1 `findAndModify` needs the whole shard key.

## Decision

* **Declared on the model, checked when the class is created.** `field(unique=True)`,
  `field(index=True)`, `bsonic.ttl()`, `bsonic.Index(...)` class attributes and one
  `bsonic.ShardKey(...)` on the class that declares the collection. Keys are field names or dotted
  paths, translated to stored names; what MongoDB would refuse (limits, TTL rules, partial filter
  operators, hashed unique indexes, unique indexes that a sharded collection cannot enforce) raises
  `TypeError` then, not at deployment, and so do index options on fields of embedded document
  classes (not abstract ones, whose fields models inherit), which the models that embed them
  declare with paths. Models take no `sparse=`. Text and geospatial indexes stayed on
  `Collection.create_indexes()` until [ADR 0048](0048-text-and-geospatial-indexes-on-models.md)
  declared them on models.
* **MongoDB's names**, so that indexes created by hand or by other tools are recognized: an index
  with a partial filter or a collation (bsonic's own included) adds 8 hex digits of a BLAKE2b hash
  of their BSON, since indexes on the same keys with other options need other names. A `name=` is
  kept.
* **`ensure_indexes()` creates, never drops, and refuses to guess.** It compares by name, keys and
  options. An index with a declared name and other keys or options raises `IndexConflictError`
  before anything changes; only a TTL and `hidden`, which MongoDB changes in place, change with
  `modify=True`. An index with the declared keys and options under another name is adopted.
  Indexes no model declares are left alone. `plan_indexes()` reports the same without changing
  anything. It is a deployment step, not something an application runs as it starts.
* **Unique errors name fields.** A duplicate key error becomes `UniqueConstraintError` with the
  model's fields, from the declaration of the index it names, else from the key pattern the server
  reports (or, for an insert, which does not report it, from the collection's indexes). The value
  is an attribute, never in the message.
* **Optional unique fields are unique among documents with a value**, and so is every unique key
  that a document can lack (under an optional embedded document, through an array, or an array
  field, whose empty arrays a unique index also takes for null): their index has a partial filter on
  the BSON types of the values, and equality conditions on the key carry the same `$type`, which
  changes no result for documents that fit the model and lets the planner use the index (measured on
  7.0 and 9.0: without it, a lookup scans the collection). A subclass's indexes cover its entities,
  through a partial filter on the type attribute.
* **Shard key fields are immutable**, every write of an instance filters on them as stored, calls
  by id take their values as keywords, and on servers before 7.1 a `findAndModify` without the
  whole shard key is refused with `ValueError` before any request, whatever the topology, so that a
  standalone development server refuses what a sharded production cluster would.
* **`get_or_create()` needs a unique index on exactly its filter's fields.** It is one upsert,
  which creates a document once under concurrency only when a unique index refuses the second
  insert: then the server turns the losing insert into an update, or bsonic sends it once more
  (the scope of a subclass, a `$type`, keeps the server from doing so). Other filters raise
  `TypeError`.

## Consequences

* A model is the one place that says which indexes its collection needs; a deployment runs
  `ensure_indexes()` and sees what it created, adopted or left alone, and a changed declaration
  fails loudly instead of building a second index or dropping one in use.
* Renaming an index means declaring it under another name: bsonic builds the new one and leaves
  the old one, which an operator drops once queries use the new one.
* `bsonic.FieldInfo` is not a field specifier for type checkers: with a class among the field
  specifiers, pyrefly took every class attribute of a model, an `Index` or a `ShardKey`, for a
  field without an annotation.
* Changing a shard key value, text and geospatial indexes on models, and indexes created by an
  in-memory backend come later ([docs/design/api.md](../design/api.md) section 17).
