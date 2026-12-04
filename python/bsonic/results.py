"""What operations return: the outcomes of writes, the server's version and the client's metrics."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, override

if TYPE_CHECKING:
    from collections.abc import Mapping

    from bsonic import _core

__all__ = [
    "BatchWriteResult",
    "DeleteResult",
    "InsertManyResult",
    "InsertOneResult",
    "MetricsSnapshot",
    "OperationMetrics",
    "ServerVersion",
    "UpdateResult",
]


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
    """

    created: int = 0
    replaced: int = 0
    updated: int = 0
    deleted: int = 0

    def __add__(self, other: BatchWriteResult) -> BatchWriteResult:
        """Both results counted together (a batch writer's flushes)."""
        if not isinstance(other, BatchWriteResult):
            return NotImplemented
        return BatchWriteResult(
            self.created + other.created,
            self.replaced + other.replaced,
            self.updated + other.updated,
            self.deleted + other.deleted,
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
    """

    calls: int
    errors: int
    duration: float
    latency_buckets: tuple[int, ...]

    @property
    def average_latency(self) -> float:
        """Mean seconds per call."""
        return self.duration / self.calls if self.calls else 0.0


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    """Counters of a client, read on demand with ``client.metrics()``.

    Attributes:
        operations: Counters per operation (only operations called at least once). Each batch a
            cursor fetches after its first one counts as a ``get_more``.
        in_flight: Calls in progress.
        latency_buckets_ms: Upper bounds of the latency buckets in milliseconds (``None`` for the
            last one, which has none).
    """

    operations: Mapping[str, OperationMetrics]
    in_flight: int
    latency_buckets_ms: tuple[float | None, ...]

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
                )
                for name, entry in raw["operations"].items()
            },
            in_flight=raw["in_flight"],
            latency_buckets_ms=tuple(None if math.isinf(bound) else bound for bound in raw["latency_buckets_ms"]),
        )

    @property
    def calls(self) -> int:
        """Calls of every operation."""
        return sum(entry.calls for entry in self.operations.values())

    @property
    def errors(self) -> int:
        """Failed calls of every operation."""
        return sum(entry.errors for entry in self.operations.values())
