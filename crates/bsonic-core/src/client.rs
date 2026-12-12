//! The client: every operation of a [`Backend`], with the checks that keep values from becoming
//! operators, `_id`s for new documents, the client-side time limit, metrics and slow operation
//! events; and [`Session`]s, in which operations see each other's writes and run transactions.

use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Weak};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use futures_util::FutureExt;
use futures_util::future::BoxFuture;

use bson::{RawArrayBuf, RawBson, RawDocument, RawDocumentBuf, cstr};
use tokio::sync::{Mutex, OnceCell, OwnedMutexGuard};

use crate::backend::driver::DriverBackend;
use crate::backend::{
    AggregateRequest, Backend, Batch, BulkWriteOutput, ChangeBatch, ChangeStreamPort, CountRequest, CursorPage,
    CursorPort, DeleteRequest, DistinctRequest, FindAndModifyRequest, FindRequest, IndexSpec, Modification, Namespace,
    ReplaceRequest, ServerVersion, SessionOptions, SessionPort, TransactionOptions, Update, UpdateOutput,
    UpdateRequest, WatchRequest, WatchTarget, Write, WriteModel, WriteOutcome, bulk,
};
use crate::config::{ClientConfig, Concerns};
use crate::error::{Error, ErrorKind, Result, UNKNOWN_TRANSACTION_COMMIT_RESULT};
use crate::events::{Event, EventBus, EventKind};
use crate::metrics::{self, Metrics, Operation};
use crate::{oid, tracker, validate};

/// How long the server waits for changes before it answers a change stream's `getMore` with an
/// empty batch, when the stream sets no `max_await_time`.
const DEFAULT_MAX_AWAIT_TIME: Duration = Duration::from_secs(1);

/// How long [`Client::shutdown`] waits for the backend to close its connections and stop its
/// tasks. The client is closed either way: the backend goes on stopping in a task of its own, and
/// stops later, or never (see [`DriverBackend`]'s shutdown), without holding up the caller.
pub const SHUTDOWN_WAIT: Duration = Duration::from_secs(5);

#[derive(Debug)]
struct Inner {
    backend: Arc<dyn Backend>,
    /// The client's read concern level (`ClientConfig::read_concern`).
    read_concern: Option<Arc<str>>,
    events: Arc<EventBus>,
    metrics: Metrics,
    timeout: Option<Duration>,
    slow_operation_threshold: Option<Duration>,
    closed: AtomicBool,
    /// The deployment's version, once [`Client::server_version`] has asked for it.
    server_version: OnceCell<ServerVersion>,
}

/// A client of one deployment. Cheap to clone: clones share the connections.
///
/// [`Client::with_concerns`] gives a client whose operations have another read preference, read
/// concern or write concern, and shares everything else (connections, sessions, events, metrics,
/// shutdown) with this one.
#[derive(Clone, Debug)]
pub struct Client {
    inner: Arc<Inner>,
    /// The backend of the operations: the client's, or one with other concerns.
    backend: Arc<dyn Backend>,
    /// The read concern level of the operations (`None`: the server's default).
    read_concern: Option<Arc<str>>,
    /// The concerns this view gives ([`Client::with_concerns`]; `None`: the client's).
    concerns: Option<Arc<Concerns>>,
}

/// A session of a [`Client`] ([`Client::start_session`]): the operations given it see each
/// other's writes in order (causal consistency), and it runs one transaction at a time.
///
/// Cheap to clone: clones are the same session. One operation uses it at a time: an operation
/// given a session that another one is using fails at once ([`ErrorKind::InvalidArgument`]),
/// rather than wait, since two callers that share a session would see each other's operations
/// in an order neither chose. An abort and the end of the session wait for that operation
/// instead. A commit, an abort or the end of the session, once started, runs to its end even when
/// its caller stops waiting (a timeout, or a dropped future); the next operation waits for it.
/// The session ends with [`Client::end_session`], or when its last clone is dropped; a
/// transaction still in progress then is aborted.
#[derive(Clone, Debug)]
pub struct Session {
    inner: Arc<SessionInner>,
}

#[derive(Debug)]
struct SessionInner {
    /// The client that started the session (a `Weak`, so that its address stays its own).
    client: Weak<Inner>,
    /// The backend's session; `None` once the session has ended.
    port: Arc<Mutex<Option<Box<dyn SessionPort>>>>,
    in_transaction: AtomicBool,
    /// An operation is using the session (its caller still waits for it).
    busy: AtomicBool,
    ended: AtomicBool,
    options: SessionOptions,
}

/// A caller's use of a session: the session is busy until it is dropped.
struct Busy<'s>(&'s AtomicBool);

impl Drop for Busy<'_> {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

/// An operation's turn with a session: no other caller uses it, and the backend's session is
/// locked.
struct Turn<'s> {
    _busy: Busy<'s>,
    port: OwnedMutexGuard<Option<Box<dyn SessionPort>>>,
}

/// The session of a turn, as the backend takes it.
fn port<'t>(turn: &'t mut Option<Turn<'_>>) -> Option<&'t mut dyn SessionPort> {
    match turn {
        Some(turn) => turn.port.as_mut().map(|port| port.as_mut() as &mut dyn SessionPort),
        None => None,
    }
}

impl Session {
    /// Whether a transaction is in progress: started, and neither committed nor aborted. Once a
    /// commit is sent, the transaction is no longer in progress, whatever the commit's outcome:
    /// [`Client::commit_transaction`] may be called again after an error labelled
    /// `UnknownTransactionCommitResult`.
    pub fn in_transaction(&self) -> bool {
        self.inner.in_transaction.load(Ordering::Acquire)
    }

    /// Whether the session has ended ([`Client::end_session`]).
    pub fn has_ended(&self) -> bool {
        self.inner.ended.load(Ordering::Acquire)
    }

    /// The options the session was started with.
    pub fn options(&self) -> &SessionOptions {
        &self.inner.options
    }

    /// Whether `self` and `other` are the same session (clones of one).
    pub fn same_as(&self, other: &Session) -> bool {
        Arc::ptr_eq(&self.inner, &other.inner)
    }

    /// Starts a transaction: the operations given this session until
    /// [`Client::commit_transaction`] (or [`Client::abort_transaction`]) are applied together, or
    /// not at all. Transactions need a replica set or a sharded cluster: on a standalone server,
    /// this (or, while the client has not yet found out what it talks to, the first operation of
    /// the transaction) fails with [`ErrorKind::UnsupportedTopology`].
    pub async fn start_transaction(&self, options: TransactionOptions) -> Result<()> {
        let started = async {
            let mut turn = self.turn().await?;
            let port = turn.port.as_mut().ok_or_else(ended)?;
            let result = port.start_transaction(options).await;
            self.inner.in_transaction.store(port.in_transaction(), Ordering::Release);
            result
        };
        started.await.map_err(|error| error.with_operation("start_transaction"))
    }

    /// The session's turn: refused while another caller uses it, or once it has ended; waits for
    /// a commit, an abort or an end that a caller stopped waiting for.
    async fn turn(&self) -> Result<Turn<'_>> {
        if self.has_ended() {
            return Err(ended());
        }
        if self.inner.busy.compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire).is_err() {
            return Err(Error::invalid_argument(
                "the session is in use by another operation: a session runs one operation at a time, so await \
                 each operation (and each batch of its cursors) before starting the next, or give each task a \
                 session of its own",
            ));
        }
        let busy = Busy(&self.inner.busy);
        let port = Arc::clone(&self.inner.port).lock_owned().await;
        if port.is_none() {
            return Err(ended());
        }
        Ok(Turn { _busy: busy, port })
    }
}

fn ended() -> Error {
    Error::invalid_argument("the session has ended: start a new session")
}

/// Runs `work` with the backend's session of `turn` on a task of its own, so that it finishes
/// even when the caller stops waiting (a commit or an abort must not be cut off half way), and
/// records whether a transaction is still in progress.
async fn detached<T, F>(inner: &Arc<SessionInner>, turn: Turn<'_>, work: F) -> Result<T>
where
    T: Send + 'static,
    F: for<'p> FnOnce(&'p mut dyn SessionPort) -> futures_util::future::BoxFuture<'p, Result<T>> + Send + 'static,
{
    let Turn { _busy: busy, mut port } = turn;
    let inner = Arc::clone(inner);
    let task = tokio::spawn(counting_attempts(async move {
        let session = port.as_mut().ok_or_else(ended)?;
        let result = work(session.as_mut()).await;
        inner.in_transaction.store(session.in_transaction(), Ordering::Release);
        result
    }));
    let result = joined_counted(task.await);
    drop(busy);
    result
}

/// Runs `future` on a task of its own counting its attempts ([`metrics::counting_attempts`], which
/// a spawned task does not inherit), so that they count for the caller's operation.
async fn counting_attempts<F: Future>(future: F) -> (F::Output, u32) {
    metrics::counting_attempts(future).await
}

/// [`joined`] for a task that counted its attempts: they count for the caller's operation too.
fn joined_counted<T>(outcome: std::result::Result<(Result<T>, u32), tokio::task::JoinError>) -> Result<T> {
    joined(outcome.map(|(result, attempts)| {
        for _ in 0..attempts {
            metrics::attempt_started();
        }
        result
    }))
}

/// The outcome of a session task: the runtime stopped it (it is shutting down), or it panicked.
fn joined<T>(outcome: std::result::Result<Result<T>, tokio::task::JoinError>) -> Result<T> {
    match outcome {
        Ok(result) => result,
        Err(error) if error.is_cancelled() => Err(Error::shutdown()),
        Err(_) => Err(Error::new(ErrorKind::Other, "internal error: a session task panicked")),
    }
}

/// What an operation does besides its retries, for [`Client::call_as`].
#[derive(Clone, Copy, Debug)]
struct Expected {
    /// How long it waits on the server on purpose (a change stream's batch): the client's
    /// `timeout` counts the time beyond it.
    wait: Duration,
    /// The commands it sends without a retry: the attempts beyond them are retries.
    commands: u32,
    /// It applies the client's `timeout` itself ([`Client::write`]): a write whose caller stops
    /// waiting may finish detached, within the same time.
    timed_inside: bool,
}

/// A write as [`Client::write`] runs it.
struct Writing<T> {
    /// What its events name, the commands it sends without a retry, and the writes it counts.
    report: Cancelled,
    /// The commands of a write that sends several ([`bulk::Commands`]).
    commands: Option<Arc<bulk::Commands>>,
    /// What it did, once it ended.
    outcome: OutcomeOf<T>,
}

impl Default for Expected {
    fn default() -> Self {
        Self { wait: Duration::ZERO, commands: 1, timed_inside: false }
    }
}

/// The error of an operation that did not finish within the client's timeout, `limit`, after
/// `wait`, the time it waits on the server on purpose.
fn timed_out(limit: Duration, wait: Duration) -> Error {
    let message = if wait.is_zero() {
        format!("the operation did not finish within the client's timeout ({} s)", limit.as_secs_f64())
    } else {
        format!(
            "the operation did not finish within the client's timeout ({} s) after its wait for changes ({} s)",
            limit.as_secs_f64(),
            wait.as_secs_f64()
        )
    };
    Error::new(ErrorKind::Timeout, message)
}

/// The client's timeout of an operation that started now: when it expires, and how long it is.
type Deadline = Option<(tokio::time::Instant, Duration)>;

/// `future`, cut short when `deadline` passes ([`timed_out`]).
async fn within<T>(deadline: Deadline, future: impl Future<Output = Result<T>>) -> Result<T> {
    match deadline {
        Some((at, limit)) => {
            tokio::time::timeout_at(at, future).await.unwrap_or_else(|_| Err(timed_out(limit, Duration::ZERO)))
        }
        None => future.await,
    }
}

/// The attempts of a write that checked out `sends` connections for its `commands`: no more than
/// one a command where the backend does not retry writes (a standalone server), since the driver
/// checks a connection out for a retry before it finds that it cannot send one. (It resends a
/// write there only after the server refused it as overloaded, an answer that says it was not
/// applied, so the last attempt's outcome is the write's.)
fn attempts(backend: &dyn Backend, sends: u32, commands: u32) -> u32 {
    if backend.retries_writes() { sends } else { sends.min(commands) }
}

/// Whether a write that failed with `error` may have been applied: outside a transaction (whose
/// writes apply with its commit), a connection was checked out to send it (`sends`, as
/// [`attempts`] counts them), and the failure is not the server's answer to it, or is a retryable
/// error after a retry (`sends` beyond the `commands` it sends without one), which says nothing of
/// the attempt before it.
fn outcome_unknown(error: &Error, sends: u32, commands: u32, in_transaction: bool) -> bool {
    if sends == 0 || in_transaction {
        return false;
    }
    match &error.kind {
        // The server answered: the write was applied, without its write concern's acknowledgement.
        ErrorKind::WriteConcern | ErrorKind::OutcomeUnknown { .. } => false,
        // The deployment answered: the write was refused, or (a retryable error) not applied by
        // the last attempt.
        ErrorKind::Command
        | ErrorKind::Write { .. }
        | ErrorKind::DuplicateKey { .. }
        | ErrorKind::BulkWrite { .. }
        | ErrorKind::Unsupported => sends > commands && error.is_retryable(),
        ErrorKind::Timeout if error.code.is_some() => sends > commands && error.is_retryable(),
        // The client refused the attempt before sending it (a document too large for the server,
        // a connection it could not set up): unknown only when an attempt before it was sent.
        ErrorKind::InvalidArgument
        | ErrorKind::Configuration
        | ErrorKind::Authentication
        | ErrorKind::UnsupportedTopology => sends > commands,
        // No answer: the connection, the client's timeout, the client closed, a reply that could
        // not be read, or a retry that could not be sent after the attempt before it was.
        ErrorKind::Network
        | ErrorKind::ServerSelection
        | ErrorKind::Timeout
        | ErrorKind::Shutdown
        | ErrorKind::InvalidResponse
        | ErrorKind::Other => true,
    }
}

