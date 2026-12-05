# 0031: Discriminators inferred from `Literal` tags, and `ids()` typed by the id's path

Status: Accepted (amends [0030](0030-the-id-under-any-name.md) on the static type of `Query.ids()`, and the
[API design](../design/api.md)'s sections on unions and on `ids()`)

## Context

A union of embedded documents is stored as documents whichever member a value is, so a read needs
a field of the stored document to tell which class to build: `discriminator="kind"` names a field
that each member declares as a `Literal` of one value. Without it bsonic refused the union when the
class was created. Pydantic needs no discriminator (its smart mode tries each member), and
applications that move to bsonic have such unions: a backend studied for a move had two unions of
embedded models without a discriminator, each member with a single-value `Literal` tag of its own
under the same name. Naming the field there repeats what the classes say.

[ADR 0030](0030-the-id-under-any-name.md) let any field be the id, and left `Query.ids()` typed by
the field named `id`, protocol-matched on the model: on a model whose id is `internal_id` next to
an ordinary `id: str` field, type checkers typed `ids()` as `list[str]` where it returns
`ObjectId`s. Type checkers cannot know which field is the id: `id: Attr[str] = bsonic.id_field()`
and `id: Attr[str] = field(unique=True)` are the same declaration to them.

## Decision

* **A union of document classes without `discriminator=` takes the field that each member declares
  as a `Literal` of one value**, under the same stored name, with a value of its own in each member
  (values compared as Python and the plans compare them: `True` and `1` are one value). The field
  is found when the field's type is resolved, and the union gets the very type spec that
  `discriminator=` with that name gives, so decoding, encoding, conditions, updates and their
  errors are the same. Native documents and plain pydantic models, alone, in lists, sets, dicts and
  with `| None`, are inferred alike.
* **Ambiguity is refused, not guessed.** When several fields would do (a `kind` and a `version`
  that differ in each member), the union must name one, and the `TypeError` says which fields
  qualify. A union whose members have no such field, or one whose value repeats or that is stored
  under different names, is refused with the message it had (stored alike, give a discriminator).
  A union that mixes documents with other types is resolved as before.
* **`Query.ids()` is typed `list[Any]`, and `Query.ids(path)` by the path.** `ids()` has no sound
  static type better than `Any`: the name `id` may be an ordinary field. `ids(Account.internal_id)`
  (`bsonic.attr(...)` on a pydantic model) is typed `list[ObjectId]`, from an overload on the
  invariant `Path[I]`, which pyright, mypy and pyrefly read alike (no protocol, whose matches
  pyright caches across calls). At runtime the path must be the model's id (its stored name `_id`,
  on the model, a base or a subclass), or `ids()` raises `TypeError` before any I/O; it changes
  nothing else.

## Consequences

* Unions of tagged documents need no `discriminator=`, and those the move studied work as they are.
  A model that declares one keeps working, and refuses nothing it accepted.
* A model whose members later gain a second tag field that differs in each (a `version`) is refused
  when the class is created until the union names its discriminator: the error says so.
* `ids()` without a path loses the static type it had on models that redeclare `id` (`list[str]`
  on `id: Attr[str] = bsonic.id_field()`), which was right there and wrong on models whose `id` is
  ordinary; `Any` makes no code fail to type-check, and `ids(Model.id)` restores it. The runtime
  values are unchanged.
