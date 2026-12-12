# Type stubs of the native module `bsonic._core` (crates/bsonic-py). Keep in sync with the
# binding: scripts/check_consistency.py compares the names with the module.
#
# Documents cross the boundary as Python mappings and come back as dicts of plain values (see
# bsonic.types for the BSON type mapping). Every operation of CoreClient returns an awaitable.

from collections.abc import (
    Awaitable,
    Buffer,
    Callable,
    Coroutine,
    ItemsView,
    Iterable,
    Iterator,
    KeysView,
    Mapping,
    Sequence,
    ValuesView,
)
from datetime import datetime
from typing import Any, Final, Literal, Self, TypedDict, final, overload

from bsonic.client import Client
from bsonic.errors import FieldError
from bsonic.session import Session

__version__: Final[str]
CORE_VERSION: Final[str]

class BsonicError(Exception):
    retryable: bool
    message: str | None
    operation: str | None
    code: int | None
    code_name: str | None
    labels: tuple[str, ...]
    details: dict[str, Any] | None

class ConfigurationError(BsonicError): ...
class UnsupportedTopologyError(ConfigurationError): ...

class ValidationError(BsonicError):
    errors: tuple[FieldError, ...]

class InvalidDocumentError(ValidationError): ...

class DocumentTooLargeError(ValidationError):
    index: int | None

class ServerError(BsonicError): ...
class CommandError(ServerError): ...

class WriteError(ServerError):
    index: int | None

class DuplicateKeyError(WriteError):
    index_name: str | None
    key_pattern: dict[str, Any] | None
    key_value: dict[str, Any] | None

class BulkWriteError(WriteError):
    write_errors: tuple[WriteError, ...]
    write_concern_error: WriteConcernError | None
    inserted: tuple[int, ...]

class WriteConcernError(ServerError): ...
class TransactionConflictError(ServerError): ...
class NetworkError(BsonicError): ...
class ServerSelectionError(NetworkError): ...
class OperationTimeoutError(BsonicError): ...

class WriteOutcomeUnknownError(BsonicError):
    document: Any

class AuthenticationError(BsonicError): ...
class InvalidResponseError(BsonicError): ...
class ShutdownError(BsonicError): ...
class UnsupportedFeatureError(BsonicError, NotImplementedError): ...

type Document = dict[str, Any]
type RawEvent = tuple[str, str, dict[str, str]]
type Hint = str | Mapping[str, Any]
#: A write of ``CoreClient.bulk_write``: ``("insert", database, collection, document)``,
#: ``("update", database, collection, filter, update, upsert, array_filters, many)``,
#: ``("replace", database, collection, filter, replacement, upsert)`` or
#: ``("delete", database, collection, filter, many)``.
type BulkWriteSpec = (
    tuple[Literal["insert"], str, str, Mapping[str, Any] | RawDocument]
    | tuple[
        Literal["update"],
        str,
        str,
        Mapping[str, Any],
        Mapping[str, Any] | Sequence[Mapping[str, Any]],
        bool,
        Sequence[Mapping[str, Any]] | None,
        bool,
    ]
    | tuple[Literal["replace"], str, str, Mapping[str, Any], Mapping[str, Any] | RawDocument, bool]
    | tuple[Literal["delete"], str, str, Mapping[str, Any], bool]
)
#: What one write of a bulk write did: ``(0, None)`` inserted, ``(1, (matched, modified,
#: upserted id))`` updated or replaced, ``(2, count)`` deleted, ``(3, error)`` refused, ``(4, None)``
#: not sent, ``(5, None)`` unknown (its request lost its answer).
type BulkWriteOutcome = tuple[int, Any]

