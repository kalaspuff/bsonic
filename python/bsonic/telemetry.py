"""Telemetry: OpenTelemetry traces and metrics, and on-demand collection.

**OpenTelemetry** (``pip install bsonic[otel]``): with ``Client(telemetry=Telemetry())`` (the
default) every operation becomes a ``CLIENT`` span named like ``find users``, with the database
semantic conventions for MongoDB (``db.system.name``, ``db.namespace``, ``db.collection.name``,
``db.operation.name``, ``db.response.status_code``, ``error.type``, ``server.address``), and
records the metrics ``db.client.operation.duration`` (histogram, seconds),
``db.client.response.returned_rows`` (histogram, of reads), ``bsonic.client.documents_written``,
``bsonic.client.bytes`` (by ``bsonic.direction``) and ``bsonic.client.operation.retries``
(counters), and the connection pools' ``db.client.connection.count``, ``.max``,
``.pending_requests`` and ``.timeouts``. Spans and metrics go wherever the application's OpenTelemetry SDK sends them.
Without the ``opentelemetry-api`` package, or before an SDK is configured, nothing is recorded
and nothing is built.

Spans and metrics carry names, codes, counts and durations: never documents, filters, updates,
pipelines, values or the server's error messages (which can quote them), and the connection
string's credentials never.

**On demand**: :func:`collect` gathers every operation made inside a block, for per-request
accounting or tests::

    with bsonic.collect() as usage:
        await users.find_one({"email": {"$eq": email}})
    usage.calls, usage.documents_read, usage.records

``client.metrics()`` returns counters kept by the Rust core since the client started.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
import weakref
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import unquote

from bsonic import _core

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from bsonic._core import CallStats
    from bsonic.client import Client
    from bsonic.results import OperationRecord

__all__ = ["Collector", "Telemetry", "collect"]

_UNKNOWN: Any = object()

#: The MongoDB command each operation sends (``db.operation.name``).
COMMANDS: Final[dict[str, str]] = {
    "ping": "ping",
    "server_version": "buildInfo",
    "list_database_names": "listDatabases",
    "drop_database": "dropDatabase",
    "list_collection_names": "listCollections",
    "insert_one": "insert",
    "insert_many": "insert",
    "bulk_write": "bulkWrite",
    "find": "find",
    "find_one": "find",
    "get_more": "getMore",
    "update_one": "update",
    "update_many": "update",
    "replace_one": "update",
    "delete_one": "delete",
    "delete_many": "delete",
    "find_one_and_update": "findAndModify",
    "find_one_and_replace": "findAndModify",
    "find_one_and_delete": "findAndModify",
    "count_documents": "aggregate",
    "distinct": "distinct",
    "aggregate": "aggregate",
    "create_indexes": "createIndexes",
    "list_indexes": "listIndexes",
    "drop_index": "dropIndexes",
    "drop": "drop",
    "commit_transaction": "commitTransaction",
    "abort_transaction": "abortTransaction",
    "watch": "aggregate",
    "watch_get_more": "getMore",
}

#: Operations of one write whose caller the core cannot tell of its outcome once the event loop
#: handed it over (:func:`handed_over`).
WRITES: Final = frozenset(
    {
        "insert_one",
        "insert_many",
        "update_one",
        "update_many",
        "replace_one",
        "delete_one",
        "delete_many",
        "find_one_and_update",
        "find_one_and_replace",
        "find_one_and_delete",
    }
)

#: Operations whose documents are rows returned (``db.client.response.returned_rows``).
READS: Final = frozenset(
    {"find", "find_one", "get_more", "aggregate", "list_indexes", "watch_get_more", "count_documents", "distinct"}
)

#: The bucket boundaries OpenTelemetry's semantic conventions advise for operation durations.
DURATION_BUCKETS: Final = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0)
#: Bucket boundaries for documents returned.
ROW_BUCKETS: Final = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000)


@dataclass(frozen=True, slots=True)
class Telemetry:
    """OpenTelemetry settings of a client (``Client(telemetry=...)``; ``None`` turns it off).

    Spans and metrics are recorded only once an OpenTelemetry SDK is configured (the API's
    default providers record nothing, and bsonic then builds nothing for them).

    Attributes:
        tracing: Create a span per operation (and per transaction).
        metrics: Record OpenTelemetry metrics per operation, and of the connection pools.
        tracer_provider: Tracer provider (default: the global one).
        meter_provider: Meter provider (default: the global one).
    """

    tracing: bool = True
    metrics: bool = True
    tracer_provider: Any = None
    meter_provider: Any = None

    @classmethod
    def disabled(cls) -> Telemetry:
        """No spans and no OpenTelemetry metrics."""
        return cls(tracing=False, metrics=False)


@dataclass(eq=False)
class Collector:
    """Operations made while it was active (see :func:`collect`).

    Attributes:
        records: Every operation, in the order they finished.
    """

    records: list[OperationRecord] = field(default_factory=list)

    @property
    def calls(self) -> int:
        """Number of operations."""
        return len(self.records)

    @property
    def duration(self) -> float:
        """Seconds spent in operations, in total."""
        return sum(record.duration for record in self.records)

    @property
    def errors(self) -> int:
        """Operations that failed."""
        return sum(record.error is not None for record in self.records)

    @property
    def attempts(self) -> int:
        """Commands sent, the driver's retries included."""
        return sum(record.attempts for record in self.records)

    @property
    def retries(self) -> int:
        """Commands the driver sent again after a retryable error."""
        return sum(record.retries for record in self.records)

    @property
    def documents_read(self) -> int:
        """Documents the server returned."""
        return sum(record.documents_read for record in self.records)

    @property
    def bytes_read(self) -> int:
        """The BSON size of the documents the server returned."""
        return sum(record.bytes_read for record in self.records)

    @property
    def documents_written(self) -> int:
        """Documents inserted, modified, replaced, upserted or deleted."""
        return sum(record.documents_written for record in self.records)

    @property
    def bytes_written(self) -> int:
        """The BSON size of the documents, replacements and updates sent to be written."""
        return sum(record.bytes_written for record in self.records)

    def by_operation(self) -> dict[str, int]:
        """Number of calls per operation (``{"find": 2, "insert_one": 1}``)."""
        counts: dict[str, int] = {}
        for record in self.records:
            counts[record.operation] = counts.get(record.operation, 0) + 1
        return counts

    def summary(self) -> dict[str, Any]:
        """A JSON-friendly summary (for request logs and response headers)."""
        return {
            "calls": self.calls,
            "duration_ms": round(self.duration * 1000, 3),
            "errors": self.errors,
            "retries": self.retries,
            "documents_read": self.documents_read,
            "bytes_read": self.bytes_read,
            "documents_written": self.documents_written,
            "bytes_written": self.bytes_written,
            "operations": self.by_operation(),
        }


