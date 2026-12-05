# 0030: The id under any name

Status: Accepted (amends the [API design](../design/api.md)'s section 3.2); amended by
[0031](0031-inferred-discriminators-and-typed-ids.md), which types `Query.ids()` as `list[Any]`, and
`ids(path)` by the id's path

## Context

The API design (section 3.2) made the Python name of every model's id `id`: one name in every model,
so that `user.id` and `User.get(client, id)` read the same everywhere. `slug: Attr[str] =
field(stored_name="_id")`, and `id_field()` or `bsonic.Id()` on a field of another name, raised
`TypeError` ("name it id").

Applications that move to bsonic have primary fields of other names (`slug`, `sku`, `key`, `code`),
used throughout their code and in the schemas of their APIs. A common shape keeps `_id` as an
`ObjectId` that only the database uses, in a field such as `internal_id`, next to an application id
named `id` with a unique index of its own: a backend studied for a move to bsonic had that shape in
every model, in about 170 queries. bsonic could only offer a read-only property, which conditions
and updates cannot use, and made the application's `id` impossible to keep
([issue #84](https://github.com/kalaspuff/bsonic/issues/84)).

## Decision

* **Any one field may be the id, by name.** `bsonic.id_field()` on it, `field(stored_name="_id")`,
  or on a pydantic model `Annotated[..., bsonic.Id()]` or `bsonic.StoredName("_id")`. The field
  named `id` is the id when no other field is declared one, so every model of 0.1 keeps its id,
  `id: Attr[str]` included. The model's schema knows its id (`Schema.id`), first among its fields
  and first in stored documents, and every part of bsonic that knows the id asks it: `get()`,
  `batch_get()`, `exists()`, `ids()`, conditions and sorts on the path (compiled to `_id`), the
  filters of `save()`, `update()`, `delete()`, `refresh()` and `put()`, batches, transactions,
  `find_one_and_*`, upserts and `get_or_create()`, partial reads (which always read it), page
  cursors, polymorphic models, shard keys and change events. Encoding and decoding work on stored
  names already, so the Rust plans need no change.
* **A model whose id is another field has no field `id`.** bsonic's default `id` (the `ObjectId`
  that `bsonic.Model` and `bsonic.PydanticModel` declare) is dropped from such a class: from its
  fields, its slots, its constructor, and for pydantic models from pydantic's fields, so that
  `model_dump()`, the JSON schema and FastAPI responses have no `id` either. A field named `id`
  that the class declares is an ordinary field, stored as `id`, that can have an index, a unique
  one included.
* **No alias.** `Model.id` and `instance.id` on such a model raise an `AttributeError` that names
  the id (`Product has no field id: its id is the field sku (Product.sku)`). An alias would make
  `Model.id` the id on one model and an ordinary field on the next, and would compile a condition
  on the wrong field without a word when an application keeps its own `id`; with none, a call of
  the old name fails at its first run. Generic code that must read the id of any model reads
  `get()`'s argument, or the field the model names.
* **A model has one id, which needs no index.** Two fields declared the id, a subclass that
  declares another id than its bases' (a polymorphic subclass shares its root's documents), and an
  id with `unique=True` or `index=True` (`bsonic.Unique()`, `bsonic.Indexed()`) raise `TypeError`
  when the class is created: MongoDB's `_id` index is unique already. The rules of an id hold
  whatever its name: not `None`, `Any` or an array, no `read_names`, immutable, no TTL index.
* **Type checkers know the id only by the name `id`.** They see `bsonic.Model`'s `id: Attr[Any]`,
  so they still accept `Product.id` and `Product(id=...)` on a model whose id is `sku`, which fail
  when they run, and they type `Query.ids()` by the field named `id` (`list[Any]` without one, the
  ordinary field's type with one). A type of the id's field under another name would need the
  checkers to look up an attribute by a name the class chooses, which no protocol can say.
  `get()` takes any id, conditions and paths are typed by their field, and
  `find().distinct(Model.<id field>)` gives a typed list of ids.

## Consequences

* Applications keep the names their code and API schemas use, and an application id named `id`
  next to an `ObjectId` `_id`, with no property workaround: the migration guide shows both.
* The cost is a field name that the repository looks up once, where it read the constant `"id"`:
  reads and writes measured no slower (the numbers are in the pull request that added it).
* A pydantic model whose id is another field is built twice when its class is created (pydantic
  collects the default `id` from `PydanticModel`, and bsonic takes it out and rebuilds the model).
* The typing limits above are documented in the modeling guide; `ids()` of a model with an
  ordinary `id` field is the one call whose static type is wrong.
