# Modeling

A model is a class whose instances are the documents of one collection. Its fields are typed,
validated when they are set, and stored as the BSON types their annotations say. Embedded
documents are classes too.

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


ada = User(email="Ada@Example.com", name="Ada", age=36)
ada.email                                # "ada@example.com": the validator normalized it
ada.age = -1                             # ValidationError: age: must be >= 0
User.age                                 # the field's path, for queries and indexes
```

Type checkers know the constructor (which fields are required, and their types), the values on
instances (`ada.age` is `int | None`) and the paths on the class (`User.age` is
`Attr[int | None]`), which build conditions and updates ([Queries and updates](queries.md)).
Reading a value runs no Python code: values live in the instance's `__slots__`.

A client's repositories read and write them ([Reading and writing models](repositories.md));
`to_document()` and `from_document()` convert to and from the documents that collections of
dicts take.

## Fields

Annotate each field `Attr[T]`, and give it options with `field()`:

| Option | Meaning |
| --- | --- |
| `default=`, `default_factory=` | The value when the constructor gets none, and when a stored document lacks the field. A mutable default (a list, a dict, a document) is copied for each instance. |
| `stored_name=` | The key the field is stored under (default: its name). It cannot be empty, start with `$` or contain `.`. |
| `read_names=` | Keys the field was stored under before a rename (see [Changing shapes](#changing-shapes)). |
| `min_length=`, `max_length=` | Lengths of strings, bytes, lists, sets and dicts. |
| `pattern=` | A regular expression that strings must match as a whole. |
| `ge=`, `gt=`, `le=`, `lt=` | Bounds of numbers, dates and other ordered values. |
| `validators=` | Callables `value -> value` that check, and may normalize, a value; they raise `ValueError`. |
| `unique=`, `index=` | Indexes on the field. |
| `immutable=` | The value cannot change once stored. |
| `secret=`, `repr=` | Keep the value out of `repr()`. |
| `codec=` | How a type bsonic does not store itself is stored (see [Codecs](#codecs)). |
| `discriminator=` | Which field tells the documents of a union apart (see [Unions](#unions)). |
| `description=` | Documentation. |

Defaults go in `field(default=...)`: a bare `= 0` works at runtime, but type checkers refuse
it. A field without a default is required. `X | None` makes `None` a value, not a default:
`age: Attr[int | None]` is required (pass `None`), and a stored document without it reads as
`None`.

Every other annotation in a model's body is refused, since type checkers would take it for a
constructor argument: class attributes are `ClassVar[...]`, and other instance attributes need a
slot (`__slots__ = ("_cache",)`). Field names cannot start with `_` (use `stored_name=` for
such keys), nor be a name of the model API (`save`, `find`, `copy`, ...).

### Types

A field's annotation decides how its values are stored:

| Annotation | Stored as | Assignment also takes |
| --- | --- | --- |
| `str` | string | `str` subclasses (`StrEnum` members), stored as `str` |
| `int` | 32- or 64-bit integer | `IntEnum` members (as `int`) |
| `float` | double | `int` |
| `Decimal` | decimal128 | `int` |
| `bool` | boolean | |
| `bytes` | binary (subtype 0) | `bytearray`, `memoryview` |
| `datetime` | UTC datetime | aware datetimes in any time zone (converted to UTC) |
| `date` | UTC datetime at midnight | |
| `timedelta` | 64-bit integer of milliseconds | |
| `UUID` | binary (subtype 4) | its text |
| `bsonic.ObjectId` | ObjectId | its 24 hexadecimal digits |
| an `Enum` of `str`, `int` or `bool` values | the member's value | the value |
| `Literal["a", "b"]` | the value | |
| `list[T]`, `tuple[T, ...]`, `set[T]`, `frozenset[T]` | array | any of these (sets refuse duplicates when read) |
| `dict[str, T]` | document | any `Mapping` with `str` keys |
| a `bsonic.Document` class | document | |
| `X \| None` | `X`, or null | |
| `X \| Y` | `X` or `Y` | |
| `Any`, `bsonic.JsonValue` | any BSON value, as the client decodes it | |

Datetimes must be aware (`datetime.now(UTC)`), and like timedeltas they keep milliseconds, as
BSON does: an instance holds what a read returns. Integers fit in 64 bits; larger ones go in a
`Decimal` or a `str`. Keys of dicts cannot be empty, start with `$` or contain `.`, since MongoDB
would read them as operators or paths, and neither can the keys of `Any` values: writing such a
value raises `InvalidDocumentError`.

A stored document is checked as it is read: a value of another type makes the read raise
`DocumentDecodeError`, which names the field and the stored BSON type. A read takes what other
writers store for the same value: a whole double in an `int` field, an integer in a `float` or
`Decimal` field (when it is exact).

### Validation

Values are validated when an instance is constructed and when a field is assigned. A
`ValidationError` lists every problem in `.errors`, one `FieldError(path, message, value)` each.
Messages never quote values (they may be personal data), and mask the keys of dicts:

```python
try:
    User(name="", age=-1)