/// The request of a write that finishes on a task of its own when its caller stops waiting for
/// it (the call is cancelled) after it may have been sent ([`metrics::sending`]): a write is not
/// cut off half way, and its outcome is reported as an [`EventKind::OperationCancelled`] event.
/// One that was not sent yet is dropped, and never sent; so are the commands not sent yet of a
/// write that sends several ([`bulk::Commands`]). Once it ends, it gives its report back for
/// [`Undelivered`]. While it finishes detached, it counts in [`tracker::detached_writes`], which
/// a read that settles it waits for.
struct Detachable<T: Send + 'static> {
    request: Option<BoxFuture<'static, Result<T>>>,
    sends: Arc<AtomicU32>,
    /// The commands of a write that sends several: stopped as the write is dropped.
    commands: Option<Arc<bulk::Commands>>,
    report: Option<Cancelled>,
    /// What the write did, once it ended.
    outcome: OutcomeOf<T>,
}

/// What a write did ([`Outcome`]), which ended with a result (the backend's, before the error of
/// an unknown outcome is made) after checking out connections.
type OutcomeOf<T> = fn(&Cancelled, &Result<T>, u32) -> Outcome;

/// What a write acts on, as its events name it.
#[derive(Clone, Debug)]
enum Target {
    /// One collection.
    Collection(Namespace),
    /// Collections of one database.
    Database(String),
    /// Collections of several databases.
    Deployment,
}

impl Target {
    /// What `writes` act on: their collection, the database of their collections, or neither.
    fn of(writes: &[Write]) -> Self {
        let Some(first) = writes.first().map(|write| &write.namespace) else { return Self::Deployment };
        if writes.iter().all(|write| write.namespace == *first) {
            Self::Collection(first.clone())
        } else if writes.iter().all(|write| write.namespace.database == first.database) {
            Self::Database(first.database.clone())
        } else {
            Self::Deployment
        }
    }

    /// `event` with the database and the collection of the target, where it has them.
    fn named(&self, event: Event) -> Event {
        match self {
            Self::Collection(namespace) => with_namespace(event, Some(namespace)),
            Self::Database(database) => event.field("database", database),
            Self::Deployment => event,
        }
    }
}

/// What the [`EventKind::OperationCancelled`] event of a detached write names.
struct Cancelled {
    events: Arc<EventBus>,
    backend: Arc<dyn Backend>,
    operation: Operation,
    target: Target,
    /// The commands the write sends without a retry.
    commands: u32,
    /// The writes of the call (the documents of an `insert_many`, the writes of a bulk write), and
    /// whether they go in order: the event counts their outcomes.
    writes: usize,
    ordered: bool,
}

/// What a write that ended did, as an [`EventKind::OperationCancelled`] event says it: applied,
/// refused or unknown, the error that ended it (its kind's name, and its code), and for a call of
/// several writes, what each did.
#[derive(Clone, Copy, Debug)]
struct Outcome {
    outcome: &'static str,
    error: Option<(&'static str, Option<i32>)>,
    counts: Option<Counts>,
}

/// How many writes of a call were applied, refused, left without an answer and not sent.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Counts {
    applied: usize,
    refused: usize,
    unknown: usize,
    unsent: usize,
}

impl Cancelled {
    /// What the write did, which ended with `result` (the backend's, before the error of an
    /// unknown outcome is made) after checking out `sends` connections.
    fn outcome<T>(&self, result: &Result<T>, sends: u32) -> Outcome {
        let (outcome, error) = match result {
            Ok(_) => ("applied", None),
            Err(error) if error.kind == ErrorKind::WriteConcern => ("applied", Some(error)),
            Err(error)
                if outcome_unknown(error, attempts(&*self.backend, sends, self.commands), self.commands, false) =>
            {
                ("unknown", Some(error))
            }
            Err(error) => ("refused", Some(error)),
        };
        Outcome { outcome, error: error.map(|error| (error.kind.name(), error.code)), counts: None }
    }

    /// What an `insert_many` of one command did, with what each document did: an
    /// [`ErrorKind::BulkWrite`] names the refused ones, and the others were inserted (or, in
    /// order, not sent after the first refused one).
    fn inserted(&self, result: &Result<()>, sends: u32) -> Outcome {
        let mut outcome = self.outcome(result, sends);
        let count = self.writes;
        let mut counts = Counts::default();
        match result.as_ref().map_err(|error| &error.kind) {
            _ if outcome.outcome == "unknown" => counts.unknown = count,
            Err(ErrorKind::BulkWrite { write_errors, .. }) => {
                counts.applied = inserted_positions(count, self.ordered, write_errors).len();
                counts.refused = write_errors.len().min(count - counts.applied);
                counts.unsent = count - counts.applied - counts.refused;
                if write_errors.is_empty() {
                    outcome.outcome = "applied"; // only a write concern error
                }
            }
            Ok(()) | Err(ErrorKind::WriteConcern) => counts.applied = count,
            Err(_) => counts.refused = count,
        }
        outcome.counts = Some(counts);
        outcome
    }

    /// What a bulk write (or an `insert_many` of several commands) did, with what each write did:
    /// unknown when a failure left writes without an answer, refused when the server refused
    /// some, and applied otherwise.
    fn bulk(&self, result: &Result<BulkWriteOutput>, sends: u32) -> Outcome {
        let output = match result {
            Ok(output) => output,
            Err(_) => {
                let mut outcome = self.outcome(result, sends);
                let mut counts = Counts::default();
                *(if outcome.outcome == "unknown" { &mut counts.unknown } else { &mut counts.refused }) = self.writes;
                outcome.counts = Some(counts);
                return outcome;
            }
        };
        let mut counts = Counts::default();
        let mut refusal = None;
        for outcome in &output.outcomes {
            match outcome {
                WriteOutcome::Inserted | WriteOutcome::Updated(_) | WriteOutcome::Deleted(_) => counts.applied += 1,
                WriteOutcome::Failed(error) if error.kind == ErrorKind::WriteConcern => counts.applied += 1,
                WriteOutcome::Failed(error) => {
                    counts.refused += 1;
                    refusal.get_or_insert(error);
                }
                WriteOutcome::Unknown => counts.unknown += 1,
                WriteOutcome::NotSent => counts.unsent += 1,
            }
        }
        let (outcome, error) = if counts.unknown > 0 {
            ("unknown", output.error.as_ref())
        } else if let Some(refusal) = refusal {
            ("refused", Some(refusal))
        } else {
            ("applied", output.write_concern_error.as_ref())
        };
        Outcome { outcome, error: error.map(|error| (error.kind.name(), error.code)), counts: Some(counts) }
    }

    /// Emits the event of a write that its caller stopped waiting for, which did `outcome`.
    fn emit(self, Outcome { outcome, error, counts }: Outcome) {
        let operation = self.operation.as_str();
        self.events.emit(EventKind::OperationCancelled, || {
            let event = Event::new(
                EventKind::OperationCancelled,
                format!("{operation} was cancelled after it was sent, and finished on its own ({outcome})"),
            )
            .field("operation", operation)
            .field("outcome", outcome);
            let mut event = self.target.named(event);
            if let Some((name, code)) = error {
                event = event.field("error", name);
                if let Some(code) = code {
                    event = event.field("code", code);
                }
            }
            if let Some(Counts { applied, refused, unknown, unsent }) = counts {
                event = event
                    .field("applied", applied)
                    .field("refused", refused)
                    .field("unknown", unknown)
                    .field("unsent", unsent);
            }
            event
        });
    }
}

impl<T: Send + 'static> Future for Detachable<T> {
    type Output = (Result<T>, Option<Cancelled>);

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        let Some(request) = self.request.as_mut() else {
            let error = Error::new(ErrorKind::Other, "internal error: a write was polled after it ended");
            return Poll::Ready((Err(error), None));
        };
        let result = std::task::ready!(request.as_mut().poll(cx));
        self.request = None;
        Poll::Ready((result, self.report.take()))
    }
}

impl<T: Send + 'static> Drop for Detachable<T> {
    fn drop(&mut self) {
        let Some(request) = self.request.take() else { return };
        // Before the count is read: a command that has not checked out a connection yet never does.
        if let Some(commands) = &self.commands {
            commands.stop();
        }
        // Counted in the polls of `request`, which happen before this drop.
        if self.sends.load(Ordering::Relaxed) == 0 {
            return;
        }
        let (Some(report), Ok(runtime)) = (self.report.take(), tokio::runtime::Handle::try_current()) else {
            return;
        };
        let (sends, outcome) = (Arc::clone(&self.sends), self.outcome);
        // Until it ends, a read may not show what it does: settling waits for it (see `tracker`).
        let ticket = tracker::detached_writes().begin();
        runtime.spawn(async move {
            let result = request.await;
            drop(ticket);
            let outcome = outcome(&report, &result, sends.load(Ordering::Relaxed));
            report.emit(outcome);
        });
    }
}

tokio::task_local! {
    /// Where a write leaves its [`Undelivered`] outcome for [`delivering`].
    static UNDELIVERED: std::cell::Cell<Option<Undelivered>>;
    /// When the client's timeout of the operation that runs expires ([`client_deadline`]).
    static CLIENT_DEADLINE: Option<std::time::Instant>;
}

/// When the client's timeout of the operation the current task runs expires, if the client
/// cuts it short there ([`Client::call`]): the in-memory MongoDB stops the engine's work then,
/// which would otherwise hold the runtime's thread past it.
pub(crate) fn client_deadline() -> Option<std::time::Instant> {
    CLIENT_DEADLINE.try_with(|deadline| *deadline).ok().flatten()
}

/// The outcome of a write that finished, until its caller takes it: dropped before
/// [`Undelivered::delivered`] (the caller stopped waiting just as the write finished, before it
/// took the outcome), it reports what the write did as an [`EventKind::OperationCancelled`] event,
/// as a write cancelled while it runs does ([`Detachable`]).
///
/// The binding holds it with the outcome until the event loop hands the outcome over: a call
/// whose asyncio future is cancelled once the write finished on the runtime drops it unbuilt.
#[must_use = "dropping it reports the write as cancelled"]
pub struct Undelivered(Option<(Cancelled, Outcome)>);

impl Undelivered {
    /// The caller took the outcome: nothing is reported.
    pub fn delivered(mut self) {
        self.0 = None;
    }
}

impl Drop for Undelivered {
    fn drop(&mut self) {
        if let Some((report, outcome)) = self.0.take() {
            report.emit(outcome);
        }
    }
}

impl std::fmt::Debug for Undelivered {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let outcome = self.0.as_ref().map(|(report, outcome)| (report.operation.as_str(), outcome.outcome));
        f.debug_tuple("Undelivered").field(&outcome).finish()
    }
}

/// Runs `future`, the call of a [`Client`]'s write, and returns its output with the write's
/// [`Undelivered`] outcome: `None` when nothing was sent, or when nothing listens for
/// [`EventKind::OperationCancelled`] events.
///
/// It holds `future` once, in place (a combinator, not an `async` block, which would hold it
/// twice: as what it captured, and as what it awaits): a write's future is several KiB, and the
/// bridge moves the future of every call a few times before the runtime runs it (an `async fn`
/// here tripled it, and made every write about 5 µs slower).
pub fn delivering<F: Future>(future: F) -> impl Future<Output = (F::Output, Option<Undelivered>)> {
    UNDELIVERED
        .scope(std::cell::Cell::new(None), future.map(|output| (output, UNDELIVERED.with(std::cell::Cell::take))))
}

/// Leaves the [`Undelivered`] outcome of a write that ended with `result` after checking out
/// `sends` connections for [`delivering`], when it may have been sent and an event would say so.
fn undelivered<T>(report: Cancelled, outcome: OutcomeOf<T>, result: &Result<T>, sends: u32) {
    if sends == 0 || !report.events.is_enabled(EventKind::OperationCancelled) {
        return;
    }
    let outcome = outcome(&report, result, sends);
    let _ = UNDELIVERED.try_with(|slot| slot.set(Some(Undelivered(Some((report, outcome))))));
}

/// The `insert` commands an insert of documents of these sizes goes in: bsonic fills each in
/// order up to [`bulk::MAX_COMMAND_WRITES`] documents and [`bulk::MAX_INSERT_BYTES`], at or under
/// what the driver puts in one, and each command is an operation of its own that checks out a
/// connection, as a retry does. The byte limit errs low, so a split is never counted as a retry.
fn insert_commands(sizes: impl IntoIterator<Item = usize>) -> u32 {
    let (mut commands, mut documents, mut bytes) = (1_u32, 0_usize, 0_usize);
    for size in sizes {
        if documents == bulk::MAX_COMMAND_WRITES
            || (documents > 0 && bytes.saturating_add(size) > bulk::MAX_INSERT_BYTES)
        {
            commands = commands.saturating_add(1);
            (documents, bytes) = (0, 0);
        }
        documents += 1;
        bytes = bytes.saturating_add(size);
    }
    commands
}