_COLLECTORS: ContextVar[tuple[Collector, ...]] = ContextVar("bsonic_collectors", default=())


@contextlib.contextmanager
def collect() -> Generator[Collector]:
    """Collects every bsonic operation made in the block (and in tasks it starts).

    Collectors nest: an operation is recorded by every active collector. Each record is an
    :class:`~bsonic.OperationRecord`: names, counts, sizes, durations and error codes, never
    documents or values.

    Example::

        with bsonic.collect() as usage:
            await orders.find({"customer": {"$eq": customer_id}}).to_list()
        logger.info("mongodb usage", extra=usage.summary())
    """
    collector = Collector()
    token = _COLLECTORS.set((*_COLLECTORS.get(), collector))
    try:
        yield collector
    finally:
        _COLLECTORS.reset(token)


def active_collectors() -> tuple[Collector, ...]:
    """The collectors of the current context (an operation is recorded by each of them)."""
    return _COLLECTORS.get()


def endpoint(uri: str) -> tuple[str, int | None] | None:
    """The server address and port the connection string names, when it names one endpoint.

    ``mongodb://db.example.com:27018/app`` is ``("db.example.com", 27018)``; the default port
    (27017) and a ``mongodb+srv://`` name have none; a seed list of several hosts is ``None``
    (OpenTelemetry's conventions take the configured endpoint, not the server an operation
    selected). Credentials are never part of it.
    """
    scheme, separator, rest = uri.partition("://")
    if not separator:
        return None
    authority = rest.split("/", 1)[0].split("?", 1)[0].rsplit("@", 1)[-1]
    if not authority or "," in authority:
        return None
    if scheme == "mongodb+srv":
        return authority, None
    if authority.startswith(("%2F", "%2f")):  # a Unix socket's path
        return unquote(authority), None
    host, port = authority, None
    if authority.startswith("["):  # [::1]:27018
        closing = authority.find("]")
        host, rest_port = authority[1:closing], authority[closing + 1 :]
        if rest_port.startswith(":") and rest_port[1:].isdigit():
            port = int(rest_port[1:])
    elif authority.count(":") == 1:
        host, _, text = authority.partition(":")
        if text.isdigit():
            port = int(text)
    if port == 27017:
        port = None
    return host, port


