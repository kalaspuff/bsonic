# 0032: Datetimes stored as epoch milliseconds, by a built-in codec

Status: Accepted

## Context

bsonic stores a `datetime` field as a BSON date. Many collections hold timestamps as numbers of
milliseconds since 1970-01-01 instead: JavaScript's `Date.now()`, Java's
`System.currentTimeMillis()`, or Python code that stored `int(time.time() * 1000)`. A backend studied
for a move to bsonic had 71 such fields, `created_at` and `updated_at` among them. An application
could declare them `int` and convert at every use, or write a codec of its own, which
`bsonic.created_at()` refused (it declared a `datetime` stored as a date), and whose conditions an
application would have to get exactly right.

## Decision

* **A codec, not a field type.** `bsonic.EpochMillisCodec()` is a `bsonic.Codec[datetime]`: the
  field is annotated `datetime` (`Attr[datetime] = field(codec=...)`, or
  `Annotated[datetime, bsonic.UseCodec(...)]`), holds aware datetimes in UTC as a `datetime` field
  does, and stores `bsonic.Int64` milliseconds. AGENTS.md's rule for types that need no Rust applies:
  the Rust plans call a codec's `encode()` and `decode()`, and conditions and update actions encode
  their values through it, so `Event.at >= since` compares the stored milliseconds, and sorts (pages
  too) order them, with no change to the query layer.
* **Exact, as bsonic's other conversions.** A naive datetime, or one with microseconds that are not
  whole milliseconds, is refused when assigned (and when written, for a pydantic model, whose
  assignments pydantic validates), and in the values of conditions and update actions, which a field
  checks as it checks assignments, rather than rounded; datetime fields truncate to the millisecond,
  but a codec that rounded would make an instance and its document disagree silently. Reads take
  32- and 64-bit integers and doubles of whole numbers up to 2^53 (JavaScript's drivers store large
  numbers as doubles), within the years 1 to 9999 that Python's datetime holds; anything else is a
  `DocumentDecodeError`. Writes always store a 64-bit integer, so that `$type: "long"` holds for every
  document, the epoch included.
* **Automatic datetimes take it, TTL indexes do not.** `bsonic.created_at()` and `bsonic.updated_at()`
  take `codec=` (and `bsonic.CreatedAt()`/`UpdatedAt()` a `UseCodec`), which must be an
  `EpochMillisCodec`, since bsonic makes the value: every place that writes their time (inserts,
  `save()` diffs, update `$set`s, upserts' `$setOnInsert`, `get_or_create()`, batches and
  transactions) writes it through the field's type. MongoDB's TTL monitor expires a document only by
  a BSON date, so a TTL index on such a field would never expire one: `bsonic.TTL()` with the codec,
  and an `Index(..., expire_after=...)` on such a field, raise `TypeError` when the class is created.
  `bsonic.ttl()` takes no codec.
* **Moving to dates is an upgrade.** The modeling guide shows an `@bsonic.upgrade` that turns stored
  numbers into datetimes (with the codec's `decode()`) for a field that drops the codec; `save()`
  writes what an upgrade changed.

## Consequences

* Applications keep their stored timestamps and work with datetimes; conditions written with
  datetimes reach the documents of other writers.
* Values that are not whole milliseconds raise where a `datetime` field would truncate them: code
  that assigns `datetime.now(UTC)` to such a field, or compares the field with it
  (`Event.at >= datetime.now(UTC) - timedelta(days=1)`), truncates first
  (`now.replace(microsecond=now.microsecond // 1000 * 1000)`), or takes it from
  `bsonic.EpochMillisCodec.now()`, which does (added by #113). The automatic fields need nothing.
* A codec's values are stored as any BSON type, so pages refused to sort on codec fields; this one
  declares the numbers it is stored and read as (int, long, double), which sort as one, so pages
  sort on it, and a unique index on an optional one leaves out the documents without a value.
* Writes of models without the codec are unchanged: the automatic fields' times go through the
  field's type only when it is the codec's.