impl Client {
    /// A client of the deployment `config` names, through the official driver (see
    /// [`DriverBackend::connect`]: no server is contacted yet).
    pub async fn connect(config: ClientConfig) -> Result<Self> {
        Self::connect_with_events(config, &[]).await
    }

    /// [`Client::connect`], recording events of `kinds` from the start: the driver monitors
    /// servers and opens pools as soon as the client exists, so the first `server.changed` and
    /// `pool.*` events come before a later [`EventBus::set_enabled`] could ask for them.
    pub async fn connect_with_events(config: ClientConfig, kinds: &[EventKind]) -> Result<Self> {
        config.validate()?;
        let events = Arc::new(EventBus::new(config.event_capacity));
        events.set_enabled(kinds);
        let metrics = Metrics::default();
        let backend = DriverBackend::connect(&config, events.clone(), Arc::clone(metrics.pools())).await?;
        Ok(Self::assemble(&config, Arc::new(backend), events, metrics))
    }

    /// A client of `backend`, whose events go to `events`.
    pub fn with_backend(config: &ClientConfig, backend: Arc<dyn Backend>, events: Arc<EventBus>) -> Self {
        Self::assemble(config, backend, events, Metrics::default())
    }

    fn assemble(config: &ClientConfig, backend: Arc<dyn Backend>, events: Arc<EventBus>, metrics: Metrics) -> Self {
        let read_concern: Option<Arc<str>> = config.read_concern.as_deref().map(Arc::from);
        Self {
            backend: Arc::clone(&backend),
            read_concern: read_concern.clone(),
            concerns: None,
            inner: Arc::new(Inner {
                backend,
                read_concern,
                events,
                metrics,
                timeout: config.timeout(),
                slow_operation_threshold: config.slow_operation_threshold(),
                closed: AtomicBool::new(false),
                server_version: OnceCell::new(),
            }),
        }
    }

    /// This client for operations with another read preference, read concern or write concern:
    /// those `concerns` gives replace the client's (not those of this one, when it has some
    /// already). Operations in a transaction use the transaction's instead, and reads in a
    /// snapshot session read concern `"snapshot"`. Checked here, before anything is sent
    /// ([`ErrorKind::InvalidArgument`]).
    pub fn with_concerns(&self, concerns: &Concerns) -> Result<Self> {
        concerns.validate()?;
        let base = &self.inner.backend;
        Ok(Self {
            inner: Arc::clone(&self.inner),
            backend: base.with_concerns(concerns)?.unwrap_or_else(|| Arc::clone(base)),
            read_concern: concerns.read_concern.as_deref().map(Arc::from).or_else(|| self.inner.read_concern.clone()),
            concerns: Some(Arc::new(concerns.clone())),
        })
    }