def command_name(command: object) -> str:
    """The name of a command document (its first key), as spans and records report it.

    ``"command"`` when the first key is not a name of letters and digits (command names are), so
    that whatever an application put there is never reported.
    """
    keys = command.keys() if isinstance(command, Mapping) else ()
    for key in keys:
        if isinstance(key, str) and 0 < len(key) <= 64 and key.isascii() and key.isalnum():
            return key
        break
    return "command"


def error_description(operation: str, error: BaseException) -> str:
    """What spans say of a failure: the operation, the exception's class and the server's code.

    Never the exception's message: the server's messages can quote values (an ``_id``, a key).
    """
    code_name = getattr(error, "code_name", None)
    code = getattr(error, "code", None)
    detail = type(error).__name__
    if code_name:
        detail += f" ({code_name}"
        detail += f", code {code})" if isinstance(code, int) else ")"
    elif isinstance(code, int):
        detail += f" (code {code})"
    return f"{operation} failed: {detail}"


#: The names the core's events give the errors of each class (``ErrorKind::name`` in
#: crates/bsonic-core/src/error.rs): an error is named by the first class of its MRO found here.
_ERROR_KINDS: Final[dict[type[BaseException], str]] = {
    _core.DuplicateKeyError: "duplicate_key",
    _core.BulkWriteError: "bulk_write",
    _core.WriteError: "write",
    _core.WriteConcernError: "write_concern",
    _core.CommandError: "command",
    _core.ServerSelectionError: "server_selection",
    _core.NetworkError: "network",
    _core.OperationTimeoutError: "timeout",
    _core.AuthenticationError: "authentication",
    _core.ShutdownError: "shutdown",
    _core.UnsupportedTopologyError: "unsupported_topology",
    _core.ConfigurationError: "configuration",
    _core.ValidationError: "invalid_argument",
    _core.InvalidResponseError: "invalid_response",
    _core.UnsupportedFeatureError: "unsupported",
    _core.WriteOutcomeUnknownError: "outcome_unknown",
}


def _error_kind(error: BaseException) -> str:
    # A DocumentTooLargeError says which way the core saw it (a server's write or command error, or
    # its own refusal before sending).
    named = getattr(error, "_event_kind", None)
    if isinstance(named, str):
        return named
    return next((_ERROR_KINDS[cls] for cls in type(error).__mro__ if cls in _ERROR_KINDS), "other")


