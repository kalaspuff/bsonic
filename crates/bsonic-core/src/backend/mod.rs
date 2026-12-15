//! The backend port: what the [`Client`](crate::Client) needs from a MongoDB deployment.
//!
//! [`driver::DriverBackend`] implements it on the official MongoDB driver. Requests and
//! documents are raw BSON ([`RawDocumentBuf`]); the client has checked them already (operators,
//! `_id`), so a backend only carries them out. Another backend (an in-memory one for tests) plugs
//! in by implementing [`Backend`], [`CursorPort`] and [`SessionPort`] (and [`ChangeStreamPort`]
//! for change streams, which [`Backend::watch`] refuses by default):
//!
//! * cursors and change streams hand over whole batches, as the server's replies do;
//! * operations on documents, commands and the batches of their cursors run in a session when
//!   they are given one, and a session may run a transaction;
//! * failures are [`Error`](crate::Error)s with MongoDB's codes, labels and kinds
//!   ([`Error::server`](crate::Error::server), [`Error::duplicate_key`](crate::Error::duplicate_key)),
//!   so that callers see the same errors from every backend.

pub mod bulk;
pub mod driver;
pub mod memory;

use std::any::Any;
use std::fmt;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use bson::{RawArray, RawArrayBuf, RawBson, RawBsonRef, RawDocument, RawDocumentBuf};

use crate::config::{Concerns, WriteConcernConfig};
use crate::error::{Error, ErrorKind, Result};

/// A collection: the name of its database and its own.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Namespace {
    /// The database.
    pub database: String,
    /// The collection.
    pub collection: String,
}

impl Namespace {
    /// The collection `collection` of the database `database`.
    pub fn new(database: impl Into<String>, collection: impl Into<String>) -> Self {
        Self { database: database.into(), collection: collection.into() }
    }
}

impl fmt::Display for Namespace {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}.{}", self.database, self.collection)
    }
}

/// The version of a MongoDB server (`8.0.4`), as its `buildInfo` reports it. A pre-release
/// suffix (`-rc1`) is left out. Versions compare in release order.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct ServerVersion {
    /// 8 in 8.0.4.
    pub major: u32,
    /// 0 in 8.0.4.
    pub minor: u32,
    /// 4 in 8.0.4.
    pub patch: u32,
}

impl ServerVersion {
    /// `major.minor.patch`.
    pub const fn new(major: u32, minor: u32, patch: u32) -> Self {
        Self { major, minor, patch }
    }

    /// The version of a `buildInfo` reply: its `versionArray` (`[8, 0, 4, 0]`), else its
    /// `version` (`"8.0.4"`).
    pub fn from_build_info(reply: &RawDocument) -> Result<Self> {
        let number = |part: RawBsonRef<'_>| match part {
            RawBsonRef::Int32(number) => u32::try_from(number).ok(),
            RawBsonRef::Int64(number) => u32::try_from(number).ok(),
            _ => None,
        };
        let from_array = reply.get_array("versionArray").ok().and_then(|array| {
            let mut parts = array.into_iter().map(|part| part.ok().and_then(number));
            Some(Self::new(parts.next()??, parts.next()??, parts.next()??))
        });
        from_array.or_else(|| reply.get_str("version").ok().and_then(Self::parse)).ok_or_else(|| {
            Error::new(ErrorKind::InvalidResponse, "the server's buildInfo reply has no version it can read")
        })
    }

    /// Parses `"8.0.4"` (`"8.0"` is 8.0.0); a pre-release suffix (`"8.1.0-rc1"`) is left out.
    pub fn parse(text: &str) -> Option<Self> {
        let release = text.split(['-', '+']).next()?;
        let mut parts = release.split('.').map(str::parse::<u32>);
        let major = parts.next()?.ok()?;
        let minor = parts.next()?.ok()?;
        let patch = parts.next().map_or(Some(0), Result::ok)?;
        Some(Self::new(major, minor, patch))
    }
}

impl fmt::Display for ServerVersion {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}.{}.{}", self.major, self.minor, self.patch)
    }
}

/// The index a query uses.
#[derive(Clone, Debug, PartialEq)]
pub enum Hint {
    /// The index's name.
    Name(String),
    /// The index's key pattern.
    Keys(RawDocumentBuf),
}

/// Options shared by the operations that read or write documents matching a filter.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct QueryOptions {
    /// The index to use.
    pub hint: Option<Hint>,
    /// The collation (string comparison rules), as MongoDB's collation document.
    pub collation: Option<RawDocumentBuf>,
    /// A comment that shows up in the server's logs, profiler and `currentOp`.
    pub comment: Option<String>,
}

