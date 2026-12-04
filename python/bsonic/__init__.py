"""bsonic: a typed, async MongoDB ORM for Python, powered by a Rust core.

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

# Public submodules: `from x import m as m` makes type checkers see `bsonic.errors` and the
# others after `import bsonic`; `from bsonic.errors import ...` alone does not.
from bsonic import attributes as attributes
from bsonic import batch as batch
from bsonic import change_stream as change_stream
from bsonic import client as client
from bsonic import codecs as codecs
from bsonic import collection as collection
from bsonic import concerns as concerns
from bsonic import cursor as cursor
from bsonic import database as database
from bsonic import errors as errors
from bsonic import events as events
from bsonic import expressions as expressions
from bsonic import indexes as indexes
from bsonic import middleware as middleware
from bsonic import models as models
from bsonic import query as query
from bsonic import repository as repository
from bsonic import results as results
from bsonic import session as session
from bsonic import telemetry as telemetry
from bsonic import testing as testing
from bsonic import types as types
from bsonic._core import __version__ as __version__
from bsonic.attributes import created_at, field, id_field, ttl, updated_at, version
from bsonic.batch import BatchWriter
from bsonic.change_stream import (
    ChangeStream,
    FullDocument,
    FullDocumentBeforeChange,
    RawBatchChangeStream,
    ResumeToken,
)
from bsonic.client import Client, Compressor
from bsonic.codecs import Codec, UUIDCodec
from bsonic.collection import Collection, Filter, Index, IndexKeys, Projection, Sort
from bsonic.collection import Document as DocumentDict
from bsonic.concerns import ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
from bsonic.cursor import Cursor, RawBatch, RawBatchCursor
from bsonic.database import Database
from bsonic.errors import (
    AuthenticationError,
    BatchWrite,
    BatchWriteError,
    BsonicError,
    BulkWriteError,
    CommandError,
    ConditionalCheckFailedError,
    ConfigurationError,
    DocumentAlreadyExistsError,
    DocumentDecodeError,
    DocumentNotFoundError,
    DuplicateKeyError,
    FailedWrite,
    FieldError,
    FieldNotLoadedError,
    IndexConflictError,
    InvalidDocumentError,
    InvalidResponseError,
    NetworkError,
    OperationTimeoutError,
    ServerError,
    ServerSelectionError,
    ShutdownError,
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
from bsonic.expressions import (
    Attr,
    Condition,
    F,
    Path,
    RawPipeline,
    SortKey,
    UpdateAction,
    and_,
    not_,
    or_,
    path,
    raw_filter,
    raw_pipeline,
    raw_update,
)
from bsonic.indexes import IndexEntry, IndexReport, ShardKey, desc, hashed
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
    undeclared,
    upgrade,
    validator,
)
from bsonic.query import DecodeErrorPolicy, Page, Query, QueryCursor
from bsonic.repository import Repository
from bsonic.results import (
    BatchWriteResult,
    DeleteResult,
    InsertManyResult,
    InsertOneResult,
    MetricsSnapshot,
    OperationMetrics,
    OperationRecord,
    PoolMetrics,
    ServerVersion,
    UpdateResult,
)
from bsonic.session import Session, TransactionReadConcern
from bsonic.telemetry import Collector, Telemetry, collect
from bsonic.types import Binary, Code, Int64, JsonValue, MaxKey, MinKey, ObjectId, Regex, Timestamp

__all__ = [
    "Attr",
    "AuthenticationError",
    "BatchWrite",
    "BatchWriteError",
    "BatchWriteResult",
    "BatchWriter",
    "Binary",
    "BsonicError",
    "BulkWriteError",
    "CallNext",
    "ChangeStream",
    "Client",
    "Code",
    "Codec",
    "Collection",
    "Collector",
    "CommandError",
    "Compressor",
    "Condition",
    "ConditionalCheckFailedError",
    "ConfigurationError",
    "Cursor",
    "Database",
    "DecodeErrorPolicy",
    "DeleteResult",
    "Document",
    "DocumentAlreadyExistsError",
    "DocumentDecodeError",
    "DocumentDict",
    "DocumentNotFoundError",
    "DuplicateKeyError",
    "Event",
    "EventHook",
    "EventKind",
    "F",
    "FailedWrite",
    "FieldError",
    "FieldNotLoadedError",
    "Filter",
    "FullDocument",
    "FullDocumentBeforeChange",
    "Index",
    "IndexConflictError",
    "IndexEntry",
    "IndexKeys",
    "IndexReport",
    "InsertManyResult",
    "InsertOneResult",
    "Int64",
    "InvalidDocumentError",
    "InvalidResponseError",
    "JsonValue",
    "LoggingConfig",
    "MaxKey",
    "MetricsSnapshot",
    "Middleware",
    "MinKey",
    "Model",
    "NetworkError",
    "ObjectId",
    "OperationMetrics",
    "OperationRecord",
    "OperationTimeoutError",
    "Page",
    "Path",
    "PoolMetrics",
    "Projection",
    "Query",
    "QueryCursor",
    "RawBatch",
    "RawBatchChangeStream",
    "RawBatchCursor",
    "RawPipeline",
    "ReadConcern",
    "ReadPreference",
    "ReadPreferenceMode",
    "Regex",
    "Repository",
    "Request",
    "Response",
    "ResumeToken",
    "ServerError",
    "ServerSelectionError",
    "ServerVersion",
    "Session",
    "ShardKey",
    "ShutdownError",
    "Sort",
    "SortKey",
    "Telemetry",
    "Timestamp",
    "TransactionConflictError",
    "TransactionReadConcern",
    "UUIDCodec",
    "UniqueConstraintError",
    "UnsupportedFeatureError",
    "UnsupportedTopologyError",
    "UpdateAction",
    "UpdateResult",
    "ValidationError",
    "VersionConflictError",
    "WriteConcern",
    "WriteConcernError",
    "WriteError",
    "WriteOutcomeUnknownError",
    "__version__",
    "after_delete",
    "after_load",
    "after_save",
    "after_update",
    "and_",
    "before_delete",
    "before_save",
    "before_update",
    "collect",
    "created_at",
    "desc",
    "field",
    "hashed",
    "id_field",
    "not_",
    "or_",
    "path",
    "raw_filter",
    "raw_pipeline",
    "raw_update",
    "ttl",
    "undeclared",
    "updated_at",
    "upgrade",
    "validator",
    "version",
]
