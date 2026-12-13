"""The exception hierarchy. Every bsonic error derives from :class:`BsonicError`.

The classes are defined in the native module and re-exported here, so tracebacks show
``bsonic.errors.DuplicateKeyError`` and :mod:`pickle` finds them.

Every error has ``.retryable`` (whether the same call may succeed when made again: network
failures, failovers, time limits; the driver already retried a retryable read or write once;
never an error that says that a write was applied, such as a :class:`WriteConcernError`),
``.message`` and, when it comes from a call, ``.operation`` (``"insert_one"``). Errors the server
returned also carry ``.code`` (``11000``), ``.code_name`` (``"DuplicateKey"``), ``.labels`` (error
labels such as ``"RetryableWriteError"``) and ``.details`` (the server's ``errInfo``).

::

    BsonicError
    ├── ConfigurationError          invalid client configuration or connection string
    │   ├── UnsupportedTopologyError transactions, snapshot reads or change streams on a standalone server
    │   └── MissingIndexError       indexes a model declares are missing from its collection (.missing)
    ├── ValidationError             an invalid request or value, refused before it is sent (.errors)
    │   ├── InvalidDocumentError    a value that cannot be stored as BSON
    │   ├── DocumentTooLargeError   a document or update over the 16 MiB a server stores
    │   └── DocumentDecodeError     a stored document that does not fit its model (.model, .id)
    │       └── ChangeDecodeError   a change of a model's change stream that does not decode (.resume_token)
    ├── DocumentNotFoundError       no document of the model has the id (.model, .id)
    │   └── GridFSFileNotFoundError no file of a GridFS bucket has the id or the name (.bucket, .id, .filename)
    ├── ServerError                 MongoDB refused the operation
    │   ├── ConditionalCheckFailedError a write of one document whose condition did not hold (.document)
    │   │   ├── DocumentAlreadyExistsError create() of an id that is taken
    │   │   ├── VersionConflictError another writer changed the document since it was read (.expected_version)
    │   │   ├── UniqueConstraintError a unique index of the model refused the value (.field, .fields, .index, .value)
    │   │   └── ReferencedError     a delete refused by a reference's on_delete="deny" (.model, .field, .target)
    │   ├── IndexConflictError      an index exists with other keys or options than a model declares (.index)
    │   ├── CommandError            a command failed
    │   ├── WriteError              a write was refused (.index in an insert_many)
    │   │   ├── DuplicateKeyError   (.index_name, .key_pattern, .key_value)
    │   │   └── BulkWriteError      (.write_errors, .write_concern_error, .inserted)
    │   ├── WriteConcernError       applied, but not acknowledged as the write concern asks
    │   ├── TransactionCanceledError a write of client.transaction() failed (.cancellation_reasons, .errors)
    │   └── TransactionConflictError MongoDB aborted a transaction on every attempt (retryable)
    ├── NetworkError                the connection failed
    │   └── ServerSelectionError    no suitable server within server_selection_timeout
    ├── OperationTimeoutError       the server's time limit or the client's timeout
    ├── BatchWriteError             writes of a batch failed, each with its error (.failed, .unsent, .result)
    ├── ChangeStreamInvalidatedError a model's change stream ended: its collection was dropped (.resume_token)
    ├── GridFSCorruptFileError      a GridFS file whose chunks do not fit its files document (.id, .n)
    ├── WriteOutcomeUnknownError    a write or a commit whose outcome is unknown (not retryable)
    ├── AuthenticationError         the server refused the credentials
    ├── InvalidResponseError        a reply bsonic cannot read
    ├── ShutdownError               the client is closed or the interpreter is exiting
    ├── UnsupportedFeatureError     (also a NotImplementedError) what the in-memory MongoDB does not implement
    ├── InvalidCursorError          (also a ValueError) a cursor that after() refuses: not a page's, or of another order
    ├── FieldNotLoadedError         (also an AttributeError) a field that a partial read left out
    └── RefNotFetchedError          (also a LookupError) the value of a reference nothing fetched

Validation errors carry ``.errors``, a :class:`FieldError` for each problem (its path, such as
``"address.city"`` or ``"tags[2]"``, and what is wrong): each field of a model that failed, or the
one problem that an error such as :class:`InvalidDocumentError` or :class:`DocumentTooLargeError`
names (at ``"__model__"`` when it is the whole document's or request's). bsonic's messages never quote
document values or ids other than an ``ObjectId`` ``_id`` (never personal data), and show the keys of
dicts as ``[…]`` (``labels[…]``): errors carry them as attributes (``.id``, ``.document``,
``.errors``). An exception that the application's own code raised (a discriminator function's, or a
codec's other than a ``ValueError`` or a ``TypeError``) is named by its class, and is the error's
``__cause__``: a traceback (``logger.exception()``, an error tracker) prints it, text and all, so
keep values out of the text of such exceptions, or log these errors without their chain. Errors the server
returned keep its message, which may quote them (the ``_id`` of a document an update cannot apply
to). :class:`DuplicateKeyError` names the index and its fields; the duplicated key is in ``.key_value``
(when the server's reply reaches bsonic: updates and replacements; for inserts and the writes of a
batch the driver keeps only the index name).
"""

