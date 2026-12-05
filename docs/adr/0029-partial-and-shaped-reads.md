# 0029: Partial and shaped reads: `only()`, `exclude()`, `read_only()`, `project()` and `raw()`

Status: Accepted (amends the [API design](../design/api.md)'s section 5.5)

## Context

The API design (section 5.5) promises reads that take less than whole instances: partial instances
(`only()`, `exclude()`), instances of a smaller class (`project()`), instances that keep no copy
of their bytes (`read_only()`) and raw documents (`raw()`). 0.1.0 shipped the groundwork (the
decoder's `partial` and `keep_raw`, `FieldNotLoadedError`, an encoder that skips empty slots, and
`copy()`'s refusal) but none of the reads. The design says what each read returns and which writes
refuse it. It does not say which paths `only()` takes, how calls combine, how an instance
remembers how it was read, what model validators do with fields not read, how `project()` maps a
class's fields to stored keys, how pages work with a projection, or what `raw()` returns beyond
"read-only mappings".

## Decision

* **An instance remembers how it was read** in a slot of its own, `_bsonic_read`: bits of
  *partial* (`only()`, `exclude()`) and *read-only* (`read_only()`), or `None` for an instance
  read whole or not read (constructors set it, so writes of new instances read it without a
  failed lookup). Empty slots alone cannot say that an instance is partial, since a field without
  a default may be missing from a whole document too.
* **`only()` and `exclude()` take top-level fields of the model** (or of a class of its hierarchy),
  and a later call replaces an earlier one, as `sort()` does. A path into an embedded document
  would make a partial embedded document, which its class cannot hold: `TypeError` says to read
  the field that holds it or to project into a smaller class. `F()` paths, positional paths and
  paths of other models are refused too. Partial instances always read the id, the version, the
  fields of the shard key (whole, at the top level) and the type attribute, each with its
  `read_names`; `exclude()` refuses those with `ValueError`, and `only()` adds them. Pydantic models
  refuse both with `TypeError` that points at `project()`: pydantic validates whole instances.
* **Writes follow the design, through the preparation every write shares.** `save()` decodes the
  bytes it read as partial too, so both sides of its diff lack the fields not read and its update
  sets only the changes to the fields read, and any field assigned since. `put()` and `create()`
  refuse a partial instance in their `_prepare_*` step, so batches and transactions refuse it as
  they prepare it, and `copy()` refuses it as before. `refresh()` and `update()`, which refill
  the instance with the whole stored document, make it whole.
* **A model validator that reads a field not read does not judge the instance**: bsonic catches
  the `FieldNotLoadedError` it raises, on `save()` and on reads with `validate_reads=True`. It
  checks the rules across the fields it can see, and the stored values of the others are not
  changed by the write. Validators that read only fields that were read run as on any instance.
  `after_load` hooks run as on any read, and raise if they read a field not read.
* **`read_only()` reads with `keep_raw=False`.** `save()` and `update()` (with `increment()` and
  the other instance updates) refuse such an instance with `ValueError`, since there are no bytes
  to compare it with and no way to tell unsaved changes from stored values. `delete()` and checks
  in transactions use the version it read, as for any instance read. `put()` writes it whole,
  unless its model declares `immutable=True` fields: `put()` checks those against the bytes an
  instance read, so it refuses a `read_only()` instance of such a model (`ValueError`) rather
  than let a changed value through. `refresh()` reads it again. Both leave it an ordinary
  instance. `read_only()` goes with `only()` and `exclude()`.
* **`project(cls)` reads the stored keys of `cls`'s fields** (their stored names and `read_names`,
  `_id` only when a field is stored as it), and decodes them with `cls`'s plan, as aggregations
  decode their results, with the query's `on_decode_error()`. `cls` is a `bsonic.Document` or a
  pydantic `BaseModel` that is not a model: a model's instances would be unbound instances that
  `save()` would create, so `TypeError` points at `only()`. A required field of `cls` that no class
  of the model's hierarchy stores is refused with `TypeError` before any request.
* **`project()` and `raw()` return a `ProjectedQuery[R]`**, which reads (`first()`, `one()`,
  `all()`, `page()`, iteration) as the query it came from and builds no further. A query of `R`
  that is not a model would need `Query`'s type parameter unbounded and every builder to keep the
  class. Building first and shaping last keeps `Query[M]` as it is, and type checkers report a
  builder called after `project()`. `project()` refuses a query with `only()` or `exclude()`
  (`ValueError`), since the class chooses the fields.
* **`raw()` returns `bsonic.RawDocument`**, the native raw document that writes already take,
  now a read-only mapping: `doc[key]`, `get()`, `in`, `len()`, iteration, `keys()`, `values()` and
  `items()`, each value decoded as it is read, with `bytes(doc)` the BSON. `RawBatch.raw_documents()`
  builds them without checking each document again (the server's documents are checked as they
  are read, and invalid bytes raise `InvalidResponseError`). `only()` and `exclude()` apply;
  `on_decode_error()` does not. Its repr shows the size, never values. A key that repeats (MongoDB stores
  the bytes it is sent) is one key of its first value to every method of the mapping, as `get()`
  reads it; `decode()` keeps the last, as the dicts of reads do.
* **A page reads the fields of its sort, whole**, with any projection, since its cursor takes the
  sort values from the page's last document. `page()` of `project(cls)` refuses, before any
  request, a class declared `undeclared="forbid"` that lacks those keys (and `_id`), which its
  decoding would refuse.

## Consequences

* Reads that need a few fields of large documents send and decode only those, and reads that
  never save allocate no copy of each document. The numbers are in the pull request that added
  them and in [docs/guides/performance.md](../guides/performance.md).
* A partial instance written by `save()` stays partial; `put()` of one needs a `refresh()` first.
* Model validators skip on partial instances where they read fields not read, which a write of
  those fields cannot break.
* `field(lazy=True)` stays an open question (10 in the design).
