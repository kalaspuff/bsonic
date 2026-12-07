"""GridFS buckets: what they refuse before anything is sent, and how they read files documents."""

from __future__ import annotations

import dataclasses
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

import bsonic
from bsonic.errors import GridFSCorruptFileError
from bsonic.gridfs import DEFAULT_CHUNK_SIZE, MAX_CHUNK_SIZE, _ids_filter
from bsonic.testing import memory_client


@pytest.fixture
def client() -> bsonic.Client:
    return memory_client(default_database="app")


def test_buckets_are_named_by_the_client_and_the_database(client: bsonic.Client) -> None:
    bucket = client.gridfs("avatars")
    assert (bucket.name, bucket.database.name, bucket.id_type, bucket.chunk_size) == (
        "avatars",
        "app",
        bsonic.ObjectId,
        DEFAULT_CHUNK_SIZE,
    )
    assert (bucket.files.full_name, bucket.chunks.full_name) == ("app.avatars.files", "app.avatars.chunks")
    assert repr(bucket) == "<bsonic.GridFSBucket app.avatars>"
    assert client.database("media").gridfs().files.full_name == "media.fs.files"
    assert client.gridfs() == client.database("app").gridfs("fs")
    assert hash(client.gridfs()) == hash(client.database("app").gridfs())
    assert client.gridfs("a") != client.gridfs("b")


def test_the_client_takes_logical_names(client: bsonic.Client) -> None:
    prefixed = memory_client(default_database="app", collection_prefix="test_", collection_names={"uploads": "files"})
    assert prefixed.gridfs("avatars").name == "test_avatars"
    assert prefixed.gridfs("uploads").name == "files"
    assert prefixed.database("app").gridfs("avatars").name == "avatars"  # a database's names are physical


def test_a_client_without_a_default_database_names_none() -> None:
    client = memory_client()
    assert client.gridfs().database.name == "test"
    with pytest.raises(bsonic.ConfigurationError, match=r"client.gridfs\('fs'\) has no database"):
        bsonic.Client(store=bsonic.testing.MemoryStore()).gridfs()


@pytest.mark.parametrize(
    ("name", "error", "message"),
    [
        (1, TypeError, "bucket name must be a str"),
        ("", ValueError, "must not be empty"),
        ("a$b", ValueError, "names collections"),
        ("a\0b", ValueError, "names collections"),
        ("system.x", ValueError, "names collections"),
    ],
)
def test_bucket_names_are_refused(client: bsonic.Client, name: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        client.gridfs(name)


@pytest.mark.parametrize("id_type", [float, dict, bytes, bool, None])
def test_id_types_are_refused(client: bsonic.Client, id_type: Any) -> None:
    with pytest.raises(TypeError, match=r"id_type must be bsonic\.ObjectId, str, int, uuid\.UUID or object"):
        client.gridfs("a", id_type=id_type)


@pytest.mark.parametrize(
    ("size", "error"), [(0, ValueError), (MAX_CHUNK_SIZE + 1, ValueError), (True, TypeError), (1.5, TypeError)]
)
def test_chunk_sizes_are_refused(client: bsonic.Client, size: Any, error: type[Exception]) -> None:
    with pytest.raises(error, match="chunk_size"):
        client.gridfs("a", chunk_size=size)
    with pytest.raises(error, match="chunk_size"):
        client.gridfs("a").open_upload("x", chunk_size=size)
    assert client.gridfs("a", chunk_size=MAX_CHUNK_SIZE).chunk_size == MAX_CHUNK_SIZE


def test_options_change_a_copy(client: bsonic.Client) -> None:
    bucket = client.gridfs("a", id_type=str, write_concern=bsonic.WriteConcern(w=1))
    other = bucket.with_options(read_preference="secondaryPreferred", chunk_size=1024)
    assert (other.id_type, other.chunk_size, other.write_concern) == (str, 1024, bsonic.WriteConcern(w=1))
    assert other.read_preference == bsonic.ReadPreference(mode="secondaryPreferred")
    assert (bucket.chunk_size, bucket.read_preference) == (DEFAULT_CHUNK_SIZE, None)
    assert other.files.read_preference == bsonic.ReadPreference(mode="secondaryPreferred")
    database = client.database("media", read_concern="majority")
    assert database.gridfs().read_concern == "majority"
    assert database.gridfs().files.read_concern == "majority"
    with pytest.raises(TypeError):
        bucket.with_options(write_concern="majority")  # type: ignore[arg-type]


def test_ids_of_the_wrong_type_are_refused(client: bsonic.Client) -> None:
    bucket = client.gridfs("a")
    with pytest.raises(TypeError, match=re.escape("have ObjectId ids, got str (bsonic.ObjectId(text) parses one)")):
        bucket.download("5f0000000000000000000000")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="have ObjectId ids, got dict"):
        bucket.open_upload("x", id={"$gt": ""})  # type: ignore[arg-type]
    numbered = client.gridfs("n", id_type=int)
    with pytest.raises(TypeError, match="have int ids, got bool"):
        numbered.download(True)
    with pytest.raises(ValueError, match="fit in 64 bits"):
        numbered.download(2**63)
    with pytest.raises(TypeError, match="give the upload one"):
        numbered.open_upload("x")
    keyed = client.gridfs("k", id_type=uuid.UUID)
    assert keyed.open_upload("x", id=uuid.UUID(int=1)).id == uuid.UUID(int=1)
    anything = client.gridfs("o", id_type=object)
    assert isinstance(anything.open_upload("x").id, bsonic.ObjectId)
    for refused in (bsonic.Regex("a"), bsonic.MinKey(), None, [7, 8], (7,)):
        with pytest.raises(TypeError, match="cannot be"):
            anything.download(refused)
    with pytest.raises(TypeError, match="MongoDB stores no array as an _id"):
        anything.open_upload("x", id=[7, 8])  # its chunks would hold files_id 7 and 8 for good
    with pytest.raises(ValueError, match="cannot hold keys that start with"):
        anything.download({"a": [{"b": {"$where": "1"}}]})
    assert anything.open_upload("x", id={"user": 1, "n": [1, 2]}).id == {"user": 1, "n": [1, 2]}


