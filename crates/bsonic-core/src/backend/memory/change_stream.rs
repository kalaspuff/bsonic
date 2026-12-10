//! Change streams of an in-memory deployment: the events of its oplog ([`super::oplog`]), as
//! MongoDB 7.0 and 8.0 report them.
//!
//! A stream opens with an `aggregate` and reads its batches with `getMore`s, which faults meet
//! as they meet a server's commands. The opening starts the oplog if no stream started it before,
//! and finds where the stream starts: now, after a resume token, or at a cluster time. Each batch
//! holds the events of the entries after that point that the stream watches (a collection, a
//! database, or the deployment), each built in the server's field order and passed through the
//! stream's stages; a `getMore` that finds none waits for writes up to the stream's
//! `max_await_time`. Dropping the watched collection (or database) reports the drop and an
//! invalidation, which ends the stream. A stream that shows expanded events also reports the
//! creations, indexes and `collMod`s of collections, with each event's `collectionUUID`.
//!
//! After a resumable error (a fault labelled `ResumableChangeStreamError`, or of a code the
//! change streams specification resumes after) the stream opens again from its last resume token,
//! as the driver's streams do ([`crate::backend::driver`]): an opening that fails so too is
//! returned, and the next call tries again.

use std::collections::VecDeque;
use std::sync::Arc;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use bson::{Bson, RawArrayBuf, RawBsonRef, RawDocument, RawDocumentBuf, cstr, doc, rawdoc};

use super::oplog::{self, Change, Entry, Mark, Token, key_of, order, server};
use super::state::{State, Stored};
use super::{Command, MemoryBackend, Retry, Step, engine_error};
use crate::backend::{
    Batch, ChangeBatch, ChangeStreamPort, FullDocument, FullDocumentBeforeChange, Namespace, StartPoint, WatchRequest,
    WatchTarget, change_stream_resumable,
};
use crate::error::{Error, Result};
use crate::mql;
use crate::mql::display::{self, Length};
use crate::mql::expression::Context;
use crate::mql::pipeline::{Applied, ChangeStreamPipeline};
use crate::mql::value::{Doc, Value};

/// The events of a first batch when the request sets no batch size (the server's default).
const DEFAULT_FIRST_BATCH: usize = 101;
/// The most bytes of events a batch holds.
const MAX_BATCH_BYTES: usize = 16 * 1024 * 1024;
/// The largest event a reply holds (`BSONObjMaxInternalSize`): a larger one fails the batch.
const MAX_EVENT_BYTES: usize = 16 * 1024 * 1024 + 16 * 1024;
/// The largest event `$changeStreamSplitLargeEvent` leaves whole, with its token
/// (`kBSONObjMaxChangeEventSize`).
const MAX_UNSPLIT_BYTES: usize = MAX_EVENT_BYTES - 8 * 1024;
/// How long a `getMore` waits for events when the stream sets no `max_await_time`.
const DEFAULT_WAIT: Duration = Duration::from_secs(1);

/// What a stream is, which its openings and batches share.
#[derive(Debug)]
struct Config {
    target: WatchTarget,
    /// The watched collection, for the commands that faults match.
    namespace: Option<Namespace>,
    pipeline: Result<ChangeStreamPipeline>,
    full_document: FullDocument,
    before: FullDocumentBeforeChange,
    batch_size: Option<u32>,
    wait: Duration,
    /// Where the stream was asked to start.
    start: Option<StartPoint>,
    /// Whether it shows expanded events (`showExpandedEvents`): the creations, indexes and
    /// `collMod`s of collections, the drops of views and time series collections, and each
    /// event's `collectionUUID`.
    expanded: bool,
    /// Whether creations name what they created (`nsType`: MongoDB 8.0 and later).
    ns_type: bool,
}

/// Where a stream is in the oplog.
#[derive(Clone, Copy, Debug)]
struct Position {
    /// The next entry to read.
    seq: u64,
    /// The fragments of that entry's event already returned (`Some(n)`: up to fragment `n`).
    done: Option<u32>,
    /// Entries before this cluster time are left out (a stream started at a later time than
    /// the latest entry).
    not_before: Option<bson::Timestamp>,
    /// The stream was resumed after an event it would not have reported: its next event fails
    /// it (280), as a server's does.
    unseen: bool,
}

/// An event made, with its token.
#[derive(Clone, Debug)]
struct Made {
    event: RawDocumentBuf,
    token: RawDocumentBuf,
}

/// What a batch read.
#[derive(Debug)]
struct Scanned {
    events: RawArrayBuf,
    /// The events made that the batch did not hold (fragments of a split event), for the next.
    pending: VecDeque<Made>,
    position: Position,
    /// The batch's resume token.
    token: RawDocumentBuf,
    /// Whether the stream ends once the events pending are handed over (an invalidation was
    /// made).
    ending: bool,
    /// Whether it holds events.
    any: bool,
}

/// An open change stream of an in-memory deployment.
pub(super) struct MemoryChangeStream {
    backend: MemoryBackend,
    config: Arc<Config>,
    position: Position,
    pending: VecDeque<Made>,
    /// The batch the opening returned, not yet handed over.
    first: Option<ChangeBatch>,
    resume_token: Option<RawDocumentBuf>,
    /// Whether a batch with events was handed over (a resume then uses `resumeAfter`).
    events_returned: bool,
    /// A resumable error was met: the stream is opened again before the next batch.
    resuming: bool,
    resumed_after: Vec<Error>,
    /// The stream ends once its pending events are handed over (an invalidation was made).
    ending: bool,
    exhausted: bool,
}

impl std::fmt::Debug for MemoryChangeStream {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MemoryChangeStream")
            .field("target", &self.config.target)
            .field("seq", &self.position.seq)
            .field("exhausted", &self.exhausted)
            .finish_non_exhaustive()
    }
}

