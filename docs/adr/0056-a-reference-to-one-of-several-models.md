# 0056: A reference to one of several models: `Ref[A] | Ref[B]`

Status: Accepted, amended by [0060](0060-joins-of-a-union-of-references.md) (which looks up a union
in `join()` and `lookup()`, makes it a GraphQL union, and lets a plain pydantic model mark it) (amends
[0034](0034-references-between-models.md), which refused a union of references,
[0038](0038-delete-rules-of-references.md) and [0042](0042-references-loaded-with-the-read.md))

## Context

A reference points to one model ([ADR 0034](0034-references-between-models.md)): it stores the
target's id alone, so `Attr[Ref[Post] | Ref[Photo]]` was refused when the class was created, since
both members are stored as an ObjectId and a stored value cannot tell them apart. Activity feeds,
comments on anything and notifications point to documents of several models, and MongoEngine's
`GenericReferenceField` stores the model's name beside the id for them (#156). Applications moving to
bsonic kept an embedded document `{kind, id}` and resolved it themselves, without typed values, the
reads of many at once, delete rules, or conditions that check what they compare.

## Decision

* **Declared as the union it is.** `target: Attr[bsonic.Ref[Post] | bsonic.Ref[Photo]]`, and
  `target: bsonic.Ref[Post] | bsonic.Ref[Photo]` in a `PydanticModel`: two or more references, alone,
  optional (`| None`), in lists, tuples and sets, and in embedded documents, as a reference goes.
  A value is a `bsonic.Ref` of one of the models, so `comment.target.model` says which, and
  `comment.target.value` is typed `Post | Photo | None` by the union itself.
* **Stored as `{"model": name, "id": id}`, in that order.** The name is the target's `entity=` when
  it declares one (a polymorphic model's subclass), else its class name, and the id is stored in the
  exact type of that model's id, as a reference stores it. A small embedded document, as
  MongoEngine's is (`{_cls, _ref}`), rather than two fields beside each other: it goes in lists and
  embedded documents like any value, one index on the field serves the equality of both parts, and
  `$in`, `$pull` and delete rules compare whole values. Not a `DBRef`, which names a collection
  rather than a model (the subclasses of a polymorphic model share one) and which ADR 0034 refused
  for references already.
* **A kind of the Rust plans.** `("refs", name, [(stored name, id kind, model), ...])` is
  `Kind::Refs`: the decoder reads the subdocument's `model`, finds the member it names and decodes
  `id` with that model's id kind into a native `Ref` (an ObjectId by its bytes, as a reference
  holds it); the encoder writes the member whose model the reference points to (or a subclass of
  it). Reads are exact: a value that is not a document of exactly those two keys in that order, a
  name the union does not declare, or an id of another type is a `DocumentDecodeError` problem (so
  `on_decode_error=` decides), since conditions compare the stored document as bsonic writes it and
  would never find another form.
