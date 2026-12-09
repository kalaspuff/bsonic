# 0054: Sums over the elements of arrays: `expr.sum_of()`

Status: Accepted

## Context

Typed expressions ([ADR 0049](0049-typed-aggregation-expressions.md)) refuse paths through arrays,
since an expression reads `Order.lines.qty` as the list of the elements' values. A value computed
from each element of an array of embedded documents, an order's total `sum(line.qty *
line.unit_price) + fee`, had no typed form: the queries guide showed a raw pipeline, and all three
agents of the third agent-usability trial (#368, #369) wrote one, whose paths, constants, field
type and bounds bsonic checks nothing of. [docs/design/expressions.md](../design/expressions.md)
left array expressions out of the first version, since they need variables (`$$this`).

MongoDB computes such a value with `$map`, whose `in` reads each element as `$$this`, inside
`$sum`, which in its one-operand form adds the numbers of an array and counts nothing else (a null
or missing value, a string). `$map` of a null or missing array is null, and `$sum` of null is 0.

## Decision

* **`expr.sum_of(array, value)`** is `{"$sum": {"$map": {"input": array, "in": value}}}`: the
  sum of a value computed from each element. `expr.sum_of(array)` is `{"$sum": array}`, the sum of
  a list of numbers. It is an `Expression` like the others, so it goes in `set()`, comparisons
  (`$expr`), `project()`, `group()` and the accumulators, nested in arithmetic and `cond()`.
* **The value reads the element.** Its paths are the element class's own (`Line.qty`, relative
  paths, as `elem_match()` reads them), or those of the element that a function receives
  (`lambda line: line.qty * line.unit_price`), and both compile under `$$this`. A path of the
  document that holds the array is refused (`sum_of(Order.lines, Line.qty) * Order.rate` reads it
  outside), as are a path of another class, through an array inside the element (sum it with a
  `sum_of()` of its own, which may nest: `$$this` is the innermost element), of an outer
  function's element inside a nested one (which `$$this` would read as the inner element), by
  position, a field that two members of a union of documents declare with different types
  (`$$this.qty` reads every element, whichever member it is), and a field of a subclass of the
  elements' class that the class does not declare (`Cat.lives` of a `list[Animal]`: an element of
  another subclass may store `lives` with another type). These are checked when `sum_of()` is
  called; a relative path anywhere else is refused where it is compiled, as before.
* **What an element lacks is missing, as at the top level.** A field is missing in an element that
  is `None` (a `list[Line | None]`) or of a member of a union that does not declare it. The element
  scope's `missing()` says so, and the value gets the guards a top-level path whose document may
  lack it gets: `<` and `<=` hold for no missing value (`$gt` null first), `==` and `!=` read
  missing as null, `size()` counts 0 of a missing array (`$ifNull`), and `str_len()`, which
  `$strLenCP` fails on a missing string, is refused unless `if_null()` gives a default. These are
  decided where the value is compiled in the scope, which `sum_of()` does when it is called.
* **Numbers only, and never `None`.** The values (or the array's elements) are `int`, `float` or
  `Decimal`, and the sum is of their type, as `$sum` gives it: an `Expression[float]` of floats.
  Null and missing values count nothing (as `$sum`, and SQL's `SUM`, have it), and a null, missing
  or empty array sums to 0, so the result is never `None` and a field that takes no `None` holds
  it. Type checkers take the value's type from its overloads (`_Value[int]`, `_Value[float]`,
  `_Value[Decimal]`) and the element's from the list field (`_Elements[E]`, the function's
  `Path[E]`).
* **A function's sum is `Expression[Any]` to type checkers.** The fields of the element a
  function receives are `Path[Any]` to them (`Path.__getattr__` cannot name the element class's
  field types), which matches every overload: pyright took the first (`Expression[int]`, of a sum
  of floats too, which `set()` of an int field then took) and mypy and pyrefly gave `Any`. The
  function form's overload comes first and gives `Expression[Any]` to all three, whatever the
  function returns; `sum_of()` checks the value's type when it is called, and `set()` and
  comparisons when they are built. The class's paths (`Line.qty * Line.price`) are typed.
* **Aggregations** check the array as they check other paths, and refuse one that `unwind()` made
  one element in each document (`$map` of a document fails the command). The value's paths are the
  element's, which the stage's checks of the documents' paths (`_Shape`) never see: `_Mapped`
  exposes only the array as its child, and `$sum` joins the operators whose value is never null.
* **`map()`, `filter()`, `any()` and `all()` wait.** `sum_of()` covers what the trial needed. A
  typed `map()` makes an array whose element type is computed (`Expression[list[float]]`), which
  `set()` into list fields, `size()` and the accumulators would then have to type and check;
  `filter()` and `any()`/`all()` need the conditions of an element as expressions (`$filter`'s
  `cond`, `$anyElementTrue` of a `$map`), which `elem_match()` covers in filters today. A `where=`
  of `sum_of()` (the sum of the elements that match) is the likely next step. The element scope
  (`_ElementScope`) is what each of them would compile their values in.
* **Messages are made only on failure.** Arithmetic and comparisons named their operands with an
  eager `repr()`, which compiles an expression: building an update of `sum_of(...) + fee` paid
  for it twice. Their `what` is now a `_Text` made when an error shows it, which
  `TypeSpec.encode()` already takes.

## Consequences

* The in-memory MongoDB already evaluated `$map`, `$$this` and `$sum` of an array; the
  differential cases of what `sum_of()` sends (products of element fields, null, missing and empty
  arrays, decimals, nested maps, conditions of elements, a pipeline update) pass against 7.0 and
  8.0.
* The queries guide's raw recipe for an order total is `Cart.total.set(expr.sum_of(Cart.lines,
  CartLine.qty * CartLine.price) + fee)`, which type checkers check and whose field bounds are
  guards.
* Building and compiling an update that sets `expr.sum_of(Cart.lines, Line.qty * Line.price) +
  Cart.fee` takes 19.3 + 7.1 µs, against 8.4 + 3.6 µs for `Cart.subtotal + Cart.fee`; an update of
  one document with ten lines takes 287 µs against 243 µs on a standalone MongoDB 9.0 (175 against
  138 µs in memory). The lazy messages took building the plain update from 12.9 to 8.4 µs (`timeit`,
  best of five runs of 20,000, on two pinned cores of the sandbox).
