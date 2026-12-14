//! Errors of the engine: MongoDB's refusals, and what the engine does not implement.

use std::borrow::Cow;
use std::fmt;

/// MongoDB's error codes that the engine reports, from the server's `error_codes.yml`. Codes
/// raised from one place in the server's source have no name of their own: the server reports
/// them as `Location<code>`.
pub mod codes {
    /// `BadValue`.
    pub const BAD_VALUE: i32 = 2;
    /// `NoSuchKey`.
    pub const NO_SUCH_KEY: i32 = 4;
    /// `FailedToParse`.
    pub const FAILED_TO_PARSE: i32 = 9;
    /// `TypeMismatch`.
    pub const TYPE_MISMATCH: i32 = 14;
    /// `Overflow`.
    pub const OVERFLOW: i32 = 15;
    /// `IllegalOperation`.
    pub const ILLEGAL_OPERATION: i32 = 20;
    /// `PathNotViable`.
    pub const PATH_NOT_VIABLE: i32 = 28;
    /// `ConflictingUpdateOperators`.
    pub const CONFLICTING_UPDATE_OPERATORS: i32 = 40;
    /// `DollarPrefixedFieldName`.
    pub const DOLLAR_PREFIXED_FIELD_NAME: i32 = 52;
    /// `InvalidIdField`.
    pub const INVALID_ID_FIELD: i32 = 53;
    /// `NotSingleValueField`.
    pub const NOT_SINGLE_VALUE_FIELD: i32 = 54;
    /// `EmptyFieldName`.
    pub const EMPTY_FIELD_NAME: i32 = 56;
    /// `DottedFieldName`.
    pub const DOTTED_FIELD_NAME: i32 = 57;
    /// `ImmutableField`.
    pub const IMMUTABLE_FIELD: i32 = 66;
    /// `InvalidOptions`.
    pub const INVALID_OPTIONS: i32 = 72;
    /// `ExceededMemoryLimit`.
    pub const EXCEEDED_MEMORY_LIMIT: i32 = 146;
    /// `InvalidPipelineOperator`.
    pub const INVALID_PIPELINE_OPERATOR: i32 = 168;
    /// `QueryFeatureNotAllowed`.
    pub const QUERY_FEATURE_NOT_ALLOWED: i32 = 224;
    /// `QueryExceededMemoryLimitNoDiskUseAllowed`.
    pub const NO_DISK_USE_ALLOWED: i32 = 292;
    /// `BSONObjectTooLarge`.
    pub const BSON_OBJECT_TOO_LARGE: i32 = 10334;
    /// `DuplicateKey`.
    pub const DUPLICATE_KEY: i32 = 11000;
}

/// The name MongoDB reports for an error code (`codeName`).
pub fn code_name(code: i32) -> Cow<'static, str> {
    let name = match code {
        codes::BAD_VALUE => "BadValue",
        codes::NO_SUCH_KEY => "NoSuchKey",
        codes::FAILED_TO_PARSE => "FailedToParse",
        codes::TYPE_MISMATCH => "TypeMismatch",
        codes::OVERFLOW => "Overflow",
        codes::ILLEGAL_OPERATION => "IllegalOperation",
        codes::PATH_NOT_VIABLE => "PathNotViable",
        codes::CONFLICTING_UPDATE_OPERATORS => "ConflictingUpdateOperators",
        codes::DOLLAR_PREFIXED_FIELD_NAME => "DollarPrefixedFieldName",
        codes::INVALID_ID_FIELD => "InvalidIdField",
        codes::NOT_SINGLE_VALUE_FIELD => "NotSingleValueField",
        codes::EMPTY_FIELD_NAME => "EmptyFieldName",
        codes::DOTTED_FIELD_NAME => "DottedFieldName",
        codes::IMMUTABLE_FIELD => "ImmutableField",
        codes::INVALID_OPTIONS => "InvalidOptions",
        codes::EXCEEDED_MEMORY_LIMIT => "ExceededMemoryLimit",
        codes::INVALID_PIPELINE_OPERATOR => "InvalidPipelineOperator",
        codes::QUERY_FEATURE_NOT_ALLOWED => "QueryFeatureNotAllowed",
        codes::NO_DISK_USE_ALLOWED => "QueryExceededMemoryLimitNoDiskUseAllowed",
        codes::BSON_OBJECT_TOO_LARGE => "BSONObjectTooLarge",
        codes::DUPLICATE_KEY => "DuplicateKey",
        _ => return Cow::Owned(format!("Location{code}")),
    };
    Cow::Borrowed(name)
}

/// Why the engine refused a request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Error {
    /// MongoDB refuses the request: its error code and message, as a server sends them.
    Server {
        /// The code (`code`); [`code_name`] gives its name.
        code: i32,
        /// The message (`errmsg`).
        message: String,
    },
    /// Valid MongoDB that the in-memory engine does not implement. The engine never answers such
    /// a request with a guess: the message names the operator, stage or option.
    NotImplemented {
        /// What is missing, such as `the $text query operator`.
        feature: String,
    },
}

impl Error {
    /// A refusal with MongoDB's code and message.
    pub fn server(code: i32, message: impl Into<String>) -> Self {
        Self::Server { code, message: message.into() }
    }

    /// `BadValue` (2).
    pub fn bad_value(message: impl Into<String>) -> Self {
        Self::server(codes::BAD_VALUE, message)
    }

    /// `FailedToParse` (9).
    pub fn failed_to_parse(message: impl Into<String>) -> Self {
        Self::server(codes::FAILED_TO_PARSE, message)
    }

    /// `TypeMismatch` (14).
    pub fn type_mismatch(message: impl Into<String>) -> Self {
        Self::server(codes::TYPE_MISMATCH, message)
    }

    /// Something the engine does not implement, named for the message.
    pub fn not_implemented(feature: impl Into<String>) -> Self {
        Self::NotImplemented { feature: feature.into() }
    }

    /// The MongoDB error code, or `None` for [`Error::NotImplemented`].
    pub fn code(&self) -> Option<i32> {
        match self {
            Self::Server { code, .. } => Some(*code),
            Self::NotImplemented { .. } => None,
        }
    }

    /// The MongoDB code name, or `None` for [`Error::NotImplemented`].
    pub fn code_name(&self) -> Option<Cow<'static, str>> {
        self.code().map(code_name)
    }

    /// The message: MongoDB's `errmsg`, or what is not implemented.
    pub fn message(&self) -> Cow<'_, str> {
        match self {
            Self::Server { message, .. } => Cow::Borrowed(message),
            Self::NotImplemented { feature } => Cow::Owned(format!(
                "bsonic's in-memory MongoDB does not implement {feature}; run this against a MongoDB server"
            )),
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Server { code, message } => write!(formatter, "{message} (code {code}, {})", code_name(*code)),
            Self::NotImplemented { .. } => formatter.write_str(&self.message()),
        }
    }
}

impl std::error::Error for Error {}

/// The result of the engine's operations.
pub type Result<T, E = Error> = std::result::Result<T, E>;
