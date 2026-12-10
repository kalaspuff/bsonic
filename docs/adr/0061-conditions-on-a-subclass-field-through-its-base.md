# 0061: Conditions on a subclass's field through a query of its base

Status: Accepted

## Context

The subclasses of a polymorphic model share its collection ([ADR 0041](0041-a-subclass-keeps-its-bases-collection.md)),
and two of them may declare fields of the same name and different types: `Dog.toy: Ref[Ball]` and
`Cat.toy: Ref[Mouse]`. A query of the base takes the paths of its subclasses, and
`Pet.find(Dog.toy == Ref(Ball, 1))` compiled to `{"toy": 1}`, which says nothing of the entity: it
found the cat whose mouse 1 it is, `update()` and `delete()` through that query changed and deleted
it, and `join(Dog.toy, Ball.color == "red")` returned it, its toy unloaded, since the `$lookup` of
balls matched the mouse's id (#436). Unions of references (`Ref[A] | Ref[B]`) store the model's
name and were not affected.

## Decision

* **A condition on a field that a subclass declares means that subclass's field.** In a query of a
  model, each condition on the path of a strict subclass whose field the subclass declares (not the
  query's model or one of its bases) carries the type attribute beside it: `{"toy": 1, "kind":
  {"$in": ["dog"]}}`, the entities of the class that declares the field and of its subclasses
  (those created later too). The class that declares a field is the most basic class that has it
  with the same type, as for `join()` and `fetch()` (ADR 0042): a field of an intermediate class
  (`Mammal.legs`, reached as `Dog.legs`) is every mammal's, and a subclass that declares a base's
  field again with another type declares a field of its own.
* **Where the condition stands.** The scope goes on each leaf condition (a comparison, `is_in()`,
  `elem_match()`, a size bound, `near()`, a comparison of expressions, which takes the scopes of
  every path it reads, the narrowest where one class is another's subclass), not on the whole
  filter: `(Dog.toy == x) | (Cat.toy == y)` keeps each side's entities, and `~(Dog.toy == x)`
  negates the condition with its entity, so it finds every pet but a dog with that toy. `Dog.toy !=
  x` is a condition on dogs' toys, the dogs whose toy is another: `!=` and `~(==)` differ here, as
  "a dog whose toy is not x" and "not a dog whose toy is x" do.
* **Everywhere a condition goes**: `find()` and its reads, counts and `exists()`, `update()`,
  `delete()` and the other writes through the query, `update_many()`, `delete_many()`,
  `find_one_and_*()`, the guards of update actions, aggregation `match()`es. A `join()` with
  conditions on such a path keeps the entities of the class that declares it (its `$match` before
  the lookups), and an aggregation's `lookup()` of it keeps what it found for those entities only
  (an empty list for the others). `fetch()` assigned references only to instances of the declaring
  class already.
* **What stays as it was**: conditions on the fields the query's model declares or inherits, the
  queries of the subclass itself (whose repository is scoped already), `bsonic.F()` paths (the
  stored field, whatever the entity: the way to ask for it), `to_filter()` (no query model),
  every model without subclasses, and subclasses whose hierarchy sets no `entity=` (their documents
  store no type attribute, and their repository has no scope either).
* **Cost.** The scope is found once per path and query model, and again after a model class is
  created (the token of `bsonic._delete_rules`); a condition on the query model's own path pays an
  identity test. Compiling `User.name == x` of a model without subclasses measured the same as
  before (1.565 µs and 1.579 µs, medians of eight alternating processes); in a query of the base,
  a condition on an inherited path costs 0.15 µs more and a scoped one 0.22 µs more.

## Alternatives considered

* **Scope only `join()` and `fetch()`** and leave filters as they are: a join would differ from the
  filter it is built from, and `update()` and `delete()` through the base would still change the
  other subclasses' documents.
* **Document it** (a condition matches the stored field, whatever the entity; query the subclass to
  be sure): the path names the class, and a write through the base that reaches documents of
  another type is data loss that nothing warns of.
* **Scope the whole filter** (the type attribute once, at the top): `(Dog.toy == x) | (Cat.toy ==
  y)` would need both entities and `~` would keep only dogs; scoping each condition keeps what each
  says.
* **Refuse subclass paths in a query of the base**: the subclass's own query is not the same read
  (it leaves out the other entities, which `|` and `~` include), and the paths of fields that the
  base declares, reached through a subclass, are common and meant.

## Consequences

`Pet.find(Dog.toy == x)` finds fewer documents than in 0.5.0 where other subclasses store a field
of the same name; the changelog's upgrade note says so. Update actions on a subclass's field through
a query of the base (`Pet.find(...).update(Dog.toy.set(x))`) are not scoped by this decision: they
would set the field on every document the filter finds, so they are refused before any I/O, with a
`ValueError` that points to the subclass's repository (`client.model(Dog)`; issue #454). One rule,
even where the filter already narrows to that subclass: scoping the update's filter by the actions'
classes instead would make actions on two subclasses' fields match nothing, silently.
