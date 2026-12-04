//! An in-memory MongoDB query engine: MongoDB's query language evaluated over BSON documents.
//!
//! bsonic's in-memory backend runs on this module. It evaluates what bsonic sends, the way a
//! MongoDB 7.0 or 8.0 server does, and refuses what such a server refuses, with its error codes
//! and messages. What it does not implement it refuses with [`Error::NotImplemented`], naming
//! the operator: it never answers with a guess. docs/parity records what the differential tests
//! asked real servers and what they answered.

pub mod accumulator;
pub mod collation;
pub mod compare;
pub mod decimal;
pub mod dependencies;
pub mod depth;
pub mod display;
pub mod document;
pub mod error;
pub mod expression;
pub mod field_path;
pub mod filter;
pub mod find;
pub mod order;
pub mod path;
pub mod pipeline;
pub mod projection;
pub mod regex;
mod sort;
pub mod update;
pub mod value;

pub use collation::Collator;
pub use error::{Error, Result};

/// The MongoDB release whose answers the engine gives where releases differ (mostly in the
/// wording of errors).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Version {
    /// MongoDB 7.0.
    V7_0,
    /// MongoDB 8.0.
    #[default]
    V8_0,
}

impl Version {
    /// The release of a server version string (`"7.0.12"`), if the engine follows it.
    pub fn from_server_version(version: &str) -> Option<Version> {
        let mut parts = version.split('.');
        match (parts.next()?, parts.next()?) {
            ("7", "0") => Some(Version::V7_0),
            ("8", "0") => Some(Version::V8_0),
            _ => None,
        }
    }
}

/// What every evaluation depends on: the release the engine follows, and the collation of
/// string comparisons.
#[derive(Clone, Debug, Default)]
pub struct Options {
    /// The release whose answers to give.
    pub version: Version,
    /// How strings compare.
    pub collator: Collator,
}

impl Options {
    /// The options of a release, with the simple collation.
    pub fn new(version: Version) -> Self {
        Options { version, collator: Collator::simple() }
    }
}