impl MemoryChangeStream {
    /// Opens a stream (the `aggregate`), with its first batch.
    pub(super) async fn open(backend: MemoryBackend, target: WatchTarget, request: WatchRequest) -> Result<Self> {
        let database = match &target {
            WatchTarget::Collection(namespace) => namespace.database.clone(),
            WatchTarget::Database(name) => name.clone(),
            WatchTarget::Deployment => "admin".to_owned(),
        };
        let mut stages = RawArrayBuf::new();
        for stage in &request.pipeline {
            stages.push(stage.as_ref());
        }
        let pipeline = ChangeStreamPipeline::parse(mql::value::Arr::Raw(&stages), &database, backend.engine())
            .map_err(engine_error);
        let config = Arc::new(Config {
            namespace: match &target {
                WatchTarget::Collection(namespace) => Some(namespace.clone()),
                _ => None,
            },
            target,
            pipeline,
            full_document: request.full_document,
            before: request.full_document_before_change,
            batch_size: request.batch_size,
            wait: request.max_await_time.unwrap_or(DEFAULT_WAIT),
            start: request.start,
            expanded: request.show_expanded_events == Some(true),
            ns_type: backend.engine().version >= mql::Version::V8_0,
        });
        let start = config.start.clone();
        let (position, scanned) = aggregate(&backend, &config, start.as_ref()).await?;
        let mut stream = MemoryChangeStream {
            backend,
            config,
            position,
            pending: VecDeque::new(),
            first: None,
            resume_token: match &start {
                Some(StartPoint::ResumeAfter(token) | StartPoint::StartAfter(token)) => Some(token.clone()),
                _ => None,
            },
            events_returned: false,
            resuming: false,
            resumed_after: Vec::new(),
            ending: false,
            exhausted: false,
        };
        let first = stream.deliver(scanned);
        stream.first = Some(first);
        Ok(stream)
    }

    /// Where a resumed stream starts (the change streams specification's rules).
    fn resume_point(&self) -> Option<StartPoint> {
        match &self.resume_token {
            Some(token) if matches!(self.config.start, Some(StartPoint::StartAfter(_))) && !self.events_returned => {
                Some(StartPoint::StartAfter(token.clone()))
            }
            Some(token) => Some(StartPoint::ResumeAfter(token.clone())),
            None => self.config.start.clone(),
        }
    }

    /// Takes in what a batch read, and hands it over.
    fn deliver(&mut self, scanned: Scanned) -> ChangeBatch {
        self.position = scanned.position;
        self.pending = scanned.pending;
        self.events_returned |= scanned.any;
        self.resume_token = Some(scanned.token);
        self.ending = scanned.ending;
        if self.ending && self.pending.is_empty() {
            self.exhausted = true;
        }
        ChangeBatch {
            batch: Batch::new(scanned.events),
            resume_token: self.resume_token.clone(),
            resumed_after: std::mem::take(&mut self.resumed_after),
        }
    }

    /// The next batch (`getMore`): what the oplog has after the stream's position, or, when it
    /// has nothing for it, what comes within the stream's wait.
    async fn get_more(&self) -> Result<Scanned> {
        let store = &self.backend.store;
        let deadline = Instant::now() + self.config.wait;
        let size = self.config.batch_size.filter(|size| *size > 0).map(|size| size as usize);
        let command = Command::read("getMore", self.config.namespace.as_ref(), Retry::Never);
        let mut notified = Box::pin(store.events.notified());
        notified.as_mut().enable();
        let (position, pending, ending) = (self.position, &self.pending, self.ending);
        let config = &self.config;
        let mut scanned = self
            .backend
            .run(command, None, |state, _| Step::Done(scan(state, config, position, pending, ending, size, "getMore")))
            .await?;
        loop {
            if scanned.any || scanned.ending || !scanned.pending.is_empty() {
                return Ok(scanned);
            }
            if tokio::time::timeout_at(deadline.into(), notified.as_mut()).await.is_err() {
                return Ok(scanned);
            }
            if self.backend.closed.load(std::sync::atomic::Ordering::Acquire) {
                return Err(Error::shutdown());
            }
            notified = Box::pin(store.events.notified());
            notified.as_mut().enable();
            let state = store.state.lock();
            scanned = scan(&state, config, position, pending, ending, size, "getMore")?;
        }
    }
}

#[async_trait]
impl ChangeStreamPort for MemoryChangeStream {
    async fn next_batch(&mut self) -> Result<Option<ChangeBatch>> {
        if let Some(first) = self.first.take() {
            return Ok(Some(first));
        }
        if self.exhausted {
            return Ok(None);
        }
        loop {
            if self.resuming {
                let point = self.resume_point();
                return match aggregate(&self.backend, &self.config, point.as_ref()).await {
                    Ok((position, scanned)) => {
                        self.resuming = false;
                        self.position = position;
                        self.pending.clear();
                        Ok(Some(self.deliver(scanned)))
                    }
                    // Not open again yet: the error is returned, and the next call tries again.
                    Err(error) if change_stream_resumable(&error) => Err(error),
                    Err(error) => {
                        self.exhausted = true;
                        Err(error)
                    }
                };
            }
            match self.get_more().await {
                Ok(scanned) => return Ok(Some(self.deliver(scanned))),
                Err(error) if change_stream_resumable(&error) => {
                    self.resuming = true;
                    self.resumed_after.push(error);
                }
                Err(error) => {
                    self.exhausted = true;
                    return Err(error);
                }
            }
        }
    }

    fn resume_token(&self) -> Option<RawDocumentBuf> {
        self.resume_token.clone()
    }

    fn is_exhausted(&self) -> bool {
        self.exhausted && self.first.is_none()
    }
}

/// Opens a stream from `start` (the `aggregate`): where it starts, and its first batch.
async fn aggregate(
    backend: &MemoryBackend,
    config: &Arc<Config>,
    start: Option<&StartPoint>,
) -> Result<(Position, Scanned)> {
    let mut command = Command::read("aggregate", config.namespace.as_ref(), Retry::Read);
    command.read_concern = backend.read_concern.as_deref();
    let size = match config.batch_size {
        Some(size) => size as usize,
        None => DEFAULT_FIRST_BATCH,
    };
    backend
        .run(command, None, |state, _| {
            Step::Done((|| {
                if let Err(error) = &config.pipeline {
                    return Err(error.clone());
                }
                check_target(state, &config.target)?;
                if !state.oplog.recording() {
                    let now = crate::mql::update::Clock::tick(&mut state.update_clock);
                    state.oplog.start(now);
                }
                let position = start_position(state, config, start)?;
                let scanned = scan(state, config, position, &VecDeque::new(), false, Some(size), "aggregate")?;
                Ok((position, scanned))
            })())
        })
        .await
}

