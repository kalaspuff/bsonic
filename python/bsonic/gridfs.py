"""GridFS buckets: files stored in MongoDB as its drivers store them (:class:`GridFSBucket`).

A bucket ``avatars`` keeps a document per file in the collection ``avatars.files`` (its id,
``length``, ``chunkSize``, ``uploadDate``, ``filename`` and ``metadata``) and the file's bytes in
``avatars.chunks``, one document per chunk of 255 KiB (``files_id``, ``n``, ``data``), as the
drivers' GridFS specification has it: files that bsonic stores are read by every driver's GridFS,
and the other way round.

Uploads and downloads stream in the Rust core, about 8 MiB of chunks per command, whatever the
size of the file. An upload writes its chunks first and its files document last, so that a file
is visible only once every chunk is stored; an upload that is cancelled, or whose source fails,
deletes the chunks it wrote.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import uuid
from collections import deque
from collections.abc import AsyncIterable, Buffer, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Protocol, Self, cast, override

from bsonic import _core
from bsonic._utils import count, with_article
from bsonic.collection import Collection, Index, _native, _session
from bsonic.concerns import NONE, scoped_core
from bsonic.errors import (
    BsonicError,
    BulkWriteError,
    DocumentAlreadyExistsError,
    DocumentDecodeError,
    DuplicateKeyError,
    GridFSCorruptFileError,
    GridFSFileNotFoundError,
)
from bsonic.types import MaxKey, MinKey, ObjectId, Regex

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from types import TracebackType

    from bsonic._core import CallStats, CoreGridFSChunks, CoreGridFSDownload, CoreGridFSUpload
    from bsonic.client import Client
    from bsonic.collection import Filter, Sort
    from bsonic.concerns import Concerns, ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
    from bsonic.cursor import Cursor
    from bsonic.database import Database
    from bsonic.session import Session

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "MAX_CHUNK_SIZE",
    "AsyncReadable",
    "GridFSBucket",
    "GridFSCursor",
    "GridFSDownload",
    "GridFSFile",
    "GridFSUpload",
    "Readable",
    "UploadSource",
]

#: The chunk size of a bucket's files unless it sets another: 255 KiB, the drivers' default.
DEFAULT_CHUNK_SIZE: Final = 255 * 1024

#: The largest chunk size: a chunk's document must stay within the 16 MiB a server stores.
MAX_CHUNK_SIZE: Final = 15 * 1024 * 1024

#: How many bytes an upload hands the core at a time (it holds about 8 MiB of chunks, at most).
_PIECE: Final = 1024 * 1024

#: The names of the indexes GridFS needs, as the drivers name them.
_FILES_INDEX: Final = "filename_1_uploadDate_1"
_CHUNKS_INDEX: Final = "files_id_1_n_1"

#: How many files ``delete_by_name()`` deletes the chunks of in one command.
_DELETE_BATCH: Final = 1000

#: The types a bucket's file ids may have (``object``: any value BSON stores).
_ID_TYPES: Final = (ObjectId, str, int, uuid.UUID, object)


class Readable(Protocol):
    """A file opened for reading in binary mode (``open(path, "rb")``, ``io.BytesIO``)."""

    def read(self, size: int = ..., /) -> bytes:
        """At most ``size`` bytes; ``b""`` at the end of the file."""
        ...


class AsyncReadable(Protocol):
    """A file whose ``read()`` is awaited (``aiofiles``, ``asyncio.StreamReader``)."""

    def read(self, size: int = ..., /) -> Awaitable[bytes]:
        """At most ``size`` bytes; ``b""`` at the end of the file."""
        ...


#: What an upload reads a file's bytes from: the bytes themselves (``bytes``, ``bytearray``,
#: ``memoryview``, any buffer), a file opened in binary mode (its ``read()`` awaited or not), or
#: an iterable of bytes, asynchronous or not (a generator of pieces).
type UploadSource = Buffer | Readable | AsyncReadable | AsyncIterable[Buffer] | Iterable[Buffer]


@dataclass(frozen=True, slots=True)
class GridFSFile[I]:
    """A stored file, as its files document describes it (``bucket.get(id)``, ``bucket.find()``).

    Attributes:
        id: The file's id (``_id``).
        filename: Its name (``None`` when the tool that stored it gave none). Names need not be
            unique: files of the same name are its revisions, in the order of their upload date.
        length: Its size in bytes.
        chunk_size: The size of its chunks in bytes (every one but the last).
        upload_date: When its upload completed (UTC).
        metadata: What the application stored with it (``None``: nothing).
    """

    id: I
    filename: str | None
    length: int
    chunk_size: int
    upload_date: datetime
    metadata: dict[str, Any] | None = None


def _check_id_type(id_type: object) -> None:
    if id_type not in _ID_TYPES:
        raise TypeError(
            f"id_type must be bsonic.ObjectId, str, int, uuid.UUID or object (any value BSON stores), got {id_type!r}"
        )


def _check_bucket_name(name: object) -> str:
    if not isinstance(name, str):
        raise TypeError(f"a GridFS bucket name must be a str, got {type(name).__name__}")
    if not name:
        raise ValueError("a GridFS bucket name must not be empty")
    if "$" in name or "\0" in name or name.startswith("system."):
        raise ValueError(f"a GridFS bucket name names collections <name>.files and <name>.chunks, got {name!r}")
    return name


def _chunk_size(value: int, name: str = "chunk_size") -> int:
    return count(value, name, minimum=1, maximum=MAX_CHUNK_SIZE)


def _whole(value: object) -> int | None:
    """An integer, or a float without a fraction (other tools store doubles), else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


