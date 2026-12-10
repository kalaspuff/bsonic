# 0055: A union member chosen by another field: `chosen_by=`

Status: Accepted

## Context

A union of embedded documents is told apart by a field of the members (`kind: Literal[...]`,
[ADR 0031](0031-inferred-discriminators-and-typed-ids.md)) or by a function of the stored
document (`Discriminator(function)`, `field(discriminator=function)`). Applications moving from
another ODM also keep the member's name beside the union, in a field of the document that holds it:
a page's `layout` says whether its `content` is a `Grid` or a `Stack`, whose stored documents may
look the same (#325). A function sees the embedded document alone, so it cannot read `layout`, and
until now such a union was declared as one member, or rewritten with a tag field and an upgrade.

## Decision

* **Declaration.** `field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))` on the union's
  field, `Annotated[Grid | Stack, bsonic.ChosenBy("layout", {...})]` in a pydantic model. The union
  is of embedded document classes, alone or `| None`, not in a list or a dict. The pydantic marker
  is at the top of the field's annotation, or of a type alias that the field names, so that it
  marks the field's whole union: `| None` goes inside it (`Annotated[Grid | Stack | None,
  bsonic.ChosenBy(...)]`), and a marker anywhere else (`Annotated[...] | None`, in a list) is
  refused when the class is created, saying where it goes. `layout` is a field
  of the same document, declared before the union (so that pydantic's validation has its value when
  it reaches the union), whose type is a `Literal` or an enum, not optional. Each of its values
  names a member, and each member is named by one value at least. Anything else is refused when
  the class is created, as is `chosen_by=` beside `discriminator=` or `codec=`.
* **Nothing more is stored.** The plan's tagged kind takes a sixth item, the stored key of the
  field that chooses, and its tags are that field's stored values. The plan finds that field at
  `define()` (`Field::chosen_by`), with the tag of its default, if it is immutable.
* **Reads** look up the field in the holder's bytes before decoding the union (`reader::find`,
  its old names too), so its place in the document does not matter; a document without it reads
  as its default would. A value that chooses no member, or none and no default, fails the read with
  `DocumentDecodeError` naming both fields. A value decoded without its holder (`distinct()`, a
  change stream's updated fields) cannot be told apart: `distinct()` of the union is refused when
  it is called, and a change's updated `content` is decoded as stored (a dict).
* **Writes** check the pair where #363 checks discriminator functions: what a write of an
  instance stores (`create()`, `put()`, `save()` where it sets either field; repositories, batches,
  transactions) and what an update action stores whole (#364). A member that the field's value
  does not choose is refused with a `ValidationError` that says which value to set.
* **Update actions** are checked when the update is compiled, which sees all its actions:
  `set()` of both checks that they agree; `set()` of one alone adds a guard to the filter (the
  stored field is a value that chooses the member set, or that chooses the stored member when the
  field changes; each field read as reads take it, under an old name of `read_names` too, or as
  its default where the document lacks it), so a document that disagrees is not changed and an update of one document raises
  `ValidationError`, as other guards do. Everything bsonic cannot check is refused before any I/O:
  other operators on either field, a computed value, `set_on_insert()` of the union alone, one
  alone through `each()` or `where()` (a filter cannot name those elements), and an upsert that
  would insert the union beside the field as the instance or its default has it. An upsert that
  sets the field alone with `set_on_insert()` inserts the union as the instance or its default has
  it, checked against the field's value: `None` takes any, so a field that chooses several unions
  can be set with one of them alone (`get_or_create()` of the field and one union). An upsert that
  sets it alone with `set()` is refused: its guard joins the filter, so a document that the filter
  matches and whose stored member disagrees would be skipped and another inserted.
  MongoDB copies an upsert filter's equalities into the document it inserts, so either may come
  from there: the filter keeps the value given to an equality on the union
  (`Page.content == Stack(...)`, whose stored form cannot tell the member), each value the insert
  gets is checked against the other's when the call is made, and an equality on the field that
  chooses stands for the guard (whose second equality on that field MongoDB would refuse, 54). An
  equality bsonic cannot read (a `raw_filter()`'s) on either is refused in an upsert.
* **pydantic.** `ChosenBy` wraps the field's validation with a before-validator that builds the
  chosen member from a dict of input (`info.data` holds the field declared before), where
  pydantic's own union would take the first member that validates. An instance of a member is kept
  as it is, and a write checks it: checking it at construction, with `validate_assignment`, would
  refuse changing the two one at a time. An update action `set()` of a dict to the union builds it
  the same way, when the update is compiled, as the member that the update's `set()` of the field
  chooses; without one, the update is refused and asks for an instance of a member.
* **Partial reads** read both or neither: `only()` of either reads the other with it (and every
  union the field chooses), and
  `exclude()` of one alone is refused, so that a `save()` of a partial instance never writes one
  without the other to check it against. `schema_of()` gives `FieldSchema.chosen_by`.

## Consequences

Documents written by another application with a sibling field read as typed models without a
migration, and bsonic keeps the pair consistent on every write path it can check, refusing the
rest. Code that reads a union value alone (`distinct()`, change stream updates) gets less than a
typed value. A union chosen by a field of a parent of its holder, or inside a list, is not
supported; a function discriminator or a tag field still covers them.

## Amendment: an `int` or a `str` field chooses too

Documents that carry a schema version as an integer, with an embedded document whose shape that
version decides, declared the version a `Literal[1, 2]` to use `chosen_by=`: every new version then
edits the annotation as well as the mapping, and `bsonic.strawberry` showed the field as an enum
rather than an `Int` (issue 485). The field that chooses may now be an `int` or a `str` (not
optional, constraints such as `ge=1` allowed), whose values that choose are the mapping's keys, of
the field's type exactly (`True` is not an `int` key, nor an enum member a `str` one). Its other
values choose no member: a stored document that holds one fails to read with
`DocumentDecodeError`, as an unknown tag does, a write of an instance with one is refused by the
encoder's check of the pair, and an update that sets the field alone to one is refused when it is
built, as is a pair whose values disagree. `Chosen.values` keeps the values of each tag, which the
messages, the guards of update actions and `schema_of()` read, where they read the `Literal`'s or
the enum's kind before. A default of the field outside the keys is refused when the class is
created, and a stored whole double chooses as the `int` it holds, since the field reads it as one.
