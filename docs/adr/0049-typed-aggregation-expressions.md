# 0049: Typed aggregation expressions: arithmetic of paths and the functions of `bsonic.expr`

Status: Accepted

## Context

Conditions compare a field with a value and update actions change a field by a value
([ADR 0012](0012-typed-paths-compiled-against-the-schema.md)). Everything that computes from the
fields of a document (comparing two fields, an update that sets a total from a price and a
quantity, a computed field of a projection, a conditional value) goes through MongoDB's aggregation
expressions, which bsonic only took raw (`raw_filter()`, `raw_update()`, `raw_pipeline()`). Raw
expressions lose the fields' types and the rule that values stay values: inside an expression, a
string that starts with `$` is a field path. [docs/design/expressions.md](../design/expressions.md)
is the design; this ADR records the expression types and their compiler, which conditions, pipeline
updates and aggregation stages then take.

## Decision

* **`bsonic.Expression[T]`**, a typed tree of aggregation operators. Arithmetic of paths and
  expressions builds them (`Order.price * Order.qty` is an `Expression[float]`: `+`, `-`, `*`, `/`;
  `+` of strings is `$concat`, `datetime ± timedelta` a `datetime`, `datetime - datetime` a
  `timedelta`), and so do `path.if_null(default)` and the functions of the module `bsonic.expr`:
  `cond()`, the date parts, `date_add()`, `date_diff()`, `date_trunc()`, `now()`, `lower()`,
  `upper()`, `trim()`, `concat()`, `substr()`, `str_len()`, `abs()`, `floor()`, `ceil()`, `round()`,
  `mod()` and `size()`. They are functions rather than methods of paths, since a method of paths
  hides a field of the same name (`Car.specs.year`); only `if_null()` is a method.
* **Types follow the values.** Paths and expressions share a base class whose operators are
  overloads by value type, with `self` typed by protocols of the value (`_Of[V]`: never `None`;
  `_Value[V]`: maybe), so numbers stay numbers (`int * int` an `int`, `float * int` a `float`), a
  nullable operand makes a nullable result until `if_null()`, and `str + int` matches no overload
  in pyright, mypy or pyrefly. `Expression` is covariant in `T`. bsonic refuses the same
  combinations at runtime, with bools, `None` and fields with a codec (whose stored type bsonic
  knows only as BSON), when the expression is built. Each expression keeps the `TypeSpec` of its
  result, which encodes the constants compared with it or set beside it.
* **Constants are `$literal`s** of what the value beside them stores (a `timedelta` in
  milliseconds, an enum as its value), and so is a `timezone=`; field paths come from paths only,
  and `$$NOW` from `expr.now()`. Units and weekdays are checked against MongoDB's names.
* **Paths that an expression would read otherwise than their type says are refused**: through an
  array (read as the list of the elements' values), by position (`tags.0` is read as a field name),
  of elements (`each()`, `where()`, `elem_match()` functions) and relative to an embedded document
  class. `_Context.operand()` checks them, so that aggregation stages can check them their own way.
* **`cond()` takes conditions with the meaning they have in filters.** Comparisons, `is_in()`,
  `not_in()`, `exists()` and `not_exists()` of fields that are not arrays, with `&`, `|` and `~`,
  compile to expressions that match exactly what the filter matches: `<` and `<=` of a nullable
  field require a value (`{"$gt": [field, null]}`; an expression orders null first), and `==`,
  `!=`, `$in` read a missing field as null. Other conditions raise `TypeError` when `cond()` is
  called.
* **`%` is not an operator of paths.** MongoDB's remainder takes the sign of the dividend, unlike
  Python's, so it is `expr.mod()`. A constant zero divisor of `/` and `expr.mod()` is refused when
  built, since `$divide` (error 2) and `$mod` (16610) fail the whole command.

## Consequences

* `expression.to_expression()` gives the compiled form; the next changes send expressions as
  conditions (`$expr`), pipeline updates and aggregation stages.
* The in-memory MongoDB evaluates arithmetic, `$ifNull`, `$cond`, comparisons, `$concat`,
  `$toLower`, `$toUpper`, `$strLenCP`, `$abs`, `$floor`, `$ceil`, `$mod`, `$size` and `$$NOW`, and
  refuses the date functions, `$trim`, `$substrCP` and `$round` by name: their tests run on a
  server (`tests/integration/test_expr.py`), which also checks that every translated condition of
  `cond()` matches what `find()` matches, on both.
* mypy does not promote int to float inside a generic, so it sees overlapping overloads in
  `expressions.py` that pyright and pyrefly do not; applications see none of it. pyrefly solves a
  generic `if_null()` default to a union, so it accepts a default of another type, which bsonic
  refuses at runtime.
* Nothing changes for code that builds no expression: paths gain methods of a base class and no
  state (`__slots__ = ()`).
