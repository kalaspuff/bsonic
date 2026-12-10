"""bsonic: a typed, async MongoDB ODM for Python, powered by a Rust core.

Quick start::

    import bsonic


    async def main() -> None:
        async with bsonic.Client("mongodb://localhost:27017") as client:
            users = client["app"]["users"]
            await users.create_index("email", unique=True)
            await users.insert_one({"email": "ada@example.com", "name": "Ada"})
            async for user in users.find({"name": {"$eq": "Ada"}}, sort={"email": 1}):
                print(user["_id"], user["email"])

Models declare a collection's documents, typed::

    from bsonic import Attr, field


    class User(bsonic.Model, collection="users"):
        email: Attr[str] = field(unique=True)
        name: Attr[str]
        age: Attr[int | None] = field(default=None, ge=0)

See the README and ``docs/`` for what exists so far.
"""

from __future__ import annotations

import importlib.util
from typing import TYPE_CHECKING, Any

# Public submodules: `from x import m as m` makes type checkers see `bsonic.errors` and the
# others after `import bsonic`; `from bsonic.errors import ...` alone does not.
from bsonic import aggregation as aggregation
from bsonic import attributes as attributes
from bsonic import batch as batch
from bsonic import change_stream as change_stream
from bsonic import changes as changes
from bsonic import client as client
from bsonic import codecs as codecs
from bsonic import collection as collection
from bsonic import concerns as concerns
from bsonic import cursor as cursor
from bsonic import database as database
from bsonic import errors as errors
from bsonic import events as events
from bsonic import expr as expr
from bsonic import expressions as expressions
from bsonic import geo as geo
from bsonic import gridfs as gridfs
from bsonic import hooks as hooks
from bsonic import indexes as indexes
from bsonic import middleware as middleware
from bsonic import models as models
from bsonic import query as query
from bsonic import refs as refs
from bsonic import repository as repository
from bsonic import results as results
from bsonic import schema as schema
from bsonic import session as session
from bsonic import telemetry as telemetry
from bsonic import testing as testing
from bsonic import transactions as transactions
from bsonic import types as types
from bsonic._core import __version__ as __version__
from bsonic.aggregation import (
    Accumulator,
    Aggregation,
    AggregationCursor,
    add_to_set,
    avg,
    count,
    first,
    last,
    push,
)

