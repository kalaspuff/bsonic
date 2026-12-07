# 0039: GridFS buckets on the client, streamed in the core in batches, with uploads that leave no partial file

Status: Accepted (amends the [API design](../design/api.md)'s section 16, which left GridFS out)

## Context

Applications that store uploads in MongoDB use GridFS: a bucket keeps a document per file in
`<bucket>.files` and the file's bytes in `<bucket>.chunks`, as the drivers' GridFS specification
lays them out. MongoEngine has `FileField`; Beanie and the pydantic-based ODMs leave it to PyMongo's
`GridFSBucket`. bsonic had nothing ([#149](https://github.com/kalaspuff/bsonic/issues/149)):
section 16 of the API design said that the dict-level API reaches GridFS, but doing it by hand
means the protocol (chunk numbering, the unique index, partial uploads), so applications kept
PyMongo next to bsonic. Carl Oscar decided on 2026-12-07 to build it into bsonic rather than
document PyMongo next to it.

A file may be far larger than memory, and an upload may be cancelled (a client that disconnects,
`asyncio.timeout()`) or fail part way, leaving the chunks it wrote.

## Decision

* **A bucket on the client.** `client.gridfs("avatars")` is the bucket of a logical name in the
  default database (`collection_prefix` and `collection_names` apply, as to
  `client.collection()`), `client.database("media").gridfs()` the bucket `fs` of a database.
  Nothing is sent when it is made. It has `upload()`, `open_upload()`, `download()`, `read()`,
  their `_by_name` forms with revisions, `get()`, `find()` of typed `GridFSFile` records,
  `delete()`, `rename()`, `drop()` and `ensure_indexes()`; settings come from the database, or
  `with_options()`.
* **Files as the specification stores them.** The same two collections, documents and indexes,
  chunks of 255 KiB by default, `length` an `Int64` and `chunkSize` an `Int32`, revisions by
  `uploadDate`: files bsonic stores are read by every driver's GridFS, and the other way round,
  which the tests check against PyMongo's `AsyncGridFSBucket` both ways. Files documents of other
  tools (doubles for numbers, no `filename`) are read; the deprecated `md5`, `contentType` and
  `aliases` are not written.
* **Streamed in the core, in batches.** `bsonic_core::gridfs` builds each chunk's document straight
  into its BSON bytes and writes about 8 MiB of chunks per `insert_many` (ordered); a download
  reads about 8 MiB of chunks per batch (`find` of the chunks it needs, by `files_id` and a range of
  `n`, then `getMore`) and hands out slices of the batch, which the binding copies once into
  `bytes` (`read()` copies them once into the bytes it returns). An upload holds about one batch
  and the piece it takes (1 MiB), a download two batches (it reads the next while the caller
  handles one, outside a session, which runs one operation at a time), whatever the size of the
  file: measured, the process's memory rises by about 33 MiB over an upload (the driver's copy of
  the batch it sends included) and 14 MiB over a download, against PyMongo's 135 MiB and 28 MiB
  ([performance](../guides/performance.md#files-in-gridfs)). Each chunk is checked against the files document (its
  `n`, and its size from `length` and `chunkSize`): a missing, repeated or wrongly sized chunk
  raises `GridFSCorruptFileError`, and chunks beyond the length are left alone, as the
  specification allows. Everything goes through the core client's operations, so the in-memory
  MongoDB has GridFS too, and through `Client._call` with the commands' own operations
  (`insert_many`, `find`, `get_more`, ...), so that middleware, spans, metrics and `collect()` see
  each one; an operation of several commands runs in a span of its own (`gridfs.upload`).
* **A partial file is never visible, and a cancelled upload removes its chunks.** The files
  document is written last, once every chunk was acknowledged, so a reader never finds a file
  whose chunks are not all there. An upload whose source raises, or that is cancelled, is aborted:
  the chunks it sent are deleted, by their `_id`s (and `files_id`, with `$eq`), and its files
  document if it may have been written (by its id and its `uploadDate`). Neither ever deletes what
  another file of the same id stored: a write refused because the id is taken, a write whose outcome
  is unknown, or chunks stored beside another file's in a bucket without the unique index of the
  chunks (made by another tool) leave that file as it was. The upload keeps the `_id`s of the
  chunks it sent (12 bytes a chunk) for this, and deletes them 100,000 per command. Its writes run
  in tasks of their own in the core, so a cancellation leaves them running to their end and the
  abort knows what they stored; it waits for one still running, and runs in a task of its own that
  a second cancellation leaves running. A write that fails is not cleaned up, as the specification
  asks (the failure that stopped it would likely stop the cleanup too): its chunks stay, orphaned,
  which no download finds without a files document, and `delete(id)` removes them. A write refused
  because the id is taken is not a failure of that kind: the upload is aborted, since its chunks
  are its own and, in a bucket without the unique index of the chunks, would sit beside the other
  file's and make it unreadable (in a transaction, the refusal aborted the transaction, which took
  them back). An abort that fails adds a note to the error the upload raises.
* **Indexes as the specification asks, once per process.** Before a bucket's first write in the
  process, bsonic reads one files document from the primary; when there is none it creates the two
  indexes that are missing (compared by their keys, numbers by value). The check runs outside any
  session (a transaction cannot create indexes on collections that exist), and the client
  remembers each bucket it checked, so a bucket made per request costs nothing more.
  `ensure_indexes()` is the deployment step.
* **Ids are typed and matched as values.** A bucket's ids are `ObjectId` unless it is opened with
  `id_type=str`, `int`, `uuid.UUID` or `object` (any value BSON stores): every call checks the ids
  it is given, a files document of another id type raises `DocumentDecodeError`, and ids are
  matched with `$eq` (an id that is a document with operator keys, which MongoDB stores as no
  `_id`, is refused before it is sent). Names are `str`, matched with `$eq`; `metadata` is encoded
  strictly, as a model's `dict` field is (no key that starts with `$` or holds a `.`). A taken id
  raises `DocumentAlreadyExistsError`, once the upload deleted what it wrote.
* **Sessions and transactions where MongoDB allows them.** Every operation takes `session=`, and
  runs in its transaction. A sharded `fs.chunks` collection (shard key `{files_id: 1, n: 1}`)
  works as any other.
* **Files are not fields.** A model refers to a file with an ordinary `ObjectId` field; deleting
  the document does not delete the file, and nothing deletes it implicitly (section 16 of the API
  design: no cascades nobody declared).

## Consequences

* Applications drop PyMongo's GridFS for bsonic's, with the same files; the performance guide gives
  the throughput and client CPU of both.
* An upload's writes outlive a cancellation of the task that started them, within the client's
  `timeout`, and the task that was cancelled waits for its abort, unless it is cancelled again.
* Orphaned chunks of failed writes take space until `delete(id)` or a cleanup of the
  application's: they are invisible, not gone.
* A download from secondaries may find a file whose chunks have not reached the member it reads
  them from; a causally consistent session, or the primary, reads them all.
