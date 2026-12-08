# 0046: A bound on the documents a delete's cascades delete

Status: Accepted (amends [0038](0038-delete-rules-of-references.md))

## Context

[ADR 0038](0038-delete-rules-of-references.md) bounds how deep a cascade goes (32 levels) but not how
many documents it deletes: a delete follows every `"cascade"` by filter, level by level, and one
delete of the wrong document, or a `"cascade"` declared where `"nullify"` was meant (`Book.genre`),
removes as many documents as refer to it, a whole collection if they all do. The transaction that
holds them grows with it, until MongoDB's limits on a transaction's time and size refuse it at the
end (issue [253](https://github.com/kalaspuff/bsonic/issues/253)).

The options weighed:

* **A documented bound only**, as for the depth: nothing stops the mistake.
* **A bound per rule** (`field(on_delete="cascade", max_cascade=...)`): the field knows how many
  documents refer through it, but not how many the cascades below delete, and the delete whose
  volume matters is the one the call makes.
* **A client setting** (`Client(max_cascade=...)`): one place to set it, but the delete that is
  meant to remove a tenant's data and the one that is not share it, so an application that meets the
  bound once raises it for every delete.
* **A per-delete bound with a default**: every delete is bounded without a word, and the delete that
  means to remove more says so where it is written, as `rules=False` and `atomic=False` already do.

## Decision

* **Every delete takes `max_cascade=`**, the most documents its cascades may delete, at every level
  together: `delete()` of an instance or by id, `find_one_and_delete()`, `delete_many()`,
  `Query.delete()`, `tx.delete()` and `tx.delete_many()`. The documents the call itself names (the
  instance, the id, those that meet the filter of a `delete_many()`) do not count, nor do the
  references that `"nullify"` and `"pull"` remove: they delete nothing.
* **10,000 by default** (`bsonic._delete_rules.MAX_CASCADE`), which a delete of a user's or an
  order's documents stays under, and which keeps the transaction well within MongoDB's limits.
  `None` is no bound, `0` a delete that may cascade to nothing. A value that is no `int` (a `bool`
  is none) or `None` raises `TypeError`, a negative one `ValueError`, before any I/O.
* **Refused with `ReferencedError`**, which names the rule whose cascade reached the bound
  (`.model`, `.field`, `.target`) and the count, and says to give a larger bound or `None`, or to
  delete those documents first. Nothing is deleted:
  * without a transaction (`atomic=False`), and in a transaction of the application's, the plan
    reads the ids of everything the cascades delete before anything is written (as it does to
    leave them out of the `"deny"` checks), so the delete is refused before any write;
  * in the transaction bsonic opens, the ids that a cascade reads (those of documents that have
    rules of their own) count as they are read, and a cascade whose documents no rule refers to,
    which deletes by its filter alone, counts what its delete deleted: reading its ids first would
    cost every delete a read for each such cascade, and the refusal aborts the transaction, so
    nothing it sent is applied. In a `client.transaction()`, the delete's error comes in
    `TransactionCanceledError.errors`, as a `"deny"`'s does.
* **Applied once.** An `atomic=False` `delete_many()` whose filter kept some documents plans the
  rules of those it deleted again after the delete; that plan, and the rules of a delete found
  applied after its outcome was unknown, are not bounded again: the plan before the delete counted
  them, and refusing then would leave the references of documents already deleted.

## Consequences

* A delete whose cascades delete more than 10,000 documents, which went through before, raises until
  it says `max_cascade=` (a breaking change of 0.4.0, in the upgrade note).
* Every delete with rules pays one comparison per cascade it reads and, in a transaction, one per
  delete by filter; models that no rule refers to pay nothing.
* A model's own `delete()` that overrides the instance method with its overloads takes the new
  keyword too (`**options` passes it on).
