"""Change streams: the changes to a collection, a database or the deployment, as they happen.

::

    async with orders.watch([{"$match": {"operationType": "insert"}}]) as stream:
        async for change in stream:
            await ship(change["fullDocument"])
            await checkpoints.store(stream.resume_token)  # resume_after= it, after a restart

:class:`ChangeStream` reads change events (dicts); :class:`RawBatchChangeStream` reads the
server's batches as they came, not decoded (:class:`~bsonic.RawBatch`). Change streams need a
replica set or a sharded cluster. See ``docs/guides/change-streams.md``.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Final, Literal, Self, final, override

from bsonic import _core
from bsonic._core import BsonicError, RawBatch
from bsonic._utils import FetchLostError, InFlight, count, seconds
from bsonic.concerns import NONE, Concerns, scoped_core
from bsonic.errors import InvalidResponseError
from bsonic.types import Timestamp

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import timedelta
    from types import TracebackType

    from bsonic._core import CoreChangeStream
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.database import Database

__all__ = ["ChangeStream", "FullDocument", "FullDocumentBeforeChange", "RawBatchChangeStream", "ResumeToken"]

type Document = dict[str, Any]
#: What update events carry as their ``fullDocument``: ``"default"`` (nothing; inserts and
#: replaces carry the document anyway), ``"update_lookup"`` (the document as it is when the event
#: is read), ``"when_available"`` or ``"required"`` (the post-image the update left, which the
#: collection must keep).
type FullDocument = Literal["default", "update_lookup", "when_available", "required"]
#: Whether events of updates, replaces and deletes carry the document before the change as
#: ``fullDocumentBeforeChange`` (pre-images, which the collection must keep): ``"off"``,
#: ``"when_available"`` or ``"required"``.
type FullDocumentBeforeChange = Literal["off", "when_available", "required"]
type Open[T] = Callable[[], Awaitable[CoreChangeStream[T]]]

_FULL_DOCUMENT = ("default", "update_lookup", "when_available", "required")
_FULL_DOCUMENT_BEFORE_CHANGE = ("off", "when_available", "required")


def watch_arguments(
    pipeline: Sequence[Mapping[str, Any]],
    *,
    full_document: FullDocument | None,
    full_document_before_change: FullDocumentBeforeChange | None,
    resume_after: Mapping[str, Any] | None,
    start_after: Mapping[str, Any] | None,
    start_at_operation_time: Timestamp | None,
    batch_size: int | None,
    max_await_time: float | timedelta | None,
    show_expanded_events: bool | None,
    collation: Mapping[str, Any] | None,
    comment: str | None,
) -> tuple[list[Mapping[str, Any]], dict[str, Any]]:
    """The pipeline and options of ``CoreClient.watch``, checked before anything is sent.

    Raises:
        TypeError: An argument of the wrong type.
        ValueError: An unknown ``full_document`` or ``full_document_before_change``, more than
            one start (``resume_after``, ``start_after``, ``start_at_operation_time``), or a
            resume token without its ``_data`` text.
    """
    if isinstance(pipeline, (Mapping, str, bytes)) or not isinstance(pipeline, Iterable):
        raise TypeError(f"pipeline must be a list of stages, got {type(pipeline).__name__}")
    if full_document is not None and full_document not in _FULL_DOCUMENT:
        raise ValueError(f"full_document must be one of {', '.join(map(repr, _FULL_DOCUMENT))}, got {full_document!r}")
    if full_document_before_change is not None and full_document_before_change not in _FULL_DOCUMENT_BEFORE_CHANGE:
        raise ValueError(
            "full_document_before_change must be one of "
            f"{', '.join(map(repr, _FULL_DOCUMENT_BEFORE_CHANGE))}, got {full_document_before_change!r}"
        )
    for name, token in (("resume_after", resume_after), ("start_after", start_after)):
        if token is not None and not isinstance(token, Mapping):
            raise TypeError(f"{name} must be a resume token (a mapping, such as stream.resume_token)")
        if token is not None and not _is_token(token):
            raise ValueError(f"{name}: {_NOT_A_RESUME_POINT}")
    if start_at_operation_time is not None and not isinstance(start_at_operation_time, Timestamp):
        raise TypeError(
            f"start_at_operation_time must be a bsonic.Timestamp, got {type(start_at_operation_time).__name__}"
        )
    starts = [name for name, value in (("resume_after", resume_after), ("start_after", start_after),
              ("start_at_operation_time", start_at_operation_time)) if value is not None]  # fmt: skip
    if len(starts) > 1:
        raise ValueError(f"give at most one of resume_after, start_after and start_at_operation_time, got {starts}")
    if show_expanded_events is not None and not isinstance(show_expanded_events, bool):
        raise TypeError(f"show_expanded_events must be a bool, got {type(show_expanded_events).__name__}")
    if comment is not None and not isinstance(comment, str):
        raise TypeError(f"comment must be a str, got {type(comment).__name__}")
    operation_time = (
        None if start_at_operation_time is None else (start_at_operation_time.time, start_at_operation_time.increment)
    )
    return list(pipeline), {
        "full_document": full_document,
        "full_document_before_change": full_document_before_change,
        "resume_after": None if resume_after is None else dict(resume_after),
        "start_after": None if start_after is None else dict(start_after),
        "start_at_operation_time": operation_time,
        "batch_size": count(batch_size, "batch_size"),
        "max_await_time": seconds(max_await_time, "max_await_time"),
        "show_expanded_events": show_expanded_events,
        "collation": collation,
        "comment": comment,
    }


_NOT_A_RESUME_POINT: Final = (
    "not a resume token: a token is the document of a change's _id or of stream.resume_token, with its "
    "_data text (a token that came in a request is input: answer 400 on this ValueError)"
)


def _is_token(document: Mapping[str, Any]) -> bool:
    """Whether ``document`` has the shape of MongoDB's resume tokens: its text in ``_data``, and no operator."""
    return isinstance(document.get("_data"), str) and all(
        isinstance(key, str) and not key.startswith("$") for key in document
    )


