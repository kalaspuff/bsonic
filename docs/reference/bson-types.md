# BSON types

How documents convert between Python and BSON ([ADR 0005](../adr/0005-bson-type-mapping.md)).
Decoding gives the type in the second column; encoding accepts the third.

| BSON | Read as | Stored from |
| --- | --- | --- |
| double | `float` | `float` |
| string | `str` | `str` |
| document | `dict` (key order kept) | `dict`, any `Mapping` |
| array | `list` | `list`, `tuple` |
| binary, subtype 0 | `bytes` | `bytes`, `bytearray`, `memoryview` |
| binary, subtype 4 (UUID) | `uuid.UUID` | `uuid.UUID` |
| binary, other subtypes | `bsonic.Binary(data, subtype)` (subtype 2's data without the length it repeats) | `bsonic.Binary` |
| ObjectId | `bsonic.ObjectId` | `bsonic.ObjectId` |
| boolean | `bool` | `bool` |
| UTC datetime | `datetime` in UTC (`tzinfo=UTC`), millisecond precision | aware `datetime` (any time zone; converted to UTC) |
| null, undefined | `None` | `None` |
| regular expression | `bsonic.Regex(pattern, flags)` (the flags as stored, any letters) | `bsonic.Regex`, `re.Pattern` (flags `i`, `m`, `s`, `x`) |
| JavaScript code (with scope) | `bsonic.Code(code, scope)` | `bsonic.Code` |
| 32-bit integer | `int` | `int` from -2**31 to 2**31 - 1 |
| 64-bit integer | `int` | other `int`s up to 64 bits, `bsonic.Int64` |
| timestamp | `bsonic.Timestamp(time, increment)` | `bsonic.Timestamp` |
| decimal128 | `decimal.Decimal` | `decimal.Decimal` (34 significant digits) |
| min key, max key | `bsonic.MinKey()`, `bsonic.MaxKey()` | the same |
| symbol (deprecated) | `str` | - |
| DBPointer (deprecated) | refused (`InvalidResponseError`) | - |

Refused when storing (`InvalidDocumentError`, with the value's path): naive datetimes, datetimes
outside the years 1 to 9999 in UTC (which a read could not return), `date`, `set` and
`frozenset`, integers beyond 64 bits, decimals that decimal128 would change (more than 34 digits,
zeros included, an exponent outside -6176 to 6111, or a NaN that is signaling, negative or has a
payload), `str` keys or patterns with NUL characters, non-`str` keys, documents nested more than
100 levels, and every other type, unless its class has a codec.

A value of a class that has a codec of its type (`__bsonic_codec__` on the class, or
`bsonic.register_codec(cls, codec)`; see [Codecs](../guides/modeling.md#codecs-of-types)) is
stored as the codec's `encode()` returns it, after its `validate()`, in documents without a model
too (filters, updates, pipelines, `client.collection(...)`'s documents). What the codec returns has
its keys checked as a model's are: none starts with `$`, holds a `.`, or is empty, so a codec's
value is never read as an operator. Reads give back what is stored (the codec's form): documents
without a model never guess a class.

A model field of the type `bsonic.Binary` stores and reads any subtype (0 to 255) as a `Binary`;
`bytes` fields are subtype 0, and `uuid.UUID` fields subtype 4. A server checks what bsonic leaves
to the application: it refuses binary data of subtype 7 (a BSON column) that is not a valid column,
at any depth (`OperationFailure`, "Invalid BSON column"), and it replaces an empty timestamp
(`Timestamp(0, 0)`) at the top level of an inserted document with the time of the insert, so that a
model field of `Any` (or any other document of a write by `insert`) that holds one reads back as
that time. Timestamps are MongoDB's own: use a `datetime` for times of your own.

`ObjectId(oid=None)` creates a new id, or parses 24 hexadecimal digits, 12 bytes or another
ObjectId; it has `.binary`, `.generation_time` (aware, UTC), `ObjectId.from_datetime(dt)` (the
smallest id of a second, for range queries) and `ObjectId.is_valid(value)`. ObjectIds are
immutable, hashable, ordered, and pickle.
