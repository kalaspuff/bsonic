//! Bulk writes, in commands that bsonic tracks: without MongoDB 8.0's `bulkWrite` command, the
//! inserts into each collection as `insert_many`s and every other write as a request of its own
//! ([`write_each`]); with it, `bulkWrite` commands ([`write_native`]).
//!
//! Before 8.0, the `update` and `delete` commands report totals for all their statements, which
//! cannot say which write matched nothing; a request per write gives each its own answer, and
//! keeps it a retryable write. Unordered writes outside a session are sent concurrently, up to
//! [`CONCURRENT_REQUESTS`] at a time, but for the commands of the inserts into one collection,
//! which go one after another as the driver sends those of one `insert_many`; ordered ones, and
//! those of a session (which runs one operation at a time), one after another, consecutive inserts
//! into one collection together.
//!
//! bsonic splits the writes into commands itself, at or under the limits the driver splits at
//! ([`MAX_COMMAND_WRITES`], [`MAX_INSERT_BYTES`], [`MAX_BULK_BYTES`]), so that each request is one
//! command, which [`Commands`] tracks: a write whose caller stops waiting finishes the commands it
//! sent and never sends the others.

use std::collections::HashMap;
use std::collections::hash_map::Entry;
use std::future::Future;
use std::ops::Range;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::task::{Context, Poll, Waker};

use futures_util::StreamExt;
use futures_util::stream;

use super::{Backend, BulkWriteOutput, Hint, Namespace, SessionPort, Update, Write, WriteModel, WriteOutcome};
use crate::error::{Error, ErrorInfo, ErrorKind, Result};
use crate::metrics;

/// The requests of an unordered bulk write in flight at once: enough to hide round trips,
/// few enough to leave connections of the pool to other operations.
pub const CONCURRENT_REQUESTS: usize = 16;

/// The most writes the driver sends in one `insert` or `bulkWrite` command: the servers'
/// `maxWriteBatchSize` (100,000 on every supported version).
pub const MAX_COMMAND_WRITES: usize = 100_000;

/// The most bytes of documents bsonic sends in one `insert` command: the servers'
/// `maxMessageSizeBytes` (48,000,000), less the driver's allowance for the message (1,000) and
/// more than the command's own fields take (the collection's name, `ordered`, a write concern).
pub const MAX_INSERT_BYTES: usize = 48_000_000 - 1_000 - 2_048;

/// The most bytes of operations bsonic sends in one `bulkWrite` command, as [`operation_size`]
/// counts them: the servers' `maxMessageSizeBytes`, less the driver's allowance for the message
/// and room for the command's own fields (its options, a write concern, a comment, `let`).
pub const MAX_BULK_BYTES: usize = 48_000_000 - 1_000 - 16_384;

// ---- the commands of a call -------------------------------------------------------------------

/// The commands of a write that sends several (a bulk write, an `insert_many` of more documents
/// than a command takes), and whether its caller stopped waiting for it.
///
/// [`Commands::command`] runs each command and watches the connections it checks out
/// ([`metrics::sending`], which it reports to the write's own [`metrics::watching_sends`] too).
/// Once [`Commands::stop`] is called, a command that has checked out none is dropped (never sent)
/// at its next poll, and so is every command that starts later; one that has goes on to its
/// answer. The write's caller stops it as it stops waiting, and leaves what it sent to finish on a
/// task of its own.
#[derive(Debug, Default)]
pub struct Commands {
    stopped: AtomicBool,
    /// The number the next command is known by in `waiting`.
    next: AtomicU64,
    /// The waker of each command that waits without having sent anything, by its number: a command
    /// keeps one entry while it waits and removes it as it sends, ends or is dropped, and
    /// [`Commands::stop`] wakes them, to be dropped at once rather than when the connection they
    /// wait for comes.
    waiting: parking_lot::Mutex<HashMap<u64, Waker>>,
}

impl Commands {
    /// Sends no more commands: those not sent yet are dropped.
    pub fn stop(&self) {
        self.stopped.store(true, Ordering::Release);
        let waiting = std::mem::take(&mut *self.waiting.lock());
        for waker in waiting.into_values() {
            waker.wake();
        }
    }

    /// Whether [`Commands::stop`] was called.
    pub fn is_stopped(&self) -> bool {
        self.stopped.load(Ordering::Acquire)
    }

    /// Runs `future`, one command: its output, or `None` when it was dropped before it was sent,
    /// once the commands were stopped.
    pub fn command<F: Future>(self: &Arc<Self>, future: F) -> Command<impl Future<Output = F::Output>> {
        let sends = Arc::new(AtomicU32::new(0));
        Command {
            future: Some(Box::pin(metrics::watching_sends(Arc::clone(&sends), future))),
            sends,
            counted: 0,
            commands: Arc::clone(self),
            id: self.next.fetch_add(1, Ordering::Relaxed),
            waiting: false,
        }
    }
}

/// A command of [`Commands`] ([`Commands::command`]).
pub struct Command<F: Future> {
    future: Option<Pin<Box<F>>>,
    /// The connections it checked out, and those of them reported to the write.
    sends: Arc<AtomicU32>,
    counted: u32,
    commands: Arc<Commands>,
    /// Its number, and whether it has a waker in [`Commands`]' `waiting`.
    id: u64,
    waiting: bool,
}

impl<F: Future> Command<F> {
    /// Leaves the commands that wait without having sent anything.
    fn stop_waiting(&mut self) {
        if self.waiting {
            self.waiting = false;
            self.commands.waiting.lock().remove(&self.id);
        }
    }

    /// Waits with the commands that have sent nothing yet, to be woken by [`Commands::stop`].
    fn wait(&mut self, waker: &Waker) {
        let mut waiting = self.commands.waiting.lock();
        match waiting.entry(self.id) {
            Entry::Occupied(mut entry) => {
                if !entry.get().will_wake(waker) {
                    entry.insert(waker.clone());
                }
            }
            Entry::Vacant(entry) => {
                entry.insert(waker.clone());
            }
        }
        self.waiting = true;
    }
}

