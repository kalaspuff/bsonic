# Reading and writing models

A repository reads a model's documents into instances, finds them with typed queries, and writes
instances back. `client.model(User)` is the repository of `User` on that client; instances that a
repository read or wrote remember it, so they write themselves.

<!-- check -->
```python
from datetime import UTC, datetime

import bsonic
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(min_length=1)
    age: Attr[int | None] = field(default=None, ge=0)
    visits: Attr[int] = field(default=0, ge=0)
    tags: Attr[list[str]] = field(default_factory=list, max_length=20)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


client = bsonic.Client("mongodb://localhost:27017/app")  # the database of the models: app
users = client.model(User)  # the same repository on every call

ada = await User.create(client, email="ada@example.com", name="Ada")  # a new document only
ada.name = "Ada Lovelace"
await ada.save()  # {"$set": {"name": ...}}, if nobody wrote ada since it was read
await ada.increment(User.visits)  # atomic; ada holds the stored result
adults = await users.find(User.age >= 18).sort(User.name).limit(50).all()
```

## Repositories

| | |
| --- | --- |
| `client.model(User)` | The repository of `User` on the client, built on first use without I/O |
| `User.get(client, id)`, `User.get_or_raise(client, id)`, `User.find(client, ...)`, `User.find_one(client, ...)`, `User.create(client, **values)` | `client.model(User).get(id)`, `.get_or_raise(id)`, `.find(...)`, `.find_one(...)`, `.create(User(**values))` (the repository's `create()` takes an instance): the client comes first, so a field can be named `client`. Every other operation is the repository's, deletes by id included (`client.model(User).delete(id)`) |
| `instance.create(client)` | Inserts an instance built elsewhere and binds it |
| `client.model(User).with_options(read_preference=..., ...)` | The repository with other settings for its collection |
| `class UserRepository(bsonic.Repository[User])` | A repository of your own, for the queries of an aggregate: `UserRepository(client)`, or for every call of the model with `repository=` ([a repository of your own](#a-repository-of-your-own)) |
| `session.model(User)`, `User.get(session, id)` | The repository of `User` in a session, and in its transaction: a session goes wherever a client goes ([transactions of a function](transactions-and-sessions.md#transactions-of-a-function)) |
| `User.get(id)`, `User.get_or_raise(id)`, `User.find(...)`, `User.find_one(...)`, `User.aggregate()`, `User.create(**values)`, `instance.create()` | The same calls without the client: the current client, of the innermost `bsonic.use(client)` block, else `bsonic.set_default_client(client)` ([without passing the client](#without-passing-the-client)) |

A model's collection is in the database its class names (`database="..."`), else in the client's
default database: `Client(default_database="app")`, or the connection string's
(`mongodb://host/app`). `Client(collection_prefix="dev_")` puts a prefix before every
collection name, and `collection_names={"users": "users_v2"}` maps a name to another (which takes
no prefix), to keep environments that share a deployment apart. `client.collection("audit")` is a
collection of dicts under the same rules, for data without a model.

### A repository of your own

A subclass of `Repository` collects the queries of a model under domain names, and may change what
the standard ones do (a soft delete's `find()` leaves out deleted documents). Make one explicitly
(`UserRepository(client)`), or name it with the class keyword `repository=`, so that
`client.model(User)`, `session.model(User)` and the model's own calls (`User.find()`,
`User.get()`, `User.create()`, instances' `save()` and `update()`, `bsonic.use()`) build it instead
of `Repository`:

<!-- check -->
```python
from typing import cast


class ArticleRepository(bsonic.Repository["Article"]):  # a string: the model comes after
    def published(self) -> bsonic.Query["Article"]:
        return self.find(Article.published == True).sort(Article.title)  # noqa: E712


class Article(bsonic.Model, collection="articles", repository=ArticleRepository):
    title: Attr[str]
    published: Attr[bool] = field(default=False)


await Article.create(client, title="Hello", published=True)
await Article.create(client, title="Draft")
articles = cast("ArticleRepository", client.model(Article))  # an ArticleRepository at run time
published = await articles.published().all()
assert [article.title for article in published] == ["Hello"]
assert type(client.model(Article)) is ArticleRepository
```

- The class is checked when the model is created: `repository=` takes a subclass of
  `bsonic.Repository` (`TypeError` otherwise), and one that names its model (`Repository[Article]`)
  must name that model or a base of it. A repository written before its model names it as a string
  (`Repository["Article"]`), or is generic (`class AnyRepository[M: Base](bsonic.Repository[M])`),
  which suits an abstract base: `class Base(bsonic.Model, abstract=True, repository=AnyRepository)`.
- Subclasses of the model, polymorphic ones too, inherit it unless they give their own `repository=`;
  `client.model(Subclass)` builds it for the subclass. The client builds it as
  `ArticleRepository(client, Article)`, so a subclass that overrides `__init__` keeps that signature.
- Sessions and transactions use it: `session.model(Article)` builds it in the session, and the
  instances it reads or writes write through it. A transaction or a batch prepares its writes with
  the repository's internal steps, so an override of `create()`, `save()` or `delete()` runs for calls
  of the repository, not for `tx.create()` or `batch.save()`; the hooks and validators of the model
  run in all of them.
- Type checkers cannot know which class a keyword names: `client.model(Article)` is a
  `Repository[Article]` to them, so reach your own methods with `typing.cast("ArticleRepository",
  client.model(Article))` or `ArticleRepository(client, Article)`. The standard methods you override
  keep their types for every caller.

### Without passing the client

The client of `User.get`, `User.find`, `User.find_one`, `User.aggregate`, `User.create` and `instance.create` is
optional. A call without one uses the innermost `bsonic.use(client)` block of the current
context (a context variable: the block and the tasks created in it), else the process-wide
`bsonic.set_default_client(client)`; with neither, it raises `TypeError` before any I/O. A
client or a session passed explicitly always wins.

<!-- check -->
```python
with bsonic.use(client):
    bo = await User.create(email="bo@example.com", name="Bo")  # User, as User.create(client, ...)
    again = await User.get(bo.id)  # User | None
    named = await User.find(User.name == "Bo").all()  # list[User]
    scoped = bsonic.current_client()  # the client of the block, for transactions and batches
await bo.increment(User.visits)  # bound to the client that wrote it, outside the block too
```

- A first positional argument is the client when it is a `bsonic.Client` or a `bsonic.Session`:
  an id, a condition or a raw pipeline never is one. `User.get(user_id)` reads the id, and of
  two positional arguments the first is the client (`User.get(client, user_id)`).
- `None` is never "no client": `User.find(None, ...)` and `instance.create(None)` raise
  `TypeError`, and `bsonic.use(None)` is refused, so no block hides the process-wide default.
  `bsonic.set_default_client(None)` clears the default.
- `bsonic.use()` takes a client, not a session: pass the session to each call that runs in it.
- Instances read or written through the current client are bound to it, like any other, and
  instances that nothing read or wrote write through it ([instances write
  themselves](#instances-write-themselves)).
- Type checkers infer the same results in both forms, and check `User.create(**values)`'s
  values like the constructor's.

## Reads by id

<!-- check-setup
user_id = ada.id
id1, id2, id3 = ada.id, bsonic.ObjectId(), bsonic.ObjectId()


def done(user: User) -> bool:
    return True
-->
<!-- check -->
```python
user = await users.get(user_id)  # None when missing
user = await users.get_or_raise(user_id)  # DocumentNotFoundError (with .id) when missing
present = await users.exists(user_id)  # reads only the _id
await users.refresh(user)  # reads it again, in place, from the primary
many = await users.batch_get([id1, id2, id3])  # in the order given; missing ones left out
```

An id is checked by the id field's type, and sent as `{"_id": {"$eq": id}}`, whatever the field's
name (`sku: Attr[str] = bsonic.id_field()` makes `users.get("lamp")` read the document whose
`_id` is `"lamp"`; [The id](modeling.md#the-id)). `batch_get()` sends `$in` for every thousand ids. MongoDB compares `Decimal` ids as numbers, so
`batch_get([Decimal("1.5")])` returns the document stored as `Decimal("1.50")`, and so do
references to it (`fetch()`, `join()`, `fetch_refs()`). A sharded model takes the values of its shard key as keywords, so
that the read goes to one shard: `orders.get(order_id, customer_id=customer_id)`
([Shard keys](modeling.md#shard-keys)).

## Queries

`find(*conditions)` returns a `Query`: nothing is read until it is iterated or one of its reads is
awaited. Queries are immutable, so they can be kept and extended; each builder returns a new one.
`await users.find_one(*conditions)` (and `await User.find_one(client, *conditions)`) is the commonest
read in one call, `find(*conditions).first()`: the first document that meets the conditions, or
`None`, through the repository's `find()`, so a repository of your own that hides documents hides
them here too.

| Builder | |
| --- | --- |
| `filter(*conditions)` | More conditions, all of which must hold |
| `sort(*keys)` | The order (`User.name`, `User.age.desc()`), replacing any before it |
| `limit(n)`, `skip(n)` | At most `n` documents; skip the first `n` (the server walks them all: use pages). `limit(0)` is no documents, as the slice `[:0]` is |
| `batch_size(n)` | Documents per batch from the server |
| `prefetch(n)` | Batches read ahead while iterating (default 1; `0` reads each when it is needed). A session's repository reads no batch ahead: a session runs one operation at a time |
| `hint(index)`, `comment(text)`, `timeout(seconds)` | MongoDB's `hint` (an index declared on the model, `hint(User.by_email)`, or on a view's model one of its source's, its name or its keys), `comment` and `maxTimeMS` |
| `collation(mapping)`, `allow_disk_use()`, `read_preference(preference)` | Language-aware string comparison (as `bsonic.Index(..., collation=...)`), temporary files for a large sort, and which members serve the query ([below](#collations-disk-use-read-preferences-and-plans)) |
| `on_decode_error(policy)` | What to do with a document that does not fit the model ([below](#documents-that-do-not-fit)) |
| `page_size(n)`, `after(cursor)` | [Pages](#pages) |
| `only(*fields)`, `exclude(*fields)` | Partial instances: only these fields, or all but these ([below](#partial-and-shaped-reads)) |
| `read_only()` | Instances that keep no copy of their document, for reads that never save ([below](#partial-and-shaped-reads)) |
| `project(Class)`, `raw()` | The documents as instances of a smaller class, or as `bsonic.RawDocument`s: call them last ([below](#partial-and-shaped-reads)) |
| `fetch(*paths)` | The references at these paths loaded with the read: `house.owner.value` is the `Owner` ([below](#references-loaded-with-the-read)) |
| `join(path, *conditions)` | Only the documents whose references at `path` point to a document that meets the conditions, those references loaded, in one `aggregate` ([Queries](queries.md#through-a-reference)) |

| Read | Returns |
| --- | --- |
| `async for user in query` | Each instance, batch by batch |
| `await query.first()` | The first instance in the query's order, or `None` |
| `await query.one()` | The only instance; `DocumentNotFoundError` for none, `ValueError` for several |
| `await query.all()` | A list of every instance |
| `await query.count()` | How many documents match (`countDocuments`: exact; `skip` and `limit` apply) |
| `await query.exists()` | Whether any document matches (after those `skip()` passes over, as `count()` counts) |
| `await query.distinct(User.city)` | The distinct values of a field among the documents that match ([below](#distinct-values-and-ids)) |
| `await query.ids()` | The ids of the documents the query finds, in its order ([below](#distinct-values-and-ids)) |
| `await query.explain(verbosity)` | The server's plan of the query, a `bsonic.QueryPlan` or `bsonic.ExecutionPlan` ([below](#collations-disk-use-read-preferences-and-plans)) |
| `await query.page()` | A `Page` ([below](#pages)) |
| `async for page in query.pages()` | Each `Page` in order, from one cursor ([below](#pages)) |
| `await users.estimated_count()` | The collection's document count from its metadata: fast, not exact |

Iteration keeps the next batch in flight while the application works through the current one, so
its round trip overlaps with decoding and with the loop's own work. Memory stays bounded at the
batch being read and those read ahead. A loop that stops early leaves its server cursor to be
closed when the iterator is freed; to close it at a known point, use a block:

<!-- check -->
```python
async with users.find(User.age >= 18).cursor() as cursor:
    async for user in cursor:
        if done(user):
            break  # the server cursor is closed as the block ends
```

A read that is cancelled (`task.cancel()`, `asyncio.timeout()`) loses nothing: the cursor stays
open, the batch on its way goes to the next read, and the next operation in the query's session
waits for it. `first()`, `one()`, `all()` and `page()` close their cursors, and so does `pages()` when its loop ends.

### Distinct values and ids

<!-- check-setup
await User.create(client, email="cy@example.com", name="Cy", age=31, tags=["ops", "vip"])
-->
<!-- check -->
```python
names = await users.find(User.age >= 18).distinct(User.name)  # list[str]
tags = await users.find().distinct(User.tags)  # a list[str] field gives its elements: list[str]
ages = await users.find().distinct(User.age)  # list[int | None]: a stored null is a value
ids = await users.find(User.age >= 18).sort(User.name).ids(User.id)  # the ids, typed by the id's path
none = await users.find(User.age >= 18).limit(0).all()  # []: nothing is sent
```

`distinct()` is MongoDB's `distinct`: an array gives its elements, a document without the field
gives nothing, and values MongoDB compares as equal count once (`1` and `1.0`), in MongoDB's
order of comparison. Each value is decoded with the field's type, as reads of instances decode
it, and one that does not fit raises `DocumentDecodeError`; an `F()` path's values come as
stored. It reads with the query's session, read preference, read concern, timeout and comment,
and with its hint on MongoDB 7.1 and later (7.0's `distinct` takes none, so the read goes
without). It refuses `skip()` and `limit()` (`ValueError`), which MongoDB's `distinct` cannot
apply; the order does not matter to it. The reply is one document, so the values must fit in
16 MiB: for more, group them in an [aggregation](aggregation.md).

`ids()` reads the `_id` of each document the query finds, and nothing else, with its order, skip,
limit and hint; the ids are decoded with the type of the model's id field, whatever its name. Type
checkers know the id only by the name `id`, which may be an ordinary field of a model whose id is
another one, so `ids()` is a `list[Any]`; `ids(Model.<id field>)` (`bsonic.attr(...)` on a pydantic
model) is typed by the id's field, and refuses a path that is not the id with `TypeError`.

`limit(0)` is no documents, as the Python slice `[:0]` is: `all()`, `ids()` and `distinct()` return
`[]`, `first()` returns `None`, `count()` returns 0, `exists()` returns `False`, `one()` raises
`DocumentNotFoundError`, and nothing is sent. MongoDB reads a limit of 0 as no limit, so bsonic
never sends one.

### Collations, disk use, read preferences and plans

A model can declare an index with a collation (`bsonic.Index("name", collation={...})`), and a
query uses it when it has the same one: `collation()` gives the query the language-aware string
comparison of MongoDB's `collation` option, for its filter and its order. `allow_disk_use()` lets
a large sort write temporary files, `read_preference()` chooses the members that serve this
query (`repo.with_options(read_preference=...)` does it for every query of a repository), and
`explain()` shows the plan the server chooses, so that a hinted or collated query can be checked
to read through its index.

<!-- check: alone, types -->
```python
import bsonic
from bsonic import Attr


class Contact(bsonic.Model, collection="contacts"):
    name: Attr[str]

    by_name_folded = bsonic.Index("name", collation={"locale": "en", "strength": 2}, name="name_folded")


FOLDED = {"locale": "en", "strength": 2}  # case-insensitive, accent-sensitive: the index's collation
folded = Contact.find(client, Contact.name == "ada").collation(FOLDED)
matches = await folded.all()  # Ada, ADA and ada
ordered = await Contact.find(client).sort(Contact.name).collation(FOLDED).page_size(20).page()
report = await Contact.find(client).sort(Contact.name).allow_disk_use().read_preference("secondaryPreferred").all()

plan = await folded.explain()  # QueryPlan: a typed dict of the server's reply
plan["queryPlanner"]["winningPlan"]  # {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", "indexName": "name_folded", ...}}
stats = await folded.explain("executionStats")  # runs the query: nReturned, totalDocsExamined, ...
stats["executionStats"]["totalDocsExamined"]
```

The collation is `bsonic.Index`'s: a mapping with a `locale`. It applies to every read of the
query (iteration, `first()`, `count()`, `exists()`, `distinct()`, `ids()`, `page()` and
`pages()`, and the projected and raw reads) and goes with `update()` and `delete()`; the cursor of
a page is of the collation its query had, and `after()` refuses one of another. The server uses
an index for a filter or a sort only when the query's collation is the index's (the default one,
the simple collation, for an index without a collation), whatever `hint()` says about which
index to try. The in-memory MongoDB compares strings byte by byte only: it refuses a collation
other than `{"locale": "simple"}` by name (`UnsupportedFeatureError`, [ADR
0025](../adr/0025-in-memory-collations.md)).

`allow_disk_use()` applies where a read sorts documents: iteration, `all()`, `ids()`, pages and
`explain()`. `first()` and `exists()` sort at most one document, and counts and distinct values
sort none; `update()` and `delete()` refuse it, and `read_preference()` too (writes go to the
primary). `read_preference()` applies to every read, except in a transaction, which reads from
the primary.

`explain(verbosity="queryPlanner")` explains what the query sends (its filter, order, skip,
limit, projection, hint, collation and disk use) with MongoDB's `explain` command: the default
verbosity plans without running the query, `"executionStats"` and `"allPlansExecution"` run it and
report what it did. It returns the server's reply as a `bsonic.QueryPlan` (a `TypedDict`; a
`bsonic.ExecutionPlan`, which has `executionStats` for certain, for the verbosities that run the
query): its `queryPlanner`, `executionStats`, `serverInfo` and `command` are dicts whose stages are
the server's own and change with its release. It runs on the primary whatever the read preference, as
`Database.command()` does, and the in-memory MongoDB refuses it by name; a `limit(0)` query
refuses it, since it reads nothing. `Collection.explain()` does the same for a dict-level
`find()`.

### Partial and shaped reads

A read that needs a few fields of large documents reads only those, and decodes only those.

<!-- check -->
```python
class UserCard(bsonic.Document):  # or a pydantic BaseModel
    name: Attr[str]
    email: Attr[str]


cards = await users.find(User.age >= 18).only(User.name, User.email).all()  # partial User instances
lean = await users.find().exclude(User.tags).all()  # every field but tags
summaries = await users.find(User.age >= 18).project(UserCard).all()  # list[UserCard]
async for user in users.find().read_only():  # instances that keep no copy of their document
    print(user.name)
async for document in users.find().only(User.email).raw():  # bsonic.RawDocument
    print(document["email"])
```

- **`only()` and `exclude()`** read partial instances of the model. They always read the id, the
  version, the shard key and the type attribute of a polymorphic model, so `save()` still checks
  the version and targets one shard, and documents keep their class; `exclude()` refuses those
  (`ValueError`). They take top-level fields: for part of an embedded document, read the field
  that holds it, or project into a smaller class. A later call replaces an earlier one.
- A field that was not read raises `bsonic.FieldNotLoadedError`, an `AttributeError` that names
  it. A field that was read and that the document lacks (a `None` that `store_none=False` left
  out, a document written before the field existed) reads as its default, as in a whole read. `save()` writes only the changes to the fields it read (and to fields you assign); the
  others stay as stored. `put()`, `create()` and `copy()` refuse a partial instance, in batches
  and transactions too, since they would store the document without the fields not read;
  `refresh()` and `update()` make it whole. Model validators that read a field not read do not
  judge it, and `after_load` hooks run as for any read, so a hook that reads a field not read
  raises. Pydantic models refuse `only()` and `exclude()`, since pydantic validates whole
  instances: project into a smaller class instead.
- **`read_only()`** instances keep no copy of their document's bytes, which `save()` compares
  with, so reads of many documents allocate less. `save()` and `update()` (`increment()` and the
  other instance updates too) refuse them with `ValueError`; `delete()` (checking the version
  read), `refresh()` and writes by id (`users.update(user.id, ...)`) work, and so does `put()`,
  except for a model with `immutable=True` fields, which `put()` cannot check without the bytes.
  It goes with `only()` and `exclude()`.
- **`project(Class)`** reads only the fields of a smaller `bsonic.Document` or pydantic
  `BaseModel` and returns its instances, unbound: the typed way to shape API responses. Its
  fields take the names the model stores (`field(stored_name="_id")` for the id, or
  `bsonic.StoredName("_id")` on a pydantic field), and a required field the model does not store is refused with `TypeError`.
  A field is decoded by the type of the class that reads it, so a `datetime` that the model stores
  as epoch milliseconds takes the same codec in the smaller class (`field(codec=bsonic.EpochMillisCodec())`,
  `Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())]`): `project()` refuses a plain
  `datetime` there with `TypeError`, since the stored number would fail to read.
  Documents decode as instances of the model do, with `on_decode_error()`. It returns a
  `ProjectedQuery` with `first()`, `one()`, `all()`, `page()`, `pages()` and iteration, so build the
  query first.
- **`raw()`** returns `bsonic.RawDocument`s: read-only mappings over the BSON bytes, decoded one
  value at a time on access, as stored (stored names, undeclared keys). `document.decode()` is a
  dict, and `bytes(document)` the BSON, ready to pass on. `only()` and `exclude()` apply;
  `on_decode_error()` does not.
- A page reads the fields of its sort too, whole, since its cursor takes their values from the
  last document. A class given to `project()` that is `undeclared="forbid"` must declare them,
  and `_id`, for `page()`.

Groups, lookups and other pipelines are aggregations: `users.aggregate()`
([Aggregations of models](aggregation.md)).

### References loaded with the read

A [reference](modeling.md#references-between-models) stores an id and never reads by itself. A
query that should return its documents with what their references point to says which with
`fetch()`, and each reference's `value` is then the document, without another `await`:

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Owner(bsonic.Model, collection="owners"):
    name: Attr[str]


class Tag(bsonic.Model, collection="tags"):
    label: Attr[str]


class Address(bsonic.Document):
    street: Attr[str]
    landlord: Attr[bsonic.Ref[Owner] | None] = field(default=None)


class House(bsonic.Model, collection="houses"):
    city: Attr[str]
    owner: Attr[bsonic.Ref[Owner]]
    tags: Attr[list[bsonic.Ref[Tag]]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)


ann = await Owner.create(client, name="Ann")
garden = await Tag.create(client, label="garden")
await House.create(client, city="Oslo", owner=bsonic.Ref(ann), tags=[bsonic.Ref(garden)])

houses = await House.find(client, House.city == "Oslo").fetch(House.owner, House.tags).all()
for house in houses:
    owner = house.owner.value  # Owner | None: None when the owner was deleted
    labels = [tag.value.label for tag in house.tags if tag.value is not None]
first = await House.find(client).sort(House.city).fetch(House.owner, House.address.landlord).first()
```

A path of `through=` goes on through the documents a path loads, one more read per model and
level, and the values stay typed by their fields:

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Region(bsonic.Model, collection="regions"):
    name: Attr[str]


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]
    region: Attr[bsonic.Ref[Region] | None] = field(default=None)


class Order(bsonic.Model, collection="orders"):
    number: Attr[int]
    customer: Attr[bsonic.Ref[Customer]]


north = await Region.create(client, name="North")
ada = await Customer.create(client, name="Ada", region=bsonic.Ref(north))
await Order.create(client, number=1, customer=bsonic.Ref(ada))

with bsonic.collect() as calls:
    orders = await Order.find(client).fetch(Order.customer, through=(Customer.region,)).all()
assert [record.command for record in calls.records] == ["find", "find", "find"]  # orders, customers, regions
customer = orders[0].customer.value  # Customer | None
region = customer.region.value if customer is not None and customer.region is not None else None  # Region | None
assert region is not None and region.name == "North"
```

A path is a field of references (one, optional, or a list, tuple or set of them), or one inside
embedded documents and lists of them (`House.address.landlord`, `Post.comments.author`). Type
checkers see the instances as the query's model, and `house.owner.value` as `Owner | None`, so no
`cast()` is needed.

- **How it reads.** After each batch of documents, the query reads what their references point to
  with one `batch_get()` for each model (a `$in` of the ids, as `bsonic.fetch_refs()` does), so
  `all()` of 100 houses with two fields of references to `Owner` and one to `Tag` sends three
  `find`s. `first()` and `one()` read the document and its references with one `aggregate`
  (a `$lookup` for each path), which saves a round trip; when the server refuses that result for
  holding more than the 16 MiB of a document (`BSONObjectTooLarge`: a list of many large targets),
  they read again as `all()` does, the document, then its targets. In a transaction, which such a
  refusal would abort, they read that way from the start. Instances that point to the same
  document share one instance of it; a polymorphic target is read as the subclass its document
  is, and a reference to a subclass (`Ref[Dog]`) finds only that subclass's documents.
- **Everything else stays.** Order, `skip()`, `limit()`, pages and their cursors, `only()` and
  `exclude()` (they must read the field that holds the references), `read_only()`, read
  preference, `on_decode_error()` and iteration batch by batch work as without `fetch()`, and
  the references are read through the query's session or client. `count()`, `ids()` and
  `distinct()` ignore it, and `update()`, `delete()`, `project()` and `raw()` refuse it.
- **Where the targets are.** A target in another database is read there. A target whose
  `repository=` class leaves documents out of its `find()` (soft deletes) is read through it, so
  such a document loads as `None`; these paths are read with `find`s after the read, also in
  `first()`, `one()` and a query with `join()`, which look up the others with their `aggregate`.
- **References of references.** `through=` goes on through what the paths load, level by level:
  `Order.find(client).fetch(Order.customer, through=(Customer.region,))` reads the orders, then
  their customers, then the customers' regions, one `find` per model and level (the first level
  of `first()` and `one()` in their `aggregate`, the next ones after it; never a `$lookup`). A
  path of `through=` is read in every document of its model that a level loads, so
  `through=(Customer.region, Region.country)` is a third level; a path of a model that no level
  loads, and paths that lead back to a model before them (`Region.parent`, which would read level
  after level without end), are refused when `fetch()` is called. `bsonic.fetch_refs(orders,
  Order.customer, through=(Customer.region,))` does the same for instances read before.
- **Every reference, at every level.** `bsonic.ref_paths(Order)` lists the paths of references of
  the model (`refs.paths`: its fields of references, and those of the documents it embeds, unions of them included) and,
  level by level, of the models they refer to (`refs.through`), leaving out the paths that
  `fetch()` would refuse as leading back to a model before them: `Order.find(client).fetch(*refs.paths,
  through=refs.through)` loads every reference the documents lead to, as an ODM that loaded
  references with each read did (`depth=` limits the levels). It reads more than a read usually
  uses: it is a step of a [port](moving-from-another-odm.md#references-that-loaded-themselves),
  while each read moves to a `fetch()` of the paths it reads through.
- **Filtering by the referenced document** is `join()`: `House.find(client).join(House.owner,
  Owner.name == "Ann")` finds the houses whose owner is named Ann, and loads their owners, in one
  `aggregate` ([Queries](queries.md#through-a-reference)). `join(House.owner)` without conditions
  loads the owners in that `aggregate` too.

`fetch()` or `join()`? Measured on the `--profile dist` wheel against a local MongoDB 9.0
([ADR 0042](../adr/0042-references-loaded-with-the-read.md)), the two take the same time for one
document and about the same for 100; for 10,000, `fetch()` took 45 ms against 48 ms when each house
had an owner of its own, and 20 ms against 39 ms when 100 owners had 100 houses each (the `$lookup`
sends an owner with each of its houses), while `join()` used less client CPU (24 ms against 35 ms,
and 16 against 17). Use `fetch()` to load, and `join()` when conditions on the referenced document
choose the documents. A reference read without either still fetches when asked, `await
house.owner.fetch()`, and `bsonic.fetch_refs(houses, House.owner)` loads the references of
instances read before.

## Pages

Pages for API clients follow keyset cursors: the next page starts after the last document of the
page before, so documents written meanwhile are neither skipped nor repeated.

<!-- check -->
```python
recent = users.find(User.age >= 18).sort(User.created_at.desc()).page_size(50)
page = await recent.page()
page.items  # up to 50 users (a Page iterates them too)
page.cursor  # opaque text for the next page; None on the last page (page.has_more: False)
next_page = await recent.after(page.cursor).page()
```

A job that works through a result page by page, and keeps each page's cursor to resume from after a
restart, reads them with `pages()` instead of the loop of `after(cursor).page()`:

<!-- check -->
```python
async for page in recent.pages():
    for user in page:
        ...
    page.cursor  # None on the last page; query.after(cursor).pages() starts from a stored one
```

- `pages()` gives the pages and cursors of that loop, but reads them from one server cursor, in
  batches of a page with the next batch read ahead as iteration does (`prefetch()`; a session's
  repository reads none). It refuses what `page()` refuses, `skip()` and the sort fields pages
  cannot follow, when it is called (before any request), and does not refuse `limit()`: that is
  the number of documents in all, it cuts the last page, and that page's cursor continues after
  its last item (`None` when no document follows). A query that finds nothing has one empty page.
  Leaving the loop early closes the server cursor when Python finishes the generator (the next
  iteration of the event loop after a `break`); `contextlib.aclosing(recent.pages())` closes it at once.
- Unlike iteration, `pages()` does not survive a failed read: one that is cancelled (a timeout
  around `anext(pages)`) or fails, such as a `CommandError` with code 43 (CursorNotFound) after a page took longer to process
  than the server keeps an idle cursor (10 minutes by default), ends the generator, and its next step
  raises `StopAsyncIteration`, which is not the end of the result. A job that must survive that keeps
  the cursor of each page it finished and starts again with `recent.after(cursor).pages()`; the loop
  of `after(cursor).page()` holds no cursor between pages.
- bsonic adds `_id` to the sort, in the direction of the last key, so the order is total.
- The cursor holds the sort values of the page's last document, as BSON, and a fingerprint of the
  order. `after()` refuses a cursor of another order, one that bsonic did not write, or one whose
  values the sort fields cannot hold (`bsonic.InvalidCursorError`, a `ValueError`; the read raises it for one too deep for
  the filter the query sends, so catch it around both), and uses the values only as operands of
  `$gt`, `$lt` and `$eq`: a cursor from an API client can move the page, never change the filter.
- `page()` refuses `skip()` and `limit()` (`ValueError`), which would apply to every page;
  `page_size()` sets how many documents a page has, and other reads of the query ignore it.
- The range follows MongoDB's sort order, in which null and a missing key come before every
  other value: a descending page that ends on a value continues with the nulls after it.
- Cursors are not signed, and show the sort values of the last document. `page()` refuses, with
  `TypeError` before any request, a sort on a field declared `secret=True` (or on embedded
  documents that hold one), on one whose values
  may fall in several of MongoDB's type brackets (`str | int`, `Any`; numbers of all kinds are one)
  or be arrays, which no range condition orders as MongoDB sorts them, and on untyped paths
  (`bsonic.F()`). Iteration, `first()` and `all()` sort
  on such fields as MongoDB does.

## Documents that do not fit

Decoding is exact ([Modeling](modeling.md#changing-shapes)): a document whose value does not fit
its field raises `DocumentDecodeError`, and so does one that fails validation in a model that
validates its reads (`validate_reads=True`, or a [pydantic model](pydantic.md#reads-exact-or-validated)
with validators). `@bsonic.upgrade` methods get a chance first. What a query
does with the documents they cannot fix is its `on_decode_error`, or the model's class keyword
(`class User(bsonic.Model, collection="users", on_decode_error="skip")`):

| Policy | |
| --- | --- |
| `"raise"` (the default) | `DocumentDecodeError`, naming the fields and the collection; the document's id is in `.id`, and in the message only when it is an `ObjectId` (other ids may be data, and messages end up in logs) |
| `"skip"` | Leaves it out and emits `document.skipped`, which names the model, the collection and the fields (never the id or the values) |
| a function | Receives the error and returns an instance in its place, or `None` to leave it out |

The reads of a query follow the policy, and so does `batch_get()`: iteration, `all()`, `page()`, `pages()`,
`first()`, which returns the first instance that `all()` would (with `"skip"`, the first document
that fits), and `one()`, which counts the instances the policy keeps. The calls that read one
document by its id or by a write ignore it and always raise: `get()` and `refresh()`, deletes
(once the document is deleted), and the writes that return a document, `update()`,
`find_one_and_update()` and `get_or_create()` (once the write is applied). A document read through an upgrade keeps its stored bytes, so `save()` writes what the
upgrade changed: a job that saves each document migrates a collection.

A string that is not valid UTF-8, which another writer's driver may have stored, is a document that does
not fit like any other: the read fails for that document only (`DocumentDecodeError`, naming the
field, as `tags[1]` or `labels['k']`, never the bytes), `"skip"` and a function cover it, and reads
that do not decode the document (`raw()`, `count()`, updates and deletes by id or filter) work on it.
Repair it with a write by id that sets the field again (`update()` with `set()`).
Reads that return dicts (`Collection.find()`) raise `InvalidResponseError` for it.

## Writes of one document

| Call | MongoDB | Refused with |
| --- | --- | --- |
| `create(user)` | `insertOne` | `DocumentAlreadyExistsError` when a document has the id, `UniqueConstraintError` for another unique index |
| `put(user)` | `replaceOne` with `upsert`, by id; a loaded instance writes back its undeclared keys and keeps its `created_at` | `UniqueConstraintError` |
| `save(user)`, new instance | `create()`: a new instance never overwrites a document | as `create()` |
| `save(user)`, loaded instance | `updateOne` of what changed, filtered on the id and the version read | `DocumentNotFoundError` (gone), `VersionConflictError` (written by another writer since) |
| `update(user or id, *actions)` | `findOneAndUpdate`, returning the document after the update | `DocumentNotFoundError`, `VersionConflictError`, `ValidationError` (a guard, or a rule across fields) |
| `delete(user or id)` | `findOneAndDelete`, returning the deleted document, or `None` when it was gone (`returning=False`: `deleteOne`, returning whether it deleted it); with the [delete rules](modeling.md#delete-rules) of references to the model, in one transaction with their writes | `VersionConflictError`, `ReferencedError` (a reference's `on_delete="deny"`) |

Every write of a model raises `UniqueConstraintError` when a unique index refuses a value
([Unique fields](#unique-fields)). `save()`, `update()` and `delete()` take `condition=`, a condition the document must meet; when
it does not hold, the write raises `ConditionalCheckFailedError`, with the stored document in
`.document`. When a write's filter matches nothing, one read by id tells which error to raise:
the extra read happens only on failure.

A delete of a model that fields of references declare [delete rules](modeling.md#delete-rules) for
(`field(on_delete="cascade")`, ...) applies them in one transaction with it: the session's, when
it runs in one, else its own, which a standalone server refuses (`UnsupportedTopologyError`).
`delete(..., rules=False)` deletes without them, and `atomic=False` applies them without a
transaction. `max_cascade=` bounds how many documents the cascades of one delete delete (10,000 by
default, `None` for no bound): a delete whose cascades would delete more raises `ReferencedError`
and deletes nothing. A model that no rule refers to deletes with its one command. A model with
fields that [own GridFS files](modeling.md#files-that-documents-own) (`field(owns_files=...)`)
deletes the files of the documents a delete deletes once it is applied, without a transaction of
its own when no other rule applies; `rules=False` leaves them.

`delete(..., returning=False)` sends `deleteOne` rather than `findOneAndDelete`, for a caller that
only wants the document gone: no document comes back to decode, and it returns `True`, or `False`
when the document was gone already. The rest is `delete()`'s: the filter holds the version an
instance was read with and `condition=` (a refusal raises as without it), the `before_delete` and
`after_delete` hooks run with the instance, and the delete rules apply. Only the `after_load`
hooks of the document a delete returns have none to run on, and a delete by id of a sharded model
needs no shard key on MongoDB 7.0, as `deleteOne` by `_id` does not.

<!-- check -->
```python
leaving = await users.create(User(email="leaving@example.com", name="Leaving"))
assert await users.delete(leaving.id, returning=False)  # deleteOne: True, it deleted the document
assert not await leaving.delete(returning=False)  # False: it was gone already
```

`create()`, `put()` and `save()` run the `before_save` hooks and the model validators, set
`created_at` (on creation), `updated_at` and a new `version`, and bind the instance. The times come
from the client's clock, truncated to the millisecond as BSON stores them.

**Saves send a diff.** `save()` compares the instance's encoding with the encoding of its state
as read, and sends `$set` and `$unset` of what differs: paths into embedded documents and dicts
(`address.city`), arrays whole. What decoding normalizes, such as a missing key read as its
default, never looks like a change, and other writers' changes to other fields are not
overwritten. Keys the model does not declare are left alone; a field read under one of its
`read_names=` is written under its stored name, and the old key removed. When nothing changed,
nothing is sent. A field declared `immutable=True` cannot change once stored: `save()` and `put()`
of a changed one raise `ValueError`.

## Updates

<!-- check-setup
user = await User.create(client, email="grace@example.com", name="Grace")
user_id = user.id
-->
<!-- check -->
```python
await users.update(user, User.visits.increment(), User.tags.append(["vip"]))  # user is refreshed
user = await users.update(user_id, User.name.set("Bob"))  # by id: the stored result
await users.update(user, User.visits.increment(), condition=User.visits < 100)
await users.update_many(User.visits > User.age, User.tags.append(["regular"]))  # compares two fields: $expr
await users.update(user_id, User.visits.increment(), returning=False)  # updateOne: no document back
await user.refresh()  # user still had the version before that update: refresh() it before writing it
await users.update(user, User.visits.increment())
```

An update can also be a pipeline in MongoDB's own language, or of values that MongoDB computes
from the document ([Computed updates](queries.md#computed-updates)):

<!-- check -->
```python
await users.update(user, bsonic.raw_pipeline([{"$set": {"name": {"$toUpper": "$name"}}}]))
```

- `update()` reads nothing first and returns the document as stored after the write, so the
  instance holds the result even when other writers changed the document meanwhile. Since that
  would discard unsaved assignments, `update()` of an instance with unsaved changes raises
  `ValueError` naming the fields, before any I/O: `save()` them first, or `refresh()`.
- The filter is the id, the version an instance was read with, `condition=` and the guards of the
  actions ([Queries and updates](queries.md#update-actions)): a guard that fails raises
  `ValidationError` for its field, and changes nothing.
- An update of an instance whose actions all set or remove fields runs the model's rules across
  fields (`@bsonic.validator`, pydantic's model validators) first, on the instance with those
  values applied, as `save()` would: a rule that refuses raises `ValidationError`, and nothing is
  sent. With `upsert=True`, the `set_on_insert()` values are checked too, as the insert would store
  them (even when the document exists and the server would ignore them), since bsonic cannot tell
  which it will do. Other updates (increments and the other actions, pipelines, updates by id) cannot run them,
  since only the server knows what they store ([Rules across
  fields](constraints-and-concurrency.md#conditions-as-business-rules)). When the document such an
  update returns does not fit the model, its `DocumentDecodeError` says that the update was
  applied.
- Every update sets `updated_at` and a new `version`; `update(user)` with no action does only that,
  which checks that the version is still the one read.
- `returning=False` sends `updateOne`, which costs the server less than `findOneAndUpdate`, and
  returns `None`; an instance is left as it was (its `after_update` hooks run), with the version it
  was read with, so `refresh()` it before writing it again: on a versioned model, its next
  `save()` of a change, `update()` or `delete()` raises `VersionConflictError`.

**Upserts** (`upsert=True`) create the document when none has the id. It must be complete: fields
that the actions leave alone get their defaults (or, for an instance, its values) through
`$setOnInsert`, as do `created_at` and the type attribute of a polymorphic model. A required field
without a default must be set by an action (`User.email.set_on_insert(email)`), and an action that
changes part of a field (`address.city`, but not a key of a dict field) is refused, since an insert
would create the field with that part only; both raise `ValueError` before any I/O. MongoDB makes
the inserted document of the filter's equalities, so an equality on part of a field
(`User.address.city == ...`, or `User.tags.contains(...)`, which MongoDB would store as the whole
array) is refused in the same way, unless an action sets the field whole. MongoDB refuses `$expr`
in the query of an upsert, so a condition that compares fields (`Order.shipped_at > Order.paid_at`,
[Comparing fields](queries.md#comparing-fields)) raises `TypeError` there, before any I/O; so does
it in the filter of `update_many(upsert=True)` and `find_one_and_update(upsert=True)`.

## Unique fields

A write that a unique index of the model's collection refuses raises `UniqueConstraintError`
([Indexes](modeling.md#indexes)). It names the model's fields and the index, and keeps the value
out of the message, in `.value`:

<!-- check-setup
from bsonic import Attr, field


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]


members = client.model(Member)
await client.ensure_indexes(Member)
await members.create(Member(email="taken@example.com", org_id=bsonic.ObjectId(), number=1))
email = "taken@example.com"
org = bsonic.ObjectId()
-->
<!-- check: alone -->
```python
try:
    await members.create(Member(email=email, org_id=org, number=7))
except bsonic.UniqueConstraintError as error:
    error.field  # "email" (None for a compound index; .fields has every field)
    error.index  # "email_1"
    error.value  # the email (a dict by field for a compound index)
```

bsonic knows the fields of the indexes it named; for an index it adopted under another name, it
takes them from the key pattern the server reports. The error is a `ConditionalCheckFailedError`
and keeps the server's code (11000). `create()` of an id that is taken stays
`DocumentAlreadyExistsError`.

`get_or_create(filter, **values)` returns the document that meets the filter, or creates it from
the filter's equalities, `values` and the defaults, in one `findOneAndUpdate` with `upsert`:

<!-- check-setup
from bsonic import Attr, field


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]


members = client.model(Member)
await client.ensure_indexes(Member)
email = "new@example.com"
org = bsonic.ObjectId()
-->
<!-- check: alone -->
```python
member, created = await members.get_or_create(Member.email == email, org_id=org, number=7)
```

Callers that race create one document only when a unique index covers exactly the filter's fields:
the index refuses the second insert, and the losing call reads the winner's document instead.
So the filter must be equality on the fields of a unique index of the model (or on its id), or
`get_or_create()` raises `TypeError` before any request. The index holds only the documents with a
value, so a filter that compares a field with `None`, or a unique list field with `[]`, raises
`ValueError`: look such a document up with `find_one()` and `create()` it where a race cannot
happen. Like other upserts, it runs no hooks and
no model validators, and the values are checked as `set_on_insert()` checks them (except that a `None` for a field that leaves
`None` out of documents, `store_none=False`, leaves the key out of the new document).

## Unknown outcomes and cancelled writes

A write of an instance that raised `WriteOutcomeUnknownError`, or whose call was cancelled after it
may have been sent, may have been applied ([Errors and
retries](errors-and-retries.md#writes-whose-outcome-is-unknown)). The instance keeps its state from
before the call (its `after_*` hooks did not run) and remembers the write: the id it wrote and, on a
versioned model, the version token it set. Its next write (`create()`, `put()`, `save()`, `update()`
or `delete()`, of the repository or of the instance) first reads the document by id, from the
primary, and settles it:

| The unresolved write | Applied when the document read | Called again, it |
| --- | --- | --- |
| `create()` | has the version it set, or (no version) is the document it sent | returns without writing |
| `save()` or `put()` of a versioned model | has the version it set | `save()` writes what changed since, if anything |
| `update()` of a versioned model | has the version it set | returns the document read, without writing, when its actions are the same |
| `delete()` | is gone | returns `None` (`returning=False`: `True`, the earlier attempt deleted it) |

A write that was applied leaves the instance as it would have (bound, with its automatic fields, or
with the document an update returned), and its `after_*` hooks run then, once. A delete sent with
`atomic=False` writes its [delete rules](modeling.md#delete-rules) after the delete, so one whose
answer was lost wrote none: found applied, it writes them then, before its `after_delete` hooks (a
delete in a transaction wrote them with it, and one with `rules=False` writes none). A rule that
fails then raises with a note that the document was deleted and its rules were not all applied.
`refresh()` of such an instance forgets the delete without writing them: `delete()` it instead. Fields changed on the
instance since an update that was applied stay changed, for the call to write; when the update
changed one of them too, the call raises `ValueError` rather than lose either value, and
`refresh()` makes the instance what is stored. A write that was not applied (no document for a
create, the version read for a save, an update or a delete) is sent again by the call, as are
`put()` and `save()` without a condition of a model without a version, which write the same values a
second time. What a read cannot tell raises `WriteOutcomeUnknownError` again, until `refresh()`
reads the document and forgets the write (also when the document is gone):

- an `update()`, or a `save()` with a condition, of a model without a version, while its document
  exists: an increment or a push cannot be told apart from another writer's;
- an `update()` of an instance that was not read, whose version it did not check;
- a `create()` whose id has another document (another writer's, or this one changed since).

A write that must apply once needs a version (`bsonic.version()`). The read waits first for a
cancelled write that bsonic is still finishing in the background (as `refresh()` does), so that it
shows what that write did. A request whose answer was lost may still reach the server after the
read: the call's own write then matches nothing or meets its own id, and the call settles it again
and goes on from there. The
`WriteOutcomeUnknownError` raised again carries the document as stored in `.document` (an instance
of the model, not bound; `None` on the error of the write itself, which read nothing), to see
whether the write shows.

A write of a batch whose outcome is unknown (in `BatchWriteError.failed`) is remembered in the same
way, and [batches](#batches) settle their instances' earlier writes before they send their own,
with one read of each such instance, made together: the batch's write that an earlier attempt
applied is not sent again (it counts in the result by its kind, and in
`BatchWriteResult.found_applied`), and one whose earlier write a read cannot tell is not sent: it
fails in `BatchWriteError.failed` with `WriteOutcomeUnknownError`.

<!-- check -->
```python
try:
    await user.save()
except bsonic.WriteOutcomeUnknownError:
    await user.save()  # reads the document: applied, or sent again
```

## Writes by filter

<!-- check-setup
class Order(bsonic.Model, collection="orders"):
    status: Attr[str]
    placed_at: Attr[datetime]


orders = client.model(Order)
-->
<!-- check -->
```python
order = await orders.find_one_and_update(
    Order.status == "placed", Order.status.set("packing"), sort=Order.placed_at
)  # claims the oldest placed order atomically (return_document="before" for the old one)
gone = await orders.find_one_and_delete(Order.status == "cancelled", sort=Order.placed_at)
updated = await users.update_many(User.age < 18, User.visits.set(0))  # .matched_count, .modified_count
removed = await users.delete_many(User.visits == 0)  # how many
visit = await users.update_many(
    User.email == "ada@example.com", User.name.set_on_insert("Ada"), User.visits.increment(), upsert=True
)  # inserts one document when none matches: visit.upserted_id
```

A query writes the documents it finds too: `Query.update(*actions)` and `Query.delete()` are
`update_many()` and `delete_many()` with the query's filter, and return what they return.

<!-- check -->
```python
archived = await users.find(User.visits == 0).update(User.age.set(None))  # an UpdateResult
removed = await users.find(User.visits == 0, User.age == None).delete()  # how many
```

A query that has a `sort()`, `skip()`, `limit()`, a projection (`only()`, `exclude()`) or another
setting of a read is refused with `ValueError`, before anything is sent: an `updateMany` or
`deleteMany` follows none of them, and bsonic does not ignore them silently (read the ids with
`ids()` to write some of the documents, and write by id). A query without a condition is refused
too, since it would write every document: say so with the repository's
`update_many(bsonic.raw_filter({}), ...)`, or `find(bsonic.raw_filter({})).delete()`. `hint()` and
`comment()` go with the write, and the query of a polymorphic subclass writes its own entities
only ([below](#polymorphic-models)).

With `upsert=True`, `update_many()` inserts one document when none matches, as `update(id, ...,
upsert=True)` does: the filter's equalities, the actions and the defaults of the other fields
(`$setOnInsert`) make it, and a required field that nothing gives is refused, as are a filter or
an action that would make only part of a field (`ValueError`). So is an action that a guard
checks in the filter (a bound of an increment, the room of an `append()` under `max_length=`,
the dict that holds a key it sets, `User.labels["de"]`, an action that reads a field with
`read_names=`, whose document may hold it under an old key) unless the filter's equalities hold the fields of a unique index, which refuses the second
document that the upsert would insert beside one the guard skips (an equality with `None`, or
`[]`, holds no field of the unique index of an optional or list field, which leaves such
documents out)
([guards](queries.md#update-actions)). A guard that MongoDB evaluates with `$expr` (the room of a dict
with `max_length=` for a key, `User.labels["de"].set(1)`) is refused in every upsert, by id too, as
MongoDB refuses `$expr` in an upsert's filter: create the document first and update it without
`upsert=True`. What the actions give a new document is checked as the
field's value: an increment's amount (`increment(1)` of a field with `ge=3` would insert 1), the
elements that `append()` or `add_to_set()` add (`min_length=` counts them), the keys that
actions on a dict's keys give a new dict (`min_length=` and `max_length=` count them), and a required field
that only `pull()`, `discard()` or a pop names, which the insert would leave out (every read of it
would fail). `upserted_id` of the result holds its id. A transaction registers the same writes by
filter ([Transactions](transactions-and-sessions.md)).

They run no instance hooks. `find_one_and_update()` returns the document after the update unless
`return_document="before"`, while a collection's `find_one_and_update()` returns it before by
default, as MongoDB does
([Reading and writing](reading-and-writing.md#updating-replacing-and-deleting)). The guards of
their actions join the filter: a document whose field an action would take out of its bounds is not
matched. `delete_many()` needs a condition; `bsonic.raw_filter({})` deletes every document of the
model. `delete_many()`, `find(...).delete()` and `find_one_and_delete()` apply the [delete
rules](modeling.md#delete-rules) of references to the model as `delete()` does: a delete by filter
reads the ids of what it deletes first, in the same transaction (`rules=False`, `atomic=False` and
`max_cascade=` as there; `max_cascade` counts what the cascades of every document it deletes
delete together). `update_many()` and `delete_many()` are not retryable writes. They settle nothing: a write
by filter whose outcome is unknown raises `WriteOutcomeUnknownError`, and reading the documents is
up to the caller.

## Batches

<!-- check-setup
class Account(bsonic.Model, collection="accounts"):
    balance: Attr[int] = field(default=0)


class Cart(bsonic.Model, collection="carts"):
    items: Attr[list[str]] = field(default_factory=list)


order = Order(status="placed", placed_at=datetime.now(UTC))
account = await Account.create(client, balance=100)
amount = 10
cart = await Cart.create(client)
old_cart = await Cart.create(client)
new_users = [User(email="n1@example.com", name="N1"), User(email="n2@example.com", name="N2")]
users_to_write = [User(email="w1@example.com", name="W1")]
other_id = (await User.create(client, email="o@example.com", name="O")).id
-->
<!-- check -->
```python
result = await users.batch_create(new_users)  # one call: result.created
await users.batch_put(users_to_write)  # each created, or replaced by id: .created, .replaced
await users.batch_delete([user, other_id])  # by instance or by id: .deleted

async with client.batch_writer() as batch:  # writes of any models, sent as the block ends
    batch.create(order)
    batch.update(account, Account.balance.decrement(amount))
    batch.save(cart)  # what changed, if anything
    batch.delete(old_cart)
```

Each write of a batch is the write of one document that the repository's method of the same name
makes: the same hooks, model validators, automatic fields, filters (the id, the shard key, the
version read, `condition=`, the guards of the actions) and errors, and each instance written is
bound. The batch goes to MongoDB in one call (a batch writer that writes to several databases
makes one for each, so that [middleware](observability.md#middleware) sees the database of every
write). On MongoDB 8.0 and later that is one `bulkWrite` command across collections, which reports
each write's outcome, in a command for every 100,000 writes or 48 MB (the server's limits). Before 8.0, the inserts into each collection go as
`insert_many` commands, and every other write as a request of its own, up to 16 at a time: the `update` and
`delete` commands report totals for all their writes, which cannot say which conditional write
matched nothing ([ADR 0017](../adr/0017-batch-writes.md)). A batch of inserts alone
(`batch_create()`) goes as one `insert_many` per collection on every version, which reports each
refused document too, for a quarter of the client's CPU.

- **Unordered by default.** MongoDB may apply the writes in any order, and goes on after one fails.
  With `ordered=True` (`client.batch_writer(ordered=True)`, `users.batch_create(..., ordered=True)`)
  it applies them in order and stops at the first that fails, a write that matched nothing too (a
  stale version, a condition that does not hold). MongoDB itself goes on after those, so in an
  ordered batch each write that may match nothing (a `save()`, an `update()` without `upsert=True`,
  a `delete()` that checks a version or a condition) ends a request, and the next request goes only
  if that write did not fail: a round trip each. A batch writes each instance once: an instance
  queued twice raises `ValueError`.
- **Not atomic.** A write that fails leaves the others written. `BatchWriteError` lists each failed
  write with the error its method raises (`.failed`, in the batch's order: `UniqueConstraintError`,
  `VersionConflictError`, `DocumentNotFoundError`, ...), the writes an ordered batch did not send
  (`.unsent`, safe to send again), and what was written (`.result`). The writes that succeeded
  bound their instances and ran their `after_*` hooks. Writes that must all happen or none belong
  in a transaction: `async with client.transaction() as tx:` takes the same writes
  ([transactions of models](transactions-and-sessions.md#transactions-of-models)).
- **`batch.update()` leaves the instance as it was.** The repository's `update()` and a
  transaction's `tx.update()` read the document back and refresh the instance in place; a batch
  cannot (a `bulkWrite` returns no documents), so it works as `update(returning=False)` does: the
  instance keeps the values and the version it was read with. A later `save()` or `update()` of it
  then fails with `VersionConflictError` (the "other writer" is the batch) when the model has a
  version, and otherwise writes from stale values. `refresh()` the instances a batch updated before
  writing them again, or read them anew. (`batch.save()`, `batch.create()` and `batch.put()` send
  the instance's own values, and leave it up to date.)
- **Prepared before anything is sent.** The hooks before the writes, the model validators and the
  encodings run in the batch's order as it is sent; one that raises stops the batch with its error,
  which notes the write's place in the batch, and nothing is sent.
- **Unknown outcomes.** A write whose request was sent and lost its answer (a broken connection
  after the driver's retry, or the client's `timeout`) fails with `WriteOutcomeUnknownError`: it
  may have been applied, and bsonic does not send it again. Its instance remembers it, and the
  instance's next write of its own settles it ([above](#unknown-outcomes-and-cancelled-writes)). A
  batch that is cancelled while it is sent finishes the requests it sent in the background, and
  an `operation.cancelled` event counts what its writes did (`applied`, `refused`, `unknown`,
  `unsent`); the requests not sent yet are never sent, a batch writer does not queue its writes
  again, and their instances remember the writes that may have been sent, as after a cancelled
  write of one document. Before it sends anything, a batch settles its instances' earlier writes
  whose outcome is unknown, as their next write of their own would
  ([above](#unknown-outcomes-and-cancelled-writes)): one read of each, made together. A write found
  applied is not sent again when the batch's write is the same (`create()`, `delete()`, `update()`
  with the same actions), and counts by its kind and in `BatchWriteResult.found_applied`; a write
  whose earlier one a read cannot tell (an `update()` of a model without a version) is not sent,
  and fails with `WriteOutcomeUnknownError` (an ordered batch stops there). When a later write
  cannot be prepared, nothing is sent, but the writes found applied are done: a batch writer
  counts them in its result, and the exception of `batch_create()`, `batch_put()` or
  `batch_delete()` names them in a note.
- **Delete rules.** A batch cannot apply the [delete rules](modeling.md#delete-rules) of references
  (its writes each have their own outcome): `batch_delete()` and `batch.delete()` of a model that
  rules apply to raise `ValueError` before anything is sent. Delete such documents with `delete()`
  or in a transaction, or say `rules=False` to delete them without the rules.
- **Answered is settled.** [Middleware](observability.md#middleware) that raises after the server
  answered does not make the writes look unsent: they are settled from the answer (bound, hooks
  run, counted in the result), a batch writer does not queue them again, and the exception is raised
  then. An ordered batch sends nothing after that request; the writes it did not send are in
  `BatchWriteError.unsent`, whose cause is the middleware's exception.
- **Updates** send `updateOne`, as `update(returning=False)` does: the instance is left as it was
  (`refresh()` it before writing it again, or a versioned write raises `VersionConflictError`). A
  delete of a document that is gone already is no error, and counts as no delete.
- **Write concern.** `batch_create()`, `batch_put()` and `batch_delete()` use the write concern of
  the repository's collection (`users.with_options(write_concern=...)`); a batch writer, whose
  writes span collections, the client's or its own (`client.batch_writer(write_concern=...)`).
  Writes applied without the acknowledgement it asks for are bound and counted, and
  `BatchWriteError.write_concern_error` says so.

A batch writer sends its writes when the `async with` block ends, or at `await batch.flush()`,
which returns a `BatchWriteResult` (`.created`, `.replaced`, `.updated`, `.deleted`, and
`.found_applied`, the writes of those that an earlier attempt had applied); `batch.result`
adds up its flushes. A block that raises sends nothing: the writes stay queued (`len(batch)`) for
`flush()`. So do the writes of a flush that found no server, or whose writes could not be prepared
(but the one that raised). The writer writes each instance through the repository that last read
or wrote it, or `client.model()` of its class.

## Instances write themselves

<!-- check-setup
user_id = (await User.create(client, email="robert@example.com", name="Rob")).id
-->
<!-- check -->
```python
user = await users.get_or_raise(user_id)
user.name = "Robert"
await user.save()  # users.save(user)
await user.increment(User.visits)  # users.update(user, User.visits.increment())
await user.add(User.tags, "admin")  # an element of a set, an element of a list, or to a number
await user.update(User.tags.pull("old"))
await user.refresh()
await user.delete()  # no longer loaded afterwards: save() would create it again
user.is_loaded  # whether a repository read or wrote it
```

Instances that no repository read or wrote (new ones, `from_document()`, `copy()`, unpickled
ones, the model results of an aggregation) are not bound: their methods go through
`client.model(User)` of the current client (a `bsonic.use(client)` block, else
`bsonic.set_default_client(client)`), exactly as `client.model(User).save(user)` and the others
would, which binds them: `save()` creates, `delete()` deletes by id, `refresh()` reads by id.
Without a current client they raise `RuntimeError` before any I/O, naming the call to use.
An instance that a session's repository read or wrote writes itself in that session (and its
transaction) until the session ends, and through the client's repository of its model afterwards.

Each write of an instance takes a client or a session first, as the classmethods do:
`await user.save(session)`, `await user.put(session)`, `await user.update(session, User.visits.increment())`,
`await user.delete(session)` and `await user.refresh(session)` go through `session.model(User)`,
in the session and its transaction, and bind the instance to it, exactly as
`session.model(User).save(user)` does. That is how an instance read before a transaction is
written in it: without the session, its write runs outside the transaction, with no error.
`None` in its place is no client, so that a function can pass along a session it may not have
(`session: bsonic.Session | None`), and `update()` raises `TypeError` before any I/O for anything
among its actions that is not one, such as a session given after them. A
model's own `delete()`, `save()` or `refresh()` that overrides the instance method keeps the client
first, passes it on, and adds its own keywords after the `*`:
`async def delete(self, client=None, /, *, soft=False, **options)`; an override of `update()` takes
it as the first of its positional arguments (`async def update(self, *args, **options)`).

## Hooks

Methods marked `@bsonic.before_save`, `after_save`, `before_update`, `after_update`,
`before_delete` and `after_delete` (sync or async) run around the writes of instances: a `before_*`
hook that raises aborts the write (no hook after it runs), and an `after_*` one raises after it: the
write is applied, the `after_*` hooks after it still run (the client's too), and the first error is
raised with a note that says so. Writes by filter and by id run
no instance hooks, nor do the documents that a [delete rule](modeling.md#delete-rules) deletes or
changes (a cascade deletes them by filter), and [`without_hooks()`](#writes-without-hooks) skips them in writes of instances. `@bsonic.after_load` methods (sync) run on every instance built or refilled from
a stored document: those that reads and queries return, an instance that `refresh()` or `update()`
refilled, and the documents that deletes and writes by filter return. [Hooks of the
client](#hooks-of-the-client) run at the same points, after the model's, for one model or for every
model.

The decorators stack: a method marked with several runs for each event they name, so one method
can invalidate a cache after every write:

<!-- check -->
```python
class Plan(bsonic.Model, collection="plans"):
    name: Attr[str]
    price: Attr[int]

    @bsonic.after_save
    @bsonic.after_update
    @bsonic.after_delete
    async def evict(self) -> None:
        print(f"evict plan {self.id}")  # or: await cache.delete(f"plan:{self.id}")


plan = await Plan.create(client, name="Basic", price=10)  # evict() runs
await plan.update(Plan.price.set(12))  # and again
await plan.delete()  # and again
```

### What changed

`bsonic.changed(instance)` is the set of fields (by attribute name) that `save()` would write
now: for an instance read from MongoDB, those whose values differ from what it read, [stored
properties](modeling.md#stored-properties) included when their value changed; for a new
instance, which `save()` creates, every field it holds. The fields bsonic sets on every write
(`created_at`, `updated_at`, `version`) are left out, so an empty set means that `save()` sends
nothing. It is the diff `save()` sends, for native and pydantic models alike. A pydantic model that
pydantic validates on reads compares with the document as stored, so the values its validators
changed on the read (a normalized email, a derived flag, a default filled in for a document stored
before the field existed) are changes, which `save()` writes
([pydantic](pydantic.md#reads-exact-or-validated)). What each hook sees:

| Hook | `bsonic.changed(self)` |
| --- | --- |
| `before_save` | What the write will send, with the changes of the hooks that ran before |
| `after_save` | What the write sent (every field it holds, after a `create()` or `put()`); outside the hooks, the instance matches its document, and the set is empty |
| `before_update`, `after_update` | Empty: `update()` refuses an instance with unsaved changes, and fills it with the stored document (but what a validated read's validators changed, which `update()` lets through: its result is validated again) |
| `after_load` | Empty: the instance is as read (but what a validated read's validators changed) |
| `before_delete`, `after_delete` | The unsaved changes, which the delete drops |

<!-- check -->
```python
class Member(bsonic.Model, collection="members"):
    email: Attr[str]
    verified: Attr[bool] = field(default=False)

    @bsonic.before_save
    def reverify(self) -> None:
        if "email" in bsonic.changed(self) and self.is_loaded:
            self.verified = False  # a new address is not verified yet

    @bsonic.after_save
    def report(self) -> None:
        print(f"saved {sorted(bsonic.changed(self))}")


member = await Member.create(client, email="ada@example.com", verified=True)  # saved ['email', 'id', 'verified']
member.email = "ada@example.org"
assert bsonic.changed(member) == {"email"}
await member.save()  # saved ['email', 'verified']
assert not member.verified
assert bsonic.changed(member) == frozenset()
```

An instance read with `read_only()` keeps nothing to compare with: `changed()` raises
`ValueError`, as `save()` does. A partial instance (`only()`, `exclude()`) leaves out the stored
properties that read a field it lacks, which `save()` refuses to write.

`@bsonic.validator` and `@bsonic.upgrade` stack with no other decorator, and `@bsonic.after_load`
marks only synchronous methods: a class that breaks either rule raises `TypeError` when it is
created.

### Hooks of the client

Auditing, cache eviction, outbox writes and metrics per model are concerns of the application rather
than of each model. `client.hook(point, Model)` registers a hook of the client for a model and its
subclasses (or for a mixin: the models that inherit it), and `client.hook(point)` one for every model, without touching the model classes. The
points are those of the decorators (`before_save`, `after_save`, `before_update`, `after_update`,
`before_delete`, `after_delete`, `after_load`), and a hook is a function of the instance and a
`bsonic.HookContext`, sync or async (`after_load` hooks are sync):

<!-- check -->
```python
audit_log: list[str] = []


@client.hook("after_save", User)
async def audit(user: User, context: bsonic.HookContext) -> None:
    audit_log.append(f"{context.operation} {user.email}")  # or: await audit_store.record(...)


@client.hook("before_save")  # every model
def tag(instance: object, context: bsonic.HookContext) -> None:
    print(f"{context.operation} a {context.model.__name__}")


grace = await users.create(User(email="grace@example.com", name="Grace"))  # create a User, then audit() runs
grace.name = "Grace Hopper"
await grace.save()
assert audit_log[-2:] == ["create grace@example.com", "save grace@example.com"]
```

They run where the model's own hooks run, after them: around the writes of instances (`create`,
`put`, `save`, `update`, `delete`, the `batch_*` methods, [batch writers](#batches) and
[transactions](transactions-and-sessions.md)), and on every instance a read builds or refills
(`after_load`). Writes by id or filter run none, nor do the documents that a delete rule deletes or
changes unless the rule says `hooks=True`: an audit log sees `await doc.delete()` and `docs.delete(doc)`,
never `docs.delete(doc_id)`, so the code that deletes reads the instance first
(`await (await docs.get_or_raise(doc_id)).delete()`). A rule with
[`hooks=True`](modeling.md#hooks-of-the-documents-a-rule-reaches) runs the hooks of the documents
it reaches, at the cost of reading them whole. (The GridFS files the documents of a
cascade name need no hook: [`owns_files=`](modeling.md#files-that-documents-own) deletes them.) A `before_*` hook that raises aborts the write
(in a batch or a transaction, before anything is sent), and an `after_*` one raises after the
other `after_*` hooks ran, the model's and the client's. Hooks
of one point run in the order they were registered. Every repository of the client runs them,
`client.model()`, `session.model()`, the repositories `with_options()` makes, and models' own
methods under `bsonic.use(client)`, and no other client does. Given the hook as its third argument,
`client.hook()` registers it and returns a function that removes it, as `client.on()` and
`client.use()` do:

<!-- check -->
```python
evicted: list[object] = []
remove = client.hook("after_delete", None, lambda instance, context: evicted.append(instance.id), name="evict")
await users.delete(grace)
remove()  # later deletes evict nothing
assert evicted == [grace.id]
```

| `HookContext` | |
| --- | --- |
| `operation` | What the write does: `"create"` (also a `save()` of a new instance, which creates it), `"put"`, `"save"`, `"update"` or `"delete"`, the same in a batch or a transaction; `"load"` for `after_load` |
| `model` | The model of the repository that runs it: `type(instance)` is the instance's own class, a subclass for a [polymorphic model](#polymorphic-models); for `after_load` on an aggregation's results `into()` another model, that model |
| `client` | The client |
| `session` | The session of a repository from `session.model(User)`, so that the hook writes in the same session and its transaction; `None` outside one, and for batch writers and `client.transaction()` blocks, whose hooks run before and after their writes are sent: their `after_*` hooks run after the commit, outside the transaction, so a hook's own write there is a write of its own (see below) |

An outbox is a hook that writes in the session of the write, so that the event and the document
it tells of commit or abort together:

<!-- check -->
```python
class Event(bsonic.Model, collection="outbox"):
    kind: Attr[str]
    user: Attr[bsonic.ObjectId]


@client.hook("after_save", User)
async def outbox(user: User, context: bsonic.HookContext) -> None:
    events = (context.session or context.client).model(Event)  # in session.run_transaction(), if any
    await events.create(Event(kind=context.operation, user=user.id))


async def sign_up(session: bsonic.Session) -> None:
    await session.model(User).create(User(email="linus@example.com", name="Linus"))


async with client.start_session() as session:
    await session.run_transaction(sign_up)  # the user and its event, or neither
```

The writes of a [`client.transaction()`](transactions-and-sessions.md) block and of a batch writer
give their hooks no session: their `after_*` hooks run once the transaction committed (or the
batch was written), outside it, so the event of such a write is a write of its own, which a
cancelled task, a failure or a crash between the two loses, and an error the hook raises comes
after the write was applied. To keep the event in the transaction there, register it in the block
(`tx.create(Event(...))`) and skip the hook for that write (`with tx.without_hooks("outbox"):`), or
write through `session.run_transaction()` as above.

A hook's class may be a mixin rather than a model: `client.hook(point, Auditable)` runs for every
model that inherits `Auditable`, as `issubclass()` says, also on the instances that the repository of
a polymorphic base reads or writes when the base itself does not inherit it. The mixin may be a
plain class, or a `bsonic.Document` whose fields the models inherit. Embedded documents and the
classes a projection reads into run no hook of the client, even when they inherit it:

<!-- check -->
```python
class Auditable(bsonic.Document):
    """A mixin of fields: the models that inherit it store who changed them last."""

    changed_by: Attr[str | None] = bsonic.field(default=None)


class Invoice(bsonic.Model, Auditable, collection="invoices"):
    total: Attr[int]


@client.hook("before_save", Auditable)
def stamp(instance: Auditable, context: bsonic.HookContext) -> None:
    instance.changed_by = "billing-service"


invoice = await client.model(Invoice).create(Invoice(total=120))
stored = await client.model(Invoice).get_or_raise(invoice.id)
assert stored.changed_by == "billing-service"
```

[`without_hooks()`](#writes-without-hooks) skips the client's hooks with the model's: by the
function's name, or the `name=` given to `client.hook()`.

### Writes without hooks

A backfill, an import or a repair writes instances that must not send emails, bump counters or
evict caches. `repository.without_hooks()` is a repository whose writes of instances skip the
`before_*` and `after_*` hooks, the model's and the [client's](#hooks-of-the-client) (`create`,
`put`, `save`, `update`, `delete` and the `batch_*` methods), and `without_hooks("evict", ...)`
skips only the hooks it names: hook methods, and hooks of the client by their function's name or
their `name=`:

<!-- check -->
```python
plans = client.model(Plan)
imported = await plans.without_hooks().create(Plan(name="Imported", price=5))  # evict() does not run
imported.price = 6
await plans.without_hooks().save(imported)
await plans.without_hooks("evict").update(imported, Plan.price.increment(1))  # skips only evict
await plans.without_hooks().batch_delete([imported])
```

Only hooks are skipped. Validators, automatic fields (`created_at`, `updated_at`, `version`),
version and unique checks, the rules across the fields of an `update()` and every error apply as
for any write, so a skipped hook never lets an invalid document through. `after_load` hooks still
run on what the repository reads, since they are no write hooks. A name that is no
`before_*` or `after_*` hook of the model (or of one of its subclasses), nor of a hook of the client
that runs for them, raises `ValueError`, so a misspelt name does not silently skip nothing. Calling `without_hooks()` on its result adds names
up (and no names skips every hook).

Instances that a repository reads or writes are bound to it, so the repository you got
`without_hooks()` from decides what their own `save()` and `delete()` skip: those of
`quiet.find()` skip the same hooks, and `client.model(Plan)` still runs every hook. A
[batch writer](#batches) and a [transaction](transactions-and-sessions.md) write instances of many
models, so they take the choice per block, for the writes queued in it:

<!-- check -->
```python
quiet_plan = Plan(name="Quiet", price=1)
loud_plan = Plan(name="Loud", price=2)
async with client.batch_writer() as batch:
    with batch.without_hooks():  # or batch.without_hooks("evict")
        batch.create(quiet_plan)
    batch.create(loud_plan)  # evict() runs for this one
```

`tx.without_hooks()` does the same for the writes registered in a transaction, and blocks nest
and add up. The method is on the repository because the repository runs the writes: writes by id
or filter run no instance hooks to begin with.

## Polymorphic models

The repository of the class that declares the collection reads every document as the class its
type attribute names. The repository of a subclass sees only the documents of its entity and of
its subclasses' entities: its queries, reads and writes by id add
`{"_type": {"$in": [those entities]}}` (or the model's `type_attribute`), so
`client.model(Dog).get(cat_id)` is `None`, and an upsert writes the type attribute.
`estimated_count()` counts the whole collection, and `put()` replaces the document with the
instance's id whatever its entity.
