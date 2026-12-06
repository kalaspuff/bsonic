//! Python exception hierarchy and conversion from core errors.
//!
//! ```text
//! BsonicError                     .retryable .message .operation .code .code_name .labels .details
//! ├── ConfigurationError          invalid client configuration or connection string
//! │   └── UnsupportedTopologyError transactions, snapshot reads or change streams on a standalone server
//! ├── ValidationError             an invalid request, refused before it is sent
//! │   ├── InvalidDocumentError    a value that cannot be stored as BSON
//! │   └── DocumentTooLargeError   a document over the 16 MiB a server stores
//! ├── ServerError                 MongoDB refused the operation
//! │   ├── CommandError            a command failed
//! │   ├── WriteError              .index: a write was refused
//! │   │   ├── DuplicateKeyError   .index_name .key_pattern .key_value
//! │   │   └── BulkWriteError      .write_errors .write_concern_error .inserted (insert_many)
//! │   ├── WriteConcernError       applied, but not acknowledged as the write concern asks
//! │   └── TransactionConflictError a transaction aborted by MongoDB on every attempt (retryable)
//! ├── NetworkError                the connection failed (retryable)
//! │   └── ServerSelectionError    no suitable server within server_selection_timeout
//! ├── OperationTimeoutError       the server's time limit or the client's timeout
//! ├── WriteOutcomeUnknownError    a write sent without an answer (a commit's outcome unknown); not retryable
//! ├── AuthenticationError         the server refused the credentials
//! ├── InvalidResponseError        a reply bsonic cannot read
//! ├── ShutdownError               the client is closed or the interpreter is exiting
//! └── UnsupportedFeatureError     (also a NotImplementedError) what the backend does not implement
//! ```
//!
//! The native classes name `bsonic.errors` as their module: it re-exports them, so tracebacks
//! show the public name and `pickle` finds them there.

use crate::once::Cache;
use crate::once::intern;
use bsonic_core::{Error, ErrorKind};
use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyNotImplementedError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple, PyType};

use crate::codec::decode_document;

create_exception!(bsonic.errors, BsonicError, PyException, "Base class of all bsonic errors.");
create_exception!(bsonic.errors, ConfigurationError, BsonicError, "Invalid client configuration or connection string.");
create_exception!(
    bsonic.errors,
    UnsupportedTopologyError,
    ConfigurationError,
    "The deployment cannot do what was asked: transactions, snapshot reads and change streams need a replica set or a sharded cluster."
);
create_exception!(bsonic.errors, ValidationError, BsonicError, "An invalid request, refused before it is sent.");
create_exception!(
    bsonic.errors,
    InvalidDocumentError,
    ValidationError,
    "A value that cannot be stored as BSON (a type BSON has no equivalent for, a key with a NUL character, an integer over 64 bits, ...)."
);
create_exception!(
    bsonic.errors,
    DocumentTooLargeError,
    ValidationError,
    "A document or update over the 16 MiB (`maxBsonObjectSize`) a MongoDB server stores: refused by bsonic or the driver before it was sent, or by the server (`BSONObjectTooLarge`, 10334)."
);
create_exception!(bsonic.errors, ServerError, BsonicError, "MongoDB refused the operation (see `.code`).");
create_exception!(bsonic.errors, CommandError, ServerError, "A command failed on the server.");
create_exception!(bsonic.errors, WriteError, ServerError, "The server refused a write.");
create_exception!(
    bsonic.errors,
    DuplicateKeyError,
    WriteError,
    "A write would have stored a second document with the same key in a unique index."
);
create_exception!(
    bsonic.errors,
    BulkWriteError,
    WriteError,
    "Some documents of an insert_many were refused (see `.write_errors` and `.inserted`)."
);
create_exception!(
    bsonic.errors,
    WriteConcernError,
    ServerError,
    "The write was applied, but not acknowledged by as many members as the write concern asks for (or not in time). Not retryable, whatever its code and labels say: sent again, the write would be applied twice."
);
create_exception!(
    bsonic.errors,
    TransactionConflictError,
    ServerError,
    "MongoDB aborted a transaction on every attempt until its retries ran out (a write conflict, a failover): nothing was applied."
);
create_exception!(bsonic.errors, NetworkError, BsonicError, "The connection to the server failed.");
create_exception!(
    bsonic.errors,
    ServerSelectionError,
    NetworkError,
    "No suitable server was found within server_selection_timeout."
);
create_exception!(
    bsonic.errors,
    OperationTimeoutError,
    BsonicError,
    "The operation ran out of time (the server's time limit or the client's timeout). A write whose time ran out after it was sent raises WriteOutcomeUnknownError instead."
);
create_exception!(
    bsonic.errors,
    WriteOutcomeUnknownError,
    BsonicError,
    "A write whose outcome is unknown: its request was sent and got no answer (the connection failed, the client's timeout expired, a retry failed too; the failure is its __cause__), or a transaction's commit got none in time. It may have been applied, so it is not retried."
);
create_exception!(bsonic.errors, AuthenticationError, BsonicError, "The server refused the credentials.");
create_exception!(bsonic.errors, InvalidResponseError, BsonicError, "A reply from the server that bsonic cannot read.");
create_exception!(bsonic.errors, ShutdownError, BsonicError, "The client is closed or the interpreter is exiting.");

