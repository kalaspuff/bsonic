# The model layer: API design

Status: proposed, December 2026. This is the shape that the sessions building bsonic's model layer
follow. Decisions get ADRs as they are implemented; a change to what this document says updates
it in the same pull request.

bsonic is modelled on [dynamoxy], Carl Oscar Aaro's typed async DynamoDB ORM with a Rust core.
Someone who has used dynamoxy should read bsonic code without a guide. Where a concept is the
same, the name is dynamoxy's. Where MongoDB differs, bsonic follows MongoDB, and
[section 18](#18-names-dynamoxy-and-bsonic) lists each difference and the reason for it.
Statements about MongoDB cite its manual for 8.0, which describes 7.0 too unless it says otherwise.
bsonic supports MongoDB 7.0 and later.

Contents: 1 principles · 2 a complete program · 3 models · 4 typed query paths · 5 reads · 6 writes
· 7 transactions and sessions · 8 change streams · 9 aggregation · 10 read preference, read and
write concern · 11 errors · 12 events and observability · 13 testing · 14 collections and indexes
· 15 performance · 16 left out on purpose · 17 open questions · 18 names · 19 references

## 1. Principles

1. **Typed end to end.** Fields are values on instances and typed paths on the class
   (`User.age > 3`). Type checkers catch `User(age="3")` and `User.age > "3"`.
2. **Values stay values.** A value never becomes an operator, a field path or an expression,
   whatever its type or content ([section 4.2](#42-values-stay-values)).
3. **Writes mean what they say.** `create()` never overwrites, `save()` writes your changes and
   checks the version, `put()` replaces, and `update()` is atomic without a read.
4. **Models hold no client.** One model works with several clusters, databases and test stores.
   Instances remember the repository that read or wrote them.
5. **Reads are fast.** Rust turns raw BSON batches into model instances. Each model plans its
   decoding once, so a document costs no per-field Python work ([section 15](#15-performance)).
6. **Fail before I/O, and say what to change.** Validation, path resolution, index rules and
   topology requirements are checked before a request is sent. Messages name models, fields and
   indexes, never values.
7. **Every topology.** bsonic works on a standalone server, on replica sets and on sharded
   clusters. Where a feature needs more than a standalone server, it says so before sending
   anything.
8. **Features you do not use cost nothing.** Hooks, events, telemetry and validation of reads run
   only when something asks for them.

What each topology supports, by MongoDB's rules:

| Feature | Standalone | Replica set | Sharded cluster |
| --- | --- | --- | --- |
| Reads, writes, indexes, aggregation | yes | yes | yes |
| A write retried after a lost answer, applied once ([retryable writes][retryable-writes]) | no: `WriteOutcomeUnknownError` | yes | yes |
| Transactions ([transactions][transactions]) | no: `UnsupportedTopologyError` | yes | yes |
| Change streams ([change streams][change-streams]) | no: `UnsupportedTopologyError` | yes | yes |
| Read preferences other than `primary` | not applicable | yes | yes |
| Unique indexes on fields outside the shard key | yes | yes | no ([section 3.10](#310-unique-fields)) |

For development, a single-node replica set (`mongod --replSet rs0`, then `rs.initiate()`) gives
every feature; `bsonic.testing.memory_client()` behaves as a replica set by default.

## 2. A complete program

```python
import asyncio
from datetime import datetime

import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):  # an embedded document
    street: Attr[str]
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    # Inherited: id: Attr[bsonic.ObjectId], stored as _id, a new ObjectId for each new instance.
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1)
    age: Attr[int | None] = field(default=None, ge=0)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    visits: Attr[int] = field(default=0)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    by_city_age = bsonic.Index("address.city", "age")


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017/app?replicaSet=rs0") as client:
        await client.ensure_indexes(User)  # creates what is missing; drops nothing

        ada = await User.create(client, email="ada@example.com", name="Ada")
        await ada.increment(User.visits)  # {$inc: {visits: 1}}; ada is refreshed in place
        ada.name = "Ada Lovelace"
        await ada.save()  # {$set: {name: ...}}, only if nobody saved ada meanwhile (version)

        try:
            await User.create(client, email="ADA@example.com", name="Imposter")
        except bsonic.UniqueConstraintError as error:
            print(f"{error.field} is taken")  # "email is taken"

        adults = User.find(client, User.address.city == "Oslo", User.age >= 18).sort(User.age.desc())
        async for user in adults:
            print(user.name)


asyncio.run(main())
```

## 3. Models

### 3.1 Fields

A model is a class with `collection=`; its fields are annotated `Attr[T]`. `Attr` is a descriptor:
the value on an instance, a typed path on the class, and validation on assignment. `Model` uses
`typing.dataclass_transform` with field specifier functions, so type checkers know the
constructor: which fields are required, and of what type. This is dynamoxy's design
([dynamoxy ADR 0006][dynamoxy-adr-0006]) unchanged.

```python
from decimal import Decimal
from enum import StrEnum

import bsonic
from bsonic import Attr, field


class Status(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str] = field(min_length=1, max_length=200)
    balance: Attr[Decimal] = field(default=Decimal(0), ge=0)
    status: Attr[Status] = field(default=Status.ACTIVE)
    labels: Attr[dict[str, str]] = field(default_factory=dict)
    legacy_name: Attr[str | None] = field(default=None, stored_name="name")
    country: Attr[str] = field(default="SE", immutable=True)
```

`field()` takes dynamoxy's options: `default`, `default_factory`, `unique`, `min_length`,
`max_length`, `pattern`, `ge`, `gt`, `le`, `lt`, `validators`, `immutable`, `codec`,
`description` and `repr`. It adds `stored_name` (dynamoxy's `attribute_name`), `index=True` (a
single-field index) and `lazy=True` (see [section 5.5](#55-partial-and-lazy-loading)). As in
dynamoxy, defaults go in `field(default=...)`: a bare `= 0` works at runtime, but type checkers
reject it.

The other field specifiers are `bsonic.id_field()`, `created_at()`, `updated_at()`, `version()`
and `ttl()`.

Class keywords:

| Keyword | Meaning |
| --- | --- |
| `collection` | The logical collection name. The client maps it to a physical one (`collection_prefix=`, `collection_names=`). |
| `database` | A logical database name, when not the client's default. |
| `abstract` | A base class with shared fields and no collection. |
| `entity`, `type_attribute` | Polymorphic models ([section 3.13](#313-polymorphic-models)). |
| `undeclared` | `"keep"` (the default) or `"forbid"` ([section 3.8](#38-undeclared-keys)). |
| `collation` | The collection's default collation, applied when bsonic creates the collection. |
| `change_stream_images` | Enables pre- and post-images for change streams on the collection ([section 8](#8-change-streams)). |
| `read_preference`, `read_concern`, `write_concern` | The model's defaults ([section 10](#10-read-preference-read-concern-and-write-concern)). |
| `validate_reads` | Pydantic models only: validate documents as they are read ([section 3.14](#314-pydantic-models)). |

### 3.2 The id

Every model has the field `id`, stored as `_id`. `bsonic.Model` declares it as
`id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`. A model
redeclares it to use another type:

```python
from uuid import UUID, uuid4


class Country(bsonic.Model, collection="countries"):
    id: Attr[str] = bsonic.id_field()  # a natural key: required in the constructor


class Device(bsonic.Model, collection="devices"):
    id: Attr[UUID] = bsonic.id_field(default_factory=uuid4)


class StatKey(bsonic.Document):
    day: Attr[date]
    page: Attr[str]


class DailyStat(bsonic.Model, collection="daily_stats"):
    id: Attr[StatKey] = bsonic.id_field()  # a document as _id
    views: Attr[int] = field(default=0)
```

- The Python name is always `id`. Pydantic treats names with a leading underscore as private,
  and API clients expect `id`. With one name in every model, `User.get(client, id)` and
  `user.id` read the same everywhere.
- Ids are generated when an instance is constructed, not when it is written. The instance has
  its id before `create()`, and every attempt of the insert sends the same id.
- An id cannot change. MongoDB makes `_id` immutable, of any type but an array or a regular
  expression ([limits][limits]), so the field is immutable too.
- Id values given to `get()`, `delete()` and `update()` are validated by the field's codec
  before any request. An `ObjectId` field accepts an `ObjectId` or its 24 hex digits, and refuses
  anything else with a `ValidationError`, so an application can tell a malformed id from a
  missing document.
- A document id is encoded in the order its fields are declared. MongoDB compares embedded
  documents field by field, in order ([`$eq`][eq]), so one key must always encode the same way.
- On a sharded collection whose shard key does not start with `_id`, MongoDB enforces the
  uniqueness of `_id` only within each shard
  ([maintain uniqueness][maintain-uniqueness]). Generated ids (`ObjectId`, `UUID`) are unique
  anyway. For a natural id on such a collection, bsonic warns (`bsonic.BsonicWarning`) when the
  model is defined.

`bsonic.ObjectId` is bsonic's own type, implemented in Rust. It converts to and from PyMongo's
`bson.ObjectId` when PyMongo is installed. In pydantic models it validates from an `ObjectId` or
from 24 hex digits, serializes as text in JSON (`model_dump(mode="json")`, FastAPI responses),
and has the JSON schema of a 24-hex-digit string.

### 3.3 Field names and stored names

`stored_name=` (pydantic: `Annotated[..., bsonic.StoredName("em")]`) stores a field under
another key. Python code always uses the field's name: in paths, errors and pydantic's input and
output. The stored name is used in documents, filters, updates and indexes.

Stored names cannot be empty, start with `$`, contain `.` or contain NUL. The model is refused
with a `TypeError` when it is defined. MongoDB has stored such names since 5.0, but they cannot
be indexed, be part of a shard key or be queried without `$getField`, and it may drop top-level
`$` names that collide with its own metadata ([field names with `.` and `$`][dot-dollar]). Keys of
`dict[str, X]` fields follow the same rule at runtime: a key that breaks it raises
`ValidationError`.

The names of the model API cannot be field names ([section 3.15](#315-names-the-model-api-reserves));
`stored_name=` keeps such a stored name under another Python name.

### 3.4 Types and how they are stored

The annotation decides the BSON type ([BSON types][bson-types]):

| Annotation | Stored as | Also read from |
| --- | --- | --- |
| `str` | string | |
| `int` | int32 when it fits, else int64; larger values are refused | whole doubles and decimals |
| `float` | double | int32, int64 that a double holds exactly |
| `Decimal` | decimal128 (34 digits; more are refused) | int32, int64 |
| `bool` | boolean | |
| `bytes` | binary, subtype 0 | |
| `datetime` | date: milliseconds since 1970, UTC. Naive datetimes are refused, and values are truncated to the millisecond. | read back aware, in UTC |
| `date` | date at midnight UTC | |
| `timedelta` | int64 milliseconds | int32 |
| `UUID` | binary, subtype 4 | subtype 3 with `codec=UUIDCodec(legacy=...)` |
| `bsonic.ObjectId` | objectId | |
| `Enum`, `Literal[...]` | the member's value | |
| `list[X]`, `tuple[X, ...]` | array | |
| `set[X]`, `frozenset[X]` | array, sorted, without duplicates | an array without duplicates, in any order |
| `dict[str, X]` | embedded document | |
| `bsonic.Document`, pydantic `BaseModel` | embedded document | |
| `X \| None` | `X`, or null | `X`, null, or a missing key ([section 3.5](#35-optional-fields-defaults-and-missing-keys)) |
| `X \| Y` | by the value's type | by the stored BSON type |
| `Any`, `bsonic.JsonValue` | as given | documents read as `dict`, arrays as `list` |
| `bsonic.geo.Point`, `bsonic.geo.Polygon`, ... | GeoJSON | |

Reads are exact, as in dynamoxy ([dynamoxy ADR 0015][dynamoxy-adr-0015]). A stored value that
the field's type cannot hold exactly (`2.5` in an `int` field, a string in a `bool` field) raises
`DocumentDecodeError` naming the field and the stored BSON type; it is never converted with a
loss. Whole doubles are accepted for `int` fields because other writers store integers as
doubles (JavaScript's numbers are doubles). Storing an `int` as int32 or int64 by its size
changes no query: MongoDB compares all numeric types as equivalent
([comparison order][comparison-order]).

Why datetimes are truncated when they are validated: a BSON date holds milliseconds. When a
native model truncates on assignment, the instance holds what a read returns. Pydantic models
are truncated when written, and the instance is updated to the stored value. A `timedelta` has
the same resolution, for the same reason.

`codec=` (pydantic: `bsonic.UseCodec(...)`) takes any object with the `Codec` interface, as in
dynamoxy, for other types.

### 3.5 Optional fields, defaults and missing keys

- `None` is stored as null.
- A missing key reads as the field's default: such documents were written before the field
  existed. An optional field without a default reads `None`. A required field without a
  default raises `DocumentDecodeError`.
- Null reads as `None` in an optional field. In a required field it raises
  `DocumentDecodeError`.

Why null, where dynamoxy stores no attribute for `None`: MongoDB has a null. `{f: {$eq: null}}`
matches both null and a missing key, and other drivers write null. Storing null keeps "set to
`None`" apart from "never set", so a missing key can mean "use the default". dynamoxy had to read
a missing attribute as `None` because DynamoDB offers no null it can use
([dynamoxy ADR 0019][dynamoxy-adr-0019]).

### 3.6 Embedded documents

`bsonic.Document` declares a nested document. It has fields like a model, but no collection, no
id and no persistence methods. Documents nest to any depth (MongoDB allows 100 levels of
nesting, [limits][limits]), in lists and in dicts. Native models nest documents and pydantic
models; pydantic models nest pydantic models.

```python
class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(ge=1)
    price: Attr[Decimal]


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId] = field(index=True)
    lines: Attr[list[Line]] = field(min_length=1)
    shipping: Attr[Address | None] = field(default=None)
    totals: Attr[dict[str, Decimal]] = field(default_factory=dict)
```

A document read from a stored document remembers the keys that its class does not declare, and
writes them back ([dynamoxy ADR 0020][dynamoxy-adr-0020]). A document that the application
builds writes only its own fields.

### 3.7 Validation and hooks

These are dynamoxy's, unchanged:

- Field constraints and `validators=` run when an instance is constructed, when a field is
  assigned and when an update action sets the field. `ValidationError.errors` lists every
  `FieldError`.
- `@bsonic.validator` methods check rules across fields. They run on construction and before
  every write.
- The lifecycle hooks are `@bsonic.before_save`, `after_save`, `before_update`, `after_update`,
  `before_delete`, `after_delete` and `after_load` (sync), as model methods or as client hooks
  (`client.hook("after_save", User)`).

Reads do not validate. What a model read was validated when it was written, and decoding checks
every type exactly ([section 3.4](#34-types-and-how-they-are-stored)). For documents that other
writers produce, pydantic models offer `validate_reads=True`, and every model has `after_load`
hooks.

### 3.8 Undeclared keys

Keys of a stored document that no field declares are kept, as dynamoxy keeps undeclared
attributes ([dynamoxy ADR 0014][dynamoxy-adr-0014]). During a rolling deploy, an older version of
the application must not erase a field that a newer one added:

- `save()` sends only what changed, so it never touches them ([section 6.1](#61-create-put-save-and-delete)).
- `put()` of a loaded instance writes them back.
- `bsonic.undeclared(instance)` returns them, decoded as `Any` would decode them.
- `update(user, bsonic.F("legacy").remove())` removes one.

`undeclared="forbid"` makes a read of a document with an undeclared key raise
`DocumentDecodeError`, for collections whose schema must stay exact.

### 3.9 Automatic fields

| Specifier | Value |
| --- | --- |
| `bsonic.created_at()` | `datetime` of the first write |
| `bsonic.updated_at()` | `datetime` of every write |
| `bsonic.version()` | `str`, a random token that every write replaces; it enables optimistic locking |

Timestamps come from the client's clock, truncated to the millisecond. The value is known
without reading the document back, and one write gives every field the same time.
`$currentDate` would take the server's clock and need a read to learn it.

Versions are random tokens, not counters, for dynamoxy's reason
([dynamoxy ADR 0022][dynamoxy-adr-0022]): a counter starts again when a document is deleted and
created again, and an old instance would then match it. `save()`, `update()` and `delete()` of
a loaded instance of a versioned model filter on the version it read. When nothing matches, they
raise `VersionConflictError`.

### 3.10 Unique fields

`field(unique=True)` declares a unique index on the field, and `bsonic.Index(..., unique=True)` a
compound one. A write that the index refuses raises `UniqueConstraintError`, with `.field` (or
`.fields`), `.index`, and `.value`, which is kept out of the message.

```python
class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    handle: Attr[str | None] = field(default=None, unique=True)
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]

    number_per_org = bsonic.Index("org_id", "number", unique=True)
```

- **Telling which field.** MongoDB refuses the write with code 11000, and its message names the
  index (`E11000 duplicate key error collection: app.members index: email_1 dup key: ...`, from
  [convert to unique][convert-to-unique]). bsonic named that index, so it knows its fields.
- **Optional unique fields.** A unique index stores a missing or null value as null, so only one
  document may lack a value ([unique indexes][unique-indexes]). For an optional field, bsonic
  adds a partial filter on the field's BSON types (`{handle: {$type: "string"}}`), so any number
  of members can have no handle. The uniqueness then covers only documents that match the filter,
  and a query uses the index only when its filter implies the index's filter
  ([partial indexes][partial-indexes]). So bsonic adds the same `$type` condition to equality
  conditions on such a field, which changes no result, and lookups by handle use the index.
- **Case.** Normalize the value with a validator (`validators=(str.lower,)`), as above. An index
  with a case-insensitive collation works too, but a query uses it only when it specifies the
  same collation ([case-insensitive indexes][case-insensitive]).
- **Arrays.** A unique index on an array field keeps two documents from sharing an element.
  Within one document, a repeated element is allowed ([unique indexes][unique-indexes]).
- **Sharded collections.** MongoDB enforces a unique index across shards only when the index
  starts with the full shard key ([limits][limits]), and hashed indexes are never unique
  ([unique indexes][unique-indexes]). A model whose shard key is not a prefix of a unique index
  is refused when it is defined:

  ```text
  TypeError: Member: MongoDB cannot enforce the unique index email_1 across shards; a unique
  index must start with the shard key (org_id). Declare Index("org_id", "email", unique=True),
  or drop unique=True and enforce it elsewhere
  ```

- **Concurrent upserts** on a unique field can both try to insert. MongoDB lets the loser update
  the winner's document only when its filter is equality on exactly the index's fields
  ([`update`][update-command]). Otherwise the loser raises `UniqueConstraintError`.
- **Existing data.** An index build fails when the collection holds duplicates. See
  [section 14](#14-collections-and-indexes) for how to make a field unique on existing data.

Why indexes, not dynamoxy's guard items ([dynamoxy ADR 0005][dynamoxy-adr-0005]): a MongoDB
write updates the collection's indexes atomically with the document, so a unique index enforces
the rule without extra documents, transactions or doubled costs, and batch writes keep working.

### 3.11 Indexes declared on the model

```python
from datetime import timedelta


class Review(bsonic.Document):
    author: Attr[str]
    stars: Attr[int] = field(ge=1, le=5)


class Place(bsonic.Model, collection="places"):
    name: Attr[str]
    kind: Attr[str]
    rating: Attr[float]
    visited_at: Attr[datetime]
    description: Attr[str] = field(default="")
    location: Attr[bsonic.geo.Point]
    reviews: Attr[list[Review]] = field(default_factory=list)

    by_kind_rating = bsonic.Index("kind", bsonic.desc("rating"))           # compound
    open_only = bsonic.Index("rating", partial=bsonic.F("kind") == "open")  # partial
    by_author = bsonic.Index("reviews.author")                              # multikey
    forget_visits = bsonic.Index("visited_at", expire_after=timedelta(days=90))  # TTL
    search = bsonic.TextIndex("name", "description", weights={"name": 5})   # text
    nearby = bsonic.GeoIndex("location")                                    # 2dsphere
    by_name = bsonic.Index("name", collation=bsonic.Collation("en", strength=2))
```

- **Keys** are field names or dotted paths through embedded documents (`"reviews.author"`). They
  are checked when the class is defined, with a suggestion for a typo, and translated to stored
  names. `bsonic.desc()` and `bsonic.hashed()` give the direction or kind of a key. Strings are
  used rather than the field objects, because a field declared without a specifier is not yet a
  class attribute while the class body runs.
- **Names** default to MongoDB's own (`kind_1_rating_-1`), unless `name=` is given. Indexes
  created by hand or by other tools are then recognized as the same index. The class attribute
  names the index in Python: `.hint(Place.by_kind_rating)`.
- **Single-field shortcuts:** `field(index=True)` and `field(unique=True)`.
- **TTL.** `bsonic.ttl()` declares a field whose date expires the document: an index with
  `expireAfterSeconds: 0`, as in dynamoxy. `Index(field, expire_after=...)` expires documents that
  long after the field's date. MongoDB deletes expired documents in a task that runs every 60
  seconds, so they can still be read for a while. A document without a date in the field never
  expires ([TTL indexes][ttl-indexes]). Reads do not filter expired documents out: add
  `LoginToken.expires_at > now` where that matters.
- **Rules checked when the class is defined**, from MongoDB's: at most 64 indexes per collection
  and 32 fields per compound index ([limits][limits]). One text index per collection
  ([text indexes][text-indexes]). TTL only on a single field that is not `_id`, with
  `expireAfterSeconds` from 0 to 2147483647 ([TTL indexes][ttl-indexes]). Partial filters use only
  equality, `$exists: true`, `$gt`, `$gte`, `$lt`, `$lte`, `$type`, `$and`, `$or` and `$in`
  ([partial indexes][partial-indexes]). Hashed indexes are never unique. bsonic offers no
  `sparse=`, since partial indexes do more, and MongoDB refuses the two together.
- **Text** indexes support `bsonic.text_search(...)`. MongoDB recommends its Search indexes over
  text indexes where they are available ([text indexes][text-indexes]); those are reached
  through raw pipelines ([section 9](#9-aggregation)).
- **2dsphere** indexes hold GeoJSON (`bsonic.geo.Point` and its siblings) and support `near()`,
  `within()` and `intersects()` ([2dsphere][geo-2dsphere]).

### 3.12 Shard keys

```python
class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    placed_at: Attr[datetime]

    shard_key = bsonic.ShardKey("customer_id", "id")  # ranged; or ShardKey(bsonic.hashed("id"))
```

- Every write of an instance filters on `_id` and on every shard key field, as loaded, so it
  goes to one shard. MongoDB requires an equality on the full shard key for some writes on
  sharded collections, such as upserts before 8.0 ([`updateOne`][update-one]).
- `Order.get(client, order_id, customer_id=...)` takes shard key values to target one shard.
  Without them, the read goes to every shard: it works, at a higher cost.
- Shard key fields are immutable. Changing one moves the document between shards and needs a
  transaction or retryable write with the full shard key in the filter
  ([change a shard key value][shard-key-value]). See [open question 7](#17-open-questions).
- Unique indexes must start with the shard key ([section 3.10](#310-unique-fields)).
- `ensure_indexes()` creates the index that supports the shard key: an ascending prefix or a
  hashed index, never partial, multikey, text or geospatial ([limits][limits]). Sharding the
  collection (`sh.shardCollection`) stays an operator's step. `client.shard_collection(Order)`
  does it for development and test clusters.

### 3.13 Polymorphic models

One collection of related shapes, told apart by a field, is a common MongoDB design: events,
payment methods, content blocks. bsonic supports it with subclasses:

```python
class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[Decimal]


class Card(Payment, entity="card"):
    last4: Attr[str]


class Invoice(Payment, entity="invoice"):
    due: Attr[date]


async for payment in Payment.find(client, Payment.amount > 100):  # Card | Invoice instances
    match payment:
        case Card(last4=last4): ...
        case Invoice(due=due): ...

cards = await Card.find(client).all()  # adds {kind: {$eq: "card"}}
```

- The entity name is stored in `type_attribute` (`"_type"` by default), dynamoxy's names for
  the same idea.
- A read through a subclass filters on its entity, and on its subclasses' entities. A read
  through a base class decodes each document as its entity's class. A document whose entity no
  class declares decodes as the base, or raises `DocumentDecodeError` when the base is
  `abstract=True`.
- A subclass's indexes and unique fields cover its own documents: bsonic adds a partial filter on
  the type attribute.
- In dynamoxy, a subclass has a repository of its own, and `client.collection(A, B)` reads
  several unrelated entities. In MongoDB, reading `Payment` and getting `Card | Invoice` is what
  users expect, and MongoDB has no single-table design that would need the dynamoxy form.

### 3.14 Pydantic models

`bsonic.PydanticModel` is a real pydantic model, so the same class can be a FastAPI request or
response model, with `model_dump()`, JSON schema and validators as usual
(`uv add 'bsonic[pydantic]'`):

```python
from typing import Annotated

from pydantic import BaseModel, EmailStr, Field

import bsonic


class Address(BaseModel):  # plain pydantic models nest as embedded documents
    street: str
    city: str


class Customer(bsonic.PydanticModel, collection="customers"):
    # Inherited: id: Annotated[bsonic.ObjectId, bsonic.Id()] = Field(default_factory=bsonic.ObjectId)
    email: Annotated[EmailStr, bsonic.Unique()]
    name: str = Field(min_length=1)
    address: Address | None = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city = bsonic.Index("address.city")


class CustomerIn(BaseModel):
    email: EmailStr
    name: str


@app.post("/customers", response_model=Customer)
async def create_customer(body: CustomerIn) -> Customer:
    return await Customer.create(client, **body.model_dump())


@app.get("/customers/{customer_id}", response_model=Customer)
async def read_customer(customer_id: bsonic.ObjectId) -> Customer:  # malformed ids: 422
    return await client.model(Customer).get_or_raise(customer_id)
```

- **Markers:** `Id`, `Unique`, `StoredName`, `Indexed`, `CreatedAt`, `UpdatedAt`, `Version`,
  `TTL` and `UseCodec`. Class keywords and index declarations are the native models'.
- **Typed paths:** at runtime `Customer.name == "Ada"` builds a condition. Type checkers see
  pydantic's field types instead, so `bsonic.attr(Customer.name) == "Ada"` is typed, as in
  dynamoxy.
- **Reads build instances without running pydantic's validation.** Rust decodes every type
  exactly, then sets the instance's `__dict__` and fields-set as `model_construct()` does
  ([section 15](#15-performance)). Fields of types Rust does not know (`HttpUrl`, a custom
  type) are validated by pydantic one value at a time. `validate_reads=True` runs pydantic's
  full validation on every document read, for collections that other services write.
- **Writes validate:** `PydanticModel` sets `validate_assignment=True`, and model validators
  run before every write.
- **Automatic fields** default to `None`, and bsonic sets them on every write, whatever the
  instance holds. A request body therefore cannot set `created_at` or `version`. It can set
  `id`, so take request bodies in a model of their own (`CustomerIn` above).
- **Existing pydantic models** are stored without changes by subclassing them together with
  `bsonic.PydanticModel` and redeclaring only the fields that need a marker, as in dynamoxy.

### 3.15 Names the model API reserves

Fields cannot be named `create`, `get`, `find`, `save`, `delete`, `update`, `add`, `increment`,
`decrement`, `refresh`, `to_document`, `from_document`, `copy`, `validate`, `to_dict` or
`is_loaded`. The class is refused with a `TypeError` that suggests `stored_name=`. Documents
reserve only `to_document`, `from_document`, `copy`, `validate` and `to_dict`.

## 4. Typed query paths

### 4.1 Paths and conditions

Class attributes are paths, and comparing a path builds a condition. Conditions combine with
`&`, `|` and `~` (or `bsonic.and_`, `or_`, `not_`). Using one as a boolean raises `TypeError`,
since `and` or `if` with a condition is always a mistake.

| Python | MongoDB filter |
| --- | --- |
| `User.age > 3` (`>=`, `<`, `<=`) | `{"age": {"$gt": 3}}` |
| `User.age == 3` | `{"age": {"$eq": 3}}` |
| `User.age != 3` | `{"age": {"$ne": 3}}`, which also matches a missing key |
| `User.age.between(18, 65)` | `{"age": {"$gte": 18, "$lte": 65}}` |
| `User.address.city == "Oslo"` | `{"address.city": {"$eq": "Oslo"}}` |
| `User.status.is_in([...])`, `.not_in([...])` | `$in`, `$nin` |
| `User.age.exists()`, `.not_exists()` | `$exists` |
| `User.age == None` | `{"age": {"$eq": null}}`: null or missing |
| `User.tags.contains("admin")` | `{"tags": {"$eq": "admin"}}`: an element equals it |
| `User.tags.contains_all([...])`, `.contains_any([...])` | `$all`, `$in` |
| `User.tags.size() == 2` | `{"tags": {"$size": 2}}` |
| `User.tags.size() > 2` | `{"tags.2": {"$exists": true}}`: an element at index 2 exists |
| `Order.lines.elem_match(Line.sku == "x", Line.qty >= 2)` | `{"lines": {"$elemMatch": {"sku": {"$eq": "x"}, "qty": {"$gte": 2}}}}` |
| `User.scores.elem_match(lambda score: (score >= 80) & (score < 90))` | `{"scores": {"$elemMatch": {"$gte": 80, "$lt": 90}}}` |
| `User.name.starts_with("Ad")` | `{"name": {"$regex": "^Ad"}}`, the prefix escaped |
| `User.name.regex("lov", ignore_case=True)` | `{"name": {"$regex": "lov", "$options": "i"}}` |
| `bsonic.text_search("ada lovelace")` | `{"$text": {"$search": "ada lovelace"}}` |
| `Place.location.near(Point(10.75, 59.91), max_distance=1000)` | `$near` with a `$geometry` |
| `Place.location.within(area)`, `.intersects(area)` | `$geoWithin`, `$geoIntersects` |
| `a & b` | `{"$and": [a, b]}` |
| `a \| b` | `{"$or": [a, b]}` |
| `~(User.age > 3)` | `{"age": {"$not": {"$gt": 3}}}` |
| `~(a \| b)` | `{"$nor": [a, b]}`: neither |
| `~(a & b)` | `{"$nor": [{"$and": [a, b]}]}`: not both |

- **Nested paths** (`User.address.city`) are checked against the embedded document's class
  when the expression is built: a typo raises `AttributeError` with a suggestion, usually when
  the module is imported. Type checkers see such a path as `Path[Any]`, since Python's type
  system cannot map a class's attributes to paths ([open question 2](#17-open-questions)).
  Top-level paths are fully typed.
- **Paths into arrays of documents** (`Order.lines.sku == "x"`) match when any element matches.
  Two such conditions can be satisfied by different elements: use `elem_match()` when one
  element must satisfy both. A document class's own paths (`Line.sku`) are relative, so they work
  only inside `elem_match()` and `pull()`. Using one in a top-level filter raises a `TypeError`
  that points at `Order.lines.elem_match(...)`.
- **Regular expressions** run in MongoDB's PCRE2 ([`$regex`][regex]). `starts_with()` escapes
  its prefix and anchors it, so it can use an index. `regex()` takes a pattern that the
  application wrote: a pattern from user input invites expensive backtracking, so escape it with
  `bsonic.escape_regex()` first. `$regex` ignores collations, so a case-insensitive index does not
  help a case-insensitive regex ([`$regex`][regex]).

### 4.2 Values stay values

A value from user input is never read by MongoDB as an operator, a field path or an expression:

1. **Equality is always `{path: {$eq: value}}`.** MongoDB's own advice for user input: "Always use
   the explicit form `{ field: { $eq: <value> } }` with user-supplied input" ([`$eq`][eq]).
2. **Values are encoded by the field's codec first.** A `str` field refuses a dict, so the classic
   injection fails before any request:

   ```python
   await User.find(client, User.email == request_json["email"]).first()
   # request_json["email"] == {"$ne": None}
   # ValidationError: User.email: expected str, got dict
   ```

3. **No document value carries an operator.** Documents encoded from embedded documents, dicts or
   `Any` values may not have keys that start with `$` or contain `.` or NUL, at any depth. Such a
   key raises `ValidationError`, in filters, updates and documents alike.
4. **No regular expression as a value.** A `re.Pattern` or BSON regex given where a value is
   expected is refused. Only `starts_with()` and `regex()` match patterns. (`$eq` would compare a
   regex literally, [`$eq`][eq], but intent must be explicit.)
5. **Constants in aggregation expressions are wrapped in `$literal`.** There, a string that starts
   with `$` is a field path, and a document with `$` keys is an expression
   ([`$literal`][literal]). bsonic wraps every constant it puts in an expression, in `$expr` and
   in aggregation stages. Update operators (`$set`, `$push`, ...) take values literally, so they
   need no wrapping.
6. **Paths come from code.** `bsonic.F("name")` names a path by its text (an undeclared key, or a
   field inside the class body that declares it), and refuses names that start with `$` or have
   empty parts. For sort or filter parameters of an API, `bsonic.path(User, "address.city")`
   resolves a field name from user input to a declared path, or raises `ValueError`:
   `.sort(bsonic.path(User, params.sort))`.
7. **bsonic never emits `$where`, `$function` or `$accumulator`.** MongoDB runs those as
   server-side JavaScript ([server-side JavaScript][server-js]).
8. **Cursors of pages are decoded into typed values**, never into a filter
   ([section 5.4](#54-pages-batches-and-prefetching)).

### 4.3 Sorting and choosing fields

`.sort(User.age.desc(), User.name)` sorts; a bare path sorts ascending. Which fields a read
returns is chosen with `.only()`, `.exclude()` and `.project()`
([section 5.5](#55-partial-and-lazy-loading)), never with a projection document.

### 4.4 Raw MongoDB, marked as such

`bsonic.raw_filter({...})` is a filter written in MongoDB's language, and it combines with typed
conditions. Its contents are sent as given: none of the rules above apply to it, and its name says
so wherever it appears. `bsonic.raw_update({...})` and `bsonic.raw_pipeline([...])` are the same
escape hatch for updates and pipelines. Code reviews can search for `raw_`.

## 5. Reads

### 5.1 Clients, repositories and models

```python
client = bsonic.Client(
    "mongodb+srv://cluster0.example.net/app",  # a standard connection string
    collection_prefix="dev_",  # dynamoxy's table_prefix
    timeout=10.0,  # seconds per operation, retries included
)
users = client.model(User)  # Repository[User]: the same object on every call
user = await User.get(client, user_id)  # calls users.get(user_id)


class UserRepository(bsonic.Repository[User]):  # the queries of an aggregate, in one place
    async def by_email(self, email: str) -> User | None:
        return await self.find(User.email == email).first()
```

This is dynamoxy's shape ([dynamoxy ADR 0007][dynamoxy-adr-0007],
[0011][dynamoxy-adr-0011], [0017][dynamoxy-adr-0017], [0018][dynamoxy-adr-0018]). Repositories
do the work. `Model.create(client, ...)`, `Model.get(client, ...)` and `Model.find(client, ...)`
call `client.model(Model)`, with the client first and positional-only, so a field can be named
`client`. Instances that a repository read or wrote remember it and write themselves through it.
A `bsonic.Session` or the session of a transaction is accepted wherever a client is
([section 7](#7-transactions-and-sessions)), so the same repository code runs inside and outside
transactions.

`client.collection("legacy")` is the dict-level API for data without a model (migrations, admin
tools), dynamoxy's `client.table()`. `client.command({...})` runs a database command.

### 5.2 Reads by id

```python
user = await users.get(user_id)  # None when missing
user = await users.get_or_raise(user_id)  # DocumentNotFoundError when missing
present = await users.exists(user_id)
await users.refresh(user)  # reload in place, from the primary
many = await users.batch_get([id1, id2, id3])  # in the order given; missing ones skipped
```

`batch_get()` sends `{_id: {$in: [...]}}` in chunks, and returns the documents in the order of
the ids given. `refresh()` reads from the primary, so it sees the instance's own writes.

### 5.3 Finding documents

```python
adults = User.find(client, User.age >= 18).sort(User.name).limit(50)  # a Query[User]; nothing read yet

async for user in adults:  # reads the server cursor batch by batch
    ...
first = await adults.first()  # User | None
only = await User.find(client, User.email == email).one()  # DocumentNotFoundError, or ValueError for several
everyone = await adults.all()  # list[User]
total = await User.find(client, User.age >= 18).count()  # countDocuments: exact
present = await adults.exists()
cities = await User.find(client).distinct(User.address.city)  # list[str]
approximate = await users.estimated_count()  # from collection metadata
```

Queries are immutable: every method returns a new query, so queries can be shared and extended.
The builder methods are `filter()`, `sort()`, `limit()`, `skip()`, `batch_size()`,
`prefetch()`, `page_size()`, `after()`, `hint()`, `collation()`, `timeout()`, `comment()`,
`read_preference()`, `read_concern()`, `only()`, `exclude()`, `project()` and `raw()`.

`find` replaces dynamoxy's `query` and `scan`. A DynamoDB query reads one partition and a scan
reads everything, while a MongoDB `find` takes any filter and uses whatever index fits.
`estimated_count()` reads metadata. On sharded clusters it counts orphaned documents, and after
an unclean shutdown it can be off ([`estimatedDocumentCount`][estimated-count]), so `count()` is
the exact one.

### 5.4 Pages, batches and prefetching

**Pages for API clients** use keyset cursors, as dynamoxy's `page()` and `after()` do:

```python
recent = User.find(client, User.active == True).sort(User.created_at.desc()).page_size(50)
page = await recent.page()
page.items  # up to 50 users
page.cursor  # opaque text; None on the last page
next_page = await recent.after(page.cursor).page()
```

- bsonic appends `_id` to the sort, in the direction of the last sort field, so the order is
  total and no document is skipped or repeated between pages.
- A cursor holds the last document's sort values, encoded as BSON, plus a fingerprint of the
  query's sort. `after()` checks the fingerprint, decodes the values with the codecs of the sort
  fields, and turns them into a range condition. A cursor from an API client can therefore only
  move the page, never change the filter.
- The range condition follows MongoDB's sort order, not only `$gt` and `$lt`, which match values
  of the operand's BSON type alone ([comparison order][comparison-order]). Null and a missing key
  sort alike, before every number, string or date. So for an optional sort field, a page that
  ends on a value adds "or null" to the next condition when the sort is descending, and a page
  that ends on null continues with the nulls after its `_id`, then (ascending) every value:

  ```python
  # ascending by User.age, the last page ended on age 30 and id X:
  {"$or": [{"age": {"$gt": 30}}, {"age": {"$eq": 30}, "_id": {"$gt": X}}]}
  # descending by User.age, the same last document:
  {"$or": [{"age": {"$lt": 30}}, {"age": {"$eq": 30}, "_id": {"$lt": X}}, {"age": {"$eq": None}}]}
  # ascending by User.age, the last page ended on a null age and id X:
  {"$or": [{"age": {"$eq": None}, "_id": {"$gt": X}}, {"age": {"$ne": None}}]}
  ```

- `page()` and `after()` refuse, with a `TypeError` before any request, a sort on a field whose
  values may have more than one BSON type besides null (a union, `Any`) or may be arrays.
  MongoDB sorts an array by its smallest element ascending and its largest descending
  ([comparison order][comparison-order]), and no range condition on the field follows that
  order. Iteration, `first()` and `all()` sort on such fields as MongoDB does.
- Cursors are not signed. They show the sort values of the last document (an email address,
  when sorting by email). See [open question 5](#17-open-questions).
- `.skip(n)` exists for small offsets, but the server walks every skipped document.

**Batches** are the server's. A `find` returns its first batch at once: the lesser of 101
documents or 16 MiB. Each `getMore` returns up to 16 MiB ([cursors][cursors],
[`batchSize`][batch-size]). `.batch_size(n)` caps the documents per batch, which `mongos` does
not forward to the shards ([`batchSize`][batch-size]). `first()` and `limit(n)` ask for only
what they need.

**Prefetching.** While the application consumes a batch, iteration and `all()` keep the next
`getMore` in flight, so its round trip overlaps with decoding and with the loop's own work. This
is dynamoxy's `.prefetch()`, which bsonic turns on by default, one batch ahead. In DynamoDB, a
page read ahead for nothing costs read capacity; in MongoDB, a batch read ahead costs the server
some work on a cursor it holds anyway. Memory stays bounded at two batches, a loop that stops
early wastes at most one batch, and `.prefetch(0)` turns it off.

A query on an explicit `bsonic.Session`, or in a transaction, does not prefetch. A session runs
one operation at a time: the drivers' sessions specification makes sessions "designed for
sequential operations" ([driver sessions][driver-sessions]), and the Rust driver takes a session
by exclusive reference. Without this, a loop that updates each account it reads,
`async for account in Account.find(session): await account.update(...)`, would have its
`getMore` and an update in flight on one session at once. The core also runs the operations of one session one after another, so two
tasks that share a session wait for each other rather than interleave.

**Cursor lifetime.** The server closes a cursor that sits idle for 10 minutes, and a session
that sits idle for 30 ([cursors][cursors]). A consumer that takes longer per batch gets
`CursorNotFoundError`: lower the batch size, or read in pages. bsonic does not offer
`noCursorTimeout`, which leaks cursors when a client dies.

### 5.5 Partial and lazy loading

```python
cards = await User.find(client).only(User.name, User.email).all()  # partial instances
slim = await Post.find(client).exclude(Post.body, Post.comments).all()


class UserCard(bsonic.Document):  # or a pydantic BaseModel
    name: Attr[str]
    email: Attr[str]


summaries = await User.find(client, User.active == True).project(UserCard).all()  # list[UserCard]
async for raw in User.find(client).raw():  # bsonic.RawDocument: bytes, decoded on access
    ...
```

- `only()` and `exclude()` return partial instances of the model. A field that was not read
  raises `FieldNotLoadedError`, an `AttributeError`. `save()` of a partial instance writes only
  the changes to fields it read, which is safe because saves send a diff
  ([section 6.1](#61-create-put-save-and-delete)). `put()`, `create()` and `copy()` refuse a
  partial instance, since they would store defaults for what was not read.
- `project(Model)` reads only the fields of a smaller result class and returns its instances,
  unbound. It is the typed way to shape API responses. A partial pydantic instance cannot be
  serialized, because its unread fields are missing.
- `raw()` returns `bsonic.RawDocument` objects: read-only mappings over the BSON bytes, decoded
  one value at a time on access. It suits exports and proxies that pass documents through.
- `field(lazy=True)` (native models) keeps the field's raw BSON and decodes it on first access.
  It is meant for large, rarely read subdocuments, and is proposed rather than settled
  ([open question 10](#17-open-questions)).

## 6. Writes

### 6.1 Create, put, save and delete

```python
user = await User.create(client, email="bob@example.com", name="Bob")  # a new document only
user = await User(email="eve@example.com", name="Eve").create(client)  # an instance built elsewhere
await users.put(user)  # create or replace
user.name = "Robert"
await users.save(user)  # write the changes, if the version is still the one read
deleted = await users.delete(user)  # the deleted document, or None
```

| Call | MongoDB | Refused with |
| --- | --- | --- |
| `create(doc)` | `insertOne` | `DocumentAlreadyExistsError` for the `_id`, `UniqueConstraintError` for other unique indexes |
| `put(doc)` | `replaceOne` with `upsert`; a loaded instance keeps its undeclared keys | `UniqueConstraintError` |
| `save(doc)`, new instance | `create()` for versioned models, `put()` for others (dynamoxy's rule) | as those |
| `save(doc)`, loaded instance | `updateOne` filtered on `_id`, the shard key and the version read, with `$set` and `$unset` of what changed, `updated_at` and a new version | `DocumentNotFoundError` when the document is gone, `VersionConflictError` when its version changed |
| `delete(target)` | `findOneAndDelete` filtered on `_id`, the shard key and the version read | `VersionConflictError` when its version changed; returns `None` when the document is gone |

When the filter of `save()`, `update()` or `delete()` matches nothing, one read by id tells
why: the document is gone, its version changed, or `condition=` does not hold. The read
happens only on failure, so a document that another writer deleted is never reported as saved by
another writer.

Every write of an existing document takes `condition=`, which adds a filter. When the condition
does not hold, the write raises `ConditionalCheckFailedError`, with `.document` set to the stored
document.

**Saves send a diff.** `save()` of a loaded instance encodes it and compares the result with the
raw BSON of the document as read, which the instance keeps. Only the fields that differ are
sent. bsonic descends into embedded documents and dicts (`$set: {"address.city": ...}`), and
compares arrays whole. When nothing changed, `save()` sends nothing and returns.

- Why a diff: smaller writes and oplog entries; writers that change other fields do not
  overwrite each other; undeclared keys, including those inside embedded documents, are kept
  for free; and partial instances can be saved.
- Why compare encodings rather than track assignments: changes in place, such as
  `user.tags.append("x")` and `user.address.city = "Lund"`, change no attribute of the instance,
  but they change its encoding.
- Why a loaded instance whose document is gone raises `DocumentNotFoundError` instead of
  writing the document again, versioned or not: `save()` writes changes to the document that was
  read, and a deleted document stays deleted. `put()` writes it again. This differs from dynamoxy,
  whose `save()` is `put()` for unversioned models.
- Arrays are replaced whole. Concurrent edits of one array need update actions (`push`, `pull`)
  or a version.

### 6.2 Update actions

Paths build update actions. Values are encoded by the field's codec and validated by its
constraints, before any I/O:

| Python | MongoDB |
| --- | --- |
| `User.name.set("Ada")` | `$set` |
| `User.nickname.remove()` | `$unset` |
| `User.visits.increment(n)`, `.decrement(n)`, `.add(n)` on numbers | `$inc` |
| `User.score.mul(2)` | `$mul` |
| `User.best.max(v)`, `User.first_seen.min(v)` | `$max`, `$min` |
| `User.tags.append(["a", "b"])` | `$push` with `$each` |
| `User.tags.prepend(["a"])` | `$push` with `$each` and `$position: 0` |
| `User.history.push(event, slice=-100, sort=None)` | `$push` with `$each`, `$slice`, `$sort` |
| `User.roles.add({"admin"})` on set fields | `$addToSet` with `$each` |
| `User.roles.discard({"admin"})` on set fields | `$pull` with `$in` |
| `User.tags.pull("x")`, `Order.lines.pull(Line.qty == 0)` | `$pull` of a value, or of the elements matching a condition |
| `User.tags.pop_first()`, `.pop_last()` | `$pop` |
| `User.joined_at.set_on_insert(now)` | `$setOnInsert` |
| `Order.lines[0].qty.set(3)` | `$set` of `lines.0.qty` |
| `Order.lines.each().qty.increment()` | `$inc` of `lines.$[].qty` |
| `Order.lines.where(Line.sku == "x").qty.set(0)` | `$set` of `lines.$[l0].qty`, with `arrayFilters: [{"l0.sku": {"$eq": "x"}}]` |

- dynamoxy's names are kept: `set`, `remove`, `add`, `increment`, `decrement`, `append` and
  `prepend`. MongoDB's own operations add `mul`, `min`, `max`, `push`, `pull`, `pop_first`,
  `pop_last`, `each()` and `where()`. dynamoxy's `delete(set)` becomes `discard()`, since
  `delete` reads like removing the document.
- dynamoxy's `set_if_not_exists(value)` has no counterpart. MongoDB's update operators cannot
  set a single field only where it is missing; that needs a pipeline update. `set_on_insert()`
  sets a field when an upsert creates the document.
- Actions whose paths overlap are refused before any I/O, since MongoDB refuses them too.
- Updates of a model set `updated_at` and a new `version`, and re-validate the fields they set.
  `User.visits.increment(0.5)` on an `int` field raises `ValidationError`.
- Updates that compute a field from other fields (`User.total.set(User.a + User.b)`) need a
  pipeline update and are left out of the first version ([section 16](#16-left-out-on-purpose)).

### 6.3 Atomic updates of one document, and upserts

```python
user = await users.update(user, User.visits.increment(), User.tags.append(["vip"]))  # refreshed in place
user = await users.update(user_id, User.name.set("Bob"))  # by id: returns the stored result
await users.update(user, User.visits.increment(), condition=User.visits < 100)
stats = await client.model(PageStats).update(
    "home", PageStats.views.increment(), PageStats.first_view.set_on_insert(now), upsert=True
)
```

- `update()` is `findOneAndUpdate` with `returnDocument: "after"`. It is atomic, reads nothing
  first, and returns the document as stored after the write, so the instance holds the result
  even when other writers changed the document meanwhile.
- The filter is `_id`, the shard key, the version of a loaded instance of a versioned model, and
  `condition=`. When nothing matches, one read by id tells which error to raise:
  `DocumentNotFoundError`, `VersionConflictError` or `ConditionalCheckFailedError`. The extra
  read happens only on failure.
- `upsert=True` must create a complete document. Fields that the actions leave alone get their
  defaults through `$setOnInsert`, as do `created_at` and the version. A required field without a
  default must be set by an action, or bsonic raises `ValueError` before any I/O, as dynamoxy
  does.
- MongoDB's `findOneAndUpdate` copies the document to a side collection on every replica set
  member so that it can be retried, and recommends `updateOne` where the result is not needed
  ([`findOneAndUpdate`][find-one-and-update]). `update(..., returning=False)` sends `updateOne`,
  which is a retryable write too, and returns `None`; an instance is then not refreshed. Hot
  counters use it.

### 6.4 Writes by filter

```python
job = await jobs.find_one_and_update(
    Job.status == "queued", Job.status.set("running"), sort=Job.queued_at
)  # claims the oldest queued job atomically
gone = await jobs.find_one_and_delete(Job.status == "done", sort=Job.finished_at)
result = await users.update_many(User.last_seen < cutoff, User.active.set(False))  # .matched, .modified
removed = await users.delete_many(User.active == False)  # a count
```

- Writes by filter run no instance hooks, as dynamoxy's writes by key run none.
- `update_many()` and `delete_many()` are not retryable writes ([retryable writes][retryable-writes]).
  After a lost answer, bsonic does not repeat them, and raises `WriteOutcomeUnknownError`.

### 6.5 Instances write themselves

As in dynamoxy ([dynamoxy ADR 0011][dynamoxy-adr-0011]):

```python
user = await users.get_or_raise(user_id)
user.name = "Robert"
await user.save()  # users.save(user)
await user.increment(User.visits)  # users.update(user, User.visits.increment())
await user.add(User.roles, "admin")  # a set element, a list element, or a number
await user.update(User.tags.pull("old"))
await user.refresh()
await user.delete()
```

Instances that no repository read or wrote (new ones, `from_document()`, `copy()`, unpickled
ones) are unbound. Their methods raise `RuntimeError` before any I/O and name the call to use
instead.

### 6.6 Batches

```python
await users.batch_create(new_users)  # insertMany, unordered
await users.batch_put(users_to_replace)  # replaceOne upserts
await users.batch_delete([user, other_id])

async with client.batch_writer() as batch:  # several kinds of write, several collections
    batch.create(order)
    batch.update(account, Account.balance.increment(-order.total))
    batch.delete(cart)
```

- Batches are unordered by default: MongoDB may run their writes in any order, and goes on
  after an error ([`bulkWrite` command][bulk-write-command]). `ordered=True` stops at the first
  error.
- bsonic splits a batch at MongoDB's limit of 100,000 writes per request ([limits][limits]) and
  at the message size. On 8.0, a batch writer sends one `bulkWrite` command across collections
  ([`bulkWrite` command][bulk-write-command]); on 7.0, one request per collection.
- A failed write does not fail the batch silently: `BatchWriteError.failed` lists each failed
  write with its specific error (`UniqueConstraintError`, ...), and `.result` counts what was
  done. The writes that succeeded bind their instances and run their `after_*` hooks. This is
  dynamoxy's `UnprocessedItemsError`, renamed because MongoDB reports an error for each failed
  write rather than leaving items unprocessed.
- Batches are not atomic; transactions are.

## 7. Transactions and sessions

Transactions need a replica set or a sharded cluster ([transactions][transactions]). On a
standalone server, bsonic raises `UnsupportedTopologyError` before sending anything. A
transaction that fails with MongoDB's `TransientTransactionError` label can be retried as a
whole; a commit labelled `UnknownTransactionCommitResult` can be committed again
([drivers API][transactions-drivers]). bsonic offers two forms, and both retry:

```python
# 1. dynamoxy's form: the block registers writes and checks, and bsonic runs them in one
#    transaction when the block ends.
async with client.transaction() as tx:
    tx.create(order)
    tx.update(account, Account.balance.increment(-order.total), condition=Account.balance >= order.total)
    tx.check(Inventory, sku_id, Inventory.stock > 0)
    tx.delete(cart)


# 2. Interactive: reads see the transaction's snapshot and its own writes.
async def transfer(
    session: bsonic.Session, source_id: bsonic.ObjectId, target_id: bsonic.ObjectId, amount: Decimal
) -> None:
    source = await Account.get(session, source_id)  # read in the transaction
    if source is None or source.balance < amount:
        raise InsufficientFunds(source_id)
    await source.update(Account.balance.increment(-amount))
    await session.model(Account).update(target_id, Account.balance.increment(amount))


await client.run_transaction(transfer, source_id, target_id, amount)
```

- **The first form retries without running your code again.** The block only registers
  operations, which are validated, hooked and planned once. On a transient error, bsonic runs the
  recorded operations again, so code with side effects never runs twice. A failed check or
  condition aborts the transaction and raises `TransactionCanceledError`, whose
  `.cancellation_reasons` explain each operation, as in dynamoxy.
- **The second form runs the function again** on a transient error, as MongoDB's callback API
  does, so the function must not have effects outside the database. It receives a
  `bsonic.Session` in the transaction, which is accepted wherever a client is. Instances it reads
  are bound to the transaction until it ends, and to the client afterwards.
- **Retries are bounded by time.** As in the drivers' `with_transaction`, retries stop 120
  seconds after the first attempt ([PyMongo][pymongo-with-transaction]). That is the default of
  `client.transaction(timeout=...)` and `run_transaction(..., timeout=...)`. When retries run out,
  the error is `TransactionConflictError`, which is `.retryable`.
- **Concerns are set per transaction.** Operations in a transaction use the transaction's read
  concern, write concern and read preference, and MongoDB refuses a write concern on an
  operation inside one ([transactions][transactions]). bsonic raises `ValueError` before sending
  such an operation. Transactions default to read concern `"snapshot"` and the client's write
  concern: snapshot reads are what an interactive transaction expects, and they keep their
  guarantees when the commit has write concern `"majority"`, MongoDB's default
  ([read concern][read-concern], [write concern][write-concern]).
- **Limits worth knowing** ([production considerations][transactions-production]): a transaction
  must finish within one minute by default. It waits only 5 ms for a lock, so contended documents
  cause conflicts, which are retried. A transaction too large for the cache raises
  `TransactionTooLargeForCache`, which is not retried ([drivers API][transactions-drivers]).
  Reads in a transaction must use read preference `primary`, and a cross-shard write transaction
  cannot create a collection ([transactions][transactions]). Run `ensure_indexes()` first.

**Sessions** give causal consistency outside transactions:

```python
async with client.session() as session:  # causally consistent by default
    await User.create(session, email="a@example.com", name="Ada")
    secondary = bsonic.ReadPreference.secondary()
    user = await User.find(session, User.email == "a@example.com").read_preference(secondary).first()
```

From 8.0, a `w: "majority"` write is acknowledged before the secondaries apply it, so a read from
a secondary right after the write needs a causally consistent session to see it
([write concern][write-concern]). `read_concern="snapshot"` also works outside transactions, on
`find`, `aggregate`, and `distinct` of unsharded collections ([read concern][read-concern]).

## 8. Change streams

```python
class Order(bsonic.Model, collection="orders", change_stream_images=True):  # pre- and post-images
    ...


async for change in client.model(Order).watch(
    operations=("insert", "update", "replace", "delete"), full_document="when_available"
):
    match change.operation_type:
        case "insert" | "replace":
            await index(change.new)  # Order
        case "update":
            if change.update.touches(Order.status):  # a typed path
                await notify(change.new)
        case "delete":
            await unindex(change.id)
    await checkpoints.store(change.resume_token)  # at-least-once: store after the effect
```

- Change streams need a replica set or a sharded cluster ([change streams][change-streams]). On a
  standalone server, `watch()` raises `UnsupportedTopologyError`.
- `Change[M]` has `operation_type`, `id` (from `documentKey`, typed as the model's id), `key`
  (the whole `documentKey`, with the shard key on sharded collections), `new`, `old`, `update`,
  `resume_token`, `cluster_time`, `wall_time` and `namespace`. This is dynamoxy's `Change`, with
  MongoDB's operation types (`insert`, `update`, `replace`, `delete`) in place of DynamoDB's event
  names. MongoDB may report an update as a `replace` ([change events][change-events]), so
  handlers of updates also take replaces.
- `change.new` is the post-image or the looked-up document. `full_document=` takes
  `"update_lookup"`, `"when_available"` or `"required"` ([`watch()`][watch]). The last two read
  post-images, which exist only on a collection with `change_stream_images=True`. When an
  update's post-image is missing, `"when_available"` gives `change.new` as `None`, and
  `"required"` makes MongoDB fail the stream, which `watch()` raises as a `ServerError` with
  MongoDB's code. `"update_lookup"` needs no images: it reads the most recent majority-committed
  version of the document, not the one the update left. `full_document_before_change=` takes
  `"when_available"` or `"required"` with the same meanings for pre-images, which `change.old`
  holds. `change_stream_images=True` on the model makes `ensure_indexes()` set
  `changeStreamPreAndPostImages` on the collection ([change streams][change-streams]). Images
  decode into instances bound to the repository, and polymorphic models decode by entity.
- `change.update` holds `updatedFields` decoded with the fields' codecs where the paths are
  declared, `removedFields` and `truncatedArrays` ([update events][change-events-update]).
  `touches(path)` tells whether the update changed a path or anything inside it.
- **Resuming:** `watch(resume_after=token)`, `start_after=token` (which also works after an
  invalidation) or `start_at=timestamp`. A token is usable while the oplog still holds its event
  ([change streams][change-streams]). Resumable errors, such as an election, are resumed
  automatically. `ResumeToken` converts to and from text for storage.
- **Large events:** bsonic adds `$changeStreamSplitLargeEvent` on servers that support it (7.0
  and later), and joins the fragments of an event over 16 MiB into one change
  ([`$changeStreamSplitLargeEvent`][split-large-event]).
- **Ends and failures:** dropping or renaming the collection invalidates the stream, and `watch()`
  then raises `ChangeStreamInvalidatedError`, which carries a token for `start_after`. A change
  whose image does not decode raises `ChangeDecodeError` with `.resume_token`, so a consumer can
  record it and go on after it, as dynamoxy's `StreamRecordError` lets a Lambda function do.
- `client.watch(Order, Payment)` watches several models' collections in one stream and yields
  `Change[Order | Payment]`. `raw_pipeline=[...]` adds stages, `$match` included.

## 9. Aggregation

A builder covers the common stages with typed paths. Raw pipelines cover the rest. Both decode
into a typed result model:

```python
class CityStats(bsonic.Document):
    city: Attr[str] = field(stored_name="_id")
    users: Attr[int]
    average_age: Attr[float | None]


top = await (
    client.model(User)
    .aggregate()
    .match(User.active == True)
    .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
    .sort(bsonic.desc("users"))
    .limit(10)
    .into(CityStats)
    .all()
)  # list[CityStats]

nearest = await (
    client.model(Place)
    .aggregate(bsonic.raw_pipeline([{"$geoNear": {...}}, {"$limit": 5}]))
    .into(PlaceDistance)
    .all()
)
```

- The builder's first version has `match`, `sort`, `skip`, `limit`, `project(Model)`,
  `unwind(path)`, `group(by, **accumulators)` and `lookup(Model, local=..., foreign=..., into=...)`,
  with the accumulators `count`, `sum`, `avg`, `min`, `max`, `first`, `last`, `push` and
  `add_to_set`. `.stage(bsonic.raw_pipeline([...]))` appends raw stages to a builder.
- Every constant that the builder puts in an expression is wrapped in `$literal`
  ([section 4.2](#42-values-stay-values)).
- `.into(Model)` decodes each result with the model's plan. When the last stage is a `group` or a
  `project`, bsonic checks before sending that it produces every required field of the model.
  Without `.into()`, results are dicts.
- Options: `allow_disk_use`, `batch_size`, `hint`, `collation`, `timeout`, read preference and
  read concern. Iteration, `first()` and `all()` work as for queries.
- Atlas Search and Vector Search stages (`$search`, `$vectorSearch`) go through raw pipelines.

## 10. Read preference, read concern and write concern

Each can be set on the client, on the model, on a repository and on a call. The narrowest one
wins:

```python
client = bsonic.Client(
    url,
    read_preference=bsonic.ReadPreference.primary_preferred(),
    write_concern=bsonic.WriteConcern(w="majority"),
)


class AuditEntry(bsonic.Model, collection="audit", write_concern=bsonic.WriteConcern(w="majority", j=True)):
    ...


reports = client.model(Report).with_options(
    read_preference=bsonic.ReadPreference.secondary(max_staleness=timedelta(seconds=120), tags=[{"region": "eu"}])
)
fresh = await Report.find(client).read_concern("majority").all()
await users.update(user, User.visits.increment(), write_concern=bsonic.WriteConcern(w=1))
```

- The read preference modes are MongoDB's five ([read preference][read-preference]).
  `max_staleness` must be at least 90 seconds ([max staleness][max-staleness]), and with
  `primary` neither it nor tags may be given: both are checked when the preference is built.
  Hedged reads are not offered: MongoDB deprecated them in 8.0 and removed them in 8.1
  ([hedged reads][hedged-reads]).
- The read concern levels are `"local"`, `"available"`, `"majority"`, `"linearizable"` and
  `"snapshot"` ([read concern][read-concern]). Causally consistent sessions support only
  `"local"`, `"majority"` and `"snapshot"`, and bsonic refuses the others in them before
  sending anything.
- `bsonic.WriteConcern(w=..., j=..., timeout=...)`. Without one, MongoDB's default applies:
  `w: "majority"`, or `w: 1` in some deployments with arbiters
  ([write concern][write-concern]). bsonic does not override it.
- A write that missed its write concern raises `WriteConcernError`. The write may have been
  applied: MongoDB does not undo it when `wtimeout` expires ([write concern][write-concern]).
- In a transaction, only the transaction's settings apply ([section 7](#7-transactions-and-sessions)).

## 11. Errors

Every error derives from `bsonic.BsonicError` and has `.retryable`. Errors from the server keep
`.code`, `.code_name` and `.labels`. Messages name models, fields, indexes and collections, never
ids or values: those may be personal data, and messages end up in logs. The errors carry them as
attributes (`.id`, `.document`, `.value`, `FieldError.value`), as dynamoxy's do.

```text
BsonicError
├── ConfigurationError
│   └── UnsupportedTopologyError          transactions or change streams on a standalone server
├── ValidationError                       .errors: tuple[FieldError, ...]
│   ├── DocumentTooLargeError             over MongoDB's 16 MiB
│   └── DocumentDecodeError               .model, .id, .errors
│       └── ChangeDecodeError             .resume_token
├── DocumentNotFoundError                 .model, .id
├── ServerError                           .code, .code_name, .labels, .message
│   ├── ConditionalCheckFailedError       .document
│   │   ├── DocumentAlreadyExistsError
│   │   ├── VersionConflictError          .expected_version
│   │   └── UniqueConstraintError         .field, .fields, .index, .value
│   ├── TransactionCanceledError          .cancellation_reasons, .errors
│   ├── TransactionConflictError          retryable; transient after every retry
│   ├── WriteConcernError                 .details
│   ├── IndexConflictError                .index
│   ├── CursorNotFoundError, ExecutionTimeoutError
│   └── AuthenticationError, AuthorizationError
├── BatchWriteError                       .failed, .result
├── ChangeStreamInvalidatedError          .resume_token
├── TransportError                        network failures, server selection and timeouts
│   └── WriteOutcomeUnknownError          .document
└── ShutdownError
```

The specific errors keep dynamoxy's hierarchy: catching `ConditionalCheckFailedError` catches
every refused write. Messages say what to change:

```text
UniqueConstraintError: Member.email is taken (unique index email_1; the value is in .value)
VersionConflictError: User was saved by another writer since this instance was read; refresh() it, re-apply the change and save again
UnsupportedTopologyError: transactions need a replica set or a sharded cluster, and this client is connected to a standalone server; for development, run a single-node replica set (mongod --replSet rs0, then rs.initiate())
ValueError: Account.balance cannot take a write concern inside a transaction; set it on client.transaction(write_concern=...)
```

**Retries.** On replica sets and sharded clusters, single-document writes are retryable writes:
retried once after a network error or an election, and applied once
([retryable writes][retryable-writes]). With a client timeout (`timeout=`), MongoDB's drivers may
retry until it expires, and bsonic does the same. Reads are retried likewise. On a standalone
server, and for `update_many()` and `delete_many()`, a write whose answer was lost is not sent
again: it raises `WriteOutcomeUnknownError`. dynamoxy needs a stored write id (`_wid`) to settle
such outcomes ([dynamoxy ADR 0016][dynamoxy-adr-0016]). bsonic needs none, because MongoDB's
retryable writes settle them on the server.

## 12. Events and observability

This is dynamoxy's design with MongoDB's subjects:

- **Events** are logged to `bsonic.*` loggers, and hooks subscribe with `client.on("kind.*")`.
  Kinds that keep dynamoxy's names: `request.retry`, `request.slow`, `request.gave_up`,
  `operation.failed`, `hook.failed` and `events.dropped`. Kinds that MongoDB adds:
  `topology.changed` (a new primary, a server lost), `pool.cleared`, `transaction.retry`,
  `changes.resumed` and `index.built`. An event that nothing logs or hooks costs one check.
- **OpenTelemetry**, when an SDK is configured (`bsonic[otel]`), turns every command into a
  `CLIENT` span named like `find users`, with the database semantic conventions
  (`db.system.name=mongodb`, `db.namespace`, `db.collection.name`, `db.operation.name`), and
  records the operation duration and the documents returned.
  `Telemetry(record_queries=True)` adds the query's shape with every value replaced by `?`.
- **On demand:** `with bsonic.collect() as usage:` counts calls, documents, bytes, retries and
  time in a block, for request logs. `client.metrics()` holds the counters since the client
  started.
- **Middleware:** `client.use(middleware)` wraps every operation with its model, collection and
  operation name, for example for tenant checks.
- Documents, filters and update values are never logged, traced or put in events.

## 13. Testing

```python
@pytest.fixture
async def client():
    async with bsonic.testing.memory_client(models=(User, Order)) as client:  # indexes created
        yield client


async def test_signup(client: bsonic.Client) -> None:
    await User.create(client, email="a@example.com", name="Ada")
    with pytest.raises(bsonic.UniqueConstraintError):
        await User.create(client, email="A@example.com", name="Bob")
```

- `bsonic.testing.memory_client()` is an in-memory MongoDB in the Rust core. It implements what
  bsonic sends: the query and update operators of sections 4 and 6, unique, partial and TTL
  indexes, transactions with snapshot isolation, change streams, and the aggregation stages of
  the builder. Raw filters and pipelines work where they use those operators. Anything else
  raises `NotImplementedError` naming the operator, never a wrong answer
  ([open question 8](#17-open-questions)).
- `memory_client(topology="standalone" | "replica_set" | "sharded")` makes it refuse what that
  topology refuses (transactions and change streams on a standalone server, unique indexes
  without the shard key prefix when sharded). The default is `"replica_set"`.
- **Faults:** `testing.inject_fault(client, command="insert", error="NotWritablePrimary", times=2)`,
  plus `latency=`, `lose_response=True` (the write is applied, then its answer is lost) and
  `transient_transaction=True`. On a real server started with test commands enabled, the same
  helper injects errors, closed connections and latency through MongoDB's `failCommand` fail
  point, so those tests run unchanged against both. Lost answers are simulated in memory only.
- `testing.purge_expired(client)` deletes what a TTL index would, at once.
  `testing.capture_events(client, "request.*")` collects events in a block. Clients that share a
  `bsonic.MemoryStore` share data, and `store.clear()` empties the collections but keeps the
  indexes.
- **Parity:** bsonic's own tests run against the in-memory backend and against real MongoDB 7.0
  and 8.0 (standalone, replica set and sharded cluster). A difference is a bug in the in-memory
  backend.

## 14. Collections and indexes

```python
report = await client.ensure_indexes(User, Order)  # creates missing collections and indexes
report.created  # indexes it built
report.undeclared  # indexes on the collection that no model declares: left alone
plan = await client.plan_indexes(User, Order)  # the same comparison, without changing anything
```

- `ensure_indexes()` creates missing collections, with the model's options (default collation,
  pre- and post-images), and missing indexes. It drops nothing. It compares indexes by name, key
  and options. An index that exists with other options raises `IndexConflictError` before
  anything is changed, naming the index and the option. The exceptions are the options MongoDB
  changes in place (`expireAfterSeconds` and `hidden`, through `collMod`), which `ensure_indexes`
  applies when given `modify=True`.
- MongoDB builds an index while reads and writes go on, locking the collection only briefly at
  the start and the end. On a replica set, the build commits when every data-bearing voting member
  has built it (the default `commitQuorum`), so a voting member that is down can make a build
  hang ([index builds][index-builds]). `createIndexes` returns when the build is done.
- **Run it as a deployment step, not when the application starts**: on a large collection the
  build takes time, and every instance of an application would wait for it.
  `python -m bsonic ensure-indexes app.models` (with `--plan` for a dry run) does that.

How index changes roll out:

| Change | Steps |
| --- | --- |
| Add an index | Declare it, run `ensure-indexes`, then deploy the code that relies on it. |
| Remove an index | Hide it (`hidden=True`, which MongoDB applies in place), watch for slow queries, then drop it with `client.drop_index(User, name)` and remove the declaration. A hidden index is still maintained and still enforces uniqueness ([hidden indexes][hidden-indexes]). |
| Change an index's keys or options | Declare the new index under another name, build it, deploy, then remove the old one as above. |
| Make an existing field unique | MongoDB cannot build a unique index over duplicates ([unique indexes][unique-indexes]). `client.prepare_unique(User.email)` runs `collMod` with `prepareUnique`, so new duplicates are refused, then reports the documents that still collide (a `dryRun` conversion). After the data is fixed, `ensure-indexes --modify` converts the index ([convert to unique][convert-to-unique]). |
| Change a TTL | Change `expire_after`, then `ensure-indexes --modify`, which runs `collMod` ([TTL indexes][ttl-indexes]). Shortening it can make many documents expire at once. |
| Unique index on a sharded collection | Check for duplicates first: the build can succeed on some shards and fail on others. If it does, drop the index from `mongos` ([index builds][index-builds]). |

## 15. Performance

A round trip costs every client the same. What a library adds is CPU time per document, spent
holding the GIL. Existing ODMs lose there when they read many documents: the driver builds a
dict per document, and the ODM then validates the dict into an instance, field by field, in
Python. bsonic does that work once, in Rust, from the bytes the server sent.

**Where decoding happens:**

```text
 MongoDB ──OP_MSG──▶ core (Rust, no GIL)      a find or getMore reply stays one buffer of raw
                     ▲  next getMore in flight BSON documents; no document tree, no dicts
                     │
          binding (Rust, on the loop's thread) one call per batch: walks each document with the
                                               model's DecodePlan and builds the instances
                     │
          Python                               receives a list of instances; after_load hooks
                                               run only for models that declare them
```

1. **Batches stay bytes until they become instances.** The core asks the official MongoDB Rust
   driver ([open question 1](#17-open-questions)) for raw documents, and does not parse them
   into an intermediate document type.
2. **Each model plans its decoding once**, when its class is created (or when its forward
   references resolve). Python builds the `ModelSchema`, as dynamoxy does, and compiles it into a
   `DecodePlan` held in Rust. For each field, the plan holds its stored key as bytes, its interned
   Python name, its kind (`str`, `int`, `float`, `Decimal`, `bool`, `bytes`, `datetime`,
   `date`, `UUID`, `ObjectId`, an enum with its value-to-member table, a literal, a list, set or
   dict with an element plan, an embedded document with its own plan, an optional, a union by
   BSON type, `Any`), and how a missing key reads (a shared immutable default, a factory, `None`,
   or an error). Types that Rust does not know (a custom codec, pydantic's `HttpUrl`) are a
   Python step: a callable prepared once and called for that field's values only.
3. **The walk:** for each document, Rust reads the elements in stored order. Documents that
   bsonic wrote store their fields in declaration order, so the next expected field is checked
   first, with one comparison of bytes, before a lookup in the plan's table. A value is converted
   straight from its bytes to the Python object (`datetime` through the C API, with a cached UTC
   `tzinfo`). Undeclared keys are skipped. Missing fields take the plan's default without a call.
4. **Instances without constructors.** For a native model, Rust allocates the instance, builds
   its `__dict__` with the field values and the persistence state, and installs it: no
   `__init__`, no descriptor `__set__`, no validation. The values have the declared types by
   construction. For a pydantic model, Rust sets `__dict__`, `__pydantic_fields_set__`,
   `__pydantic_extra__` and `__pydantic_private__` as `model_construct()` does, without a Python
   call per document. `validate_reads=True` adds one call to pydantic's validator (pydantic-core,
   also Rust) per document.
5. **The loop stays responsive.** A batch is converted on the event loop's thread, which holds
   the GIL anyway, in steps bounded by a time budget. Between steps, other tasks run, as in
   dynamoxy's asyncio bridge ([dynamoxy ADR 0010][dynamoxy-adr-0010]), whose budget is set to
   1 ms; bsonic's budget is set once the benchmark measures what a step costs. Outside sessions,
   the next `getMore` is already in flight ([section 5.4](#54-pages-batches-and-prefetching)).
6. **Writes in reverse.** An encode plan writes BSON straight from the instance's `__dict__`.
   Validation already happened on assignment (native models) or in pydantic, and model
   validators run once before the write. `save()` compares the encoding with the stored bytes in
   Rust ([section 6.1](#61-create-put-save-and-delete)).
7. **What instances cost in memory:** each loaded instance keeps a copy of its document's raw
   bytes for `save()`'s diff and for its undeclared keys, about the size of the document. Reads
   that never write back can use `project()` or `raw()`.

Why Rust plans rather than dynamoxy's generated Python decoder: at thousands of documents, the
cost is the per-field Python work itself (dictionary lookups, calls, checks), and generating
better Python still pays it. With a plan in Rust, what is left per document is allocating the
objects that Python needs anyway.

**Partial and lazy reads** cut decoding where documents are larger than what a request needs:
`only()`, `exclude()`, `project()` and `raw()` ([section 5.5](#55-partial-and-lazy-loading)).

**Measuring.** `scripts/benchmark.py` will compare bsonic with PyMongo's async client
(`AsyncMongoClient`) on the same server. It measures CPU per call and per document, for `get`
of one document, `find` of 100 and of 10,000 documents of a 10-field model with an embedded
document, `insert` of one, and a batch insert of 1,000. Each is measured as native models,
pydantic models, PyMongo's dicts, and pydantic's `model_validate()` of those dicts. These are
targets, not results: building instances should cost no more CPU than PyMongo spends building
dicts of the same documents, and pydantic models read without `validate_reads` should cost a
fraction of `model_validate()`. Performance claims in docs and pull requests come from this
benchmark, with how it was run.

## 16. Left out on purpose

| Left out | Why |
| --- | --- |
| A synchronous API | bsonic is async, like dynamoxy. Wrapping each call in an event loop would cost the speed that is the point. |
| A client held by the model class, or taken from a context variable | Models hold no client ([dynamoxy ADR 0017][dynamoxy-adr-0017] keeps the door open for an explicit scope later). |
| References between documents that load themselves | Hidden queries, N+1 reads and unclear consistency. `lookup()` in aggregations, or a second query, says what it reads. |
| Updates that read other fields (`set(User.a + User.b)`), and `set_if_not_exists()` | They need pipeline updates, whose expressions need `$literal` everywhere ([section 4.2](#42-values-stay-values)). `raw_update([...])` covers them until a typed form is designed. |
| Typed conditions on full documents in change streams | A `$match` on looked-up documents can lose its resume token while documents are deleted quickly ([change streams][change-streams]). Filter by operation type, or use `raw_pipeline`. |
| GridFS, time series and capped collections, views | Other access patterns. The dict-level API reaches them. |
| Client-side field-level and Queryable Encryption | A large, separate design. |
| `$jsonSchema` validators generated from models | bsonic validates its writes already. Generating a validator for other writers is a later feature. |
| Server-side JavaScript (`$where`, `$function`, `$accumulator`, map-reduce) | Never emitted. Map-reduce is deprecated since 5.0 ([server-side JavaScript][server-js]). |
| `noCursorTimeout`, hedged reads | `noCursorTimeout` leaks cursors when a client dies; hedged reads were removed in 8.1 ([hedged reads][hedged-reads]). |
| MongoDB before 7.0 | bsonic is built and tested against 7.0 and 8.0, on every topology. |
| A migration framework | `after_load` hooks and background rewrites (`save()` of each document) cover schema changes, as in dynamoxy. |

## 17. Open questions

Each has a recommendation, which this document assumes until someone decides otherwise.

1. **Transport: the official MongoDB Rust driver, or bsonic's own implementation of the wire
   protocol?** The driver brings server discovery, authentication (SCRAM, X.509, OIDC, AWS),
   TLS, compression, retryable reads and writes, sessions and transactions, all large and
   security-sensitive specifications. **Recommendation:** the driver, reading raw documents.
   Revisit only if the benchmark shows that its cursor path costs more than decoding does.
2. **Static typing of nested paths.** Python's type system cannot turn `Address`'s attributes
   into paths, so `User.address.city` is `Path[Any]` for type checkers, and checked at runtime.
   The alternatives are a mypy plugin, which pyright and pyrefly would not run, or a verbose form
   such as `User.address / Address.city`. **Recommendation:** the runtime check, with typed
   top-level paths, and no plugin. Add the verbose form only if users ask for it.
3. **Validation of pydantic models on reads.** **Recommendation:** off by default, since the
   documents were validated when written and decoding is exact. Offer `validate_reads=True`
   for collections that other services write.
4. **`save()` of an unchanged instance sends nothing.** It skips the version check and leaves
   `updated_at` alone. **Recommendation:** keep it. A save that should prove the version is
   current uses `update(instance)` with no actions, which checks the version and returns the
   document.
5. **Signing page cursors.** **Recommendation:** unsigned by default, as in dynamoxy: a cursor
   can only move a page ([section 5.4](#54-pages-batches-and-prefetching)). Add
   `Client(cursor_key=...)` to sign and encrypt them when an application sorts on values it
   must not show.
6. **The scope of the aggregation builder.** **Recommendation:** the first version as in
   [section 9](#9-aggregation), with raw stages for the rest. A typed expression language (for
   `$project` computations, `$expr` and pipeline updates) is its own design, later.
7. **Mutable shard key values.** **Recommendation:** immutable at first. Later, a
   `move_shard_key()` that runs the update in a retryable write with the full old shard key in
   the filter, as MongoDB requires ([change a shard key value][shard-key-value]).
8. **The scope of the in-memory backend.** All of MongoDB's query language is large.
   **Recommendation:** what bsonic emits, held to parity by tests against real MongoDB, with
   `NotImplementedError` naming anything else. Grow it as the builder grows.
9. **`all()` or `to_list()`.** PyMongo's async cursors have `to_list()`; dynamoxy has `all()`.
   **Recommendation:** `all()`, for dynamoxy users, without an alias.
10. **Lazy fields in the first version.** `field(lazy=True)` needs a native descriptor, so it
    cannot work for pydantic models, and it complicates the diff. **Recommendation:** leave it
    out until the benchmark shows large, rarely read fields dominating reads that projections do
    not fix.
11. **Default read concern of transactions.** **Recommendation:** `"snapshot"`, as
    [section 7](#7-transactions-and-sessions) explains, rather than inheriting the client's
    (usually `"local"`).

## 18. Names: dynamoxy and bsonic

| dynamoxy | bsonic | Why |
| --- | --- | --- |
| `Model`, `Document`, `PydanticModel`, `Attr`, `field()` | the same | |
| `table=` | `collection=` | MongoDB's word |
| `partition_key()`, `sort_key()` | `id_field()` (`_id`), `ShardKey(...)` | MongoDB's primary key is `_id`; the shard key decides placement, not identity |
| `attribute_name=`, `AttributeName` | `stored_name=`, `StoredName` | MongoDB calls them field names, and "field" already means the Python side |
| `GlobalIndex`, `LocalIndex`, `Projection` | `Index`, `TextIndex`, `GeoIndex` | MongoDB's indexes belong to one collection and are updated with each write |
| `unique=True` with guard items | `unique=True` with a unique index | MongoDB enforces it ([section 3.10](#310-unique-fields)) |
| `entity=`, `type_attribute=` | the same, for subclasses | Polymorphic reads ([section 3.13](#313-polymorphic-models)) |
| `datetime_format=` | none | BSON has a date type |
| `write_ids=`, `_wid` | none | Retryable writes ([section 11](#11-errors)) |
| `query()`, `scan()` | `find()` | No partitions to choose between |
| `.where()` (sort key condition) | `filter()` | One kind of condition |
| `.descending()` | `.sort(path.desc())` | Any field sorts |
| `page_size()`, `page()`, `after()`, `prefetch()`, `first()`, `one()`, `all()`, `count()` | the same | |
| — | `batch_size()` | Server cursor batches, apart from pages |
| `project(..., as_model=True)` | `only()`, `exclude()`, `project(Model)` | Typed results |
| `consistent=True` | `read_concern=`, sessions | MongoDB's consistency controls |
| `to_item()`, `from_item()` | `to_document()`, `from_document()` | MongoDB's word |
| `ItemNotFoundError`, `ItemAlreadyExistsError`, `ItemDecodeError`, `ItemTooLargeError` | `Document...Error` | MongoDB's word |
| `VersionConflictError`, `UniqueConstraintError`, `ConditionalCheckFailedError`, `TransactionCanceledError`, `WriteOutcomeUnknownError` | the same | |
| `UnprocessedItemsError` | `BatchWriteError` | MongoDB reports errors per write |
| `set_if_not_exists()`, `delete(set)` | `set_on_insert()`, `discard()` | MongoDB's operations ([section 6.2](#62-update-actions)) |
| `client.table(name)` | `client.collection(name)` | MongoDB's word |
| `client.collection(A, B)` | polymorphic base models | [Section 3.13](#313-polymorphic-models) |
| `ensure_tables()` | `ensure_indexes()` | MongoDB creates collections on first write; the indexes are the work |
| `streams.changes(event, ...)` | `repository.watch()`, `client.watch(...)` | A change stream is a live cursor, not a Lambda event |
| `testing.memory_client()`, `inject_fault()`, `purge_expired()`, `capture_events()` | the same | |

## 19. References

MongoDB's manual for 8.0, unless a link says otherwise. dynamoxy's decisions are linked where
bsonic follows or departs from them.

[dynamoxy]: https://github.com/kalaspuff/dynamoxy
[dynamoxy-adr-0005]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0005-unique-constraints-guard-items.md
[dynamoxy-adr-0006]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0006-attr-descriptors-dataclass-transform.md
[dynamoxy-adr-0007]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0007-repositories-over-active-record.md
[dynamoxy-adr-0010]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0010-asyncio-bridge.md
[dynamoxy-adr-0011]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0011-instances-remember-their-repository.md
[dynamoxy-adr-0014]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0014-writes-keep-undeclared-attributes.md
[dynamoxy-adr-0015]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0015-stored-values-decode-exactly.md
[dynamoxy-adr-0016]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0016-writes-store-a-write-id.md
[dynamoxy-adr-0017]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0017-models-create-items-with-an-explicit-client.md
[dynamoxy-adr-0018]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0018-models-read-items-with-an-explicit-client.md
[dynamoxy-adr-0019]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0019-missing-attributes-read-as-none-or-empty-sets.md
[dynamoxy-adr-0020]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0020-documents-keep-undeclared-keys.md
[dynamoxy-adr-0022]: https://github.com/kalaspuff/dynamoxy/blob/main/docs/adr/0022-versions-are-random-tokens.md
[batch-size]: https://www.mongodb.com/docs/v8.0/reference/method/cursor.batchSize/
[bson-types]: https://www.mongodb.com/docs/v8.0/reference/bson-types/
[bulk-write-command]: https://www.mongodb.com/docs/v8.0/reference/command/bulkwrite/
[case-insensitive]: https://www.mongodb.com/docs/v8.0/core/index-case-insensitive/
[change-events]: https://www.mongodb.com/docs/v8.0/reference/change-events/
[change-events-update]: https://www.mongodb.com/docs/v8.0/reference/change-events/update/
[change-streams]: https://www.mongodb.com/docs/v8.0/changeStreams/
[comparison-order]: https://www.mongodb.com/docs/v8.0/reference/bson-type-comparison-order/
[convert-to-unique]: https://www.mongodb.com/docs/v8.0/core/index-unique/convert-to-unique/
[cursors]: https://www.mongodb.com/docs/v8.0/core/cursors/
[dot-dollar]: https://www.mongodb.com/docs/v8.0/core/dot-dollar-considerations/
[driver-sessions]: https://github.com/mongodb/specifications/blob/master/source/sessions/driver-sessions.md
[eq]: https://www.mongodb.com/docs/v8.0/reference/operator/query/eq/
[estimated-count]: https://www.mongodb.com/docs/v8.0/reference/method/db.collection.estimatedDocumentCount/
[find-one-and-update]: https://www.mongodb.com/docs/v8.0/reference/method/db.collection.findOneAndUpdate/
[geo-2dsphere]: https://www.mongodb.com/docs/v8.0/core/indexes/index-types/geospatial/2dsphere/
[hedged-reads]: https://www.mongodb.com/docs/v8.0/core/read-preference-hedge-option/
[hidden-indexes]: https://www.mongodb.com/docs/v8.0/core/index-hidden/
[index-builds]: https://www.mongodb.com/docs/v8.0/core/index-creation/
[limits]: https://www.mongodb.com/docs/v8.0/reference/limits/
[literal]: https://www.mongodb.com/docs/v8.0/reference/operator/aggregation/literal/
[maintain-uniqueness]: https://www.mongodb.com/docs/v8.0/tutorial/maintain-uniqueness-in-sharded-clusters/
[max-staleness]: https://www.mongodb.com/docs/v8.0/core/read-preference-staleness/
[partial-indexes]: https://www.mongodb.com/docs/v8.0/core/index-partial/
[pymongo-with-transaction]: https://pymongo.readthedocs.io/en/4.16.0/api/pymongo/client_session.html
[read-concern]: https://www.mongodb.com/docs/v8.0/reference/read-concern/
[read-preference]: https://www.mongodb.com/docs/v8.0/core/read-preference/
[regex]: https://www.mongodb.com/docs/v8.0/reference/operator/query/regex/
[retryable-writes]: https://www.mongodb.com/docs/v8.0/core/retryable-writes/
[server-js]: https://www.mongodb.com/docs/v8.0/core/server-side-javascript/
[shard-key-value]: https://www.mongodb.com/docs/v8.0/core/sharding-change-shard-key-value/
[split-large-event]: https://www.mongodb.com/docs/v8.0/reference/operator/aggregation/changestreamsplitlargeevent/
[text-indexes]: https://www.mongodb.com/docs/v8.0/core/indexes/index-types/index-text/
[transactions]: https://www.mongodb.com/docs/v8.0/core/transactions/
[transactions-drivers]: https://www.mongodb.com/docs/v8.0/core/transactions-in-applications/
[transactions-production]: https://www.mongodb.com/docs/v8.0/core/transactions-production-consideration/
[ttl-indexes]: https://www.mongodb.com/docs/v8.0/core/index-ttl/
[unique-indexes]: https://www.mongodb.com/docs/v8.0/core/index-unique/
[update-command]: https://www.mongodb.com/docs/v8.0/reference/command/update/
[update-one]: https://www.mongodb.com/docs/v8.0/reference/method/db.collection.updateOne/
[watch]: https://www.mongodb.com/docs/v8.0/reference/method/db.collection.watch/
[write-concern]: https://www.mongodb.com/docs/v8.0/reference/write-concern/