@final
class ResumeToken(Mapping[str, Any]):
    """Where a change stream goes on: pass it to ``resume_after=`` or ``start_after=``.

    It is MongoDB's resume token (the ``_id`` of a change event, or the token of a batch), a BSON
    document such as ``{"_data": "8263..."}``, as a read-only mapping that equals the dict it
    holds. Store it as text, which :meth:`to_text` makes and :meth:`from_text` reads back::

        await checkpoints.store(stream.resume_token.to_text())
        ...
        token = bsonic.ResumeToken.from_text(await checkpoints.load())
        async with orders.watch(resume_after=token) as stream:
            ...

    Args:
        document: The token's document (``change["_id"]``, or a dict that a token was stored as).
    """

    __slots__ = ("_document",)

    _document: dict[str, Any]

    def __init__(self, document: Mapping[str, Any]) -> None:
        if not isinstance(document, Mapping):
            raise TypeError(f"a resume token is a mapping (such as change['_id']), got {type(document).__name__}")
        self._document = dict(document)

    @classmethod
    def _of(cls, document: dict[str, Any]) -> ResumeToken:
        """A token of a document the server sent (kept, not copied)."""
        token = object.__new__(cls)
        token._document = document
        return token

    @classmethod
    def from_text(cls, text: str) -> ResumeToken:
        """The token that :meth:`to_text` wrote.

        Raises:
            ValueError: ``text`` is not the text of a resume token.
        """
        if not isinstance(text, str):
            raise TypeError(f"from_text() takes a str, got {type(text).__name__}")
        try:
            data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
            document = _core.decode(data)
        except (ValueError, BsonicError) as error:
            raise ValueError("not the text of a resume token (ResumeToken.to_text() writes it)") from error
        if not _is_token(document):
            raise ValueError("not the text of a resume token (ResumeToken.to_text() writes it)")
        return cls._of(document)

    def to_text(self) -> str:
        """The token as text (URL-safe base64 of its BSON, without padding), for :meth:`from_text`."""
        return base64.urlsafe_b64encode(_core.encode(self._document)).rstrip(b"=").decode("ascii")

    @override
    def __getitem__(self, key: str) -> Any:
        return self._document[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._document)

    @override
    def __len__(self) -> int:
        return len(self._document)

    @override
    def __eq__(self, other: object) -> bool:
        if isinstance(other, ResumeToken):
            return self._document == other._document
        if isinstance(other, Mapping):
            return self._document == dict(other)
        return NotImplemented

    @override
    def __hash__(self) -> int:
        return hash(self.to_text())

    @override
    def __repr__(self) -> str:
        return f"ResumeToken({self._document!r})"

    def __reduce__(self) -> tuple[Any, ...]:
        return (ResumeToken, (self._document,))


