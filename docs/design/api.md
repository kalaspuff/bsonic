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
3. **Writes mean what they say.** `create()` and `save()` never overwrite another document,
   `save()` writes your changes and checks the version, only `put()` replaces, and `update()` is
   atomic without a read.
4. **Models hold no client.** One model works with several clusters, databases and test stores.
   Instances remember the repository that read or wrote them. A default client only fills in a
   missing argument ([ADR 0026](../adr/0026-a-default-client-for-model-calls.md)).
5. **Reads are fast.** Rust turns raw BSON batches into model instances. Each model plans its
   decoding once, so a document costs no per-field Python work ([section 15](#15-performance)).
6. **Fail before I/O, and say what to change.** Validation, path resolution, index rules and
   topology requirements are checked before a request is sent. Messages name models, fields and
   indexes, never values.
7. **Every topology.** bsonic works on a standalone server, on replica sets and on sharded
   clusters. Where a feature needs more than a standalone server, it says so before sending
   anything.
8. **Features you do not use cost nothing.** Hooks, events, telemetry and validation of reads run
   only when something asks for them, such as `validate_reads=True` or a pydantic model's own
   validators.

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
    roles: Attr[set[str]] = field(default_factory=set)
    active: Attr[bool] = field(default=True)
    visits: Attr[int] = field(default=0, ge=0)
    last_seen: Attr[datetime | None] = field(default=None)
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

Later sections use these models, and those they declare.

## 3. Models

### 3.1 Fields

A model is a class with `collection=`; its fields are annotated `Attr[T]`. To type checkers,
`Attr[T]` is a descriptor: the value on an instance is a `T`, the class attribute is a typed path,
and assignment takes a `T`. `Model` uses `typing.dataclass_transform` with field specifier
functions, so type checkers know the constructor: which fields are required, and of what type.
This is dynamoxy's API ([dynamoxy ADR 0006][dynamoxy-adr-0006]).

At runtime, `Attr` is not a descriptor on the class, as it is in dynamoxy. A Python descriptor
per field made each read ten times slower than a slot ([performance.md](performance.md)). So:

- **Values live in `__slots__`.** The model's metaclass declares a slot for each field. Reading
  `ada.age` runs no Python code and costs what it costs on any slots class. Instances have no
  `__dict__`: assigning an attribute that is not a field raises `AttributeError`.
- **Paths come from the metaclass.** Each concrete model gets a metaclass of its own, whose
  properties answer `User.age` with the field's path. From Python 3.14 on, other class
  attributes (`User.find`) are looked up as fast as on any class. 3.12 and 3.13 take about 9 ns
  more per class attribute lookup, as for any class with a metaclass
  ([performance.md](performance.md#typing-slots-behind-attrt)).
- **Validation on assignment is the model's `__setattr__`.** Construction and assignment
  validate. Decoding fills the slots directly and bypasses it ([section 15](#15-performance)).
- **Abstract models** (`abstract=True`) declare fields without slots, and the first concrete
  subclass makes them. So a model can combine several abstract bases. Two concrete models cannot
  be combined, since CPython refuses a class whose bases both have slots.

A prototype ([spikes/typing](../../spikes/typing/README.md)) checked this design with pyright,
mypy and pyrefly:

- `User.age` is `Attr[int]`, and `ada.age` is `int`;
- `User(age="3")`, `User.age > "3"` and `ada.age = "3"` are refused.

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
    version: Attr[str] = bsonic.version()
```

`field()` takes dynamoxy's options: `default`, `default_factory`, `unique`, `min_length`,
`max_length`, `pattern`, `ge`, `gt`, `le`, `lt`, `validators`, `immutable`, `codec`,
`description` and `repr`. It adds `stored_name` (dynamoxy's `attribute_name`), `read_names` (the
stored names a field had before a rename,
[section 3.8](#38-undeclared-keys-and-changing-shapes)), `index=True` (a single-field index),
`secret=True` (kept out of `repr`, also of conditions, updates and queries, of paths chosen by
API clients and of page cursors, with the embedded documents that hold such a field,
[section 4.2](#42-values-stay-values)) and `lazy=True`
([section 5.5](#55-partial-and-lazy-loading)). As in dynamoxy, defaults go in
`field(default=...)`: a bare `= 0` works at runtime, but type checkers reject it.

The other field specifiers are `bsonic.id_field()`, `created_at()`, `updated_at()`, `version()`
and `ttl()`.

Class keywords:

| Keyword | Meaning |
| --- | --- |
| `collection` | The logical collection name. The client maps it to a physical one (`collection_prefix=`, `collection_names=`). |
| `database` | A logical database name, when not the client's default. |
| `abstract` | A base class with shared fields and no collection. |
| `entity`, `type_attribute` | Polymorphic models ([section 3.13](#313-polymorphic-models)). |
| `store_none` | `False` leaves a `None` out of stored documents (`field(store_none=...)` per field; [ADR 0045](../adr/0045-leave-none-out-of-stored-documents.md)). |
| `undeclared` | `"keep"` (the default) or `"forbid"` ([section 3.8](#38-undeclared-keys-and-changing-shapes)). |
| `on_decode_error` | `"raise"` (the default), `"skip"` or a function ([section 3.8](#38-undeclared-keys-and-changing-shapes)). |
| `collation` | The collection's default collation, applied when bsonic creates the collection. |
| `change_stream_images` | Enables pre- and post-images for change streams on the collection ([section 8](#8-change-streams)). |
| `read_preference`, `read_concern`, `write_concern` | The model's defaults ([section 10](#10-read-preference-read-concern-and-write-concern)). |
| `validate_reads` | Validate documents as they are read ([section 3.7](#37-validation-and-hooks)). |

### 3.2 The id

Every model has an id, stored as `_id`. By default it is the field `id`: `bsonic.Model` declares
`id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`. A model
redeclares it to use another type:

```python
from datetime import date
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

- Type checkers see the inherited id as `Attr[Any]`: an override of `Attr[ObjectId]` by
  `Attr[str]` is refused by mypy and pyrefly, and `Any` is the only declaration whose override
  pyright, mypy and pyrefly all accept (unions with `Attr[Any]`, protocols and a generic
  `Model[IdT = ObjectId]` each fail one of them; the generic one also makes mypy refuse
  `User.id`). A model that wants its ObjectId typed redeclares it
  ([ADR 0010](../adr/0010-models-in-slots-built-by-rust-plans.md)).
- Any one field may be the id instead, by name: `bsonic.id_field()` on it, or
  `field(stored_name="_id")` (`Annotated[..., bsonic.Id()]` or `bsonic.StoredName("_id")` on a
  pydantic model). The model then has no field `id` (`Model.id` and `instance.id` raise an
  `AttributeError` that names the id; there is no alias), and a field named `id` that it declares
  is an ordinary field, stored as `id`. The field named `id` is the id only when no other field is
  declared one. Everything that knows the id follows the field: `get()`, `batch_get()`, `ids()`,
  conditions and sorts on its path (compiled to `_id`), the filters of writes, batches and
  transactions, partial reads, page cursors, shard keys, change events and indexes
  ([ADR 0030](../adr/0030-the-id-under-any-name.md)):

  ```python
  class Account(bsonic.Model, collection="accounts"):
      internal_id: Attr[bsonic.ObjectId] = field(stored_name="_id", default_factory=bsonic.ObjectId)
      id: Attr[str] = field(unique=True)  # the application's id: an ordinary field
  ```

- A model has one id. Two fields declared the id, a subclass that declares another than its
  bases', and an id with `unique=True` or `index=True` (MongoDB's `_id` index is both) are
  refused when the class is created. Pydantic treats names with a leading underscore as private,
  so the Python name of the id is never `_id`.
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
| `bsonic.Binary` | binary, the value's subtype | any subtype |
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
| `X \| Y`, of different BSON types | by the value's type | by the stored BSON type |
| documents with a discriminator | embedded document | by the discriminator's value |
| `Any`, `bsonic.JsonValue` | as given | documents read as `dict`, arrays as `list` |
| `bsonic.geo.Point`, `bsonic.geo.Polygon`, ... | GeoJSON | |

Reads are exact, as in dynamoxy ([dynamoxy ADR 0015][dynamoxy-adr-0015]). A stored value that
the field's type cannot hold exactly (`2.5` in an `int` field, a string in a `bool` field) raises
`DocumentDecodeError` naming the field and the stored BSON type; it is never converted with a
loss. Whole doubles are accepted for `int` fields because other writers store integers as
doubles (JavaScript's numbers are doubles). Storing an `int` as int32 or int64 by its size
changes no query: MongoDB compares all numeric types as equivalent
([comparison order][comparison-order]).

A union must be decidable from the stored value. Members stored as the same BSON type (two
document classes, `str` and a `StrEnum` or a `Literal` of strings, `datetime` and `date`, `int`
and `timedelta`) are refused when the class is defined. Document classes are the exception when
they have a discriminator, a field that each class declares as a `Literal` of a value of its own:
Rust reads the discriminator first and decodes with that class's plan. `field(discriminator="kind")`
(pydantic: `Field(discriminator="kind")`) names it; without it, the one field that every member
declares so, under the same stored name, is the discriminator, and a union with several such fields
must name one ([ADR 0031](../adr/0031-inferred-discriminators-and-typed-ids.md)). `int | float` is accepted: int32 and int64 read as `int`,
doubles as `float`.

Why datetimes are truncated when they are validated: a BSON date holds milliseconds. When a
native model truncates on assignment, the instance holds what a read returns. Pydantic models
are truncated when written, and the instance is updated to the stored value. A `timedelta` has
the same resolution, for the same reason.

`codec=` (pydantic: `bsonic.UseCodec(...)`) takes any object with the `Codec` interface, as in
dynamoxy, for other types. A type that many fields hold declares its codec once
([ADR 0040](../adr/0040-codecs-declared-once-per-type.md)): a class of the application's own on
itself (`__bsonic_codec__: ClassVar[bsonic.Codec[Millis]] = MillisCodec()`), and a class it does
not own with `bsonic.register_codec(cls, codec)` as it starts. Every field of the type then uses
it at any depth, in native and pydantic models, and so do typed conditions and updates, and the
documents without a model (`client.collection(...)`, `raw_filter()`, pipeline stages, `Any`
values); a field's own `codec=` wins. What a codec returns is a value: a key in it that starts
with `$`, holds a `.` or is empty is refused.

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
    placed_at: Attr[datetime]
    lines: Attr[list[Line]] = field(min_length=1)
    status: Attr[str] = field(default="placed")
    shipping: Attr[Address | None] = field(default=None)
    totals: Attr[dict[str, Decimal]] = field(default_factory=dict)
```

A document read from a stored document remembers the keys that its class does not declare, and
writes them back ([dynamoxy ADR 0020][dynamoxy-adr-0020]). A document that the application
builds writes only its own fields.

**References** ([ADR 0034](../adr/0034-references-between-models.md)). Declared as
`customer: Attr[bsonic.Ref[Customer]]` in place of `customer_id`, an order's field stores the
customer's id in the exact type of `Customer`'s id, and holds a `bsonic.Ref`: `order.customer.id`
is the id, `await order.customer.fetch()` reads the customer (`Customer | None`; through the client
passed, else what read the order, else the default client) and keeps it as
`order.customer.value`. The field takes `bsonic.Ref(ada)`, `bsonic.Ref(Customer, ada_id)`, and at
run time the instance or the id; a condition on it takes a customer, a reference or an id. Nothing
is fetched implicitly ([section 16](#16-left-out-on-purpose)):
`await bsonic.fetch_refs(orders, Order.customer)` fetches the customers of many orders with one
`batch_get()`, and fills each reference's value. The query that reads the orders can do it
([ADR 0042](../adr/0042-references-loaded-with-the-read.md)): `Order.find(client).fetch(Order.customer)`
loads the references at its paths with each batch (one `$in` per target model; `first()` and
`one()` one `aggregate`), and `Order.find(client).join(Order.customer, Customer.name == "Ada")`
keeps the orders whose customer meets typed conditions on `Customer` (one `aggregate` with a
`$lookup`), with those references loaded. `Order.customer.name` is no path: a condition through a
reference is a `join()`, said out loud.

**Delete rules** ([ADR 0038](../adr/0038-delete-rules-of-references.md)). A field of references
may say what a delete of the document it refers to does to the documents that hold it:
`author: Attr[Ref[Author]] = field(on_delete="cascade")` (or `bsonic.OnDelete("cascade")` in a
pydantic model's `Annotated`). `"cascade"` deletes them, `"nullify"` sets an optional reference to
`None`, `"pull"` removes the reference from a list, `"deny"` refuses the delete while one holds it
(`ReferencedError`), and `"ignore"`, the default, leaves it dangling. Every delete of the referenced
model applies them in one transaction with it ([section 6.1](#61-create-put-save-and-delete)).
A field of GridFS file ids may say that its documents own the files,
`file_id: Attr[ObjectId] = field(owns_files="attachments")` (or `bsonic.OwnsFiles("attachments")`):
every delete of the model layer, cascades included, deletes the files of the documents it deleted
once it is applied, outside its transaction
([ADR 0058](../adr/0058-files-that-documents-own.md)). A rule with `hooks=True`
(`field(on_delete="cascade", hooks=True)`) runs the hooks of the documents it deletes or changes,
which it reads whole ([ADR 0059](../adr/0059-hooks-of-the-documents-a-delete-rule-reaches.md)).

### 3.7 Validation and hooks

These are dynamoxy's, unchanged:

- Field constraints and `validators=` run when an instance is constructed, when a field is
  assigned and when an update action sets the field. `ValidationError.errors` lists every
  `FieldError`.
- `@bsonic.validator` methods check rules across fields. They run on construction and before
  every write of an instance that holds the whole document (`create()`, `save()`, `put()`), and
  before an `update()` of an instance whose actions all set or remove fields, on the instance with
  those values applied ([ADR 0037](../adr/0037-rules-across-fields-before-updates-of-instances.md));
  other updates, whose result only the server knows, cannot run them.
- The lifecycle hooks are `@bsonic.before_save`, `after_save`, `before_update`, `after_update`,
  `before_delete`, `after_delete` and `after_load` (sync), as model methods or as client hooks
  (`client.hook("after_save", User)`, a function of the instance and a `bsonic.HookContext`, run
  after the model's own; without a model, for every model). `repo.without_hooks()` is a
  repository whose writes of instances skip them (`without_hooks("audit")`: those named), for
  backfills and imports; `with batch.without_hooks():` and `with tx.without_hooks():` do the same
  for the writes queued in the block.

Reads of native models and of exact pydantic models ([section 3.14](#314-pydantic-models)) do
not validate by default. What a model reads was validated when it was written, and decoding
checks every type exactly ([section 3.4](#34-types-and-how-they-are-stored)). Constraints and
validators that refine a type (`ge=`, `validators=`) are skipped: the value is decoded as its
type (`str`, `int`) and kept as stored. Pydantic models that are not exact are always validated
by pydantic, since only validation builds them as `model_validate()` would: their validators and
`model_post_init()` run on every read. For collections that other writers produce,
`validate_reads=True` validates the rest too: native models with one Python call per document
(constraints, `validators=`, embedded documents and `@bsonic.validator` methods, as constructing
the instance would), exact pydantic models as the others are, and the pydantic models that a
document embeds, each from its values. Pydantic validates in lax mode,
from the values that Rust decoded exactly: a stored `"3"` in an `int` field stays an error, since
the decoder refuses it before pydantic sees it, while the JSON forms of the types that bsonic does
not know (an `IPv4Address` stored as `"10.0.0.1"`) validate. Every model also has `after_load`
hooks.

### 3.8 Undeclared keys and changing shapes

Keys of a stored document that no field declares are kept, as dynamoxy keeps undeclared
attributes ([dynamoxy ADR 0014][dynamoxy-adr-0014]). During a rolling deploy, an older version of
the application must not erase a field that a newer one added:

- `save()` sends only what changed, so it never touches them ([section 6.1](#61-create-put-save-and-delete)).
- `put()` of a loaded instance writes them back.
- `bsonic.undeclared(instance)` returns them, decoded as `Any` would decode them.
- `update(user, bsonic.F("legacy").remove())` removes one.

`undeclared="forbid"` makes a read of a document with an undeclared key raise
`DocumentDecodeError`, for collections whose schema must stay exact.

**Changing shapes.** Since decoding is exact, a document that the application cannot read yet (an
enum member that a newer version added, a field whose type changed) fails to decode. Three tools
keep such documents from stopping reads during a rolling deploy or a migration:

```python
from typing import Any


class User(bsonic.Model, collection="users", on_decode_error="skip"):
    ...  # the fields of section 2
    email: Attr[str] = field(unique=True, read_names=("mail",))  # renamed from mail

    @bsonic.upgrade
    @classmethod
    def from_v1(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("age"), str):  # version 1 stored ages as text
            document["age"] = int(document["age"])
        return document
```

- `on_decode_error=`, a class keyword and a query method, says what a read of several documents
  does with one that fails: `"raise"` (the default) raises `DocumentDecodeError`, `"skip"` leaves
  it out and emits a `document.skipped` event naming the model, the collection and the fields
  (not the id: events are logged, and ids can be personal data), and a function receives the
  error and returns an instance or `None`. `get()` and `refresh()` always raise.
- An `@bsonic.upgrade` classmethod receives a document that failed to decode, as a `dict`, and
  returns it upgraded for bsonic to decode again. It runs only on documents that fail, so those
  of the current shape stay on the fast path. `save()` of an upgraded instance compares it with
  the stored bytes rather than with their decoding, so it writes what the upgrade changed, and a
  background job that saves each document migrates the collection.
- `read_names=` reads a renamed field from its old stored names too. `save()` of an instance read
  that way writes the field under its stored name and removes the old key. Filters use the stored
  name only, so queries by it miss documents not yet rewritten.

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
compound one. A write that the index refuses raises `UniqueConstraintError`, with `.model`,
`.field` (or `.fields`), `.index`, and `.value`, which is kept out of the message.

```python
class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]
    handle: Attr[str | None] = field(default=None, unique=True)

    number_per_org = bsonic.Index("org_id", "number", unique=True)
```

- **Telling which field.** MongoDB refuses the write with code 11000, and its message names the
  index (`E11000 duplicate key error collection: app.members index: email_1 dup key: ...`, from
  [convert to unique][convert-to-unique]). bsonic named that index
  ([section 3.11](#311-indexes-declared-on-the-model)), so it knows its fields; for an index it
  adopted under another name, it uses the key pattern MongoDB reports with the error where it
  does ([`bulkWrite` command][bulk-write-command]). Inserts get no key pattern through the driver:
  bsonic then reads the index's keys from the collection (one `listIndexes`, on that error only),
  and takes the value from the document it sent.
- **Optional unique fields.** A unique index stores a missing or null value as null, so only one
  document may lack a value ([unique indexes][unique-indexes]). For an optional field, bsonic adds a
  partial filter on the field's BSON types (`{handle: {$type: "string"}}`), so any number of members
  can have no handle. The uniqueness then covers only documents that match the filter, and a query
  uses the index only when its filter implies the index's filter ([partial
  indexes][partial-indexes]). So bsonic adds the same `$type` condition to equality conditions on
  such a field, which changes no result, and lookups by handle use the index. Every unique key that
  a document can lack gets the same: a field of an optional embedded document, a path through an
  array (an empty array has no value there either, measured on 7.0), and an array field, with its
  elements' types; an equality with a whole array takes no `$type`.
- **Case.** Normalize the value with a validator (`validators=(str.lower,)`), as above. An index
  with a case-insensitive collation works too, but a query uses it only when it specifies the
  same collation ([case-insensitive indexes][case-insensitive]).
- **Arrays.** A unique index on an array field keeps two documents from sharing an element.
  Within one document, a repeated element is allowed ([unique indexes][unique-indexes]).
- **Sharded collections.** MongoDB enforces a unique index across shards only when the index starts
  with the full shard key ([limits][limits]), and hashed indexes are never unique ([unique
  indexes][unique-indexes]). The prefix compares field names, so a collection sharded on
  `hashed("org_id")` can have `Index("org_id", "email", unique=True)`. A model whose shard key is
  not a prefix of a unique index is refused when it is defined:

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
    reviews: Attr[list[Review]] = field(default_factory=list)

    by_kind_rating = bsonic.Index("kind", bsonic.desc("rating"))           # compound
    open_only = bsonic.Index("rating", partial_filter=bsonic.F("kind") == "open")  # partial
    by_author = bsonic.Index("reviews.author")                              # multikey
    forget_visits = bsonic.Index("visited_at", expire_after=timedelta(days=90))  # TTL
    by_name = bsonic.Index("name", collation={"locale": "en", "strength": 2})
```

- **Keys** are field names or dotted paths through embedded documents (`"reviews.author"`). They
  are checked when the class is defined, with a suggestion for a typo, and translated to stored
  names. `bsonic.desc()` and `bsonic.hashed()` give the direction or kind of a key. Strings are
  used rather than the field objects, because a field declared without a specifier is not yet a
  class attribute while the class body runs.
- **Names** default to MongoDB's own (`kind_1_rating_-1`) for an index without a partial filter
  or a collation, so that plain indexes created by hand or by other tools are recognized. An index
  with a partial filter or a collation, including those bsonic adds for optional unique fields and
  for subclasses ([section 3.13](#313-polymorphic-models)), gets that name plus 8 hex digits of a
  hash of its filter and collation (`handle_1_3f9a0c2e`): indexes on the same keys with different
  options need different names, and bsonic tells unique violations apart by index name. A
  `name=` given is kept as is. The class attribute names the index in Python:
  `.hint(Place.by_kind_rating)`.
- **Single-field shortcuts:** `field(index=True)` and `field(unique=True)`.
- **TTL.** `bsonic.ttl()` declares a field whose date expires the document: an index with
  `expireAfterSeconds: 0`, as in dynamoxy. `Index(field, expire_after=...)` expires documents that
  long after the field's date. MongoDB deletes expired documents in a task that runs every 60
  seconds, so they can still be read for a while. A document without a date in the field never
  expires ([TTL indexes][ttl-indexes]). Reads do not filter expired documents out: add a
  condition on the date (`Place.visited_at > now - timedelta(days=90)`) where that matters.
- **Rules checked when the class is defined**, from MongoDB's: at most 64 indexes per collection
  and 32 fields per compound index ([limits][limits]). One text index per collection
  ([text indexes][text-indexes]). TTL only on a single field that is not `_id`, with
  `expireAfterSeconds` from 0 to 2147483647 ([TTL indexes][ttl-indexes]). Partial filters use only
  equality, `$exists: true`, `$gt`, `$gte`, `$lt`, `$lte`, `$type`, `$and`, `$or` and `$in`
  ([partial indexes][partial-indexes]). Hashed indexes are never unique. bsonic offers no
  `sparse=`, since partial indexes do more, and MongoDB refuses the two together.
- **Text and 2dsphere** keys are declared with `bsonic.text("title")` and
  `bsonic.geosphere("place")` in a `bsonic.Index`, which takes `weights=`, `default_language=` and
  `language_override=` for text indexes ([ADR 0048](../adr/0048-text-and-geospatial-indexes-on-models.md)):
  text keys on `str` fields (or lists of them), side by side, one text index per collection;
  2dsphere keys on `bsonic.geo` fields ([2dsphere][geo-2dsphere]); never unique, TTL or
  collated. `2d` and wildcard indexes are created with `Collection.create_indexes()`. MongoDB recommends its Search indexes over text indexes where they
  are available ([text indexes][text-indexes]); those are reached through raw pipelines
  ([section 9](#9-aggregation)).

### 3.12 Shard keys

```python
class Order(bsonic.Model, collection="orders"):
    ...  # the fields of section 3.6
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
- **MongoDB 7.0.** Before 7.1, `findAndModify` on a sharded collection needs an equality on the
  full shard key, or a filter that targets one shard: `_id` alone is not enough
  ([`findAndModify` in 7.0][find-and-modify-70], [in 8.0][find-and-modify]). `update()`,
  `delete()`, `find_one_and_update()` and `find_one_and_delete()` use it. bsonic adds the shard
  key from an instance, takes shard key values in calls by id (`update(order_id, ...,
  customer_id=...)`), and on a 7.0 server refuses such a call without the full shard key with a
  `ValueError` before any request. It knows each server's version from the connection handshake.
  `updateOne` and `deleteOne` by `_id` need no shard key ([`updateOne` in 7.0][update-one-70]).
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
- A read through a subclass filters on its entity, and on its subclasses' entities, as do its
  writes by id and by filter (`put()`, which replaces by id, does not). A read through a base
  class decodes each document as its entity's class. A document whose entity no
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
- **Reads build exact models without running pydantic's validation**
  ([section 3.7](#37-validation-and-hooks), [ADR 0020](../adr/0020-pydantic-models.md)). A model
  is exact when building it as `model_construct()` does, from a document that bsonic wrote, gives
  what `model_validate()` would. That excludes:
  - validators (decorators and `Annotated` metadata) and `model_post_init()`;
  - private attributes and `extra="allow"`;
  - configuration and metadata that change values (`str_strip_whitespace`, `str_to_lower`,
    `str_to_upper`, `use_enum_values`, `validate_default`, `StringConstraints` that strip or
    change case), fields with `validate_default=True`, and default factories that take the
    validated data;
  - the class keyword `validate_reads=True`.

  Constraints do not, nor do default factories without arguments: as for native models,
  constraints are checked when values are set, and not again on reads. For an exact model, Rust
  decodes every type exactly. Then it sets the instance's `__dict__` (where pydantic keeps
  values) and the `__pydantic_fields_set__`, `__pydantic_extra__` and `__pydantic_private__`
  slots, as `model_construct()` does ([section 15](#15-performance)). Pydantic validates the
  other models in lax mode, with one `validate_python()` call per document, from a dict of the
  values that Rust decoded exactly, under the keys that pydantic reads them from: a document that
  fails, fails alone, and calls from Rust cost per document what one call for a whole batch
  does. That path runs their validators and `model_post_init()`.
- **Types bsonic does not know** (`HttpUrl`, `EmailStr`, IP addresses, fixed tuples, dicts with
  keys other than strings, dataclasses, `RootModel`s) are stored as pydantic dumps them to JSON,
  and validated back by the same `TypeAdapter`, in exact models too. `SecretStr` and
  `SecretBytes` are stored as their values. Unions that a stored value cannot tell apart,
  discriminators that are functions and `NaiveDatetime` are refused when the class is created.
  With `use_enum_values=True`, enum fields hold their members' values, which must then be `str`,
  `int` or `bool`.
- **Partial reads:** `only()` and `exclude()` are refused on pydantic models, since a partial
  instance breaks `model_dump()` and FastAPI responses. `project(Model)` with a smaller model
  reads part of a document ([section 5.5](#55-partial-and-lazy-loading)).
- **Writes validate:** `PydanticModel` sets `validate_assignment=True`, model validators run
  before every write, and update actions check their values with the field's schema (its
  constraints and field validators, except those that take a `ValidationInfo`).
- **bsonic's state is in slots:** pydantic keeps the field values in the instance's `__dict__`,
  and `PydanticModel`'s slots hold the undeclared keys, the stored document's bytes and the
  repository, since pydantic's validated assignment of an `extra="allow"` model moves every other
  key of `__dict__` into its extra values. Copies keep them; pickles leave out the repository. A
  plain pydantic model that a document embeds keeps its undeclared keys in `__dict__`, or among
  its private attributes when it is `extra="allow"`: bsonic never takes its own state from the
  extra values, which a request sets.
- **Automatic fields** default to `None`, and bsonic sets them on writes. They are not input:
  validation (`model_validate()`, the constructor, nested models) refuses a value for one, and
  code sets them by assignment. A request body therefore cannot set `created_at` or `version`. It can set
  `id`, but `save()` and `create()` of a new instance never overwrite a document: a taken id
  raises `DocumentAlreadyExistsError` ([section 6.1](#61-create-put-save-and-delete)). Take
  request bodies in a model of their own (`CustomerIn` above) anyway, so that clients cannot
  choose ids.
- **Existing pydantic models** are stored without changes by subclassing them together with
  `bsonic.PydanticModel` and redeclaring only the fields that need a marker, as in dynamoxy.

### 3.15 Names the model API reserves

Fields cannot be named `create`, `get`, `get_or_raise`, `find`, `find_one`, `aggregate`, `save`, `put`, `delete`, `update`, `add`,
`increment`, `decrement`, `refresh`, `to_document`, `from_document`, `copy`, `validate`,
`to_dict` or `is_loaded`. The class is refused with a `TypeError` that suggests `stored_name=`. Documents
reserve only `to_document`, `from_document`, `copy`, `validate` and `to_dict`. Pydantic models
reserve the same names but `copy`, `validate` and `to_dict` (pydantic's `model_*` names are
pydantic's), and suggest `bsonic.StoredName(...)`.

### 3.16 Views

```python
class ActiveProduct(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.active == True).sort(Product.price.desc()),
):
    name: Attr[str]
    price: Attr[float]
```

- **A view is declared where its collection is**, with the model whose documents it reads
  (`view_on=`) and its pipeline: a function of that model's aggregation, built with the typed
  stages of [section 9](#9-aggregation) and `bsonic.expr`, or a `bsonic.raw_pipeline([...])`.
  `ensure_indexes()` calls the function with `client.model(Product).aggregate()`, so a `lookup()`
  names the collection the client maps, and a view of a polymorphic subclass sees its entities
  only ([ADR 0053](../adr/0053-time-series-collections-and-views-declared-on-models.md)).
- **Read like any model**: `ActiveProduct.find(client, ...)`, `get()`, counts, aggregations and
  references to it run on what the pipeline returns, through the source's indexes.
- **Read-only**: MongoDB refuses every write to a view, so bsonic refuses them before any request
  (`TypeError`, naming the model to write through), and change streams too. Indexes, a shard key
  and delete rules on the view's model are refused when the class is created.

### 3.17 Time series collections

```python
class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor", granularity="minutes", expire_after=timedelta(days=30)),
):
    taken_at: Attr[datetime]
    sensor: Attr[Sensor]
    celsius: Attr[float]
```

- **Declared where the collection is**, with `bsonic.TimeSeries`: the time field (a required
  `datetime` field), the meta field, the granularity or a bucket span of its own, and the expiry.
  `ensure_indexes()` creates the collection before its indexes, which would otherwise create a
  plain one; `modify=True` changes the expiry, a coarser granularity and a longer span in place,
  and the rest raises `CollectionMismatchError` ([ADR 0053](../adr/0053-time-series-collections-and-views-declared-on-models.md)).
- **Written as MongoDB takes it**: documents are created and deleted (`delete(returning=False)`,
  `delete_many()`), and `update_many()` changes the meta field of the documents its filter on
  the meta field finds. The rest raises `TypeError` before any request: `put()`, a `save()` or
  `update()` of a stored document, `find_one_and_*()`, `get_or_create()`, upserts and pipeline
  updates, and in a transaction every write but the delete of one document. Unique, text and
  TTL indexes (but one filtered on the meta field), `version()`, `updated_at()`, a shard key and
  delete rules other than `"deny"` are refused when the class is created.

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
| `User.age.is_in([...])`, `.not_in([...])` | `$in`, `$nin` |
| `User.age.exists()`, `.not_exists()` | `$exists` |
| `User.age == None` | `{"age": {"$eq": null}}`: null or missing |
| `User.tags.contains("admin")` | `{"tags": {"$eq": "admin"}}`: an element equals it |
| `User.tags.contains_all([...])`, `.contains_any([...])` | `$all`, `$in` |
| `Comment.target.refers_to(Post, ...)` (a union of references, `Ref[Post] \| Ref[Photo]`) | `$eq`/`$in` of `target.model` |
| `User.roles == {"a", "b"}` (a set field) | `{"roles": {"$size": 2, "$all": ["a", "b"]}}`: in any order |
| `User.tags.size() == 2` | `{"tags": {"$size": 2}}` |
| `User.tags.size() > 2` | `{"tags.2": {"$exists": true}}`: an element at index 2 exists (elements that may be documents: below) |
| `Order.lines.elem_match(Line.sku == "x", Line.qty >= 2)` | `{"lines": {"$elemMatch": {"sku": {"$eq": "x"}, "qty": {"$gte": 2}}}}` |
| `User.tags.elem_match(lambda tag: (tag >= "a") & (tag < "b"))` | `{"tags": {"$elemMatch": {"$gte": "a", "$lt": "b"}}}` |
| `User.name.starts_with(text)`, `.ends_with(text)`, `.contains_text(text)` | `$regex` of the escaped text, anchored at the start, at the end, or not; `ignore_case=True` adds `"$options": "i"` |
| `User.name.regex("lov", ignore_case=True)` | `{"name": {"$regex": "lov", "$options": "i"}}` |
| `bsonic.text_search("ada lovelace")` | `{"$text": {"$search": "ada lovelace"}}`; `bsonic.text_score()` sorts by its score ([ADR 0048](../adr/0048-text-and-geospatial-indexes-on-models.md)) |
| `Place.location.near(bsonic.geo.Point(10.75, 59.91), max_distance=1000)` | `$near` with a `$geometry`, in meters |
| `Place.location.within(area)`, `.intersects(area)` | `$geoWithin`, `$geoIntersects` with a `$geometry` |
| `Place.location.within_distance(point, 1000)` | `$geoWithin` with a `$centerSphere`, in meters |
| `a & b` | `{"$and": [a, b]}` |
| `a \| b` | `{"$or": [a, b]}` |
| `~(User.age > 3)` | `{"age": {"$not": {"$gt": 3}}}` |
| `~(a \| b)` | `{"$nor": [a, b]}`: neither |
| `~(a & b)` | `{"$nor": [{"$and": [a, b]}]}`: not both |

- **Nested paths** (`User.address.city`) are checked against the embedded document's class
  when the expression is built: a typo raises `AttributeError` with a suggestion, usually when
  the module is imported. Type checkers see such a path as `Path[Any]`, since Python's type
  system cannot map a class's attributes to paths ([open question 2](#17-open-questions)).
  Top-level paths, elements (`User.tags[0]` is `Path[str]`) and dict values are fully typed.
- **Methods of paths come first.** A field named like one (`size`, `set`, ...) is reached by its
  name, `User.address["size"]`. Paths have no public attributes besides their methods:
  `str(path)` is the stored path and `repr(path)` the Python one (`User.address.city`).
- **Sizes of arrays whose elements may be documents** (embedded documents, dicts, `Any`): MongoDB
  reads `lines.2` as an index or as a key `"2"` of the elements, so the index form would match a
  document with such a key. There, `size() > 0` is `{"$type": "array", "$not": {"$size": 0}}`,
  `size() < 1` is `{"$size": 0}`, and other bounds count with `$expr` (`$isArray` and `$size`),
  which reads fields from the top of the document only: other bounds inside `elem_match()` or
  after an index raise `TypeError`, as do comparisons through an array (`$not` would mean that no
  element's array matches), which belong in `elem_match()` of the outer array.
- **Paths into arrays of documents** (`Order.lines.sku == "x"`) match when any element matches.
  Two such conditions can be satisfied by different elements: use `elem_match()` when one
  element must satisfy both. A document class's own paths (`Line.sku`) are relative, so they work
  only inside `elem_match()` and `pull()`. Using one in a top-level filter raises a `TypeError`
  that points at `Order.lines.elem_match(...)`.
- **Regular expressions** run in MongoDB's PCRE2 ([`$regex`][regex]). `starts_with()`,
  `ends_with()` and `contains_text()` escape the text they are given, so they are the forms for
  user input. `regex()` takes its pattern as a `LiteralString`, so type checkers flag a pattern
  built from user input, which could match more than intended or backtrack expensively (pyright
  and pyrefly do; mypy reads `LiteralString` as `str`). Only a case-sensitive `starts_with()`
  uses an index efficiently, and `$regex` ignores collations, so a case-insensitive index does
  not help a case-insensitive regex ([`$regex`][regex]).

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
   expected is refused. Only the pattern methods of [section 4.1](#41-paths-and-conditions) match
   patterns. (`$eq` would compare a regex literally, [`$eq`][eq], but intent must be explicit.)
5. **Constants in aggregation expressions are wrapped in `$literal`.** There, a string that starts
   with `$` is a field path, and a document with `$` keys is an expression
   ([`$literal`][literal]). bsonic wraps every constant it puts in an expression, in `$expr` and
   in aggregation stages. Update operators (`$set`, `$push`, ...) take values literally, so they
   need no wrapping.
6. **Paths come from code.** `bsonic.F(name)` names a path by its text (an undeclared key, or a
   field inside the class body that declares it). It takes a `LiteralString`, and refuses names
   that start with `$` or have empty parts. A path that an API client chooses goes through an
   allowlist, which `allow=` makes required:
   `.sort(bsonic.path(User, params.sort, allow=(User.name, User.created_at)))` returns the allowed
   path of that name or raises `ValueError`. Fields declared `secret=True` (a password hash, a
   token) cannot be allowed, nor embedded documents that hold one, and `page()` refuses to sort
   by them: a page cursor carries the sort values of its last document, and even the order of
   pages would reveal them.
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

### 4.5 Aggregation expressions

Arithmetic of paths builds a typed aggregation expression, `bsonic.Expression[T]`, and the
functions of `bsonic.expr` build the other operators ([expressions.md](expressions.md),
[ADR 0049](../adr/0049-typed-aggregation-expressions.md)):

| Python | MongoDB expression |
| --- | --- |
| `Order.price * Order.qty` (an `Expression[float]`), `+`, `-`, `/` | `{"$multiply": ["$price", "$qty"]}`, `$add`, `$subtract`, `$divide` |
| `Order.name + " " + Order.name` | `{"$concat": ["$name", {"$literal": " "}, "$name"]}` |
| `Order.paid_at + timedelta(days=1)`, `Order.shipped_at - Order.paid_at` | `$add` of milliseconds; `$subtract`, a `timedelta` |
| `Order.discount.if_null(0)` | `{"$ifNull": ["$discount", {"$literal": 0.0}]}` |
| `expr.cond(Order.qty >= 100, then="bulk", otherwise="single")` | `$cond`, its condition as a filter means it |
| `expr.year(d, timezone=...)`, ..., `expr.date_add()`, `expr.date_diff()`, `expr.date_trunc()`, `expr.now()` | `$year`, ..., `$dateAdd`, `$dateDiff`, `$dateTrunc`, `$$NOW` |
| `expr.lower()`, `upper()`, `trim()`, `concat()`, `substr()`, `str_len()` | `$toLower`, `$toUpper`, `$trim`, `$concat`, `$substrCP`, `$strLenCP` |
| `expr.abs()`, `floor()`, `ceil()`, `round()`, `mod()`, `size()` | `$abs`, `$floor`, `$ceil`, `$round`, `$mod`, `$size` |
| `expr.sum_of(Order.lines, Line.qty * Line.price)`, `expr.sum_of(Order.scores)` | `$sum` of `$map` (each element as `$$this`), `$sum` of an array |

- Every constant is a `$literal` of what the value beside it stores (rule 5 of section 4.2);
  field paths come from paths, and paths through arrays, positions and relative paths are refused.
- The value type follows the operands: numbers stay numbers, a nullable operand makes a nullable
  result until `if_null()`, and `str + int`, `str * 2` and `datetime * 2` are refused by pyright,
  mypy and pyrefly, and by bsonic when the expression is built.
- `expression.to_expression()` is the compiled form, as `condition.to_filter()` is a filter's.
- A comparison of a path or an expression with another path or expression is a condition,
  `{"$expr": {op: [left, right]}}` ([ADR 0050](../adr/0050-comparisons-of-fields-as-expr-conditions.md)):
  `Order.shipped_at > Order.paid_at`, `Order.price * Order.qty > 100`,
  `expr.lower(User.email) == text`. It keeps the meaning of a filter (`<`, `<=`, `>`, `>=` need
  both values: `{"$gt": [side, null]}` guards the smaller side where it may be null; `==` and `!=`
  read missing as null through `$ifNull` where both sides may lack a value), and is refused in
  `elem_match()`, `pull()`, `where()`, partial index filters and upserts, where MongoDB refuses
  `$expr`.
- `path.set(expression)` (or `set()` of another path) has MongoDB compute the value from the
  document: the update goes as a pipeline, `[{"$set": {...}}, {"$unset": [...]}]`, values beside
  the expressions as `$literal`s ([ADR 0051](../adr/0051-pipeline-updates-of-computed-values.md)).
  The field's type must hold the expression's values, its bounds become `$expr` guards of the
  update's filter, and other actions than `set()` and `remove()`, upserts and fields with
  validators refuse it.
- Aggregations take expressions ([section 9](#9-aggregation),
  [ADR 0052](../adr/0052-expressions-in-aggregation-stages.md)): `project(Model, field=expression)`,
  `group(expression)` and the accumulators (`bsonic.sum(Order.price * Order.qty)`).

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
with bsonic.use(client):  # or bsonic.set_default_client(client), process-wide
    user = await User.get(user_id)  # the same call, with the current client


class UserRepository(bsonic.Repository["User"]):  # the queries of an aggregate, in one place
    async def by_email(self, email: str) -> User | None:
        return await self.find(User.email == email).first()


class User(bsonic.Model, collection="users", repository=UserRepository):  # every call builds it
    email: Attr[str]
```

This is dynamoxy's shape ([dynamoxy ADR 0007][dynamoxy-adr-0007],
[0011][dynamoxy-adr-0011], [0017][dynamoxy-adr-0017], [0018][dynamoxy-adr-0018]). Repositories
do the work. `Model.create(client, ...)`, `Model.get(client, ...)` and `Model.find(client, ...)`
call `client.model(Model)`, with the client first and positional-only, so a field can be named
`client`. The client is optional ([ADR 0026](../adr/0026-a-default-client-for-model-calls.md),
which dynamoxy shares): a call without one uses the innermost `bsonic.use(client)` scope of the
current context (a context variable), else the process-wide `bsonic.set_default_client(client)`,
and raises `TypeError` before any I/O without either; a client passed explicitly always wins,
and `bsonic.current_client()` returns the client a call without one would use. Instances that a
repository read or wrote remember it and write themselves through it.
The `repository=` class keyword makes `client.model(User)`, `session.model(User)` and the model's
own calls build that subclass, so that a soft delete in its `find()` and `get()` holds at every
call site; type checkers still infer `Repository[User]`.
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
tags = await User.find(client).distinct(User.tags)  # a list[str] field: its elements, list[str]
ids = await adults.ids(User.id)  # the ids alone, typed by the id's path (ids() alone: list[Any])
none = await adults.limit(0).all()  # []: limit(0) is no documents, and sends nothing
plan = await adults.explain()  # the server's plan, a QueryPlan (a typed dict); "executionStats" runs the query
approximate = await users.estimated_count()  # from collection metadata
```

Queries are immutable: every method returns a new query, so queries can be shared and extended.
The builder methods are `filter()`, `sort()`, `limit()`, `skip()`, `batch_size()`,
`prefetch()`, `page_size()`, `after()`, `hint()`, `collation()`, `allow_disk_use()`, `timeout()`,
`comment()`, `read_preference()`, `read_concern()`, `on_decode_error()`, `only()`, `exclude()`,
`fetch()`, `join()`, `project()`, `read_only()` and `raw()`. `update(*actions)` and `delete()`
write every document the query's filter matches ([section 6.4](#64-writes-by-filter)).

`collation()` takes the mapping that `bsonic.Index(..., collation=...)` takes, and goes with every
read, the order of pages (a page cursor is of the collation of its query) and writes by query;
`read_preference()` and `allow_disk_use()` go with the reads (a write refuses them, since it would
ignore them). `explain(verbosity="queryPlanner")` is MongoDB's `explain` command of what the query
sends, run on the primary like any command, and returns a `QueryPlan`, or an `ExecutionPlan` with
`executionStats` when the verbosity runs the query. The in-memory MongoDB refuses non-simple
collations and `explain` by name ([ADR 0025](adr/0025-in-memory-collations.md)).

`distinct()` is MongoDB's `distinct` ([ADR 0028](../adr/0028-distinct-values-ids-and-empty-queries.md)):
an array gives its elements, a document without the field gives nothing, and null is a value; the
values come in MongoDB's order of comparison, each decoded with the field's type. It reads with
the query's session, settings, timeout and comment, and with its hint on MongoDB 7.1 and later
(7.0's `distinct` takes none). It refuses `skip()` and `limit()`, which `distinct` cannot apply.
`ids()` reads the `_id` of each document the query finds, in its order; it is typed `list[Any]`,
since type checkers cannot know that the field named `id` is the id, and `ids(Model.<id field>)` is
typed by the id's field ([ADR 0031](../adr/0031-inferred-discriminators-and-typed-ids.md)). `limit(0)` is no
documents, as the slice `[:0]` is: reads return `[]`, `None`, 0 or `False` without a request, since
MongoDB reads a limit of 0 as no limit.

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
  move the page, never change the filter. A cursor that is not a page's of this query's order
  raises `InvalidCursorError` (a `ValueError`): a cursor from a request is input, answered 400.
- `query.pages()` is an async generator of the same pages and cursors, read from one server
  cursor with the next batch read ahead.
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

- `page()` refuses `skip()` and `limit()`, which would apply to every page, with a `ValueError`.
- `page()` and `after()` refuse, with a `TypeError` before any request, a sort on a field whose
  values may have more than one BSON type besides null (a union, `Any`) or may be arrays.
  MongoDB sorts an array by its smallest element ascending and its largest descending
  ([comparison order][comparison-order]), and no range condition on the field follows that
  order. Iteration, `first()` and `all()` sort on such fields as MongoDB does.
- Cursors are not signed. They show the sort values of the last document (an email address,
  when sorting by email), which is why `page()` refuses fields declared `secret=True`
  ([section 4.2](#42-values-stay-values)). See [open question 5](#17-open-questions).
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
`getMore` and an update in flight on one session at once. The core also runs the operations of
one session one after another, so two tasks that share a session wait for each other rather than
interleave.

**Cursor lifetime.** The server closes a cursor that sits idle for 10 minutes, and a session
that sits idle for 30 ([cursors][cursors]). A consumer that takes longer per batch gets
a `CommandError` with code 43 (`CursorNotFound`): lower the batch size, or read in pages. bsonic does not offer
`noCursorTimeout`, which leaks cursors when a client dies.

**Closing cursors.** The server closes a cursor that reaches its end, and `first()`, `one()`,
`all()` and `page()` close theirs. A loop that stops early (`break`, an exception) leaves its
iterator to be freed, which CPython does as the loop ends unless something else holds it; the
core then kills the server cursor. Otherwise the server closes it after 10 idle minutes. Code that
must close a cursor at a known point uses a block:

```python
async with User.find(client, User.active == True).cursor() as cursor:
    async for user in cursor:
        if is_last(user):
            break  # the server cursor is killed when the block ends
```

A cancelled iteration kills its cursor and drops the prefetched batch
([section 6.7](#67-cancellation-and-unknown-outcomes)).

### 5.5 Partial and lazy loading

```python
cards = await User.find(client).only(User.name, User.email).all()  # partial instances
slim = await Place.find(client).exclude(Place.description, Place.reviews).all()


class UserCard(bsonic.Document):  # or a pydantic BaseModel
    name: Attr[str]
    email: Attr[str]


summaries = await User.find(client, User.active == True).project(UserCard).all()  # list[UserCard]
async for raw in User.find(client).raw():  # bsonic.RawDocument: bytes, decoded on access
    ...
```

- `only()` and `exclude()` return partial instances of the model. They always read the id, the
  version, the shard key and the type attribute, so `save()` still checks the version and
  targets one shard. A field that was not read raises `FieldNotLoadedError`, an
  `AttributeError`: its slot is empty, and the model's `__getattr__`, which runs only then,
  names the field. `save()` of a partial instance writes only the changes to fields it read,
  which is safe because saves send a diff ([section 6.1](#61-create-put-save-and-delete)).
  `put()`, `create()` and `copy()` refuse a partial instance, since they would store defaults for
  what was not read. Pydantic models refuse `only()` and `exclude()`
  ([section 3.14](#314-pydantic-models)).
- `project(Model)` reads only the fields of a smaller result class and returns its instances,
  unbound. It is the typed way to shape API responses.
- `read_only()` returns instances that keep no copy of their document's bytes, for bulk reads
  that never save ([section 15](#15-performance)). `save()` and `update()` refuse them; `delete()`
  and writes by id work.
- `raw()` returns `bsonic.RawDocument` objects: read-only mappings over the BSON bytes, decoded
  one value at a time on access. It suits exports and proxies that pass documents through.
- [ADR 0029](../adr/0029-partial-and-shaped-reads.md) settles the details. `only()` and
  `exclude()` take top-level fields, a later call replacing an earlier one, and `exclude()` refuses
  the fields always read. A model validator that reads a field not read does not judge a partial
  instance. `refresh()` and `update()` make a partial instance whole. `read_only()` instances keep
  the version for `delete()`, and `put()` writes them whole (unless the model has `immutable=True`
  fields, which it cannot check without the bytes). `project()` reads a class's fields by
  the names the model stores; `project()` and `raw()` return a `ProjectedQuery`, which reads and
  builds no further. A page reads its sort fields with any projection.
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
| `save(doc)`, new instance | `create()`: a new instance never overwrites a document | as `create()` |
| `save(doc)`, loaded instance | `updateOne` filtered on `_id`, the shard key and the version read, with `$set` and `$unset` of what changed, `updated_at` and a new version | `DocumentNotFoundError` when the document is gone, `VersionConflictError` when its version changed |
| `delete(target)` | `findOneAndDelete` filtered on `_id`, the shard key and the version read; `returning=False`: `deleteOne` with the same filter, returning whether it deleted the document | `VersionConflictError` when its version changed; returns `None` (`False`) when the document is gone |

**Deletes apply the delete rules of the references to the document** (`field(on_delete=...)`,
[ADR 0038](../adr/0038-delete-rules-of-references.md)). The rules of a model are those of the model
classes that exist, so an application imports its models as it starts (`bsonic.import_models()`).
`delete()`, `find_one_and_delete()`, `delete_many()`, `Query.delete()` and a transaction's
`tx.delete()` and `tx.delete_many()` apply them in one transaction with the delete (the session's,
when one is in progress): cascades delete by filter level by level (a document once, so cycles end;
at most 32 levels, and at most `max_cascade=` documents, 10,000 by default), and `"deny"` is checked once everything else was written, so that what the
transaction deletes or changes does not count. A refusal or a failure aborts it: nothing is
deleted. Batches cannot apply them and refuse before any I/O. `rules=False` deletes without them;
`atomic=False` applies them without a transaction, for a standalone server, which otherwise raises
`UnsupportedTopologyError`. A model that no rule refers to deletes with its one command.

When the filter of `save()`, `update()` or `delete()` matches nothing, one read by id tells
why: the document is gone, its version changed, or `condition=` does not hold. The read
happens only on failure, so a document that another writer deleted is never reported as saved by
another writer.

Every write of an existing document takes `condition=`, which adds a filter. When the condition
does not hold, the write raises `ConditionalCheckFailedError`, with `.document` set to the stored
document.

**Saves send a diff.** `save()` of a loaded instance compares its encoding with the encoding of
its state as loaded, and sends only the fields that differ. The instance keeps the bytes of the
document it read; at save, bsonic decodes them again, reusing the defaults the first decode filled
in, and encodes the result. Comparing with that rather than with the stored bytes means that what
decoding normalizes (a missing key read as its default, a whole double read into an `int`, an
int64 that bsonic would write as int32, a set's order) never looks like a change, and is never
written over another writer's `$inc` or `$addToSet`. bsonic descends into embedded documents and
dicts (`$set: {"address.city": ...}`), and compares arrays whole. When nothing changed, `save()`
sends nothing and returns.

- Why a diff: smaller writes and oplog entries; writers that change other fields do not
  overwrite each other; undeclared keys, including those inside embedded documents, are kept
  for free; and partial instances can be saved.
- Why compare encodings rather than track assignments: changes in place, such as
  `user.tags.append("x")` and `user.address.city = "Lund"`, change no attribute of the instance,
  but they change its encoding.
- Why `save()` of a new instance never overwrites: an instance built from a request body can
  carry any id, and saving it must not replace someone else's document. Overwriting is `put()`,
  by name. dynamoxy's `save()` of a new unversioned instance is `put()`.
- `delete()` of an instance leaves it not loaded (`is_loaded` is false): `save()` would create
  the document again.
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
| `User.last_seen.remove()` | `$unset` |
| `User.visits.increment(n)`, `.decrement(n)`, `.add(n)` on numbers | `$inc` |
| `User.visits.mul(2)` | `$mul` |
| `User.last_seen.max(now)`, `User.age.min(v)` | `$max`, `$min` |
| `User.tags.append(["a", "b"])` | `$push` with `$each` |
| `User.tags.prepend(["a"])` | `$push` with `$each` and `$position: 0` |
| `User.tags.push("new", slice=-100, sort=None)` | `$push` with `$each`, `$slice`, `$sort` |
| `User.roles.add({"admin"})` on set fields | `$addToSet` with `$each` |
| `User.tags.add_to_set(["a", "b"])` on list fields | `$addToSet` with `$each` |
| `User.roles.discard({"admin"})` on set fields | `$pull` with `$in` |
| `User.tags.pull("x")`, `Order.lines.pull(Line.qty == 0)` | `$pull` of the elements equal to a value (`{"$eq": value}`, also for a document, which `$pull` would otherwise read as a query of its fields), or of the elements matching a condition |
| `User.tags.pop_first()`, `.pop_last()` | `$pop` |
| `User.name.set_on_insert("Ada")` | `$setOnInsert` |
| `User.seen.set_now()` on `datetime` fields | `$currentDate` (type `date`: the server's clock) |
| `User.nick.rename_from("old_nick")`, `.rename_to("new_key")` | `$rename` of a stored key that no field declares |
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
- **Bounds that depend on the stored value** are checked by a guard in the filter.
  `User.visits.decrement(n)` with `ge=0` adds `{"visits": {"$gte": n}}`, growing an array
  with `max_length=m` by k elements adds `{"tags.<m - k>": {"$exists": false}}` (for arrays whose
  elements may be documents, `$expr` counts them, [section 4.1](#41-paths-and-conditions)), and
  `pop_first()` of an array with `min_length=` needs one element more. Setting a field of an
  embedded document adds `{"address": {"$type": "object"}}` and setting an element
  `{"tags.1": {"$exists": true}}`, so that an update never creates a document or an element. A
  failed guard raises `ValidationError` for the field. Actions that no guard can bound (`mul` of
  a bounded number, `pull` and `discard` on a field with `min_length`, and bounds of `each()` and
  `where()` paths, which change several elements at once) are refused before any I/O.
- Updates of a model set `updated_at` and a new `version`, and re-validate the fields they set.
  `User.visits.increment(0.5)` on an `int` field raises `ValidationError`.
- Updates that compute a field from other fields (`User.last_seen.set(User.created_at)`) need a
  pipeline update and are left out of the first version ([section 16](#16-left-out-on-purpose)).

### 6.3 Atomic updates of one document, and upserts

```python
user = await users.update(user, User.visits.increment(), User.tags.append(["vip"]))  # refreshed in place
user = await users.update(user_id, User.name.set("Bob"))  # by id: returns the stored result
await users.update(user, User.visits.increment(), condition=User.visits < 100)
stats = await client.model(DailyStat).update(
    StatKey(day=today, page="home"), DailyStat.views.increment(), upsert=True
)
user, created = await users.get_or_create(User.email == email, name="Ada")
```

- `update()` is `findOneAndUpdate` with `returnDocument: "after"`. It is atomic, reads nothing
  first, and returns the document as stored after the write, so the instance holds the result
  even when other writers changed the document meanwhile. Since that refresh would discard
  unsaved assignments, `update()` of an instance with unsaved changes raises `ValueError` naming
  the changed fields, before any I/O: `save()` them first, or `refresh()`.
- The filter is `_id`, the shard key (from the instance, or from keyword arguments of a call by id,
  [section 3.12](#312-shard-keys)), the version of a loaded instance of a versioned model, and
  `condition=`. When nothing matches, one read by id tells which error to raise:
  `DocumentNotFoundError`, `VersionConflictError` or `ConditionalCheckFailedError`. The extra
  read happens only on failure.
- `update(instance)` with no actions sets `updated_at` and a new version only, which proves
  that the version is still the one read.
- `upsert=True` must create a complete document. Fields that the actions leave alone get their
  defaults (an instance's values) through `$setOnInsert`, as do `created_at`, the version and the
  type attribute of a polymorphic model. A required field without a default must be set by an
  action, or bsonic raises `ValueError` before any I/O, as dynamoxy does. An action on part of a
  field (`User.address.city.set(...)`, except a key of a dict field) is refused too, since the
  insert would create the field with that part only, and so is an equality of the filter on part
  of a field (`User.address.city == ...`, or `User.tags.contains(...)`, which MongoDB would copy
  into the insert as the whole array), unless an action sets the field whole.
- MongoDB's `findOneAndUpdate` copies the document to a side collection on every replica set
  member so that it can be retried, and recommends `updateOne` where the result is not needed
  ([`findOneAndUpdate`][find-one-and-update]). `update(..., returning=False)` sends `updateOne`,
  which is a retryable write too, and returns `None`; an instance is then not refreshed. Hot
  counters use it. `delete(..., returning=False)` likewise sends `deleteOne` and returns whether it
  deleted the document: the filter, hooks and delete rules are those of `delete()`, and no document
  comes back to decode ([#141](https://github.com/kalaspuff/bsonic/issues/141)).
- `get_or_create(filter, **values)` returns the document that matches the filter's equality
  conditions, or creates it from those conditions, `values` and the defaults, in one
  `findOneAndUpdate` with `upsert`, whose result says whether it created one
  ([`findAndModify`][find-and-modify]). Under concurrency, only one caller creates the document
  when a unique index covers exactly the filter's fields: MongoDB then turns the losing upsert into
  an update of the winner's document ([`update`][update-command]). Otherwise two callers could
  both create one, so bsonic refuses a filter that is not equality on the fields of a unique
  index, with a `TypeError` before any request. A filter that compares a field with `None` raises
  `ValueError`, since a unique index tells documents apart by their values. When the filter is not
  equalities alone (the entity scope of a subclass, or the `$type` of an optional unique field),
  the server does not turn the losing insert into an update, so bsonic sends the upsert once more
  when the index refuses it. It asks for the document as it was before the upsert, which is
  `None` exactly when this call inserted it, and builds the instance from what it sent: the
  filter's equalities and the `$setOnInsert` values.

### 6.4 Writes by filter

```python
orders = client.model(Order)
order = await orders.find_one_and_update(
    Order.status == "placed", Order.status.set("packing"), sort=Order.placed_at
)  # claims the oldest placed order atomically
gone = await orders.find_one_and_delete(Order.status == "cancelled", sort=Order.placed_at)
result = await users.update_many(User.last_seen < cutoff, User.active.set(False))  # .matched_count, .modified_count
removed = await users.delete_many(User.active == False)  # a count
```

- Writes by filter run no instance hooks, as dynamoxy's writes by key run none.
- The guards of their actions join the filter, so a document that an action would take out of
  its field's bounds is not matched, rather than refused.
- `find_one_and_update(..., upsert=True)` completes the document as `update()` does, with the
  filter's equalities, and an id from the id field's default.
- `delete_many()` takes a condition: `bsonic.raw_filter({})` deletes every document.
- `update_many(..., upsert=True)` completes the inserted document as `find_one_and_update(..., upsert=True)`
  does. `Query.update(*actions)` and `Query.delete()` are `update_many()` and `delete_many()` with the
  query's filter (and its `hint()` and `comment()`): a query with `sort()`, `skip()`, `limit()`, a
  projection or another setting that an `updateMany` or `deleteMany` would ignore, or without a
  condition, is refused before any request. `tx.update_many()` and `tx.delete_many()` register the
  same writes in a transaction ([section 7](#7-transactions-and-sessions)), taking the model from the
  paths of the filter and actions, or from `model=`.
- On a sharded model and a 7.0 server, `find_one_and_update()` and `find_one_and_delete()` need
  the full shard key in the filter ([section 3.12](#312-shard-keys)).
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
ones) are unbound. Their methods go through `client.model(Model)` of the current client (of
`bsonic.use()` or `bsonic.set_default_client()`), which binds them; without one they raise
`RuntimeError` before any I/O and name the call to use instead.

### 6.6 Batches

```python
await users.batch_create(new_users)  # insertMany, unordered
await users.batch_put(users_to_replace)  # replaceOne upserts
await users.batch_delete([user, other_id])

async with client.batch_writer() as batch:  # several kinds of write, several collections
    batch.create(order)
    batch.update(account, Account.balance.decrement(amount))
    batch.save(profile)  # what changed, if anything
    batch.delete(cart)
```

- Each write of a batch is the write of one document that the repository's method of the same
  name makes (`create`, `put`, `save`, `update`, `delete`): the same hooks, model validators,
  automatic fields, filters and errors. Every write is prepared (hooks before the write,
  validators, encodings) before the first is sent: one that raises stops the batch, and nothing
  is sent. A batch writes each instance once.
- Batches are unordered by default: MongoDB may run their writes in any order, and goes on
  after an error ([`bulkWrite` command][bulk-write-command]). `ordered=True` stops at the first
  error, a write that matched nothing too: MongoDB goes on after those, so each write that may
  match nothing ends a request of an ordered batch, and the next request goes only if it did not
  fail.
- A batch goes in a request for every 100,000 writes, MongoDB's limit ([limits][limits]), or
  48 MB of them, the message size; bsonic splits it, so that a cancelled batch knows which
  requests it sent.
- On 8.0, a batch sends one `bulkWrite` command across the collections of a database, which
  reports the result of each write ([`bulkWrite` command][bulk-write-command]); a batch writer
  that writes to several databases sends an operation for each, so that middleware sees the
  database of every write. On 7.0 there is a command per
  collection and kind of write, and the `update` and `delete` commands report totals for the
  request ([`update`][update-command]), which cannot say which write matched nothing. So on 7.0,
  the inserts into each collection go as one `insert_many`, which reports each refused document,
  and every other write as a request of its own, sent concurrently (one after another with
  `ordered=True`): every write still gets its own answer, at the cost of more requests
  ([ADR 0017](../adr/0017-batch-writes.md)). A batch of inserts alone goes as one `insert_many`
  per collection on 8.0 too: the driver spends four times the client's CPU on a `bulkWrite`
  command of inserts and its verbose results.
- A failed write does not fail the batch silently: `BatchWriteError.failed` lists each failed
  write with its specific error (`UniqueConstraintError`, ...), `.unsent` the writes an ordered
  batch did not send, and `.result` counts what was done (a `BatchWriteResult`, which batches
  return when every write succeeded). The writes that succeeded bind their instances and run
  their `after_*` hooks. This is dynamoxy's `UnprocessedItemsError`, renamed because MongoDB
  reports an error for each failed write rather than leaving items unprocessed. A write whose
  request lost its answer fails with `WriteOutcomeUnknownError`, and is not sent again. Writes
  whose request was answered are settled from the answer, also when middleware raises after it,
  and a batch writer never queues them again.
- Updates in a batch send `updateOne`, as `update(returning=False)` does: the instance is left as
  it was. A batch writer uses the client's write concern, or its own
  (`client.batch_writer(write_concern=...)`), since its writes span collections; a repository's
  batches use its collection's.
- Batches are not atomic; transactions are.

### 6.7 Cancellation and unknown outcomes

**Cancellation.** A call cancelled by `task.cancel()` or `asyncio.timeout()` raises
`CancelledError` at once, as asyncio expects, whatever its request's state:

- A write not yet sent is not sent. A write already sent finishes in the core, detached, within
  the client's `timeout`. An `operation.cancelled` event reports its outcome (applied, refused or
  unknown), hooks after the write do not run, and the instance keeps its state from before the
  call, with the write remembered as unresolved (below). A write is sent once a connection was
  checked out for it. A write of several commands (an `insert_many()` over MongoDB's limits, a
  batch) finishes the commands it sent and never sends the others; its event counts what its
  writes did (applied, refused, unknown, not sent), and the instances of a batch remember the
  writes that may have been sent.
- An open transaction is aborted. A commit already sent finishes detached, like a write.
- A cursor is killed, and its prefetched batch dropped ([section 5.4](#54-pages-batches-and-prefetching)).

**Unknown outcomes.** A write whose request was sent but whose answer never came raises
`WriteOutcomeUnknownError`, on every topology: when the retry of a retryable write fails too, when
the client's `timeout=` expires after the request was sent, after a lost answer to a write that is
not retryable (`update_many()`, `delete_many()`, every write on a standalone server), and when a
commit's outcome is still unknown at the transaction's deadline. bsonic never sends such a write
again by itself, and the error is not `.retryable`; its `__cause__` is the failure. Its own retries
of retryable writes cannot apply a write twice, since the server recognizes a retry ([retryable
writes][retryable-writes]). A retryable error after a retry says nothing of the attempt before it
(only the last error reaches bsonic), so it counts as unknown; a standalone server takes no retries
(the driver checks a connection out for one before it finds that, which bsonic does not count as a
send there), so its error to the one attempt says what happened. In a transaction, a write's failure
is left as it is: the transaction applies its writes as it commits.

**Resolving them.** An instance remembers its unresolved write: the id it wrote, and the version
token the write set on a versioned model. The next write of the instance (any of `create()`,
`put()`, `save()`, `update()` and `delete()`) first reads the document by id, from the primary, to
settle it; a write that was applied leaves the instance as it would have, and its hooks after the
write run then (an update keeps the fields changed on the instance since, and refuses with
`ValueError` when it changed one of them too). `create()` succeeds without writing when the document
with that id exists with that token, on a versioned model, or as it sent it, on an unversioned one
(another document with the id raises `WriteOutcomeUnknownError`: another writer's, or this one
changed since). `save()` and `update()` of a versioned instance succeed without writing when the
stored version is that token (`save()` then writes what changed since, and `update()` with other
actions sends them), and are sent again when it is still the version read. `delete()` writes no
token and leaves nothing to read, so a document that is gone counts as deleted, and `delete()`
returns `None`, as it does for a document already deleted; one still there with the version read is
deleted again. That is what dynamoxy's write ids do ([dynamoxy ADR 0016][dynamoxy-adr-0016]), with
values bsonic writes anyway. A request that arrives after that read (a cancelled write still on its
way) makes the call's own write match nothing, or meet its own id: the call settles the write again
then. Unversioned models can tell less: `put()`, `save()` (whose `$set` is the same the second time)
and `delete()` (on the same terms) can be sent again, but an increment, a push, a write with a
condition or a write by filter cannot be told apart from another writer's, so bsonic raises
`WriteOutcomeUnknownError` again until the instance is refreshed or its document is gone (as for an
update of a versioned instance that was not read). That error's `.document` is the document the read
found, as the model decodes it (`None` on the error of the write itself, when nothing was read). A
write that must apply once needs a version. A write of a batch whose outcome is unknown is
remembered too, and a batch settles its instances' earlier writes before it sends its own: the
reads of the batch's instances together, then each write as the instance's next write of its own
would settle it. The batch's write that an earlier attempt applied is not sent again, and counts in
`BatchWriteResult` by its kind and in `.found_applied`; one whose earlier write is still unknown is
not sent, and fails in `BatchWriteError.failed` with `WriteOutcomeUnknownError` (an ordered batch
stops there) ([ADR 0021](../adr/0021-unknown-write-outcomes.md),
[ADR 0027](../adr/0027-batches-settle-unknown-writes.md)).

## 7. Transactions and sessions

Transactions need a replica set or a sharded cluster ([transactions][transactions]). On a
standalone server, bsonic raises `UnsupportedTopologyError` (code 20) when the transaction
starts, or, when the client has not yet found out what it is connected to, as the server refuses
its first operation ([ADR 0009](../adr/0009-sessions-and-transactions.md)). A
transaction that fails with MongoDB's `TransientTransactionError` label can be retried as a
whole; a commit labelled `UnknownTransactionCommitResult` can be committed again
([drivers API][transactions-drivers]). bsonic offers two forms, and both retry:

```python
# 1. dynamoxy's form: the block registers writes and checks, and bsonic runs them in one
#    transaction when the block ends.
async with client.transaction() as tx:
    tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
    tx.update(target, Account.balance.increment(amount))
    tx.check(fees, Account.status == Status.ACTIVE)  # a write: it replaces fees' version
    tx.create(order)


# 2. Interactive: reads see the transaction's snapshot and its own writes.
async def transfer(session: bsonic.Session) -> None:
    source = await Account.get(session, source_id)  # read in the transaction
    if source is None or source.balance < amount:
        raise InsufficientFunds(source_id)
    await source.update(Account.balance.decrement(amount))
    await session.model(Account).update(target_id, Account.balance.increment(amount))


await client.run_transaction(transfer, timeout=30.0)
```

- **The first form retries without running your code again.** The block only registers
  operations, which are validated, hooked and planned once. On a transient error, bsonic runs the
  recorded operations again, so code with side effects never runs twice. A failed check or
  condition aborts the transaction and raises `TransactionCanceledError`, whose
  `.cancellation_reasons` explain each operation, as in dynamoxy.
- **`check()` writes.** A transaction reads from a snapshot, and MongoDB aborts it only when a
  write outside it modifies a document that it also modifies ([production
  considerations][transactions-production]). A document it only reads can change before the
  commit, and both commit. So `tx.check(doc, condition)` is a conditional update that replaces
  the document's version token, and a concurrent writer of that document then conflicts with
  the transaction. MongoDB's manual locks a document in a transaction the same way, with an
  update that must modify it. `check()` therefore needs a versioned model, and raises `TypeError`
  before any request on others ([open question 12](#17-open-questions)). dynamoxy's `check()` is
  a DynamoDB condition check, which writes nothing.
- **The second form runs the function again** on a transient error, as MongoDB's callback API
  does, so the function must not have effects outside the database. It receives a
  `bsonic.Session` in the transaction, which is accepted wherever a client is. Instances it reads
  are bound to the transaction until it ends, and to the client afterwards. Documents it only
  reads are not protected from other writers, as with `check()`: `update(instance)` with no
  actions replaces a versioned instance's version and protects it.
- **`run_transaction()` takes a function of the session alone**, as PyMongo's `with_transaction`
  does, and its own options as keyword arguments: the function's other arguments come from a
  closure or a lambda. A signature that passed `*args` and `**kwargs` on to the
  function could not also take keyword options and be typed ([PEP 612][pep-612]).
- **Retries are bounded by time.** As in the drivers' `with_transaction`, retries stop 120
  seconds after the first attempt ([PyMongo][pymongo-with-transaction]). That is the default of
  `client.transaction(timeout=...)` and `run_transaction(..., timeout=...)`. When retries run out
  after an attempt that MongoDB aborted, nothing was applied, and the error is
  `TransactionConflictError`, which is `.retryable`. When the last commit's outcome is unknown,
  the error is `WriteOutcomeUnknownError` ([section 6.7](#67-cancellation-and-unknown-outcomes)),
  which is not: running the function again could apply its writes twice. Once a commit's outcome
  was unknown, the function never runs again, even when a later commit reports the transaction
  aborted (`TransactionConflictError` then says so).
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
async with client.start_session() as session:  # causally consistent by default
    await User.create(session, email="a@example.com", name="Ada")
    secondary = bsonic.ReadPreference.secondary()
    user = await User.find(session, User.email == "a@example.com").read_preference(secondary).first()
```

From 8.0, a `w: "majority"` write is acknowledged before the secondaries apply it, so a read from
a secondary right after the write needs a causally consistent session to see it
([write concern][write-concern]). A session runs one operation at a time, as MongoDB requires: an
operation given a session another one is using raises `ValidationError` at once rather than
waiting, so that tasks that share a session by mistake fail instead of hanging.
`client.start_session(snapshot=True)` reads as of one point in time outside a transaction. `read_concern="snapshot"` also works outside transactions, on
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
  standalone server, `watch()` raises `UnsupportedTopologyError`. The model layer builds on the
  low-level `ChangeStream` (`collection.watch()`, [ADR 0011](../adr/0011-change-streams.md)),
  which hands out MongoDB's events as dicts, ends after an invalidation event, and resumes by
  itself after resumable errors.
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
- **Subclasses** of a polymorphic model watch their own entities: bsonic drops other entities'
  events as it decodes them, by the type attribute of `change.new` or `change.old`. Inserts and
  replaces carry the document, but an update carries it only with `full_document=` or
  `full_document_before_change=`, and a delete only with `full_document_before_change=`, which
  needs `change_stream_images=True`, as do `"when_available"` and `"required"`. A subclass's
  `watch()` whose operations lack what tells their entity, or that asks for images on a model
  without `change_stream_images=True`, raises `ConfigurationError` before opening the stream.
  An event that names another entity is dropped. One that arrives without any image (an image
  that expired, an `"update_lookup"` that found the document deleted) is not taken for another
  entity's: it raises `ChangeDecodeError` with its `.resume_token`, like a change that does not
  decode, so the consumer decides whether to go on after it.
- `client.watch(Order, Payment)` watches several models' collections in one stream and yields
  `Change[Order | Payment]`. `raw_pipeline=[...]` adds stages, `$match` included.

## 9. Aggregation

A builder covers the common stages with typed paths. Raw pipelines cover the rest. Both decode
into a typed result model ([ADR 0024](../adr/0024-model-aggregations.md),
[the guide](../guides/aggregation.md)):

```python
class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")
    users: Attr[int]
    average_age: Attr[float | None]


top = await (
    client.model(User)                       # or User.aggregate(client)
    .aggregate()
    .match(User.active == True)
    .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
    .into(CityStats)                         # the groups are CityStats from here on
    .sort(CityStats.users.desc())
    .limit(10)
    .all()
)  # list[CityStats]

class PlaceDistance(bsonic.Document):
    name: Attr[str]
    distance: Attr[float]


nearest = await (
    client.model(Place)
    .aggregate(bsonic.raw_pipeline([{"$geoNear": {...}}, {"$limit": 5}]))
    .into(PlaceDistance)
    .all()
)
```

- The builder's first version has `match`, `sort`, `skip`, `limit`, `project(Model, **fields)`,
  `unwind(path)`, `group(by, **accumulators)` and `lookup(Model, local=..., foreign=..., into=...)`
  (or `lookup(Order.customer, into=...)` on a path of references),
  with the accumulators `count`, `sum`, `avg`, `min`, `max`, `first`, `last`, `push` and
  `add_to_set`. `.stage(bsonic.raw_pipeline([...]))` appends raw stages to a builder.
- Paths name the fields of the documents at each stage: the model's, a looked-up model's
  (under the field the lookup added), the result model's after `into()` or `project()`, and
  only `bsonic.F("name")` after `group()` until `into()` declares the groups. In expressions
  (`group`, `project`, `unwind`), a path through an array is refused until it is unwound.
- `project()`, `group()` and the accumulators take typed expressions (`Order.price * Order.qty`,
  `expr.year(Order.paid_at)`; [ADR 0052](../adr/0052-expressions-in-aggregation-stages.md)): a
  projected field's type must hold the expression's values, `None` too, and a group's `_id` or an
  accumulator's value fills the result model's fields as a path's does. A field that
  `unwind(preserve_empty=True)` left out reads as missing in the expressions and comparisons after it.
- Every constant that the builder puts in an expression is wrapped in `$literal`
  ([section 4.2](#42-values-stay-values)), and so is every `let()` variable for raw stages.
- `.into(Model)` decodes each result with the model's plan, unbound to a repository. After a
  `group` or a `project`, bsonic checks before sending that the documents fill every required
  field of the model, with values its fields can hold. Without `.into()`, results are dicts.
- Options: `allow_disk_use`, `batch_size`, `prefetch`, `hint`, `collation`, `timeout`,
  `comment`, `let`, `on_decode_error`, read preference and read concern. Iteration, `first()`,
  `one()`, `all()` and cursors with `batches()` work as for queries.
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


class AuditEntry(bsonic.Model, collection="audit", write_concern=bsonic.WriteConcern.majority(journal=True)):
    ...


nearby = bsonic.ReadPreference.secondary(max_staleness=timedelta(seconds=120), tags=[{"region": "eu"}])
analytics = client.model(User).with_options(read_preference=nearby)
fresh = await User.find(client).read_concern("majority").all()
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
- `bsonic.WriteConcern(w=..., journal=..., timeout=...)`. Without one, MongoDB's default applies:
  `w: "majority"`, or `w: 1` in some deployments with arbiters
  ([write concern][write-concern]). bsonic does not override it.
- A write that missed its write concern raises `WriteConcernError`. The write may have been
  applied: MongoDB does not undo it when `wtimeout` expires ([write concern][write-concern]).
- In a transaction, only the transaction's settings apply ([section 7](#7-transactions-and-sessions)):
  a model's or repository's give way, and a call's raise `ValueError`.
- The low-level API has the same levels below the model's: a database's and a collection's
  settings (`client.database(name, ...)`, `database.collection(name, ...)`, `with_options()`)
  and a call's, the narrowest one applying, each of the three on its own. A model's defaults
  become its collection's settings, and a query's a call's. Snapshot sessions read with
  `"snapshot"` (the levels around them give way, and a call's other level raises `ValueError`),
  and causally consistent sessions refuse `"available"` and `"linearizable"`
  ([ADR 0013](../adr/0013-read-preference-and-concerns.md)).

## 11. Errors

Every error derives from `bsonic.BsonicError` and has `.retryable`. Errors from the server keep
`.code`, `.code_name` and `.labels`. Messages name models, fields, indexes and collections, never
ids or values: those may be personal data, and messages end up in logs. The errors carry them as
attributes (`.id`, `.document`, `.value`, `FieldError.value`), as dynamoxy's do.

```text
BsonicError
├── ConfigurationError
│   ├── UnsupportedTopologyError          transactions or change streams on a standalone server
│   └── MissingIndexError                 verify_indexes(): a declared index is missing
├── ValidationError                       .errors: tuple[FieldError, ...]
│   ├── DocumentTooLargeError             over MongoDB's 16 MiB
│   ├── InvalidDocumentError              a value BSON cannot hold (collections of dicts)
│   └── DocumentDecodeError               .model, .id, .errors
│       └── ChangeDecodeError             .resume_token
├── DocumentNotFoundError                 .model, .id
│   └── GridFSFileNotFoundError
├── GridFSCorruptFileError                .id, .n
├── InvalidCursorError                    also a ValueError: after() of a cursor that is not a page's
├── FieldNotLoadedError                   also an AttributeError: a field a partial read left out
├── RefNotFetchedError                    also a LookupError: ref.value before a fetch
├── ServerError                           .code, .code_name, .labels, .message
│   ├── ConditionalCheckFailedError       .document
│   │   ├── DocumentAlreadyExistsError
│   │   ├── VersionConflictError          .expected_version
│   │   ├── UniqueConstraintError         .field, .fields, .index, .value
│   │   └── ReferencedError               a "deny" delete rule refused the delete
│   ├── TransactionCanceledError          .cancellation_reasons, .errors
│   ├── TransactionConflictError          retryable; transient after every retry
│   ├── WriteConcernError                 .details
│   ├── WriteError                        a write the server refused (collections of dicts)
│   │   ├── DuplicateKeyError
│   │   └── BulkWriteError
│   ├── IndexConflictError                .index
│   └── CommandError                      any other refusal, with its code
├── BatchWriteError                       .failed, .unsent, .result, .write_concern_error
├── ChangeStreamInvalidatedError          .resume_token
├── NetworkError                          the connection failed (retryable)
│   └── ServerSelectionError              no server to send to
├── OperationTimeoutError                 the client's timeout passed (retryable)
├── WriteOutcomeUnknownError              __cause__, .document; not retryable (section 6.7)
├── AuthenticationError
├── InvalidResponseError                  a reply bsonic cannot read
├── UnsupportedFeatureError               also a NotImplementedError: the in-memory MongoDB refuses it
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
retry until it expires, and bsonic does the same. Reads are retried likewise. A write whose
answer is still missing after that raises `WriteOutcomeUnknownError` on every topology: after a
failed retry, after the timeout, for writes that are not retryable (`update_many()`,
`delete_many()`, every write on a standalone server), and for a commit whose outcome is unknown
at the transaction's deadline. bsonic never sends such a write again by itself. dynamoxy stores a
write id (`_wid`) to settle such outcomes ([dynamoxy ADR 0016][dynamoxy-adr-0016]); bsonic
settles them with the ids and version tokens it writes anyway
([section 6.7](#67-cancellation-and-unknown-outcomes)).

## 12. Events and observability

This is dynamoxy's design with MongoDB's subjects ([ADR 0016](../adr/0016-observability.md);
[the guide](../guides/observability.md) has the details):

- **Events** are logged to `bsonic.*` loggers, and hooks subscribe with `client.on("kind.*")`.
  Kinds that keep dynamoxy's names: `operation.succeeded` (debug), `operation.failed`,
  `operation.slow`, `hook.failed` and `events.dropped`. The driver retries, not bsonic, so a retry
  is `operation.retried`, reported once the operation finished, with its attempts and outcome.
  Kinds that MongoDB adds: `topology.changed` (a replica set lost or found its primary),
  `server.changed`, `pool.cleared`, `transaction.retry`, `change_stream.resumed`,
  `document.skipped` ([section 3.8](#38-undeclared-keys-and-changing-shapes)) and
  `client.close_timed_out` and `operation.cancelled` (a write cancelled after it was sent, and what
  it did: [section 6.7](#67-cancellation-and-unknown-outcomes)); `index.built` is still to come. An
  event that nothing logs or hooks costs one check.
- **OpenTelemetry**, when an SDK is configured (`bsonic[otel]`), turns every command into a
  `CLIENT` span named like `find users`, with the database semantic conventions
  (`db.system.name=mongodb`, `db.namespace`, `db.collection.name`, `db.operation.name`), and
  records the operation duration, the documents returned and written, the bytes moved, retries
  and the connection pools. A transaction is a span of its own. A model operation that sends
  several commands is their parent span (`client._model_span(User, "save")`). The query is never
  recorded: `Telemetry(record_queries=True)`, the query's shape with every value replaced by
  `?`, is not built, since field names can carry values too (a map keyed by email addresses).
- **On demand:** `with bsonic.collect() as usage:` records calls, documents, bytes, retries,
  errors and time in a block, for request logs. `client.metrics()` holds the counters since the
  client started, and each server's connection pool.
- **Middleware:** `client.use(middleware)` wraps every command with its model, database,
  collection and operation name, for example for tenant checks; it can refuse, time or repeat a
  command, never change what is sent.
- Documents, filters, update values and the server's error messages are never logged, traced or
  put in events, records or metrics.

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
schema = bsonic.schema_of(User)  # what the class declares: fields, stored names, indexes (read-only, no I/O)
```

- `ensure_indexes()` creates missing collections, with the model's options (default collation,
  pre- and post-images), the views and time series collections models declare
  ([sections 3.16](#316-views) and [3.17](#317-time-series-collections)), and missing indexes. It drops nothing. A view with another source or pipeline raises
  `CollectionMismatchError` before anything is changed, and is changed in place with
  `modify=True` (`collMod`). A collection under a view's name that is not a view raises it too,
  with or without `modify=True`: MongoDB cannot turn a collection into a view, so it is left as it
  is (rename or drop it, or give the view another name). It compares indexes by name, key
  and options. An index that exists with other options raises `IndexConflictError` before
  anything is changed, naming the index and the option. The exceptions are the options MongoDB
  changes in place (`expireAfterSeconds` and `hidden`, through `collMod`), which `ensure_indexes`
  applies when given `modify=True`. An index with a declared index's keys and options under
  another name is adopted rather than built again, and listed in `report.adopted`.
- MongoDB builds an index while reads and writes go on, locking the collection only briefly at
  the start and the end. On a replica set, the build commits when every data-bearing voting member
  has built it (the default `commitQuorum`), so a voting member that is down can make a build
  hang ([index builds][index-builds]). `createIndexes` returns when the build is done.
- **Run it as a deployment step, not when the application starts**: on a large collection the
  build takes time, and every instance of an application would wait for it. A script of the
  deployment calls `client.ensure_indexes(module="app.models")` (`plan_indexes()` for a dry run),
  and the application checks at start-up that the step ran: `client.verify_indexes()` raises
  `MissingIndexError`, naming the model and the index, when a unique or TTL index is missing
  (`strict=True`: any declared index).

How index changes roll out:

| Change | Steps |
| --- | --- |
| Add an index | Declare it, run `ensure_indexes()`, then deploy the code that relies on it. |
| Remove an index | Hide it (`hidden=True`, which MongoDB applies in place), watch for slow queries, then drop it with `client.model(User).collection.drop_index(name)` and remove the declaration. A hidden index is still maintained and still enforces uniqueness ([hidden indexes][hidden-indexes]). |
| Change an index's keys or options | Declare the new index under another name, build it, deploy, then remove the old one as above. |
| Make an existing field unique | MongoDB cannot build a unique index over duplicates ([unique indexes][unique-indexes]). `collMod` with `prepareUnique` (a `database.command(...)`; a typed `prepare_unique()` is later) makes new duplicates refused, and a `dryRun` conversion reports the documents that still collide. After the data is fixed, `collMod` with `unique: true` converts the index ([convert to unique][convert-to-unique]). |
| Change a TTL | Change `expire_after`, then `ensure_indexes(modify=True)`, which runs `collMod` ([TTL indexes][ttl-indexes]). Shortening it can make many documents expire at once. |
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
4. **Instances without constructors.** For a native model, Rust creates an empty instance and
   fills its slots with the field values and the persistence state. It runs no `__init__`, no
   `__setattr__` and no validation, since the values have the declared types by construction.
   For an exact pydantic model ([section 3.14](#314-pydantic-models)), Rust sets `__dict__`,
   `__pydantic_fields_set__`, `__pydantic_extra__` and `__pydantic_private__`, as
   `model_construct()` does. Pydantic validates the other pydantic models (pydantic-core, also
   Rust), with one call per document from the values that Rust decoded, and
   `validate_reads=True` sends exact models that way too.

   Instance building sits behind one narrow interface in the binding: create an instance, set a
   field, set a pydantic model's state, and read a field for encoding. Both crates keep
   `forbid(unsafe_code)`, so these four functions are safe PyO3 calls (`object.__new__`,
   `object.__setattr__`, `getattr`). In the spike, they decoded 2 to 4.4 times faster than
   PyMongo plus Python. They took 21 to 61% longer than a contained `unsafe` module would have,
   with the class's `tp_alloc` and slot writes at offsets into new instances; that module was
   declined, since a bug in it would crash the process rather than raise
   ([ADR 0018](../adr/0018-no-unsafe-code.md), [performance.md](performance.md#unsafe-in-the-binding)).
5. **The loop stays responsive.** A batch is converted on the event loop's thread, which holds
   the GIL anyway, in steps bounded by a time budget. Between steps, other tasks run, as in
   dynamoxy's asyncio bridge ([dynamoxy ADR 0010][dynamoxy-adr-0010]). bsonic's budget is about
   5 ms rather than dynamoxy's 1 ms: garbage collections run between steps, and 1 ms steps made
   building 26% slower
   ([performance.md](performance.md#the-asyncio-bridge-and-where-conversion-runs)). Outside
   sessions, the next `getMore` is already in flight
   ([section 5.4](#54-pages-batches-and-prefetching)).
6. **Writes in reverse.** An encode plan writes BSON straight from the instance's slots (a
   pydantic model's `__dict__`). Validation already happened on assignment (native models) or in
   pydantic, and model validators run once before the write. `save()` computes its diff in Rust
   ([section 6.1](#61-create-put-save-and-delete)).
7. **What instances cost in memory:** each loaded instance keeps a copy of its document's raw
   bytes for `save()`'s diff and for its undeclared keys, about the size of the document. Reads
   that never save use `read_only()`, `project()` or `raw()`, which keep no copy.

Why Rust plans rather than dynamoxy's generated Python decoder: at thousands of documents, the
cost is the per-field Python work itself (dictionary lookups, calls, checks), and generating
better Python still pays it. With a plan in Rust, what is left per document is allocating the
objects that Python needs anyway.

**Partial and lazy reads** cut decoding where documents are larger than what a request needs:
`only()`, `exclude()`, `project()` and `raw()` ([section 5.5](#55-partial-and-lazy-loading)).

The spike behind these choices, with its numbers and how to reproduce them, is in
[performance.md](performance.md).

**Measuring.** `scripts/benchmark.py` compares bsonic with PyMongo's async client
(`AsyncMongoClient`) on the same server. It measures the client's CPU per call for `get` of one
document, `find` of 100, 10,000 and 100,000 documents of a 10-field model with an embedded
document, `insert` of one, and a batch insert of 1,000, as native models and dicts in bsonic, and
as PyMongo's dicts, dataclasses built from them, and pydantic's `model_validate()` of them. The
target was that building instances should cost no more CPU than PyMongo spends building dicts of
the same documents: native models read 100,000 documents with 251 ms of CPU, against 373 ms for
PyMongo's dicts and 1.07 s for `model_validate()`
([the performance guide](../guides/performance.md)). The target for exact pydantic models that
bsonic's plans read without `validate_reads` was a fraction of `model_validate()`'s CPU: they
read them with 388 ms, and pydantic models that pydantic validates with 470 ms
([ADR 0020](../adr/0020-pydantic-models.md)).
Performance claims in docs and pull requests come from this benchmark, with how it was run.

## 16. Left out on purpose

| Left out | Why |
| --- | --- |
| A synchronous API | bsonic is async, like dynamoxy. Wrapping each call in an event loop would cost the speed that is the point. |
| A client held by the model class | Models hold no client. A default client for calls that pass none, scoped (`bsonic.use(client)`, a context variable) or process-wide (`bsonic.set_default_client(client)`), came with [ADR 0026](../adr/0026-a-default-client-for-model-calls.md); a client passed explicitly always wins. |
| References between documents that load themselves, cascading saves, and cascading deletes that nobody declared | Hidden queries, N+1 reads and unclear consistency. `Ref[...]` fields fetch when asked, many at once with `bsonic.fetch_refs()` ([section 3.6](#36-embedded-documents), [ADR 0034](../adr/0034-references-between-models.md)), and `lookup()` in aggregations says what it reads. A query loads references with the read only when it is asked (`fetch()`, `join()`, [ADR 0042](../adr/0042-references-loaded-with-the-read.md)). Writes save what they are given. A delete deletes what it is given, and what the delete rules that fields of references declare reach (`field(on_delete=...)`, opt-in and applied in one transaction with it, [ADR 0038](../adr/0038-delete-rules-of-references.md)). |
| `set_if_not_exists()` | It needs a pipeline update of `$ifNull` of the field itself; `Order.note.set(Order.note.if_null("x"))` writes it with a typed expression ([section 4.5](#45-aggregation-expressions), [ADR 0051](../adr/0051-pipeline-updates-of-computed-values.md)), which covers updates that read other fields too. |
| Typed conditions on full documents in change streams | A `$match` on looked-up documents can lose its resume token while documents are deleted quickly ([change streams][change-streams]). Filter by operation type, or use `raw_pipeline`. |
| Capped collections | Other access patterns. The dict-level API reaches them. Views and time series collections are no longer left out: models declare them ([sections 3.16](#316-views) and [3.17](#317-time-series-collections), [ADR 0053](../adr/0053-time-series-collections-and-views-declared-on-models.md)). GridFS is no longer left out: buckets on the client (`client.gridfs(...)`) store files as the drivers do, streamed in the core ([ADR 0039](../adr/0039-gridfs-buckets.md), [files guide](../guides/gridfs.md)). |
| Client-side field-level and Queryable Encryption | A large, separate design. |
| `$jsonSchema` validators generated from models | bsonic validates its writes already. Generating a validator for other writers is a later feature. |
| Server-side JavaScript (`$where`, `$function`, `$accumulator`, map-reduce) | Never emitted. Map-reduce is deprecated since 5.0 ([server-side JavaScript][server-js]). |
| `noCursorTimeout`, hedged reads | `noCursorTimeout` leaks cursors when a client dies; hedged reads were removed in 8.1 ([hedged reads][hedged-reads]). |
| MongoDB before 7.0 | bsonic is built and tested against 7.0, 8.0 and 9.0, on every topology. |
| A migration framework | `after_load` hooks and background rewrites (`save()` of each document) cover schema changes, as in dynamoxy. |

## 17. Open questions

Each has a recommendation, which this document assumes until someone decides otherwise.

1. **Transport: the official MongoDB Rust driver, or bsonic's own implementation of the wire
   protocol?** The driver brings server discovery, authentication (SCRAM, X.509, OIDC, AWS),
   TLS, compression, retryable reads and writes, sessions and transactions, all large and
   security-sensitive specifications. **Decided:** the driver, reading raw batches. In the
   spike, its raw batches of 100,000 documents took 43 ms. Fetching and building them into
   models took 242 ms, against 1.12 s through PyMongo ([performance.md](performance.md)).
2. **Static typing of nested paths.** Python's type system cannot turn `Address`'s attributes
   into paths, so `User.address.city` is `Path[Any]` for type checkers, and checked at runtime.
   The alternatives are a mypy plugin, which pyright and pyrefly would not run, or a verbose form
   such as `User.address / Address.city`. **Recommendation:** the runtime check, with typed
   top-level paths, and no plugin. Add the verbose form only if users ask for it.
3. **Validation on reads.** **Decided:** off by default for native models and exact pydantic
   models, since the documents were validated when written and decoding is exact. Pydantic
   models that are not exact are validated on every read, since only validation builds them
   right ([section 3.14](#314-pydantic-models)). `validate_reads=True` validates the others too,
   for collections that other services write; pydantic validates in lax mode, from values that
   Rust decoded exactly ([ADR 0020](../adr/0020-pydantic-models.md)).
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
10. **Lazy fields in the first version.** `field(lazy=True)` would leave the field's slot empty
    and decode it in the model's `__getattr__`, which runs only for empty slots. It cannot work
    for pydantic models, and it complicates the diff. **Recommendation:** leave it out until the
    benchmark shows large, rarely read fields dominating reads that projections do not fix.
11. **Default read concern of transactions.** **Recommendation:** `"snapshot"`, as
    [section 7](#7-transactions-and-sessions) explains, rather than inheriting the client's
    (usually `"local"`).
12. **`check()` on unversioned models.** A check must modify the document to make a concurrent
    writer conflict. The alternative to refusing it is to write a lock key, as the manual's
    example does with `lockId` ([production considerations][transactions-production]), which adds
    a key that other readers see. **Decided:** refuse it with `TypeError` when it is registered,
    and point at `version()` ([ADR 0023](../adr/0023-model-transactions.md)).
13. **Conditional writes in batches on 7.0.** One request each gives every write its own answer;
    one request per collection is faster but can only report how many matched nothing.
    **Decided:** one request for each write other than an insert, sent concurrently, until 7.0 is
    dropped ([ADR 0017](../adr/0017-batch-writes.md)).
14. **Index names.** MongoDB's key-based names let bsonic recognize indexes made by hand, but
    collide when partial filters or collations differ. **Decided:** key-based names for plain
    indexes, and a hash suffix for those with a partial filter or a collation
    ([section 3.11](#311-indexes-declared-on-the-model),
    [ADR 0015](../adr/0015-indexes-declared-on-models.md)), rather than bsonic's own names for
    every index.

## 18. Names: dynamoxy and bsonic

| dynamoxy | bsonic | Why |
| --- | --- | --- |
| `Model`, `Document`, `PydanticModel`, `Attr`, `field()` | the same | |
| `table=` | `collection=` | MongoDB's word |
| `partition_key()`, `sort_key()` | `id_field()` (`_id`), `ShardKey(...)` | MongoDB's primary key is `_id`; the shard key decides placement, not identity |
| `attribute_name=`, `AttributeName` | `stored_name=`, `StoredName` | MongoDB calls them field names, and "field" already means the Python side |
| `GlobalIndex`, `LocalIndex`, `Projection` | `Index` | MongoDB's indexes belong to one collection and are updated with each write |
| `unique=True` with guard items | `unique=True` with a unique index | MongoDB enforces it ([section 3.10](#310-unique-fields)) |
| `entity=`, `type_attribute=` | the same, for subclasses | Polymorphic reads ([section 3.13](#313-polymorphic-models)) |
| `datetime_format=` | none | BSON has a date type |
| `write_ids=`, `_wid` | none | Retryable writes, and the ids and versions bsonic writes ([section 6.7](#67-cancellation-and-unknown-outcomes)) |
| `save()` of a new unversioned instance: `put()` | `create()` | A new instance never overwrites ([section 6.1](#61-create-put-save-and-delete)) |
| `tx.check()`: a condition check | `tx.check()`: a conditional update of the version | MongoDB detects conflicts between writes only ([section 7](#7-transactions-and-sessions)) |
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
| `request.retry`, `request.throttled`, `request.gave_up` | `operation.retried` | The driver retries a command at most once; the event reports the attempts and the outcome when the operation finished |
| middleware `Request.method`, `Request.params` | `Request.operation`, `.command`, `.database`, `.collection`, `.model` | Middleware sees what an operation acts on, never its values, and cannot change what is sent ([ADR 0016](../adr/0016-observability.md)) |
| `Response.stats` (`CallStats`) | `Response.record` (`OperationRecord`) | The record `collect()` keeps, with documents and bytes in place of capacity units |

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
[find-and-modify]: https://www.mongodb.com/docs/v8.0/reference/command/findAndModify/
[find-and-modify-70]: https://www.mongodb.com/docs/v7.0/reference/command/findAndModify/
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
[pep-612]: https://peps.python.org/pep-0612/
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
[update-one-70]: https://www.mongodb.com/docs/v7.0/reference/method/db.collection.updateOne/
[watch]: https://www.mongodb.com/docs/v8.0/reference/method/db.collection.watch/
[write-concern]: https://www.mongodb.com/docs/v8.0/reference/write-concern/
