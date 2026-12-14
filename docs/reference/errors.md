# Errors reference

Every exception bsonic raises for a failed operation derives from `bsonic.BsonicError` and is
exported from `bsonic` (and `bsonic.errors`). `scripts/check_consistency.py` verifies that every
name in `bsonic.errors.__all__` is documented here. Invalid arguments of Python calls (a negative
`limit`, a `str` where a number goes) raise `TypeError` and `ValueError` as usual.

Every error has `.retryable` (whether the same call may succeed when made again: network failures,
failovers, time limits; the driver has already retried a retryable read or write once; never an
error that says that a write was applied, such as a `WriteConcernError`), `.operation`
(`"insert_one"`) and `.message`: `str(error)` starts with the operation (`"insert_one: ..."`),
`.message` is the rest. Errors raised before a call reaches the core have no operation
(`.operation` is `None`): an `InvalidDocumentError` or a model's `ValidationError`, whose `.message`
is `None` too, and a `ShutdownError` of a closed client. Errors the server returned also carry
`.code` (`11000`), `.code_name` (`"DuplicateKey"`), `.labels` (error labels such as
`"RetryableWriteError"`) and `.details` (the server's `errInfo`, such as the reasons of a schema
validation failure).

bsonic's own messages never quote document values (they may hold personal data and end up in
logs): errors carry them as attributes (`DuplicateKeyError.key_value`). An error the server
returned keeps the server's message, which may quote them: MongoDB names the `_id` of a document
an update cannot apply to (`Cannot apply $inc to a value of non-numeric type. {_id: ...}`) and the
text a `$toInt` could not convert. Log such errors as you would the documents they are about.
Events, logs and telemetry carry the class and the code of an error, never its message.

```text
BsonicError
├── ConfigurationError          invalid settings or connection string
│   ├── UnsupportedTopologyError transactions, snapshot reads or change streams on a standalone server
│   ├── MissingIndexError       indexes a model declares are missing from its collection  .missing .collection .index
│   └── CollectionMismatchError a view or time series collection is missing or differs   .collection .options
├── ValidationError             an invalid request or value, refused before it is sent  .errors
│   ├── InvalidDocumentError    a value that cannot be stored as BSON
│   ├── DocumentTooLargeError   a document or update over the 16 MiB a server stores  .index
│   └── DocumentDecodeError     a stored document that does not fit its model     .model .id .errors
│       └── ChangeDecodeError   a change of a model's change stream that does not decode  .resume_token
├── FieldNotLoadedError         a field without a value (also an AttributeError)
├── InvalidCursorError          a cursor that is not one a page of the query's order returned (also a ValueError)
├── RefNotFetchedError          the value of a reference nothing fetched (also a LookupError)
├── DocumentNotFoundError       no document of the model has the id               .model .id
│   └── GridFSFileNotFoundError no file of a GridFS bucket has the id or the name  .bucket .id .filename .revision
├── ServerError                 MongoDB refused the operation
│   ├── CommandError            a command failed
│   ├── IndexConflictError      an index exists with other keys or options than a model declares  .collection .index
│   ├── WriteError              a write was refused                  .index
│   │   ├── DuplicateKeyError                                       .index_name .key_pattern .key_value
│   │   └── BulkWriteError      documents of an insert_many refused  .write_errors .write_concern_error .inserted
│   ├── WriteConcernError       applied, but not acknowledged as the write concern asks
│   ├── TransactionConflictError MongoDB aborted a transaction on every attempt (retryable)
│   ├── TransactionCanceledError a write of client.transaction() failed: nothing applied  .cancellation_reasons .errors
│   └── ConditionalCheckFailedError a write of one document whose condition did not hold  .document
│       ├── VersionConflictError    another writer changed it since it was read  .expected_version
│       ├── DocumentAlreadyExistsError create() of an id another document has    .id
│       ├── UniqueConstraintError   a unique index of the model refused a value   .model .field .fields .index .value
│       └── ReferencedError         a delete that a reference's on_delete="deny" refused  .model .field .target
├── NetworkError                the connection failed (retryable)
│   └── ServerSelectionError    no suitable server within server_selection_timeout
├── OperationTimeoutError       the server's time limit or the client's timeout (retryable)
├── BatchWriteError             writes of a batch failed, each with its error  .failed .unsent .result .write_concern_error
├── ChangeStreamInvalidatedError a model's change stream ended: its collection was dropped or renamed  .resume_token
├── GridFSCorruptFileError      a GridFS file whose chunks do not fit its files document  .id .n
├── WriteOutcomeUnknownError    a write sent without an answer, or a commit, whose outcome is unknown (not retryable)  .document
├── AuthenticationError         the server refused the credentials
├── InvalidResponseError        a reply bsonic cannot read
├── ShutdownError               the client is closed, or used in a forked child, or the interpreter is exiting
└── UnsupportedFeatureError     what the in-memory MongoDB does not implement (also a NotImplementedError)
```

