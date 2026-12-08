# 0042: References loaded with the read (`Query.fetch()`), and conditions on their documents (`Query.join()`)

Status: Accepted (amends [0034](0034-references-between-models.md), which left reads that follow
references out)

## Context

[ADR 0034](0034-references-between-models.md) made references explicit: a `Ref` holds an id, reads
nothing by itself, and `fetch()`, `bsonic.fetch_refs()` or an aggregation's `lookup()` read what it
points to. Applications that move from ODMs that load references eagerly read referenced documents
everywhere: one checked against bsonic had 16 reference fields, about 30 dotted reads through them
(`house.owner.name`) and 53 `cast()`s. In bsonic each became a `fetch()` or a `fetch_refs()` call
after the read, and a filter on a field of the referenced document (`House.owner.name == "Ann"`)
became an aggregation that returns dicts, whose types are lost. The one-call, typed form should be
the obvious one, without giving up what 0034 decided: no hidden queries on attribute access.

## Decision

* **The query that reads says what to load: `Query.fetch(*paths)`.**
  `House.find(client, ...).fetch(House.owner, House.tags)` returns `House` instances whose
  references at those paths are loaded: `house.owner.value` is the `Owner` (or `None` when it was
  deleted), read without I/O, as after `fetch_refs()`. `ref.value` stays the one way to read a
  loaded target (no attribute of the holder changes type, and the reference keeps its id); the
  instances and `ref.value` are typed by the model and the field, so the casts go. A path is a
  field of references (one, optional, or lists, tuples and sets of them) or one inside embedded
  documents and lists of them (`House.address.landlord`, `Post.comments.author`;
  `fetch_refs()` takes those paths too now). The name matches `ref.fetch()` and
  `bsonic.fetch_refs()`, which do the same for instances read before.
* **`fetch()` reads with one query per target model per batch.** After each batch of documents,
  the references it holds are read with a `$in` of their ids for each model they point to (as
  `fetch_refs()` reads, through the query's session or client and with its read preference), and
  instances that point to the same document share its instance. So iteration stays batch by
  batch with bounded memory, and order, `skip()`, `limit()`, pages and their cursors, `only()`,
  `read_only()`, collations and every other setting work as without it. A cancelled read of a
  batch's references keeps the batch, as a cancelled read of a cursor does. `first()` and
  `one()` read the document and its references with one `aggregate` instead (a `$lookup` for
  each path), which saves a round trip; a result the server refuses for holding more than the
  16 MiB of a document (`BSONObjectTooLarge`, 10334) is read again as `all()` reads it, the
  document, then its targets; in a transaction, which that refusal aborts, they read so from the
  start. A query with `join()` looks up its `fetch()` paths in
  the same `aggregate`. A path whose target is in another database, or whose `repository=` class
  changes `find()` (soft deletes), which a `$lookup` cannot follow, is read with `batch_get()`
  after the read in every case, so that a path loads the same whichever read it goes with.
* **Conditions on the referenced document: `Query.join(path, *conditions)`.**
  `House.find(client).join(House.owner, Owner.name == "Ann")` finds the houses whose owner is named
  Ann, with their owners loaded. The query is then one `aggregate`: the query's `$match` and
  `$sort`, each document wrapped as `{"d": <document>}`, a `$lookup` of the path's targets by
  `_id` (a subclass target's entities only, as `lookup()` does), a `$match` of the conditions as
  `{"j0": {"$elemMatch": ...}}`, the `$skip` and `$limit`, the lookups of the paths that only
  load, and the projection. `$elemMatch` makes the conditions of one `join()` hold for one
  referenced document (for a list of references, any one); several `join()`s must each hold, and
  a path joined twice is refused. The conditions are compiled against the target model when
  `join()` is called (a path of another model raises `TypeError`), so values are checked by their
  fields and are never operators. `join(path)` without conditions keeps every document and loads
  the references in the same `aggregate`. A target in another database is refused (`$lookup`
  reads one database; `fetch()` reads it there).
* **Order and pages follow the model's fields.** The `$sort` runs before the lookups (an index can
  serve it), and `skip()`, `limit()` and pages come after the conditions, so a page holds
  `page_size()` documents that meet them and its cursor continues after the last. An order by the
  target's fields is refused, saying to sort after the read or to write an aggregation.
  `count()`, `exists()` and `ids()` send the lookups and conditions without loading;
  `distinct()`, `explain()`, `update()` and `delete()` refuse a join's conditions (they would
  ignore them), and `update()` and `delete()` refuse `fetch()` too. `project()` and `raw()` take a
  join's conditions, and refuse loading, since their documents are not the model's instances.
* **Taken apart in Rust.** `RawBatch.split("d", ["j0", ...])` (`crates/bsonic-py/src/raw.rs`) gives
  the batch of the model's documents and, for each lookup, the batch of the documents it found,
  each `_id` once, so that a target that many results point to is decoded once, into one instance,
  by the target model's plan (a polymorphic target as the subclass its document is). The model's
  documents are the bytes stored, so the instances save as any others.
* **What `House.owner.name` says.** The `AttributeError` of a field of references names the target
  and the ways through it: `House.find(...).join(House.owner, Owner.name == ...)`,
  `.fetch(House.owner)` then `house.owner.value.name`, and `lookup()`.
