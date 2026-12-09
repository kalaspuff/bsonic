# 0052: Expressions in aggregation stages: `project()`, `group()` and the accumulators

Status: Accepted

## Context

The aggregation builder ([ADR 0024](0024-model-aggregations.md)) takes paths where MongoDB takes
expressions: the value of a projected field, the key of a group, the operand of an accumulator.
A computed value (a line's total, the year of a date, a name in capitals) needed a raw stage.
[ADR 0049](0049-typed-aggregation-expressions.md) added typed expressions, which compile against
the paths of a model; [docs/design/expressions.md](../design/expressions.md) planned them for the
builder, its fourth pull request.

## Decision

* **Where a stage takes a path, it takes an expression** (amending [ADR 0024](0024-model-aggregations.md)). `project(Model, field=expression)` computes
  a field of the result model, `group(expression)` (or a mapping of names to paths and
  expressions) groups by its value, and `count()` aside, the accumulators take an expression where
  they take a path: `bsonic.sum(Order.price * Order.qty)`. Their overloads take `Path[V] |
  Expression[V]`, so the accumulator's type follows the expression's.
* **Paths in an expression are checked for the documents at their stage**, as the stage's own
  paths are: a path of a looked-up model is read in the field the lookup added once it is
  unwound, a path through an array once that array is unwound, and positions are refused. The
  builder's context (`_Shape`) gives expressions its own reading of a path, which comparisons in
  `match()` ([ADR 0050](0050-comparisons-of-fields-as-expr-conditions.md)) use too.
* **The result model holds the values.** A projected field's type must hold the expression's
  values, as for `path.set(expression)` ([ADR 0051](0051-pipeline-updates-of-computed-values.md)),
  and `None` where the expression may be `None` (pointing to `if_null()`); fields of types bsonic
  cannot judge (`Any`, unions, codecs) take any. A group's `_id` and an accumulator's value fill the
  fields of `into()` as a path's do: `sum()` of a float expression a `float` field, an `_id` that
  may be `None` a field that holds `None`.
* **A field that `unwind(preserve_empty=True)` left out reads as missing** in what follows, which a
  path's type does not say: a projection of an expression over it needs a field that holds `None`
  (or an `if_null()`), and a comparison guards it as it guards a nullable side, so that `<` holds
  only where both sides have a value, as in a filter. A default of `if_null()` covers its operand.
* **Values stay values**: the constants of expressions are `$literal`s, as everywhere.

## Consequences

* `push()` and `add_to_set()` of an expression add its value where it is `None` too, where a path
  adds nothing for a missing field: `into()` refuses a list field whose elements cannot be `None`
  where the expression may be (by its type, or by an earlier `unwind(preserve_empty=True)`).
  `upper()`, `lower()` and `substr()` give `""` for a missing string, and count as never `None`.
* The in-memory MongoDB evaluates these stages with the operators it implements; date parts,
  `trim()`, `substr()` and `round()` need a server, as in other expressions.
* Sorting by an expression, and expressions in a query's projection, stay left out (the design's
  "Left out of the first version").
