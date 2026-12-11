"""What operations return: the outcomes of writes, the server's version and the client's metrics."""

from __future__ import annotations

import math
from collections.abc import Mapping  # noqa: TC003 - typing.get_type_hints() reads it (#533)
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NotRequired, TypedDict, override

if TYPE_CHECKING:
    from bsonic import _core

__all__ = [
    "BatchWriteResult",
    "DeleteResult",
    "ExecutionPlan",
    "ExplainVerbosity",
    "InsertManyResult",
    "InsertOneResult",
    "MetricsSnapshot",
    "OperationMetrics",
    "OperationRecord",
    "PoolMetrics",
    "QueryPlan",
    "ServerVersion",
    "UpdateResult",
]

#: How much an explain reports: ``"queryPlanner"`` (the plan, without running the query),
#: ``"executionStats"`` (runs the query, and reports what the winning plan did) or
#: ``"allPlansExecution"`` (also what the plans it rejected did).
type ExplainVerbosity = Literal["queryPlanner", "executionStats", "allPlansExecution"]


class QueryPlan(TypedDict):
    """The server's plan of a query, from :meth:`Query.explain() <bsonic.Query.explain>`.

    The keys MongoDB documents are typed; the stages inside them are the server's own and change
    between releases (``queryPlanner["winningPlan"]`` names the stage that reads the documents,
    ``"IXSCAN"`` with an ``indexName`` for an index, ``"COLLSCAN"`` for none), and a sharded
    cluster adds its shards' plans. A key a server does not send is absent.

    Attributes:
        queryPlanner: The plan chosen, and the plans rejected.
        serverInfo: The server that planned it (``host``, ``port``, ``version``).
        serverParameters: The server's limits that shaped the plan.
        command: The command the server explained, which shows what a query sent (the collation,
            the hint).
        ok: ``1.0``.
    """

    queryPlanner: dict[str, Any]
    serverInfo: NotRequired[dict[str, Any]]
    serverParameters: NotRequired[dict[str, Any]]
    command: NotRequired[dict[str, Any]]
    ok: NotRequired[float]


class ExecutionPlan(QueryPlan):
    """The reply of an explain that ran the query (``"executionStats"`` or ``"allPlansExecution"``).

    Attributes:
        executionStats: What the winning plan did: ``nReturned``, ``totalKeysExamined``,
            ``totalDocsExamined``, ``executionTimeMillis`` and its stages' counts.
    """

    executionStats: dict[str, Any]


class ServerVersion(NamedTuple):
    """The version of a MongoDB server, from :meth:`~bsonic.Client.server_version`.

    A tuple, so it compares with tuples: ``version >= (8, 0)`` holds from 8.0.0 on, and
    ``version < (7, 1)`` for every 7.0 release. ``str(version)`` is ``"8.0.4"``. A pre-release
    suffix (``-rc1``) is left out.

    Attributes:
        major: 8 in 8.0.4.
        minor: 0 in 8.0.4.
        patch: 4 in 8.0.4.
    """

    major: int
    minor: int
    patch: int

    @override
    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True, slots=True)
class InsertOneResult:
    """The outcome of :meth:`~bsonic.Collection.insert_one`.

    Attributes:
        inserted_id: The ``_id`` of the document: the one it had, or the :class:`~bsonic.ObjectId`
            bsonic generated (the document passed in is not changed).
    """

    inserted_id: Any


@dataclass(frozen=True, slots=True)
class InsertManyResult:
    """The outcome of :meth:`~bsonic.Collection.insert_many`.

    Attributes:
        inserted_ids: The ``_id`` of each document, in the order given.
    """

    inserted_ids: tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class UpdateResult:
    """The outcome of an update or a replacement.

    Attributes:
        matched_count: Documents the filter matched (at most 1 for ``update_one`` and
            ``replace_one``).
        modified_count: Documents changed (a document the update leaves as it was is matched,
            not modified).
        upserted_id: The ``_id`` of the document an upsert inserted, else ``None``.
    """

    matched_count: int
    modified_count: int
    upserted_id: Any = None


@dataclass(frozen=True, slots=True)
class DeleteResult:
    """The outcome of :meth:`~bsonic.Collection.delete_one` or ``delete_many``.

    Attributes:
        deleted_count: Documents deleted.
    """

    deleted_count: int


@dataclass(frozen=True, slots=True)
class BatchWriteResult:
    """What a batch of writes did: the documents it wrote, by what happened to them.

    A write that changed nothing still counts (a ``put()`` of a document as stored is a
    replacement). Failed writes, and deletes of documents that were gone already, do not.

    Attributes:
        created: Documents created: by ``create()``, and by ``put()`` or ``update(upsert=True)``
            where none had the id.
        replaced: Documents that ``put()`` replaced.
        updated: Documents that ``save()`` or ``update()`` changed.
        deleted: Documents deleted.
        found_applied: Of the writes counted above, those that an earlier attempt had applied: the
            instance's earlier write of the same kind had an unknown outcome, and the batch found it
            applied as it settled the instance (a read), so it did not send the write again.
    """

    created: int = 0
    replaced: int = 0
    updated: int = 0
    deleted: int = 0
    found_applied: int = 0

    def __add__(self, other: BatchWriteResult) -> BatchWriteResult:
        """Both results counted together (a batch writer's flushes)."""
        if not isinstance(other, BatchWriteResult):
            return NotImplemented
        return BatchWriteResult(
            self.created + other.created,
            self.replaced + other.replaced,
            self.updated + other.updated,
            self.deleted + other.deleted,
            self.found_applied + other.found_applied,
        )

    @property
    def written(self) -> int:
        """Documents written, of every kind."""
        return self.created + self.replaced + self.updated + self.deleted


