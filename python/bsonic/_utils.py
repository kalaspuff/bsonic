"""Internal helpers (not part of the public API)."""

from __future__ import annotations

import asyncio
import math
import weakref
from datetime import timedelta
from typing import TYPE_CHECKING, Any, overload

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

__all__ = ["MAX_COUNT", "FetchLostError", "InFlight", "LoopLocal", "count", "seconds"]


class LoopLocal[T]:
    """Holds one value per running event loop (for loop-bound asyncio primitives).

    asyncio locks, events and queues bind to the loop that first uses them. Clients may be
    used from several loops (one per test, say), so loop-bound helpers are created per loop.
    """

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._values: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, T] = weakref.WeakKeyDictionary()

    def get(self) -> T:
        """Returns the value for the running loop, creating it on first use."""
        loop = asyncio.get_running_loop()
        try:
            return self._values[loop]
        except KeyError:
            value = self._factory()
            self._values[loop] = value
            return value


@overload
def seconds(value: float | timedelta, name: str, *, allow_zero: bool = False) -> float: ...
@overload
def seconds(value: float | timedelta | None, name: str, *, allow_zero: bool = False) -> float | None: ...
def seconds(value: float | timedelta | None, name: str, *, allow_zero: bool = False) -> float | None:
    """Validates a duration given as seconds or ``timedelta`` and returns float seconds.

    Raises:
        TypeError: The duration is not a number or a ``timedelta``.
        ValueError: The duration is negative (or zero when not allowed), or not finite.
    """
    if value is None:
        return None
    if isinstance(value, timedelta):
        result = value.total_seconds()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
    else:
        raise TypeError(f"{name} must be a number of seconds or a timedelta, got {type(value).__name__}")
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number of seconds, got {value!r}")
    if result < 0 or (result == 0 and not allow_zero):
        bound = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a {bound} number of seconds, got {value!r}")
    return result


#: The largest count the core takes (counts are 32-bit there).
MAX_COUNT = 2**32 - 1


@overload
def count(value: int, name: str, *, minimum: int = 1, maximum: int = MAX_COUNT) -> int: ...
@overload
def count(value: int | None, name: str, *, minimum: int = 1, maximum: int = MAX_COUNT) -> int | None: ...
def count(value: int | None, name: str, *, minimum: int = 1, maximum: int = MAX_COUNT) -> int | None:
    """Validates a count: an ``int`` (not a ``bool`` or a ``float``) from ``minimum`` to ``maximum``.

    Raises:
        TypeError: The value is not an ``int``.
        ValueError: The count is out of range.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be from {minimum} to {maximum}, got {value}")
    return value


class FetchLostError(RuntimeError):
    """The fetch a cancelled read left for the next one was cancelled itself: its answer is lost."""


class InFlight[T]:
    """The fetch of a cursor's or a stream's next batch, which a cancelled read leaves to the next.

    A read awaits the fetch through ``asyncio.shield()``. Cancelling the read (a timeout around
    it) leaves the fetch running, and the next read takes its batch: awaiting the native call
    directly would abort it, and its batch, which the server has moved past, would be lost.
    """

    __slots__ = ("_lost", "_task")

    def __init__(self) -> None:
        self._task: asyncio.Task[T] | None = None
        self._lost = False

    @property
    def pending(self) -> bool:
        """Whether a fetch waits for a read to take its answer."""
        return self._task is not None

    @property
    def task(self) -> asyncio.Task[T] | None:
        """The fetch in flight, if there is one."""
        return self._task

    async def run(self, fetch: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """The answer of the fetch in flight, or of ``fetch()``, started now.

        Raises:
            FetchLostError: The fetch was cancelled (by :meth:`cancel`, or as its event loop
                closed) rather than a read, now or before: what it fetched is lost.
        """
        if self._lost:
            raise FetchLostError("a fetch was cancelled before a read took its answer")
        loop = asyncio.get_running_loop()
        task = self._task
        if task is None:
            task = self._task = loop.create_task(fetch())
            task.add_done_callback(_retrieve)
        elif task.get_loop() is not loop:  # left by a read in an event loop that has stopped
            self._task = None
            if task.done() and not task.cancelled():
                return task.result()
            self._lost = True
            raise FetchLostError("a read in another event loop was cancelled while it fetched")
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise  # this read was cancelled: the fetch goes on, for the next read
            self._task = None
            self._lost = True
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            raise FetchLostError("the fetch was cancelled") from None
        except BaseException:
            self._task = None
            raise
        self._task = None
        return result

    def cancel(self) -> None:
        """Cancels the fetch in flight, if there is one (its answer is not wanted)."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()


def _retrieve(task: asyncio.Task[Any]) -> None:
    """Takes a fetch's exception, so that one no read takes is not reported as never retrieved."""
    if not task.cancelled():
        task.exception()
