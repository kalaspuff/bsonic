"""The :class:`Client`: the entry point of bsonic."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any, Final, Literal, Self, Unpack, overload, override
from urllib.parse import unquote

from bsonic import _core, hooks
from bsonic._core import CoreClient, MemoryStore, ObjectId
from bsonic._utils import LoopLocal, count, seconds
from bsonic.change_stream import (
    ChangeStream,
    RawBatchChangeStream,
    change_stream,
    raw_batch_change_stream,
    watch_arguments,
)
from bsonic.concerns import (
    ReadConcern,
    ReadPreference,
    ReadPreferenceMode,
    WriteConcern,
    read_concern_argument,
    read_preference_argument,
    write_concern_argument,
)
from bsonic.database import Database
from bsonic.database import _check_name as _check_database_name
from bsonic.events import EventDispatcher, EventHook, EventKind, LoggingConfig
from bsonic.gridfs import DEFAULT_CHUNK_SIZE, _check_bucket_name
from bsonic.hooks import _ClientHooks, check_hook, check_target
from bsonic.middleware import Request, Response
from bsonic.results import MetricsSnapshot, ServerVersion
from bsonic.session import DEFAULT_TRANSACTION_TIMEOUT, Session, TransactionReadConcern
from bsonic.telemetry import (
    _COLLECTORS,
    COMMANDS,
    WRITES,
    Collector,
    Telemetry,
    TelemetryRecorder,
    collect,
    error_description,
    handed_over,
    operation_record,
    record_fields,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
    from datetime import timedelta
    from types import TracebackType

    from bsonic._core import BsonicError, BulkWriteOutcome, BulkWriteSpec, CallStats
    from bsonic.batch import BatchWriter
    from bsonic.change_stream import FullDocument, FullDocumentBeforeChange
    from bsonic.changes import ModelChangeStream, ModelWatchOptions
    from bsonic.collection import Collection
    from bsonic.concerns import Concerns
    from bsonic.gridfs import GridFSBucket
    from bsonic.hooks import ClientHook, HookPoint
    from bsonic.indexes import IndexReport
    from bsonic.middleware import Middleware
    from bsonic.models import _Persistence
    from bsonic.repository import Repository
    from bsonic.results import OperationRecord
    from bsonic.transactions import Transaction
    from bsonic.types import Timestamp

__all__ = ["DEFAULT_URI", "Client", "ClientScope", "Compressor", "current_client", "set_default_client", "use"]

#: The context of a model-level operation that no span traces (``Client._model_span``).
_NO_SPAN: Final = contextlib.nullcontext()

#: The connection string of a client created without one: a server on this machine.
DEFAULT_URI = "mongodb://localhost:27017"

#: Wire compressors this build supports.
type Compressor = Literal["snappy", "zlib"]

#: What ``CoreClient.bulk_write`` answers: an outcome for each write, the write concern error, and
#: the failure that left writes without an answer.
type BulkWriteAnswer = tuple[list[BulkWriteOutcome], BsonicError | None, BsonicError | None]

# Events taken from the core at a time; a call's events are all delivered, in such batches.
_DRAIN_BATCH = 1024
#: How long close() waits for async event hooks that are still running (seconds).
_HOOKS_WAIT = 5.0


class Client:
    """Entry point of bsonic: a pool of connections to a MongoDB deployment.

    Create one per process (after any ``fork()``) and share it: it is safe to use from many
    tasks at once. Nothing is sent on construction: the client connects on first use. Its
    settings are checked at once (:class:`~bsonic.errors.ConfigurationError` says what to
    change).

    Example::

        async with bsonic.Client("mongodb://localhost:27017") as client:
            users = client["app"]["users"]
            await users.insert_one({"email": "ada@example.com", "name": "Ada"})
            ada = await users.find_one({"email": "ada@example.com"})

    The connection string (``mongodb://`` or ``mongodb+srv://``) can say what MongoDB's connection
    string format defines: hosts, TLS, credentials, the replica set, read and write concerns, ...,
    but for the options of features bsonic is built without (``authMechanism=MONGODB-AWS`` and
    ``GSSAPI``, ``MONGODB-OIDC`` in Azure and GCP environments, SOCKS5 proxies,
    ``tlsCertificateKeyFilePassword``, ``zstd`` compression, and ``tlsAllowInvalidHostnames`` and
    ``tlsDisableOCSPEndpointCheck``, which bsonic's TLS has no use for), which raise
    ``ConfigurationError``.
    The keyword arguments override it when given; ``None`` keeps what it says, else the default.

    Args:
        uri: The connection string.
        app_name: The application name the server shows in its logs and ``currentOp`` (at most
            128 bytes of UTF-8).
        username: The user to authenticate as (instead of the connection string's), with the
            connection string's ``authMechanism`` and ``authMechanismProperties``. Not with
            ``authMechanism=MONGODB-X509``, which takes the user from the client certificate and
            raises ``ConfigurationError`` at first use when one is named.
        password: The user's password (never shown by ``repr()`` or in messages).
        auth_source: The database that holds the user's credentials (default: the connection
            string's ``authSource``; else, for a user of the connection string, its database, and
            for ``username``, ``admin``, or ``$external`` with the string's ``authMechanism=PLAIN``
            or ``MONGODB-OIDC``). The ``authSource`` of a ``mongodb+srv://``
            cluster's DNS TXT record applies to a user of the connection string alone.
        connect_timeout: Time limit to establish a connection (seconds or ``timedelta``;
            default 10 s).
        server_selection_timeout: How long an operation waits for a suitable server, such as a
            primary during a failover (default 30 s).
        timeout: Time limit of each operation, waiting for a server included (default: none).
            An operation that runs out raises :class:`~bsonic.errors.OperationTimeoutError`;
            a write may still have been applied. A change stream's read has it beyond the
            server's wait for changes (``max_await_time``).
        max_pool_size: Connections per server, at most (default 100).
        min_pool_size: Connections per server kept open (default 0).
        max_idle_time: How long a connection may stay idle in the pool (default: no limit).
        retry_reads: Retry a read once after a network error or a failover (default ``True``).
        retry_writes: Retry a write once after a network error or a failover, where MongoDB
            makes that safe (replica sets and sharded clusters; default ``True``).
        direct_connection: Connect to the one host given, whatever its role.
        read_preference: Which members serve reads: a :class:`~bsonic.ReadPreference` or a mode's
            name (default ``"primary"``). Databases, collections and calls can set their own.
        read_concern: The read concern level (default: the server's, ``"local"``).
        write_concern: How writes are acknowledged, a :class:`~bsonic.WriteConcern` (default: the
            server's, ``"majority"`` on replica sets).
        compressors: Wire compressors to offer the server, in order of preference.
        slow_operation_threshold: Operations slower than this emit ``operation.slow``
            (default: none do).
        logging: How events are logged (default: every event to ``bsonic.*`` loggers).
        telemetry: OpenTelemetry settings (default: spans and metrics once the application
            configures an OpenTelemetry SDK; ``None`` turns them off). See
            :class:`~bsonic.Telemetry`.
        event_buffer: Core events buffered for hooks and logging before new ones are dropped.
        default_database: The database of models whose class names none, and of
            :meth:`collection` (default: the connection string's, ``mongodb://host/app``).
        collection_prefix: Put before the collection name of every model and of
            :meth:`collection` (``"dev_"``), to keep environments that share a deployment apart.
        collection_names: Physical names of logical collection names (``{"users": "users_v2"}``);
            they take no prefix.
        unsaved_refs: Check that a write that stores an instance (``create()``, ``put()`` and
            ``save()``, of repositories, instances, batches and transactions) leaves no fetched
            reference it holds with unsaved changes (``bsonic.changed(ref.value)`` not empty;
            saving the holder writes it alone): ``"raise"`` refuses the write with a
            :class:`~bsonic.ValidationError` that names the field, ``"warn"`` gives a
            :class:`~bsonic.UnsavedRefWarning` and writes; ``None`` (the default) checks nothing,
            at no cost. ``update()`` is not checked: it writes its actions' values, not the
            instance. An instance that the same batch or :meth:`transaction` stores (creates,
            puts or saves; not a delete or an update of it) counts as saved, whatever the order of
            the writes, and so does the instance being written (a reference to itself). A session's transaction
            (:meth:`start_session`, :meth:`run_transaction`) sends each write as it is made, so
            there the referenced instance is saved first. For moving from an ODM that saved
            references in cascade.
        store: Use this in-memory MongoDB instead of a deployment (see :mod:`bsonic.testing`,
            whose :func:`~bsonic.testing.memory_client` makes one): the connection string and the
            options of connections are not used.
    """

    def __init__(
        self,
        uri: str = DEFAULT_URI,
        *,
        app_name: str | None = None,
        username: str | None = None,
        password: str | None = None,
        auth_source: str | None = None,
        connect_timeout: float | timedelta | None = None,
        server_selection_timeout: float | timedelta | None = None,
        timeout: float | timedelta | None = None,
        max_pool_size: int | None = None,
        min_pool_size: int | None = None,
        max_idle_time: float | timedelta | None = None,
        retry_reads: bool | None = None,
        retry_writes: bool | None = None,
        direct_connection: bool | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
        compressors: Sequence[Compressor] | None = None,
        slow_operation_threshold: float | timedelta | None = None,
        logging: LoggingConfig | None = None,
        telemetry: Telemetry | None = Telemetry(),  # noqa: B008 - a frozen dataclass
        event_buffer: int = 10_000,
        default_database: str | None = None,
        collection_prefix: str = "",
        collection_names: Mapping[str, str] | None = None,
        store: MemoryStore | None = None,
        unsaved_refs: Literal["raise", "warn"] | None = None,
    ) -> None:
        if not isinstance(uri, str):
            raise TypeError(f"uri must be a str, got {type(uri).__name__}")
        if store is not None and not isinstance(store, MemoryStore):
            raise TypeError(f"store must be a bsonic.testing.MemoryStore, got {type(store).__name__}")
        self._store = store
        if unsaved_refs not in (None, "raise", "warn"):
            raise ValueError(f"unsaved_refs must be 'raise', 'warn' or None, got {unsaved_refs!r}")
        self._unsaved_refs: Literal["raise", "warn"] | None = unsaved_refs
        if not isinstance(collection_prefix, str):
            raise TypeError(f"collection_prefix must be a str, got {type(collection_prefix).__name__}")
        names = dict(collection_names or {})
        for logical, physical in names.items():
            if not isinstance(logical, str) or not isinstance(physical, str) or not physical:
                raise TypeError(f"collection_names maps names (str) to names (str), got {logical!r}: {physical!r}")
        self._collection_prefix = collection_prefix
        self._collection_names = names
        self._default_database = (
            _uri_database(uri) if default_database is None else _check_database_name(default_database)
        )
        self._repositories: dict[type, Repository[Any]] = {}
        # The GridFS buckets (database, name) whose indexes the first write checked.
        self._gridfs_ready: set[tuple[str, str]] = set()
        # A mode's name and a level are checked with the other settings (ConfigurationError).
        if isinstance(read_preference, ReadPreference):
            preference: dict[str, Any] | None = dict(read_preference.to_core())
        elif isinstance(read_preference, str):
            preference = {"mode": read_preference, "tags": [], "max_staleness": None}
        elif read_preference is None:
            preference = None
        else:
            raise TypeError(
                "read_preference must be a bsonic.ReadPreference or a mode's name, got "
                f"{type(read_preference).__name__}"
            )
        self._write_concern = write_concern_argument(write_concern)
        if isinstance(compressors, str):
            raise TypeError(f"compressors must be a list of names, such as [{compressors!r}]")
        self._config: dict[str, Any] = {
            "uri": uri,
            "app_name": app_name,
            "username": username,
            "password": password,
            "auth_source": auth_source,
            "connect_timeout": seconds(connect_timeout, "connect_timeout"),
            "server_selection_timeout": seconds(server_selection_timeout, "server_selection_timeout"),
            "timeout": seconds(timeout, "timeout"),
            "max_pool_size": count(max_pool_size, "max_pool_size"),
            "min_pool_size": count(min_pool_size, "min_pool_size", minimum=0),
            "max_idle_time": seconds(max_idle_time, "max_idle_time"),
            "retry_reads": retry_reads,
            "retry_writes": retry_writes,
            "direct_connection": direct_connection,
            "read_preference": preference,
            "read_concern": read_concern,
            "write_concern": None if self._write_concern is None else self._write_concern.to_core(),
            "compressors": list(compressors) if compressors is not None else None,
            "slow_operation_threshold": seconds(slow_operation_threshold, "slow_operation_threshold") or 0.0,
            "event_capacity": count(event_buffer, "event_buffer"),
        }
        _core.validate_config(self._config)
        self._read_preference = read_preference_argument(read_preference)
        self._read_concern = read_concern_argument(read_concern)
        if telemetry is not None and not isinstance(telemetry, Telemetry):
            raise TypeError(f"telemetry must be a bsonic.Telemetry or None, got {type(telemetry).__name__}")
        self.events = EventDispatcher(logging)
        self.events.on_change(self._update_event_filter)
        self.telemetry = telemetry
        self._recorder = TelemetryRecorder(telemetry, uri if store is None else "memory")
        # The middleware as a tuple, replaced (never changed) when one is added or removed: a call
        # runs the chain it started with.
        self._middleware: tuple[Middleware, ...] = ()
        # The client's lifecycle hooks (`hook`), which every repository of the client shares.
        self._hooks = _ClientHooks()
        self._core_client: CoreClient | None = None
        #: The collections (full names) that a delete's rules found to exist: what they reach is not asked again.
        self._rule_collections: set[str] = set()
        self._connect_lock = LoopLocal(asyncio.Lock)
        # Event loops of several threads may use the client at once (on free-threaded Python, in
        # parallel): this lock orders what they change together, and is never held across an await.
        self._lock = threading.Lock()
        self._pump_task: asyncio.Task[None] | None = None
        self._entered = 0
        self._closed = False
        self._closing = False

    @override
    def __repr__(self) -> str:
        if self._store is not None:
            return "<bsonic.Client memory>"
        return f"<bsonic.Client {_core.redact_uri(self._config['uri'])}>"

    @property
    def unsaved_refs(self) -> Literal["raise", "warn"] | None:
        """What a write of an instance does when a fetched reference it holds has unsaved changes (``unsaved_refs``)."""
        return self._unsaved_refs

    @property
    def store(self) -> MemoryStore | None:
        """The in-memory MongoDB the client uses (:mod:`bsonic.testing`); ``None`` for a server."""
        return self._store

    # ---- lifecycle ------------------------------------------------------------------------

    async def connect(self) -> Self:
        """Creates the connection pool now (otherwise the first operation does). Safe to repeat.

        Parses the connection string (and looks up ``mongodb+srv://`` hosts); servers are
        contacted in the background, and operations wait for them up to
        ``server_selection_timeout``. :meth:`ping` checks that a server answers.
        """
        await self._core()
        return self

    async def _core(self) -> CoreClient:
        if self._closed:
            raise _core.ShutdownError("this bsonic client is closed; create a new Client")
        core = self._core_client
        if core is not None:
            return core
        async with self._connect_lock.get():
            if self._closed:
                raise _core.ShutdownError("this bsonic client is closed; create a new Client")
            if self._core_client is None:
                # The kinds hooks and logging want are recorded from the start: the first events
                # of server monitoring come before connect() returns.
                wanted = [kind.value for kind in self.events.wanted()]
                if self._store is not None:
                    created = CoreClient.memory(self._config, self._store, wanted)
                else:
                    created = await CoreClient.connect(self._config, wanted)
                # The loop of another thread may have connected meanwhile (each loop has its own
                # connect lock): the first native client stored is the client's, and the others close.
                with self._lock:
                    stored = self._core_client is None and not self._closed
                    if stored:
                        self._core_client = created
                if not stored:
                    await created.close()
                else:
                    self._update_event_filter()
                    self._recorder.watch_pools(self)
                    self.events.emit(
                        EventKind.CLIENT_CONNECTED,
                        "client created",
                        {
                            "backend": created.backend,
                            "uri": "memory" if self._store is not None else _core.redact_uri(self._config["uri"]),
                        },
                    )
        core = self._core_client
        if core is None:  # closed by another thread while connecting
            raise _core.ShutdownError("this bsonic client is closed; create a new Client")
        return core

    async def _run[T](self, call: Awaitable[T]) -> T:
        """Awaits a native call, then delivers the events it caused (before the call returns)."""
        try:
            return await call
        finally:
            core = self._core_client
            if core is not None:
                self._dispatch_buffered(core)

    async def _call[T](
        self,
        operation: str,
        target: Database | Collection | None,
        perform: Callable[[CallStats | None], Awaitable[T]],
        *,
        command: str | None = None,
        session: Session | None = None,
        writes: int | None = None,
    ) -> T:
        """Runs one operation: ``perform(stats)`` makes the native call, through middleware and telemetry.

        The layers above call the core through this (``_run`` is for calls that are no
        operation). When nothing observes operations (no middleware, collector, OpenTelemetry SDK
        or listener of ``operation.*``), it awaits the call and delivers its events, as ``_run``
        does; otherwise it passes a ``CallStats`` to ``perform``, and records what the call did.

        Args:
            operation: bsonic's name of the operation (a key of ``telemetry.COMMANDS``).
            target: The database or collection it acts on, if any.
            perform: Makes the native call with ``stats=`` the argument (``None`` or a
                ``CallStats``); middleware that runs it again calls it again.
            command: The command's name, for ``command()`` (default: the operation's command).
            session: The session it runs in, if any (its transaction's span is the span's parent).
            writes: The documents of an ``insert_many``: the ``operation.cancelled`` event of a call
                cancelled once its answer came counts what each did.
        """
        recorder = self._recorder
        if not (
            self._middleware
            or _COLLECTORS.get()
            or (not recorder.off and recorder.active())
            or self.events.wants_operations()
        ):
            call = perform(None)
            try:
                return await call
            except asyncio.CancelledError:
                if operation in WRITES:
                    self._handed_over(operation, *_names(target)[:2], call, writes)
                raise
            finally:
                core = self._core_client
                if core is not None:
                    self._dispatch_buffered(core)
        database, collection, model = _names(target)
        request = Request(
            operation=operation,
            command=command or COMMANDS[operation],
            database=database,
            collection=collection,
            model=model,
            session=session,
        )
        chain = self._middleware
        if not chain:
            output, _ = await self._observe(request, perform, writes)
            return output
        response = await self._chain(chain, 0, request, perform, writes)
        return response.output

    async def _chain(
        self,
        chain: tuple[Middleware, ...],
        index: int,
        request: Request,
        perform: Callable[[CallStats | None], Awaitable[Any]],
        writes: int | None,
    ) -> Response:
        if index == len(chain):
            output, record = await self._observe(request, perform, writes)
            return Response(output=output, record=record)

        async def call_next(given: Request) -> Response:
            if given is not request:
                raise ValueError(
                    "middleware must pass call_next() the request it was given: a request names what the "
                    "operation sends, which middleware cannot change (put what middleware share in request.context)"
                )
            return await self._chain(chain, index + 1, request, perform, writes)

        middleware = chain[index]
        response = await middleware(request, call_next)
        if not isinstance(response, Response):
            name = getattr(middleware, "__qualname__", None) or type(middleware).__qualname__
            raise TypeError(
                f"middleware {name} returned {type(response).__name__} for {request.operation}, not a Response: "
                "return the Response that call_next(request) returned (the operation was sent if it called call_next)"
            )
        return response

    async def _observe[T](
        self, request: Request, perform: Callable[[CallStats | None], Awaitable[T]], writes: int | None = None
    ) -> tuple[T, OperationRecord]:
        """Runs the native call with statistics, in a span, and records it."""
        stats = _core.CallStats()
        recorder = self._recorder
        tracer = recorder.recording_tracer()
        span = None
        model = request.model.__name__ if request.model is not None else None
        if tracer is not None and (
            # A change stream asks for changes every second or so: its batches are traced only
            # within a trace the application started, not as a trace each.
            request.operation != "watch_get_more" or recorder.current_span().get_span_context().is_valid
        ):
            span = recorder.start_span(
                tracer,
                request.operation,
                request.command,
                request.database,
                request.collection,
                model,
                parent=_transaction_parent(recorder, request.session),
            )
        started = time.perf_counter()
        call: Awaitable[T] | None = None
        try:
            call = perform(stats)
            output = await call
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError) and request.operation in WRITES:
                self._handed_over(request.operation, request.database, request.collection, call, writes)
            record = operation_record(
                request.operation,
                request.command,
                request.database,
                request.collection,
                model,
                stats,
                time.perf_counter() - started,
                error,
            )
            if span is not None:
                recorder.finish_span(span, record, error)
            self._finished(record, error)
            raise
        record = operation_record(
            request.operation,
            request.command,
            request.database,
            request.collection,
            model,
            stats,
            time.perf_counter() - started,
            None,
        )
        if span is not None:
            recorder.finish_span(span, record, None)
        self._finished(record, None)
        return output, record

    def _handed_over(
        self, operation: str, database: str | None, collection: str | None, call: object, writes: int | None = None
    ) -> None:
        """Reports a write whose task was cancelled once the event loop handed its outcome over.

        The core reports a write cancelled while it runs, and one whose outcome the event loop did not
        hand over yet; it cannot tell of one that the event loop handed over to a task cancelled before it
        resumed, which never takes it (see :func:`~bsonic.telemetry.handed_over`).
        """
        if not self.events.wants(EventKind.OPERATION_CANCELLED):
            return
        event = handed_over(operation, database, collection, call, writes)
        if event is not None:
            self.events.emit(EventKind.OPERATION_CANCELLED, *event)

    def _finished(self, record: OperationRecord, error: BaseException | None) -> None:
        """Records a finished operation: metrics, collectors, its events and ``operation.*``."""
        recorder = self._recorder
        if recorder.recording_metrics():
            recorder.record_metrics(record)
        for collector in _COLLECTORS.get():
            collector.records.append(record)
        core = self._core_client
        if core is not None:
            self._dispatch_buffered(core)
        events = self.events
        target = record.collection or record.database
        what = f"{record.operation} {target}" if target else record.operation
        if error is None:
            if events.wants(EventKind.OPERATION_SUCCEEDED):
                events.emit(
                    EventKind.OPERATION_SUCCEEDED, f"{what} took {record.duration * 1000:.1f} ms", record_fields(record)
                )
        elif events.wants(EventKind.OPERATION_FAILED):
            events.emit(
                EventKind.OPERATION_FAILED,
                error_description(what, error) + f" after {record.duration * 1000:.1f} ms",
                record_fields(record, error),
            )

    def _update_event_filter(self) -> None:
        # Under the lock: hooks subscribed from two threads at once must not leave the kinds of
        # the first one (computed before the second hook) as the last word.
        with self._lock:
            core = self._core_client
            if core is not None:
                core.enable_events([kind.value for kind in self.events.wanted()])

    async def __aenter__(self) -> Self:
        core = await self._core()
        with self._lock:
            self._entered += 1
        if self._pump_task is None:
            self._pump_task = asyncio.get_running_loop().create_task(self._pump(core), name="bsonic-events")
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        with self._lock:
            self._entered -= 1
            last = self._entered <= 0
        if last:
            await self.close()

    async def close(self) -> None:
        """Waits for async hooks, delivers the remaining events and closes the connections.

        Later calls are refused (they raise :class:`~bsonic.errors.ShutdownError`). Calls in
        progress are not interrupted: on a server they finish, and closing waits for the
        connections they hold (on the in-memory MongoDB they raise ``ShutdownError`` as they
        answer). Async hooks of this event loop that are still running may use the client until
        they finish, for up to 5 seconds, and those of ``client.closed`` get up to 5 seconds
        more: the client closes after them, or without them, which the
        ``client.hooks_timed_out`` event (a warning) says. Closing waits for the connections to
        close for up to 5 seconds; whatever is left closes in the background, and the
        ``client.close_timed_out`` event (a warning) says so. Safe to repeat.
        """
        if self._closed or self._closing:
            return
        self._closing = True
        try:
            # Deliver what the core buffered, and wait for the hooks it starts, until none is left.
            given_up = await self._wait_for_hooks(deliver=True)
        finally:
            self._closing = False
        with self._lock:  # see _core(): a client stored after this is closed by its creator
            self._closed = True
        task, self._pump_task = self._pump_task, None
        # The event task runs on the loop that entered the client first. A task of another loop
        # (another thread's, or the parent's in a forked child, where it never runs) cannot be
        # awaited here: it stops by itself, after its next wait, now that the client is closed.
        if task is not None and task.get_loop() is asyncio.get_running_loop():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        core = self._core_client
        if core is not None:
            await core.close()
            self._dispatch_buffered(core)
        self.events.emit(EventKind.CLIENT_CLOSED, "client closed")
        # Those of the last events, with a wait of their own (not again for those given up on).
        await self._wait_for_hooks(deliver=False, given_up=given_up)

    async def _wait_for_hooks(
        self, *, deliver: bool, given_up: frozenset[asyncio.Task[None]] = frozenset()
    ) -> frozenset[asyncio.Task[None]]:
        """Waits up to ``_HOOKS_WAIT`` for the async hooks still running, delivering what the core buffered first.

        Gives up on those left with a ``client.hooks_timed_out`` event (whose own hooks it does not wait for),
        and returns them. Hooks in ``given_up`` are neither waited for nor counted.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HOOKS_WAIT
        while True:
            if deliver and self._core_client is not None:
                self._dispatch_buffered(self._core_client)
            pending = [task for task in self.events.pending() if task not in given_up]
            if not pending:
                return frozenset()
            left = deadline - loop.time()
            if left <= 0:
                self.events.emit(
                    EventKind.CLIENT_HOOKS_TIMED_OUT,
                    f"close() waited {_HOOKS_WAIT:g} s for {len(pending)} async event hook(s) still running, "
                    + ("and closes the client without them" if deliver else "and returns without them"),
                    {"hooks": str(len(pending))},
                )
                return frozenset(pending)
            await asyncio.wait(pending, timeout=left)

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` was called."""
        return self._closed

    @property
    def read_preference(self) -> ReadPreference | None:
        """The client's read preference (``None``: the connection string's, else ``"primary"``)."""
        return self._read_preference

    @property
    def read_concern(self) -> ReadConcern | None:
        """The client's read concern level (``None``: the connection string's, else the server's)."""
        return self._read_concern

    @property
    def write_concern(self) -> WriteConcern | None:
        """The client's write concern (``None``: the connection string's, else the server's)."""
        return self._write_concern

    async def _pump(self, core: CoreClient) -> None:
        # Delivers events while no call is running (server monitoring, pools). Events are only
        # ever taken synchronously here and in _dispatch_buffered, so their order is kept.
        try:
            while not self._closed:
                await core.wait_events(1.0)
                self._dispatch_buffered(core)
        finally:
            self._dispatch_buffered(core)

    def _dispatch_buffered(self, core: CoreClient) -> None:
        while True:
            raw = core.drain_events(_DRAIN_BATCH)
            if raw:
                self.events.dispatch(raw)
            if len(raw) < _DRAIN_BATCH:
                break
        dropped = core.take_dropped_events()
        if dropped:
            self.events.emit(
                EventKind.EVENTS_DROPPED,
                f"{dropped} events were dropped because the buffer was full",
                {"dropped": dropped, "event_buffer": self._config["event_capacity"]},
            )

    # ---- events and metrics ---------------------------------------------------------------

    @overload
    def on(self, pattern: str | EventKind) -> Callable[[EventHook], EventHook]: ...
    @overload
    def on(self, pattern: str | EventKind, hook: EventHook) -> Callable[[], None]: ...
    def on(self, pattern: str | EventKind, hook: EventHook | None = None) -> Any:
        """Calls ``hook`` for events matching ``pattern``.

        ``pattern`` is a kind such as ``"server.changed"`` or a glob such as ``"pool.*"``. Works
        as a decorator; otherwise returns a function that unsubscribes the hook.

        Hooks may be sync or async; a failing hook emits ``hook.failed`` and never breaks a call.
        """
        if hook is None:

            def decorator(function: EventHook) -> EventHook:
                self.events.subscribe(pattern, function)
                return function

            return decorator
        return self.events.subscribe(pattern, hook)

    def use(self, middleware: Middleware) -> Callable[[], None]:
        """Adds middleware around every operation (the first added runs outermost).

        Middleware receives the :class:`~bsonic.Request` and a ``call_next`` that runs the rest of
        the chain and the operation, and returns the :class:`~bsonic.Response`::

            async def timed(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
                response = await call_next(request)
                if response.record.duration > 0.1:
                    audit.warning("slow %s on %s", request.operation, request.collection)
                return response


            client.use(timed)

        An operation runs the middleware registered when it starts: adding or removing one (also
        from inside a middleware, or from another task) applies to operations that start
        afterwards. Middleware that calls ``call_next`` again sends the operation again (a
        ``get_more`` fetches the next batch). Middleware that returns no ``Response`` makes the
        operation raise ``TypeError``, after it was sent if the middleware called ``call_next``.

        Returns:
            A function that removes it.
        """
        if not callable(middleware):
            raise TypeError(f"middleware must be an async function of (request, call_next), got {middleware!r}")
        with self._lock:
            self._middleware = (*self._middleware, middleware)

        def remove() -> None:
            with self._lock:
                chain = list(self._middleware)
                if middleware in chain:
                    chain.remove(middleware)
                    self._middleware = tuple(chain)

        return remove

    @overload
    def hook[M](
        self, point: HookPoint, /, model: type[M], *, name: str | None = None
    ) -> Callable[[ClientHook[M]], ClientHook[M]]: ...
    @overload
    def hook(
        self, point: HookPoint, /, model: None = None, *, name: str | None = None
    ) -> Callable[[ClientHook[Any]], ClientHook[Any]]: ...
    @overload
    def hook[M](
        self, point: HookPoint, /, model: type[M], hook: ClientHook[M], *, name: str | None = None
    ) -> Callable[[], None]: ...
    @overload
    def hook(
        self, point: HookPoint, /, model: None, hook: ClientHook[Any], *, name: str | None = None
    ) -> Callable[[], None]: ...
    def hook(
        self,
        point: HookPoint,
        /,
        model: type | None = None,
        hook: ClientHook[Any] | None = None,
        *,
        name: str | None = None,
    ) -> Any:
        """Registers a lifecycle hook of the client, for the models of ``model`` or every model.

        The points are those of the model decorators: ``before_save``, ``after_save``,
        ``before_update``, ``after_update``, ``before_delete``, ``after_delete`` and ``after_load``.
        The hook is a function of ``(instance, context)``, sync or async (``after_load`` hooks are
        sync), and ``context`` a :class:`~bsonic.HookContext`: the operation, the model, the client
        and the session. It runs where the model's own hooks run, after them: around the writes of
        instances (``create``, ``put``, ``save``, ``update``, ``delete``, batches, transactions),
        and on every instance a read builds or refills (``after_load``). Writes by id or filter run
        none. A ``before_*`` hook that raises aborts the write; an ``after_*`` one raises after it.

        Works as a decorator; given the hook, it returns a function that removes it::

            @client.hook("after_save", User)  # or model=User
            async def audit(user: User, context: bsonic.HookContext) -> None:
                await audit_log.record(context.operation, user.id)


            remove = client.hook("after_delete", None, evict)  # every model
            remove()


            @client.hook("before_save", Auditable)  # every model that inherits the mixin Auditable
            def stamp(instance: Auditable, context: bsonic.HookContext) -> None:
                instance.touched_by = current_user()

        Every repository of the client runs them (``client.model()``, ``session.model()``,
        ``with_options()``, ``bsonic.use(client)``), and no other client does. A write runs the
        hooks registered when it reaches them. ``repo.without_hooks()`` skips them with the model's
        hooks, and ``without_hooks("audit")`` those named so: by the function's ``__name__``, or
        ``name=``.

        Args:
            point: Where the hook runs.
            model: The class whose models it runs for, tested with ``issubclass()``: a model class
                (and its subclasses), or a mixin that models inherit (every model that inherits
                it, also through a polymorphic base's repository that reads them); ``None``:
                every model. Instances that are no model (an embedded document, a projection's
                class) run no client hook.
            hook: The hook (omitted: this works as a decorator).
            name: The name ``without_hooks()`` knows it by (default: the function's ``__name__``).

        Raises:
            ValueError: ``point`` is no hook point.
            TypeError: ``model`` is no class, or one that no model can inherit or ``issubclass()``
                cannot test (a final class that is no model, a protocol that is not
                ``runtime_checkable``), the hook is not callable or cannot be called with
                ``(instance, context)``, or an ``after_load`` hook is async.
        """
        if hook is None:
            check_target(point, model, name)  # a wrong point or class fails where the decorator is written

            def decorator(function: ClientHook[Any]) -> ClientHook[Any]:
                self._hooks.add(check_hook(point, model, function, name))
                return function

            return decorator
        return self._hooks.add(check_hook(point, model, hook, name))

    def _model_span(self, model: type | None, operation: str) -> contextlib.AbstractContextManager[None]:
        """A span around a model-level operation, for the model layer: ``with client._model_span(User, "save"):``.

        An ``INTERNAL`` span named ``User.save`` (attributes ``bsonic.model``,
        ``bsonic.operation``; ``model=None``, for writes of several models: named and
        attributed by the operation alone), current in the block, so that the spans of the
        commands the block sends are its children; it fails with the block's exception (its
        class, never its message). Without tracing it costs one check and a shared no-op context.
        Commands of a repository's collection name their model already (``Collection._model``),
        with or without this span.
        """
        recorder = self._recorder
        if recorder.off:
            return _NO_SPAN
        if model is None:
            span = recorder.start_internal(operation, {"bsonic.operation": operation})
        else:
            name = model.__name__
            span = recorder.start_internal(f"{name}.{operation}", {"bsonic.model": name, "bsonic.operation": operation})
        if span is None:
            return _NO_SPAN
        return self._in_span(span, operation)

    @contextlib.contextmanager
    def _in_span(self, span: Any, operation: str) -> Generator[None]:
        """Makes ``span`` current in the block, fails it with the block's exception, and ends it."""
        recorder = self._recorder
        try:
            with recorder.use(span):
                yield
        except BaseException as error:
            recorder.fail(span, operation, error)
            raise
        finally:
            span.end()

    @contextlib.contextmanager
    def collect(self) -> Generator[Collector]:
        """Collects every operation made in the block (see :func:`bsonic.collect`)."""
        with collect() as collector:
            yield collector

    def metrics(self) -> MetricsSnapshot:
        """Counters kept by the core since the client connected (or :meth:`reset_metrics`)."""
        if self._core_client is None:
            return MetricsSnapshot(operations={}, in_flight=0, latency_buckets_ms=())
        return MetricsSnapshot.from_core(self._core_client.metrics())

    def reset_metrics(self) -> None:
        """Resets the counters of :meth:`metrics`."""
        if self._core_client is not None:
            self._core_client.reset_metrics()

    # ---- databases ------------------------------------------------------------------------

    def database(
        self,
        name: str,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Database:
        """The database ``name`` (it is created when something is written to it).

        Args:
            name: The database's name.
            read_preference: Which members serve its reads (default: the client's).
            read_concern: The read concern level of its reads (default: the client's).
            write_concern: How its writes are acknowledged (default: the client's).

        Raises:
            ValueError: ``name`` is not a valid database name, or a setting is invalid.
        """
        database = Database(self, name)
        if read_preference is None and read_concern is None and write_concern is None:
            return database
        return database.with_options(
            read_preference=read_preference, read_concern=read_concern, write_concern=write_concern
        )

    def __getitem__(self, name: str) -> Database:
        return Database(self, name)

    @property
    def default_database(self) -> str | None:
        """The database of models without ``database=`` and of :meth:`collection`, if there is one.

        It is ``Client(default_database=...)``, else the database of the connection string's path
        (``mongodb://host/app``: ``"app"``).
        """
        return self._default_database

    def collection(self, name: str) -> Collection:
        """The collection of the logical name ``name`` in the default database, with dicts for documents.

        For data without a model (migrations, admin tools): ``collection_prefix`` and
        ``collection_names`` apply, as they do to models' collections.

        Raises:
            ConfigurationError: The connection string names no database (``mongodb://host/app``).
        """
        return self._database_of(None, f"client.collection({name!r})").collection(self._physical_name(name))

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
        """The GridFS bucket of the logical name ``name`` in the default database: files stored in chunks.

        Nothing is sent. Its collections are ``<name>.files`` and ``<name>.chunks``, the bucket's
        name being the collection name of ``name`` (``collection_prefix`` and
        ``collection_names`` apply, as they do to :meth:`collection`). ``database.gridfs(name)``
        is the bucket of another database. See :class:`~bsonic.GridFSBucket`.

        Example::

            avatars = client.gridfs("avatars")
            file_id = await avatars.upload("ada.png", data)

        Args:
            name: The bucket's logical name (``"fs"``, the drivers' default).
            id_type: The type of its files' ids: :class:`~bsonic.ObjectId` (the default), ``str``,
                ``int``, ``uuid.UUID``, or ``object`` for any value BSON stores.
            chunk_size: The size of the chunks of the files it uploads, in bytes (255 KiB by
                default, as the drivers').
            read_preference: Which members serve its reads (default: the client's).
            read_concern: The read concern level of its reads (default: the client's).
            write_concern: How its writes are acknowledged (default: the client's).

        Raises:
            ConfigurationError: The connection string names no database (``mongodb://host/app``).
            TypeError: An ``id_type`` other than those, or a setting of the wrong type.
            ValueError: An invalid name, chunk size or setting.
        """
        database = self._database_of(None, f"client.gridfs({name!r})")
        return database.gridfs(
            self._physical_name(_check_bucket_name(name)),
            id_type=id_type,
            chunk_size=chunk_size,
            read_preference=read_preference,
            read_concern=read_concern,
            write_concern=write_concern,
        )

    def model[M: _Persistence](self, model: type[M], /) -> Repository[M]:
        """The typed operations of a model on this client: a :class:`~bsonic.Repository`.

        ``client.model(User)`` reads, finds and writes ``User`` documents. The client builds it on
        first use, without I/O, and returns the same one afterwards (an instance of the model's
        ``repository=`` class when it declares one: type checkers still see a ``Repository[User]``).
        ``User.get(client, ...)``, ``User.find(client, ...)`` and ``User.create(client, ...)`` go
        through it.

        Example::

            users = client.model(User)
            ada = await users.get(user_id)
            adults = await users.find(User.age >= 18).sort(User.name).all()

        Raises:
            TypeError: ``model`` is not a model class with a collection (an embedded document, an
                abstract model).
            ConfigurationError: The model declares no database, and the connection string names
                none.
        """
        try:
            return self._repositories[model]
        except (KeyError, TypeError):  # not built yet, or not a class (instances are unhashable)
            pass
        from bsonic.repository import _repository_class

        built = _repository_class(model)(self, model)
        with self._lock:
            return self._repositories.setdefault(model, built)

    async def ensure_indexes(
        self, *models: type[_Persistence], modify: bool = False, module: str | Sequence[str] | None = None
    ) -> IndexReport:
        """Creates the indexes that ``models`` declare and their collections lack; it drops nothing.

        Given no models, it takes every model defined so far (:func:`bsonic.declared_models`),
        those of ``module`` (a module's name, or several; submodules included) when that is given.

        Run it as a deployment step rather than when an application starts: building an index
        on a large collection takes time, and every instance of the application would wait.

        Example::

            report = await client.ensure_indexes(User, Order)
            report.created  # the indexes it built

            await client.ensure_indexes(module="myapp.models")  # every model of the module

        From a shell, ``bsonic ensure-indexes myapp.models`` imports the modules and does the same
        (``--plan``: :meth:`plan_indexes`, ``--verify``: :meth:`verify_indexes`).

        It compares indexes by name, keys and options. An index that exists with other keys or
        options raises :class:`~bsonic.errors.IndexConflictError` before anything changes, except
        a TTL and ``hidden``, which ``modify=True`` changes in place (``collMod``). An index with
        the declared keys and options under another name is kept (``report.adopted``), and
        indexes that no model declares are left alone (``report.undeclared``). A collection has
        one text index: a declared one that differs from the collection's, under its name or
        another, raises ``IndexConflictError`` too, and the old one is dropped first. The classes
        of a polymorphic model share a collection: any of them stands for all.

        The collections of models declared with ``change_stream_images=True`` are made to keep
        pre- and post-images for change streams (``changeStreamPreAndPostImages``), first
        created if they do not exist (``report.change_stream_images``).

        Views (``view_on=``) and time series collections (``timeseries=``) are created before any
        index (``report.created_collections``). What exists under a model's name is of the kind it
        declares, or :class:`~bsonic.errors.CollectionMismatchError` is raised before anything
        changes: a plain collection where a view or a time series collection is declared, and a
        view or a time series collection where a model declares a plain one.

        Raises:
            IndexConflictError: An index exists with other keys or options than declared.
            CollectionMismatchError: A collection of another kind than declared exists under a
                model's name, or a view or time series collection differs from its declaration.
            TypeError: A model declares an index that MongoDB would refuse.
        """
        from bsonic.indexes import ensure_indexes

        return await ensure_indexes(self, models, modify=modify, module=module)

    async def plan_indexes(self, *models: type[_Persistence], module: str | Sequence[str] | None = None) -> IndexReport:
        """What :meth:`ensure_indexes` would do, without changing anything.

        Given no models, it takes every model defined so far, as :meth:`ensure_indexes` does.

        Indexes whose TTL or ``hidden`` differ are listed in ``modified`` (``modify=True`` changes
        them), and collections that would be made to keep change stream images in
        ``change_stream_images``.

        Raises:
            IndexConflictError: An index exists with other keys or options than declared.
            CollectionMismatchError: A collection of another kind than declared exists under a
                model's name, or a time series collection differs in what MongoDB cannot change.
        """
        from bsonic.indexes import plan_indexes

        return await plan_indexes(self, models, module=module)

    async def verify_indexes(
        self, *models: type[_Persistence], module: str | Sequence[str] | None = None, strict: bool = False
    ) -> IndexReport:
        """Checks that the indexes ``models`` declare exist, as a start-up or readiness check; it changes nothing.

        It does what :meth:`plan_indexes` does (given no models, every model defined so far, or
        those of ``module``) and returns its report, but raises :class:`~bsonic.errors.MissingIndexError`
        naming each model and index that is missing: always for unique and TTL indexes (an
        unbuilt ``unique=True`` is silently not enforced, and an unbuilt TTL never expires
        anything), and for every other declared index with ``strict=True``. An index that exists
        under another name with the declared keys and options counts as present; a TTL that
        differs from the declared one counts as missing (and, with ``strict=True``, so does a
        ``hidden`` that differs).

        Nothing creates indexes as a side effect (:meth:`ensure_indexes` is a deployment step):
        this is the assertion that the step ran, against this database.

        Example::

            await client.verify_indexes(module="myapp.models")  # at start-up: raises when the step was forgotten

        With no model to check, or a module of ``module=`` that defines none (not imported yet, or
        misspelled: also one among several), it raises instead of passing, since a check that found
        nothing proves nothing.

        Raises:
            ConfigurationError: There are no models to check.
            MissingIndexError: A unique or TTL index (``strict=True``: any index) does not exist.
            IndexConflictError: An index exists with other keys or options than declared.
            CollectionMismatchError: A collection of another kind than declared exists under a
                model's name, or a declared view or time series collection is missing or differs.
        """
        from bsonic.indexes import verify_indexes

        return await verify_indexes(self, models, module=module, strict=strict)

    async def shard_collection(self, model: type[_Persistence]) -> None:
        """Shards the collection of ``model`` on its :class:`~bsonic.ShardKey`, on a sharded cluster.

        For development and test clusters: in production, sharding a collection is an operator's
        step. An empty collection gets the index the shard key needs; otherwise run
        :meth:`ensure_indexes` first.

        Raises:
            TypeError: The model declares no shard key.
            CommandError: The deployment is not a sharded cluster, or refused the key.
        """
        from bsonic.indexes import shard_key_fields, shard_key_of

        key = shard_key_of(model)
        if key is None:
            raise TypeError(f"{model.__name__} declares no shard key (shard_key = bsonic.ShardKey(...))")
        stored = {path: kind for (_, path, _), (_, kind) in zip(shard_key_fields(model), key.keys, strict=True)}
        collection = self.model(model).collection
        await self.database("admin").command({"shardCollection": collection.full_name, "key": stored})

    def _physical_name(self, logical: str) -> str:
        """The collection name of a logical one (``collection_names``, else ``collection_prefix``)."""
        physical = self._collection_names.get(logical)
        return physical if physical is not None else f"{self._collection_prefix}{logical}"

    def _database_of(self, name: str | None, what: str) -> Database:
        name = name or self._default_database
        if name is None:
            raise _core.ConfigurationError(
                f"{what} has no database: name one in the connection string (mongodb://host/app), with "
                'Client(default_database="app"), or on the model (database="app")'
            )
        return Database(self, name)

    async def ping(self) -> None:
        """Checks that a server answers (waits up to ``server_selection_timeout`` for one)."""
        core = self._core_client or await self._core()
        await self._call("ping", None, lambda stats: core.ping(stats=stats))

    async def server_version(self) -> ServerVersion:
        """The version of the deployment's servers (bsonic supports MongoDB 7.0 and later).

        It is the version of the primary (or, during an election, of another member), or of the
        ``mongos`` of a sharded cluster. The first call asks the server (``buildInfo``); later
        calls answer without a request, so a client created before an upgrade reports the version
        it found until it is created again. A call that fails is not remembered: the next one
        asks again.

        Example::

            if await client.server_version() >= (8, 0):
                ...  # the bulkWrite command exists
        """
        core = self._core_client or await self._core()
        major, minor, patch = await self._call("server_version", None, lambda stats: core.server_version(stats=stats))
        return ServerVersion(major, minor, patch)

    # ---- batches -------------------------------------------------------------------------

    def batch_writer(self, *, ordered: bool = False, write_concern: WriteConcern | None = None) -> BatchWriter:
        """Collects writes of instances, of any models, and sends them together (``async with``).

        The writes are sent when the block ends (or by ``await batch.flush()``): on MongoDB 8.0
        and later as one ``bulkWrite`` command, which reports each write's outcome; before 8.0,
        the inserts into each collection as one request and every other write as one of its own.
        The writes to each database are an operation of their own, which middleware sees. See
        :class:`~bsonic.BatchWriter`::

            async with client.batch_writer() as batch:
                batch.create(order)
                batch.update(account, Account.balance.decrement(amount))
                batch.delete(cart)

        Args:
            ordered: Apply the writes in order, and stop at the first that fails (by default
                MongoDB may apply them in any order, and goes on after a failed write).
            write_concern: How the writes are acknowledged (default: the client's). The writes of
                a batch span collections, so the write concerns of databases and collections do
                not apply.

        Raises:
            TypeError: An argument of the wrong type.
        """
        from bsonic.batch import BatchWriter

        return BatchWriter(self, ordered=ordered, write_concern=write_concern)

    async def _bulk_write(
        self,
        writes: Sequence[BulkWriteSpec],
        *,
        ordered: bool,
        concerns: Concerns,
        target: Database | Collection,
        session: Session | None = None,
        answered: Callable[[BulkWriteAnswer], object] | None = None,
    ) -> BulkWriteAnswer:
        """Writes on collections, an outcome each, in ``session`` (and its transaction) if given.

        ``target`` is what middleware and spans see the writes act on: their collection, or the
        database of their collections (a call writes to one database, so that guards of the
        database see every write). ``answered`` gets the core's answer as it comes, before
        middleware does: middleware that raises after ``call_next`` returned raises once the
        writes were applied, and batches settle them from that answer.

        See ``CoreClient.bulk_write``: it raises only when nothing was sent.
        """
        from bsonic.collection import _native
        from bsonic.concerns import scoped_core

        core = await scoped_core(self, concerns)
        native = await _native(self, session)

        async def perform(stats: CallStats | None) -> BulkWriteAnswer:
            call = core.bulk_write(writes, ordered=ordered, session=native, stats=stats)
            try:
                answer = await call
            except asyncio.CancelledError:
                self._handed_over("bulk_write", *_names(target)[:2], call)
                raise
            if answered is not None:
                answered(answer)
            return answer

        return await self._call("bulk_write", target, perform, session=session)

    # ---- sessions and transactions -------------------------------------------------------

    def start_session(self, *, causal_consistency: bool | None = None, snapshot: bool = False) -> Session:
        """A session: operations given it (``session=``) see each other's writes, in order.

        Nothing is sent until its first operation. Use it as ``async with``, which ends it (and
        aborts a transaction still in progress); see :class:`~bsonic.Session`::

            async with client.start_session() as session:
                await users.insert_one({"email": "ada@example.com"}, session=session)
                assert await users.find_one({"email": "ada@example.com"}, session=session)

        Args:
            causal_consistency: Whether a read sees the session's earlier writes and reads, in
                order, whichever member serves it (default ``True``, as in MongoDB's drivers;
                ``False`` for a snapshot session). On a standalone server every read does.
            snapshot: A snapshot session: every read sees the data as of one point in time (the
                time of its first read, majority-committed). It reads only: no writes, no
                transactions. Needs a replica set or a sharded cluster.

        Raises:
            ValueError: ``snapshot`` with ``causal_consistency=True``.
        """
        if causal_consistency is not None and not isinstance(causal_consistency, bool):
            raise TypeError(f"causal_consistency must be a bool, got {type(causal_consistency).__name__}")
        if not isinstance(snapshot, bool):
            raise TypeError(f"snapshot must be a bool, got {type(snapshot).__name__}")
        if snapshot and causal_consistency:
            raise ValueError(
                "a snapshot session is not causally consistent: leave causal_consistency out with snapshot"
            )
        if self._closed:
            raise _core.ShutdownError("this bsonic client is closed; create a new Client")
        causal = not snapshot if causal_consistency is None else causal_consistency
        return Session(self, causal_consistency=causal, snapshot=snapshot)

    def transaction(
        self,
        *,
        timeout: float | timedelta = DEFAULT_TRANSACTION_TIMEOUT,
        read_concern: TransactionReadConcern = "snapshot",
        write_concern: WriteConcern | None = None,
        max_commit_time: float | timedelta | None = None,
    ) -> Transaction:
        """Writes of model instances, and checks, applied together when the ``async with`` block ends.

        The block registers writes and sends nothing; they go in one transaction when it ends
        without an exception, and when MongoDB aborts the transaction (a write conflict), bsonic
        sends the same writes again without running the block again. See
        :class:`~bsonic.Transaction`::

            async with client.transaction() as tx:
                tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
                tx.update(target, Account.balance.increment(amount))
                tx.check(fees, Account.status == "active")  # a write: it replaces the version of fees
                tx.create(order)

        Transactions need a replica set or a sharded cluster (a single-node replica set will do
        for development). To read in a transaction and decide what to write, use
        :meth:`run_transaction` with a function of the session.

        Args:
            timeout: How long to retry, in seconds or as a ``timedelta`` (default 120), as
                :meth:`run_transaction` does.
            read_concern: The transaction's read concern (default ``"snapshot"``).
            write_concern: The commit's write concern (default: the client's).
            max_commit_time: The server's time limit for each commit.

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: A read concern a transaction cannot have.
        """
        from bsonic.transactions import Transaction

        return Transaction(
            self,
            timeout=timeout,
            read_concern=read_concern,
            write_concern=write_concern,
            max_commit_time=max_commit_time,
        )

    async def run_transaction[R](
        self,
        function: Callable[[Session], Awaitable[R]],
        /,
        *,
        timeout: float | timedelta = DEFAULT_TRANSACTION_TIMEOUT,
        read_concern: TransactionReadConcern = "snapshot",
        write_concern: WriteConcern | None = None,
        max_commit_time: float | timedelta | None = None,
    ) -> R:
        """Runs ``function`` in a transaction of a new session, and commits it.

        It retries as MongoDB recommends, and the session ends afterwards: this is
        :meth:`Session.run_transaction() <bsonic.Session.run_transaction>` (which says how it
        retries) in a session of its own::

            async def transfer(session: bsonic.Session) -> None:
                await accounts.update_one({"_id": {"$eq": source}}, {"$inc": {"balance": -amount}}, session=session)
                await accounts.update_one({"_id": {"$eq": target}}, {"$inc": {"balance": amount}}, session=session)


            await client.run_transaction(transfer, timeout=30)

        Transactions need a replica set or a sharded cluster (a single-node replica set will do
        for development).

        Raises:
            TransactionConflictError: MongoDB aborted the transaction on every attempt until
                ``timeout`` (nothing was applied).
            WriteOutcomeUnknownError: The commit's outcome is unknown: it may have been applied.
            UnsupportedTopologyError: The client is connected to a standalone server.
        """
        async with self.start_session() as session:
            return await session.run_transaction(
                function,
                timeout=timeout,
                read_concern=read_concern,
                write_concern=write_concern,
                max_commit_time=max_commit_time,
            )

    @overload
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
    ) -> ChangeStream: ...
    @overload
    def watch[A: _Persistence](self, a: type[A], /, **options: Unpack[ModelWatchOptions]) -> ModelChangeStream[A]: ...
    @overload
    def watch[A: _Persistence, B: _Persistence](
        self, a: type[A], b: type[B], /, **options: Unpack[ModelWatchOptions]
    ) -> ModelChangeStream[A | B]: ...
    @overload
    def watch[A: _Persistence, B: _Persistence, C: _Persistence](
        self, a: type[A], b: type[B], c: type[C], /, **options: Unpack[ModelWatchOptions]
    ) -> ModelChangeStream[A | B | C]: ...
    @overload
    def watch[A: _Persistence, B: _Persistence, C: _Persistence, D: _Persistence](
        self, a: type[A], b: type[B], c: type[C], d: type[D], /, **options: Unpack[ModelWatchOptions]
    ) -> ModelChangeStream[A | B | C | D]: ...
    @overload
    def watch[A: _Persistence, B: _Persistence, C: _Persistence, D: _Persistence, E: _Persistence](
        self, a: type[A], b: type[B], c: type[C], d: type[D], e: type[E], /, **options: Unpack[ModelWatchOptions]
    ) -> ModelChangeStream[A | B | C | D | E]: ...
    @overload
    def watch[A: _Persistence, B: _Persistence, C: _Persistence, D: _Persistence, E: _Persistence, F: _Persistence](
        self,
        a: type[A],
        b: type[B],
        c: type[C],
        d: type[D],
        e: type[E],
        f: type[F],
        /,
        **options: Unpack[ModelWatchOptions],
    ) -> ModelChangeStream[A | B | C | D | E | F]: ...
    @overload
    def watch[M: _Persistence](
        self, first: type[M], /, *models: type[M], **options: Unpack[ModelWatchOptions]
    ) -> ModelChangeStream[M]: ...
    def watch(self, *args: Any, **options: Any) -> ChangeStream | ModelChangeStream[Any]:
        """The changes to every database of the deployment, or to the documents of models, as they happen.

        Nothing is sent yet: the stream starts on the server when it is entered, started or first
        read. Change streams need a replica set or a sharded cluster (on a standalone server,
        starting one raises :class:`~bsonic.errors.UnsupportedTopologyError`). See
        ``docs/guides/change-streams.md``.

        ``client.watch(Order, Payment)`` watches the documents of models in one
        :class:`~bsonic.ModelChangeStream` of :class:`~bsonic.Change` objects, with the keyword
        arguments of :meth:`Repository.watch() <bsonic.Repository.watch>`; ``change.model`` says
        which model a change is of::

            async with client.watch(Order, Payment, full_document="update_lookup") as stream:
                async for change in stream:
                    if change.model is Order:
                        await ship(change.new)

        ``client.watch()`` and ``client.watch(pipeline)`` watch every database but ``admin``,
        ``local`` and ``config``, as change events (dicts) of a :class:`~bsonic.ChangeStream`::

            async with client.watch() as stream:
                async for change in stream:
                    print(change["ns"], change["operationType"])

        Args:
            *args: The models (``Order, Payment``), or ``pipeline``.
            **options: For models, the keyword arguments of :meth:`Repository.watch()
                <bsonic.Repository.watch>`; else those below.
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
            TypeError: An argument of the wrong type; models whose documents overlap (a model and
                its subclass).
            ValueError: More than one of ``resume_after``, ``start_after`` and
                ``start_at_operation_time``, an unknown ``full_document``, or a resume token
                without its ``_data`` text or with a key that starts with ``$`` (a token from a
                request: answer 400).
            ConfigurationError: For models: what :meth:`Repository.watch()
                <bsonic.Repository.watch>` raises.
        """
        if args and isinstance(args[0], type):
            from bsonic.changes import watch

            return watch(self, [self.model(model) for model in args], **_model_watch_options(options))
        return self._watch_events(*args, **options)

    def _watch_events(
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
        return change_stream(self, None, stages, options)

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

            async with client.watch_raw_batches() as stream:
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
        return raw_batch_change_stream(self, None, stages, options)

    async def list_database_names(self) -> list[str]:
        """The names of the deployment's databases."""
        core = self._core_client or await self._core()
        return await self._call("list_database_names", None, lambda stats: core.list_database_names(stats=stats))

    async def drop_database(self, name: str) -> None:
        """Deletes the database ``name`` and everything in it (nothing happens if it does not exist)."""
        await self.database(name).drop()


# ---- the default client ----------------------------------------------------------------------
#
# Model calls without a client (``User.get(user_id)``) take the innermost ``use()`` scope of the
# current context, else the process-wide default. The process-wide default is the one piece of
# global mutable state bsonic keeps on purpose (ADR 0026): one module-level reference, which
# assignments replace atomically, also on free-threaded Python.

_SCOPED: ContextVar[Client | None] = ContextVar("bsonic_client", default=None)
_default: Client | None = None


class ClientScope:
    """The context manager of :func:`bsonic.use`: model calls without a client use its client.

    Each ``use()`` call returns a scope of its own, to enter once at a time.
    """

    __slots__ = ("_client", "_token")

    def __init__(self, client: Client) -> None:
        self._client = client
        self._token: Token[Client | None] | None = None

    @override
    def __repr__(self) -> str:
        return f"bsonic.use({self._client!r})"

    def __enter__(self) -> Client:
        if self._token is not None:
            raise RuntimeError("this bsonic.use() scope is active already: nest a new one, bsonic.use(client)")
        self._token = _SCOPED.set(self._client)
        return self._client

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        token, self._token = self._token, None
        if token is not None:
            _SCOPED.reset(token)


def use(client: Client) -> ClientScope:
    """A scope in which model calls without a client use ``client``.

    ``with bsonic.use(client):`` sets the client of model calls that pass none
    (``User.get(user_id)``, ``User.find(...)``, ``User.create(...)``, ``User.aggregate()``, the
    methods of instances no repository read or wrote), in the block and in the tasks created
    inside it: asyncio copies the context when it creates a task. Scopes nest (the innermost
    wins), concurrent tasks do not see each other's, and a client passed explicitly always wins.
    A thread started in the block does not see it unless it runs in a copy of the context:
    ``asyncio.to_thread`` copies it, and so does ``threading.Thread`` where
    ``sys.flags.thread_inherit_context`` is set (the default of free-threaded builds of Python
    3.14 and later). Outside every scope, model calls fall back on :func:`set_default_client`.
    Instances read or written in the scope stay bound to ``client`` after it.

    It is a plain ``with``, which works in ``async`` code. It neither opens nor closes the
    client, and takes a client, not a session: pass a session to each call that runs in it.

    Example::

        async with bsonic.Client("mongodb://localhost/app") as client:
            with bsonic.use(client):
                ada = await User.get(user_id)
                await User.create(email="bo@example.com", name="Bo")

    Raises:
        TypeError: ``client`` is not a ``bsonic.Client``.
    """
    if not isinstance(client, Client):
        hint = (
            ": a scope takes a client; pass the session to each call (User.get(session, id))"
            if isinstance(client, Session)
            else ""
        )
        raise TypeError(f"bsonic.use() takes a bsonic.Client, got {type(client).__name__}{hint}")
    return ClientScope(client)


def set_default_client(client: Client | None) -> None:
    """Sets the process-wide client of model calls that pass none, or clears it (``None``).

    The process-wide default applies where no :func:`use` scope is active, from any task, thread
    or event loop. Set it where the application creates its client (a web framework's lifespan,
    whose context does not reach request handlers), and clear it where the application closes
    the client. A client passed explicitly, and a ``use()`` scope, win over it.

    Example::

        client = bsonic.Client("mongodb://localhost/app")
        bsonic.set_default_client(client)
        ada = await User.get(user_id)
        ...
        bsonic.set_default_client(None)
        await client.close()

    Raises:
        TypeError: ``client`` is neither a ``bsonic.Client`` nor ``None``.
    """
    global _default  # the one process-wide default, on purpose (ADR 0026)
    if client is not None and not isinstance(client, Client):
        raise TypeError(f"bsonic.set_default_client() takes a bsonic.Client or None, got {type(client).__name__}")
    _default = client


def current_client() -> Client:
    """The client a model call without one would use: the innermost ``use()`` scope's, else the default.

    For what is not a model call: transactions, sessions, batch writers, change streams and the
    dict-level API take a client of their own.

    Example::

        async with bsonic.current_client().transaction() as tx:
            tx.create(User(email="cy@example.com", name="Cy"))

    Raises:
        RuntimeError: No ``use()`` scope is active and no process-wide default is set.
    """
    client = _SCOPED.get()
    if client is None:
        client = _default
        if client is None:
            raise RuntimeError(
                "bsonic.current_client(): no client is set; set one with `with bsonic.use(client):` "
                "or `bsonic.set_default_client(client)`, or pass the client where it is needed"
            )
    return client


def _current() -> Client | None:
    """The client of model calls without one, or ``None`` when none is set."""
    client = _SCOPED.get()
    return client if client is not None else _default


def _names(target: Database | Collection | None) -> tuple[str | None, str | None, type | None]:
    """The database, the collection and the model an operation on ``target`` acts on."""
    if target is None:
        return None, None, None
    if isinstance(target, Database):
        return target.name, None, None
    return target._database.name, target._name, target._model


def _transaction_parent(recorder: TelemetryRecorder, session: Session | None) -> Any:
    """The span of the transaction an operation runs in, when the operation's span should be its child.

    An operation of a transaction started with ``start_transaction()`` is a child of the
    transaction's span while the application has not started a span of its own since (in
    ``run_transaction()``, the transaction's span is the current one already).
    """
    if session is None:
        return None
    span = session._transaction_span
    if span is None:
        return None
    current = recorder.current_span()
    if current is session._transaction_outer or not current.get_span_context().is_valid:
        return span
    return None


def _uri_database(uri: str) -> str | None:
    """The database of a connection string's path, ``None`` without one.

    The path follows the hosts, which cannot hold a ``/`` (a socket's path is percent-encoded), and
    precedes the options.
    """
    _, separator, rest = uri.partition("://")
    if not separator:
        return None
    start = rest.find("/")
    if start < 0:
        return None
    return unquote(rest[start + 1 :].split("?", 1)[0]) or None


def _model_watch_options(options: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments of ``client.watch(Model, ...)``, with the defaults of ``Repository.watch()``."""
    from bsonic.changes import OPERATIONS

    known = {
        "operations": OPERATIONS,
        "full_document": None,
        "full_document_before_change": None,
        "resume_after": None,
        "start_after": None,
        "start_at": None,
        "raw_pipeline": (),
        "batch_size": None,
        "max_await_time": None,
        "comment": None,
    }
    for name in options:
        if name not in known:
            raise TypeError(f"watch() of models got an unexpected keyword argument {name!r}")
    return {**known, **options}


# typing.get_type_hints(HookContext) evaluates `Client` in bsonic.hooks, which cannot import it: this
# module imports that one before Client exists (#533).
hooks.__dict__["Client"] = Client