/// Refuses a stream of what MongoDB opens none on: the internal databases and the system's
/// collections (73), and a view (166).
fn check_target(state: &State, target: &WatchTarget) -> Result<()> {
    let internal =
        |database: &str| server(73, format!("$changeStream may not be opened on the internal {database} database"));
    match target {
        WatchTarget::Collection(namespace) => {
            if matches!(namespace.database.as_str(), "admin" | "config" | "local") {
                return Err(internal(&namespace.database));
            }
            if namespace.collection.starts_with("system.") {
                return Err(server(
                    73,
                    format!("$changeStream may not be opened on the internal {namespace} collection"),
                ));
            }
            if state.collection(namespace).is_some_and(|collection| collection.view.is_some()) {
                return Err(server(166, format!("Namespace {namespace} is a view, not a collection")));
            }
            if state.collection(namespace).is_some_and(|collection| collection.timeseries.is_some()) {
                return Err(server(166, format!("Namespace {namespace} is a view, not a collection")));
            }
            Ok(())
        }
        WatchTarget::Database(database) if matches!(database.as_str(), "admin" | "config" | "local") => {
            Err(internal(database))
        }
        _ => Ok(()),
    }
}

/// Where a stream that opens now starts.
///
/// A token that is not this store's as it gave it (another store's, whose cluster times and
/// entries may be the same as this one's, or one with another cluster time) is read as a server
/// reads another deployment's, by its cluster time: an event's or an
/// invalidation's token is not found (280, at the first event the stream reads after that time,
/// or none while none comes), and a batch's token resumes from that time on. A time before the log
/// starts is history the store does not have (286). An invalidation's token starts only a stream
/// of the kind and target it ended (`startAfter`): a collection stream refuses a database's (260),
/// and the others fail at their first event (280).
fn start_position(state: &State, config: &Config, start: Option<&StartPoint>) -> Result<Position> {
    let log = &state.oplog;
    let lost =
        || server(286, "Resume of change stream was not possible, as the resume point may no longer be in the oplog.");
    let at = |seq| Position { seq, done: None, not_before: None, unseen: false };
    // From a cluster time on (`startAtOperationTime`, or a batch token of another deployment).
    let from_time = |time: bson::Timestamp, unseen: bool| {
        if log.lost_before(time) {
            return Err(lost());
        }
        let later = order(time) > order(log.latest());
        Ok(Position { not_before: later.then_some(time), unseen, ..at(log.position_at(time)) })
    };
    let (token, after_invalidate) = match start {
        None => return Ok(at(log.next())),
        Some(StartPoint::OperationTime(time)) => return from_time(*time, false),
        Some(StartPoint::ResumeAfter(token)) => (Token::parse(token)?, false),
        Some(StartPoint::StartAfter(token)) => (Token::parse(token)?, true),
    };
    match token.mark {
        Mark::Before => {
            // The cluster time of the entry before it, while the log has that entry (once it is
            // dropped, the entries from the token's on may still all be there).
            let before = token.seq.checked_sub(1).and_then(|before| log.get(before));
            if token.store != log.store() || before.is_some_and(|entry| entry.time != token.time) {
                return from_time(token.time, false);
            }
            if token.seq < log.first() {
                return Err(lost());
            }
            Ok(at(token.seq.min(log.next())))
        }
        Mark::Invalidate if !after_invalidate => Err(server(
            260,
            "Attempting to resume a change stream using 'resumeAfter' is not allowed from an invalidate notification",
        )),
        Mark::Invalidate | Mark::Event => {
            let Some(entry) = log.get(token.seq).filter(|entry| token.store == log.store() && entry.time == token.time)
            else {
                // Another deployment's, one of this store with another cluster time, or one no longer
                // in the log (its time is before the log's: lost).
                return from_time(token.time, true);
            };
            if token.mark == Mark::Event {
                let unseen = !watches(config, entry);
                return Ok(Position { done: Some(token.fragment), unseen, ..at(token.seq) });
            }
            // The invalidation of a stream of this kind on this target, or of another stream.
            if matches!(config.target, WatchTarget::Collection(_)) && matches!(entry.change, Change::DropDatabase) {
                return Err(server(
                    260,
                    "Attempted to resume a single-collection stream, but the resume token does not include a UUID",
                ));
            }
            let own = invalidates(&config.target, entry)
                && match &config.target {
                    WatchTarget::Collection(namespace) => entry.namespace == *namespace,
                    WatchTarget::Database(database) => entry.namespace.database == *database,
                    WatchTarget::Deployment => false,
                };
            Ok(Position { unseen: !own, ..at(token.seq + 1) })
        }
    }
}

/// Whether a stream of `config` reports the change of `entry`.
fn watches(config: &Config, entry: &Entry) -> bool {
    let shown = config.expanded
        || match entry.change {
            Change::Create { .. } | Change::CreateIndex { .. } | Change::DropIndex { .. } | Change::Modify { .. } => {
                false
            }
            // That of a view or a time series collection.
            Change::Drop => entry.uuid.is_some(),
            _ => true,
        };
    shown
        && match &config.target {
            WatchTarget::Collection(namespace) => {
                entry.namespace == *namespace && !matches!(entry.change, Change::DropDatabase)
            }
            WatchTarget::Database(database) => entry.seen_in(Some(database)),
            WatchTarget::Deployment => entry.seen_in(None),
        }
}

/// Whether the change of `entry` ends a stream of `target` (`isInvalidatingCommand`).
fn invalidates(target: &WatchTarget, entry: &Entry) -> bool {
    match target {
        WatchTarget::Collection(_) => matches!(entry.change, Change::Drop),
        WatchTarget::Database(_) => matches!(entry.change, Change::DropDatabase),
        WatchTarget::Deployment => false,
    }
}