# `bsonic.sum()`, `bsonic.min()` and `bsonic.max()` are accumulators. They are re-exported for type
# checkers (`as`) and left out of `__all__`, so that `from bsonic import *` keeps the builtins.
from bsonic.aggregation import max as max
from bsonic.aggregation import min as min
from bsonic.aggregation import sum as sum
from bsonic.attributes import (
    TTL,
    BinaryOptions,
    ChosenBy,
    CreatedAt,
    Id,
    Indexed,
    OnDelete,
    OnDeleteRule,
    OwnsFiles,
    Stored,
    StoredName,
    StoreNone,
    Unique,
    UpdatedAt,
    UseCodec,
    Version,
    created_at,
    field,
    id_field,
    stored,
    ttl,
    updated_at,
    version,
)
from bsonic.batch import BatchWriter
from bsonic.change_stream import (
    ChangeStream,
    FullDocument,
    FullDocumentBeforeChange,
    RawBatchChangeStream,
    ResumeToken,
)
from bsonic.changes import Change, ModelChangeStream, OperationType, UpdateDescription
from bsonic.client import Client, Compressor, current_client, set_default_client, use
from bsonic.codecs import Codec, EpochMillisCodec, UUIDCodec, register_codec
from bsonic.collection import Collection, Filter, Index, IndexKeys, Projection, Sort
from bsonic.collection import Document as DocumentDict
from bsonic.concerns import ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
from bsonic.cursor import Cursor, RawBatch, RawBatchCursor, RawDocument
from bsonic.database import Database
from bsonic.errors import (
    AuthenticationError,
    BatchWrite,
    BatchWriteError,
    BsonicError,
    BulkWriteError,
    CancellationReason,
    ChangeDecodeError,
    ChangeStreamInvalidatedError,
    CollectionMismatchError,
    CommandError,
    ConditionalCheckFailedError,
    ConfigurationError,
    DocumentAlreadyExistsError,
    DocumentDecodeError,
    DocumentNotFoundError,
    DocumentTooLargeError,
    DuplicateKeyError,
    FailedWrite,
    FieldError,
    FieldNotLoadedError,
    GridFSCorruptFileError,
    GridFSFileNotFoundError,
    IndexConflictError,
    InvalidCursorError,
    InvalidDocumentError,
    InvalidResponseError,
    MissingIndexError,
    NetworkError,
    OperationTimeoutError,
    ReferencedError,
    RefNotFetchedError,
    ServerError,
    ServerSelectionError,
    ShutdownError,
    TransactionCanceledError,
    TransactionConflictError,
    UniqueConstraintError,
    UnsupportedFeatureError,
    UnsupportedTopologyError,
    ValidationError,
    VersionConflictError,
    WriteConcernError,
    WriteError,
    WriteOutcomeUnknownError,
)
from bsonic.events import Event, EventHook, EventKind, LoggingConfig
from bsonic.expr import Expression
from bsonic.expressions import (
    Attr,
    Condition,
    F,
    Path,
    RawPipeline,
    SortKey,
    TextScore,
    UpdateAction,
    and_,
    attr,
    not_,
    or_,
    path,
    raw_filter,
    raw_pipeline,
    raw_update,
    text_score,
    text_search,
)
from bsonic.gridfs import GridFSBucket, GridFSCursor, GridFSDownload, GridFSFile, GridFSUpload
from bsonic.hooks import HookContext
from bsonic.indexes import (
    CollectionEntry,
    IndexEntry,
    IndexLint,
    IndexReport,
    IndexWarning,
    ShardKey,
    TimeSeries,
    declared_models,
    desc,
    geosphere,
    hashed,
    import_models,
    text,
)
from bsonic.middleware import CallNext, Middleware, Request, Response
from bsonic.models import (
    Document,
    Model,
    after_delete,
    after_load,
    after_save,
    after_update,
    before_delete,
    before_save,
    before_update,
    is_stored_validation,
    undeclared,
    upgrade,
    validator,
)
from bsonic.query import DecodeErrorPolicy, Page, Query, QueryCursor
from bsonic.refs import Ref, RefUnion, UnsavedRefWarning, fetch_refs
from bsonic.repository import Repository, changed
from bsonic.results import (
    BatchWriteResult,
    DeleteResult,
    ExecutionPlan,
    ExplainVerbosity,
    InsertManyResult,
    InsertOneResult,
    MetricsSnapshot,
    OperationMetrics,
    OperationRecord,
    PoolMetrics,
    QueryPlan,
    ServerVersion,
    UpdateResult,
)
from bsonic.schema import (
    FieldSchema,
    IndexSchema,
    ModelSchema,
    RefPaths,
    ShardKeySchema,
    TypeSchema,
    ref_paths,
    schema_of,
)
from bsonic.session import Session, SessionTransaction, TransactionReadConcern
from bsonic.telemetry import Collector, Telemetry, collect
from bsonic.transactions import Transaction
from bsonic.types import Binary, Code, Int64, JsonValue, MaxKey, MinKey, ObjectId, Regex, Timestamp

if TYPE_CHECKING:
    from bsonic import strawberry as strawberry
    from bsonic._pydantic import PydanticModel