/// A `find` or `find_one`.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct FindRequest {
    /// The filter (`{}` matches every document).
    pub filter: RawDocumentBuf,
    /// The fields to return (`{"name": 1}`) or leave out (`{"secret": 0}`).
    pub projection: Option<RawDocumentBuf>,
    /// The order (`{"age": -1, "_id": 1}`).
    pub sort: Option<RawDocumentBuf>,
    /// Documents to skip.
    pub skip: Option<u64>,
    /// The largest number of documents to return (0: no limit).
    pub limit: Option<i64>,
    /// Documents per batch (the server's default when `None`).
    pub batch_size: Option<u32>,
    /// Time limit on the server.
    pub max_time: Option<Duration>,
    /// Whether the server may write temporary files for large sorts.
    pub allow_disk_use: Option<bool>,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// An update: a document of update operators, or a pipeline.
#[derive(Clone, Debug, PartialEq)]
pub enum Update {
    /// `{"$set": {...}, "$inc": {...}}`.
    Document(RawDocumentBuf),
    /// An aggregation pipeline (`[{"$set": {...}}]`).
    Pipeline(Vec<RawDocumentBuf>),
}

/// An `update_one` or `update_many`.
#[derive(Clone, Debug, PartialEq)]
pub struct UpdateRequest {
    /// Which documents to update.
    pub filter: RawDocumentBuf,
    /// What to change.
    pub update: Update,
    /// Update every matching document (`update_many`) rather than the first.
    pub many: bool,
    /// Insert a document when none matches.
    pub upsert: bool,
    /// Which array elements the filtered positional operator `$[name]` updates.
    pub array_filters: Option<Vec<RawDocumentBuf>>,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// A `replace_one`.
#[derive(Clone, Debug, PartialEq)]
pub struct ReplaceRequest {
    /// Which document to replace.
    pub filter: RawDocumentBuf,
    /// The new document (its `_id` stays).
    pub replacement: RawDocumentBuf,
    /// Insert the replacement when no document matches.
    pub upsert: bool,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// A `delete_one` or `delete_many`.
#[derive(Clone, Debug, PartialEq)]
pub struct DeleteRequest {
    /// Which documents to delete.
    pub filter: RawDocumentBuf,
    /// Delete every matching document (`delete_many`) rather than the first.
    pub many: bool,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// What a `find_one_and_*` does to the document it finds.
#[derive(Clone, Debug, PartialEq)]
pub enum Modification {
    /// Applies an update (`find_one_and_update`).
    Update {
        /// What to change.
        update: Update,
        /// Which array elements the filtered positional operator `$[name]` updates.
        array_filters: Option<Vec<RawDocumentBuf>>,
    },
    /// Replaces the document (`find_one_and_replace`; its `_id` stays).
    Replace(RawDocumentBuf),
    /// Deletes the document (`find_one_and_delete`).
    Delete,
}

/// A `find_one_and_update`, `find_one_and_replace` or `find_one_and_delete`: one document,
/// changed atomically and returned (MongoDB's `findAndModify`).
#[derive(Clone, Debug, PartialEq)]
pub struct FindAndModifyRequest {
    /// Which document (the first in `sort` order when several match).
    pub filter: RawDocumentBuf,
    /// What to do with it.
    pub modification: Modification,
    /// The order that picks the document among those that match.
    pub sort: Option<RawDocumentBuf>,
    /// The fields to return.
    pub projection: Option<RawDocumentBuf>,
    /// Insert a document when none matches (updates and replacements).
    pub upsert: bool,
    /// Return the document as it is after the change rather than before (updates and
    /// replacements; a deletion returns the deleted document).
    pub return_after: bool,
    /// Time limit on the server.
    pub max_time: Option<Duration>,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// A `count_documents`.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct CountRequest {
    /// Which documents to count.
    pub filter: RawDocumentBuf,
    /// Matching documents to skip.
    pub skip: Option<u64>,
    /// The largest count to return (0: no limit, as for [`FindRequest::limit`]; a backend is
    /// never given 0).
    pub limit: Option<u64>,
    /// Time limit on the server.
    pub max_time: Option<Duration>,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// A `distinct`: the distinct values of a field among the matching documents.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct DistinctRequest {
    /// The dotted path of the field (its stored names).
    pub key: String,
    /// Which documents to read the field of.
    pub filter: RawDocumentBuf,
    /// Time limit on the server.
    pub max_time: Option<Duration>,
    /// Hint (MongoDB 7.1 and later), collation and comment.
    pub options: QueryOptions,
}

/// An `aggregate` on a collection.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct AggregateRequest {
    /// The stages.
    pub pipeline: Vec<RawDocumentBuf>,
    /// Documents per batch (the server's default when `None`).
    pub batch_size: Option<u32>,
    /// Time limit on the server.
    pub max_time: Option<Duration>,
    /// Whether stages may write temporary files.
    pub allow_disk_use: Option<bool>,
    /// Variables the pipeline reads as `$$name`.
    pub let_vars: Option<RawDocumentBuf>,
    /// Hint, collation and comment.
    pub options: QueryOptions,
}

/// An index to create.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct IndexSpec {
    /// The key pattern (`{"email": 1}`, `{"location": "2dsphere"}`).
    pub keys: RawDocumentBuf,
    /// The name (MongoDB derives one from the keys when `None`: `email_1`).
    pub name: Option<String>,
    /// Refuse a second document with the same key.
    pub unique: Option<bool>,
    /// Leave out documents without the indexed fields.
    pub sparse: Option<bool>,
    /// Delete documents this long after the time in the indexed date field (a TTL index).
    pub expire_after: Option<Duration>,
    /// Index only the documents that match this filter.
    pub partial_filter: Option<RawDocumentBuf>,
    /// Hide the index from the query planner (it is still maintained).
    pub hidden: Option<bool>,
    /// The collation of the index.
    pub collation: Option<RawDocumentBuf>,
    /// A text index's weight of each field (`{"title": 10}`; 1 for the others).
    pub weights: Option<RawDocumentBuf>,
    /// A text index's language (`"english"` when `None`).
    pub default_language: Option<String>,
    /// The field of a document that names its language for a text index (`"language"` when `None`).
    pub language_override: Option<String>,
}

/// The collation `raw` describes, as the driver sends it, or `InvalidArgument` when it is not one
/// (no `locale`, a value of the wrong type or out of range). Unknown fields are left out, as the
/// driver leaves them out.
pub(crate) fn parse_collation(raw: Option<&RawDocumentBuf>) -> Result<Option<mongodb::options::Collation>> {
    raw.map(|raw| {
        if crate::mql::depth::check(raw.as_ref().into(), "").is_err() {
            return Err(Error::invalid_argument("invalid collation: it nests documents too deep"));
        }
        let document = bson::Document::try_from(raw.as_ref())
            .map_err(|error| Error::invalid_argument(format!("invalid BSON document: {error}")))?;
        // Since mongodb 3.11 a `Collation` deserializes only as a field of the driver's options:
        // read it as the collation of a delete's, by the driver's own rules.
        bson::deserialize_from_document::<mongodb::options::DeleteOptions>(bson::doc! {"collation": document})
            .map(|options| options.collation)
            .map_err(|error| {
                Error::invalid_argument(format!(
                    "invalid collation (a document such as {{\"locale\": \"en\", \"strength\": 2}}): {error}"
                ))
            })
    })
    .transpose()
    .map(Option::flatten)
}

/// The document the driver sends for `collation`: like reading one (`parse_collation`), writing
/// one goes through the driver's options since mongodb 3.11.
pub(crate) fn collation_document(collation: &mongodb::options::Collation) -> Result<RawDocumentBuf> {
    let mut options = mongodb::options::DeleteOptions::default();
    options.collation = Some(collation.clone());
    let invalid = |error: &dyn std::fmt::Display| Error::invalid_argument(format!("invalid collation: {error}"));
    let options = bson::serialize_to_raw_document_buf(&options).map_err(|error| invalid(&error))?;
    match options.get_document("collation") {
        Ok(document) => Ok(document.to_owned()),
        Err(error) => Err(invalid(&error)),
    }
}

/// The outcome of an update or a replacement.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct UpdateOutput {
    /// Documents that matched the filter.
    pub matched_count: u64,
    /// Documents that were changed.
    pub modified_count: u64,
    /// The `_id` of the document an upsert inserted.
    pub upserted_id: Option<RawBson>,
}

