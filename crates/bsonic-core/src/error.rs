//! Error model for the core.
//!
//! Every fallible operation returns [`Result<T>`]. An [`Error`] has a [`ErrorKind`] (a small,
//! typed set that the Python layer maps to exception classes), the server's code, code name and
//! error labels where the server sent them, and [`Error::is_retryable`] tells callers whether
//! trying the same operation again may succeed.
//!
//! The driver's errors are classified in one place, `backend::driver::errors`; nothing of the
//! driver's error types leaves that module.
//!
//! Messages never quote document values, with one exception that cannot be helped: the
//! server's own `errmsg` of a command error, which some commands write with values in it. The
//! message of a duplicate key error, whose server message always quotes the key, is bsonic's own
//! and names the index and its key pattern; the key itself is in [`ErrorKind::DuplicateKey`].

use std::fmt;

use bson::RawDocumentBuf;

/// Convenience alias used throughout the crate.
pub type Result<T, E = Error> = std::result::Result<T, E>;

/// Error codes of duplicate key errors (`DuplicateKey`, and the codes of older servers).
pub const DUPLICATE_KEY_CODES: [i32; 3] = [11000, 11001, 12582];

/// Error codes of operations that ran out of time on the server (`MaxTimeMSExpired`,
/// `ExceededTimeLimit`).
pub const TIME_LIMIT_CODES: [i32; 2] = [50, 262];

/// Error codes of authentication failures (`AuthenticationFailed`).
pub const AUTHENTICATION_CODES: [i32; 1] = [18];

/// Error codes after which the same operation may succeed when sent again: the server stepped
/// down, is shutting down or not reachable, or the write concern timed out (see the retryable
/// reads and writes specifications).
pub const RETRYABLE_CODES: [i32; 13] = [6, 7, 89, 91, 134, 189, 262, 9001, 10107, 11600, 11602, 13435, 13436];

/// Error labels that mark an error as retryable.
pub const RETRYABLE_LABELS: [&str; 3] = ["RetryableWriteError", "RetryableError", "TransientTransactionError"];

/// The label of errors after which a transaction can be run again from its start: MongoDB aborted
/// it (a write conflict, a failover), and none of its writes were applied.
pub const TRANSIENT_TRANSACTION_ERROR: &str = "TransientTransactionError";

/// The label of commit errors that leave the outcome open: the commit may have been applied, and
/// committing again is safe (it applies the transaction at most once).
pub const UNKNOWN_TRANSACTION_COMMIT_RESULT: &str = "UnknownTransactionCommitResult";

/// The server's code for an operation it does not allow (`IllegalOperation`): transactions on a
/// standalone server, among others.
pub const ILLEGAL_OPERATION: i32 = 20;

/// The server's code for an operation that needs a replica set member (`NotAReplicaSet`): a
/// standalone server's answer to a snapshot read.
pub const NOT_A_REPLICA_SET: i32 = 123;

/// A standalone server's answer to `$changeStream` ("The $changeStream stage is only supported on
/// replica sets").
pub const CHANGE_STREAMS_NEED_A_REPLICA_SET: i32 = 40573;