impl<F: Future> Drop for Command<F> {
    fn drop(&mut self) {
        self.stop_waiting();
    }
}

impl<F: Future> Future for Command<F> {
    type Output = Option<F::Output>;

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let this = &mut *self;
        if this.commands.is_stopped() && this.sends.load(Ordering::Relaxed) == 0 {
            this.future = None; // nothing was sent: it never is
            this.stop_waiting();
            return Poll::Ready(None);
        }
        let Some(future) = this.future.as_mut() else { return Poll::Ready(None) };
        let poll = future.as_mut().poll(cx);
        // Reported to the write's count, outside the command's own.
        let sends = this.sends.load(Ordering::Relaxed);
        for _ in this.counted..sends {
            metrics::sending();
        }
        this.counted = sends;
        match poll {
            Poll::Ready(output) => {
                this.future = None;
                this.stop_waiting();
                Poll::Ready(Some(output))
            }
            Poll::Pending if sends == 0 => {
                this.wait(cx.waker());
                if this.commands.is_stopped() {
                    cx.waker().wake_by_ref(); // stopped as it was polled: it is dropped next time
                }
                Poll::Pending
            }
            Poll::Pending => {
                this.stop_waiting(); // sent: it goes on to its answer, stopped or not
                Poll::Pending
            }
        }
    }
}

/// An upper bound of the bytes a write adds to a `bulkWrite` command: its documents, and the
/// operation document the driver wraps them in (with its fields and options).
pub fn operation_size(write: &Write) -> usize {
    /// The operation document's own fields: its kind and namespace index, `multi`, `upsert`, the
    /// names of its documents, and their framing.
    const WRAPPING: usize = 256;
    let documents = match &write.model {
        WriteModel::Insert(document) => document.as_bytes().len(),
        WriteModel::Update(request) => {
            let update = match &request.update {
                Update::Document(update) => update.as_bytes().len(),
                Update::Pipeline(stages) => stages.iter().map(|stage| stage.as_bytes().len() + 16).sum(),
            };
            let filters =
                request.array_filters.iter().flatten().map(|filter| filter.as_bytes().len() + 16).sum::<usize>();
            request.filter.as_bytes().len() + update + filters + options_size(&request.options)
        }
        WriteModel::Replace(request) => {
            request.filter.as_bytes().len() + request.replacement.as_bytes().len() + options_size(&request.options)
        }
        WriteModel::Delete(request) => request.filter.as_bytes().len() + options_size(&request.options),
    };
    documents + WRAPPING
}

fn options_size(options: &super::QueryOptions) -> usize {
    let hint = match &options.hint {
        Some(Hint::Name(name)) => name.len(),
        Some(Hint::Keys(keys)) => keys.as_bytes().len(),
        None => 0,
    };
    hint + options.collation.as_ref().map_or(0, |collation| collation.as_bytes().len())
}

/// An upper bound of the bytes a namespace adds to a `bulkWrite` command (its `nsInfo` entry).
fn namespace_size(namespace: &Namespace) -> usize {
    namespace.database.len() + namespace.collection.len() + 32
}

/// The writes of each `bulkWrite` command bsonic sends `writes` in, in order: at most
/// [`MAX_COMMAND_WRITES`] each, and at most [`MAX_BULK_BYTES`] of operations and namespaces as
/// [`operation_size`] counts them, which is at or under what the driver puts in a command, so that
/// each is one command. A write larger than the limit goes alone (the server refuses it).
pub fn native_chunks(writes: &[Write]) -> Vec<Range<usize>> {
    chunks(writes, MAX_COMMAND_WRITES, MAX_BULK_BYTES)
}

fn chunks(writes: &[Write], max_writes: usize, max_bytes: usize) -> Vec<Range<usize>> {
    let mut chunks = Vec::new();
    let (mut start, mut bytes) = (0, 0_usize);
    let mut namespaces: Vec<&Namespace> = Vec::new();
    for (position, write) in writes.iter().enumerate() {
        let operation = operation_size(write);
        let mut new_namespace = !namespaces.contains(&&write.namespace);
        let size = operation + if new_namespace { namespace_size(&write.namespace) } else { 0 };
        if position > start && (position - start == max_writes || bytes.saturating_add(size) > max_bytes) {
            chunks.push(start..position);
            (start, bytes, new_namespace) = (position, 0, true);
            namespaces.clear();
        }
        if new_namespace {
            namespaces.push(&write.namespace);
            bytes = bytes.saturating_add(namespace_size(&write.namespace));
        }
        bytes = bytes.saturating_add(operation);
    }
    if start < writes.len() {
        chunks.push(start..writes.len());
    }
    chunks
}

/// Runs a bulk write as `bulkWrite` commands ([`Backend::bulk_write`] of each of the
/// [`native_chunks`]), one after another: an ordered one stops after a command with a refused
/// write, and both stop at a command that failed.
///
/// # Errors
///
/// The failure of the first command, when it left every write unsent; otherwise the failure is
/// [`BulkWriteOutput::error`].
pub async fn write_native<B: Backend + ?Sized>(
    backend: &B,
    writes: Vec<Write>,
    ordered: bool,
    session: Option<&mut dyn SessionPort>,
    commands: &Arc<Commands>,
) -> Result<BulkWriteOutput> {
    let chunks = native_chunks(&writes);
    write_chunks(backend, writes, chunks, ordered, session, commands).await
}

