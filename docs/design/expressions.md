# Typed aggregation expressions: design

Status: proposed, December 2026, from a spike. This is the design that the pull requests adding
expressions follow; each records its decisions in an ADR as it lands, and a change to what this
document says updates it in the same pull request. [api.md](api.md) section 4 describes the paths
and conditions it builds on, and [ADR 0012](../adr/0012-typed-paths-compiled-against-the-schema.md)
how they are compiled.

## The problem

A typed path compares a field with a value (`Order.qty >= 10`), and an update action changes a
field by a value (`Order.qty.increment(2)`). Everything that reads one field of the document to
compute another goes through MongoDB's aggregation expressions, which bsonic has no typed form of:

* a condition that compares two fields of a document (`$expr`): orders shipped before they were
  paid, accounts whose balance went under their limit;
* an update that computes a field from others, which MongoDB does with a pipeline update
  (`[{"$set": {"total": {"$multiply": ["$price", "$qty"]}}}]`), atomically, without reading the
  document first;
* a computed field in an aggregation's `project()` or `group()` (`bsonic.sum(Order.price * Order.qty)`);
* conditional values (`$cond`) and defaults for missing ones (`$ifNull`).

Today these take `raw_filter()`, `raw_update()` and `raw_pipeline()`, which lose the field types
(a typo in `"$prise"` reads nothing, and `"$price" * "$name"` fails on the server) and the rule
that a value from user input never becomes an operator or a field path: inside an expression, a
string that starts with `$` *is* a field path, and a document with `$` keys an operator.

## The API

Paths gain arithmetic, and arithmetic of paths builds an **expression**, a typed tree of
MongoDB's aggregation operators whose value type type checkers follow:

* `Order.price * Order.qty` is a `bsonic.Expression[float]`; `+`, `-`, `*` and `/` take
  paths, expressions and constants. `+` of strings is `$concat`, `datetime + timedelta` adds a
  duration to a date, and `datetime - datetime` is the `timedelta` between them.
* Comparing two paths, or a path or a constant with an expression, builds a `Condition`, sent as
  `$expr`: `Order.shipped_at > Order.paid_at`, `Order.price * Order.qty > 100`. Comparing a path
  with a value stays the query condition it is today (`{"qty": {"$gte": 10}}`), which indexes serve.
* `path.if_null(default)` is `$ifNull`: the default where the value is null or missing, which
  takes `None` out of the expression's type (`Order.discount.if_null(0)` is an `Expression[float]`).
* `path.set(expression)` sets a field to an expression of the stored document, in a pipeline
  update; the field's type must hold the expression's.
* Functions of the module `bsonic.expr` build the other operators: `expr.cond()` (`$cond`),
  date parts and date arithmetic, string functions, rounding, array sizes and `expr.now()`
  (`$$NOW`). They are functions rather than methods of paths, since a method of paths hides the
  fields named like it (api.md section 4.1): `Car.specs.year` stays a field, and
  `expr.year(Order.paid_at)` is its date part.
* `Aggregation.project(Model, field=expression)` computes a field of the result model, and the
  accumulators take expressions (`bsonic.sum(Order.price * Order.qty)`), as `group()` takes one
  to group by (`group(expr.year(Order.paid_at), ...)`).

`Expression` is a public class, for annotations (`def revenue() -> bsonic.Expression[Decimal]`);
`bsonic.expr` holds the functions, used as `from bsonic import expr`. `expr.literal()` is not
needed: every constant is a `$literal` (below).

### Examples

Models of the examples:

```python
class Order(bsonic.Model, collection="orders"):
    price: Attr[float]
    qty: Attr[int]
    total: Attr[float] = field(default=0.0)
    discount: Attr[float | None] = field(default=None)
    tier: Attr[str] = field(default="single")
    paid_at: Attr[datetime]
    shipped_at: Attr[datetime | None] = field(default=None)
    due_at: Attr[datetime | None] = field(default=None)
    customer: Attr[str]


class User(bsonic.Model, collection="users"):
    first: Attr[str]
    last: Attr[str]
    email: Attr[str]
    display: Attr[str] = field(default="")
```