    /// The name of the backend (`"mongodb"`).
    pub fn backend_name(&self) -> &'static str {
        self.inner.backend.name()
    }

    /// The events of this client.
    pub fn events(&self) -> &Arc<EventBus> {
        &self.inner.events
    }

    /// The metrics of this client.
    pub fn metrics(&self) -> &Metrics {
        &self.inner.metrics
    }

    /// Whether the client is closed.
    pub fn is_closed(&self) -> bool {
        self.inner.closed.load(Ordering::Acquire)
    }

    /// Closes the client: new calls fail with a shutdown error, calls in progress are left to the
    /// backend (see [`Backend::shutdown`]), and the connections are closed. Waits for the backend up to
    /// [`SHUTDOWN_WAIT`]: the client is closed even when the backend has not stopped by then, and
    /// the backend goes on stopping in the background.
    ///
    /// A backend that has not stopped within the wait is reported as
    /// [`EventKind::ClientCloseTimedOut`] (when that kind is enabled as the shutdown starts).
    pub async fn shutdown(&self) {
        if !self.inner.closed.swap(true, Ordering::AcqRel) {
            let events = &self.inner.events;
            let report = events.is_enabled(EventKind::ClientCloseTimedOut);
            // The driver's monitors and pools report their own shutdown as failures (a heartbeat
            // that got no answer): those are not events of the deployment.
            events.set_enabled(&[]);
            // In a task of its own, so that it is not cut short when the wait for it ends: the
            // driver ends its sessions (a command) before it stops its monitors and pools, and
            // the calls in progress with them.
            let backend = Arc::clone(&self.inner.backend);
            let stopping = tokio::spawn(async move { backend.shutdown().await });
            if tokio::time::timeout(SHUTDOWN_WAIT, stopping).await.is_err() && report {
                events.record(
                    Event::new(
                        EventKind::ClientCloseTimedOut,
                        format!(
                            "the {} backend did not stop within {} s of close(); its tasks are left behind, with the \
                             connections they hold, until they stop or the process exits",
                            self.inner.backend.name(),
                            SHUTDOWN_WAIT.as_secs()
                        ),
                    )
                    .field("backend", self.inner.backend.name())
                    .field("wait", SHUTDOWN_WAIT.as_secs_f64()),
                );
            }
        }
    }

    /// Starts a session. A snapshot session is not causally consistent: asking for both is
    /// refused.
    pub async fn start_session(&self, options: SessionOptions) -> Result<Session> {
        if options.snapshot == Some(true) && options.causal_consistency == Some(true) {
            return Err(Error::invalid_argument(
                "a snapshot session is not causally consistent: leave causal_consistency out (or false) with snapshot",
            )
            .with_operation("start_session"));
        }
        let port = self.call(Operation::StartSession, None, self.inner.backend.start_session(options.clone())).await?;
        Ok(Session {
            inner: Arc::new(SessionInner {
                client: Arc::downgrade(&self.inner),
                in_transaction: AtomicBool::new(port.in_transaction()),
                port: Arc::new(Mutex::new(Some(port))),
                busy: AtomicBool::new(false),
                ended: AtomicBool::new(false),
                options,
            }),
        })
    }

    /// Commits the transaction of `session`. An error labelled `UnknownTransactionCommitResult`
    /// leaves the outcome open: committing again is safe. The commit runs to its end even when
    /// the caller stops waiting; when the client's `timeout` runs out first, the error has that
    /// label too.
    pub async fn commit_transaction(&self, session: &Session) -> Result<()> {
        let committed = self.call(Operation::CommitTransaction, None, async {
            let turn = self.lock(Some(session)).await?.expect("a session was given");
            detached(&session.inner, turn, |port| port.commit_transaction()).await
        });
        committed.await.map_err(|error| {
            // The client's own timeout: the commit may have been sent, and may still be applied.
            if error.kind == ErrorKind::Timeout && error.code.is_none() {
                error.with_labels([UNKNOWN_TRANSACTION_COMMIT_RESULT])
            } else {
                error
            }
        })
    }

    /// Aborts the transaction of `session`: its writes are discarded. Unlike other operations,
    /// an abort waits for the operation using the session, if any, rather than fail (the caller
    /// of that operation may have stopped waiting for it, and a transaction must be abortable
    /// then); it runs to its end even when its own caller stops waiting.
    pub async fn abort_transaction(&self, session: &Session) -> Result<()> {
        self.call(Operation::AbortTransaction, None, async {
            if !std::ptr::eq(session.inner.client.as_ptr(), Arc::as_ptr(&self.inner)) {
                return Err(other_client());
            }
            if session.has_ended() {
                return Err(ended());
            }
            let port = Arc::clone(&session.inner.port);
            let inner = Arc::clone(&session.inner);
            let task = tokio::spawn(counting_attempts(async move {
                let mut port = port.lock_owned().await;
                let session = port.as_mut().ok_or_else(ended)?;
                let result = session.abort_transaction().await;
                inner.in_transaction.store(session.in_transaction(), Ordering::Release);
                result
            }));
            joined_counted(task.await)
        })
        .await
    }

    /// Ends `session`: aborts its transaction, if one is in progress, and gives the server's
    /// session back to the pool. Later operations given it fail. Waits for the operation using
    /// it, if any; runs to its end even when the caller stops waiting. Ending an ended session
    /// does nothing.
    pub async fn end_session(&self, session: &Session) -> Result<()> {
        if !std::ptr::eq(session.inner.client.as_ptr(), Arc::as_ptr(&self.inner)) {
            return Err(other_client());
        }
        if session.inner.ended.swap(true, Ordering::AcqRel) {
            return Ok(());
        }
        let port = Arc::clone(&session.inner.port);
        let inner = Arc::clone(&session.inner);
        let task = tokio::spawn(async move {
            let mut port = port.lock_owned().await;
            if let Some(mut session) = port.take()
                && session.in_transaction()
            {
                // The abort's errors are the server's business: the transaction ends either way.
                let _ = session.abort_transaction().await;
            }
            inner.in_transaction.store(false, Ordering::Release);
        });
        joined(task.await.map(Ok))
    }

    /// The session's turn for a write: [`Client::lock`], refusing a snapshot session, which only
    /// reads (the server refuses its writes too, with a message about read concerns).
    async fn lock_for_write<'s>(&self, session: Option<&'s Session>) -> Result<Option<Turn<'s>>> {
        if session.is_some_and(|session| session.inner.options.snapshot == Some(true)) {
            return Err(Error::invalid_argument(
                "a snapshot session only reads: run the write without this session, or in a session without snapshot \
                 reads",
            ));
        }
        self.lock(session).await
    }

    /// The session's turn for a read ([`Self::lock`]), and the backend to read with when it is
    /// not this client's: a snapshot session reads with read concern `"snapshot"`, whatever the
    /// level of the client (its connection string's too) or of this view, as MongoDB's drivers
    /// read; the driver would keep another level, and not read a snapshot. Refuses the read
    /// concerns a causally consistent session cannot read with, which MongoDB refuses with its
    /// `afterClusterTime` (code 72).
    async fn lock_for_read<'s>(
        &self,
        session: Option<&'s Session>,
    ) -> Result<(Option<Turn<'s>>, Option<Arc<dyn Backend>>)> {
        let mut snapshot = None;
        if let Some(session) = session
            && !session.in_transaction()
        {
            let options = &session.inner.options;
            let level = self.read_concern.as_deref();
            if options.snapshot == Some(true) {
                if level != Some("snapshot") {
                    let mut concerns = self.concerns.as_deref().cloned().unwrap_or_default();
                    concerns.read_concern = Some("snapshot".to_owned());
                    snapshot = self.inner.backend.with_concerns(&concerns)?;
                }
            } else if options.causal_consistency != Some(false)
                && let Some(level @ ("available" | "linearizable")) = level
            {
                return Err(Error::invalid_argument(format!(
                    "a causally consistent session reads with read concern \"local\", \"majority\" or \"snapshot\", \
                     not {level:?}: choose one of those, or start the session with causal_consistency=False"
                )));
            }
        }
        Ok((self.lock(session).await?, snapshot))
    }

    /// The session's turn ([`Session::turn`]). Refuses a session of another client.
    async fn lock<'s>(&self, session: Option<&'s Session>) -> Result<Option<Turn<'s>>> {
        let Some(session) = session else { return Ok(None) };
        if !std::ptr::eq(session.inner.client.as_ptr(), Arc::as_ptr(&self.inner)) {
            return Err(other_client());
        }
        session.turn().await.map(Some)
    }

    /// Runs `future` as `operation`: refused once the client is closed, limited to the client's
    /// `timeout`, measured, and its error names the operation.
    async fn call<T>(
        &self,
        operation: Operation,
        namespace: Option<&Namespace>,
        future: impl Future<Output = Result<T>>,
    ) -> Result<T> {
        self.call_as(operation, namespace, Expected::default(), future).await
    }

    /// [`Client::call`] for an operation that waits on purpose or sends several commands
    /// ([`Expected`]).
    async fn call_as<T>(
        &self,
        operation: Operation,
        namespace: Option<&Namespace>,
        expected: Expected,
        future: impl Future<Output = Result<T>>,
    ) -> Result<T> {
        let Expected { wait, commands, timed_inside } = expected;
        if self.is_closed() {
            return Err(Error::shutdown());
        }
        let _in_flight = self.inner.metrics.start();
        let started = Instant::now();
        let limited = async {
            match self.inner.timeout {
                Some(limit) if !timed_inside => {
                    let deadline = std::time::Instant::now().checked_add(limit.saturating_add(wait));
                    CLIENT_DEADLINE
                        .scope(deadline, tokio::time::timeout(limit.saturating_add(wait), future))
                        .await
                        .unwrap_or_else(|_| Err(timed_out(limit, wait)))
                }
                _ => future.await,
            }
        };
        let (result, attempts) = metrics::counting_attempts(limited).await;
        let elapsed = started.elapsed();
        // The commands sent beyond those the operation sends without a retry.
        let retries = attempts.saturating_sub(commands);
        self.inner.metrics.record(operation, elapsed, result.is_err(), attempts, retries);
        metrics::finished(elapsed, attempts, retries);
        let events = &self.inner.events;
        // A change stream's batch waits for changes on purpose: that is not slow.
        if let Some(threshold) = self.inner.slow_operation_threshold
            && elapsed >= threshold
            && operation != Operation::WatchGetMore
        {
            events.emit(EventKind::OperationSlow, || {
                let event = Event::new(
                    EventKind::OperationSlow,
                    format!("{} took {:.3} s", operation.as_str(), elapsed.as_secs_f64()),
                )
                .field("operation", operation.as_str())
                .field("duration", elapsed.as_secs_f64())
                .field("attempts", attempts);
                with_namespace(event, namespace)
            });
        }
        if retries > 0 {
            events.emit(EventKind::OperationRetried, || {
                let outcome = match &result {
                    Ok(_) => "succeeded",
                    Err(error) => error.kind.name(),
                };
                let event = Event::new(
                    EventKind::OperationRetried,
                    format!("{} sent {attempts} commands, {retries} of them again ({outcome})", operation.as_str()),
                )
                .field("operation", operation.as_str())
                .field("attempts", attempts)
                .field("retries", retries)
                .field("outcome", outcome);
                let event = with_namespace(event, namespace);
                match &result {
                    Err(error) => match error.code {
                        Some(code) => event.field("code", code),
                        None => event,
                    },
                    Ok(_) => event,
                }
            });
        }
        result.map_err(|error| self.explained(error, operation).with_operation(operation.as_str()))
    }

    /// `error`, with the backend's account of the servers when no server could be selected for
    /// `operation`.
    fn explained(&self, mut error: Error, operation: Operation) -> Error {
        if error.kind == ErrorKind::ServerSelection
            && let Some(why) = self.inner.backend.explain_selection(operation == Operation::GetMore)
        {
            error.message = format!("no suitable server was found within server_selection_timeout: {why}");
        }
        error
    }

    /// Runs the write `request` as `operation` ([`Client::call_as`]) on the session's turn for a
    /// write, and tells what its failure means:
    ///
    /// - A write that failed after its request was sent, without an answer that says what
    ///   happened to it, fails with [`ErrorKind::OutcomeUnknown`], whose cause is the failure:
    ///   the connection failed, the client's timeout expired, or a retry failed after the attempt
    ///   before it was sent. In a transaction, which applies its writes with its commit, the
    ///   failure is left as it is.
    /// - A write whose caller stops waiting for it after it may have been sent finishes on a task
    ///   of its own, within the client's timeout, and reports its outcome ([`Detachable`]); one
    ///   not sent yet is never sent.
    /// - A write that ended after it may have been sent leaves its outcome for [`delivering`]
    ///   ([`Undelivered`]): a caller that stops waiting once it ended, before it took the outcome,
    ///   reports it as a cancelled write does.
    async fn write<T, W>(
        &self,
        writing: Writing<T>,
        namespace: &Namespace,
        session: Option<&Session>,
        request: W,
    ) -> Result<T>
    where
        T: Send + 'static,
        W: for<'p> FnOnce(Option<&'p mut dyn SessionPort>) -> BoxFuture<'p, Result<T>> + Send + 'static,
    {
        let in_transaction = session.is_some_and(Session::in_transaction);
        let commands = writing.report.commands;
        let (result, sends) = self.run_write(writing, Some(namespace), session, request).await;
        result.map_err(|error| {
            if outcome_unknown(&error, sends, commands, in_transaction) { Error::outcome_unknown(error) } else { error }
        })
    }

    /// What [`Client::write`] needs to know of a write of one document to `namespace`.
    fn single<T>(&self, operation: Operation, namespace: &Namespace) -> Writing<T> {
        let report = self.report(operation, Target::Collection(namespace.clone()), 1, 1, true);
        Writing { report, commands: None, outcome: Cancelled::outcome::<T> }
    }

    /// The report of a write's [`EventKind::OperationCancelled`] event ([`Cancelled`]).
    fn report(&self, operation: Operation, target: Target, commands: u32, writes: usize, ordered: bool) -> Cancelled {
        Cancelled {
            events: Arc::clone(&self.inner.events),
            backend: Arc::clone(&self.inner.backend),
            operation,
            target,
            commands,
            writes,
            ordered,
        }
    }

    /// Runs the write `request` ([`Client::write`]) and returns its result, before the error of an
    /// unknown outcome is made, with the connections it checked out ([`attempts`]).
    async fn run_write<T, W>(
        &self,
        writing: Writing<T>,
        namespace: Option<&Namespace>,
        session: Option<&Session>,
        request: W,
    ) -> (Result<T>, u32)
    where
        T: Send + 'static,
        W: for<'p> FnOnce(Option<&'p mut dyn SessionPort>) -> BoxFuture<'p, Result<T>> + Send + 'static,
    {
        let Writing { report, commands, outcome } = writing;
        let (operation, expected) = (report.operation, Expected { commands: report.commands, ..Expected::default() });
        let sends = Arc::new(AtomicU32::new(0));
        let deadline: Deadline = self.inner.timeout.map(|limit| (tokio::time::Instant::now() + limit, limit));
        let writing = async {
            let turn = within(deadline, self.lock_for_write(session)).await?;
            // The backend's session goes with the request, which may finish detached; the
            // session stays busy while the caller waits (the next operation waits for the
            // request to give it back).
            let (busy, mut port) = match turn {
                Some(Turn { _busy, port }) => (Some(_busy), Some(port)),
                None => (None, None),
            };
            let sending = metrics::watching_sends(Arc::clone(&sends), async move {
                let session =
                    port.as_mut().and_then(|port| port.as_mut()).map(|port| port.as_mut() as &mut dyn SessionPort);
                request(session).await
            });
            let sending = CLIENT_DEADLINE.scope(deadline.map(|(at, _)| at.into_std()), sending);
            let request: BoxFuture<'static, Result<T>> = Box::pin(within(deadline, sending));
            let detachable = Detachable {
                request: Some(request),
                sends: Arc::clone(&sends),
                commands,
                report: Some(report),
                outcome,
            };
            let (result, report) = detachable.await;
            drop(busy);
            // Nothing awaits after this: a caller that stops waiting now finds the write finished.
            if let Some(report) = report {
                undelivered(report, outcome, &result, sends.load(Ordering::Relaxed));
            }
            result
        };
        let result = self.call_as(operation, namespace, Expected { timed_inside: true, ..expected }, writing).await;
        (result, attempts(&*self.inner.backend, sends.load(Ordering::Relaxed), expected.commands))
    }

    /// Checks that the server answers (`{"ping": 1}` on `admin`).
    pub async fn ping(&self) -> Result<()> {
        let mut command = RawDocumentBuf::new();
        command.append(cstr!("ping"), 1);
        self.call(Operation::Ping, None, self.inner.backend.command("admin", command, None)).await.map(drop)
    }

    /// The version of the deployment's servers: of the primary (or, during an election, of
    /// another member), or of the router of a sharded cluster.
    ///
    /// The first call asks the server (`buildInfo`); later calls return its answer without a
    /// request, so a client created before an upgrade reports the version it found until it is
    /// created again. A call that fails is not remembered: the next one asks again.
    pub async fn server_version(&self) -> Result<ServerVersion> {
        if let Some(version) = self.inner.server_version.get()
            && !self.is_closed()
        {
            return Ok(*version);
        }
        self.call(Operation::ServerVersion, None, async {
            self.inner.server_version.get_or_try_init(|| self.inner.backend.server_version()).await.copied()
        })
        .await
    }

    /// Runs a database command and returns the server's reply.
    pub async fn command(
        &self,
        database: &str,
        command: RawDocumentBuf,
        session: Option<&Session>,
    ) -> Result<RawDocumentBuf> {
        if command.is_empty() {
            return Err(Error::invalid_argument("a command must not be empty").with_operation("command"));
        }
        self.call(Operation::Command, None, async {
            let mut turn = self.lock(session).await?;
            self.backend.command(database, command, port(&mut turn)).await
        })
        .await
        .inspect(|reply| metrics::read(0, reply.as_bytes().len()))
    }

    /// The names of the databases.
    pub async fn list_database_names(&self) -> Result<Vec<String>> {
        self.call(Operation::ListDatabaseNames, None, self.backend.list_database_names()).await
    }

    /// Drops a database.
    pub async fn drop_database(&self, database: &str) -> Result<()> {
        self.call(Operation::DropDatabase, None, self.backend.drop_database(database)).await
    }

    /// The names of the collections of a database.
    pub async fn list_collection_names(&self, database: &str) -> Result<Vec<String>> {
        self.call(Operation::ListCollectionNames, None, self.backend.list_collection_names(database)).await
    }

    /// Inserts a document and returns its `_id` (a new ObjectId, put first, when it has none).
    pub async fn insert_one(
        &self,
        namespace: &Namespace,
        document: RawDocumentBuf,
        session: Option<&Session>,
    ) -> Result<RawBson> {
        let (document, id) = with_id(document)
            .and_then(|(document, id)| validate::document_size(&document, "insert").map(|()| (document, id)))
            .map_err(|error| error.with_operation("insert_one"))?;
        metrics::sent(document.as_bytes().len());
        let (backend, target) = (Arc::clone(&self.backend), namespace.clone());
        self.write(self.single(Operation::InsertOne, namespace), namespace, session, move |session| {
            Box::pin(async move { backend.insert_one(&target, document, session).await })
        })
        .await?;
        metrics::written(1);
        Ok(id)
    }

    /// Inserts documents and returns their `_id`s, in order. A refused document fails the call
    /// with an [`ErrorKind::BulkWrite`] that lists the refused documents and the inserted ones.
    pub async fn insert_many(
        &self,
        namespace: &Namespace,
        documents: Vec<RawDocumentBuf>,
        ordered: bool,
        session: Option<&Session>,
    ) -> Result<Vec<RawBson>> {
        if documents.is_empty() {
            return Err(
                Error::invalid_argument("insert_many needs at least one document").with_operation("insert_many")
            );
        }
        let count = documents.len();
        let (documents, ids): (Vec<_>, Vec<_>) = documents
            .into_iter()
            .map(with_id)
            .collect::<Result<Vec<_>>>()
            .and_then(|stored| {
                stored.iter().try_for_each(|(document, _)| validate::document_size(document, "insert"))?;
                Ok(stored)
            })
            .map_err(|error| error.with_operation("insert_many"))?
            .into_iter()
            .unzip();
        metrics::sent(documents.iter().map(|document| document.as_bytes().len()).sum());
        // Large inserts go in several commands ([`bulk::grouped`]), which are not retries: bsonic
        // sends them itself, so that a caller that stops waiting stops those not sent yet.
        let commands = insert_commands(documents.iter().map(|document| document.as_bytes().len()));
        let report =
            self.report(Operation::InsertMany, Target::Collection(namespace.clone()), commands, count, ordered);
        let backend = Arc::clone(&self.backend);
        let inserting = if commands == 1 {
            let writing = Writing { report, commands: None, outcome: Cancelled::inserted };
            let target = namespace.clone();
            self.write(writing, namespace, session, move |session| {
                Box::pin(async move { backend.insert_many(&target, documents, ordered, session).await })
            })
            .await
        } else {
            self.insert_in_commands(report, namespace, documents, session).await
        };
        match inserting {
            Ok(()) => {
                metrics::written(count as u64);
                Ok(ids)
            }
            Err(mut error) => {
                if let ErrorKind::BulkWrite { write_errors, inserted, .. } = &mut error.kind {
                    *inserted = inserted_positions(count, ordered, write_errors);
                    metrics::written(inserted.len() as u64);
                }
                Err(error)
            }
        }
    }

    /// [`Client::insert_many`] of documents that go in several commands, sent as the requests
    /// of a bulk write ([`bulk::write_each`]) whose commands bsonic tracks: the outcome of one
    /// `insert_many` command, with the refused documents of every command.
    async fn insert_in_commands(
        &self,
        report: Cancelled,
        namespace: &Namespace,
        documents: Vec<RawDocumentBuf>,
        session: Option<&Session>,
    ) -> Result<()> {
        let in_transaction = session.is_some_and(Session::in_transaction);
        let (expected, ordered) = (report.commands, report.ordered);
        let commands = Arc::new(bulk::Commands::default());
        let writing = Writing { report, commands: Some(Arc::clone(&commands)), outcome: Cancelled::bulk };
        let writes: Vec<Write> =
            documents.into_iter().map(|document| Write::new(namespace.clone(), WriteModel::Insert(document))).collect();
        let backend = Arc::clone(&self.backend);
        let (result, sends) = self
            .run_write(writing, Some(namespace), session, move |session| {
                Box::pin(async move { bulk::write_each(&*backend, writes, ordered, session, &commands).await })
            })
            .await;
        let unknown = |error: Error| {
            if outcome_unknown(&error, sends, expected, in_transaction) { Error::outcome_unknown(error) } else { error }
        };
        let output = result.map_err(unknown)?;
        if let Some(error) = output.error {
            // A command without an answer: whether its documents were inserted is unknown.
            return Err(unknown(error));
        }
        let mut write_errors = Vec::new();
        for outcome in output.outcomes {
            if let WriteOutcome::Failed(error) = outcome
                && error.kind != ErrorKind::WriteConcern
            {
                write_errors.push(error);
            }
        }
        if write_errors.is_empty() && output.write_concern_error.is_none() {
            return Ok(());
        }
        Err(Error::inserts_refused(write_errors, output.write_concern_error))
    }

    /// Runs writes on any collections, each with an outcome of its own, in order when `ordered`
    /// (stopping at the first that fails; otherwise MongoDB may apply them in any order). On
    /// MongoDB 8.0 and later it is one `bulkWrite` command, which the driver splits at the
    /// server's limits; before, the inserts into each collection go as one `insert_many`, and
    /// every other write as a request of its own, so that each still gets its own answer
    /// ([`bulk::write_each`]). Inserts alone go as `insert_many`s on every version, which
    /// answer each document too, for a quarter of the client's CPU. Documents to insert without
    /// an `_id` get one.
    ///
    /// # Errors
    ///
    /// An invalid write (an update without operators, a replacement with them) before anything is
    /// sent, and a failure that left every write unsent: an error means that no write was
    /// applied. A refused write is its outcome ([`WriteOutcome::Failed`]), and a failure after
    /// writes were sent (the client's timeout included) is [`BulkWriteOutput::error`], with the
    /// writes it left without an answer [`WriteOutcome::Unknown`].
    pub async fn bulk_write(
        &self,
        writes: Vec<Write>,
        ordered: bool,
        session: Option<&Session>,
    ) -> Result<BulkWriteOutput> {
        const OPERATION: &str = "bulk_write";
        if writes.is_empty() {
            return Err(Error::invalid_argument("a bulk write needs at least one write").with_operation(OPERATION));
        }
        let writes = writes
            .into_iter()
            .map(|Write { namespace, model }| {
                let model = match model {
                    WriteModel::Insert(document) => WriteModel::Insert(with_id(document)?.0),
                    WriteModel::Update(request) => {
                        match &request.update {
                            Update::Document(update) => validate::update(update),
                            Update::Pipeline(stages) => validate::pipeline(stages.iter().map(AsRef::as_ref)),
                        }?;
                        WriteModel::Update(request)
                    }
                    WriteModel::Replace(request) => {
                        validate::replacement(&request.replacement)?;
                        WriteModel::Replace(request)
                    }
                    model @ WriteModel::Delete(_) => model,
                };
                Ok(Write { namespace, model })
            })
            .collect::<Result<Vec<_>>>()
            .map_err(|error| error.with_operation(OPERATION))?;
        // A document over the server's limit is refused before anything is sent, as a failed
        // write of its own: sent, it would make the server refuse the whole request it goes in,
        // and leave the outcome of its other writes unknown.
        let refused: Vec<Option<Error>> = writes.iter().map(|write| too_large(&write.model)).collect();
        if refused.iter().all(Option::is_none) {
            return self.send_bulk(writes, ordered, session).await;
        }
        let count = writes.len();
        // What goes: every other write, or (ordered) those before the first refused one.
        let first = refused.iter().position(Option::is_some).unwrap_or(count);
        let (mut positions, mut sending) = (Vec::new(), Vec::new());
        for (position, (write, refusal)) in writes.into_iter().zip(&refused).enumerate() {
            if refusal.is_none() && (!ordered || position < first) {
                positions.push(position);
                sending.push(write);
            }
        }
        let mut output = if sending.is_empty() {
            BulkWriteOutput { outcomes: Vec::new(), write_concern_error: None, error: None }
        } else {
            self.send_bulk(sending, ordered, session).await?
        };
        // An ordered bulk write reaches the refused write only when every write before it applied.
        let reached = !ordered
            || output.outcomes.iter().all(|outcome| {
                !matches!(outcome, WriteOutcome::Failed(_) | WriteOutcome::NotSent | WriteOutcome::Unknown)
            });
        let mut outcomes = vec![WriteOutcome::NotSent; count];
        for (sent, mut outcome) in positions.iter().zip(output.outcomes) {
            if let WriteOutcome::Failed(error) = &mut outcome
                && let ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } = &mut error.kind
            {
                *index = index.map(|index| positions.get(index).copied().unwrap_or(index));
            }
            outcomes[*sent] = outcome;
        }
        for (position, refusal) in refused.into_iter().enumerate() {
            if let Some(error) = refusal
                && reached
                && (!ordered || position == first)
            {
                outcomes[position] = WriteOutcome::Failed(error.with_operation(OPERATION));
            }
        }
        output.outcomes = outcomes;
        Ok(output)
    }

    /// [`Self::bulk_write`] of writes that were checked: sends them.
    async fn send_bulk(&self, writes: Vec<Write>, ordered: bool, session: Option<&Session>) -> Result<BulkWriteOutput> {
        const OPERATION: &str = "bulk_write";
        let count = writes.len();
        // Inserts alone go as `insert_many`s on every version: the same outcomes, for a quarter
        // of the CPU that the driver spends on a `bulkWrite` command and its verbose results.
        let only_inserts = writes.iter().all(|write| matches!(write.model, WriteModel::Insert(_)));
        let native = !only_inserts && self.server_version().await? >= ServerVersion::new(8, 0, 0);
        metrics::sent(writes.iter().map(|write| write_size(&write.model)).sum());
        let report = self.report(
            Operation::BulkWrite,
            Target::of(&writes),
            bulk_commands(&writes, native, ordered),
            count,
            ordered,
        );
        let commands = Arc::new(bulk::Commands::default());
        let writing = Writing { report, commands: Some(Arc::clone(&commands)), outcome: Cancelled::bulk };
        let backend = Arc::clone(&self.backend);
        let (answered, sends) = self
            .run_write(writing, None, session, move |session| {
                Box::pin(async move {
                    if native {
                        bulk::write_native(&*backend, writes, ordered, session, &commands).await
                    } else {
                        bulk::write_each(&*backend, writes, ordered, session, &commands).await
                    }
                })
            })
            .await;
        // The backends fail only when no write was sent. The client's timeout may cut the call
        // short after its requests were sent: whether those writes were applied is unknown.
        let mut output = match answered {
            Ok(output) => output,
            Err(error) if error.kind == ErrorKind::Timeout && sends > 0 => BulkWriteOutput {
                outcomes: vec![WriteOutcome::Unknown; count],
                write_concern_error: None,
                error: Some(error),
            },
            Err(error) => return Err(error),
        };
        for outcome in &mut output.outcomes {
            match outcome {
                WriteOutcome::Inserted => metrics::written(1),
                WriteOutcome::Updated(updated) => wrote(updated),
                WriteOutcome::Deleted(deleted) => metrics::written(*deleted),
                WriteOutcome::Failed(error) => {
                    error.operation.get_or_insert(OPERATION);
                }
                WriteOutcome::NotSent | WriteOutcome::Unknown => {}
            }
        }
        for error in output.write_concern_error.iter_mut().chain(output.error.iter_mut()) {
            error.operation.get_or_insert(OPERATION);
        }
        Ok(output)
    }

    /// Finds documents: the first batch, and the cursor when the server has more. A cursor of a
    /// session reads its batches in that session: pass it to [`Self::get_more`] too.
    pub async fn find(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&Session>,
    ) -> Result<CursorPage> {
        self.call(Operation::Find, Some(namespace), async {
            let (mut turn, snapshot) = self.lock_for_read(session).await?;
            snapshot.as_ref().unwrap_or(&self.backend).find(namespace, request, port(&mut turn)).await
        })
        .await
        .inspect(|page| read_batch(&page.batch))
    }

    /// Finds the first matching document.
    pub async fn find_one(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&Session>,
    ) -> Result<Option<RawDocumentBuf>> {
        self.call(Operation::FindOne, Some(namespace), async {
            let (mut turn, snapshot) = self.lock_for_read(session).await?;
            snapshot.as_ref().unwrap_or(&self.backend).find_one(namespace, request, port(&mut turn)).await
        })
        .await
        .inspect(|document| read_document(document.as_ref()))
    }

    /// The next batch of a cursor, or `None` when there are no more. `session` is the session the
    /// cursor was opened in, if any.
    pub async fn get_more(&self, cursor: &mut dyn CursorPort, session: Option<&Session>) -> Result<Option<Batch>> {
        self.call(Operation::GetMore, None, async {
            let mut turn = self.lock(session).await?;
            cursor.next_batch(port(&mut turn)).await
        })
        .await
        .inspect(|batch| {
            if let Some(batch) = batch {
                read_batch(batch);
            }
        })
    }

    /// Updates the first (or, with `request.many`, every) matching document.
    pub async fn update(
        &self,
        namespace: &Namespace,
        request: UpdateRequest,
        session: Option<&Session>,
    ) -> Result<UpdateOutput> {
        let operation = if request.many { Operation::UpdateMany } else { Operation::UpdateOne };
        match &request.update {
            Update::Document(update) => validate::update(update),
            Update::Pipeline(stages) => validate::pipeline(stages.iter().map(AsRef::as_ref)),
        }
        .and_then(|()| validate::update_size(update_size(&request.update)))
        .map_err(|error| error.with_operation(operation.as_str()))?;
        metrics::sent(update_size(&request.update));
        let (backend, target) = (Arc::clone(&self.backend), namespace.clone());
        self.write(self.single(operation, namespace), namespace, session, move |session| {
            Box::pin(async move { backend.update(&target, request, session).await })
        })
        .await
        .inspect(wrote)
    }

    /// Replaces the first matching document.
    pub async fn replace_one(
        &self,
        namespace: &Namespace,
        request: ReplaceRequest,
        session: Option<&Session>,
    ) -> Result<UpdateOutput> {
        validate::replacement(&request.replacement)
            .and_then(|()| validate::document_size(&request.replacement, "replacement"))
            .map_err(|error| error.with_operation("replace_one"))?;
        metrics::sent(request.replacement.as_bytes().len());
        let (backend, target) = (Arc::clone(&self.backend), namespace.clone());
        self.write(self.single(Operation::ReplaceOne, namespace), namespace, session, move |session| {
            Box::pin(async move { backend.replace_one(&target, request, session).await })
        })
        .await
        .inspect(wrote)
    }

    /// Changes one document atomically and returns it, before or after the change as the request
    /// asks (`None`: nothing matched, and nothing was inserted).
    pub async fn find_and_modify(
        &self,
        namespace: &Namespace,
        request: FindAndModifyRequest,
        session: Option<&Session>,
    ) -> Result<Option<RawDocumentBuf>> {
        let operation = match &request.modification {
            Modification::Update { .. } => Operation::FindOneAndUpdate,
            Modification::Replace(_) => Operation::FindOneAndReplace,
            Modification::Delete => Operation::FindOneAndDelete,
        };
        match &request.modification {
            Modification::Update { update: Update::Document(update), .. } => {
                validate::update(update).and_then(|()| validate::update_size(update.as_bytes().len()))
            }
            Modification::Update { update: update @ Update::Pipeline(stages), .. } => {
                validate::pipeline(stages.iter().map(AsRef::as_ref))
                    .and_then(|()| validate::update_size(update_size(update)))
            }
            Modification::Replace(replacement) => {
                validate::replacement(replacement).and_then(|()| validate::document_size(replacement, "replacement"))
            }
            Modification::Delete => Ok(()),
        }
        .map_err(|error| error.with_operation(operation.as_str()))?;
        metrics::sent(match &request.modification {
            Modification::Update { update, .. } => update_size(update),
            Modification::Replace(replacement) => replacement.as_bytes().len(),
            Modification::Delete => 0,
        });
        let (backend, target) = (Arc::clone(&self.inner.backend), namespace.clone());
        self.write(self.single(operation, namespace), namespace, session, move |session| {
            Box::pin(async move { backend.find_and_modify(&target, request, session).await })
        })
        .await
        .inspect(|document| {
            // The document it returns is the one it changed (or, returned after the change, the
            // one an upsert inserted).
            if document.is_some() {
                read_document(document.as_ref());
                metrics::written(1);
            }
        })
    }

    /// Deletes the first (or, with `request.many`, every) matching document and returns how many
    /// were deleted.
    pub async fn delete(
        &self,
        namespace: &Namespace,
        request: DeleteRequest,
        session: Option<&Session>,
    ) -> Result<u64> {
        let operation = if request.many { Operation::DeleteMany } else { Operation::DeleteOne };
        let (backend, target) = (Arc::clone(&self.backend), namespace.clone());
        self.write(self.single(operation, namespace), namespace, session, move |session| {
            Box::pin(async move { backend.delete(&target, request, session).await })
        })
        .await
        .inspect(|deleted| metrics::written(*deleted))
    }

    /// Counts the matching documents (`request.limit` 0 is no limit).
    pub async fn count_documents(
        &self,
        namespace: &Namespace,
        mut request: CountRequest,
        session: Option<&Session>,
    ) -> Result<u64> {
        // The driver sends a limit as a `$limit` stage, which refuses 0.
        if request.limit == Some(0) {
            request.limit = None;
        }
        self.call(Operation::CountDocuments, Some(namespace), async {
            let (mut turn, snapshot) = self.lock_for_read(session).await?;
            snapshot.as_ref().unwrap_or(&self.backend).count_documents(namespace, request, port(&mut turn)).await
        })
        .await
    }

    /// The distinct values of a field among the matching documents (MongoDB's `distinct`), in the
    /// order the server returns them: an array's elements count one by one, and a document without
    /// the field adds nothing.
    pub async fn distinct(
        &self,
        namespace: &Namespace,
        request: DistinctRequest,
        session: Option<&Session>,
    ) -> Result<RawArrayBuf> {
        self.call(Operation::Distinct, Some(namespace), async {
            let (mut turn, snapshot) = self.lock_for_read(session).await?;
            snapshot.as_ref().unwrap_or(&self.backend).distinct(namespace, request, port(&mut turn)).await
        })
        .await
        .inspect(|values| {
            if metrics::observed() {
                // Each value counts as one returned, and the array's bytes (less its framing) as read.
                let count = values.into_iter().count() as u64;
                metrics::read(count, values.as_bytes().len().saturating_sub(5));
            }
        })
    }

    /// Runs an aggregation pipeline: the first batch, and the cursor when the server has more. A
    /// cursor of a session reads its batches in that session: pass it to [`Self::get_more`] too.
    pub async fn aggregate(
        &self,
        namespace: &Namespace,
        request: AggregateRequest,
        session: Option<&Session>,
    ) -> Result<CursorPage> {
        validate::pipeline(request.pipeline.iter().map(AsRef::as_ref))
            .map_err(|error| error.with_operation("aggregate"))?;
        self.call(Operation::Aggregate, Some(namespace), async {
            let (mut turn, snapshot) = self.lock_for_read(session).await?;
            snapshot.as_ref().unwrap_or(&self.backend).aggregate(namespace, request, port(&mut turn)).await
        })
        .await
        .inspect(|page| read_batch(&page.batch))
    }

    /// Creates indexes and returns their names.
    pub async fn create_indexes(&self, namespace: &Namespace, indexes: Vec<IndexSpec>) -> Result<Vec<String>> {
        if indexes.is_empty() {
            return Err(
                Error::invalid_argument("create_indexes needs at least one index").with_operation("create_indexes")
            );
        }
        if let Some(position) = indexes.iter().position(|index| index.keys.is_empty()) {
            return Err(Error::invalid_argument(format!(
                "index {position} has no keys: give a key pattern such as {{\"email\": 1}}"
            ))
            .with_operation("create_indexes"));
        }
        self.call(Operation::CreateIndexes, Some(namespace), self.backend.create_indexes(namespace, indexes)).await
    }

    /// The indexes of a collection (none when it does not exist).
    pub async fn list_indexes(&self, namespace: &Namespace) -> Result<CursorPage> {
        self.call(Operation::ListIndexes, Some(namespace), self.backend.list_indexes(namespace))
            .await
            .inspect(|page| read_batch(&page.batch))
    }

    /// Drops an index by name.
    pub async fn drop_index(&self, namespace: &Namespace, name: &str) -> Result<()> {
        if name == "*" {
            return Err(Error::invalid_argument("drop_index takes the name of one index, not \"*\"")
                .with_operation("drop_index"));
        }
        self.call(Operation::DropIndex, Some(namespace), self.backend.drop_index(namespace, name)).await
    }

    /// Drops a collection with its indexes (no error when it does not exist).
    pub async fn drop_collection(&self, namespace: &Namespace) -> Result<()> {
        self.call(Operation::Drop, Some(namespace), self.backend.drop_collection(namespace)).await
    }

    /// Opens a change stream on a collection, a database or the deployment: the events after
    /// now, or after `request.start`. Its first batch is read with [`Client::next_changes`].
    /// Change streams need a replica set or a sharded cluster.
    pub async fn watch(&self, target: WatchTarget, request: WatchRequest) -> Result<Box<dyn ChangeStreamPort>> {
        validate::pipeline(request.pipeline.iter().map(AsRef::as_ref))
            .map_err(|error| error.with_operation("watch"))?;
        if request.batch_size == Some(0) {
            return Err(Error::invalid_argument("batch_size must be at least 1").with_operation("watch"));
        }
        let namespace = match &target {
            WatchTarget::Collection(namespace) => Some(namespace.clone()),
            _ => None,
        };
        self.call(Operation::Watch, namespace.as_ref(), self.backend.watch(target, request)).await
    }

    /// The next batch of a change stream (possibly empty: nothing changed within the server's
    /// wait), or `None` once it has ended. Emits [`EventKind::ChangeStreamResumed`] for each
    /// error the stream resumed after.
    ///
    /// `max_await_time` is the stream's (`WatchRequest::max_await_time`; `None`: the server's
    /// default, 1 s): the client's `timeout` limits the time a batch takes beyond that wait.
    pub async fn next_changes(
        &self,
        stream: &mut dyn ChangeStreamPort,
        max_await_time: Option<Duration>,
    ) -> Result<Option<ChangeBatch>> {
        let wait = max_await_time.unwrap_or(DEFAULT_MAX_AWAIT_TIME);
        let expected = Expected { wait, ..Expected::default() };
        let batch = self.call_as(Operation::WatchGetMore, None, expected, stream.next_batch()).await?;
        if let Some(batch) = &batch {
            read_batch(&batch.batch);
        }
        for error in batch.iter().flat_map(|batch| &batch.resumed_after) {
            self.inner.events.emit(EventKind::ChangeStreamResumed, || {
                let mut event = Event::new(
                    EventKind::ChangeStreamResumed,
                    format!("change stream resumed after {}", error.code_name.as_deref().unwrap_or(error.kind.name())),
                )
                .field("error", error.kind.name());
                if let Some(code) = error.code {
                    event = event.field("code", code);
                }
                if let Some(code_name) = &error.code_name {
                    event = event.field("code_name", code_name);
                }
                event
            });
        }
        Ok(batch)
    }
}

