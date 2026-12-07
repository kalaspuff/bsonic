# 0034: References between models: `bsonic.Ref`, fetched when asked, many at once

Status: Accepted (amends the [API design](../design/api.md)'s sections 3.6 and 16), amended by
[0038](0038-delete-rules-of-references.md) (delete rules: cascades, declared and opt-in) and
[0042](0042-references-loaded-with-the-read.md) (references loaded by the query that reads them,
`Query.fetch()`, and conditions on their documents, `Query.join()`)

## Context

Applications keep relations between documents: an order's customer, a post's tags, a category's
parent. A backend studied for a move to bsonic had 17 reference fields across 10 models. Its ODM
loaded them eagerly on every read (a `$lookup` each time) and saved them in cascade; its code carried
28 `cast()`s around those fields, and its GraphQL resolvers read them one at a time in loops (N+1
reads). bsonic's design keeps loading explicit (section 16: no references that load themselves), and
sketched a typed `Ref` field in section 3.6: `order.customer.id` is the id, `fetch()` reads the
target, conditions take a customer or an id, and the customers of many orders come from one
`batch_get()`.

## Decision

* **A field type, stored as the target's id.** `customer: Attr[bsonic.Ref[Customer]]` (and
  `customer: bsonic.Ref[Customer]` in a `PydanticModel`) stores the id of a `Customer` document, in
  the exact type of `Customer`'s id: an `ObjectId` for bsonic's default id, or whatever field the
  model declares its id ([ADR 0030](0030-the-id-under-any-name.md)), with its BSON type. Not a
  `DBRef` (`{"$ref": ..., "$id": ...}`): a plain id is what applications and other drivers store,
  what indexes and `$lookup` compare directly, and what the moved backend's documents hold. Lists
  (`list[Ref[Tag]]`, tuples, sets), optional references and references in embedded documents work
  as other types do.
* **A `Kind` in the Rust plans, holding an ObjectId by its bytes.** `Kind::Ref` decodes the target's
  id with the id's kind and builds a `bsonic.Ref`, a native class (`crates/bsonic-py/src/reference.rs`)
  that holds an ObjectId as its 12 bytes and builds the `bsonic.ObjectId` when `ref.id` is read, so
  that a read builds one object per reference, as it does for a plain `ObjectId` field. Measured on
  the `--profile dist` wheel (CPython 3.15, `decode_model()` of a document of four fields, the median
  of 9 rounds of 50,000, three runs): a `Ref` field costs 98-106 ns of decoding against 96-101 ns for
  a plain `ObjectId` field. The alternatives cost more: a Python codec that wraps the id in a
  `Ref` (`field(codec=...)`) 85 ns more than the plain field, and a native `Ref` that holds a
  `bsonic.ObjectId` object 65 ns more (its second allocation; tracking it for the garbage collector
  cost nothing measurable). What a reference does beyond holding its id is Python's
  (`python/bsonic/refs.py`): checking ids, fetching, pydantic's schema.
* **Built from an instance or an id, checked against the target's id.** `bsonic.Ref(ada)` and
  `bsonic.Ref(Customer, ada_id)` build one; a field also takes the instance or the id when assigned
  (`Order(customer=ada)`, `order.customer = ada_id`), checked by the type of the target's id field
  (an ObjectId's hex digits are taken, as an `ObjectId` field takes them), and refuses an instance or
  a reference of another model with `ValidationError`. A reference to a subclass of a polymorphic
  model assigned to a field of its base becomes one to the base, as a read builds it.
* **Type checkers see the field's type.** The constructor's parameters come from
  `dataclass_transform`, which takes the type of `Attr.__set__`'s value: overloading `__set__` to
  take `M | Ref[M] | id` makes pyright, mypy and pyrefly type the parameters as the descriptor
  (`Attr[Ref[Customer]]`), which breaks every constructor. So typed code writes
  `Order(customer=bsonic.Ref(ada))`, and the instance or id forms are accepted at run time only, as
  an `ObjectId` field's hex digits are. `ref.id` is `Any` (type checkers know a model's id only by
  the name `id`, as `Any`; ADR 0030), `ref.value` and `await ref.fetch()` are `M | None`.
  Conditions are typed: `==`, `!=`, `is_in()` and `not_in()` on a `Ref` path take the model's
  instances, references and ids (`ObjectId`, `str`, `int`, `UUID`, `bytes`, `Decimal`, `datetime`), and
  refuse another model's instances and references.
* **`fetch()` reads when asked, through what read the reference.** `await order.customer.fetch()`
  returns the target, or `None` when no document has the id (a dangling reference is never an
  error). It reads through the client or session passed; else through the repository that read the
  document holding the reference (a session's while the session lasts; a reference built from an
  instance takes the repository that read or wrote that instance); else through the current default
  client ([ADR 0026](0026-a-default-client-for-model-calls.md)); else `TypeError` before any I/O.
