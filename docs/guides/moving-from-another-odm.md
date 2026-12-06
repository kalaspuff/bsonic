# Moving from another ODM

For teams that have an application on PyMongo or Motor, or on a pydantic-based ODM, and want to
move it to bsonic. The guide describes the patterns such applications share and what each becomes
in bsonic, with a mapping table to scan and a plan to follow, step by step, that an engineer or an
agent can carry out one change at a time. bsonic is alpha (0.x): [what bsonic does not do
yet](../index.md#what-bsonic-does-not-do-yet) lists the limits to check against your application first.

The snippets share one program (the models of the page), and run on the in-memory MongoDB in CI:

<!-- check -->
```python
import hashlib
import json
from datetime import datetime
from typing import Annotated, Any

import bsonic
from bsonic import Attr, field
from pydantic import BaseModel, Field, field_validator


class Money(BaseModel):  # a type of the application that bsonic does not know
    cents: int
    currency: str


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
        return Money(cents=value["cents"], currency=value["currency"])


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    credit: Annotated[Money | None, bsonic.UseCodec(MoneyCodec())] = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_name = bsonic.Index("name")

    @field_validator("email")  # pydantic's validators are the model's: they run on construction and assignment
    @classmethod
    def lower_case(cls, value: str) -> str:
        if "@" not in value:
            raise ValueError("not an email address")
        return value.lower()
```

## What changes, in one table

| In the application you have | In bsonic |
| --- | --- |
| A global engine or database object | One `bsonic.Client` per process; `bsonic.set_default_client(client)` keeps the global style ([below](#a-global-engine-becomes-a-client)) |
| `engine.find(User, User.age >= 18)` | `User.find(client, User.age >= 18)` (or `client.model(User).find(...)`); read with `await ...all()`, `.first()`, `.one()`, `async for` |
| `engine.find_one(User, User.id == x)` | `await User.get(client, x)` (`None` when missing) |
| `engine.save(user)` (an upsert) | `User.create(client, ...)` for a new document, `await user.save()` for one that was read (sends what changed), `put()` to replace by id |
| `engine.save_all(users)`, `insert_many` | `client.model(User).batch_create(users)`, `batch_put(users)`, `client.batch_writer()` |
| `engine.delete(user)` | `await user.delete()` |
| `engine.count(User, cond)` | `await User.find(client, cond).count()` |
| `collection.find({"age": {"$gte": 18}})` | `User.find(client, User.age >= 18)`: [typed conditions](#raw-dict-filters-become-typed-conditions) |
| `{"$or": [a, b]}`, `{"$and": [...]}` | `a \| b`, `a & b`, `bsonic.or_(...)`, `bsonic.and_(...)` |
| `{"name": {"$regex": re.escape(text), "$options": "i"}}` | `User.name.contains_text(text, ignore_case=True)` |
| `update_one({"_id": id}, {"$inc": {"n": 1}})` | `await user.increment(User.n)`; `client.model(User).update(id, User.n.increment())` |
| `update_one(..., {"$set": ...}, upsert=True)` | `update(id, *actions, upsert=True)` or `get_or_create()` |
| `find_one_and_update(..., sort=...)` | `client.model(User).find_one_and_update(condition, *actions, sort=...)` |
| `aggregate([...])` with dict stages | `User.aggregate(client).match(...).group(...)`, raw stages as `bsonic.raw_pipeline([...])` |
| Collection and index settings in a model's `Config` or `model_config` | Class keywords (`collection="users"`) and `bsonic.Index(...)` class attributes; `await client.ensure_indexes(User)` as a deployment step |
| A primary field with a Python name other than `id` | The same name, declared the id: `bsonic.Id()`, `bsonic.id_field()` or the stored name `_id` ([below](#a-primary-field-with-another-name)) |
| `Field(alias=...)` that is also the stored key (`fullName`) | `field(stored_name=...)`, `bsonic.StoredName("fullName")`, and `read_names=` for the keys before a rename. bsonic stores a field under its name, **never its alias**: an aliased model that keeps its aliases writes `full_name`, and cannot read documents that hold `fullName` (`full_name: a required field is missing`) ([aliases](pydantic.md#field-names-aliases-and-stored-names)) |
| pydantic validators, constraints | The same ones on `bsonic.PydanticModel`; `field(min_length=..., validators=...)` on native models |
| `pre_save`, `post_save`, `pre_delete`... | `@bsonic.before_save`, `after_save`, `before_update`, `after_update`, `before_delete`, `after_delete` |
| A field kept in step with others by a pre-save hook, to query it | `@computed_field` with `@bsonic.stored` (`@bsonic.stored` on native models): computed and stored by every write ([below](#computed-values-and-what-changed)) |
| The ODM's set of modified fields (`is_dirty`, `__fields_set__` compared by hand) | `bsonic.changed(instance)`: the fields `save()` would write, in hooks too ([below](#computed-values-and-what-changed)) |
| A BSON type of your own (a serializer) | `bsonic.Codec`, `field(codec=...)`, `bsonic.UseCodec(...)` |
| Timestamps stored as integers of epoch milliseconds | `datetime` fields with `bsonic.EpochMillisCodec()`, for `created_at`/`updated_at` too ([below](#timestamps-stored-as-milliseconds)) |
| A union of embedded models without a discriminator, each with a `Literal` tag of its own | The same union: the tag field is the discriminator ([below](#unions-of-embedded-models)) |
| A reference field that loads its document on every read (a `$lookup` each time), saves in cascade, or a field of ids resolved one at a time | `bsonic.Ref[Customer]` (`Attr[bsonic.Ref[Customer]]` on native models), stored as the id; `await invoice.customer.fetch()` for one, `bsonic.fetch_refs(invoices, ...)` for a list, `lookup(bsonic.attr(Invoice.customer), ...)` in aggregations ([below](#references-that-loaded-themselves)) |
| `async with session.start_transaction()` around every save | Nothing: a write of one document is atomic ([below](#a-transaction-per-save-becomes-an-atomic-write)); `client.transaction()` for several |
| A mongod in Docker for the tests | `bsonic.testing.memory_client()` |
| A hash of `model_dump_json()` | A hash of a pinned set of fields ([below](#hashes-of-a-models-json)) |

## A plan, step by step

Move one model at a time: bsonic reads and writes the documents your application already stores,
and `client.collection("name")` gives collections of dicts through the same client for what is
not moved yet, so both can run in one process while you migrate.

1. **Install and read.** `uv add bsonic` (or `'bsonic[pydantic]'` if your models are pydantic's);
   read [Getting started](getting-started.md) and the [usage guide](../../python/bsonic/AGENT_GUIDE.md)
   (`bsonic guide`).
2. **Make the client** where the old engine or client is made, with the same connection string, in
   the application's start-up, and close it at shutdown. Pass `app_name`. See [Deployment](deployment.md)
   for pool sizes, timeouts and the checklist. Call `await client.ping()` at startup.
3. **Port one model.** Copy its fields into a `bsonic.PydanticModel` (or a `bsonic.Model` with
   `Attr[T]` fields), name its collection with `collection=`, declare its indexes. Keep the stored
   keys the data already has (`stored_name=`), so that no data has to move.
4. **Read it before writing it.** Point the new model at a copy of the production data (or a
   read-only user): `User.get()`, `User.find()` and `.all()` over a sample show what does not
   decode (`DocumentDecodeError` names the field, never the value). A stored shape that the model
   cannot read is fixed with `read_names=`, `@bsonic.upgrade` or `on_decode_error=` ([Changing
   shapes](modeling.md#changing-shapes)).
5. **Port the reads**, call by call: the calls of the [table](#what-changes-in-one-table), the raw
   dict filters into typed conditions, the string-built sort fields into `bsonic.path(...)` with an
   allowlist ([Web applications](web-applications.md#a-list-endpoint-with-a-filter-grammar)).
6. **Port the writes**: `create()`, `save()`, `update()` with actions. Replace read-modify-write
   with atomic actions, and a transaction around one write with the write. Add `bsonic.version()`
   where concurrent edits matter, and `field(unique=True)` where you checked uniqueness by a read.
7. **Port the hooks, validators and custom types** ([below](#validators-hooks-and-types)).
8. **Create the indexes**: `await client.ensure_indexes(User)` in a deployment step. It creates what
   is missing, adopts equal indexes under other names and never drops; `plan_indexes()` shows what
   it would do first. A unique index fails on data that already has duplicates: fix them first.
9. **Port the tests** to `bsonic.testing.memory_client()`, and run what it refuses against a real
   server ([Testing](testing.md)).
10. **Check for differences in stored data**: compare a document written by the old code with one
    written by bsonic (`client.collection("users").find_one(...)`): field names, types (an `int` that
    is a `long`, a `datetime` in UTC to the millisecond, a `UUID` as binary subtype 4), and the
    keys bsonic adds (`version`, `created_at` and `updated_at` if you declare them).
    [BSON types](../reference/bson-types.md) has the table.
11. **Remove the old library** when its last call is gone, and the engine with it.

## A global engine becomes a client

A global engine object (created at import, imported everywhere) maps to **one `bsonic.Client` per
process, created in the application's start-up** and closed at shutdown. bsonic's explicit
form passes the client to the call, `User.find(client, ...)`, which keeps tests and multiple
deployments honest; when the application already reaches the engine from everywhere, set a
default client and call the models without it:

<!-- check -->
```python
bsonic.set_default_client(client)  # once, at start-up in each process (after any fork); None clears it
ada = await Customer.create(email="Ada@Example.com", name="Ada")  # as Customer.create(client, ...)
again = await Customer.get(ada.id)
named = await Customer.find(Customer.name == "Ada").all()  # (type checkers want bsonic.attr(Customer.name))
bsonic.set_default_client(None)  # before the client closes
```

A `with bsonic.use(client):` block scopes a client to a context instead: use it per request or per
test. Create the client in the application's start-up (a lifespan, a `main()`), **not at import**:
creating it sends nothing, but a client made at import is made before a pre-fork server forks, and
cannot be used by the workers ([Deployment](deployment.md#servers-that-fork)). The calls without a
client are the ones of [Without passing the client](repositories.md#without-passing-the-client).

## Settings of a model in its class

A model's collection and indexes are class options, not a configuration dictionary: `collection=`
(and `database=`) keywords on the class, `field(unique=True)` and `field(index=True)` (or the
markers `Unique()` and `Indexed()` of a pydantic model) for single fields, and `bsonic.Index(...)`
class attributes for the rest, all checked when the class is created:

<!-- check -->
```python
class Product(bsonic.Model, collection="products"):  # an old Config.collection = "products"
    sku: Attr[str] = field(unique=True)
    category: Attr[str]
    price: Attr[int] = field(ge=0)
    updated_at: Attr[datetime] = bsonic.updated_at()

    by_category = bsonic.Index("category", bsonic.desc("price"))  # was an entry of a list of indexes


report = await client.ensure_indexes(Product)  # explicit: nothing creates indexes as a side effect of using a model
```

Indexes are created by `ensure_indexes()` and nothing else: reads and writes never create them. If
the old library created them at start-up, that call becomes a step of the deployment. The
[indexes](modeling.md#indexes) section has the options and the rules.

## A primary field with another name

bsonic's id is stored as `_id`, and it is the field `id` unless the model names another: a model
keeps the Python name its code and API schemas already use for its primary field. `bsonic.Id()` (or
`bsonic.StoredName("_id")`) on a pydantic model's field, and `bsonic.id_field()` (or
`field(stored_name="_id")`) on a native model's, make that field the id:

<!-- check -->
```python
class Country(bsonic.PydanticModel, collection="countries"):
    code: Annotated[str, bsonic.Id()]  # the document's _id, under the name the code uses
    name: str


sweden = await Country.create(client, code="SE", name="Sweden")
assert await Country.get(client, "SE") == sweden
assert await Country.find(client, bsonic.attr(Country.code) == "SE").ids() == ["SE"]  # {"_id": {"$eq": "SE"}}
```

The field named `id` is then free. A common shape keeps the `_id` as an `ObjectId` that only the
database uses, next to an application id named `id` that the API exposes, with a unique index of
its own:

<!-- check -->
```python
class Account(bsonic.PydanticModel, collection="accounts"):
    internal_id: Annotated[bsonic.ObjectId, bsonic.Id()] = Field(default_factory=bsonic.ObjectId)
    id: Annotated[str, bsonic.Unique()] = Field()  # the application's id: stored as id, with the index id_1
    owner: str


await client.ensure_indexes(Account)  # creates id_1; the _id needs none
account = await Account.create(client, id="acc-7f3k", owner="Ada")
same = await Account.find(client, bsonic.attr(Account.id) == "acc-7f3k").one()  # reads by the unique index
assert same.internal_id == account.internal_id
assert await Account.get(client, account.internal_id) == account  # get() takes the _id
assert account.model_dump() == {"internal_id": account.internal_id, "id": "acc-7f3k", "owner": "Ada"}
```

Conditions and update paths use the field by its name (`bsonic.attr(Country.code)` on pydantic
models, for type checkers), and bsonic sends them as `_id`. (pyright wants `= Field()` on a required
field named `id`, since type checkers see `PydanticModel`'s `id`, which has a default.) On such a model, `Country.id` raises
`AttributeError` that names the id: bsonic keeps no alias, so the old ODM's `.id` calls show up at
the first run rather than reading another field. A natural key that the application chooses has to
be given when the instance is created (the field is required); `create()` of an id that exists
raises `DocumentAlreadyExistsError`, which is also how an
[idempotency key](constraints-and-concurrency.md#idempotency) works. A second document with the
`id` of `Account` raises `UniqueConstraintError`.

A model with **no** `_id` of its own in the stored data (documents whose `_id` is an `ObjectId` the
application never reads) needs nothing: `id` is there anyway.

## Calls

`engine.find(Model, condition, ...)` calls pass the model and its conditions; bsonic's start from the
model: `Model.find(client, condition, ...)` returns a `Query` that is built, refined (`sort()`,
`limit()`, `skip()`, `page_size()`) and then read: `await query.all()`, `first()`, `one()`, `count()`,
`exists()`, `async for`, `page()`. Projections are typed too: `only()` and `exclude()` read
partial instances, `project(Class)` reads into a smaller class, and `distinct(path)` and `ids()`
read values. Nothing is sent until it is awaited:

<!-- check -->
```python
adults = Customer.find(client, bsonic.attr(Customer.name) != "").sort(bsonic.attr(Customer.name)).limit(50)
first = await adults.first()  # Customer | None
everyone = await adults.all()  # list[Customer]
how_many = await Customer.find(client).count()
by_id = await Customer.get(client, ada.id)  # Customer | None, also when the id is a string of a 24-digit ObjectId
```

`save()` is the call that needs the most care. An ODM whose `save()` upserts the whole document
sends everything it holds, possibly over what another writer wrote since. In bsonic the writes say what
they do: **`create()`** inserts and never overwrites; **`save()`** on an instance that was read sends
**only the fields that changed** (and checks the version, if the model has one); **`put()`** replaces
the document by id (an upsert) as the old `save()` did; **`update()`** applies atomic actions without a
read. Moving `save()` calls to `put()` keeps behavior; moving them to `save()` or `update()` is the
improvement, one call at a time. [Reading and writing models](repositories.md) has the details.

## Raw dict filters become typed conditions

A dict filter is checked by nothing until the server reads it, and a dict that holds a value from a
request is read as MongoDB reads dicts: `{"email": body["email"]}` with `body["email"] ==
{"$ne": None}` matches every user. Typed conditions check each value against its field and
always compare with `$eq`:

<!-- check -->
```python
text = {"$ne": None}  # what a hostile request could send as a name
try:
    await Customer.find(client, bsonic.attr(Customer.name) == text).all()
except bsonic.ValidationError:  # Customer.name: expected str, got dict
    pass  # refused before anything is sent: never run as an operator

dotted = await Customer.find(client, bsonic.attr(Customer.name).contains_text("a.d", ignore_case=True)).all()
assert dotted == []  # the text "a.d" is searched for: "." is a character, not a pattern ("Ada" does not match)
```

The dict filters of a migration are translated one operator at a time with the table of [Queries and
updates](queries.md#conditions); a filter that has no typed form is wrapped, marked as raw, so
that a reader sees it: `bsonic.raw_filter({...})`, `bsonic.raw_update({...})`, `bsonic.raw_pipeline([...])`.
Raw is for constants, never for a request's values. Field names that a client chooses go through
`bsonic.path(Model, name, allow=...)`.

When the old code used the driver directly, `client.collection("customers")` keeps a PyMongo-like
API (`find`, `insert_one`, `update_one`, `aggregate`, ...) on dicts through the same client, with
bsonic's errors, events and retries: move code to typed models at the pace you choose.

## Validators, hooks and types

**Validators carry over.** A `bsonic.PydanticModel` is a pydantic model: `Field(...)` constraints,
`@field_validator`, `@model_validator` and `Annotated` validators are the ones of the old model, and
run when the model is constructed and when a field is assigned (`validate_assignment=True`).
Model validators run again before each write. The things to know ([Pydantic models](pydantic.md)):
a model with validators is *validated*, not *exact*: its reads run the validators on every stored
document, which costs a little and makes a stored value that fails them a `DocumentDecodeError`
(`on_decode_error="skip"` or a function says what to do); stored data that was never valid fails
to read, which is worth knowing before the first deploy.

<!-- check -->
```python
bo = await Customer.create(client, email="BO@Example.com", name="Bo")
assert bo.email == "bo@example.com"  # the validator normalized it
try:
    await Customer.create(client, email="not-an-email", name="Cy")
except Exception as error:
    assert "not an email address" in str(error)  # pydantic's ValidationError, as on any pydantic model
```

**Hooks.** The pre- and post-save callbacks of the old ODM become methods marked
`@bsonic.before_save` and `@bsonic.after_save` (and `before_update`, `after_update`,
`before_delete`, `after_delete`; sync or async). They run around the writes of instances: `create()`,
`put()` and `save()` run the save hooks, `update()` and the `increment()` family the update hooks, and
writes by filter or id run none. A `before_*` hook that raises aborts the write. A callback that
the old ODM ran on several events keeps one method, with a decorator for each event stacked on it.

**Custom BSON types** become codecs: a `bsonic.Codec` with `validate()`, `encode()` and `decode()`,
given to a native field as `field(codec=MoneyCodec())` and to a pydantic field as
`Annotated[Money | None, bsonic.UseCodec(MoneyCodec())]`, as `Customer.credit` shows above. The
[codecs](modeling.md#codecs) section has the contract; types pydantic can dump to JSON (`HttpUrl`,
IP addresses, dataclasses) need no codec: they are stored as pydantic dumps them.

### Computed values and what changed

A field that a pre-save hook kept in step with others, so
that queries could reach it, becomes a stored computed field: a `@computed_field` marked
`@bsonic.stored`, which every write computes and stores, and which reads compute again rather
than trust. A hook that compared the instance with what it read, to act on a changed field,
asks `bsonic.changed(self)`: the fields `save()` writes.

<!-- check-setup
from pydantic import computed_field
-->
<!-- check -->
```python
class Contact(bsonic.PydanticModel, collection="contacts"):
    first_name: str
    last_name: str
    email: str
    email_verified: bool = False

    @computed_field
    @bsonic.stored(index=True)
    def search_name(self) -> str:  # was: self.search_name = ... in a pre-save hook
        return f"{self.last_name} {self.first_name}".lower()

    @bsonic.before_save
    def reverify(self) -> None:  # was: a comparison with the document as read
        if self.is_loaded and "email" in bsonic.changed(self):
            self.email_verified = False


grace = await Contact.create(client, first_name="Grace", last_name="Hopper", email="grace@example.com")
found = await Contact.find(client, Contact.search_name == "hopper grace").one()
found.email, found.email_verified = "grace@example.org", True
await found.save()
assert not found.email_verified
```

Stored computed fields stay correct only through bsonic's writes of instances: `update()` by id,
`update_many()` and the like are refused for such a model ([stored
properties](modeling.md#stored-properties)).

## Timestamps stored as milliseconds

Applications whose documents hold timestamps as 64-bit integers of milliseconds since 1970 (an
`int` field filled with `int(time.time() * 1000)`, or written by a JavaScript service) keep them as
they are: declare the fields as `datetime`s stored by `bsonic.EpochMillisCodec()`, so that the code
works with datetimes and the stored data does not move. The automatic fields take it too, and
conditions compare the stored milliseconds:

<!-- check -->
```python
from datetime import UTC, datetime, timedelta

class Ticket(bsonic.PydanticModel, collection="tickets"):
    title: str
    due: Annotated[datetime | None, bsonic.UseCodec(bsonic.EpochMillisCodec())] = None  # was due_ms: int | None
    created_at: Annotated[datetime | None, bsonic.CreatedAt(), bsonic.UseCodec(bsonic.EpochMillisCodec())] = None
    updated_at: Annotated[datetime | None, bsonic.UpdatedAt(), bsonic.UseCodec(bsonic.EpochMillisCodec())] = None


due = datetime(2025, 1, 31, 17, 0, tzinfo=UTC)
ticket = await Ticket.create(client, title="Renew the certificate", due=due)
stored = await client.collection("tickets").find_one({"_id": ticket.id})
assert stored is not None and stored["due"] == 1738342800000  # an int64, as before
soon = await Ticket.find(client, bsonic.attr(Ticket.due) <= due + timedelta(days=7)).all()  # in milliseconds
assert soon == [ticket]
```

The codec is exact: a datetime without a time zone or with microseconds that are not whole
milliseconds is refused rather than rounded, in conditions too (truncate `datetime.now(UTC)` to the
millisecond before comparing with it, or using it as a default: `bsonic.EpochMillisCodec.now()` is
"now" to the millisecond, as [Modeling](modeling.md#datetimes-as-epoch-milliseconds) shows), and a stored double that is not a whole number of
milliseconds fails to read. A TTL index needs BSON dates, so a field that expires documents must
move to them; so may any other, with an `@bsonic.upgrade` that converts what is still stored as
numbers ([Datetimes as epoch milliseconds](modeling.md#datetimes-as-epoch-milliseconds) shows it).

## Unions of embedded models

A union of embedded models that pydantic tells apart in smart mode, with no `discriminator`, works
as it is when each member declares the same field as a `Literal` of one value of its own (a `kind`
or `type` tag): bsonic reads a stored document as the member its tag names, as `Field(discriminator=
"kind")` would make it. A union whose members have no such field is refused when the class is
created, since a stored document would not say which member it is: add the tag (with a default, so
that the application's constructors need no change, and an `@bsonic.upgrade` for documents stored
without it):

<!-- check -->
```python
from typing import Literal


class CardPayment(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class BankTransfer(BaseModel):
    kind: Literal["transfer"] = "transfer"
    iban: str


class Bill(bsonic.PydanticModel, collection="bills"):
    number: int
    paid_with: CardPayment | BankTransfer | None = None  # told apart by kind


bill = await Bill.create(client, number=1, paid_with=BankTransfer(iban="SE35 5000 0000 0549 1000 0003"))
read = await client.model(Bill).get_or_raise(bill.id)
assert isinstance(read.paid_with, BankTransfer)
```

## References that loaded themselves

ODMs that load references eagerly read the referenced document of every reference on every read
(often a `$lookup` per query), whether the code uses it or not, and save or delete through them
in cascade. In bsonic a reference is a field of type `bsonic.Ref[Customer]`
([References between models](modeling.md#references-between-models)): it stores the customer's id,
reads as a reference that holds the id, and reads the customer only when asked. It is typed by the
field, so the `cast()`s around loaded references go:

<!-- check-setup
ada = await Customer.create(client, email="ada@example.com", name="Ada")
await Invoice.create(client, number=1, customer=bsonic.Ref(ada))
await Invoice.create(client, number=2, customer=bsonic.Ref(ada))
await client.collection("invoices").insert_one(
    {"number": 3, "customer": {"$ref": "customers", "$id": ada.id}}  # how some ODMs stored a reference
)
-->
<!-- check -->
```python
class Invoice(bsonic.PydanticModel, collection="invoices"):
    number: int
    customer: bsonic.Ref[Customer]

    @bsonic.upgrade
    @classmethod
    def dbref_as_id(cls, document: dict[str, Any]) -> dict[str, Any]:
        stored = document.get("customer")
        if isinstance(stored, dict) and "$id" in stored:  # a DBRef: keep the id it holds
            document["customer"] = stored["$id"]
        return document


invoices = await Invoice.find(client).sort(bsonic.attr(Invoice.number)).all()
customer = await invoices[0].customer.fetch()  # one read: Customer | None (None: it was deleted)
await bsonic.fetch_refs(invoices, bsonic.attr(Invoice.customer))  # every invoice's customer, one query
names = [invoice.customer.value.name for invoice in invoices if invoice.customer.value is not None]
assert names == ["Ada", "Ada", "Ada"]
```

What the old ODM did implicitly becomes one explicit call:

- **Loading on read** becomes `fetch()` where one document needs its target, and one
  `bsonic.fetch_refs()` for a list (one query for each target model, however long the list), or
  `lookup(bsonic.attr(Invoice.customer), into="customer")` in an aggregation
  ([Aggregations](aggregation.md#references)). Resolvers that read references one at a time
  become a DataLoader over `fetch_refs()` ([Web applications](web-applications.md#with-references)).
- **Saving in cascade** becomes a `save()` of each changed instance, in `client.transaction()` when
  they must change together.
- **Deleting in cascade** becomes a delete of what refers to it: `delete_many(bsonic.attr(Invoice.customer) == ada)`.

A reference stored as the plain id (what most ODMs and drivers store) reads as it is. A DBRef
(`{"$ref": ..., "$id": ...}`) does not: an upgrade keeps its id, as above, and the next `save()`
of the document stores the id alone.

## A transaction per save becomes an atomic write

Some applications open a transaction around every save, because their library's `save()` wrote
several documents or because it was the way to get a conditional write. In bsonic a write of one
document is **atomic in itself**: the unique indexes, the version check, the bound of a field and a
`condition=` are all checked by the server in the same write. So a transaction around
`save()` can go; and with it the replica set requirement, a round trip or two, the conflicts and the
retries:

<!-- check -->
```python
# Before: async with session.start_transaction(): read, check, write one document
# After: one write, which checks what the read checked
bo.name = "Bo B."
await bo.save()  # only if nobody wrote bo since it was read (version): else VersionConflictError

async with client.transaction() as tx:  # kept for what spans documents
    tx.update(bo, bsonic.attr(Customer.name).set("Bo"))
    tx.create(Customer(email="cy@example.com", name="Cy"))
```

[Constraints and concurrency](constraints-and-concurrency.md#when-a-transaction-is-needed) has the
table of what needs a transaction and what does not. Concurrent writers to one document are the
case for `bsonic.version()` (optimistic locking) and for atomic actions (`increment()`).

## Tests without a server

Tests that start a dockerized MongoDB become tests on `bsonic.testing.memory_client()`: a client of
an in-memory MongoDB that answers as MongoDB 7.0 or 8.0 does, errors included, in the test's process,
with no container and no port. A fixture gives each test its own:

```python
import pytest

import bsonic
from bsonic import testing


@pytest.fixture
async def client():
    async with testing.memory_client() as client:
        await client.ensure_indexes(Customer, Product)
        with bsonic.use(client):  # models called without a client use it, in this test only
            yield client
```

What it refuses it refuses by name (`UnsupportedFeatureError`: change streams, collations, some
aggregation stages): run those tests against a server of your version, with the harness of your
CI, and keep the rest fast ([Testing](testing.md) lists both sides). Faults (a failover, a lost
answer, a timeout) are injected with `bsonic.testing.inject_fault()`, which a container cannot do.

## Hashes of a model's JSON

Some applications compute a content hash (an ETag, a deduplication key, a signature) from
`model_dump_json()` of a model. That hash is a hash of **whatever fields the model has that day**:
adding a field to the model, as moving to bsonic does (`version`, `created_at`), or later changes
adding one, changes the hash of every stored document, though their content is the same. Pin the
set of fields that the hash covers, and serialize them canonically:

<!-- check -->
```python
HASHED = {"email", "name"}  # the fields the hash covers: adding to it is a decision, not an accident


def content_hash(customer: Customer) -> str:
    data = customer.model_dump(mode="json", include=HASHED)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))  # not the model's field order
    return hashlib.sha256(canonical.encode()).hexdigest()


assert content_hash(bo) == content_hash(await client.model(Customer).get_or_raise(bo.id))  # stable
```

`include=` leaves out what the model gains later, and `sort_keys` keeps a reordering of the fields
from changing the hash. Compare the hash of a document written by the old code with the one
computed here before relying on it: the old hash covered the old JSON (field order, spacing,
how datetimes and ids were written), so hashes that must stay the same as stored ones need the same
serialization, or a one-time recompute of the stored hashes (a [rewrite](patterns.md#evolving-data)).

## From PyMongo and Motor

An application on PyMongo or Motor works with dicts. The same plan applies with these notes:

| PyMongo / Motor | bsonic |
| --- | --- |
| `AsyncIOMotorClient(uri)`, `db = client.app` | `bsonic.Client(uri)`; the database is the connection string's (`/app`) or `default_database=` |
| `await db.users.find_one({"_id": oid})` | `await User.get(client, oid)`, or `await client.collection("users").find_one({"_id": oid})` for dicts |
| `async for doc in db.users.find(filter)` | `async for user in User.find(client, ...)`; batches are read ahead |
| `await db.users.insert_one(doc)` | `await User.create(client, **values)` |
| `update_one(filter, {"$set": ...})` | `await user.save()` (what changed) or `update(...)` with actions |
| `bulk_write([...])` | `client.batch_writer()` (a `bulkWrite` on MongoDB 8.0 and later), `batch_create()` |
| `with_options(read_preference=...)` | `client.model(User).with_options(read_preference=...)` |
| `start_session()`, `start_transaction()` | `client.start_session()`, `client.transaction()`, `client.run_transaction(fn)` |
| `DuplicateKeyError` (parse `.details` or the message) | `UniqueConstraintError` with `.field`, `.index`, `.value` |
| `ObjectId`, `Binary`, `Decimal128` | `bsonic.ObjectId`, `bsonic.Binary`, `Decimal` fields ([BSON types](../reference/bson-types.md)) |
| `uuidRepresentation` options | `UUID` fields are binary subtype 4; `bsonic.UUIDCodec(legacy="java")` for older data |
| Connection options in the URI | Read by bsonic's driver, in the same format; options of features the build lacks raise `ConfigurationError` ([Deployment](deployment.md#authentication)) |

Two things differ from PyMongo's habits: bsonic has **no blocking API** (every operation is awaited),
and **unacknowledged writes** (`w=0`) do not exist, so every write reports its outcome.

## Checking the move

- A sample of documents reads without `DocumentDecodeError`, and `client.collection(...)` shows the
  same stored shape as before for documents the new code wrote.
- Every raw filter and update that took a request's value is a typed condition or an action.
- Uniqueness the application checked by reading is a unique index.
- Every transaction opened around one write is gone, or has a reason in the table of
  [Constraints and concurrency](constraints-and-concurrency.md#when-a-transaction-is-needed).
- Indexes exist (`plan_indexes()` reports nothing to do), and the [production
  checklist](deployment.md#production-checklist) is done.