/// The events after `position` that a batch of `size` events holds (no limit for `None`):
/// those `pending` first, then those of the oplog's entries, unless the stream is `ending` (an
/// invalidation was made: only what is pending is left).
fn scan(
    state: &State,
    config: &Config,
    mut position: Position,
    pending: &VecDeque<Made>,
    ending: bool,
    size: Option<usize>,
    command: &str,
) -> Result<Scanned> {
    let pipeline = config.pipeline.as_ref().map_err(Clone::clone)?;
    let context = Context { now: bson::DateTime::now(), ..Context::default() };
    let failed = |error: Error| executor_error(error, command);
    let mut batch = Filling::new(size);
    let mut pending = pending.clone();
    let mut ending = ending;
    let log = &state.oplog;
    while !batch.full() {
        if let Some(made) = pending.front() {
            if !batch.fits(&made.event) {
                break;
            }
            batch.push(pending.pop_front().expect("an event is pending"));
            continue;
        }
        if ending {
            break;
        }
        if position.seq < log.first() {
            return Err(failed(server(
                286,
                "Resume of change stream was not possible, as the resume point may no longer be in the oplog.",
            )));
        }
        let Some(entry) = log.get(position.seq) else { break };
        let done = position.done.take();
        position.seq += 1;
        if position.not_before.is_some_and(|time| order(entry.time) < order(time)) {
            continue;
        }
        if !watches(config, entry) {
            continue;
        }
        let token = Token { time: entry.time, seq: entry.seq, mark: Mark::Event, fragment: 0, store: log.store() };
        if std::mem::take(&mut position.unseen) {
            return Err(failed(server(
                280,
                format!(
                    "cannot resume stream; the resume token was not found. {}",
                    display::pipeline_value(Some(Value::Document(Doc::Raw(&token.to_document()))))
                ),
            )));
        }
        let event = event(state, config, entry, &token.to_document()).map_err(failed)?;
        let outputs = staged(pipeline, event, token, &context).map_err(failed)?;
        pending.extend(
            outputs
                .into_iter()
                .enumerate()
                .filter(|(fragment, _)| done.is_none_or(|done| *fragment as u32 > done))
                .map(|(_, made)| made),
        );
        if invalidates(&config.target, entry) {
            let token =
                Token { time: entry.time, seq: entry.seq, mark: Mark::Invalidate, fragment: 0, store: log.store() };
            let invalidation = invalidation(entry, &token.to_document());
            pending.extend(staged(pipeline, invalidation, token, &context).map_err(failed)?);
            // The stream ends after them, even when the stages dropped them.
            ending = true;
        }
    }
    // The token of a batch that stopped before what is left is that of its last event; else it
    // is the point the batch read up to.
    let stopped = batch.full() || !pending.is_empty();
    let token = match (&batch.last_token, position.done) {
        (Some(last), _) if stopped || ending => last.clone(),
        (_, Some(done)) => {
            let time = log.get(position.seq).map_or(log.latest(), |entry| entry.time);
            Token { time, seq: position.seq, mark: Mark::Event, fragment: done, store: log.store() }.to_document()
        }
        _ => Token {
            time: log.time_before(position.seq),
            seq: position.seq,
            mark: Mark::Before,
            fragment: 0,
            store: log.store(),
        }
        .to_document(),
    };
    Ok(Scanned { any: batch.count > 0, events: batch.events, pending, position, token, ending })
}

/// A batch being filled.
struct Filling {
    events: RawArrayBuf,
    count: usize,
    bytes: usize,
    size: Option<usize>,
    last_token: Option<RawDocumentBuf>,
}

impl Filling {
    fn new(size: Option<usize>) -> Self {
        Filling { events: RawArrayBuf::new(), count: 0, bytes: 0, size, last_token: None }
    }

    fn full(&self) -> bool {
        self.size.is_some_and(|size| self.count >= size)
    }

    /// Whether the batch holds `event` too (a first event always fits).
    fn fits(&self, event: &RawDocument) -> bool {
        self.count == 0 || self.bytes + event.as_bytes().len() <= MAX_BATCH_BYTES
    }

    fn push(&mut self, made: Made) {
        self.bytes += made.event.as_bytes().len();
        self.count += 1;
        self.events.push(made.event.as_ref());
        self.last_token = Some(made.token);
    }
}

/// An event after the stream's stages: none when they drop it, or its fragments when they
/// split it (`$changeStreamSplitLargeEvent`); refuses one whose token the stages changed (280)
/// and one too large for a reply (10334).
fn staged(
    pipeline: &ChangeStreamPipeline,
    event: RawDocumentBuf,
    token: Token,
    context: &Context,
) -> Result<Vec<Made>> {
    let token_document = token.to_document();
    let event = if pipeline.is_empty() {
        event
    } else {
        match pipeline.apply(Doc::Raw(&event), context).map_err(engine_error)? {
            Applied::Dropped => return Ok(Vec::new()),
            Applied::Unchanged => event,
            Applied::Changed(changed) => {
                let kept = changed.get("_id").is_some_and(|id| match id {
                    Bson::Document(id) => RawDocumentBuf::try_from(id).is_ok_and(|id| id == token_document),
                    _ => false,
                });
                if !kept {
                    let mut found = bson::Document::new();
                    if let Some(id) = changed.get("_id") {
                        found.insert("_id", id.clone());
                    }
                    let expected = doc! {"_id": bson::Document::try_from(token_document.as_ref()).unwrap_or_default()};
                    return Err(server(
                        280,
                        format!(
                            "Encountered an event whose _id field, which contains the resume token, was modified by \
                             the pipeline. Modifying the _id field of an event makes it impossible to resume the \
                             stream from that point. Only transformations that retain the unmodified _id field are \
                             allowed. Expected: {} but found: {}",
                            display::document(Doc::Owned(&expected), Length::Full),
                            display::document(Doc::Owned(&found), Length::Full)
                        ),
                    ));
                }
                RawDocumentBuf::try_from(&changed).map_err(|error| {
                    Error::new(
                        crate::error::ErrorKind::Other,
                        format!("internal error: an event could not be encoded: {error}"),
                    )
                })?
            }
        }
    };
    let size = event.as_bytes().len();
    if pipeline.splits() && size + token_document.as_bytes().len() > MAX_UNSPLIT_BYTES {
        return split(&event, token, MAX_UNSPLIT_BYTES - token_document.as_bytes().len());
    }
    if size > MAX_EVENT_BYTES {
        return Err(server(
            10334,
            format!(
                "BSONObj size: {size} (0x{size:X}) is invalid. Size must be between 0 and {MAX_EVENT_BYTES}(16MB) First \
                 element: {}",
                display::element("_id", Value::Document(Doc::Raw(&token_document)), Length::Full)
            ),
        ));
    }
    Ok(vec![Made { event, token: token_document }])
}