* **What a field takes.** A reference to one of the models (one to a subclass of a member becomes
  one to that member, as ADR 0034 does), an instance of one, or the stored form as a mapping
  (`{"model": "Post", "id": ...}`, what a JSON body holds; the name must be a member's and the id is
  checked by that member's id type). An id alone is refused, saying to build `bsonic.Ref(Post, id)`:
  it does not say which model. Pydantic models take the same, dump `{"model": ..., "id": ...}` (in
  JSON the id as its model's id has it: an ObjectId's hex digits), and their JSON schema is an object
  of those two keys, the name an enum of the members'.
* **Conditions by model and id.** `==`, `!=`, `is_in()`, `not_in()`, a list's `contains()`, and the
  values of `set()`, `push()`, `pull()` and `add_to_set()` take what the field takes and compile to
  the stored document, so a condition matches the model and the id at once (ids of two models may be
  equal), and nothing in a value is read as an operator: the name is one the union declares, and the
  id is encoded by its model's id type. `path.refers_to(Post, ...)` keeps the documents whose
  reference points to one of those models (`{"target.model": {"$in": [...]}}`; for a list, any of
  its references), and is refused on a path of single-model references and for a model the union
  does not hold.
* **Reads of the targets, one query per model.** `ref.fetch()` reads the model the reference holds.
  `bsonic.fetch_refs(comments, Comment.target)` and `Query.fetch(Comment.target)` read the
  references of each model with one `$in` of their ids, as they do for references of one model
  spread over several fields; `first()` and `one()` read the targets of a union after the document
  rather than with a `$lookup`, which reads one collection.
* **No `$lookup` of a union** (since built: [ADR 0060](0060-joins-of-a-union-of-references.md)). A `$lookup` reads one collection: `join(Comment.target, ...)` and an
  aggregation's `lookup(Comment.target, ...)` are refused, saying to filter by model and ids
  (`refers_to()`, `is_in()`) and to load the targets with `fetch()`. A join whose conditions name one
  member would also have to compare each reference's name with that member's, pairing the name and
  the id of each reference in a list (a `$lookup` by `target.id` alone would match a document of
  another model with an equal id); it waits for an application that needs it.
* **Delete rules.** `on_delete=` (`bsonic.OnDelete`) takes a union field: a delete of a document of
  any member model applies the rule to the documents whose reference points to it, by model and id.
* **`bsonic.strawberry`** (since a GraphQL union: [ADR 0060](0060-joins-of-a-union-of-references.md)) refuses the field as `strawberry.auto`, which made it an `ID` of a value
  that is not one: a Strawberry type declares it with a resolver of its own (`ref.model` and
  `ref.key` name the document), or leaves it out. A GraphQL union of the members' types waits, as the
  join does.
* **`schema_of()`.** The field's type has the kind `"refs"`, whose `models` maps each stored name to
  its model.
* **The in-memory MongoDB** needs nothing new: the stored form is a document, compared, matched by
  `$in`, `$pull`ed and read by the path `target.model` as any is.
* **Refused when the class is created**: a union that mixes references with other types
  (`Ref[Post] | str`), members whose names are equal (two classes of one name in different modules,
  or a repeated `entity=`), a member whose model is a subclass of another member's (a reference to
  it would be both), and what a reference refuses of each member; and a union in a plain pydantic
  model that a model embeds, which pydantic would validate member by member (taking an id as the
  first model's) and dump as ids, since bsonic does not rebuild classes it does not own.

## Alternatives considered

* **The collection's name** in place of the model's: shorter, and other tools know it, but the
  subclasses of a polymorphic model share their base's collection, and a model in another database
  may have a collection of the same name.
* **Two fields beside each other** (`target_model`, `target_id`): a reference could not go in a list
  or an embedded document, and every condition, update and delete rule would write both.
* **Conditions by the two parts** (`{"target.model": "Post", "target.id": id}`): they would find
  documents whose keys are in another order, but `is_in()`, `!=` and the conditions on lists would
  each need an `$or`, `$nor` or `$elemMatch`, and `$pull` and delete rules another form again; reads
  refuse the other order instead, so that what is read is always what conditions find.
* **Taking an id alone** when the ids of the members' models differ in type: an `int` would choose
  one model today and become ambiguous when another member is added.

## Consequences

* A `PydanticModel`'s union of references is validated and dumped as one value: bsonic marks the
  field's annotation (`Annotated[..., RefUnion()]`) and rebuilds the class, as it does for
  `AwareDatetime`. A class whose annotations name classes defined later is marked when pydantic
  completes it (`PydanticModel.model_rebuild()`, which pydantic calls on the class's first use, and
  `__get_pydantic_core_schema__`, which completes it first where another schema holds it: a
  `TypeAdapter`, a FastAPI body).

* Renaming a member's class changes the name its references store: documents written before name a
  model the union no longer declares and fail to read, until an `@bsonic.upgrade` (or `entity=` of a
  polymorphic model) maps the old name.
* A reference to one model stays its id alone: a field that becomes a union stores another form, and
  its documents need an upgrade from the id to `{"model": ..., "id": ...}`.
