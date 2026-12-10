# Files (GridFS)

GridFS stores files in MongoDB, of any size: a bucket keeps a document per file in the collection
`<bucket>.files` (its id, name, length, upload date and metadata) and the file's bytes in
`<bucket>.chunks`, a document per chunk of 255 KiB. bsonic stores them as every MongoDB driver
does, so files it stores are read by PyMongo's, Node's or Java's GridFS, and the other way round.

Use it when files belong with the data: backups, sharding and transactions cover them, and no
second store needs credentials. Large public assets served to browsers are often better in object
storage (S3, GCS), with their keys in documents.

## A bucket

<!-- check-setup
import io
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

from bsonic import Attr

data = b"\x89PNG..." * 1000
user_id = bsonic.ObjectId()
path = Path(tempfile.mkdtemp()) / "report.pdf"
path.write_bytes(b"%PDF..." * 1000)


class Request:
    async def stream(self) -> AsyncIterator[bytes]:
        yield b"first piece"
        yield b"second piece"


request = Request()
-->
<!-- check -->
```python
avatars = client.gridfs("avatars")              # the bucket "avatars" of the default database
media = client.database("media").gridfs()       # the bucket "fs" of the database "media"
```

A bucket is cheap to make, and nothing is sent until it is used. `client.gridfs(name)` takes the
logical name, as `client.collection()` does (`collection_prefix` and `collection_names` apply);
`database.gridfs(name)` the name as it is. Its reads and writes take the read preference, read
concern and write concern of its database, or those given to `gridfs(...)` and
`bucket.with_options(...)`.

Files have `ObjectId` ids, unless the bucket is opened with another `id_type`: `str`, `int`,
`uuid.UUID`, or `object` for ids of any type (files that several tools stored; not `None`, a
list, a regular expression or a document with `$` keys, which MongoDB stores or matches as no
id). Every call checks
the ids it is given against it, so an id from a request is parsed first:

<!-- check -->
```python
reports = client.gridfs("reports", id_type=str)
await reports.upload("q4.pdf", b"%PDF...", id="2026-q4")      # a bucket of str ids needs one
pdf = await reports.read("2026-q4")

file_id = bsonic.ObjectId("5f1d7b2a9c3e4d0012345678")         # from a path parameter
```

## Uploading

`upload()` stores a file and returns its id:

<!-- check -->
```python
file_id = await avatars.upload("ada.png", data, metadata={"user": user_id, "type": "image/png"})
```

The bytes may be given as `bytes` (or any buffer: `bytearray`, `memoryview`), a file opened in
binary mode, or an iterable of pieces, asynchronous or not:

<!-- check -->
```python
with path.open("rb") as source:                       # read 1 MiB at a time
    report_id = await media.upload(path.name, source)

clip_id = await media.upload("upload.bin", request.stream())   # an async iterator of bytes
```

A file whose `read()` is not awaited (`open()`, `io.BytesIO`) blocks the event loop while it
reads: for files on disk under load, use an asynchronous one (`aiofiles`), whose `read()` bsonic
awaits. `chunk_size=` sets the size of the file's chunks (255 KiB by default, as the drivers'); a
bucket's own default is `gridfs(..., chunk_size=...)`.

`metadata` is a document stored with the file. Its keys are checked as a model's `dict` field's
are: one that starts with `$` or holds a `.` is refused before anything is sent.

For bytes that come in pieces from elsewhere (a callback, a parser), `open_upload()` gives an
upload to write them to. `async with` stores the file at the end of the block, or deletes what was
written when the block raises:

<!-- check -->
```python
async with avatars.open_upload("ada.png", metadata={"user": user_id}) as upload:
    async for piece in request.stream():
        await upload.write(piece)
upload.id                     # the file's id: known before the first write
```