/// [`write_native`] in `chunks`, the positions of the writes of each command.
async fn write_chunks<B: Backend + ?Sized>(
    backend: &B,
    writes: Vec<Write>,
    chunks: Vec<Range<usize>>,
    ordered: bool,
    mut session: Option<&mut dyn SessionPort>,
    commands: &Arc<Commands>,
) -> Result<BulkWriteOutput> {
    let count = writes.len();
    let not_sent =
        || BulkWriteOutput { outcomes: vec![WriteOutcome::NotSent; count], write_concern_error: None, error: None };
    if chunks.len() <= 1 {
        let command = commands.command(backend.bulk_write(writes, ordered, session));
        return command.await.unwrap_or_else(|| Ok(not_sent()));
    }
    let mut output = not_sent();
    let mut writes = writes.into_iter();
    for (number, range) in chunks.into_iter().enumerate() {
        let chunk: Vec<Write> = writes.by_ref().take(range.len()).collect();
        let Some(answered) = commands.command(backend.bulk_write(chunk, ordered, session.as_deref_mut())).await else {
            break; // stopped: it was not sent, and neither is any after it
        };
        let part = match answered {
            Ok(part) => part,
            Err(error) if number == 0 => return Err(error),
            Err(error) => {
                let outcome = unanswered(&error);
                for position in range {
                    output.outcomes[position] = outcome.clone();
                }
                output.error.get_or_insert(error);
                break;
            }
        };
        let mut refused = false;
        for (position, mut outcome) in range.zip(part.outcomes) {
            if let WriteOutcome::Failed(error) = &mut outcome {
                refused = true;
                if let ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } = &mut error.kind {
                    *index = Some(position); // the position in the bulk write, not in its command
                }
            }
            output.outcomes[position] = outcome;
        }
        if output.write_concern_error.is_none() {
            output.write_concern_error = part.write_concern_error;
        }
        let failed = part.error.is_some();
        if output.error.is_none() {
            output.error = part.error;
        }
        if failed || (ordered && refused) {
            break;
        }
    }
    Ok(output)
}

/// What one request carries: inserts into one collection, or one other write.
enum Request {
    Inserts { namespace: Namespace, positions: Vec<usize>, documents: Vec<bson::RawDocumentBuf> },
    One { position: usize, write: Write },
}

impl Request {
    fn positions(&self) -> Vec<usize> {
        match self {
            Self::Inserts { positions, .. } => positions.clone(),
            Self::One { position, .. } => vec![*position],
        }
    }
}

/// Whether a request that failed with `error` was never sent, so that its writes were not
/// applied: refused by the client, refused by a backend that does not implement it (which it
/// refuses before applying any of its writes), or no server to send it to. Every other failure
/// (the connection, a time limit, the server) may come after the server applied writes.
pub fn never_sent(error: &Error) -> bool {
    matches!(
        error.kind,
        ErrorKind::InvalidArgument
            | ErrorKind::Configuration
            | ErrorKind::ServerSelection
            | ErrorKind::Authentication
            | ErrorKind::UnsupportedTopology
            | ErrorKind::Unsupported
    )
}

/// The outcome of the writes of a request that failed with `error` before they had answers.
pub fn unanswered(error: &Error) -> WriteOutcome {
    if never_sent(error) { WriteOutcome::NotSent } else { WriteOutcome::Unknown }
}

/// Runs a bulk write as the inserts into each collection in one `insert_many` and every other
/// write as a request of its own ([`Backend::bulk_write`]'s default).
///
/// # Errors
///
/// The failure of a request when no write has an outcome and none was sent; otherwise the
/// failure is [`BulkWriteOutput::error`].
pub async fn write_each<B: Backend + ?Sized>(
    backend: &B,
    writes: Vec<Write>,
    ordered: bool,
    mut session: Option<&mut dyn SessionPort>,
    commands: &Arc<Commands>,
) -> Result<BulkWriteOutput> {
    let count = writes.len();
    let mut output =
        BulkWriteOutput { outcomes: vec![WriteOutcome::NotSent; count], write_concern_error: None, error: None };
    if ordered || session.is_some() {
        for request in requests(writes, ordered) {
            let positions = request.positions();
            // `None`: stopped before it was sent, and so is every request after it.
            let Some(answered) = commands.command(run(backend, request, ordered, session.as_deref_mut())).await else {
                break;
            };
            let stop = record(&mut output, &positions, answered, ordered);
            if stop {
                break;
            }
        }
    } else {
        let mut answers = stream::iter(lanes(requests(writes, false)))
            .map(|lane| async move {
                let mut answers = Vec::with_capacity(lane.len());
                for request in lane {
                    let positions = request.positions();
                    // `None`: stopped before it was sent, and so is every request after it.
                    let Some(answered) = commands.command(run(backend, request, false, None)).await else {
                        break;
                    };
                    answers.push((positions, answered));
                }
                answers
            })
            .buffer_unordered(CONCURRENT_REQUESTS);
        while let Some(answers) = answers.next().await {
            for (positions, answered) in answers {
                record(&mut output, &positions, answered, false);
            }
        }
    }
    match output.error.take() {
        Some(error)
            if never_sent(&error) && output.outcomes.iter().all(|outcome| *outcome == WriteOutcome::NotSent) =>
        {
            Err(error)
        }
        error => {
            output.error = error;
            Ok(output)
        }
    }
}

/// The positions of the writes of each request that [`write_each`] sends, in order: with
/// `in_order`, consecutive inserts into one collection go together, otherwise all the inserts
/// into each collection (in the request of the first); every other write is a request of its own.
/// Inserts go in requests of at most [`MAX_COMMAND_WRITES`] documents and [`MAX_INSERT_BYTES`],
/// at or under what the driver puts in an `insert` command, so that each request is one command.
pub fn grouped(writes: &[Write], in_order: bool) -> Vec<Vec<usize>> {
    grouped_within(writes, in_order, MAX_COMMAND_WRITES, MAX_INSERT_BYTES)
}

