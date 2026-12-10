# Aggregations of models

A model's aggregation is a pipeline built with the typed paths that queries take
([Queries and updates](queries.md)): stages that match, sort, group, unwind and look up
documents, accumulators that sum and collect them, and a result model that bsonic's Rust core
decodes the results into. Raw stages cover what the builder does not.

<!-- check-setup
await User.create(client, name="Ada", age=36, address=Address(city="London"))
await User.create(client, name="Alan", address=Address(city="London"))
await User.create(client, name="Grace", age=85)  # no address: grouped under None
-->
<!-- check -->
```python
import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    name: Attr[str]
    active: Attr[bool] = field(default=True)
    age: Attr[int | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)


class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")  # None: the users without an address
    users: Attr[int]
    average_age: Attr[float | None]


top = await (
    User.aggregate(client)                      # or client.model(User).aggregate()
    .match(User.active == True)
    .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
    .into(CityStats)
    .sort(CityStats.users.desc())
    .limit(10)
    .all()
)  # list[CityStats]
```

<!-- check-setup
from decimal import Decimal

users = client.model(User)
body = {"name": "Ada"}
aggregation = (
    User.aggregate(client)
    .match(User.name == "Ada")
    .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
    .into(CityStats)
)
-->
That sends:

<!-- check -->
```python
[
    {"$match": {"active": {"$eq": True}}},
    {"$group": {"_id": "$address.city", "users": {"$sum": 1}, "average_age": {"$avg": "$age"}}},
    {"$sort": {"users": -1}},
    {"$limit": 10},
]
```

An aggregation is immutable: each method returns a new one, so a partial pipeline can be kept
and extended. Nothing is sent until it is read. `to_pipeline()` shows the stages as they are
sent, and `repr()` names them: `<bsonic.Aggregation User: $match, $group, $sort, $limit →
CityStats>`.

## Stages

| Method | MongoDB stage | Results after it |
| --- | --- | --- |
| `match(User.age >= 18, ...)` | `$match` (conditions as queries compile them) | unchanged |
| `sort(User.age.desc(), User.name)` | `$sort` | unchanged |
| `skip(n)`, `limit(n)` | `$skip`, `$limit` | unchanged |
| `group(by, **accumulators)` | `$group` | dicts |
| `project(Model, **fields)` | `$project` | `Model` |
| `unwind(User.tags, preserve_empty=False, include_index=None)` | `$unwind` | dicts |
| `lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")` | `$lookup` (equality) | dicts |
| `lookup(Book.author, into="author")` | `$lookup` of the documents references point to | dicts |
| `stage(bsonic.raw_pipeline([...]))` | the stages as given | dicts |
| `into(Model)` | none: declares the documents | `Model` |

`User.aggregate(client, bsonic.raw_pipeline([...]))` starts with raw stages.

## Paths at each stage

Paths name the fields of the documents at the stage they are used in, and bsonic refuses a path
that does not, before anything is sent:

- At first, the documents are the model's: `User.age`, `User.address.city`.
- After `group()`, the documents are the groups. `into(Model)` declares them, and its paths name
  their fields from then on; until then, `bsonic.F("users")` names a field.
- `project(Model)` and `into(Model)` make the documents `Model`'s.
- After `lookup(Order, ..., into="orders")`, `Order`'s paths name the documents it added:
  `Order.total > 100` compiles to `{"orders.total": {"$gt": 100}}`. A model looked up twice is
  ambiguous; name its fields with `bsonic.F("orders.total")`.
- After `unwind(User.tags)`, `User.tags` names one element of the array. Its type is still the
  array's, so compare it with `contains()` (`User.tags.contains("vip")`), and the elements of an
  array of documents with their paths (`Order.lines.sku == "x"`): `User.tags == "vip"` raises
  `ValidationError` (`expected list[str], got str`).

`match()` and `sort()` take paths through arrays as queries do: `Order.lines.sku == "x"` matches
an order with any such line. `group()`, `project()` and `unwind()` put paths in expressions,
which read a path through an array as the list of its elements' values, so that
`bsonic.sum(Order.lines.qty)` would sum no number. bsonic refuses such a path there until the
array is unwound: `unwind(Order.lines)`, and `unwind(bsonic.F("orders"))` for the list of
documents a lookup added.

<!-- check-setup
from bsonic import Attr


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int]