/// What one write of a bulk write does.
#[derive(Clone, Debug, PartialEq)]
pub enum WriteModel {
    /// Inserts a document (it has an `_id`).
    Insert(RawDocumentBuf),
    /// Updates one or every matching document.
    Update(UpdateRequest),
    /// Replaces one document.
    Replace(ReplaceRequest),
    /// Deletes one or every matching document.
    Delete(DeleteRequest),
}

/// One write of a bulk write: the collection it writes to, and what it does.
#[derive(Clone, Debug, PartialEq)]
pub struct Write {
    /// The collection.
    pub namespace: Namespace,
    /// What it does.
    pub model: WriteModel,
}

impl Write {
    /// A write of `model` to `namespace`.
    pub fn new(namespace: Namespace, model: WriteModel) -> Self {
        Self { namespace, model }
    }
}

/// What one write of a bulk write did.
#[derive(Clone, Debug, PartialEq)]
pub enum WriteOutcome {
    /// The document was inserted.
    Inserted,
    /// An update or a replacement: what it matched, changed or inserted.
    Updated(UpdateOutput),
    /// A deletion: how many documents it deleted.
    Deleted(u64),
    /// The server refused it: a [`ErrorKind::Write`] or [`ErrorKind::DuplicateKey`] error with
    /// the write's position in the bulk write.
    Failed(Error),
    /// It was not sent: an ordered bulk write stopped at an earlier write that failed, or the
    /// request that would have carried it failed before it was sent.
    NotSent,
    /// Its request was sent, and no answer came ([`BulkWriteOutput::error`] says why): it may
    /// have been applied or not.
    Unknown,
}

