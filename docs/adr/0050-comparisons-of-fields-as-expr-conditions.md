# 0050: Comparisons of fields and expressions are `$expr` conditions with the meaning of filters

Status: Accepted

## Context

A filter compares a field with a value. Comparing two fields (`shipped_at > paid_at`), or a value
computed from fields (`price * qty > 100`), takes MongoDB's `$expr`, which bsonic only took raw
(`raw_filter()`), so its values could become field paths and its comparisons meant something other
than a filter's: an expression orders null and missing before every value, so `{"$lt": ["$a", 5]}`
holds where `a` is null, and `{"$eq": ["$a", null]}` is false where `a` is missing. MongoDB refuses
`$expr` in the query of an upsert, inside `$elemMatch` and the array filters of updates (it reads
the top-level document) and in a partial index's filter.
[ADR 0049](0049-typed-aggregation-expressions.md) added the typed expressions;
[docs/design/expressions.md](../design/expressions.md) is the design.

## Decision

* **A comparison whose other side is a path or an expression is a condition**: `==`, `!=`, `<`,
  `<=`, `>` and `>=` of a path with a path or an expression, and of an expression with anything,
  compile to `{"$expr": {op: [left, right]}}`. A comparison of a path and a value stays the filter
  it was, which an index can serve. These conditions combine with `&`, `|` and `~`, go wherever a
  condition goes, and `expr.cond()` takes them.
* **They keep the meaning of filters.** `<`, `<=`, `>` and `>=` hold only where both sides have a
  value: where the side that must be the smaller one (the left of `<`, the right of `>`) may be
  null or missing, `{"$gt": [side, null]}` is added. `==` and `!=` treat null and missing alike, as
  `== None` does in a filter: where both sides may lack a value, each is read through
  `{"$ifNull": [side, null]}`. A side may lack a value when its type is `X | None`, or a document
  or dict above it may lack it. `None` is a constant of `==` and `!=` only.
* **Constants are `$literal`s** of what the other side stores; a number beside a number of another
  type is a literal of its own type, as MongoDB compares numbers by value. Types that do not mix
  (`float` and `str`) are refused, by type checkers and by bsonic when the condition is built.
* **bsonic refuses `$expr` where MongoDB does**, with `TypeError`: `elem_match()` now compiles its
  conditions when it is built (as `pull()` and `where()` did), so a comparison of an element's
  fields is refused there; `join()` refuses `$expr` in its conditions, which go in an `$elemMatch`
  (its message names comparisons of fields); partial index filters refuse every operator they do not take; and an
  upsert's filter (`update(upsert=True)`, `update_many(upsert=True)`,
  `find_one_and_update(upsert=True)`) is refused when the write is planned, before anything is sent.

## Consequences

* Comparisons of fields read every document that the rest of the filter leaves: the guide says so,
  and that a condition on a field and a value beside one narrows the documents through an index
  first.
* `Path.__eq__` and the ordering operators take paths and expressions in their overloads (by the
  value protocols, numbers with numbers), and `Expression` has the comparison operators, so it
  hashes by identity.
* `tests/integration/test_expr.py` checks on a server and the in-memory MongoDB, on documents where
  the fields are null and where they are missing, that each comparison matches what it should through
  `find()`, `count()` and `Aggregation.match()`, and that writes select by them.