/// `event` with the database and the collection of `namespace`, when there is one.
fn with_namespace(event: Event, namespace: Option<&Namespace>) -> Event {
    match namespace {
        Some(namespace) => event.field("database", &namespace.database).field("collection", &namespace.collection),
        None => event,
    }
}

/// The documents of a batch and its size, for an observed call.
fn read_batch(batch: &Batch) {
    if metrics::observed()
        && let Ok(documents) = batch.documents()
    {
        // The documents' own sizes, not the array's (its keys and framing are no data).
        let (mut count, mut size) = (0_u64, 0_usize);
        for document in documents.into_iter().flatten() {
            count += 1;
            if let Some(document) = document.as_document() {
                size += document.as_bytes().len();
            }
        }
        metrics::read(count, size);
    }
}

/// The document a call returned, for an observed call.
fn read_document(document: Option<&RawDocumentBuf>) {
    if let Some(document) = document {
        metrics::read(1, document.as_bytes().len());
    }
}

/// The bytes a write of a bulk write sends to be written: its document, replacement or update.
/// The refusal of a write whose document is larger than a server stores (an insert, a
/// replacement, or an update whose operators or pipeline alone are), before it is sent.
fn too_large(model: &WriteModel) -> Option<Error> {
    match model {
        WriteModel::Insert(document) => validate::document_size(document, "insert").err(),
        WriteModel::Replace(request) => validate::document_size(&request.replacement, "replacement").err(),
        WriteModel::Update(request) => validate::update_size(update_size(&request.update)).err(),
        WriteModel::Delete(_) => None,
    }
}

