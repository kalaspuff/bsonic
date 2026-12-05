"""Testing helpers for applications that use bsonic.

:func:`memory_client` returns a :class:`bsonic.Client` of an in-memory MongoDB, which runs in the
process on bsonic's Rust query engine: what bsonic sends (documents, models, unique, partial and
TTL indexes, cursors, sessions and transactions) answered as a MongoDB 7.0 or 8.0 server answers
it, with its error codes and messages, without a server, and fast. What it does not implement
it refuses with :class:`~bsonic.errors.UnsupportedFeatureError`, naming the operator, stage,
option or command: it never answers with a guess.

::

    async def test_signup() -> None:
        async with bsonic.testing.memory_client() as client:
            await client.ensure_indexes(User)
            users = client.model(User)
            await users.create(User(email="ada@example.com", name="Ada"))
            with pytest.raises(bsonic.UniqueConstraintError):
                await users.create(User(email="ada@example.com", name="Bob"))

Make commands fail with :func:`inject_fault` (an error, a closed connection, a lost answer, a
write concern error, latency): the client retries reads, writes and commits after them as it does
against a server. The ``configureFailPoint`` command with MongoDB's ``failCommand`` fail point
works too. :func:`purge_expired` deletes the documents TTL indexes say expired, which MongoDB's
TTL monitor does every 60 seconds. Clients can share a :class:`MemoryStore`, and
``store.reset()`` empties it.

Test suites need no fixtures of their own: the opt-in pytest plugin ``bsonic.testing.pytest``
(``pytest_plugins = ["bsonic.testing.pytest"]``) gives each test a client of its own, in memory or
on a server, with the models' indexes ensured and :func:`bsonic.use` active.

See ``docs/guides/testing.md`` for what the in-memory MongoDB covers and where it differs from a
server.
"""

from __future__ import annotations

import contextlib
from collections.abc import Generator, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from bsonic._core import MemoryStore
from bsonic.client import Client

if TYPE_CHECKING:
    from bsonic.events import Event, EventKind

__all__ = [
    "MemoryStore",
    "capture_events",
    "clear_faults",
    "inject_fault",
    "memory_client",
    "purge_expired",
]

#: Short names of the errors faults make most, with MongoDB's codes.
ERRORS: Mapping[str, int] = {
    "not_primary": 10107,
    "primary_stepped_down": 189,
    "shutdown": 91,
    "interrupted": 11602,
    "network_timeout": 89,
    "host_unreachable": 6,
    "exceeded_time_limit": 262,
    "max_time_expired": 50,
    "write_conflict": 112,
    "duplicate_key": 11000,
    "unauthorized": 13,
    "internal": 1,
}


def memory_client(
    *,
    store: MemoryStore | None = None,
    server_version: str | None = None,
    topology: str | None = None,
    default_database: str = "test",
    **options: Any,
) -> Client:
    """A client of an in-memory MongoDB (a new :class:`MemoryStore` unless ``store`` is given).

    Args:
        store: The deployment to use; clients of the same store see the same data.
        server_version: The MongoDB release a new store follows: ``"8.0"`` (the default) or
            ``"7.0"``.
        topology: The kind of deployment a new store is: ``"replica_set"`` (the default) or
            ``"standalone"``, which has no transactions, snapshot reads or retryable writes.
        default_database: The database of models whose class names none (``"test"``).
        **options: Every other :class:`~bsonic.Client` option (``app_name``, ``timeout``,
            ``retry_writes``, concerns, hooks, telemetry, ...); those of connections are not used.

    Raises:
        ValueError: ``store`` is given with ``server_version`` or ``topology`` (they are the
            store's: give them to :class:`MemoryStore`).
    """
    if store is None:
        store = MemoryStore(server_version=server_version or "8.0", topology=topology or "replica_set")
    elif server_version is not None or topology is not None:
        raise ValueError("server_version and topology are the store's: pass them to MemoryStore(...), not with store=")
    return Client(store=store, default_database=default_database, **options)


def _store(target: Client | MemoryStore) -> MemoryStore:
    if isinstance(target, MemoryStore):
        return target
    store = target.store
    if store is None:
        raise TypeError("this helper needs a client of an in-memory MongoDB (bsonic.testing.memory_client())")
    return store


def _code(error: int | str) -> int:
    if isinstance(error, bool) or not isinstance(error, int | str):
        raise TypeError(f"error must be a code (int) or a name (str), got {type(error).__name__}")
    if isinstance(error, int):
        return error
    code = ERRORS.get(error)
    if code is None:
        code = MemoryStore.code_of(error)
    if code is None:
        known = ", ".join(sorted(ERRORS))
        raise ValueError(f"unknown error {error!r}: give a code (int), MongoDB's name of one, or one of {known}")
    return code


