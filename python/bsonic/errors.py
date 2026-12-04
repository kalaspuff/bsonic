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
    ├── ValidationError             an invalid request or value, refused before it is sent (.errors)
    │   ├── InvalidDocumentError    a value that cannot be stored as BSON
    │   └── DocumentDecodeError     a stored document that does not fit its model (.model, .id)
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
    ├── ShutdownError               the client is closed or the interpreter is exiting
    └── FieldNotLoadedError         (also an AttributeError) a field that a partial read left out

Validation errors of models carry ``.errors``, a :class:`FieldError` for each field that failed (its
path, such as ``"address.city"`` or ``"tags[2]"``, and what is wrong). Messages never quote document
values. :class:`DuplicateKeyError` names the index and its fields;
the duplicated key is in ``.key_value`` (when the server's reply reaches bsonic: updates and
replacements; for inserts the driver keeps only the index name).
"""

from __future__ import annotations

import copyreg
import pickle
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "AuthenticationError",
    "BsonicError",
    "BulkWriteError",
    "CommandError",
    "ConfigurationError",
    "DocumentDecodeError",
    "DuplicateKeyError",
    "FieldError",
    "FieldNotLoadedError",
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


@dataclass(frozen=True, slots=True)
class FieldError:
    """One problem that validation found.

    Attributes:
        path: Where the problem is: a field's name (``"email"``), a path into it
            (``"address.city"``, ``"tags[2]"``, ``"labels['de']"``), or ``"__model__"`` for a model
            validator's.
        message: What is wrong and what is allowed.
        value: The offending value, when known (left out of ``str()`` and ``repr()``: values may be
            personal data, and messages end up in logs).
    """

    path: str
    message: str
    value: Any = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"

    def __reduce__(self) -> tuple[Any, ...]:
        # The error crosses process boundaries (multiprocessing, task queues) with its field
        # errors also when the offending value does not pickle: the pickle leaves it out then.
        value = self.value
        try:
            pickle.dumps(value)
        except Exception:  # noqa: BLE001 - whatever does not pickle
            value = None
        return (FieldError, (self.path, self.message, value))


# Model validation sets `.errors` on the errors it raises; others have none.
ValidationError.errors = ()


def validation_error(message: str, errors: Sequence[FieldError] = ()) -> ValidationError:
    """A :class:`ValidationError` with ``.errors``."""
    error = ValidationError(message)
    error.errors = tuple(errors)
    return error


class DocumentDecodeError(ValidationError):
    """A stored document does not fit its model: a value of another type, a required field missing.

    Decoding is exact (a stored ``2.5`` never becomes the ``int`` 2): the message names the model,
    the fields and the stored BSON types, never the values.

    Attributes:
        model: The model class the document was read as.
        id: The document's ``_id``, when it has one.
        errors: A :class:`FieldError` for each field that does not fit.
    """

    def __init__(
        self, message: str, *, model: type | None = None, id: Any = None, errors: Sequence[FieldError] = ()
    ) -> None:
        super().__init__(message)
        self.message = message
        self.model = model
        self.id = id
        self.errors = tuple(errors)


class FieldNotLoadedError(BsonicError, AttributeError):
    """A field without a value: a partial read left it out, or bsonic sets it on the first write.

    It is an ``AttributeError``, so ``getattr(user, "email", None)`` and ``hasattr()`` work.
    """