class Order(bsonic.Model, collection="orders"):
    lines: Attr[list[Line]]


orders = client.model(Order)
-->
<!-- check: alone -->
```python
orders.aggregate().unwind(Order.lines).group(Order.lines.sku, items=bsonic.sum(Order.lines.qty))
# [{"$unwind": {"path": "$lines"}}, {"$group": {"_id": "$lines.sku", "items": {"$sum": "$lines.qty"}}}]
```

<!-- check: raises TypeError -->
```python
users.aggregate().group(User.address.city, users=bsonic.count()).sort(User.name)
# TypeError: User.name: after group(), the documents are the groups, not User documents: declare
# them with into(Model) and use its paths (into(CityStats).sort(CityStats.users)), or bsonic.F("name")
```

`stage()` cannot know what its raw stages change: paths of the documents before them still
compile.

## Groups and accumulators

`group(by, **accumulators)` makes one document per value of `by`, its `_id`, with a field for
each accumulator. A result model names the `_id` with `field(stored_name="_id")`.

<!-- check -->
```python
users.aggregate().group(User.address.city, users=bsonic.count())              # _id: the city
users.aggregate().group({"city": User.address.city, "active": User.active})   # _id: {"city": ..., "active": ...}
users.aggregate().group(None, users=bsonic.count())                           # one group, _id: None
```

| Accumulator | MongoDB | Its value |
| --- | --- | --- |
| `bsonic.count()` | `{"$sum": 1}` | `int` |
| `bsonic.sum(User.visits)` | `$sum` | the field's number type, or `timedelta`; `0` for no numbers |
| `bsonic.avg(User.age)` | `$avg` | `float \| None` (`Decimal \| None` of `Decimal` fields); `None` for no numbers |
| `bsonic.min(User.age)`, `bsonic.max(...)` | `$min`, `$max` | the field's type, or `None` |
| `bsonic.first(User.name)`, `bsonic.last(...)` | `$first`, `$last` | the field's type, or `None` |
| `bsonic.first(User)`, `bsonic.last(User)` | `$first`/`$last` of `$$ROOT` | the whole document |
| `bsonic.push(User.age)`, `bsonic.push(User)` | `$push` | a list of the values or documents |
| `bsonic.add_to_set(User.age)` | `$addToSet` | the distinct values (a list, or a set field) |