__all__ = [
    "TTL",
    "Accumulator",
    "Aggregation",
    "AggregationCursor",
    "Attr",
    "AuthenticationError",
    "BatchWrite",
    "BatchWriteError",
    "BatchWriteResult",
    "BatchWriter",
    "Binary",
    "BinaryOptions",
    "BsonicError",
    "BulkWriteError",
    "CallNext",
    "CancellationReason",
    "Change",
    "ChangeDecodeError",
    "ChangeStream",
    "ChangeStreamInvalidatedError",
    "ChosenBy",
    "Client",
    "Code",
    "Codec",
    "Collection",
    "CollectionEntry",
    "CollectionMismatchError",
    "Collector",
    "CommandError",
    "Compressor",
    "Condition",
    "ConditionalCheckFailedError",
    "ConfigurationError",
    "CreatedAt",
    "Cursor",
    "Database",
    "DecodeErrorPolicy",
    "DeleteResult",
    "Document",
    "DocumentAlreadyExistsError",
    "DocumentDecodeError",
    "DocumentDict",
    "DocumentNotFoundError",
    "DocumentTooLargeError",
    "DuplicateKeyError",
    "EpochMillisCodec",
    "Event",
    "EventHook",
    "EventKind",
    "ExecutionPlan",
    "ExplainVerbosity",
    "Expression",
    "F",
    "FailedWrite",
    "FieldError",
    "FieldNotLoadedError",
    "FieldSchema",
    "Filter",
    "FullDocument",
    "FullDocumentBeforeChange",
    "GridFSBucket",
    "GridFSCorruptFileError",
    "GridFSCursor",
    "GridFSDownload",
    "GridFSFile",
    "GridFSFileNotFoundError",
    "GridFSUpload",
    "HookContext",
    "Id",
    "Index",
    "IndexConflictError",
    "IndexEntry",
    "IndexKeys",
    "IndexLint",
    "IndexReport",
    "IndexSchema",
    "IndexWarning",
    "Indexed",
    "InsertManyResult",
    "InsertOneResult",
    "Int64",
    "InvalidCursorError",
    "InvalidDocumentError",
    "InvalidResponseError",
    "JsonValue",
    "LoggingConfig",
    "MaxKey",
    "MetricsSnapshot",
    "Middleware",
    "MinKey",
    "MissingIndexError",
    "Model",
    "ModelChangeStream",
    "ModelSchema",
    "NetworkError",
    "ObjectId",
    "OnDelete",
    "OnDeleteRule",
    "OperationMetrics",
    "OperationRecord",
    "OperationTimeoutError",
    "OperationType",
    "OwnsFiles",
    "Page",
    "Path",
    "PoolMetrics",
    "Projection",
    "Query",
    "QueryCursor",
    "QueryPlan",
    "RawBatch",
    "RawBatchChangeStream",
    "RawBatchCursor",
    "RawDocument",
    "RawPipeline",
    "ReadConcern",
    "ReadPreference",
    "ReadPreferenceMode",
    "Ref",
    "RefNotFetchedError",
    "RefPaths",
    "RefUnion",
    "ReferencedError",
    "Regex",
    "Repository",
    "Request",
    "Response",
    "ResumeToken",
    "ServerError",
    "ServerSelectionError",
    "ServerVersion",
    "Session",
    "SessionTransaction",
    "ShardKey",
    "ShardKeySchema",
    "ShutdownError",
    "Sort",
    "SortKey",
    "StoreNone",
    "Stored",
    "StoredName",
    "Telemetry",
    "TextScore",
    "TimeSeries",
    "Timestamp",
    "Transaction",
    "TransactionCanceledError",
    "TransactionConflictError",
    "TransactionReadConcern",
    "TypeSchema",
    "UUIDCodec",
    "Unique",
    "UniqueConstraintError",
    "UnsavedRefWarning",
    "UnsupportedFeatureError",
    "UnsupportedTopologyError",
    "UpdateAction",
    "UpdateDescription",
    "UpdateResult",
    "UpdatedAt",
    "UseCodec",
    "ValidationError",
    "Version",
    "VersionConflictError",
    "WriteConcern",
    "WriteConcernError",
    "WriteError",
    "WriteOutcomeUnknownError",
    "__version__",
    "add_to_set",
    "after_delete",
    "after_load",
    "after_save",
    "after_update",
    "and_",
    "attr",
    "avg",
    "before_delete",
    "before_save",
    "before_update",
    "changed",
    "collect",
    "count",
    "created_at",
    "current_client",
    "declared_models",
    "desc",
    "fetch_refs",
    "field",
    "first",
    "geosphere",
    "hashed",
    "id_field",
    "import_models",
    "is_stored_validation",
    "last",
    "not_",
    "or_",
    "path",
    "push",
    "raw_filter",
    "raw_pipeline",
    "raw_update",
    "ref_paths",
    "register_codec",
    "schema_of",
    "set_default_client",
    "stored",
    "text",
    "text_score",
    "text_search",
    "ttl",
    "undeclared",
    "updated_at",
    "upgrade",
    "use",
    "validator",
    "version",
]

# `from bsonic import *` imports every name of `__all__`: PydanticModel only with pydantic
# installed (uv add 'bsonic[pydantic]'), where it loads pydantic.
if importlib.util.find_spec("pydantic") is not None:  # pragma: no branch - depends on the environment
    __all__ += ["PydanticModel"]


if not TYPE_CHECKING:
    # Hidden from type checkers, which would type every unknown name of the package as `Any`.

    def __getattr__(name: str) -> Any:
        # PydanticModel imports pydantic: load it only when used (uv add 'bsonic[pydantic]').
        if name == "PydanticModel":
            try:
                from bsonic._pydantic import PydanticModel
            except ImportError as error:  # pragma: no cover - depends on the environment
                raise ImportError("bsonic.PydanticModel needs pydantic: uv add 'bsonic[pydantic]'") from error
            return PydanticModel
        # bsonic.strawberry imports Strawberry: loaded when used (uv add 'bsonic[strawberry]').
        if name == "strawberry":
            return importlib.import_module("bsonic.strawberry")
        raise AttributeError(f"module 'bsonic' has no attribute {name!r}")
