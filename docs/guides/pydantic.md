# Pydantic models

`bsonic.PydanticModel` is a pydantic model that bsonic stores in a collection. It validates,
dumps, serializes to JSON and describes itself with a JSON schema as any pydantic model does, so
the same class can be a FastAPI request or response model. It also has everything a
`bsonic.Model` has: repositories, typed paths for queries and updates, saves of what changed with
a version check, unique errors, indexes, batches, transactions, change streams and hooks. It
needs pydantic 2.11 or later:

```sh
uv add 'bsonic[pydantic]'
```

<!-- check -->
```python
from datetime import datetime
from typing import Annotated, ClassVar

from pydantic import BaseModel, Field, HttpUrl

import bsonic


class Address(BaseModel):  # plain pydantic models nest as embedded documents
    street: str
    city: str


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    visits: int = Field(default=0, ge=0)
    website: HttpUrl | None = None  # stored as pydantic dumps it to JSON
    address: Address | None = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city: ClassVar[bsonic.Index] = bsonic.Index("address.city")  # ClassVar: see below


ada = await Customer.create(client, email="ada@example.com", name="Ada")
ada.address = Address(street="St James's Square", city="London")  # validated by pydantic
await ada.save()  # sends what changed, if the document's version is still ada.version
await ada.increment(bsonic.attr(Customer.visits))
londoners = await Customer.find(client, bsonic.attr(Customer.address).city == "London").all()
```