* **The fetched value is kept, as a snapshot.** `ref.value` is what the last fetch found (`None`:
  no document), read without I/O; a reference nothing fetched raises `RefNotFetchedError` (a
  `LookupError`, not an `AttributeError`, so that `getattr()` and `__getattr__` do not read it as a
  missing attribute), and `ref.fetched` tells which. A reference built from an instance holds that
  instance. Nothing invalidates the value: `fetch()` always reads again (it is not a cache that skips
  reads), and a reference read again with its document, built from an id, unpickled or deep-copied
  starts without one; a shallow copy keeps it. A field assigned a reference stores a reference of
  its own with the same id, source and value, never the object given, so that a later fetch through
  one instance does not change another's. References compare equal by model and id, and hash by id.
* **Many at once: `bsonic.fetch_refs()`.** `await bsonic.fetch_refs(orders, Order.customer)` takes
  instances and a field of references (one, optional, or lists, tuples and sets of them), or
  references themselves (`fetch_refs([o.customer for o in orders])`), and reads the references of
  each target model with one `batch_get()` (a `$in` for every thousand ids), through `client=`, else
  what read the first reference, else the current client. Each reference keeps what was found as its
  value, and the result maps each reference whose document exists to it (`dict[Ref[M], M]`), the key
  a DataLoader needs. One call per field: references of several fields to one model are read once per
  call.
* **Conditions and updates take what assignment takes.** A path's check normalizes the value to a
  reference and encodes its id, so `Order.customer == ada`, `== ada.id`, `.is_in([...])`,
  `Order.tags.contains(...)` and `Order.customer.set(...)` compile to the stored id, and a value of
  the wrong model or id type is refused when the condition is built. The dict-level API stores a
  `Ref` as its id.
* **Aggregations join references by their path.** `lookup(Order.customer, into="customer")` takes a
  path of references (one, optional, or lists, tuples and sets of them) in place of the model, and
  joins its target by id: it is `lookup(Customer, local=Order.customer, foreign=Customer.id,
  into="customer")`, with the same checks (the target's collection in the same database, a
  subclass's entities only) and the target's paths naming the documents it added afterwards.
  `local=` and `foreign=` with a path are refused, as is a path that holds no references. The
  result is a list, as every lookup's is: a dangling reference adds nothing.
* **Pydantic models dump the id.** `Ref`'s pydantic schema validates a reference, an instance or an
  id (in JSON, the id's JSON form), dumps the id (`model_dump()`), in JSON as the target's id has it
  (an ObjectId's hex digits), and its JSON schema is the id's. Models with references stay exact.
* **Targets.** A model with a collection, native or pydantic. A polymorphic model fetches the
  subclass a document is; a reference to a subclass fetches its entities only. A target in another
  database of the same client works (`database=`). Refused when the class is created: an embedded
  document, a model without a collection, an id that is a reference, and `Ref` without a model.
  Models may refer to each other or to themselves: the id of a model whose schema is being built is
  resolved alone.
* **Left out on purpose** (section 16): references that load themselves, reads that follow them,
  and cascading saves and deletes. The modeling guide shows the explicit way of each: `fetch()`,
  `fetch_refs()` or `lookup()`; saving each instance (in a transaction when they go together); and
  `delete_many(Order.customer == ada)`.
* **Moving from an ODM that stored DBRefs**: a `Ref` field does not read `{"$ref": ..., "$id": ...}`;
  an `@bsonic.upgrade` keeps its `$id`, and the next save stores the id alone (the guide for moving
  from another ODM shows it).

## Alternatives considered

* **Eager or lazy loading** (an attribute that reads on first access): hidden queries, N+1 reads,
  and an `await` that a property cannot have. The study's backend paid a `$lookup` on every read.
* **A codec** (`field(codec=RefCodec(Customer))`): no Rust, but 85 ns more per decoded reference,
  and the annotation would not say what the field refers to.
* **`fetch()` as a cache** (return the kept value without a read): a reference that once fetched
  would never see the target change, and whether a call reads would depend on history. `value` is the
  kept one, `fetch()` the fresh one.
* **Mapping `fetch_refs()`'s result by id**: ids of different models can be equal; references are
  unique per model and id, and are what the caller holds.

## Consequences

* The moved backend's reference fields become `Attr[bsonic.Ref[...]]`, its eager loads `fetch()`,
  one `fetch_refs()` per list or a `lookup()` by the reference's path, and its resolvers a
  DataLoader over `fetch_refs()`; the `cast()`s go, since `ref.value` and `fetch()` are typed by
  the field.
* Decoding a reference costs what decoding its id costs. `fetch_refs()` of the customers of 1,000
  orders (100 customers) is one read: 1.6 ms (1.4 ms of CPU) against 151 ms (98 ms of CPU) for a loop
  of `fetch()`, on the `--profile dist` wheel and a local MongoDB 9.0 standalone server, the median
  of 7 rounds.
* Typed code builds references with `bsonic.Ref(...)` in constructors and assignments; the
  run-time forms (an instance, an id) make type checkers report an error, as an `ObjectId` field's
  hex digits do.
