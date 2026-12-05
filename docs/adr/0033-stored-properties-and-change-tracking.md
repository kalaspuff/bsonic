# 0033: Stored properties and change tracking

Status: Accepted

## Context

Applications store values that they compute from a document's other fields (a slug of the title,
a lowercase search name, a count of a list), so that queries, sorts and unique indexes reach them.
Kept in step by hand, in a pre-save hook or at every assignment, such a value goes stale whenever
one write path forgets it. Pydantic models declare computed values with `@computed_field`, which
pydantic dumps but which bsonic did not store.

Hooks that act on a change (verify an e-mail address again when it changes, invalidate a cache
when the price changes) compared the instance with what was read by hand. bsonic already computes
that difference: `save()` sends it, and `update()` refuses an instance with unsaved changes. It had
no public name.

## Decision

* **`@bsonic.stored` makes a method a stored property** (`bsonic.Stored`, a `property`): every
  write of an instance computes it and stores it under its name (or `stored_name=`), checked with
  its return annotation as a field of that type is. `unique=True` and `index=True` declare its
  index. On a pydantic model it goes under `@computed_field`, which keeps it in `model_dump()` and
  the JSON schema; without `@computed_field` it is stored and left out of them. Type checkers see
  its path on the class (`Article.slug` is `Attr[str]`, through a generic descriptor) and its value
  on instances; on pydantic models too, where other fields need `bsonic.attr()`.
* **Reads do not assign the stored value.** The plan of a model marks the field `computed`: the
  decoder skips its key (it is a field's key, never an undeclared one), and the property computes
  the value again from the fields. An instance never holds a value that disagrees with its
  fields. A stored value that the property would compute differently (the method changed, the
  document predates it) stays until a write stores it: `put()` writes every field, `save()` what
  changed.
* **Writes compute it.** The encoder writes a computed field only from the values the caller
  passes (its overrides, as for `created_at`), never from the instance: `create()`, `put()`,
  `save()`, batches, transactions and `to_document()` compute every stored property. `save()`
  compares the current encoding with that of the instance as read, both with the property
  computed, so it writes the value when it changed, which it does when a field it reads changed,
  and only then.
* **`update()` of an instance computes it before MongoDB applies the update**, from the instance
  with the values that the update's `$set` and `$unset` give (top-level fields and paths into
  embedded documents), and adds it to the same update: the write stays one atomic command. bsonic
  tells which fields a property reads by running it on a stand-in of the instance that records the
  fields asked of it, through the model's other properties and methods: a property that depends
  on its fields only reads the same fields for the same values, so an update that changes none of
  them (`Article.views.increment()`) leaves the value as it is and is sent unchanged. A property
  that needs the instance itself fails on the stand-in, and counts as reading every field. An
  action that changes a field it reads in a way bsonic cannot compute (an increment, an append) is
  refused before any request. Without a version to check, the filter requires the other fields it
  reads to hold the instance's values, so that a concurrent write of them fails the update
  (`ConditionalCheckFailedError`) rather than leave a stale value.
* **Only models have stored properties.** The encoder computes them for the document it writes,
  not for the documents embedded in it, so an embedded document class (native, or a pydantic
  model a model embeds) that declares one raises `TypeError` rather than never store it.
* **Writes that do not hold the document are refused** for a model with stored properties, or
  one with a subclass that has some (they write that subclass's documents too):
  `update()` by id, `update_many()`, `find_one_and_update()` and `get_or_create()` raise
  `ValueError` before any request. A raw pipeline update of an instance raises `TypeError`.
* **Partial and shaped reads.** `only()` refuses a stored property: a read does not assign it, so
  naming it reads nothing useful; the fields it reads are what to name. `exclude()` takes it (its
  stored value is never read anyway). A partial instance computes the property from the fields it
  holds; `save()` and `update()` of one raise `FieldNotLoadedError` naming the property when it
  reads a field the read left out, since bsonic can tell neither its value nor the other fields it
  reads. Comparisons with the document as read (`changed()`, the unsaved-changes check of
  `update()`) leave such a property out on both sides. `project()` into a smaller class reads the
  stored value as a field of that class.
* **A field read under an old key** (`read_names`) is written under its stored name by the next
  `save()`; the stored properties of the document as read are computed from the instance as read,
  which holds it.
* **`bsonic.changed(instance) -> frozenset[str]`** is the set of fields (attribute names) that
  `save()` would write now: the top-level fields of the diff it sends, stored properties included,
  and every field of a new instance, which `save()` creates. `created_at`, `updated_at` and
  `version` are left out, since every write sets them: an empty set means `save()` sends nothing.
  In `after_save` hooks, which run once the instance matches its document, it answers what the
  write sent (a context variable holds the write while they run). `update()` refuses unsaved
  changes and refills the instance, so it is empty in update hooks. An instance read with
  `read_only()` raises `ValueError`, as `save()` does.

## Consequences

* Models without stored properties take the same paths as before: each write checks one empty
  tuple, and `_run_hooks` returns early when a model has no hooks of the kind.
* A stored property must be a function of the instance's fields: reading the clock or the database
  in one makes `save()` write it whenever the value differs, and makes `update()`'s read tracking
  unsound.
* Writes by id or by filter of such a model go through the collection (`repository.collection`),
  which stores what it is given. A `reads=` option naming the fields a property reads would let
  bsonic accept the updates that leave them alone; it is left for when an application needs it.
* Native models and pydantic models behave the same; dynamoxy can follow with the same names.
