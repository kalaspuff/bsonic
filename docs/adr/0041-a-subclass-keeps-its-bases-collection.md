# 0041: A subclass keeps its base's collection; the same shape in two collections is an abstract base

Status: Accepted

## Context

`class Draft(Article, collection="drafts")` is refused when the class is created: a subclass of a
stored model is one of its polymorphic members ([ADR 0014](0014-repositories.md) and the
polymorphic models of the modeling guide), so it shares the base's collection and tells its
documents apart by `entity=`. Applications moving from ODMs where a subclass can name another
collection ([issue 186](https://github.com/kalaspuff/bsonic/issues/186)) keep a second model of the
same shape (drafts, an archive, a staging copy) declared as a subclass of the first, and asked for
the same: a separate, non-polymorphic model that inherits fields, validators, hooks, indexes and
`repository=`.

## Decision

* **A subclass cannot name a collection, and the error shows the way out**: declare the shared part
  on an abstract base (`class ArticleBase(bsonic.Model, abstract=True)`) and derive a model of each
  collection from it. The abstract base already gives both models its fields, validators, hooks,
  `Index` attributes and field options, `repository=` and the other options, and each model creates
  its own indexes in its own collection (tested for native and pydantic models). The modeling guide,
  the moving guide and the usage guide document the pattern.
* **No `polymorphic=False` keyword.** A subclass that named its own collection would be an `Article`
  to Python (`isinstance`, a function that takes an `Article`, a `Ref[Article]` field given a
  draft) and a different collection to bsonic (the queries, the references, the delete rules and
  the change streams of `Article` never meet it). Every place that walks the subclasses of a model
  (the indexes, the repositories' scope, the delete rules' reach, the entities of a plan, the routes of
  change streams, `lookup`) would have to stop at the collection boundary and each reference check
  would have to compare collections as well as classes: one place that forgot would read or write the
  wrong collection with no error. With an abstract base, a `Draft` is not an `Article`, and all of
  those follow from the classes alone.

## Consequences

* Moving an application means moving the shared part of the original class to an abstract base; the
  original keeps its name, collection and ids, so no import changes. Code that accepted both
  (`isinstance(x, Article)` for drafts) takes the base's type, or a `Protocol`.
* If a design needs a model that really is one of another's kind and lives in another collection,
  the answer remains the abstract base: it is the base that they are instances of.