/// What a bulk write did.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct BulkWriteOutput {
    /// What each write did, in the order of the writes.
    pub outcomes: Vec<WriteOutcome>,
    /// A write concern error: writes were applied but not acknowledged as the write concern
    /// asks.
    pub write_concern_error: Option<Error>,
    /// What stopped a request before every write in it had an answer (a network failure, a
    /// time limit): the writes it left without one are [`WriteOutcome::Unknown`] or
    /// [`WriteOutcome::NotSent`].
    pub error: Option<Error>,
}

/// The documents of one batch of a cursor, as the server sent them: a BSON array whose values are
/// the documents.
pub struct Batch {
    source: Box<dyn BatchSource>,
}

impl Batch {
    /// A batch of the documents of `source`.
    pub fn new(source: impl BatchSource) -> Self {
        Self { source: Box::new(source) }
    }

    /// The documents.
    pub fn documents(&self) -> Result<&RawArray> {
        self.source.documents()
    }
}

impl fmt::Debug for Batch {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Batch").finish_non_exhaustive()
    }
}

/// Where the documents of a [`Batch`] are: the reply of the server (decoded without copying), or
/// an array a backend built.
pub trait BatchSource: Send + Sync + 'static {
    /// The documents, as a BSON array.
    fn documents(&self) -> Result<&RawArray>;
}

impl BatchSource for RawArrayBuf {
    fn documents(&self) -> Result<&RawArray> {
        Ok(self)
    }
}

/// The first batch of a cursor, and the cursor when the server has more.
#[derive(Debug)]
pub struct CursorPage {
    /// The first batch.
    pub batch: Batch,
    /// The rest, or `None` when the first batch was the last.
    pub cursor: Option<Box<dyn CursorPort>>,
}

/// A cursor on the server that has more batches.
///
/// Dropping it closes the cursor on the server (in the background) if it has more batches.
#[async_trait]
pub trait CursorPort: Send + fmt::Debug {
    /// The next batch, or `None` when there are no more. `session` is the session the cursor was
    /// opened in (the caller passes it again for each batch), or `None`.
    async fn next_batch(&mut self, session: Option<&mut dyn SessionPort>) -> Result<Option<Batch>>;

    /// Whether the server has no more batches (the last one closed the cursor): calling
    /// [`Self::next_batch`] again would return `None`.
    fn is_exhausted(&self) -> bool;
}

/// The label of errors after which a change stream can be opened again where it was.
pub(crate) const RESUMABLE_CHANGE_STREAM_ERROR: &str = "ResumableChangeStreamError";
/// The cursor is gone from the server (it was killed, or the server restarted).
pub(crate) const CURSOR_NOT_FOUND: i32 = 43;
/// The codes after which the change streams specification resumes a stream whose error has no
/// label: the server's state changed under the cursor (a failover, a shutdown, a stale shard
/// version) or the network failed. MongoDB 9.0 answers the `getMore` of a stream on a primary
/// that stepped down with `InterruptedDueToReplStateChange` (11602) and no label (#209).
pub(crate) const RESUMABLE_CODES: [i32; 17] =
    [6, 7, 63, 89, 91, 133, 150, 189, 234, 262, 9001, 10107, 11600, 11602, 13388, 13435, 13436];

/// Whether a change stream can be opened again after `error` (one of bsonic's): a network
/// error, the cursor gone from the server, or a server error labelled as resumable or of a code
/// the specification resumes after.
pub(crate) fn change_stream_resumable(error: &crate::error::Error) -> bool {
    error.has_label(RESUMABLE_CHANGE_STREAM_ERROR)
        || error.kind == crate::error::ErrorKind::Network
        || error.code.is_some_and(|code| code == CURSOR_NOT_FOUND || RESUMABLE_CODES.contains(&code))
}