def _token(value: Any) -> ResumeToken | None:
    """The resume token of a document the server sent (``None`` when it is not one)."""
    return ResumeToken._of(value) if isinstance(value, dict) else None


class _Stream[T]:
    """What both kinds of change streams share: opening, batches, the resume token, closing."""

    __slots__ = ("_client", "_closed", "_core", "_in_flight", "_lock", "_open", "_resume_token", "_target")

    def __init__(self, client: Client, open_stream: Open[T], target: Database | Collection | None = None) -> None:
        self._client = client
        # What each batch (``watch_get_more``) is recorded against.
        self._target = target
        self._open: Open[T] | None = open_stream
        self._core: CoreChangeStream[T] | None = None
        self._resume_token: ResumeToken | None = None
        self._closed = False
        # Fetches one batch at a time when several tasks read the stream.
        self._lock = asyncio.Lock()
        # The batch being fetched: a read cancelled while it comes leaves it to the next read.
        self._in_flight: InFlight[tuple[T, Any]] = InFlight()

    def _state(self) -> str:
        if self._closed:
            return "closed"
        if self._open is not None:
            return "not started"
        return "ended" if self._core is None else "open"

    @property
    def resume_token(self) -> ResumeToken | None:
        """The token to resume after the changes read so far (pass it as ``resume_after=``).

        ``None`` before the stream has started. It moves on without changes too (the server's
        token of an empty batch), so storing it after each change, or now and then, never misses
        one.
        """
        return self._resume_token

    async def _start(self) -> CoreChangeStream[T] | None:
        """Opens the stream, if it has not been; ``None`` when it was closed meanwhile."""
        open_stream = self._open
        if open_stream is not None:
            # Kept until the opening answers: when it fails or is cancelled, the next read opens it.
            core = await open_stream()
            self._open = None
            if self._closed:
                core.close()
                return None
            self._core = core
        return self._core

    async def _batch(self) -> tuple[T, ResumeToken | None] | None:
        """The next batch and its token (``None`` once the stream has ended)."""
        if self._closed:
            return None
        core = await self._start()
        if core is None or self._closed:
            return None
        try:
            batch, token = await self._in_flight.run(
                lambda: self._client._call("watch_get_more", self._target, lambda stats: core.next_batch(stats=stats))
            )
        except FetchLostError:
            if self._closed:
                return None
            raise RuntimeError(
                "the change stream lost a batch: the fetch a cancelled read left for the next read was cancelled too "
                "(as its event loop closed, say); open the stream again with resume_after=stream.resume_token, "
                "which has not moved past it"
            ) from None
        finally:
            if core.exhausted:  # ended: an invalidation, or an error it cannot go on after
                self._core = None
        if self._closed:  # closed while the batch was on its way
            return None
        return batch, _token(token)

    async def start(self) -> Self:
        """Opens the stream on the server: changes from now on are reported.

        ``async with`` and the first read open it too; open it first when changes made right
        after must not be missed. Raises what opening it raises
        (:class:`~bsonic.errors.UnsupportedTopologyError` on a standalone server).
        """
        async with self._lock:
            if not self._closed and self._open is not None and await self._start() is not None:
                # The opening's batch (read without I/O) gives the resume token of the start.
                await self._prime()
        return self

    async def _prime(self) -> None:
        """Takes the opening's batch in (under the lock)."""
        raise NotImplementedError

    async def close(self) -> None:
        """Closes the stream: the server forgets it, and nothing more is read. Safe to repeat."""
        self._closed = True
        self._open = None
        self._in_flight.cancel()
        core, self._core = self._core, None
        if core is not None:
            core.close()

    async def __aenter__(self) -> Self:
        return await self.start()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


class _Unreadable:
    """A change event of a stream that bsonic cannot read, until the read that reaches it raises its error."""

    __slots__ = ("error", "token")

    def __init__(self, error: InvalidResponseError, token: ResumeToken | None) -> None:
        self.error = error
        self.token = token


def _event_token(data: bytes) -> ResumeToken | None:
    """The resume token (``_id``) of an event that does not decode as a whole, read from its bytes.

    The server writes ``_id`` first, as a document of a hex string: that is read without the rest of
    the event, whatever is wrong with it. ``None`` when the event does not start with one.
    """
    if data[4:9] != b"\x03_id\x00" or len(data) < 13:
        return None
    size = int.from_bytes(data[9:13], "little")
    try:
        return _token(_core.decode(data[9 : 9 + size]))
    except BsonicError:  # a length that disagrees with the bytes is refused as another kind of error
        return None