| # | Python | MongoDB |
| --- | --- | --- |
| 1 | `Order.find(client, Order.price * Order.qty > 100)` | `{"$expr": {"$gt": [{"$multiply": ["$price", "$qty"]}, {"$literal": 100}]}}` |
| 2 | `Order.find(client, Order.shipped_at > Order.paid_at)` | `{"$expr": {"$gt": ["$shipped_at", "$paid_at"]}}` |
| 3 | `Order.find(client, Order.shipped_at < Order.due_at)` | `{"$expr": {"$and": [{"$gt": ["$shipped_at", null]}, {"$lt": ["$shipped_at", "$due_at"]}]}}`: a missing or null side matches nothing, as in filters |
| 4 | `Order.find(client, Order.shipped_at - Order.paid_at > timedelta(days=2))` | `{"$expr": {"$gt": [{"$subtract": ["$shipped_at", "$paid_at"]}, {"$literal": 172800000}]}}`, the duration in milliseconds as a `timedelta` field stores it |
| 5 | `Order.find(client, expr.year(Order.paid_at, timezone="Europe/Oslo") == 2026)` | `{"$expr": {"$eq": [{"$year": {"date": "$paid_at", "timezone": {"$literal": "Europe/Oslo"}}}, {"$literal": 2026}]}}` |
| 6 | `User.find(client, expr.lower(User.email) == text)` (`text = "$where"`) | `{"$expr": {"$eq": [{"$toLower": "$email"}, {"$literal": "$where"}]}}`: the text stays a value |
| 7 | `orders.update(order, Order.total.set(Order.price * Order.qty))` | `[{"$set": {"total": {"$multiply": ["$price", "$qty"]}}}, {"$set": {"updated_at": ...}}]`, a pipeline update |
| 8 | `Order.total.set(Order.price * Order.qty - Order.discount.if_null(0))` | `{"$set": {"total": {"$subtract": [{"$multiply": [...]}, {"$ifNull": ["$discount", {"$literal": 0.0}]}]}}}` |
| 9 | `Order.tier.set(expr.cond(Order.qty >= 100, then="bulk", otherwise="single"))` | `{"$set": {"tier": {"$cond": {"if": {"$gte": ["$qty", {"$literal": 100}]}, "then": {"$literal": "bulk"}, "else": {"$literal": "single"}}}}}` |
| 10 | `Order.due_at.set(Order.paid_at + timedelta(days=30))` | `{"$set": {"due_at": {"$add": ["$paid_at", {"$literal": 2592000000}]}}}` |
| 11 | `User.display.set(User.first + " " + User.last)` | `{"$set": {"display": {"$concat": ["$first", {"$literal": " "}, "$last"]}}}` |
| 12 | `User.email.set(expr.lower(expr.trim(User.email)))` | `{"$set": {"email": {"$toLower": {"$trim": {"input": "$email"}}}}}` |
| 13 | `orders.update_many(Order.shipped_at == None, Order.due_at.set(expr.date_add(expr.now(), 7, "day")))` | `[{"$set": {"due_at": {"$dateAdd": {"startDate": "$$NOW", "unit": "day", "amount": {"$literal": 7}}}}}]` |
| 14 | `.project(Line, total=Order.price * Order.qty)` | `{"$project": {"_id": 0, "total": {"$multiply": ["$price", "$qty"]}, ...}}` |
| 15 | `.group(expr.year(Order.paid_at), revenue=bsonic.sum(Order.price * Order.qty))` | `{"$group": {"_id": {"$year": "$paid_at"}, "revenue": {"$sum": {"$multiply": ["$price", "$qty"]}}}}` |

Example 2 needs no guard and example 3 does: below, under "Missing values".

## Typing

Checked first on a prototype, now on the real classes, which pyright, mypy and pyrefly agree on
([tests/typecheck/check_expr.py](../../tests/typecheck/check_expr.py), run by
`scripts/check_typing.py`):