/// What went wrong, in the small typed set the Python layer maps to exception classes.
#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub enum ErrorKind {
    /// Invalid client configuration or connection string, detected before any I/O.
    Configuration,
    /// An invalid argument, detected before any I/O (by bsonic or by the driver).
    InvalidArgument,
    /// The server answered with bytes that are not valid BSON, or a reply bsonic cannot read.
    InvalidResponse,
    /// The server refused a command (see [`Error::code`]).
    Command,
    /// The server refused a write.
    Write {
        /// The position of the document in an `insert_many`, if the write was one of many.
        index: Option<usize>,
    },
    /// A write would have stored a second document with the same key in a unique index.
    DuplicateKey {
        /// The position of the document in an `insert_many`, if the write was one of many.
        index: Option<usize>,
        /// The name of the unique index.
        index_name: Option<String>,
        /// The index's key pattern (`{"email": 1}`).
        key_pattern: Option<RawDocumentBuf>,
        /// The key the write would have stored a second time (`{"email": "ada@example.com"}`).
        key_value: Option<RawDocumentBuf>,
    },
    /// The write was applied, but not acknowledged by as many members as its write concern asks
    /// for (or not in time).
    WriteConcern,
    /// Some writes of an `insert_many` were refused.
    BulkWrite {
        /// The refused writes, each a [`ErrorKind::Write`] or [`ErrorKind::DuplicateKey`] error
        /// with its position.
        write_errors: Vec<Error>,
        /// The write concern error, if the writes that were applied were not acknowledged as
        /// asked.
        write_concern_error: Option<Box<Error>>,
        /// The positions of the documents that were inserted.
        inserted: Vec<usize>,
    },
    /// A network failure: the connection could not be established, broke or timed out.
    Network,
    /// No server suitable for the operation was found within the server selection timeout.
    ServerSelection,
    /// The operation ran out of time: the server's time limit (`MaxTimeMSExpired`), or the
    /// client's `timeout`. A write whose time ran out after it was sent fails with
    /// [`ErrorKind::OutcomeUnknown`] instead, whose cause this is.
    Timeout,
    /// The server refused the credentials, or the authentication mechanism failed.
    Authentication,
    /// The client is closed, or the interpreter is exiting.
    Shutdown,
    /// The deployment cannot do what was asked: transactions, snapshot reads or change streams on a standalone
    /// server, which only replica sets and sharded clusters support.
    UnsupportedTopology,
    /// A write whose request was sent and got no answer that says what happened to it (the
    /// connection failed, the client's `timeout` expired, a retry failed too): it may have been
    /// applied, and it is not sent again.
    OutcomeUnknown {
        /// The failure that left the write without an answer.
        cause: Box<Error>,
    },
    /// The backend does not implement what was asked, which a MongoDB server does: the message names the
    /// operator, stage, option or feature (bsonic's in-memory MongoDB refuses what it does not implement rather
    /// than guess at an answer).
    Unsupported,
    /// Anything else (an incompatible server, an internal error of the driver).
    Other,
}

impl ErrorKind {
    /// A short name of the kind (`"duplicate_key"`), for events and logs.
    pub fn name(&self) -> &'static str {
        match self {
            Self::Configuration => "configuration",
            Self::InvalidArgument => "invalid_argument",
            Self::InvalidResponse => "invalid_response",
            Self::Command => "command",
            Self::Write { .. } => "write",
            Self::DuplicateKey { .. } => "duplicate_key",
            Self::WriteConcern => "write_concern",
            Self::BulkWrite { .. } => "bulk_write",
            Self::Network => "network",
            Self::ServerSelection => "server_selection",
            Self::Timeout => "timeout",
            Self::Authentication => "authentication",
            Self::Shutdown => "shutdown",
            Self::UnsupportedTopology => "unsupported_topology",
            Self::OutcomeUnknown { .. } => "outcome_unknown",
            Self::Unsupported => "unsupported",
            Self::Other => "other",
        }
    }
}

/// Everything that can go wrong in the core: an [`ErrorInfo`], boxed so that results stay small
/// (its fields are reached through `Deref`: `error.kind`, `error.message`, ...).
#[derive(Clone, Debug, PartialEq)]
pub struct Error(Box<ErrorInfo>);