/// The fragments of an event too large for a reply (`splitChangeEvent`): its fields but `_id`,
/// smallest first, as many to each fragment as `limit` bytes hold, each fragment with a token of
/// its own and `splitEvent: {fragment, of}`.
fn split(event: &RawDocument, token: Token, limit: usize) -> Result<Vec<Made>> {
    let mut fields: Vec<(usize, &str, RawBsonRef<'_>)> = Vec::new();
    for element in event {
        let (key, value) = element.map_err(|error| {
            Error::new(crate::error::ErrorKind::Other, format!("internal error: an event could not be read: {error}"))
        })?;
        if key.as_str() != "_id" {
            let mut single = RawDocumentBuf::new();
            single.append(key, value);
            // The element's size: its document's, without the framing (4 + 1 bytes).
            fields.push((single.as_bytes().len() - 5, key.as_str(), value));
        }
    }
    if fields.is_empty() {
        return Err(server(7_182_502, "Cannot split an empty event or an event containing solely '_id' field"));
    }
    fields.sort_by(|a, b| (a.0, a.1).cmp(&(b.0, b.1)));
    let mut groups: Vec<Vec<usize>> = Vec::new();
    let skeleton = |fragment: u32| {
        let mut document = RawDocumentBuf::new();
        document.append(cstr!("_id"), Token { fragment, ..token }.to_document());
        let mut split = RawDocumentBuf::new();
        split.append(cstr!("fragment"), fragment as i32 + 1);
        split.append(cstr!("of"), 0);
        document.append(cstr!("splitEvent"), split);
        document
    };
    let mut index = 0;
    while index < fields.len() {
        let mut size = skeleton(groups.len() as u32).as_bytes().len();
        let mut group = Vec::new();
        loop {
            size += fields[index].0;
            group.push(index);
            index += 1;
            if index >= fields.len() || size + fields[index].0 > limit {
                break;
            }
        }
        if size > limit {
            return Err(server(
                7_182_500,
                format!(
                    "Splitting change event failed: fragment size {size} is greater than maximum allowed fragment size {limit}"
                ),
            ));
        }
        groups.push(group);
    }
    let of = groups.len() as i32;
    Ok(groups
        .into_iter()
        .enumerate()
        .map(|(fragment, group)| {
            let token = Token { fragment: fragment as u32, ..token }.to_document();
            let mut document = RawDocumentBuf::new();
            document.append(cstr!("_id"), token.clone());
            let mut split = RawDocumentBuf::new();
            split.append(cstr!("fragment"), fragment as i32 + 1);
            split.append(cstr!("of"), of);
            document.append(cstr!("splitEvent"), split);
            for index in group {
                let (_, key, value) = fields[index];
                if let Ok(key) = <&bson::raw::CStr>::try_from(key) {
                    document.append(key, value);
                }
            }
            Made { event: document, token }
        })
        .collect())
}

/// An "Executor error" of the command that read the events.
fn executor_error(error: Error, command: &str) -> Error {
    let prefix = match command {
        "getMore" => "Executor error during getMore",
        _ => "PlanExecutor error during aggregation",
    };
    let mut error = error;
    error.message = format!("{prefix} :: caused by :: {}", error.message);
    error
}

/// `{db, coll}`.
fn ns(namespace: &Namespace) -> RawDocumentBuf {
    let mut ns = RawDocumentBuf::new();
    ns.append(cstr!("db"), namespace.database.as_str());
    if !namespace.collection.is_empty() {
        ns.append(cstr!("coll"), namespace.collection.as_str());
    }
    ns
}

/// The event of an entry, in the server's field order.
fn event(state: &State, config: &Config, entry: &Entry, token: &RawDocument) -> Result<RawDocumentBuf> {
    let mut event = RawDocumentBuf::new();
    if let Some(txn) = &entry.txn {
        event.append(cstr!("txnNumber"), txn.number);
        event.append(cstr!("lsid"), txn.lsid.clone());
    }
    let operation = match &entry.change {
        Change::Insert { .. } => "insert",
        Change::Update { .. } => "update",
        Change::Replace { .. } => "replace",
        Change::Delete { .. } => "delete",
        Change::Drop => "drop",
        Change::DropDatabase => "dropDatabase",
        Change::Create { .. } => "create",
        Change::CreateIndex { .. } => "createIndexes",
        Change::DropIndex { .. } => "dropIndexes",
        Change::Modify { .. } => "modify",
    };
    event.append(cstr!("_id"), token.to_owned());
    event.append(cstr!("operationType"), operation);
    event.append(cstr!("clusterTime"), entry.time);
    if config.expanded
        && let Some(uuid) = &entry.uuid
    {
        event.append(cstr!("collectionUUID"), oplog::uuid_value(uuid));
    }
    event.append(cstr!("wallTime"), entry.wall);
    // The images an update's, a replacement's and a deletion's events carry: the pre-image is
    // looked up first (its absence fails a stream that requires it first).
    let before = |before: Option<&Stored>| -> Result<Option<Option<Stored>>> {
        match config.before {
            FullDocumentBeforeChange::Off => Ok(None),
            FullDocumentBeforeChange::WhenAvailable => Ok(Some(before.cloned())),
            FullDocumentBeforeChange::Required => match before {
                Some(before) => Ok(Some(Some(Arc::clone(before)))),
                None => Err(missing_image(entry, operation, "a pre-image for all update, delete and replace events")),
            },
        }
    };
    let append_image = |event: &mut RawDocumentBuf, key: &bson::raw::CStr, image: Option<Option<Stored>>| match image {
        None => {}
        Some(Some(document)) => event.append(key, &**document),
        Some(None) => event.append(key, bson::RawBson::Null),
    };
    match &entry.change {
        Change::Insert { document } => {
            event.append(cstr!("fullDocument"), &**document);
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("documentKey"), key_of(document));
        }
        Change::Update { key, delta, images } => {
            let pre = before(images.as_ref().map(|(before, _)| before))?;
            let after: Option<Option<Stored>> = match config.full_document {
                FullDocument::Default => None,
                FullDocument::UpdateLookup => Some(lookup(state, &entry.namespace, key)),
                FullDocument::WhenAvailable => Some(images.as_ref().map(|(_, after)| Arc::clone(after))),
                FullDocument::Required => match images {
                    Some((_, after)) => Some(Some(Arc::clone(after))),
                    None => return Err(missing_image(entry, operation, "a post-image for all update events")),
                },
            };
            append_image(&mut event, cstr!("fullDocument"), after);
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("documentKey"), key.clone());
            event.append(cstr!("updateDescription"), mql::update::diff::describe(delta, config.expanded));
            append_image(&mut event, cstr!("fullDocumentBeforeChange"), pre);
        }
        Change::Replace { key, document, before: previous } => {
            let pre = before(previous.as_ref())?;
            event.append(cstr!("fullDocument"), &**document);
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("documentKey"), key.clone());
            append_image(&mut event, cstr!("fullDocumentBeforeChange"), pre);
        }
        Change::Delete { key, before: previous } => {
            let pre = before(previous.as_ref())?;
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("documentKey"), key.clone());
            append_image(&mut event, cstr!("fullDocumentBeforeChange"), pre);
        }
        Change::Drop | Change::DropDatabase => event.append(cstr!("ns"), ns(&entry.namespace)),
        Change::Create { description, kind } => {
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("operationDescription"), description.clone());
            if config.ns_type {
                event.append(cstr!("nsType"), kind.name());
            }
        }
        Change::CreateIndex { spec } | Change::DropIndex { spec } => {
            event.append(cstr!("ns"), ns(&entry.namespace));
            let mut indexes = RawArrayBuf::new();
            indexes.push(spec.clone());
            event.append(cstr!("operationDescription"), rawdoc! { "indexes": indexes });
        }
        Change::Modify { description, before } => {
            event.append(cstr!("ns"), ns(&entry.namespace));
            event.append(cstr!("operationDescription"), description.clone());
            if let Some(before) = before {
                event.append(cstr!("stateBeforeChange"), before.clone());
            }
        }
    }
    Ok(event)
}