from __future__ import annotations

import copyreg
import pickle
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from bsonic._core import (
    AuthenticationError,
    BsonicError,
    BulkWriteError,
    CommandError,
    ConfigurationError,
    DocumentTooLargeError,
    DuplicateKeyError,
    InvalidDocumentError,
    InvalidResponseError,
    NetworkError,
    OperationTimeoutError,
    ServerError,
    ServerSelectionError,
    ShutdownError,
    TransactionConflictError,
    UnsupportedFeatureError,
    UnsupportedTopologyError,
    ValidationError,
    WriteConcernError,
    WriteError,
    WriteOutcomeUnknownError,
)
from bsonic.results import BatchWriteResult

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bsonic.indexes import IndexEntry

__all__ = [
    "AuthenticationError",
    "BatchWrite",
    "BatchWriteError",
    "BsonicError",
    "BulkWriteError",
    "CancellationReason",
    "ChangeDecodeError",
    "ChangeStreamInvalidatedError",
    "CollectionMismatchError",
    "CommandError",
    "ConditionalCheckFailedError",
    "ConfigurationError",
    "DocumentAlreadyExistsError",
    "DocumentDecodeError",
    "DocumentNotFoundError",
    "DocumentTooLargeError",
    "DuplicateKeyError",
    "FailedWrite",
    "FieldError",
    "FieldNotLoadedError",
    "GridFSCorruptFileError",
    "GridFSFileNotFoundError",
    "IndexConflictError",
    "InvalidCursorError",
    "InvalidDocumentError",
    "InvalidResponseError",
    "MissingIndexError",
    "NetworkError",
    "OperationTimeoutError",
    "RefNotFetchedError",
    "ReferencedError",
    "ServerError",
    "ServerSelectionError",
    "ShutdownError",
    "TransactionCanceledError",
    "TransactionConflictError",
    "UniqueConstraintError",
    "UnsupportedFeatureError",
    "UnsupportedTopologyError",
    "ValidationError",
    "VersionConflictError",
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

# What errors raised in Python have of the attributes the core sets on its own errors.
BsonicError.retryable = False
BsonicError.operation = None
ServerError.code = None
ServerError.code_name = None
ServerError.labels = ()
ServerError.details = None


@dataclass(frozen=True, slots=True)
class FieldError:
    """One problem that validation found.

    Attributes:
        path: Where the problem is: a field's name (``"email"``), a path into it
            (``"address.city"``, ``"tags[2]"``, ``"labels['de']"``, ``"labels[…]"`` where a
            message hides a key), or ``"__model__"`` for a model validator's or the whole
            document's (a document too large).
        message: What is wrong and what is allowed.
        value: The offending value, when known (left out of ``str()`` and ``repr()``: values may be
            personal data, and messages end up in logs).
    """

    path: str
    message: str
    value: Any = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:
        return problem_text(self.path, self.message)

    def __reduce__(self) -> tuple[Any, ...]:
        # The error crosses process boundaries (multiprocessing, task queues) with its field
        # errors also when the offending value does not pickle: the pickle leaves it out then.
        value = self.value
        try:
            pickle.dumps(value)
        except Exception:  # noqa: BLE001 - whatever does not pickle
            value = None
        return (FieldError, (self.path, self.message, value))


def problem_text(path: str, message: str) -> str:
    """A problem as messages show it: ``path: message``, a model validator's without ``__model__``.

    ``"__model__"`` (a model validator of the document itself) shows the message alone, and
    ``"slot.__model__"`` (one of an embedded document) the document's path.
    """
    if path == "__model__":
        return message
    if path.endswith(".__model__"):
        return f"{path.removesuffix('.__model__')}: {message}"
    return f"{path}: {message}"


class _Problems:
    """``ValidationError.errors``: what set it (model validation), or else the error's own problem.

    An error that nothing gave field errors (an ``InvalidDocumentError`` of the encoder, a
    ``DocumentTooLargeError``, a refused argument) lists the one problem it names, so that a
    handler that answers with ``.errors`` always has a reason: at the path the encoder found it at
    (``_field``), or at ``"__model__"`` (the whole document or request), with the message.
    """

    def __get__(self, error: BaseException | None, owner: type | None = None) -> tuple[FieldError, ...]:
        if error is None:
            return ()
        state = vars(error)
        found = state.get("errors")
        if found is None:
            path, problem = state.get("_field") or ("__model__", getattr(error, "message", None) or str(error))
            found = (FieldError(path, problem),)
        return found

    def __set__(self, error: BaseException, value: Sequence[FieldError]) -> None:
        vars(error)["errors"] = tuple(value)


ValidationError.errors = _Problems()  # pyrefly: ignore[bad-assignment]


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


class ChangeDecodeError(DocumentDecodeError):
    """A change of a model's change stream whose document (or update) does not fit the model.

    The stream goes on after it: store ``.resume_token`` to resume after it, or read on. A change
    of a subclass's stream that carries no document to tell its entity by (an image that expired,
    an ``"update_lookup"`` that found the document deleted) raises it too.

    Attributes:
        resume_token: The token to resume after this change (``resume_after=``).
        model: The model class the document was read as.
        id: The id of the changed document, when known.
        errors: A :class:`FieldError` for each field that does not fit.
    """

    def __init__(
        self,
        message: str,
        *,
        resume_token: Any = None,
        model: type | None = None,
        id: Any = None,
        errors: Sequence[FieldError] = (),
    ) -> None:
        super().__init__(message, model=model, id=id, errors=errors)
        self.resume_token = resume_token


class ChangeStreamInvalidatedError(BsonicError):
    """A model's change stream ended: its collection (or database) was dropped or renamed.

    Go on after the invalidation with ``watch(start_after=error.resume_token)``, which works on
    the collection created again.

    Attributes:
        resume_token: The token of the invalidation, for ``start_after=``.
    """

    def __init__(self, message: str, *, resume_token: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.resume_token = resume_token


class FieldNotLoadedError(BsonicError, AttributeError):
    """A field without a value: a partial read left it out, or bsonic sets it on the first write.

    It is an ``AttributeError``, so ``getattr(user, "email", None)`` and ``hasattr()`` work.
    """


class InvalidCursorError(BsonicError, ValueError):
    """``after()`` was given something that is not the cursor of a page of the query's order.

    A read of the query (``page()``, ``all()``, ...) raises it too for a cursor whose values are
    too deep for the filter the query sends. A cursor that a client sends back (a ``?cursor=``
    parameter) is input: catch this error around ``after()`` and the read, and answer 400. It is a
    ``ValueError``, so code that caught that keeps working. The message never holds the cursor.
    """


class RefNotFetchedError(BsonicError, LookupError):
    """``ref.value`` of a reference that nothing fetched: reading the value never reads the database.

    Fetch it first: ``await order.customer.fetch()``, or the references of many instances at once
    with :func:`bsonic.fetch_refs`. ``ref.fetched`` tells whether a reference holds its value.
    """


class DocumentNotFoundError(BsonicError):
    """No document of the model has the id: ``get_or_raise()``, ``refresh()``, and writes that need one.

    The message names the model, never the id, except the one of a required reference field of
    ``bsonic.strawberry``'s ``refs=`` whose document is gone: that message goes to the GraphQL client,
    which can read the id from the reference anyway.

    Attributes:
        model: The model class.
        id: The id looked for.
    """

    def __init__(self, message: str, *, model: type | None = None, id: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.model = model
        self.id = id


class GridFSFileNotFoundError(DocumentNotFoundError):
    """No file of a GridFS bucket has the id, or the name (and revision), a call looked for.

    It is a :class:`DocumentNotFoundError`: the files document is not found. The message names the
    bucket, never the id or the name.

    Attributes:
        bucket: The bucket's name.
        id: The id looked for (``None``: a name was).
        filename: The name looked for (``None``: an id was).
        revision: The revision looked for (``None``: every revision of the name, or an id).
    """

    def __init__(
        self,
        message: str,
        *,
        bucket: str | None = None,
        id: Any = None,
        filename: str | None = None,
        revision: int | None = None,
    ) -> None:
        super().__init__(message, id=id)
        self.bucket = bucket
        self.filename = filename
        self.revision = revision


class GridFSCorruptFileError(BsonicError):
    """A stored GridFS file that cannot be read: its chunks do not fit its files document.

    A chunk is missing, comes out of order, or is not the size the files document's ``length``
    and ``chunkSize`` give it, or the files document itself cannot be read. The message says which
    chunk and what is wrong, never what it holds.

    Attributes:
        id: The file's id.
        n: The number of the chunk (from 0; ``None``: the files document).
    """

    def __init__(self, message: str, *, id: Any = None, n: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.id = id
        self.n = n


class ConditionalCheckFailedError(ServerError):
    """A write of one document was refused because its condition did not hold.

    ``condition=`` of ``save()``, ``update()`` and ``delete()`` raises it as itself; the version of
    a versioned model raises :class:`VersionConflictError`, and an id that ``create()`` finds taken
    :class:`DocumentAlreadyExistsError`. Catching it catches every refused write of one document.

    Attributes:
        document: The document as stored when the write was refused, an instance of the model
            (``None`` when it could not be read).
    """

    def __init__(self, message: str, *, document: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.document = document


class DocumentAlreadyExistsError(ConditionalCheckFailedError):
    """``create()`` of a document whose id another document has (``put()`` replaces it instead).

    It keeps the server's error code (``11000``) and labels. ``.document`` is ``None``: the stored
    document is not read.

    Attributes:
        id: The id that is taken.
    """

    def __init__(self, message: str, *, id: Any = None) -> None:
        super().__init__(message)
        self.id = id


class VersionConflictError(ConditionalCheckFailedError):
    """Another writer changed the document since the instance was read (its version is not the one read).

    ``refresh()`` the instance, apply the change again and save it.

    Attributes:
        expected_version: The version the instance read.
        document: The document as stored now, an instance of the model.
    """

    def __init__(self, message: str, *, expected_version: str | None = None, document: Any = None) -> None:
        super().__init__(message, document=document)
        self.expected_version = expected_version


class UniqueConstraintError(ConditionalCheckFailedError):
    """A write that a unique index of the model refused: another document has the value.

    The message names the model, the fields and the index, never the value, which is in
    ``.value``. It keeps the server's error code (``11000``) and labels; ``.document`` is ``None``.

    Attributes:
        model: The model class.
        field: The field of a single-field index (``"email"``), else ``None``.
        fields: The fields of the index, as the model names them (``"address.city"``), in order.
        index: The index's name.
        value: The value that is taken, as the server reported it: of the field for a
            single-field index, else a dict by field; ``None`` when the server did not report it.
    """

    def __init__(
        self,
        message: str,
        *,
        model: type | None = None,
        fields: tuple[str, ...] = (),
        index: str | None = None,
        value: Any = None,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.fields = tuple(fields)
        self.field = self.fields[0] if len(self.fields) == 1 else None
        self.index = index
        self.value = value


class ReferencedError(ConditionalCheckFailedError):
    """A delete refused because documents refer to what it deletes, and their field says ``on_delete="deny"``.

    Nothing was deleted: the rules run in a transaction with the delete, which this aborts. It
    names the model and the field that refer, never an id or a value: delete or change those
    documents first. It is also raised when a cascade of ``on_delete="cascade"`` goes deeper than
    bsonic follows (``.field`` is then the field it stopped at).

    Attributes:
        model: The model whose documents refer to the deleted one (``Book``).
        field: Its field that refers (``"author"``).
        target: The model of the deleted document (``Author``).
    """

    def __init__(
        self, message: str, *, model: type | None = None, field: str | None = None, target: type | None = None
    ) -> None:
        super().__init__(message)
        self.model = model
        self.field = field
        self.target = target


class IndexConflictError(ServerError):
    """An index of a model's collection exists with other keys or options than the model declares.

    ``client.ensure_indexes()`` raises it before it changes anything, naming the index and what
    differs; MongoDB raises it too when an index cannot be created beside one that exists.

    Attributes:
        collection: The collection's full name (``"app.users"``).
        index: The index's name.
    """

    def __init__(self, message: str, *, collection: str | None = None, index: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.collection = collection
        self.index = index


class MissingIndexError(ConfigurationError):
    """Indexes that models declare are missing from their collections (``client.verify_indexes()``).

    A unique or TTL index that was never built leaves ``unique=True`` unenforced or documents
    never expiring, without any other sign: ``verify_indexes()`` raises this at start-up instead,
    naming each model and index. ``ensure_indexes()`` builds them (a deployment step).

    Attributes:
        missing: The indexes, as :class:`~bsonic.IndexEntry` (collection, name and keys).
        collection: The collection of the first one (``"app.users"``).
        index: The name of the first one.
    """

    def __init__(self, message: str, *, missing: Sequence[IndexEntry] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.missing = tuple(missing)
        self.collection = self.missing[0].collection if self.missing else None
        self.index = self.missing[0].name if self.missing else None


class CollectionMismatchError(ConfigurationError):
    """A model's collection is not what it declares: a view or a time series collection missing or different.

    ``client.ensure_indexes()`` raises it before it changes anything, for what MongoDB cannot
    change (a collection of another kind under the name; a time series collection's time or meta
    field, a finer granularity, a shorter bucket span), and for what only ``modify=True`` changes
    (a view's source or pipeline; a time series collection's expiry, a coarser granularity, a
    longer bucket span); ``client.verify_indexes()`` raises it at start-up when a declared view or
    time series collection is missing or differs.

    Attributes:
        collection: The collection's full name (``"app.active_products"``).
        options: What differs: ``"missing"``, ``"type"`` (a collection of another kind), a view's
            ``"viewOn"`` and ``"pipeline"``, a time series collection's ``"timeField"``,
            ``"metaField"``, ``"granularity"``, ``"bucketMaxSpanSeconds"`` and
            ``"expireAfterSeconds"``.
    """

    def __init__(self, message: str, *, collection: str | None = None, options: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.collection = collection
        self.options = tuple(options)


@dataclass(frozen=True, slots=True)
class BatchWrite:
    """One write of a batch: what it does, and to which instance or id.

    Attributes:
        kind: ``"create"``, ``"put"``, ``"save"``, ``"update"`` or ``"delete"``: the method that
            queued it.
        target: The instance, or the id of a delete by id.
        model: The model class.
    """

    kind: Literal["create", "put", "save", "update", "delete"]
    target: Any
    model: type


@dataclass(frozen=True, slots=True)
class FailedWrite(BatchWrite):
    """A write of a batch that failed, and why.

    Attributes:
        error: Its error, as the same write of one document raises it
            (:class:`UniqueConstraintError`, :class:`VersionConflictError`, ...), or
            :class:`WriteOutcomeUnknownError` when its request was sent and its answer lost.
    """

    error: BsonicError


class BatchWriteError(BsonicError):
    """Writes of a batch failed; the others were made.

    Batches are not atomic: the writes that succeeded stay written, and bound their instances
    and ran their ``after_*`` hooks. Nothing is sent again by itself.

    Attributes:
        failed: Each write that failed, with its error, in the order of the batch.
        unsent: The writes an ordered batch did not send after the first that failed, or that
            no server could be found for: sending them again is safe.
        result: What the batch wrote.
        write_concern_error: A :class:`WriteConcernError` when the writes were applied but not
            acknowledged as the write concern asks, else ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        failed: Sequence[FailedWrite] = (),
        unsent: Sequence[BatchWrite] = (),
        result: BatchWriteResult | None = None,
        write_concern_error: WriteConcernError | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.failed = tuple(failed)
        self.unsent = tuple(unsent)
        self.result = result if result is not None else BatchWriteResult()
        self.write_concern_error = write_concern_error


#: What a write of a cancelled transaction did, as :class:`CancellationReason` says: ``"None"``
#: (it did not fail; it was undone with the rest), ``"NotSent"`` (it came after the write that
#: failed), ``"ConditionalCheckFailed"`` (its document did not meet its condition or version, or
#: was gone), ``"DuplicateKey"`` (a unique index refused it), or the code name of MongoDB's error.
type CancellationCode = str


@dataclass(frozen=True, slots=True)
class CancellationReason:
    """Why a write of a cancelled transaction (``client.transaction()``) failed, or that it did not.

    Attributes:
        index: The write's position in the transaction (in the order it was registered).
        operation: What the write was: ``"update Account"``, ``"check Account"``, ...
        code: ``"None"`` (it did not fail), ``"NotSent"`` (it came after the one that failed),
            ``"ConditionalCheckFailed"``, ``"DuplicateKey"``, or the code name of MongoDB's
            error.
        error: The error the same write of one document would raise
            (:class:`VersionConflictError`, :class:`UniqueConstraintError`,
            :class:`DocumentNotFoundError`, ...), or ``None`` when it did not fail.
        target: The instance written, or the id of a write by id (left out of ``repr()``).
    """

    index: int
    operation: str
    code: CancellationCode
    error: BsonicError | None = None
    target: Any = field(default=None, repr=False, compare=False)

    @property
    def failed(self) -> bool:
        """Whether this write failed (and cancelled the transaction)."""
        return self.code not in ("None", "NotSent")


class TransactionCanceledError(ServerError):
    """A write of a transaction (``client.transaction()``) failed: the transaction was aborted.

    Nothing was applied. A write's condition or version did not hold, its document was gone, or
    MongoDB refused it (a unique index). ``.cancellation_reasons`` has one entry per write, and
    ``.errors`` the error of each that failed, as the same write of one document raises it.

    Attributes:
        cancellation_reasons: A :class:`CancellationReason` for each write of the transaction.
        errors: The errors of the writes that failed (:class:`VersionConflictError`, ...).
    """

    def __init__(
        self,
        message: str,
        *,
        cancellation_reasons: Sequence[CancellationReason] = (),
        errors: Sequence[BsonicError] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.cancellation_reasons = tuple(cancellation_reasons)
        self.errors = tuple(errors)
