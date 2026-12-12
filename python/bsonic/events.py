"""Events: what bsonic does, for logging and hooks.

The Rust core records its events (slow and retried operations, connection pool, server and
topology changes) in a bounded buffer; the client pulls them and dispatches them on the event
loop, so Rust threads never call into Python. The Python layer adds its own events (every
operation's outcome, the client's lifecycle, transaction retries, hook failures, dropped
events).

Subscribe with :meth:`bsonic.Client.on`::

    @client.on("server.*")
    def topology_changes(event: bsonic.Event) -> None:
        print(event.kind, event.fields)

Events are logged through the standard :mod:`logging` module, one logger per category
(``bsonic.operation``, ``bsonic.server``, ...). Fields carry names, addresses, codes and
durations - never document contents.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["Event", "EventDispatcher", "EventHook", "EventKind", "LoggingConfig"]

_logger = logging.getLogger("bsonic")
# A library's loggers stay quiet until the application configures logging: without this, Python
# would print warnings to stderr through its last-resort handler.
_logger.addHandler(logging.NullHandler())


class EventKind(StrEnum):
    """Every kind of event.

    The first members mirror ``EventKind`` in ``crates/bsonic-core/src/events.rs`` in the same
    order (``scripts/check_consistency.py`` checks it); the members after them are emitted by the
    Python layer.
    """

    OPERATION_SLOW = "operation.slow"
    POOL_CLEARED = "pool.cleared"
    POOL_CHECKOUT_FAILED = "pool.checkout_failed"
    SERVER_CHANGED = "server.changed"
    SERVER_HEARTBEAT_FAILED = "server.heartbeat_failed"
    CHANGE_STREAM_RESUMED = "change_stream.resumed"
    OPERATION_RETRIED = "operation.retried"
    TOPOLOGY_CHANGED = "topology.changed"
    CLIENT_CLOSE_TIMED_OUT = "client.close_timed_out"
    OPERATION_CANCELLED = "operation.cancelled"
    # Emitted by the Python layer:
    CLIENT_CONNECTED = "client.connected"
    CLIENT_CLOSED = "client.closed"
    CLIENT_HOOKS_TIMED_OUT = "client.hooks_timed_out"
    HOOK_FAILED = "hook.failed"
    EVENTS_DROPPED = "events.dropped"
    TRANSACTION_RETRY = "transaction.retry"
    DOCUMENT_SKIPPED = "document.skipped"
    OPERATION_SUCCEEDED = "operation.succeeded"
    OPERATION_FAILED = "operation.failed"
    GRIDFS_FILES_LEFT = "gridfs.files_left"


#: Default level and description of the kinds the Python layer emits (the Rust kinds come from
#: ``bsonic._core.event_kinds()``).
PYTHON_EVENT_KINDS: dict[EventKind, tuple[str, str]] = {
    EventKind.CLIENT_CONNECTED: (
        "info",
        "The client created its connection pool (servers are contacted in the background; operations wait for one).",
    ),
    EventKind.CLIENT_CLOSED: ("info", "The client was closed."),
    EventKind.CLIENT_HOOKS_TIMED_OUT: (
        "warning",
        "close() waited 5 s for async event hooks that were still running (before it closed the connections, or "
        "for those of client.closed after), and went on without them: they go on, and calls they make on the client "
        "raise ShutdownError.",
    ),
    EventKind.HOOK_FAILED: ("error", "An event hook raised an exception (the operation was not affected)."),
    EventKind.EVENTS_DROPPED: ("warning", "Core events were dropped because the event buffer was full."),
    EventKind.TRANSACTION_RETRY: (
        "info",
        "run_transaction() runs a transaction again after MongoDB aborted it, "
        "or sends its commit again after an unknown outcome.",
    ),
    EventKind.DOCUMENT_SKIPPED: (
        "warning",
        'A query left out a document that does not fit its model (on_decode_error="skip"); the event names the '
        "model, the collection and the fields, never the id or the values.",
    ),
    EventKind.OPERATION_SUCCEEDED: (
        "debug",
        "An operation succeeded: the operation, its command, database, collection and model, its duration and "
        "attempts, and the documents and bytes it read and wrote.",
    ),
    EventKind.OPERATION_FAILED: (
        "info",
        "An operation failed: the fields of operation.succeeded, with the exception's class and the server's code "
        "(never its message, which can quote values).",
    ),
    EventKind.GRIDFS_FILES_LEFT: (
        "warning",
        "A delete of documents that own GridFS files (owns_files=) was applied, and deleting their files after it "
        "failed or was cancelled: the files are left behind. Also when the commit of the delete's transaction has an "
        "unknown outcome: the delete may have been applied, and its files were not deleted. The event names the "
        "model, the database, the bucket, how many files and the exception's class, never the ids.",
    ),
}

_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


@dataclass(frozen=True, slots=True)
class Event:
    """Something that happened.

    Attributes:
        kind: What happened.
        message: Human readable summary.
        fields: Structured context (names, addresses, codes, durations; never document contents).
        level: Severity (``"debug"``, ``"info"``, ``"warning"``, ``"error"``).
        timestamp: When the Python layer received the event (seconds since the epoch).
    """

    kind: EventKind
    message: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    level: str = "info"
    timestamp: float = field(default_factory=time.time)

    @property
    def category(self) -> str:
        """The part before the dot (``"server"`` for ``server.changed``)."""
        return self.kind.value.split(".", 1)[0]


#: A function (sync or async) that a client calls with each event it subscribed to (``client.on()``).
type EventHook = Callable[[Event], None] | Callable[[Event], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """How events are logged.

    Each event is logged to the logger ``bsonic.<category>`` at its level, with the event in
    ``record.bsonic`` and (by default) its fields in the message.

    Attributes:
        enabled: Log events at all.
        levels: Level overrides by kind or glob (``{"server.changed": "debug", "pool.*": "info"}``).
            An exact kind wins over globs, and of the globs that match a kind the longest wins
            (``"pool.checkout_*"`` over ``"pool.*"``, which wins over ``"*"``); of globs as long,
            the first in the mapping.
        disabled: Kinds or globs never logged.
        include_fields: Append ``key=value`` fields to the message.
    """

    enabled: bool = True
    levels: Mapping[str, str] = field(default_factory=dict)
    disabled: tuple[str, ...] = ()
    include_fields: bool = True

    def __post_init__(self) -> None:
        for pattern, level in self.levels.items():
            if level not in _LEVELS:
                raise ValueError(f"LoggingConfig.levels[{pattern!r}] must be one of {sorted(_LEVELS)}, got {level!r}")
        # A str is a sequence of one-character patterns, of which "*" matches every kind.
        if isinstance(self.disabled, str):
            raise TypeError(
                f"LoggingConfig.disabled takes a tuple of kinds or globs, got the str {self.disabled!r}: "
                f"write ({self.disabled!r},)"
            )
        for pattern in self.disabled:
            if not isinstance(pattern, str):
                raise TypeError(f"LoggingConfig.disabled holds kinds or globs (str), got {type(pattern).__name__}")

    def level_for(self, kind: EventKind, default: str) -> str | None:
        """The level to log ``kind`` at, or ``None`` when it is not logged."""
        if not self.enabled or any(fnmatch.fnmatchcase(kind.value, pattern) for pattern in self.disabled):
            return None
        levels = self.levels
        exact = levels.get(kind.value)
        if exact is not None:
            return exact
        chosen: str | None = None
        longest = -1
        for pattern, level in levels.items():
            if len(pattern) > longest and fnmatch.fnmatchcase(kind.value, pattern):
                chosen, longest = level, len(pattern)
        return default if chosen is None else chosen


def _default_levels() -> dict[EventKind, str]:
    from bsonic._core import event_kinds

    levels = {EventKind(name): level for name, level, _ in event_kinds()}
    levels.update({kind: level for kind, (level, _) in PYTHON_EVENT_KINDS.items()})
    return levels


class _Route:
    """Where events of one kind go: the matching hooks and the logger (cached per kind)."""

    __slots__ = ("hooks", "level", "logger")

    def __init__(self, hooks: tuple[EventHook, ...], logger: logging.Logger | None, level: int) -> None:
        self.hooks = hooks
        self.logger = logger
        self.level = level


class EventDispatcher:
    """Routes events to logging and hooks. A failing hook never breaks the library.

    Sync hooks run inline; async hooks run as tasks on the event loop (``drain()`` waits for
    those of the current loop).
    """

    def __init__(self, logging_config: LoggingConfig | None = None) -> None:
        self.logging = logging_config if logging_config is not None else LoggingConfig()
        self._hooks: list[tuple[str, EventHook]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._levels = _default_levels()
        self._on_change: Callable[[], None] | None = None
        # Routes by kind for the logging configuration in `_routes_logging` and the current hooks
        # (pattern matching is the costly part; logger levels are still checked on every event).
        self._routes: dict[EventKind, _Route] = {}
        self._routes_logging: LoggingConfig | None = None
        self._routes_levels: dict[str, str] = {}
        # The routes of operation.succeeded and operation.failed, which every operation asks
        # for (`wants_operations`), with what they were built for: the hooks' generation, the
        # logging configuration and its levels.
        self._generation = 0
        self._operation_routes: tuple[int, LoggingConfig, dict[str, str], bool, tuple[tuple[Any, int], ...]] | None = (
            None
        )
        # Routes are built and cleared under this lock, so that a route built from the hooks of
        # before a subscription on another thread is never cached after it.
        self._routes_lock = threading.Lock()

    def on_change(self, callback: Callable[[], None]) -> None:
        """Calls ``callback`` whenever the set of wanted kinds may have changed."""
        self._on_change = callback

    def subscribe(self, pattern: str | EventKind, hook: EventHook) -> Callable[[], None]:
        """Calls ``hook`` for every event whose kind matches ``pattern`` (a kind or a glob).

        Returns:
            A function that removes the subscription.

        Raises:
            ValueError: ``pattern`` matches no event kind (probably a typo).
        """
        text = pattern.value if isinstance(pattern, EventKind) else pattern
        if not any(fnmatch.fnmatchcase(kind.value, text) for kind in EventKind):
            known = ", ".join(kind.value for kind in EventKind)
            raise ValueError(f"event pattern {text!r} matches no event kind; kinds: {known}")
        entry = (text, hook)
        self._hooks.append(entry)
        self._changed()

        def unsubscribe() -> None:
            if entry in self._hooks:
                self._hooks.remove(entry)
                self._changed()

        return unsubscribe

    def _changed(self) -> None:
        with self._routes_lock:
            self._routes.clear()
            self._generation += 1
            self._operation_routes = None
        if self._on_change is not None:
            self._on_change()

    def _route(self, kind: EventKind) -> _Route:
        config = self.logging
        # The configuration is frozen, but its `levels` mapping could still be changed in place.
        if self._routes_logging is config and self._routes_levels == config.levels:
            route = self._routes.get(kind)
            if route is not None:
                return route
        with self._routes_lock:
            if self._routes_logging is not config or self._routes_levels != config.levels:
                self._routes.clear()
                self._routes_logging = config
                self._routes_levels = dict(config.levels)
            route = self._routes.get(kind)
            if route is None:
                hooks = tuple(hook for pattern, hook in self._hooks if fnmatch.fnmatchcase(kind.value, pattern))
                level = config.level_for(kind, self.level(kind))
                logger = None if level is None else logging.getLogger(f"bsonic.{kind.value.split('.', 1)[0]}")
                route = self._routes[kind] = _Route(hooks, logger, _LEVELS[level] if level is not None else 0)
            return route

    def level(self, kind: EventKind) -> str:
        """The default level of ``kind``."""
        return self._levels.get(kind, "info")

    def wants(self, kind: EventKind) -> bool:
        """Whether an event of ``kind`` would be logged or reach a hook (cheap to build otherwise)."""
        route = self._route(kind)
        if route.hooks:
            return True
        logger = route.logger
        return logger is not None and logger.isEnabledFor(route.level)

    def wants_operations(self) -> bool:
        """Whether ``operation.succeeded`` or ``operation.failed`` would be logged or reach a hook.

        Asked before every operation, so its routes are kept at hand (the loggers' levels are
        still checked each time: they can change at any time).
        """
        config = self.logging
        cached = self._operation_routes
        if cached is None or cached[0] != self._generation or cached[1] is not config or cached[2] != config.levels:
            generation = self._generation  # before the routes: a later change makes them stale
            routes = (self._route(EventKind.OPERATION_SUCCEEDED), self._route(EventKind.OPERATION_FAILED))
            # A logger enabled at a level is enabled at every higher one: per logger, the
            # highest level of its routes says whether either would be logged.
            levels: dict[logging.Logger, int] = {}
            for route in routes:
                if route.logger is not None:
                    levels[route.logger] = max(levels.get(route.logger, 0), route.level)
            hooks = any(route.hooks for route in routes)
            cached = (generation, config, dict(config.levels), hooks, tuple(levels.items()))
            self._operation_routes = cached
        if cached[3]:
            return True
        for logger, level in cached[4]:  # noqa: SIM110 - a loop: any() of a generator costs more here
            if logger.isEnabledFor(level):
                return True
        return False

    def wanted(self) -> list[EventKind]:
        """The core kinds somebody listens to (only these are recorded by the core).

        Logging is cheap to filter in Python, so every core kind that logging may want is enabled.
        """
        from bsonic._core import event_kinds

        core = [EventKind(name) for name, _, _ in event_kinds()]
        return [
            kind
            for kind in core
            if self.logging.level_for(kind, self.level(kind)) is not None
            or any(fnmatch.fnmatchcase(kind.value, pattern) for pattern, _ in self._hooks)
        ]

    def emit(self, kind: EventKind, message: str, fields: Mapping[str, Any] | None = None) -> None:
        """Builds and dispatches an event (Python-side kinds)."""
        if not self.wants(kind):
            return
        self.dispatch_event(Event(kind=kind, message=message, fields=dict(fields or {}), level=self.level(kind)))

    def dispatch(self, raw: Iterable[tuple[str, str, Mapping[str, str]]]) -> None:
        """Delivers raw events from the core."""
        for name, message, fields in raw:
            try:
                kind = EventKind(name)
            except ValueError:  # a newer core with kinds this Python layer does not know
                continue
            level = self.level(kind)
            if kind is EventKind.SERVER_CHANGED and fields.get("new") == "Unknown" and level == "info":
                level = "warning"  # a server that stopped answering
            self.dispatch_event(Event(kind=kind, message=message, fields=dict(fields), level=level))

    def dispatch_event(self, event: Event) -> None:
        """Logs ``event`` and calls the hooks that match it."""
        self._log(event)
        for hook in self._route(event.kind).hooks:
            try:
                result = hook(event)
            except Exception as error:  # noqa: BLE001 - a failing hook must never break the library
                self._hook_failed(event, hook, error)
                continue
            if isinstance(result, Awaitable):
                self._schedule(event, hook, result)

    def _schedule(self, event: Event, hook: EventHook, result: Awaitable[None]) -> None:
        async def run() -> None:
            try:
                await result
            except Exception as error:  # noqa: BLE001 - a failing hook must never break the library
                self._hook_failed(event, hook, error)

        try:
            task = asyncio.get_running_loop().create_task(run(), name=f"bsonic-hook-{event.kind.value}")
        except RuntimeError:  # no running loop: run to completion now
            asyncio.run(run())
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _hook_failed(self, event: Event, hook: EventHook, error: Exception) -> None:
        # The event and the log name the exception's class and where it was raised, never its
        # message, which may quote a document or the server's error message (invariant 11).
        name = getattr(hook, "__qualname__", repr(hook))
        if event.kind is EventKind.HOOK_FAILED:  # never recurse
            _logger.error(
                "event hook %s failed while handling hook.failed: %s%s", name, type(error).__name__, _frames(error)
            )
            return
        failure = Event(
            kind=EventKind.HOOK_FAILED,
            message=f"event hook {name} failed for {event.kind.value}: {type(error).__name__}",
            fields={"hook": name, "event": event.kind.value, "error": type(error).__name__},
            level=self.level(EventKind.HOOK_FAILED),
        )
        self._log(failure, details=_frames(error))
        for pattern, other in list(self._hooks):
            if other is not hook and fnmatch.fnmatchcase(failure.kind.value, pattern):
                try:
                    result = other(failure)
                    if isinstance(result, Awaitable):
                        self._schedule(failure, other, result)
                except Exception as other_error:  # noqa: BLE001 - a failing hook must never break the library
                    other_name = getattr(other, "__qualname__", repr(other))
                    _logger.error(  # noqa: TRY400 - the frames without the message, which may quote a document
                        "event hook %s failed for hook.failed: %s%s",
                        other_name,
                        type(other_error).__name__,
                        _frames(other_error),
                    )

    def _log(self, event: Event, details: str = "") -> None:
        if event.level == self.level(event.kind):
            route = self._route(event.kind)
            logger, level = route.logger, route.level
            if logger is None:
                return
        else:
            level_name = self.logging.level_for(event.kind, event.level)
            if level_name is None:
                return
            logger = logging.getLogger(f"bsonic.{event.category}")
            level = _LEVELS[level_name]
        if not logger.isEnabledFor(level):
            return
        message = event.message
        if self.logging.include_fields and event.fields:
            message = f"{message} " + " ".join(f"{key}={value}" for key, value in event.fields.items())
        logger.log(level, "%s%s", message, details, extra={"bsonic": event})

    def pending(self) -> list[asyncio.Task[None]]:
        """Async hooks still running on this event loop, except the calling task.

        Hooks started on another event loop are left out: they can only finish on theirs. The
        calling task is left out so that a hook may wait for the others (``await client.close()``
        in a hook) without waiting for itself.
        """
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        # A copy first: hooks of other event loops add and discard tasks from their threads.
        tasks = list(self._tasks)
        return [task for task in tasks if task is not current and task.get_loop() is loop and not task.done()]

    async def drain(self) -> None:
        """Waits for async hooks that are still running on this event loop (see :meth:`pending`).

        Hooks that the awaited ones start are waited for too. Cancelling ``drain()`` does not
        cancel the hooks.
        """
        while pending := self.pending():
            await asyncio.wait(pending)


def _frames(error: BaseException) -> str:
    """Where ``error`` was raised, as a traceback's lines without the exception's message.

    A hook's exception may quote a document or the server's error message, which logs never carry
    (invariant 11): the class names it (``hook.failed``'s ``error`` field) and the frames say where.
    """
    frames = "".join(traceback.format_tb(error.__traceback__))
    return f"\nTraceback (most recent call last):\n{frames}{type(error).__qualname__}" if frames else ""