/// What an [`Error`] says.
#[derive(Clone, Debug, PartialEq)]
pub struct ErrorInfo {
    /// What went wrong.
    pub kind: ErrorKind,
    /// What happened, and what to change where bsonic knows it.
    pub message: String,
    /// The operation that failed (`"insert_one"`), when the error comes from a call.
    pub operation: Option<&'static str>,
    /// The server's error code, when the server sent one.
    pub code: Option<i32>,
    /// The server's name of the code (`"DuplicateKey"`), when the server sent one.
    pub code_name: Option<String>,
    /// The error labels of the server and the driver (`"RetryableWriteError"`, ...).
    pub labels: Vec<String>,
    /// More information from the server (`errInfo`: the write concern, a validation failure).
    pub details: Option<RawDocumentBuf>,
}

impl std::ops::Deref for Error {
    type Target = ErrorInfo;

    fn deref(&self) -> &ErrorInfo {
        &self.0
    }
}

impl std::ops::DerefMut for Error {
    fn deref_mut(&mut self) -> &mut ErrorInfo {
        &mut self.0
    }
}

impl From<ErrorInfo> for Error {
    fn from(info: ErrorInfo) -> Self {
        Self(Box::new(info))
    }
}

impl Error {
    /// An error of `kind` with `message`, without a code.
    pub fn new(kind: ErrorKind, message: impl Into<String>) -> Self {
        Self(Box::new(ErrorInfo {
            kind,
            message: message.into(),
            operation: None,
            code: None,
            code_name: None,
            labels: Vec::new(),
            details: None,
        }))
    }

    /// What the error says, unboxed (to move fields out of it).
    pub fn into_info(self) -> ErrorInfo {
        *self.0
    }

    /// An invalid configuration.
    pub fn config(message: impl Into<String>) -> Self {
        Self::new(ErrorKind::Configuration, message)
    }

    /// An invalid argument.
    pub fn invalid_argument(message: impl Into<String>) -> Self {
        Self::new(ErrorKind::InvalidArgument, message)
    }

    /// A document of `size` bytes, which a server would refuse (`what`: `"insert"`,
    /// `"replacement"` or `"update"`), detected before anything is sent: an invalid argument that
    /// [`Error::is_document_too_large`] recognizes. It names the sizes, never the document.
    pub fn document_too_large(what: &str, size: usize) -> Self {
        Self::invalid_argument(format!(
            "{what} document must be within {} bytes (MongoDB's maxBsonObjectSize), but the document is {size} \
             bytes: store large values outside the document (GridFS or object storage) and keep a reference to them",
            crate::validate::MAX_BSON_OBJECT_SIZE
        ))
    }

    /// Whether this is a document too large for a server to store: bsonic's own refusal before it
    /// sends, the driver's ("insert document must be within 16777216 bytes", which it makes once
    /// it has a connection), or the server's for a write (`BSONObjectTooLarge`, 10334: a
    /// document, or a command, over the limit; 17419 and 17420: the document an update or an
    /// upsert would store). `BSONObjectTooLarge` of a read or a raw command is something else (a result document
    /// that does not fit), and is not one.
    pub fn is_document_too_large(&self) -> bool {
        match &self.kind {
            ErrorKind::InvalidArgument => {
                self.message.contains(" document must be within ") && self.message.contains(" bytes")
            }
            ErrorKind::Write { .. } | ErrorKind::Command => match self.code {
                Some(17419 | 17420) => true,
                // Of a write (or of a write of a batch, whose operation is not known): not of a
                // read, or of a raw command, whose result document may be the one that is too large.
                Some(crate::mql::error::codes::BSON_OBJECT_TOO_LARGE) => matches!(
                    self.operation,
                    None | Some(
                        "insert_one"
                            | "insert_many"
                            | "update_one"
                            | "update_many"
                            | "replace_one"
                            | "bulk_write"
                            | "find_one_and_update"
                            | "find_one_and_replace"
                    )
                ),
                _ => false,
            },
            _ => false,
        }
    }

    /// The client is closed.
    pub fn shutdown() -> Self {
        Self::new(ErrorKind::Shutdown, "this bsonic client is closed; create a new Client")
    }