def handed_over(
    operation: str, database: str | None, collection: str | None, call: object, writes: int | None = None
) -> tuple[str, dict[str, str]] | None:
    """The ``operation.cancelled`` event of a write whose answer came, but whose caller was cancelled before it took it.

    ``call`` is the native call the cancelled task awaited: when the event loop resolved its future
    and the task was cancelled before it resumed, the outcome is in the future, and the core, which
    reports a write cancelled while it runs, or before the event loop hands its outcome over, never
    learns of it. The event says what the core's would: the outcome (``applied``, ``refused`` or
    ``unknown``), the error's kind and its code, and for a call of several writes (a bulk write, an
    ``insert_many`` of ``writes`` documents), how many were applied, refused, left unknown and not
    sent. Returns the event's message and fields, or ``None`` when ``call`` is no future that holds an
    outcome, or its error says that nothing was sent.
    """
    if not asyncio.isfuture(call) or not call.done() or call.cancelled():
        return None
    error = call.exception()
    counts: dict[str, int] | None = None
    if operation == "bulk_write":
        if error is not None:
            return None  # a bulk write raises only when nothing was sent
        outcome, cause, counts = _bulk_outcome(call.result())
    elif error is None:
        outcome, cause = "applied", None
    elif isinstance(error, _core.WriteConcernError):
        outcome, cause = "applied", error
    elif isinstance(error, _core.WriteOutcomeUnknownError):
        outcome, cause = "unknown", error.__cause__ or error
    elif (
        isinstance(error, _core.ServerError)
        or (isinstance(error, _core.OperationTimeoutError) and error.code is not None)  # the server's time limit
        or (isinstance(error, _core.DocumentTooLargeError) and error.code is not None)  # the server's refusal
    ):
        outcome, cause = "refused", error
    else:
        return None  # refused before it was sent, or not sent: a failure after a send is an unknown outcome
    if counts is None and writes is not None:
        counts = {"applied": 0, "refused": 0, "unknown": 0, "unsent": 0}
        if outcome == "unknown":
            counts["unknown"] = writes
        elif isinstance(error, _core.BulkWriteError):  # documents of an insert_many refused
            counts["applied"] = len(error.inserted)
            counts["refused"] = len(error.write_errors)
            counts["unsent"] = max(writes - counts["applied"] - counts["refused"], 0)
            if not error.write_errors:
                outcome = "applied"  # only a write concern error
        elif outcome == "applied":
            counts["applied"] = writes
        else:
            counts["refused"] = writes
    fields = {"operation": operation, "outcome": outcome}
    if database is not None:
        fields["database"] = database
    if collection is not None:
        fields["collection"] = collection
    if cause is not None:
        fields["error"] = _error_kind(cause)
        code = getattr(cause, "code", None)
        if isinstance(code, int):
            fields["code"] = str(code)
    if counts is not None:
        fields.update((name, str(count)) for name, count in counts.items())
    return f"{operation} was cancelled after it was sent, and finished on its own ({outcome})", fields


# The outcomes of a bulk write's writes, as the core answers them (``bsonic.batch`` reads them too).
_INSERTED, _UPDATED, _DELETED, _FAILED, _NOT_SENT, _UNKNOWN_WRITE = range(6)


def _bulk_outcome(answer: Any) -> tuple[str, BaseException | None, dict[str, int]]:
    """What a bulk write did, from the core's answer: its outcome, the error that says it, and what each write did."""
    outcomes, concern, error = answer
    counts = {"applied": 0, "refused": 0, "unknown": 0, "unsent": 0}
    refusal = None
    for code, payload in outcomes:
        if code in (_INSERTED, _UPDATED, _DELETED) or (
            code == _FAILED and isinstance(payload, _core.WriteConcernError)
        ):
            counts["applied"] += 1
        elif code == _FAILED:
            counts["refused"] += 1
            refusal = payload if refusal is None else refusal
        elif code == _UNKNOWN_WRITE:
            counts["unknown"] += 1
        else:
            counts["unsent"] += 1
    if counts["unknown"]:
        return "unknown", error, counts
    if refusal is not None:
        return "refused", refusal, counts
    return "applied", concern, counts