@final
class ObjectId:
    def __init__(self, oid: str | bytes | ObjectId | None = None) -> None: ...
    @staticmethod
    def is_valid(oid: object) -> bool: ...
    @staticmethod
    def from_datetime(generation_time: datetime) -> ObjectId: ...
    @property
    def binary(self) -> bytes: ...
    @property
    def generation_time(self) -> datetime: ...
    def __eq__(self, other: object) -> bool: ...
    def __ne__(self, other: object) -> bool: ...
    def __lt__(self, other: ObjectId) -> bool: ...
    def __le__(self, other: ObjectId) -> bool: ...
    def __gt__(self, other: ObjectId) -> bool: ...
    def __ge__(self, other: ObjectId) -> bool: ...
    def __hash__(self) -> int: ...
    def __reduce__(self) -> tuple[type[ObjectId], tuple[str]]: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: object, /) -> Self: ...
    @classmethod
    def __get_pydantic_core_schema__(cls, source: object, handler: object, /) -> Any: ...

@final
class Ref[M]:
    """A reference to a document of the model ``M``, stored as its id (``Attr[bsonic.Ref[Customer]]``)."""

    # ``M`` is covariant (a ``Ref[Book]`` is a ``Ref[Item]``): type checkers infer it from these
    # members, so no member takes an ``M`` (``_make`` has a parameter of its own, ``_set_value`` takes
    # what the reference's own model read).

    @overload
    def __new__(cls, target: M, /) -> Ref[M]: ...
    @overload
    def __new__(cls, target: type[M], id: Any, /) -> Ref[M]: ...
    @staticmethod
    def _make[N](model: type[N], id: Any, source: Any, value: tuple[N | None] | None, /) -> Ref[N]: ...
    @property
    def id(self) -> Any: ...
    @property
    def key(self) -> Any: ...
    @property
    def model(self) -> type[M]: ...
    @property
    def fetched(self) -> bool: ...
    @property
    def value(self) -> M | None: ...
    def fetch(self, client: Client | Session | None = None, /) -> Coroutine[Any, Any, M | None]: ...
    @property
    def _source(self) -> Any: ...
    def _set_value(self, value: object, /) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __ne__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __reduce__(self) -> tuple[type[Ref[M]], tuple[type[M], Any]]: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any], /) -> Self: ...
    @classmethod
    def __class_getitem__(cls, item: Any, /) -> Any: ...
    @classmethod
    def __get_pydantic_core_schema__(cls, source: object, handler: object, /) -> Any: ...

class OperationMetricsDict(TypedDict):
    calls: int
    errors: int
    attempts: int
    retries: int
    duration: float
    latency_buckets: list[int]

class PoolMetricsDict(TypedDict):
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

class MetricsDict(TypedDict):
    operations: dict[str, OperationMetricsDict]
    in_flight: int
    latency_buckets_ms: list[float]
    pools: list[PoolMetricsDict]

@final
class CallStats:
    """What one operation did (pass it as ``stats=``, read it once the operation has finished)."""

    def __init__(self) -> None: ...
    @property
    def duration(self) -> float: ...
    @property
    def attempts(self) -> int: ...
    @property
    def retries(self) -> int: ...
    @property
    def documents_read(self) -> int: ...
    @property
    def bytes_read(self) -> int: ...
    @property
    def documents_written(self) -> int: ...
    @property
    def bytes_written(self) -> int: ...

class WriteConcernDict(TypedDict):
    w: int | str | None
    journal: bool | None
    timeout: float | None

class ReadPreferenceDict(TypedDict):
    mode: str
    tags: list[dict[str, str]]
    max_staleness: float | None

class ConcernsDict(TypedDict):
    read_preference: ReadPreferenceDict | None
    read_concern: str | None
    write_concern: WriteConcernDict | None

class IndexDict(TypedDict):
    keys: Mapping[str, Any]
    name: str | None
    unique: bool | None
    sparse: bool | None
    expire_after: float | None
    partial_filter: Mapping[str, Any] | None
    hidden: bool | None
    collation: Mapping[str, Any] | None
    weights: Mapping[str, int] | None
    default_language: str | None
    language_override: str | None