`bsonic.attr()` gives type checkers the path of a field ([Typed paths](#typed-paths)); a path
into an optional embedded document (`address: Address | None`) starts with it, since they see
`Customer.address.city` as an attribute of a value that can be `None`.

bsonic imports pydantic only when a program uses `bsonic.PydanticModel`; without pydantic
installed, using it raises an `ImportError` that names the extra. [examples/pydantic_models.py](../../examples/pydantic_models.py)
runs all of this against a server.

## Fields and markers

Fields are pydantic's: annotations, `Field(...)` and `Annotated` metadata. bsonic's options of a
field are markers in its `Annotated[...]`, which pydantic ignores:

| Marker | Meaning (the option of a native model's `field()`) |
| --- | --- |
| `bsonic.Unique()` | A unique index on the field (`unique=True`, see [indexes](modeling.md#indexes)). |
| `bsonic.Indexed()` | An index on the field (`index=True`). |
| `bsonic.StoredName("n", read_names=("old",))` | The key the field is stored under, and keys it was stored under before a rename (`stored_name=`, `read_names=`). |
| `bsonic.CreatedAt()`, `bsonic.UpdatedAt()` | A `datetime \| None = None` that bsonic sets on the first write, and on every write (with `bsonic.UseCodec(bsonic.EpochMillisCodec())`, stored as epoch milliseconds). |
| `bsonic.Version()` | A `str \| None = None` that every write replaces, for optimistic locking (`version()`). |
| `bsonic.TTL()` | The `datetime` (or `datetime \| None`) that expires the document (`ttl()`). |
| `bsonic.UseCodec(codec)` | How a type is stored, with a [codec](modeling.md#codecs) (`codec=`). |
| `bsonic.BinaryOptions(subtype=5, max_length=16)` | On a `bsonic.Binary` field: the binary subtype it accepts and the length of its data (`subtype=`, `min_length=`, `max_length=`; pydantic validates them). |
| `bsonic.OnDelete("cascade")` | On a field of references (`bsonic.Ref[Author]`, optional, or a list of them): what a delete of the document it refers to does to the documents that hold it, `"cascade"`, `"nullify"`, `"pull"`, `"deny"` or `"ignore"` ([delete rules](modeling.md#delete-rules), `on_delete=`). |
| `bsonic.StoreNone(False)` | Leaves the key out while an optional field is `None` (`True` stores the null, where the class has `store_none=False`; `field(store_none=...)`, [leaving None out](modeling.md#leaving-none-out-of-stored-documents)). |
| `bsonic.Id()` | The id, stored as `_id` (`id_field()`): the field `id` by default, or the field it marks. |

Pydantic's own options mean what they do for native fields: `default` and `default_factory` (a factory
that takes the validated data, `lambda data: ...`, is what native `field(default_factory=...)` takes too),
`Field(frozen=True)` (pydantic refuses to assign the field, stored or not, with a `ValidationError`
of type `frozen_field`, and `save()` refuses with a `ValueError` a changed value that arrives
otherwise, through `model_copy(update=...)` say), `Field(discriminator=...)`, `description`, and
`repr=False`. Bounds and lengths (`ge`, `gt`, `le`, `lt`, `min_length`, `max_length`, in
`Field(...)` or `Annotated` constraints) are pydantic's to check, and bsonic's update actions keep
them on the server too: `increment()` of a field with `le=10` refuses to go past 10
([update actions](queries.md)).

Automatic fields default to `None`. Every write replaces `version` and `updated_at`, whatever the
instance holds, but only `create()` (and `save()` of an instance not yet written) sets
`created_at`: `put()` keeps the instance's value (it sets one only when the instance has none), and
`save()` writes a changed one. They are not input: `model_validate()`, `model_validate_json()`,
the constructor and a model nested in another refuse a value for one, by its name or its alias
(an `AliasPath` too: the value at its path), and in an object that `from_attributes=True` reads
(another model's extra fields, a dataclass; an instance of a bsonic model is code and is taken),
with a pydantic `ValidationError` (`None` is taken), so a request body validated into the model
cannot set `created_at` or `version`. Code sets them by assignment (an import or a migration:
`customer.created_at = imported` before its `put()`), and `from_document()` reads a document as
stored. Still, take request bodies in a model of their own that has only the fields clients choose
(`CustomerIn` in [the example](../../examples/pydantic_models.py)), and build or change the stored
model from its values: the id is input (`{"id": ...}`), so `put()` of a body validated into the
stored model replaces whichever document the client names.

Every model has the field `id`: a new `bsonic.ObjectId` for each instance. A model redeclares it
for another type; pyright wants `= Field()` on a field without a default that overrides one with
a default:

<!-- check -->
```python
class Country(bsonic.PydanticModel, collection="countries"):
    id: Annotated[str, bsonic.Id()] = Field()  # a natural key: required
    name: str
```

`bsonic.Id()` (or `bsonic.StoredName("_id")`) on a field of another name makes that field the id:
the model then has no field `id`, in pydantic's fields too (`model_dump()`, the JSON schema), and a
field named `id` that it declares is an ordinary one, stored as `id`
([The id](modeling.md#the-id)):

<!-- check -->
```python
class Product(bsonic.PydanticModel, collection="products"):
    sku: Annotated[str, bsonic.Id()]  # Product.get(client, "lamp"); bsonic.attr(Product.sku) == ... is _id
    name: str
```

The class keywords are the native models' (`collection=`, `database=`, `abstract=`, `entity=` and
`type_attribute=` for [polymorphic models](modeling.md#polymorphic-models), `undeclared=`,
`on_decode_error=`, `validate_reads=`, `change_stream_images=`, `view_on=`, `pipeline=`, `timeseries=` and `repository=`), and so are index declarations (`bsonic.Index(...)` and
`bsonic.ShardKey(...)` class attributes). Annotate those `ClassVar[bsonic.Index]` and
`ClassVar[bsonic.ShardKey]` on a `PydanticModel`: pydantic's mypy plugin (`plugins =
["pydantic.mypy"]`) refuses every class attribute of a pydantic model without an annotation
("Untyped fields disallowed"), and bsonic declares the index with or without one. `model_config` is pydantic's; `PydanticModel` sets
`validate_assignment=True`. Fields cannot be named as a method of the model API (`save`, `find`,
`update`, ...): keep such a key with `bsonic.StoredName("save")` on a field of another name.

## Types and how they are stored

- **Types bsonic stores itself** ([BSON types](../reference/bson-types.md)) are stored as for
  native models: numbers, strings, `bytes`, `bsonic.Binary`, datetimes in UTC to the millisecond, `UUID`,
  `ObjectId`, `Decimal`, enums by their values, `Literal`s, lists, sets, tuples of one type and
  dicts with string keys.
- **Plain pydantic models** (`BaseModel` subclasses without a collection) are embedded documents,
  at any depth, in lists and dicts too. Native models can embed them as well
  (`address: Attr[Address]`).
- **Native documents and `Attr[...]`** belong to native models: a `bsonic.Document` (or a native
  `bsonic.Model`) as a field's type, or a field annotated `Attr[int]`, is refused when the class is
  created, with what to write instead: embed a plain pydantic model with fields of plain types
  (`qty: int`), refer to a native model with `bsonic.Ref[...]`, or declare the model that holds it
  a native model throughout. (A model with `arbitrary_types_allowed=True` holds native documents
  as they are, unvalidated.)
- **Unions of models** need a discriminator, a field that each member declares as a `Literal` of
  one value: a stored document is read as the member its value names. When the members have one
  such field, under the same name, it is the discriminator (`payment: Card | Invoice`, each with its
  own `kind: Literal[...]`); `Field(discriminator="kind")` (or `Annotated[Card | Invoice,
  Field(discriminator="kind")]` in a list) names it, and must when several fields would do. A union
  whose members a stored value cannot tell apart is refused when the class is created (models
  without such a field, `str | IPv4Address`).
- **A discriminator that is a function** (pydantic's `Discriminator(function)`, each member
  `Annotated[Grid, Tag("grid")]`) tells the members apart without a tag field: bsonic calls the
  function with each stored document as a dict of its stored keys, as pydantic calls it with a
  dict of input, and reads the document as the member whose tag it returns. pydantic also calls
  it with an instance of a member, when a model is built from one (`Page(content=Rows(rows=2))`):
  a function that reads only dicts fails there with `Unable to extract tag using discriminator`,
  so it answers both, as `shape()` below does. Nothing more is
  stored; a document the function gives no member's tag of fails the read, naming the field. A
  write of an instance calls the function too, with the document it is about to store (`create()`
  and `put()` the whole document, `save()` the fields it changes), and refuses one that would read
  back as another member or as none (`ValidationError`, naming the field: a `Grid` whose fields are
  all left out is stored as `{}`, which the `shape()` below gives no tag of). An update action
  checks the value it stores the same way when it is built (`Page.content.set(Grid())`,
  `push()`, `add_to_set()`, the branches of an `expr.cond()` that `set()` stores); values of
  conditions are not checked, so a filter still finds documents stored in a form to repair. An
  update action of a part of a member (`Page.content.columns.set(2)`) is refused when it is built,
  since the function could read the changed document as another member: set the member whole, or
  change the instance and `save()` it; conditions on the parts are fine. The
  function sees the embedded document alone: a member that another field of the holder chooses
  (`layout`) takes `bsonic.ChosenBy(...)`, below. In a list, a dict or a tuple, the function goes in an inner `Annotated`, as a bare
  `Discriminator(shape)` or as `Field(discriminator=Discriminator(shape))`
  (`blocks: list[Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")], Discriminator(shape)]]`):

<!-- check: script -->
```python
import asyncio
from typing import Annotated, Any

from pydantic import BaseModel, Discriminator, Tag

import bsonic
from bsonic.testing import memory_client


class Grid(BaseModel):
    columns: int = 3


class Rows(BaseModel):
    rows: int = 1


def shape(value: Any) -> str | None:  # a stored document (a dict), or an instance
    if isinstance(value, dict):
        return "grid" if "columns" in value else "rows" if "rows" in value else None
    return "grid" if isinstance(value, Grid) else "rows" if isinstance(value, Rows) else None


class Page(bsonic.PydanticModel, collection="pages"):
    content: Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")], Discriminator(shape)]


async def main() -> None:
    async with memory_client() as client:
        page = await Page.create(client, content=Rows(rows=2))
        read = await client.model(Page).get_or_raise(page.id)
        assert isinstance(read.content, Rows)  # stored as {"rows": 2}, read through shape()


asyncio.run(main())
```

- **A member chosen by another field** of the model (a `layout` beside the `content`):
  `Annotated[Grid | Stack, bsonic.ChosenBy("layout", {"grid": Grid, "stack": Stack})]`, the marker
  of `field(chosen_by=...)`, whose rules the [modeling guide](modeling.md#a-member-chosen-by-another-field)
  gives (the field is declared before the union, as a `Literal`, an enum, an `int` or a `str`; nothing more is
  stored; reads, writes and update actions keep the two in agreement). The marker goes at the top
  of the field's annotation (or of a type alias that the field names), around the whole union: an
  optional field's `None` goes inside it, `Annotated[Grid | Stack | None, bsonic.ChosenBy(...)]`,
  since in `Annotated[Grid | Stack, bsonic.ChosenBy(...)] | None` it would mark one arm. Elsewhere,
  in a list or a dict, it is refused when the class is created. Validation builds the
  member that the field chooses from a dict of input, such as a request's JSON, where pydantic
  alone would take the first member that validates; an instance of a member is kept as it is, and
  a write refuses one that the field does not choose. An update action's `set()` of a dict of
  input to the union builds it the same way when the update sets the field too, and an update
  that sets such a dict without the field is refused, asking for an instance of a member:

<!-- check: script -->
```python
import asyncio
from typing import Annotated, Literal

from pydantic import BaseModel

import bsonic
from bsonic.testing import memory_client


class Columns(BaseModel):
    count: int = 1


class Rows(BaseModel):
    count: int = 1


class Sheet(bsonic.PydanticModel, collection="sheets"):
    layout: Literal["columns", "rows"]
    body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


async def main() -> None:
    sheet = Sheet.model_validate_json('{"layout": "rows", "body": {"count": 2}}')
    assert isinstance(sheet.body, Rows)  # pydantic alone would take Columns
    async with memory_client() as client:
        await client.model(Sheet).create(sheet)
        read = await client.model(Sheet).get_or_raise(sheet.id)
        assert isinstance(read.body, Rows)  # stored as {"count": 2}, chosen by layout


asyncio.run(main())
```

- **References to other models** (`customer: bsonic.Ref[Customer]`, `tags: list[bsonic.Ref[Tag]]`)
  store the target's id, as in native models ([references](modeling.md#references-between-models)).
  Validation takes a reference, an instance of the model or its id (in JSON, the id's JSON form);
  `model_dump()` gives the id, `model_dump(mode="json")` and FastAPI responses the id as the
  target's id has it in JSON (an `ObjectId`'s 24 hexadecimal digits), and the JSON schema
  describes that. A document of the target in the place of an id (an old export that embedded
  it) is refused, and its error says to take its `_id` first: a field that took one would read
  from a request body what is not an id ([an importer](web-applications.md#with-references)).
  A model whose fields are references stays exact: reads build the references without
  validation. [Strawberry](web-applications.md#graphql-with-strawberry) reads them as an `ID`
  through `bsonic.strawberry`.
- **A reference to one of several models** (`target: bsonic.Ref[Post] | bsonic.Ref[Photo]`) is
  validated and dumped as one value: a reference, an instance of one of the models, or
  `{"model": "Post", "id": ...}` (in JSON the id as its model's id has it), never an id alone; the
  JSON schema is that object ([a reference to one of several models](modeling.md#a-reference-to-one-of-several-models)).
  So it is in `| None`, lists, sets, tuples and dicts, and under `Annotated`
  (`list[Annotated[Ref[Post] | Ref[Photo], AfterValidator(check)]]`), whose metadata goes on the
  whole union, not on a member.
  In `Sequence[...]`, `Mapping[...]`, `OrderedDict[...]` or another container of `collections`, types
  bsonic does not know, it is stored as pydantic dumps
  it to JSON (the id as text), as a single reference there is: declare a `list` or a `dict` to
  store the ids as they are. A plain pydantic model that a model embeds marks such a union itself,
  `Annotated[Ref[Post] | Ref[Photo], bsonic.RefUnion()]` (bsonic does not change classes it does not
  own), and is refused without the mark.
- **Types bsonic does not know** (`HttpUrl`, `EmailStr`, `IPv4Address`, `tuple[int, str]`,
  `dict[int, str]`, dataclasses, `RootModel`s) are stored as pydantic dumps them to JSON
  (`TypeAdapter(T).dump_python(value, mode="json")`), and validated back when read. Conditions on
  them take values of the field and store them the same way
  (`Customer.website == "https://example.com"` matches `"https://example.com/"`). A type without
  a JSON form (an `arbitrary_types_allowed` class) is refused: store it with a codec.
- **A recursive type alias** (`type Tree = int | list[Tree] | None`) is stored as pydantic dumps it
  to JSON, the whole value: a datetime in it is stored as its text, so declare a field of its own
  for a date you query. `bsonic.JsonValue` and `pydantic.JsonValue` are stored as they are given.
  A native model refuses a recursive alias, saying what to declare instead
  (`Attr[bsonic.JsonValue]`, or a `bsonic.Document` with a field that holds a list of its own
  class).
- **Types with a codec of their own** (`__bsonic_codec__` on the class, or
  `bsonic.register_codec(cls, codec)`: [codecs of types](modeling.md#codecs-of-types)) are stored
  by it in every field that holds them, at any depth, without `bsonic.UseCodec(...)`, and before
  pydantic's JSON form: a field's own `UseCodec` still wins. A parameterized generic class
  (`Box[int]`) takes the codec of its class (`Box`). Pydantic validates the values as
  their type says, so a class pydantic does not know needs `arbitrary_types_allowed=True` in the
  model's configuration, which is enough to store it, not to serialize it to JSON
  (`model_dump_json()` and FastAPI's responses raise `PydanticSerializationError`), or a
  `__get_pydantic_core_schema__` of its own, which gives it a JSON form too: [a type of your own,
  stored by its codec and sent as JSON](#a-type-of-your-own-stored-by-its-codec-and-sent-as-json).
- **A trap: a class of your own with a JSON form of its own and no codec** (a timestamp class
  whose `__get_pydantic_core_schema__` serializes it as RFC 3339 text, a money type that
  serializes as `"12.50 EUR"`) is stored as that text, with no error: pydantic's JSON form is a
  legitimate way to store URLs, IP addresses or colours, and bsonic cannot tell which text forms
  differ from what other writers store. If other programs store the type as a number or a
  document, conditions on such a field then silently miss their documents (text never compares
  equal to, or in a range with, an int64). Give the class a codec of its type, before the model
  classes that hold it are created: `bsonic.register_codec()` refuses one that a model class
  created before it stores as text, naming its fields.
- **Datetimes:** `AwareDatetime`, `PastDatetime` and `FutureDatetime` are stored as dates, and
  `PastDate` and `FutureDate` as dates without a time. `NaiveDatetime` is refused, since a date
  read back is aware, and so is a naive value in a plain `datetime` field (which bsonic declares
  `AwareDatetime` for pydantic): the constructor and assignment raise pydantic's `ValidationError`. A field that says more is left as
  declared and takes what it declares: one with `Annotated` metadata (constraints, a codec), a
  `@field_validator` (which may make a naive value aware) or `validate_default=True`; a write
  still refuses a naive datetime there (`InvalidDocumentError`). After a write, the instance holds its datetimes as they were stored.
  `Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())]` stores one as epoch
  milliseconds, a 64-bit integer, as other programs often do ([Datetimes as epoch
  milliseconds](modeling.md#datetimes-as-epoch-milliseconds)); a value pydantic takes with
  microseconds that are not whole milliseconds is refused when written (`InvalidDocumentError`):
  take "now" from `bsonic.EpochMillisCodec.now()` (`Field(default_factory=bsonic.EpochMillisCodec.now)`),
  which truncates it to the millisecond.
- **Secrets:** `SecretStr` and `SecretBytes` are stored as their values (their JSON form masks
  them), and a field of them is secret as `field(secret=True)` makes a native one: pages refuse
  to sort by it (or by a document that holds it), since their cursors would show its values, and
  reprs of conditions, updates and queries show `<secret>` for its values.
- **Enums** are stored by their values. With `use_enum_values=True` the fields hold the values,
  which must then be `str`, `int` or `bool`.

As in pydantic, `x: int | None` without a default is required: a stored document without it does
not fit the model. A default of `None` needs a type that allows `None`: pydantic checks no default,
so `n: int = None` would hold `None` and fail the write, and bsonic refuses it when the class is
created (`Order.n: the default is None, but the field does not allow None: declare it int | None`).
`int | None`, `Optional[int]`, a union with `None`, a type alias of one and `Any` take it. A field
whose default pydantic validates (`Field(None, validate_default=True)`, or `validate_default=True`
in the model's configuration) is left to its validators, which may turn `None` into a value.

### A type of your own, stored by its codec and sent as JSON

A value class of the application's own (an ISBN, a money amount, an id wrapper) that a
`PydanticModel` holds and an API returns has two forms: the one MongoDB stores, which its codec
decides, and the one JSON carries, which its pydantic schema decides. They may differ: this ISBN is
stored as a number, and sent as its 13 digits.

<!-- check: script, strict -->
```python
import asyncio
from typing import Any, ClassVar, override

from pydantic import GetCoreSchemaHandler
from pydantic_core import core_schema

import bsonic


class Isbn:
    """An ISBN-13: stored as an int64 by its codec, sent in JSON as its 13 digits."""

    __bsonic_codec__: ClassVar[bsonic.Codec["Isbn"]]

    def __init__(self, digits: str) -> None:
        if len(digits) != 13 or not digits.isdigit():
            raise ValueError(f"an ISBN-13 has 13 digits, got {digits!r}")
        self.digits = digits

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Isbn) and other.digits == self.digits

    def __hash__(self) -> int:
        return hash(self.digits)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        # Validated from an Isbn or its digits (JSON, a request's body); serialized as the digits.
        def to_isbn(value: Isbn | str) -> Isbn:
            return value if isinstance(value, Isbn) else Isbn(value)

        def to_digits(value: Isbn) -> str:
            return value.digits

        return core_schema.no_info_after_validator_function(
            to_isbn,
            core_schema.union_schema([core_schema.is_instance_schema(cls), core_schema.str_schema(pattern=r"^\d{13}$")]),
            serialization=core_schema.plain_serializer_function_ser_schema(
                to_digits, return_schema=core_schema.str_schema()
            ),
        )


class IsbnCodec(bsonic.Codec[Isbn]):
    @override
    def validate(self, value: object) -> Isbn:
        if not isinstance(value, Isbn):
            raise ValueError(f"expected Isbn, got {type(value).__name__}")
        return value

    @override
    def encode(self, value: Isbn) -> bsonic.Int64:
        return bsonic.Int64(int(value.digits))

    @override
    def decode(self, value: object) -> Isbn:
        if not isinstance(value, int):
            raise ValueError("expected an integer")
        return Isbn(f"{value:013d}")


Isbn.__bsonic_codec__ = IsbnCodec()  # before the models that hold it are created


class Edition(bsonic.PydanticModel, collection="editions"):
    title: str
    isbn: Isbn


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017/shop") as client:
        edition = await Edition.create(client, title="Sense and Sensibility", isbn=Isbn("9783161484100"))
        stored = await client.model(Edition).collection.find_one({"_id": edition.id})
        assert stored is not None and stored["isbn"] == 9783161484100  # the codec's form
        assert '"isbn":"9783161484100"' in edition.model_dump_json()  # the schema's: what FastAPI returns
        body = Edition.model_validate_json('{"title": "Emma", "isbn": "9780141439587"}')  # a request's body
        assert body.isbn == Isbn("9780141439587")
        assert Edition.model_json_schema()["properties"]["isbn"]["type"] == "string"  # OpenAPI's
        assert await Edition.find(client, bsonic.attr(Edition.isbn) == Isbn("9783161484100")).count() == 1


asyncio.run(main())
```

The codec is what queries compare with: `bsonic.attr(Edition.isbn) == Isbn(...)` matches the
stored number. A native `Model` that holds `Attr[Isbn]` needs the codec alone.

## Field names, aliases and stored names

Aliases are pydantic's: the keys that validation takes (`Customer(displayName="Ada")`) and that
`model_dump(by_alias=True)` writes. Documents store each field under its name, or the name its
`bsonic.StoredName` gives, never its alias. A model that pydantic validates on reads (below) gives
pydantic each value under the key it reads it from, so a validation alias that is a path
(`AliasPath`) is refused there.

The id's stored key `_id` is not an input key: `Customer.model_validate({"_id": ...})`,
`model_validate_json()` and `Customer(**{"_id": ...})` raise a pydantic `ValidationError` that says
to use the id field's name (`{"id": ...}`), or `Customer.from_document(document)` for a document as
stored (a webhook, an export, a fixture), instead of ignoring the key and giving the instance a new
id. A field that declares the alias `_id` takes it. Request bodies validated into a model gain no
second way to set the id this way.

## Reads: exact or validated

A read of an *exact* model builds the instance in Rust, as `model_construct()` does: each value is
decoded exactly (a stored value that is not of the field's type makes the read fail with
`DocumentDecodeError`), the instance's `__dict__` holds the values, and its fields set is the
fields the document holds. Pydantic does not validate it again: its values were validated when
the application set them, and bounds and lengths are not checked on reads, as for native models.

A model is exact unless validating a document could give something else than building it does.
These make a model *validated*:

- `@field_validator`, `@model_validator` and validators in `Annotated` metadata
  (`AfterValidator`, ...);
- `model_post_init()` and private attributes;
- `extra="allow"`;
- configuration that changes values: `str_strip_whitespace`, `str_to_lower`, `str_to_upper`,
  `use_enum_values` and `validate_default`, and `StringConstraints` that strip or change case;
- fields with `validate_default=True`, or a `default_factory` that takes the validated data;
- the class keyword `validate_reads=True`.

A validated model's reads decode each value in Rust as well, and then pydantic validates the
document, in lax mode, from those values (so its validators run on every read, and bounds are
checked). With `validate_reads=True`, the plain pydantic models that the document embeds are
validated too, exact ones included, and so are those embedded in a native model that takes the
keyword. A document that does not validate fails to read with `DocumentDecodeError`, whose
messages give the fields and pydantic's message, never the values. Queries skip such documents,
or replace them, when `on_decode_error=` says so ([repositories](repositories.md)).

What the validators change on a read is a change of the instance, as an assignment is:
`bsonic.changed(instance)` lists the fields whose validated values differ from the document as
stored (a lower-cased email, a flag derived from another field, a default that a validator fills
in for a document stored before the field existed, stored properties that read them), and `save()`
writes them, so that queries on those fields and other readers of the document agree with the
instances the application holds. `update()` lets them through (its result replaces the instance's
values, validated again), and a validator that keeps what was stored
(`bsonic.is_stored_validation(info)`, below) changes nothing. Validated models embedded in a
document count too, whatever model holds them.

<!-- check: alone -->
```python
from pydantic import ValidationInfo, field_validator

import bsonic


class Coupon(bsonic.PydanticModel, collection="coupons"):
    code: str
    uses_left: int = 0
    exhausted: bool = False

    @field_validator("exhausted")
    @classmethod
    def derived(cls, value: bool, info: ValidationInfo) -> bool:
        return info.data.get("uses_left", 0) <= 0


coupons = client.model(Coupon)
await coupons.collection.insert_one({"_id": bsonic.ObjectId(), "code": "A", "uses_left": 0, "exhausted": False})
coupon = await coupons.find(Coupon.code == "A").one()
assert coupon.exhausted and bsonic.changed(coupon) == {"exhausted"}
await coupon.save()  # writes exhausted: true
assert await coupons.find(Coupon.exhausted == True).count() == 1  # noqa: E712
```

### Validators that read referenced documents

A validated read runs the validators before any reference is fetched (`.fetch(Order.customer)` on
the query fetches after them), and writes validate the instance's values again before they are
sent (so that model validators see changes made in place), whether or not its references were
fetched. A validator that derives a value from the documents its references point to (a label, a
hash over fields of the customer and the article) has them only when the instance is built from
them: `ref.value` raises `bsonic.RefNotFetchedError` otherwise. `bsonic.is_stored_validation(info)`
tells bsonic's own validations (reads, and the revalidation before a write) from construction,
`model_validate()` and assignments: compute when it is `False`, and keep what was stored when it
is `True`.

<!-- check: alone -->
```python
from typing import Self

import pydantic

import bsonic


class Customer(bsonic.PydanticModel, collection="customers"):
    name: str


class Order(bsonic.PydanticModel, collection="orders"):
    customer: bsonic.Ref[Customer]
    label: str = ""

    @pydantic.model_validator(mode="after")
    def derive_label(self, info: pydantic.ValidationInfo) -> Self:
        if not bsonic.is_stored_validation(info) and not self.label and self.customer.fetched:
            self.label = f"order of {self.customer.value.name if self.customer.value else '?'}"
        return self


ada = await Customer.create(client, name="Ada")
order = await Order.create(client, customer=bsonic.Ref(ada))  # built from the instance: fetched
assert order.label == "order of Ada"
read = await Order.get_or_raise(client, order.id)  # validated, nothing fetched: the stored label
assert read.label == "order of Ada"
await read.save()  # the revalidation keeps it too
```

Three guards keep such a validator working, and it takes all of them: `not self.label` because
assigning a field runs the model validators again (`validate_assignment=True`); the predicate,
because bsonic's reads and revalidations keep what was stored; and `self.customer.fetched`, because
an assignment to an instance read without its references (`read.qty = 3` on a document stored
before the label existed) runs the validators with the predicate `False`.
`model_validate()` of a request body with ids builds references nothing fetched: compute the value
where the documents are at hand (fetch them first), or let the guard leave it empty.

## Writes

- **Assignments are validated** by pydantic (`validate_assignment=True`): a wrong value raises
  `pydantic.ValidationError`, as on any pydantic model.
- **Model validators run again before each write** (`create()`, `save()`, `put()`, an `update()`
  of an instance that sets or removes fields, batches, transactions), on the values the write
  stores, since pydantic does not see a list changed in place. One that fails raises
  `bsonic.ValidationError`, and nothing is sent.
- **Update actions** (`bsonic.attr(Customer.name).set("Ada")`) check their values as the field
  validates them: its type, constraints and field validators (but those that take a
  `ValidationInfo`, which may read other fields). A wrong value raises `bsonic.ValidationError`
  when the action is built.
  Rules across fields (`@model_validator`) run before an `update()` of an instance whose actions all
  set or remove fields, on the instance with those values applied, as before `save()`: a refusal
  raises `bsonic.ValidationError`, and nothing is sent. They cannot run for other updates
  (increments, appends, pipelines, updates by id, `update_many()`, `find_one_and_update()`), whose
  result only the server knows: such an update can store what the model then refuses to read, and
  the `DocumentDecodeError` it raises says that the update was applied. Keep a rule those must keep
  in the write's `condition=`, or `save()` the changed instance
  ([constraints](constraints-and-concurrency.md#conditions-as-business-rules)).
- `save()` sends what changed since the document was read, and `put()` replaces it, keeping the
  keys that the model does not declare. `bsonic.changed(instance)` lists those fields, as on
  native models ([what changed](repositories.md#what-changed)), and what the validators of a
  validated read changed in the document as stored (above).

## Stored computed fields

A `@computed_field` marked `@bsonic.stored` is stored with the document: every write computes it
and stores it under its name, so that conditions, sorts and indexes reach it, while pydantic
keeps it in `model_dump()` and the JSON schema. Reads do not assign the stored value: the
property computes it again. It takes the options of `bsonic.stored` (`unique=True`,
`index=True`, `stored_name=...`), and its path is typed for checkers without `bsonic.attr()`:

<!-- check-setup
from pydantic import computed_field
-->
<!-- check -->
```python
class Listing(bsonic.PydanticModel, collection="listings"):
    city: str
    street: str

    @computed_field
    @bsonic.stored(index=True)
    def address(self) -> str:
        return f"{self.street}, {self.city}"


listing = await Listing.create(client, city="Oslo", street="Storgata 1")
assert listing.model_dump()["address"] == "Storgata 1, Oslo"
found = await Listing.find(client, Listing.address == "Storgata 1, Oslo").one()  # Listing.address: Attr[str]
found.street = "Storgata 2"
assert bsonic.changed(found) == {"street", "address"}
await found.save()  # writes street and address
```

Without `@computed_field` a `@bsonic.stored` method is stored too, and left out of `model_dump()`.
Stored computed fields follow the rules of [stored properties](modeling.md#stored-properties):
`save()` writes them when their value changed, `update()` of an instance computes them from the
values its `set()` actions give, and writes that do not hold the document (`update()` by id,
`update_many()`, `find_one_and_update()`, `get_or_create()`) are refused.

## Typed paths

At runtime a model's class attributes are its fields' paths: `Customer.email == "ada@example.com"`
builds a condition, `Customer.address.city` a path into the embedded document, and
`Customer.visits.increment()` an update action. Type checkers see pydantic's class attributes
instead, the fields' values (`str`); `bsonic.attr()` types a path for them, and returns it at
runtime:

<!-- check -->
```python
ada = await Customer.find(client, bsonic.attr(Customer.email) == "ada@example.com").one()  # Customer
await ada.update(bsonic.attr(Customer.visits).increment(2))
first = await Customer.find(client).sort(bsonic.attr(Customer.name)).first()  # Customer | None
if first is not None:
    await first.update(bsonic.attr(Customer.visits).increment())
```

Every argument that takes a path takes `bsonic.attr()` of a pydantic class's attribute, not only
conditions, update actions and sort keys: `fetch()` and its `through=`, `join()`, `lookup()`,
`group()`, the accumulators and expressions. Without it each runs, and pyright refuses it with a
message that does not say why (`"Ref[Supplier]" is not assignable to "_RefPath"`, `No overloads
for "sum" match`). A path through a list of embedded models goes on from the list's path,
`bsonic.attr(Purchase.lines).product`:

<!-- check: alone -->
```python
from pydantic import BaseModel


class Supplier(bsonic.PydanticModel, collection="suppliers"):
    name: str


class Product(bsonic.PydanticModel, collection="products"):
    name: str
    supplier: bsonic.Ref[Supplier]


class Line(BaseModel):
    product: bsonic.Ref[Product]
    qty: int


class Purchase(bsonic.PydanticModel, collection="purchases"):
    lines: list[Line]
    total: float


class Spent(bsonic.Document):
    total: bsonic.Attr[float]


acme = await Supplier.create(client, name="Acme")
lamp = await Product.create(client, name="Lamp", supplier=bsonic.Ref(acme))
await Purchase.create(client, lines=[Line(product=bsonic.Ref(lamp), qty=2)], total=20.0)

purchases = (
    await Purchase.find(client)
    .fetch(bsonic.attr(Purchase.lines).product, through=(bsonic.attr(Product.supplier),))
    .all()
)
product = purchases[0].lines[0].product.value
assert product is not None and product.supplier.value is not None
spent = await Purchase.aggregate(client).group(None, total=bsonic.sum(bsonic.attr(Purchase.total))).into(Spent).all()
assert spent[0].total == 20.0
```

<!-- check: raises ValidationError -->
```python
bsonic.attr(Customer.visits) >= "1"  # type: ignore[operator]  # ty: ignore[unsupported-operator]  # refused by pyright, mypy, pyrefly and ty (and by bsonic: ValidationError)
```

A path into a union of models whose members declare a field differently (each its own `Literal`
tag) is `bsonic.F("payment.kind")`:

<!-- check -->
```python
from typing import Literal


class Card(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class Transfer(BaseModel):
    kind: Literal["transfer"] = "transfer"
    iban: str


class Order(bsonic.PydanticModel, collection="orders"):
    payment: Card | Transfer  # told apart by kind, a Literal of one value in each
    refunds: list[Card | Transfer] = Field(default_factory=list)


order = await Order.create(client, payment=Transfer(iban="SE35 5000 0000 0549 1000 0003"))
read = await client.model(Order).get_or_raise(order.id)
assert isinstance(read.payment, Transfer)
assert await Order.find(client, bsonic.F("payment.kind") == "transfer").count() == 1
```

The ids of a query are typed by the id's path, `ids(bsonic.attr(Product.sku))` a `list[str]`, where
`ids()` is a `list[Any]` ([The id](modeling.md#the-id)).

## Existing models

A pydantic model that an application has already is stored by subclassing it together with
`bsonic.PydanticModel`, and redeclaring only the fields that need a marker:

<!-- check -->
```python
class Event(BaseModel):
    title: str
    starts: datetime


class StoredEvent(Event, bsonic.PydanticModel, collection="events"):
    title: Annotated[str, bsonic.Indexed()]
```

## Undeclared keys and extra values

pydantic's `extra=` is about what validation takes. The keys of a stored document that no field
declares are bsonic's, as for native models: they are kept, `bsonic.undeclared(instance)` returns
them, and `put()` writes them back; `undeclared="forbid"` (a class keyword) refuses documents that
have any. With `extra="allow"` they are pydantic's extra values instead (`model_extra`), and the
extra values that the application sets are stored too; their keys are checked as a dict field's
are (no `$` or `.`), so a request cannot slip an operator in.

## Copies, pickles and JSON

`model_copy()` and `copy.copy()` keep what the instance knows of its stored document, so saving
the copy writes its changes to that document; `copy.deepcopy()` too, sharing the repository.
Pickling leaves the repository out: an unpickled instance is unbound. In JSON (and JSON schema) an
`ObjectId` is its 24 hexadecimal digits, which validation takes back.

## Performance

Reading 100,000 documents of the benchmark's model (10 fields and an embedded document) costs the
client 389 ms of CPU for an exact model, and 523 ms when pydantic validates them
(`validate_reads=True`), against 1,069 ms for PyMongo's dicts validated with `model_validate()`
and 245 ms for a native `bsonic.Model`. Writes cost about a third more than native models': 8.3 ms
to build and insert 1,000 instances in one call, against 6.2 ms for native models and 7.6 ms for
PyMongo with `model_dump()`. [Performance](performance.md) has every measurement and how to take it again.