class _PoolInstruments:
    """The observable instruments of the connection pools on one meter, for every client using it.

    OpenTelemetry keeps one instrument per name and meter, so the clients that share a meter
    share these: each callback reports the pools of every live client, summed per server.
    """

    def __init__(self, meter: Any) -> None:
        self._clients: weakref.WeakSet[Client] = weakref.WeakSet()
        self._lock = threading.Lock()
        self._cached: tuple[float, list[dict[str, Any]]] = (0.0, [])
        from opentelemetry.metrics import CallbackOptions, Observation

        self._observation = Observation

        def callback(read: Callable[[list[dict[str, Any]]], list[Observation]]) -> Callable[..., Iterable[Observation]]:
            def observe(options: CallbackOptions) -> Iterable[Observation]:
                return read(self._pools())

            return observe

        meter.create_observable_up_down_counter(
            "db.client.connection.count",
            callbacks=[callback(self._counts)],
            unit="{connection}",
            description="Connections open, by state (idle or used).",
        )
        meter.create_observable_up_down_counter(
            "db.client.connection.max",
            callbacks=[callback(lambda pools: self._each(pools, "max_size"))],
            unit="{connection}",
            description="The most connections each pool opens.",
        )
        meter.create_observable_up_down_counter(
            "db.client.connection.pending_requests",
            callbacks=[callback(lambda pools: self._each(pools, "pending"))],
            unit="{request}",
            description="Operations waiting for a connection.",
        )
        meter.create_observable_counter(
            "db.client.connection.timeouts",
            callbacks=[callback(lambda pools: self._each(pools, "timeouts"))],
            unit="{timeout}",
            description="Checkouts that got no connection because none was free in time.",
        )

    def add(self, client: Client) -> None:
        with self._lock:
            self._clients.add(client)

    def _pools(self) -> list[dict[str, Any]]:
        """Each server's pool, summed over the clients (read once per collection of metrics)."""
        now = time.monotonic()
        cached_at, cached = self._cached
        if now - cached_at < 0.05:
            return cached
        with self._lock:
            clients = list(self._clients)
        totals: dict[str, dict[str, Any]] = {}
        for client in clients:
            core = client._core_client
            if core is None or client.closed:
                continue
            for pool in core.metrics()["pools"]:
                total = totals.setdefault(pool["address"], dict.fromkeys(pool, 0) | {"address": pool["address"]})
                for key, value in pool.items():
                    if key != "address":
                        total[key] += value
        pools = list(totals.values())
        self._cached = (now, pools)
        return pools

    def _counts(self, pools: list[dict[str, Any]]) -> list[Any]:
        observations = []
        for pool in pools:
            used = pool["in_use"]
            idle = max(pool["connections"] - used, 0)
            for state, value in (("idle", idle), ("used", used)):
                observations.append(
                    self._observation(
                        value,
                        {
                            "db.system.name": "mongodb",
                            "db.client.connection.pool.name": pool["address"],
                            "db.client.connection.state": state,
                        },
                    )
                )
        return observations

    def _each(self, pools: list[dict[str, Any]], key: str) -> list[Any]:
        return [
            self._observation(
                pool[key], {"db.system.name": "mongodb", "db.client.connection.pool.name": pool["address"]}
            )
            for pool in pools
        ]


def _histogram(meter: Any, name: str, unit: str, description: str, buckets: Sequence[float]) -> Any:
    """A histogram with the conventions' bucket boundaries where the API and SDK take them (1.30 and later).

    Older versions have no ``explicit_bucket_boundaries_advisory``: their histograms keep the
    SDK's default boundaries (or those of the application's views).
    """
    try:
        return meter.create_histogram(
            name, unit=unit, description=description, explicit_bucket_boundaries_advisory=buckets
        )
    except TypeError:
        return meter.create_histogram(name, unit=unit, description=description)


class _Instruments:
    """The instruments of one meter provider, created once for every client that uses it.

    OpenTelemetry keeps one instrument per name and meter, and warns when a second one is
    created; observable instruments created again would lose their callbacks.
    """

    __slots__ = ("operations", "pools")

    def __init__(self, meter: Any) -> None:
        self.operations: dict[str, Any] = {
            "duration": _histogram(
                meter, "db.client.operation.duration", "s", "Duration of MongoDB operations.", DURATION_BUCKETS
            ),
            "rows": _histogram(
                meter, "db.client.response.returned_rows", "{row}", "Documents a read returned.", ROW_BUCKETS
            ),
            "retries": meter.create_counter(
                "bsonic.client.operation.retries",
                unit="{attempt}",
                description="Commands the driver sent again after a retryable error.",
            ),
            "written": meter.create_counter(
                "bsonic.client.documents_written",
                unit="{document}",
                description="Documents inserted, modified, replaced, upserted or deleted.",
            ),
            "bytes": meter.create_counter(
                "bsonic.client.bytes",
                unit="By",
                description="BSON bytes of the documents read, and of the documents and updates sent to be written.",
            ),
        }
        self.pools = _PoolInstruments(meter)