    /// `feature` (`"transactions"`, `"snapshot reads"`) on a standalone server, which has none:
    /// MongoDB's `IllegalOperation` (code 20), with what to do instead.
    pub fn standalone(feature: &str) -> Self {
        Self::new(
            ErrorKind::UnsupportedTopology,
            format!(
                "{feature} need a replica set or a sharded cluster, and this client is connected to a standalone \
                 server; for development, run a single-node replica set (mongod --replSet rs0, then rs.initiate())"
            ),
        )
        .with_code(ILLEGAL_OPERATION, Some("IllegalOperation".to_owned()))
    }

    /// Snapshot reads refused because the client is connected to a standalone server, with the
    /// code a standalone server answers them with (123, `NotAReplicaSet`).
    pub fn standalone_snapshot() -> Self {
        Self::standalone("snapshot reads").with_code(NOT_A_REPLICA_SET, Some("NotAReplicaSet".to_owned()))
    }

    /// Change streams refused because the client is connected to a standalone server, with the
    /// code a standalone server answers them with (40573).
    pub fn standalone_change_streams() -> Self {
        Self::standalone("change streams")
            .with_code(CHANGE_STREAMS_NEED_A_REPLICA_SET, Some("Location40573".to_owned()))
    }

    /// `feature` is not something `backend` (a [`Backend`](crate::backend::Backend)'s name) can do
    /// ([`ErrorKind::Unsupported`]).
    pub fn unsupported_by_backend(feature: &str, backend: &str) -> Self {
        Self::unsupported(format!("{feature} are not supported by the {backend} backend"))
    }

    /// Something the backend does not implement, which a MongoDB server does
    /// ([`ErrorKind::Unsupported`]): `message` names it, and says what to do instead.
    pub fn unsupported(message: impl Into<String>) -> Self {
        Self::new(ErrorKind::Unsupported, message)
    }

    /// An error a server returned with `code` (or a backend that acts as one), of the kind the
    /// code means: a time limit ([`ErrorKind::Timeout`]), an authentication failure, or else a
    /// command error. Duplicate keys have [`Error::duplicate_key`]; a refused write is a
    /// command error whose kind becomes [`ErrorKind::Write`].
    pub fn server(code: i32, code_name: Option<String>, message: impl Into<String>) -> Self {
        let kind = if TIME_LIMIT_CODES.contains(&code) {
            ErrorKind::Timeout
        } else if AUTHENTICATION_CODES.contains(&code) {
            ErrorKind::Authentication
        } else {
            ErrorKind::Command
        };
        let message = message.into();
        let message =
            if message.is_empty() { format!("the server refused the operation (code {code})") } else { message };
        Self::new(kind, message).with_code(code, code_name)
    }

    /// A duplicate key error (code 11000) in the unique index `index_name`, whose message names
    /// the index and the fields of its key pattern but not the key: the key is in
    /// [`ErrorKind::DuplicateKey`]. `index` is the position of the document in a batch of
    /// writes.
    pub fn duplicate_key(
        index: Option<usize>,
        index_name: Option<String>,
        key_pattern: Option<RawDocumentBuf>,
        key_value: Option<RawDocumentBuf>,
    ) -> Self {
        let mut text = String::from("duplicate key");
        if let Some(name) = &index_name {
            text.push_str(&format!(" in unique index {name:?}"));
        }
        if let Some(pattern) = &key_pattern {
            let fields: Vec<&str> = pattern
                .iter_elements()
                .filter_map(|element| element.ok().map(|element| element.key().as_str()))
                .collect();
            text.push_str(&format!(" on {}", fields.join(", ")));
        }
        text.push_str(": a document with the same key exists already");
        Self::new(ErrorKind::DuplicateKey { index, index_name, key_pattern, key_value }, text)
            .with_code(DUPLICATE_KEY_CODES[0], Some("DuplicateKey".to_owned()))
    }