/// What a change stream watches.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum WatchTarget {
    /// One collection.
    Collection(Namespace),
    /// Every collection of a database.
    Database(String),
    /// Every database of the deployment (but `admin`, `local` and `config`).
    Deployment,
}

/// What change events of updates carry as their `fullDocument`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum FullDocument {
    /// Nothing (inserts and replaces carry the document anyway).
    #[default]
    Default,
    /// The current majority-committed version of the document, read when the event is sent.
    UpdateLookup,
    /// The post-image, when the collection keeps them; else nothing.
    WhenAvailable,
    /// The post-image: the stream fails when it is missing.
    Required,
}

impl FullDocument {
    /// MongoDB's name (`"updateLookup"`).
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Default => "default",
            Self::UpdateLookup => "updateLookup",
            Self::WhenAvailable => "whenAvailable",
            Self::Required => "required",
        }
    }
}

/// What change events of updates, replaces and deletes carry as their
/// `fullDocumentBeforeChange` (pre-images, which the collection must keep).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum FullDocumentBeforeChange {
    /// Nothing.
    #[default]
    Off,
    /// The pre-image, when there is one.
    WhenAvailable,
    /// The pre-image: the stream fails when it is missing.
    Required,
}

impl FullDocumentBeforeChange {
    /// MongoDB's name (`"whenAvailable"`).
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::WhenAvailable => "whenAvailable",
            Self::Required => "required",
        }
    }
}

/// Where a change stream starts. Without one, it starts now.
#[derive(Clone, Debug, PartialEq)]
pub enum StartPoint {
    /// After the event of a resume token (`resumeAfter`); not after an invalidation.
    ResumeAfter(RawDocumentBuf),
    /// After the event of a resume token, also after an invalidation (`startAfter`).
    StartAfter(RawDocumentBuf),
    /// At a cluster time (`startAtOperationTime`).
    OperationTime(bson::Timestamp),
}

/// A change stream (`watch`).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct WatchRequest {
    /// Stages after `$changeStream` (`$match`, `$project`, ...): they must keep each event's
    /// `_id`, its resume token.
    pub pipeline: Vec<RawDocumentBuf>,
    /// What update events carry as their document.
    pub full_document: FullDocument,
    /// Whether events carry the document as it was before the change.
    pub full_document_before_change: FullDocumentBeforeChange,
    /// Where to start (default: now).
    pub start: Option<StartPoint>,
    /// Events per batch (the server's default when `None`).
    pub batch_size: Option<u32>,
    /// How long the server waits for new events before it answers a batch with none (the
    /// server's default, 1 s, when `None`).
    pub max_await_time: Option<Duration>,
    /// Report DDL events too (`create`, `createIndexes`, ...) and their extra fields.
    pub show_expanded_events: Option<bool>,
    /// The collation, as MongoDB's collation document.
    pub collation: Option<RawDocumentBuf>,
    /// A comment that shows up in the server's logs and profiler.
    pub comment: Option<String>,
}

/// A batch of change events.
#[derive(Debug)]
pub struct ChangeBatch {
    /// The events, as the server sent them (possibly none: nothing changed within the server's
    /// wait).
    pub batch: Batch,
    /// The token to resume after this batch: the server's `postBatchResumeToken`, else the
    /// `_id` of the batch's last event (or, for a batch without either, the token before it).
    pub resume_token: Option<RawDocumentBuf>,
    /// The errors after which the stream was opened again since the previous batch (a
    /// failover, a network error), as MongoDB's drivers resume change streams.
    pub resumed_after: Vec<Error>,
}

/// An open change stream ([`Backend::watch`]).
///
/// Dropping it closes the stream on the server (in the background).
#[async_trait]
pub trait ChangeStreamPort: Send + fmt::Debug {
    /// The next batch of events, which may be empty, or `None` once the stream has ended (an
    /// invalidation: the collection or database was dropped or renamed). The first call returns
    /// the events the opening returned, without I/O. Resumable errors (a failover, a network
    /// error) open the stream again from the last resume token, as MongoDB's drivers do; a
    /// cancelled call leaves the stream usable.
    async fn next_batch(&mut self) -> Result<Option<ChangeBatch>>;

    /// The token to resume after the batches returned so far, if there is one yet.
    fn resume_token(&self) -> Option<RawDocumentBuf>;

    /// Whether the stream has ended: [`Self::next_batch`] would return `None`.
    fn is_exhausted(&self) -> bool;
}