_INSTRUMENTS_LOCK = threading.Lock()
#: The instruments of the global meter provider (the API's proxy forwards them to the SDK's
#: provider once one is set, so clients created before and after share them).
_GLOBAL_INSTRUMENTS: list[_Instruments] = []
#: The instruments of meter providers given to clients (``Telemetry(meter_provider=...)``).
_PROVIDER_INSTRUMENTS: weakref.WeakKeyDictionary[Any, _Instruments] = weakref.WeakKeyDictionary()


def _instruments(provider: Any) -> _Instruments:
    """The instruments of ``provider`` (``None``: the global one), created on first use."""
    from opentelemetry import metrics

    from bsonic import __version__

    with _INSTRUMENTS_LOCK:
        if provider is None:
            if not _GLOBAL_INSTRUMENTS:
                _GLOBAL_INSTRUMENTS.append(_Instruments(metrics.get_meter("bsonic", __version__)))
            return _GLOBAL_INSTRUMENTS[0]
        instruments = _PROVIDER_INSTRUMENTS.get(provider)
        if instruments is None:
            instruments = _Instruments(metrics.get_meter("bsonic", __version__, meter_provider=provider))
            _PROVIDER_INSTRUMENTS[provider] = instruments
        return instruments


class TelemetryRecorder:
    """Creates spans and records OpenTelemetry metrics (a no-op without ``opentelemetry-api``)."""

    def __init__(self, settings: Telemetry | None, uri: str) -> None:
        self.settings = settings
        self._server = endpoint(uri)
        self._tracer: Any = None
        self._instruments: dict[str, Any] | None = None
        self._pools: _PoolInstruments | None = None
        self._otel: Any = None
        self._otel_metrics: Any = None
        self._trace_globals: dict[str, Any] = {}
        self._metrics_globals: dict[str, Any] = {}
        # The global proxy providers while no OpenTelemetry SDK is configured: their spans and
        # instruments record nothing, so the work around them is skipped until one is set.
        self._tracer_proxy: Any = None
        self._meter_proxy: Any = None
        #: Nothing is ever recorded: telemetry is off, or OpenTelemetry is not installed.
        self.off = True
        if settings is None or not (settings.tracing or settings.metrics):
            return
        try:
            from opentelemetry import metrics, trace
        except ImportError:
            return
        from bsonic import __version__

        self.off = False
        self._otel = trace
        self._otel_metrics = metrics
        # Where the API keeps the global providers (`set_*_provider`); the proxies check the same.
        self._trace_globals = vars(trace)
        self._metrics_globals = vars(sys.modules.get("opentelemetry.metrics._internal", metrics))
        if settings.tracing:
            self._tracer = trace.get_tracer("bsonic", __version__, tracer_provider=settings.tracer_provider)
            if settings.tracer_provider is None:
                provider = trace.get_tracer_provider()
                if isinstance(provider, trace.ProxyTracerProvider):
                    self._tracer_proxy = provider
        if settings.metrics:
            if settings.meter_provider is None:
                provider = metrics.get_meter_provider()
                if type(provider).__name__ == "_ProxyMeterProvider":
                    self._meter_proxy = provider
            instruments = _instruments(settings.meter_provider)
            self._instruments = instruments.operations
            self._pools = instruments.pools

    def watch_pools(self, client: Client) -> None:
        """Reports the connection pools of ``client`` in the pool instruments."""
        if self._pools is not None:
            self._pools.add(client)

    @property
    def tracing(self) -> bool:
        """Whether spans may be created (a tracer exists)."""
        return self._tracer is not None

    def recording_tracer(self) -> Any:
        """The tracer, unless spans would record nothing (no tracer, or no SDK configured yet)."""
        proxy = self._tracer_proxy
        if proxy is not None:
            # Like the API's proxy tracer, look at the global provider without a function call
            # (`get_tracer_provider()` also reads the environment on every call).
            current = self._trace_globals.get("_TRACER_PROVIDER", _UNKNOWN)
            if current is None or (current is _UNKNOWN and self._otel.get_tracer_provider() is proxy):
                return None
            self._tracer_proxy = None  # an SDK provider was set; it cannot be unset
        return self._tracer

    def recording_metrics(self) -> bool:
        """Whether metrics are recorded (instruments exist and an SDK is configured)."""
        if self._instruments is None:
            return False
        proxy = self._meter_proxy
        if proxy is not None:
            current = self._metrics_globals.get("_METER_PROVIDER", _UNKNOWN)
            if current is None or (current is _UNKNOWN and self._otel_metrics.get_meter_provider() is proxy):
                return False
            self._meter_proxy = None
        return True

    def active(self) -> bool:
        """Whether an operation would be traced or measured (asked before every operation)."""
        if self.off:
            return False
        if (
            self._tracer_proxy is not None
            and self._meter_proxy is not None
            and self._trace_globals.get("_TRACER_PROVIDER", _UNKNOWN) is None
            and self._metrics_globals.get("_METER_PROVIDER", _UNKNOWN) is None
        ):
            return False  # the API's defaults, waiting for an SDK
        return self.recording_tracer() is not None or self.recording_metrics()

    def attributes(self, command: str, database: str | None, collection: str | None) -> dict[str, Any]:
        """The attributes every span and metric of an operation carries."""
        attributes: dict[str, Any] = {"db.system.name": "mongodb", "db.operation.name": command}
        if database is not None:
            attributes["db.namespace"] = database
        if collection is not None:
            attributes["db.collection.name"] = collection
        server = self._server
        if server is not None:
            attributes["server.address"] = server[0]
            if server[1] is not None:
                attributes["server.port"] = server[1]
        return attributes

    def start_span(
        self,
        tracer: Any,
        operation: str,
        command: str,
        database: str | None,
        collection: str | None,
        model: str | None,
        parent: Any = None,
    ) -> Any:
        """A ``CLIENT`` span for one operation, started now (not made current)."""
        attributes = self.attributes(command, database, collection)
        attributes["bsonic.operation"] = operation
        if model is not None:
            attributes["bsonic.model"] = model
        target = collection if collection is not None else database
        name = f"{command} {target}" if target is not None else command
        context = None if parent is None else self._otel.set_span_in_context(parent)
        return tracer.start_span(
            name, context=context, kind=self._otel.SpanKind.CLIENT, attributes=attributes, record_exception=False
        )

    def finish_span(self, span: Any, record: OperationRecord, error: BaseException | None) -> None:
        """Adds the outcome to a span and ends it."""
        if span.is_recording():
            span.set_attribute("bsonic.attempts", record.attempts)
            if record.operation in READS and record.error is None:
                span.set_attribute("db.response.returned_rows", record.documents_read)
            if record.documents_written:
                span.set_attribute("bsonic.documents_written", record.documents_written)
            if error is not None:
                self.fail(span, record.operation, error)
        span.end()

    def fail(self, span: Any, operation: str, error: BaseException) -> None:
        """Marks a span as failed: ``error.type``, the server's code, and an ``exception`` event.

        The event and the status say the exception's class and code, never its message.
        """
        description = error_description(operation, error)
        span.set_attribute("error.type", type(error).__name__)
        code = getattr(error, "code", None)
        if isinstance(code, int):
            span.set_attribute("db.response.status_code", str(code))
        kind = f"{type(error).__module__}.{type(error).__qualname__}"
        span.add_event("exception", {"exception.type": kind, "exception.message": description})
        span.set_status(self._otel.Status(self._otel.StatusCode.ERROR, description))

    def start_internal(self, name: str, attributes: dict[str, Any] | None = None, parent: Any = None) -> Any:
        """An ``INTERNAL`` span (a transaction), started now, or ``None`` when not tracing."""
        tracer = self.recording_tracer()
        if tracer is None:
            return None
        context = None if parent is None else self._otel.set_span_in_context(parent)
        return tracer.start_span(
            name,
            context=context,
            kind=self._otel.SpanKind.INTERNAL,
            attributes={"db.system.name": "mongodb", **(attributes or {})},
            record_exception=False,
        )

    def current_span(self) -> Any:
        """The current span of the context (``None`` without OpenTelemetry)."""
        if self._otel is None:
            return None
        return self._otel.get_current_span()

    @contextlib.contextmanager
    def use(self, span: Any) -> Generator[None]:
        """Makes ``span`` current in the block (it is not ended)."""
        if span is None:
            yield
            return
        with self._otel.use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False):
            yield

    def record_metrics(self, record: OperationRecord) -> None:
        """Records the metrics of one finished operation.

        The SDK cleans and hashes the attributes of each measurement (about 5 µs with the
        duration's): an operation records its duration, and the documents and bytes it moved
        (usually two more measurements, with fewer attributes); retries only when there were some.
        """
        instruments = self._instruments
        assert instruments is not None
        attributes: dict[str, Any] = {"db.system.name": "mongodb", "db.operation.name": record.command}
        if record.database is not None:
            attributes["db.namespace"] = record.database
        if record.collection is not None:
            attributes["db.collection.name"] = record.collection
        if record.error is None and record.operation in READS:
            instruments["rows"].record(record.documents_read, attributes)
        if record.documents_written:
            instruments["written"].add(record.documents_written, attributes)
        if record.bytes_read:
            instruments["bytes"].add(record.bytes_read, {**attributes, "bsonic.direction": "read"})
        if record.bytes_written:
            instruments["bytes"].add(record.bytes_written, {**attributes, "bsonic.direction": "write"})
        # A new dict: SDKs before 1.42 keep the dict a new series was recorded with.
        attributes = {**attributes, "bsonic.operation": record.operation}
        server = self._server
        if server is not None:
            attributes["server.address"] = server[0]
            if server[1] is not None:
                attributes["server.port"] = server[1]
        if record.error is not None:
            attributes["error.type"] = record.error
            if record.code is not None:
                attributes["db.response.status_code"] = str(record.code)
        instruments["duration"].record(record.duration, attributes)
        if record.retries:
            instruments["retries"].add(record.retries, attributes)