`bsonic.sum`, `bsonic.min` and `bsonic.max` are accumulators: they are left out of
`from bsonic import *`, which keeps Python's builtins. Each takes a path or an expression
([Computed values](#computed-values)). `sum()` and `avg()` take paths of numbers
(and `sum()` of `timedelta`s, stored as milliseconds), and type checkers refuse others. `first`
and `last` follow the order of the documents, so sort them first. `add_to_set()` of an array
field adds each whole array, as `push()` does: unwind it first to collect its elements.

`bsonic.push(Order)` after a lookup into `orders` and `unwind(bsonic.F("orders"))` collects
the documents the lookup added.

## Result models

`into(Model)` decodes each result with the model's plan, as reads of the model do, straight
from the server's batches. `Model` is a `bsonic.Document`, a `bsonic.Model` or a pydantic model
(`BaseModel` or `bsonic.PydanticModel`). After `group()` or `project()`, bsonic knows the fields
of the documents, and checks before sending that they fill every required field of the model,
and that each accumulator fills a field that can hold its values:

<!-- check: raises TypeError -->
```python
users.aggregate().group(User.address.city, users=bsonic.avg(User.age)).into(CityStats)
# TypeError: into(CityStats): CityStats.users is int, which cannot hold the value of
# bsonic.avg(User.age): declare it as float
```

A group's `_id` is `None` for the documents whose path to it holds `None` or nothing (a field
that is `None` or missing, a dict without the key, an array that `unwind(preserve_empty=True)`
kept empty): the users without an address group under `None` when grouped by
`User.address.city`, and `group(None)` makes one group whose `_id` is `None`. A field that takes
such an `_id` must hold `None`:

<!-- check: raises TypeError -->
```python
class City(bsonic.Document):
    name: Attr[str] = field(stored_name="_id")


users.aggregate().group(User.address.city).into(City)
# TypeError: into(City): City.name is str, which cannot hold None, and the _id of group() is None
# for the documents where User.address is None or missing: declare it as str | None
```

`project()` checks the paths it is given the same way: a path that can be `None` needs a field
that holds `None`, and a path through an optional field (missing where that field is `None`) a
field that holds `None` or has a default.

`project(Model, **fields)` keeps the fields of `Model` (each by its stored name, and the names
it reads), and decodes into it. A keyword gives a field a value: a path of the documents, or a
constant that the field checks and that is sent as a `$literal`:

<!-- check -->
```python
class UserCard(bsonic.Document):
    name: Attr[str]
    city: Attr[str | None]
    kind: Attr[str]


cards = await users.aggregate().project(UserCard, city=bsonic.F("address.city"), kind="user").all()
# {"$project": {"_id": 0, "name": 1, "city": "$address.city", "kind": {"$literal": "user"}}}
```

Results are not stored documents: a `bsonic.Model` result is not bound to a repository, and
`save()` on it raises `RuntimeError` when no client is current. With one (`bsonic.use()` or
`bsonic.set_default_client()`, [ADR 0026](../adr/0026-a-default-client-for-model-calls.md)) it
does what the repository does with an instance it never read: `save()` creates a document from
the result, so do not save results. Its hooks that run after a load (`after_load`) do run.

A result that does not fit the model raises `DocumentDecodeError`, unless
`on_decode_error("skip")` (or the `on_decode_error=` class keyword of a `bsonic.Model` result; a
`bsonic.Document` class does not take it) leaves it out with a `document.skipped` event, or a
function returns an instance in its place
([Documents that do not fit](repositories.md#documents-that-do-not-fit)).

## Computed values

Typed expressions ([Expressions](queries.md#expressions)) compute values from the documents:
`project()` takes one for a field of its result model, `group()` takes one to group by (alone or
in a mapping), and the accumulators take one where they take a path. A sum over the elements of an
array (`bsonic.sum(expr.sum_of(Order.lines, Line.qty))`) needs no `unwind()`
([sums over the elements of arrays](queries.md#sums-over-the-elements-of-arrays)).

<!-- check -->
```python
from bsonic import expr


class AgeGroup(bsonic.Document):
    kind: Attr[str] = field(stored_name="_id")
    users: Attr[int]
    names: Attr[list[str]]


groups = await (
    User.aggregate(client)
    .group(
        expr.cond(User.age >= 65, then="senior", otherwise="adult"),  # no age: adult, as a filter has it
        users=bsonic.count(),
        names=bsonic.push(expr.upper(User.name)),
    )
    .into(AgeGroup)
    .all()
)
# {"$group": {"_id": {"$cond": {"if": {"$gte": ["$age", {"$literal": 65}]}, "then": {"$literal": "senior"},
#   "else": {"$literal": "adult"}}}, "users": {"$sum": 1}, "names": {"$push": {"$toUpper": "$name"}}}}


class Badge(bsonic.Document):
    name: Attr[str]
    label: Attr[str]
    next_age: Attr[int | None]


badges = await User.aggregate(client).project(Badge, label=expr.upper(User.name) + "!", next_age=User.age + 1).all()
# {"$project": {"_id": 0, "name": 1, "label": {"$concat": [{"$toUpper": "$name"}, {"$literal": "!"}]},
#   "next_age": {"$add": ["$age", {"$literal": 1}]}}}
```

A value computed from what `group()` gave (an average of sums, a share) is a `project()` after it:
`into()` declares the groups, whose paths the expressions then take (`bsonic.F("years")` would
be refused, as a value of any type that bsonic cannot check against the field):

<!-- check -->
```python
class AgeSums(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")
    years: Attr[int]
    users: Attr[int]


class CityAge(bsonic.Document):
    city: Attr[str | None]
    average: Attr[float]


ages = await (
    User.aggregate(client)
    .match(User.age != None)
    .group(User.address.city, years=bsonic.sum(User.age), users=bsonic.count())
    .into(AgeSums)
    .project(CityAge, city=AgeSums.city, average=AgeSums.years / AgeSums.users)  # never 0 users in a group
    .sort(CityAge.average.desc())
    .all()
)
assert [(row.city, row.average) for row in ages] == [(None, 85.0), ("London", 36.0)]
```

The field of a projection holds the expression's values, as a field set to one does
([Computed updates](queries.md#computed-updates)): an `int` field refuses a `float` expression, and
a field that takes no `None` an expression that may be `None`, which `if_null()` gives a default:

<!-- check: raises TypeError -->
```python
User.aggregate(client).project(Badge, label=expr.upper(User.name), next_age=User.age * 1.5)
# TypeError: project(Badge, next_age=...): Badge.next_age is int, and the values are float
```

Expressions read the fields of the documents at their stage, as paths do: a path through an array
needs `unwind()` first, and a field that `unwind(preserve_empty=True)` left out of a document reads
as missing there, which comparisons and projections take into account (a comparison holds only
where both sides have a value, as in a filter). A `push()` or `add_to_set()` adds nothing for a
missing field, but adds `None` where an expression is `None`, and where a field that may be `None`
holds it (stored as null; with `store_none=False` too, whose documents written before may hold one): the list
field of `into()` then needs elements that hold `None`, or the value a default (`if_null()`).
`upper()`, `lower()` and `substr()` of a missing string give `""`, never `None`.

## Lookups

<!-- check -->
```python
class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[Decimal]


class Placed(bsonic.Document):      # what results keep of an order: models are not embedded
    total: Attr[Decimal]


class Customer(bsonic.Document):
    name: Attr[str]
    orders: Attr[list[Placed]]


customers = await (
    users.aggregate()
    .lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
    .match(Order.total > Decimal(100))   # users with an order over 100
    .into(Customer)
    .all()
)

spent = await (
    users.aggregate()
    .lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
    .unwind(bsonic.F("orders"))          # one document per order
    .group(User.id, spent=bsonic.sum(Order.total))
    .all()
)
```

Each document gets the list of the other model's documents whose `foreign` path equals its
`local` one, empty when none does. The other model's collection must be in the same database. A
subclass of a polymorphic model finds its own entities only. Lookups with pipelines of their own
go through raw stages.

### References

A field of references ([References between models](modeling.md#references-between-models))
names what to join by itself: `lookup(Book.author, into="author")` adds the documents its
references point to, as `lookup(Author, local=Book.author, foreign=Author.id, into="author")`
would, without naming a collection.

<!-- check-setup
le_guin = await Author.create(client, name="Ursula K. Le Guin")
await Book.create(client, title="The Dispossessed", author=bsonic.Ref(le_guin))
await Book.create(client, title="The Lathe of Heaven", author=bsonic.Ref(le_guin))
await Book.create(client, title="Lost", author=bsonic.Ref(Author, bsonic.ObjectId()))
-->
<!-- check -->
```python
class Author(bsonic.Model, collection="authors"):
    name: Attr[str]


class Book(bsonic.Model, collection="books"):
    title: Attr[str]
    author: Attr[bsonic.Ref[Author]]


per_author = await (
    Book.aggregate(client)
    .lookup(Book.author, into="author")    # a list: the author, or none when the reference dangles
    .unwind(bsonic.F("author"))            # one document per book with its author
    .group(Author.name, books=bsonic.count())
    .all()
)  # [{"_id": "Ursula K. Le Guin", "books": 2}]
```

The path may be an optional reference, or a list of them (`lookup(Book.tags, into="tags")` adds
each tag that exists, once). A reference to a subclass of a polymorphic model finds that
subclass's entities only, and a target in another database is refused, as `$lookup` reads the
collections of one database. Of a [union of references](modeling.md#a-reference-to-one-of-several-models)
(`Ref[Post] | Ref[Photo]`), `lookup()` reads each member's collection in turn and adds, in one
list, the documents that the references name by their model and their id together: a post and a
photo of the same id are told apart.

For the documents of a model with their references loaded, or filtered by a field of what the
references point to, a query is simpler: `Book.find(client).fetch(Book.author)` reads typed
`Book` instances whose `book.author.value` is the `Author`, and
`Book.find(client).join(Book.author, Author.name == "Ursula K. Le Guin")` filters by the author in
one `aggregate` ([Queries](queries.md#through-a-reference), [Reading and
writing](repositories.md#references-loaded-with-the-read)). Write the lookup yourself when the
result is not the model's documents: groups and counts per referenced document (as above), an
order by the referenced document's fields (`lookup()`, `unwind()`, then `sort(Author.name)`),
fields computed from both, or a join on another field than the id.

## Raw stages and variables

`stage(bsonic.raw_pipeline([...]))` appends stages in MongoDB's own language, sent as given, for
whatever the builder does not cover (`$facet`, `$bucket`, `$geoNear`, `$search`, computed
fields). In their expressions a string that starts with `$` is a field path, so values from user
input go in `let()` variables, which bsonic sends as `$literal`s, and the stages name them
`$$name`:

<!-- check -->
```python
named = await (
    users.aggregate()
    .let(name=body["name"])   # "$age" stays the string "$age"
    .stage(bsonic.raw_pipeline([{"$match": {"$expr": {"$eq": ["$name", "$$name"]}}}]))
    .all()
)
```

A `$literal` keeps strings, numbers, lists and documents as values. A document whose keys start
with `$` or contain `.`, at any depth (`{"$ne": None}`), is refused instead: `let()` raises
`InvalidDocumentError` (`let(name=...): keys must not start with '$' (MongoDB reads them as
operators)`), before anything is sent. Check the type of a request's value before passing it on
if a document there is not what you expect.

Everything else the builder emits keeps values as values too: conditions compile as queries'
do, `project()` constants are `$literal`s, and the names of groups, accumulators, lookups and
indexes are checked so that MongoDB never reads them as operators or paths.

## Options

| Method | Default | Description |
| --- | --- | --- |
| `allow_disk_use(True)` | the server's | Let stages that outgrow their memory limit write temporary files |
| `batch_size(n)` | the server's | Results per batch |
| `prefetch(n)` | `1` | Batches read ahead while iterating (`0`: each when it is needed) |
| `hint(index)` | none | An `Index` declared on the model, its name, or its keys |
| `collation({...})` | the collection's | Language-aware string comparison |
| `timeout(seconds)` | none | The server's time limit for each request (`OperationTimeoutError`) |
| `comment("...")` | none | Shown in the server's logs and profiler |
| `let(**variables)` | none | Variables of raw stages, sent as `$literal`s |
| `read_preference(...)` | the repository's | Which members serve the aggregation |
| `read_concern(...)` | the repository's | The read concern level |
| `on_decode_error(policy)` | the result model's, else `"raise"` | What to do with a result that does not fit |

A subclass of a polymorphic model aggregates its own entities: its pipeline starts with a
`$match` of their entity names, or has it right after a raw first stage that MongoDB takes only
first (`$geoNear`, `$search`, `$vectorSearch`, ...).

The aggregation of a session's repository (`User.aggregate(session)`,
`session.model(User).aggregate()`) reads in the session, and in its transaction, whose read
preference and read concern apply: there, an aggregation given `read_preference()` or
`read_concern()` raises `ValueError` when it is read. It reads no batch ahead: a session runs one
operation at a time ([Transactions and sessions](transactions-and-sessions.md)).

## Reading the results

<!-- check -->
```python
async for stats in aggregation:                 # batch by batch, the next read ahead
    ...
first = await aggregation.first()               # or None; sent with {"$limit": 1}
only = await aggregation.one()                  # DocumentNotFoundError, or ValueError for several
every = await aggregation.all()

async with aggregation.batch_size(500).cursor() as cursor:   # closes the server's cursor
    async for batch in cursor.batches():        # list[CityStats], as the server sends them
        ...
```

`all()` runs in one `User.aggregate` span, the parent of its `aggregate` and `getMore` commands
([Observability](observability.md)).

Every read follows `on_decode_error()`: `first()` returns the first result that `all()` would, and
`one()` counts the results the policy keeps. They send the pipeline with its `$limit`, and only
when a result of those does not fit and the policy is not `"raise"`, they read it again without
the limit until the policy has kept enough.

## In tests

The in-memory MongoDB ([Testing](testing.md)) runs every stage and accumulator the builder
emits, and `let()` variables, which raw stages read as `$$name` as on a server. It refuses by name
(`UnsupportedFeatureError`) collations other than the simple one ([ADR
0025](../adr/0025-in-memory-collations.md) says why), and the raw stages it does not implement,
some that this page suggests among them:
`$facet`, `$bucket`, `$sortByCount`, `$sample`, `$geoNear`, `$unionWith`, `$graphLookup`,
`$setWindowFields`, `$densify`, `$out`, `$merge`, and `$lookup` with a pipeline
([What it refuses](testing.md#what-it-refuses)). Tests of those run against a server.