def _readable(batch: RawBatch) -> list[Document | _Unreadable]:
    """The events of a batch, decoded; one that cannot be (a string that is not valid UTF-8) is left to its own read.

    The events are decoded together, and one by one only when that fails, so that a valid batch pays
    nothing for it.
    """
    try:
        return list(batch.decode())
    except BsonicError:
        pass
    events: list[Document | _Unreadable] = []
    for data in batch.documents():
        try:
            events.append(_core.decode(data))
        except BsonicError as error:
            token = _event_token(data)
            past = ", and its resume_token is past it" if token is not None else " (its token could not be read)"
            problem = InvalidResponseError(
                f"a change event cannot be read ({error}); the stream goes on after it{past}"
            )
            events.append(_Unreadable(problem, token))
    return events


class ChangeStream(_Stream[RawBatch]):
    """The changes to a collection, a database or the deployment, as change events (dicts).

    Each event is MongoDB's change event: ``operationType`` (``"insert"``, ``"update"``,
    ``"replace"``, ``"delete"``, ``"drop"``, ``"invalidate"``, ...), ``documentKey``,
    ``fullDocument``, ``updateDescription``, ``ns``, ``clusterTime``, and ``_id``, its resume token.

    ``async for`` waits for changes as long as the stream is open; :meth:`try_next` returns
    ``None`` when none came within the server's wait (``max_await_time``). The stream starts on
    the server when it is entered (``async with``), started (:meth:`start`) or first read, and is
    closed by :meth:`close`, at the end of ``async with``, or when garbage collected::

        async with users.watch(full_document="update_lookup") as stream:
            async for change in stream:
                print(change["operationType"], change["documentKey"])

    The stream resumes by itself after a failover or a network error, as MongoDB's drivers do,
    without losing or repeating changes. An invalidation (the collection or database dropped or
    renamed) is the stream's last event; iteration then ends. Other errors end it too: open a new
    one with ``resume_after=stream.resume_token``.

    An event that contains a string that is not valid UTF-8 (a document that another writer's driver
    stored) raises :class:`~bsonic.errors.InvalidResponseError` when the read reaches it, and the
    stream goes on after it: the events around it are read, and ``resume_token`` is past it. A model's
    change stream raises :class:`~bsonic.errors.ChangeDecodeError` for such an event.
    """

    __slots__ = ("_batch_token", "_buffer")

    def __init__(
        self, client: Client, open_stream: Open[RawBatch], target: Database | Collection | None = None
    ) -> None:
        super().__init__(client, open_stream, target)
        self._buffer: deque[Document | _Unreadable] = deque()
        self._batch_token: ResumeToken | None = None

    @override
    def __repr__(self) -> str:
        state = self._state()
        if self._buffer:
            state += f", {len(self._buffer)} buffered"
        return f"<bsonic.ChangeStream {state}>"

    @property
    def alive(self) -> bool:
        """Whether changes may still come: the stream is open (or not started), or some are buffered."""
        return not self._closed and (bool(self._buffer) or self._open is not None or self._core is not None)

    def _take(self) -> Document:
        """The next buffered change; the resume token moves past it (also when it raises: the stream goes on)."""
        buffer = self._buffer
        change = buffer.popleft()
        token = change.token if isinstance(change, _Unreadable) else _token(change.get("_id"))
        if not buffer:
            self._resume_token = self._batch_token
        elif token is not None:
            self._resume_token = token
        if isinstance(change, _Unreadable):
            raise change.error
        return change

    async def _fill(self) -> bool:
        """Fetches one batch; ``False`` once the stream has ended (or was closed)."""
        async with self._lock:
            return bool(self._buffer) or await self._fetch()

    async def _fetch(self) -> bool:
        fetched = await self._batch()
        if fetched is None:
            self._buffer.clear()
            return False
        changes, token = fetched
        if token is not None:
            self._batch_token = token
        if len(changes):
            self._buffer.extend(_readable(changes))
        elif token is not None:
            self._resume_token = token
        return True

    @override
    async def _prime(self) -> None:
        await self._fetch()

    @override
    async def close(self) -> None:
        self._buffer.clear()
        await super().close()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Document:
        while not self._buffer:
            if not await self._fill():
                raise StopAsyncIteration
        return self._take()

    async def try_next(self) -> Document | None:
        """The next change, or ``None`` when none came within the server's wait.

        ``None`` also once the stream has ended (see :attr:`alive`). Reads at most one batch
        from the server, so a loop over it can do other work (store the resume token, check for
        shutdown) while nothing changes.
        """
        if not self._buffer:
            await self._fill()
        return self._take() if self._buffer else None