def inject_fault(
    target: Client | MemoryStore,
    *,
    commands: str | Sequence[str] | None = None,
    database: str | None = None,
    collection: str | None = None,
    app_name: str | None = None,
    error: int | str | None = None,
    message: str | None = None,
    labels: Sequence[str] | None = None,
    close_connection: bool = False,
    lose_response: bool = False,
    write_concern_error: int | str | Mapping[str, Any] | None = None,
    latency: float | timedelta | None = None,
    times: int | None = 1,
    skip: int = 0,
) -> None:
    """Makes the next ``times`` matching commands fail, wait, or lose their answer.

    A fault applies to every client of the store. Every attempt is a command: a read or a write
    the client retries meets the fault again while it has times left (``times=2`` makes a
    retryable error stick). Faults apply in the order they were injected.

    Args:
        target: A client of an in-memory MongoDB, or its store.
        commands: The commands (``"insert"``, ``"find"``, ``"getMore"``, ``"update"``,
            ``"delete"``, ``"findAndModify"``, ``"aggregate"``, ``"bulkWrite"`` (a batch, as
            MongoDB 8.0), ``"commitTransaction"``, ...); every command when omitted.
        database: Only commands on this database.
        collection: Only commands on this collection.
        app_name: Only commands of clients with this ``app_name``.
        error: Fail the command, without running it, with this error: a code (``10107``),
            MongoDB's name of one (``"NotWritablePrimary"``), or a short name of :data:`ERRORS`
            (``"not_primary"``).
        message: The error's message (MongoDB's own for ``failCommand`` when omitted).
        labels: The error's labels; when omitted, those MongoDB and the driver give it
            (``RetryableWriteError`` for a retryable write's retryable error,
            ``TransientTransactionError`` in a transaction).
        close_connection: Close the connection before the command runs: nothing is applied,
            and the client retries. When the retry fails too, a read raises
            :class:`~bsonic.errors.NetworkError`, and a write
            :class:`~bsonic.errors.WriteOutcomeUnknownError` caused by it, as against a server:
            nothing tells the client that the write was not applied.
        lose_response: Run the command, then lose its answer as a dropped connection does: a
            retry is answered with the write's outcome, and not applied twice. Without one
            (``retry_writes=False``, a standalone deployment) or when it fails too, the write
            raises :class:`~bsonic.errors.WriteOutcomeUnknownError` although it was applied.
        write_concern_error: Run the write, then report this write concern error: a code
            (``64``), a name, or ``{"code": ..., "codeName": ..., "errmsg": ...}``.
        latency: Wait this long before the command runs (or fails).
        times: How many commands it applies to (``None``: every one until
            :func:`clear_faults`).
        skip: How many matching commands to let through first.

    Raises:
        ValueError: The fault does nothing, or names an unknown error.
    """
    if isinstance(commands, str):
        commands = [commands]
    concern: dict[str, Any] | None
    if write_concern_error is None:
        concern = None
    elif isinstance(write_concern_error, Mapping):
        concern = dict(write_concern_error)
    else:
        concern = {"code": _code(write_concern_error)}
    if isinstance(latency, timedelta):
        latency = latency.total_seconds()
    _store(target).inject_fault(
        commands=list(commands or ()),
        database=database,
        collection=collection,
        app_name=app_name,
        times=times,
        skip=skip,
        error_code=None if error is None else _code(error),
        message=message,
        error_labels=None if labels is None else list(labels),
        close_connection=close_connection,
        lose_response=lose_response,
        write_concern_error=concern,
        latency=latency,
    )


def clear_faults(target: Client | MemoryStore) -> None:
    """Removes the faults injected (and the ``failCommand`` fail point)."""
    _store(target).clear_faults()


def purge_expired(target: Client | MemoryStore, at: datetime | float | None = None) -> int:
    """Deletes the documents that TTL indexes say expired at ``at`` (default: now).

    MongoDB's TTL monitor deletes them every 60 seconds; the in-memory MongoDB deletes them only
    when this is called. A document expires when its indexed field holds a date (in an array,
    the earliest) at least the index's ``expireAfterSeconds`` before ``at``: an aware datetime,
    such as ``datetime.now(UTC) + timedelta(hours=1)``, or seconds since the epoch. Returns how
    many it deleted.

    Raises:
        ValueError: ``at`` is a naive datetime, which does not say which time it is.
    """
    if isinstance(at, datetime):
        if at.utcoffset() is None:
            raise ValueError(
                "at must be an aware datetime (have a time zone), such as datetime.now(UTC): "
                "a naive datetime does not say which time it is"
            )
        moment: float | None = at.timestamp()
    else:
        moment = at
    return _store(target).purge_expired(moment)


@contextlib.contextmanager
def capture_events(client: Client, pattern: str | EventKind = "*") -> Generator[list[Event]]:
    """Collects the events matching ``pattern`` that the client emits inside the block.

    Example::

        with capture_events(client, "operation.*") as events:
            await users.create(user)
        assert [event.kind for event in events] == [...]
    """
    events: list[Event] = []
    unsubscribe = client.on(pattern, events.append)
    try:
        yield events
    finally:
        unsubscribe()
