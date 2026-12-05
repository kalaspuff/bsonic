# 0028: Distinct values, ids and empty queries: `Query.distinct()`, `Query.ids()` and `limit(0)`

Status: Accepted (amends the [API design](../design/api.md)'s sections 5.3 and 5.4)

## Context

The API design promises `await User.find(client).distinct(User.address.city)  # list[str]`
(section 5.3), and 0.1.0 shipped without it: no `distinct` anywhere, in the core, the binding, the
collection of dicts or the in-memory MongoDB, which refused the command by name. Applications that
move to bsonic read distinct values, the ids of what a query finds, and empty pages; they dropped
to the dict-level API for the first two, losing types and the model's decoding, and worked around
`limit(0)`, which raised `ValueError` (as `limit()` took 1 and more). The design says how
`distinct()` looks, not what it does with arrays, types, the query's other parts or MongoDB 7.0,
and says nothing of `ids()` or `limit(0)`.

## Decision

* **`distinct` is a native operation of its own** (`Operation::Distinct`, the backend port's
  `distinct`, `CoreClient.distinct`), sent through `Client._call` as `"distinct"` with the
  command `distinct` in `telemetry.COMMANDS`, so that middleware, spans, metrics and `collect()`
  see it. Its values count as the rows it returns (`documents_read`), and the array's bytes as
  read. The port's default refuses (`Unsupported`), so test backends need nothing. The driver
  backend uses the driver's `distinct`; the in-memory MongoDB runs it on the query engine
  (`mql::distinct`), and answers `database.command({"distinct": ...})` too.
* **MongoDB's semantics, checked against servers.** A field that holds an array gives its
  elements (an array inside it is one value), a path walks through embedded documents and arrays
  of documents (a position next reads that element), a document without the field gives nothing,
  and null is a value. Values MongoDB compares as equal count once (`1`, `1.0` and `Int64(1)`; the
  first read is kept), and MongoDB 7.0 and 8.0 return them in their order of comparison, not in
  the order read: `distinct` collects them in a set and returns the set. Differential cases
  (`tests/mql_differential/distincts.rs`) pin this, and the errors: the fields' types (named
  `distinct.key` on 7.0 and `distinctCommandRequest.key` on 8.0), the key as a field path (an empty
  key, an empty part, a `$` part), checked after the query, and errors of the query while it runs
  ("Executor error during distinct command"). MongoDB 9.0 reads `""` and `"$a"` as field names;
  the in-memory MongoDB follows 7.0 and 8.0 ([ADR 0019](0019-in-memory-mongodb.md)).
* **`Query.distinct(path)` is typed by the path and decoded with the field's type.** The values of
  `Path[V]` are `list[V]`; of a `list[E]`, `tuple[E, ...]`, `set[E]` or `frozenset[E]` field, `list[E]`
  (its elements), and `list[E | None]` when the field is optional, since a stored null is a value.
  The values come back as the BSON array's bytes, which bsonic decodes in one call with the
  field's value kind (an embedded document into its class, a date into an aware `datetime`); an
  `F()` path's values are decoded as stored. A value that does not fit raises
  `DocumentDecodeError` naming the field: `on_decode_error()` decides about documents, and a
  `distinct` returns no document to skip or replace. Type checkers infer this from overloads on
  the invariant `Path[...]`: pyright caches whether a path class matches a protocol across calls,
  so the protocol form (`_bsonic_value_`) gave a `list[str]` field `list[list[str]]` after a call
  on a `str` field.
* **What the query carries goes with it, and what `distinct` cannot apply is refused.** It reads
  in the query's session and transaction, with its repository's read preference and read concern,
  its timeout and its comment, scoped to a polymorphic subclass's entities. MongoDB 7.0's
  `distinct` takes no hint (7.1 added it, and 7.0 refuses the command with 40415), so the query's
  hint goes only to 7.1 and later: a hint chooses the plan, never the values. The query's order
  does not matter to the values, which come in MongoDB's order. `skip()` and `limit()` raise
  `ValueError` before any request, since `distinct` would read every matching document anyway;
  an aggregation groups values with a limit. `Collection.distinct(key, filter, ...)` is the form for
  dicts, with `hint` passed as given.
* **`Query.ids()` reads the `_id` of each document the query finds** (a projection of `_id`), in
  its order, with its skip, limit, hint, timeout and comment, decoded with the model's id type, and
  raises `DocumentDecodeError` for an `_id` that does not fit. It is typed by the model's id
  (`list[str]` for `id: Attr[str]`, `list[Any]` for the default id, which type checkers see as
  `Any`) through an overloaded self type: pyright reads a model's `id` as the `Attr[T]` it is
  declared, mypy and pyrefly as `T`.
* **`limit(0)` is no documents, as the slice `[:0]` is.** `all()`, `ids()` and `distinct()` return
  `[]`, `first()` `None`, `count()` 0, `exists()` `False`, iteration nothing, and `one()` raises
  `DocumentNotFoundError`; nothing is sent. MongoDB reads a limit of 0 as no limit, so bsonic never
  sends one. `page()` keeps refusing a limit, which would apply to every page.

## Consequences

* Applications read distinct values, ids and empty pages through their models, typed and decoded
  as instances are.
* A `distinct` reply is one document, so its values must fit in 16 MiB (the server refuses more
  with 17217, and so does the in-memory MongoDB); values beyond that need an aggregation.
* A query reused for `all()` and `distinct()` works on MongoDB 7.0 with a hint, which `distinct`
  leaves out there.
* `limit(0)` no longer raises: code that relied on the `ValueError` gets an empty result.