* **Protocols of the value type, not the class.** A path is a `Path[T]` and an expression an
  `Expression[T]`; operators and functions take operands by what their values are, two protocols
  of the property type checkers already match paths by (`_bsonic_value_`): `_Of[V]` (values `V`,
  never `None`) and `_Value[V]` (`V` or `None`). So a `Path[int]` and an `Expression[int]` are both
  `_Of[int]`, and `_Of[float]` too, by the int-to-float promotion, while a `Path[int | None]` is
  only `_Value[int]`.
* **Arithmetic overloads by value type**, on a base class that paths and expressions share
  (`self` typed by the protocols, as `contains()` is today): `_Of[int]` with `int | _Of[int]` gives
  `Expression[int]`, `_Of[float]` with `float | _Of[float]` an `Expression[float]` (so
  `Order.price * Order.qty` is a float and `Order.qty * 2` an int), `Decimal` with `Decimal` or
  `int` a `Decimal`, `datetime + timedelta` a `datetime`, `datetime - datetime` a `timedelta`, `str
  + str` a `str`. The same overloads with `_Value` operands give `Expression[X | None]`. `str + int`,
  `str * 2` and `datetime * 2` match none, and all three checkers refuse them.
* **Nullability is tracked.** `Order.price - Order.discount` is an `Expression[float | None]`,
  since `$subtract` gives null for a null operand; `Order.total.set(...)` of it is refused, and
  `Order.discount.if_null(0)` makes it an `Expression[float]` (`if_null[V](self: _Value[V],
  default: V | _Of[V]) -> Expression[V]`).
* **`set()` takes the field's type**: `set(self, value: T | _Of[T])`, so `Order.count.set(Order.price
  * 2)` (a float into an int) and `Order.paid_at.set(Order.shipped_at)` (a nullable value into a
  required field) are refused, and a nullable field takes either.
* **Comparisons give `Condition`.** A path's comparisons take `T | _Value[T]` beside the value
  they take today, and numbers compare with any number (`Order.price > Order.qty`).
  `Expression[T]` is covariant, so its comparisons are overloads by value type (numbers, `Decimal`,
  `str`, `datetime`, `timedelta`) and a generic one for the rest: pyrefly solves a generic `self`
  and operand to their union, and would accept `Expression[str] > Expression[int]` through a
  generic overload alone (pyright and mypy refuse it); with the overloads by type, pyrefly refuses
  it for these types too.
* What it costs in the typing: mypy does not promote int to float inside a generic, so it sees
  overlapping overloads of `Expression[int]` and `Expression[float | None]` that pyright and pyrefly
  do not (one `# type: ignore[overload-overlap]` per operator in the module), and `__eq__` and
  `__ne__` carry the ignores that `Path` has today. Applications see none of them.
* Nested paths of embedded documents stay `Path[Any]` (api.md open question 2), so their
  arithmetic is `Expression[Any]` and checked when it is built, as their comparisons are.

## The first version's operators

| Group | Python | MongoDB |
| --- | --- | --- |
| Arithmetic | `a + b`, `a - b`, `a * b`, `a / b` | `$add`, `$subtract`, `$multiply`, `$divide`; `+` of strings `$concat` (flattened) |
| Numbers | `expr.mod(a, b)`, `expr.abs()`, `expr.round(x, places)`, `expr.floor()`, `expr.ceil()` | `$mod`, `$abs`, `$round`, `$floor`, `$ceil` |
| Missing values | `x.if_null(default)` | `$ifNull` |
| Conditions | `expr.cond(condition, then=..., otherwise=...)` | `$cond` |
| Dates | `expr.year()`, `month()`, `day()`, `hour()`, `minute()`, `second()`, `millisecond()`, `day_of_week()`, `day_of_year()`, `week()` (each with `timezone=`) | `$year`, ... |
| | `expr.date_add(d, amount, unit)`, `expr.date_diff(start, end, unit)`, `expr.date_trunc(d, unit)` | `$dateAdd`, `$dateDiff`, `$dateTrunc` |
| | `expr.now()` | `$$NOW` |
| Strings | `expr.lower()`, `upper()`, `trim()`, `concat(*parts)`, `substr(s, start, length)`, `str_len()` | `$toLower`, `$toUpper`, `$trim`, `$concat`, `$substrCP`, `$strLenCP` |
| Arrays | `expr.size(Order.lines)` | `$size` (of a missing array: 0, by `$ifNull`) |
| | `expr.sum_of(Order.lines, Line.qty * Line.price)` (added later: [ADR 0054](../adr/0054-sums-over-the-elements-of-arrays.md)) | `$sum` of `$map`, the element as `$$this` |
| Comparisons | `==`, `!=`, `<`, `<=`, `>`, `>=` of paths and expressions | `$eq`, ..., in `$expr` |
| Conditions in expressions | `Order.qty >= 100`, `&`, `\|`, `~` inside `expr.cond()` | `$gte`, `$and`, `$or`, `$not` |

