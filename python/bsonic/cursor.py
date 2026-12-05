"""Cursors: the documents of a query, fetched in batches as they are read.

:class:`Cursor` reads documents (dicts); :class:`RawBatchCursor` reads the server's batches as they
came, not decoded (:class:`~bsonic.RawBatch`), whose documents are bytes or
:class:`~bsonic.RawDocument` s (read-only mappings that decode a value as it is read).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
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


class Cursor:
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
    """

    __slots__ = ("_buffer", "_client", "_closed", "_core", "_fetch", "_lock", "_session", "_start", "_target")

    def __init__(
        self,
        client: Client,
        start: Start[list[Document]],
        *,
        target: Collection | None = None,
        session: Session | None = None,
    ) -> None:
        self._client = client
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


class RawBatchCursor:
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

    __slots__ = ("_client", "_closed", "_core", "_fetch", "_lock", "_session", "_start", "_target")

    def __init__(
        self,
        client: Client,
        start: Start[RawBatch],
        *,
        target: Collection | None = None,
        session: Session | None = None,
    ) -> None:
        self._client = client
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
