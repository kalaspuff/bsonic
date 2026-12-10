"""What type checkers infer for GridFS buckets, uploads and downloads (``scripts/check_typing.py``)."""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Annotated, Any, assert_type

import bsonic
from bsonic import GridFSBucket, GridFSCursor, GridFSDownload, GridFSFile, GridFSUpload


class Avatar(bsonic.Model, collection="avatars"):
    """A model that refers to a stored file: its id is an ordinary ObjectId field."""

    user: bsonic.Attr[str]
    file_id: bsonic.Attr[bsonic.ObjectId]


def buckets(client: bsonic.Client) -> None:
    assert_type(client.gridfs("avatars"), GridFSBucket[bsonic.ObjectId])
    assert_type(client.gridfs(), GridFSBucket[bsonic.ObjectId])
    assert_type(client.database("media").gridfs(), GridFSBucket[bsonic.ObjectId])
    assert_type(client.gridfs("reports", id_type=str), GridFSBucket[str])
    assert_type(client.database("media").gridfs("clips", id_type=uuid.UUID), GridFSBucket[uuid.UUID])
    assert_type(client.gridfs("any", id_type=object), GridFSBucket[object])
    bucket = client.gridfs("avatars", chunk_size=1024, read_preference="secondaryPreferred")
    assert_type(bucket.with_options(write_concern=bsonic.WriteConcern(w="majority")), GridFSBucket[bsonic.ObjectId])
    assert_type(bucket.id_type, type[bsonic.ObjectId])
    assert_type(bucket.files, bsonic.Collection)
    assert_type(bucket.name, str)

    client.gridfs(1)  # type: ignore[call-overload]
    client.gridfs("a", chunk_size="1 MiB")  # type: ignore[call-overload]
    bucket.with_options(chunk_size=1.5)  # type: ignore[arg-type]


async def uploads(client: bsonic.Client, avatar: Avatar) -> None:
    bucket = client.gridfs("avatars")
    file_id = await bucket.upload("ada.png", b"...", metadata={"user": "ada"})
    assert_type(file_id, bsonic.ObjectId)
    avatar.file_id = file_id

    async def pieces() -> AsyncIterator[bytes]:
        yield b"..."

    def blocks() -> Iterator[bytes]:
        yield b"..."

    await bucket.upload("a", bytearray(b"..."))
    await bucket.upload("a", memoryview(b"..."))
    await bucket.upload("a", io.BytesIO(b"..."))
    await bucket.upload("a", pieces())
    await bucket.upload("a", blocks())
    await bucket.upload("a", [b"a", b"b"], chunk_size=1024)

    named = client.gridfs("reports", id_type=str)
    assert_type(await named.upload("report.pdf", b"...", id="2026-q4"), str)
    async with named.open_upload("report.pdf", id="2026-q4") as upload:
        assert_type(upload, GridFSUpload[str])
        await upload.write(b"...")
        assert_type(upload.id, str)
        assert_type(upload.length, int)
    assert_type(upload.file, GridFSFile[str] | None)
    assert_type(await upload.close(), GridFSFile[str])
    await upload.abort()

    await bucket.upload("a", "text")  # type: ignore[arg-type]
    await bucket.upload("a", 42)  # type: ignore[arg-type]
    await bucket.upload(b"a", b"...")  # type: ignore[arg-type]
    await bucket.upload("a", b"...", id="not an ObjectId")  # type: ignore[arg-type]
    await named.upload("a", b"...", id=bsonic.ObjectId())  # type: ignore[arg-type]


async def downloads(client: bsonic.Client, file_id: bsonic.ObjectId) -> None:
    bucket = client.gridfs("avatars")
    assert_type(await bucket.read(file_id), bytes)
    assert_type(await bucket.read(file_id, start=10, end=20), bytes)
    assert_type(await bucket.read_by_name("ada.png", revision=-2), bytes)
    download = bucket.download(file_id)
    assert_type(download, GridFSDownload[bsonic.ObjectId])
    async for chunk in download:
        assert_type(chunk, bytes)
    async with bucket.download_by_name("ada.png") as opened:
        assert_type(opened.file, GridFSFile[bsonic.ObjectId])
        assert_type(await opened.read(), bytes)
    assert_type(await download.open(), GridFSFile[bsonic.ObjectId])

    await bucket.read("5f0000000000000000000000")  # type: ignore[arg-type]
    bucket.download_by_name("ada.png", revision="latest")  # type: ignore[arg-type]


async def files(client: bsonic.Client, file_id: bsonic.ObjectId) -> None:
    bucket = client.gridfs("avatars")
    file = await bucket.get(file_id)
    assert_type(file, GridFSFile[bsonic.ObjectId])
    assert_type(file.id, bsonic.ObjectId)
    assert_type(file.filename, str | None)
    assert_type(file.length, int)
    assert_type(file.chunk_size, int)
    assert_type(file.upload_date, datetime)
    assert_type(file.metadata, dict[str, Any] | None)
    cursor = bucket.find({"metadata.user": {"$eq": "ada"}}, filename="ada.png", sort={"uploadDate": -1}, limit=10)
    assert_type(cursor, GridFSCursor[bsonic.ObjectId])
    async for found in cursor:
        assert_type(found, GridFSFile[bsonic.ObjectId])
    assert_type(await cursor.to_list(), list[GridFSFile[bsonic.ObjectId]])
    await bucket.rename(file_id, "ada-2.png")
    assert_type(await bucket.rename_by_name("ada.png", "ada-2.png"), int)
    await bucket.delete(file_id)
    assert_type(await bucket.delete_by_name("ada.png"), int)
    assert_type(await bucket.ensure_indexes(), list[str])
    await bucket.drop()

    file.length = 1  # type: ignore[misc]
    await bucket.delete("ada.png")  # type: ignore[arg-type]


def errors(missing: bsonic.GridFSFileNotFoundError, corrupt: bsonic.GridFSCorruptFileError) -> None:
    assert_type(missing.bucket, str | None)
    assert_type(missing.filename, str | None)
    assert_type(missing.revision, int | None)
    assert_type(missing.id, Any)
    assert_type(corrupt.n, int | None)
    assert_type(corrupt.id, Any)
    not_found: bsonic.DocumentNotFoundError = missing
    del not_found


# ---- files that documents own (field(owns_files=...), ADR 0058) -------------------------------


class Attachment(bsonic.Model, collection="attachments"):
    file_id: bsonic.Attr[bsonic.ObjectId] = bsonic.field(owns_files="attachments")
    pages: bsonic.Attr[list[str]] = bsonic.field(default_factory=list, owns_files="pages")
    # A bucket's logical name: type checkers refuse another value.
    other: bsonic.Attr[bsonic.ObjectId | None] = bsonic.field(default=None, owns_files=1)  # type: ignore[arg-type]


class Scan(bsonic.PydanticModel, collection="scans"):
    pages: Annotated[list[bsonic.ObjectId], bsonic.OwnsFiles("scans")] = []  # noqa: RUF012 (pydantic copies it)


def owned(attachment: Attachment, scan: Scan, event: bsonic.Event) -> None:
    assert_type(attachment.file_id, bsonic.ObjectId)
    assert_type(scan.pages, list[bsonic.ObjectId])
    assert_type(bsonic.OwnsFiles("scans").bucket, str)
    assert_type(bsonic.schema_of(Attachment).fields["file_id"].owns_files, str | None)
    bsonic.OwnsFiles(None)  # type: ignore[arg-type]
    left: bsonic.EventKind = bsonic.EventKind.GRIDFS_FILES_LEFT
    assert event.kind != left