    /// The error of an `insert_many` whose documents were refused (`write_errors`, each with its
    /// position), or whose inserted documents were not acknowledged as its write concern asks
    /// ([`ErrorKind::BulkWrite`]).
    pub fn inserts_refused(write_errors: Vec<Error>, write_concern_error: Option<Error>) -> Self {
        let message = match (write_errors.len(), &write_concern_error) {
            (0, Some(concern)) => concern.message.clone(),
            (0, None) => "no document was refused".to_owned(),
            (1, _) => format!("1 document was refused: {}", write_errors[0].message),
            (count, _) => format!("{count} documents were refused; the first: {}", write_errors[0].message),
        };
        let write_concern_error = write_concern_error.map(Box::new);
        Self::new(ErrorKind::BulkWrite { write_errors, write_concern_error, inserted: Vec::new() }, message)
    }

    /// A write that failed with `cause` after its request was sent, without an answer that says
    /// what happened to it ([`ErrorKind::OutcomeUnknown`]): it keeps the operation and the
    /// server's code of `cause`, and is not retryable, since sending the write again might apply
    /// it twice.
    pub fn outcome_unknown(cause: Error) -> Self {
        let reason = match cause.kind {
            ErrorKind::Network => "the connection failed before its answer came",
            ErrorKind::Timeout if cause.code.is_none() => "the client's timeout expired before its answer came",
            ErrorKind::Shutdown => "the client was closed before its answer came",
            _ if cause.is_retryable() => {
                "the retryable error that ended it does not say whether an earlier attempt was applied"
            }
            _ => "its answer was lost",
        };
        let message = format!(
            "the write was sent and {reason}, so it may have been applied; bsonic does not send it again: read the \
             document to see whether it was applied"
        );
        let (operation, code, code_name) = (cause.operation, cause.code, cause.code_name.clone());
        let mut error = Self::new(ErrorKind::OutcomeUnknown { cause: Box::new(cause) }, message);
        error.operation = operation;
        error.code = code;
        error.code_name = code_name;
        error
    }

    /// The error with the error labels `labels` added (`"TransientTransactionError"`, ...).
    #[must_use]
    pub fn with_labels<L: Into<String>>(mut self, labels: impl IntoIterator<Item = L>) -> Self {
        for label in labels {
            let label = label.into();
            if !self.labels.contains(&label) {
                self.labels.push(label);
            }
        }
        self
    }

    /// The operation that failed.
    #[must_use]
    pub fn with_operation(mut self, operation: &'static str) -> Self {
        if self.operation.is_none() {
            self.operation = Some(operation);
        }
        if let ErrorKind::BulkWrite { write_errors, write_concern_error, .. } = &mut self.kind {
            for error in write_errors {
                error.operation.get_or_insert(operation);
            }
            if let Some(error) = write_concern_error {
                error.operation.get_or_insert(operation);
            }
        }
        self
    }

    /// The server's code and its name.
    #[must_use]
    pub fn with_code(mut self, code: i32, code_name: Option<String>) -> Self {
        self.code = Some(code);
        self.code_name = code_name.filter(|name| !name.is_empty());
        self
    }

    /// Whether trying the same operation again may succeed: network failures, server selection
    /// failures, time limits, and server errors that are retryable by their code or labels. The
    /// driver already retried a retryable read or write once (when `retry_reads` and
    /// `retry_writes` are on, as by default) before such an error is returned. An error that says
    /// that writes were applied is not, whatever its code and labels say: a write concern error,
    /// or that of an `insert_many` that inserted documents, since the same call would apply them
    /// a second time.
    pub fn is_retryable(&self) -> bool {
        match &self.kind {
            ErrorKind::Network | ErrorKind::ServerSelection | ErrorKind::Timeout => true,
            ErrorKind::Configuration
            | ErrorKind::InvalidArgument
            | ErrorKind::InvalidResponse
            | ErrorKind::Authentication
            | ErrorKind::Shutdown
            | ErrorKind::UnsupportedTopology
            | ErrorKind::OutcomeUnknown { .. }
            | ErrorKind::Unsupported
            | ErrorKind::WriteConcern
            | ErrorKind::DuplicateKey { .. } => false,
            ErrorKind::BulkWrite { write_errors, write_concern_error, inserted } => {
                write_concern_error.is_none()
                    && inserted.is_empty()
                    && (self.has_retryable_label()
                        || (!write_errors.is_empty() && write_errors.iter().all(Error::is_retryable)))
            }
            _ => self.has_retryable_label() || self.code.is_some_and(|code| RETRYABLE_CODES.contains(&code)),
        }
    }

