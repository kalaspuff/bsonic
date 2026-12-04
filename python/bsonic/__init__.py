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

This release has the client, databases, collections, cursors, sessions and transactions; the
model layer comes next.
See the README and ``docs/`` for what exists so far.
"""

from __future__ import annotations

# Public submodules: `from x import m as m` makes type checkers see `bsonic.errors` and the
# others after `import bsonic`; `from bsonic.errors import ...` alone does not.
from bsonic import change_stream as change_stream
from bsonic import client as client
from bsonic import collection as collection
from bsonic import cursor as cursor
from bsonic import database as database
from bsonic import errors as errors
from bsonic import events as events
from bsonic import results as results
from bsonic import session as session
from bsonic import types as types
from bsonic._core import __version__ as __version__
from bsonic.change_stream import (
    ChangeStream,
    FullDocument,
    FullDocumentBeforeChange,
    RawBatchChangeStream,
    ResumeToken,
)
from bsonic.client import Client, Compressor, ReadConcern, ReadPreference, WriteConcern
from bsonic.collection import Collection, Document, Filter, Index, IndexKeys, Projection, Sort
from bsonic.cursor import Cursor, RawBatch, RawBatchCursor
from bsonic.database import Database
from bsonic.errors import (
    AuthenticationError,
    BsonicError,
    BulkWriteError,
    CommandError,
    ConfigurationError,
    DuplicateKeyError,
    InvalidDocumentError,
    InvalidResponseError,
    NetworkError,
    OperationTimeoutError,
    ServerError,
    ServerSelectionError,
    ShutdownError,
    TransactionConflictError,
    UnsupportedTopologyError,
    ValidationError,
    WriteConcernError,
    WriteError,
    WriteOutcomeUnknownError,
)
from bsonic.events import Event, EventHook, EventKind, LoggingConfig
from bsonic.results import (
    DeleteResult,
    InsertManyResult,
    InsertOneResult,
    MetricsSnapshot,
    OperationMetrics,
    ServerVersion,
    UpdateResult,
)
from bsonic.session import Session, TransactionReadConcern
from bsonic.types import Binary, Code, Int64, MaxKey, MinKey, ObjectId, Regex, Timestamp

__all__ = [
    "AuthenticationError",
    "Binary",
    "BsonicError",
    "BulkWriteError",
    "ChangeStream",
    "Client",
    "Code",
    "Collection",
    "CommandError",
    "Compressor",
    "ConfigurationError",
    "Cursor",
    "Database",
    "DeleteResult",
    "Document",
    "DuplicateKeyError",
    "Event",
    "EventHook",
    "EventKind",
    "Filter",
    "FullDocument",
    "FullDocumentBeforeChange",
    "Index",
    "IndexKeys",
    "InsertManyResult",
    "InsertOneResult",
    "Int64",
    "InvalidDocumentError",
    "InvalidResponseError",
    "LoggingConfig",
    "MaxKey",
    "MetricsSnapshot",
    "MinKey",
    "NetworkError",
    "ObjectId",
    "OperationMetrics",
    "OperationTimeoutError",
    "Projection",
    "RawBatch",
    "RawBatchChangeStream",
    "RawBatchCursor",
    "ReadConcern",
    "ReadPreference",
    "Regex",
    "ResumeToken",
    "ServerError",
    "ServerSelectionError",
    "ServerVersion",
    "Session",
    "ShutdownError",
    "Sort",
    "Timestamp",
    "TransactionConflictError",
    "TransactionReadConcern",
    "UnsupportedTopologyError",
    "UpdateResult",
    "ValidationError",
    "WriteConcern",
    "WriteConcernError",
    "WriteError",
    "WriteOutcomeUnknownError",
    "__version__",
]