fn grouped_within(writes: &[Write], in_order: bool, max_documents: usize, max_bytes: usize) -> Vec<Vec<usize>> {
    let mut groups: Vec<Vec<usize>> = Vec::new();
    // The group of the inserts into each collection (unordered), or of the last ones (in order),
    // and the bytes of its documents.
    let mut inserts: HashMap<&Namespace, (usize, usize)> = HashMap::new();
    for (position, write) in writes.iter().enumerate() {
        let WriteModel::Insert(document) = &write.model else {
            if in_order {
                inserts.clear();
            }
            groups.push(vec![position]);
            continue;
        };
        if in_order && inserts.keys().any(|namespace| **namespace != write.namespace) {
            inserts.clear();
        }
        let size = document.as_bytes().len();
        match inserts.get_mut(&write.namespace) {
            Some((group, bytes)) if groups[*group].len() < max_documents && bytes.saturating_add(size) <= max_bytes => {
                groups[*group].push(position);
                *bytes = bytes.saturating_add(size);
            }
            _ => {
                inserts.insert(&write.namespace, (groups.len(), size));
                groups.push(vec![position]);
            }
        }
    }
    groups
}

/// The requests of `writes`, as [`grouped`] groups them.
fn requests(writes: Vec<Write>, in_order: bool) -> Vec<Request> {
    let groups = grouped(&writes, in_order);
    let mut writes: Vec<Option<Write>> = writes.into_iter().map(Some).collect();
    let mut take = |position: usize| writes[position].take().expect("every write is in one group");
    groups
        .into_iter()
        .map(|positions| {
            let Write { namespace, model } = take(positions[0]);
            let WriteModel::Insert(first) = model else {
                return Request::One { position: positions[0], write: Write { namespace, model } };
            };
            let mut documents = Vec::with_capacity(positions.len());
            documents.push(first);
            for &position in &positions[1..] {
                if let WriteModel::Insert(document) = take(position).model {
                    documents.push(document);
                }
            }
            Request::Inserts { namespace, positions, documents }
        })
        .collect()
}

/// The requests of an unordered write in the lanes [`write_each`] sends concurrently: the inserts
/// into each collection in one, one command after another (as the driver sends the commands of one
/// `insert_many`, so that a large insert holds one connection and one message at a time), and
/// every other request in a lane of its own.
fn lanes(requests: Vec<Request>) -> Vec<Vec<Request>> {
    let mut lanes: Vec<Vec<Request>> = Vec::new();
    let mut inserts: HashMap<Namespace, usize> = HashMap::new();
    for request in requests {
        let lane = match &request {
            Request::Inserts { namespace, .. } => *inserts.entry(namespace.clone()).or_insert_with(|| {
                lanes.push(Vec::new());
                lanes.len() - 1
            }),
            Request::One { .. } => {
                lanes.push(Vec::new());
                lanes.len() - 1
            }
        };
        lanes[lane].push(request);
    }
    lanes
}

/// What a request's writes did, in its order: an outcome each, and the write concern error of
/// writes that were applied but not acknowledged as asked; or the failure that left them all
/// without an answer.
type Answered = std::result::Result<(Vec<WriteOutcome>, Option<Error>), Error>;

async fn run<B: Backend + ?Sized>(
    backend: &B,
    request: Request,
    ordered: bool,
    session: Option<&mut dyn SessionPort>,
) -> Answered {
    match request {
        Request::Inserts { namespace, documents, .. } => {
            let count = documents.len();
            match backend.insert_many(&namespace, documents, ordered, session).await {
                Ok(()) => Ok((vec![WriteOutcome::Inserted; count], None)),
                Err(error) => inserts_refused(error, count, ordered),
            }
        }
        Request::One { write, .. } => {
            let Write { namespace, model } = write;
            let answer = match model {
                WriteModel::Insert(document) => {
                    backend.insert_one(&namespace, document, session).await.map(|()| WriteOutcome::Inserted)
                }
                WriteModel::Update(request) => {
                    backend.update(&namespace, request, session).await.map(WriteOutcome::Updated)
                }
                WriteModel::Replace(request) => {
                    backend.replace_one(&namespace, request, session).await.map(WriteOutcome::Updated)
                }
                WriteModel::Delete(request) => {
                    backend.delete(&namespace, request, session).await.map(WriteOutcome::Deleted)
                }
            };
            match answer {
                Ok(outcome) => Ok((vec![outcome], None)),
                // A write concern error of a single write: it was applied (if it matched), and the
                // driver does not report what it did, so it fails with the error.
                Err(error) if refuses_the_write(&error) => Ok((vec![WriteOutcome::Failed(error)], None)),
                Err(error) => Err(error),
            }
        }
    }
}

/// Whether the server refused the write itself (rather than the request failing): a write error,
/// a duplicate key, or a write concern error, which comes after the write was applied.
fn refuses_the_write(error: &Error) -> bool {
    matches!(error.kind, ErrorKind::Write { .. } | ErrorKind::DuplicateKey { .. } | ErrorKind::WriteConcern)
}

/// The outcomes of an `insert_many` that failed: each refused document's error, and for the
/// others, inserted (or, in order, not sent after the first refused one), with the write concern
/// error of the documents inserted. A failure of the whole request leaves them without an answer.
fn inserts_refused(error: Error, count: usize, ordered: bool) -> Answered {
    let (write_errors, write_concern_error) = match error.into_info() {
        ErrorInfo { kind: ErrorKind::BulkWrite { write_errors, write_concern_error, .. }, .. } => {
            (write_errors, write_concern_error)
        }
        info => return Err(Error::from(info)),
    };
    let first_refused = write_errors.iter().filter_map(position).min();
    let mut outcomes: Vec<WriteOutcome> = (0..count)
        .map(|position| match (ordered, first_refused) {
            (true, Some(first)) if position > first => WriteOutcome::NotSent,
            _ => WriteOutcome::Inserted,
        })
        .collect();
    for refused in write_errors {
        if let Some(position) = position(&refused).filter(|position| *position < count) {
            outcomes[position] = WriteOutcome::Failed(refused);
        }
    }
    // Inserted documents with a write concern error were applied, but not acknowledged as asked.
    Ok((outcomes, write_concern_error.map(|concern| *concern)))
}

/// The position of a refused document in its `insert_many`.
fn position(error: &Error) -> Option<usize> {
    match &error.kind {
        ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => *index,
        _ => None,
    }
}

