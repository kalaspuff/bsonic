# 0005: Every BSON type maps to one Python type bsonic owns, without pymongo

Status: Accepted

## Context

Documents cross the boundary in both directions, and what an application reads back must be
what it stored, with types it can use without extra dependencies. pymongo's `bson` package
defines classes for BSON's types, but depending on it would make pymongo a requirement and tie
bsonic's conversions to its C extension. Some BSON types have exact Python equivalents
(strings, floats, booleans, `None`, `Decimal`, `UUID`); others have none (ObjectId, timestamps,
JavaScript code, min and max keys); a few are ambiguous (32- and 64-bit integers are both `int`;
BSON datetimes are UTC milliseconds, Python's may be naive).

## Decision

* Decoding gives plain Python values wherever one fits: `str`, `int` (32- and 64-bit), `float`,
  `bool`, `None`, `dict` (keeping key order), `list`, `bytes` (binary subtype 0), `uuid.UUID`
  (subtype 4), `decimal.Decimal` and aware `datetime` in UTC.
* bsonic owns classes for the rest: `ObjectId` (in Rust: documents hold many and they are
  hashed and compared often), and `Int64`, `Binary`, `Timestamp`, `Regex`, `Code`, `MinKey`
  and `MaxKey` (`bsonic.types`, immutable, compared by value).
* Encoding accepts any mapping, `tuple` and `list` as arrays, `bytearray` and `memoryview` as
  binary, compiled `re.Pattern`s as regular expressions, and stores `int` as a 32-bit integer
  when it fits (`Int64` forces 64 bits).
* What cannot be stored faithfully is refused with the value's path and what to use instead:
  naive datetimes (BSON stores UTC, a naive datetime does not say which time it is), `date`,
  sets, integers beyond 64 bits, decimals beyond decimal128, NUL characters in keys and
  patterns, and types BSON has no equivalent for. Deprecated types are read as their nearest
  equivalent (symbol as `str`, undefined as `None`), except DBPointer, which is refused.
* Datetimes keep millisecond precision (BSON's); those outside Python's years 1 to 9999 cannot
  be read and raise `InvalidResponseError`.

## Consequences

* No runtime dependency; conversions run in Rust in both directions, straight between Python
  objects and BSON bytes.
* Applications that used pymongo's classes convert at their boundary (`bson.ObjectId(str(oid))`);
  the model layer will map these types to typed fields.
* A document read back equals the one stored, except for what BSON itself changes: datetimes
  in UTC with milliseconds, tuples as lists, small `Int64`s as `int`.