/// The invalidation after a drop.
fn invalidation(entry: &Entry, token: &RawDocument) -> RawDocumentBuf {
    let mut event = RawDocumentBuf::new();
    event.append(cstr!("_id"), token.to_owned());
    event.append(cstr!("operationType"), "invalidate");
    event.append(cstr!("clusterTime"), entry.time);
    event.append(cstr!("wallTime"), entry.wall);
    event
}

/// The error of a stream that requires an image the oplog does not have (47).
fn missing_image(entry: &Entry, operation: &str, what: &str) -> Error {
    let mut described = doc! {
        "operationType": operation,
        "ns": {"db": entry.namespace.database.as_str(), "coll": entry.namespace.collection.as_str()},
        "clusterTime": entry.time,
    };
    if let Some(txn) = &entry.txn {
        described.insert("txnNumber", txn.number);
    }
    server(
        47,
        format!(
            "Change stream was configured to require {what}, but the {} was not found for event: {}",
            if what.starts_with("a pre-image") { "pre-image" } else { "post-image" },
            display::pipeline_value(Some(Value::Document(Doc::Owned(&described))))
        ),
    )
}

/// The current version of the document of `key` (an update lookup), or `None` when it is gone.
fn lookup(state: &State, namespace: &Namespace, key: &RawDocument) -> Option<Stored> {
    let collection = state.collection(namespace)?;
    let id = key.get("_id").ok().flatten()?;
    let id = Bson::try_from(id).ok()?;
    let same = |document: &Stored| {
        document.get("_id").ok().flatten().is_some_and(|stored| {
            let stored = Bson::try_from(stored).ok();
            stored.is_some_and(|stored| {
                mql::compare::compare((&stored).into(), (&id).into(), &mql::Collator::simple()).is_eq()
            })
        })
    };
    let records = match collection.index("_id_") {
        Some(index) => {
            let mut records = Vec::new();
            index.lookup(&id, &mut records);
            records
        }
        None => {
            return collection.scan(super::state::Reader::Latest).into_iter().map(|(_, document)| document).find(same);
        }
    };
    records
        .into_iter()
        .find_map(|record| collection.record(record)?.latest().filter(|document| same(document)).cloned())
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;
    use crate::ServerVersion;
    use crate::backend::memory::{MemoryOptions, MemoryStore};
    use crate::backend::{Backend, Write, WriteModel};
    use crate::config::ClientConfig;

    fn store(version: ServerVersion) -> (MemoryStore, MemoryBackend) {
        let store =
            MemoryStore::new(MemoryOptions { server_version: version, ..MemoryOptions::default() }).expect("a store");
        let backend = store.backend(&ClientConfig::default());
        (store, backend)
    }

    fn namespace() -> Namespace {
        Namespace::new("db", "c")
    }

    fn request(start: Option<StartPoint>) -> WatchRequest {
        WatchRequest { start, max_await_time: Some(Duration::from_millis(10)), ..WatchRequest::default() }
    }

    async fn open(backend: &MemoryBackend, start: Option<StartPoint>) -> Result<Box<dyn ChangeStreamPort>> {
        backend.watch(WatchTarget::Collection(namespace()), request(start)).await
    }

    /// The events of the batches up to the first empty one after the first (that of the opening,
    /// which has none).
    async fn events(stream: &mut Box<dyn ChangeStreamPort>) -> Result<Vec<bson::Document>> {
        let mut events = Vec::new();
        let mut first = true;
        while let Some(batch) = stream.next_batch().await? {
            let documents = batch.batch.documents()?;
            let before = events.len();
            for event in documents {
                let event = event.expect("an event").as_document().expect("a document");
                events.push(bson::Document::try_from(event).expect("an event of valid BSON"));
            }
            if events.len() == before && !std::mem::take(&mut first) {
                break;
            }
            first = false;
        }
        Ok(events)
    }

    async fn insert(backend: &MemoryBackend, ids: impl IntoIterator<Item = i32>) {
        let documents = ids.into_iter().map(|id| rawdoc! {"_id": id}).collect();
        backend.insert_many(&namespace(), documents, true, None).await.expect("inserted");
    }

    /// How many cluster times the events have, in a row.
    fn times(events: &[bson::Document]) -> Vec<usize> {
        let mut runs: Vec<(bson::Timestamp, usize)> = Vec::new();
        for event in events {
            let time = event.get_timestamp("clusterTime").expect("a cluster time");
            match runs.last_mut() {
                Some((last, count)) if *last == time => *count += 1,
                _ => runs.push((time, 1)),
            }
        }
        runs.into_iter().map(|(_, count)| count).collect()
    }

    #[tokio::test]
    async fn writes_before_the_first_stream_are_not_recorded() {
        let (store, backend) = store(ServerVersion::new(8, 0, 0));
        insert(&backend, [1]).await;
        assert!(!store.shared.state.lock().oplog.recording());
        let mut stream = open(&backend, None).await.expect("a stream");
        insert(&backend, [2]).await;
        let events = events(&mut stream).await.expect("events");
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].get_document("documentKey").expect("a key"), &doc! {"_id": 2});
        // A cluster time from before the oplog started recording is no longer in it.
        let error = open(&backend, Some(StartPoint::OperationTime(bson::Timestamp { time: 1, increment: 0 })))
            .await
            .expect_err("refused");
        assert_eq!(error.code, Some(286));
    }

    #[tokio::test]
    async fn the_log_records_after_its_streams_close_and_resumes_them() {
        let (_store, backend) = store(ServerVersion::new(8, 0, 0));
        let mut stream = open(&backend, None).await.expect("a stream");
        insert(&backend, [1]).await;
        let first = events(&mut stream).await.expect("events");
        drop(stream);
        insert(&backend, [2, 3]).await;
        let token = raw_token(&first[0]);
        let mut resumed = open(&backend, Some(StartPoint::ResumeAfter(token))).await.expect("resumed");
        let ids: Vec<i32> = events(&mut resumed)
            .await
            .expect("events")
            .iter()
            .map(|event| event.get_document("documentKey").and_then(|key| key.get_i32("_id")).expect("an _id"))
            .collect();
        assert_eq!(ids, [2, 3]);
    }

    fn raw_token(event: &bson::Document) -> RawDocumentBuf {
        RawDocumentBuf::try_from(event.get_document("_id").expect("a token")).expect("raw")
    }

    #[tokio::test]
    async fn a_resume_point_the_log_dropped_or_a_reset_lost_fails_with_history_lost() {
        let (store, backend) = store(ServerVersion::new(8, 0, 0));
        let mut stream = open(&backend, None).await.expect("a stream");
        insert(&backend, [0]).await;
        let token = raw_token(&events(&mut stream).await.expect("events")[0]);
        // 70 MiB of documents: more than the log keeps.
        let large = "x".repeat(1 << 20);
        for id in 1..=70 {
            backend
                .insert_many(&namespace(), vec![rawdoc! {"_id": id, "a": large.as_str()}], true, None)
                .await
                .expect("inserted");
        }
        let error = open(&backend, Some(StartPoint::ResumeAfter(token))).await.expect_err("refused");
        assert_eq!((error.code, error.code_name.as_deref()), (Some(286), Some("ChangeStreamHistoryLost")));
        // So does the stream, which had read up to there.
        let error = events(&mut stream).await.expect_err("fell behind the log");
        assert_eq!(error.code, Some(286));
        let mut stream = open(&backend, None).await.expect("a stream");
        insert(&backend, [100]).await;
        let latest = raw_token(&events(&mut stream).await.expect("events")[0]);
        store.reset();
        let error = open(&backend, Some(StartPoint::ResumeAfter(latest))).await.expect_err("refused");
        assert_eq!(error.code, Some(286));
    }

    #[tokio::test]
    async fn a_stream_waits_for_the_next_write() {
        let (_store, backend) = store(ServerVersion::new(8, 0, 0));
        let request = WatchRequest { max_await_time: Some(Duration::from_secs(30)), ..WatchRequest::default() };
        let mut stream = backend.watch(WatchTarget::Collection(namespace()), request).await.expect("a stream");
        assert!(stream.next_batch().await.expect("the first batch").is_some());
        let writer = backend.clone();
        let started = Instant::now();
        let write = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            insert(&writer, [1]).await;
        });
        let batch = stream.next_batch().await.expect("a batch").expect("not ended");
        assert_eq!(batch.batch.documents().expect("events").into_iter().count(), 1);
        assert!(started.elapsed() < Duration::from_secs(10), "woken by the write");
        write.await.expect("written");
    }

    #[tokio::test]
    async fn inserts_share_a_cluster_time_per_batch_on_8_0() {
        for (version, expected) in
            [(ServerVersion::new(8, 0, 0), vec![500, 500, 200]), (ServerVersion::new(7, 0, 0), vec![1; 1200])]
        {
            let (_store, backend) = store(version);
            let mut stream = open(&backend, None).await.expect("a stream");
            insert(&backend, 1..=1200).await;
            assert_eq!(times(&events(&mut stream).await.expect("events")), expected, "{version:?}");
        }
    }

    #[tokio::test]
    async fn consecutive_inserts_of_a_bulk_write_share_a_cluster_time_on_8_0() {
        let (_store, backend) = store(ServerVersion::new(8, 0, 0));
        let mut stream = open(&backend, None).await.expect("a stream");
        let write = |model| Write { namespace: namespace(), model };
        let writes = vec![
            write(WriteModel::Insert(rawdoc! {"_id": 1})),
            write(WriteModel::Insert(rawdoc! {"_id": 2})),
            write(WriteModel::Delete(crate::backend::DeleteRequest {
                filter: rawdoc! {"_id": 1},
                many: false,
                options: Default::default(),
            })),
            write(WriteModel::Insert(rawdoc! {"_id": 3})),
            write(WriteModel::Insert(rawdoc! {"_id": 4})),
            write(WriteModel::Insert(rawdoc! {"_id": 5})),
        ];
        backend.bulk_write(writes, true, None).await.expect("written");
        assert_eq!(times(&events(&mut stream).await.expect("events")), [2, 1, 3]);
    }

    /// The `_id` of each event of a stream of `target`, until its batches are empty.
    async fn tokens(
        backend: &MemoryBackend,
        target: WatchTarget,
        start: Option<StartPoint>,
    ) -> Result<Vec<RawDocumentBuf>> {
        let mut stream = backend.watch(target, request(start)).await?;
        let events = events(&mut stream).await?;
        Ok(events
            .iter()
            .map(|event| RawDocumentBuf::try_from(event.get_document("_id").expect("a token")).expect("raw"))
            .collect())
    }

    #[tokio::test]
    async fn a_token_of_another_store_is_read_by_its_cluster_time() {
        let (_one, first) = store(ServerVersion::new(8, 0, 0));
        let (_two, second) = store(ServerVersion::new(8, 0, 0));
        let mut streams = (open(&first, None).await.expect("a stream"), open(&second, None).await.expect("a stream"));
        insert(&first, [1, 2, 3]).await;
        insert(&second, [1, 2, 3]).await;
        let read = events(&mut streams.0).await.expect("events");
        let _ = events(&mut streams.1).await.expect("events");
        // Its entry numbers and cluster times may be this store's too: the store tells it apart.
        let token = RawDocumentBuf::try_from(read[0].get_document("_id").expect("a token")).expect("raw");
        for start in [StartPoint::ResumeAfter(token.clone()), StartPoint::StartAfter(token)] {
            let error =
                tokens(&second, WatchTarget::Collection(namespace()), Some(start)).await.expect_err("not found");
            assert_eq!(error.code, Some(280), "{}", error.message);
            assert!(
                error.message.contains("cannot resume stream; the resume token was not found."),
                "{}",
                error.message
            );
        }
        // A batch's token resumes from its cluster time, as a server's high-water mark does.
        let batch = streams.0.next_batch().await.expect("a batch").expect("one").resume_token.expect("a token");
        let resumed = tokens(&second, WatchTarget::Collection(namespace()), Some(StartPoint::ResumeAfter(batch)));
        assert!(resumed.await.is_ok());
        // One from before this store's log: history it does not have.
        let early =
            Token { time: bson::Timestamp { time: 1, increment: 1 }, seq: 0, mark: Mark::Event, fragment: 0, store: 7 };
        let start = Some(StartPoint::ResumeAfter(early.to_document()));
        let error = tokens(&second, WatchTarget::Collection(namespace()), start).await.expect_err("lost");
        assert_eq!(error.code, Some(286));
    }

    #[tokio::test]
    async fn start_after_takes_the_invalidation_of_a_stream_of_its_kind_only() {
        let (_store, backend) = store(ServerVersion::new(8, 0, 0));
        let database = WatchTarget::Database("db".to_owned());
        let mut stream = backend.watch(database.clone(), request(None)).await.expect("a stream");
        insert(&backend, [1]).await;
        backend.command("db", rawdoc! {"dropDatabase": 1}, None).await.expect("dropped");
        let read = events(&mut stream).await.expect("events");
        assert_eq!(read.last().expect("an event").get_str("operationType").ok(), Some("invalidate"));
        let dropped = RawDocumentBuf::try_from(read.last().expect("an event").get_document("_id").expect("a token"))
            .expect("raw");
        // A collection stream: the database's invalidation has no collection UUID.
        let error = open(&backend, Some(StartPoint::StartAfter(dropped.clone()))).await.expect_err("refused");
        assert_eq!(error.code, Some(260));
        assert_eq!(
            error.message,
            "Attempted to resume a single-collection stream, but the resume token does not include a UUID"
        );
        // A database stream of the same database starts after it.
        insert(&backend, [2]).await;
        let after = tokens(&backend, database.clone(), Some(StartPoint::StartAfter(dropped))).await.expect("events");
        assert_eq!(after.len(), 1);
        // A collection's invalidation starts no database stream: its first event fails it.
        let mut stream = open(&backend, None).await.expect("a stream");
        backend.command("db", rawdoc! {"drop": "c"}, None).await.expect("dropped");
        let read = events(&mut stream).await.expect("events");
        let dropped = RawDocumentBuf::try_from(read.last().expect("an event").get_document("_id").expect("a token"))
            .expect("raw");
        insert(&backend, [3]).await;
        let error =
            tokens(&backend, database, Some(StartPoint::StartAfter(dropped.clone()))).await.expect_err("not found");
        assert_eq!(error.code, Some(280), "{}", error.message);
        // ... nor a stream of another collection; that of the collection, created again, starts.
        let other = WatchTarget::Collection(Namespace::new("db", "d"));
        backend.insert_many(&Namespace::new("db", "d"), vec![rawdoc! {"_id": 1}], true, None).await.expect("inserted");
        let error =
            tokens(&backend, other, Some(StartPoint::StartAfter(dropped.clone()))).await.expect_err("not found");
        assert_eq!(error.code, Some(280), "{}", error.message);
        let same = tokens(&backend, WatchTarget::Collection(namespace()), Some(StartPoint::StartAfter(dropped)));
        assert_eq!(same.await.expect("events").len(), 1);
    }

    #[tokio::test]
    async fn a_batch_token_resumes_once_the_entry_before_it_left_the_log() {
        let (store, backend) = store(ServerVersion::new(8, 0, 0));
        let mut stream = open(&backend, None).await.expect("a stream");
        insert(&backend, [1]).await;
        let _ = events(&mut stream).await.expect("events");
        let batch = stream.next_batch().await.expect("a batch").expect("one").resume_token.expect("a token");
        store.reset(); // the entry before the token's position is dropped, nothing after it
        insert(&backend, [2]).await;
        let mut resumed = open(&backend, Some(StartPoint::ResumeAfter(batch))).await.expect("a stream");
        let read = events(&mut resumed).await.expect("resumed");
        assert_eq!(read.len(), 1);
        assert_eq!(read[0].get_document("documentKey").expect("a key"), &doc! {"_id": 2});
    }
}