class GridFSBucket[I]:
    """A bucket of files: ``client.gridfs("avatars")`` or ``client.database("media").gridfs()``.

    Cheap to create (nothing is sent). Its operations use the read preference, read concern and
    write concern of its database, unless :meth:`with_options` (or ``gridfs(..., read_preference=...)``)
    sets its own. Ids of files are :class:`~bsonic.ObjectId` unless the bucket is opened with
    another ``id_type`` (``str``, ``int``, ``uuid.UUID``, or ``object`` for any value BSON
    stores): every call checks the ids it is given against it, and ids are matched with ``$eq``,
    so that an id never reads as an operator.

    The first write of a bucket in the process makes sure that its two indexes exist, as the
    specification asks: when its files collection is empty, it creates those that are missing.
    :meth:`ensure_indexes` creates them as a deployment step.

    Example::

        avatars = client.gridfs("avatars")
        file_id = await avatars.upload("ada.png", data, metadata={"user": user.id})
        async for chunk in avatars.download(file_id):
            await response.write(chunk)
    """

    __slots__ = ("_chunk_size", "_chunks", "_client", "_concerns", "_database", "_files", "_id_type", "_name")

    def __init__(
        self,
        database: Database,
        name: str = "fs",
        *,
        id_type: type[I],
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        concerns: Concerns = NONE,
    ) -> None:
        _check_id_type(id_type)
        self._database = database
        self._client: Client = database.client
        self._name = _check_bucket_name(name)
        self._id_type = id_type
        self._chunk_size = _chunk_size(chunk_size)
        self._concerns = concerns
        self._files = self._collection("files")
        self._chunks = self._collection("chunks")

    def _collection(self, suffix: str) -> Collection:
        collection = Collection(self._database, f"{self._name}.{suffix}")
        collection._concerns = self._concerns
        return collection

    def with_options(
        self,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
        chunk_size: int | None = None,
    ) -> GridFSBucket[I]:
        """This bucket with other settings (those not given stay as they are); nothing is sent.

        Args:
            read_preference: Which members serve its reads.
            read_concern: The read concern level of its reads.
            write_concern: How its writes are acknowledged.
            chunk_size: The chunk size of the files it uploads, in bytes.

        Raises:
            TypeError: A setting of the wrong type.
            ValueError: An invalid setting.
        """
        return GridFSBucket(
            self._database,
            self._name,
            id_type=self._id_type,
            chunk_size=self._chunk_size if chunk_size is None else chunk_size,
            concerns=self._concerns.replaced(read_preference, read_concern, write_concern),
        )

    @property
    def name(self) -> str:
        """The bucket's name (``"fs"`` by default): its collections are ``<name>.files`` and ``<name>.chunks``."""
        return self._name

    @property
    def database(self) -> Database:
        """The database the bucket belongs to."""
        return self._database

    @property
    def id_type(self) -> type[I]:
        """The type of its files' ids."""
        return self._id_type

    @property
    def chunk_size(self) -> int:
        """The chunk size of the files it uploads, in bytes."""
        return self._chunk_size

    @property
    def files(self) -> Collection:
        """The collection of its files documents (``<name>.files``), for what the bucket does not do."""
        return self._files

    @property
    def chunks(self) -> Collection:
        """The collection of its files' chunks (``<name>.chunks``)."""
        return self._chunks

    @property
    def read_preference(self) -> ReadPreference | None:
        """The read preference of its reads: its own, its database's or the client's."""
        return self._concerns.read_preference or self._database.read_preference

    @property
    def read_concern(self) -> ReadConcern | None:
        """The read concern level of its reads: its own, its database's or the client's."""
        return self._concerns.read_concern or self._database.read_concern

    @property
    def write_concern(self) -> WriteConcern | None:
        """How its writes are acknowledged: its own, its database's or the client's."""
        return self._concerns.write_concern or self._database.write_concern

    @override
    def __repr__(self) -> str:
        return f"<bsonic.GridFSBucket {self._database.name}.{self._name}>"

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GridFSBucket):
            return NotImplemented
        return self._database == other._database and self._name == other._name

    @override
    def __hash__(self) -> int:
        return hash((self._database, self._name))

    # ---- ids and files documents ----------------------------------------------------------

    def _check_id(self, id: object) -> I:
        """A file id given to a call: of the bucket's id type."""
        id_type = self._id_type
        if id_type is object:
            if id is None or isinstance(id, (Regex, MinKey, MaxKey)):
                raise TypeError(f"a file id cannot be {type(id).__name__}: it does not match as a value")
            if isinstance(id, (list, tuple, set, frozenset)):
                # MongoDB stores no array as an _id, and the chunks' files_id index would take each element:
                # refused before the chunks are written, rather than left behind under the other ids.
                raise TypeError(
                    f"a file id cannot be {with_article(type(id).__name__)}: MongoDB stores no array as an _id"
                )
            if _operator_keys(id):
                raise ValueError("a file id cannot hold keys that start with '$' (MongoDB stores no such _id)")
            return cast("I", id)
        if not isinstance(id, id_type) or (id_type is int and isinstance(id, bool)):
            hint = " (bsonic.ObjectId(text) parses one)" if id_type is ObjectId and isinstance(id, str) else ""
            raise TypeError(
                f"the files of bucket {self._name} have {id_type.__name__} ids, got {type(id).__name__}{hint}"
            )
        if isinstance(id, int) and not -(2**63) <= id < 2**63:
            raise ValueError("a file id that is an int must fit in 64 bits")
        return id

    def _file_of(self, document: Mapping[str, Any]) -> GridFSFile[I]:
        """The file a files document describes (strict: its id of the bucket's type)."""
        id = document.get("_id")
        if self._id_type is not object and (
            not isinstance(id, self._id_type) or (self._id_type is int and isinstance(id, bool))
        ):
            raise DocumentDecodeError(
                f"a file of bucket {self._name} has an id of type {type(id).__name__}, and the bucket's ids are "
                f"{self._id_type.__name__}: open the bucket with id_type={type(id).__name__}, or id_type=object "
                "for ids of any type",
                id=id,
            )
        length = _whole(document.get("length"))
        chunk_size = _whole(document.get("chunkSize"))
        upload_date = document.get("uploadDate")
        filename = document.get("filename")
        metadata = document.get("metadata")
        problem = None
        if length is None or length < 0:
            problem = "its length is not a whole number of bytes"
        elif (chunk_size is None or chunk_size <= 0 or chunk_size >= 2**31) and length > 0:
            problem = "its chunkSize is not a positive 32-bit integer"
        elif not isinstance(upload_date, datetime):
            problem = "it has no uploadDate"
        elif filename is not None and not isinstance(filename, str):
            problem = "its filename is not a string"
        elif metadata is not None and not isinstance(metadata, dict):
            problem = "its metadata is not a document"
        if problem is not None:
            raise GridFSCorruptFileError(
                f"the files document of a file in {self._files.full_name} cannot be read: {problem}", id=id, n=None
            )
        assert length is not None
        assert isinstance(upload_date, datetime)
        return GridFSFile(
            id=cast("I", id),
            filename=filename,
            length=length,
            chunk_size=chunk_size if chunk_size is not None and chunk_size > 0 else 0,
            upload_date=upload_date,
            metadata=cast("dict[str, Any] | None", metadata),
        )

    def _not_found(
        self, id: object = None, filename: str | None = None, revision: int | None = None
    ) -> GridFSFileNotFoundError:
        if filename is None:
            message = f"bucket {self._name} has no file with this id (it is in .id)"
        elif revision is None:
            message = f"bucket {self._name} has no file of this name (it is in .filename)"
        else:
            message = f"bucket {self._name} has no revision {revision} of a file of this name (it is in .filename)"
        return GridFSFileNotFoundError(message, bucket=self._name, id=id, filename=filename, revision=revision)

    async def _find_file(
        self, id: object, filename: str | None, revision: int, session: Session | None
    ) -> Mapping[str, Any]:
        """The files document of the file ``id``, or of revision ``revision`` of the name ``filename``."""
        if filename is None:
            document = await self._files.find_one({"_id": {"$eq": id}}, session=session)
            if document is None:
                raise self._not_found(id)
            return document
        sort = {"uploadDate": -1 if revision < 0 else 1}
        skip = -revision - 1 if revision < 0 else revision
        cursor = self._files.find({"filename": {"$eq": filename}}, sort=sort, skip=skip, limit=1, session=session)
        found = await cursor.to_list()
        if not found:
            raise self._not_found(None, filename, revision)
        return found[0]

    # ---- indexes --------------------------------------------------------------------------

    async def ensure_indexes(self) -> list[str]:
        """Creates the indexes GridFS needs that are missing, and returns the names of those it created.

        They are ``{"filename": 1, "uploadDate": 1}`` on the files collection, and the unique
        ``{"files_id": 1, "n": 1}`` on the chunks collection. Indexes are compared by their keys
        (numbers by value: ``1`` and ``1.0`` are the same), as the specification asks; one that
        exists under another name counts. Run it as a deployment step; the first write of a bucket
        does it too when its files collection is empty.

        Returns:
            The names of the indexes it created.
        """
        created: list[str] = []
        with self._client._model_span(None, "gridfs.ensure_indexes"):
            for collection, keys, index in (
                (self._files, (("filename", 1), ("uploadDate", 1)), Index("filename", "uploadDate", name=_FILES_INDEX)),
                (self._chunks, (("files_id", 1), ("n", 1)), Index("files_id", "n", name=_CHUNKS_INDEX, unique=True)),
            ):
                existing = await collection.list_indexes()
                if any(tuple(cast("Mapping[str, Any]", entry.get("key", {})).items()) == keys for entry in existing):
                    continue
                created.extend(await collection.create_indexes([index]))
        self._client._gridfs_ready.add((self._database.name, self._name))
        return created

    async def _ready(self) -> None:
        """Before the first write of the bucket in the process: its indexes, when its files collection is empty.

        It runs outside any session, on the primary (a transaction cannot create indexes on
        collections that exist).
        """
        client = self._client
        key = (self._database.name, self._name)
        if key in client._gridfs_ready:
            return
        found = await self._files.find_one({}, projection={"_id": 1}, read_preference="primary")
        if found is None:
            await self.ensure_indexes()
        client._gridfs_ready.add(key)

    # ---- uploads --------------------------------------------------------------------------

    def open_upload(
        self,
        filename: str,
        *,
        id: I | None = None,
        metadata: Mapping[str, Any] | None = None,
        chunk_size: int | None = None,
        session: Session | None = None,
    ) -> GridFSUpload[I]:
        """An upload to write a file's bytes to in pieces (nothing is sent yet): :class:`GridFSUpload`.

        ``async with`` closes it at the end of the block, which stores the file, or aborts it when
        the block raises (or is cancelled), which deletes what it wrote::

            async with avatars.open_upload("ada.png") as upload:
                async for piece in request.stream():
                    await upload.write(piece)
            file_id = upload.id

        The arguments are those of :meth:`upload`.
        """
        return GridFSUpload(self, filename, id=id, metadata=metadata, chunk_size=chunk_size, session=session)

    async def upload(
        self,
        filename: str,
        data: UploadSource,
        *,
        id: I | None = None,
        metadata: Mapping[str, Any] | None = None,
        chunk_size: int | None = None,
        session: Session | None = None,
    ) -> I:
        """Stores a file and returns its id.

        The bytes are read from ``data`` a piece at a time and written as chunks, about 8 MiB per
        ``insert_many``, then the files document, which makes the file visible: whatever the size
        of the file, the process's memory rises by about 30 MiB at most (a batch of chunks, and
        the driver's copy of it as it is sent). An upload whose source raises, or that
        is cancelled, deletes the chunks it wrote (in a task of its own, which a second
        cancellation leaves running) and raises the source's error, as does one refused because
        the id is taken; a write that fails otherwise raises its error and leaves its chunks,
        which no download finds without a files document, as the specification asks.

        Example::

            file_id = await avatars.upload("ada.png", data, metadata={"user": user.id})
            async with aiofiles.open(path, "rb") as source:
                file_id = await avatars.upload(path.name, source)

        Args:
            filename: The file's name (names need not be unique: files of the same name are its
                revisions).
            data: The bytes, a file opened in binary mode (its ``read()`` awaited or not), or an
                iterable of bytes, asynchronous or not. A file whose ``read()`` is not awaited
                blocks the event loop while it reads: use an asynchronous one for files on disk.
            id: The file's id (default: a new :class:`~bsonic.ObjectId`; a bucket of another
                id type needs one).
            metadata: What to store with the file: its keys are checked as a document's are (no
                ``$`` at their start, no ``.`` in them).
            chunk_size: The size of its chunks in bytes (default: the bucket's).
            session: Run its writes in this session (and its transaction, if one is in
                progress).

        Returns:
            The file's id.

        Raises:
            TypeError: ``data`` or an argument of the wrong type, or an id of another type than
                the bucket's.
            DocumentAlreadyExistsError: The bucket has a file with this id (or the chunks of one
                that a failed upload left: :meth:`delete` removes them). The upload deleted the
                chunks it wrote.
            InvalidDocumentError: ``metadata`` holds a key or a value BSON cannot store.
        """
        upload = self.open_upload(filename, id=id, metadata=metadata, chunk_size=chunk_size, session=session)
        with self._client._model_span(None, "gridfs.upload"):
            try:
                await _feed(upload, data)
                file = await upload.close()
            except BaseException as error:
                await upload._abort_after(error)
                raise
        return file.id

    # ---- downloads ------------------------------------------------------------------------

    def download(
        self, id: I, *, start: int | None = None, end: int | None = None, session: Session | None = None
    ) -> GridFSDownload[I]:
        """The bytes of the file ``id``, or of its bytes ``start`` to ``end``, read in batches (nothing is sent yet).

        Iterate it for the file's chunks, as ``bytes``; ``async with`` gives its
        :attr:`~GridFSDownload.file` first::

            async for chunk in avatars.download(file_id):
                await response.write(chunk)

            async with avatars.download(file_id) as download:
                response.headers["Content-Length"] = str(download.file.length)
                async for chunk in download:
                    await response.write(chunk)

        It reads the files document, then the chunks, about 8 MiB per batch (``find``, then
        ``getMore``), checking each against the files document (its number and its size): a
        missing chunk raises :class:`~bsonic.errors.GridFSCorruptFileError`. Outside a session,
        it reads the next batch while the caller handles one.

        Args:
            id: The file's id.
            start: The first byte to read (default: 0).
            end: The byte to stop before (default: the file's length). Both are clamped to the
                file's length, as slices are.
            session: Read in this session.

        Raises:
            GridFSFileNotFoundError: No file has the id (when it is read).
            TypeError: An id of another type than the bucket's.
            ValueError: A negative ``start`` or ``end``, or a ``start`` after ``end``.
        """
        return GridFSDownload(self, self._check_id(id), None, -1, start, end, session)

    def download_by_name(
        self,
        filename: str,
        *,
        revision: int = -1,
        start: int | None = None,
        end: int | None = None,
        session: Session | None = None,
    ) -> GridFSDownload[I]:
        """The bytes of a revision of the file of the name ``filename``: see :meth:`download`.

        Files of the same name are its revisions, in the order of their upload date: ``0`` is the
        first, ``1`` the second, ``-1`` the latest (the default), ``-2`` the one before it.

        Raises:
            GridFSFileNotFoundError: No file has the name, or not that many revisions (when it is
                read).
        """
        if not isinstance(filename, str):
            raise TypeError(f"filename must be a str, got {type(filename).__name__}")
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise TypeError(f"revision must be an int, got {type(revision).__name__}")
        return GridFSDownload(self, None, filename, revision, start, end, session)

    async def read(
        self, id: I, *, start: int | None = None, end: int | None = None, session: Session | None = None
    ) -> bytes:
        """The bytes of the file ``id`` (or its bytes ``start`` to ``end``), all at once.

        It holds the whole file: :meth:`download` streams it.

        Raises:
            GridFSFileNotFoundError: No file has the id.
            GridFSCorruptFileError: A chunk is missing, or not the size the files document gives it.
        """
        download = self.download(id, start=start, end=end, session=session)
        try:
            return await download.read()  # opens it, to read the first batch whole
        finally:
            await download.close()

    async def read_by_name(
        self,
        filename: str,
        *,
        revision: int = -1,
        start: int | None = None,
        end: int | None = None,
        session: Session | None = None,
    ) -> bytes:
        """The bytes of a revision of the file of the name ``filename``, all at once (see :meth:`download_by_name`)."""
        download = self.download_by_name(filename, revision=revision, start=start, end=end, session=session)
        try:
            return await download.read()
        finally:
            await download.close()

    # ---- files ----------------------------------------------------------------------------

    async def get(self, id: I, *, session: Session | None = None) -> GridFSFile[I]:
        """The file ``id`` (its files document): its name, length, upload date and metadata.

        Raises:
            GridFSFileNotFoundError: No file has the id.
        """
        return self._file_of(await self._find_file(self._check_id(id), None, -1, session))

    def find(
        self,
        filter: Filter | None = None,
        *,
        filename: str | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        batch_size: int | None = None,
        session: Session | None = None,
    ) -> GridFSCursor[I]:
        """The files the filter matches, as :class:`GridFSFile` records (nothing is sent yet).

        ``filter`` is MongoDB's syntax on the files documents, whose fields are ``_id``,
        ``filename``, ``length``, ``chunkSize``, ``uploadDate`` and ``metadata``: put a value from
        user input in it as ``{"$eq": value}``. ``filename=`` matches a name as a value.

        Example::

            async for file in avatars.find({"metadata.user": {"$eq": user.id}}, sort={"uploadDate": -1}):
                print(file.filename, file.length)

        Args:
            filter: Which files (default: all).
            filename: Only files of this name (its revisions).
            sort: Their order (default: as stored).
            skip: Files to skip first.
            limit: The most files to return.
            batch_size: Files per batch from the server.
            session: Read in this session.

        Raises:
            TypeError: An argument of the wrong type.
        """
        if filter is not None and not isinstance(filter, Mapping):
            raise TypeError(f"filter must be a mapping, got {type(filter).__name__}")
        query: dict[str, Any] = dict(filter) if filter is not None else {}
        if filename is not None:
            if not isinstance(filename, str):
                raise TypeError(f"filename must be a str, got {type(filename).__name__}")
            query = {"$and": [query, {"filename": {"$eq": filename}}]} if query else {"filename": {"$eq": filename}}
        cursor = self._files.find(query, sort=sort, skip=skip, limit=limit, batch_size=batch_size, session=session)
        return GridFSCursor(self, cursor)

    async def delete(self, id: I, *, session: Session | None = None) -> None:
        """Deletes the file ``id``: its files document, then its chunks.

        Raises:
            GridFSFileNotFoundError: No file has the id (its chunks, left by a failed upload, are
                deleted anyway).
        """
        id = self._check_id(id)
        with self._client._model_span(None, "gridfs.delete"):
            deleted = await self._files.delete_one({"_id": {"$eq": id}}, session=session)
            await self._chunks.delete_many({"files_id": {"$eq": id}}, session=session)
        if deleted.deleted_count == 0:
            raise self._not_found(id)

    async def _delete_ids(self, ids: list[Any]) -> None:
        """Deletes the files of ``ids`` (read from documents that owned them, ADR 0058), those that exist.

        A thousand at a time: their files documents, then their chunks. An id no file has is no
        error (deleted already, or never uploaded).
        """
        with self._client._model_span(None, "gridfs.delete"):
            for start in range(0, len(ids), _DELETE_BATCH):
                batch = ids[start : start + _DELETE_BATCH]
                await self._files.delete_many(_ids_filter("_id", batch))
                await self._chunks.delete_many(_ids_filter("files_id", batch))

    async def delete_by_name(self, filename: str, *, session: Session | None = None) -> int:
        """Deletes every revision of the file of the name ``filename``, and returns how many it deleted.

        Raises:
            GridFSFileNotFoundError: No file has the name.
        """
        if not isinstance(filename, str):
            raise TypeError(f"filename must be a str, got {type(filename).__name__}")
        deleted = 0
        with self._client._model_span(None, "gridfs.delete_by_name"):
            cursor = self._files.find({"filename": {"$eq": filename}}, projection={"_id": 1}, session=session)
            ids = [document["_id"] async for document in cursor]
            if not ids:
                raise self._not_found(None, filename)
            for start in range(0, len(ids), _DELETE_BATCH):
                batch = ids[start : start + _DELETE_BATCH]
                result = await self._files.delete_many(_ids_filter("_id", batch), session=session)
                deleted += result.deleted_count
                await self._chunks.delete_many(_ids_filter("files_id", batch), session=session)
        return deleted

    async def rename(self, id: I, filename: str, *, session: Session | None = None) -> None:
        """Gives the file ``id`` the name ``filename``.

        Raises:
            GridFSFileNotFoundError: No file has the id.
        """
        id = self._check_id(id)
        if not isinstance(filename, str):
            raise TypeError(f"filename must be a str, got {type(filename).__name__}")
        result = await self._files.update_one({"_id": {"$eq": id}}, {"$set": {"filename": filename}}, session=session)
        if result.matched_count == 0:
            raise self._not_found(id)

    async def rename_by_name(self, filename: str, new_filename: str, *, session: Session | None = None) -> int:
        """Gives every revision of the file of the name ``filename`` the name ``new_filename``.

        Returns:
            How many files it renamed.

        Raises:
            GridFSFileNotFoundError: No file has the name.
        """
        for name, value in (("filename", filename), ("new_filename", new_filename)):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a str, got {type(value).__name__}")
        result = await self._files.update_many(
            {"filename": {"$eq": filename}}, {"$set": {"filename": new_filename}}, session=session
        )
        if result.matched_count == 0:
            raise self._not_found(None, filename)
        return result.matched_count

    async def drop(self) -> None:
        """Drops the bucket's two collections: every file, and its indexes."""
        with self._client._model_span(None, "gridfs.drop"):
            await self._files.drop()
            await self._chunks.drop()
        self._client._gridfs_ready.discard((self._database.name, self._name))