/// `UnsupportedFeatureError`, a `BsonicError` and a `NotImplementedError` (which a native
/// exception class cannot derive from both): made once, as a Python class.
static UNSUPPORTED_FEATURE_ERROR: Cache<Py<PyType>> = Cache::new();

/// The class of errors of what the backend does not implement (`ErrorKind::Unsupported`).
fn unsupported_feature_error(py: Python<'_>) -> PyResult<&Bound<'_, PyType>> {
    let class = UNSUPPORTED_FEATURE_ERROR.get_or_try_init(py, || -> PyResult<Py<PyType>> {
        let bases = PyTuple::new(py, [py.get_type::<BsonicError>(), py.get_type::<PyNotImplementedError>()])?;
        let namespace = PyDict::new(py);
        namespace.set_item("__module__", "bsonic.errors")?;
        namespace.set_item(
            "__doc__",
            "The backend does not implement what was asked, which a MongoDB server does: bsonic's in-memory MongoDB \
             names the operator, stage, option or command it refuses (also a NotImplementedError).",
        )?;
        let class = py.get_type::<PyType>().call1(("UnsupportedFeatureError", bases, namespace))?;
        Ok(class.cast_into::<PyType>()?.unbind())
    })?;
    Ok(class.bind(py))
}

fn class(kind: &ErrorKind) -> fn(String) -> PyErr {
    match kind {
        ErrorKind::Configuration => ConfigurationError::new_err,
        ErrorKind::InvalidArgument => ValidationError::new_err,
        ErrorKind::InvalidResponse => InvalidResponseError::new_err,
        ErrorKind::Command => CommandError::new_err,
        ErrorKind::Write { .. } => WriteError::new_err,
        ErrorKind::DuplicateKey { .. } => DuplicateKeyError::new_err,
        ErrorKind::WriteConcern => WriteConcernError::new_err,
        ErrorKind::BulkWrite { .. } => BulkWriteError::new_err,
        ErrorKind::Network => NetworkError::new_err,
        ErrorKind::ServerSelection => ServerSelectionError::new_err,
        ErrorKind::Timeout => OperationTimeoutError::new_err,
        ErrorKind::Authentication => AuthenticationError::new_err,
        ErrorKind::Shutdown => ShutdownError::new_err,
        ErrorKind::UnsupportedTopology => UnsupportedTopologyError::new_err,
        ErrorKind::OutcomeUnknown { .. } => WriteOutcomeUnknownError::new_err,
        _ => BsonicError::new_err,
    }
}

/// Converts a core error into a Python exception with structured attributes.
pub fn error_in(py: Python<'_>, error: Error) -> PyErr {
    build(py, error).unwrap_or_else(|err| err)
}

fn build(py: Python<'_>, error: Error) -> PyResult<PyErr> {
    let retryable = error.is_retryable();
    let too_large = error.is_document_too_large();
    let kind_name = error.kind.name();
    let err = match error.kind {
        _ if too_large => DocumentTooLargeError::new_err(error.to_string()),
        ErrorKind::Unsupported => PyErr::from_type(unsupported_feature_error(py)?.clone(), error.to_string()),
        ref kind => class(kind)(error.to_string()),
    };
    let value = err.value(py);
    value.setattr(intern!(py, "retryable"), retryable)?;
    if too_large {
        // What the core's events call the error (`write`, `command`, `invalid_argument`): its class
        // is a ValidationError whichever way it came, and telemetry names the way.
        value.setattr(intern!(py, "_event_kind"), kind_name)?;
    }
    let info = error.into_info();
    value.setattr(intern!(py, "message"), &info.message)?;
    value.setattr(intern!(py, "operation"), info.operation)?;
    value.setattr(intern!(py, "code"), info.code)?;
    value.setattr(intern!(py, "code_name"), &info.code_name)?;
    value.setattr(intern!(py, "labels"), PyTuple::new(py, &info.labels)?)?;
    if let Some(details) = &info.details {
        value.setattr(intern!(py, "details"), decode_document(py, details)?)?;
    }
    match info.kind {
        ErrorKind::Write { index } => {
            value.setattr(intern!(py, "index"), index)?;
        }
        ErrorKind::DuplicateKey { index, index_name, key_pattern, key_value } => {
            value.setattr(intern!(py, "index"), index)?;
            value.setattr(intern!(py, "index_name"), index_name)?;
            if let Some(pattern) = &key_pattern {
                value.setattr(intern!(py, "key_pattern"), decode_document(py, pattern)?)?;
            }
            if let Some(key) = &key_value {
                value.setattr(intern!(py, "key_value"), decode_document(py, key)?)?;
            }
        }
        ErrorKind::BulkWrite { write_errors, write_concern_error, inserted } => {
            let errors = write_errors.into_iter().map(|write_error| error_in(py, write_error).into_value(py));
            value.setattr(intern!(py, "write_errors"), PyTuple::new(py, errors)?)?;
            if let Some(concern) = write_concern_error {
                value.setattr(intern!(py, "write_concern_error"), error_in(py, *concern).into_value(py))?;
            }
            value.setattr(intern!(py, "inserted"), PyTuple::new(py, inserted)?)?;
        }
        ErrorKind::OutcomeUnknown { cause } => {
            err.set_cause(py, Some(error_in(py, *cause)));
        }
        _ => {}
    }
    Ok(err)
}

/// Registers the exception classes on the module, with class-level attribute defaults.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    let classes = [
        ("BsonicError", py.get_type::<BsonicError>()),
        ("ConfigurationError", py.get_type::<ConfigurationError>()),
        ("UnsupportedTopologyError", py.get_type::<UnsupportedTopologyError>()),
        ("ValidationError", py.get_type::<ValidationError>()),
        ("InvalidDocumentError", py.get_type::<InvalidDocumentError>()),
        ("DocumentTooLargeError", py.get_type::<DocumentTooLargeError>()),
        ("ServerError", py.get_type::<ServerError>()),
        ("CommandError", py.get_type::<CommandError>()),
        ("WriteError", py.get_type::<WriteError>()),
        ("DuplicateKeyError", py.get_type::<DuplicateKeyError>()),
        ("BulkWriteError", py.get_type::<BulkWriteError>()),
        ("WriteConcernError", py.get_type::<WriteConcernError>()),
        ("TransactionConflictError", py.get_type::<TransactionConflictError>()),
        ("NetworkError", py.get_type::<NetworkError>()),
        ("ServerSelectionError", py.get_type::<ServerSelectionError>()),
        ("OperationTimeoutError", py.get_type::<OperationTimeoutError>()),
        ("WriteOutcomeUnknownError", py.get_type::<WriteOutcomeUnknownError>()),
        ("AuthenticationError", py.get_type::<AuthenticationError>()),
        ("InvalidResponseError", py.get_type::<InvalidResponseError>()),
        ("ShutdownError", py.get_type::<ShutdownError>()),
    ];
    for (name, class) in classes {
        m.add(name, &class)?;
    }
    m.add("UnsupportedFeatureError", unsupported_feature_error(py)?)?;
    // Class-level defaults on the base class; instances created by `error_in` override them.
    let base = py.get_type::<BsonicError>();
    base.setattr("retryable", false)?;
    for attribute in ["message", "operation", "code", "code_name", "details"] {
        base.setattr(attribute, py.None())?;
    }
    base.setattr("labels", PyTuple::empty(py))?;
    py.get_type::<WriteError>().setattr("index", py.None())?;
    // The position of the document in an insert_many or a batch, when the server refused it there.
    py.get_type::<DocumentTooLargeError>().setattr("index", py.None())?;
    let duplicate = py.get_type::<DuplicateKeyError>();
    for attribute in ["index_name", "key_pattern", "key_value"] {
        duplicate.setattr(attribute, py.None())?;
    }
    let bulk = py.get_type::<BulkWriteError>();
    bulk.setattr("write_errors", PyTuple::empty(py))?;
    bulk.setattr("write_concern_error", py.None())?;
    bulk.setattr("inserted", PyTuple::empty(py))?;
    // The document as stored when bsonic settled the write, if it read one (set in Python).
    py.get_type::<WriteOutcomeUnknownError>().setattr("document", py.None())?;
    py.get_type::<NetworkError>().setattr("retryable", true)?;
    py.get_type::<OperationTimeoutError>().setattr("retryable", true)?;
    py.get_type::<TransactionConflictError>().setattr("retryable", true)?;
    Ok(())
}