/// Options of a session.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SessionOptions {
    /// Whether the session's reads see its earlier writes, in order, whichever member they read
    /// from (causal consistency; on unless this says otherwise, or the session is a snapshot
    /// session).
    pub causal_consistency: Option<bool>,
    /// The options of the session's transactions, where a transaction's own options leave a
    /// value out.
    pub default_transaction: Option<TransactionOptions>,
    /// Whether the session's reads all see the data as of one point in time, the time of its
    /// first read (snapshot reads: read concern `"snapshot"` at one cluster time). A snapshot
    /// session reads only: it runs no writes and no transactions, and is not causally consistent.
    pub snapshot: Option<bool>,
}

/// Options of a transaction.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct TransactionOptions {
    /// The read concern of the transaction's reads (`"snapshot"`, `"majority"`, `"local"`).
    pub read_concern: Option<String>,
    /// The write concern of the commit.
    pub write_concern: Option<WriteConcernConfig>,
    /// The time limit of the commit on the server.
    pub max_commit_time: Option<Duration>,
}

/// A session of a backend ([`Backend::start_session`]): operations given the session see each
/// other's writes in order, and the session may run one transaction at a time.
///
/// One operation at a time uses a session (the [`Client`](crate::Client) sees to it). Dropping a
/// session aborts its transaction, if one is in progress, and ends the session.
#[async_trait]
pub trait SessionPort: Send + fmt::Debug + 'static {
    /// Whether a transaction is in progress: started, and neither committed nor aborted. A
    /// transaction whose commit was sent is no longer in progress, whatever the commit's outcome.
    fn in_transaction(&self) -> bool;

    /// Starts a transaction: the operations given the session until the commit (or the abort)
    /// are applied together, or not at all. A standalone server has no transactions: a backend
    /// that knows it talks to one refuses with [`Error::standalone`].
    async fn start_transaction(&mut self, options: TransactionOptions) -> Result<()>;

    /// Commits the transaction. An error labelled `UnknownTransactionCommitResult` leaves the
    /// outcome open: committing again is safe, and applies the transaction at most once. An
    /// error labelled `TransientTransactionError` means the transaction was aborted.
    async fn commit_transaction(&mut self) -> Result<()>;

    /// Aborts the transaction: its writes are discarded.
    async fn abort_transaction(&mut self) -> Result<()>;

    /// The session as [`Any`], so that a backend reaches its own type of session in the
    /// operations it is given one.
    fn as_any_mut(&mut self) -> &mut dyn Any;
}

