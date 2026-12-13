# Modeling

A model is a class whose instances are the documents of one collection. Its fields are typed,
validated when they are set, and stored as the BSON types their annotations say. Embedded
documents are classes too.

<!-- check: raises ValidationError -->
```python
from datetime import datetime

import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1)
    age: Attr[int | None] = field(default=None, ge=0)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


user = User(email="Ada@Example.com", name="Ada", age=36)
user.email                                # "ada@example.com": the validator normalized it
user.age = -1                             # ValidationError: age: must be >= 0
User.age                                  # the field's path, for queries and indexes
```

Type checkers know the constructor (which fields are required, and their types), the values on
instances (`user.age` is `int | None`) and the paths on the class (`User.age` is
`Attr[int | None]`), which build conditions and updates ([Queries and updates](queries.md)).
Reading a value runs no Python code: values live in the instance's `__slots__`. The constructor
takes the fields as keyword arguments: each class compiles its own as its first instance is built,
which checks every value as assignment does, and sets a value that its check would keep as it is (a
`str` for a `str` field, an `int` that fits in 64 bits) without running the check. A class may
define an `__init__` of its own that calls `super().__init__(**values)`.

A client's repositories read and write them ([Reading and writing models](repositories.md));
`to_document()` and `from_document()` convert to and from the documents that collections of
dicts take. Pydantic models can be stored the same way: [Pydantic models](pydantic.md).

## Fields

Annotate each field `Attr[T]`, and give it options with `field()`:

| Option | Meaning |
| --- | --- |
| `default=`, `default_factory=` | The value when the constructor gets none, and when a stored document lacks the field. A mutable default (a list, a dict, a document) is copied for each instance. A factory of one parameter gets the validated values of the fields before it (see [Defaults that depend on other fields](#defaults-that-depend-on-other-fields)). |
| `stored_name=` | The key the field is stored under (default: its name). It cannot be empty, start with `$` or contain `.`. |
| `read_names=` | Keys the field was stored under before a rename (see [Changing shapes](#changing-shapes)). |
| `min_length=`, `max_length=` | Lengths of strings, bytes, lists, sets and dicts (of a `Binary`: its data). |
| `subtype=` | For a `bsonic.Binary` field: the binary subtype it accepts, one (`subtype=5`) or several (`subtype=(0, 128)`). |
| `pattern=` | A regular expression that strings must match as a whole. |
| `ge=`, `gt=`, `le=`, `lt=` | Bounds of numbers, dates and other ordered values. |
| `validators=` | Callables `value -> value` that check, and may normalize, a value; they raise `ValueError`. |
| `unique=`, `index=` | Indexes on the field (see [Indexes](#indexes)). |
| `immutable=` | The value cannot change once stored. |
| `store_none=` | `False` leaves the key out of the stored document while the value is `None`; `True` stores a null, where the class says `store_none=False` (see [Leaving None out](#leaving-none-out-of-stored-documents)). |
| `on_delete=` | On a field of references: what a delete of the document it refers to does to the documents that hold it, `"cascade"`, `"nullify"`, `"pull"`, `"deny"` or `"ignore"` (the default; see [Delete rules](#delete-rules)). |
| `hooks=` | With `on_delete="cascade"`, `"nullify"` or `"pull"`: `True` runs the hooks of the documents the rule deletes or changes, which it then reads whole (see [Hooks of the documents a rule reaches](#hooks-of-the-documents-a-rule-reaches)). |
| `owns_files=` | On a field of GridFS file ids: the bucket of the files, which a delete of the document deletes once it is applied, cascades of delete rules included (see [Files that documents own](#files-that-documents-own)). |
| `secret=` | Keep the value out of `repr()`, and out of the reprs of conditions, updates, queries and change descriptions (they show `<secret>`), of page cursors and of paths that API clients choose. |
| `repr=` | Whether `repr()` shows the field (default `True`). |
| `codec=` | How a type bsonic does not store itself is stored (see [Codecs](#codecs)). |
| `discriminator=` | Which field tells the documents of a union apart, or a function that returns the class of a stored document (see [Unions](#unions)). |
| `chosen_by=` | For a union of documents whose member another field of the same document chooses: that field and the member of each of its values, `("layout", {"grid": Grid, "stack": Stack})` (see [A member chosen by another field](#a-member-chosen-by-another-field)). |
| `description=` | Documentation. |

Defaults go in `field(default=...)`: a bare `= 0` works at runtime, but type checkers refuse
it. A field without a default is required. `X | None` makes `None` a value, not a default:
`age: Attr[int | None]` is required (pass `None`), and a stored document without it reads as
`None`.

### Defaults that depend on other fields

A `default_factory` with one parameter gets a dict of the validated values of the fields declared
before it, as pydantic's `default_factory=lambda data: ...` does. `field()`, `bsonic.id_field()` and
`bsonic.ttl()` take both forms; a factory with more required parameters is refused when the field
is declared:

<!-- check: alone -->
```python
from datetime import UTC, datetime, timedelta

import bsonic
from bsonic import Attr


class Subscription(bsonic.Model, collection="subscriptions"):
    starts_at: Attr[datetime]
    months: Attr[int] = bsonic.field(default=1)
    ends_at: Attr[datetime] = bsonic.field(
        default_factory=lambda values: values["starts_at"] + timedelta(days=30 * values["months"])
    )
    expires_at: Attr[datetime] = bsonic.ttl(default_factory=lambda values: values["ends_at"] + timedelta(days=60))


plan = Subscription(starts_at=datetime(2026, 1, 1, tzinfo=UTC), months=3)
assert plan.ends_at == datetime(2026, 4, 1, tzinfo=UTC)
assert Subscription(starts_at=plan.starts_at, ends_at=plan.starts_at).months == 1  # a given value wins
```

The factory runs when the constructor gets no value for the field; its result is validated like a
given value (the field's constraints and validators apply). It is not called when an earlier field is
invalid (that field's errors are reported, as pydantic does), and its dict holds the fields declared
before it that the constructor takes, the id first (not the fields that bsonic sets on writes). A stored document that lacks the field reads it from the
factory too, with the values the document holds (a default of an earlier field included); a field
the document has is read as stored. Copies (`copy.copy()`, `copy.replace()`) keep the values as they
are and run no factory, so changing `months` does not move `ends_at`.

Every other annotation in a model's body is refused, since type checkers would take it for a
constructor argument: class attributes are `ClassVar[...]`, and other instance attributes need a
slot (`__slots__ = ("_cache",)`). Field names cannot start with `_` (use `stored_name=` for
such keys), nor be a name of the model API (`save`, `find`, `copy`, ...).

### Leaving None out of stored documents

An optional field that is `None` is stored as a null by default. Some applications and other
readers of the collection prefer a missing key (smaller documents, `$exists` queries that mean
"has a value", sparse indexes). Say so with the class keyword `store_none=False` (every optional
field of the class), or `field(store_none=False)` (one field; `store_none=True` keeps the null of a
field in such a class). In a pydantic model the per-field option is the marker
`Annotated[str | None, bsonic.StoreNone(False)]`.

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Profile(bsonic.Model, collection="profiles", store_none=False):
    name: Attr[str]
    nickname: Attr[str | None] = field(default=None)
    bio: Attr[str | None] = field(default=None, store_none=True)  # this one stores its null


ada = Profile(name="Ada")
assert "nickname" not in ada.to_document()
assert ada.to_document()["bio"] is None
```

What it does:

* Creates and writes of whole documents (`create()`, `put()`, `save()`, batches, transactions) write
  no key for a `None`. `save()` of an instance whose field became `None` removes the key (`$unset`),
  and `Profile.nickname.set(None)` in an update is an `$unset`, so a delete rule `on_delete="nullify"`
  removes the key too. Upserts insert no key for a `None`, and `set_on_insert(None)` of such a
  field is refused (there is nothing to insert).
* Reads give `None` for a missing key (the field's default), exactly as for a stored null, and a
  document that holds a null reads the same. `save()` of such a document unchanged writes nothing:
  stored nulls stay until the field is written. `Profile.nickname == None` matches both a null and
  a missing key (MongoDB's equality with null), `!= None` neither; `exists()` is false for a
  missing key and true for a null, so mixed collections need `== None`, not `not_exists()`.
* It concerns fields: a `None` inside a list or a dict, or a field of an embedded document
  (which declares its own `store_none=`), is stored as it is. A subclass inherits the keyword
  (`store_none=True` turns it off for it), and `schema_of()` shows the choice (`store_none` of the
  model and of each field).
* Fields that cannot be `None` are not affected by the class keyword, and the field option
  refuses them, the id, and any field whose default is not `None` (a key left out would read as
  that default): the class is refused when it is created, with the field to change. In a pydantic
  model the field also needs `= None`, since pydantic requires `str | None` without a default.
* Unique and partial indexes need nothing: bsonic's unique index of an optional field already
  leaves out documents with no value (a `$type` partial filter), a missing key is that.
  A partial filter of your own that selects the nulls of such a field (`{"$type": "null"}`) would
  index nothing, so the class is refused; `{"$exists": true}` selects the documents that have a value.

### Types

A field's annotation decides how its values are stored:

| Annotation | Stored as | Assignment also takes |
| --- | --- | --- |
| `str` | string | `str` subclasses (`StrEnum` members), stored as `str` |
| `int` | 32- or 64-bit integer | `IntEnum` members (as `int`) |
| `float` | double | `int` (when a double holds it exactly: every integer up to 2**53) |
| `Decimal` | decimal128 | `int` |
| `bool` | boolean | |
| `bytes` | binary (subtype 0) | `bytearray`, `memoryview` |
| `bsonic.Binary` | binary of the value's subtype (0 to 255), read back as a `Binary` with the subtype it was stored with | |
| `datetime` | UTC datetime | aware datetimes in any time zone (converted to UTC) |
| `date` | UTC datetime at midnight | |
| `timedelta` | 64-bit integer of milliseconds | |
| `UUID` | binary (subtype 4) | its text |
| `bsonic.ObjectId` | ObjectId | its 24 hexadecimal digits |
| an `Enum` of `str`, `int` or `bool` values | the member's value | the value (of its type: `True` is not `1`) |
| `Literal["a", "b"]` | the value | |
| `list[T]`, `tuple[T, ...]` | array | lists and tuples |
| `set[T]`, `frozenset[T]` | array | lists, tuples, sets and frozensets (sets refuse duplicates when read) |
| `dict[str, T]` | document | any `Mapping` with `str` keys |
| a `bsonic.Document` class | document | |
| `bsonic.Ref[M]`, a reference to a document of the model `M` | `M`'s id, as `M`'s id is stored | an `M` instance, or its id ([References](#references-between-models)) |
| `X \| None` | `X`, or null | |
| `X \| Y` | `X` or `Y` | |
| `bsonic.geo.Point`, `bsonic.geo.Polygon`, ... | GeoJSON object ([GeoJSON values](#geojson-values)) | its GeoJSON object, as a mapping |
| `Any`, `bsonic.JsonValue` | any BSON value, as the client decodes it | |

A recursive type alias of your own (`type Tree = int | list[Tree]`) is refused in a native model,
whose fields bsonic checks without recursion: declare `Attr[bsonic.JsonValue]`, or a
`bsonic.Document` with a field that holds a list of its own class. A pydantic model stores one as
pydantic dumps it ([pydantic models](pydantic.md)).

Datetimes must be aware (`datetime.now(UTC)`), and like timedeltas they keep milliseconds, as
BSON does: an instance holds what a read returns (assigning a field normalizes it, and a write does
the same for a list or dict edited in place, such as `item.times.append(moment)`, or an `int` in a
`list[float]`; a `save()` that finds nothing to send writes nothing and leaves the instance as it is). Integers fit in 64 bits; larger ones go in a
`Decimal` or a `str`. Keys of dicts cannot be empty, start with `$` or contain `.`, since MongoDB
would read them as operators or paths, and neither can the keys of `Any` values: writing such a
value raises `InvalidDocumentError`. Another writer may have stored such a key (MongoDB 5.0 and
later allow them: hostnames and URLs as keys): the document reads, and `save()`, `update()` and
`put()` of the instance write it back with the keys it holds, in the places it holds them, so that
its other fields can still change; a new key like those is refused.

A stored document is checked as it is read: a value of another type makes the read raise
`DocumentDecodeError`, which names the field and the stored BSON type. A read takes what other
writers store for the same value: a whole double in an `int` field, an integer in a `float` or
`Decimal` field (when it is exact).

### GeoJSON values

`bsonic.geo` holds GeoJSON geometries, stored as GeoJSON objects (`{"type": "Point",
"coordinates": [10.75, 59.91]}`), which MongoDB's geospatial queries and 2dsphere indexes read:
`Point`, `MultiPoint`, `LineString`, `MultiLineString`, `Polygon` and `MultiPolygon`, and
`Geometry`, any of them.

<!-- check-setup
from bsonic import Attr, field, geo
-->
<!-- check: alone, raises ValueError -->
```python
class Shop(bsonic.Model, collection="shops"):
    name: Attr[str]
    location: Attr[geo.Point]
    area: Attr[geo.Geometry | None] = field(default=None)


square = geo.Polygon([(10.7, 59.9), (10.8, 59.9), (10.8, 60.0), (10.7, 60.0), (10.7, 59.9)])
oslo = geo.Point(longitude=10.75, latitude=59.91)  # keywords: a swapped pair would still validate
shop = await Shop.create(client, name="corner", location=oslo, area=square)
assert shop.location.longitude == 10.75
assert geo.Geometry.from_geojson({"type": "Point", "coordinates": [10.75, 59.91]}) == shop.location
geo.Polygon([(0, 0), (1, 0), (1, 1)])  # ValueError: the exterior ring needs at least 4 positions, got 3
```

A geometry is an immutable value, checked as it is made: positions are a longitude from -180 to 180
and a latitude from -90 to 90, in that order (GeoJSON's, and MongoDB's), as finite numbers, which
are stored as doubles; a line has two different positions or more, and a polygon's rings four or
more, three of them different and the last the same as the first (its holes follow its exterior
ring: `geo.Polygon(exterior, *holes)`). A position is a `Point`, a tuple or a list of two numbers,
so the positions of a JSON body (`list[list[float]]`) go in as they are.
Fields take a geometry or its GeoJSON object as a mapping, and a field of `geo.Point` refuses other
geometries; a read checks the stored value the same way. Positions have two coordinates: an
altitude is refused, since MongoDB's queries ignore it. A `bbox` member, which other tools write
and MongoDB ignores, is read and left out: a write of the value stores none. MongoDB also checks a polygon's edges on
a sphere as it stores one in a 2dsphere index, and refuses edges that cross each other: bsonic does
not, and such a write raises the server's error.

The classes declare their codec themselves ([Codecs of types](#codecs-of-types)), so they work in
pydantic models and in documents without a model too (`collection.insert_one({"where":
geo.Point(1, 2)})`), and pydantic's JSON schemas and JSON output take their GeoJSON form.

### Validation

Values are validated when an instance is constructed and when a field is assigned. A
`ValidationError` lists every problem in `.errors`, one `FieldError(path, message, value)` each.
Messages never quote values (they may be personal data), and mask the keys of dicts:

<!-- check -->
```python
try:
    User(name="", age=-1)  # type: ignore[call-arg]  # ty: ignore[missing-argument]
except bsonic.ValidationError as error:
    for problem in error.errors:
        print(problem.path, problem.message)  # email is required; name must have a length of ...
```

Rules across fields are methods marked `@bsonic.validator`. They run after the fields are
checked, on construction, in `instance.validate()` and before each write (`create()`, `save()`,
`put()`), and raise `ValueError`; a write of an instance they refuse raises `ValidationError` and
sends nothing:

<!-- check-setup
from datetime import datetime

from bsonic import Attr
-->
<!-- check: alone -->
```python
class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[datetime]
    ends: Attr[datetime]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")
```

Methods that run around writes and after reads, rather than check rules, are hooks
(`@bsonic.before_save`, `after_update`, `after_load`, ...; [Hooks](repositories.md#hooks); a
client's hooks for many models are [hooks of the client](repositories.md#hooks-of-the-client)). A
method may carry several hook decorators, and runs for each event they name; a validator is a
validator only.

Assigning checks the assigned field only; `validate()` checks every field again (a list appended
to after validation, say) and the model validators. An assignment that breaks a rule across fields
(`booking.ends = booking.starts`) is refused when the instance is next written.

These rules guard the writes that hold the whole document (`create()`, `save()`, `put()`), and an
`update()` of an instance whose actions all set or remove fields (`Booking.ends.set(...)`,
`.remove()`, paths into embedded documents): it runs them on the instance with those values
applied, as assigning the fields and calling `save()` would, and a rule that refuses raises
`ValidationError` and sends nothing. They see the instance's view of the document, as before
`save()`. Other updates are applied by the server without them, since only the server knows what
they store: increments and other actions (`increment()`, `append()`, ..., or one of them next to a
`set()`), pipelines, updates by id, `update_many()` and `find_one_and_update()`. Put a rule those
must keep in `condition=`, which the server checks in the same write ([Conditions as business
rules](constraints-and-concurrency.md#conditions-as-business-rules)), or change the instance and
`save()` it.

<!-- check: script -->
```python
import asyncio

import bsonic
from bsonic import Attr


class Slot(bsonic.Model, collection="slots"):
    starts: Attr[int]
    ends: Attr[int]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


async def main() -> None:
    async with bsonic.testing.memory_client() as client:
        slot = await Slot.create(client, starts=9, ends=10)
        try:
            await slot.update(Slot.ends.set(8))  # a set: the rules run, and nothing is sent
        except bsonic.ValidationError as error:
            print(error)  # Slot is invalid: ends must be after starts
        await slot.update(Slot.starts.increment(5))  # only the server knows the result: applied
        assert (slot.starts, slot.ends) == (14, 10)
        await slot.update(Slot.ends.set(20), condition=Slot.starts < 20)  # the server checks it


asyncio.run(main())
```

Reads do not validate again: what bsonic wrote was validated, and decoding checks every type
exactly ([Changing shapes](#changing-shapes)), so a read keeps values as they were stored. For a
collection that other programs write too, the class keyword `validate_reads=True` validates each
document read as constructing the instance would (constraints, `validators=`, embedded documents
and `@bsonic.validator` methods), and keeps the values its validators return. A document that
fails to validate is a `DocumentDecodeError`, which queries raise, skip or replace as
`on_decode_error=` says ([Documents that do not fit](repositories.md#documents-that-do-not-fit)):

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class Signup(bsonic.Model, collection="signups", validate_reads=True):
    email: Attr[str] = field(validators=(str.lower,))
    age: Attr[int] = field(ge=13)
```

## The id

Every model has an id, stored as `_id`. By default it is the field `id`: a new `ObjectId` for each
new instance. A model redeclares it for another type:

<!-- check-setup
from uuid import UUID, uuid4

from bsonic import Attr
-->
<!-- check: alone -->
```python
class Country(bsonic.Model, collection="countries"):
    id: Attr[str] = bsonic.id_field()  # a natural key: required in the constructor


class Device(bsonic.Model, collection="devices"):
    id: Attr[UUID] = bsonic.id_field(default_factory=uuid4)
```

Any one field can be the id instead, by name: `bsonic.id_field()` on it, or `field(stored_name="_id")`
(`Annotated[..., bsonic.Id()]` or `bsonic.StoredName("_id")` on a pydantic model). The model then
has no field `id`, and a field named `id` that it declares is an ordinary one, stored as `id`:

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check -->
```python
class Product(bsonic.Model, collection="products"):
    sku: Attr[str] = bsonic.id_field(min_length=3)  # stored as _id
    name: Attr[str]


class Account(bsonic.Model, collection="accounts"):
    internal_id: Attr[bsonic.ObjectId] = field(stored_name="_id", default_factory=bsonic.ObjectId)
    id: Attr[str] = field(unique=True)  # the application's id: a field with a unique index


lamp = await Product.create(client, sku="lamp", name="Lamp")
assert await Product.get(client, "lamp") == lamp  # get() takes the id, whatever its name
lamps = await Product.find(client, Product.sku >= "l").sort(Product.sku).all()  # {"_id": {"$gte": "l"}}
account = await Account.create(client, id="acc-1")
assert await Account.find(client, Account.id == "acc-1").one() == account  # the field id, by its index
```

Everything that knows the id follows the field: `get()`, `batch_get()`, `ids()`, the filters of
writes, batches and transactions, partial reads (which always read it), page cursors, shard keys,
change events and the in-memory MongoDB. On such a model `Product.id` and `lamp.id` raise
`AttributeError` that names the id: there is no alias, so `id` means one field on every model.

An id cannot be `None`, `Any` or an array, cannot change once stored, and takes no `unique=True` or
`index=True` (MongoDB's `_id` index is both). A model has one id: two fields declared the id, or a
subclass that declares another, raise `TypeError` when the class is created.

Type checkers see the inherited id as `Any`, so that models can redeclare it; a model that wants its
ObjectId typed redeclares it too: `id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`.
They know the id only by the name `id`: on a model whose id has another name they still accept
`Product.id` and `Product(id=...)`, which fail when they run. For the same reason `ids()` is typed
`list[Any]`, since `id` may be an ordinary field; given the id's path, it is typed by the id's field:
`await Account.find(client).ids(Account.internal_id)` is a `list[ObjectId]` (a path that is not the
id raises `TypeError`). [ADR 0030](../adr/0030-the-id-under-any-name.md) and
[ADR 0031](../adr/0031-inferred-discriminators-and-typed-ids.md) have the reasons.

## Fields that bsonic sets

`bsonic.created_at()` and `bsonic.updated_at()` declare datetimes set when the document is first
written and on every write (stored as BSON dates, or as epoch milliseconds with
`codec=bsonic.EpochMillisCodec()`, [below](#datetimes-as-epoch-milliseconds)); `bsonic.version()` declares a random token (`Attr[str]`) that every
write replaces, for optimistic locking. The constructor does not take them, and reading one
before the first write raises `FieldNotLoadedError` (an `AttributeError`). `bsonic.ttl()`
declares the datetime that expires the document.

## Stored properties

A method marked `@bsonic.stored` is a property whose value is stored with the document: every
write computes it and stores it under its name, so that conditions, sorts and indexes reach it.
It takes the options of a field's index and name (`unique=True`, `index=True`,
`stored_name="..."`):

<!-- check-setup
import re

from bsonic import Attr, field
-->
<!-- check -->
```python
class Article(bsonic.Model, collection="articles"):
    title: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)

    @bsonic.stored(unique=True)
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.title.lower()).strip("-")


article = await Article.create(client, title="Typed models, fast reads")
assert article.slug == "typed-models-fast-reads"  # computed by the property
found = await Article.find(client, Article.slug == "typed-models-fast-reads").one()
assert found.id == article.id
article.title = "Typed models"
await article.save()  # writes title and slug, since slug reads title
assert await Article.find(client, Article.slug == "typed-models").count() == 1
```

- **The type** is the method's return annotation: the value is checked as a field of that type
  is, and a write whose property returns what the type refuses raises `ValidationError`. Type
  checkers see `Article.slug` as `Attr[str]` and `article.slug` as `str`.
- **Reads do not assign the stored value**: the property computes it again from the fields, so
  an instance never holds a value that disagrees with them. A stored value that the property
  would now compute differently (the method changed, or the document was stored before it
  existed) stays until a write stores it again: `put()` writes every field, `save()` only what
  changed.
- **`save()` writes it** whenever its value differs from what the property computes for the
  document as read, which it does when a field it reads changed; `bsonic.changed()` lists it then.
- **`update()` of an instance** computes it from the instance, with the values that the update's
  `set()` and `unset()` actions give the fields it reads, and adds it to the same atomic update.
  An action that changes a field it reads in a way bsonic cannot compute (an increment, an
  element appended) is refused: set the whole field, or change it on the instance and `save()`
  it. Without a version (`bsonic.version()`) to check, the update holds only while the other
  fields it reads hold the instance's values (`ConditionalCheckFailedError` otherwise). bsonic
  tells which fields a property reads by running it on a stand-in of the instance that records
  them; a property that needs the instance itself counts as reading every field.
- **Writes that do not hold the document are refused** for a model with stored properties, or
  whose subclasses (polymorphic models) have some:
  `update()` by id, `update_many()`, `find_one_and_update()` and `get_or_create()` raise
  `ValueError` before any request, since bsonic cannot compute the values. The collection's own
  methods write what they are given.
- **Partial reads**: `only()` refuses a stored property (name the fields it reads), and an
  instance that `only()` or `exclude()` read computes it from the fields it holds;
  `save()` and `update()` of a partial instance raise `FieldNotLoadedError` when a stored
  property reads a field it lacks (bsonic cannot tell what else it reads), and `changed()`
  leaves such a property out. `project()` reads the stored value into a field of the smaller class.
- The constructor does not take a stored property, assigning it raises `AttributeError`, and
  `to_document()` and `to_dict()` include it. Models have stored properties, embedded documents
  none: a `bsonic.Document` (or a pydantic model a model embeds) that declares one raises
  `TypeError`.

Pydantic models mark a `@computed_field` the same way ([pydantic models](pydantic.md)).
[ADR 0033](../adr/0033-stored-properties-and-change-tracking.md) has the reasons.

## Embedded documents, lists and dicts

A `bsonic.Document` class is stored as an embedded document. Documents nest, in lists and in
dicts, up to MongoDB's 100 levels (a deeper write raises `InvalidDocumentError`, and so does an
update action whose value would nest deeper at its path: `Order.lines.each().meta.set(value)`
counts the levels above `meta`), and have the same fields, validation and methods as models,
without a collection or an id. A stored document nested deeper than that (another writer's) is a
`DocumentDecodeError` of its own when a model reads it, which `on_decode_error()` applies to.

### Unions

A union's members must be stored as different BSON types, so that a stored value says which one
it is: `int | str` works, `int | timedelta` (both stored as integers) is refused when the class
is created. Documents are all stored as documents, so a union of document classes needs a
discriminator: a field that each class declares as a `Literal` of one value, a value of its own in
each. When the members have one such field, under the same name, it is the discriminator:

<!-- check-setup
from typing import Literal

from bsonic import Attr, field
-->
<!-- check -->
```python
class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Drawing(bsonic.Model, collection="drawings"):
    shapes: Attr[list[Circle | Square]] = field(default_factory=list)  # told apart by kind
    main: Attr[Circle | Square | None] = field(default=None, discriminator="kind")  # the same, named


drawing = await Drawing.create(client, shapes=[Circle(radius=1), Square(side=2)])
read = await client.model(Drawing).get_or_raise(drawing.id)
assert isinstance(read.shapes[1], Square)  # stored as {"kind": "square", "side": 2.0}
assert await Drawing.find(client, Drawing.shapes.contains(Square(side=2))).count() == 1

# A field of one member changes where the union holds that member: here the circles alone.
read = await client.model(Drawing).update(read, Drawing.shapes.each().radius.set(3))
assert read.shapes == [Circle(radius=3), Square(side=2)]
```

`discriminator=` names the field, and a union whose members have several such fields (a `kind`
and a `version` that differ in each) must name one; without one, or with a field whose value
repeats or that is stored under different names, the union is refused when the class is created.
Reads, writes and conditions do the same with the field inferred as with it named: a stored
document is read as the member its value names, and one with another value, or none, fails to read
with `DocumentDecodeError`. The discriminator applies to the union wherever it is in the field:
alone, in a list or a dict, or with `| None`. An update action on a field that only some members
declare (`Drawing.main.radius.set(2)`) changes the documents whose union is such a member: its
guard in the update's filter checks the stored discriminator, so an update of one document that
holds another member raises `ValidationError` (set the union whole to change the member), and
`update_many()` leaves such documents as they are; through `each()` or `where()`, the array filter
takes the elements that are such a member. Fields that every member declares take no such guard.

Documents stored without such a field (written by another application, or before the union
existed) are told apart by a function: `discriminator=` takes one that returns the class of a stored
document, given it as a dict of its stored names and values. Nothing is stored to tell the members
apart, a document the function gives no member of fails to read with `DocumentDecodeError` (as
does one the function raises on, an `Exception` other than `MemoryError`: the error's message names
its class, and the exception itself is the error's `__cause__`, since its text may quote the
document), and a write calls the function too, with the document it is about to store, and refuses an instance that
would read back as another member (a `ValidationError` naming the field), as an update action does
with the value it stores when it is built (`Sketch.marks.push(...)`; conditions are not checked, so
a filter still finds documents stored in a form to repair). An update action of a part of a member
(`Sketch.marks[0].length.set(3)`, `remove()`, `increment()`) could make it read back as another
member, or as none, so it is refused when it is built: set the member whole
(`Sketch.marks[0].set(Line(length=3))`), or change the instance and `save()` it, which checks what
it stores; conditions on the parts (`Sketch.marks[0].length > 1`) are fine. The members' class names
are told apart in messages, so two members may not share one:

<!-- check: script -->
```python
import asyncio
from typing import Any

import bsonic
from bsonic import Attr, field
from bsonic.testing import memory_client


class Line(bsonic.Document):
    length: Attr[float]


class Dot(bsonic.Document):
    x: Attr[float]
    y: Attr[float]


def mark_of(document: dict[str, Any]) -> type:
    return Line if "length" in document else Dot


class Sketch(bsonic.Model, collection="sketches"):
    marks: Attr[list[Line | Dot]] = field(default_factory=list, discriminator=mark_of)


async def main() -> None:
    async with memory_client() as client:
        sketch = await Sketch.create(client, marks=[Line(length=2), Dot(x=1, y=1)])
        read = await client.model(Sketch).get_or_raise(sketch.id)
        assert isinstance(read.marks[0], Line)  # stored as {"length": 2.0}


asyncio.run(main())
```

### A member chosen by another field

When another field of the document that holds the union says which member it is (a `layout`
beside the `content`), `chosen_by=` names that field and the member of each of its values. The
field is declared before the union, as a `Literal` or an enum (not optional), and every value of it
names a member, each member chosen by at least one value; the class is refused when it is created
otherwise. Nothing more is stored: the members may store the same keys. The field may also be an
`int` or a `str` (a schema version stored as an integer, below), whose values are then the
mapping's keys, which must be of its type.

<!-- check: script -->
```python
import asyncio
from typing import Literal

import bsonic
from bsonic import Attr, field
from bsonic.testing import memory_client


class Grid(bsonic.Document):
    size: Attr[int] = field(default=1)


class Stack(bsonic.Document):
    size: Attr[int] = field(default=1)


class Page(bsonic.Model, collection="pages"):
    layout: Attr[Literal["grid", "stack"]]
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))


async def main() -> None:
    async with memory_client() as client:
        page = await Page.create(client, layout="stack", content=Stack(size=2))
        read = await client.model(Page).get_or_raise(page.id)
        assert isinstance(read.content, Stack)  # stored as {"size": 2}, chosen by layout

        page.layout = "grid"  # the content is still a Stack
        try:
            await page.save()
        except bsonic.ValidationError as error:
            print(error)  # content: a Stack, but layout chooses Grid: ...
        page.content = Grid(size=2)
        await page.save()

        # An update sets both, or one alone if the stored document agrees with it.
        await client.model(Page).update(page, Page.layout.set("stack"), Page.content.set(Stack()))
        await client.model(Page).update(page, Page.content.set(Stack(size=3)))


asyncio.run(main())
```

- **Reads** take the field's stored value wherever it is in the document (before or after the
  union; an old name in `read_names` too), and its default where a document lacks it. A document
  whose value chooses no member, or that has none and no default, fails to read with
  `DocumentDecodeError` naming both fields and the value's type (the value, which may come from a
  request, is in the `FieldError`'s `.value`; messages never quote it).
- **Writes** of an instance (`create()`, `put()`, `save()` where it changes either field, in
  repositories, batches and transactions) and update actions that store a whole holder
  (`Board.main.set(Panel(...))`) refuse a member that the field's value does not choose, with a
  `ValidationError` that says what to set.
- **Update actions** set the two with `set()` (or both with `set_on_insert()`): together, their
  values must agree; alone, the update's filter guards it with the stored field (read as reads
  read it: under an old name of `read_names` too, or as its default), so a document whose stored
  member would no longer be the one it chooses is not changed (`ValidationError` from an update of
  one document). Other actions on either, a computed value, `set_on_insert()` of the union alone
  and one alone through `each()` are refused, and so is an upsert that would insert the union
  beside the field as the instance or its default has it. An upsert that sets the field alone with
  `set_on_insert()` inserts the union as the instance or its default has it (`None` takes any
  value), checked against the field's value; one that sets it alone with `set()` is refused, since
  a document that its guard skips would be inserted again. An action on a field of some members
  alone (`Page.content.columns.set(3)`, were `columns` a field of `Grid` only) is guarded by the
  field too, as a discriminator guards it in [Unions](#unions): a document whose `layout` chooses
  `Stack` is not changed, and through `each()` or `where()` only the elements whose field chooses
  such a member are.
  An upsert's filter may give either by an equality, which MongoDB copies into the document it
  inserts (`update_many(Page.layout == "stack", Page.content.set(Stack()), upsert=True)`, where
  `set_on_insert()` of the other alone is fine too): the values must agree, or the call is refused
  before anything is sent.
- **Partial reads** read both or neither: `only(Page.content)` reads `layout` with it and
  `only(Page.layout)` reads `content`, and the unions that `layout` also chooses (so that a `save()`
  checks them together), and `exclude()` of
  one alone is refused. `distinct(Page.content)` is refused (a value alone cannot tell), and in a change
  stream's update description a changed `content` is as stored (a dict); `change.new` is typed.
- **In an embedded document** the field and the union are fields of that document
  (`panels: Attr[list[Panel]]`, each `Panel` with its own `layout` and `content`).
- `bsonic.schema_of(Page).fields["content"].chosen_by` is `("layout", {"grid": Grid, "stack":
  Stack})`. Pydantic models declare it with `bsonic.ChosenBy(...)` ([pydantic](pydantic.md)).

A field of an `int` or a `str` chooses as a `Literal` of the mapping's keys would, while its type
stays what it stores (a new version adds a key and a member, and `bsonic.strawberry` shows the
field as an `Int`). Its other values choose no member: a stored document that holds one fails to
read with `DocumentDecodeError`, as an unknown tag does, and a write of an instance or an update
that sets one is refused with a `ValidationError` or a `ValueError` that gives the values that
choose. A default of the field is one of the keys, or the class is refused when it is created; a
stored whole double (`2.0`, as some writers store integers) chooses as the int it holds. Each key
goes through the field's own validation when the class is created (its bounds, constraints and
validators; a pydantic model's validator of the field): a key it refuses (`0` of a field with
`ge=1`) or changes (`"A"` of a field that lowercases) would never choose its member, and the class
is refused with a `TypeError` that names the key.

<!-- check: alone -->
```python
from typing import Annotated

import pydantic

import bsonic


class ShippingV1(pydantic.BaseModel):
    street: str


class ShippingV2(pydantic.BaseModel):
    street: str
    country: str = "SE"


class Shipment(bsonic.PydanticModel, collection="shipments"):
    schema_version: int = pydantic.Field(default=2, ge=1)
    address: Annotated[ShippingV1 | ShippingV2, bsonic.ChosenBy("schema_version", {1: ShippingV1, 2: ShippingV2})]


shipment = await Shipment.create(client, address=ShippingV2(street="Main St"))
await client.collection("shipments").insert_one({"_id": bsonic.ObjectId(), "schema_version": 1, "address": {"street": "Old Rd"}})
old = await Shipment.find(client, Shipment.schema_version == 1).one()
assert isinstance(old.address, ShippingV1)
old.schema_version = 3  # chooses no member
try:
    await old.save()
except bsonic.ValidationError as error:
    print(error)  # ... schema_version is an int that chooses no member of ShippingV1 | ShippingV2
```

## References between models

A field annotated `bsonic.Ref[Customer]` refers to a `Customer` document: it stores the customer's
id, in the exact type of `Customer`'s id (an `ObjectId` for bsonic's default id, or the field a
model declares its id, such as a `str` SKU), and holds a `bsonic.Ref`. Lists of references and
optional ones work as other types do, and so do references in embedded documents.

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check -->
```python
class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]


class Label(bsonic.Model, collection="labels"):
    slug: Attr[str] = bsonic.id_field()


class Purchase(bsonic.Model, collection="purchases"):
    customer: Attr[bsonic.Ref[Customer]] = field(index=True)
    labels: Attr[list[bsonic.Ref[Label]]] = field(default_factory=list)
    gift_for: Attr[bsonic.Ref[Customer] | None] = field(default=None)


ada = await Customer.create(client, name="Ada")
await Label.create(client, slug="gift")
purchase = await Purchase.create(client, customer=bsonic.Ref(ada), labels=[bsonic.Ref(Label, "gift")])
# stored as {"_id": ..., "customer": ObjectId(...), "labels": ["gift"], "gift_for": None}
assert purchase.customer.id == ada.id
bought = await client.model(Purchase).get_or_raise(purchase.id)
customer = await bought.customer.fetch()  # Customer | None: one read, when asked
assert customer == ada
assert bought.customer.value == ada  # what the fetch found, kept on the reference
```

A reference is built from an instance, `bsonic.Ref(ada)`, or from a model and an id,
`bsonic.Ref(Customer, ada_id)`; the id is checked against the type of the model's id, so
`bsonic.Ref(Customer, "x")` raises `ValueError`. A field also takes the instance or the id itself
when it is assigned (`Purchase(customer=ada)`, `purchase.customer = ada_id`), and checks them the
same way, with `ValidationError` for an instance of another model or an id of another type. Type
checkers take a `Ref` there: they see the field's type, so typed code writes `bsonic.Ref(ada)`.

A reference has:

* `ref.id`: the id (`Any` to type checkers, which know a model's id only by the name `id`,
  [ADR 0030](../adr/0030-the-id-under-any-name.md)), and `ref.model`, the model. `ref.key` is the
  same stored `_id` under a name no model takes: on a target that keeps its `_id` in a field of
  another name and declares a field named `id` (`pk: Attr[ObjectId] = bsonic.id_field(...)` beside
  `id: Attr[str]`), `ref.id` raises `AttributeError`, since the reference does not hold that field:
  `ref.key` is the `_id`, and `ref.value.id` the field once the reference is fetched. Code that
  handles references to any model reads `ref.key`.
* `await ref.fetch()`: reads the document, `Customer | None`; a reference whose document was
  deleted reads `None`, never an error. It reads through the client passed
  (`await ref.fetch(client)`, or a session), else the client or session that read the document
  holding the reference (a reference built from an instance: the client that read or wrote that
  instance), else the current default client ([`bsonic.use()` and
  `bsonic.set_default_client()`](repositories.md)); without any, it raises `TypeError` before
  any I/O.
* `ref.value`: what the last fetch found (`None`: no document), without I/O. A reference that
  nothing fetched raises `bsonic.RefNotFetchedError` (a `LookupError`); `ref.fetched` tells
  which. A reference built from an instance holds that instance.

**Written first.** A reference may be built from an instance that was never written, but a write
of a model that holds one (`create()`, `put()`, `save()`, `update()` with a `set()` or an append of
it, `batch_writer()`, `transaction()`) raises `ValidationError` before any I/O, naming the field
(`customer: refers to an instance of Customer that was never written: create() it first`), so that
no document stores an id nobody wrote. An instance counts as written when a repository read or
wrote it, when the same batch or transaction writes it (queued before or after the write that
refers to it), or when it is the instance being written (a reference to itself). References built from an id are never checked: they cost no I/O, and a document
stored by someone else may be what they point to.

The value is a snapshot: nothing refreshes it. `fetch()` always reads again, and a reference read
with its document, built from an id, unpickled or deep-copied starts without one. A field
assigned a reference holds a reference of its own with the same id and value (as a shallow copy
does), so a later fetch through one instance leaves another's as it was. References compare equal
when they point to the same model and id, and hash by their id.

**Many at once.** `await bsonic.fetch_refs(purchases, Purchase.customer)` fetches the references
that a field of many instances holds with one `batch_get()` for each model they point to, never
one read per instance; the field may hold one reference, an optional one, or a list, tuple or
set of them. It also takes the references themselves (`fetch_refs([p.customer for p in
purchases])`, of any models). Each reference keeps what was found as its `value`, and the result
maps each reference whose document exists to it:

<!-- check -->
```python
purchases = await Purchase.find(client).all()
customers = await bsonic.fetch_refs(purchases, Purchase.customer)  # one read
for item in purchases:
    buyer = item.customer.value  # no I/O: fetch_refs() filled it (None for a deleted customer)
    assert buyer is None or customers[item.customer] is buyer
labels = await bsonic.fetch_refs(purchases, Purchase.labels)  # every label of every purchase: one read
```

`fetch_refs()` reads through `client=`, else what read the first reference, else the current
client. It is the tool for list endpoints and GraphQL DataLoaders ([Web
applications](web-applications.md)). It also takes paths inside embedded documents
(`fetch_refs(orders, Order.lines.product)`, through a list of embedded lines).

**With the read.** The query that reads can load the references itself:
`Purchase.find(client).fetch(Purchase.customer).all()` returns purchases whose
`purchase.customer.value` is the customer, and `.join(Purchase.customer, Customer.name == "Ada")`
keeps the purchases whose customer is named Ada ([Reading and
writing](repositories.md#references-loaded-with-the-read), [Queries](queries.md#through-a-reference)).

**Conditions** on a reference take an instance, a reference or an id, and compare the stored id:
`Purchase.customer == ada`, `Purchase.customer.is_in([ada, bob_id])`,
`Purchase.labels.contains(bsonic.Ref(Label, "gift"))` ([Queries](queries.md)). A value of another
model, or an id of another type, raises `ValidationError` when the condition is built. A reference
field can have an index (`field(index=True)`), a unique one included.

**What may be referenced.** The target is a model with a collection (`bsonic.Model` or
`bsonic.PydanticModel`); an embedded document, or an abstract model without a collection, is
refused when the class is created, and so is an id that is a reference. A model may refer to itself
(`parent: Attr[bsonic.Ref[Category] | None]`), and models may refer to each other. A reference to
a polymorphic model fetches the subclass the document is; a reference to a subclass (`Ref[Card]`)
fetches only its entities (`None` for a document of a sibling), and a reference to a subclass
assigned to a field of its base becomes one to the base. The target may be in another database of
the same client (`database=`); `fetch()` and `fetch_refs()` read it there.

**Left out on purpose** ([design section 16](../design/api.md#16-left-out-on-purpose)). A
reference never loads itself, and reads and saves never follow references:

* *Implicit loading* (an order read with its customer): the query says what to load,
  `.fetch(Purchase.customer)`, or filters through it with `.join(...)`; else `fetch()` a
  reference, or `fetch_refs()` the references of many orders, or join them in an aggregation with
  `lookup(Purchase.customer, into="customer")` ([Aggregation](aggregation.md#references)).
* *Cascading saves* (saving an order saves its customer): save each instance you changed,
  `await customer.save()`, or both in one transaction ([Transactions](transactions-and-sessions.md)).
* *Cascading deletes that nobody declared*: MongoDB keeps no foreign keys, so a document may refer
  to one that was deleted, and its reference then fetches `None`. A field that says what a delete
  does to the documents holding it declares a [delete rule](#delete-rules).

Pydantic models declare `customer: bsonic.Ref[Customer]` ([Pydantic models](pydantic.md)):
`model_dump()` and JSON give the id, in the form the target's id has in JSON (an `ObjectId`'s 24
hexadecimal digits), and JSON schemas describe it so; validation takes a reference, an instance or
the id. [ADR 0034](../adr/0034-references-between-models.md) has the reasons.

### A reference to one of several models

A comment on a post or a photo, a notification about anything: annotate the field with the union of
the references, `Attr[bsonic.Ref[Post] | bsonic.Ref[Photo]]` (`bsonic.Ref[Post] | bsonic.Ref[Photo]`
in a pydantic model), alone, optional, in lists, tuples and sets, or in embedded documents. Each
value is a `bsonic.Ref` of one of the models (`comment.target.model` says which), stored as a small
document that names the model and holds the id, `{"model": "Post", "id": ...}`: the name is the
model's `entity=` when it declares one (a polymorphic model's subclass), else its class name.

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class Post(bsonic.Model, collection="posts"):
    title: Attr[str]


class Photo(bsonic.Model, collection="photos"):
    url: Attr[str]


class Comment(bsonic.Model, collection="comments"):
    target: Attr[bsonic.Ref[Post] | bsonic.Ref[Photo]] = field(index=True, on_delete="cascade")
    text: Attr[str] = field(default="")


post = await Post.create(client, title="Hello")
photo = await Photo.create(client, url="https://example.com/a.png")
await Comment.create(client, target=bsonic.Ref(post), text="Nice")
await Comment.create(client, target=bsonic.Ref(photo), text="Wow")

on_post = await Comment.find(client, Comment.target == bsonic.Ref(post)).all()  # the model and the id
on_photos = await Comment.find(client, Comment.target.refers_to(Photo)).count()  # by model
comments = await Comment.find(client).fetch(Comment.target).all()  # one read per model
targets = [comment.target.value for comment in comments]  # Post | Photo | None
assert (len(on_post), on_photos, targets) == (1, 1, [post, photo])

https = await Comment.find(client).join(Comment.target, Photo.url.starts_with("https://")).all()
assert [comment.target.value for comment in https] == [photo]  # conditions on Photo; loaded by the read
joined = await Comment.find(client).sort(Comment.text).join(Comment.target).all()
assert [comment.target.value for comment in joined] == [post, photo]
```

A field takes a reference or an instance of one of the models, or the stored form as a mapping
(`{"model": "Photo", "id": ...}`, what a JSON body holds); an id alone is refused, since it does not
say which model it is of: build `bsonic.Ref(Photo, photo_id)`. Conditions (`==`, `is_in()`, a
list's `contains()`) and updates compare and store the whole stored form, so they match the model
and the id at once, and `refers_to(Photo)` keeps the documents whose references point to a model.
`fetch()`, `bsonic.fetch_refs()` and `Query.fetch()` read the references of each model with one
query, and delete rules apply to the deletes of every model of the union.

`join()` of such a path looks up each member's collection, one `$lookup` per model, and keeps what
each reference names by its model and its id together (two models' documents may share an id).
Its conditions are on one member, the one whose fields they name: the documents whose references to
that model point to a document that meets them. The loaded value is the instance of whichever
model the reference names (`Post | Photo` to type checkers), as the end of the example above shows.

An aggregation's `lookup(Comment.target, into="target")` adds the documents of every member that
the references name, and [`bsonic.strawberry`](web-applications.md#with-references) makes the
field a GraphQL union of the members' types. Refused when the class is created: a union that mixes
references with other types, two models stored under one name, and a member that is a subclass of
another; and when `join()` is called, conditions that name the fields of no member, or of several
(give each member a `join()` of its own path, or filter by `refers_to()`). Reads refuse a stored
value that is not exactly `{"model": name, "id": id}` in that order, since conditions would never
find another form; a field of one model's references that becomes a union needs an upgrade of its
stored ids. Pydantic models dump `{"model": ..., "id": ...}` (in JSON the id as its model's id has
it), and their JSON schema says so. A plain pydantic model that a model embeds is not bsonic's to
change, and pydantic would validate the union member by member (an id alone as the first model's):
mark the union there with `bsonic.RefUnion()`, which validates and dumps it as one value wherever
the class is used; unmarked, it is refused when the model that embeds it is created.

<!-- check: alone -->
```python
from typing import Annotated

import pydantic

import bsonic


class Post(bsonic.PydanticModel, collection="posts"):
    title: str


class Photo(bsonic.PydanticModel, collection="photos"):
    url: str


class Pin(pydantic.BaseModel):  # a plain pydantic model
    target: Annotated[bsonic.Ref[Post] | bsonic.Ref[Photo], bsonic.RefUnion()]


class Board(bsonic.PydanticModel, collection="boards"):
    pins: list[Pin] = []


photo = await Photo.create(client, url="https://example.com/a.png")
board = await Board.create(client, pins=[Pin(target=bsonic.Ref(photo))])
assert board.model_dump()["pins"][0]["target"] == {"model": "Photo", "id": photo.id}
```

[ADR 0056](../adr/0056-a-reference-to-one-of-several-models.md) and
[ADR 0060](../adr/0060-joins-of-a-union-of-references.md) have the reasons.

### Delete rules

A field of references may say what a delete of the document it refers to does to the documents that
hold it, with `field(on_delete=...)` (in a pydantic model, `Annotated[..., bsonic.OnDelete(...)]`):

| Rule | A delete of the document referred to | The field |
| --- | --- | --- |
| `"cascade"` | deletes the documents that refer to it, and applies their own rules | any field of references |
| `"nullify"` | sets the field to `None` in the documents that refer to it | `Ref[M] \| None` |
| `"pull"` | removes the reference from the list of the documents that refer to it | a list, tuple or set of references |
| `"deny"` | is refused (`bsonic.ReferencedError`) while a document refers to it; nothing is deleted | any field of references |
| `"ignore"` (the default) | leaves the references as they are: they fetch `None` | |

<!-- check -->
```python
class Author(bsonic.Model, collection="authors"):
    name: Attr[str]


class Book(bsonic.Model, collection="books"):
    title: Attr[str]
    author: Attr[bsonic.Ref[Author]] = field(on_delete="cascade", index=True)


class Review(bsonic.Model, collection="reviews"):
    book: Attr[bsonic.Ref[Book] | None] = field(default=None, on_delete="nullify", index=True)


class Reading(bsonic.Model, collection="reading_lists"):
    books: Attr[list[bsonic.Ref[Book]]] = field(default_factory=list, on_delete="pull", index=True)


class Contract(bsonic.Model, collection="contracts"):
    author: Attr[bsonic.Ref[Author]] = field(on_delete="deny", index=True)


grace = await Author.create(client, name="Grace")
book = await Book.create(client, title="Notes", author=bsonic.Ref(grace))
review = await Review.create(client, book=bsonic.Ref(book))
reading = await Reading.create(client, books=[bsonic.Ref(book)])

await grace.delete()  # one transaction: Grace, her books, the reviews' and lists' references to them
assert await client.model(Book).get(book.id) is None
assert (await client.model(Review).get_or_raise(review.id)).book is None
assert (await client.model(Reading).get_or_raise(reading.id)).books == []

bob = await Author.create(client, name="Bob")
await Contract.create(client, author=bsonic.Ref(bob))
try:
    await bob.delete()
except bsonic.ReferencedError as error:  # nothing was deleted
    assert (error.model, error.field) == (Contract, "author")
```

**Every delete applies them.** `delete()` of an instance or by id, `find_one_and_delete()`,
`delete_many()`, `find(...).delete()`, and `tx.delete()` and `tx.delete_many()` of a
[transaction](transactions-and-sessions.md) apply the rules of the references to the model they
delete, its subclasses' and bases' included. A delete by filter reads the ids of what it deletes
first. Batches cannot apply them (each write of a batch has its own outcome): `batch_delete()` and
`batch_writer().delete()` of such a model raise `ValueError` before anything is sent. Every one of
them takes `rules=False`, which deletes without the rules and leaves the references dangling:

<!-- check -->
```python
carl = await Author.create(client, name="Carl")
await client.model(Author).batch_delete([carl], rules=False)  # its books keep a dangling reference
```

**In one transaction.** The delete and its rules run in one transaction (the session's, when the
delete runs in one): a `"deny"` that holds, or any step that fails, aborts it, and nothing is
deleted. In a transaction of the application's (`client.run_transaction()`,
`session.start_transaction()`), which the application may go on with and commit after catching the
error, a delete checks its `"deny"` rules and its depth before it sends anything, with reads in the
transaction (which see its earlier writes): a refusal leaves the transaction as it was. Checked
before anything is sent (there, and with `atomic=False`), a `"deny"` leaves out the documents the
delete deletes itself: by their ids in the check's filter while they are a thousand or fewer, else
by reading the ids of the documents that refer until one is not among them, so the checks of a large
cascade read as many ids as it has references rather than send filters that grow with its square.
Cascades go level by level, and delete each document once, so a cycle of references ends;
a cascade deeper than 32 levels is refused (`ReferencedError`) rather than followed. `"deny"` is
checked once the rest was written, in the transaction: a transaction of `client.transaction()` that
deletes an author and the contract that refers to it commits, and one that leaves a reference
raises `TransactionCanceledError`, with the `ReferencedError` in its `.errors`. The check reads
the transaction's snapshot, so a reference that another writer adds while the delete runs can
still be left dangling; a writer that must never leave one also updates the referenced document in
its transaction, which then conflicts with the delete. Hooks run for the
document the call deletes, not for the documents of a cascade (deleted by filter, as
`delete_many()` deletes), unless its rule says `hooks=True` ([below](#hooks-of-the-documents-a-rule-reaches)). The commands of the rules are seen by `bsonic.collect()`, events and
OpenTelemetry as the delete's.

**Cascades are bounded.** One delete's cascades may delete at most 10,000 documents, at every
level together (the documents the call names, the filter's of a `delete_many()`, do not count). A
delete whose cascades would delete more raises `ReferencedError`, naming the rule whose cascade
reached the bound, and deletes nothing, so that a rule declared by mistake (a `"cascade"` meant as
`"nullify"`), or a delete of the wrong document, cannot empty a collection. Every delete takes
`max_cascade=`: a larger bound, `None` for none (a delete meant to take everything below it, such
as a tenant's), or `0` for a delete that may cascade to nothing. Without a transaction
(`atomic=False`), or in a transaction of the application's, a delete reads the ids of everything
its cascades delete before it writes anything, and refuses before any write; in the transaction
bsonic opens, a cascade whose documents no rule refers to deletes by its filter alone and counts
what it deleted, and a refusal aborts the transaction
([ADR 0046](../adr/0046-a-bound-on-the-documents-a-cascade-deletes.md)):

<!-- check -->
```python
octavia = await Author.create(client, name="Octavia")
await client.model(Book).batch_create([Book(title=f"Vol. {n}", author=bsonic.Ref(octavia)) for n in range(3)])
try:
    await octavia.delete(max_cascade=2)
except bsonic.ReferencedError:  # three books: more than the bound, so nothing was deleted
    assert await client.model(Book).find(Book.author == bsonic.Ref(octavia)).count() == 3
await octavia.delete(max_cascade=None)  # no bound: this delete is meant to take them all
```

**On a standalone server**, which has no transactions, a delete that rules apply to raises
`UnsupportedTopologyError` before anything runs. `atomic=False` applies them without a
transaction: the `"deny"` rules are checked first, then the document is deleted, then the other
rules are written, level by level. A document that changed after it was read is kept, and so is
what refers to it: a `delete_many()` deletes only the documents that still meet its filter, and a
cascade only those that still refer to what it deletes, and the rules below apply to what they
deleted only (a document that one cascade kept and another deleted gets its rules). A failure part
way leaves what was written: the error that follows the delete has a note saying what was deleted
and that its rules were not all applied. A `delete_many()` or `find_one_and_delete()` whose delete
was applied but not acknowledged (`WriteConcernError`) or has an unknown outcome
(`WriteOutcomeUnknownError`, or a cancellation once it was sent) deleted, or may have deleted,
documents whose rules nothing will apply: its error has a note saying so (`find_one_and_delete()`'s
names the document's id) (an instance's `delete()` applies them when a later write finds it
applied, [Repositories](repositories.md)). Development servers are best run
as a single-node replica set ([Deployment](deployment.md)), where deletes behave as in production.

**A rule whose collection does not exist yet is skipped.** The rules are those of every model class
the process declares, so a delete may reach a model that was never written to nor given
`ensure_indexes()`: its collection does not exist, and it holds no document that a rule could
change. On a sharded cluster MongoDB aborts a transaction that touches such a collection
(`TransientTransactionError`, code 13388: the shards do not know its sharding status yet), once for
each one, and the transaction bsonic opened ran again, with the `before_*` hooks of `hooks=True`
rules in each attempt. So a delete asks `listCollections` (one command for each database, in the
transaction after its first command, so that a collection absent then was absent from the snapshot
it reads) about the collections its rules reach and leaves the rules of those that do not exist out.
A collection found to exist is not asked about again by that client, so a process that deletes
pays for the question once, and a delete whose rules all reach existing collections sends nothing
more; a collection another process creates meanwhile is found by the next delete. A client that
may not list collections gets the rules as before. In a transaction of the application's the rules
of every model apply, since it may have sent nothing yet, and MongoDB (or `run_transaction()`) runs
the application's function again where it must.

**The rules follow the class they refer to.** `Ref[Author]` applies its rule to the deletes of
`Author` and its subclasses. Another model of the same collection that is not one of them
(`class AuthorName(bsonic.Model, collection="authors")`, a narrower view of the same documents)
would delete them without the rules, so its deletes raise `TypeError` before anything is written,
naming the rules: delete through `Author`, or with `rules=False` to skip them on purpose. A cascade
that reaches the documents of such a collection is refused the same way, and so is a delete through
either model when rules refer to both: have every reference to those documents refer to one of
the models. (An abstract base,
[ADR 0041](../adr/0041-a-subclass-keeps-its-bases-collection.md), shares a shape between models
of different collections; two models of one collection share their documents, and so their rules.)

**The rules come from the models that exist.** The rule of `Book.author` is known once the class
`Book` exists, that is once its module was imported: a worker that deletes authors without ever
importing the module of `Book` would not apply it. Import the modules of the models as the
application, a worker or a script starts, with `bsonic.import_models("myapp.models")` (a package
with every module under it; it returns the models), as [Deployment](deployment.md#models-and-their-modules)
shows. A model that declares a rule and whose fields cannot be resolved (it names a class that is
not defined, or a type without a codec) makes deletes raise `TypeError` until they can, rather than
skip its rule.

**What may declare one.** A model's own field of references (`Ref[M]`, `Ref[M] | None`, a list,
tuple or set of them; an abstract base may declare it for its models). Refused when the class is
created: a rule on a field that holds no references, or on a field of an embedded document;
`"nullify"` of a required reference or of a list, `"pull"` of one reference or of a list with
`min_length`; `"nullify"` and `"pull"` of an immutable field or of a model with [stored
properties](#stored-properties), which an update by filter cannot compute; and a subclass that
changes the rule of a field of its base (the base's rule applies to every document of the
collection). A subclass may add a rule where its base has none, for its own documents.

Each delete looks for the documents that hold a reference by its field, so give each such field an
index (`index=True`); [the index lint](#the-index-lint) warns about one without.
[ADR 0038](../adr/0038-delete-rules-of-references.md) has the reasons.

#### Hooks of the documents a rule reaches

A rule deletes or changes documents by filter, as `delete_many()` and `update_many()` do, so their
[hooks](repositories.md#hooks) do not run. A rule whose documents' hooks must run, because
they clean up what lives outside MongoDB (a search index, a cache) or keep an audit log, says
`hooks=True` (in a pydantic model, `bsonic.OnDelete("cascade", hooks=True)`): a `"cascade"` runs the
`before_delete` and `after_delete` hooks of the documents it deletes, and `"nullify"` and `"pull"`
the `before_update` and `after_update` hooks of the documents they change, the model's and the
client's (`client.hook()`, whose `HookContext.operation` says `"delete"` or `"update"`):

<!-- check -->
```python
unindexed: list[str] = []


class Project(bsonic.Model, collection="projects"):
    name: Attr[str]


class Task(bsonic.Model, collection="tasks"):
    project: Attr[bsonic.Ref[Project]] = field(on_delete="cascade", hooks=True, index=True)
    title: Attr[str]


def unindex(task: Task, context: bsonic.HookContext) -> None:
    unindexed.append(task.title)  # a search index, a cache: what lives outside MongoDB


client.hook("after_delete", Task, unindex)  # (or an @bsonic.after_delete method of Task)
apollo = await Project.create(client, name="Apollo")
await Task.create(client, project=bsonic.Ref(apollo), title="Launch")
await apollo.delete()  # the task is deleted, and its after_delete hook runs
assert unindexed == ["Launch"]
```

- **What the hooks see.** `before_*` hooks see the document as it is stored before the delete,
  read whole (in the delete's transaction, when there is one); `after_delete` the same instance,
  which no longer counts as stored; `after_update` the document as the rules' writes left it, read
  again once they were all sent (several rules that change one document: once, with every change).
  A document that does not fit its model refuses the delete with `DocumentDecodeError`, though
  the model's `on_decode_error=` is `"skip"` (its hooks cannot run, and a rule with hooks writes to
  the documents it read only): fix it, or delete with `rules=False`. A function there that returns
  an instance in its place is taken (its hooks run on that instance), and one it leaves out
  (`None`) refuses the delete.
- **When they run.** The `before_*` hooks run as the rules are planned, level by level, before any
  write of the documents they reach: in the transaction that bsonic opens for the delete, after the
  document the call deletes was deleted in it (and again in each attempt, when MongoDB has the
  transaction run again); without a transaction (`atomic=False`) and in a transaction of the
  application's, before anything is written. The `after_*` hooks run once the delete applied,
  after the `after_delete` hooks of the document the call deletes: after the commit of the
  transaction that bsonic opens; in a transaction of the application's (`client.run_transaction()`,
  a session's), before it commits, as the delete's own hooks do; in `client.transaction()`, after
  it committed, with the hooks of its other writes. Without a transaction, a cascade keeps a
  document that changed since it was read (it no longer refers to what is deleted): its
  `after_delete` hooks do not run, nor the `after_update` hooks of the documents that refer to it
  alone (a `"nullify"` or `"pull"` leaves them as they were). A document that `delete_many()` named
  but kept (it no longer meets the filter) and that a cascade then deletes runs its `before_delete`
  hooks before that cascade, and its `after_delete` hooks after it.
- **How a hook stops the delete.** A `before_*` hook that raises stops it, and its error is raised
  as it is: the transaction is aborted, or, without one, nothing was written yet. A hook may run
  for a delete that does not happen after all (a `"deny"` that holds, a later hook that raises, a
  transaction that is aborted): keep work that must happen once in `after_*` hooks. An `after_*`
  hook that raises does not keep the others from running; the first error is raised after them,
  and the delete stays applied.
- `without_hooks()` of the repository that deletes skips the hooks of the documents its rules reach
  too (all of them, or those it names), and `rules=False` skips the rules and their hooks.
- Refused when the class is created: `hooks=True` with `"deny"` (which changes nothing) or without
  a rule, and a subclass whose field drops or adds `hooks=True` to the rule of its base.

**What it costs.** Without hooks, a rule reads the ids of the documents it reaches, or nothing (a
cascade in the transaction bsonic opens, to documents no rule refers to, deletes by its filter).
With `hooks=True`, it reads every document whole, holds them until the delete returns, and runs
their hooks one by one; `"nullify"` and `"pull"` read them again after their update. A cascade to
10,000 documents reads 10,000 documents in the delete's transaction, which MongoDB aborts once it
has run longer than its limit (60 seconds by default). Keep `hooks=True` for rules that reach few
documents, or whose hooks must run; `max_cascade=` bounds a cascade either way.
[ADR 0059](../adr/0059-hooks-of-the-documents-a-delete-rule-reaches.md) has the reasons.

### Files that documents own

A field of GridFS file ids (`ObjectId`, `str`, `int` or `uuid.UUID`, optional, or a list, tuple or
set of them) may say that its document owns the files, with `field(owns_files="bucket")` (in a
pydantic model, `Annotated[..., bsonic.OwnsFiles("bucket")]`): a delete of the document deletes
them from the bucket, once the delete is applied. The bucket is the one `client.gridfs("bucket")`
names (`collection_prefix` and `collection_names` apply), in the model's database:

<!-- check -->
```python
class Folder(bsonic.Model, collection="folders"):
    name: Attr[str]


class Attachment(bsonic.Model, collection="attachments"):
    folder: Attr[bsonic.Ref[Folder]] = field(on_delete="cascade", index=True)
    file_id: Attr[bsonic.ObjectId] = field(owns_files="attachments")
    previews: Attr[list[bsonic.ObjectId]] = field(default_factory=list, owns_files="attachments")


attachments = client.gridfs("attachments")
folder = await Folder.create(client, name="Q4")
report = await Attachment.create(
    client, folder=bsonic.Ref(folder), file_id=await attachments.upload("report.pdf", b"%PDF...")
)
await folder.delete()  # the folder, its attachments (a cascade), then their files
assert [file async for file in attachments.find()] == []
```

**Every delete that applies delete rules deletes them**, and only those: `delete()` of an instance
or by id, `find_one_and_delete()`, `delete_many()`, `find(...).delete()`, `tx.delete()` and
`tx.delete_many()`, and the cascades of [delete rules](#delete-rules) that reach the documents.
`rules=False` leaves the files, and batches refuse such a delete as they refuse delete rules. A
change of the field (`save()` of another file id, an update) deletes nothing, and neither do
writes outside the model layer (a collection's `delete_many()`, a TTL index).

**After the delete is applied.** The files go once the delete commits: in the transaction that
bsonic opens for delete rules, as it commits; in a transaction of the application's, as the
application commits it (an abort deletes none); without one, after the delete. A commit whose
outcome stays unknown deletes none either, and since the delete may have been applied, a
`gridfs.files_left` event reports the files (when `run_transaction()` gives up or is cancelled while
it commits; after a `commit_transaction()` that raised such an error, when the next transaction
starts or the session ends without a commit again). A delete reads the file ids of the documents it deletes with them, not more:
`delete()` asks `findAndModify` for the document (with `returning=False`, for the fields of the
files alone), `delete_many()` reads them with the ids it reads anyway, and a cascade reads them with
the ids of the documents it deletes (a projection, not whole documents), under an old key of
`read_names=` too, as reads take them. Then it deletes the files
of each bucket a thousand at a time: their files documents, then their chunks. A model whose only
rules are its files needs no transaction for them (a standalone server takes its deletes).

**Files left behind are the safe side.** The files are not in the delete's transaction: a process
that stops between the commit and the files' deletes, or a failure of those deletes, leaves them
in the bucket with no document that names them, which a cleanup can find; a document never names
a file that is gone. The delete then returns as applied, and a `gridfs.files_left` event (a
warning, [Observability](observability.md)) names the model, the bucket and how many files were
left, never their ids. A file that is gone already is no error.

**One case goes without an event.** A delete of one document without a transaction (`delete()` and
`find_one_and_delete()` of a model whose only rules are its files, or with `atomic=False`) learns
the ids of its files from the document that the delete returns. When its outcome is unknown
(`WriteOutcomeUnknownError`) or it is cancelled once sent, that document never arrived: bsonic
does not know which files it owned, and can neither delete them nor say how many were left. If
the delete was applied, its files stay in the bucket with no event, for a cleanup to find,
unless the instance is deleted again: its next `delete()` finds the earlier one applied, and
deletes the files of the document as it was read. `delete_many()` reads the ids before its delete, and deletes or reports the files of what it may
have deleted.

**What may declare it.** A model's own field (an abstract base may declare it for its models), of
file ids stored as they are: refused when the class is created are the option on a field of other
values, on a field with a [codec](#codecs), on an embedded document, on a [view](#views) or a
[time series](#time-series-collections) model, and a subclass that changes the bucket of a field
of its base. A subclass's field owns the files of that subclass's documents only: a delete through
the base of a document of another subclass that stores ids under the same name deletes none. A
delete through a base of entities that store file ids of different buckets under one name raises
`TypeError`. [ADR 0058](../adr/0058-files-that-documents-own.md) has the reasons.

## Enums and literals

An `Enum` field stores its members' values (`str`, `int` or `bool`), and reads them back as
members; a stored value that the enum does not declare makes the read fail. `Literal[...]`
fields work the same way with plain values, and with enum members (`Literal[Shade.DARK]`),
which are stored as their values.

## Changing shapes

Stored documents outlive the code that wrote them. bsonic reads them as follows:

* **Keys that no field declares** are kept: `bsonic.undeclared(instance)` returns them, and
  writing the whole document back keeps them. `undeclared="forbid"` (a class keyword) makes
  reading a document with one raise `DocumentDecodeError` instead (its message shows the key as
  `[…]`, which another writer chose; its `FieldError`'s path holds it). A document given to
  `from_document()` rather than read may come from a cache or an export, so a key in it that is
  empty, starts with `$` or contains `.`, at any level, raises `InvalidDocumentError` (also one
  that an upgrade made): MongoDB would read it as an operator or a path. `from_document()` takes
  the id, the version, the timestamps and the type attribute as stored, so it is not for request
  bodies: validate those with the constructor or `model_validate()`, which refuse them.
* **Renamed fields** read their old keys with `read_names=`: a document without the field's
  key reads it from the first old one it has (`name: Attr[str] = field(stored_name="n",
  read_names=("full_name",))`), and `save()` moves it to the new key. Conditions, sorts and
  indexes see only the new key, until each document is saved again: `find(User.name == "Ada")`
  misses a document still stored under `full_name`, though a read decodes it. An update action
  that reads the stored value (`increment()`, `append()`, `max()`, ...) would change the new key
  alone, so its guard leaves out a document that holds the field under an old key only (an update
  of one raises `ValidationError`: `set()` the field, or `save()` the document first); `set()`
  writes the new key, and `remove()` removes the old keys too. Elements that `each()` or
  `where()` update take no such guard, since no filter names them: one that holds the field under
  an old key only gets the action on the new key, as before. `save()` the documents first, or
  update one element (`[0]`), whose guard leaves such a document out.
* **A field added later** reads as its default, and a required one makes the read fail.
* **Anything else** goes through an upgrade, a classmethod marked `@bsonic.upgrade`. It runs only
  for documents that fail to read, gets the document as a `dict` and returns it fixed:

<!-- check-setup
from typing import Any

from bsonic import Attr
-->
<!-- check: alone -->
```python
class User(bsonic.Model, collection="users"):
    age: Attr[int]

    @bsonic.upgrade
    @classmethod
    def ages_as_text(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("age"), str):  # version 1 stored ages as text
            document["age"] = int(document["age"])
        return document
```

## Polymorphic models

One collection of related shapes, told apart by a field, is a common MongoDB design. Subclasses
of a model with `entity=` share its collection, and store their entity name in the type
attribute (`"_type"` by default, `type_attribute=` where the collection is declared):

<!-- check-setup
from datetime import date
from decimal import Decimal

from bsonic import Attr

document = {"_id": bsonic.ObjectId(), "kind": "card", "amount": Decimal("9.99"), "last4": "4242"}
-->
<!-- check: alone -->
```python
class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[Decimal]


class Card(Payment, entity="card"):
    last4: Attr[str]


class Invoice(Payment, entity="invoice"):
    due: Attr[date]


Payment.from_document(document)  # a Card or an Invoice, as the document's "kind" says
```

A document whose entity no class declares reads as the base, keeping its type attribute with
the undeclared keys; when the base is `abstract=True`, such a document cannot be read.

`client.model(Payment)` reads every entity, and `client.model(Card)` cards only (`{"kind": {"$in":
["card"]}}`, with the entities of `Card`'s subclasses). A query of the base takes the subclasses'
paths, and a condition on a field that a subclass declares finds that subclass's documents only:
`client.model(Payment).find(Card.last4 == "4242")` adds `"kind": {"$in": ["card"]}` beside the
condition, since another subclass may store a `last4` of its own
([conditions on subclasses](queries.md#subclasses-of-a-polymorphic-model)).

## The same shape in two collections

A subclass of a stored model is one of its polymorphic members: it keeps the base's collection
(naming another is refused when the class is created), its documents are the base's, and
`Article.find()` reads them. For the same fields in a second collection (drafts next to published
articles, an archive, a staging copy), declare the shared part on an **abstract base** and derive
each collection's model from it. Abstract classes have no collection and no instances; the fields,
validators, hooks, indexes, `repository=` and options of the base are inherited by every model that
derives from it, and each model creates its own indexes in its own collection:

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class ArticleBase(bsonic.Model, abstract=True):  # the shape both collections share
    title: Attr[str] = field(min_length=1)
    slug: Attr[str] = field(unique=True)

    by_title = bsonic.Index("title")

    @bsonic.before_save
    def tidy(self) -> None:
        self.title = self.title.strip()


class Article(ArticleBase, collection="articles"):
    published: Attr[bool] = field(default=True)


class Draft(ArticleBase, collection="drafts"):
    note: Attr[str] = field(default="")


await client.ensure_indexes(Article, Draft)  # a unique slug in each collection, and a title index
draft = await Draft.create(client, title=" A draft ", slug="a-draft", note="to review")
article = await Article.create(client, title=draft.title, slug=draft.slug)  # publish: a model of the other collection
assert draft.title == "A draft"  # the base's hook ran for both
assert not isinstance(draft, Article)  # a Draft is not an Article: queries, references and
assert await Article.find(client).count() == 1  # delete rules of one never see the other
assert await Draft.find(client).count() == 1
```

That a `Draft` is not an `Article` is the point of the pattern: a reference `Ref[Article]` refuses a
`Draft` (their ids are different documents of different collections), a function that takes an
`Article` does not take a `Draft`, and a delete rule on `Ref[Article]` never applies to one.
A query of one refuses the other's paths (`Draft.find(client, Article.title == "x")`); the base's
path, `ArticleBase.title`, is a path of both, and the refusal says so. A model that declares a
base's field again under another stored name or type has a field of its own: queries and updates
of it refuse the base's path of that field and name the model's (`Draft.title`). A model that only
narrows the base's type (`Literal["a", "b"]` of the base's `str`) keeps the base's path, and an update
of the model through it checks its value against the model's type, refusing what the model's own path
refuses. Shared behaviour that does
not need a collection (a method, a validator, a Protocol) goes on the abstract base too. A pydantic model does the same with `bsonic.PydanticModel` and `abstract=True`.
Polymorphic subclasses of either model (`entity=`) stay in the collection of the model they extend. [ADR 0041](../adr/0041-a-subclass-keeps-its-bases-collection.md) has the reasons for not letting a subclass name another collection.

## Indexes

A model declares the indexes of its collection: `field(unique=True)`, `field(index=True)` and
`bsonic.ttl()` on one field, and `bsonic.Index` class attributes for the others. A
`bsonic.PydanticModel` annotates them `ClassVar[bsonic.Index]` (`by_city: ClassVar[bsonic.Index] =
bsonic.Index("address.city")`), which pydantic's mypy plugin needs ([pydantic models](pydantic.md));
a native model may too.

<!-- check-setup
from datetime import datetime

from bsonic import Attr, field
-->
<!-- check: alone -->
```python
from datetime import timedelta


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]
    handle: Attr[str | None] = field(default=None, unique=True)
    name: Attr[str] = field(default="")
    joined: Attr[datetime] = bsonic.created_at()
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)

    number_per_org = bsonic.Index("org_id", "number", unique=True)  # compound
    newest_first = bsonic.Index("org_id", bsonic.desc("joined"))  # descending
    numbered = bsonic.Index("number", partial_filter=bsonic.F("number") > 0)  # partial
    forget = bsonic.Index("joined", expire_after=timedelta(days=365))  # TTL
    by_name = bsonic.Index("name", collation={"locale": "en", "strength": 2})


report = await client.ensure_indexes(Member)  # a deployment step: creates what is missing
```

- **Keys** are field names, or dotted paths through embedded documents (`"address.city"`), with
  `bsonic.desc()` and `bsonic.hashed()` for the direction or kind. They are checked when the class
  is created, with a suggestion for a typo, and translated to stored names. Strings are used rather
  than the paths, which do not exist yet while the class body runs. Indexes are declared on models:
  a field of an embedded document class takes no `unique=`, `index=` or `bsonic.ttl()`, and the
  models that embed it declare `bsonic.Index("address.city", ...)`; an abstract class's fields may,
  for the models that inherit them. Text and 2dsphere keys take `bsonic.text()` and
  `bsonic.geosphere()` ([Text and geospatial indexes](#text-and-geospatial-indexes)); `2d` and
  wildcard indexes are created with `Collection.create_indexes()`.
- **Names** are MongoDB's own (`org_id_1_number_1`), so that indexes created by hand or by other
  tools are recognized. An index with a partial filter or a collation adds 8 hex digits of a hash
  of them (`number_1_3f9a0c2e`), since indexes on the same keys with other options need other
  names; `name=` is kept as given. The class attribute names the index in Python:
  `query.hint(Member.number_per_org)`.
- **Rules checked when the class is created**, from MongoDB's: at most 64 indexes per collection
  (with the `_id` one) and 32 keys per index, at most one hashed key and never a unique hashed
  index, TTL only on a single field other than the id with `expire_after` from 0 to 2147483647
  seconds, and partial filters of equality, `$exists: true`, `$gt`, `$gte`, `$lt`, `$lte`,
  `$type`, `$in`, `$or` and a top-level `$and`. Models take no `sparse=`: a partial filter does
  more, and MongoDB refuses the two together.
- **An optional unique field** (`handle` above) would let only one document lack a value, since a
  unique index takes a document without a value for null. Its index gets a partial filter on the
  field's types (`{"handle": {"$type": "string"}}`), so that any number of documents can have none.
  The same goes for every unique key that a document can lack: a field of an optional embedded
  document (`"work.city"`), a path through an array (`"reviews.author"`, which an empty array
  lacks), and an array field, whose index holds its elements (`{"aliases": {"$type": "string"}}`).
  A field whose values a codec stores, or of `Any`, can be stored as any type, so its filter names
  every BSON type but null and undefined. The elements of such an array may be arrays themselves (a
  codec that stores `[x, y]`), which no `$type` but `array` matches, and an empty array matches
  that: its filter takes the arrays that have a first element (`{"points.0": {"$exists": true}}`),
  and `contains()` on it adds that condition.
  The query planner uses such an index only for a filter that implies its partial filter, so
  `Member.handle == "ada"` compiles to `{"handle": {"$eq": "ada", "$type": "string"}}`, and
  `contains()` on such an array adds the `$type` too; it changes no result, and without it a lookup
  by handle scans the collection. An equality with a whole array (`Member.aliases == []`) takes no
  `$type`.
- **The indexes of a subclass** of a [polymorphic model](#polymorphic-models) cover its entities:
  their partial filter is on the type attribute (`{"kind": {"$in": ["card"]}}`), so a unique
  field of `Card` is unique among cards.
- **TTL.** `bsonic.ttl()` expires the document at the field's date (`expireAfterSeconds: 0`), and
  `Index(field, expire_after=...)` that long after it. MongoDB deletes expired documents in a task
  that runs every 60 seconds, so reads may still return them for a while, and never expires a
  document without a date in the field.

`client.ensure_indexes(*models)` creates the indexes its collections lack, and drops nothing. Run
it as a deployment step rather than when an application starts, since building an index on a large
collection takes a while. It compares by name, keys and options:

| What it finds | What it does |
| --- | --- |
| The index, as declared | Nothing (`report.unchanged`) |
| No index of that name | Creates it (`report.created`), unless another name has the same keys and options: that one is kept (`report.adopted`) |
| An index of that name with other keys or options | Raises `IndexConflictError` before it changes anything; `modify=True` changes a TTL or `hidden` in place (`report.modified`) |
| A text index, of that name or another, with other keys or options | Raises `IndexConflictError` before it changes anything: a collection has one text index, so the old one is dropped first |
| An index no model declares | Leaves it alone (`report.undeclared`) |

`client.plan_indexes(*models)` reports what `ensure_indexes()` would do, without changing
anything, and `client.verify_indexes(*models, strict=False)` is the start-up assertion that the
step ran: it raises `MissingIndexError` naming each model and index when a unique or TTL index is
missing (every declared index with `strict=True`), since an unbuilt `unique=True` is silently not
enforced. The classes of a polymorphic model share a collection, so any of them stands for all.
Unrelated models that share a collection each declare their own indexes, and all of them are
ensured together: an index both declare alike is one index, and one name declared with other
keys or options, a second text index, a second shard key, a unique index that does not start
with the shard key, or a field of another model at the text index's language override that may
hold no language is refused (`TypeError`) before anything is created. Name
every such model (or none), since `undeclared` lists the indexes of the models left out.

Given no models, both take every model that has been defined (`bsonic.declared_models()`), or
those of a module and its submodules with `module=`, so that a deployment step needs no list to
keep up to date:

<!-- check-setup
import bsonic
from bsonic import Attr
-->
<!-- check -->
```python
class Gadget(bsonic.Model, collection="gadgets"):
    sku: Attr[str] = bsonic.field(unique=True)


async def deploy(client: bsonic.Client) -> None:
    report = await client.ensure_indexes(module=__name__)  # the models this module defines
    assert [entry.name for entry in report.created if entry.collection.endswith(".gadgets")] == ["sku_1"]
    assert Gadget in bsonic.declared_models(module=__name__)
```

The registry holds the concrete models, native and pydantic, in the order their classes were
defined: importing a module registers its models, abstract classes and embedded documents are
left out, and so are models defined inside a function (a test's own, a factory's), which
`declared_models(local=True)` would add. It is Python's own list of each class's subclasses, which
holds them weakly: a model defined in a function leaves it once nothing refers to its class and the
garbage collector has freed it, which may be well after the function returned. Ensure a model
defined in a function by naming it: `client.ensure_indexes(Local)`. The [pytest
plugin](testing.md#the-pytest-plugin) ensures the indexes of the models it is configured for before
each test.

### Text and geospatial indexes

`bsonic.text()` names the text keys of an index, which MongoDB's `$text` searches, and
`bsonic.geosphere()` its 2dsphere key, which geospatial queries use on [GeoJSON
values](#geojson-values):

<!-- check-setup
from typing import Literal

from bsonic import Attr, field, geo
-->
<!-- check: alone -->
```python
class Post(bsonic.Model, collection="posts"):
    title: Attr[str]
    body: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)
    language: Attr[Literal["english", "french", "none"]] = field(default="english")
    place: Attr[geo.Point | None] = field(default=None)

    search = bsonic.Index(bsonic.text("title"), bsonic.text("body"), bsonic.text("tags"), weights={"title": 10})
    nearby = bsonic.Index(bsonic.geosphere("place"))


report = await client.ensure_indexes(Post)
assert [entry.name for entry in report.created] == ["title_text_body_text_tags_text", "place_2dsphere"]
```

- **Text keys** are on `str` fields, or lists of them, and side by side in an index (other keys may
  come before or after them). A collection has one text index, so the models that share one declare
  it once. `weights=` multiplies the score of a field's matches (a whole number from 1 to 99,999; 1
  for the others), and `default_language=` is the language that stems words and drops stop words
  (`"english"` by default, `"none"` for neither).
- **The language override.** A document names its own language in its `language` field
  (`language_override=` names another): MongoDB refuses to store a document whose value there is no
  language it knows (`"en-US"`, a number or null), so a model field stored there must be a `Literal`
  of MongoDB's languages, as `language` above, and an optional one must leave `None` out of the
  document (`field(default=None, store_none=False)`). MongoDB reads the same field of the embedded
  documents on a text key's path (the `Comment`s of `bsonic.text("comments.body")`), and the
  index holds the documents of the subclasses that share the collection: their fields stored there
  are checked too.
- **A 2dsphere key** is on a field of `bsonic.geo` values (`geo.Point`, `geo.Geometry`, ...), and
  MongoDB refuses to store a document whose value there is no GeoJSON geometry. A list of them is
  refused: MongoDB would read an array there as one legacy pair of coordinates. A model that stores
  several geometries in a field declares a `geo.MultiPoint` or a `geo.MultiPolygon`.
- **Neither is unique, a TTL index or collated** on a model, and `2d` keys (legacy pairs on a
  flat plane) are left to `Collection.create_indexes()`.
- **Compared as MongoDB lists them.** MongoDB lists a text index's keys as `{"_fts": "text",
  "_ftsx": 1}` with every weight, and `ensure_indexes()` compares those, the weights and the
  languages with what the model declares. A collection has one text index, so a change to it (a
  field, a key before or after its text keys, which changes its default name, a weight or a
  language) cannot be built beside the old one, under another name either: `plan_indexes()`,
  `verify_indexes()` and `ensure_indexes()` raise `IndexConflictError` before anything is created,
  and the deployment drops the old one first (`Collection.drop_index()`; text searches fail until
  `ensure_indexes()` has built the new one). The index lint leaves text and 2dsphere indexes alone.

### The index lint

`plan_indexes()` and `ensure_indexes()` look at the indexes a collection's models declare, and
warn (`bsonic.IndexWarning`, and `report.warnings`, a tuple of `IndexLint`) about two things that
only cost writes, and one that costs deletes. The indexes are created all the same: they are warnings, not refusals.

| Code | What it finds |
| --- | --- |
| `id_prefix` | An index that starts with the id (the field that is the id, [ADR 0030](../adr/0030-the-id-under-any-name.md)): the id is unique and indexed already, so no query needs the index to find a document by it. Hashed ids, and the indexes that start with the shard key (bsonic adds one, or you declare it), are left alone |
| `redundant` | An index that another index of the collection starts with, with the same partial filter and collation (`Index("a")` beside `Index("a", "b")`): the longer one serves every query the shorter one does. Unique indexes (they enforce something), TTL and hidden ones (a hidden index is being tried out for removal) are never redundant, and neither is an index beside a hidden one. One key is read in either direction; a compound index must match its directions |
| `delete_rule` | A field with a [delete rule](#delete-rules) that no index of its collection starts with: each delete of what it refers to looks for the documents that hold it by that field. Declare the index (`field(index=True)`, `bsonic.Indexed()`, or a `bsonic.Index` that starts with it); the warning has no `Index` to carry `allow=`, so a warnings filter silences it |

Remove the index, or silence the warning for one index with `allow=`: `bsonic.Index("a",
allow="redundant")` (or `"id_prefix"`, or both in a list). `warnings.filterwarnings("ignore",
category=bsonic.IndexWarning)` silences all of them, and `warnings.filterwarnings("error",
category=bsonic.IndexWarning)` makes them fail a test run or a deployment step; the report lists
the warnings whatever the filter says (the ones `allow=` silenced are not listed). The indexes
that `field(index=True)`, `unique=True` and `bsonic.ttl()` declare are linted too, and are
silenced by the filter or by declaring the index with `bsonic.Index(...)` instead.

<!-- check-setup
import warnings
import bsonic
from bsonic import Attr
-->
<!-- check -->
```python
class Sensor(bsonic.Model, collection="sensors"):
    site: Attr[str]
    kind: Attr[str]

    by_site = bsonic.Index("site")  # redundant: by_site_kind starts with it
    by_site_kind = bsonic.Index("site", "kind")
    by_id = bsonic.Index("id", "kind", allow="id_prefix")  # kept on purpose, so not reported


async def lint(client: bsonic.Client) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        report = await client.plan_indexes(Sensor)
    assert [(lint.index, lint.code, lint.other) for lint in report.warnings] == [
        ("site_1", "redundant", "site_1_kind_1")
    ]
    assert [warning.category for warning in caught] == [bsonic.IndexWarning]
```

A write that a unique index refuses raises `UniqueConstraintError`, which names the fields
([Reading and writing models](repositories.md#unique-fields)).

## Shard keys

<!-- check-setup
from bsonic import Attr, field

customer_id = bsonic.ObjectId()
order_id = bsonic.ObjectId()
-->
<!-- check: alone -->
```python
class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[int] = field(default=0)

    shard_key = bsonic.ShardKey("customer_id", "id")  # ranged; or ShardKey(bsonic.hashed("id"))


order = await client.model(Order).get(order_id, customer_id=customer_id)  # read from one shard
```

- The class that declares the collection declares its shard key; its fields become
  `immutable=True`, since a document whose shard key changes moves between shards.
- Writes of an instance filter on its shard key as stored, so that they go to one shard. Calls by
  id take the shard key's values as keywords: `get()`, `get_or_raise()`, `exists()`, `update()`,
  `delete()` and `Order.get(client, ...)`. Without them, a read asks every shard.
- **MongoDB 7.0** needs the whole shard key for `findAndModify` on a sharded collection, where the
  id alone does not do: on servers before 7.1, `update()` (unless `returning=False`), `delete()`,
  `find_one_and_update()`, `find_one_and_delete()` and `get_or_create()` without it raise
  `ValueError` before any request. bsonic does not ask whether the collection is sharded, so these
  calls raise it for every model that declares a shard key, on a standalone server or a replica
  set of 7.0 too.
- A unique index must start with the shard key's fields, or MongoDB could not enforce it across
  shards; the class is refused otherwise.
- `ensure_indexes()` creates the index that supports the shard key, unless a declared index
  starts with it. Sharding a collection is an operator's step; `client.shard_collection(Order)`
  does it on development and test clusters.

## Views

A model declared with `view_on=` is a [view](https://www.mongodb.com/docs/manual/core/views/): a
read-only collection whose documents are the result of a pipeline over another model's collection,
which MongoDB runs on each read. Its `pipeline=` is a function that builds the pipeline from the
source model's typed aggregation, or a `bsonic.raw_pipeline([...])` of stages
([ADR 0053](../adr/0053-time-series-collections-and-views-declared-on-models.md)).

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    active: Attr[bool] = field(default=True)
    price: Attr[float] = field(default=0.0)


class ActiveProduct(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.active == True).sort(Product.price.desc()),  # noqa: E712
):
    name: Attr[str]
    price: Attr[float]


await client.ensure_indexes(Product, ActiveProduct)  # a deployment step: creates the view
await client.model(Product).create(Product(name="desk", price=120.0))
await client.model(Product).create(Product(name="lamp", price=40.0, active=False))
names = [product.name for product in await client.model(ActiveProduct).find().all()]  # ["desk"]
```

- The view's model declares the fields its documents have, and reads them like any model: `get()`,
  `find()`, `count()` and `aggregate()`. A pipeline that leaves out `_id` or a field the model
  requires makes its reads fail to decode.
- Writes through a view's model raise `TypeError` before any request, the writes of batches and
  transactions too, and so does `watch()`: write through the source model, and the view shows the
  documents. A view declares no indexes, shard key or delete rules (the class is refused): its
  source's indexes answer its reads, and its queries take their hints
  (`ActiveProduct.find().hint(Product.by_name)`). A view is named apart from its source, and a
  reference to a view's model takes no `on_delete=` (its documents are deleted as the source's):
  both are refused when the class is created.
- Reads of a view take no `near()`, `text_search()` or collation other than the simple one, which
  MongoDB refuses on a view: they are refused when the query is built; query the source model.
- `ensure_indexes()` (and the `bsonic ensure-indexes` command) creates the view where it is
  missing, and refuses one that exists with another pipeline or source, or a collection of the
  same name, with `CollectionMismatchError`; `ensure_indexes(modify=True)` changes the pipeline in
  place (`collMod`). A model that declares a plain collection of a view's name is refused the same
  way. `plan_indexes()` reports what it would create in `created_collections`, and
  `verify_indexes()` raises when a view is missing or differs.
- The pipeline function receives `client.model(Source).aggregate()`, and what it returns is the
  view's pipeline: stages that write (`$out`, `$merge`) and options of a request (`let()`, `hint()`,
  `collation()`) are refused. A view may read another view, of the same database. pyright (and
  Pylance) check `view_on=` and `pipeline=` and type the function's parameter as a
  `bsonic.Aggregation[dict[str, Any]]`; ty checks them too but leaves a lambda's parameter untyped,
  and mypy and pyrefly check no class keywords of a model: for those three, give a function of your
  own with that annotation (`def active(products:
  bsonic.Aggregation[dict[str, Any]]) -> bsonic.Aggregation[Any]`).
- **A view of a [polymorphic model](#polymorphic-models)'s subclass** (`view_on=Food`) reads its
  documents as a read of the subclass does: its pipeline starts with a `$match` of the entities of
  the subclass and of its own subclasses (`{"_type": {"$in": ["drink", "food"]}}`), and so does a
  `lookup()` of a subclass in a pipeline. The server stores that list, so it must be the same in
  every process: the subclasses that declare an entity must be declared in the subclass's module,
  which any process that builds the pipeline imports. `plan_indexes()`, `ensure_indexes()` and
  `verify_indexes()` raise `TypeError` for a view whose source, or a model it looks up, has one
  declared in another module, since a process that does not import that module would store or
  expect another pipeline, and the view would show other documents. To view a subtree whose
  subclasses live in several modules, declare the view on the collection's model and name the
  entities in its pipeline (`view_on=Product, pipeline=bsonic.raw_pipeline([{"$match": {"_type":
  {"$in": ["food", "drink"]}}}])`).
- The in-memory MongoDB of `bsonic.testing` answers views as a server does.

## Time series collections

A model declared with `timeseries=bsonic.TimeSeries(...)` is stored in a
[time series collection](https://www.mongodb.com/docs/manual/core/timeseries-collections/), which
MongoDB keeps in buckets by a time field and a meta field (the series a document belongs to: a
sensor, a source). The collection must be created as one: `ensure_indexes()` does it before
creating its indexes, since a first insert would create a plain collection that can never become
one ([ADR 0053](../adr/0053-time-series-collections-and-views-declared-on-models.md)).

<!-- check-setup
from datetime import UTC, datetime, timedelta

from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class Sensor(bsonic.Document):
    name: Attr[str]
    site: Attr[str] = field(default="lab")


class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries(
        "taken_at", meta_field="sensor", granularity="minutes", expire_after=timedelta(days=30)
    ),
):
    taken_at: Attr[datetime]
    sensor: Attr[Sensor]
    celsius: Attr[float]

    by_sensor = bsonic.Index("sensor.name", "taken_at")


await client.ensure_indexes(Reading)  # a deployment step: the collection, then its indexes
readings = client.model(Reading)
now = datetime.now(UTC)
await readings.batch_create(
    [Reading(taken_at=now - timedelta(minutes=m), sensor=Sensor(name="t1"), celsius=20.5 + m) for m in range(3)]
)
latest = await readings.find(Reading.sensor.name == "t1").sort(Reading.taken_at.desc()).first()
await readings.update_many(Reading.sensor.name == "t1", Reading.sensor.site.set("roof"))  # the meta field
await readings.delete(latest, returning=False)  # deleteOne
```

| `TimeSeries(...)` | What it sets |
| --- | --- |
| `time_field` | The field of each document's time: a required `datetime` field (MongoDB refuses a document without one) |
| `meta_field=` | The field that tells the series apart; any field but the id, the time field and a reference to one of several models (`Ref[A] \| Ref[B]`), an embedded document as often as not |
| `granularity=` | `"seconds"` (MongoDB's default), `"minutes"` or `"hours"`: how far apart a series' documents usually are |
| `bucket_max_span=` | The longest time a bucket holds (whole seconds or a `timedelta`, at most a year), in place of a granularity |
| `expire_after=` | Delete documents this long after their time (whole seconds or a `timedelta`; MongoDB takes no longer than the time since 1970) |

- **MongoDB keeps the documents mostly as written**, and bsonic refuses before any request what it
  would refuse (`TypeError`, saying what to do instead): `put()`, a `save()` or `update()` of a
  stored document, `find_one_and_update()`, `find_one_and_delete()`, `get_or_create()`, and
  `delete()` that returns the document (`delete(returning=False)` sends `deleteOne`).
  `update_many()` takes a filter on the meta field alone and actions that change it alone, without
  an upsert or a pipeline; `delete_many()` takes any filter. In a transaction, MongoDB takes no
  write of a time series collection but the delete of one document. Change streams are refused
  too.
- **Delete rules of references to the model** (a `"cascade"` of the documents that refer to a
  reading) run in a transaction with the delete, as `delete(returning=False)` of one document
  runs them. MongoDB deletes many documents of a time series collection outside transactions
  only, so when rules apply, `delete_many()` and `find(...).delete()` raise `TypeError` before any
  request unless they say `atomic=False` (the rules are written after the delete, and a failure
  part way leaves what was written) or `rules=False` (the documents are deleted without them).
- **What the class may declare**: unique and text indexes are refused, hashed keys of the time
  field and of measurement fields (a field of the meta field may be hashed), and TTL indexes but
  those of the time field whose partial filter reads the meta field alone, through `$and` and
  `$or` too (`expire_after=` expires documents; a subclass's are refused too, since its indexes cover
  its documents through the type attribute, a measurement field); so are `version()` and
  `updated_at()`, which change on each update of one document, a shard key (sharded time series
  collections are left to the dict-level API), and delete rules other than `"deny"`, whose writes
  run in the delete's transaction.
- **Changes**: `ensure_indexes(modify=True)` changes the expiry, a coarser granularity or a longer
  bucket span in place (`collMod`), which raise `CollectionMismatchError` without it; a bucket
  span becomes a granularity only if the granularity's span and rounding are at least as long
  (seconds: 3600 s and 60 s, minutes: 86400 s and 3600 s, hours: 2592000 s and 86400 s; a
  `bucket_max_span` rounds to itself). MongoDB changes nothing else: other time or meta fields, a
  finer granularity, a shorter span or a plain collection or a view under the name raise
  `CollectionMismatchError` even with `modify=True` (copy the documents into a new collection). So
  does a model without `timeseries=` whose name holds a time series collection, before any index
  is created on it. MongoDB creates an index of the meta and time fields itself
  (`sensor_1_taken_at_1`), which reports list as undeclared, or as adopted by a declared index of
  those keys under another name, and which serves the reads of a delete rule on the meta field (no
  lint asks for another).
- The in-memory MongoDB of `bsonic.testing` stores a time series collection as a plain collection
  that keeps its options and refuses the writes MongoDB refuses, with MongoDB's codes; it does not
  expire documents.
- **The meta field's documents are stored with their fields sorted.** MongoDB, and the in-memory
  MongoDB, store the embedded documents of the meta field with their fields sorted by name (byte
  by byte, at every level, in lists too) when a document is inserted, whatever order the model
  declares them in. bsonic sorts the documents it compares the meta field with the same way
  (`Reading.sensor == Sensor(...)`, `!=`, `is_in()`, `not_in()`, a list's `contains()`, a
  `Reading.sensor.location == Location(...)` of a document inside it; in queries, `update_many()`,
  `delete_many()`, `distinct()`, aggregations' `match()`, of the documents `lookup()` added too,
  and joins), those that expressions compare it with or give in its place
  (`Reading.sensor.if_null(default) == Sensor(...)`, `expr.cond(Reading.sensor == Sensor(...), ...)`,
  in conditions and in an aggregation's `group()` and `project()`), and those that its updates
  set it to (`Reading.sensor.set(...)`, `push()`, ...), so what bsonic writes and what it finds
  agree. Another field's documents keep the order their class declares, so a comparison of the
  meta field's documents with another field's (`Reading.sensor == Reading.spare` of a second
  `Sensor` field, or an `if_null()` or a `cond()` that gives one or the other) is refused when it
  is built: compare their fields one by one (`Reading.sensor.name == Reading.spare.name`). A view of a time series collection (`view_on=Reading`) reads the documents as the
  collection stores them, so its field of the meta field's stored name is compared the same way.
  A meta field that holds a reference to one of several models (`Ref[A] | Ref[B]`, stored, read
  and joined as `{"model": name, "id": id}` in that order) is refused when the class is created,
  since its documents would not read back: hold such a reference in another field.
  An update that another tool sent (`$set` of the meta field) stores the order it was given,
  which a condition on the whole document then does not find: compare its fields one by one
  (`Reading.sensor.name == "t1"`), which match whatever the order, or set the field again with
  bsonic. Raw filters and updates (`bsonic.raw_filter()`, `raw_update()`) are sent as they are.
- **`update_many()` takes no filter that compares the meta field with documents in a list**:
  `is_in()` or `not_in()` of documents, `==` of a list of documents or of a document that holds
  one, an `elem_match()` of `|`. MongoDB refuses such an update (72) as if it read another field,
  so bsonic raises `TypeError` before any request; compare the documents' fields instead.
  `delete_many()` and reads take these filters.

## Codecs

A field of a type bsonic does not store itself takes a codec: an object with `validate()`
(checks an assigned value), `encode()` (to a value bsonic stores) and `decode()` (back).
Subclass `bsonic.Codec`:

<!-- check-setup
from dataclasses import dataclass

from bsonic import Attr, field


@dataclass
class Money:
    cents: int
    currency: str
-->
<!-- check: alone, strict -->
```python
from typing import Any, cast, override


class MoneyCodec(bsonic.Codec[Money]):
    @override
    def validate(self, value: object) -> Money:
        if not isinstance(value, Money):
            raise ValueError(f"expected Money, got {type(value).__name__}")
        return value

    @override
    def encode(self, value: Money) -> dict[str, object]:
        return {"cents": value.cents, "currency": value.currency}

    @override
    def decode(self, value: object) -> Money:
        if not isinstance(value, dict):
            raise ValueError("expected a document")
        document = cast("dict[str, Any]", value)  # isinstance() leaves its keys and values unknown
        return Money(document["cents"], document["currency"])


class Invoice(bsonic.Model, collection="invoices"):
    total: Attr[Money] = field(codec=MoneyCodec())
```

`isinstance(value, dict)` narrows `object` to a `dict` of unknown keys and values, which pyright's
strict mode refuses to pass on (`reportUnknownArgumentType`): the `cast()` says what the codec
reads, and the codecs of this page pass strict mode as they are.

A stored value that `decode()` cannot read, whatever it raises (the `KeyError` of a document
without `cents` here, or a `ValueError`), is a document that does not fit its field: the read
raises `DocumentDecodeError`, or does what its `on_decode_error` says ([Documents that do not
fit](repositories.md#documents-that-do-not-fit)). The error names the field and the codec, with the
message of a `ValueError` or a `TypeError` (which, as `validate()`'s, says what is wrong without
quoting the value); any other exception's text is incidental (a `KeyError` quotes the key), so the
message names its class (`total: Money cannot read the stored value: it raised KeyError`), and the
exception is the error's `__cause__`.
`MemoryError`, and what is not an `Exception` (`KeyboardInterrupt`), stop the read.

`None` never reaches the codec of an optional field (`Attr[Money | None]`), which stores `None` as
`null` itself; only a field of `Any` or `object` hands `None` to its codec. A field of a type
without `| None` refuses `None` even when the codec's `validate()` or the type's own pydantic schema
takes it: where the instance is built or the field assigned (`bsonic.ValidationError`, or pydantic's
`ValidationError` on a `bsonic.PydanticModel`), and in any write, at any depth (`list[Money]`), with
`InvalidDocumentError` (`Invoice.total: got None, which Money does not allow: declare Money | None
to store None as null`), rather than hand it to `encode()`. A field stored by a codec whose default is `None` while its type does not allow `None`
(`total: Attr[Money] = field(default=None)`, or a pydantic `total: Money = None`) is refused when
the class is created, also when the codec's `validate()` or the type's own pydantic schema takes
`None`: declare it `Money | None`. So is a pydantic field of a type bsonic stores as pydantic dumps
it, or as a secret (`website: HttpUrl = None`, `password: SecretStr = None`), whose write would fail
the same way: `HttpUrl | None`. A pydantic field of any other type that defaults to `None` without
allowing it (`n: int = None`) is refused too ([pydantic models](pydantic.md)).

`bsonic.UUIDCodec(legacy="java")` reads and writes UUIDs as binary subtype 3, in the byte order
that older drivers of a language wrote (`"python"`, `"java"` or `"csharp"`).

### Codecs of types

A type that many fields hold (a timestamp class, a money type, an id wrapper) declares its codec
once, rather than on each field. A class of the application's own declares it on itself, as
`__bsonic_codec__`:

<!-- check: script, strict -->
```python
import asyncio
from typing import ClassVar, override

import bsonic
from bsonic import Attr, field


class Millis:
    """Milliseconds since 1970, as other programs store timestamps."""

    __bsonic_codec__: ClassVar[bsonic.Codec["Millis"]]

    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Millis) and other.ms == self.ms

    def __hash__(self) -> int:
        return hash(self.ms)


class MillisCodec(bsonic.Codec[Millis]):
    @override
    def validate(self, value: object) -> Millis:
        if not isinstance(value, Millis):
            raise ValueError(f"expected Millis, got {type(value).__name__}")
        return value

    @override
    def encode(self, value: Millis) -> bsonic.Int64:
        return bsonic.Int64(value.ms)

    @override
    def decode(self, value: object) -> Millis:
        if not isinstance(value, int):
            raise ValueError("expected an integer of milliseconds")
        return Millis(value)


Millis.__bsonic_codec__ = MillisCodec()


class Session(bsonic.Model, collection="sessions"):
    started: Attr[Millis]  # no codec= needed
    pings: Attr[list[Millis]] = field(default_factory=list)


async def main() -> None:
    async with bsonic.testing.memory_client() as client:
        await Session.create(client, started=Millis(1714566615123), pings=[Millis(1714566616000)])
        assert await Session.find(client, Session.started >= Millis(1714566615000)).count() == 1

        # Documents without a model use it too: filters, updates, pipelines, raw_filter(), F(...).
        sessions = client.collection("sessions")
        assert await sessions.count_documents({"started": {"$gte": Millis(1714566615000)}}) == 1
        assert await sessions.count_documents({"started": {"$type": "long"}}) == 1


asyncio.run(main())
```

A class the application does not own (a library's, the standard library's) is registered instead,
with `bsonic.register_codec(cls, codec)`, as the application starts:

<!-- check: script, strict -->
```python
import asyncio
from fractions import Fraction
from typing import cast, override

import bsonic
from bsonic import Attr


class FractionCodec(bsonic.Codec[Fraction]):
    @override
    def validate(self, value: object) -> Fraction:
        if not isinstance(value, Fraction):
            raise ValueError(f"expected Fraction, got {type(value).__name__}")
        return value

    @override
    def encode(self, value: Fraction) -> list[int]:
        return [value.numerator, value.denominator]

    @override
    def decode(self, value: object) -> Fraction:
        if not isinstance(value, list):
            raise ValueError("expected [numerator, denominator]")
        numerator, denominator = cast("list[int]", value)  # a ValueError unless there are two
        return Fraction(numerator, denominator)


bsonic.register_codec(Fraction, FractionCodec())  # before the model classes that hold Fraction


class Recipe(bsonic.Model, collection="recipes"):
    portions: Attr[dict[str, Fraction]]


async def main() -> None:
    async with bsonic.testing.memory_client() as client:
        recipe = await Recipe.create(client, portions={"flour": Fraction(3, 4)})
        assert (await client.model(Recipe).get_or_raise(recipe.id)).portions == {"flour": Fraction(3, 4)}


asyncio.run(main())
```

Either way:

* Every field of the type uses the codec, at any depth (`list[Millis]`, `dict[str, Millis]`,
  `Millis | None`, embedded documents, unions of documents), in native models and
  `PydanticModel`s; conditions and update actions encode their values with it
  (`Session.started >= Millis(...)` compares the stored integers), as they do a field's codec. A
  union of the type with other values (`Millis | str`) is refused, as with a field's codec: a
  codec does not say which BSON types it stores, so a read could not tell the members apart.
* A field's own codec wins: `field(codec=...)` (or `bsonic.UseCodec(...)`) stores that field
  another way.
* Subclasses take their base's codec, unless they declare their own (`__bsonic_codec__ = None`
  for none).
* Documents without a model (`client.collection(...)`'s writes, filters and updates,
  `bsonic.raw_filter()`, `bsonic.raw_update()`, pipeline stages, `bsonic.F(...)`, `Any` fields)
  store an instance as the codec's `encode()` returns it, after its `validate()`. Reads of them
  give back what is stored (the integer, above): bsonic never guesses a class from a stored value.
  A value of a class with no codec is refused, as before (`InvalidDocumentError`), never turned
  into text.
* What a codec returns is a value: a key in it that starts with `$`, holds a `.`, or is empty is
  refused (`InvalidDocumentError`), even inside a filter or pipeline whose own keys are
  operators.
* Classes that bsonic stores itself (`str`, `int` and the other types of the table above, their
  subclasses, enums, documents and models) take no codec of their type, since documents without a
  model would store them as what they are: `register_codec()` refuses them, and a field of such a
  class that declares `__bsonic_codec__` is refused when its model class is created. Give the
  fields that need another form `field(codec=...)`.
* Register before the model classes that hold the type are created: they resolve how they store
  each field when they are created. A native model refuses a field of a class with no codec
  (`TypeError`, naming both ways to give it one); `register_codec()` refuses a class that a
  pydantic model, an embedded document or a projection's class created before it stores in another
  way, naming its fields. A field of a parameterized generic class (`Box[int]`) is stored with the
  codec of its class (`Box`). A second codec for a
  registered class is refused too: documents written already hold the first one's form. The same
  codec again is fine, and so is an instance of its class with the same attributes, as a module
  that registers is imported twice or reloaded (`importlib.reload`) makes it; the first stays.

See [ADR 0040](../adr/0040-codecs-declared-once-per-type.md) for why the registry is process-wide.

### Datetimes as epoch milliseconds

Collections that other programs write often hold timestamps as numbers of milliseconds since
1970-01-01 (`Date.now()` in JavaScript) rather than as BSON dates. `bsonic.EpochMillisCodec()` keeps
that form: the field holds aware `datetime` values in UTC, as a `datetime` field does, and stores each
as a 64-bit integer of milliseconds. `bsonic.created_at()` and `bsonic.updated_at()` take it too:

<!-- check-setup
from datetime import UTC, datetime, timedelta
from typing import Any

from bsonic import Attr, field
-->
<!-- check -->
```python
class Event(bsonic.Model, collection="events"):
    name: Attr[str]
    at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
    created: Attr[datetime] = bsonic.created_at(codec=bsonic.EpochMillisCodec())
    updated: Attr[datetime] = bsonic.updated_at(codec=bsonic.EpochMillisCodec())


launch = datetime(2024, 5, 1, 12, 30, 15, 123000, tzinfo=UTC)
event = await Event.create(client, name="launch", at=launch)  # stored as {"at": 1714566615123, ...}
since = await Event.find(client, Event.at >= launch - timedelta(days=1)).all()  # {"at": {"$gte": 1714480215123}}
assert since == [event]
```

The conversion is exact, as bsonic's others are: a datetime without a time zone, or with microseconds
that are not whole milliseconds, is refused (`ValidationError`) rather than rounded, where it is
assigned and in the values of conditions and update actions alike, which `datetime.now(UTC)` nearly
always has: truncate such values first
(`value.replace(microsecond=value.microsecond // 1000 * 1000)`); and a stored value that is not a whole number of milliseconds in the years 1 to 9999 fails
to read with `DocumentDecodeError`. Reads take 32- and 64-bit integers, and doubles of whole numbers
(JavaScript's drivers store large numbers as doubles); writes store 64-bit integers. Conditions and
sorts on the field compare the stored milliseconds, so a condition reaches the documents of other
writers too. A TTL index needs BSON dates, since MongoDB expires a document only by a date: a TTL
index on such a field (`bsonic.TTL()`, `Index(..., expire_after=...)`) is refused when the class is
created.

That makes "now" a value of its own: `bsonic.EpochMillisCodec.now()` is the time now in UTC,
truncated to whole milliseconds, for a default (`default_factory=bsonic.EpochMillisCodec.now`) and
the bound of a condition. `bsonic.created_at()` and `updated_at()` need nothing: bsonic takes their
time to the millisecond.

<!-- check: script -->
```python
import asyncio
from datetime import datetime, timedelta

import bsonic
from bsonic import Attr, field


class Visit(bsonic.Model, collection="visits"):
    path: Attr[str]
    at: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=bsonic.EpochMillisCodec())
    updated: Attr[datetime] = bsonic.updated_at(codec=bsonic.EpochMillisCodec())


async def main() -> None:
    async with bsonic.testing.memory_client() as client:
        await Visit.create(client, path="/")
        since = bsonic.EpochMillisCodec.now() - timedelta(hours=1)  # not datetime.now(UTC)
        recent = await Visit.find(client, Visit.at >= since).count()
        assert recent == 1


asyncio.run(main())
```

To move such a field to BSON dates instead, drop the codec and convert the documents that still hold
numbers in an upgrade, which runs for the documents that fail to read; `save()` and `put()` write
what it changed. Until every document is written again (a [migration that runs
once](patterns.md#migrations-that-run-once) reads and saves them), conditions on the field miss the
documents still stored as numbers:

<!-- check -->
```python
class Signup(bsonic.Model, collection="signups"):
    at: Attr[datetime]  # a BSON date

    @bsonic.upgrade
    @classmethod
    def at_from_milliseconds(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("at"), int | float):  # stored as epoch milliseconds before
            document["at"] = bsonic.EpochMillisCodec().decode(document["at"])
        return document


await client.collection("signups").insert_one({"at": 1714566615123})  # as the old code stored it
old = await Signup.find(client).one()
assert old.at == launch
await old.save()  # writes what the upgrade changed: a BSON date now
assert await Signup.find(client, Signup.at == launch).count() == 1
```

## Change streams

A model declared with `change_stream_images=True` (where its collection is declared) has its
collection keep the documents before and after each change, which change streams read as
`change.old` and `change.new`; `client.ensure_indexes(Order)` turns that on. See
[Change streams](change-streams.md#models).

<!-- check-setup
from bsonic import Attr
-->
<!-- check: alone -->
```python
class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str]
```

## Describing a model

`bsonic.schema_of(Model)` returns what a model class declares as frozen, read-only data, the same for
native and pydantic models and for embedded documents ([ADR 0043](../adr/0043-schema-of-describes-what-a-model-declares.md)):
tools that work on any model use it (admin pages, serializers, documentation, API layers that decide
what a client may sort by). It does no I/O and holds no private objects of bsonic's.

<!-- check: alone -->
```python
from bsonic import Attr, field


class Account(bsonic.Model, collection="accounts"):
    email: Attr[str] = field(unique=True, max_length=80)
    age: Attr[int | None] = field(default=None, ge=0)


schema = bsonic.schema_of(Account)
schema.collection  # "accounts"
schema.id  # "id"
email = schema.fields["email"]  # a FieldSchema, by Python name
email.stored_name, email.type.kind, email.unique, email.max_length  # ("email", "str", True, 80)
schema.fields["age"].type.nullable  # True: `int | None` is the kind "int", nullable
[index.name for index in schema.indexes]  # ["email_1"]
print(schema)  # a table of the fields, the indexes, the shard key and the entities
```

| Part | What it holds |
| --- | --- |
| `ModelSchema` | `model`, `kind` (`"model"` or `"document"`), `collection`, `database`, `id`, `fields`, `properties` (stored properties), `indexes`, `shard_key`, `entity`, `type_attribute`, `entities` and the class options |
| `FieldSchema` | `name`, `stored_name`, `type`, `declared_in`, `required`, `default` / `default_factory` / `factory_takes_values`, `role`, the constraints (`min_length`, `max_length`, `pattern`, `ge`, `gt`, `le`, `lt`, `subtype`, `validators`), `unique`, `index`, `immutable`, `secret`, `read_names`, `on_delete`, `on_delete_hooks`, `owns_files`, `store_none`, `reference`, `description` |
| `TypeSchema` | `kind` (`"str"`, `"list"`, `"document"`, `"union"`, `"enum"`, `"ref"`, `"refs"`, `"codec"`, ...), `name`, `nullable`, `bson` (the BSON types it is stored as), and by kind `element`, `members`, `classes`, `model`, `models` (of `"refs"`: each model by the name its references store), `enum`, `values`, `codec` |
| `IndexSchema`, `ShardKeySchema` | The indexes `ensure_indexes()` creates (stored keys, unique, TTL, partial filter, who declares them) and the shard key |

The result is a snapshot built on each call (keep it when you call often); it cannot change the
class, and its mappings and dataclasses are read-only.

## Instances

| | |
| --- | --- |
| `instance.to_document()` | The document as stored: stored names, the id first, enums as their values |
| `Model.from_document(document)` | An instance of a stored document (of the class its entity names) |
| `instance.to_dict()` | The values by Python name, embedded documents as dicts |
| `instance.copy(**changes)` | A new, unsaved instance with the same values and the same id (the fields bsonic sets start empty, and undeclared keys stay behind); `copy(id=bsonic.ObjectId())` for a new document. It is not bound to a repository: write it with a repository's `create()` or `put()`, or its own `create(client)`; without a client, its methods use the [current client](repositories.md#without-passing-the-client), and raise `RuntimeError` when there is none |
| `instance.validate()` | Every field and model validator again |
| `copy.copy()`, `copy.deepcopy()`, `copy.replace()` (Python 3.13+), `pickle` | Exact duplicates, bound to the instance's repository and its stored document (an unpickled one is not bound) |
| `==` | The same class and the same values; instances are not hashable |

Instances that bsonic reads are built without `__init__` and without validation: Rust checks
each stored value against its field's type as it builds them, in about the time it takes to
build a `dict` of the same document.
