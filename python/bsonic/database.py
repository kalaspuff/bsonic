"""The :class:`Database`: a namespace of collections."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, overload, override

from bsonic.change_stream import (
    ChangeStream,
    RawBatchChangeStream,
    change_stream,
    raw_batch_change_stream,
    watch_arguments,
)
from bsonic.collection import Collection, _native
from bsonic.concerns import NONE, scoped_core
from bsonic.gridfs import DEFAULT_CHUNK_SIZE, GridFSBucket
from bsonic.telemetry import command_name
from bsonic.types import ObjectId

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import timedelta

    from bsonic._core import CoreClient
    from bsonic.change_stream import FullDocument, FullDocumentBeforeChange
    from bsonic.client import Client
    from bsonic.concerns import Concerns, ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
    from bsonic.session import Session
    from bsonic.types import Timestamp

__all__ = ["Database"]

#: Characters MongoDB does not allow in database names.
_INVALID_DATABASE_CHARACTERS = frozenset('/\\. "$\0')


def _check_name(name: object) -> str:
    if not isinstance(name, str):
        raise TypeError(f"a database name must be a str, got {type(name).__name__}")
    if not name:
        raise ValueError("a database name must not be empty")
    invalid = sorted(set(name) & _INVALID_DATABASE_CHARACTERS)
    if invalid:
        shown = ", ".join(repr(character) for character in invalid)
        raise ValueError(f"database names must not contain {shown}, got {name!r}")
    if len(name.encode()) >= 64:
        raise ValueError(f"database names must be shorter than 64 bytes, got {name!r}")
    return name


class Database:
    """A database of a deployment: ``client["app"]`` or ``client.database("app")``.

    Cheap to create (nothing is sent): MongoDB creates the database when something is written
    to it. Its read preference, read concern and write concern are the client's, unless
    :meth:`with_options` (or ``client.database(name, ...)``) sets its own; its collections take
    them.
    """

    __slots__ = ("_client", "_concerns", "_core_view", "_name")

    def __init__(self, client: Client, name: str) -> None:
        self._client = client
        self._name = _check_name(name)
        self._concerns: Concerns = NONE
        self._core_view: CoreClient | None = None

    async def _core(self) -> CoreClient:
        """The core client of the database's operations (with its settings)."""
        core = await scoped_core(self._client, self._concerns)
        self._core_view = core
        return core

    def with_options(
        self,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Database:
        """This database with other settings (those not given stay as they are); nothing is sent.

        Example::

            reports = client["app"].with_options(read_preference=bsonic.ReadPreference.secondary_preferred())

        Args:
            read_preference: Which members serve its reads: a :class:`~bsonic.ReadPreference` or
                a mode's name.
            read_concern: The read concern level of its reads.
            write_concern: How its writes are acknowledged.

        Raises:
            TypeError: A setting of the wrong type.
            ValueError: An invalid setting.
        """
        database = Database(self._client, self._name)
        database._concerns = self._concerns.replaced(read_preference, read_concern, write_concern)
        return database

    @property
    def read_preference(self) -> ReadPreference | None:
        """The read preference of its reads: its own, else the client's (``None``: ``"primary"``)."""
        return self._concerns.read_preference or self._client.read_preference

    @property
    def read_concern(self) -> ReadConcern | None:
        """The read concern level of its reads: its own, else the client's (``None``: the server's)."""
        return self._concerns.read_concern or self._client.read_concern

    @property
    def write_concern(self) -> WriteConcern | None:
        """How its writes are acknowledged: its own, else the client's (``None``: the server's)."""
        return self._concerns.write_concern or self._client.write_concern

    @property
    def name(self) -> str:
        """The database's name."""
        return self._name

    @property
    def client(self) -> Client:
        """The client the database belongs to."""
        return self._client

    @override
    def __repr__(self) -> str:
        return f"<bsonic.Database {self._name}>"

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Database):
            return NotImplemented
        return self._client is other._client and self._name == other._name

    @override
    def __hash__(self) -> int:
        return hash((id(self._client), self._name))

    def collection(
        self,
        name: str,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Collection:
        """The collection ``name`` (it is created when something is written to it).

        Args:
            name: The collection's name.
            read_preference: Which members serve its reads (default: the database's).
            read_concern: The read concern level of its reads (default: the database's).
            write_concern: How its writes are acknowledged (default: the database's).

        Raises:
            ValueError: ``name`` is not a valid collection name, or a setting is invalid.
        """
        collection = Collection(self, name)
        if read_preference is None and read_concern is None and write_concern is None:
            return collection
        return collection.with_options(
            read_preference=read_preference, read_concern=read_concern, write_concern=write_concern
        )

    def __getitem__(self, name: str) -> Collection:
        return Collection(self, name)

    @overload
    def gridfs(
        self,
        name: str = "fs",
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> GridFSBucket[ObjectId]: ...
    @overload
    def gridfs[I](
        self,
        name: str = "fs",
        *,
        id_type: type[I],
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> GridFSBucket[I]: ...
    def gridfs(
        self,
        name: str = "fs",
        *,
        id_type: type[Any] = ObjectId,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> GridFSBucket[Any]:
        """The GridFS bucket ``name`` of the database (``"fs"``, the drivers' default): files stored in chunks.

        Nothing is sent. Its collections are ``<name>.files`` and ``<name>.chunks``; see
        :class:`~bsonic.GridFSBucket`.

        Example::

            media = client.database("media").gridfs()
            file_id = await media.upload("intro.mp4", source)

        Args:
            name: The bucket's name.
            id_type: The type of its files' ids: :class:`~bsonic.ObjectId` (the default), ``str``,
                ``int``, ``uuid.UUID``, or ``object`` for any value BSON stores.
            chunk_size: The size of the chunks of the files it uploads, in bytes (255 KiB by
                default, as the drivers').
            read_preference: Which members serve its reads (default: the database's).
            read_concern: The read concern level of its reads (default: the database's).
            write_concern: How its writes are acknowledged (default: the database's).

        Raises:
            TypeError: An ``id_type`` other than those, or a setting of the wrong type.
            ValueError: An invalid name, chunk size or setting.
        """
        return GridFSBucket(
            self,
            name,
            id_type=id_type,
            chunk_size=chunk_size,
            concerns=self._concerns.replaced(read_preference, read_concern, write_concern),
        )

    async def command(self, command: Mapping[str, Any], *, session: Session | None = None) -> dict[str, Any]:
        """Runs a database command and returns the server's reply.

        The command document is sent as given: its first key names the command
        (``{"collStats": "users"}``, ``{"dbStats": 1}``). A reply with ``"ok": 0`` raises
        :class:`~bsonic.errors.CommandError`. It runs on the primary, whatever the read preference,
        and the database's read and write concerns do not apply: put ``readConcern`` or
        ``writeConcern`` in the command document.

        Args:
            command: The command document, sent as given: none of bsonic's checks apply to it.
                Values from user input go in ``{"$eq": value}`` in its filters and in
                ``{"$literal": value}`` in its expressions, and never in its keys.
            session: Run it in this session (and its transaction, if one is in progress).

        Returns:
            The server's reply.
        """
        client = self._client
        core = client._core_client or await client._core()
        native = await _native(client, session)
        return await client._call(
            "command",
            self,
            lambda stats: core.command(self._name, command, session=native, stats=stats),
            command=command_name(command),
            session=session,
        )

    async def list_collection_names(self) -> list[str]:
        """The names of the database's collections and views."""
        client = self._client
        core = client._core_client or await client._core()
        return await client._call(
            "list_collection_names", self, lambda stats: core.list_collection_names(self._name, stats=stats)
        )

    def watch(
        self,
        pipeline: Sequence[Mapping[str, Any]] = (),
        *,
        full_document: FullDocument | None = None,
        full_document_before_change: FullDocumentBeforeChange | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: Timestamp | None = None,
        batch_size: int | None = None,
        max_await_time: float | timedelta | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> ChangeStream:
        """The changes to every collection of the database, as they happen (nothing is sent yet).

        A :class:`~bsonic.ChangeStream` of the database's collections.
        The stream starts on the server when it is entered, started or first read; change
        streams need a replica set or a sharded cluster (on a standalone server, starting one
        raises :class:`~bsonic.errors.UnsupportedTopologyError`). See
        ``docs/guides/change-streams.md``::

            async with database.watch() as stream:
                async for change in stream:
                    print(change["ns"]["coll"], change["operationType"])

        Args:
            pipeline: Stages after ``$changeStream`` that filter or reshape the events
                (``$match``, ``$project``, ``$addFields``, ...); they must keep ``_id``, the
                resume token. They are sent as given: values from user input go in
                ``{"$eq": value}`` in a ``$match``, and in ``{"$literal": value}`` in the
                expressions of ``$project`` and ``$addFields``.
            full_document: What update events carry as ``fullDocument``: ``"update_lookup"``
                (the document as it is when the event is read), ``"when_available"`` or
                ``"required"`` (the post-image, which the collection must keep:
                ``changeStreamPreAndPostImages``); inserts and replaces carry it anyway.
            full_document_before_change: ``"when_available"`` or ``"required"``: events of
                updates, replaces and deletes carry the document before the change
                (pre-images, which the collection must keep).
            resume_after: Start after the change of this resume token (``stream.resume_token``,
                or a change's ``_id``).
            start_after: As ``resume_after``, and also after an invalidation (to go on after
                a collection was dropped and created again).
            start_at_operation_time: Start at this cluster time (a ``Timestamp``, such as a
                change's ``clusterTime``).
            batch_size: Changes per batch from the server.
            max_await_time: How long the server waits for changes before it answers a batch
                with none (seconds or ``timedelta``; the server's default is 1 s).
            show_expanded_events: Report DDL events too (``create``, ``createIndexes``, ...).
            collation: Language-aware string comparison for the pipeline.
            comment: Shown with the operation in the server's logs and profiler.

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: More than one of ``resume_after``, ``start_after`` and
                ``start_at_operation_time``, an unknown ``full_document``, or a resume token
                without its ``_data`` text or with a key that starts with ``$`` (a token from a
                request: answer 400).
        """
        stages, options = watch_arguments(
            pipeline,
            full_document=full_document,
            full_document_before_change=full_document_before_change,
            resume_after=resume_after,
            start_after=start_after,
            start_at_operation_time=start_at_operation_time,
            batch_size=batch_size,
            max_await_time=max_await_time,
            show_expanded_events=show_expanded_events,
            collation=collation,
            comment=comment,
        )
        return change_stream(self._client, self, stages, options, self._concerns)

    def watch_raw_batches(
        self,
        pipeline: Sequence[Mapping[str, Any]] = (),
        *,
        full_document: FullDocument | None = None,
        full_document_before_change: FullDocumentBeforeChange | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: Timestamp | None = None,
        batch_size: int | None = None,
        max_await_time: float | timedelta | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> RawBatchChangeStream:
        """The changes of :meth:`watch` as the server sent them: batches of BSON change events, not decoded.

        Each batch is a :class:`~bsonic.RawBatch`; the arguments are those of :meth:`watch` (the
        pipeline is sent as given, as there)::

            async with database.watch_raw_batches() as stream:
                async for batch in stream:
                    await archive.write(bytes(batch))
        """
        stages, options = watch_arguments(
            pipeline,
            full_document=full_document,
            full_document_before_change=full_document_before_change,
            resume_after=resume_after,
            start_after=start_after,
            start_at_operation_time=start_at_operation_time,
            batch_size=batch_size,
            max_await_time=max_await_time,
            show_expanded_events=show_expanded_events,
            collation=collation,
            comment=comment,
        )
        return raw_batch_change_stream(self._client, self, stages, options, self._concerns)

    async def drop(self) -> None:
        """Deletes the database and everything in it (nothing happens if it does not exist).

        With the database's write concern.
        """
        core = self._core_view or await self._core()
        await self._client._call("drop_database", self, lambda stats: core.drop_database(self._name, stats=stats))