@final
class MemoryStore:
    def __new__(
        cls,
        *,
        server_version: str = "8.0",
        topology: str = "replica_set",
        transaction_lifetime: float = 60.0,
    ) -> Self: ...
    @property
    def server_version(self) -> str: ...
    @property
    def topology(self) -> str: ...
    @property
    def transaction_lifetime(self) -> float: ...
    @property
    def pending_faults(self) -> int: ...
    def inject_fault(
        self,
        *,
        commands: Sequence[str] = (),
        database: str | None = None,
        collection: str | None = None,
        app_name: str | None = None,
        times: int | None = 1,
        skip: int = 0,
        error_code: int | None = None,
        message: str | None = None,
        error_labels: Sequence[str] | None = None,
        close_connection: bool = False,
        lose_response: bool = False,
        write_concern_error: dict[str, Any] | None = None,
        latency: float | None = None,
    ) -> None: ...
    def clear_faults(self) -> None: ...
    def purge_expired(self, at: float | None = None) -> int: ...
    def reset(self) -> None: ...
    @staticmethod
    def code_of(name: str) -> int | None: ...

@final
class CoreClient:
    @staticmethod
    def connect(config: Mapping[str, Any], events: Sequence[str] = ()) -> Awaitable[CoreClient]: ...
    @staticmethod
    def memory(config: Mapping[str, Any], store: MemoryStore, events: Sequence[str] = ()) -> CoreClient: ...
    def with_concerns(self, concerns: ConcernsDict) -> CoreClient: ...
    @property
    def backend(self) -> str: ...
    @property
    def closed(self) -> bool: ...
    def close(self) -> Awaitable[None]: ...
    def ping(self, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def server_version(self, *, stats: CallStats | None = None) -> Awaitable[tuple[int, int, int]]: ...
    def command(
        self,
        database: str,
        command: Mapping[str, Any],
        *,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[Document]: ...
    def list_database_names(self, *, stats: CallStats | None = None) -> Awaitable[list[str]]: ...
    def drop_database(self, database: str, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def list_collection_names(self, database: str, *, stats: CallStats | None = None) -> Awaitable[list[str]]: ...
    def insert_one(
        self,
        database: str,
        collection: str,
        document: Mapping[str, Any],
        *,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[Any]: ...
    def insert_many(
        self,
        database: str,
        collection: str,
        documents: Iterable[Mapping[str, Any]],
        *,
        ordered: bool = True,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[list[Any]]: ...
    def bulk_write(
        self,
        writes: Iterable[BulkWriteSpec],
        *,
        ordered: bool = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[list[BulkWriteOutcome], BsonicError | None, BsonicError | None]]:
        """Writes on any collections: an outcome each, the write concern error, and the failure
        that left writes without an answer. It raises only when no write was sent."""
    @overload
    def find(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        projection: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        skip: int | None = None,
        limit: int | None = None,
        batch_size: int | None = None,
        hint: Hint | None = None,
        max_time: float | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[list[Document], CoreCursor[list[Document]] | None]]: ...
    @overload
    def find(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        projection: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        skip: int | None = None,
        limit: int | None = None,
        batch_size: int | None = None,
        hint: Hint | None = None,
        max_time: float | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[RawBatch, CoreCursor[RawBatch] | None]]: ...
    @overload
    def find_one(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        projection: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        skip: int | None = None,
        hint: Hint | None = None,
        max_time: float | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[Document | None]: ...
    @overload
    def find_one(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        projection: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        skip: int | None = None,
        hint: Hint | None = None,
        max_time: float | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[bytes | None]: ...
    @overload
    def find_and_modify(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        replacement: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        projection: Mapping[str, Any] | None = None,
        upsert: bool = False,
        return_after: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[Document | None]: ...
    @overload
    def find_and_modify(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        replacement: Mapping[str, Any] | None = None,
        sort: Mapping[str, Any] | None = None,
        projection: Mapping[str, Any] | None = None,
        upsert: bool = False,
        return_after: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[bytes | None]: ...
    def update(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        many: bool = False,
        upsert: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[int, int, Any]]: ...
    def replace_one(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        replacement: Mapping[str, Any],
        *,
        upsert: bool = False,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[int, int, Any]]: ...
    def delete(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        many: bool = False,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[int]: ...
    def count_documents(
        self,
        database: str,
        collection: str,
        filter: Mapping[str, Any],
        *,
        skip: int | None = None,
        limit: int | None = None,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[int]: ...
    @overload
    def distinct(
        self,
        database: str,
        collection: str,
        key: str,
        filter: Mapping[str, Any],
        *,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[list[Any]]: ...
    @overload
    def distinct(
        self,
        database: str,
        collection: str,
        key: str,
        filter: Mapping[str, Any],
        *,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[bytes]: ...
    @overload
    def aggregate(
        self,
        database: str,
        collection: str,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        batch_size: int | None = None,
        max_time: float | None = None,
        allow_disk_use: bool | None = None,
        let_vars: Mapping[str, Any] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[list[Document], CoreCursor[list[Document]] | None]]: ...
    @overload
    def aggregate(
        self,
        database: str,
        collection: str,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        batch_size: int | None = None,
        max_time: float | None = None,
        allow_disk_use: bool | None = None,
        let_vars: Mapping[str, Any] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        session: CoreSession | None = None,
        stats: CallStats | None = None,
    ) -> Awaitable[tuple[RawBatch, CoreCursor[RawBatch] | None]]: ...
    @overload
    def watch(
        self,
        database: str | None,
        collection: str | None,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        full_document: str | None = None,
        full_document_before_change: str | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: tuple[int, int] | None = None,
        batch_size: int | None = None,
        max_await_time: float | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[False] = False,
        stats: CallStats | None = None,
    ) -> Awaitable[CoreChangeStream[list[Document]]]: ...
    @overload
    def watch(
        self,
        database: str | None,
        collection: str | None,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        full_document: str | None = None,
        full_document_before_change: str | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: tuple[int, int] | None = None,
        batch_size: int | None = None,
        max_await_time: float | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        raw: Literal[True],
        stats: CallStats | None = None,
    ) -> Awaitable[CoreChangeStream[RawBatch]]: ...
    def create_indexes(
        self, database: str, collection: str, indexes: Sequence[IndexDict], *, stats: CallStats | None = None
    ) -> Awaitable[list[str]]: ...
    def list_indexes(
        self, database: str, collection: str, *, stats: CallStats | None = None
    ) -> Awaitable[tuple[list[Document], CoreCursor[list[Document]] | None]]: ...
    def drop_index(
        self, database: str, collection: str, name: str, *, stats: CallStats | None = None
    ) -> Awaitable[None]: ...
    def drop_collection(self, database: str, collection: str, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def start_session(
        self, *, causal_consistency: bool | None = None, snapshot: bool | None = None
    ) -> Awaitable[CoreSession]: ...
    def metrics(self) -> MetricsDict: ...
    def reset_metrics(self) -> None: ...
    def enable_events(self, kinds: Sequence[str]) -> None: ...
    def drain_events(self, max: int) -> list[RawEvent]: ...
    def wait_events(self, timeout: float) -> Awaitable[bool]: ...
    def take_dropped_events(self) -> int: ...

@final
class CoreCursor[T]:
    @property
    def exhausted(self) -> bool: ...
    def next_batch(self, *, stats: CallStats | None = None) -> Awaitable[T]: ...
    def close(self) -> None: ...

@final
class CoreChangeStream[T]:
    @property
    def exhausted(self) -> bool: ...
    def next_batch(self, *, stats: CallStats | None = None) -> Awaitable[tuple[T, dict[str, Any] | None]]: ...
    def close(self) -> None: ...

@final
class CoreSession:
    @property
    def in_transaction(self) -> bool: ...
    @property
    def ended(self) -> bool: ...
    def start_transaction(
        self,
        *,
        read_concern: str | None = None,
        write_concern: WriteConcernDict | Mapping[str, Any] | None = None,
        max_commit_time: float | None = None,
    ) -> Awaitable[None]: ...
    def commit_transaction(self, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def abort_transaction(self, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def end(self) -> Awaitable[None]: ...

#: What a GridFS upload may have stored: ``"no"``, ``"maybe"`` or ``"yes"``.
type Stored = Literal["no", "maybe", "yes"]

@final
class CoreGridFSUpload:
    """The upload of one GridFS file (``bsonic_core::gridfs::Upload``)."""

    def __new__(
        cls,
        client: CoreClient,
        database: str,
        bucket: str,
        id: object,
        filename: str,
        *,
        chunk_size: int,
        metadata: Mapping[str, Any] | None = None,
        session: CoreSession | None = None,
    ) -> Self: ...
    @property
    def id(self) -> Any: ...
    @property
    def length(self) -> int: ...
    @property
    def chunk_size(self) -> int: ...
    def take(self, data: Buffer, start: int = 0, end: int | None = None) -> bool: ...
    def finish(self) -> bool: ...
    def flush(self, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def insert_file(self, *, stats: CallStats | None = None) -> Awaitable[Document]: ...
    def discard(self) -> None: ...
    def settle(self) -> Awaitable[tuple[Stored, Stored]]: ...
    def delete_file(self, *, stats: CallStats | None = None) -> Awaitable[None]: ...
    def delete_chunks(self, *, stats: CallStats | None = None) -> Awaitable[bool]: ...

@final
class CoreGridFSDownload:
    """The download of a GridFS file, or of a range of its bytes (``bsonic_core::gridfs::Download``)."""

    @staticmethod
    def open(
        client: CoreClient,
        database: str,
        bucket: str,
        id: object,
        length: int,
        chunk_size: int,
        *,
        start: int | None = None,
        end: int | None = None,
        session: CoreSession | None = None,
        stats: CallStats | None = None,
        joined: bool = False,
    ) -> Awaitable[tuple[list[bytes] | CoreGridFSChunks, CoreGridFSDownload | None]]: ...
    @property
    def exhausted(self) -> bool: ...
    def next_chunks(
        self, *, stats: CallStats | None = None, joined: bool = False
    ) -> Awaitable[list[bytes] | CoreGridFSChunks | None]: ...
    def close(self) -> None: ...

@final
class CoreGridFSChunks:
    """The chunks of a batch of a download, as the server sent them (``joined=True``)."""

    @property
    def nbytes(self) -> int: ...
    def to_list(self) -> list[bytes]: ...
    @staticmethod
    def join(parts: list[bytes | CoreGridFSChunks]) -> bytes: ...

@final
class RawBatch:
    """The documents of one batch of a cursor, as the server sent them (BSON, not decoded)."""

    @staticmethod
    def from_documents(documents: Sequence[bytes]) -> RawBatch: ...
    @property
    def nbytes(self) -> int: ...
    def __len__(self) -> int: ...
    def __bytes__(self) -> bytes: ...
    def documents(self) -> list[bytes]: ...
    def raw_documents(self) -> list[RawDocument]: ...
    def decode(self) -> list[Document]: ...
    def split(self, key: str, arrays: Sequence[str]) -> tuple[RawBatch, list[RawBatch]]:
        """A join's results taken apart: the documents at ``key``, and each array's documents (each ``_id`` once)."""

#: How a field's values are read and written (``python/bsonic/schema.py`` builds them): a name
#: (``"str"``) or a tuple whose first item says what it is (``("list", kind)``, ...).
type Kind = str | tuple[Any, ...]

#: What a missing key reads as: ``("required",)``, ``("empty",)``, ``("value", v)``, ``("factory", f)``
#: or ``("factory_values", f)`` (``f`` gets a dict of the earlier fields' values).
type Missing = tuple[str] | tuple[str, Any]
#: A problem a check of an instance read found: the path (field names and positions, outermost
#: first) and what is wrong.
type Problem = tuple[Sequence[str | int], str]
#: How a pydantic model's instances are built: ``(exact, validate, inputs, extra_allow,
#: ValidationError, problems)`` (``crates/bsonic-py/src/plan.rs``, ``Pydantic``).
type PydanticPlan = tuple[
    bool, Callable[[dict[str, Any]], Any], Sequence[str], bool, type[BaseException], Callable[[Any], Sequence[Problem]]
]

@final
class DocumentPlan:
    """How the documents of one model class are read and written (defined once, by its schema)."""

    def __new__(cls, model: type, name: str) -> Self: ...
    def define(
        self,
        fields: Sequence[
            tuple[str, str, Kind, Missing, Sequence[str]] | tuple[str, str, Kind, Missing, Sequence[str], bool]
        ],
        *,
        undeclared: str = "keep",
        extra_slot: str | None = None,
        raw_slot: str | None = None,
        entities: tuple[str, Mapping[str, DocumentPlan], bool] | None = None,
        entity: tuple[str, Any] | None = None,
        pydantic: PydanticPlan | None = None,
        check: Callable[[Any], Sequence[Problem] | None] | None = None,
        validate_reads: bool = False,
    ) -> None: ...
    def register_entity(self, name: str, plan: DocumentPlan) -> None: ...
    @property
    def defined(self) -> bool: ...
    @property
    def exact(self) -> bool: ...
    @property
    def cls(self) -> type: ...

@final
class RawDocument(Mapping[str, Any]):
    """One BSON document as bytes, written as it is wherever a document or a value goes.

    A read-only mapping too, which decodes one value at a time as it is read.
    """

    def __new__(cls, data: bytes) -> Self: ...
    def __bytes__(self) -> bytes: ...
    @property
    def nbytes(self) -> int: ...
    def decode(self) -> Document: ...
    def __getitem__(self, key: str, /) -> Any: ...
    def __iter__(self) -> Iterator[str]: ...
    def __len__(self) -> int: ...
    def __contains__(self, key: object, /) -> bool: ...
    @overload
    def get(self, key: str, /) -> Any | None: ...
    @overload
    def get[T](self, key: str, default: T, /) -> Any | T: ...
    def keys(self) -> KeysView[str]: ...
    def values(self) -> ValuesView[Any]: ...
    def items(self) -> ItemsView[str, Any]: ...

@final
class ValueKind:
    """The kind of a field's values: encodes the values of filters and updates as the field stores them."""

    def __new__(cls, spec: Kind) -> Self: ...
    def encode(self, value: object, what: object, depth: int = 1) -> EncodedValue: ...
    def encode_stored(self, value: object, what: object, depth: int = 1) -> EncodedValue: ...

@final
class EncodedValue:
    """One BSON value, encoded once and written as it is wherever a value goes."""

    def decode(self) -> Any: ...
    def sorted(self) -> EncodedValue: ...

def decode_model(
    plan: DocumentPlan,
    data: bytes,
    *,
    keep_raw: bool = True,
    partial: bool = False,
    bind: Sequence[tuple[str, Any]] | None = None,
    target: object | None = None,
    construct: bool = False,
) -> Any: ...
def decode_models(
    plan: DocumentPlan,
    batch: RawBatch,
    *,
    keep_raw: bool = True,
    partial: bool = False,
    bind: Sequence[tuple[str, Any]] | None = None,
    errors: list[tuple[int, BaseException]] | None = None,
) -> list[Any]: ...
def decode_fields(
    data: bytes, kind_of: Callable[[str], ValueKind | None], errors: list[tuple[str, str]]
) -> dict[str, Any]: ...
def decode_change(data: bytes) -> tuple[Document, bytes | None, bytes | None, bytes | None, bytes | None]: ...
def entity_of(data: bytes, key: str) -> str | None: ...
def encode_model(
    plan: DocumentPlan,
    instance: object,
    overrides: dict[str, Any] | None = None,
    strict: bool = True,
    checked: bool | list[str] | None = None,
) -> RawDocument: ...
def diff_documents(new: RawDocument, old: bytes) -> tuple[RawDocument | None, RawDocument | None]: ...
def event_kinds() -> list[tuple[str, str, str]]: ...
def operation_names() -> list[str]: ...
def validate_config(config: Mapping[str, Any]) -> None: ...
def redact_uri(uri: str) -> str: ...
def encode(document: Mapping[str, Any], *, strict: bool = False) -> bytes: ...
def decode(data: bytes) -> Document: ...
def cancelled_writes_ended() -> Awaitable[None]: ...
def _reset_after_fork() -> None: ...
def _shutdown() -> None: ...
