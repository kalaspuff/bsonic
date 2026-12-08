# 0051: Pipeline updates of values that MongoDB computes: `path.set(expression)`

Status: Accepted

## Context

An update action sets a field to a value bsonic checks and encodes
([ADR 0012](0012-typed-paths-compiled-against-the-schema.md)). A value computed from the document
being updated (a total from a price and a quantity, an upper-cased name, a date 30 days after
another) needs MongoDB's pipeline-style update, whose stages are aggregation expressions, which
bsonic took only raw (`raw_pipeline()`), and which the in-memory MongoDB refused.
[ADR 0049](0049-typed-aggregation-expressions.md) added typed expressions and
[ADR 0050](0050-comparisons-of-fields-as-expr-conditions.md) their comparisons;
[docs/design/expressions.md](../design/expressions.md) is the design.

## Decision

* **`path.set(value)` takes a path or an expression** (`Order.total.set(Order.price * Order.qty)`),
  and an update that holds one is sent as a pipeline: one `$set` stage of every `set()`, whose
  expressions all read the document as it was before the update, then one `$unset` stage of every
  `remove()`; values set beside them are `$literal`s, and bsonic's `updated_at` and `version` come
  in a last `$set` stage, as for raw pipelines. An update without an expression stays a document of
  update operators, decided by one check of each action.
* **The field's type holds the values.** The overloads of `set()` take `T | _Of[T]` (and ints for
  `Decimal` fields), so pyright, mypy and pyrefly refuse a float into an `int` field or a value that
  may be `None` into a field that takes none; bsonic refuses the same when the action is built, and
  an expression of any type into a typed field. An int stays an int in a `float` or `Decimal` field
  (which read ints): no conversion is added. A result that may be `None` is stored as `set(None)`
  stores it: wrapped in `{"$ifNull": [value, "$$REMOVE"]}` for a field with `store_none=False`, and
  in `{"$ifNull": [value, null]}` for every other field (a missing operand would otherwise leave
  the key out, which `exists()` tells from a null, and which a field whose default is not `None`
  reads as that default).
* **Bounds become guards; other checks refuse.** `ge=`, `gt=`, `le=`, `lt=` and the lengths of
  strings become a condition of the update's filter on the computed value (`$expr`), so an update
  out of bounds matches nothing and raises `ValidationError` (`update_many()` leaves the document);
  `None` passes them. Validators, `pattern=`, `subtype=`, pydantic constraints and codecs refuse an
  expression, since bsonic never sees the value. A field of an embedded document keeps the guard
  that its document exists.
* **A pipeline takes `set()` and `remove()` only.** Increments, array actions, `raw_update()`,
  positions and paths through arrays (which a stage reads as field names or lists) are refused beside
  an expression, with the expression form of an increment in the message. Upserts refuse a pipeline
  (it has no `$setOnInsert` to complete the inserted document), and so do instance updates of models
  with stored properties. Rules across fields do not run before such an update, as for increments.
* **The in-memory MongoDB runs pipeline updates** (amending [ADR 0019](0019-in-memory-mongodb.md), which left them for later) of the stages an update takes (`$set`/`$addFields`,
  `$project`, `$unset`, `$replaceRoot`/`$replaceWith`), whose result replaces the document as the
  server's `PipelineExecutor` does: `_id` may not change, the same bytes change nothing, `$$NOW` is
  the time of the command, upserts run the stages on the filter's equalities, other stages fail
  with `InvalidOptions` (72), and the lite parse of the stages fails the command. The
  `update/pipeline` differential cases check it against MongoDB 7.0 and 8.0.

## Consequences

* Every write that takes update actions takes these: `update()` and `find_one_and_update()` of a
  repository, a model and an instance, `update_many()`, a query's `update()`, `BatchWriter.update()`
  and a transaction's `update()`.
* `CompiledUpdate.update` is a document of operators or a list of stages; the code that reads it
  checks which.
* `scripts/benchmark.py` measures an update of one field by id, by `$inc` and by a computed value.