    fn has_retryable_label(&self) -> bool {
        self.labels.iter().any(|label| RETRYABLE_LABELS.contains(&label.as_str()))
    }

    /// Whether the error has the error label `label`.
    pub fn has_label(&self, label: &str) -> bool {
        self.labels.iter().any(|candidate| candidate == label)
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if let Some(operation) = self.operation
            && !matches!(self.kind, ErrorKind::Configuration | ErrorKind::Shutdown | ErrorKind::UnsupportedTopology)
        {
            write!(f, "{operation}: ")?;
        }
        f.write_str(&self.message)
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn documents_too_large_for_a_server_are_recognized_by_where_they_come_from() {
        use crate::validate::{MAX_BSON_OBJECT_SIZE, document_size};
        // bsonic's own refusal names the sizes, never the document.
        let error = Error::document_too_large("insert", MAX_BSON_OBJECT_SIZE + 1);
        assert!(error.is_document_too_large());
        assert!(error.message.contains("16777216") && error.message.contains("16777217"), "{}", error.message);
        // The driver's, which it makes once it has a connection.
        assert!(Error::invalid_argument("insert document must be within 16777216 bytes").is_document_too_large());
        assert!(!Error::invalid_argument("insert_many needs at least one document").is_document_too_large());
        // The server's, for writes (and commands, whose operation is not a read).
        for code in [10334, 17419, 17420] {
            let write = Error::new(ErrorKind::Write { index: Some(1) }, "too large").with_code(code, None);
            assert!(write.is_document_too_large(), "{code}");
            let command =
                Error::new(ErrorKind::Command, "too large").with_code(code, None).with_operation("find_one_and_update");
            assert!(command.is_document_too_large(), "{code}");
        }
        // BSONObjectTooLarge of a read is a result that does not fit: not a document to store.
        for read in ["aggregate", "find", "get_more", "command", "find_one_and_delete"] {
            let error = Error::new(ErrorKind::Command, "too large").with_code(10334, None).with_operation(read);
            assert!(!error.is_document_too_large(), "{read}");
        }
        assert!(!Error::new(ErrorKind::Write { index: None }, "x").with_code(11000, None).is_document_too_large());
        // The limit counts the stored document, with its `_id`: 16 MiB fits, one byte more does not.
        let mut document = bson::RawDocumentBuf::new();
        document.append(
            bson::cstr!("blob"),
            bson::RawBson::Binary(bson::Binary {
                subtype: bson::spec::BinarySubtype::Generic,
                bytes: vec![0; MAX_BSON_OBJECT_SIZE - 4 - 1 - 5 - 4 - 1 - 1],
            }),
        );
        assert_eq!(document.as_bytes().len(), MAX_BSON_OBJECT_SIZE);
        assert!(document_size(&document, "insert").is_ok());
        let mut larger = document.clone();
        larger.append(bson::cstr!("a"), 1_i32);
        assert!(document_size(&larger, "insert").unwrap_err().is_document_too_large());
    }

    #[test]
    fn retryable_by_kind_code_and_label() {
        assert!(Error::new(ErrorKind::Network, "reset").is_retryable());
        assert!(Error::new(ErrorKind::ServerSelection, "none").is_retryable());
        assert!(!Error::new(ErrorKind::Command, "unknown operator").with_code(2, None).is_retryable());
        assert!(Error::new(ErrorKind::Command, "stepped down").with_code(189, None).is_retryable());
        let mut labelled = Error::new(ErrorKind::Write { index: None }, "x").with_code(1, None);
        labelled.labels.push("RetryableWriteError".into());
        assert!(labelled.is_retryable());
        let duplicate = Error::new(
            ErrorKind::DuplicateKey { index: None, index_name: None, key_pattern: None, key_value: None },
            "dup",
        )
        .with_code(11000, None);
        assert!(!duplicate.is_retryable());
    }

    #[test]
    fn server_errors_take_their_kind_from_the_code() {
        assert_eq!(Error::server(50, None, "time limit").kind, ErrorKind::Timeout);
        assert_eq!(Error::server(18, None, "bad password").kind, ErrorKind::Authentication);
        let error = Error::server(112, Some("WriteConflict".into()), "").with_labels(["TransientTransactionError"]);
        assert_eq!(error.kind, ErrorKind::Command);
        assert_eq!(error.code_name.as_deref(), Some("WriteConflict"));
        assert_eq!(error.message, "the server refused the operation (code 112)");
        assert!(error.has_label("TransientTransactionError"));
        assert!(error.is_retryable());
        let pattern = bson::rawdoc! { "email": 1 };
        let key = bson::rawdoc! { "email": "ada@example.com" };
        let duplicate = Error::duplicate_key(Some(2), Some("email_1".into()), Some(pattern), Some(key));
        assert_eq!(duplicate.code, Some(11000));
        assert_eq!(
            duplicate.message,
            "duplicate key in unique index \"email_1\" on email: a document with the same key exists already"
        );
        assert!(!duplicate.message.contains("ada@"));
    }

    #[test]
    fn errors_that_say_writes_were_applied_are_not_retryable() {
        // A primary that stepped down as it waited for the write concern: the driver retries the
        // write on such an error (the server knows a retry), but a new call would apply it again.
        let concern = || {
            Error::new(ErrorKind::WriteConcern, "not acknowledged")
                .with_code(189, Some("PrimarySteppedDown".into()))
                .with_labels(["RetryableWriteError"])
        };
        assert!(!concern().is_retryable());
        let refused = || Error::new(ErrorKind::Write { index: Some(1) }, "stepped down").with_code(189, None);
        assert!(refused().is_retryable());
        let bulk = |write_concern_error: Option<Error>, inserted: Vec<usize>| {
            let write_concern_error = write_concern_error.map(Box::new);
            Error::new(ErrorKind::BulkWrite { write_errors: vec![refused()], write_concern_error, inserted }, "refused")
        };
        assert!(bulk(None, vec![]).is_retryable(), "nothing was applied");
        assert!(!bulk(None, vec![0]).is_retryable(), "a document was inserted");
        assert!(!bulk(Some(concern()), vec![]).is_retryable(), "writes were applied without their acknowledgement");
    }

    #[test]
    fn messages_name_the_operation() {
        let error = Error::new(ErrorKind::Network, "connection reset").with_operation("insert_one");
        assert_eq!(error.to_string(), "insert_one: connection reset");
        assert_eq!(Error::shutdown().with_operation("find").to_string(), Error::shutdown().message);
    }

    #[test]
    fn bulk_write_errors_name_the_operation_of_each_write_error() {
        let inner = Error::new(ErrorKind::Write { index: Some(1) }, "refused");
        let error = Error::new(
            ErrorKind::BulkWrite { write_errors: vec![inner], write_concern_error: None, inserted: vec![0] },
            "1 of 2 documents refused",
        )
        .with_operation("insert_many");
        let ErrorKind::BulkWrite { write_errors, .. } = &error.kind else { unreachable!() };
        assert_eq!(write_errors[0].operation, Some("insert_many"));
    }
}