The upload writes the chunks about 8 MiB at a time, then the files document, which makes the file
visible. Whatever the size of the file, the memory of the process rises by about 30 MiB as it
uploads (a batch of chunks, and the driver's copy of it as it is sent), and by about 14 MiB as it
downloads chunk by chunk ([performance](performance.md#files-in-gridfs)).

## Downloading

Iterate a download for the file's chunks, as `bytes`; `async with` gives the file's record first,
for a response's headers:

<!-- check -->
```python
async for chunk in avatars.download(file_id):
    ...                                                # write it to the response

async with avatars.download(file_id) as download:
    download.file.length                               # for Content-Length
    download.file.metadata                             # {"user": ..., "type": "image/png"}
    async for chunk in download:
        ...

image = await avatars.read(file_id)                    # the whole file, in memory
```

A download reads the files document, then the chunks about 8 MiB at a time, and checks each against
the files document: a chunk that is missing, or not the size the file's length and chunk size give
it, raises `GridFSCorruptFileError` (with the file's `.id` and the chunk's `.n`), and so does a
download that ends with fewer bytes than it reads (a middleware that sends a `get_more` again, or
retries one, loses batches of chunks). A download whose read failed raises that error again at every
later read (a copy: its class, message and code), rather than end as if the file had: open a new one
to read the file again. Outside a
session, it reads the next batch while the caller handles one. One task reads a download at a time:
a read that another task starts while one is in progress raises `RuntimeError`, as an async
generator's does, rather than share out the chunks; give each task a download of its own. A
download that is not read to its end is closed on the server at the end of `async with`, by `await
download.close()`, or when it is garbage collected. A missing file raises
`GridFSFileNotFoundError`, a `DocumentNotFoundError`.

In a web application, a generator of the chunks is the body of a streaming response (FastAPI's
and Starlette's `StreamingResponse` take one):

<!-- check -->
```python
async def avatar_body(file_id: bsonic.ObjectId) -> AsyncIterator[bytes]:
    async with avatars.download(file_id) as download:
        async for chunk in download:
            yield chunk
```

`start` and `end` read a range of the file's bytes, as a slice does (`data[start:end]`, clamped to
the file's length), and read only the chunks that hold them: an HTTP range request, or a part of a
video.

<!-- check -->
```python
head = await avatars.read(file_id, start=0, end=1024)
async for chunk in avatars.download(file_id, start=1_000_000):
    ...
```

Files of the same name are its revisions, ordered by their upload date. `download_by_name()` and
`read_by_name()` read the latest, or another revision: `0` is the first, `1` the second, `-1` the
latest, `-2` the one before it.

<!-- check -->
```python
latest = await avatars.read_by_name("ada.png")
first = await avatars.read_by_name("ada.png", revision=0)
```

## Finding files

`get()` reads the record of a file, `find()` those a filter matches, as `GridFSFile` records.
`GridFSFile` is generic in the bucket's id type: a function that returns one is annotated
`bsonic.GridFSFile[bsonic.ObjectId]` (`GridFSFile[str]` for a bucket of `id_type=str`), since
pyright's strict mode refuses the bare name and then every use of its value:

<!-- check -->
```python
async def avatars_of(user: bsonic.ObjectId) -> list[bsonic.GridFSFile[bsonic.ObjectId]]:
    return await avatars.find({"metadata.user": {"$eq": user}}, sort={"uploadDate": -1}).to_list()


file = await avatars.get(file_id)
file.id, file.filename, file.length, file.chunk_size, file.upload_date, file.metadata

async for file in avatars.find({"metadata.user": {"$eq": user_id}}, sort={"uploadDate": -1}, limit=10):
    print(file.filename, file.length)
revisions = await avatars.find(filename="ada.png").to_list()
```

`find()`'s filter is MongoDB's syntax on the files documents, whose fields are `_id`, `filename`,
`length`, `chunkSize`, `uploadDate` and `metadata`: put a value from a request in it as `{"$eq":
value}` ([values from user input](queries.md)). `filename=` matches a name as a value. The
bucket's `files` and `chunks` are its two collections, for what the bucket does not do (an index
on `metadata.user`, say).

## Renaming and deleting

<!-- check -->
```python
await avatars.rename(file_id, "ada-2026.png")
await avatars.rename_by_name("ada-2026.png", "ada.png")      # every revision; returns how many

await avatars.delete(file_id)                                # the files document, then the chunks
await avatars.delete_by_name("ada.png")                      # every revision; returns how many
```

`delete()` and `rename()` raise `GridFSFileNotFoundError` when no file has the id (`delete()`
deletes the chunks of the id first, which a failed upload may have left). `await bucket.drop()`
drops both collections: every file, and the indexes.

## Files and models

A model refers to a file with an ordinary `ObjectId` field:

<!-- check -->
```python
class Avatar(bsonic.Model, collection="avatar_records"):
    user_id: Attr[bsonic.ObjectId]
    file_id: Attr[bsonic.ObjectId]


file_id = await avatars.upload("ada.png", data)
avatar = await Avatar.create(client, user_id=user_id, file_id=file_id)
image = await avatars.read(avatar.file_id)
```

Deleting such a document does not delete its file. When the document owns the file (no other
document names it), say so with `field(owns_files="bucket")` (in a pydantic model,
`Annotated[..., bsonic.OwnsFiles("bucket")]`): every delete of the model layer deletes the files
the documents it deletes name, once it is applied, and so do the cascades of
[delete rules](modeling.md#delete-rules) that reach them (the attachments of a folder):

<!-- check -->
```python
class Folder(bsonic.Model, collection="folders"):
    name: Attr[str]


class Attachment(bsonic.Model, collection="attachments"):
    folder: Attr[bsonic.Ref[Folder]] = bsonic.field(on_delete="cascade", index=True)
    file_id: Attr[bsonic.ObjectId] = bsonic.field(owns_files="attachments")


attachments = client.gridfs("attachments")
folder = await Folder.create(client, name="Q4")
report_id = await attachments.upload("report.pdf", data)
await Attachment.create(client, folder=bsonic.Ref(folder), file_id=report_id)
await folder.delete()  # the folder, then its attachments (a cascade), then their files
assert [file async for file in attachments.find()] == []
```

The field holds the ids of files of that bucket (`client.gridfs("attachments")`, in the model's
database): one id, an optional one, or a list of them, of the bucket's id type. The files go after
the delete commits, a thousand per command; a cascade reads the ids of the files with those of
the documents it deletes. A delete that is refused or rolled back deletes none, and neither does
`rules=False`, a change of the field (`save()` of a new file id leaves the old file: delete it
there) or a write outside the model layer. The files are not in the delete's transaction: a
process that stops after the commit, or a failure to delete them then, leaves them in the bucket
with no document that names them, as garbage for a cleanup to find, and a `gridfs.files_left`
event says how many were left (never their ids), as it does when the commit's outcome stays unknown. A document never names a file that is gone.
[Files that documents own](modeling.md#files-that-documents-own) has the details.

Without `owns_files=`, delete the file where the document is deleted
(`await avatars.delete(avatar.file_id)` after `await avatar.delete()`). Delete the document first:
a file without a document is garbage a cleanup can find, a document whose file is gone is a broken
link. A file that another store keeps (an object store, a CDN) is no GridFS file: an `after_delete`
hook of the model deletes it, and a delete rule with
[`hooks=True`](modeling.md#hooks-of-the-documents-a-rule-reaches) runs that hook for the
documents its cascade deletes too, at the cost of reading them whole.

## Cancelled and failed uploads

A file is visible once its files document is written, which comes after every chunk was
acknowledged: no download ever finds a file whose chunks are not all there.

* An upload that is cancelled (a client that disconnected, `asyncio.timeout()`), or whose source
  raises, deletes the chunks it wrote, then raises. A write the server was still running when the
  cancellation came runs to its end first, so nothing it stored is missed; the deletion runs in a
  task of its own, which a second cancellation leaves running. If the deletion fails, the error
  the upload raises says so in a note.
* A `close()` of an upload of `open_upload()` that is cancelled outside an `async with` block
  leaves what it wrote: `close()` again finishes the upload and returns the file, also when the
  cancelled close had written the files document already (the file is read back, not written
  twice), and `abort()` deletes it.
* A `write()` of an upload of `open_upload()` that is cancelled outside an `async with` block may
  have taken part of its bytes (those before the batch of chunks it was sending, and that batch,
  which the server may have stored): `upload.length` counts the bytes the upload took. Writing the
  same bytes again would store them twice; write what follows them (`data[upload.length - before:]`,
  where `before` is the length before the cancelled write), or `abort()` the upload.
* An upload whose write fails (a network error, a timeout, a write the server refused) raises that
  error and leaves the chunks it wrote, as the GridFS specification asks: the failure that stopped
  it would likely stop a cleanup too. Without a files document no download finds them;
  `delete(id)` with the upload's id (`upload.id`) removes them.
* An id that a file of the bucket has already is refused with `DocumentAlreadyExistsError`, and
  the upload deletes the chunks it wrote (by their `_id`s: the other file's stay as they are). In
  a transaction, the refusal aborts the transaction, which takes them back.

## Indexes

GridFS needs two indexes: `{"filename": 1, "uploadDate": 1}` on the files collection, and the
unique `{"files_id": 1, "n": 1}` on the chunks collection. Before a bucket's first write in the
process, bsonic reads one files document; when the bucket has none, it creates the indexes that
are missing (as PyMongo and the other drivers do). Applications that create indexes as a
deployment step run `await bucket.ensure_indexes()` there, which returns the names of those it
created.

## Sessions, transactions and sharding

Every operation takes `session=`, and runs in its transaction when one is in progress:

<!-- check: server -->
```python
async def store(session: bsonic.Session) -> bsonic.ObjectId:
    file_id = await avatars.upload("ada.png", data, session=session)
    await Avatar.create(session, user_id=user_id, file_id=file_id)
    return file_id


await avatars.ensure_indexes()          # collections exist before a transaction writes to them
file_id = await client.run_transaction(store)
```

A transaction holds the whole file until it commits, and MongoDB limits how long one may run:
keep transactional files small. A download in a session reads each batch when it is needed, since
a session runs one operation at a time. Reading from secondaries may find a file whose chunks have
not reached the member that reads them, which raises `GridFSCorruptFileError`: read files in a
causally consistent session, or from the primary.

On a sharded cluster, shard the chunks collection on `{"files_id": 1, "n": 1}` (the files
collection is small and rarely needs it):

<!-- check: types -->
```python
await client.database("admin").command({"shardCollection": "app.avatars.chunks", "key": {"files_id": 1, "n": 1}})
```

## Observability

Each command of an upload or a download is an operation the client records, as any other:
`insert_many` of the chunks, `insert_one` of the files document, `find` and `get_more` of the
chunks, with what each moved (`bsonic.collect()`, metrics, events, middleware). With OpenTelemetry,
an upload is a span `gridfs.upload` whose children are its commands (`gridfs.download`,
`gridfs.delete`, `gridfs.delete_by_name`, `gridfs.drop` and `gridfs.ensure_indexes` too).

## Coming from PyMongo's GridFS

| PyMongo (`AsyncGridFSBucket`) | bsonic |
| --- | --- |
| `AsyncGridFSBucket(db, bucket_name="avatars")` | `client.database("app").gridfs("avatars")`, `client.gridfs("avatars")` |
| `upload_from_stream(name, source, metadata=...)` | `upload(name, source, metadata=...)` |
| `upload_from_stream_with_id(id, name, source)` | `upload(name, source, id=id)` |
| `open_upload_stream(name)`, `write()`, `close()`, `abort()` | `open_upload(name)`, `write()`, `close()`, `abort()` (or `async with`) |
| `open_download_stream(id)`, `read()`, `readchunk()` | `download(id)`: `async for chunk in ...`, `read()` |
| `open_download_stream_by_name(name, revision=-1)` | `download_by_name(name, revision=-1)` |
| `download_to_stream(id, destination)` | `async for chunk in bucket.download(id): destination.write(chunk)` |
| `find(filter)` of `GridOut` | `find(filter)` of `GridFSFile` records |
| `delete(id)`, `rename(id, name)`, `drop()` | the same, and `delete_by_name()`, `rename_by_name()` |
| `NoFile` | `GridFSFileNotFoundError` |
| `CorruptGridFile` | `GridFSCorruptFileError` |

Files stored by either are read by the other: the collections, documents, chunk numbering and
indexes are those of the specification. bsonic writes neither `md5` nor the deprecated
`contentType` and `aliases`: keep a content type in `metadata`.
