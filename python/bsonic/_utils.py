"""Internal helpers (not part of the public API)."""

from __future__ import annotations

import asyncio
import functools
import inspect
import math
import sys
import types
import warnings
import weakref
from datetime import timedelta
from typing import TYPE_CHECKING, Any, overload

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

__all__ = [
    "MAX_COUNT",
    "FetchLostError",
    "InFlight",
    "LoopLocal",
    "count",
    "deprecated",
    "deprecated_backport",
    "seconds",
]


def deprecated_backport(
    message: str, /, *, category: type[Warning] = DeprecationWarning, stacklevel: int = 1
) -> Callable[[Any], Any]:
    """``warnings.deprecated`` (PEP 702, Python 3.13) for Python 3.12: classes and functions.

    A decorated function (``async def`` ones stay coroutine functions) warns with ``message`` on
    every call, and a class when it is instantiated or subclassed, pointing at the caller.
    """

    def decorator(target: Any) -> Any:
        if isinstance(target, type):
            original_new = target.__new__

            @functools.wraps(original_new)
            def new(cls: type, /, *args: Any, **kwargs: Any) -> Any:
                if cls is target:
                    warnings.warn(message, category, stacklevel=stacklevel + 1)
                if original_new is not object.__new__:
                    return original_new(cls, *args, **kwargs)
                if cls.__init__ is object.__init__ and (args or kwargs):
                    raise TypeError(f"{cls.__name__}() takes no arguments")
                return original_new(cls)

            original_init_subclass = target.__init_subclass__
            # A hook the class defines is bound to it: its function takes the new subclass.
            hook = original_init_subclass.__func__ if isinstance(original_init_subclass, types.MethodType) else None

            @classmethod  # type: ignore[misc]
            @functools.wraps(original_init_subclass)
            def init_subclass(cls: type, *args: Any, **kwargs: Any) -> Any:
                warnings.warn(message, category, stacklevel=stacklevel + 1)
                if hook is not None:
                    return hook(cls, *args, **kwargs)
                return original_init_subclass(*args, **kwargs)

            target.__new__ = staticmethod(new)  # type: ignore[method-assign]
            target.__init_subclass__ = init_subclass
            target.__deprecated__ = message  # type: ignore[attr-defined]
            return target
        if not callable(target):
            raise TypeError(f"@deprecated takes a class or a function, got {type(target).__name__}")

        @functools.wraps(target)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            warnings.warn(message, category, stacklevel=stacklevel + 1)
            return target(*args, **kwargs)

        if inspect.iscoroutinefunction(target):
            inspect.markcoroutinefunction(wrapper)
        target.__deprecated__ = wrapper.__deprecated__ = message  # type: ignore[attr-defined]
        return wrapper

    return decorator


if TYPE_CHECKING:
    # Type checkers ship typing_extensions, whatever is installed: they flag every use.
    from typing_extensions import deprecated
elif sys.version_info >= (3, 13):
    from warnings import deprecated
else:
    deprecated = deprecated_backport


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


#: The capital letters whose names start with a vowel sound ("an SKU", "an HTTPError").
_VOWEL_LETTERS = frozenset("AEFHILMNORSX")
#: The starts of words read "you-" that look like the prefix un- before a vowel.
_UNI_WORDS = ("unary", "unanim", "unidirection", "unimod", "unimolecular")


def with_article(name: str) -> str:
    """``name`` (of a class or a type) after "a" or "an", for messages: ``a str``, ``an int``, ``an Order``.

    By how the name is read: an acronym letter by letter (``an SKU``, ``a URL``), and a ``u`` that
    sounds "you" (``a User``, ``a Unit``; but ``an Update``) takes "a".
    """
    first = name[:1]
    if name[:2].isalpha() and name[:2].isupper():  # an acronym
        vowel = first in _VOWEL_LETTERS
    elif first.lower() == "u":  # "you" before a consonant and a vowel: User, Unit, Usage; Update, Upload
        lower = name.lower()
        # The prefix un- before a vowel: Unauthorized, Unexpected, Uninitialized, Unimplemented; but
        # not the words that start "you-" all the same (Unary, Unanimous, Unidirectional, Unimodal).
        negated = (
            lower.startswith("un")
            and (lower[2:3] in ("a", "e", "o", "u") or lower[2:4] in ("in", "im", "id"))
            and not lower.startswith(_UNI_WORDS)
        )
        vowel = negated or not (len(name) > 2 and name[1].lower() not in "aeiou" and name[2].lower() in "aeiouy")
    else:
        vowel = first.lower() in "aeio"
    return f"{'an' if vowel else 'a'} {name}"


def described(value: object) -> str:
    """A value as messages name it without quoting it, by its type (``a str``; ``None`` as it is).

    Values may come from requests or documents, and messages end up in logs.
    """
    return "None" if value is None else with_article(type(value).__name__)


def slot_copier[T](cls: type[T]) -> Callable[[T], T]:
    """A function that copies an instance of ``cls`` (or of a subclass): ``cls``'s own slots, bound to the same objects.

    Generated code (``copy.name = self.name`` for each slot) rather than a loop of ``getattr()``
    and ``object.__setattr__()``: the builders of queries and aggregations copy themselves at
    every call, and with 20-odd slots the loop took about 1.9 µs a copy and this 0.35 µs.

    Raises:
        TypeError: ``cls`` sets its attributes through a ``__setattr__`` of its own, or a slot
            is not a plain name.
    """
    if cls.__setattr__ is not object.__setattr__:
        raise TypeError(f"slot_copier({cls.__name__}): the class has a __setattr__ of its own")
    slots = type.__getattribute__(cls, "__dict__")["__slots__"]
    if isinstance(slots, str) or not all(name.isidentifier() and not name.startswith("__") for name in slots):
        raise TypeError(f"slot_copier({cls.__name__}): slots must be plain names, got {slots!r}")
    lines = ["def copy(self):", "    copy = _new(type(self))"]
    lines += [f"    copy.{name} = self.{name}" for name in slots]
    lines.append("    return copy")
    names: dict[str, Any] = {"_new": object.__new__}
    code = compile("\n".join(lines) + "\n", f"<bsonic copy of {cls.__qualname__}>", "exec")
    exec(code, names)  # noqa: S102 - the slot names are checked above
    copy = names["copy"]
    copy.__qualname__ = f"{cls.__qualname__}.<copy>"
    copy.__module__ = cls.__module__
    return copy


class FetchLostError(RuntimeError):
    """The fetch a cancelled read left for the next one was cancelled itself: its answer is lost."""


class InFlight[T]:
    """The fetch of a cursor's or a stream's next batch, which a cancelled read leaves to the next.

    A read waits for the fetch's task (``asyncio.wait()``, which leaves it alone when the read is
    cancelled). Cancelling the read (a timeout around it) leaves the fetch running, and the next
    read takes its batch, or its error: awaiting the native call directly would abort it, and its
    batch, which the server has moved past, would be lost. (``asyncio.shield()`` would also log
    the error of a fetch that fails after its read was cancelled, which the next read raises.)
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
        await asyncio.wait((task,))  # a cancelled read leaves the fetch running, for the next read
        self._task = None
        if task.cancelled():
            self._lost = True
            raise FetchLostError("the fetch was cancelled")
        return task.result()

    def cancel(self) -> None:
        """Cancels the fetch in flight, if there is one (its answer is not wanted)."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()


def _retrieve(task: asyncio.Task[Any]) -> None:
    """Takes a fetch's exception, so that one no read takes is not reported as never retrieved."""
    if not task.cancelled():
        task.exception()