fn write_size(model: &WriteModel) -> usize {
    match model {
        WriteModel::Insert(document) => document.as_bytes().len(),
        WriteModel::Update(request) => update_size(&request.update),
        WriteModel::Replace(request) => request.replacement.as_bytes().len(),
        WriteModel::Delete(_) => 0,
    }
}

/// The commands a bulk write sends without a retry: the `bulkWrite` commands bsonic splits it
/// into (`native`, [`bulk::native_chunks`]), or the requests of [`bulk::write_each`]
/// ([`bulk::grouped`]): an `insert` command for the inserts into each collection, as many as their
/// number and size take, and a command for each other write. An ordered bulk write that stops
/// early sends fewer.
fn bulk_commands(writes: &[Write], native: bool, ordered: bool) -> u32 {
    let commands = if native { bulk::native_chunks(writes).len() } else { bulk::grouped(writes, ordered).len() };
    u32::try_from(commands).unwrap_or(u32::MAX)
}

/// The size of an update (a document of operators, or a pipeline), for an observed call.
fn update_size(update: &Update) -> usize {
    match update {
        Update::Document(update) => update.as_bytes().len(),
        Update::Pipeline(stages) => stages.iter().map(|stage| stage.as_bytes().len()).sum(),
    }
}

/// The documents an update or a replacement changed or inserted, for an observed call.
fn wrote(output: &UpdateOutput) {
    metrics::written(output.modified_count + u64::from(output.upserted_id.is_some()));
}

fn other_client() -> Error {
    Error::invalid_argument("the session was started by another client: use it with the client that started it")
}

/// `document` with an `_id` (a new ObjectId put first when it has none), and the `_id`.
fn with_id(document: RawDocumentBuf) -> Result<(RawDocumentBuf, RawBson)> {
    if let Some(id) = validate::document_id(&document)? {
        let id = RawBson::from(id);
        return Ok((document, id));
    }
    let id = RawBson::ObjectId(bson::oid::ObjectId::from_bytes(oid::generate()));
    Ok((prepend_id(&document, &id)?, id))
}

fn prepend_id(document: &RawDocument, id: &RawBson) -> Result<RawDocumentBuf> {
    let mut with_id = RawDocumentBuf::new();
    with_id.append(cstr!("_id"), id.clone());
    for element in document.iter() {
        let (key, value) =
            element.map_err(|error| Error::invalid_argument(format!("invalid BSON document: {error}")))?;
        with_id.append(key, value);
    }
    Ok(with_id)
}