| Error | When | What to do |
| --- | --- | --- |
| `BsonicError` | Base class | Catch it to handle every bsonic failure |
| `ConfigurationError` | `Client(...)` with invalid settings; `client.verify_indexes()` with no model to check (`module=` names modules that define none); or, at first use (`connect()` or the first operation), a connection string that does not parse or credentials that do not hold together (`auth_source` without a username); the password is hidden in the message | Fix the setting the message names |
| `UnsupportedTopologyError` | A transaction (code 20, `IllegalOperation`), a snapshot read (code 123, `NotAReplicaSet`) or a change stream (code 40573) on a standalone server: refused when the client knows it is connected to one, else as the server refuses | Run a replica set (a single-node one will do for development) or a sharded cluster |
| `MissingIndexError` | `client.verify_indexes()` found a declared unique or TTL index missing (or a TTL that differs from the declared one), or with `strict=True` any declared index; `.missing` lists them as `IndexEntry`, the message names each model and index. A `ConfigurationError`: the deployment is not set up as the code expects | Run the deployment step `await client.ensure_indexes()` (`modify=True` changes a TTL or `hidden` in place); an application that must start anyway catches it and logs |
| `CollectionMismatchError` | `client.ensure_indexes()` (or `plan_indexes()`) found a collection of another kind than a model declares under that name (`options == ("type",)`), a view with another source or pipeline (`("viewOn",)`, `("pipeline",)`) or a time series collection with another expiry, granularity or bucket span (`("expireAfterSeconds",)`, `("granularity",)`, `("bucketMaxSpanSeconds",)`) without `modify=True`, or a time series collection with what MongoDB cannot change (`("timeField",)`, `("metaField",)`, a finer granularity, a shorter span); `client.verify_indexes()` found a declared view or time series collection missing (`("missing",)`) or differing. Nothing was changed | Run `await client.ensure_indexes()` (`modify=True` changes what MongoDB changes in place); a collection of the name must be renamed or dropped first (a time series collection's documents copied into a new one), or the model given another `collection=` |
| `ValidationError` | A value that a model's field refuses (`.errors` lists each problem; an error that names one problem lists it alone, at `"__model__"` when it is the whole document's or request's), an update without update operators, a replacement with them, a pipeline stage that is not one `$stage` key, an empty `insert_many`; a session in use by another operation, ended, or a snapshot session given a write; read concern `"available"` or `"linearizable"` in a causally consistent session; a commit or abort without a transaction; an update whose guard refuses it, since a field would leave its bounds (`.errors` names the field); a write of a model that holds a `Ref` to an instance never written (`.errors` names the field) | Fix the value or the request; to replace a document use `replace_one`, to change fields `update_one`; give each task a session of its own |
| `DocumentNotFoundError` | `get_or_raise()`, `refresh()` or `query.one()` found no document, or a write of one (`save()`, `update()`) found none with the id: deleted, never stored, or, in the repository of a polymorphic subclass, of another entity | `.id` is the id looked for: create the document, or treat it as gone |
| `GridFSFileNotFoundError` | A GridFS bucket's `download()`, `read()`, `get()`, `delete()` or `rename()` found no file with the id, or `download_by_name()`, `read_by_name()`, `delete_by_name()` or `rename_by_name()` none with the name (or not that many revisions). A `DocumentNotFoundError`: the files document is not found. The message names the bucket, never the id or the name | `.id`, or `.filename` and `.revision`, are what was looked for: answer 404, or upload the file |
| `GridFSCorruptFileError` | A GridFS download found a chunk missing, out of order, or not the size the files document's `length` and `chunkSize` give it, or a files document it cannot read (a negative length, no `uploadDate`); the message says which chunk and what is wrong, never what it holds | `.id` is the file's id, `.n` the chunk's number (`None`: the files document): upload the file again, or delete it. A download from secondaries that lag may miss the chunks of a file just written: read in a causally consistent session, or from the primary |
| `DocumentDecodeError` | A stored document does not fit its model: a value of another type, a required field missing, a key that an `undeclared="forbid"` model does not declare. The message names the model, the fields and the stored BSON types, never the values | `.errors` lists the fields, `.id` is the document's `_id`: fix the document, or read it with an `@bsonic.upgrade` method |
| `ChangeDecodeError` | A change of a model's change stream (`client.model(Order).watch()`) whose document, key or updated fields do not fit the model; or, in a subclass's stream, a change without a document to tell its entity by (an image that was not kept, an `"update_lookup"` that found the document deleted). A `DocumentDecodeError`. The stream goes on after it | `.resume_token` is the token after the change: record it (or the change) and read on, or fix the document |
| `ChangeStreamInvalidatedError` | A model's change stream ended because its collection (or database) was dropped or renamed. The stream reads nothing more | Go on with `watch(start_after=error.resume_token)`, which reads the collection created again |
| `FieldNotLoadedError` | A field without a value was read: a projection left it out, or bsonic sets it on the first write (`created_at`). It is an `AttributeError`, so `getattr(user, "email", None)` and `hasattr()` work | Read the document with the field, or write it first |
| `InvalidCursorError` | `after()` was given something that is not the cursor of a page of the query's order: garbage, a cursor of another order or collation, a crafted one (a read of the query raises it for a cursor whose values are too deep for the filter it sends). A `ValueError`, so code that caught that keeps working. The message never holds the cursor | A cursor that came in a request is input: catch it and answer 400. Pass `page.cursor` back unchanged, to a query sorted as the page's was |
| `RefNotFetchedError` | `ref.value` of a reference (`bsonic.Ref`) that nothing fetched: reading the value never reads the database. A `LookupError`, not an `AttributeError` | `await ref.fetch()` first, or `await bsonic.fetch_refs(instances, Model.field)` for many; `ref.fetched` tells whether it holds its value |
| `InvalidDocumentError` | A value BSON cannot store or MongoDB would misread (a naive datetime, a set, an int over 64 bits, a key with NUL, a `dict` key that starts with `$` or holds `.`, documents nested over 100 levels), named by its path (`document.tags[1]`); `.errors` holds it as one `FieldError`, at the path within the document (`tags[1]`) | Convert the value as the message says |
| `DocumentTooLargeError` | A document over MongoDB's `maxBsonObjectSize` (16 MiB): an insert or a replacement of a document over it, or an update whose own document (operators or pipeline) is over it, that bsonic refuses once it is encoded, before anything is sent, in every write (`insert_one`, `insert_many`, `replace_one`, `update_one`, the `find_one_and_*` methods, `create()`, `save()`, batches and transactions), with no `.code` or `.index`; or an update that fits but that the server refuses because the document it would store is too large (`BSONObjectTooLarge`, code 10334, or 17419 and 17420 for the document an update or upsert would store; `.code` is set). A `ValidationError`, so handlers of that still catch it, and not a `WriteError`; a batch refuses it alone and sends its other writes (it is the write's `FailedWrite.error`), and in a transaction it comes in `TransactionCanceledError.errors` and `CancellationReason.error`. The message names the sizes, never the values, and `.errors` holds it as one `FieldError` at `"__model__"` (the whole document) | Answer 413, or store the large value elsewhere (GridFS, object storage) and keep a reference in the document |
| `ServerError` | Base class of the server's refusals | Check `.code` and `.code_name` |
| `CommandError` | A command failed (an unknown index name in a hint, a conflicting index, a bad operator, `shard_collection()` off a sharded cluster); a user without the role an operation needs gets code 13 (`Unauthorized`, "not authorized on app to execute command ..."), not an `AuthenticationError` | Fix the command; `.code` says why (13: grant the user the role, such as `readWrite` on the database, or `dbAdmin` to drop it) |
| `WriteError` | A write was refused (document validation, say); `.index` is the position in an `insert_many` | Check `.code` and `.details` |
| `DuplicateKeyError` | A write would store a second document with the same key in a unique index (`_id` included) | `.index_name` names the index; `.key_value` has the key for updates and replacements (inserts and batches only name the index) |
| `BulkWriteError` | Some documents of an `insert_many` were refused | `.write_errors` says which (`.index`) and why; `.inserted` lists the positions inserted. It is `.retryable` only when nothing was inserted and it has no `.write_concern_error` |
| `WriteConcernError` | The write was applied but not acknowledged by enough members in time | The write stays applied: check before writing again (it is not `.retryable`, whatever its code and labels say) |
| `ConditionalCheckFailedError` | `condition=` of `save()`, `update()` or `delete()` did not hold, so nothing was written; its subclasses are the version and the id | `.document` is the document as stored then: decide again from it |
| `ReferencedError` | A delete of a document that other documents refer to through a field that declares `on_delete="deny"` (directly, or through a document the delete deletes in cascade), or whose `on_delete="cascade"` goes deeper than 32 levels or would delete more documents than the delete's `max_cascade=` (10,000 by default). The rules run in a transaction with the delete (or are checked before it, with `atomic=False`), so nothing was deleted. It names the model and the field, never an id | `.model` and `.field` are the model and the field that refer (`Prize`, `"author"`), `.target` the model they refer to: delete or change those documents first, or delete with `rules=False` to leave the references dangling (for the bound: say a larger `max_cascade=`, or `None`). In a transaction of `client.transaction()` it comes in `TransactionCanceledError.errors` |
| `VersionConflictError` | `save()`, `update()` or `delete()` of an instance of a versioned model (`bsonic.version()`) that another writer changed since it was read | `refresh()` the instance, apply the change again and write it; `.document` is the stored one, `.expected_version` the version read |
| `DocumentAlreadyExistsError` | `create()`, or `save()` of a new instance, of an id that another document has; or a GridFS upload of an id that a file of the bucket has (or the chunks of one that a failed upload left); it keeps the server's code (11000) | Use another id, or `put()` to replace the document; `delete()` the file of the id first |
| `UniqueConstraintError` | A write of a model (`create()`, `save()`, `put()`, `update()`, `get_or_create()`, writes by filter) would give a unique index of the model's collection a value another document has. The message names the model's fields and the index, not the value; it keeps the server's code (11000) | `.field` (or `.fields` of a compound index) and `.index` say which, `.value` holds the value (a dict by field for a compound index): ask for another value, or read the document that has it |
| `IndexConflictError` | `client.ensure_indexes()` (or `plan_indexes()`) found an index with a declared index's name but other keys or options, a declared text index that differs from the collection's text index (under its name or another), or MongoDB refused to build one beside an existing index (codes 85 and 86); nothing was changed | Declare the index under another name, build it, then drop the old one; a text index (one per collection) needs the old one dropped first; a TTL or `hidden` changes in place with `ensure_indexes(modify=True)` |
| `TransactionConflictError` | `run_transaction` gave up: MongoDB aborted the transaction (`TransientTransactionError`: a write conflict, a failover) on every attempt until its `timeout`, or after a commit whose outcome was unknown; nothing was applied. `.code` and `.labels` are the last error's | Run it again later, or make transactions conflict less |
| `TransactionCanceledError` | A write of a transaction of `client.transaction()` failed: its condition or version did not hold, its document was gone, a unique index refused it, or MongoDB refused it otherwise. The transaction was aborted, and nothing was applied. It keeps the code of MongoDB's error, when MongoDB refused the write | `.errors` has the error of each write that failed, as the same write of one document raises it (`VersionConflictError`, `UniqueConstraintError`, `DocumentNotFoundError`, ...), `.cancellation_reasons` what each write did: decide again, and run a new transaction |
| `BatchWriteError` | Writes of a batch (`batch_create()`, `batch_put()`, `batch_delete()`, a batch writer) failed, were not sent (after the first failure of an ordered batch), or were applied without the acknowledgement the write concern asks for; the others were written, bound their instances and ran their hooks | `.failed` lists each failed write with its own error (`UniqueConstraintError`, `VersionConflictError`, ...), `.unsent` the writes that are safe to send again, `.result` counts what was written, `.write_concern_error` is the `WriteConcernError` |
| `WriteOutcomeUnknownError` | A write whose request was sent and got no answer (a broken connection after the driver's retry, the client's `timeout`, a retry that failed with a retryable error), with the failure as `__cause__`: of one document or by filter, or of a batch, in `BatchWriteError.failed`; or `run_transaction` could not find out whether the commit was applied (`UnknownTransactionCommitResult` until its `timeout`, or another error after it), with `.code` and `.labels` of the last error | The write may have been applied, and bsonic does not send it again: read the document (or the transaction's writes) back before writing again. A model instance remembers its write, and its next write (or a batch) settles it with a read; when the read cannot tell, the error is raised again with `.document`, the document as stored ([Unknown outcomes](../guides/repositories.md#unknown-outcomes-and-cancelled-writes)) |
| `NetworkError` | The connection failed (after the driver's one retry of retryable operations) during a read, or before a write was sent; a write sent without an answer raises `WriteOutcomeUnknownError` instead | Retry later (a write was not applied) |
| `ServerSelectionError` | No suitable server within `server_selection_timeout` (none reachable, no primary) | Check the deployment and the connection string |
| `OperationTimeoutError` | The client's `timeout` or the server's `max_time` (code 50) ran out; a write whose time ran out after it was sent raises `WriteOutcomeUnknownError` instead | Retry, or give it more time (a write was not applied) |
| `AuthenticationError` | The server refused the credentials (code 18) | Check the user, password and `auth_source` |
| `InvalidResponseError` | A reply bsonic cannot read (a datetime outside years 1-9999, a DBPointer) | Convert the stored value, or report a bug |
| `ShutdownError` | The client is closed, it was used before `fork()` (or the `bsonic.testing.MemoryStore` it uses was created before it), or the interpreter is exiting | Create a new `Client` (and store) |
| `UnsupportedFeatureError` | The in-memory MongoDB of `bsonic.testing` does not implement what the call asks for (a query operator, a pipeline stage, an expression operator, an option such as a collation, or a command such as `renameCollection`), or a command would hold more than it keeps in memory (more than 1 GiB of documents at once, a document of more than 512 MiB between two stages: servers return results in batches and write large sorts and groups to disk); the message names it, never what the documents hold. It is a `NotImplementedError` too | Run the test against a MongoDB server (see [Testing](../guides/testing.md#what-it-refuses)); for a command that holds too much, match fewer documents, `$project` only the fields needed before a `$sort` or a `$group`, or page through the results with a `$limit` |

Validation errors list their problems in `.errors`, one `FieldError` each: those of a model's
validation, each field that failed; an error that names one problem (an `InvalidDocumentError`, a
`DocumentTooLargeError`, a refused argument), that problem alone:

| `FieldError` | |
| --- | --- |
| `.path` | Where: a field (`"email"`), a path into it (`"address.city"`, `"tags[2]"`, `"labels['de']"`, `"metadata[…]"`), or `"__model__"` for a `@bsonic.validator` and for a problem of the whole document or request (a document too large, a refused argument) |
| `.message` | What is wrong and what is allowed (without the model's name) |
| `.value` | The offending value, when known (left out of `str()` and `repr()`) |

Messages mask the keys of dicts (`labels[…]`), which may be data. The `.path` of a model's
validation keeps them; that of an `InvalidDocumentError`, which bsonic finds as it encodes the
document, masks them as its message does (`metadata[…]`).

`BatchWriteError` lists the writes of the batch as `BatchWrite` records (`.unsent`), and the
failed ones as `FailedWrite`, a `BatchWrite` with its error (`.failed`), in the order of the
batch:

| `BatchWrite`, `FailedWrite` | |
| --- | --- |
| `.kind` | `"create"`, `"put"`, `"save"`, `"update"` or `"delete"`: the method that queued it |
| `.target` | The instance, or the id of a delete by id |
| `.model` | The model class |
| `.error` | (`FailedWrite`) The write's error, as the repository's method of the same name raises it |

`TransactionCanceledError` lists what each write of the transaction did as
`CancellationReason` records (`.cancellation_reasons`), in the order the writes were
registered:

| `CancellationReason` | |
| --- | --- |
| `.index` | The write's position in the transaction |
| `.operation` | What it was: `"update Account"`, `"check Account"`, ... |
| `.code` | `"ConditionalCheckFailed"` (its condition or version did not hold, or its document was gone), `"DuplicateKey"` (a unique index refused it), MongoDB's code name of another error, `"None"` (it did not fail; it was undone with the rest) or `"NotSent"` (it came after the write that failed) |
| `.error` | The error of a write that failed, as the repository's method of the same name raises it; `None` for the others |
| `.failed` | Whether it failed |
| `.target` | The instance, or the id of a write by id |

Errors pickle and copy with their attributes, so they cross process boundaries
(`multiprocessing`, task queues) intact.