def operation_record(
    operation: str,
    command: str,
    database: str | None,
    collection: str | None,
    model: str | None,
    stats: CallStats,
    wall: float,
    error: BaseException | None,
) -> OperationRecord:
    """The record of a finished operation (``wall``: seconds measured around it in Python)."""
    from bsonic.results import OperationRecord

    duration = stats.duration
    code = getattr(error, "code", None) if error is not None else None
    return OperationRecord(
        operation=operation,
        command=command,
        database=database,
        collection=collection,
        model=model,
        duration=duration if duration > 0 else wall,
        attempts=stats.attempts,
        retries=stats.retries,
        documents_read=stats.documents_read,
        bytes_read=stats.bytes_read,
        documents_written=stats.documents_written,
        bytes_written=stats.bytes_written,
        error=None if error is None else type(error).__name__,
        code=code if isinstance(code, int) else None,
        timestamp=time.time(),
    )


def record_fields(record: OperationRecord, error: BaseException | None = None) -> dict[str, Any]:
    """The fields of ``operation.succeeded`` and ``operation.failed`` (no values, no messages)."""
    fields: dict[str, Any] = {"operation": record.operation, "command": record.command}
    if record.database is not None:
        fields["database"] = record.database
    if record.collection is not None:
        fields["collection"] = record.collection
    if record.model is not None:
        fields["model"] = record.model
    fields["duration_ms"] = round(record.duration * 1000, 3)
    fields["attempts"] = record.attempts
    for name in ("retries", "documents_read", "bytes_read", "documents_written", "bytes_written"):
        value = getattr(record, name)
        if value:
            fields[name] = value
    if record.error is not None:
        fields["error"] = record.error
        if record.code is not None:
            fields["code"] = record.code
        code_name = getattr(error, "code_name", None)
        if isinstance(code_name, str):
            fields["code_name"] = code_name
    return fields
