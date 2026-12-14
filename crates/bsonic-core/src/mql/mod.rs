//! An in-memory MongoDB query engine: MongoDB's query language evaluated over BSON documents.
//!
//! bsonic's in-memory backend runs on this module. It evaluates what bsonic sends, the way a
//! MongoDB 7.0 or 8.0 server does, and refuses what such a server refuses, with its error codes
//! and messages. What it does not implement it refuses with [`Error::NotImplemented`], naming
//! the operator: it never answers with a guess. docs/parity records what the differential tests
//! asked real servers and what they answered.

pub mod accumulator;
pub mod budget;
pub mod collation;
pub mod compare;
pub mod deadline;
pub mod decimal;
pub mod dependencies;
pub mod depth;
pub mod display;
pub mod distinct;
pub mod document;
pub mod error;
pub mod expression;
pub mod field_path;
pub mod filter;
pub mod find;
pub mod geo;
pub mod order;
pub mod path;
pub mod pipeline;
pub mod projection;
pub mod regex;
pub mod size;
mod sort;
pub mod update;
pub mod value;

use std::sync::Arc;

use bson::{Bson, DateTime};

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

/// What every evaluation depends on: the release the engine follows, the collation of string
/// comparisons, and the constants of the command.
#[derive(Clone, Debug, Default)]
pub struct Options {
    /// The release whose answers to give.
    pub version: Version,
    /// How strings compare.
    pub collator: Collator,
    /// The constants the command's expressions read.
    pub(crate) constants: Arc<Constants>,
}

/// The constants of a command, which its expressions read and the optimizer folds
/// (`Variables::hasConstantValue`): its `let` variables, and the time `$$NOW` gives.
#[derive(Clone, Debug, Default)]
pub(crate) struct Constants {
    /// The `let` variables, in the order they were defined, with their values (`None`: missing).
    pub variables: Vec<(String, Option<Bson>)>,
    /// The time `$$NOW` gives; `None`: the time the expression is optimized.
    pub now: Option<DateTime>,
}

impl Constants {
    /// The index of the variable a name defines, the last one of that name.
    pub fn find(&self, name: &str) -> Option<usize> {
        self.variables.iter().rposition(|(defined, _)| defined == name)
    }
}

impl Options {
    /// The options of a release, with the simple collation.
    pub fn new(version: Version) -> Self {
        Options { version, collator: Collator::simple(), constants: Arc::default() }
    }

    /// These options for a command that runs at `now`: `$$NOW` gives that time in all its
    /// expressions, as the server gives one time to all those of a command.
    pub fn at(&self, now: DateTime) -> Options {
        let constants = Constants { now: Some(now), ..(*self.constants).clone() };
        Options { constants: Arc::new(constants), ..self.clone() }
    }
}