* **`get()` stays as it is.** Its keywords are the shard key's fields, and
  `House.find(client, House.id == house_id).fetch(House.owner).one()` is the one-call read of a
  document with its references.

## Measurements

`scripts/benchmark_references.py` on the wheel built with `--profile dist` (CPython 3.15), against a
local MongoDB 9.0 standalone server pinned to two CPUs and the client to two others: 10,000 houses
of five fields with an indexed number, read in order with their owners; time per call / client CPU
per call, the median of 7 rounds. The tables are the first of two runs; the second agreed within
12%, with the same order between the ways except at 100 documents, where `fetch()` and `join()`
swapped places once (their times there are within the runs' noise).

Each house with an owner of its own (10,000 owners):

| | 1 | 100 | 10,000 |
| --- | --- | --- | --- |
| `find` + `fetch_refs()` | 375 µs / 223 µs | 772 µs / 520 µs | 45.6 ms / 34.6 ms |
| `fetch()` | 395 µs / 178 µs | 793 µs / 537 µs | 45.1 ms / 34.5 ms |
| `join()` | 382 µs / 169 µs | 864 µs / 365 µs | 48.2 ms / 24.1 ms |
| `join()` + a condition every owner meets | 417 µs / 140 µs | 956 µs / 379 µs | 51.4 ms / 23.7 ms |
| `lookup()` as before, dicts | 369 µs / 159 µs | 746 µs / 289 µs | 35.8 ms / 13.6 ms |

100 owners, each of 100 houses:

| | 1 | 100 | 10,000 |
| --- | --- | --- | --- |
| `find` + `fetch_refs()` | 346 µs / 204 µs | 731 µs / 494 µs | 20.4 ms / 17.0 ms |
| `fetch()` | 345 µs / 158 µs | 720 µs / 485 µs | 20.4 ms / 17.1 ms |
| `join()` | 341 µs / 155 µs | 775 µs / 330 µs | 38.6 ms / 15.5 ms |
| `join()` + a condition every owner meets | 363 µs / 122 µs | 847 µs / 337 µs | 41.6 ms / 15.0 ms |
| `lookup()` as before, dicts | 323 µs / 138 µs | 652 µs / 251 µs | 35.1 ms / 13.6 ms |

The separate reads take less time for many documents, and much less when documents share targets
(20 ms against 39 ms for 10,000): the server's `$lookup` probes the index once per document and
sends each target once per document that points to it, where a `$in` reads each target once; at
100 documents the two take about the same time. One `aggregate` takes less
client CPU (one command, and the targets decoded in Rust), and for one document both send one
command. Hence `fetch()` loads with separate reads and its `first()` and `one()` with one
aggregate, and `join()`, which a filter needs anyway, is the one aggregate for every size. A first
version of the shared loader encoded each id four times in Python (`fetch_refs()` of 100 cost
436 µs of CPU); it now encodes each distinct id once (326 µs), which `fetch_refs()` gained too.

## Alternatives considered

* **Eager loading declared on the field or the model** (a `fetch=True` on the field, Beanie's
  `fetch_links`): every read would pay for references that most code paths never read, which is
  what the moved application did.
* **A loaded attribute** (`house.owner` returning the `Owner` after a fetch): the field's type
  would depend on how it was read, which type checkers cannot follow, and the id would be gone.
  `ref.value` is typed and the reference keeps its id.
* **One `$lookup` aggregate for every `fetch()`**: measured above, it takes longer for many
  documents (up to twice the time when documents share targets).
* **`join()` that returns dicts or an aggregation**: the typed instances are the point; the
  aggregation builder stays for groups, orders by the target's fields and computed results.
* **A typed condition class per model (`Condition[Owner]`)** so that type checkers refuse a
  condition of another model in `join()`: conditions are untyped by model everywhere in bsonic;
  the paths and values inside them are typed, and `join()` refuses another model's paths at run
  time, before any I/O.
* **Following a `repository=` class's `find()` in `join()`**: a `$lookup` reads the collection as
  it is, and no Python method can add to it. The conditions say what the class would
  (`Owner.archived == False`); the guide for moving from another ODM shows it as a trap.

## Consequences

* The moved application's eager reads become one `fetch()` on each query that reads, its dotted
  reads `.value.` reads, and its filters through references `join()`s that return typed
  instances; `bsonic.fetch_refs()` and `ref.fetch()` stay for instances read before.
* A query with `join()` shows in `client.collect()` as one `aggregate`; a query with `fetch()` as
  its `find` and one `find` per target model per batch.
* `$lookup` compares references with their targets' ids by the aggregate's collation, so a
  case-insensitive `collation()` would let a reference to `"abc"` meet the conditions of the
  document `"ABC"`: `collation()` other than `simple` with the conditions of a `join()` on a model
  whose ids may be text is refused (`ValueError`). Comparing the ids exactly inside the pipeline
  (byte lengths and `$indexOfBytes`, through arrays of references and document ids) was left
  for later.
* A query with `join()` puts each document's joined targets in one result, which the server
  holds to 16 MiB: a path of many large targets fails its reads (`BSONObjectTooLarge`), and is
  loaded with `fetch()` instead.
* A document whose reference is still a DBRef (before its upgrade is saved) is loaded by `fetch()`
  but not found by `join()`, whose `$lookup` compares stored values.
* `RawBatch.split()` is a new decoder entry point, fed malformed input by
  `tests/unit/test_malformed_bson.py`.