/// The positions of the documents an `insert_many` of `count` documents inserted, given the
/// refused ones: before the first refused one when `ordered`, all others otherwise.
fn inserted_positions(count: usize, ordered: bool, write_errors: &[Error]) -> Vec<usize> {
    let refused: Vec<usize> = write_errors
        .iter()
        .filter_map(|error| match error.kind {
            ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => index,
            _ => None,
        })
        .collect();
    match (ordered, refused.iter().min()) {
        (true, Some(first)) => (0..*first).collect(),
        _ => (0..count).filter(|position| !refused.contains(position)).collect(),
    }
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    #[test]
    fn documents_without_an_id_get_one_first() {
        let (document, id) = with_id(rawdoc! { "name": "Ada" }).unwrap();
        assert!(matches!(id, RawBson::ObjectId(_)));
        let keys: Vec<&str> = document.iter().map(|element| element.unwrap().0.as_str()).collect();
        assert_eq!(keys, ["_id", "name"]);
        assert_eq!(RawBson::from(document.get("_id").unwrap().unwrap()), id);

        let (document, id) = with_id(rawdoc! { "name": "Ada", "_id": 7 }).unwrap();
        assert_eq!(id, RawBson::Int32(7));
        assert_eq!(document, rawdoc! { "name": "Ada", "_id": 7 });
    }

    #[test]
    fn inserted_positions_follow_the_order() {
        let refused = |index| Error::new(ErrorKind::Write { index: Some(index) }, "refused");
        assert_eq!(inserted_positions(5, true, &[refused(2)]), [0, 1]);
        assert_eq!(inserted_positions(5, false, &[refused(2), refused(4)]), [0, 1, 3]);
        assert_eq!(inserted_positions(3, true, &[]), [0, 1, 2]);
    }

    #[test]
    fn large_inserts_are_counted_in_the_commands_the_driver_splits_them_into() {
        assert_eq!(insert_commands([]), 1);
        assert_eq!(insert_commands([40; 3]), 1);
        // At most 100,000 documents a command.
        assert_eq!(insert_commands(std::iter::repeat_n(40, bulk::MAX_COMMAND_WRITES)), 1);
        assert_eq!(insert_commands(std::iter::repeat_n(40, bulk::MAX_COMMAND_WRITES + 1)), 2);
        assert_eq!(insert_commands(std::iter::repeat_n(40, 2 * bulk::MAX_COMMAND_WRITES + 1)), 3);
        // At most about 48 MB of documents a command, filled in order.
        let large = 16 * 1024 * 1024 - 100;
        assert_eq!(insert_commands([large; 2]), 1);
        assert_eq!(insert_commands([large; 3]), 2);
        assert_eq!(insert_commands([large, large, 40, large]), 2);
        assert_eq!(insert_commands([large, large, large, 40, large]), 2);
        assert_eq!(insert_commands([bulk::MAX_INSERT_BYTES, 1, bulk::MAX_INSERT_BYTES - 1]), 2);
        assert_eq!(insert_commands([bulk::MAX_INSERT_BYTES, 1, bulk::MAX_INSERT_BYTES]), 3);
    }

    #[test]
    fn bulk_writes_are_counted_in_the_commands_they_send() {
        let insert =
            |collection| Write::new(Namespace::new("db", collection), WriteModel::Insert(rawdoc! { "_id": 1 }));
        let delete = |collection| {
            let request = DeleteRequest { filter: rawdoc! { "_id": 1 }, many: false, options: Default::default() };
            Write::new(Namespace::new("db", collection), WriteModel::Delete(request))
        };
        let writes = [insert("a"), delete("a"), insert("b"), insert("a"), delete("b")];
        // One `bulkWrite` command.
        assert_eq!(bulk_commands(&writes, true, false), 1);
        assert_eq!(bulk_commands(&writes, true, true), 1);
        // An `insert` for each collection, and a command for each other write.
        assert_eq!(bulk_commands(&writes, false, false), 4);
        // In order, only consecutive inserts into one collection go together.
        assert_eq!(bulk_commands(&writes, false, true), 5);

        // Commands are split as the driver splits them.
        let mut many = vec![insert("a"); bulk::MAX_COMMAND_WRITES + 1];
        assert_eq!(bulk_commands(&many, true, false), 2);
        assert_eq!(bulk_commands(&many, false, true), 2);
        many.push(delete("a"));
        many.push(insert("b"));
        assert_eq!(bulk_commands(&many, true, false), 2);
        assert_eq!(bulk_commands(&many, false, false), 4);
    }

    #[test]
    fn the_size_of_a_write_is_what_it_sends_to_be_written() {
        let document = rawdoc! { "_id": 1, "name": "Ada" };
        let size = document.as_bytes().len();
        let insert = WriteModel::Insert(document.clone());
        assert_eq!(write_size(&insert), size);
        let replace = WriteModel::Replace(ReplaceRequest {
            filter: rawdoc! { "_id": 1 },
            replacement: document.clone(),
            upsert: false,
            options: Default::default(),
        });
        assert_eq!(write_size(&replace), size);
        let set = rawdoc! { "$set": { "name": "Ada" } };
        let update = |update| {
            WriteModel::Update(UpdateRequest {
                filter: rawdoc! { "_id": 1 },
                update,
                many: false,
                upsert: false,
                array_filters: None,
                options: Default::default(),
            })
        };
        assert_eq!(write_size(&update(Update::Document(set.clone()))), set.as_bytes().len());
        assert_eq!(write_size(&update(Update::Pipeline(vec![set.clone(), set.clone()]))), 2 * set.as_bytes().len());
        let delete = WriteModel::Delete(DeleteRequest { filter: document, many: false, options: Default::default() });
        assert_eq!(write_size(&delete), 0);
    }

    /// A backend whose shutdown takes `takes`, or never ends (`None`), as the driver's sometimes
    /// does; it is a MongoDB 7.0 server whose updates never get an answer, and it is asked nothing
    /// else.
    #[derive(Debug, Default)]
    struct SlowToStop {
        takes: Option<Duration>,
        stopped: AtomicBool,
    }

    #[async_trait::async_trait]
    impl Backend for SlowToStop {
        fn name(&self) -> &'static str {
            "slow-to-stop"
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
            _: &Namespace,
            _: Vec<RawDocumentBuf>,
            _: bool,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<()> {
            unreachable!()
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
            _: &Namespace,
            _: UpdateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            metrics::sending();
            std::future::pending().await
        }

        async fn replace_one(
            &self,
            _: &Namespace,
            _: ReplaceRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            unreachable!()
        }

        async fn delete(&self, _: &Namespace, _: DeleteRequest, _: Option<&mut dyn SessionPort>) -> Result<u64> {
            unreachable!()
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

        async fn shutdown(&self) {
            match self.takes {
                Some(takes) => tokio::time::sleep(takes).await,
                None => std::future::pending::<()>().await,
            }
            self.stopped.store(true, Ordering::Release);
        }
    }

    fn client_of(backend: &Arc<SlowToStop>) -> Client {
        let events = Arc::new(EventBus::new(16));
        events.set_enabled(EventKind::ALL);
        Client::with_backend(&ClientConfig::default(), Arc::clone(backend) as _, events)
    }

    #[tokio::test(start_paused = true)]
    async fn a_backend_that_does_not_stop_in_time_is_reported() {
        let client = client_of(&Arc::new(SlowToStop::default()));
        client.shutdown().await;
        let events = client.events().drain(10);
        assert_eq!(events.len(), 1, "{events:?}");
        let event = &events[0];
        assert_eq!(event.kind, EventKind::ClientCloseTimedOut);
        assert_eq!(event.kind.default_level(), crate::events::Level::Warning);
        assert!(event.message.contains("did not stop within 5 s of close()"), "{}", event.message);
        assert_eq!(event.fields, [("backend", "slow-to-stop".to_owned()), ("wait", "5".to_owned())]);

        // Closing again reports nothing.
        client.shutdown().await;
        assert!(client.events().drain(10).is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn a_backend_that_stops_in_time_or_an_unwanted_report_emits_nothing() {
        let backend = Arc::new(SlowToStop { takes: Some(SHUTDOWN_WAIT / 2), ..SlowToStop::default() });
        let client = client_of(&backend);
        client.shutdown().await;
        assert!(backend.stopped.load(Ordering::Acquire));
        assert!(client.events().drain(10).is_empty());

        let client = client_of(&Arc::new(SlowToStop::default()));
        client.events().set_enabled(&[EventKind::OperationSlow]);
        client.shutdown().await;
        assert!(client.events().drain(10).is_empty(), "the kind was not enabled");
    }

    #[tokio::test(start_paused = true)]
    async fn closing_waits_for_a_backend_that_never_stops_only_so_long() {
        let client = client_of(&Arc::new(SlowToStop::default()));
        let started = tokio::time::Instant::now();
        let closed = tokio::time::timeout(SHUTDOWN_WAIT * 2, client.shutdown()).await;
        assert!(closed.is_ok(), "shutdown() waited for a backend that never stops");
        assert_eq!(started.elapsed(), SHUTDOWN_WAIT);
        assert!(client.is_closed());
        let error = client.ping().await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::Shutdown);

        // Closing again returns at once.
        client.shutdown().await;
        assert_eq!(started.elapsed(), SHUTDOWN_WAIT);
    }

    #[tokio::test(start_paused = true)]
    async fn a_bulk_write_cut_short_by_the_timeout_leaves_its_writes_unknown() {
        let config = ClientConfig { timeout: Some(1.0), ..ClientConfig::default() };
        let events = Arc::new(EventBus::new(16));
        let client = Client::with_backend(&config, Arc::new(SlowToStop::default()) as _, events);
        let update = |id: i32| {
            Write::new(
                Namespace::new("db", "c"),
                WriteModel::Update(UpdateRequest {
                    filter: rawdoc! { "_id": id },
                    update: Update::Document(rawdoc! { "$set": { "x": 1 } }),
                    many: false,
                    upsert: false,
                    array_filters: None,
                    options: Default::default(),
                }),
            )
        };
        let output = client.bulk_write(vec![update(1), update(2)], false, None).await.unwrap();
        assert_eq!(output.outcomes, [WriteOutcome::Unknown, WriteOutcome::Unknown]);
        let error = output.error.unwrap();
        assert_eq!(error.kind, ErrorKind::Timeout);
        assert_eq!(error.operation, Some("bulk_write"));

        // A closed client sends nothing: that is an error.
        client.shutdown().await;
        let error = client.bulk_write(vec![update(1)], false, None).await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::Shutdown);
    }

    #[tokio::test(start_paused = true)]
    async fn a_backend_slower_to_stop_than_the_wait_goes_on_stopping() {
        let backend = Arc::new(SlowToStop { takes: Some(SHUTDOWN_WAIT * 2), ..SlowToStop::default() });
        let client = client_of(&backend);
        let started = tokio::time::Instant::now();
        client.shutdown().await;
        assert_eq!(started.elapsed(), SHUTDOWN_WAIT);
        assert!(!backend.stopped.load(Ordering::Acquire));

        tokio::time::sleep(SHUTDOWN_WAIT * 2).await;
        assert!(backend.stopped.load(Ordering::Acquire), "the backend's shutdown was cut short");
    }

    /// What a write of [`Scripted`] does: check out `sends` connections, take `takes`, then
    /// answer `answer`.
    #[derive(Debug)]
    struct Step {
        sends: u32,
        takes: Duration,
        answer: Result<()>,
    }

    impl Step {
        fn sent(answer: Result<()>) -> Self {
            Self { sends: 1, takes: Duration::ZERO, answer }
        }
    }

    /// A backend whose inserts do what their [`Step`]s say (an answer at once by default), and
    /// count those that ended.
    #[derive(Debug, Default)]
    struct Scripted {
        steps: parking_lot::Mutex<std::collections::VecDeque<Step>>,
        ended: std::sync::atomic::AtomicU32,
        /// A standalone server: it takes no retryable writes.
        standalone: bool,
    }

    impl Scripted {
        fn with(steps: impl IntoIterator<Item = Step>) -> Arc<Self> {
            Arc::new(Self { steps: parking_lot::Mutex::new(steps.into_iter().collect()), ..Self::default() })
        }

        fn ended(&self) -> u32 {
            self.ended.load(Ordering::Acquire)
        }
    }

    #[async_trait::async_trait]
    impl Backend for Scripted {
        fn name(&self) -> &'static str {
            "scripted"
        }

        fn retries_writes(&self) -> bool {
            !self.standalone
        }

        async fn server_version(&self) -> Result<ServerVersion> {
            Ok(ServerVersion::new(8, 0, 0))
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
            let step = self.steps.lock().pop_front().unwrap_or(Step::sent(Ok(())));
            for _ in 0..step.sends {
                metrics::sending();
            }
            tokio::time::sleep(step.takes).await;
            self.ended.fetch_add(1, Ordering::AcqRel);
            step.answer
        }

        async fn insert_many(
            &self,
            namespace: &Namespace,
            documents: Vec<RawDocumentBuf>,
            _: bool,
            session: Option<&mut dyn SessionPort>,
        ) -> Result<()> {
            // Each command as an insert of its first document.
            self.insert_one(namespace, documents.into_iter().next().unwrap(), session).await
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
            _: &Namespace,
            _: UpdateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            unreachable!()
        }

        async fn replace_one(
            &self,
            _: &Namespace,
            _: ReplaceRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            unreachable!()
        }

        async fn delete(&self, _: &Namespace, _: DeleteRequest, _: Option<&mut dyn SessionPort>) -> Result<u64> {
            unreachable!()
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

    fn scripted(backend: &Arc<Scripted>, timeout: Option<f64>) -> Client {
        let events = Arc::new(EventBus::new(16));
        events.set_enabled(EventKind::ALL);
        let config = ClientConfig { timeout, ..ClientConfig::default() };
        Client::with_backend(&config, Arc::clone(backend) as _, events)
    }

    async fn insert(client: &Client) -> Result<RawBson> {
        client.insert_one(&Namespace::new("db", "items"), rawdoc! { "_id": 1 }, None).await
    }

    fn network() -> Error {
        Error::new(ErrorKind::Network, "the connection broke")
    }

    fn stepped_down() -> Error {
        Error::server(189, Some("PrimarySteppedDown".to_owned()), "stepped down").with_labels(["RetryableWriteError"])
    }

    #[test]
    fn a_failure_after_a_send_is_an_unknown_outcome_unless_the_server_answered_it() {
        let duplicate = Error::duplicate_key(None, Some("_id_".to_owned()), None, None);
        let concern = Error::new(ErrorKind::WriteConcern, "waiting for replication timed out").with_code(64, None);
        let time_limit = Error::server(50, None, "operation exceeded time limit");
        let timeout = timed_out(Duration::from_secs(1), Duration::ZERO);
        let unreadable = Error::new(ErrorKind::InvalidResponse, "could not read the server's reply");
        let no_answer = [network(), timeout.clone(), Error::shutdown(), Error::new(ErrorKind::ServerSelection, "none")];
        for error in no_answer.into_iter().chain([unreadable]) {
            assert!(outcome_unknown(&error, 1, 1, false), "{error:?}");
            assert!(!outcome_unknown(&error, 0, 1, false), "nothing was sent: {error:?}");
            assert!(!outcome_unknown(&error, 1, 1, true), "a transaction applies its writes as it commits: {error:?}");
        }
        // The server's answers say what happened: refused, or applied without its write concern.
        for error in [duplicate, concern.clone(), stepped_down(), time_limit.clone()] {
            assert!(!outcome_unknown(&error, 1, 1, false), "{error:?}");
        }
        // The answer to a retry says nothing of the attempt before it, unless it is applied.
        assert!(outcome_unknown(&stepped_down(), 2, 1, false));
        assert!(outcome_unknown(&time_limit, 2, 1, false));
        assert!(!outcome_unknown(&concern, 2, 1, false));
        assert!(!outcome_unknown(&stepped_down(), 2, 2, false), "two commands, without a retry");
        assert!(!outcome_unknown(&Error::outcome_unknown(network()), 1, 1, false));
        // Refused before its attempt was sent (by the driver once it has a connection, or by the
        // in-memory deployment): unknown only after an earlier attempt that was.
        let too_large = Error::invalid_argument("insert document must be within 16777216 bytes");
        let unsupported = Error::new(ErrorKind::Unsupported, "$function is not supported");
        for error in [too_large, unsupported] {
            assert!(!outcome_unknown(&error, 1, 1, false), "{error:?}");
        }
        assert!(outcome_unknown(&Error::invalid_argument("too large"), 2, 1, false));
    }

    #[test]
    fn an_unknown_outcome_keeps_its_cause_and_is_not_retryable() {
        let error = Error::outcome_unknown(stepped_down().with_operation("update_one"));
        assert_eq!(error.operation, Some("update_one"));
        assert_eq!((error.code, error.code_name.as_deref()), (Some(189), Some("PrimarySteppedDown")));
        assert!(error.labels.is_empty());
        assert!(!error.is_retryable());
        assert_eq!(error.kind.name(), "outcome_unknown");
        let ErrorKind::OutcomeUnknown { cause } = &error.kind else { unreachable!() };
        assert!(cause.is_retryable());
        assert!(error.to_string().starts_with("update_one: the write was sent and"), "{error}");
        assert!(error.message.contains("may have been applied"), "{}", error.message);
    }

    #[tokio::test(start_paused = true)]
    async fn a_write_whose_answer_was_lost_fails_with_an_unknown_outcome() {
        let backend = Scripted::with([
            Step::sent(Err(network())),
            Step { sends: 0, ..Step::sent(Err(Error::new(ErrorKind::ServerSelection, "no primary"))) },
            Step::sent(Err(stepped_down())),
            Step { sends: 2, ..Step::sent(Err(stepped_down())) },
        ]);
        let client = scripted(&backend, None);
        let error = insert(&client).await.unwrap_err();
        let ErrorKind::OutcomeUnknown { cause } = &error.kind else { panic!("{error:?}") };
        assert_eq!((cause.kind.clone(), cause.operation), (ErrorKind::Network, Some("insert_one")));
        assert_eq!(error.operation, Some("insert_one"));
        // Not sent: the error says so.
        assert_eq!(insert(&client).await.unwrap_err().kind, ErrorKind::ServerSelection);
        // The server's answer to the only attempt: not applied.
        assert_eq!(insert(&client).await.unwrap_err().kind, ErrorKind::Command);
        // The answer to a retry: the first attempt's outcome is unknown.
        assert_eq!(insert(&client).await.unwrap_err().kind.name(), "outcome_unknown");
    }

    #[tokio::test]
    async fn a_standalone_server_answering_the_only_attempt_says_what_happened() {
        // The driver checks a connection out for a retry before it finds that a standalone
        // server takes none: the second checkout sends nothing.
        let steps =
            || [Step { sends: 2, ..Step::sent(Err(stepped_down())) }, Step { sends: 2, ..Step::sent(Err(network())) }];
        let standalone = Arc::new(Scripted { standalone: true, ..Scripted::default() });
        standalone.steps.lock().extend(steps());
        let client = scripted(&standalone, None);
        assert_eq!(insert(&client).await.unwrap_err().code, Some(189));
        assert_eq!(insert(&client).await.unwrap_err().kind.name(), "outcome_unknown");
        let replicated = Scripted::with(steps());
        let client = scripted(&replicated, None);
        assert_eq!(insert(&client).await.unwrap_err().kind.name(), "outcome_unknown");
    }

    #[tokio::test(start_paused = true)]
    async fn the_client_timeout_leaves_a_sent_write_unknown_and_cuts_it_off() {
        let slow = Duration::from_secs(10);
        let backend = Scripted::with([
            Step { sends: 1, takes: slow, answer: Ok(()) },
            Step { sends: 0, takes: slow, answer: Ok(()) },
        ]);
        let client = scripted(&backend, Some(1.0));
        let error = insert(&client).await.unwrap_err();
        let ErrorKind::OutcomeUnknown { cause } = &error.kind else { panic!("{error:?}") };
        assert_eq!(cause.kind, ErrorKind::Timeout);
        assert!(error.message.contains("the client's timeout expired"), "{}", error.message);
        // Waiting for a connection, nothing was sent.
        let error = insert(&client).await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::Timeout);
        tokio::time::sleep(slow * 2).await;
        assert_eq!(backend.ended(), 0, "a write cut off by the timeout does not go on");
        assert!(client.events().drain(10).iter().all(|event| event.kind != EventKind::OperationCancelled));
    }

    /// Starts an insert on a task of its own, cancels it after `after`, and gives the backend
    /// time to finish what it does.
    async fn cancelled_after(client: &Client, after: Duration) {
        let caller = client.clone();
        let task = tokio::spawn(async move { insert(&caller).await });
        tokio::time::sleep(after).await;
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        tokio::time::sleep(Duration::from_secs(60)).await;
    }

    fn cancelled(client: &Client) -> Vec<Event> {
        client.events().drain(10).into_iter().filter(|event| event.kind == EventKind::OperationCancelled).collect()
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_write_that_was_sent_finishes_and_reports_its_outcome() {
        let takes = Duration::from_secs(5);
        let refused = Error::duplicate_key(None, Some("_id_".to_owned()), None, None);
        let backend = Scripted::with([
            Step { sends: 1, takes, answer: Ok(()) },
            Step { sends: 1, takes, answer: Err(refused) },
            Step { sends: 1, takes, answer: Err(network()) },
        ]);
        let client = scripted(&backend, None);
        for (ended, outcome) in [(1, "applied"), (2, "refused"), (3, "unknown")] {
            cancelled_after(&client, Duration::from_secs(1)).await;
            assert_eq!(backend.ended(), ended);
            let events = cancelled(&client);
            assert_eq!(events.len(), 1, "{events:?}");
            let fields: std::collections::HashMap<_, _> = events[0].fields.iter().cloned().collect();
            assert_eq!(fields["outcome"], outcome);
            assert_eq!(
                (fields["operation"].as_str(), fields["database"].as_str(), fields["collection"].as_str()),
                ("insert_one", "db", "items")
            );
            assert_eq!(fields.get("code").map(String::as_str), (outcome == "refused").then_some("11000"));
            assert!(events[0].message.contains(&format!("({outcome})")), "{}", events[0].message);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_write_that_was_sent_is_tracked_until_it_ends() {
        let backend = Scripted::with([Step { sends: 1, takes: Duration::from_secs(5), answer: Ok(()) }]);
        let client = scripted(&backend, None);
        let caller = client.clone();
        let task = tokio::spawn(async move { insert(&caller).await });
        tokio::time::sleep(Duration::from_secs(1)).await;
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        // Other tests of this process may track writes too: wait only for those begun so far.
        let mark = tracker::detached_writes().mark();
        let started = tokio::time::Instant::now();
        tracker::detached_writes().ended_before(mark).await;
        assert_eq!(backend.ended(), 1, "a read after the wait sees what the write did");
        assert!(started.elapsed() >= Duration::from_secs(3), "{:?}", started.elapsed());
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_write_not_sent_yet_is_never_sent() {
        let backend = Scripted::with([Step { sends: 0, takes: Duration::from_secs(5), answer: Ok(()) }]);
        let client = scripted(&backend, None);
        cancelled_after(&client, Duration::from_secs(1)).await;
        assert_eq!(backend.ended(), 0);
        assert!(cancelled(&client).is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_write_finishes_within_the_client_timeout() {
        let backend = Scripted::with([Step { sends: 1, takes: Duration::from_secs(10), answer: Ok(()) }]);
        let client = scripted(&backend, Some(2.0));
        cancelled_after(&client, Duration::from_secs(1)).await;
        assert_eq!(backend.ended(), 0, "cut off at the client's timeout");
        let events = cancelled(&client);
        assert_eq!(events.len(), 1, "{events:?}");
        let fields: std::collections::HashMap<_, _> = events[0].fields.iter().cloned().collect();
        assert_eq!((fields["outcome"].as_str(), fields["error"].as_str()), ("unknown", "timeout"));
    }

    #[tokio::test(start_paused = true)]
    async fn a_finished_write_whose_outcome_is_not_taken_reports_it_as_cancelled() {
        let takes = Duration::from_millis(10);
        let refused = Error::duplicate_key(None, Some("_id_".to_owned()), None, None);
        let backend = Scripted::with([
            Step { sends: 1, takes, answer: Ok(()) },
            Step { sends: 1, takes, answer: Err(refused) },
            Step { sends: 1, takes, answer: Err(network()) },
        ]);
        let client = scripted(&backend, None);
        for (outcome, error) in [("applied", None), ("refused", Some("duplicate_key")), ("unknown", Some("network"))] {
            let (result, undelivered) = delivering(insert(&client)).await;
            assert_eq!(result.is_ok(), outcome == "applied");
            assert!(cancelled(&client).is_empty(), "nothing is reported while the caller may take the outcome");
            drop(undelivered.expect("the write was sent"));
            let events = cancelled(&client);
            assert_eq!(events.len(), 1, "{events:?}");
            let fields: std::collections::HashMap<_, _> = events[0].fields.iter().cloned().collect();
            assert_eq!(fields["outcome"], outcome);
            assert_eq!(fields.get("error").map(String::as_str), error);
            assert_eq!(fields.get("code").map(String::as_str), (outcome == "refused").then_some("11000"));
            assert_eq!((fields["operation"].as_str(), fields["collection"].as_str()), ("insert_one", "items"));
        }
    }

    fn fields(event: &Event) -> std::collections::HashMap<&'static str, String> {
        event.fields.iter().cloned().collect()
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_insert_many_of_several_commands_finishes_the_one_it_sent() {
        let takes = Duration::from_secs(5);
        // The first command is sent; the second still waits for a connection when the caller
        // stops waiting.
        let backend =
            Scripted::with([Step { sends: 1, takes, answer: Ok(()) }, Step { sends: 0, takes, answer: Ok(()) }]);
        let client = scripted(&backend, None);
        let documents: Vec<RawDocumentBuf> =
            (0..=bulk::MAX_COMMAND_WRITES).map(|id| rawdoc! { "_id": id as i64 }).collect();
        let caller = client.clone();
        let task =
            tokio::spawn(
                async move { caller.insert_many(&Namespace::new("db", "items"), documents, false, None).await },
            );
        tokio::time::sleep(Duration::from_secs(1)).await;
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
        tokio::time::sleep(Duration::from_secs(60)).await;
        assert_eq!(backend.ended(), 1, "the command not sent yet is never sent");
        let events = cancelled(&client);
        assert_eq!(events.len(), 1, "{events:?}");
        let fields = fields(&events[0]);
        assert_eq!((fields["operation"].as_str(), fields["outcome"].as_str()), ("insert_many", "applied"));
        assert_eq!((fields["database"].as_str(), fields["collection"].as_str()), ("db", "items"));
        let counts = ["applied", "refused", "unknown", "unsent"].map(|name| fields[name].clone());
        assert_eq!(counts, ["100000", "0", "0", "1"]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_bulk_write_whose_outcome_is_not_taken_reports_what_each_write_did() {
        let takes = Duration::from_millis(10);
        let backend = Scripted::with([
            Step { sends: 1, takes, answer: Ok(()) },
            Step { sends: 1, takes, answer: Err(network()) },
        ]);
        let client = scripted(&backend, None);
        let insert =
            |collection| Write::new(Namespace::new("db", collection), WriteModel::Insert(rawdoc! { "_id": 1 }));
        // In order: the inserts into each collection one after another.
        let (result, undelivered) = delivering(client.bulk_write(vec![insert("a"), insert("b")], true, None)).await;
        assert_eq!(result.unwrap().outcomes, [WriteOutcome::Inserted, WriteOutcome::Unknown]);
        drop(undelivered.expect("the writes were sent"));
        let events = cancelled(&client);
        assert_eq!(events.len(), 1, "{events:?}");
        let fields = fields(&events[0]);
        assert_eq!((fields["operation"].as_str(), fields["outcome"].as_str()), ("bulk_write", "unknown"));
        assert_eq!((fields["database"].as_str(), fields.get("collection")), ("db", None));
        assert_eq!(fields["error"], "network");
        let counts = ["applied", "refused", "unknown", "unsent"].map(|name| fields[name].clone());
        assert_eq!(counts, ["1", "0", "1", "0"]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_bulk_write_cut_short_before_it_sent_anything_fails() {
        let backend = Scripted::with([Step { sends: 0, takes: Duration::from_secs(10), answer: Ok(()) }]);
        let client = scripted(&backend, Some(1.0));
        let insert = Write::new(Namespace::new("db", "a"), WriteModel::Insert(rawdoc! { "_id": 1 }));
        let error = client.bulk_write(vec![insert], false, None).await.unwrap_err();
        assert_eq!((&error.kind, error.operation), (&ErrorKind::Timeout, Some("bulk_write")));
    }

    #[test]
    fn the_wrappers_of_a_call_hold_it_once() {
        // The bridge moves the future of every call a few times before the runtime runs it: a
        // wrapper that held the write twice (an `async fn`) made every write about 5 µs slower.
        let backend = Scripted::with([]);
        let client = scripted(&backend, None);
        let size = std::mem::size_of_val(&insert(&client));
        // The write, and the slot of its outcome.
        let delivering = std::mem::size_of_val(&delivering(insert(&client)));
        assert!(delivering < size * 3 / 2, "delivering() takes {delivering} bytes for a write of {size}");
        let observed = std::mem::size_of_val(&Arc::new(metrics::CallStats::default()).observe(insert(&client)));
        assert!(observed < size * 3 / 2, "CallStats::observe() takes {observed} bytes for a write of {size}");
    }

    #[tokio::test(start_paused = true)]
    async fn a_delivered_outcome_or_a_write_not_sent_reports_nothing() {
        let backend = Scripted::with([
            Step::sent(Ok(())),
            Step { sends: 0, ..Step::sent(Err(Error::new(ErrorKind::ServerSelection, "no primary"))) },
            Step::sent(Ok(())),
        ]);
        let client = scripted(&backend, None);
        let (result, undelivered) = delivering(insert(&client)).await;
        assert!(result.is_ok());
        undelivered.expect("the write was sent").delivered();
        let (result, undelivered) = delivering(insert(&client)).await;
        assert_eq!(result.unwrap_err().kind, ErrorKind::ServerSelection);
        assert!(undelivered.is_none(), "nothing was sent");
        client.events().set_enabled(&[]);
        let (_, undelivered) = delivering(insert(&client)).await;
        assert!(undelivered.is_none(), "nothing listens for the event");
        client.events().set_enabled(EventKind::ALL);
        assert!(cancelled(&client).is_empty());
        // Outside `delivering`, nothing is kept.
        backend.steps.lock().push_back(Step::sent(Ok(())));
        insert(&client).await.unwrap();
        assert!(cancelled(&client).is_empty());
    }
}