/// What a deployment does for the client.
///
/// Operations that take a `session` run in it when it is `Some`; a backend refuses a session
/// it did not start.
#[async_trait]
pub trait Backend: Send + Sync + fmt::Debug + 'static {
    /// A short name of the backend (`"mongodb"`).
    fn name(&self) -> &'static str;

    /// This backend for operations with another read preference, read concern or write concern
    /// (those `concerns` gives replace the client's; they are valid), as a database, a collection
    /// or one call sets them; `None`: this backend as it is. Operations in a transaction use the
    /// transaction's instead. The default returns `None`: right for a backend that keeps one copy
    /// of the data, which every read sees and every write reaches; a backend of a replicated
    /// deployment overrides it.
    fn with_concerns(&self, concerns: &Concerns) -> Result<Option<Arc<dyn Backend>>> {
        let _ = concerns;
        Ok(None)
    }

    /// Whether a write may be sent again after a retryable error (a retryable write, which a
    /// standalone server does not support). The client counts no more attempts than commands
    /// for a write of a backend that says no, whatever connections it checked out
    /// ([`metrics::sending`](crate::metrics::sending)): the driver checks one out for a retry
    /// before it finds that it cannot send one. The default says yes, right for a backend that
    /// counts only the attempts it sends.
    fn retries_writes(&self) -> bool {
        true
    }

    /// Why no server could be selected for an operation that failed with
    /// [`ErrorKind::ServerSelection`](crate::error::ErrorKind::ServerSelection), in words: what
    /// each server was found to be, or why it could not be reached. `cursor`: the operation was a
    /// cursor's next batch, which only the server that opened the cursor can answer. `None` (the
    /// default): the error's own message says it.
    fn explain_selection(&self, _cursor: bool) -> Option<String> {
        None
    }

    /// The version of the deployment's servers: of the primary (or, during an election, of
    /// another member), or of the router of a sharded cluster. A backend that is not a MongoDB
    /// server reports the version whose behaviour it follows.
    async fn server_version(&self) -> Result<ServerVersion>;

    /// Starts a session.
    async fn start_session(&self, options: SessionOptions) -> Result<Box<dyn SessionPort>>;

    /// Runs a database command and returns the server's reply.
    async fn command(
        &self,
        database: &str,
        command: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawDocumentBuf>;

    /// The names of the databases.
    async fn list_database_names(&self) -> Result<Vec<String>>;

    /// Drops a database.
    async fn drop_database(&self, database: &str) -> Result<()>;

    /// The names of the collections of a database.
    async fn list_collection_names(&self, database: &str) -> Result<Vec<String>>;

    /// Inserts one document (it has an `_id`).
    async fn insert_one(
        &self,
        namespace: &Namespace,
        document: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()>;

    /// Inserts documents (each has an `_id`), in order when `ordered` (stopping at the first
    /// refused document).
    async fn insert_many(
        &self,
        namespace: &Namespace,
        documents: Vec<RawDocumentBuf>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()>;

    /// Finds documents. The cursor reads its batches in `session`, if one is given.
    async fn find(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage>;

    /// Finds the first document that matches (`request.limit` is ignored).
    async fn find_one(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>>;

    /// Updates one or every matching document.
    async fn update(
        &self,
        namespace: &Namespace,
        request: UpdateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput>;

    /// Replaces one document.
    async fn replace_one(
        &self,
        namespace: &Namespace,
        request: ReplaceRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput>;

    /// Deletes one or every matching document and returns how many were deleted.
    async fn delete(
        &self,
        namespace: &Namespace,
        request: DeleteRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64>;

    /// Runs writes on any collections, each with an outcome of its own, in order when `ordered`
    /// (stopping at the first that fails). Only failures that leave writes without an answer
    /// (the connection, a time limit) are an `Err`, and only when no write has an outcome yet;
    /// later ones are [`BulkWriteOutput::error`]. The default sends the inserts into each
    /// collection as `insert_many`s and every other write as a request of its own
    /// ([`bulk::write_each`]), as for servers before MongoDB 8.0, which have no `bulkWrite`
    /// command.
    async fn bulk_write(
        &self,
        writes: Vec<Write>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<BulkWriteOutput> {
        bulk::write_each(self, writes, ordered, session, &Arc::default()).await
    }

    /// Changes one document atomically and returns it (before or after the change, as the
    /// request asks), or `None` when nothing matched and nothing was inserted. The default
    /// refuses: the backend has no `findAndModify`.
    async fn find_and_modify(
        &self,
        namespace: &Namespace,
        request: FindAndModifyRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>> {
        let _ = (namespace, request, session);
        Err(Error::unsupported_by_backend(
            "find_one_and_update, find_one_and_replace and find_one_and_delete",
            self.name(),
        ))
    }

    /// Counts the matching documents.
    async fn count_documents(
        &self,
        namespace: &Namespace,
        request: CountRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64>;

    /// The distinct values of a field among the matching documents, as the server returns them:
    /// an array's elements count one by one, and a document without the field adds nothing. The
    /// default refuses: the backend has no `distinct`.
    async fn distinct(
        &self,
        namespace: &Namespace,
        request: DistinctRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawArrayBuf> {
        let _ = (namespace, request, session);
        Err(Error::unsupported_by_backend("distinct reads", self.name()))
    }

    /// Runs an aggregation pipeline on a collection. The cursor reads its batches in `session`,
    /// if one is given.
    async fn aggregate(
        &self,
        namespace: &Namespace,
        request: AggregateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage>;

    /// Creates indexes and returns their names.
    async fn create_indexes(&self, namespace: &Namespace, indexes: Vec<IndexSpec>) -> Result<Vec<String>>;

    /// The indexes of a collection, as MongoDB describes them.
    async fn list_indexes(&self, namespace: &Namespace) -> Result<CursorPage>;

    /// Drops an index by name.
    async fn drop_index(&self, namespace: &Namespace, name: &str) -> Result<()>;

    /// Drops a collection with its indexes (no error when it does not exist).
    async fn drop_collection(&self, namespace: &Namespace) -> Result<()>;

    /// Opens a change stream on a collection, a database or the deployment. Change streams need
    /// a replica set or a sharded cluster: a backend that knows it talks to a standalone server
    /// refuses with [`Error::standalone`]. The default refuses: the backend has no change
    /// streams.
    async fn watch(&self, target: WatchTarget, request: WatchRequest) -> Result<Box<dyn ChangeStreamPort>> {
        let _ = (target, request);
        Err(Error::unsupported_by_backend("change streams", self.name()))
    }

    /// Closes the connections. Calls in progress are not interrupted: the driver lets them finish
    /// (its pools wait for the connections they hold), the in-memory backend fails them with a
    /// shutdown error as they answer.
    async fn shutdown(&self);
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    #[test]
    fn collations_too_deep_for_a_server_are_refused_before_they_are_converted() {
        // The conversion recurses once per level: the bounded walk refuses a deep collation
        // first, whatever its depth, rather than overflow the stack.
        for deep in [201, 100_000] {
            let collation = crate::mql::depth::nest(&vec![("locale", 0x03); deep]);
            let error = parse_collation(Some(&collation)).unwrap_err();
            assert_eq!(error.kind, ErrorKind::InvalidArgument);
            assert!(error.message.contains("nests documents too deep"), "{}", error.message);
        }
        let collation = rawdoc! {"locale": "en", "strength": 2};
        assert!(parse_collation(Some(&collation)).expect("a collation").is_some());
    }

    #[test]
    fn collations_are_read_by_the_drivers_rules() {
        let collation = rawdoc! {
            "locale": "fr", "strength": 3, "caseLevel": true, "caseFirst": "upper", "numericOrdering": true,
            "alternate": "shifted", "maxVariable": "space", "normalization": false, "backwards": true,
        };
        let found = parse_collation(Some(&collation)).expect("a collation").expect("some");
        // Written back as it was read.
        assert_eq!(collation_document(&found).expect("a document"), collation);
        assert_eq!(found.locale, "fr");
        assert_eq!(found.strength.map(|strength| strength.to_string()), Some("3".into()));
        assert_eq!(found.case_level, Some(true));
        assert_eq!(found.case_first.map(|first| first.as_str()), Some("upper"));
        assert_eq!(found.numeric_ordering, Some(true));
        assert_eq!(found.alternate.map(|alternate| alternate.as_str()), Some("shifted"));
        assert_eq!(found.max_variable.map(|max| max.as_str()), Some("space"));
        assert_eq!(found.normalization, Some(false));
        assert_eq!(found.backwards, Some(true));
        // Unknown fields are left out, as the driver leaves them out.
        assert!(parse_collation(Some(&rawdoc! {"locale": "en", "unknown": 1})).expect("a collation").is_some());
        assert!(parse_collation(None).expect("none").is_none());
        for invalid in [
            rawdoc! {},
            rawdoc! {"locale": 1},
            rawdoc! {"locale": "en", "strength": 9},
            rawdoc! {"locale": "en", "caseFirst": "sideways"},
            rawdoc! {"locale": "en", "backwards": "yes"},
        ] {
            let error = parse_collation(Some(&invalid)).unwrap_err();
            assert_eq!(error.kind, ErrorKind::InvalidArgument);
            assert!(error.message.starts_with("invalid collation (a document such as"), "{}", error.message);
        }
    }

    #[test]
    fn versions_come_from_build_info() {
        let reply = rawdoc! { "version": "8.0.4", "versionArray": [8, 0, 4, 0], "ok": 1.0 };
        assert_eq!(ServerVersion::from_build_info(&reply).unwrap(), ServerVersion::new(8, 0, 4));
        // A pre-release: the array's last part is negative.
        let reply = rawdoc! { "version": "8.1.0-rc1", "versionArray": [8, 1, 0, -49] };
        assert_eq!(ServerVersion::from_build_info(&reply).unwrap(), ServerVersion::new(8, 1, 0));
        let reply = rawdoc! { "version": "7.0.12", "versionArray": [7_i64, 0_i64, 12_i64, 0_i64] };
        assert_eq!(ServerVersion::from_build_info(&reply).unwrap(), ServerVersion::new(7, 0, 12));
        // Without an array, from the text.
        assert_eq!(
            ServerVersion::from_build_info(&rawdoc! { "version": "9.0.8" }).unwrap(),
            ServerVersion::new(9, 0, 8)
        );
        let error = ServerVersion::from_build_info(&rawdoc! { "version": "dev" }).unwrap_err();
        assert_eq!(error.kind, ErrorKind::InvalidResponse);
        assert!(ServerVersion::from_build_info(&rawdoc! { "ok": 1.0 }).is_err());
    }

    #[test]
    fn versions_parse_and_compare_in_release_order() {
        assert_eq!(ServerVersion::parse("8.0.4"), Some(ServerVersion::new(8, 0, 4)));
        assert_eq!(ServerVersion::parse("8.1.0-rc1"), Some(ServerVersion::new(8, 1, 0)));
        assert_eq!(ServerVersion::parse("7.0"), Some(ServerVersion::new(7, 0, 0)));
        assert_eq!(ServerVersion::parse("8"), None);
        assert_eq!(ServerVersion::parse("8.x.1"), None);
        assert!(ServerVersion::new(7, 0, 48) < ServerVersion::new(7, 1, 0));
        assert!(ServerVersion::new(8, 0, 0) > ServerVersion::new(7, 3, 99));
        assert_eq!(ServerVersion::new(8, 0, 38).to_string(), "8.0.38");
    }
}
