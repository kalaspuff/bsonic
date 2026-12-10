//! # bsonic-core
//!
//! The Rust core of bsonic: everything that is protocol, timing, I/O or CPU heavy. It has no
//! Python dependency, so it can be used and tested from Rust alone.
//!
//! - [`Client`]: every operation, with the checks that keep values from becoming operators,
//!   `_id`s for new documents, the client-side time limit, metrics and events; [`Session`]s and
//!   their transactions.
//! - [`backend`]: the port to a deployment ([`backend::Backend`]), its implementation on the
//!   official MongoDB driver, and the in-memory MongoDB of tests ([`backend::memory`]).
//! - [`error`]: the small, typed set of errors that the Python layer maps to exceptions.
//! - [`gridfs`]: GridFS buckets: files stored as chunks, uploaded and downloaded in batches.
//! - [`mql`]: the in-memory query engine (filters, updates, sorts, projections and aggregation
//!   pipelines) that answers like a real mongod, and refuses what it does not implement.
//! - [`config`], [`datetime`], [`events`], [`metrics`], [`oid`] (fork-safe ObjectIds), [`timeseries`] (the
//!   meta field's documents as a time series collection stores them) and [`validate`].
//!
//! Documents are raw BSON ([`bson::RawDocumentBuf`]) from end to end: the Python binding encodes
//! them and decodes the server's replies in place.

pub mod backend;
pub mod client;
pub mod config;
pub mod datetime;
pub mod error;
pub mod events;
pub mod fork;
pub mod gridfs;
pub mod metrics;
pub mod mql;
pub mod oid;
pub mod timeseries;
pub mod tracker;
pub mod validate;

pub use bson;

pub use crate::backend::{
    Batch, ChangeBatch, ChangeStreamPort, CursorPage, CursorPort, FullDocument, FullDocumentBeforeChange, Namespace,
    ServerVersion, SessionOptions, StartPoint, TransactionOptions, WatchRequest, WatchTarget,
};
pub use crate::client::{Client, Session, Undelivered, delivering};
pub use crate::config::{ClientConfig, Concerns, ReadPreferenceConfig};
pub use crate::error::{Error, ErrorKind, Result};

/// Version of the core crate.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    #[test]
    fn version_is_the_workspace_version() {
        assert_eq!(super::VERSION, env!("CARGO_PKG_VERSION"));
        assert!(!super::VERSION.is_empty());
    }
}
