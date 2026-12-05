# 0014: Repositories read and write models, with conditional writes of one document

Status: Accepted, amended by [0026](0026-a-default-client-for-model-calls.md) (the client of model
calls is optional, and unbound instances use the current client)

## Context

Models ([ADR 0010](0010-models-in-slots-built-by-rust-plans.md)) and their typed paths
([ADR 0012](0012-typed-paths-compiled-against-the-schema.md)) need something that reads documents
into instances and writes instances back: the repositories of
[docs/design/api.md](../design/api.md) sections 5 and 6, in dynamoxy's shape. MongoDB gives no
conditional write of one document as such: a write is a filter and an update, and a filter that
matches nothing does not say why. Instances are mutable, read at one time and written at
another, while other writers change the same documents. And a model's guarantees (types, bounds,
immutable fields, complete documents) must hold for what an update or an upsert leaves on the
server, which the client never sees.

## Decision

* **A repository per client and model.** `client.model(User)` builds it once, without I/O, and
  resolves its collection then: the database the class names, else the client's default
  (`default_database=`, else the connection string's), and the client's `collection_prefix` and
  `collection_names`. Classmethods take the client first and
  positional-only (`User.get(client, id)`), so there is no global client or registry, and a field
  can be named `client`. Repositories call the methods of their `Collection`, so a session can be
  threaded through them later.
* **Instances are bound.** A read or a write stores the repository and the document's bytes in
  the instance's slots, so that instances write themselves (`await user.save()`) and know what
  is stored. Instances built otherwise refuse with `RuntimeError` before any I/O, and pickling
  leaves the repository behind.
* **Writes of one document are conditional, by id, and explained on failure.** Their filter is
  the id, the version the instance read (`bsonic.version()`, a random token each write sets),
  `condition=` and the guards of the actions. When it matches nothing, one read by id from the
  primary says why: `DocumentNotFoundError`, `VersionConflictError`, `ConditionalCheckFailedError`
  with the stored document, or `ValidationError` for a guard. Success costs no extra read; a
  failure costs one, which reports the document as it is then.
* **`save()` sends what changed.** The Rust core compares the instance's encoding with the
  encoding of its state as read (decoded again, so that what decoding normalizes is no change)
  and returns `$set` and `$unset` of the paths that differ, descending into documents and dicts,
  arrays whole. A new instance goes to `create()`, which never overwrites a document. Fields
  declared `immutable=True` are refused when they change, by `save()`, `put()` and update actions.
* **`update()` returns the stored result** (`findOneAndUpdate`), so an instance holds what the
  server computed. It refuses an instance with unsaved changes, which the result would discard.
  `returning=False` sends `updateOne` and leaves the instance as it was.
* **Upserts create complete documents.** Fields the actions leave alone get their defaults (an
  instance's values) through `$setOnInsert`, with `created_at` and the type attribute; a required
  field without a default, or an action on part of a field, is refused before any I/O.
* **Queries are immutable builders**, compiled when they are read. Iteration keeps up to
  `prefetch` batches in flight in a task that runs only while batches are missing, so a loop that
  stops early leaves no task behind; a cancelled read leaves its cursor open, and the batch on its
  way to the next read (amended by #53: closing it lost that batch).
* **Pages use keyset cursors** that hold the last document's sort values as BSON and a
  fingerprint of the order, base64url-encoded and unsigned. `after()` uses the values only as
  operands, in range conditions that follow MongoDB's sort order (null and missing first), and
  `page()` refuses sorts that no range condition can follow: values of several type brackets,
  arrays, untyped paths, and `secret=True` fields, whose values a cursor would show.
* **Documents that do not fit** go through `@bsonic.upgrade` first, then the query's
  `on_decode_error`: raise, skip with a `document.skipped` event that names the model, the
  collection and the fields (never the id or values, which may be personal data), or a function.
* **The repository of a polymorphic subclass sees its entities only**: its queries, reads and
  writes by id filter on the type attribute. The root class's repository reads every entity.

## Consequences

* Applications write instances without lost updates: concurrent writers of a versioned model get
  `VersionConflictError`, and those of an unversioned one overwrite only the fields they changed.
* Errors name what refused a write, at the cost of one read, and only when it was refused. That
  read sees the document after the write was refused: a document changed back in between yields
  a `ConditionalCheckFailedError` that says it changed while the write ran.
* A write whose acknowledgement was lost (a network error after the server applied it) raises
  the driver's error as it does for collections; resolving such unknown outcomes, indexes declared
  on models, batch writes, and sessions and transactions of models come later
  ([docs/design/api.md](../design/api.md) sections 3.10 to 3.12, 6.6, 6.7 and 7).
