# 0038: Delete rules of references, applied in a transaction with the delete

Status: Accepted, amended by [0046](0046-a-bound-on-the-documents-a-cascade-deletes.md) (amends [0034](0034-references-between-models.md), which left cascades out, and
the [API design](../design/api.md)'s section 16)

## Context

[ADR 0034](0034-references-between-models.md) gave models typed references and left cascading
deletes out: an application deletes what refers to a document itself (`delete_many(Book.author ==
ada)`). Applications moving from MongoEngine (`reverse_delete_rule=CASCADE`, `NULLIFY`, `PULL`,
`DENY`) and Beanie (`delete(link_rule=DeleteRules.DELETE_LINKS)`) each had those rules declared on
their fields, and every hand-written replacement is a delete path that may forget one: a
`delete_many()` in a script, a delete in a transaction, a batch. The ODMs that have them apply them
one write at a time, so a failure part way leaves half a cascade, and a rule of a module that the
process never imported is skipped without a word.

## Decision

* **Declared on the field that refers, opt-in.** `field(on_delete=...)` on a field of references
  (`Ref[M]`, `Ref[M] | None`, a list, tuple or set of them), and `bsonic.OnDelete(...)` in a
  `PydanticModel`'s `Annotated`: what a delete of a document it refers to does to the documents
  that hold it. `"cascade"` deletes them (and applies their own rules), `"nullify"` sets the field
  to `None`, `"pull"` removes the reference from the list, `"deny"` refuses the delete while one
  holds it, and `"ignore"` (the default) leaves the reference dangling, as before. Declaring it
  where the reference is, rather than on the referenced model, keeps the model that is referred to
  free of knowledge of who refers to it, as MongoEngine's `reverse_delete_rule` does.
* **Refused when the class is created**: a rule on a field that holds no references; on a field
  of an embedded document (a document's references are rewritten through the model that holds
  it, which may hold the document in a list, and no filter update can tell); `"nullify"` of a
  required reference or of a list; `"pull"` of one reference or of a list with `min_length`;
  `"nullify"` and `"pull"` of an immutable field (a shard key's too) or of a model with stored
  properties, which an update by filter cannot compute; and a subclass that changes the rule of a
  field of its base that has a collection (the base's rule applies to every document of the
  collection). A subclass may add a rule where its base has none: it applies to its own entities.
* **The rules of a model are those of the model classes that exist.** The registry of
  [ADR 0035](0035-a-pytest-plugin-and-a-registry-of-models.md) lists them (models defined in
  functions too, held weakly); the rules are found again on the next delete once a model class
  was created, and a repository keeps them until then, so a model that no rule refers to pays one
  comparison per delete. A model that declares a rule and whose schema cannot be built (an
  annotation names a class not defined yet, or a type without a codec) makes deletes raise
  `TypeError` until it can: its rules cannot be told, and no delete may skip them silently. A class
  whose own definition raised never counts: it is not a model of the application.
* **The cache of the rules is module state, the second after the default client
  ([ADR 0026](0026-a-default-client-for-model-calls.md)).** A token that the creation of a model
  class replaces, and the rules found at a token (`_generation` and `_found` in
  `_delete_rules.py`), each a single reference that an assignment replaces: a new object each time,
  so that classes created at once on threads without the GIL cannot lose an update. A repository
  keeps the token and the rules it found as one tuple (`Repository._rules`), read once per delete,
  so that a thread never pairs one's token with another's rules. It holds what
  the model classes declare, which Python holds process-wide already (their subclasses), and no
  application sets it. A cache on each client would still need the token, since a class is created
  without a client, and walking the classes on each delete would cost every delete of every model.
* **A module that was never imported declares nothing.** A process that deletes an `Author`
  without importing the module of `Book` would skip `Book.author`'s rule. bsonic cannot find
  classes that were never created, so it gives the tool to make them exist:
  `bsonic.import_models("myapp.models")` imports modules, packages with every module under them,
  and returns their models; applications, workers and scripts call it as they start (the
  deployment guide says so), and the pytest plugin's `bsonic_index_modules` imports its modules
  too. The alternative of naming the referring models on the referenced one
  (`referenced_by=[...]`) duplicates every rule, and goes stale as silently.
* **Every delete applies them, or refuses before any I/O.** `delete()` of an instance or by id,
  `find_one_and_delete()`, `delete_many()`, `Query.delete()`, and `tx.delete()` /
  `tx.delete_many()` of a transaction apply the rules; `batch_delete()` and `BatchWriter.delete()`
  cannot (a batch's writes each have their own outcome) and refuse with `ValueError` before
  anything is sent. Each takes `rules=False` to delete without them (the references are left
  dangling), which is how a batch deletes such a model.
* **In one transaction with the delete.** The delete and its rules run in a transaction: the
  session's when one is in progress (`session.model(...)`, `client.run_transaction()`), else a new
  one, retried as transactions are. A delete by filter reads the ids it deletes first, in the same
  transaction. The root is deleted first; the rules are planned level by level (a cascade reads the
  ids of what it deletes when those have rules of their own, else it deletes by the reference's
  filter); then `"deny"` is checked last, in the transaction, so that what the transaction itself
  deletes or changes does not count. A refusal, or any failing step, aborts the transaction: nothing
  was deleted. In a transaction of the application's (a session's, already in progress), bsonic
  does not own the transaction, and an application that catches the `ReferencedError` would commit
  whatever the delete had sent: there, the rules are planned with reads in the transaction (which
  see its earlier writes), reading the ids of every cascade, and `"deny"` and the depth are checked
  before the root delete or any rule's write is sent, leaving out what the delete deletes, as with
  `atomic=False`; a refusal sends nothing, so the transaction is as it was. On a standalone server, which has no transactions, the delete raises
  `UnsupportedTopologyError` naming the opt-outs before any hook runs: `atomic=False` applies the
  rules without a transaction (the `"deny"` checks first, leaving out what the delete deletes, then
  the delete, then the other rules; a failure part way leaves what was written), and `rules=False`.
* **In a `client.transaction()`, once every write was sent.** `tx.delete()` and
  `tx.delete_many()` apply the rules after the transaction's last write (a write by filter with
  rules reads its ids just before it is sent), and `"deny"` refuses through
  `TransactionCanceledError`, whose `.errors` holds the `ReferencedError` of that write. A
  transaction that deletes an author and the prize that denies it therefore commits.
* **Cascades end.** A document is deleted once however many paths lead to it, so cycles end; a
  cascade that would go deeper than 32 levels is refused (`ReferencedError`, nothing deleted)
  rather than followed without a bound, and so are cascades that would delete more documents than
  the delete's `max_cascade=` ([ADR 0046](0046-a-bound-on-the-documents-a-cascade-deletes.md)). Hooks run for the document the call deletes, never for
  the documents of a cascade (they are deleted by filter, as `delete_many()` deletes).
* **`bsonic.ReferencedError`**, a `ConditionalCheckFailedError` (a write refused because of what
  is stored), names the model and the field that refer and the model referred to (`.model`,
  `.field`, `.target`), never an id or a value.
* **Seen like any command.** Each command of a rule goes through a repository's `Collection`, in
  the delete's session and under its model's span, so that `collect()`, events, middleware and
  OpenTelemetry see it.
* **Every stored document.** The rules read what they change with `Repository.find()` itself,
  never through a `find()` that a model's own repository (`repository=`) overrides, which may leave
  documents out (a soft delete's filter): their writes by filter reach every document that holds
  the reference, so their reads must too, and a soft-deleted document that says `"deny"` still
  refuses the delete.
* **An index lint.** A field with a rule is queried by each delete of what it refers to, so
  `plan_indexes()` and `ensure_indexes()` warn (`IndexWarning`, code `"delete_rule"`) when no
  index of its collection starts with it ([ADR 0036](0036-an-index-lint-in-plan-indexes.md)); the
  finding has no index to carry `allow=`, so it is silenced by declaring the index or by a warnings
  filter.

## Alternatives considered

* **Rules on the referenced model** (`Author` lists what to cascade to): every rule written twice,
  and the referenced model would import its referrers.
* **Applying the rules write by write**, as MongoEngine does: a failure part way leaves a half
  cascade, and `"deny"` checked before the delete leaves a writer that adds a reference a wider
  window than the transaction does (see the consequences: it narrows that race, it does not remove
  it).
* **Following references in hooks** (`after_delete`): hooks do not run for deletes by filter, and
  an application's hook is code that every delete path must remember to reach.
* **Silently skipping rules on a standalone server**: a delete would mean something else in
  development than in production.

## Consequences

* A delete of a model that rules refer to costs a transaction and a command per rule (two for a
  cascade whose documents have rules of their own); a model that no rule refers to deletes with
  the one command it sent before.
* Applications declare the indexes their rules query, and import their models' modules as they
  start (`bsonic.import_models()`).
* Batches of such models say `rules=False`, or move to a transaction.
* `"deny"` narrows the race with a writer that adds a reference while the delete runs, without
  closing it: the transaction reads a snapshot, and the insert of a document that refers to the
  deleted one writes nothing that the delete writes, so neither conflicts. A writer that must never
  leave a dangling reference also writes the referenced document in its own transaction (an update
  of it, checked to match): the two transactions then conflict, and the one retried sees the other.