def _operator_keys(value: object) -> bool:
    """Whether ``value`` holds a mapping with a key that starts with ``$``, at any depth."""
    if isinstance(value, Mapping):
        return any(
            (isinstance(key, str) and key.startswith("$")) or _operator_keys(item)
            for key, item in cast("Mapping[object, object]", value).items()
        )
    if isinstance(value, (list, tuple)):
        return any(_operator_keys(item) for item in cast("list[object]", value))
    return False


def _ids_filter(field: str, ids: list[Any]) -> dict[str, Any]:
    """A filter of ``field`` equal to one of ``ids`` (read from the server), with ``$eq`` for patterns.

    ``$in`` reads a regular expression as a pattern to match: such an id is matched with ``$eq``.
    """
    patterns = [id for id in ids if isinstance(id, Regex)]
    if not patterns:
        return {field: {"$in": ids}}
    values = [id for id in ids if not isinstance(id, Regex)]
    return {"$or": [{field: {"$in": values}}, *({field: {"$eq": pattern}} for pattern in patterns)]}


async def _feed(upload: GridFSUpload[Any], data: object) -> None:
    """Writes the bytes of ``data`` (an :data:`UploadSource`) to ``upload``, a piece at a time."""
    if isinstance(data, str):
        raise TypeError("an upload takes bytes, not str: encode the text first (data.encode())")
    if isinstance(data, Buffer):
        await upload.write(data)
        return
    read = getattr(data, "read", None)
    if callable(read):
        while True:
            piece = read(_PIECE)
            if inspect.isawaitable(piece):
                piece = await piece
            if not piece:
                if piece is None:
                    raise TypeError("the source's read() returned None: read from a file in blocking mode")
                return
            await upload.write(piece)
    if isinstance(data, AsyncIterable):
        async for piece in cast("AsyncIterable[Buffer]", data):
            await upload.write(piece)
        return
    if isinstance(data, Iterable):
        for piece in cast("Iterable[Buffer]", data):
            await upload.write(piece)
        return
    raise TypeError(
        "an upload takes bytes, a file opened in binary mode, or an iterable of bytes (asynchronous or not), "
        f"got {type(data).__name__}"
    )


