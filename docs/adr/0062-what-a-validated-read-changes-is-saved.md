# 0062: What a validated read changes is saved

Status: Accepted

## Context

A `bsonic.PydanticModel` with validators is *validated* on reads: pydantic validates the values
decoded from the document, so the instance a read returns can differ from what is stored (a
lower-cased email, a flag derived from another field, a default that a validator fills in for a
document stored before the field existed). `save()` sends the difference between the instance's
encoding and a baseline, and `bsonic.changed()` lists its fields. The baseline was the document
decoded again *with* validation: what the validators changed was in both, so it was never a change.
`save()` left the stored document stale for ever, a query on such a field disagreed with every
instance read, and assigning the value again changed nothing either; only `put()` wrote it (#477).

## Decision

* **A validated model's baseline is the document as stored.** `_baseline()` decodes the stored
  bytes once more with `decode_model(..., construct=True)`, which builds every pydantic model of the
  document as `model_construct()` does (exactly decoded values and defaults, no validators, no bounds,
  a field that only pydantic fills left out; a value stored as pydantic dumps it, which a validated
  read leaves to pydantic, is built from that form as an exact read builds it), and encodes it: `save()` sends, and `changed()` lists,
  the fields whose validated values differ from it, embedded documents' paths included. Stored
  properties are computed from that instance too, so that one reading a changed field is written
  with it (from the instance as read when the property raises on an instance pydantic did not
  build, which reads a private attribute that `model_post_init()` sets).
* **Which models.** Those whose reads pydantic validates anywhere in the document: an inexact
  `PydanticModel`, or any model that embeds an inexact pydantic model (`_Kind.validated`, found once
  per class). Exact models keep the baseline they had, and so pay nothing more on saves; reads pay
  nothing on any model: the comparison happens when a save or `changed()` asks, which then decodes
  the document twice (validated, as before, for the instance as read, and as stored), where it
  decoded it once. `update()` and `put()`, which need the instance as read alone, decode it once.
* **A document that only the validators make readable** (a `mode="before"` validator that rescues
  a legacy value, such as a URL stored without its scheme) does not decode as stored: its baseline
  is the instance as read, as before, so `changed()` and `save()` see the application's changes but
  not what such a validator changed.
* **What stays compared with the instance as read.** `update()`'s refusal of an instance with unsaved
  changes and the refresh after it (its result is validated again, so what the validators changed
  is not lost), and the check of `immutable=True` (pydantic: `frozen=True`) fields, as for a
  document upgraded on read: a save writes what a validator normalized in such a field, which the
  application did not change.

## Alternatives considered

* **Compare each validated value with the decoded one on the read** and keep the fields that differ
  in a slot (the issue's suggestion): every validated read pays a comparison per field, a validator
  that changes a decoded list or document in place compares equal to itself, and embedded models'
  changes need the same at each level. Decoding again when a save asks costs what the baseline
  already cost (the second decode validates nothing) and sees every difference the encoding shows.
* **Keep the validated values as the baseline and document it**: the stored document stays stale,
  which is the outcome to avoid; `put()` is no answer for a partial update under concurrency.

## Consequences

* `bsonic.changed()` of a validated read can be non-empty in `after_load`, `before_update` and
  `after_update` hooks, and a client made with `unsaved_refs=` reports a fetched reference whose
  validators changed it on the read.
* The first `save()` of such a document writes the fields its validators changed, with a new
  `version`: a concurrent writer of an older version gets the `VersionConflictError` that any save
  gives.