Division and the remainder need care that Python's operators do not:

* **A zero divisor is an error of the command**, not of one document: `$divide` by zero fails with
  code 2 ("can't $divide by zero"; 4848401 in MongoDB 8.0's slot-based engine) and `$mod` with
  16610 (5733415 of a `Decimal`; 4848403 in the slot-based engine), so `Order.price / Order.qty > 10` in `find()` or `update_many()`
  fails as a whole on one document whose `qty` is 0. A constant zero divisor is refused when the
  expression is built; a divisor that may be zero takes a branch that never divides, which
  MongoDB does not evaluate:
  `expr.cond(Order.qty != 0, then=Order.price / Order.qty, otherwise=0.0)`. The guide says so.
* **`$mod` takes the sign of the dividend** (`-7 mod 3` is `-1`, where Python's `-7 % 3` is `2`), so
  it is `expr.mod()`, documented as MongoDB's remainder, rather than `%` of paths, which would
  read as Python's.

`expr.cond()` takes a `Condition`, as `find()` does, and compiles it as an expression. A
condition of a path and a value has the same meaning there as in a filter for the conditions that
translate exactly: comparisons, `==` and `!=`, `is_in()`, `not_in()`, `exists()` and
`not_exists()` of fields that are not arrays, `&`, `|` and `~`. The others (`contains()`, sizes,
patterns, `elem_match()`, text and geospatial conditions) match elements of arrays or need the
query engine, and raise `TypeError` in an expression.

## Values stay values

Rule 5 of api.md section 4.2, applied everywhere an expression is compiled:

* **Every constant is a `$literal`**, of what the field's codec stores: the constant beside a path
  is checked and encoded by that path's type (a `timedelta` in milliseconds, an enum as its value,
  a `date` as midnight UTC), the constant of a function by the type it takes. A string that
  starts with `$` and a document with `$` keys stay values, whatever the input.
* **Field paths come from paths only**: `"$price"` is written from `Order.price`, whose stored name
  bsonic declared; `bsonic.F()` takes a `LiteralString` and refuses names that start with `$`.
  `$$NOW` comes from `expr.now()`, and no other variable is written.
* **Arguments that MongoDB evaluates are values too**: a `timezone=` is a `$literal`, so a time zone
  from a request (`"$secret"`) is never a field path. Units are `Literal` strings, checked when the
  expression is built.
* No `$function`, `$accumulator` or `$where` (rule 7), and no regular expressions in expressions
  in the first version.

## Missing values, and what MongoDB compares

A filter compares a field with a value inside type brackets, and `{"a": {"$lt": 5}}` matches no
document whose `a` is null or missing. An expression compares across types in BSON order, where
null and missing come first: `{"$lt": ["$a", 5]}` holds when `a` is null. bsonic's comparisons of
expressions keep the meaning its filters have:

* `<`, `<=`, `>` and `>=` hold only where both sides have a value: where the side that must be the
  smaller one may be null or missing (its type is `X | None`), the expression adds
  `{"$gt": [side, null]}` (example 3). A required field is not guarded.
* `==` and `!=` treat null and missing alike, as `== None` in a filter does: an operand that may
  be null or missing is read through `{"$ifNull": [operand, null]}`, since `{"$eq": ["$a", null]}`
  is false for a missing `a`.
* In arithmetic, MongoDB's own rule holds: a null or missing operand makes the result null, which
  the result's type says (`Expression[float | None]`).

## Where conditions go

An expression condition is a `Condition`: it combines with `&`, `|` and `~` and goes wherever a
filter goes, `find()`, `count()`, `delete_many()`, `update_many()`, `update(condition=...)`,
and `Aggregation.match()` (change streams' `watch()` takes no conditions; a `$expr` there would read
the event's fields rather than the document's). MongoDB refuses `$expr` in some places, which
bsonic refuses first with `TypeError`: inside `elem_match()`, `pull()` and `where()`
(`$expr` reads the top-level document only), in the filter of an upsert (`update(upsert=True)`,
`get_or_create()`), and in a partial index's filter.

A comparison of two fields cannot use an index (MongoDB evaluates `$expr` per document; only
`$eq` of a field and a constant does). The guide says so, and that a condition on a field and a
value next to it (`(Order.status == "paid") & (Order.shipped_at > Order.paid_at)`) lets an index
narrow the documents first.

## Pipeline updates

An update whose actions hold an expression is sent as a pipeline (`update`'s `u` an array):

* `set(expression)` and `set(value)` go into one `$set` stage, where each expression reads the
  document as it was before the update (MongoDB evaluates a stage's fields on its input), and
  `remove()` into an `$unset` stage; bsonic's `updated_at` and `version` follow in the `$set` stage
  that raw pipelines get today. Values set beside expressions are `$literal`s, as in any
  expression.
* Other actions (`increment()`, `append()`, `pull()`, ...) are update operators, which a pipeline
  does not take, and are refused in such an update, naming their expression:
  `Order.qty.set(Order.qty + 1)` for an increment. Arrays have no expression form in the first
  version.
* Paths are those of fields and embedded documents: positional paths (`each()`, `where()`, an
  index) and paths through arrays are refused, since a `$set` stage reads `"lines.qty"` as the
  field of every element and `"tags.0"` as a field named `"0"`.
* **The field's type holds the result.** When the action is built, bsonic checks that the field's
  type holds the expression's: a `str` field refuses a number, a required field a result that may
  be null, an `int` field a `float`. An int result stored in a `float` or `Decimal` field stays an
  int, as MongoDB computes it: those fields read 32- and 64-bit integers (a `float` field those up
  to 2**53, which a double holds exactly, and refuses a larger one when the document is read, as
  it refuses such a value written by another client). No conversion is added, so the update
  stores what the expression gives. A field's bounds (`ge=`, `le=`, `gt=`, `lt=`, `min_length=`, `max_length=`) become guards, as
  for `increment()` today, but of `$expr`: the update's filter requires the bound of the
  expression's value, computed from the same document the update reads, so a guard that fails
  changes nothing and raises `ValidationError`. Other constraints and validators cannot be checked
  on a value the client never sees, and refuse an expression.
* **Rules across fields** (`@bsonic.validator`) run before an update whose actions all set values,
  on the instance as the update would leave it. With an expression bsonic cannot know the result,
  so they do not run, as for increments. Models with stored properties refuse a pipeline update of
  an instance, as they refuse a `raw_pipeline()` today (bsonic computes those from the document,
  and cannot compute an expression's value).
* **Through every write**: `update()` and `find_one_and_update()` of a repository, a model and an
  instance, `update_many()`, `BatchWriter.update()` (a pipeline is an update statement of
  `bulkWrite` like another) and transactions' `update()`, which share the compiler. `save()`
  writes the values an instance holds, never an expression: to compute a field from the stored
  document, `await order.update(Order.total.set(Order.price * Order.qty))` refreshes the instance
  from the result.
* **No upserts with expressions** in the first version: a pipeline has no `$setOnInsert`, which
  upserts fill missing fields with, and its guards (`$expr`) cannot be in an upsert's filter.

## The in-memory MongoDB

The query engine (`crates/bsonic-core/src/mql`) evaluates most of the first version:
`expression.rs` implements `$add`, `$subtract`, `$multiply`, `$divide`, `$mod`, `$abs`, `$floor`,
`$ceil`, the comparisons, `$and`, `$or`, `$not`, `$cond`, `$ifNull`, `$concat`, `$toLower`,
`$toUpper`, `$strLenCP`, `$size` and `$$NOW`, with the server's null handling, numeric promotion
and error codes; `$expr` in filters (refused in upserts and partial indexes, as the server does);
and the stages `$project`, `$set`/`$addFields`, `$unset` and `$group` that projections and groups
use. What it lacks:

* **Date parts and date arithmetic** (`$year` ... `$week`, `$dateAdd`, `$dateDiff`, `$dateTrunc`),
  **`$trim`, `$substrCP` and `$round`**: refused by name (`NotImplemented`), as it refuses every
  operator it does not implement. Date parts in UTC and fixed offsets are the next to add (a
  civil calendar of the epoch milliseconds, no time zone database); time zone names and the date
  arithmetic of months, weeks and bins follow with differential cases of their own. Until then,
  tests of those functions run on a server (`@pytest.mark.server`), and the guide says which
  functions the in-memory MongoDB refuses.

* **Pipeline updates** (built with the third pull request below): a `Kind::Pipeline` of the stages
  an update takes (`$addFields`/`$set`, `$project`, `$unset`, `$replaceRoot`/`$replaceWith`), which
  reuses the pipeline module's parsing and application of those stages, with the server's checks
  (`_id` unchanged, no other stage, the lite parse of the stages a command error) and upserts, which
  apply the stages to the document made of the filter's equalities. The `update/pipeline` group of
  `tests/mql_differential` checks it against MongoDB 7.0 and 8.0.

## Cost on the hot paths

Code without expressions must not pay for them:

* A path's comparison checks `isinstance(value, _Operand)` once before encoding (paths and
  expressions share the base), and `compile_update()` checks one flag per action; nothing else of
  conditions, filters or updates changes. Expressions compile to dicts once, when the condition or
  update is compiled, as conditions do.
* Measured before and after each pull request that touches those paths, on the wheel built with
  `--profile dist`: `scripts/benchmark.py` (it has no update rows: the pull request of pipeline
  updates adds one, an update of one field by id with `returning=False`, run on both sides) and a
  `timeit` of building and compiling a condition and an update of three actions, ADR 0012's
  measures. The pull requests give the numbers.

## Left out of the first version

* Array expressions (`$map`, `$filter`, `$reduce`, `$arrayElemAt`, `$in` of an array field), and
  pipeline forms of the array actions (`append()`, `pull()`): they need variables (`$$this`),
  which want a typed lambda form of their own. (`expr.sum_of()`, a `$sum` of a `$map`, came
  later: [ADR 0054](../adr/0054-sums-over-the-elements-of-arrays.md).)
* `$switch`, `$let`, type conversions
  (`$convert`, `$toDouble`, `$toString`), regular expressions in expressions (`$regexMatch`), set operators,
  `$mergeObjects`, window functions (`$setWindowFields`).
* Expressions in `find()`'s projections and sorts (`Query.project()`, sorting by a computed
  value): an aggregation does both.
* Upserts of pipeline updates, and expressions inside `elem_match()`.
* Expressions of fields with a codec (`EpochMillisCodec` datetimes, application codecs): bsonic
  knows their stored type only as BSON, so arithmetic and functions of them raise `TypeError`;
  comparing two such fields of the same codec, and `if_null()` of one, work.
* `%` of paths (MongoDB's remainder is `expr.mod()`), unary minus, and `abs()`/`round()` as Python's built-ins: they are `expr.abs()` and
  `expr.round()`, since `round()`'s typing differs between checkers.

## The pull requests

1. The expression types and compiler: `Expression`, the operators of paths, `bsonic.expr`, the
   compiled form (`Expression.to_expression()`, as `Condition.to_filter()`), its refusals, and
   integration tests that evaluate compiled expressions in a raw `$project` on a server and the
   in-memory MongoDB.
2. Conditions: comparisons of paths and expressions as `$expr`, the null rules above, and the
   refusals where MongoDB refuses `$expr`.
3. Pipeline updates: `set(expression)`, the pipeline compiler and guards, the in-memory MongoDB's
   pipeline updates with their differential cases, batches and transactions, and the benchmark's
   update row.
4. Projections and aggregation stages: expressions in `project()`, `group()` and the accumulators.
