# 0059: Hooks of the documents a delete rule reaches, opt-in per rule

Status: Accepted (amends [0038](0038-delete-rules-of-references.md))

## Context

A delete rule ([ADR 0038](0038-delete-rules-of-references.md)) deletes or changes the documents
that refer to what is deleted by filter, as `delete_many()` and `update_many()` do: their hooks do
not run. Applications whose hooks clean up what lives outside MongoDB (a search index, a cache,
files in an object store) or keep an audit log then miss every document a cascade deletes; they
read the documents before the delete, which leaves out one added between that read and the delete.
Issue [287](https://github.com/kalaspuff/bsonic/issues/287) weighed running the hooks of cascaded
documents (its option 1) against a field for owned GridFS files (option 2,
[ADR 0058](0058-files-that-documents-own.md)), and recommended both, the hooks opt-in per rule: they
need whole documents, read and decoded in the delete's transaction, which a rule that needs no hook
should not pay for.

## Decision

* **An option of the rule, `hooks=True`**: `field(on_delete="cascade", hooks=True)`, pydantic
  `bsonic.OnDelete("cascade", hooks=True)`. A `"cascade"` runs the `before_delete` and
  `after_delete` hooks of the documents it deletes; `"nullify"` and `"pull"` the `before_update` and
  `after_update` hooks of the documents they change. The model's hooks and the client's
  (`client.hook()`, whose `HookContext.operation` is `"delete"` or `"update"`) run, as for a write
  of an instance. Refused when the class is created: `hooks=True` with `"deny"` (it changes no
  document) or without a rule, and a subclass whose field drops or adds it to its base's rule
  (the base's rule applies to every document of the collection, as the rule itself does).
  `bsonic.schema_of()` shows it (`FieldSchema.on_delete_hooks`).
* **What a hook sees.** The rule reads the documents it reaches whole, as instances, where it read
  their ids: in the delete's transaction when there is one, on the primary without one. `before_*`
  hooks get those instances, as stored before the delete. `after_delete` gets the same instance,
  marked not stored (as an instance's `delete()` leaves it). `after_update` gets the document as
  the rules' writes left it, read again once they were all sent (in the transaction): the state an
  `after_update` hook of an instance's `update()` sees, which a change applied in Python could only
  approximate (a `"pull"` of one of several references, a stored property).
* **When `before_*` hooks run.** As the rules are planned, level by level, before any write of the
  documents they reach. In the transaction bsonic opens, planning follows the delete of the
  document the call names (in the transaction): its rules' hooks run inside the transaction, before
  the rules' writes and before the commit, and again in each attempt when MongoDB has the
  transaction run again (each attempt reads anew). Without a transaction (`atomic=False`) and in a
  transaction of the application's, planning comes before anything is written. Hooks run once per
  document and delete, though several references lead to it.
* **How a hook aborts.** A `before_*` hook that raises stops the delete with its own error: the
  transaction bsonic opened is aborted; in the application's transaction or without one, nothing
  was written yet. A `before_*` hook can run for a delete that does not happen (a `"deny"` checked
  after the writes, a later hook that raises, an aborted or retried transaction): work that must
  happen once belongs in `after_*` hooks, which is already the rule for an instance's hooks in a
  retried transaction.
* **When `after_*` hooks run.** Once the delete applied, after the `after_delete` hooks of the
  document the call deletes: after the commit of bsonic's transaction; in the application's
  transaction, before its commit, as the delete's own `after_delete` hooks do; in
  `client.transaction()`, after its commit, with the other writes' hooks. Without a transaction,
  only for the documents a cascade was found to have deleted: the read that tells which documents
  a cascade kept (ADR 0038) decides; a `"nullify"` or `"pull"` sent for fewer ids then (those of
  the documents deleted) runs the hooks of the documents that refer to one of those only. A
  document that `delete_many(atomic=False)` named but kept, which a cascade of the plan of what it
  deleted then deletes, runs its `before_delete` hooks there (the first plan left them to the call). One that raises does not keep the others from running; the
  first error is raised after all of them, and the delete stays applied. When the deleted
  document's own `after_delete` hook raises, the rules' hooks still run, and the raised error gets
  a note when one of theirs raises too.
* **The repository's hook skips apply.** `without_hooks()` of the repository that deletes skips the
  hooks of the documents its rules reach too; `rules=False` skips the rules and their hooks.
* **What it costs is said where the option is.** A rule with hooks reads every document it reaches
  whole (a cascade in bsonic's transaction to documents no rule refers to otherwise reads nothing),
  holds the instances until the delete returns, and a `"nullify"` or `"pull"` reads them again after
  its update. The modeling guide says so, with the transaction's time limit. The writes stay by
  filter, narrowed to the ids read, so that a document that starts to refer after the read (without
  a transaction) is not deleted or changed without its hooks.

## Consequences

* An application whose hooks clean up outside MongoDB declares `hooks=True` on the rules that reach
  its models, rather than reading the documents before every delete.
* A cascade with hooks is bounded by `max_cascade=` as any cascade, and a large one makes a long
  transaction: the guide advises the option for rules that reach few documents.
* GridFS files still go through `owns_files=` (ADR 0058), which reads the file ids alone; a rule
  with hooks reads the documents whole and deletes their files from the same bytes.
* Batches still refuse deletes that rules apply to; a rule with hooks changes nothing there.
