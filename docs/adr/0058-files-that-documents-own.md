# 0058: Files that documents own, deleted after the delete

Status: Accepted (amends [0038](0038-delete-rules-of-references.md))

## Context

A model names a GridFS file with an ordinary field of its id (`file_id: Attr[ObjectId]`). Deleting
the document leaves the file: the application deletes it where it deletes the document. That works
for a delete of an instance (an `after_delete` hook, or a line after the delete), but not for the
documents that a delete rule's cascade deletes ([ADR 0038](0038-delete-rules-of-references.md)):
the cascade deletes them by filter and runs no hook, so the folder's attachments go and their files
stay. The agents of an early trial all assumed otherwise (issue
[287](https://github.com/kalaspuff/bsonic/issues/287), from finding 1 of
[284](https://github.com/kalaspuff/bsonic/issues/284)); the guides then showed a recipe that reads
the file ids, deletes the folder, then the files, which every application with files repeats, and
which leaves a file behind when an attachment is added between the read and the delete.

The issue weighed three ways: run the hooks of cascaded documents (opt-in per rule: whole
documents read and decoded inside the transaction), a field that declares that its documents own
their files (bsonic reads the file ids alone, and deletes the files after the delete), or the recipe
only. Files are the common need, and the cheaper one; this ADR decides the second.

A file is not a document of the delete's transaction: GridFS keeps it in two collections of a
bucket, its chunks can exceed what a transaction should hold, and a bucket may be in another
database. So the files are an effect outside the transaction, and its failure modes need a
decision.

## Decision

* **A field option, `field(owns_files="bucket")`** (pydantic: `Annotated[..., bsonic.OwnsFiles("bucket")]`),
  on a model's field of GridFS file ids: `ObjectId`, `str`, `int` or `uuid.UUID` (the id types of
  buckets), optional, or a list, tuple, set or frozenset of them. The value is the bucket's logical
  name, resolved as `client.gridfs(name)` resolves it (`collection_prefix`, `collection_names`), in
  the model's database. An option rather than a type (`Attr[bsonic.FileRef]`): the stored value is
  the id as every driver's GridFS stores and reads it, the field keeps its type for conditions,
  updates and API schemas, and the bucket, which a type cannot carry, is said where the field is.
  Refused when the class is created: a field of other values or with a codec (the stored value would
  not be the id), an embedded document's field, a view's (read-only) or a time series model's (its
  one-document delete cannot return the document, `findAndModify` being refused there), a subclass
  that changes its base's bucket, and an invalid bucket name. Entities of one collection that store
  file ids of different buckets under one name make a delete through their base raise `TypeError`,
  since a document's bucket could not be told.
* **It is a delete rule of its own model.** `bsonic._delete_rules` lists it as a `Rule` with
  `action="files"` whose target is the model holding the field: every delete that applies rules
  applies it (`delete()` of an instance or by id, `find_one_and_delete()`, `delete_many()`,
  `Query.delete()`, `tx.delete()`, `tx.delete_many()`, and the cascades that reach such documents),
  `rules=False` skips it, batches refuse it as they refuse rules, another model of the collection
  outside the class hierarchy is refused as for rules, and a model that no rule names pays nothing
  more.
* **Only the file ids are read, with what the delete reads anyway.** `delete()` asks
  `findAndModify` for the document (with `returning=False`, for a projection of the file fields
  rather than `deleteOne`); `find_one_and_delete()` has the document; `delete_many()` and a cascade
  read the ids of the documents they delete with a projection of the `_id` and the file fields, one
  read where they read the ids alone before; `tx.delete()` of a document that owns files reads its
  file fields in the transaction just before it is sent. Nothing reads whole documents for it.
* **A model whose only rules are its files needs no transaction.** The delete is sent, then the
  files deleted, as `atomic=False` does; a standalone server takes it.
* **The files go after the delete is applied, and never before.**
  * In the transaction bsonic opens for the rules, and in a transaction of the application's, the
    deletion waits for the commit: `Session._on_commit()` keeps it, a successful commit runs it
    (`commit_transaction()`, `run_transaction()`, `client.transaction()`), and an abort or a retried
    attempt drops it. A commit whose outcome stays unknown drops it too, and reports the files with
    a `gridfs.files_left` event, since the delete may have been applied: when `run_transaction()`
    gives up (or is cancelled while it commits), or, after a `commit_transaction()` that raised
    such an error, when the next transaction starts or the session ends without a commit again
    (which may still apply it, and then deletes them).
  * Without a transaction (`atomic=False`, or files alone), after the delete and the other rules'
    writes; only the files of the documents that were deleted: a cascade's document that changed
    since it was read, and was kept, keeps its files (the read that tells which were kept already
    runs for the documents below).
  * Each bucket's files are deleted a thousand per command: their files documents, then their
    chunks (as `delete()` of a bucket orders them). A file that is gone already is no error.
* **Files left behind are the safe side, and are reported, not raised.** A process that stops
  between the commit and the files' deletes, a failed delete of a file, or a cancellation then,
  leaves files that no document names: garbage that a cleanup can find (a bucket's files whose ids
  no document holds). The opposite order would leave documents naming files that are gone, broken
  for every reader. The delete was applied, so it returns as applied: raising would tell the
  caller it failed, and a retry would find nothing to delete. A `gridfs.files_left` event (a
  warning, logged by default) names the model, the database, the bucket, how many files were left
  and the exception's class, never the ids (which can be keys with personal data) nor the server's
  message. A cancellation is reported the same way, then raised. One case cannot be: a delete of
  one document without a transaction (files alone, or `atomic=False`) takes the file ids from the
  document its `findAndModify` returns, so when its outcome is unknown or it is cancelled once
  sent, bsonic never knew them; the files of a document it deleted then stay without an event
  (reading the ids first would cost a read per delete for a rare failure), unless the instance's
  next `delete()` finds the earlier one applied, and deletes the files of the document as it was
  read.
* **What it does not do.** A change of the field (`save()` of another id, an update that pulls an
  id) deletes nothing: the document still exists, and only the application knows that the old file
  is unused. Writes outside the model layer (a collection's `delete_many()`, a TTL index, `drop()`)
  delete nothing either.

## Consequences

* The recipe of the GridFS guide (read the ids, delete, then the files) becomes one option on the
  field, and it covers the attachment added between a read and a delete, since the cascade reads
  the ids of what it deletes in its transaction.
* A delete of a model that owns files sends `findAndModify` instead of `deleteOne` with
  `returning=False`, and a cascade's read returns the file fields with the ids: a few bytes per
  document. Then a delete command per thousand files and collection.
* A crash after the commit leaves files that only a cleanup finds; the event is the signal that one
  is due. A periodic cleanup of a bucket (files older than an hour whose ids no document holds) is
  the application's, as before.
* The hooks of cascaded documents still do not run here (option 1 of issue 287): a rule runs them
  when it says `hooks=True`, at the cost of reading its documents whole
  ([ADR 0059](0059-hooks-of-the-documents-a-delete-rule-reaches.md)).