class GridFSUpload[I]:
    """The upload of a file whose bytes are written in pieces (``bucket.open_upload(...)``).

    :meth:`write` takes each piece; :meth:`close` writes what is left and the files document,
    which makes the file visible; :meth:`abort` deletes what was written. ``async with`` closes
    it at the end of the block, or aborts it when the block raises or is cancelled. Write one
    piece at a time: the pieces are the file's bytes in the order they are written.
    """

    __slots__ = (
        "_bucket",
        "_chunk_size",
        "_closing",
        "_core",
        "_failed",
        "_file",
        "_filename",
        "_generated",
        "_id",
        "_metadata",
        "_session",
    )

    def __init__(
        self,
        bucket: GridFSBucket[I],
        filename: str,
        *,
        id: I | None = None,
        metadata: Mapping[str, Any] | None = None,
        chunk_size: int | None = None,
        session: Session | None = None,
    ) -> None:
        if not isinstance(filename, str):
            raise TypeError(f"filename must be a str, got {type(filename).__name__}")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise TypeError(f"metadata must be a mapping, got {type(metadata).__name__}")
        # bsonic makes the id, which the caller of bucket.upload() never sees: a note of an error may name it.
        self._generated = id is None
        if id is None:
            if bucket._id_type not in (ObjectId, object):
                raise TypeError(
                    f"the files of bucket {bucket._name} have {bucket._id_type.__name__} ids: give the upload one (id=)"
                )
            id = cast("I", ObjectId())
        self._bucket = bucket
        self._id: I = bucket._check_id(id)
        self._filename = filename
        self._metadata = metadata
        self._chunk_size = bucket._chunk_size if chunk_size is None else _chunk_size(chunk_size)
        self._session = _session(bucket._client, session)
        self._core: CoreGridFSUpload | None = None
        self._file: GridFSFile[I] | None = None
        # A write failed: what it stored stays, as the specification asks.
        self._failed = False
        # A close started to write the files document.
        self._closing = False

    @override
    def __repr__(self) -> str:
        state = "closed" if self._file is not None else "open"
        return f"<bsonic.GridFSUpload {self._bucket._database.name}.{self._bucket._name} {state}>"

    @property
    def id(self) -> I:
        """The file's id."""
        return self._id

    @property
    def filename(self) -> str:
        """The file's name."""
        return self._filename

    @property
    def chunk_size(self) -> int:
        """The size of its chunks, in bytes."""
        return self._chunk_size

    @property
    def length(self) -> int:
        """The bytes written so far (taken by :meth:`write`, also by a write that was cancelled)."""
        return 0 if self._core is None else self._core.length

    @property
    def file(self) -> GridFSFile[I] | None:
        """The stored file, once :meth:`close` stored it."""
        return self._file

    async def _upload(self) -> CoreGridFSUpload:
        core = self._core
        if core is None:
            bucket = self._bucket
            client = bucket._client
            # Writes, and the one read of an abort: on the primary.
            view = await scoped_core(client, bucket._concerns.replaced(read_preference="primary"))
            core = self._core = _core.CoreGridFSUpload(
                view,
                bucket._database.name,
                bucket._name,
                self._id,
                self._filename,
                chunk_size=self._chunk_size,
                metadata=self._metadata,
                session=await _native(client, self._session),
            )
        return core

    async def _send(self, operation: str, collection: Collection, perform: Any) -> Any:
        """One write of the upload, through the client's operations; a failure ends the upload.

        A write refused because a file of the bucket has the id aborts the upload: nothing of it
        became a file, and the chunks it stored are its own (deleted by their ``_id``s, never
        those of the other file, which they would corrupt in a bucket without the unique index
        of the chunks). In a transaction, the refusal aborted the transaction, which took back
        what the upload wrote. Any other failure leaves them, as the specification asks.
        """
        session = self._session
        try:
            return await self._bucket._client._call(operation, collection, perform, session=session)
        except BsonicError as error:
            self._failed = True
            refused = self._exists(error)
            if refused is not error:
                if session is not None and session.in_transaction:
                    if self._core is not None:
                        self._core.discard()
                else:
                    await self._abort_noted(refused, duplicate=True)
            raise refused from error

    def _exists(self, error: BsonicError) -> BsonicError:
        """The error of a write refused because the id is taken: :class:`DocumentAlreadyExistsError`."""
        duplicate: BsonicError | None = None
        if isinstance(error, DuplicateKeyError) and error.index_name == "_id_":
            duplicate = error
        elif isinstance(error, BulkWriteError) and not error.inserted:
            first = error.write_errors[0] if error.write_errors else None
            if isinstance(first, DuplicateKeyError) and first.index_name == _CHUNKS_INDEX:
                duplicate = first
        if duplicate is None:
            return error
        refused = DocumentAlreadyExistsError(
            f"bucket {self._bucket._name} has a file with this id (it is in .id), or the chunks of one that a "
            "failed upload left (delete(id) deletes them)",
            id=self._id,
        )
        refused.code = duplicate.code
        refused.code_name = duplicate.code_name
        refused.labels = duplicate.labels
        return refused

    async def write(self, data: Buffer) -> None:
        """Writes the next bytes of the file: whole chunks are written once about 8 MiB of them are ready.

        A write that is cancelled may have taken part of ``data`` (:attr:`length` counts the bytes
        the upload took): go on with the bytes after them, or :meth:`abort` the upload; writing
        ``data`` again would store its first bytes twice.

        Raises:
            TypeError: ``data`` is not bytes-like.
            ValidationError: The upload was closed or aborted, or a write of it failed.
        """
        if isinstance(data, str) or not isinstance(data, Buffer):
            raise TypeError(f"an upload takes bytes, got {type(data).__name__}")
        core = self._core or await self._upload()
        if type(data) is bytes:
            source: bytes | memoryview = data
            length = len(data)
        else:
            view = memoryview(data)
            source = view if view.format == "B" and view.ndim == 1 else view.cast("B")
            length = source.nbytes
        for start in range(0, length, _PIECE):
            if core.take(source, start, min(start + _PIECE, length)):
                await self._flush(core)

    async def _flush(self, core: CoreGridFSUpload) -> None:
        bucket = self._bucket
        await bucket._ready()
        await self._send("insert_many", bucket._chunks, lambda stats: core.flush(stats=stats))

    async def close(self) -> GridFSFile[I]:
        """Writes the last chunks and the files document, which makes the file visible, and returns the file.

        Closing again returns the file, also after a close that was cancelled once its files document
        was written. A close that is cancelled leaves what the upload wrote, which :meth:`abort`
        deletes (``async with`` and :meth:`GridFSBucket.upload` abort it).
        """
        if self._file is not None:
            return self._file
        core = self._core or await self._upload()
        bucket = self._bucket
        if self._closing and not self._failed and (file := await self._written(core)) is not None:
            return file
        if core.finish():
            await self._flush(core)
        await bucket._ready()
        self._closing = True
        document = await self._send("insert_one", bucket._files, lambda stats: core.insert_file(stats=stats))
        self._file = bucket._file_of(document)
        return self._file

    async def _written(self, core: CoreGridFSUpload) -> GridFSFile[I] | None:
        """The file of an earlier close that was cancelled once it wrote the files document, else ``None``.

        Such a close leaves a complete file in the bucket (its caller stopped waiting before the
        write's answer): the file is read back by its id rather than written again, which the
        upload would refuse. An upload that :meth:`abort` deleted has no file to read back.
        """
        _, stored = await core.settle()
        if stored != "yes":
            return None
        bucket = self._bucket
        document = await bucket._files.find_one(
            {"_id": {"$eq": self._id}}, read_preference="primary", session=self._session
        )
        if document is None:
            return None
        self._file = bucket._file_of(document)
        return self._file

    async def abort(self) -> None:
        """Ends the upload and deletes what it wrote: its chunks, and its files document.

        It waits for a write still running (one whose caller was cancelled) first. Safe to repeat;
        an upload whose file is stored is deleted.
        """
        core = self._core
        if core is None:
            return
        core.discard()
        chunks, file = await core.settle()
        bucket = self._bucket
        client = bucket._client
        session = self._session
        if file != "no":
            await client._call(
                "delete_one", bucket._files, lambda stats: core.delete_file(stats=stats), session=session
            )
            self._file = None
        # The chunks it sent, by their _ids (never another file's), 100,000 per delete.
        left = chunks != "no"
        while left:
            left = await client._call(
                "delete_many", bucket._chunks, lambda stats: core.delete_chunks(stats=stats), session=session
            )

    async def _abort_after(self, error: BaseException) -> None:
        """Aborts the upload after ``error`` (of its source, or a cancellation), in a task of its own.

        A second cancellation leaves the abort running. A write that failed is not aborted: its
        chunks stay, as the specification asks. An abort that fails is noted on ``error``.
        """
        if self._failed:
            if self._core is not None:
                self._core.discard()
            return
        await self._abort_noted(error)

    async def _abort_noted(self, error: BaseException, *, duplicate: bool = False) -> None:
        """Aborts the upload in a task of its own (a cancellation leaves it running), noting a failure on ``error``.

        The note names where the chunks stay and how to delete them. It names the file id only when
        bsonic made it (an ``ObjectId``, which the caller of :meth:`GridFSBucket.upload` never sees):
        an id the caller gave may be a value of theirs, which errors leave out.
        """
        task = asyncio.get_running_loop().create_task(self.abort(), name="bsonic-gridfs-abort")
        task.add_done_callback(_retrieve)
        await asyncio.wait((task,))
        if not task.cancelled() and (failure := task.exception()) is not None:
            error.add_note(self._left_behind(failure, duplicate=duplicate))

    def _left_behind(self, failure: BaseException, *, duplicate: bool) -> str:
        """The note of an abort that failed: the chunks the upload left, and how to delete them."""
        chunks = self._bucket._chunks.full_name
        id = f"the file id {self._id!r}" if self._generated else "the upload's file id (the id= it was given)"
        note = (
            f"bsonic could not delete what the GridFS upload wrote ({type(failure).__name__}: {failure}): its chunks "
            f"stay in {chunks} with files_id {id}, and its files document if it wrote one"
        )
        if duplicate:
            return (
                f"{note}. Another file of bucket {self._bucket._name} has that id, and those chunks differ from its "
                "chunks only by their _id: delete them by _id, never with bucket.delete(id) or by files_id, which "
                "would delete that file's chunks too"
            )
        return (
            f"{note}. Delete them with bucket.delete(id), which deletes the chunks even when no files document "
            "has the id (and then raises GridFSFileNotFoundError), or with "
            "bucket.chunks.delete_many({'files_id': {'$eq': id}})"
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc is None:
            try:
                await self.close()
            except BaseException as error:
                # Cancelled while it wrote the last chunks or the files document: it is aborted.
                await self._abort_after(error)
                raise
        else:
            await self._abort_after(exc)


def _retrieve(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


class GridFSDownload[I]:
    """The bytes of a stored file, read in batches (``bucket.download(id)``).

    Iterate it for the file's chunks (``bytes``), or :meth:`read` the bytes left. ``async with``
    opens it (reads the files document: :attr:`file`) and closes it at the end of the block; an
    iteration opens it on its first read, and closes it at its end. A download that is not read
    to its end is closed on the server when it is garbage collected, or at once with
    :meth:`close`. One task reads it at a time: a read that another task starts while one is in
    progress raises ``RuntimeError`` (as an async generator's does), rather than share out its
    chunks; give each task a download of its own.
    """

    __slots__ = (
        "_ahead",
        "_bucket",
        "_buffer",
        "_closed",
        "_core",
        "_end",
        "_expected",
        "_failure",
        "_file",
        "_filename",
        "_id",
        "_joined",
        "_reading",
        "_received",
        "_revision",
        "_session",
        "_start",
    )

    def __init__(
        self,
        bucket: GridFSBucket[I],
        id: I | None,
        filename: str | None,
        revision: int,
        start: int | None,
        end: int | None,
        session: Session | None,
    ) -> None:
        start = count(start, "start", minimum=0, maximum=2**63 - 1)
        end = count(end, "end", minimum=0, maximum=2**63 - 1)
        if start is not None and end is not None and start > end:
            raise ValueError(f"a download's start comes before its end, got start={start} and end={end}")
        self._bucket = bucket
        self._id = id
        self._filename = filename
        self._revision = revision
        self._start = start
        self._end = end
        self._session = _session(bucket._client, session)
        self._file: GridFSFile[I] | None = None
        self._core: CoreGridFSDownload | None = None
        # Chunks as bytes; and the batches read() asks for whole, which it joins in one copy.
        self._buffer: deque[bytes | CoreGridFSChunks] = deque()
        self._joined = False
        # A read (open, the next chunks, read()) is in progress: another one is refused.
        self._reading = False
        # The next batch, read while the caller handles one (outside a session).
        self._ahead: asyncio.Task[list[bytes] | CoreGridFSChunks | None] | None = None
        self._closed = False
        # The bytes of the range, and those the batches brought so far: a download that ends short raises.
        self._expected = 0
        self._received = 0
        # The error a read failed with: later reads raise it again rather than end as if the file had.
        self._failure: Callable[[], BaseException] | None = None

    @override
    def __repr__(self) -> str:
        if self._closed:
            state = "closed"
        elif self._file is None:
            state = "not opened"
        else:
            state = "open" if self._core is not None or self._buffer else "read"
        return f"<bsonic.GridFSDownload {self._bucket._database.name}.{self._bucket._name} {state}>"

    @property
    def file(self) -> GridFSFile[I]:
        """The file (its files document), once the download is open.

        Raises:
            RuntimeError: It is not open yet: ``async with`` it, or ``await download.open()``.
        """
        if self._file is None:
            raise RuntimeError("the download is not open yet: use async with, or await download.open()")
        return self._file

    async def open(self) -> GridFSFile[I]:
        """Reads the files document and the first batch of chunks, and returns the file. Safe to repeat.

        Raises:
            GridFSFileNotFoundError: No file has the id (or the name and revision).
            ShutdownError: The download was closed.
        """
        if self._file is not None:
            return self._file
        self._claim()
        try:
            return await self._open()
        finally:
            self._reading = False

    def _claim(self) -> None:
        """Marks a read in progress, refusing one that another task started."""
        if self._reading:
            raise RuntimeError(
                "the download is being read by another task: one task reads a download at a time "
                "(give each task a download of its own)"
            )
        self._reading = True

    async def _open(self) -> GridFSFile[I]:
        if self._file is not None:
            return self._file
        if self._closed:
            raise _core.ShutdownError("the download was closed")
        bucket = self._bucket
        client = bucket._client
        session = self._session
        with client._model_span(None, "gridfs.download"):
            document = await bucket._find_file(self._id, self._filename, self._revision, session)
            file = bucket._file_of(document)
            length = file.length
            start = min(self._start or 0, length)
            end = length if self._end is None else min(self._end, length)
            start = min(start, end)
            core = await scoped_core(client, bucket._concerns)
            native = await _native(client, session)
            stored_id = document["_id"]

            joined = self._joined

            def perform(
                stats: CallStats | None,
            ) -> Awaitable[tuple[list[bytes] | CoreGridFSChunks, CoreGridFSDownload | None]]:
                return _core.CoreGridFSDownload.open(
                    core,
                    bucket._database.name,
                    bucket._name,
                    stored_id,
                    length,
                    file.chunk_size,
                    start=start,
                    end=end,
                    session=native,
                    stats=stats,
                    joined=joined,
                )

            first, rest = await client._call("find", bucket._chunks, perform, session=session)
        if self._closed:  # closed while it opened
            if rest is not None:
                rest.close()
            raise _core.ShutdownError("the download was closed")
        self._file = file
        self._expected = end - start
        self._take(first)
        self._core = rest
        if rest is None:
            self._check_received()
        self._read_ahead()
        return file

    def _read_ahead(self) -> None:
        """Starts reading the next batch, outside a session (which runs one operation at a time)."""
        if self._core is not None and self._ahead is None and self._session is None:
            self._ahead = asyncio.get_running_loop().create_task(self._next_batch(), name="bsonic-gridfs-read-ahead")
            self._ahead.add_done_callback(_retrieve)

    async def _next_batch(self) -> list[bytes] | CoreGridFSChunks | None:
        core = self._core
        if core is None:
            return None
        bucket = self._bucket
        joined = self._joined
        return await bucket._client._call(
            "get_more",
            bucket._chunks,
            lambda stats: core.next_chunks(stats=stats, joined=joined),
            session=self._session,
        )

    def _take(self, batch: list[bytes] | CoreGridFSChunks) -> None:
        """Puts a batch in the buffer: as it is for read(), else as its chunks."""
        if isinstance(batch, list):
            self._received += sum(map(len, batch))
            self._buffer.extend(batch)
        elif self._joined:
            self._received += batch.nbytes
            self._buffer.append(batch)
        else:  # read ahead for a read() that was cancelled
            self._received += batch.nbytes
            self._buffer.extend(batch.to_list())

    def _check_received(self) -> None:
        """At the end of the download: raises unless its batches brought every byte of the range, once.

        The native download checks each chunk; this catches batches that never reached the download, such as
        those of a ``get_more`` that a middleware sent again (the first answer is lost) or retried after a
        failure (which closed the native download, whose next read then says it has ended).
        """
        if self._received == self._expected or self._closed:
            return
        error = GridFSCorruptFileError(
            f"the download of a file of bucket {self._bucket._name} ended after {self._received} of the "
            f"{self._expected} bytes it reads: a batch of chunks was lost (a middleware that sends a get_more "
            "again, or retries one, loses batches of a download); open a new download",
            id=self.file.id,
        )
        self._failed(error)
        raise error

    def _failed(self, error: BaseException) -> None:
        """Ends the download with ``error``, which later reads raise again (as a copy, without its traceback).

        The download keeps no traceback of the read that failed, which holds its frames (and the
        batches it had read): a copy of the error has its class, message and attributes (a server
        error's code and labels, a corrupt file's ``.id`` and ``.n``) and none of them.
        """
        try:
            template = copy.copy(error)
        except Exception:  # noqa: BLE001 - an error that cannot be copied: one that names it
            template = None
        if template is not None and type(template) is type(error) and str(template) == str(error):
            self._failure = lambda: copy.copy(template)
        else:
            what = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
            self._failure = lambda: _core.ShutdownError(
                f"a read of this download failed ({what}): open a new download to read the file"
            )
        self._core = None
        self._buffer.clear()

    async def _fill(self) -> bool:
        """Reads the next batch into the buffer; ``False`` once every chunk was read."""
        if self._failure is not None:
            raise self._failure()
        if self._file is None:
            await self._open()
            if self._buffer:
                return True
        while self._core is not None:
            task = self._ahead
            if task is None:
                task = self._ahead = asyncio.get_running_loop().create_task(self._next_batch())
                task.add_done_callback(_retrieve)
            # A read that is cancelled leaves the batch on its way to the next read.
            await asyncio.wait((task,))
            self._ahead = None
            if task.cancelled():
                raise _core.ShutdownError("the download was closed")
            try:
                batch = task.result()
            except BaseException as error:
                self._failed(error)
                raise
            if batch is None:
                self._core = None
                self._check_received()
                return bool(self._buffer)
            self._take(batch)
            if self._core is not None and self._core.exhausted:
                self._core = None
                self._check_received()
            self._read_ahead()
            if self._buffer:
                return True
        return bool(self._buffer)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> bytes:
        buffer = self._buffer
        while True:
            while buffer:
                piece = buffer.popleft()
                if isinstance(piece, bytes):
                    return piece
                buffer.extendleft(reversed(piece.to_list()))  # a batch of a read() that was cancelled
            self._claim()
            try:
                more = await self._fill()
            finally:
                self._reading = False
            if not more:
                break
        await self.close()
        raise StopAsyncIteration

    async def read(self) -> bytes:
        """The bytes left to read, all at once (it holds them all)."""
        parts: list[bytes | CoreGridFSChunks] = []
        buffer = self._buffer
        self._claim()
        # Its batches come whole, and their chunks are copied once, into the bytes it returns.
        self._joined = True
        try:
            while buffer or await self._fill():
                parts.extend(buffer)
                buffer.clear()
        except BaseException:
            # Cancelled while it waited for a batch: what it took from the buffer goes back, so that the next
            # read() (or iteration) starts where this one did, as "the bytes left to read" promises. A download
            # that was closed meanwhile, or whose read failed (its core is gone), keeps nothing: there is no
            # next read to give it to.
            if not self._closed and self._core is not None:
                buffer.extendleft(reversed(parts))
            raise
        finally:
            self._joined = False
            self._reading = False
        return _core.CoreGridFSChunks.join(parts)

    async def close(self) -> None:
        """Closes the download: its cursor is closed on the server, and nothing more is read. Safe to repeat."""
        self._closed = True
        self._buffer.clear()
        task, self._ahead = self._ahead, None
        if task is not None:
            task.cancel()
        core, self._core = self._core, None
        if core is not None:
            core.close()

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


class GridFSCursor[I]:
    """The files a :meth:`GridFSBucket.find` matches, as :class:`GridFSFile` records, read in batches.

    Iterate it with ``async for``, or take them all with :meth:`to_list`; ``async with`` closes
    it at the end of the block.
    """

    __slots__ = ("_bucket", "_cursor")

    def __init__(self, bucket: GridFSBucket[I], cursor: Cursor) -> None:
        self._bucket = bucket
        self._cursor = cursor

    @override
    def __repr__(self) -> str:
        return f"<bsonic.GridFSCursor {self._bucket._database.name}.{self._bucket._name}>"

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> GridFSFile[I]:
        return self._bucket._file_of(await anext(self._cursor))

    async def to_list(self, length: int | None = None) -> list[GridFSFile[I]]:
        """Reads the files left, or at most ``length`` of them."""
        file_of = self._bucket._file_of
        return [file_of(document) for document in await self._cursor.to_list(length)]

    async def close(self) -> None:
        """Closes the cursor. Safe to repeat."""
        await self._cursor.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self._cursor.close()
