# 0045: `store_none=False` leaves `None` out of stored documents

Status: Accepted

## Context

bsonic stores an optional field that is `None` as a null. dynamoxy never stores `None`. Applications that
share collections with other writers, query with `$exists` or index sparsely want a missing key
([issue 154](https://github.com/kalaspuff/bsonic/issues/154)). Changing the default would break every stored
shape that is read back by a query on `null`, so it has to be a choice.

## Decision

* **A class keyword and a field option.** `class X(bsonic.Model, collection="x", store_none=False)` leaves
  `None` out for every field of the class that can be `None` (an optional type, or `Any`); a subclass
  inherits it and `store_none=True` turns it off. `field(store_none=False | True)` decides for one field and
  wins over the class (a pydantic model: `Annotated[..., bsonic.StoreNone(False)]`). The default is to store
  nulls, so nothing changes for existing models. Embedded documents are classes of their own and declare
  their own.
* **Encoding.** The plan of a class marks each field that omits `None` (`Field.omit_none`, a sixth item of
  the tuples of `DocumentPlan.define`); the encoder writes no key for such a value. Nothing else in the encoder
  or decoder changes, so models that do not use it pay one boolean test per field. The key a stored
  document lacks reads as the field's default, which is why the default must be `None`.
* **Refused when the class is created** (never at the first write): `store_none=False` on a field that cannot
  be `None`, on the id, and on a field whose default is not `None` (or has a factory, or a pydantic field
  without a default), since reading the document back would give the default and not `None`. The class
  keyword skips the fields that cannot be `None` and refuses those that can but have another default; the
  message names the field and says `store_none=True` or a default of `None`.
* **Writes.** `save()` needs no new code: it diffs the encoded document with the one it read, so a field that
  became `None` is an `$unset`, and a stored null that is not touched is left alone. `Path.set(None)` of such a
  field compiles to an `$unset` (so `on_delete="nullify"` removes the key), upserts insert no key for it, and
  `set_on_insert(None)` is refused, as it would insert a null the model never writes.
* **Queries.** `field == None` stays `{"$eq": null}`, which MongoDB matches against a null and a missing
  key, so it finds both; the guides say `exists()` differs. Unique indexes of optional fields already carry a
  partial `$type` filter that leaves out documents without a value, so a missing key needs no change, and the
  index checks reject nothing new. A hand-written partial filter that selects nulls
  (`$type: "null"`) of such a field would index nothing, so the class is refused when it is created
  (`indexes._check_null_filter`); `$exists: true` is the filter for "has a value".
* **`schema_of()`** shows `store_none` on the model and on each field (the field's is resolved).

## Consequences

* A collection that mixes both shapes reads fine: a missing key and a null read the same. Nulls already
  stored go when a write sets the field, not on a read.
* Only fields are affected: a `None` inside a list or a dict is stored. Embedded documents inside a model
  with `store_none=False` keep their own setting.
* Measured on the dist wheel against the commit before it, the encoder's extra test does not slow models that
  do not use the option (numbers in the pull request).
