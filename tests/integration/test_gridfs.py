"""GridFS buckets on every deployment and on the in-memory MongoDB, and files shared with PyMongo's GridFS."""

from __future__ import annotations

import array
import asyncio
import contextlib
import io
import os
import sysconfig
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import bsonic
from bsonic.errors import GridFSCorruptFileError, GridFSFileNotFoundError
from tests.integration.conftest import FailPoints, cancel_once_held

MIB = 1024 * 1024
CHUNK = 255 * 1024


def data(length: int) -> bytes:
    """``length`` bytes that differ from chunk to chunk (os.urandom is slow for large sizes)."""
    block = os.urandom(4096)
    return (block * (length // len(block) + 1))[:length]


@pytest.fixture
def bucket(database: bsonic.Database) -> bsonic.GridFSBucket[bsonic.ObjectId]:
    return database.gridfs("media")


async def counts(bucket: bsonic.GridFSBucket[Any]) -> tuple[int, int]:
    """The files documents and the chunks the bucket holds."""
    return await bucket.files.count_documents({}), await bucket.chunks.count_documents({})


# ---- files go up and come back --------------------------------------------------------------


@pytest.mark.parametrize("length", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 9 * MIB + 3])
async def test_files_of_every_size_go_up_and_come_back(
    bucket: bsonic.GridFSBucket[bsonic.ObjectId], length: int
) -> None:
    content = data(length)
    file_id = await bucket.upload("a.bin", content)
    assert isinstance(file_id, bsonic.ObjectId)
    assert await bucket.read(file_id) == content
    pieces = [piece async for piece in bucket.download(file_id)]
    assert b"".join(pieces) == content
    assert all(len(piece) == CHUNK for piece in pieces[:-1])
    assert await counts(bucket) == (1, -(-length // CHUNK))


async def test_files_documents_and_chunks_are_those_of_the_specification(
    bucket: bsonic.GridFSBucket[bsonic.ObjectId],
) -> None:
    before = datetime.now(UTC) - timedelta(seconds=1)
    file_id = await bucket.upload(
        "ada.png", data(CHUNK + 10), metadata={"user": "ada", "tags": ["a"]}, chunk_size=CHUNK
    )
    (stored,) = await bucket.files.find({}).to_list()
    assert list(stored) == ["_id", "length", "chunkSize", "uploadDate", "filename", "metadata"]
    assert stored["_id"] == file_id
    assert (stored["length"], stored["chunkSize"], stored["filename"]) == (CHUNK + 10, CHUNK, "ada.png")
    assert before <= stored["uploadDate"] <= datetime.now(UTC) + timedelta(seconds=1)  # room for clocks (#205)
    assert stored["metadata"] == {"user": "ada", "tags": ["a"]}
    chunks = await bucket.chunks.find({}, sort={"n": 1}).to_list()
    assert [list(chunk) for chunk in chunks] == [["_id", "files_id", "n", "data"]] * 2
    assert [(chunk["files_id"], chunk["n"], len(chunk["data"])) for chunk in chunks] == [
        (file_id, 0, CHUNK),
        (file_id, 1, 10),
    ]
    assert all(isinstance(chunk["_id"], bsonic.ObjectId) for chunk in chunks)

    file = await bucket.get(file_id)
    assert file == bsonic.GridFSFile(
        id=file_id,
        filename="ada.png",
        length=CHUNK + 10,
        chunk_size=CHUNK,
        upload_date=stored["uploadDate"],
        metadata={"user": "ada", "tags": ["a"]},
    )


async def test_an_empty_file_has_a_files_document_and_no_chunks(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    file_id = await bucket.upload("empty", b"")
    assert await bucket.read(file_id) == b""
    assert [piece async for piece in bucket.download(file_id)] == []
    assert (await bucket.get(file_id)).length == 0
    assert await counts(bucket) == (1, 0)


class Pieces:
    """An object with an awaited read(), as aiofiles' files and asyncio's StreamReader have."""

    def __init__(self, content: bytes) -> None:
        self._stream = io.BytesIO(content)
        self.reads = 0

    async def read(self, size: int = -1) -> bytes:
        self.reads += 1
        await asyncio.sleep(0)
        return self._stream.read(size)


async def test_uploads_read_every_kind_of_source(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    content = data(3 * MIB + 5)

    async def asynchronous() -> AsyncIterator[bytes]:
        for start in range(0, len(content), 100_000):
            yield content[start : start + 100_000]

    def synchronous() -> Iterator[memoryview]:
        view = memoryview(content)
        for start in range(0, len(content), 300_000):
            yield view[start : start + 300_000]

    readable = Pieces(content)
    sources: list[Any] = [
        content,
        bytearray(content),
        memoryview(content),
        io.BytesIO(content),
        readable,
        asynchronous(),
        synchronous(),
        [content[:10], b"", content[10:]],
    ]
    for source in sources:
        file_id = await bucket.upload("source", source)
        assert await bucket.read(file_id) == content, type(source).__name__
    assert readable.reads == 5  # pieces of 1 MiB, then the end

    numbers = array.array("i", range(1000))  # a buffer of another format: its bytes
    file_id = await bucket.upload("numbers", numbers)
    assert await bucket.read(file_id) == numbers.tobytes()


async def test_an_upload_written_in_pieces(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    async with bucket.open_upload("pieces", chunk_size=10, metadata={"step": 1}) as upload:
        assert upload.file is None
        for piece in (b"abc", bytearray(b"defghijkl"), memoryview(b"mnopqrstuvw")):
            await upload.write(piece)
        assert upload.length == 23
    assert upload.file is not None
    assert (upload.file.id, upload.file.length, upload.file.chunk_size) == (upload.id, 23, 10)
    assert await upload.close() is upload.file
    assert await bucket.read(upload.id) == b"abcdefghijklmnopqrstuvw"
    assert await bucket.chunks.count_documents({}) == 3
    with pytest.raises(bsonic.ValidationError, match="has all its bytes"):
        await upload.write(b"more")


async def test_ranges_read_the_bytes_asked_for(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    content = data(1000)
    file_id = await bucket.upload("range", content, chunk_size=100)
    for start, end in [(0, 1000), (0, 1), (99, 101), (100, 200), (150, 950), (999, 1000), (500, 500), (0, 0)]:
        assert await bucket.read(file_id, start=start, end=end) == content[start:end], (start, end)
    assert await bucket.read(file_id, start=950) == content[950:]
    assert await bucket.read(file_id, end=50) == content[:50]
    # Clamped to the file's length, as slices are.
    assert await bucket.read(file_id, start=900, end=5000) == content[900:]
    assert await bucket.read(file_id, start=2000) == b""
    with bsonic.collect() as usage:
        await bucket.read(file_id, start=250, end=420)
    find = next(record for record in usage.records if record.collection == "media.chunks")
    assert find.documents_read == 3  # chunks 2, 3 and 4 only


async def test_downloads_give_their_file_first(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    file_id = await bucket.upload("report.pdf", data(3000), chunk_size=1000)
    download = bucket.download(file_id)
    with pytest.raises(RuntimeError, match="not open yet"):
        download.file  # noqa: B018
    async with download:
        assert (download.file.filename, download.file.length) == ("report.pdf", 3000)
        assert len(await anext(download)) == 1000
        assert len(await download.read()) == 2000
    assert repr(download).endswith("closed>")
    assert [piece async for piece in download] == []


async def test_files_of_the_same_name_are_its_revisions(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    # Revisions are in the order of their upload date, which has millisecond precision: the order of
    # two uploads of the same millisecond is undefined, here as in the GridFS specification and
    # MongoDB's drivers, so each upload waits until the clock has passed the last one's date (#529).
    dates = []
    for revision in range(3):
        uploaded = await bucket.get(await bucket.upload("notes.txt", f"revision {revision}".encode()))
        dates.append(uploaded.upload_date)
        deadline = asyncio.get_running_loop().time() + 5
        while datetime.now(UTC) - uploaded.upload_date < timedelta(milliseconds=1):
            assert asyncio.get_running_loop().time() < deadline, "the clock did not pass the upload's date"
            await asyncio.sleep(0.001)
    assert dates == sorted(set(dates))
    await bucket.upload("other.txt", b"other")
    expected = {0: 0, 1: 1, 2: 2, -1: 2, -2: 1, -3: 0}
    for revision, which in expected.items():
        assert await bucket.read_by_name("notes.txt", revision=revision) == f"revision {which}".encode()
    async with bucket.download_by_name("notes.txt") as download:
        assert download.file.filename == "notes.txt"
        assert await download.read() == b"revision 2"
    for revision in (3, -4):
        with pytest.raises(GridFSFileNotFoundError) as caught:
            await bucket.read_by_name("notes.txt", revision=revision)
        assert (caught.value.filename, caught.value.revision, caught.value.bucket) == ("notes.txt", revision, "media")
    with pytest.raises(GridFSFileNotFoundError, match="no revision 0 of a file of this name"):
        await bucket.read_by_name("missing.txt", revision=0)


async def test_find_get_rename_and_delete(bucket: bsonic.GridFSBucket[bsonic.ObjectId]) -> None:
    ada = await bucket.upload("ada.png", b"a" * 10, metadata={"user": "ada"})
    bob = await bucket.upload("bob.png", b"b" * 20, metadata={"user": "bob"})
    old = await bucket.upload("bob.png", b"c" * 5, metadata={"user": "bob"})

    files = await bucket.find({"metadata.user": {"$eq": "bob"}}, sort={"length": 1}).to_list()
    assert [(file.id, file.length) for file in files] == [(old, 5), (bob, 20)]
    assert [file.id async for file in bucket.find(filename="ada.png")] == [ada]
    assert [file.id async for file in bucket.find({"length": {"$gt": 5}}, filename="bob.png")] == [bob]
    async with bucket.find(sort={"filename": 1}, skip=1, limit=1) as cursor:
        assert [file.filename async for file in cursor] == ["bob.png"]

    await bucket.rename(ada, "ada-2.png")
    assert (await bucket.get(ada)).filename == "ada-2.png"
    assert await bucket.rename_by_name("bob.png", "robert.png") == 2
    assert {file.filename async for file in bucket.find()} == {"ada-2.png", "robert.png"}

    await bucket.delete(ada)
    with pytest.raises(GridFSFileNotFoundError) as caught:
        await bucket.get(ada)
    assert caught.value.id == ada
    assert isinstance(caught.value, bsonic.DocumentNotFoundError)
    for missing in (bucket.delete(ada), bucket.rename(ada, "x"), bucket.read(ada)):
        with pytest.raises(GridFSFileNotFoundError, match="bucket media has no file with this id"):
            await missing
    assert await bucket.delete_by_name("robert.png") == 2
    assert await counts(bucket) == (0, 0)
    for missing in (bucket.delete_by_name("robert.png"), bucket.rename_by_name("robert.png", "x")):
        with pytest.raises(GridFSFileNotFoundError, match="no file of this name"):
            await missing


async def test_deleting_a_file_without_a_files_document_deletes_its_chunks(
    bucket: bsonic.GridFSBucket[bsonic.ObjectId],
) -> None:
    file_id = await bucket.upload("orphan", data(3 * CHUNK))
    await bucket.files.delete_one({"_id": file_id})
    with pytest.raises(GridFSFileNotFoundError):
        await bucket.delete(file_id)
    assert await counts(bucket) == (0, 0)


async def test_drop_drops_both_collections(database: bsonic.Database, bucket: bsonic.GridFSBucket[Any]) -> None:
    await bucket.upload("a", b"a")
    await bucket.drop()
    assert not {"media.files", "media.chunks"} & set(await database.list_collection_names())
    # The next write checks the indexes again.
    await bucket.upload("a", b"a")
    assert len(await bucket.chunks.list_indexes()) == 2


# ---- indexes --------------------------------------------------------------------------------


async def test_the_first_write_creates_the_indexes_of_an_empty_bucket(bucket: bsonic.GridFSBucket[Any]) -> None:
    await bucket.upload("a", b"a")
    files = {index["name"]: index for index in await bucket.files.list_indexes()}
    chunks = {index["name"]: index for index in await bucket.chunks.list_indexes()}
    assert files["filename_1_uploadDate_1"]["key"] == {"filename": 1, "uploadDate": 1}
    assert chunks["files_id_1_n_1"]["key"] == {"files_id": 1, "n": 1}
    assert chunks["files_id_1_n_1"]["unique"] is True
    assert await bucket.ensure_indexes() == []


async def test_a_bucket_with_files_is_left_as_it_is(database: bsonic.Database, client: bsonic.Client) -> None:
    bucket = database.gridfs("legacy")
    await bucket.files.insert_one({"_id": 1, "length": 0, "chunkSize": 10, "uploadDate": datetime.now(UTC)})
    with bsonic.collect() as usage:
        await bucket.upload("a", b"a")
        await bucket.upload("b", b"b")
    assert [record.operation for record in usage.records] == [
        "find_one",  # the files collection is not empty: no index is created
        "insert_many",
        "insert_one",
        "insert_many",
        "insert_one",
    ]
    assert [index["name"] for index in await bucket.chunks.list_indexes()] == ["_id_"]
    # Another bucket object of the same client: checked already.
    other = client.database(database.name).gridfs("legacy")
    with bsonic.collect() as usage:
        await other.upload("c", b"c")
    assert usage.records[0].operation == "insert_many"


@pytest.mark.server("the createIndexes command, sent as the shell sends it")
async def test_indexes_that_exist_are_compared_by_value(database: bsonic.Database) -> None:
    bucket = database.gridfs("shell")
    # As the shell creates them: doubles, and other names.
    await database.command(
        {"createIndexes": "shell.files", "indexes": [{"key": {"filename": 1.0, "uploadDate": 1.0}, "name": "by_name"}]}
    )
    await database.command(
        {"createIndexes": "shell.chunks", "indexes": [{"key": {"files_id": 1.0, "n": 1}, "name": "x", "unique": True}]}
    )
    assert await bucket.ensure_indexes() == []
    assert len(await bucket.files.list_indexes()) == 2


# ---- ids ------------------------------------------------------------------------------------


async def test_buckets_of_other_id_types(database: bsonic.Database) -> None:
    named = database.gridfs("named", id_type=str)
    assert await named.upload("a", b"by name", id="report-2026") == "report-2026"
    assert await named.read("report-2026") == b"by name"
    numbered = database.gridfs("numbered", id_type=int)
    await numbered.upload("a", b"by number", id=2**40)
    assert (await numbered.get(2**40)).id == 2**40
    keyed = database.gridfs("keyed", id_type=uuid.UUID)
    key = uuid.uuid4()
    await keyed.upload("a", b"by uuid", id=key)
    assert [file.id async for file in keyed.find()] == [key]
    with pytest.raises(TypeError, match="give the upload one"):
        await named.upload("a", b"x")
    with pytest.raises(TypeError, match="have str ids, got int"):
        await named.read(1)  # type: ignore[arg-type]

    # A bucket read with another id type refuses the files it cannot type; object reads them all.
    with pytest.raises(bsonic.DocumentDecodeError, match="open the bucket with id_type=str"):
        await database.gridfs("named").find().to_list()
    anything = database.gridfs("named", id_type=object)
    other = await anything.upload("b", b"any")
    assert isinstance(other, bsonic.ObjectId)
    assert {file.id async for file in anything.find()} == {"report-2026", other}


async def test_ids_and_names_from_user_input_are_matched_as_values(database: bsonic.Database) -> None:
    bucket = database.gridfs("input", id_type=object)
    await bucket.upload("$secret", b"secret", id="a")
    operator: Any = {"$gt": ""}
    # A document with operators is no id MongoDB stores: refused before anything is sent.
    for call in (bucket.read, bucket.delete, bucket.get):
        with pytest.raises(ValueError, match="cannot hold keys that start with"):
            await call(operator)
    with pytest.raises(ValueError, match="cannot hold keys that start with"):
        await bucket.read({"user": [{"$ne": 1}]})
    # Another document is an id like any other, matched as a value.
    with pytest.raises(GridFSFileNotFoundError):
        await bucket.read({"user": 1})
    with pytest.raises(TypeError, match="have ObjectId ids, got dict"):
        await database.gridfs("input").read(operator)
    assert await bucket.read_by_name("$secret") == b"secret"
    assert [file.id async for file in bucket.find(filename="$secret")] == ["a"]
    with pytest.raises(TypeError, match="filename must be a str"):
        bucket.download_by_name(operator)
    with pytest.raises(TypeError):
        bucket.find(filename=operator)
    with pytest.raises(bsonic.InvalidDocumentError, match="keys must not start with"):
        await bucket.upload("m", b"x", metadata={"owner": {"$ne": None}})
    with pytest.raises(bsonic.InvalidDocumentError):
        await bucket.upload("m", b"x", metadata={"a.b": 1})
    assert await bucket.files.count_documents({}) == 1


async def test_an_id_that_is_taken_is_refused(database: bsonic.Database) -> None:
    bucket = database.gridfs("taken", id_type=str)
    full = data(3 * CHUNK)
    await bucket.upload("full", full, id="full")
    await bucket.upload("empty", b"", id="empty")
    for file_id, content in (("full", b"again"), ("empty", data(2 * CHUNK)), ("empty", b"")):
        with pytest.raises(bsonic.DocumentAlreadyExistsError, match="has a file with this id") as caught:
            await bucket.upload("again", content, id=file_id)
        assert (caught.value.id, caught.value.code) == (file_id, 11000)
    assert await bucket.read("full") == full
    assert await bucket.read("empty") == b""
    # The refused upload beside the empty file deleted the chunks it had stored.
    assert await counts(bucket) == (2, 3)


async def test_a_taken_id_in_a_bucket_without_indexes_leaves_the_other_file_whole(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    # A file another tool stored, in a bucket without the unique index of the chunks: the upload's
    # chunks are stored beside it, and its files document is refused.
    bucket = client.database(database.name).gridfs("unindexed")
    content = data(3 * CHUNK)
    file_id = bsonic.ObjectId()
    await bucket.files.insert_one(
        {"_id": file_id, "length": len(content), "chunkSize": CHUNK, "uploadDate": datetime.now(UTC)}
    )
    await bucket.chunks.insert_many(
        [{"files_id": file_id, "n": n, "data": content[n * CHUNK : (n + 1) * CHUNK]} for n in range(3)]
    )
    with pytest.raises(bsonic.DocumentAlreadyExistsError, match="has a file with this id"):
        await bucket.upload("again", data(2 * CHUNK), id=file_id)
    upload = bucket.open_upload("again", id=file_id)
    await upload.write(data(9 * MIB))  # a batch of chunks, stored
    with pytest.raises(bsonic.DocumentAlreadyExistsError):
        await upload.close()
    assert await counts(bucket) == (1, 3)
    assert await bucket.read(file_id) == content


# ---- what a cancelled or failed upload leaves -------------------------------------------------


async def wait_for(condition: Any, timeout: float = 30) -> None:
    async with asyncio.timeout(timeout):
        while not await condition():  # noqa: ASYNC110 - polls the deployment
            await asyncio.sleep(0.02)


async def test_a_cancelled_upload_deletes_its_chunks(bucket: bsonic.GridFSBucket[Any]) -> None:
    release = asyncio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield data(9 * MIB)  # a batch of chunks is written
        await release.wait()
        yield b"never"

    task = asyncio.ensure_future(bucket.upload("cancelled", source()))
    await wait_for(lambda: _has_chunks(bucket))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await counts(bucket) == (0, 0)


async def _has_chunks(bucket: bsonic.GridFSBucket[Any]) -> bool:
    return await bucket.chunks.count_documents({}) > 0


async def test_an_upload_cancelled_while_its_write_is_held_deletes_what_the_write_stored(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("held")
    await bucket.ensure_indexes()
    async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(bucket.upload("held", data(3 * CHUNK)), fail_points)
    # The abort waited for the insert the server held, and deleted its chunks.
    assert await counts(bucket) == (0, 0)


async def test_a_second_cancellation_leaves_the_abort_running(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("twice")
    release = asyncio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield data(9 * MIB)
        await release.wait()
        yield b"never"

    task = asyncio.ensure_future(bucket.upload("twice", source()))
    await wait_for(lambda: _has_chunks(bucket))
    async with fail_points.fail(["delete"], blockConnection=True, blockTimeMS=1000):
        task.cancel()
        await fail_points.entered()  # the abort's delete is held
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await bucket.chunks.count_documents({}) > 0
    await wait_for(lambda: _no_chunks(bucket))
    assert await counts(bucket) == (0, 0)


async def _no_chunks(bucket: bsonic.GridFSBucket[Any]) -> bool:
    return await bucket.chunks.count_documents({}) == 0


async def test_an_upload_whose_source_fails_deletes_its_chunks_and_raises_the_error(
    bucket: bsonic.GridFSBucket[Any],
) -> None:
    def source() -> Iterator[bytes]:
        yield data(9 * MIB)
        raise ValueError("the source failed")

    with pytest.raises(ValueError, match="the source failed"):
        await bucket.upload("failed", source())
    assert await counts(bucket) == (0, 0)
    with pytest.raises(TypeError, match="takes bytes, got int"):
        await bucket.upload("bad piece", [data(9 * MIB), 1])  # type: ignore[list-item]
    assert await counts(bucket) == (0, 0)


async def test_an_abort_that_fails_is_noted_on_the_error(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("noted")

    def source() -> Iterator[bytes]:
        yield data(9 * MIB)
        raise ValueError("the source failed")

    async with fail_points.fail(["delete"], errorCode=2):
        with pytest.raises(ValueError, match="the source failed") as caught:
            await bucket.upload("noted", source())
    assert await bucket.files.count_documents({}) == 0
    # The note names the chunks left behind (with the id bsonic made, which the caller never saw),
    # and how to delete them.
    left = await bucket.chunks.find_one({})
    assert left is not None
    (note,) = caught.value.__notes__
    assert note.startswith("bsonic could not delete what the GridFS upload wrote (")
    assert f"its chunks stay in {database.name}.noted.chunks with files_id the file id {left['files_id']!r}" in note
    assert "Delete them with bucket.delete(id)" in note
    assert "bucket.chunks.delete_many({'files_id': {'$eq': id}})" in note
    # As it says: delete() deletes them, though no files document has the id.
    with pytest.raises(bsonic.GridFSFileNotFoundError):
        await bucket.delete(left["files_id"])
    assert await counts(bucket) == (0, 0)

    # An id the caller gave is theirs: the note leaves it out.
    named = client.database(database.name).gridfs("named", id_type=str)
    async with fail_points.fail(["delete"], errorCode=2):
        with pytest.raises(ValueError, match="the source failed") as caught:
            await named.upload("given", source(), id="ada-passport-scan")
    (note,) = caught.value.__notes__
    assert "with files_id the upload's file id (the id= it was given)" in note
    assert "ada-passport-scan" not in note
    await named.chunks.delete_many({"files_id": {"$eq": "ada-passport-scan"}})  # as it says
    assert await counts(named) == (0, 0)


async def test_a_failed_write_raises_its_error_and_leaves_chunks_no_download_finds(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("failed")
    upload = bucket.open_upload("failed")
    await upload.write(data(33 * CHUNK))  # one batch: every chunk is written
    assert await bucket.chunks.count_documents({}) == 33
    async with fail_points.fail(["insert"], errorCode=2):
        with pytest.raises(bsonic.ServerError) as caught:
            await upload.close()
    assert caught.value.code == 2
    # As the specification asks, the chunks stay: without a files document, nothing reads them.
    assert await counts(bucket) == (0, 33)
    with pytest.raises(bsonic.ValidationError, match="a write of this GridFS upload failed"):
        await upload.write(b"more")
    with pytest.raises(GridFSFileNotFoundError):
        await bucket.read(upload.id)
    with pytest.raises(GridFSFileNotFoundError):  # it deletes the chunks, then says that no file has the id
        await bucket.delete(upload.id)
    assert await counts(bucket) == (0, 0)


async def test_an_upload_closed_by_its_block_or_aborted_by_its_error(bucket: bsonic.GridFSBucket[Any]) -> None:
    upload = bucket.open_upload("aborted")
    with pytest.raises(KeyError):  # noqa: PT012 - the block's error aborts the upload
        async with upload:
            await upload.write(data(9 * MIB))
            raise KeyError("the block failed")
    assert await counts(bucket) == (0, 0)
    with pytest.raises(bsonic.ValidationError, match="aborted"):
        await upload.write(b"more")
    async with bucket.open_upload("closed") as upload:
        await upload.write(b"kept")
    await upload.abort()  # an abort after the file was stored deletes it
    assert await counts(bucket) == (0, 0)


async def test_an_upload_cancelled_while_its_block_closes_it_is_aborted(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("closing")
    await bucket.ensure_indexes()

    async def block() -> None:
        async with bucket.open_upload("closing") as upload:
            await upload.write(data(3 * CHUNK))  # less than a batch: the end of the block writes it

    async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(block(), fail_points)
    # The abort waited for the insert the server held, and deleted its chunks.
    assert await counts(bucket) == (0, 0)


async def test_an_abort_spares_another_file_of_the_id_in_a_bucket_without_indexes(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    # A file another tool stored, in a bucket without the unique index of the chunks.
    bucket = client.database(database.name).gridfs("unindexed")
    content = data(3 * CHUNK)
    file_id = bsonic.ObjectId()
    await bucket.files.insert_one(
        {"_id": file_id, "length": len(content), "chunkSize": CHUNK, "uploadDate": datetime.now(UTC)}
    )
    await bucket.chunks.insert_many(
        [{"files_id": file_id, "n": n, "data": content[n * CHUNK : (n + 1) * CHUNK]} for n in range(3)]
    )
    release = asyncio.Event()

    async def source() -> AsyncIterator[bytes]:
        yield data(9 * MIB)  # stored beside the other file's chunks
        await release.wait()
        yield b"never"

    task = asyncio.ensure_future(bucket.upload("again", source(), id=file_id))
    await wait_for(lambda: _more_chunks_than(bucket, 3))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await counts(bucket) == (1, 3)
    assert await bucket.read(file_id) == content


async def _more_chunks_than(bucket: bsonic.GridFSBucket[Any], count: int) -> bool:
    return await bucket.chunks.count_documents({}) > count


async def test_closing_again_after_a_close_whose_files_insert_failed_raises_again(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("failed_close")
    await bucket.ensure_indexes()
    upload = bucket.open_upload("failed")
    await upload.write(data(3 * CHUNK))
    core = upload._core
    assert core is not None
    if core.finish():
        await upload._flush(core)  # the chunks are written: the next insert is the files document's
    concern = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}
    async with fail_points.fail(["insert"], writeConcernError=concern):
        with pytest.raises(bsonic.WriteConcernError):
            await upload.close()
    # Applied but not acknowledged: closing again does not turn the failure into a success.
    with pytest.raises(bsonic.BsonicError, match="a write of this GridFS upload failed"):
        await upload.close()
    assert upload.file is None


async def test_closing_again_after_a_close_cancelled_once_it_wrote_the_file_returns_the_file(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("again")
    await bucket.ensure_indexes()
    content = data(3 * CHUNK)
    upload = bucket.open_upload("again")
    await upload.write(content)
    # close() writes the chunks, then the files document: it is cancelled while the server holds the second.
    # The cancellation lands within the hold only if the server's answer to waitForFailPoint (which polls)
    # and the event loop's turn take less than it: 300 ms was too short for a loaded runner (#611).
    async with fail_points.fail(["insert"], times=2, blockConnection=True, blockTimeMS=1000):
        await cancel_once_held(upload.close(), fail_points, commands=2)
    file = await upload.close()  # the file is stored: closing again returns it
    assert (file.id, file.length, upload.file) == (upload.id, len(content), file)
    assert await counts(bucket) == (1, 3)
    assert await bucket.read(upload.id) == content
    await upload.abort()  # it is an upload whose file is stored, which an abort deletes
    assert await counts(bucket) == (0, 0)


async def test_a_cancelled_write_took_the_bytes_that_length_counts_and_the_upload_goes_on_after_them(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("partial")
    await bucket.ensure_indexes()
    content = data(20 * MIB)
    upload = bucket.open_upload("partial", chunk_size=MIB)
    # write() sends a batch of chunks once about 8 MiB are ready: it is cancelled while the server holds it.
    async with fail_points.fail(["insert"], times=1, blockConnection=True, blockTimeMS=1000):  # as above
        await cancel_once_held(upload.write(content), fail_points)
    taken = upload.length
    assert 0 < taken < len(content)  # part of it: not all, not nothing
    await upload.write(content[taken:])  # the rest, after what it took
    file = await upload.close()
    assert file.length == len(content)
    assert await bucket.read(upload.id) == content


async def test_closing_again_after_a_cancelled_close_stores_the_file_once(
    bucket: bsonic.GridFSBucket[Any],
) -> None:
    await bucket.ensure_indexes()
    content = data(9 * MIB + 5)  # a batch of chunks written by write(), the rest and the files document by close()
    for steps in range(0, 60, 2):
        upload = bucket.open_upload("again", chunk_size=MIB)
        await upload.write(content)
        task = asyncio.ensure_future(upload.close())
        for _ in range(steps):  # cancelled at each step of the close
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        file = await upload.close()
        assert file.id == upload.id, steps
        assert await bucket.read(upload.id) == content, steps
        assert await bucket.files.count_documents({"_id": upload.id}) == 1, steps
        assert await bucket.chunks.count_documents({"files_id": upload.id}) == 10, steps


# ---- downloads ------------------------------------------------------------------------------


async def test_a_corrupt_file_fails_its_download(bucket: bsonic.GridFSBucket[Any]) -> None:
    content = data(1000)
    file_id = await bucket.upload("corrupt", content, chunk_size=100)
    await bucket.chunks.delete_one({"files_id": file_id, "n": 4})
    with pytest.raises(GridFSCorruptFileError, match=r"chunk 4 of 10 is missing") as caught:
        await bucket.read(file_id)
    assert (caught.value.id, caught.value.n) == (file_id, 4)
    assert await bucket.read(file_id, end=400) == content[:400]  # the chunks before it read
    await bucket.chunks.insert_one({"files_id": file_id, "n": 4, "data": b"short"})
    with pytest.raises(GridFSCorruptFileError, match="is 5 bytes, and the file's length and chunk size make it 100"):
        await bucket.read(file_id)
    await bucket.files.update_one({"_id": file_id}, {"$set": {"length": -1}})
    with pytest.raises(GridFSCorruptFileError, match="its length is not a whole number of bytes") as caught:
        await bucket.get(file_id)
    assert caught.value.n is None


@pytest.mark.parametrize(
    ("chunks", "chunk_size", "start", "end"),
    [
        (10, 100, None, None),  # one batch
        (10, 100, 0, 450),  # a range: its last chunk
        (20, MIB, None, None),  # batches of 8 MiB, the duplicate in the last
        (16, MIB, None, None),  # as many chunks as two whole batches of 8 MiB would hold
    ],
)
async def test_a_duplicated_last_chunk_fails_the_download_in_a_bucket_without_indexes(
    client: bsonic.Client, database: bsonic.Database, chunks: int, chunk_size: int, start: int | None, end: int | None
) -> None:
    # A file another tool stored, in a bucket without the unique index of the chunks: the last
    # chunk stored twice (with other data) is as corrupt as a chunk in the middle stored twice.
    bucket = client.database(database.name).gridfs("unindexed")
    content = data(chunks * chunk_size)
    file_id = bsonic.ObjectId()
    await bucket.files.insert_one(
        {"_id": file_id, "length": len(content), "chunkSize": chunk_size, "uploadDate": datetime.now(UTC)}
    )
    for n in range(chunks):
        await bucket.chunks.insert_one(
            {"files_id": file_id, "n": n, "data": content[n * chunk_size : (n + 1) * chunk_size]}
        )
    last = (chunks if end is None else -(-end // chunk_size)) - 1
    await bucket.chunks.insert_one({"files_id": file_id, "n": last, "data": bytes(chunk_size)})
    with pytest.raises(GridFSCorruptFileError, match=rf"chunk {last} of {chunks} is stored twice") as caught:
        await bucket.read(file_id, start=start, end=end)
    assert (caught.value.id, caught.value.n) == (file_id, last)


@pytest.mark.parametrize("how", ["read", "iterate"])
async def test_a_read_after_a_failed_read_raises_again(bucket: bsonic.GridFSBucket[Any], how: str) -> None:
    content = data(20 * MIB)
    file_id = await bucket.upload("corrupt", content, chunk_size=MIB)
    await bucket.chunks.delete_one({"files_id": file_id, "n": 12})
    download = bucket.download(file_id)
    pieces: list[bytes] = []

    async def consume() -> None:
        if how == "read":
            await download.read()
        else:
            pieces.extend([piece async for piece in download])

    with pytest.raises(GridFSCorruptFileError, match="chunk 12 of 20 is missing") as caught:
        await consume()
    assert b"".join(pieces) == content[: len(b"".join(pieces))]
    # The download does not end as if the file had: every later read raises the error again.
    for _ in range(2):
        with pytest.raises(GridFSCorruptFileError) as again:
            await download.read()
        assert (str(again.value), again.value.id, again.value.n) == (str(caught.value), file_id, 12)
        assert again.value is not caught.value  # a new error: the download keeps no traceback of the read
        with pytest.raises(GridFSCorruptFileError):
            await anext(download)
    await download.close()


async def test_a_cancelled_read_leaves_its_batch_to_the_next(bucket: bsonic.GridFSBucket[Any]) -> None:
    content = data(20 * MIB)
    file_id = await bucket.upload("big", content, chunk_size=MIB)
    pieces: list[bytes] = []
    async with bucket.download(file_id) as download:
        for _ in range(8):  # the first batch
            pieces.append(await anext(download))
        reading = asyncio.ensure_future(anext(download))
        await asyncio.sleep(0)
        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        pieces.extend([piece async for piece in download])
    assert b"".join(pieces) == content


async def test_a_closed_download_reads_nothing_more(bucket: bsonic.GridFSBucket[Any]) -> None:
    file_id = await bucket.upload("big", data(20 * MIB), chunk_size=MIB)
    download = bucket.download(file_id)
    assert len(await anext(download)) == MIB
    await download.close()
    assert [piece async for piece in download] == []
    unopened = bucket.download(file_id)
    await unopened.close()
    with pytest.raises(bsonic.ShutdownError, match="closed"):
        await unopened.open()


async def test_reads_join_whole_batches_after_any_chunks_already_read(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    bucket = client.database(database.name).gridfs("joined")
    content = data(20 * MIB + 5)
    file_id = await bucket.upload("big", content, chunk_size=MIB)
    assert await bucket.read(file_id) == content
    assert await bucket.read(file_id, start=3, end=17 * MIB) == content[3 : 17 * MIB]
    async with bucket.download(file_id) as download:
        assert download._ahead is not None  # opening started reading the second batch ahead
        first = await anext(download)  # the first batch came as chunks
        assert first + await download.read() == content
        assert await download.read() == b""
    # The batches read() asks for are copied once, into the bytes it returns, and only once. In a
    # session no batch is read ahead: this read of the native download is the only one.
    async with client.start_session() as session, bucket.download(file_id, session=session) as download:
        core = download._core
        assert core is not None
        assert download._ahead is None
        handed = [piece for piece in download._buffer if isinstance(piece, bytes)]
        assert len(handed) == len(download._buffer)  # the first batch, as chunks
        start = sum(map(len, handed))
        batch = await core.next_chunks(joined=True)
        assert isinstance(batch, bsonic._core.CoreGridFSChunks)
        # Whatever a server puts in a batch, never more than the 8 MiB of chunks bsonic asks for.
        size = batch.nbytes
        assert 0 < size <= 8 * MIB
        joined = bsonic._core.CoreGridFSChunks.join([b"<", batch, b">"])
        assert joined == b"<" + content[start : start + size] + b">"
        assert batch.nbytes == 0  # joined: its chunks were taken
        with pytest.raises(ValueError, match="joined already"):
            bsonic._core.CoreGridFSChunks.join([batch])
        assert batch.to_list() == []
    assert bsonic._core.CoreGridFSChunks.join([]) == b""


async def test_a_download_is_read_by_one_task_at_a_time(bucket: bsonic.GridFSBucket[Any]) -> None:
    content = b"".join(n.to_bytes(4, "big") * (MIB // 4) for n in range(20))  # chunk n holds n
    file_id = await bucket.upload("big", content, chunk_size=MIB)
    download = bucket.download(file_id)

    async def chunks() -> list[int]:
        return [int.from_bytes(chunk[:4], "big") async for chunk in download]

    first, second = await asyncio.gather(chunks(), chunks(), return_exceptions=True)
    # The second task's read is refused rather than sharing the chunks out (or opening the
    # download twice): the first reads every chunk, once and in order.
    assert first == list(range(20))
    assert isinstance(second, RuntimeError)
    assert "being read by another task" in str(second)
    download = bucket.download(file_id)
    reading = asyncio.ensure_future(download.read())
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="being read by another task"):
        await anext(download)
    with pytest.raises(RuntimeError, match="being read by another task"):
        await download.open()
    assert await reading == content
    assert [chunk async for chunk in download] == []  # read to its end: one at a time is fine


async def test_a_cancelled_read_leaves_chunks_to_iterate(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("cancelled")
    content = data(40 * MIB)
    file_id = await bucket.upload("big", content, chunk_size=MIB)
    # In a session, no batch is read ahead: the read's second batch is the getMore the server holds.
    async with client.start_session() as session:
        download = bucket.download(file_id, session=session)
        async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=1000):
            reading = asyncio.ensure_future(download.read())
            await fail_points.entered()
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
        pieces = [piece async for piece in download]
    # What the cancelled read() had taken goes back, and the batch it asked for whole comes as chunks: nothing lost.
    assert all(type(piece) is bytes and len(piece) == MIB for piece in pieces)
    assert b"".join(pieces) == content


async def test_a_read_after_a_cancelled_read_returns_every_byte_left(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("cancelled_twice")
    content = data(40 * MIB)
    file_id = await bucket.upload("big", content, chunk_size=MIB)
    async with client.start_session() as session:
        download = bucket.download(file_id, session=session)
        async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=1000):
            reading = asyncio.ensure_future(download.read())
            await fail_points.entered()
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
        assert await download.read() == content


async def test_a_read_ended_by_close_keeps_nothing(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("closed_read")
    file_id = await bucket.upload("big", data(40 * MIB), chunk_size=MIB)
    async with client.start_session() as session:
        download = bucket.download(file_id, session=session)
        async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=1000):
            reading = asyncio.ensure_future(download.read())
            await fail_points.entered()
            await download.close()
            with pytest.raises(bsonic.ShutdownError):
                await reading
        assert not download._buffer  # the batches it had taken are not put back into a closed download
        assert [piece async for piece in download] == []


async def test_a_download_closed_while_it_reads_reads_nothing_more(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("closed")
    file_id = await bucket.upload("big", data(20 * MIB), chunk_size=MIB)
    # In a session, no batch is read ahead: the test reads the next one itself.
    async with client.start_session() as session, bucket.download(file_id, session=session) as download:
        core = download._core
        assert core is not None
        async with fail_points.fail(["getMore"], blockConnection=True, blockTimeMS=1000):
            reading = asyncio.ensure_future(core.next_chunks())
            await fail_points.entered()
            core.close()
            # The read that was running when it closed ends the download.
            assert await reading is None
        assert await core.next_chunks() is None


# ---- telemetry, sessions and transactions ----------------------------------------------------


async def test_every_command_is_an_operation_the_client_records(database: bsonic.Database) -> None:
    bucket = database.gridfs("observed")
    content = data(9 * MIB)
    with bsonic.collect() as usage:
        file_id = await bucket.upload("observed", content)
    assert [(record.operation, record.command, record.collection) for record in usage.records] == [
        ("find_one", "find", "observed.files"),
        ("list_indexes", "listIndexes", "observed.files"),
        ("create_indexes", "createIndexes", "observed.files"),
        ("list_indexes", "listIndexes", "observed.chunks"),
        ("create_indexes", "createIndexes", "observed.chunks"),
        ("insert_many", "insert", "observed.chunks"),
        ("insert_many", "insert", "observed.chunks"),
        ("insert_one", "insert", "observed.files"),
    ]
    inserts = [record for record in usage.records if record.operation == "insert_many"]
    assert sum(record.documents_written for record in inserts) == 37
    assert len(content) < sum(record.bytes_written for record in inserts) < len(content) + 37 * 100
    with bsonic.collect() as usage:
        assert await bucket.read(file_id) == content
    assert [(record.operation, record.collection) for record in usage.records] == [
        ("find_one", "observed.files"),
        ("find", "observed.chunks"),
        ("get_more", "observed.chunks"),
    ]
    assert [record.documents_read for record in usage.records] == [1, 32, 5]
    assert sum(record.bytes_read for record in usage.records[1:]) > len(content)
    # Chunks that would fill whole batches (16 of 1 MiB, in batches of 8 MiB) take as many round
    # trips: the reads ask for one chunk more (a duplicate of the last), and each batch has room for it.
    whole = data(16 * MIB)
    file_id = await bucket.upload("whole", whole, chunk_size=MIB)
    with bsonic.collect() as usage:
        assert await bucket.read(file_id) == whole
    assert [(record.operation, record.documents_read) for record in usage.records] == [
        ("find_one", 1),
        ("find", 9),
        ("get_more", 7),
    ]


@pytest.mark.parametrize("how", ["read", "iterate"])
async def test_a_middleware_that_sends_a_get_more_twice_fails_the_download(
    client: bsonic.Client, database: bsonic.Database, how: str
) -> None:
    bucket = client.database(database.name).gridfs("twice")
    content = data(30 * MIB)
    file_id = await bucket.upload("big", content, chunk_size=MIB)

    async def twice(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        if request.operation == "get_more" and request.collection == "twice.chunks":
            await call_next(request)  # its batch of chunks is lost
        return await call_next(request)

    async def consume() -> None:
        if how == "read":
            await bucket.read(file_id)
        else:
            async for _ in bucket.download(file_id):
                pass

    remove = client.use(twice)
    try:
        # The download counts the bytes it was given: one that lost batches raises, never returns a part of the file.
        with pytest.raises(GridFSCorruptFileError, match=r"ended after \d+ of the 31457280 bytes") as caught:
            await consume()
        assert caught.value.id == file_id
    finally:
        remove()
    assert await bucket.read(file_id) == content


async def test_a_middleware_that_retries_a_failed_get_more_fails_the_download(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("retried")
    content = data(30 * MIB)
    file_id = await bucket.upload("big", content, chunk_size=MIB)

    async def retry(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        try:
            return await call_next(request)
        except bsonic.ServerError:
            if request.operation != "get_more":
                raise
            return await call_next(request)  # the failed read closed the native download: it says it has ended

    remove = client.use(retry)
    try:
        async with fail_points.fail(["getMore"], errorCode=2):
            with pytest.raises(GridFSCorruptFileError, match=r"ended after \d+ of the 31457280 bytes"):
                await bucket.read(file_id)
    finally:
        remove()
    assert await bucket.read(file_id) == content


async def test_a_download_whose_get_more_failed_raises_that_error_again(
    client: bsonic.Client, database: bsonic.Database, fail_points: FailPoints
) -> None:
    bucket = client.database(database.name).gridfs("failed")
    file_id = await bucket.upload("big", data(30 * MIB), chunk_size=MIB)
    download = bucket.download(file_id)
    async with fail_points.fail(["getMore"], errorCode=2):
        with pytest.raises(bsonic.ServerError) as caught:
            await download.read()
    for _ in range(2):
        with pytest.raises(type(caught.value)) as again:
            await download.read()
        assert (str(again.value), again.value.code) == (str(caught.value), caught.value.code)
        assert again.value is not caught.value
    await download.close()


class _UncopyableError(Exception):
    """An error that copy.copy cannot make again (a keyword-only argument without a default)."""

    def __init__(self, message: str, *, detail: int) -> None:
        super().__init__(message)
        self.detail = detail


async def test_a_download_that_failed_with_an_error_it_cannot_copy_names_it_at_later_reads(
    bucket: bsonic.GridFSBucket[Any],
) -> None:
    file_id = await bucket.upload("f", data(3 * CHUNK), chunk_size=CHUNK)
    download = bucket.download(file_id)
    download._failed(_UncopyableError("boom", detail=1))
    for _ in range(2):
        with pytest.raises(bsonic.ShutdownError, match=r"a read of this download failed \(_UncopyableError: boom\)"):
            await download.read()
    await download.close()


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")


@pytest.mark.usefixtures("replicated")
async def test_uploads_and_downloads_in_a_transaction(client: bsonic.Client, database: bsonic.Database) -> None:
    bucket = client.database(database.name).gridfs("tx")
    await bucket.ensure_indexes()  # collections exist before transactions use them
    content = data(9 * MIB)
    async with client.start_session() as session:
        await session.start_transaction()
        file_id = await bucket.upload("tx", content, session=session)
        assert await bucket.read(file_id, session=session) == content
        assert await anext(bucket.download(file_id, session=session)) == content[:CHUNK]
        await session.abort_transaction()
    assert await counts(bucket) == (0, 0)

    async def store(session: bsonic.Session) -> bsonic.ObjectId:
        return await bucket.upload("tx", content, session=session)

    file_id = await client.run_transaction(store)
    assert await bucket.read(file_id) == content


@pytest.mark.usefixtures("replicated")
async def test_an_upload_refused_in_a_transaction_leaves_it_to_the_transaction(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    bucket = client.database(database.name).gridfs("tx_taken", id_type=str)
    await bucket.upload("empty", b"", id="empty")  # the indexes too
    async with client.start_session() as session:
        await session.start_transaction()
        with pytest.raises(bsonic.DocumentAlreadyExistsError) as caught:
            await bucket.upload("again", data(2 * CHUNK), id="empty", session=session)
        # The refusal aborted the transaction on the server, which took back the chunks: nothing
        # deletes them in it, and no note sends the caller to delete the other file's id.
        assert not getattr(caught.value, "__notes__", None)
        await session.abort_transaction()
    assert await counts(bucket) == (1, 0)
    assert await bucket.read("empty") == b""


async def test_downloads_in_a_session_read_each_batch_when_it_is_needed(
    client: bsonic.Client, database: bsonic.Database
) -> None:
    bucket = client.database(database.name).gridfs("session")
    content = data(20 * MIB)
    file_id = await bucket.upload("session", content, chunk_size=MIB)
    async with client.start_session() as session, bucket.download(file_id, session=session) as download:
        first = [await anext(download) for _ in range(8)]
        # The session is free: no batch is read ahead.
        assert await bucket.files.count_documents({}, session=session) == 1
        rest = await download.read()
    assert b"".join(first) + rest == content


async def test_a_sharded_chunks_collection(client: bsonic.Client, database: bsonic.Database, topology: str) -> None:
    if topology != "sharded":
        pytest.skip("needs a sharded cluster")
    bucket = client.database(database.name).gridfs("sharded")
    await bucket.ensure_indexes()
    await client["admin"].command(
        {"shardCollection": f"{database.name}.sharded.chunks", "key": {"files_id": 1, "n": 1}}
    )
    contents = [data(length) for length in (0, 100, 9 * MIB)]
    ids = [await bucket.upload(f"file {number}", content) for number, content in enumerate(contents)]
    for file_id, content in zip(ids, contents, strict=True):
        assert await bucket.read(file_id) == content
    await bucket.delete(ids[2])
    assert await counts(bucket) == (2, 1)


# ---- files shared with PyMongo ----------------------------------------------------------------


@pytest.fixture
def pymongo() -> Any:
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        pytest.skip("PyMongo's extension modules turn the GIL on")
    return pytest.importorskip("pymongo")


async def test_pymongo_reads_the_files_bsonic_stores(pymongo: Any, mongodb_uri: str, database: bsonic.Database) -> None:
    from bson import ObjectId
    from gridfs import AsyncGridFSBucket

    bucket = database.gridfs("shared")
    contents = {name: data(length) for name, length in (("empty", 0), ("small", 100), ("large", 9 * MIB + 1))}
    ids = {name: await bucket.upload(name, content, metadata={"name": name}) for name, content in contents.items()}
    odd_content = data(1000)
    odd = await bucket.upload("odd", odd_content, chunk_size=7)
    py = pymongo.AsyncMongoClient(mongodb_uri)
    try:
        theirs = AsyncGridFSBucket(py[database.name], bucket_name="shared")
        for name, content in contents.items():
            stream = await theirs.open_download_stream(ObjectId(str(ids[name])))
            assert await stream.read() == content
            assert (stream.filename, stream.length, stream.chunk_size, stream.metadata) == (
                name,
                len(content),
                CHUNK,
                {"name": name},
            )
        stream = await theirs.open_download_stream_by_name("odd")
        assert (await stream.read(), stream.chunk_size) == (odd_content, 7)
        await theirs.delete(ObjectId(str(odd)))
    finally:
        await py.close()
    assert await bucket.chunks.count_documents({"files_id": odd}) == 0


async def test_bsonic_reads_the_files_pymongo_stores(pymongo: Any, mongodb_uri: str, database: bsonic.Database) -> None:
    from gridfs import AsyncGridFSBucket

    content = data(3 * MIB + 7)
    py = pymongo.AsyncMongoClient(mongodb_uri)
    try:
        theirs = AsyncGridFSBucket(py[database.name], bucket_name="shared", chunk_size_bytes=100_000)
        their_id = await theirs.upload_from_stream("theirs.bin", content, metadata={"by": "pymongo"})
        await theirs.upload_from_stream_with_id("custom-id", "custom.bin", b"custom")
        await theirs.upload_from_stream("empty.bin", b"")
    finally:
        await py.close()
    bucket = database.gridfs("shared")
    file_id = bsonic.ObjectId(str(their_id))
    file = await bucket.get(file_id)
    assert (file.filename, file.length, file.chunk_size, file.metadata) == (
        "theirs.bin",
        len(content),
        100_000,
        {"by": "pymongo"},
    )
    assert await bucket.read(file_id) == content
    assert await bucket.read(file_id, start=99_990, end=100_010) == content[99_990:100_010]
    assert await bucket.read_by_name("empty.bin") == b""
    anything = database.gridfs("shared", id_type=object)
    assert await anything.read("custom-id") == b"custom"
    await anything.delete("custom-id")
    # PyMongo created the indexes: a bsonic upload finds them.
    assert await bucket.ensure_indexes() == []
