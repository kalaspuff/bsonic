# 0037: Rules across fields before updates of instances that set or remove fields

Status: Accepted

## Context

Rules across fields (`@bsonic.validator` on a native model, a pydantic `@model_validator` on a
`PydanticModel`) ran before `create()`, `save()` and `put()`, which hold the whole document, and
not before `update()` with actions, which the server applies to a document bsonic does not hold.
An `update()` that broke a rule was applied all the same. On a pydantic model, whose reads
validate, `update()` then raised `DocumentDecodeError` reading the document it returned, without
saying that the write had happened, and every later read of the document failed the same way
(#109).

An `update()` of an instance whose actions all set or remove fields already has what the rules
need: bsonic computes the new values of stored properties from the instance with those values
applied ([ADR 0033](0033-stored-properties-and-change-tracking.md)).

## Decision

* `update()` of an instance (`instance.update(...)`, `Repository.update(instance, ...)`, and an
  instance's update in a `BatchWriter` or a transaction) whose actions are all `set()` and
  `remove()` of fields, or of paths into embedded documents and dict keys (`set_on_insert()` may
  join them), runs the model's rules across fields before anything is sent. They run on the instance's document with those values applied, read as
  an instance of its class, as they run on the instance before `save()`: the rules see the
  instance's view of the document, not what other writers stored since it was read (`condition=`
  and the version check guard that). A rule that refuses raises the `ValidationError` that `save()`
  raises for it, and nothing is sent; a batch or a transaction that holds the write sends nothing.
  An upsert whose `set_on_insert()` values an insert would store is checked both ways: as an
  update of the document leaves it, and as the insert would store it, since bsonic cannot tell
  which the server will do.
  The check is made where writes of one document build their request (`_prepare_update`), so that
  batches and transactions refuse the same way.
* Of any other update (`increment()`, `append()`, `pull()`, `min()`/`max()`, a `raw_pipeline()`, an
  array element chosen by a filter, or a mix of those with sets) only the server knows the result,
  and so of updates by id, `update_many()` and `find_one_and_update()`, which hold no instance:
  their rules cannot run, and they are applied as sent. The guides say which updates run the rules
  and point to `condition=`, which the server checks in the same write, or to a read-modify-`save()`.
* When the document that an applied update returned (`update()`, `find_one_and_update()`, an
  update in a transaction) does not fit the model, the `DocumentDecodeError` says that the update
  was applied and must not be sent again blindly, before the decoder's own message. It stays a
  `DocumentDecodeError`, with the same `model`, `id` and `errors`, and the document's values stay
  out of the message.
* Models without rules across fields pay nothing: the check is one test of the schema's
  validators.

## Consequences

* An `update()` of an instance that set fields into a state its rules refuse, which was applied
  before, now raises `ValidationError` and changes nothing. Code that relied on it writes by id, or
  fixes the values.
* A model whose rules read stored properties or automatic fields (`updated_at`, `version`) sees
  them as the instance holds them, as before `save()`, which sets them after the rules ran.
* A rule that only the server's result can decide (a counter's bound against another field) still
  belongs in `condition=` or in a bound of the field (`ge=`, `le=`), which bsonic adds to the
  write as a guard.
