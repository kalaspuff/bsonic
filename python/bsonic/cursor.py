"""Cursors: the documents of a query, fetched in batches as they are read.

:class:`Cursor` reads documents (dicts); :class:`RawBatchCursor` reads the server's batches as they
came, not decoded (:class:`~bsonic.RawBatch`), whose documents are bytes or
:class:`~bsonic.RawDocument` s (read-only mappings that decode a value as it is read).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Self, override

from bsonic._core import RawBatch, RawDocument
from bsonic._utils import FetchLostError, InFlight, count

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from types import TracebackType

    from bsonic._core import CoreCursor
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.session import Session

__all__ = ["Cursor", "RawBatch", "RawBatchCursor", "RawDocument"]

# A read-only mapping, built natively: isinstance(document, Mapping) holds.
Mapping.register(RawDocument)  # pyrefly: ignore[missing-attribute]

type Document = dict[str, Any]
type Start[T] = Callable[[], Awaitable[tuple[T, CoreCursor[T] | None]]]

#: What a cursor says when a batch it fetched is lost.
_LOST = (
    "the cursor lost a batch: the fetch a cancelled read left for the next read was cancelled too (as its event "
    "loop closed, say); run the query again"
)


type _CursorSort = str | Mapping[str, int] | Sequence[str | tuple[str, int]]


def _typed_key(value: object) -> tuple[str, str] | None:
    """A model's sort key or path given to ``sort()``, as a refusal names it, and what to write instead (#626)."""
    from bsonic.expressions import _typed  # here: asked only on the way to a refusal

    return _typed(value, sort=True)


def _sort_keys(key_or_list: _CursorSort, direction: int | None) -> dict[str, int]:
    """The order of ``cursor.sort()``: field names and ``1`` or ``-1``, as PyMongo's cursors take them.

    Stricter than ``find(sort=...)``: a key is a field name (never ``$``-prefixed) and a direction
    ``1`` or ``-1`` (never ``{"$meta": ...}``), so that names and directions from a request are
    never read as operators.
    """
    if isinstance(key_or_list, str):
        pairs: list[tuple[Any, Any]] = [(key_or_list, 1 if direction is None else direction)]
    elif (typed := _typed_key(key_or_list)) is not None:
        raise TypeError(f"sort() takes a field name and a direction (sort('total', -1)), got {typed[0]}: {typed[1]}")
    elif direction is not None:
        raise TypeError("sort(key, direction) takes a direction with a field name; a list or mapping has its own")
    elif isinstance(key_or_list, Mapping):
        pairs = list(key_or_list.items())
    elif isinstance(key_or_list, (bytes, bytearray)) or not isinstance(key_or_list, Sequence):
        raise TypeError(
            "sort() takes a field name and a direction (sort('total', -1)), or (field, direction) pairs, got "
            f"{type(key_or_list).__name__}"
        )
    else:
        pairs = []
        for item in key_or_list:
            pair: Any = item
            if isinstance(pair, str):  # a name alone: ascending, as PyMongo takes it
                pair = (pair, 1)
            elif isinstance(pair, list) and len(pair) == 2:  # (as PyMongo takes it too)
                pair = tuple(pair)
            if (typed := _typed_key(pair)) is not None:
                raise TypeError(
                    f"sort() takes field names, or (field, direction) pairs, got {typed[0]} in a list: {typed[1]}"
                )
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise TypeError(f"sort() takes field names, or (field, direction) pairs, got {item!r}")
            pairs.append(pair)
    keys: dict[str, int] = {}
    for key, way in pairs:
        if not isinstance(key, str) or not key:
            raise TypeError(f"sort() takes field names, got {key!r}")
        if key.startswith("$"):
            raise ValueError(
                f"sort() takes field names, got {key!r}: pass sort= to find() for what MongoDB reads otherwise "
                "($natural)"
            )
        if isinstance(way, bool) or way not in (1, -1):
            raise ValueError(
                f"sort() takes 1 (ascending) or -1 (descending) for {key!r}, got {way!r}: pass sort= to find() for "
                'a text score ({"$meta": "textScore"})'
            )
        keys[key] = int(way)
    if not keys:
        raise ValueError("sort() needs at least one field")
    return keys