class RawBatchChangeStream(_Stream[RawBatch]):
    """The changes as the server sent them: batches of BSON change events, not decoded.

    Each batch is a :class:`~bsonic.RawBatch` with at least one event (``async for``);
    :meth:`try_next` also returns ``None`` when none came within the server's wait.
    :attr:`resume_token` is the token after the last batch returned::

        async with orders.watch_raw_batches() as stream:
            async for batch in stream:
                await archive.write(bytes(batch))
                await checkpoints.store(stream.resume_token)
    """

    __slots__ = ("_pending",)

    def __init__(
        self, client: Client, open_stream: Open[RawBatch], target: Database | Collection | None = None
    ) -> None:
        super().__init__(client, open_stream, target)
        # The opening's batch, with its token, until the first read returns it.
        self._pending: tuple[RawBatch, ResumeToken | None] | None = None

    @override
    def __repr__(self) -> str:
        return f"<bsonic.RawBatchChangeStream {self._state()}>"

    @override
    async def _prime(self) -> None:
        fetched = await self._batch()
        if fetched is None:
            return
        batch, token = fetched
        if len(batch):
            self._pending = fetched  # the token moves past it once it is returned
        elif token is not None:
            self._resume_token = token

    @override
    async def close(self) -> None:
        self._pending = None
        await super().close()

    @property
    def alive(self) -> bool:
        """Whether changes may still come: the stream is open (or not started), or a batch is waiting."""
        return not self._closed and (self._pending is not None or self._open is not None or self._core is not None)

    async def _next(self) -> RawBatch | None:
        """The next batch, empty when none came within the server's wait; ``None`` at the end."""
        async with self._lock:
            pending, self._pending = self._pending, None
            if pending is not None and not self._closed:
                batch, token = pending
                if token is not None:
                    self._resume_token = token
                return batch
            return await self._fetch()

    async def _fetch(self) -> RawBatch | None:
        fetched = await self._batch()
        if fetched is None:
            return None
        batch, token = fetched
        if token is not None:
            self._resume_token = token
        return batch

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> RawBatch:
        while True:
            batch = await self._next()
            if batch is None:
                raise StopAsyncIteration
            if len(batch):
                return batch

    async def try_next(self) -> RawBatch | None:
        """The next batch, or ``None`` when no change came within the server's wait.

        ``None`` also once the stream has ended (see :attr:`alive`). Reads at most one batch from
        the server.
        """
        batch = await self._next()
        return batch if batch is not None and len(batch) else None


def _names(target: Database | Collection | None) -> tuple[str | None, str | None]:
    """The database and the collection a change stream watches (``None``: all of them)."""
    if target is None:
        return None, None
    from bsonic.database import Database

    if isinstance(target, Database):
        return target.name, None
    return target._database.name, target._name


def change_stream(
    client: Client,
    target: Database | Collection | None,
    pipeline: list[Mapping[str, Any]],
    options: dict[str, Any],
    concerns: Concerns = NONE,
) -> ChangeStream:
    """A :class:`ChangeStream` of a collection, a database or (``None``) the deployment.

    It reads with the read preference and read concern of ``concerns``, else the client's.
    """
    return ChangeStream(client, raw_opener(client, target, pipeline, options, concerns), target)


def raw_opener(
    client: Client,
    target: Database | Collection | None,
    pipeline: list[Mapping[str, Any]],
    options: dict[str, Any],
    concerns: Concerns = NONE,
) -> Open[RawBatch]:
    """Opens a stream of raw batches of a collection, a database or (``None``) the deployment."""
    database, collection = _names(target)

    async def open_stream() -> CoreChangeStream[RawBatch]:
        core = await scoped_core(client, concerns)
        return await client._call(
            "watch",
            target,
            lambda stats: core.watch(database, collection, pipeline, raw=True, stats=stats, **options),
        )

    return open_stream


def raw_batch_change_stream(
    client: Client,
    target: Database | Collection | None,
    pipeline: list[Mapping[str, Any]],
    options: dict[str, Any],
    concerns: Concerns = NONE,
) -> RawBatchChangeStream:
    """A :class:`RawBatchChangeStream` of a collection, a database or (``None``) the deployment."""
    return RawBatchChangeStream(client, raw_opener(client, target, pipeline, options, concerns), target)
