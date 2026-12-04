//! Field paths of sorts, projections and aggregation expressions (`FieldPath`): dotted names
//! whose parts are not empty and do not start with `$`.

use super::Version;
use super::error::{Error, Result, codes};

/// The most parts a field path may have (`BSONDepth::getMaxAllowableDepth`).
pub(crate) const MAX_PARTS: usize = 200;

/// `$`-prefixed names that field paths may still use: the fields of a DBRef.
const ALLOWED_DOLLAR_NAMES: [&str; 4] = ["$id", "$ref", "$db", "$sortKey"];

/// Checks a dotted field path as the server's `FieldPath` does, with the messages of `version`.
pub fn validate(path: &str, version: Version) -> Result<()> {
    if path.is_empty() {
        return Err(Error::server(40352, "FieldPath cannot be constructed with empty string"));
    }
    if path.ends_with('.') {
        return Err(Error::server(40353, "FieldPath must not end with a '.'."));
    }
    if path.split('.').count() > MAX_PARTS {
        return Err(Error::server(codes::OVERFLOW, "FieldPath is too long"));
    }
    for part in path.split('.') {
        validate_name(part, version)?;
    }
    Ok(())
}

/// Checks one name of a field path (`FieldPath::uassertValidFieldName`).
pub fn validate_name(name: &str, version: Version) -> Result<()> {
    let (code, problem) = if name.is_empty() {
        (15998, "FieldPath field names may not be empty strings.".to_owned())
    } else if name.starts_with('$') && !ALLOWED_DOLLAR_NAMES.contains(&name) {
        match version {
            Version::V7_0 => (16410, "FieldPath field names may not start with '$'.".to_owned()),
            Version::V8_0 => (16410, format!("FieldPath field names may not start with '$', given '{name}'.")),
        }
    } else if name.contains('\0') {
        (16411, "FieldPath field names may not contain '\\0'.".to_owned())
    } else if name.contains('.') {
        match version {
            Version::V7_0 => (16412, "FieldPath field names may not contain '.'.".to_owned()),
            Version::V8_0 => (16412, format!("FieldPath field names may not contain '.', given '{name}'.")),
        }
    } else {
        return Ok(());
    };
    let message = match version {
        Version::V7_0 if code == 15998 => problem,
        Version::V7_0 => format!("{problem} Consider using $getField or $setField."),
        Version::V8_0 => {
            format!("Consider using $getField or $setField for a field path with '.' or '$'. :: caused by :: {problem}")
        }
    };
    Err(Error::server(code, message))
}