class _Options:
    """``sort()``, ``limit()`` and ``skip()`` of the cursors of ``find()``: what the query asks for, before it is sent.

    The cursor's ``_options`` are the arguments of its query (``None``: the cursor of another
    command, an aggregation's), which its ``_start`` sends when the cursor is first read.
    """

    __slots__ = ()

    _options: dict[str, Any] | None
    _closed: bool
    _start: Any
    _lock: asyncio.Lock

    def _started(self) -> bool:
        """Whether the query was sent, or is being sent (a read holds the lock until it answers)."""
        return self._start is None or self._lock.locked()

    def _settable(self, what: str) -> dict[str, Any]:
        options = self._options
        if options is None:
            raise TypeError(
                f"{what}() is for the cursors of find(); this cursor's command is not a find (an aggregation "
                f"takes a ${what} stage in its pipeline)"
            )
        if self._started() or self._closed:
            raise RuntimeError(
                f"{what}() sets what the query asks for, which was sent when the cursor was first read: call it "
                f"before reading, or pass {what}= to find()"
            )
        return options

    def sort(self, key_or_list: _CursorSort, direction: int | None = None) -> Self:
        """The order of the documents, as ``find(sort=...)`` gives it, replacing any order given: before reading.

        As PyMongo's: ``sort("total", -1)``, ``sort("name")`` (ascending), or pairs in order of
        priority (``sort([("total", -1), ("name", 1)])``; a name alone in the list is ascending,
        ``sort(["name", "total"])``). Keys are field names and directions
        ``1`` or ``-1``; ``find(sort=...)`` takes MongoDB's other sort keys (a text score,
        ``$natural``). A name from a request is never read as an operator, but it may name any
        field, and the order of the documents tells their values: take it from an allowlist of
        the fields clients may sort by.

        Raises:
            TypeError: The cursor is not a ``find()``'s, or an argument of the wrong type.
            ValueError: A key that is not a field name, or a direction other than ``1`` and ``-1``.
            RuntimeError: The cursor has been read (the query was sent).
        """
        options = self._settable("sort")
        options["sort"] = _sort_keys(key_or_list, direction)
        return self  # pyright: ignore[reportReturnType]

    def limit(self, limit: int) -> Self:
        """The most documents to return (``0``: no limit), as ``find(limit=...)``: before reading.

        Raises:
            TypeError: The cursor is not a ``find()``'s, or ``limit`` is not an ``int``.
            ValueError: A negative ``limit``.
            RuntimeError: The cursor has been read (the query was sent).
        """
        options = self._settable("limit")
        options["limit"] = count(limit, "limit", minimum=0, maximum=2**63 - 1)
        return self  # pyright: ignore[reportReturnType]

    def skip(self, skip: int) -> Self:
        """Documents to skip first, as ``find(skip=...)``: before reading.

        Raises:
            TypeError: The cursor is not a ``find()``'s, or ``skip`` is not an ``int``.
            ValueError: A negative ``skip``.
            RuntimeError: The cursor has been read (the query was sent).
        """
        options = self._settable("skip")
        options["skip"] = count(skip, "skip", minimum=0, maximum=2**63 - 1)
        return self  # pyright: ignore[reportReturnType]


async def _next_batch[T](
    fetch: InFlight[T], client: Client, target: Collection | None, core: CoreCursor[T], session: Session | None
) -> T:
    """The cursor's next batch: the one a cancelled read left in flight, or one fetched now.

    A read cancelled while its batch comes leaves the fetch running for the next read, and its
    session (which runs one operation at a time) to wait for it.
    """
    if session is not None and session._left is not None and not fetch.pending:
        await session._settle()  # another cursor's batch, left in flight, holds the session
    try:
        return await fetch.run(
            lambda: client._call("get_more", target, lambda stats: core.next_batch(stats=stats), session=session)
        )
    except asyncio.CancelledError:
        if session is not None:
            session._leave(fetch.task)
        raise


