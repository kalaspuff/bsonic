# 0060: Joins, lookups and GraphQL unions of a union of references

Status: Accepted (amends [0056](0056-a-reference-to-one-of-several-models.md), which refused them)

## Context

[ADR 0056](0056-a-reference-to-one-of-several-models.md) stores `Ref[Post] | Ref[Photo]` as
`{"model": name, "id": id}` and refused what reads the targets with a `$lookup` (`join()`, an
aggregation's `lookup()`), `strawberry.auto` of such a field, and the union in a plain pydantic
model that a model embeds (#387). `fetch()` loads the targets, but filtering by a field of the
target (comments on photos taken in Oslo), counting per target in an aggregation, and a GraphQL
schema that shows the target as an object each took code of the application's own, and the plain
pydantic models that hold an embedded document's references could not hold a union at all.

## Decision

* **One `$lookup` per member.** A `$lookup` reads one collection, so `join()` of a union path looks
  up each member's collection in turn, by `<path>.id` against `_id` (in each a polymorphic member's
  scope, `_type` among its entities), and keeps a found document only if a reference names it by
  its model and its id together: a `$filter` of the found documents whose `{"model": name, "id":
  _id}` is among the references at the path (the name a `$literal`; one `$filter` per level of
  lists between the document and the reference, since `$in` compares one level). Two models whose
  documents share an id (`int` ids of both) are told apart; a `$lookup` by the id alone would find
  both.
* **The conditions of a `join()` are on one member**, the one whose fields they name, and the
  `$match` keeps the documents whose references to that member point to a document that meets them;
  every member's references are loaded, and the joined value is the instance of the model each
  names (`Post | Photo` to type checkers, through `join()`'s overloads of two and three models).
  Conditions that name the fields of no member or of several raise `TypeError` when `join()` is
  called: a condition on a member's field is not a condition on the other members' documents, and
  guessing would match documents the application did not ask for.
* **An aggregation's `lookup()`** of a union path adds the documents of every member in one list
  (`into`), each looked up and kept as `join()` does them.
* **`bsonic.strawberry`.** `refs={"target": (PostType, PhotoType)}` takes one Strawberry type per
  member, in the union's order (a native model's as a `(type, function)` pair, as for one model),
  and the field becomes a GraphQL union of them, which Strawberry names after them
  (`PostTypePhotoType`). Each reference is read through the request's loader of the model it names,
  so a request still reads each model with one query. Without `refs=`, `strawberry.auto` of the
  field stays refused, now saying to give it `refs=`: an `ID` alone would not say which model.
* **`bsonic.RefUnion()` is public.** In a plain pydantic model, pydantic validates
  `Ref[Post] | Ref[Photo]` member by member (an id alone as the first model's), and bsonic does not
  change classes it does not own: the model marks the union itself,
  `Annotated[Ref[Post] | Ref[Photo], bsonic.RefUnion()]` (`| None` inside or outside the mark, and
  in lists, dicts and type statements), which validates and dumps it as one value wherever the
  class is used. An unmarked union there is still refused when the model that embeds it is
  created, the message showing the mark. A `type` statement naming a union of references
  (`type Target = Ref[Post] | Ref[Photo]`) is marked on a `PydanticModel` too.

## Alternatives considered

* **`$unionWith` of the members' collections inside one `$lookup` pipeline**: one stage, but a
  pipeline `$lookup` cannot use the `localField`/`foreignField` index lookup of the id on 7.0, and
  the members' scopes and the model check would sit inside a sub-pipeline per document.
* **`$reduce` or `$anyElementTrue` to test that a reference names a found document**: shorter
  expressions, but the in-memory MongoDB answers neither ([ADR 0019](0019-in-memory-mongodb.md)), and
  `$filter` with `$size` says the same on every deployment.
* **Conditions on every member's fields at once** (`$or` of each member's conditions): a join of a
  union by a field that only one member has would silently drop the documents that refer to the
  others; one member per `join()` keeps the conditions as explicit as a join of one model.
* **Rebuilding a plain pydantic model that a model embeds** with the mark, as `PydanticModel`s are:
  it would change a class that the application uses elsewhere (an API body, another library's
  model), and validation would differ before and after the model that embeds it is created.
* **A GraphQL union named by bsonic** (`<Type><Field>`): Strawberry's own name of the union of the
  types is what a hand-written `PostType | PhotoType` field gets too.

## Consequences

* A model without a union of references builds the same pipeline as before: the union branches run
  only where a path's references have several targets.
* A union's `join()` sends one `$lookup` and one `$set` per member: a union of many models costs a
  stage pair each, and each member's collection is read by its `_id` index.
* Adding a member to a union renames its GraphQL union (`PostTypePhotoType` to
  `PostTypePhotoTypeVideoType`), which clients name only in fragments on the union itself.
