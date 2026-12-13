# Moving from another ODM

For teams that have an application on PyMongo or Motor, on a pydantic-based ODM, on
[MongoEngine](#from-mongoengine) or on [Beanie](#from-beanie), and want to move it to bsonic. The guide describes the patterns such applications share and what each becomes
in bsonic, with a mapping table to scan and a plan to follow, step by step, that an engineer or an
agent can carry out one change at a time. bsonic is alpha (0.x): [what bsonic does not do
yet](../index.md#what-bsonic-does-not-do-yet) lists the limits to check against your application first.

The snippets share one program (the models of the page), and run on the in-memory MongoDB in CI:

<!-- check -->
```python
import hashlib
import json
from datetime import datetime
from typing import Annotated, Any, ClassVar, cast, override

import bsonic
from bsonic import Attr, field
from pydantic import BaseModel, Field, field_validator


class Money(BaseModel):  # a type of the application that bsonic does not know
    cents: int
    currency: str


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
        return Money(cents=document["cents"], currency=document["currency"])


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    credit: Annotated[Money | None, bsonic.UseCodec(MoneyCodec())] = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_name: ClassVar[bsonic.Index] = bsonic.Index("name")  # ClassVar: pydantic's mypy plugin needs it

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
| `engine.find_one(User, User.id == x)` | `await User.get(client, x)` (`None` when missing); by other conditions `await User.find_one(client, User.email == e)` |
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
| A subclass of a model that names its own collection (the same fields in a second collection) | An abstract base with the shared part, and a model of each collection deriving from it; `class Draft(Article, collection=...)` is refused ([below](#a-subclass-with-its-own-collection)) |
| `Field(alias=...)` that is also the stored key (`fullName`) | `field(stored_name=...)`, `bsonic.StoredName("fullName")`, and `read_names=` for the keys before a rename. bsonic stores a field under its name, **never its alias**: an aliased model that keeps its aliases writes `full_name`, and cannot read documents that hold `fullName` (`full_name: a required field is missing`) ([aliases](pydantic.md#field-names-aliases-and-stored-names)) |
| pydantic validators, constraints | The same ones on `bsonic.PydanticModel`; `field(min_length=..., validators=...)` on native models |
| `validate_default=True` on every model (set by the old ODM's base class), so validators fill fields from their `None` defaults | pydantic's own default, `validate_default=False`: such validators stop running on construction, with no error. Keep them running with `model_config = ConfigDict(validate_default=True)` on an abstract base of your models ([below](#validators-that-fill-a-field-from-its-default)) |
| `pre_save`, `post_save`, `pre_delete`... | `@bsonic.before_save`, `after_save`, `before_update`, `after_update`, `before_delete`, `after_delete` |
| A field kept in step with others by a pre-save hook, to query it | `@computed_field` with `@bsonic.stored` (`@bsonic.stored` on native models): computed and stored by every write ([below](#computed-values-and-what-changed)) |
| The ODM's set of modified fields (`is_dirty`, `__fields_set__` compared by hand) | `bsonic.changed(instance)`: the fields `save()` would write, in hooks too ([below](#computed-values-and-what-changed)) |
| A BSON type of your own (a serializer) | `bsonic.Codec`, `field(codec=...)`, `bsonic.UseCodec(...)` |
| A driver's type registry (PyMongo's `TypeRegistry` of `TypeEncoder`/`TypeDecoder`s, a codec option of the client), or one value type converted by hand before every dict filter and raw call | A codec of the type, declared once: `__bsonic_codec__` on a class of your own, `bsonic.register_codec(cls, codec)` for one you do not own, before the models that hold it are created. Fields at any depth, conditions, updates, `bsonic.raw_filter()`, `client.collection(...)` calls and pipelines use it; documents without a model read back the stored form, never the class ([codecs of types](modeling.md#codecs-of-types)). A pydantic field of a class with a JSON form of its own and no codec is stored as that text ([the trap](pydantic.md#types-and-how-they-are-stored)) |
| Timestamps stored as integers of epoch milliseconds | `datetime` fields with `bsonic.EpochMillisCodec()`, for `created_at`/`updated_at` too ([below](#timestamps-stored-as-milliseconds)) |
| A union of embedded models without a discriminator, each with a `Literal` tag of its own | The same union: the tag field is the discriminator ([below](#unions-of-embedded-models)) |
| A reference field that loads its document on every read (a `$lookup` each time), a filter on a field of the referenced document, saves or deletes in cascade, or a field of ids resolved one at a time | `bsonic.Ref[Customer]` (`Attr[bsonic.Ref[Customer]]` on native models), stored as the id; the query that reads says what to load, `Invoice.find(client).fetch(Invoice.customer)`, and filters through it with `.join(Invoice.customer, Customer.name == "Ada")`, both typed (`invoice.customer.value` is the `Customer`); `await invoice.customer.fetch()` for an instance read before, `bsonic.fetch_refs(invoices, ...)` for a list of them ([below](#references-that-loaded-themselves)); deletes in cascade are a [delete rule](modeling.md#delete-rules) on the field, `field(on_delete="cascade")` |
| `async with session.start_transaction()` around every save | Nothing: a write of one document is atomic ([below](#a-transaction-per-save-becomes-an-atomic-write)); `client.transaction()` for several |
| A mongod in Docker for the tests | `bsonic.testing.memory_client()` |
| A hash of `model_dump_json()` | A hash of a pinned set of fields ([below](#hashes-of-a-models-json)) |
| Code that depends on a `Ref` or a model comparing by id, on a reference dumping as its document, on a count that ignores `skip()` and `limit()`, on indexes created on first use, or on a save cascading | Each runs and returns something else, with no error: [the traps](#traps-that-change-data-or-results-without-an-error), with the bsonic way of each |

## A plan, step by step

Move one model at a time: bsonic reads and writes the documents your application already stores,
and `client.collection("name")` gives collections of dicts through the same client for what is
not moved yet, so both can run in one process while you migrate.

1. **Check the dependencies, install and read.** bsonic needs pydantic 2.11 or later (the
   `pydantic` extra) and, for `bsonic.strawberry`, Strawberry 0.345 or later (the `strawberry`
   extra). An application pinned below them upgrades first, on its old library, as a change of its
   own: if the old library does not run on those releases, the two cannot share one environment
   while the port goes on, and the port has to wait for the upgrade (or move the old library's code
   in one step). Then `uv add bsonic` (or `'bsonic[pydantic]'` if your models are pydantic's,
   `'bsonic[strawberry]'` with Strawberry types); read [Getting started](getting-started.md) and the
   [usage guide](../../python/bsonic/AGENT_GUIDE.md) (`bsonic guide`).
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
5. **Port the reads**, call by call: the calls of the [table](#what-changes-in-one-table) (where
   the old ODM loaded every reference with each read, `fetch()` of `bsonic.ref_paths(Model)` keeps
   that while each read moves to its own `fetch()`: [below](#references-that-loaded-themselves)), the raw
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
the workers cannot use it once the parent has (a call at import time is enough:
[Deployment](deployment.md#servers-that-fork)). The calls without a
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

## A subclass with its own collection

Some ODMs let a subclass of a model name another collection (`Settings.name = "drafts"` on a
subclass, `collection` in a subclass's config): the same fields in a second collection, without
repeating them. In bsonic a subclass of a stored model is a member of the base's collection, so
`class Draft(Article, collection="drafts")` is refused when the class is created, and the error says
what to do: move the shared fields, validators, hooks and indexes to an abstract base and derive a
model of each collection from it ([the same shape in two collections](modeling.md#the-same-shape-in-two-collections)).
Both keep their names and ids, and `Draft` stops being an `Article`: code that relied on
`isinstance(draft, Article)` (a function that accepts both, a `Ref[Article]` that was given a draft)
takes the base's type (or a `Protocol`) where it means both, and one of them where it means one.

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

**References to such a model.** A reference holds the `_id` of its document, never the field called
`id`, so on such a target `ref.id` raises `AttributeError` rather than answer with the `_id` where
old code read the application's id: `ref.key` is the stored `_id` (of any target: code that handles
references to every model reads it), and the field `id` is read through the document, after
`await ref.fetch()` (or `fetch_refs()` for a list):

<!-- check -->
```python
class AccountOrder(bsonic.PydanticModel, collection="account_orders"):
    account: bsonic.Ref[Account]


order = await AccountOrder.create(client, account=bsonic.Ref(account))
assert order.account.key == account.internal_id  # the stored _id (an ObjectId)
try:
    order.account.id  # neither: the reference does not hold the field called id
except AttributeError as error:
    assert "read ref.key for the stored _id (Account.internal_id), or ref.value.id" in str(error)
fetched = await order.account.fetch()
assert fetched is not None and fetched.id == "acc-7f3k"  # the application's id: through the document
```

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
by_name = await Customer.find_one(client, bsonic.attr(Customer.name) == "Ada")  # find(...).first(): Customer | None
```

The commonest read, one document by a condition, is one call, `await Model.find_one(client,
*conditions)` (and `client.model(Model).find_one(...)`), so that the old `find_one(condition)` calls
move by search and replace. It is `find(...).first()`: without a sort, which of several documents it
returns is the server's choice, as it was; `find(...).sort(...).first()` picks one, and
`find(...).one()` raises when a second one exists.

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

### Filter layers that edit dicts

An application whose filter layer builds a dict filter from a request and edits it afterwards
(removes a key, adds an `$or`, renames the sort fields) moves in two steps:

1. **First, only where the values are constants**, its output can be wrapped as it is,
   `Model.find(client, bsonic.raw_filter(built))`, to move the calls before the layer. Never with a
   request's values in it: a raw filter is sent as written, so `{"$ne": None}` from a body is an
   operator there.
2. **Then the layer builds a list of conditions** rather than a dict, and combines them at the end:
   each step appends or leaves out a condition instead of editing a combined filter (conditions
   are immutable, and `a & b` builds a new one), alternatives become `bsonic.or_(*choices)`,
   and `Model.find(client, *parts)` takes all of them (none: every document). Sort names that the
   request chooses go through an allowlist, `bsonic.path(Model, name, allow=(...))`, which
   refuses any other name with `ValueError`. A cache of results keyed by the filter takes the
   `repr()` of the list of conditions, which is stable and shows the values, not the conditions
   themselves, which compare by identity.

"Match nothing", where a dict filter had `{"_id": {"$in": []}}` (the caller may see no group, an
empty page was asked for), is `bsonic.or_()` of no conditions: `or_()` of a list that turns out
empty matches no document, and goes away beside other alternatives. "Match everything" is no
condition at all. `False`, `True` and `bsonic.and_()` of no conditions are refused rather than read
as constants: each is more often a mistake (`age == 3` for `Customer.age == 3`, a list of access
conditions left empty) than meant.

<!-- check -->
```python
def customer_filter(name: str | None, emails: list[str], exclude_ada: bool) -> list[bsonic.Condition]:
    parts: list[bsonic.Condition] = []
    if name is not None:
        parts.append(bsonic.attr(Customer.name) == name)  # was: built["name"] = name
    if emails:
        parts.append(bsonic.or_(*(bsonic.attr(Customer.email) == email for email in emails)))  # was: built["$or"]
    if exclude_ada:
        parts.append(bsonic.attr(Customer.name) != "Ada")  # was: del built["name"] / built["name"] = {"$ne": ...}
    return parts


dee = await Customer.create(client, email="dee@example.com", name="Dee")
parts = customer_filter(None, ["ada@example.com", "dee@example.com"], exclude_ada=True)
sort_by = bsonic.path(Customer, "name", allow=(bsonic.attr(Customer.name), bsonic.attr(Customer.email)))
matching = await Customer.find(client, *parts).sort(sort_by).all()
assert matching == [dee]
cache_key = repr(parts)  # the same text for the same filter, on every run (and for no filter at all)
assert cache_key == repr(customer_filter(None, ["ada@example.com", "dee@example.com"], True))
assert repr(customer_filter(None, [], exclude_ada=False)) == "[]"
try:
    bsonic.path(Customer, "credit", allow=(bsonic.attr(Customer.name),))  # a name the request chose
except ValueError:
    pass  # refused: not in the allowlist
groups: list[str] = []  # the groups the caller may see: none
assert await Customer.find(client, bsonic.or_(*(bsonic.attr(Customer.name) == g for g in groups))).count() == 0
```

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

**Validators that read referenced documents.** A validator that derives a value from the documents
its references point to (an id hashed from the customer's and the article's, a label) worked in an
ODM that loaded references with the document. In bsonic, reads validate before any reference is
fetched and writes validate the instance again before they are sent, so `ref.value` raises
`RefNotFetchedError` there and the read fails with `DocumentDecodeError`, or the `save()` of an
instance read without its references fails. Compute such a value only when the instance is built:
when `bsonic.is_stored_validation(info)` is `False` (it is `True` for bsonic's reads and
revalidations) and the reference is fetched (`self.customer.fetched`: an assignment to an instance
read without its references runs the validators with the predicate `False`), and only while the
field is not set yet (an assignment in the validator runs it again). Reads keep the stored value.
[Validators that read referenced documents](pydantic.md#validators-that-read-referenced-documents)
has the full example.

**Hooks.** The pre- and post-save callbacks of the old ODM become methods marked
`@bsonic.before_save` and `@bsonic.after_save` (and `before_update`, `after_update`,
`before_delete`, `after_delete`; sync or async). They run around the writes of instances: `create()`,
`put()` and `save()` run the save hooks, `update()` and the `increment()` family the update hooks, and
writes by filter or id run none, nor do the documents that a [delete rule](modeling.md#delete-rules)
deletes (an ODM whose cascade ran each document's delete callbacks becomes code that reads what the
cascade will delete first). A `before_*` hook that raises aborts the write. A callback that
the old ODM ran on several events keeps one method, with a decorator for each event stacked on it.
Callbacks registered outside the model classes (signals, event listeners) become hooks of the
client, `client.hook("after_save", User, handler)` or `client.hook("after_delete", None, handler)`
for every model, which take the instance and a `bsonic.HookContext` and run after the model's own
([hooks of the client](repositories.md#hooks-of-the-client)).

**Custom BSON types** become codecs: a `bsonic.Codec` with `validate()`, `encode()` and `decode()`,
given to a native field as `field(codec=MoneyCodec())` and to a pydantic field as
`Annotated[Money | None, bsonic.UseCodec(MoneyCodec())]`, as `Customer.credit` shows above. The
[codecs](modeling.md#codecs) section has the contract; types pydantic can dump to JSON (`HttpUrl`,
IP addresses, dataclasses) need no codec: they are stored as pydantic dumps them.
A field of such a type whose default is `None` declares `None` in its type (`due: Moment | None =
None`): the old ODM may have taken `due: Moment = None` when the type's own schema accepts `None`,
and bsonic refuses that class when it is created, since it would hand `None` to the codec; a field
`due: Moment` without a default refuses `None` where the instance is built, assigned or written. The same
goes for pydantic types without a codec, such as `website: HttpUrl = None` or `password: SecretStr =
None`, which pydantic accepts as they are: declare `HttpUrl | None`.

### Validators that fill a field from its default

Some pydantic-based ODMs set `validate_default=True` on every model, and applications come to rely
on it: a field validator fills a field from its `None` default (an expiry computed from a creation
time, a slug from a title, a code made up when none is given). `bsonic.PydanticModel` follows
pydantic, whose default is `validate_default=False`: pydantic does not validate a default, so such
a validator no longer runs when the field is left out, and the field stays `None` and is stored as
`null`, with no error anywhere. To tell whether the old library validated defaults, read its base
model's configuration (`OldModel.model_config.get("validate_default")`), or construct one of its
models without such a field and see whether the validator filled it.

To keep the old behaviour, make an abstract base that turns it on, as the old library's base class
did, and derive the models that rely on it from it:

<!-- check: alone -->
```python
from datetime import UTC, datetime, timedelta

from pydantic import ConfigDict, ValidationInfo, field_validator

import bsonic


class Base(bsonic.PydanticModel, abstract=True):
    model_config = ConfigDict(validate_default=True)


class Invitation(Base, collection="invitations"):
    sent_at: datetime
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def a_week_after(cls, value: datetime | None, info: ValidationInfo) -> datetime | None:
        if value is None and "sent_at" in info.data:
            return info.data["sent_at"] + timedelta(days=7)
        return value


sent = datetime(2026, 12, 1, tzinfo=UTC)
invitation = await Invitation.create(client, sent_at=sent)
assert invitation.expires_at == sent + timedelta(days=7)  # None without validate_default=True
stored = await client.collection("invitations").find_one({"_id": invitation.id})
assert stored is not None and stored["expires_at"] == sent + timedelta(days=7)
```

`validate_default=True` (on the base, or on one field: `Field(None, validate_default=True)`) makes
the models *validated* on reads ([pydantic models](pydantic.md#reads-exact-or-validated)): pydantic
validates every document a read returns, which [costs](performance.md#what-a-call-costs-the-client)
about 1.3 µs more per document, and the validators fill the fields of documents stored before they
existed, which `save()` then writes. A model without such validators pays that and gains nothing:
derive only the models that need it from the base, or turn it on for the fields that need it.

The models a document embeds need it too. An old library's embedded-model base often validated
defaults as its document base did, and its natural port, a plain `pydantic.BaseModel` that bsonic
embeds as it is, does not: its validators of fields left to their defaults stop running, with no
error, and the documents a write stores change. Give the embedded classes that rely on it a base of
their own:

<!-- check: alone -->
```python
from pydantic import BaseModel, ConfigDict, Field, field_validator

import bsonic


class Embedded(BaseModel):
    model_config = ConfigDict(validate_default=True)


class Line(Embedded):  # was an embedded model of the old library, which validated defaults
    sku: str
    code: str = ""

    @field_validator("code")
    @classmethod
    def fill_code(cls, value: str) -> str:
        return value or "default-code"


class Order(bsonic.PydanticModel, collection="orders"):
    lines: list[Line] = Field(default_factory=list)


order = await Order.create(client, lines=[Line(sku="A")])
assert order.lines[0].code == "default-code"  # "" with a plain BaseModel base
stored = await client.collection("orders").find_one({"_id": order.id})
assert stored is not None and stored["lines"][0]["code"] == "default-code"
```

The cost stays with the documents that hold such values: their reads validate the defaults of
those values, while the document model itself stays exact (`Order` above is read without pydantic's
validation of the document), and documents without them pay nothing.

To find every class that relies on it before the first write, list the fields that have a default
and that a validator covers, where pydantic skips that validator: the field validators that name
them (or `"*"`), and the validators in their `Annotated` metadata or in that of the type aliases
they name. Run it over the old library's classes, or over the ported ones, which then show what
still lacks the base:

<!-- check: alone -->
```python
from collections.abc import Iterable, Iterator
from typing import Annotated, get_args, get_origin

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, PlainValidator, WrapValidator
from pydantic import field_validator
from pydantic.fields import FieldInfo

import bsonic

VALIDATORS = (AfterValidator, BeforeValidator, PlainValidator, WrapValidator)


def subclasses(cls: type[BaseModel]) -> Iterator[type[BaseModel]]:
    """Every subclass of ``cls`` that is defined (import the application's modules first)."""
    for subclass in cls.__subclasses__():
        yield subclass
        yield from subclasses(subclass)


def annotated_validator(info: FieldInfo) -> bool:
    """Whether the field's ``Annotated`` metadata holds a validator, or that of the type aliases its type names."""
    items: list[object] = list(info.metadata)
    annotation: object = info.annotation
    while True:
        if type(annotation).__name__ == "TypeAliasType":  # `type X = ...` (typing's or typing_extensions')
            annotation = getattr(annotation, "__value__")  # noqa: B009
        elif get_origin(annotation) is Annotated:
            annotation, *metadata = get_args(annotation)
            items.extend(metadata)
        else:
            return any(isinstance(item, VALIDATORS) for item in items)


def validators_of_defaults(classes: Iterable[type[BaseModel]]) -> dict[str, list[str]]:
    """The fields of each class that have a default which a validator covers and pydantic does not validate."""
    found: dict[str, list[str]] = {}
    for cls in classes:
        fields = cls.model_fields
        covered: set[str] = set()
        for decorator in cls.__pydantic_decorators__.field_validators.values():
            covered.update(fields if "*" in decorator.info.fields else decorator.info.fields)
        for name, info in fields.items():
            if info.is_required():
                continue
            validates = info.validate_default
            if validates is None:
                validates = bool(cls.model_config.get("validate_default"))
            if not validates and (name in covered or annotated_validator(info)):
                found.setdefault(f"{cls.__module__}.{cls.__qualname__}", []).append(name)
    return found


type Stripped = Annotated[str, AfterValidator(str.strip)]


class Item(BaseModel):
    sku: str
    code: str = ""
    tags: list[str] = Field(default_factory=list)

    @field_validator("*")
    @classmethod
    def checked(cls, value: object) -> object:
        return value


class Labeled(BaseModel):  # validators in the types only
    note: Annotated[str, AfterValidator(str.strip)] = ""
    label: Stripped = ""
    title: str = ""


class CheckedItem(Item):
    model_config = ConfigDict(validate_default=True)


class Basket(bsonic.PydanticModel, collection="baskets"):
    items: list[Item] = Field(default_factory=list)


found = validators_of_defaults(subclasses(BaseModel))
assert found[f"{__name__}.Item"] == ["code", "tags"]  # sku is required: validated whenever given
assert found[f"{__name__}.Labeled"] == ["note", "label"]
assert f"{__name__}.CheckedItem" not in found and f"{__name__}.Basket" not in found
```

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

A union that pydantic tells apart with a function (`Annotated[Annotated[Grid, Tag("grid")] |
Annotated[Rows, Tag("rows")], Discriminator(shape)]`) works as it is: bsonic calls the function
with each stored document as a dict ([Pydantic models](pydantic.md)). The function sees the
embedded document alone, so a member that a before-validator chose from another field of the
document (a `layout` beside it) needs the tag field above, or a function that tells the members
apart by their own keys.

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


number, customer_of = bsonic.attr(Invoice.number), bsonic.attr(Invoice.customer)
invoices = await Invoice.find(client).sort(number).fetch(customer_of).all()  # the customers: one more query
names = [invoice.customer.value.name for invoice in invoices if invoice.customer.value is not None]
assert names == ["Ada", "Ada", "Ada"]  # Customer | None, typed: no cast()
adas = await Invoice.find(client).join(customer_of, bsonic.attr(Customer.name) == "Ada").all()  # one aggregate
assert len(adas) == 2  # a $lookup compares stored values: invoice 3 still stores a DBRef (see below)
customer = await invoices[0].customer.fetch()  # one instance read before: Customer | None (None: deleted)
await bsonic.fetch_refs(invoices, customer_of)  # the customers of a list read before: one query
refs = bsonic.ref_paths(Invoice)  # a port's first step: every reference, at every level
everything = await Invoice.find(client).fetch(*refs.paths, through=refs.through).all()
```

What the old ODM did implicitly becomes one explicit call:

- **Loading on read** becomes a `fetch()` of the fields the code reads through, on the query that
  reads (`.fetch(Invoice.customer, Invoice.lines.product)`: one more query for each target model
  per batch, or none for `first()` and `one()`, which read with one `aggregate` outside a
  transaction while the document and its references fit in 16 MiB), and each dotted
  read `invoice.customer.name` becomes `invoice.customer.value.name`
  ([Reading and writing](repositories.md#references-loaded-with-the-read)). Reads through
  references of references (`invoice.customer.region.name`) name the further levels with
  `through=`: `.fetch(Invoice.customer, through=(Customer.region,))` reads the regions of the
  customers it loads with one more query per level, and `invoice.customer.value.region.value` is
  the `Region`, typed. For instances read
  before, `await ref.fetch()` reads one, and `bsonic.fetch_refs()` a list. Resolvers that read
  references one at a time become a DataLoader over `fetch_refs()`
  ([Web applications](web-applications.md#with-references)).
- **A first step that keeps loading everything.** A port with hundreds of reads whose callers read
  through references without saying which cannot move each read to its own `fetch()` before it
  runs. `bsonic.ref_paths(Invoice)` lists every path of references of the model and, level by
  level, of the models they refer to, as `fetch()` takes them: `.fetch(*refs.paths,
  through=refs.through)` loads all of them with each read, as the old ODM did, cycles cut where
  `fetch()` would refuse them (a `Region.parent` of the regions it loads is not read). It reads more
  than the code uses, with one query per target model and level: move each read to a `fetch()` of
  the paths it reads through as you go, which is the end state.
- **A filter on the referenced document** (`Invoice.customer.name == "Ada"`, which raises
  `AttributeError` here, saying this) becomes `.join(Invoice.customer, Customer.name == "Ada")`:
  one `aggregate` that returns typed invoices with their customers loaded
  ([Queries](queries.md#through-a-reference)), rather than an aggregation that returns dicts.
- **Saving in cascade** becomes a `save()` of each changed instance, in `client.transaction()` when
  they must change together.
- **Deleting in cascade** becomes a [delete rule](modeling.md#delete-rules) on the field that
  refers: `field(on_delete="cascade")` (`"nullify"`, `"pull"`, `"deny"`), or
  `bsonic.OnDelete("cascade")` in a pydantic model, which every delete of the referenced model
  applies in one transaction with it.

In GraphQL (Strawberry), a reference is its target's `ID` and the object a resolver:
`bsonic.strawberry.type(model=Comment)` reads `author: strawberry.auto` of a `Ref[Author]` as an
`ID` (Strawberry's own decorator fails on it), and `bsonic.strawberry.ref_loader()` is the
DataLoader that reads the objects of a request with one query per model
([Web applications](web-applications.md#with-references)). A schema that showed the reference as
the nested object (`comment { author { name } }`) keeps it with `refs=`:
`bsonic.strawberry.type(model=Comment, refs={"author": AuthorType})` makes `author:
strawberry.auto` the `AuthorType`, read through the request's `ref_loader()`, with no resolver
to write; without it the field quietly becomes an `ID`, which changes the public schema. A
mutation that edits an object type and saves the model behind it can call `to_pydantic()`: for an
object made by `from_pydantic()` of a stored instance, it returns that instance with the
changes, so `save()` updates the document rather than writing a new one. A document of the target in place of
an id (an export that embedded it) is refused by validation, with a message that says to take its
`_id` first.

A reference stored as the plain id (what most ODMs and drivers store) reads as it is. A DBRef
(`{"$ref": ..., "$id": ...}`) does not: an upgrade keeps its id, as above, and the next `save()`
of the document stores the id alone. Until then `join()` does not find it, since its `$lookup`
compares stored values on the server: store the ids of such documents (a `save()` of each, or a
migration) before a `join()` through them is relied on.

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

What it refuses it refuses by name (`UnsupportedFeatureError`: collations, text searches, some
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

### Hashes that covered loaded references

An ODM that dumped a loaded reference as its document gave hashes (content ids, signatures, payloads
of an append-only store) that cover the referenced documents too. A `Ref` dumps as its id
([below](#model_dump_json-gives-a-ref-as-its-id)), so those hashes change for every model that holds
a reference, and only for those. To compute what the old code did, dump the model with each
reference replaced by its document's JSON, at any depth (in lists, dicts and embedded models, and in
the referenced documents' own references), and refuse a reference that is not fetched rather than
fall back to its id: a hash that depends on what the read happened to fetch is a second silent
change.

<!-- check: alone, strict -->
```python
import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any, cast

import pydantic


def nested_json(model: pydantic.BaseModel) -> dict[str, Any]:
    """``model``'s JSON, with each reference replaced by its document's JSON, at any depth.

    Raises:
        bsonic.RefNotFetchedError: A reference that nothing fetched, or whose document is gone.
    """
    return _model_json(model, type(model).__name__)


def _model_json(model: pydantic.BaseModel, path: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(model.model_dump_json())
    by_alias = bool(type(model).model_config.get("serialize_by_alias"))  # the keys model_dump_json() wrote
    for name, info in type(model).model_fields.items():
        key = (info.serialization_alias or info.alias or name) if by_alias else name
        if key in data:  # not an excluded field
            data[key] = _json(getattr(model, name), data[key], f"{path}.{name}")
    return data


def _json(value: object, dumped: Any, path: str) -> Any:
    if isinstance(value, bsonic.Ref):
        ref = cast(bsonic.Ref[pydantic.BaseModel], value)
        if not ref.fetched:
            raise bsonic.RefNotFetchedError(f"{path} is not fetched: fetch it before dumping its document")
        if ref.value is None:
            raise bsonic.RefNotFetchedError(f"{path} refers to a document of {ref.model.__name__} that is gone")
        return _model_json(ref.value, path)
    if isinstance(value, pydantic.BaseModel):  # an embedded model
        return _model_json(value, path)
    if isinstance(value, (list, tuple, set, frozenset)):  # dumped as a list, in the same order
        items = zip(cast(Iterable[object], value), cast(list[Any], dumped), strict=True)
        return [_json(item, element, f"{path}[{index}]") for index, (item, element) in enumerate(items)]
    if isinstance(value, Mapping):  # dumped as an object, in the same order
        pairs = zip(cast(Mapping[object, object], value).values(), cast(dict[str, Any], dumped).items(), strict=True)
        return {key: _json(item, element, f"{path}[{key!r}]") for item, (key, element) in pairs}
    return dumped  # anything else dumps as it did


class Customer(bsonic.PydanticModel, collection="hashed_customers"):
    name: str


class Line(pydantic.BaseModel):
    sku: str
    supplier: bsonic.Ref[Customer] | None = None


class Order(bsonic.PydanticModel, collection="hashed_orders"):
    customer: bsonic.Ref[Customer]
    total: int
    lines: list[Line] = pydantic.Field(default_factory=list[Line])


def digest(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


ada = await Customer.create(client, name="Ada")
order = await Order.create(client, customer=bsonic.Ref(ada), total=20, lines=[Line(sku="A")])
read = await Order.find(client).fetch(bsonic.attr(Order.customer)).one()
# What the other ODM hashed: the loaded reference as its document.
ada_json = json.loads(ada.model_dump_json())
old = {"id": str(order.id), "customer": ada_json, "total": 20, "lines": [{"sku": "A", "supplier": None}]}
assert digest(nested_json(read)) == digest(old)
assert digest(json.loads(read.model_dump_json())) != digest(old)  # a Ref dumps as its id

# References in lists and embedded models too (a Ref made from an instance holds it).
read.lines.append(Line(sku="B", supplier=bsonic.Ref(ada)))
assert nested_json(read)["lines"][1] == {"sku": "B", "supplier": ada_json}

unfetched = await Order.find(client).one()  # nothing fetched its customer
try:
    nested_json(unfetched)
except bsonic.RefNotFetchedError as error:
    assert str(error).startswith("Order.customer is not fetched")
else:
    raise AssertionError("a reference that is not fetched is refused")

await ada.delete()
assert await read.customer.fetch() is None  # fetched: its document is gone
try:
    nested_json(read)
except bsonic.RefNotFetchedError as error:
    assert str(error) == "Order.customer refers to a document of Customer that is gone"
else:
    raise AssertionError("a reference whose document is gone is refused")
```

It works on pydantic models (`bsonic.PydanticModel` and the plain `pydantic.BaseModel`s they embed)
and keeps everything else as `model_dump_json()` wrote it, but a reference is replaced by its
document whatever a serializer of its field (`@field_serializer`, `PlainSerializer`) wrote, and a
serializer that changes the length of a list of references makes it raise `ValueError`: leave such
fields out of what it walks, or adapt it to them. A reference whose document is gone is refused too: the old ODM would
have failed to load it or dumped `null`, so decide which the stored hashes saw before you recompute
any. Fetch what the hash covers in the read that loads the model (`.fetch(bsonic.attr(Order.customer))`, or
`bsonic.fetch_refs()` for many instances; [above](#references-that-loaded-themselves)), then compare a few
recomputed hashes with stored ones before relying on it.

## Traps that change data or results without an error

Most of what a port gets wrong is refused by a type checker or raises when the class is created.
These do neither: the code runs, and returns something other than it did. Each has the bsonic way
beside it, and the blocks run on the in-memory MongoDB, so what they say holds.

### A `Ref` is not the instance it refers to, and models compare field by field

`order.account == account` is `False` (a reference is a reference, `bsonic.Ref(account)` is what
equals it), and two instances of the same document are equal only while **every field** is equal:
a stale copy is not equal to the fresh one, and a model with eq by fields has no `__hash__`, so it
is no key of a `dict` or member of a `set`. An ODM that compared and hashed by id made code like
`customer in customers` or `{invoice.customer: ...}` work; here it quietly finds nothing:

<!-- check -->
```python
assert order.account != account  # Ref[Account] is not an Account
assert order.account == bsonic.Ref(account)
changed = ada.model_copy(update={"name": "Ada L."})
assert changed != ada  # the same document, other fields
assert [c for c in [changed] if c == ada] == []  # a membership test finds nothing
```

If the application relied on identity by id, say it once, in a base class that its models derive
from, and keep `bsonic.Ref` for references (references compare and hash by model and id already,
which is what keys of a `dict` and `fetch_refs()` results use):

<!-- check -->
```python
from typing import override


class ById(bsonic.PydanticModel, abstract=True):
    @override
    def __eq__(self, other: object) -> bool:
        return type(self) is type(other) and self.id == getattr(other, "id", None)

    @override
    def __hash__(self) -> int:
        return hash((type(self), self.id))


class Label(ById, collection="trap_labels"):
    text: str


label = await Label.create(client, text="urgent")
stale = label.model_copy(update={"text": "changed"})
assert stale == label  # the same id: equal, whatever else differs
assert hash(label) == hash(stale)  # so a set (or a dict key) holds one of them
```

That has a price. Two copies that **differ** (a stale read, a failed update, a test's expected
value) compare equal, so an `assert saved == expected` no longer checks the fields (compare
`model_dump()`s there), and a set keeps only the first. It also rests on `id`, which a model that
declares another field its `_id` does not have: write `self.internal_id` in that base class (or put
the property that names the `_id` in it). Hashing by id is safe, as the id never changes, but
`__hash__` has to come with `__eq__` or the class is unhashable again.

### `model_dump_json()` gives a `Ref` as its id

A reference dumps as the id (`"customer": "<24 hexadecimal digits>"`) in JSON and in
`model_dump()` (the `ObjectId`), never as the nested document, whether or not it was fetched. Code
that returned a loaded reference's whole document to a client, or hashed it, now returns the id;
and validating the nested form back fails (a document is not an id: the error says to take its
`_id`). Load what the response shows and put it in a response model of its own
([Web applications](web-applications.md#with-references)):

<!-- check -->
```python
invoice = await Invoice.find(client).first()
assert invoice is not None
await invoice.customer.fetch()  # fetched: its value is on the reference
assert json.loads(invoice.model_dump_json())["customer"] == str(ada.id)  # the id, not {"name": "Ada", ...}
```

A hash over that JSON changes the same way, for the models that hold a reference and only for them:
compare hashes that the port recomputes with stored ones **on documents that hold references**,
since tests that build instances in memory often hold none
([Hashes that covered loaded references](#hashes-that-covered-loaded-references)).

### Hashes of "every field but these" change when a field is added

A content hash over `model_dump_json(exclude={...})` covers every field that is not listed, so a
field added by the port (`version`, `created_at`) or by the next feature changes every hash. List
the fields the hash **includes** instead: [Hashes of a model's JSON](#hashes-of-a-models-json).

### `count()` of a paged query counts the page

bsonic's `count()` counts what the query reads, `skip()` and `limit()` included (`countDocuments`
with them), where some ODMs' count ignored them. A total taken from the query that reads a page is
then at most the page size: count the query before it is paged, and page a copy of it (queries are
immutable, so the unpaged one stays as it was):

<!-- check -->
```python
for n in range(3):
    await Customer.create(client, email=f"page{n}@example.com", name=f"Page {n}")
paged_names = Customer.find(client, bsonic.attr(Customer.name).starts_with("Page ")).sort(bsonic.attr(Customer.name))
first_page = paged_names.skip(0).limit(2)
assert await first_page.count() == 2  # the page, not the total
total = await paged_names.count()  # before skip() and limit(): every match
assert total == 3
rows = await first_page.all()
```

[Pages](repositories.md#pages) (`page_size(n).page()`) read by key rather than by `skip()`, and say
whether a next page exists without a count.

### Indexes exist only after `ensure_indexes()`

Declaring `Unique()` or `field(unique=True)` creates nothing. Until `client.ensure_indexes(...)`
runs (a deployment step, never a side effect of using a model), nothing enforces the unique value,
and two documents with the same value are both stored; ODMs that created indexes on first use hid
this. Make the application check at start-up that the step ran (`verify_indexes()` raises
`MissingIndexError` for a unique or TTL index that is missing, without changing anything), and
a unique index cannot be built over a collection that already holds duplicates (the server refuses it), so remove them first:

<!-- check -->
```python
class Handle(bsonic.PydanticModel, collection="trap_handles"):
    name: Annotated[str, bsonic.Unique()]


await Handle.create(client, name="ada")
await Handle.create(client, name="ada")  # no error: no unique index exists yet
try:
    await client.verify_indexes(Handle)  # at start-up
except bsonic.MissingIndexError:
    pass  # the deployment step did not run: the unique name is not enforced
else:
    raise AssertionError("verify_indexes() found the index of a model whose indexes were never created")
await client.model(Handle).delete_many(bsonic.attr(Handle.name) == "ada")  # duplicates go before the index
await client.ensure_indexes(Handle)
await Handle.create(client, name="ada")
try:
    await Handle.create(client, name="ada")
except bsonic.UniqueConstraintError:
    pass  # enforced from here on
else:
    raise AssertionError("a second document with a unique name was stored")
```

### `join()` looks up what a `repository=` class's `find()` hides

A model whose `repository=` class leaves documents out of its `find()` (the soft-delete pattern:
archived documents read as missing) hides them from `fetch()`, `await ref.fetch()` and
`fetch_refs()`, which read through that class: an archived owner loads as `None`. `join()` reads
the target's collection with a `$lookup`, which no Python method can change, so an archived owner
meets its conditions and loads as the owner, and the same house reads differently with `fetch()`
and with `join()`. Put the class's condition in the join:

<!-- check: alone -->
```python
from typing import override

import bsonic
from bsonic import Attr, field


class OwnerRepository(bsonic.Repository["Owner"]):
    @override
    def find(self, *conditions: bsonic.Condition | bool) -> "bsonic.Query[Owner]":
        return super().find(Owner.archived == False, *conditions)  # noqa: E712


class Owner(bsonic.Model, collection="owners", repository=OwnerRepository):
    name: Attr[str]
    archived: Attr[bool] = field(default=False)


class House(bsonic.Model, collection="houses"):
    owner: Attr[bsonic.Ref[Owner]]


ann = await Owner.create(client, name="Ann", archived=True)
await House.create(client, owner=bsonic.Ref(ann))
fetched = await House.find(client).fetch(House.owner).one()
assert fetched.owner.value is None  # through OwnerRepository.find(): archived reads as missing
joined = await House.find(client).join(House.owner, Owner.name == "Ann").all()
assert joined[0].owner.value == ann  # the $lookup found the archived owner
active = House.find(client).join(House.owner, Owner.name == "Ann", Owner.archived == False)  # noqa: E712
assert await active.count() == 0
```

### Cascading saves become explicit saves, and saving the holder loses the changes of what it refers to

An ODM that saved through references (`save(link_rule=WriteRules.WRITE)`, a cascading
`reference.save()`) wrote the referenced documents too. `save()` of an instance in bsonic writes
that document alone: a change made to `invoice.customer.value` is not written by saving the
invoice, and nothing says so. Save each changed instance, in a transaction when they must change
together:

<!-- check -->
```python
await invoice.customer.fetch()
referred = invoice.customer.value
assert referred is not None
referred.name = "Ada Lovelace"
await invoice.save()  # the invoice alone
assert (await client.model(Customer).get_or_raise(ada.id)).name == "Ada"  # the customer's change was not written
async with client.transaction() as tx:  # both, or neither
    tx.save(referred)
    tx.save(invoice)
assert (await client.model(Customer).get_or_raise(ada.id)).name == "Ada Lovelace"
```

To find the places where the old ODM's cascade did that save, make the client check it:
`bsonic.Client(..., unsaved_refs="raise")` refuses a `create()`, `put()` or `save()` of an instance
that holds a fetched reference whose instance has unsaved changes, naming the field (`"warn"` gives
a `bsonic.UnsavedRefWarning` and writes). `update()` is not checked: it writes its actions' values,
not the instance. An instance that the same
`client.transaction()` or batch creates, puts or saves counts as saved, in any order (a delete or an
update of it does not store its changes), and so does the instance being written, for references to
itself. A session's transaction (`client.start_session()`, `run_transaction()`) sends each write as
it is made, and cannot know that a later one will save the referenced instance: save it first there.
Turn it on in the test suite (and in staging, with `"warn"`) while the port goes on; off, the
default, it costs nothing:

<!-- check -->
```python
async with bsonic.testing.memory_client(unsaved_refs="raise") as strict:
    lin = await Customer.create(strict, email="lin@example.com", name="Lin")
    held = await Invoice.create(strict, number=10, customer=bsonic.Ref(lin))
    await held.customer.fetch()
    assert held.customer.value is not None
    held.customer.value.name = "Lin Ma"
    held.number = 11
    try:
        await held.save()
    except bsonic.ValidationError as error:
        assert "unsaved changes (name): save it first" in str(error)  # customer: refers to ...
    else:
        raise AssertionError("the unsaved customer was not refused")
    async with strict.transaction() as tx:  # both: refused no more
        tx.save(held.customer.value)
        tx.save(held)
```

## From MongoEngine

MongoEngine is synchronous, declares fields as classes (`StringField()`), reads references on access
and queries with keyword lookups (`age__gte=18`). The plan above applies with these differences.

| MongoEngine | bsonic |
| --- | --- |
| `connect(host=..., alias=...)`, `meta = {"db_alias": ...}` | One `bsonic.Client` per deployment; a model names its database with `database=` and takes the client in the call: `User.find(client, ...)`. `bsonic.set_default_client(client)` or `with bsonic.use(client):` keeps the global style |
| `class User(Document)`, `StringField(required=True)` | `class User(bsonic.Model, collection="users")` with `name: Attr[str]`, or a `bsonic.PydanticModel` with plain annotations. No default means required; `X \| None` allows null |
| `EmbeddedDocument`, `EmbeddedDocumentField`, `EmbeddedDocumentListField` | `bsonic.Document` (or a pydantic `BaseModel`), as `Attr[Address]` and `Attr[list[Address]]` |
| `meta = {"abstract": True}` | `class Base(bsonic.Model, abstract=True)` |
| `allow_inheritance`, `_cls`, `Animal.objects` finding the subclasses | `type_attribute="_cls"` on the base and `entity="Animal.Dog"` on each subclass ([below](#inheritance-and-_cls)) |
| `DynamicDocument` | A `PydanticModel` with `model_config = ConfigDict(extra="allow")`; on a native model, undeclared keys are kept and written back as they were (`bsonic.undeclared(instance)`) |
| `StringField(regex=, max_length=)`, `IntField(min_value=)`, `ListField(max_length=)` | `field(pattern=, max_length=, ge=, le=)`; the same keywords check list lengths. `EmailField` and `URLField` are pydantic's `EmailStr` and `HttpUrl` |
| `DecimalField`, `DateTimeField`, `UUIDField` | `Decimal` (stored as Decimal128, **not** as a string or a double), `datetime` (always timezone-aware, stored in UTC to the millisecond), `UUID` (binary subtype 4): [what to check in stored data](#what-differs-in-stored-data-from-mongoengine) |
| `ReferenceField(User)`, `LazyReferenceField`, `select_related()` | `Attr[bsonic.Ref[User]]`, stored as the id; loaded by the query that reads, `Post.find(client).fetch(Post.author)`, or with `await post.author.fetch()` and `bsonic.fetch_refs()`; a filter on a field of the author is `.join(Post.author, User.name == ...)` ([below](#references-and-reverse_delete_rule)) |
| `reverse_delete_rule=CASCADE` (`NULLIFY`, `PULL`, `DENY`, `DO_NOTHING`) | `field(on_delete="cascade")` (`"nullify"`, `"pull"`, `"deny"`, `"ignore"`), applied in one transaction with every delete ([below](#references-and-reverse_delete_rule)) |
| `GenericReferenceField` | None. Store the kind next to the id in an embedded document |
| `unique=True`, `unique_with=`, `sparse=True`, `indexes` in `meta` | `field(unique=True)`, `bsonic.Index("a", "b", unique=True)`, `field(index=True)`; an optional unique field takes any number of nulls |
| `meta = {"auto_create_index": True}` (the default) | Nothing creates indexes by itself: `await client.ensure_indexes(User)` in a deployment step |
| `User.objects(age__gte=18, name__startswith="A")` | `User.find(client, User.age >= 18, User.name.starts_with("A"))`: conditions given together are and-ed |
| `Q(a=1) \| Q(b=2)`, `~Q(a=1)` | `(User.a == 1) \| (User.b == 2)`, `~(User.a == 1)`, `bsonic.or_(...)` |
| `.order_by("-created", "name")`, `qs[10:20]` | `.sort(User.created.desc(), User.name)`, `.skip(10).limit(10)`; for long lists `.page_size(20).page()` and `.after(page.cursor)` |
| `.only("a")`, `.exclude("b")`, `.as_pymongo()`, `.scalar()` | `.only(User.a)`, `.exclude(User.b)`, `.raw()`, `.project(Smaller)`, `.ids()`, `.distinct(User.a)` |
| `.get()`, `.first()`, `.count()`, `DoesNotExist` | `.one()`, `.first()`, `.count()`, `DocumentNotFoundError` (`get_or_raise(id)`); `.one()` of several raises `ValueError` |
| `.update(set__a=1, inc__n=1)`, `modify()` | `Model.find(client, cond).update(User.a.set(1), User.n.increment())`, `repo.update_many(cond, ..., upsert=True)`, `await user.update(...)`, `find_one_and_update(...)` |
| `push__tags=`, `pull__tags=`, `add_to_set__tags=`, positional `set__items__S__qty=` | `User.tags.push(x)`, `.pull(x)`, `.add({x})` on a `set[str]` field, `Order.items.where(Item.sku == "a").qty.set(5)` |
| `pre_save`, `post_save`, `pre_delete`, `post_delete`, `clean()` | `@bsonic.before_save`, `after_save`, `before_delete`, `after_delete` on the model; a handler connected with `signals.post_save.connect(handler, sender=User)` is `client.hook("after_save", User, handler)` taking `(instance, context)` (no model: every model; [hooks of the client](repositories.md#hooks-of-the-client)); `@bsonic.validator` for `clean()`. No `pre_init` and `post_init` |
| `save()` after changing a list in place | The same: bsonic tracks in-place changes of lists, dicts and embedded documents, and `save()` sends them |
| `queryset_manager`, `queryset_class` | A subclass of `bsonic.Repository`, named by the model with `repository=` so that `Model.find()` and `client.model(Model)` build it ([a repository of your own](repositories.md#a-repository-of-your-own); soft deletes: [patterns](patterns.md#soft-deletes)) |
| `SequenceField` | A counter document and one atomic `find_one_and_update(..., Counter.value.increment(1), upsert=True, return_document="after")`; transactions for numbers without gaps ([Sequences](patterns.md#sequences)) |
| `to_json()`, `from_json()` | Native models have none: `json.dumps(user.to_dict(), default=str)` for a response (ids and datetimes as text), and `User.model_validate_json(...)` on pydantic models; see [JSON of models](#json-of-models) |
| `switch_collection()`, `switch_db()` | A second client (`collection_prefix=`, `collection_names=` on the client name collections per environment) |
| `run_in_transaction()` | `client.transaction()` or `client.run_transaction(fn)` ([Transactions](transactions-and-sessions.md)) |
| `query_counter()` | `with client.collect() as seen:` |
| `FileField`, `ImageField` (GridFS) | A GridFS bucket (`client.gridfs("images")`) stores the file, and an `ObjectId` field keeps its id; deleting the document does not delete the file, and no thumbnails are made ([files](gridfs.md)). Files MongoEngine stored are read as they are |
| `PointField`, `near`, `within_polygon`, `search_text` | `geo.Point` fields (`from bsonic import geo`) with `bsonic.Index(bsonic.geosphere("location"))`, and `bsonic.Index(bsonic.text("title"))`; the conditions `Place.location.near(point, max_distance=...)`, `.within(polygon)`, `.within_distance(point, meters)`, `bsonic.text_search("coffee")` and `sort(bsonic.text_score())` ([Text search and places](queries.md#text-search-and-places)); the in-memory MongoDB refuses them |
| `map_reduce`, `exec_js` | Not supported; use an aggregation |

### Inheritance and `_cls`

A document that MongoEngine stored with `_cls: "Animal.Dog"` reads when the models name the same
type attribute and entities:

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Animal(bsonic.Model, collection="animals", type_attribute="_cls"):
    name: Attr[str]


class Dog(Animal, entity="Animal.Dog"):
    breed: Attr[str | None] = field(default=None)


class Cat(Animal, entity="Animal.Cat"):
    indoor: Attr[bool] = field(default=True)


await Dog.create(client, name="Rex", breed="collie")
await Cat.create(client, name="Tom")
animals = await Animal.find(client).sort(Animal.name).all()  # a Dog and a Cat, as stored
assert [type(animal) for animal in animals] == [Dog, Cat]
assert [dog.name for dog in await Dog.find(client).all()] == ["Rex"]  # a subclass sees its own entities
stored = await client.collection("animals").find_one({"name": "Rex"})
assert stored is not None and stored["_cls"] == "Animal.Dog"  # the key and the value MongoEngine wrote
```

### References and `reverse_delete_rule`

A MongoEngine `ReferenceField` stores the referenced `_id` (or a DBRef, with `dbref=True`, which
`@bsonic.upgrade` reads as [above](#references-that-loaded-themselves)), and loads it when the code
reads the attribute. In bsonic the field is a `Ref`, and nothing is loaded until the code asks.
`reverse_delete_rule` becomes `on_delete=` on the same field, with the same rules:
`CASCADE`, `NULLIFY`, `PULL` and `DENY` are `"cascade"`, `"nullify"`, `"pull"` and `"deny"`, and
`DO_NOTHING` is `"ignore"`, the default ([Delete rules](modeling.md#delete-rules)):

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Author(bsonic.Model, collection="authors"):
    name: Attr[str]


class Book(bsonic.Model, collection="books"):
    title: Attr[str]
    author: Attr[bsonic.Ref[Author]] = field(on_delete="cascade", index=True)  # reverse_delete_rule=CASCADE


class Review(bsonic.Model, collection="reviews"):
    book: Attr[bsonic.Ref[Book] | None] = field(default=None, on_delete="nullify", index=True)  # NULLIFY
    stars: Attr[int]


class Prize(bsonic.Model, collection="prizes"):
    author: Attr[bsonic.Ref[Author]] = field(on_delete="deny", index=True)  # DENY


tolstoy = await Author.create(client, name="Tolstoy")
war = await Book.create(client, title="War and Peace", author=bsonic.Ref(tolstoy))
review = await Review.create(client, book=bsonic.Ref(war), stars=5)
await tolstoy.delete()  # the author and the book go, the review stays without a book: one transaction
assert await Book.find(client).count() == 0
assert (await client.model(Review).get_or_raise(review.id)).book is None
```

What differs from MongoEngine:

- **One transaction.** The delete and its rules commit together, and `"deny"` is checked in the
  same transaction, so a failure part way leaves nothing half deleted (MongoEngine applies each
  rule as a write of its own). Checking `"deny"` there narrows the race with a writer that adds a
  reference meanwhile, but does not remove it: the transaction reads a snapshot. A standalone
  server has no transactions: run a single-node replica set, or say `atomic=False` to apply the
  rules as MongoEngine did.
- **Every delete applies them**: `delete()` of an instance or by id, `delete_many()`,
  `find(...).delete()` (`QuerySet.delete()`), `find_one_and_delete()` and the deletes of a
  transaction. Batches refuse before sending anything, and `rules=False` deletes without them.
- **`DENY` raises `bsonic.ReferencedError`** (MongoEngine's `OperationError`), which names the
  model and the field.
- **The models must exist.** As MongoEngine's document registry, bsonic knows the rule of a model
  once its module was imported: import the models' modules as each process starts, with
  `bsonic.import_models("myapp.models")` ([Deployment](deployment.md#models-and-their-modules)).
- **Indexes.** Each delete looks for the documents that hold a reference by its field: give each
  such field `index=True` (the index lint warns about one without).

Reading a book whose author was deleted gives a `Ref` whose `fetch()` returns `None`; MongoEngine
raised `DoesNotExist` on access. Decide for each reference whether a dangling id is a state of the
data (the usual answer for soft ties) or a bug that the delete above prevents.

### JSON of models

MongoEngine's `to_json()` and `from_json()` write and read MongoDB extended JSON (`{"$oid": ...}`,
`{"$date": ...}`). Native models have neither: what an application sends to a client is its API's
shape, not the stored one, and extended JSON in a response leaks MongoDB's types into it.
`to_dict()` gives the values by field name (embedded documents as dicts, sets as lists), and the
JSON of your API is a line away:

<!-- check -->
```python
from datetime import UTC


class Receipt(bsonic.Model, collection="receipts"):
    number: Attr[int]
    paid_at: Attr[datetime]


def jsonable(value: object) -> object:
    return value.isoformat() if isinstance(value, datetime) else str(value)  # ids, decimals, UUIDs as text


receipt = await Receipt.create(client, number=7, paid_at=datetime(2026, 12, 7, 9, 30, tzinfo=UTC))
body = json.dumps(receipt.to_dict(), default=jsonable)
assert json.loads(body) == {"id": str(receipt.id), "number": 7, "paid_at": "2026-12-07T09:30:00+00:00"}
```

For input, parse the body with the tool of your web framework (a pydantic model of the request) and
pass its values to the constructor or `create()`, which validate them: never build a stored document
from a request. `Model.from_document()` is for documents as stored, from MongoDB, a cache or an
export of `to_document()`. A `PydanticModel` has `model_dump_json()` and `model_validate_json()` of
pydantic, which a framework such as FastAPI uses as it is ([web applications](web-applications.md)).
bsonic has no writer of MongoDB extended JSON: an export for `mongoimport` is a job for `mongoexport`.

### What differs in stored data from MongoEngine

Compare a document of the old code with one of bsonic before the cut-over (step 10 of the plan). MongoEngine's
defaults differ from bsonic's in these places:

- `DecimalField` stores a **double** by default (a **string** with `force_string=True`); bsonic stores
  `Decimal` as Decimal128, so a field read from old data needs an `@bsonic.upgrade` that converts it
  once, or a codec of your own that reads the old form.
- `DateTimeField` stores what it is given (a naive datetime is read by PyMongo as UTC); bsonic refuses
  naive datetimes. Pass `datetime.now(UTC)`.
- `ComplexDateTimeField` stores a string (`"2026,12,06,10,30,00,000000"`): a codec reads it.
- `UUIDField` stores binary by default, in the legacy representation of its connection (subtype 3) unless
  the connection says otherwise, and a string with `binary=False`: `field(codec=bsonic.UUIDCodec(legacy="python"))`
  reads subtype 3, and writes it, so that existing queries by value keep matching.
- Fields with `db_field="x"` are `field(stored_name="x")`; the `_id` of a `primary_key=True` field
  is `bsonic.id_field()`.

## From Beanie

Beanie is pydantic-based and async, so its models carry over closely: a Beanie `Document` becomes a
`bsonic.PydanticModel`, and its field annotations, validators and `Field(...)` constraints stay as they are.

| Beanie | bsonic |
| --- | --- |
| `init_beanie(database=db, document_models=[...])` | `client = bsonic.Client(uri)` and `await client.ensure_indexes(User, Post)`; the client goes to the call (`User.find(client, ...)`), or `bsonic.set_default_client(client)` |
| `class Settings: name = "users"` | `class User(bsonic.PydanticModel, collection="users")` |
| `Indexed(str, unique=True)`, `Settings.indexes = [IndexModel(...)]` | `Annotated[str, bsonic.Unique()]`, `Annotated[str, bsonic.Indexed()]`, `bsonic.Index("a", bsonic.desc("b"))` class attributes (partial, TTL, collation options too); `allow_index_dropping` has no counterpart: `plan_indexes().undeclared` lists strays and `Collection.drop_index()` drops them |
| `await User.get(id)`, `find_one(User.email == x)`, `find(...).to_list()` | `await User.get(client, id)`, `await User.find_one(client, cond)` (`find(client, cond).first()`), `.all()` |
| `User.find(User.age > 3)` | `User.find(client, bsonic.attr(User.age) > 3)` (type checkers need `bsonic.attr()` on a pydantic model's field; native models do not) |
| `.sort("-age")`, `.skip().limit()`, `.project(Smaller)` | `.sort(bsonic.attr(User.age).desc())`, `.skip().limit()`, `.project(Smaller)`; keyset paging with `.page_size(20).page()` |
| `await user.insert()`, `insert_many([...])` | `await User.create(client, ...)`, `repo.batch_create([...])` (counts, not documents) |
| `await user.save()` (upsert), `replace()` | `await repo.put(user)` for the same upsert; `await user.save()` of a read instance sends what changed |
| `use_state_management`, `is_changed`, `get_changes()`, `save_changes()` | Always on: `bsonic.changed(user)` names the changed fields, `await user.save()` is `save_changes()`. `rollback()` is `await user.refresh()`; `previous_changes` has no counterpart |
| `use_revision`, `revision_id`, `ReplaceError` | `bsonic.version()` field, `VersionConflictError` from `save()`, `delete()` and `update()` of a stale instance; `put()` does not check it (as `ignore_revision=True`) |
| `Link[T]`, `fetch_links=True`, `nesting_depth`, `WriteRules`, `DeleteRules`, `BackLink` | `Ref[T]` stored as the id: `fetch_links=True` is `.fetch(House.owner)` on the query (or `.join(House.owner, Owner.name == ...)` to filter by the linked document), `await ref.fetch()`, `bsonic.fetch_refs()`, `lookup()`; saves are explicit, and deletes in cascade a [delete rule](modeling.md#delete-rules) on the field that refers ([below](#links-fetch_links-and-cascades)) |
| `update(Set({User.age: 3}))`, `Inc`, `Push`, `AddToSet`, `Pull`, `Unset`, `CurrentDate`, `Rename` | `await user.update(User.age.set(3), User.n.increment())`: `set`, `remove`, `increment`, `append`, `prepend`, `pull`, `add` (on `set[...]` fields), `add_to_set` (on lists), `set_now` (`$currentDate`), `rename_from` and `rename_to` (`$rename`), `min`, `max`, `mul`. `$bit` and the other operators stay `bsonic.raw_update({...})` |
| `find(...).update_many(...)`, `.delete()` | `User.find(client, cond).update(...)`, `.delete()` (or `client.model(User).update_many(cond, ...)`, `.delete_many(cond)`); `tx.update_many(cond, ...)` and `tx.delete_many(cond)` in `client.transaction()` |
| `before_event(Insert)`, `after_event(Save, Update)`, `skip_actions` | `@bsonic.before_save` (create, put, save: `self.is_loaded` is False on insert), `before_update`, `before_delete`, `after_*`, `after_load`. Writes by id or filter run no instance hooks; `skip_actions` is `repo.without_hooks()` (all) or `repo.without_hooks("name", ...)` ([Writes without hooks](repositories.md#writes-without-hooks)) |
| `Settings.is_root`, `class_id`, `UnionDoc` | `type_attribute="_class_id"` and `entity="Vehicle.Car"` ([below](#inheritance-and-_class_id)); a union of unrelated models is a base with entities |
| `bulk_writer`, `BulkWriter()` | `client.batch_writer()` |
| `async with await session.start_transaction()` and `session=` on each call | `async with client.transaction() as tx:` registers writes (`tx.create`, `tx.update`, `tx.delete`, `tx.delete_many`), or `client.run_transaction(fn)` with the session first in each call: `Model.get(session, id)`, and on instances read before it `await order.save(session)`, `put(session)`, `update(session, ...)`, `delete(session)`, `refresh(session)` (without it, the write runs outside the transaction). A `delete()` override that took `session=` keeps the client first: `async def delete(self, client=None, /, *, soft=False, **options)` |
| `keep_nulls=False` | Not available: `None` is stored as null |
| `Settings.use_cache` | No query cache by design; [Patterns](patterns.md) caches by id |
| `Settings.timeseries = TimeSeriesConfig(time_field="ts", meta_field="meta", granularity=Granularity.hours, expire_after_seconds=n)` | `timeseries=bsonic.TimeSeries("ts", meta_field="meta", granularity="hours", expire_after=n)` in the class statement (`bucket_max_span=` for `bucket_max_span_seconds`, with the rounding equal to it); `client.ensure_indexes()` creates the collection, as `init_beanie()` did, and the writes MongoDB refuses on one are refused before any request ([Time series collections](modeling.md#time-series-collections)) |
| `beanie.View` with `Settings.source` and `Settings.pipeline` | `view_on=Source, pipeline=lambda sources: sources.match(...)` (a typed aggregation of the source) or `pipeline=bsonic.raw_pipeline([...])` in the class statement; `client.ensure_indexes()` creates the view, and `modify=True` changes its pipeline in place, where `init_beanie(recreate_views=True)` dropped and created it ([Views](modeling.md#views)) |
| `DocumentWithSoftDelete` | Soft deletes are a repository method ([Patterns](patterns.md)) |
| `beanie migrate` | `@bsonic.upgrade`, `read_names=` and `after_load` change shapes on read; a one-time rewrite is a loop of `save()` ([Patterns](patterns.md#evolving-data)) |
| `PydanticObjectId` | `bsonic.ObjectId`, which validates from a 24-digit string and dumps as one |
| `Model.model_validate(raw_document)` of a dict with `_id` (Beanie aliases `id` to `_id`) | `Model.from_document(raw_document)`. bsonic never reads `_id` as an input key of `model_validate()`, `model_validate_json()` or the constructor: they raise a `ValidationError` that says so, rather than give the instance a new id. Validate input with `id` |

### Inheritance and `_class_id`

Beanie stores the dotted class name in `_class_id` for the documents of a root class
(`Settings.is_root`), such as `"Vehicle.Car"`. Name the same key and entities, and the documents
that Beanie wrote read as the subclass they name, and new ones are written alike:

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr


class Vehicle(bsonic.Model, collection="vehicles", type_attribute="_class_id"):
    wheels: Attr[int]


class Car(Vehicle, entity="Vehicle.Car"):
    doors: Attr[int]


class Bike(Vehicle, entity="Vehicle.Bike"):
    pass


await client.collection("vehicles").insert_one({"_class_id": "Vehicle.Car", "wheels": 4, "doors": 5})  # as stored
await Bike.create(client, wheels=2)
cars = await Car.find(client).all()
assert [(car.wheels, car.doors) for car in cars] == [(4, 5)]
assert len(await Vehicle.find(client).all()) == 2
```

### Links, `fetch_links` and cascades

Beanie stores a `Link` as a DBRef (`{"$ref": "owners", "$id": ...}`) and `fetch_links=True` joins it
with a `$lookup` on every query. In bsonic a field of `Ref[Owner]` is stored as the plain id:
the [DBRef upgrade](#references-that-loaded-themselves) reads documents that hold DBRefs, and the next
`save()` of each stores the id. `House.find(House.owner.name == "Ann", fetch_links=True)` becomes
`House.find(client).join(House.owner, Owner.name == "Ann")`, one `aggregate` that returns typed
houses with their owners loaded; `fetch_links=True` alone becomes `.fetch(House.owner)` (each
`house.owner.value` is the `Owner`, `None` for a deleted one), and
`bsonic.fetch_refs(houses, House.owner)` loads the owners of a list read before in one query. `WriteRules.WRITE` is a `save()` of each document, in
`client.transaction()` when they go together. `DeleteRules.DELETE_LINKS` (a delete of the house
deletes the owners it links to) runs the other way in bsonic: a [delete rule](modeling.md#delete-rules)
is declared on the field that refers, and applies when what it refers to is deleted, so the owner's
`House.owner = field(on_delete="cascade")` deletes the houses of a deleted owner, as
[From MongoEngine](#references-and-reverse_delete_rule) shows; deleting what a document links to
when the document goes is a `tx.delete()` of each in a transaction. A `Ref` built from an instance
that was never saved is refused when the document that holds it is written, so create the target
first.

### State management and revisions

`use_state_management = True` and `save_changes()` are what `save()` does for a read instance,
without a setting; `bsonic.version()` replaces `use_revision`:

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)
    revision: Attr[str] = bsonic.version()  # was Settings.use_revision = True


account = await Account.create(client, owner="Ada")
account.tags.append("vip")  # changed in place: tracked
assert bsonic.changed(account) == {"tags"}  # was account.get_changes()
await account.save()  # was save_changes(): sends {"$set": {"tags": [...]}} only
assert not bsonic.changed(account)

stale = await client.model(Account).get_or_raise(account.id)
account.owner = "Ada L."
await account.save()
stale.owner = "Someone else"
try:
    await stale.save()
except bsonic.VersionConflictError:  # was ReplaceError / RevisionIdWasChanged
    await stale.refresh()  # drops the local edit: was rollback()
assert stale.owner == "Ada L."
```

### What differs in stored data from Beanie

- Beanie stores `_class_id` as a string (`"Vehicle.Car"` above): the entity names read it as it is.
- Its `revision_id` is a UUID that `use_revision` checks. bsonic's `version()` is a string field of
  its own: a document without it reads fine and gets one with its first `save()`, and the old
  `revision_id` stays in the document as an undeclared key (`bsonic.undeclared(instance)`).
- Beanie's `Decimal`s are Decimal128 too, and its UUIDs binary subtype 4: both read as they are.
- Beanie writes `null` for `None` (`keep_nulls=True`, the default), which is what bsonic writes.

## From PyMongo and Motor

An application on PyMongo or Motor works with dicts. The same plan applies with these notes:

| PyMongo / Motor | bsonic |
| --- | --- |
| `AsyncIOMotorClient(uri)`, `db = client.app` | `bsonic.Client(uri)`; the database is the connection string's (`/app`) or `default_database=` |
| `await db.users.find_one({"_id": oid})` | `await User.get(client, oid)`, or `await client.collection("users").find_one({"_id": oid})` for dicts |
| `async for doc in db.users.find(filter)` | `async for user in User.find(client, ...)`; batches are read ahead |
| `db.users.find(filter, projection).sort("n", -1).limit(10)` | The same on `client.collection("users")` (dicts): a positional projection, and `sort()`, `skip()`, `limit()` before the first read |
| `await db.users.insert_one(doc)` | `await User.create(client, **values)` |
| `update_one(filter, {"$set": ...})` | `await user.save()` (what changed) or `update(...)` with actions |
| `bulk_write([...])` | `client.batch_writer()` (a `bulkWrite` on MongoDB 8.0 and later), `batch_create()` |
| `with_options(read_preference=...)` | `client.model(User).with_options(read_preference=...)` |
| `start_session()`, `start_transaction()` | `client.start_session()`, and `session.start_transaction()` awaited or as `async with` (as PyMongo's); `client.transaction()` and `client.run_transaction(fn)` retry |
| `DuplicateKeyError` (parse `.details` or the message) | `UniqueConstraintError` with `.field`, `.index`, `.value` |
| `ObjectId`, `Binary`, `Decimal128` | `bsonic.ObjectId`, `bsonic.Binary`, `Decimal` fields ([BSON types](../reference/bson-types.md)) |
| `uuidRepresentation` options | `UUID` fields are binary subtype 4; `bsonic.UUIDCodec(legacy="java")` for older data |
| Connection options in the URI | Read by bsonic's driver, in the same format; options of features the build lacks raise `ConfigurationError` ([Deployment](deployment.md#authentication)) |

Two things differ from PyMongo's habits: bsonic has **no blocking API** (every operation is awaited),
and **unacknowledged writes** (`w=0`) do not exist, so every write reports its outcome.

## Checking the move

The errors of a call site the move missed name what to write in bsonic: a field of the target read
through a reference (`order.customer.name`) says `ref.value.name` once fetched; a list field
compared with one element (`Article.labels == "featured"`) says `contains()`, and with a few
(`is_in([...])`) `contains_any()`; a dict given to `find()` says typed conditions or
`bsonic.raw_filter()`; other ODMs' spellings of conditions (`in_()`, `nin()`, `startswith()`,
`match()`) name bsonic's (`is_in()`, `not_in()`, `starts_with()`, `regex()`); and `bsonic.desc(path)`
says `path.desc()`.

- A sample of documents reads without `DocumentDecodeError`, and `client.collection(...)` shows the
  same stored shape as before for documents the new code wrote.
- Every raw filter and update that took a request's value is a typed condition or an action.
- Uniqueness the application checked by reading is a unique index.
- Every transaction opened around one write is gone, or has a reason in the table of
  [Constraints and concurrency](constraints-and-concurrency.md#when-a-transaction-is-needed).
- Indexes exist (`await client.verify_indexes(module=...)` passes, and `plan_indexes()` reports
  nothing to do): bsonic creates none by itself, so an unenforced `unique=True` shows up only
  there. The [production
  checklist](deployment.md#production-checklist) is done.
