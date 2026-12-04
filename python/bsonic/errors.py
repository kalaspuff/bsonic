"""The exception hierarchy. Every bsonic error derives from :class:`BsonicError`.

The classes are defined in the native module and re-exported here, so tracebacks show
``bsonic.errors.DuplicateKeyError`` and :mod:`pickle` finds them.

Every error has ``.retryable`` (whether the same call may succeed when made again: network
failures, failovers, time limits; the driver already retried a retryable read or write once),
``.message`` and, when it comes from a call, ``.operation`` (``"insert_one"``). Errors the server
returned also carry ``.code`` (``11000``), ``.code_name`` (``"DuplicateKey"``), ``.labels`` (error
labels such as ``"RetryableWriteError"``) and ``.details`` (the server's ``errInfo``).

::

    BsonicError
    ├── ConfigurationError          invalid client configuration or connection string
    │   └── UnsupportedTopologyError transactions, snapshot reads or change streams on a standalone server
    ├── ValidationError             an invalid request, refused before it is sent
    │   └── InvalidDocumentError    a value that cannot be stored as BSON
    ├── ServerError                 MongoDB refused the operation
    │   ├── CommandError            a command failed
    │   ├── WriteError              a write was refused (.index in an insert_many)
    │   │   ├── DuplicateKeyError   (.index_name, .key_pattern, .key_value)
    │   │   └── BulkWriteError      (.write_errors, .write_concern_error, .inserted)
    │   ├── WriteConcernError       applied, but not acknowledged as the write concern asks
    │   └── TransactionConflictError MongoDB aborted a transaction on every attempt (retryable)
    ├── NetworkError                the connection failed
    │   └── ServerSelectionError    no suitable server within server_selection_timeout
    ├── OperationTimeoutError       the server's time limit or the client's timeout
    ├── WriteOutcomeUnknownError    a commit whose outcome is unknown (not retryable)
    ├── AuthenticationError         the server refused the credentials
    ├── InvalidResponseError        a reply bsonic cannot read
    └── ShutdownError               the client is closed or the interpreter is exiting

Messages never quote document values. :class:`DuplicateKeyError` names the index and its fields;
the duplicated key is in ``.key_value`` (when the server's reply reaches bsonic: updates and
replacements; for inserts the driver keeps only the index name).
"""

from __future__ import annotations

import copyreg
from typing import Any

from bsonic._core import (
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

__all__ = [
    "AuthenticationError",
    "BsonicError",
    "BulkWriteError",
    "CommandError",
    "ConfigurationError",
    "DuplicateKeyError",
    "InvalidDocumentError",
    "InvalidResponseError",
    "NetworkError",
    "OperationTimeoutError",
    "ServerError",
    "ServerSelectionError",
    "ShutdownError",
    "TransactionConflictError",
    "UnsupportedTopologyError",
    "ValidationError",
    "WriteConcernError",
    "WriteError",
    "WriteOutcomeUnknownError",
]


def _reduce_error(error: BaseException) -> tuple[Any, ...]:
    # An error crosses process boundaries (multiprocessing, task queues) as itself. Unpickling
    # creates it without calling its constructor (an application's subclass may take more
    # arguments than the message) and restores its attributes (.code, .key_value, ...): plain
    # values and decoded documents, which pickle. ``copy.copy`` and ``copy.deepcopy`` use it too.
    return (copyreg.__newobj__, (type(error), *error.args), vars(error))  # pyrefly: ignore[missing-attribute]


# Every bsonic error derives from the native base class.
setattr(BsonicError, "__reduce__", _reduce_error)  # noqa: B010