@dataclass(frozen=True, slots=True)
class OperationMetrics:
    """Counters of one operation since the client was created (or ``reset_metrics()``).

    Attributes:
        calls: Calls made, failed ones included.
        errors: Calls that failed.
        duration: Seconds spent in calls, in total.
        latency_buckets: Calls per latency bucket (see ``MetricsSnapshot.latency_buckets_ms``).
        attempts: Commands sent: one per call (one per batch of an ``insert_many`` the driver
            splits), and one more for each time the driver sent one again after a retryable
            error (a call that sends none, such as a cached ``server_version()``, counts none).
        retries: Commands the driver sent again after a retryable error.
    """

    calls: int
    errors: int
    duration: float
    latency_buckets: tuple[int, ...]
    attempts: int = 0
    retries: int = 0

    @property
    def average_latency(self) -> float:
        """Mean seconds per call."""
        return self.duration / self.calls if self.calls else 0.0


@dataclass(frozen=True, slots=True)
class PoolMetrics:
    """The connection pool of one server, at the time of a snapshot (``client.metrics().pools``).

    The gauges (``connections``, ``in_use``, ``pending``) are what the pool holds now; the
    counters count since the client connected (or ``reset_metrics()``).

    Attributes:
        address: The server, ``"host:port"``.
        max_size: The most connections the pool opens (``max_pool_size``; 0: no limit).
        connections: Connections open, or being opened.
        in_use: Connections checked out by operations.
        pending: Operations waiting for a connection: a pool under pressure has some.
        checkouts: Connections checked out.
        checkout_failures: Checkouts that got no connection (the server could not be reached,
            the pool was cleared or closed, or none was free in time).
        timeouts: Checkouts that got no connection because none was free in time.
        wait_time: Seconds operations spent waiting for connections, in total.
        cleared: Times the pool was cleared after an error (a network error, a failover).
    """

    address: str
    max_size: int
    connections: int
    in_use: int
    pending: int
    checkouts: int
    checkout_failures: int
    timeouts: int
    wait_time: float
    cleared: int

    @property
    def idle(self) -> int:
        """Connections open and not in use."""
        return max(self.connections - self.in_use, 0)

    @property
    def average_wait(self) -> float:
        """Mean seconds a checkout waited for a connection."""
        waits = self.checkouts + self.checkout_failures
        return self.wait_time / waits if waits else 0.0


@dataclass(frozen=True, slots=True)
class OperationRecord:
    """One operation, as :func:`bsonic.collect` records it, events report it and middleware sees it.

    Attributes:
        operation: bsonic's name of the operation (``"insert_one"``, ``"find"``, and
            ``"get_more"`` for each further batch of a cursor).
        command: The MongoDB command it sends (``"insert"``, ``"find"``, ``"getMore"``).
        database: The database, when the operation has one.
        collection: The collection, when the operation has one.
        model: The model class's name, when a repository ran it.
        duration: Seconds it took (in the core; retries included).
        attempts: Commands sent: one (one per batch of an ``insert_many`` the driver splits, at
            most 100,000 documents or about 48 MB each), and one more for each time the driver
            sent one again after a retryable error (none for an operation that sends no command).
        retries: Commands the driver sent again after a retryable error.
        documents_read: Documents the server returned.
        bytes_read: The BSON size of the documents the server returned.
        documents_written: Documents the server reported inserted, modified, replaced, upserted
            or deleted (a ``find_one_and_*`` counts the document it returns).
        bytes_written: The BSON size of the documents, replacements and updates sent to be
            written (counted when they are sent, whether or not the write was applied).
        error: The exception's class name (``"DuplicateKeyError"``), if it failed.
        code: The server's error code, if it failed with one.
        timestamp: When it finished (seconds since the epoch).
    """

    operation: str
    command: str
    database: str | None
    collection: str | None
    model: str | None
    duration: float
    attempts: int
    retries: int
    documents_read: int
    bytes_read: int
    documents_written: int
    bytes_written: int
    error: str | None
    code: int | None
    timestamp: float

    @property
    def failed(self) -> bool:
        """Whether the operation raised an exception."""
        return self.error is not None


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    """Counters of a client, read on demand with ``client.metrics()``.

    Attributes:
        operations: Counters per operation (only operations called at least once). Each batch a
            cursor fetches after its first one counts as a ``get_more``.
        in_flight: Calls in progress.
        latency_buckets_ms: Upper bounds of the latency buckets in milliseconds (``None`` for the
            last one, which has none).
        pools: The connection pool of each server the client knows, in the order they were
            created.
    """

    operations: Mapping[str, OperationMetrics]
    in_flight: int
    latency_buckets_ms: tuple[float | None, ...]
    pools: tuple[PoolMetrics, ...] = ()

    @classmethod
    def from_core(cls, raw: _core.MetricsDict) -> MetricsSnapshot:
        """From the native dict."""
        return cls(
            operations={
                name: OperationMetrics(
                    calls=entry["calls"],
                    errors=entry["errors"],
                    duration=entry["duration"],
                    latency_buckets=tuple(entry["latency_buckets"]),
                    attempts=entry["attempts"],
                    retries=entry["retries"],
                )
                for name, entry in raw["operations"].items()
            },
            in_flight=raw["in_flight"],
            latency_buckets_ms=tuple(None if math.isinf(bound) else bound for bound in raw["latency_buckets_ms"]),
            pools=tuple(PoolMetrics(**pool) for pool in raw["pools"]),
        )

    @property
    def calls(self) -> int:
        """Calls of every operation."""
        return sum(entry.calls for entry in self.operations.values())

    @property
    def errors(self) -> int:
        """Failed calls of every operation."""
        return sum(entry.errors for entry in self.operations.values())
