"""Internal helpers (not part of the public API)."""

from __future__ import annotations

import asyncio
import math
import weakref
from datetime import timedelta
from typing import TYPE_CHECKING, overload

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["MAX_COUNT", "LoopLocal", "count", "seconds"]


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
