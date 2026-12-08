# 0024: Model aggregations are immutable builders whose paths follow the documents of each stage, with results decoded by result models' plans

Status: Accepted, amended by [0025](0025-in-memory-collations.md),
[0026](0026-a-default-client-for-model-calls.md) (a model result's `save()` uses the current client) and
[0052](0052-expressions-in-aggregation-stages.md) (stages take typed expressions where they take paths)

## Context

[api.md](../design/api.md) section 9 and its open question 6 set the scope of the aggregation
builder of 0.1.0: `match`, `sort`, `skip`, `limit`, `project(Model)`, `unwind`, `group` with
the usual accumulators, `lookup` between models, and raw stages for the rest, with results
decoded into a typed result model and every constant a `$literal`. It left open how paths are
checked once a stage changes the documents' shape, what the results are before a result model
is named, what `into()` checks, how lookups and polymorphic models combine, which names the
accumulators take, what the in-memory MongoDB must run, and whether results are bound to a
repository.

## Decision

* **Entry points.** `client.model(User).aggregate()` and `User.aggregate(client)` (a
  reserved name of models, as `find` is) return an `Aggregation[dict[str, Any]]`; a raw pipeline
  may start it (`aggregate(bsonic.raw_pipeline([...]))`). An aggregation is immutable: each
  method returns a new one, and nothing is sent until it is read.
* **Paths follow the documents of each stage.** The builder keeps a shape: the aggregation's
  model at first, the result model after `into()` and `project()`, and none after `group()`,
  where only `bsonic.F("name")` paths compile until `into()` declares the groups. A path of
  another model is refused when the stage is built, saying which documents are there. A
  model's `lookup()` lets its paths name the documents it added (`Order.total` is
  `orders.total`), and makes them ambiguous when the model is looked up twice.
* **Expressions do not read arrays by accident.** `match()` and `sort()` compile paths as
  queries do, where a path through an array matches any element. `group()`, `project()` and
  `unwind()` put paths in expressions, which read a path through an array (and the list a
  lookup added) as the list of the elements' values, so `$sum` would add no number. Those
  paths are refused until `unwind()` made the array one element; `F()` paths are the escape.
* **Results are dicts until a result model is named.** `into(Model)` and `project(Model)`
  decode each result with the model's Rust plan straight from the raw batches, as reads do
  (exactness, upgrades, `after_load` hooks, `on_decode_error`). Result models are
  `bsonic.Document`, `bsonic.Model` and pydantic models. `into()` is a declaration, not a stage,
  and may come anywhere: its paths then sort and match the results.
* **`into()` checks what it can.** After `group()` and `project()` the builder knows the
  documents' fields: every required field of the result model (by stored name or a read name)
  must be among them, an accumulator must fill a field whose type can hold its value (`avg()` a
  `float`, `push()` a list, `count()` a number), and a model that forbids undeclared keys must
  not get others. After raw stages and before any such stage, nothing is checked; decoding
  checks each result.
* **Results are not stored documents.** A `bsonic.Model` result is not bound to a repository:
  `save()` raises `RuntimeError`. An aggregation reads; writing what it computed is the
  caller's decision.
* **Accumulators are typed functions.** `bsonic.count()`, `sum()`, `avg()`, `min()`, `max()`,
  `first()`, `last()`, `push()` and `add_to_set()` return `Accumulator[T]`, with `T` from the
  path's type: `sum()` and `avg()` take paths of numbers (and `sum()` of `timedelta`s), `first`,
  `last` and `push` also a model class for the whole document. `sum`, `min` and `max` are
  exported for `bsonic.sum(...)` but left out of `__all__`, so that `from bsonic import *` keeps
  Python's builtins.
* **Lookups are equality joins in one database.** `lookup(Model, local=..., foreign=...,
  into="name")` emits `$lookup` with `localField` and `foreignField`; a model stored in another
  database is refused, as `$lookup` cannot read it. A subclass of a polymorphic model keeps its
  own entities with a `$filter` of the added list by the type attribute; an aggregation of a
  subclass starts with the `$match` of its entities, merged into the first `$match`, or put
  right after a raw stage that MongoDB takes only first (`$geoNear`, `$search`, ...).
* **Values stay values.** Conditions compile as queries' do; `project()` constants are checked
  by their field and sent as `$literal`; `let()` variables are `$literal`s for raw stages; names
  of accumulators, lookups and unwind indexes are checked as keys. Raw stages are sent as given.
* **The in-memory MongoDB runs what the builder emits**, and refuses by name the two options it
  lacks: `let` variables and collations other than the simple one. Tests that need them run on
  a server (`@pytest.mark.server`). (`let` variables run there since [issue
  #44](https://github.com/kalaspuff/bsonic/issues/44); collations stay refused, [ADR
  0025](0025-in-memory-collations.md).)
* **One span per read.** `all()` runs in a `User.aggregate` model span, the parent of its
  `aggregate` and `getMore` commands ([ADR 0016](0016-observability.md)).

## Consequences

* A pipeline built with the builder fails when it is built, not on the server, for a path that
  names no field of the documents there, an accumulator its result field cannot hold, or a
  required field nothing fills.
* An expression over an array's elements needs an `unwind()` (or a raw stage), even where
  MongoDB's array semantics would have been wanted.
* `group()`, `unwind()`, `lookup()` and `stage()` return `Aggregation[dict[str, Any]]`: type
  checkers know the result model from `into()` and `project()` only.
* The in-memory MongoDB learns `let` variables and collations in a later change; until then a
  test of an aggregation that uses them needs a server. (It learned `let` variables; collations
  stay refused, [ADR 0025](0025-in-memory-collations.md).)