except bsonic.ValidationError as error:
    for problem in error.errors:
        print(problem.path, problem.message)  # email is required; name must have a length of ...
```

Rules across fields are methods marked `@bsonic.validator`. They run after the fields are
checked, on construction and in `instance.validate()`, and raise `ValueError`:

```python
class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[datetime]
    ends: Attr[datetime]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")
```

Assigning checks the assigned field only; `validate()` checks every field again (a list appended
to after validation, say) and the model validators.

## The id

Every model has the field `id`, stored as `_id`: a new `ObjectId` for each new instance. A model
redeclares it for another type:

```python
class Country(bsonic.Model, collection="countries"):
    id: Attr[str] = bsonic.id_field()  # a natural key: required in the constructor


class Device(bsonic.Model, collection="devices"):
    id: Attr[UUID] = bsonic.id_field(default_factory=uuid4)
```

An id cannot be `None`, `Any` or an array, and cannot change once stored. Type checkers see the
inherited id as `Any`, so that models can redeclare it; a model that wants its ObjectId typed
redeclares it too: `id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`.

## Fields that bsonic sets

`bsonic.created_at()` and `bsonic.updated_at()` declare datetimes set when the document is first
written and on every write; `bsonic.version()` declares a random token (`Attr[str]`) that every
write replaces, for optimistic locking. The constructor does not take them, and reading one
before the first write raises `FieldNotLoadedError` (an `AttributeError`). `bsonic.ttl()`
declares the datetime that expires the document.

## Embedded documents, lists and dicts

A `bsonic.Document` class is stored as an embedded document. Documents nest to any depth, in
lists and in dicts, and have the same fields, validation and methods as models, without a
collection or an id.

### Unions

A union's members must be stored as different BSON types, so that a stored value says which one
it is: `int | str` works, `int | timedelta` (both stored as integers) is refused when the class
is created. Documents are all stored as documents, so a union of document classes needs a
discriminator: a field that each class declares as a `Literal` of one value.

```python
class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Drawing(bsonic.Model, collection="drawings"):
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")
```

The discriminator applies to the union wherever it is in the field: alone, in a list or a dict,
or with `| None`.

## Enums and literals

An `Enum` field stores its members' values (`str`, `int` or `bool`), and reads them back as
members; a stored value that the enum does not declare makes the read fail. `Literal[...]`
fields work the same way with plain values.

## Changing shapes

Stored documents outlive the code that wrote them. bsonic reads them as follows:

* **Keys that no field declares** are kept: `bsonic.undeclared(instance)` returns them, and
  writing the whole document back keeps them. `undeclared="forbid"` (a class keyword) makes
  reading a document with one raise `DocumentDecodeError` instead.
* **Renamed fields** read their old keys with `read_names=`: a document without the field's
  key reads it from the first old one it has (`name: Attr[str] = field(stored_name="n",
  read_names=("full_name",))`).
* **A field added later** reads as its default, and a required one makes the read fail.
* **Anything else** goes through an upgrade, a classmethod marked `@bsonic.upgrade`. It runs only
  for documents that fail to read, gets the document as a `dict` and returns it fixed:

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

## Codecs

A field of a type bsonic does not store itself takes a codec: an object with `validate()`
(checks an assigned value), `encode()` (to a value bsonic stores) and `decode()` (back).
Subclass `bsonic.Codec`:

```python
class MoneyCodec(bsonic.Codec[Money]):
    def validate(self, value: object) -> Money:
        if not isinstance(value, Money):
            raise ValueError(f"expected Money, got {type(value).__name__}")
        return value

    def encode(self, value: Money) -> dict[str, object]:
        return {"cents": value.cents, "currency": value.currency}

    def decode(self, value: object) -> Money:
        if not isinstance(value, dict):
            raise ValueError("expected a document")
        return Money(value["cents"], value["currency"])


class Invoice(bsonic.Model, collection="invoices"):
    total: Attr[Money] = field(codec=MoneyCodec())
```

`bsonic.UUIDCodec(legacy="java")` reads and writes UUIDs as binary subtype 3, in the byte order
that older drivers of a language wrote (`"python"`, `"java"` or `"csharp"`).

## Instances

| | |
| --- | --- |
| `instance.to_document()` | The document as stored: stored names, the id first, enums as their values |
| `Model.from_document(document)` | An instance of a stored document (of the class its entity names) |
| `instance.to_dict()` | The values by Python name, embedded documents as dicts |
| `instance.copy(**changes)` | A new instance with the same values and the same id; `copy(id=bsonic.ObjectId())` for a new document |
| `instance.validate()` | Every field and model validator again |
| `copy.copy()`, `copy.deepcopy()`, `copy.replace()`, `pickle` | Exact duplicates (an unpickled one is not bound to a repository) |
| `==` | The same class and the same values; instances are not hashable |

Instances that bsonic reads are built without `__init__` and without validation: Rust checks
each stored value against its field's type as it builds them, in about the time it takes to
build a `dict` of the same document.
