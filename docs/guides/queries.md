# Queries and updates

A model's class attributes are typed paths: `User.age` is the path of the `age` field. Comparing
a path builds a condition, and its methods build conditions, sort keys and update actions. Each
value is checked by its field and stored as the field stores it, so a value from user input is
never read by MongoDB as an operator.

<!-- check -->
```python
from datetime import timedelta

import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):
    city: Attr[str]


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1, ge=0)


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    age: Attr[int | None] = field(default=None, ge=0, le=150)
    tags: Attr[list[str]] = field(default_factory=list, max_length=20)
    address: Attr[Address | None] = field(default=None)
    lines: Attr[list[Line]] = field(default_factory=list)


adults_in_oslo = (User.age >= 18) & (User.address.city == "Oslo")
adults_in_oslo.to_filter()
# {"$and": [{"age": {"$gte": 18}}, {"address.city": {"$eq": "Oslo"}}]}
```

Repositories take conditions, sort keys and update actions
([Reading and writing models](repositories.md)): `client.model(User).find(adults_in_oslo)`.
`condition.to_filter()` gives the filter for a `Collection`'s methods:
`users.find(adults_in_oslo.to_filter())`.

## Conditions

| Python | MongoDB filter |
| --- | --- |
| `User.age > 3` (`>=`, `<`, `<=`) | `{"age": {"$gt": 3}}` |
| `User.age == 3` | `{"age": {"$eq": 3}}` |
| `User.age != 3` | `{"age": {"$ne": 3}}`, which also matches a missing key |
| `User.age.between(18, 65)` | `{"age": {"$gte": 18, "$lte": 65}}` |
| `User.age == None`, `!= None` | `{"age": {"$eq": null}}`: null or missing (so it finds the documents of a `store_none=False` model that leave `None` out); `$ne`: neither |
| `User.age.is_in([...])`, `.not_in([...])` | `$in`, `$nin`: a list's values in its order, a set's sorted (so that a view's pipeline or an index's partial filter is the same in every process) |
| `User.age.exists()`, `.not_exists()` | `$exists` |
| `User.address.city == "Oslo"` | `{"address.city": {"$eq": "Oslo"}}` |
| `User.roles == {"a", "b"}` (a set field) | `{"roles": {"$size": 2, "$all": ["a", "b"]}}`: in any order |
| `User.tags.contains("admin")` | `{"tags": {"$eq": "admin"}}`: an element equals it |
| `User.tags.contains_all([...])`, `.contains_any([...])` | `$all`, `$in` |
| `Comment.target.refers_to(Post, ...)` (a union of references, `Ref[Post] \| Ref[Photo]`) | `$eq`/`$in` of `target.model` |
| `User.tags[0] == "admin"` | `{"tags.0": {"$eq": "admin"}}` |
| `User.labels["de"] > 1` (a dict field) | `{"labels.de": {"$gt": 1}}` |
| `User.tags.size() == 2` | `{"tags": {"$size": 2}}` ([sizes](#sizes)) |
| `User.lines.elem_match(Line.sku == "x", Line.qty >= 2)` | `{"lines": {"$elemMatch": {"sku": {"$eq": "x"}, "qty": {"$gte": 2}}}}` |
| `User.tags.elem_match(lambda tag: (tag >= "a") & (tag < "b"))` | `{"tags": {"$elemMatch": {"$gte": "a", "$lt": "b"}}}` |
| `User.email.starts_with(text)`, `.ends_with(text)`, `.contains_text(text)` | `$regex` of the escaped text ([text](#text)) |
| `User.email.regex("^ada", ignore_case=True)` | `{"email": {"$regex": "^ada", "$options": "i"}}` |
| `bsonic.text_search("flat white -decaf")` | `{"$text": {"$search": "flat white -decaf"}}` ([text search](#text-search-and-places)) |
| `Cafe.location.near(point, max_distance=500)` | `{"location": {"$near": {"$geometry": <point>, "$maxDistance": 500.0}}}`: nearest first |
| `Cafe.location.within(area)` (a `geo.Polygon` or `geo.MultiPolygon`) | `{"location": {"$geoWithin": {"$geometry": <area>}}}` |
| `Cafe.location.within_distance(point, 500)` | `{"location": {"$geoWithin": {"$centerSphere": [[lon, lat], 500 / 6378100]}}}` |
| `Cafe.area.intersects(geometry)` | `{"area": {"$geoIntersects": {"$geometry": <geometry>}}}` |
| `a & b`, `bsonic.and_(a, b)` | `{"$and": [a, b]}` |
| `a \| b`, `bsonic.or_(a, b)` | `{"$or": [a, b]}` |
| `bsonic.or_()` (of no conditions) | `{"_id": {"$in": []}}`: no document |
| `~(User.age > 3)`, `bsonic.not_(...)` | `{"age": {"$not": {"$gt": 3}}}`, which also matches a missing key |
| `~(a \| b)` | `{"$nor": [a, b]}`: neither |
| `~(a & b)` | `{"$nor": [{"$and": [a, b]}]}`: not both |
| `Order.customer == ada` (a `bsonic.Ref[Customer]` field), `== ada.id`, `== bsonic.Ref(ada)` | `{"customer": {"$eq": <ada's id>}}`: the stored id ([references](#references)) |

Values are checked by the field's type when the condition is built: `User.age > "3"` raises
`ValidationError`, and so does `User.email == {"$ne": None}`, the classic injection. They are
compared as the field stores them: a `date` as midnight UTC, a `timedelta` in milliseconds, an
enum member by its value, a `datetime` to the millisecond. `None` compares only with `==` and
`!=`. A condition is not a boolean: `if condition`, `and`, `or` and `not` raise `TypeError`, since
they are always a mistake; combine conditions with `&`, `|` and `~`.

A list of conditions, such as one for each word of a search box, combines with
`bsonic.and_(*conditions)` (or `bsonic.or_(*conditions)`); `condition = condition & part` in a
loop makes the same filter, in time linear in the number of parts. Conditions nest at most 100
levels deep (`|` inside `&` inside `|` ...), which is more than a filter can hold when it is sent:
a deeper one raises `InvalidDocumentError` as it is combined. Bound how many terms a request may
give all the same: MongoDB limits the size of the filter it is sent.

A list that may be empty needs a word on what it means then. `bsonic.or_()` of no conditions
matches no document: `bsonic.or_(*(Order.customer == c for c in visible))` finds nothing for a
user who may see no customer, and it is the condition to use wherever a filter layer must match
nothing. It goes away when combined (`a | bsonic.or_()` is `a`, and `a & bsonic.or_()` matches
nothing) and is sent as `{"_id": {"$in": []}}`. To match every document, call `find()` without a
condition. `bsonic.and_()` of no conditions raises `ValueError` rather than match every document,
and `True` and `False` are not conditions (`TypeError`, as `User.age == 3` mistyped as `age == 3`
would be): an empty list of access conditions must never open every document.

<!-- check -->
```python
visible: list[str] = []  # the e-mail addresses a user may see: none
condition = bsonic.or_(*(User.email == email for email in visible))
condition.to_filter()
# {"_id": {"$in": []}}
((User.age >= 18) | condition).to_filter()
# {"age": {"$gte": 18}}
```

`to_filter()` gives the filter with values as bsonic reads them back, for logs and tests, and
`repr(condition)` shows it.

### Subclasses of a polymorphic model

A query of a [polymorphic model](modeling.md#polymorphic-models) takes the paths of its
subclasses, and a condition on a field that a subclass declares means that subclass's field: other
subclasses may store a field of the same name with another type (`Dog.toy: Ref[Ball]`,
`Cat.toy: Ref[Mouse]`). So the condition carries the type attribute of that class's entities (and
of its subclasses') beside it, where it stands
([ADR 0061](../adr/0061-conditions-on-a-subclass-field-through-its-base.md)):

| In a query of `Pet` | MongoDB filter | Finds |
| --- | --- | --- |
| `Dog.toy == ball` | `{"toy": {"$eq": 1}, "kind": {"$in": ["dog"]}}` | the dogs with that toy |
| `Dog.toy != ball` | `{"toy": {"$ne": 1}, "kind": {"$in": ["dog"]}}` | the dogs whose toy is another |
| `~(Dog.toy == ball)` | `{"$nor": [{"toy": {"$eq": 1}, "kind": {"$in": ["dog"]}}]}` | every pet but a dog with that toy |
| `(Dog.toy == ball) \| (Cat.toy == mouse)` | `$or` of each, with its own entities | those dogs and those cats |
| `Dog.name == "rex"` (a field `Pet` declares) | `{"name": {"$eq": "rex"}}` | any pet of that name |
| `bsonic.F("toy") == 1` | `{"toy": {"$eq": 1}}` | any pet that stores it, whatever its class |

It holds wherever the condition goes: reads, counts, `update()` and `delete()` through the query,
`update_many()` and `delete_many()`, `join(Dog.toy, ...)` (dogs only) and an aggregation's
`match()`; an aggregation's `lookup(Dog.toy, ...)` adds balls to the dogs' documents only. A field
of an intermediate class (`Mammal.legs`, reached as `Dog.legs`) is every mammal's, and a query of
the subclass itself (`client.model(Dog)`) finds its own documents only already.

An update *action* on such a field through the base is refused before anything is sent
(`ValueError`): `Pet.find(...).update(Dog.toy.set(ball))` would set the field on every pet the
filter finds, a cat's `toy` too. Update through the subclass's repository,
`client.model(Dog).find(...).update(Dog.toy.set(ball))`, whose updates write dogs only. The same holds
for `update_many()`, `find_one_and_update()`, `update()` of a base instance or by id, batches and a
transaction's `update_many(..., model=Pet)`; actions on fields the base declares (`Dog.name`) are
taken.

An action on a field that the base declares checks its value against the type of every class whose
documents the update may reach: where `Dog` declares the base's `name: str` again as
`Literal["rex", "max"]`, `Pet.find(...).update(Pet.name.set("tom"))` is refused before anything is
sent, as `Dog.name.set("tom")` is, since dogs could not read the name back; update dogs through
`client.model(Dog)`, and the other pets through their own classes. An update of one instance checks
its class's type only, and an upsert's `set_on_insert()` the type of the class it inserts.

## References

A condition on a reference field (`Attr[bsonic.Ref[Customer]]`,
[references](modeling.md#references-between-models)) compares the id it stores, and takes a
`Customer`, a reference to one, or the id: `Order.customer == ada`, `Order.customer == ada.id`,
`Order.customer.is_in([ada, bob.id])`, `Order.tags.contains(bsonic.Ref(Tag, "new"))`, and so do
update actions (`Order.customer.set(bob)`). Each value is checked when the condition is built: an
instance of another model, a reference to one, or an id of another type than the model's id raises
`ValidationError` there, before anything is sent. Type checkers take the model's instances,
references and ids in `==`, `!=`, `is_in()` and `not_in()`, and refuse another model's.

### Through a reference

A reference stores an id, so `House.owner.name` is no path (its `AttributeError` says what to do
instead). To find the documents whose reference points to a document that meets conditions, give
the query a `join()`: the path of the references, then conditions on the model they point to.

<!-- check: alone -->
```python
import bsonic
from bsonic import Attr, field


class Owner(bsonic.Model, collection="owners"):
    name: Attr[str]
    age: Attr[int] = field(default=0)


class Tag(bsonic.Model, collection="tags"):
    label: Attr[str]


class House(bsonic.Model, collection="houses"):
    city: Attr[str]
    owner: Attr[bsonic.Ref[Owner]]
    tags: Attr[list[bsonic.Ref[Tag]]] = field(default_factory=list)


ann = await Owner.create(client, name="Ann", age=41)
garden = await Tag.create(client, label="garden")
await House.create(client, city="Oslo", owner=bsonic.Ref(ann), tags=[bsonic.Ref(garden)])

anns = await House.find(client, House.city == "Oslo").join(House.owner, Owner.name == "Ann").all()
assert anns[0].owner.value == ann  # loaded by the same read: no fetch()
with_garden = House.find(client).join(House.tags, Tag.label == "garden")  # any tag of the list
both = House.find(client).join(House.owner, Owner.age >= 40).join(House.tags, Tag.label == "garden")
assert await both.count() == 1
```

The query becomes one `aggregate`: its own filter, a `$lookup` of the documents the references
point to, and a `$match` of the conditions on them with `$elemMatch`, so that for a list of
references one document meets all the conditions of a `join()` (several `join()`s must each hold).
The conditions are built and checked as `find()`'s are, values never operators, and must be on the
target model: a path of another model raises `TypeError` when `join()` is called, and so does a
condition that becomes `$expr` (a `size() >=` or `<=` bound of a list of documents, a raw filter
with `$expr`), which MongoDB does not apply inside `$elemMatch`. The references
at the path are loaded by the same read (`house.owner.value`, `None` for a deleted owner), and
`client.collect()` shows the one `aggregate`. Each result holds the document and the targets of
its joined paths, within the 16 MiB of a document: a path whose targets take more (a list of many
large documents) fails the read (`CommandError`, `BSONObjectTooLarge`); load it with
[`fetch()`](repositories.md#references-loaded-with-the-read) and filter by the targets' ids.

Order, `skip()`, `limit()`, `page()` and `pages()` take the query's own fields and come after the
conditions, so a page holds `page_size()` documents that meet them; `count()`, `exists()` and
`ids()` count those documents. An order by the referenced document's fields (`sort(Owner.name)`)
is refused: sort in Python after the read, or write an [aggregation](aggregation.md#references).
`distinct()`, `explain()`, `update()` and `delete()` refuse a join's conditions (read the `ids()`,
then write by id). A deleted target meets no condition, and `join(House.owner, Owner.id.exists())`
keeps the documents whose owner exists. A `collation()` of the query applies to the conditions on
the referenced documents too, and `$lookup` compares the ids with it: a reference to `"abc"` would
meet the conditions of the document `"ABC"` under a case-insensitive collation. So a `collation()`
other than `{"locale": "simple"}` with the conditions of a `join()` on a model whose ids may be
text (`str` ids, codecs, documents) raises `ValueError`; find that model's ids with the collation
first (`Slug.find(client, ...).collation(folded).ids()`) and filter by them with `is_in()`. A
collection created with a default collation (by another tool) compares ids with it in the same
way. The target must be in
the query's database, which
`$lookup` reads; a `repository=` class's `find()` of the target does not apply to the lookup (a
soft-deleted owner still matches: say `Owner.archived == False` in the conditions). To load
references without conditions on them, [`fetch()`](repositories.md#references-loaded-with-the-read)
is the usual way.

The path may be a [union of references](modeling.md#a-reference-to-one-of-several-models)
(`Ref[Post] | Ref[Photo]`): one `$lookup` per model reads each member's collection and keeps the
documents that a reference names by its model and its id together. The conditions are on the one
member whose fields they name (`join(Comment.target, Photo.url == url)` keeps the comments on that
photo, not those on a post whose id is the same), and conditions that name no member's fields, or
several members', raise `TypeError`; every member's references are loaded.

## Embedded documents and arrays

* **Nested paths** (`User.address.city`) are checked against the embedded document's class when
  they are built: a typo raises `AttributeError` with a suggestion. Type checkers see them as
  `Path[Any]`, since Python's type system cannot map a class's attributes to paths; top-level
  paths, elements (`User.tags[0]` is `Path[str]`) and dict values are typed.
* **Methods of paths come first.** A field named like one (`size`, `set`, ...) is reached by its
  name: `User.address["size"] == 3`.
* **Paths into arrays of documents** (`User.lines.sku == "x"`) match when any element matches.
  Two such conditions can be met by different elements; `elem_match()` asks one element to meet
  them all. A document class's own paths (`Line.sku`) are relative to its documents: they work in
  `elem_match()`, `pull()` and `where()` of an array of them, and anywhere else raise
  `TypeError`. A function gets the element's path: `User.tags.elem_match(lambda tag: tag > "a")`.
* **Conditions on an element itself** (`lambda tag: ...`) combine with `&` only, since MongoDB
  has no `$or` there: use `is_in()` for one of several values.
* **A value stored as a regular expression is compared one at a time.** `$in`, `$nin`, `$all` and
  `$pull` read a regular expression among their values as a pattern, so `is_in()`, `not_in()`,
  `contains_all()`, `contains_any()`, `discard()` and `==` of a set refuse a value that is one, or
  that a codec stores as one (`ValidationError`); `==` and `contains()` compare it as a value.

### Sizes

MongoDB compares an array's length only for equality (`$size`). The other comparisons test
whether the array has an element at an index: `User.tags.size() > 2` is
`{"tags.2": {"$exists": true}}`, and `size() <= 2` is an array without an element at index 2.

MongoDB reads such a path (`lines.2`) as an index or as a key of the elements, so a document
element with a key `"2"` would match too. For arrays whose elements may be documents (embedded
documents, dicts, `Any`), bsonic uses forms that hold for any element:

| Python | MongoDB filter |
| --- | --- |
| `User.lines.size() > 0` (`>= 1`) | `{"lines": {"$type": "array", "$not": {"$size": 0}}}` |
| `User.lines.size() < 1` (`<= 0`) | `{"lines": {"$size": 0}}` |
| `User.lines.size() > 2` | `{"$expr": {"$and": [{"$isArray": "$lines"}, {"$gte": [{"$size": "$lines"}, {"$literal": 3}]}]}}` |

`$expr` reads only fields from the top of the document, so other bounds on such arrays raise
`TypeError` inside `elem_match()` and after an index (`User.orders[0].lines`). Through an array
(`User.orders.lines`), where `$not` would mean that no element's array matches, compare inside
`elem_match()` of the outer array: `User.orders.elem_match(Order.lines.size() > 0)`.

## Text

`starts_with()`, `ends_with()` and `contains_text()` escape the text they are given, so they are
the forms for user input: `User.email.starts_with("a.b")` is `{"email": {"$regex": "^a\\.b"}}`,
which `"axb"` does not match. `ends_with()` anchors at the very end (`\z`), not before a final
newline as `$` does. Each takes `ignore_case=True`.

`regex(pattern)` takes its pattern as a `LiteralString`, so pyright, pyrefly and ty flag a pattern
built from user input, which could match more than intended or take long to run (mypy does not
check `LiteralString`). It takes `ignore_case`, `multiline`, `dot_all` and `verbose`. A regular
expression is never a value: `User.email == re.compile("^a")` raises `ValidationError`.

Only a case-sensitive `starts_with()` can use an index efficiently, and `$regex` ignores
collations, so a case-insensitive index does not help a case-insensitive pattern. For
case-insensitive equality and order, declare the index with a collation and give the query the
same one: `User.find(client, User.email == "ADA@example.com").collation({"locale": "en",
"strength": 2})`, and `explain()` shows whether the server read through the index
([Collations, disk use, read preferences and plans](repositories.md#collations-disk-use-read-preferences-and-plans)).

## Text search and places

A model with a text index ([Text and geospatial indexes](modeling.md#text-and-geospatial-indexes))
is searched with `bsonic.text_search()`, and its matches ordered by `bsonic.text_score()`, best
first; the fields of [GeoJSON values](modeling.md#geojson-values) take `near()`, `within()`,
`within_distance()` and `intersects()`:

<!-- check-setup
from bsonic import Attr, field, geo
-->
<!-- check: alone, server -->
```python
class Cafe(bsonic.Model, collection="cafes"):
    name: Attr[str]
    about: Attr[str] = field(default="")
    location: Attr[geo.Point]

    search = bsonic.Index(bsonic.text("name"), bsonic.text("about"), weights={"name": 5})
    nearby = bsonic.Index(bsonic.geosphere("location"))


class Hit(bsonic.Document):
    name: Attr[str]
    score: Attr[float]


await client.ensure_indexes(Cafe)
here = geo.Point(10.75, 59.91)  # longitude, latitude
await Cafe.create(client, name="Coffee lab", about="coffee and cake", location=geo.Point(10.76, 59.91))
await Cafe.create(client, name="Tea house", about="tea", location=geo.Point(10.80, 59.91))

found = await Cafe.find(client, bsonic.text_search("coffee")).sort(bsonic.text_score()).all()
closest = await Cafe.find(client, Cafe.location.near(here, max_distance=1000)).all()  # nearest first
nearby = await Cafe.find(client, Cafe.location.within_distance(here, 5000)).count()  # within 5 km
hits = await (
    client.model(Cafe)
    .aggregate()
    .match(bsonic.text_search("cake"))
    .sort(bsonic.text_score())  # best first: an aggregation is not ranked without it
    .project(Hit, score=bsonic.text_score())
    .all()
)
assert [cafe.name for cafe in closest] == ["Coffee lab"] and nearby == 2 and hits[0].score > 0
```

- **The search is a value.** `text_search(text)` takes what a user types: words (any of them
  matches, stemmed in the index's language and without its stop words), `"phrases in quotes"`
  (each must match) and `-words` (none may), never read as operators. `language=` stems the search
  in another language (`"none"` for no stemming), and `case_sensitive=True` and
  `diacritic_sensitive=True` match the case and the accents too.
- **MongoDB's rules, checked when the query is built.** A query has one text search, never under
  `~` (exclude words with `-word` instead), inside `elem_match()`, beside `near()` or with
  `hint()`. `sort(bsonic.text_score())` needs a text search, and an order by it takes `limit()`
  and `skip()` rather than pages. In an aggregation, `match(bsonic.text_search(...))` is the first
  stage, `sort(bsonic.text_score())` ranks the matches (they come in no order without it), and
  `project(Hit, score=bsonic.text_score())` puts each match's score in a `float` field, which a
  later stage sorts by as `Hit.score.desc()` (a `BaseModel` result has no paths: `bsonic.F("score")`).
  The score stays through `match()`, `sort()`, `skip()`, `limit()`, `project()`, `unwind()` and
  `lookup()`, but not through `group()`, whose documents have none (MongoDB would sort by nothing
  and project no score): project it into a field before `group()` and group by or accumulate that
  field (`bsonic.max(Hit.score)`).
- **Under `|`, an index must answer every other condition.** `bsonic.text_search("cake") |
  (Cafe.rating == 5)` works where the collection has an index on `rating` (declare one with
  `bsonic.Index("rating")`; `_id` always has one), and MongoDB refuses it when it is sent where it
  has none (`CommandError`, code 291, `NoQueryExecutionPlans`), which bsonic cannot know when it
  builds the query. What no index ever answers, bsonic refuses as the query is built: a comparison
  of two fields or of a computed value (`Cafe.rating * 2 > 9`, `expr.str_len(Cafe.name) == 3`), `!=`
  of an expression (`Cafe.opened != expr.now()`), an array's size, and `~` of an `|` of several
  conditions (`~((Cafe.rating == 4) | (Cafe.rating == 5))`) or of what holds one of these or a
  comparison with an expression other than `==` (`~(Cafe.opened > expr.now())`). `~` of an `&` is
  left to MongoDB: 7.0 and 9.0 refuse one of two fields (`~((Cafe.rating == 4) & (Cafe.name ==
  "Kaffe"))`) when it is sent, and 9.0 answers one that is a range of one field. MongoDB 7.0 cannot
  `sort(bsonic.text_score())` such a query either (code 40218, no text score); 8.0 and later can.
  Combine the conditions with `&` instead, or run a query for each side.
- **`near()` orders by distance**, in meters, with `min_distance=` and `max_distance=`, and needs a
  2dsphere index. A query has one, at the top of its filter or under `&`: never under `|` or `~`,
  inside `elem_match()`, in `count()`, in a `join()` (the query's or the join's own conditions,
  which refuse `text_search()` too), in an aggregation's `match()`, where MongoDB refuses it, or in
  pages without a `sort()` (which replaces its order). On a field of points,
  `within_distance(center, meters)` finds the same documents as `max_distance=` without the order,
  and goes everywhere: `count()`, `|`, `~` and aggregations. For `min_distance=`, use
  `(Cafe.location != None) & ~Cafe.location.within_distance(center, meters)`: `~` alone also
  finds the documents without a location, which `near()` never does. On lines and polygons it does not: `near()` finds a shape that
  comes within the distance, `within_distance()` only one that lies entirely inside the circle.
  Count or aggregate those with a `$geoNear` stage first:
  `aggregate().stage(bsonic.raw_pipeline([{"$geoNear": {"near": point.to_geojson(), "key": "area",
  "distanceField": "distance", "maxDistance": 500}}, {"$count": "n"}]))`.
- **`within(area)` and `intersects(geometry)`** find the geometries entirely inside a polygon (or
  a multipolygon), and those that share a point with any geometry. Edges are great circles on
  the sphere, as MongoDB reads them, and neither needs an index, though a 2dsphere index makes
  them fast. Distances use MongoDB's radius of the earth, 6,378.1 km (`geo.EARTH_RADIUS`).

The in-memory MongoDB answers `within()`, `within_distance()` and `intersects()` on fields of
points (`geo.Point`, `geo.MultiPoint`) as a server does, and refuses `text_search()`, `near()` and
the others (`UnsupportedFeatureError`), whose tests need a server ([Testing](testing.md#what-it-refuses)).

## Expressions

Arithmetic of paths builds an expression: what MongoDB computes from a document's fields, with the
value type type checkers follow. `bsonic.expr` holds the other operators as functions, so that a
field named like one (`Car.specs.year`) stays a field. `expression.to_expression()` gives the
compiled form.

<!-- check -->
```python
from datetime import UTC, datetime, timedelta

from bsonic import expr


class Order(bsonic.Model, collection="orders"):
    price: Attr[float]
    qty: Attr[int]
    discount: Attr[float | None] = field(default=None)
    name: Attr[str] = field(default="")
    paid_at: Attr[datetime]
    shipped_at: Attr[datetime | None] = field(default=None)


total = Order.price * Order.qty  # Expression[float]
total.to_expression()
# {"$multiply": ["$price", "$qty"]}
(Order.price - Order.discount.if_null(0)).to_expression()
# {"$subtract": ["$price", {"$ifNull": ["$discount", {"$literal": 0.0}]}]}
(Order.paid_at + timedelta(days=30)).to_expression()
# {"$add": ["$paid_at", {"$literal": 2592000000}]}
expr.cond(Order.qty >= 100, then="bulk", otherwise="single").to_expression()
# {"$cond": {"if": {"$gte": ["$qty", {"$literal": 100}]}, "then": {"$literal": "bulk"}, "else": {"$literal": "single"}}}
```

| Python | MongoDB | Type |
| --- | --- | --- |
| `Order.price * Order.qty`, `+`, `-`, `/` | `$multiply`, `$add`, `$subtract`, `$divide` | numbers stay numbers: `int * int` is an `int`, `float * int` a `float`, `/` a `float` (a `Decimal` of `Decimal` values) |
| `Order.name + " " + Order.name` | `$concat` | `str` |
| `Order.paid_at + timedelta(days=1)`, `Order.paid_at - Order.window` | `$add`, `$subtract` | `datetime` |
| `Order.shipped_at - Order.paid_at` | `$subtract` | `timedelta` (MongoDB's milliseconds, as a `timedelta` field stores them) |
| `Order.discount.if_null(0)` | `$ifNull` | the default takes `None` out of the type |
| `expr.cond(condition, then=..., otherwise=...)` | `$cond` | the branches' type |
| `expr.year(d)`, `month()`, `day()`, `hour()`, `minute()`, `second()`, `millisecond()`, `day_of_week()`, `day_of_year()`, `week()`, each with `timezone=` (of a `datetime`: a `date` is stored as midnight UTC, so it takes none) | `$year`, `$month`, `$dayOfMonth`, ... | `int` |
| `expr.date_add(d, 30, "day")`, `expr.date_trunc(d, "week", start_of_week="monday")` | `$dateAdd`, `$dateTrunc` | `datetime` |
| `expr.date_diff(start, end, "day")` | `$dateDiff`: the unit boundaries between them (`timezone=` of datetimes only) | `int` |
| `expr.now()` | `$$NOW` | `datetime` |
| `expr.lower(s)`, `expr.upper(s)` | `$toLower`, `$toUpper`: `""` for null | `str` |
| `expr.trim(s)`, `expr.concat(*parts)`, `expr.substr(s, start, length)`, `expr.str_len(s)` | `$trim`, `$concat`, `$substrCP`, `$strLenCP` | `str`, `int` |
| `expr.abs(n)`, `expr.floor(n)`, `expr.ceil(n)`, `expr.round(n, places)` | `$abs`, `$floor`, `$ceil`, `$round` | the number's type |
| `expr.mod(a, b)` | `$mod`: the sign of the dividend (`-7` mod `3` is `-1`, unlike Python's `%`) | the numbers' type |
| `expr.size(Order.lines)` | `$size`, 0 where the array is null or missing | `int` |
| `expr.sum_of(Order.lines, Line.qty * Line.price)`, `expr.sum_of(Order.scores)` | `$sum` of `$map` (each element as `$$this`), `$sum` of an array of numbers: 0 where the array is null, missing or empty | the values' number type, never `None` |

* **Null spreads, and the type says so.** A null or missing operand makes `$add`, `$subtract` and
  most operators give null, so `Order.price - Order.discount` is an `Expression[float | None]`;
  `if_null()` gives the default instead. `lower()` and `upper()` give `""`, and `str_len()` refuses
  a string that may be null (give it `if_null("")`). A value below a document that may be `None`
  (`Order.address.zip` of an `Address | None`) or below a dict may be missing, so bsonic counts it
  as one that may be null.
* **Type checkers follow the values.** pyright, mypy, pyrefly and ty refuse `Order.name + 1`,
  `Order.name * 2` and `expr.year(Order.name)`; bsonic refuses the same, and arithmetic of bools,
  of `None` and of fields with a codec, when the expression is built. (pyrefly and ty accept an
  `if_null()` default of another type, which bsonic refuses when it is built.) Paths of embedded
  documents are `Path[Any]` to type checkers, so their expressions are `Expression[Any]`.
* **A divisor of zero fails the command.** `$divide` by zero (error 2) and `$mod` (16610) fail the
  whole read or write, not one document. A constant zero divisor is refused when the expression is
  built; for a field that may be zero, divide in a branch that MongoDB takes only when it is not:
  `expr.cond(Order.qty != 0, then=Order.price / Order.qty, otherwise=0.0)`.
* **Conditions in `cond()` keep their meaning.** `expr.cond()` takes a condition, which compiles
  as an expression with the meaning it has in a filter: `Order.discount < 5` holds for no null or
  missing `discount` (an expression's own `$lt` would put null first), and `== None` matches null
  and missing. Comparisons, `is_in()`, `not_in()`, `exists()` and `not_exists()` of fields that
  are not arrays, combined with `&`, `|` and `~`, translate; others (`contains()`, sizes,
  patterns, `elem_match()`) raise `TypeError`.
* **Paths through arrays are refused** (`Order.lines.qty + 1`): an expression reads them as the
  list of the elements' values. So are positions (`Order.tags[0]`) and paths relative to an
  embedded document class, except in the value of `expr.sum_of()`
  ([sums over the elements of arrays](#sums-over-the-elements-of-arrays)).
* **Aggregations take them too**: `project()`, `group()` and the accumulators
  ([Computed values](aggregation.md#computed-values)).
* **The in-memory MongoDB** evaluates arithmetic, `if_null()`, `cond()`, the comparisons,
  `concat()`, `lower()`, `upper()`, `str_len()`, `abs()`, `floor()`, `ceil()`, `mod()`, `size()`,
  `sum_of()` and `now()`. It refuses the date functions, `trim()`, `substr()` and `round()` by name, as it
  refuses what it does not implement: tests of them run on a server.

### Comparing fields

A comparison of a path or an expression with another path or expression is a condition, which
MongoDB evaluates for each document (`$expr`). It combines with `&`, `|` and `~` and goes wherever
a condition goes: `find()`, `count()`, `update_many()`, `delete_many()`, `update(condition=...)`,
`Aggregation.match()` and `expr.cond()`.

<!-- check -->
```python
late = Order.shipped_at > Order.paid_at + timedelta(days=2)
late.to_filter()
# {"$expr": {"$gt": ["$shipped_at", {"$add": ["$paid_at", {"$literal": 172800000}]}]}}
(Order.price * Order.qty > 100).to_filter()
# {"$expr": {"$gt": [{"$multiply": ["$price", "$qty"]}, {"$literal": 100}]}}

paid = datetime(2026, 3, 2, tzinfo=UTC)
await Order.create(client, price=40.0, qty=3, paid_at=paid, shipped_at=paid + timedelta(days=7))
await Order.create(client, price=10.0, qty=1, paid_at=paid)
assert await Order.find(client, late).count() == 1  # an order not shipped is not late
assert await Order.find(client, (Order.name == "") & (Order.price * Order.qty > 100)).count() == 1
```

* **The meaning of a filter.** `<`, `<=`, `>` and `>=` hold only where both sides have a value:
  where the side that must be the smaller one may be null or missing, bsonic adds
  `{"$gt": [side, null]}` (an expression of its own orders null before every value). `==` and `!=`
  treat null and missing alike, as `== None` does in a filter.
* **A comparison of a field and a value stays a filter** (`Order.qty > 100`), which an index can
  serve; MongoDB evaluates `$expr` for each document it reads. Put conditions on a field and a value
  beside one that compares fields (`(Order.status == "paid") & (Order.shipped_at > Order.paid_at)`)
  so that an index narrows the documents first.
* **Values stay values.** A constant compared with an expression goes as `{"$literal": ...}`,
  encoded as the other side's values are stored: `expr.lower(User.email) == "$where"` compares
  with the text `$where`.
* **Where MongoDB refuses `$expr`, bsonic refuses it first** with `TypeError`, when the condition
  is built: in `elem_match()`, `pull()` and `where()` (`$expr` reads the top-level document, not an
  element's fields), in the conditions of `join()` (which go in an `$elemMatch` of the documents
  it looks up: compare them in an aggregation's `match()` after a `lookup()`), and in a partial
  index's filter; and when an upsert is planned, before anything is sent (MongoDB refuses `$expr`
  in the query of an upsert).

## Values from user input

* **Equality is always `$eq`**, the form MongoDB advises for user input.
* **Values are checked by their field first.** A `str` field refuses a dict, and the keys of
  dicts, embedded documents and `Any` values may not start with `$` or contain `.` or NUL, at any
  depth.
* **Paths come from code.** `bsonic.F("legacy.code")` names a key that no field declares (or a
  field inside the class body that declares it); its name is a `LiteralString` and may not start
  with `$`. A path that an API client chooses goes through an allowlist:
  `bsonic.path(User, params["sort"], allow=(User.email, User.age))` returns the allowed path of
  that name, or raises `ValueError`. Fields declared `secret=True` cannot be allowed, nor
  embedded documents that hold one at any depth.
* **Constants in expressions are `$literal`s**, encoded as the value beside them is stored, so
  `Order.name + "$where"` concatenates the text `$where`, and a `timezone=` from a request is never
  a field path.
* **Raw MongoDB is marked as such.** `bsonic.raw_filter({...})` is a filter in MongoDB's
  language, which combines with conditions; `bsonic.raw_update({...})` and
  `bsonic.raw_pipeline([...])` are the same for updates. Their contents are sent as given, none
  of the rules above apply to them, and code reviews can search for `raw_`.

## Sort keys

`User.age.desc()` and `User.age.asc()` are sort keys; a bare path sorts ascending. Inside
`push(sort=...)`, the paths of an array's documents sort its elements (`Line.qty.desc()`).

## Update actions

Paths build update actions. Values are checked by the field's type, constraints and validators
when the action is built, before any I/O:

| Python | MongoDB |
| --- | --- |
| `User.email.set("ada@example.com")` | `$set` |
| `User.age.remove()` | `$unset` |
| `User.visits.increment(n)`, `.decrement(n)`, `.add(n)` on numbers | `$inc` |
| `User.score.mul(2)` | `$mul` |
| `User.age.min(v)`, `.max(v)` | `$min`, `$max` |
| `User.tags.append(["a", "b"])` | `$push` with `$each` |
| `User.tags.prepend(["a"])` | `$push` with `$each` and `$position: 0` |
| `User.tags.push("a", "b", slice=-100, sort=1)` | `$push` with `$each`, `$slice` and `$sort` |
| `User.roles.add({"admin"})` on set fields | `$addToSet` with `$each` |
| `User.tags.add_to_set(["a", "b"])` on list fields | `$addToSet` with `$each`: the values the list lacks |
| `User.roles.discard({"admin"})` on set fields | `$pull` with `$in` |
| `User.tags.pull("x")` | `{"$pull": {"tags": {"$eq": "x"}}}`: the elements equal to it |
| `User.lines.pull(Line.qty == 0)` | `{"$pull": {"lines": {"qty": {"$eq": 0}}}}`: the elements that match |
| `User.tags.pop_first()`, `.pop_last()` | `$pop` |
| `User.email.set_on_insert("ada@example.com")` | `$setOnInsert`: when an upsert inserts the document |
| `User.seen.set_now()` on `datetime` fields | `$currentDate` of type `date`: the server's time, in the millisecond a datetime stores |
| `User.nick.rename_from("old_nick")`, `User.nick.rename_to("legacy_nick")` | `$rename`: moves the value of a stored key that no field declares into the field (or out of it), next to it |
| `User.lines[0].qty.set(3)` | `$set` of `lines.0.qty` |
| `User.lines.each().qty.increment()` | `$inc` of `lines.$[].qty` |
| `User.lines.where(Line.sku == "x").qty.set(0)` | `$set` of `lines.$[l0].qty`, with `arrayFilters: [{"l0.sku": {"$eq": "x"}}]` |
| `User.display.set(User.first + " " + User.last)` | a pipeline update: the value MongoDB computes from the document ([below](#computed-updates)) |

* **What an update cannot change is refused when the action is built**: the id, `updated_at`
  and `version` (which bsonic sets), a required field's `remove()`, an array element's
  `remove()` (MongoDB would leave a null: use `pull()`), and paths through an array
  (`User.lines.qty.set(0)`: name one element, `each()` or `where()`).
* **`add_to_set()`, `set_now()` and the renames are checked as the others are.** `add_to_set()`
  takes an iterable, as `append()` does (a string or a document alone is refused), checks each
  value by the element's type (set fields take `add()`) and, with `max_length=`, needs
  room for its values. `set_now()` takes the server's time, which no bound or validator of the
  field can check, so it is refused for a field that declares any, and for fields not stored as a
  date (epoch milliseconds, `date`, text). The renames take a stored key, which is checked as every
  key is (not empty, no `$` first, no `.`, no NUL: a name never becomes an operator or a path),
  next to the field's own key (so `User.address.city.rename_from("town")` renames
  `address.town`); they refuse the id, a key that another field declares (its data would be
  overwritten or taken: also inside an embedded document, and a field of a subclass, of a
  polymorphic model, whose documents an update through the base writes, or of an embedded
  document, whose instances the field may hold), the type attribute of a polymorphic
  model (`_type`, or its `type_attribute=`: the documents would read as another class),
  `rename_to()` of a required field
  (documents without it could not be read), a field of an array element (`lines[0].qty`,
  `each()`, `where()`: MongoDB cannot rename those), and `upsert=True` (an upsert may insert a
  document, which has nothing to rename and gets the field's default). `rename_from()` does not check the moved value against the field: a read that finds the
  wrong type raises `DocumentDecodeError`. A field that only needs to read an old key declares
  `read_names=`, which rewrites nothing. None of the three runs a model's rules across fields
  before an `update()` of an instance, as an increment does not.
* **Actions whose paths overlap are refused**, since MongoDB refuses such an update.
* **`pull()` of a value removes the elements equal to it** (`$eq`), also for a document, which
  MongoDB would otherwise read as a query of its fields. `pull()` of a condition removes the
  elements that match it. MongoDB tests fields and indexes there only of elements that are
  documents, so for an array of arrays, conditions on the elements' indexes (`row[0] == 5`,
  `row.size() > 1`) raise `TypeError`: compare whole elements, `size()` with `==` or `!=`, or
  what they `contain()`.
* **Bounds that depend on the stored value are guarded.** An action whose result depends on the
  stored value comes with a condition that the document must meet, which repositories add to the
  update's filter: `User.age.increment(10)` with `le=150` needs `{"age": {"$lte": 140}}`,
  `decrement(n)` with `ge=0` needs `{"$gte": n}`, `append()` to an array with `max_length=` needs
  room for its elements, and `pop_first()` of one with `min_length=` needs one element more.
  A document without the field (read as its default) gets the amount of an increment (or the
  elements that `append()` or `add_to_set()` add) as its value: it takes the action where that
  keeps the bounds (`{"$or": [{"age": {"$lte": 140}}, {"age": {"$exists": false}}]}`), and is
  left out where it would not (`increment(1)` of a field with `default=5, ge=5`, or `append()` of
  one element under `min_length=2`, needs `{"$exists": true}`).
  Setting a field of an embedded document needs the document (`{"address": {"$type": "object"}}`),
  and setting an element needs the element. An action on a key of a value of any type
  (`Profile.settings[key]` of an `Any` field, or of a `dict[str, Any]`'s value) needs a document
  that is not an array, as does each value of any type above it on the path that holds a key (`{"settings": {"$type": "object", "$not": {"$type": "array"}}}`), since
  MongoDB reads a key of digits (`"1000"`, which a request may choose) as an index of an array, and
  pads the array up to it; through `each()` or `where()`, the array filter leaves out the elements
  whose value is an array. An action that may add a key to a dict with
  `max_length=` (`set()`, `increment()`, `max()`, `append()`, ... of `User.labels["de"]`) needs
  the dict to hold the key already or to have room for it (counted by `$expr` with
  `$objectToArray`), and is refused when an array holds the dict, where `$expr` cannot count it,
  and in an upsert (`ValueError`), whose filter MongoDB refuses with `$expr` in it: create the
  document first (`get_or_create()`, `create()`) and update it without `upsert=True`. An update whose guard fails changes nothing, and
  raises `ValidationError` for the field. An upsert by filter (`update_many()`,
  `find_one_and_update()`) with such a guard (also that of a dict's key: a document stored before
  the field was declared has no dict) is refused unless the filter's equalities hold the
  fields of a unique index: a document that the filter finds and the guard skips would not match,
  and the upsert would insert another beside it, which only a unique index refuses
  (`UniqueConstraintError`); an equality with `None` (or `[]`) on an optional (or list) field
  does not count, since its unique index leaves such documents out. A guard that asks only for
  the field (`{"$exists": true}`) needs no index where an equality of the filter gives the field a
  value (`Level.level == 5` with `Level.level.increment()` under `ge=5`): every document the filter
  finds has the field, so the guard skips none. What an upsert inserts from an action is checked against the field
  too: an increment's amount (`increment(1)` of a field with `ge=3` would insert 1), the elements
  that `append()` adds under `min_length=`, the keys that actions on a dict's keys (and the
  filter's equalities of its keys) give a new dict under `min_length=` and `max_length=`, and a required field that only `pull()`, `discard()`
  or a pop names (the insert would have none).
* **A part of one member of a union changes where the document holds that member.** An action on
  a field that only some members of a union of documents declare comes with a guard that the stored
  union is one of them, by its discriminator (`{"payment.kind": {"$in": ["card"]}}` for
  `User.payment.last4.set("1234")`), or by the field that chooses its member (`chosen_by=`, read as
  reads take it): a document that holds another member is not changed, and an update of one
  document raises `ValidationError` saying to set the union whole (that guard comes before the
  action's others, such as a bound, so its message names the cause; a document without the union
  passes it, and the guard of the document that holds the field says that it is missing). Through `each()` or `where()`,
  the array filter takes the elements that hold such a member instead, and leaves the others. A
  union told apart by a function refuses actions on its parts when they are built
  ([Unions](modeling.md#unions)).
* **Actions that no guard can bound are refused**: `mul()` of a number with bounds, `pull()` and
  `discard()` of a field with `min_length=`, and bounds of `each()` and `where()` paths, which
  change several elements at once. Where those elements' field has a default that a bound would
  catch (`increment(1)` of a field with `default=5, ge=5`, `append()` of one element under
  `min_length=2`), nothing guards the elements that lack the field, since no filter names them:
  each stores the amount, or the elements, as they are. Update one element (`[0]`), whose guard
  leaves out a document without the field, or `set()` the field.

### Computed updates

`set()` of a path or an expression has MongoDB compute the value from the document it updates:
the update is sent as a pipeline (`update`'s `u` an array), one `$set` stage of every `set()`, then
an `$unset` stage of every `remove()`. Each expression reads the document as it was before the
update, and the values set beside them are `$literal`s.

<!-- check -->
```python
from datetime import UTC, datetime

from bsonic import expr


class Item(bsonic.Model, collection="items"):
    price: Attr[float]
    qty: Attr[int] = field(default=0, ge=0, le=1_000)
    total: Attr[float] = field(default=0.0)
    sku: Attr[str] = field(default="")
    checked_at: Attr[datetime | None] = field(default=None)


Item.total.set(Item.price * Item.qty)
# UpdateAction([{"$set": {"total": {"$multiply": ["$price", "$qty"]}}}])

item = await Item.create(client, price=2.5, qty=4, sku="ab-1")
await item.update(
    Item.total.set(Item.price * Item.qty),
    Item.sku.set(expr.upper(Item.sku)),
    Item.checked_at.set(expr.now()),
)
assert (item.total, item.sku) == (10.0, "AB-1")  # the instance holds the stored result
await client.model(Item).update_many(Item.qty > 0, Item.qty.set(Item.qty + 1))
```

* **The field's type holds the values.** pyright, mypy, pyrefly and ty refuse `Item.qty.set(Item.price)`
  (a float into an `int` field) and `Order.price.set(Order.discount)` (a value that may be `None`
  into a field that takes none), and so does bsonic when the action is built; give such a value a
  default with `if_null()`. An `int` result in a `float` or `Decimal` field stays an int, as MongoDB
  computes it, which those fields read. A `None` result is stored as `set(None)` stores it: no key
  in a field with `store_none=False`, and `null` otherwise, also where the expression's field is
  missing.
* **Bounds become guards.** A field's `ge=`, `gt=`, `le=` and `lt=`, and a string's `min_length=`
  and `max_length=`, are checked by the update's filter on the value computed from the same
  document (`$expr`): an `update()` whose value is out of bounds changes nothing and raises
  `ValidationError`, and `update_many()` leaves those documents as they are. A field with
  validators or a `pattern=` (or pydantic constraints) refuses an expression, since bsonic never
  sees the value to check; so does a field with a codec.
* **Fields read as reads take them.** An expression reads a field's stored key, where a document
  stored before the field was declared has none (reads give the field's default) or has it under
  an old name (`read_names=`): it would compute with null. So a field that it reads whose default
  is not `None` (`Item.qty`, `default=0`), or that has old names, adds a guard that the document
  holds its key: an `update()` of a document without it raises `ValidationError` (write the field
  first), and `update_many()` leaves those documents as they are. A field under an embedded
  document that has a default (`home = field(default_factory=Address)`) takes a guard that the
  document holds that one, whose default reads give the field a value. Lists and dicts take none:
  `sum_of()` and `size()` count nothing of a missing array; nor does a field that `if_null()` gives
  a default (`Item.qty.if_null(0)`), unless it has old names, whose value the default would hide.
* **Only `set()` and `remove()` join it.** A pipeline takes no update operators: an increment,
  `append()` or `raw_update()` beside a `set()` of an expression is refused (write the increment as
  `Item.qty.set(Item.qty + 1)`), as are positions and paths through arrays, which a stage reads
  otherwise. `set()` of an expression refuses those of its field and of the paths it reads when the
  action is built: `Order.qty.set(Order.lines.qty * 2)` raises `TypeError`.
* **Rules across fields do not run** before such an `update()` of an instance, as for increments:
  bsonic does not know the values. A model with stored properties refuses it, upserts refuse it (a
  pipeline has no `$setOnInsert` to complete the inserted document), and `save()` writes the values
  an instance holds, never an expression.
* **Everywhere an update goes**: `update()` and `find_one_and_update()` of a repository, a model
  and an instance, `update_many()`, a query's `update()`, `BatchWriter.update()` and a
  transaction's `update()`. The in-memory MongoDB runs these pipelines too.

### Sums over the elements of arrays

`expr.sum_of(array, value)` sums a value computed from each element of an array: an order's total
from its lines (`$sum` of a `$map`). The value reads the element's fields, with the paths of the
element's document class (`CartLine.qty`, as `elem_match()` reads them) or of the element a
function receives (`lambda line: line.qty * line.price`); MongoDB reads them from each element
(`$$this`). `expr.sum_of(array)` sums a list of numbers. It is an expression like the others: it
goes in `set()`, comparisons, `project()`, `group()` and the accumulators. Type checkers know the
sum of the class's paths (`Expression[float]` of `CartLine.qty * CartLine.price`) but not the
fields of the element a function receives, so a function's sum is `Expression[Any]` to them:
bsonic checks its type when the sum, the `set()` or the comparison is built.

<!-- check -->
```python
class CartLine(bsonic.Document):
    qty: Attr[int]
    price: Attr[float]


class Cart(bsonic.Model, collection="carts"):
    lines: Attr[list[CartLine]]
    fee: Attr[float] = field(default=0.0)
    total: Attr[float] = field(default=0.0, ge=0)


total = expr.sum_of(Cart.lines, CartLine.qty * CartLine.price) + Cart.fee  # Expression[float]
total.to_expression()
# {"$add": [{"$sum": {"$map": {"input": "$lines", "in": {"$multiply": ["$$this.qty", "$$this.price"]}}}}, "$fee"]}

cart = await Cart.create(client, lines=[CartLine(qty=2, price=2.5), CartLine(qty=1, price=4.0)], fee=1.5)
await cart.update(Cart.total.set(total))
assert cart.total == 10.5  # the instance holds the stored result
assert await Cart.find(client, expr.sum_of(Cart.lines, lambda line: line.qty) > 2).count() == 1
```

* **The value reads the element, and only it.** A field of the document that holds the array is
  refused inside it (`sum_of(Cart.lines, CartLine.qty * Cart.fee)`): compute with it outside
  (`expr.sum_of(Cart.lines, CartLine.qty) * Cart.fee`). So are paths of another class, through an
  array inside the element (sum it with a `sum_of()` of its own:
  `expr.sum_of(Order.lines, expr.sum_of(Line.parts, Part.qty))`), a field that two classes of a
  union of documents declare with different types, since MongoDB reads it from every element, and
  a field of a subclass of the elements' class that the class does not declare, which an element
  of another subclass may store with another type.
* **Numbers, never `None`.** The values are `int`, `float` or `Decimal`, and the sum is of their
  type. Elements whose value is null or missing count nothing, as `$sum` (and SQL's `SUM`) has it,
  and a null, missing or empty array sums to 0: the sum is never `None`, and a field that takes no
  `None` holds it without `if_null()`. A field's bounds are guards, as for any `set()` of an
  expression.
* **What an element lacks is missing.** An element that is `None` (of a `list[CartLine | None]`),
  or of a class of a union that does not declare the field, has no value there, and the value
  reads it as a missing one at the top level: a comparison with `<` or `<=` holds for no missing
  value (so `expr.cond(CartLine.price < 5, then=1, otherwise=0)` counts only the lines that have a
  price below 5), `expr.size()` counts 0 of a missing array, and `expr.str_len()`, which MongoDB
  fails on a missing string, asks for a default (`expr.str_len(CartLine.name.if_null(""))`).
* **Constants stay values** (`{"$literal": ...}`), as everywhere in expressions.
* **In aggregations**, an array that `unwind()` made one element in each document is refused: sum
  it before the `unwind()`, or accumulate its elements with `group()`.