def test_uploads_refuse_what_they_cannot_store(client: bsonic.Client) -> None:
    bucket = client.gridfs("a")
    with pytest.raises(TypeError, match="filename must be a str"):
        bucket.open_upload(b"x")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="metadata must be a mapping"):
        bucket.open_upload("x", metadata=[("a", 1)])  # type: ignore[arg-type]
    other = memory_client()
    with pytest.raises(ValueError, match="started by another client"):
        bucket.open_upload("x", session=other.start_session())


async def test_upload_sources_of_other_types_are_refused(client: bsonic.Client) -> None:
    bucket = client.gridfs("a")
    with pytest.raises(TypeError, match=r"takes bytes, not str: encode the text first"):
        await bucket.upload("x", "text")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes bytes, a file opened in binary mode, or an iterable"):
        await bucket.upload("x", 42)  # type: ignore[arg-type]

    class Text:
        def read(self, size: int = -1) -> str:
            return "text"

    with pytest.raises(TypeError, match="takes bytes, got str"):
        await bucket.upload("x", Text())  # type: ignore[arg-type]
    upload = bucket.open_upload("x")
    with pytest.raises(TypeError, match="takes bytes, got str"):
        await upload.write("text")  # type: ignore[arg-type]
    assert await client.database("app").list_collection_names() == []


def test_downloads_refuse_bad_ranges_and_names(client: bsonic.Client) -> None:
    bucket = client.gridfs("a")
    file_id = bsonic.ObjectId()
    with pytest.raises(ValueError, match="start must be from 0"):
        bucket.download(file_id, start=-1)
    with pytest.raises(TypeError, match="end must be an int"):
        bucket.download(file_id, end=1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="start comes before its end, got start=5 and end=4"):
        bucket.download(file_id, start=5, end=4)
    with pytest.raises(TypeError, match="filename must be a str"):
        bucket.download_by_name(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="revision must be an int"):
        bucket.download_by_name("x", revision=True)
    with pytest.raises(TypeError, match="filter must be a mapping"):
        bucket.find([("a", 1)])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="filename must be a str"):
        bucket.find(filename={"$ne": ""})  # type: ignore[arg-type]
    assert repr(bucket.download(file_id)) == "<bsonic.GridFSDownload app.a not opened>"


def test_files_documents_are_read_strictly(client: bsonic.Client) -> None:
    bucket = client.gridfs("a")
    now = datetime.now(UTC)
    file_id = bsonic.ObjectId()
    document = {"_id": file_id, "length": 10, "chunkSize": 4, "uploadDate": now, "filename": "a", "metadata": {"k": 1}}
    file = bucket._file_of(document)
    assert file == bsonic.GridFSFile(file_id, "a", 10, 4, now, {"k": 1})
    with pytest.raises(dataclasses.FrozenInstanceError):
        file.length = 1  # type: ignore[misc]
    # Doubles, as other tools store them; a file without data needs no chunk size; names may be missing.
    assert bucket._file_of({**document, "length": 10.0, "chunkSize": 4.0}).length == 10
    empty = bucket._file_of({"_id": file_id, "length": 0, "uploadDate": now})
    assert (empty.chunk_size, empty.filename, empty.metadata) == (0, None, None)
    for change, problem in [
        ({"length": -1}, "its length is not a whole number"),
        ({"length": 1.5}, "its length is not a whole number"),
        ({"chunkSize": 0}, "its chunkSize is not a positive 32-bit integer"),
        ({"chunkSize": 2**31}, "its chunkSize is not a positive 32-bit integer"),
        ({"uploadDate": "today"}, "it has no uploadDate"),
        ({"filename": 1}, "its filename is not a string"),
        ({"metadata": [1]}, "its metadata is not a document"),
    ]:
        with pytest.raises(
            GridFSCorruptFileError, match=f"the files document of a file in app.a.files cannot be read: {problem}"
        ) as caught:
            bucket._file_of({**document, **change})
        assert (caught.value.id, caught.value.n) == (file_id, None)
    with pytest.raises(bsonic.DocumentDecodeError, match="has an id of type str, and the bucket's ids are ObjectId"):
        bucket._file_of({**document, "_id": "x"})
    assert client.gridfs("a", id_type=object)._file_of({**document, "_id": "x"}).id == "x"


def test_ids_read_from_the_server_are_matched_as_values() -> None:
    assert _ids_filter("_id", [1, "a"]) == {"_id": {"$in": [1, "a"]}}
    pattern = bsonic.Regex("^a")
    assert _ids_filter("_id", [1, pattern]) == {"$or": [{"_id": {"$in": [1]}}, {"_id": {"$eq": pattern}}]}


def test_errors_carry_what_was_looked_for() -> None:
    error = bsonic.GridFSFileNotFoundError("no file", bucket="a", filename="x", revision=-1)
    assert (error.bucket, error.id, error.filename, error.revision, error.model) == ("a", None, "x", -1, None)
    assert isinstance(error, bsonic.DocumentNotFoundError)
    corrupt = bsonic.GridFSCorruptFileError("corrupt", id=1, n=3)
    assert (corrupt.message, corrupt.id, corrupt.n, corrupt.retryable) == ("corrupt", 1, 3, False)