class Cursor(_Options):
    """The documents a query finds, fetched from the server in batches as you read them.

    Nothing is sent until the first document is read. Iterate with ``async for``, take them all
    with :meth:`to_list`, or batch by batch with :meth:`batches`. A cursor is read once; run the
    query again for a new one.

    Each batch is decoded in Rust straight into Python objects, in steps that leave the event
    loop free for other tasks. A read that is cancelled (a timeout around it) loses nothing: the
    batch on its way goes to the next read, and the next operation in the cursor's session waits
    for it. A cursor that is not read to its end is closed on the server when it is garbage
    collected, or at once with :meth:`close` or ``async with``::

        async with users.find({"active": True}, sort={"name": 1}) as cursor:
            async for user in cursor:
                if user["name"] > "M":
                    break

    The cursor of :meth:`Collection.find() <bsonic.Collection.find>` takes what the query asks
    for until it is first read, as PyMongo's does: ``users.find({}).sort("age", -1).skip(20).limit(10)``.
    """

    __slots__ = (
        "_buffer",
        "_client",
        "_closed",
        "_core",
        "_fetch",
        "_lock",
        "_options",
        "_session",
        "_start",
        "_target",
    )

    def __init__(
        self,
        client: Client,
        start: Start[list[Document]],
        *,
        target: Collection | None = None,
        session: Session | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        # The arguments of a find() that `start` sends (``sort()``, ``limit()``, ``skip()`` set them).
        self._options = options
        # What each further batch (``get_more``) is recorded against.
        self._target = target
        self._session = session
        self._start: Start[list[Document]] | None = start
        self._core: CoreCursor[list[Document]] | None = None
        self._buffer: deque[Document] = deque()
        self._closed = False
        # Fetches one batch at a time when several tasks read the cursor (each document is still
        # read once).
        self._lock = asyncio.Lock()
        # The batch being fetched: a read cancelled while it comes leaves it to the next read.
        self._fetch: InFlight[list[Document]] = InFlight()

    @override
    def __repr__(self) -> str:
        if self._closed:
            state = "closed"
        elif self._start is not None:
            state = "not started"
        elif self._core is None:
            state = f"exhausted, {len(self._buffer)} buffered"
        else:
            state = f"open, {len(self._buffer)} buffered"
        return f"<bsonic.Cursor {state}>"

    @property
    def alive(self) -> bool:
        """Whether documents may be left: buffered, or still on the server."""
        return not self._closed and (bool(self._buffer) or self._start is not None or self._core is not None)

    async def _fill(self) -> bool:
        """Fetches batches until documents are buffered; ``False`` once there are none left."""
        async with self._lock:
            buffer = self._buffer
            while not buffer:
                if self._closed:
                    return False
                start = self._start
                if start is not None:
                    # Kept until the query answers: when it fails or is cancelled, nothing was
                    # read, and the next read runs it again.
                    documents, first = await start()
                    self._start = None
                    if self._closed:  # closed while the query ran
                        if first is not None:
                            first.close()
                        return False
                    self._core = first
                elif (core := self._core) is not None:
                    try:
                        documents = await _next_batch(self._fetch, self._client, self._target, core, self._session)
                    except FetchLostError:
                        if self._closed:
                            return False
                        raise RuntimeError(_LOST) from None
                    if core.exhausted:
                        self._core = None
                else:
                    return False
                if self._closed:  # closed while the batch was on its way
                    return False
                buffer.extend(documents)
            return True

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Document:
        buffer = self._buffer
        if buffer or await self._fill():
            return buffer.popleft()
        raise StopAsyncIteration

    async def to_list(self, length: int | None = None) -> list[Document]:
        """Reads the documents left, or at most ``length`` of them (the rest stay to be read).

        Args:
            length: The most documents to return (``None``: all).

        Returns:
            The documents, in the order of the query.
        """
        count(length, "length", minimum=0, maximum=2**63 - 1)
        documents: list[Document] = []
        buffer = self._buffer
        while length is None or len(documents) < length:
            if not buffer and not await self._fill():
                break
            if length is None or len(buffer) <= length - len(documents):
                documents.extend(buffer)
                buffer.clear()
            else:
                documents.extend(buffer.popleft() for _ in range(length - len(documents)))
        return documents

    async def batches(self) -> AsyncIterator[list[Document]]:
        """The documents left, a batch at a time, as the server returns them.

        Yields:
            Lists of documents (the first one holds those already fetched, when some are).
        """
        buffer = self._buffer
        while buffer or await self._fill():
            batch = list(buffer)
            buffer.clear()
            yield batch

    async def close(self) -> None:
        """Closes the cursor: the server forgets it, and nothing more is read. Safe to repeat."""
        self._closed = True
        self._start = None
        self._buffer.clear()
        self._fetch.cancel()
        core, self._core = self._core, None
        if core is not None:
            core.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()


class RawBatchCursor(_Options):
    """The batches a query finds as the server sent them: BSON documents, not decoded.

    Each batch is a :class:`~bsonic.RawBatch`. Nothing is sent until the first batch is read.
    Iterate with ``async for``, or take them all with :meth:`to_list`. Each batch reaches Python
    at once, whatever its size; ``bytes(batch)`` is its documents one after another,
    ``batch.decode()`` its documents as dicts::

        async for batch in events.find_raw_batches({"day": {"$eq": day}}):
            archive.write(bytes(batch))

    A cursor that is not read to its end is closed on the server when it is garbage collected,
    or at once with :meth:`close` or ``async with``.
    """

    __slots__ = ("_client", "_closed", "_core", "_fetch", "_lock", "_options", "_session", "_start", "_target")

    def __init__(
        self,
        client: Client,
        start: Start[RawBatch],
        *,
        target: Collection | None = None,
        session: Session | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self._client = client
        self._options = options
        self._target = target
        self._session = session
        self._start: Start[RawBatch] | None = start
        self._core: CoreCursor[RawBatch] | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        self._fetch: InFlight[RawBatch] = InFlight()

    @override
    def __repr__(self) -> str:
        if self._closed:
            state = "closed"
        elif self._start is not None:
            state = "not started"
        elif self._core is None:
            state = "exhausted"
        else:
            state = "open"
        return f"<bsonic.RawBatchCursor {state}>"

    @property
    def alive(self) -> bool:
        """Whether batches may be left on the server."""
        return not self._closed and (self._start is not None or self._core is not None)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> RawBatch:
        async with self._lock:
            while not self._closed:
                start = self._start
                if start is not None:
                    # Kept until the query answers: when it fails or is cancelled, nothing was
                    # read, and the next read runs it again.
                    batch, first = await start()
                    self._start = None
                    if self._closed:  # closed while the query ran
                        if first is not None:
                            first.close()
                        break
                    self._core = first
                elif (core := self._core) is not None:
                    try:
                        batch = await _next_batch(self._fetch, self._client, self._target, core, self._session)
                    except FetchLostError:
                        if self._closed:
                            break
                        raise RuntimeError(_LOST) from None
                    if core.exhausted:
                        self._core = None
                else:
                    break
                if self._closed:  # closed while the batch was on its way
                    break
                if len(batch):
                    return batch
        raise StopAsyncIteration

    async def to_list(self) -> list[RawBatch]:
        """Reads the batches left.

        Returns:
            The batches, in the order of the query (none empty).
        """
        return [batch async for batch in self]

    async def close(self) -> None:
        """Closes the cursor: the server forgets it, and nothing more is read. Safe to repeat."""
        self._closed = True
        self._start = None
        self._fetch.cancel()
        core, self._core = self._core, None
        if core is not None:
            core.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()