/// Records what a request's writes did; returns whether an ordered bulk write stops there.
fn record(output: &mut BulkWriteOutput, positions: &[usize], answered: Answered, ordered: bool) -> bool {
    match answered {
        Ok((outcomes, concern)) => {
            if let Some(concern) = concern {
                output.write_concern_error.get_or_insert(concern);
            }
            let mut failed = false;
            for (&position, mut outcome) in positions.iter().zip(outcomes) {
                if let WriteOutcome::Failed(error) = &mut outcome {
                    match &mut error.kind {
                        // The position in the bulk write, not in the request that carried it.
                        ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => {
                            *index = Some(position);
                            failed = true;
                        }
                        ErrorKind::WriteConcern => {
                            output.write_concern_error.get_or_insert_with(|| error.clone());
                        }
                        _ => failed = true,
                    }
                }
                output.outcomes[position] = outcome;
            }
            ordered && failed
        }
        Err(error) => {
            let outcome = unanswered(&error);
            for &position in positions {
                output.outcomes[position] = outcome.clone();
            }
            output.error.get_or_insert(error);
            true
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;
    use std::time::Duration;

    use async_trait::async_trait;
    use bson::{RawBsonRef, RawDocumentBuf, rawdoc};

    use super::*;
    use crate::backend::{
        AggregateRequest, CountRequest, CursorPage, DeleteRequest, FindRequest, IndexSpec, ReplaceRequest,
        ServerVersion, SessionOptions, Update, UpdateOutput, UpdateRequest,
    };

    /// A backend that records its requests and answers by the `_id`s they name: ids from 100 are
    /// duplicate keys, from 200 lose their answer, from 300 find no server, and from 400 are
    /// applied with a write concern error.
    #[derive(Debug, Default)]
    struct Scripted {
        requests: Mutex<Vec<String>>,
    }

    fn id_of(document: &RawDocumentBuf) -> i32 {
        match document.get("_id").unwrap() {
            Some(RawBsonRef::Int32(id)) => id,
            _ => panic!("the scripted backend takes int32 ids"),
        }
    }

    fn answer(id: i32) -> Result<()> {
        match id {
            100..200 => Err(Error::duplicate_key(None, Some("_id_".to_owned()), None, None)),
            200..300 => Err(Error::new(ErrorKind::Network, "the connection broke")),
            300..400 => Err(Error::new(ErrorKind::ServerSelection, "no server")),
            400..500 => Err(Error::new(ErrorKind::WriteConcern, "waiting for replication timed out")),
            _ => Ok(()),
        }
    }

    impl Scripted {
        fn record(&self, request: String) {
            self.requests.lock().unwrap().push(request);
        }

        /// Sends the request of the write with `id`, which then records it: ids from 500 wait
        /// 5 s for a connection, and from 600 take the server 5 s to answer.
        async fn send(&self, id: i32, request: String) {
            if (500..600).contains(&id) {
                tokio::time::sleep(Duration::from_secs(5)).await;
            }
            metrics::sending();
            self.record(request);
            if (600..700).contains(&id) {
                tokio::time::sleep(Duration::from_secs(5)).await;
            }
        }

        fn requests(&self) -> Vec<String> {
            let mut requests = self.requests.lock().unwrap().clone();
            requests.sort();
            requests
        }
    }

    #[async_trait]
    impl Backend for Scripted {
        fn name(&self) -> &'static str {
            "scripted"
        }

        async fn server_version(&self) -> Result<ServerVersion> {
            Ok(ServerVersion::new(7, 0, 0))
        }

        async fn start_session(&self, _: SessionOptions) -> Result<Box<dyn SessionPort>> {
            unreachable!()
        }

        async fn command(&self, _: &str, _: RawDocumentBuf, _: Option<&mut dyn SessionPort>) -> Result<RawDocumentBuf> {
            unreachable!()
        }

        async fn list_database_names(&self) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn drop_database(&self, _: &str) -> Result<()> {
            unreachable!()
        }

        async fn list_collection_names(&self, _: &str) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn insert_one(&self, _: &Namespace, _: RawDocumentBuf, _: Option<&mut dyn SessionPort>) -> Result<()> {
            unreachable!()
        }

        async fn insert_many(
            &self,
            namespace: &Namespace,
            documents: Vec<RawDocumentBuf>,
            ordered: bool,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<()> {
            let ids: Vec<i32> = documents.iter().map(id_of).collect();
            self.send(ids[0], format!("insert_many {} {ids:?}", namespace.collection)).await;
            let mut write_errors = Vec::new();
            let mut write_concern_error = None;
            for (position, id) in ids.into_iter().enumerate() {
                match answer(id) {
                    Ok(()) => {}
                    Err(error) if matches!(error.kind, ErrorKind::DuplicateKey { .. }) => {
                        write_errors.push(Error::duplicate_key(Some(position), Some("_id_".to_owned()), None, None));
                        if ordered {
                            break;
                        }
                    }
                    Err(error) if error.kind == ErrorKind::WriteConcern => write_concern_error = Some(Box::new(error)),
                    Err(error) => return Err(error),
                }
            }
            if write_errors.is_empty() && write_concern_error.is_none() {
                return Ok(());
            }
            let kind = ErrorKind::BulkWrite { write_errors, write_concern_error, inserted: Vec::new() };
            Err(Error::new(kind, "refused"))
        }

        async fn find(&self, _: &Namespace, _: FindRequest, _: Option<&mut dyn SessionPort>) -> Result<CursorPage> {
            unreachable!()
        }

        async fn find_one(
            &self,
            _: &Namespace,
            _: FindRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<Option<RawDocumentBuf>> {
            unreachable!()
        }

        async fn update(
            &self,
            namespace: &Namespace,
            request: UpdateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            let id = id_of(&request.filter);
            self.send(id, format!("update {} {id}", namespace.collection)).await;
            answer(id)?;
            Ok(UpdateOutput {
                matched_count: u64::from(id % 2 == 0),
                modified_count: u64::from(id % 2 == 0),
                upserted_id: None,
            })
        }

        async fn replace_one(
            &self,
            namespace: &Namespace,
            request: ReplaceRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            let id = id_of(&request.filter);
            self.send(id, format!("replace {} {id}", namespace.collection)).await;
            answer(id)?;
            Ok(UpdateOutput { matched_count: 1, modified_count: 1, upserted_id: None })
        }

        async fn delete(
            &self,
            namespace: &Namespace,
            request: DeleteRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<u64> {
            let id = id_of(&request.filter);
            self.send(id, format!("delete {} {id}", namespace.collection)).await;
            answer(id)?;
            Ok(1)
        }

        async fn count_documents(
            &self,
            _: &Namespace,
            _: CountRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<u64> {
            unreachable!()
        }

        async fn aggregate(
            &self,
            _: &Namespace,
            _: AggregateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<CursorPage> {
            unreachable!()
        }

        async fn create_indexes(&self, _: &Namespace, _: Vec<IndexSpec>) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn list_indexes(&self, _: &Namespace) -> Result<CursorPage> {
            unreachable!()
        }

        async fn drop_index(&self, _: &Namespace, _: &str) -> Result<()> {
            unreachable!()
        }

        async fn drop_collection(&self, _: &Namespace) -> Result<()> {
            unreachable!()
        }

        async fn shutdown(&self) {}
    }

    fn ns(collection: &str) -> Namespace {
        Namespace::new("db", collection)
    }

    fn insert(collection: &str, id: i32) -> Write {
        Write::new(ns(collection), WriteModel::Insert(rawdoc! { "_id": id }))
    }

    fn update(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Update(UpdateRequest {
                filter: rawdoc! { "_id": id },
                update: Update::Document(rawdoc! { "$set": { "x": 1 } }),
                many: false,
                upsert: false,
                array_filters: None,
                options: Default::default(),
            }),
        )
    }

    fn replace(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Replace(ReplaceRequest {
                filter: rawdoc! { "_id": id },
                replacement: rawdoc! { "x": 1 },
                upsert: true,
                options: Default::default(),
            }),
        )
    }

    fn delete(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Delete(DeleteRequest {
                filter: rawdoc! { "_id": id },
                many: false,
                options: Default::default(),
            }),
        )
    }

    fn kinds(output: &BulkWriteOutput) -> Vec<String> {
        output
            .outcomes
            .iter()
            .map(|outcome| match outcome {
                WriteOutcome::Inserted => "inserted".to_owned(),
                WriteOutcome::Updated(update) => format!("updated {}", update.matched_count),
                WriteOutcome::Deleted(count) => format!("deleted {count}"),
                WriteOutcome::Failed(error) => match &error.kind {
                    ErrorKind::DuplicateKey { index, .. } | ErrorKind::Write { index } => {
                        format!("failed at {}", index.unwrap())
                    }
                    kind => format!("failed {}", kind.name()),
                },
                WriteOutcome::NotSent => "not sent".to_owned(),
                WriteOutcome::Unknown => "unknown".to_owned(),
            })
            .collect()
    }

    #[test]
    fn inserts_into_a_collection_go_together_and_every_other_write_alone() {
        let writes = vec![
            insert("a", 1),
            update("a", 2),
            insert("b", 3),
            insert("a", 4),
            insert("a", 5),
            delete("b", 6),
            insert("b", 7),
            Write::new(Namespace::new("other", "a"), WriteModel::Insert(rawdoc! { "_id": 8 })),
        ];
        // Unordered, all the inserts into each collection, in the request of the first.
        assert_eq!(grouped(&writes, false), [vec![0, 3, 4], vec![1], vec![2, 6], vec![5], vec![7]]);
        // In order, consecutive inserts into one collection.
        assert_eq!(grouped(&writes, true), [vec![0], vec![1], vec![2], vec![3, 4], vec![5], vec![6], vec![7]]);
        assert!(grouped(&[], false).is_empty());
    }

    #[tokio::test]
    async fn unordered_writes_send_the_inserts_into_each_collection_together_and_answer_each_write() {
        let backend = Scripted::default();
        let writes = vec![
            insert("a", 1),
            update("a", 2),
            insert("b", 3),
            insert("a", 101),
            delete("b", 4),
            insert("a", 5),
            update("a", 3),
            replace("b", 6),
        ];
        let output = write_each(&backend, writes, false, None, &Arc::default()).await.unwrap();
        assert_eq!(
            kinds(&output),
            ["inserted", "updated 1", "inserted", "failed at 3", "deleted 1", "inserted", "updated 0", "updated 1"]
        );
        assert_eq!(
            backend.requests(),
            ["delete b 4", "insert_many a [1, 101, 5]", "insert_many b [3]", "replace b 6", "update a 2", "update a 3"]
        );
        assert_eq!(output.error, None);
    }

    #[tokio::test]
    async fn ordered_writes_stop_at_the_first_refused_one() {
        let backend = Scripted::default();
        let writes =
            vec![insert("a", 1), insert("a", 2), update("a", 2), insert("a", 102), insert("a", 3), delete("a", 1)];
        let output = write_each(&backend, writes, true, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["inserted", "inserted", "updated 1", "failed at 3", "not sent", "not sent"]);
        // Consecutive inserts into one collection go together, in order.
        assert_eq!(backend.requests(), ["insert_many a [1, 2]", "insert_many a [102, 3]", "update a 2"]);
    }

    #[tokio::test]
    async fn a_lost_answer_leaves_its_writes_unknown_and_the_others_go_on() {
        let backend = Scripted::default();
        let writes = vec![update("a", 2), update("a", 202), insert("b", 7), delete("a", 8)];
        let output = write_each(&backend, writes, false, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "unknown", "inserted", "deleted 1"]);
        assert_eq!(output.error.as_ref().map(|error| &error.kind), Some(&ErrorKind::Network));

        // In order, the writes after it are not sent.
        let writes = vec![update("a", 2), update("a", 202), delete("a", 8)];
        let output = write_each(&backend, writes, true, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "unknown", "not sent"]);
    }

    #[tokio::test]
    async fn writes_that_were_never_sent_fail_the_bulk_write() {
        let backend = Scripted::default();
        let error = write_each(&backend, vec![update("a", 302), delete("a", 304)], false, None, &Arc::default())
            .await
            .unwrap_err();
        assert_eq!(error.kind, ErrorKind::ServerSelection);

        // Once a write has an answer, the others' failure is the output's.
        let output =
            write_each(&backend, vec![update("a", 2), delete("a", 304)], false, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "not sent"]);
        assert_eq!(output.error.as_ref().map(|error| &error.kind), Some(&ErrorKind::ServerSelection));
    }

    #[test]
    fn inserts_go_in_requests_the_driver_sends_as_one_command() {
        let writes: Vec<Write> = (0..7).map(|id| insert("a", id)).collect();
        let size = rawdoc! { "_id": 1 }.as_bytes().len();
        // At most 3 documents a request.
        assert_eq!(grouped_within(&writes, false, 3, usize::MAX), [vec![0, 1, 2], vec![3, 4, 5], vec![6]]);
        // At most 2 documents' bytes, filled in order.
        assert_eq!(grouped_within(&writes[..3], true, 10, 2 * size + 1), [vec![0, 1], vec![2]]);
        // A document larger than the limit goes alone (the server refuses it).
        assert_eq!(grouped_within(&writes[..2], false, 10, size - 1), [vec![0], vec![1]]);
        // Other writes and other collections in between, unordered.
        let writes = vec![insert("a", 1), update("a", 2), insert("a", 3), insert("b", 4), insert("a", 5)];
        assert_eq!(grouped_within(&writes, false, 2, usize::MAX), [vec![0, 2], vec![1], vec![3], vec![4]]);
    }

    #[tokio::test(start_paused = true)]
    async fn the_commands_of_the_inserts_into_one_collection_go_one_after_another() {
        // Lanes: the inserts into each collection in one, every other request in its own.
        let writes = vec![insert("a", 1), update("a", 2), insert("b", 3), insert("a", 4)];
        let positions: Vec<Vec<Vec<usize>>> =
            lanes(requests(writes, true)).iter().map(|lane| lane.iter().map(Request::positions).collect()).collect();
        assert_eq!(positions, [vec![vec![0], vec![3]], vec![vec![1]], vec![vec![2]]]);

        // An unordered insert of two commands, each answered 5 s after it is sent, with an update
        // that takes as long beside them: the second command waits for the first.
        let backend = Scripted::default();
        let mut writes = vec![insert("a", 600)];
        writes.extend((1..MAX_COMMAND_WRITES).map(|_| insert("a", 1)));
        writes.extend([insert("a", 601), insert("a", 1), update("a", 602)]);
        let started = tokio::time::Instant::now();
        let output = write_each(&backend, writes, false, None, &Arc::default()).await.unwrap();
        assert_eq!(started.elapsed(), Duration::from_secs(10));
        assert!(output.outcomes.iter().all(|outcome| *outcome != WriteOutcome::NotSent));
        let requests = backend.requests();
        assert_eq!(requests.len(), 3);
        assert_eq!(requests[1], "insert_many a [601, 1]");
    }

    #[test]
    fn native_writes_go_in_commands_within_the_limits_of_one() {
        let writes = vec![insert("a", 1), update("a", 2), delete("b", 3), insert("a", 4), replace("a", 5)];
        assert_eq!(chunks(&writes, 2, usize::MAX), [0..2, 2..4, 4..5]);
        assert_eq!(chunks(&writes, 10, usize::MAX), vec![0..writes.len()]);
        assert_eq!(native_chunks(&writes), vec![0..writes.len()]);
        // A command takes the operations and the namespaces they name, each once.
        let first = namespace_size(&ns("a")) + operation_size(&writes[0]) + operation_size(&writes[1]);
        assert_eq!(chunks(&writes, 10, first), [0..2, 2..3, 3..5]);
        assert_eq!(chunks(&writes, 10, first - 1), [0..1, 1..2, 2..3, 3..5]);
        // Bounds of what the driver puts in a command for each write.
        assert!(
            operation_size(&writes[1])
                > rawdoc! { "_id": 2 }.as_bytes().len() + rawdoc! { "$set": { "x": 1 } }.as_bytes().len()
        );
        assert!(chunks(&[], 10, 10).is_empty());
    }

    #[tokio::test]
    async fn native_commands_answer_their_writes_in_the_bulk_write() {
        let backend = Scripted::default();
        let writes = vec![update("a", 2), insert("a", 1), insert("a", 101), update("a", 4)];
        let output = write_chunks(&backend, writes, vec![0..2, 2..4], false, None, &Arc::default()).await.unwrap();
        // The position of a refused write is the bulk write's, not its command's.
        assert_eq!(kinds(&output), ["updated 1", "inserted", "failed at 2", "updated 1"]);

        // In order, the commands stop after one with a refused write.
        let writes = vec![insert("a", 101), update("a", 2), update("a", 4)];
        let output = write_chunks(&backend, writes, vec![0..2, 2..3], true, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["failed at 0", "not sent", "not sent"]);

        // A failure after a command was answered is the output's; one before is the bulk write's.
        let writes = vec![update("a", 2), update("a", 202), update("a", 4)];
        let output =
            write_chunks(&backend, writes, vec![0..1, 1..2, 2..3], false, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "unknown", "not sent"]);
        assert_eq!(output.error.as_ref().map(|error| &error.kind), Some(&ErrorKind::Network));
        let writes = vec![update("a", 302), update("a", 2)];
        let error = write_chunks(&backend, writes, vec![0..1, 1..2], false, None, &Arc::default()).await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::ServerSelection);
    }

    /// Runs `writes` on a task of its own, stops its commands after a second, and returns its
    /// output with the connections it checked out.
    async fn stopped_after_a_second(
        backend: &Arc<Scripted>,
        writes: Vec<Write>,
        ordered: bool,
        native: Option<Vec<Range<usize>>>,
    ) -> (BulkWriteOutput, u32) {
        let (backend, commands, sends) = (Arc::clone(backend), Arc::new(Commands::default()), Arc::default());
        let task = tokio::spawn(metrics::watching_sends(Arc::clone(&sends), {
            let commands = Arc::clone(&commands);
            async move {
                match native {
                    Some(chunks) => write_chunks(&*backend, writes, chunks, ordered, None, &commands).await,
                    None => write_each(&*backend, writes, ordered, None, &commands).await,
                }
            }
        }));
        tokio::time::sleep(Duration::from_secs(1)).await;
        commands.stop();
        let output = task.await.unwrap().unwrap();
        (output, sends.load(Ordering::Relaxed))
    }

    #[tokio::test(start_paused = true)]
    async fn stopped_commands_finish_what_they_sent_and_never_send_the_others() {
        let backend = Arc::new(Scripted::default());
        // Unordered: the update the server takes its time for is answered; the one still waiting
        // for a connection, and the requests not started yet, are never sent.
        let mut writes = vec![update("a", 602), update("a", 504)];
        writes.extend((0..20).map(|id| update("a", 500 + 2 * id)));
        let (output, sends) = stopped_after_a_second(&backend, writes, false, None).await;
        assert_eq!(kinds(&output)[..3], ["updated 1", "not sent", "not sent"]);
        assert!(kinds(&output)[1..].iter().all(|kind| kind == "not sent"));
        assert_eq!((backend.requests(), sends), (vec!["update a 602".to_owned()], 1));

        // In order, as a session's are: the request after the one in flight never starts.
        let backend = Arc::new(Scripted::default());
        let writes = vec![insert("a", 600), insert("a", 601), update("a", 2), insert("a", 3)];
        let (output, sends) = stopped_after_a_second(&backend, writes, true, None).await;
        assert_eq!(kinds(&output), ["inserted", "inserted", "not sent", "not sent"]);
        assert_eq!((backend.requests(), sends), (vec!["insert_many a [600, 601]".to_owned()], 1));

        // The commands of a native bulk write too.
        let backend = Arc::new(Scripted::default());
        let writes = vec![update("a", 602), update("a", 2)];
        let (output, sends) = stopped_after_a_second(&backend, writes, false, Some(vec![0..1, 1..2])).await;
        assert_eq!(kinds(&output), ["updated 1", "not sent"]);
        assert_eq!((backend.requests(), sends), (vec!["update a 602".to_owned()], 1));
    }

    #[test]
    fn a_command_keeps_one_waker_while_it_waits_and_none_once_it_sent_ended_or_was_dropped() {
        let commands = Arc::new(Commands::default());
        let mut cx = Context::from_waker(Waker::noop());
        // A command waits twice for a connection, checks one out, and is answered.
        let mut polls = 0;
        let mut command = std::pin::pin!(commands.command(std::future::poll_fn(move |_| {
            polls += 1;
            if polls == 3 {
                metrics::sending();
            }
            if polls < 4 { Poll::Pending } else { Poll::Ready(polls) }
        })));
        for _ in 0..2 {
            assert!(command.as_mut().poll(&mut cx).is_pending());
            assert_eq!(commands.waiting.lock().len(), 1);
        }
        assert!(command.as_mut().poll(&mut cx).is_pending());
        assert!(commands.waiting.lock().is_empty());
        assert_eq!(command.as_mut().poll(&mut cx), Poll::Ready(Some(4)));

        // One that ends without sending anything (refused before it checked out a connection).
        let mut polls = 0;
        let mut command = std::pin::pin!(commands.command(std::future::poll_fn(move |_| {
            polls += 1;
            if polls < 3 { Poll::Pending } else { Poll::Ready(()) }
        })));
        while command.as_mut().poll(&mut cx).is_pending() {
            assert_eq!(commands.waiting.lock().len(), 1);
        }
        assert!(commands.waiting.lock().is_empty());

        // Those dropped while they wait, and those dropped once the commands are stopped.
        let mut waiting: Vec<_> = (0..3).map(|_| Box::pin(commands.command(std::future::pending::<()>()))).collect();
        for command in &mut waiting {
            for _ in 0..5 {
                assert!(command.as_mut().poll(&mut cx).is_pending());
            }
        }
        assert_eq!(commands.waiting.lock().len(), 3);
        drop(waiting.pop());
        assert_eq!(commands.waiting.lock().len(), 2);
        commands.stop();
        assert!(commands.waiting.lock().is_empty());
        for command in &mut waiting {
            assert_eq!(command.as_mut().poll(&mut cx), Poll::Ready(None));
        }
        assert!(commands.waiting.lock().is_empty());
    }

    #[tokio::test]
    async fn writes_applied_with_a_write_concern_error_report_it() {
        let backend = Scripted::default();
        // Inserted documents were applied: they stay inserted, and the error is the output's.
        let writes = vec![insert("a", 1), insert("a", 401), update("a", 2)];
        let output = write_each(&backend, writes, true, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["inserted", "inserted", "updated 1"]);
        let concern = output.write_concern_error.as_ref().map(|error| &error.kind);
        assert_eq!(concern, Some(&ErrorKind::WriteConcern));

        // The driver does not report what an update with a write concern error did: it fails with
        // the error, and an ordered bulk write goes on, as MongoDB does.
        let writes = vec![update("a", 402), delete("a", 1)];
        let output = write_each(&backend, writes, true, None, &Arc::default()).await.unwrap();
        assert_eq!(kinds(&output), ["failed write_concern", "deleted 1"]);
        let concern = output.write_concern_error.as_ref().map(|error| &error.kind);
        assert_eq!(concern, Some(&ErrorKind::WriteConcern));
        assert_eq!(output.error, None);
    }
}
