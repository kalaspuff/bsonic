//! An in-memory MongoDB deployment: the [`Backend`] of `bsonic.testing.memory_client()`.
//!
//! A [`MemoryStore`] holds the databases of a deployment in memory, and [`MemoryStore::backend`]
//! gives clients of it. It runs what bsonic sends as a MongoDB 7.0 or 8.0 server runs it, on the
//! query engine ([`crate::mql`]): documents, unique, sparse, partial and TTL indexes, cursors,
//! sessions, transactions (snapshot isolation, write conflicts, and writes outside a transaction
//! that wait for the transactions whose changes they meet), snapshot reads, and change streams
//! (from an oplog that the deployment keeps from its first stream on: `oplog.rs`,
//! `change_stream.rs`). Errors are
//! MongoDB's, with its codes, labels and the kinds the driver gives them, so that callers see the
//! same errors as from a server. What it does not implement it refuses with
//! [`ErrorKind::Unsupported`](crate::ErrorKind::Unsupported), naming the operator, stage, option
//! or command: it never answers with a guess.
//!
//! Faults make commands fail as MongoDB's `failCommand` fail point does (and as a dropped answer
//! does, which it cannot): the `configureFailPoint` command sets one for the whole deployment, and
//! [`MemoryStore::inject_fault`] adds more. The client retries reads, writes and commits after
//! them as the driver does.
//!
//! Everything runs under one lock of the deployment's data, so every command is atomic; a write
//! that meets a transaction's change waits outside it, until the transaction ends (or runs past
//! the deployment's transaction lifetime, when it is aborted as MongoDB aborts it).

mod change_stream;
mod commands;
mod cursor;
mod faults;
mod index;
mod namespaces;
mod oplog;
mod session;
mod state;
mod timeseries;
mod utf8;
mod views;

use std::fmt;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use async_trait::async_trait;
use bson::{Bson, RawArray, RawArrayBuf, RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr};
use parking_lot::Mutex;
use tokio::sync::Notify;

use self::faults::Faults;
pub use self::faults::{Fault, WriteConcernFault, code_name, code_of};
use self::index::Index;
use self::namespaces::Use;
use self::session::MemorySession;
use self::state::{Aborted, Collection, Failure, Reader, State, Stored, Writer, as_write_error, write_conflict};
use super::{
    AggregateRequest, Backend, Batch, BulkWriteOutput, ChangeStreamPort, CountRequest, CursorPage, DeleteRequest,
    DistinctRequest, FindAndModifyRequest, FindRequest, Hint, IndexSpec, Modification, Namespace, ReplaceRequest,
    ServerVersion, SessionOptions, SessionPort, Update, UpdateOutput, UpdateRequest, WatchRequest, WatchTarget, Write,
    WriteModel, WriteOutcome,
};
use crate::config::{Acknowledgment, ClientConfig, Concerns, WriteConcernConfig};
use crate::error::{
    DUPLICATE_KEY_CODES, Error, ErrorKind, RETRYABLE_CODES, Result, TRANSIENT_TRANSACTION_ERROR,
    UNKNOWN_TRANSACTION_COMMIT_RESULT,
};
use crate::metrics;
use crate::mql;
use crate::mql::expression::Context;
use crate::mql::find::{Find, FindSpec};
use crate::mql::pipeline::{Catalog, Pipeline};
use crate::mql::value::{Arr, Doc, Value};

/// The label MongoDB gives a retryable write's error after which the write can be sent again.
const RETRYABLE_WRITE_ERROR: &str = "RetryableWriteError";

/// The codes of errors after which MongoDB labels a transaction's statement
/// `TransientTransactionError` (`isTransientTransactionError`): a write conflict, a lock timeout,
/// a prepared transaction in the way, a snapshot that is gone, an aborted transaction.
const TRANSIENT_CODES: [i32; 6] = [24, 112, 239, 246, 251, 267];

/// The message of an error the `failCommand` fail point makes without `errmsg`.
const FAIL_POINT_MESSAGE: &str = "Failing command via 'failCommand' failpoint";

/// The kind of deployment an in-memory store acts as.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Topology {
    /// A standalone server: no transactions, no snapshot reads, no change streams, and no
    /// retryable writes.
    Standalone,
    /// A replica set (of one member, which every read and write reaches).
    #[default]
    ReplicaSet,
}

impl Topology {
    /// The topology of a name: `"standalone"`, or `"replica_set"` (`"replset"`).
    pub fn parse(name: &str) -> Option<Topology> {
        match name {
            "standalone" => Some(Topology::Standalone),
            "replica_set" | "replset" => Some(Topology::ReplicaSet),
            _ => None,
        }
    }
}

/// How an in-memory deployment behaves.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MemoryOptions {
    /// The MongoDB release whose behaviour it follows: 7.0 or 8.0 (its `buildInfo` reports
    /// `major.minor.0`).
    pub server_version: ServerVersion,
    /// The kind of deployment.
    pub topology: Topology,
    /// How long a transaction may run before the deployment aborts it (MongoDB's
    /// `transactionLifetimeLimitSeconds`, 60 s). Capped at [`MAX_DURATION`](crate::config::MAX_DURATION).
    pub transaction_lifetime: Duration,
}

impl Default for MemoryOptions {
    fn default() -> Self {
        MemoryOptions {
            server_version: ServerVersion::new(8, 0, 0),
            topology: Topology::ReplicaSet,
            transaction_lifetime: Duration::from_secs(60),
        }
    }
}

/// What the clients of a deployment share.
struct Shared {
    /// The data.
    state: Mutex<State>,
    /// Woken when a transaction ends (or the backend closes): writes that wait for one try again.
    changed: Notify,
    /// Woken when the oplog records changes (or the backend closes): change streams that wait for
    /// events read again.
    events: Notify,
    options: MemoryOptions,
    /// The query engine's options: the release, and the simple collation.
    engine: mql::Options,
    faults: Mutex<Faults>,
}

impl fmt::Debug for Shared {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Shared").field("options", &self.options).finish_non_exhaustive()
    }
}

/// An in-memory MongoDB deployment, which clients share ([`MemoryStore::backend`]). Cloning it
/// gives another handle to the same deployment.
#[derive(Clone, Debug)]
pub struct MemoryStore {
    shared: Arc<Shared>,
}

impl MemoryStore {
    /// An empty deployment. Refuses a release the query engine does not follow (7.0 and 8.0
    /// only).
    pub fn new(options: MemoryOptions) -> Result<Self> {
        let version = options.server_version;
        let release = match (version.major, version.minor) {
            (7, 0) => mql::Version::V7_0,
            (8, 0) => mql::Version::V8_0,
            _ => {
                return Err(Error::config(format!(
                    "bsonic's in-memory MongoDB follows MongoDB 7.0 or 8.0, not {version}: choose server_version=\"7.0\" \
                     or \"8.0\""
                )));
            }
        };
        if options.transaction_lifetime.is_zero() {
            return Err(Error::config("transaction_lifetime must be positive"));
        }
        // Longer lifetimes mean none in practice, and the deadlines of transactions add it to an
        // `Instant`, whose arithmetic panics past its range.
        let options = MemoryOptions {
            transaction_lifetime: options.transaction_lifetime.min(crate::config::MAX_DURATION),
            ..options
        };
        Ok(MemoryStore {
            shared: Arc::new(Shared {
                state: Mutex::new(State::default()),
                changed: Notify::new(),
                events: Notify::new(),
                engine: mql::Options::new(release),
                options,
                faults: Mutex::new(Faults::default()),
            }),
        })
    }

    /// How the deployment behaves.
    pub fn options(&self) -> &MemoryOptions {
        &self.shared.options
    }

    /// A backend of this deployment for a client of `config`: its application name (which
    /// faults can target) and its retries of reads and writes. The connection string and the
    /// options of connections are not used.
    pub fn backend(&self, config: &ClientConfig) -> MemoryBackend {
        MemoryBackend {
            store: Arc::clone(&self.shared),
            app_name: config.app_name.as_deref().map(Arc::from),
            retry_reads: config.retry_reads.unwrap_or(true),
            retry_writes: config.retry_writes.unwrap_or(true),
            closed: Arc::new(AtomicBool::new(false)),
            write_concern: config.write_concern.clone(),
            read_concern: config.read_concern.clone(),
        }
    }

    /// Whether `other` is a handle to the same deployment.
    pub fn same_as(&self, other: &MemoryStore) -> bool {
        Arc::ptr_eq(&self.shared, &other.shared)
    }

    /// Adds a fault for the next commands that match it, after those injected before.
    pub fn inject_fault(&self, fault: Fault) {
        self.shared.faults.lock().injected.push(fault);
    }

    /// Removes the faults injected and the `failCommand` fail point.
    pub fn clear_faults(&self) {
        let mut faults = self.shared.faults.lock();
        faults.injected.clear();
        faults.fail_command = None;
    }

    /// The faults that are left: those injected that have times left, then the `failCommand`
    /// fail point.
    pub fn faults(&self) -> Vec<Fault> {
        let faults = self.shared.faults.lock();
        faults.injected.iter().chain(faults.fail_command.iter()).cloned().collect()
    }

    /// Deletes the documents that TTL indexes say expired at `now`, as MongoDB's TTL monitor does
    /// (every 60 s on a server; here, only when called). Returns how many it deleted. A document
    /// expires when its indexed field holds a date (in an array, the earliest) at least the
    /// index's `expireAfterSeconds` before `now`; documents that an open transaction changed are
    /// left for a later pass.
    pub fn purge_expired(&self, now: bson::DateTime) -> u64 {
        let mut state = self.shared.state.lock();
        let mut expired: Vec<(Namespace, u64)> = Vec::new();
        for (database, collections) in &state.databases {
            for (name, collection) in &collections.collections {
                let indexes: Vec<&Index> =
                    collection.indexes.iter().filter(|index| index.expire_after.is_some()).collect();
                if indexes.is_empty() {
                    continue;
                }
                for (record, document) in collection.scan(Reader::Latest) {
                    if collection.record(record).is_some_and(state::Record::is_held) {
                        continue;
                    }
                    let expires = indexes.iter().any(|index| {
                        let after = index.expire_after.unwrap_or(f64::INFINITY);
                        let keys = index.keys_of(&document).unwrap_or_default();
                        let earliest = keys
                            .iter()
                            .filter_map(|key| match key.first() {
                                Some(Bson::DateTime(date)) => Some(date.timestamp_millis()),
                                _ => None,
                            })
                            .min();
                        earliest.is_some_and(|millis| millis as f64 + after * 1000.0 <= now.timestamp_millis() as f64)
                    });
                    if expires {
                        expired.push((Namespace::new(database.as_str(), name.as_str()), record));
                    }
                }
            }
        }
        let mut deleted = 0;
        for (namespace, record) in expired {
            if state.write(&namespace, Some(record), None, Writer::Direct).is_ok() {
                deleted += 1;
            }
        }
        let recorded = deleted > 0 && state.oplog.recording();
        drop(state);
        if recorded {
            self.shared.events.notify_waiters();
        }
        deleted
    }

    /// Drops every database: the deployment is empty again (its faults stay).
    pub fn reset(&self) {
        let mut state = self.shared.state.lock();
        let open: Vec<u64> = state.transactions.keys().copied().collect();
        for id in open {
            state.abort(id, Aborted::Failed);
        }
        state.databases.clear();
        state.oplog.clear();
        drop(state);
        self.shared.changed.notify_waiters();
        self.shared.events.notify_waiters();
    }
}

/// A client's connection to a [`MemoryStore`].
#[derive(Clone)]
pub struct MemoryBackend {
    store: Arc<Shared>,
    app_name: Option<Arc<str>>,
    retry_reads: bool,
    retry_writes: bool,
    closed: Arc<AtomicBool>,
    /// The write concern of the client, or of the database, collection or call that gives one.
    write_concern: Option<WriteConcernConfig>,
    /// The read concern level of the client, or of the database, collection or call that gives one.
    read_concern: Option<String>,
}

impl fmt::Debug for MemoryBackend {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("MemoryBackend")
            .field("app_name", &self.app_name)
            .field("retry_reads", &self.retry_reads)
            .field("retry_writes", &self.retry_writes)
            .finish_non_exhaustive()
    }
}

/// Whether and how the client retries a command after a retryable error, as the driver does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Retry {
    /// A retryable read (`retry_reads`): after a network error or a retryable code.
    Read,
    /// A retryable write (`retry_writes`, outside a transaction, not on a standalone server):
    /// after a network error or an error labelled `RetryableWriteError`.
    Write,
    /// A commit: as a retryable write, whatever `retry_writes` says.
    Commit,
    /// Not retried.
    Never,
}

/// A command, as faults match it and the client retries it.
#[derive(Clone, Copy, Debug)]
struct Command<'a> {
    /// The command's name (`"insert"`).
    name: &'a str,
    /// The collection it runs on.
    namespace: Option<&'a Namespace>,
    retry: Retry,
    /// Whether it writes (a fault's write concern error applies to it).
    write: bool,
    /// Whether its errors are those of a batch of writes ([`ErrorKind::BulkWrite`]).
    bulk: bool,
    /// The time limit of its wait for a transaction (`maxTimeMS`).
    max_time: Option<Duration>,
    /// The write concern it is sent with (outside a transaction, or as its commit).
    write_concern: Option<&'a WriteConcernConfig>,
    /// What the driver refuses to send once it has a connection (a document too large to insert).
    refused: Option<&'a Error>,
    /// The other collections it writes, besides `namespace` (those of a `bulkWrite`).
    namespaces: &'a [&'a Namespace],
    /// The read concern level it reads with (outside a transaction).
    read_concern: Option<&'a str>,
    /// The stages of its pipeline, when it is an aggregation: a transaction refuses some
    /// ([`stages_in_a_transaction`]).
    stages: Option<&'a RawArray>,
}

impl<'a> Command<'a> {
    fn read(name: &'a str, namespace: Option<&'a Namespace>, retry: Retry) -> Self {
        Command {
            name,
            namespace,
            retry,
            write: false,
            bulk: false,
            max_time: None,
            write_concern: None,
            refused: None,
            namespaces: &[],
            read_concern: None,
            stages: None,
        }
    }

    fn write(name: &'a str, namespace: Option<&'a Namespace>, retry: Retry) -> Self {
        Command { write: true, ..Command::read(name, namespace, retry) }
    }
}

/// What an attempt of a command did.
enum Step<T> {
    /// It ran: its result.
    Done(Result<T>),
    /// A write met the change of the open transaction `id`: it runs again when the transaction
    /// ends.
    Blocked(u64),
}

/// What the labels of a command's errors depend on.
#[derive(Clone, Copy, Debug)]
struct Situation {
    /// The command runs in a transaction (and is not its commit).
    in_transaction: bool,
    /// It is a retryable write that the client retries.
    retryable_write: bool,
    /// It is a transaction's commit.
    commit: bool,
}

impl MemoryBackend {
    /// The session of an operation, which must be one of this deployment's.
    fn session<'s>(&self, session: Option<&'s mut dyn SessionPort>) -> Result<Option<&'s mut MemorySession>> {
        let Some(session) = session else { return Ok(None) };
        match session.as_any_mut().downcast_mut::<MemorySession>() {
            Some(session) if session.belongs_to(&self.store) => Ok(Some(session)),
            Some(_) => Err(Error::invalid_argument("the session was started on another in-memory deployment")),
            None => Err(Error::invalid_argument("the session was started by another backend")),
        }
    }

    /// The query engine's options.
    fn engine(&self) -> &mql::Options {
        &self.store.engine
    }

    /// What a server refuses of `command` before it runs it, in the order it checks: what a
    /// transaction does not run ([`in_a_transaction`]), the collections it names ([`namespaces`]),
    /// then its read concern, which a standalone server refuses when it is `linearizable` (123)
    /// or `snapshot` (123, as the driver reports it).
    fn refusal(&self, command: &Command<'_>, session: Option<&MemorySession>) -> Option<namespaces::Refusal> {
        let in_transaction = session.is_some_and(MemorySession::in_transaction_now);
        if in_transaction
            && let Some(refusal) = in_a_transaction(
                command.name,
                session.and_then(|session| session.read_concern.as_deref()),
                self.engine().version,
            )
            .or_else(|| command.stages.and_then(|stages| stages_in_a_transaction(stages, self.engine())))
        {
            return Some(refusal);
        }
        let what = Use::of(command.name);
        let version = self.engine().version;
        let named = command.namespace.into_iter().chain(command.namespaces.iter().copied());
        if let Some(refusal) =
            named.into_iter().find_map(|namespace| namespaces::check(namespace, what, in_transaction, version))
        {
            return Some(refusal);
        }
        if self.store.options.topology != Topology::Standalone || in_transaction {
            return None;
        }
        let error = match command.read_concern? {
            "linearizable" => {
                Error::server(123, Some(code_name(123)), "node needs to be a replica set member to use read concern")
            }
            "snapshot" => Error::standalone_snapshot(),
            _ => return None,
        };
        Some(namespaces::Refusal { error, aborts: false })
    }

    /// Refuses what a server refuses of `command` before it runs it ([`refusal`](Self::refusal)),
    /// aborting the session's transaction where the refusal does.
    fn refuse(&self, command: &Command<'_>, session: Option<&mut MemorySession>) -> Result<()> {
        let Some(refusal) = self.refusal(command, session.as_deref()) else { return Ok(()) };
        if let Some(session) = session {
            let mut state = self.store.state.lock();
            if refusal.aborts {
                session.failed(&mut state);
            } else {
                session.faulted(&mut state);
            }
        }
        Err(refusal.error)
    }

    /// The fault for the next attempt of `command`, if one applies.
    fn take_fault(&self, command: &Command<'_>) -> Option<Fault> {
        self.store.faults.lock().take(command.name, command.namespace, self.app_name.as_deref())
    }

    /// Runs `command`: each attempt meets the faults that apply to it, then runs `attempt` under
    /// the lock of the data (again when it waits for a transaction), and the client retries it
    /// once after a retryable error, as the driver does. An error of the command itself in a
    /// transaction aborts the transaction, as MongoDB aborts it (a fault's error does not).
    async fn run<T: Send>(
        &self,
        command: Command<'_>,
        mut session: Option<&mut MemorySession>,
        mut attempt: impl FnMut(&mut State, Option<&mut MemorySession>) -> Step<T> + Send,
    ) -> Result<T> {
        if self.closed.load(Ordering::Acquire) {
            return Err(Error::shutdown());
        }
        let in_transaction = session.as_deref().is_some_and(MemorySession::in_transaction_now);
        let replicated = self.store.options.topology != Topology::Standalone;
        let retryable_write = command.retry == Retry::Write && self.retry_writes && !in_transaction && replicated;
        let situation = Situation {
            in_transaction: in_transaction && command.retry != Retry::Commit,
            retryable_write,
            commit: command.retry == Retry::Commit,
        };
        let retries = match command.retry {
            Retry::Read => self.retry_reads && !in_transaction,
            Retry::Write => retryable_write,
            Retry::Commit => true,
            Retry::Never => false,
        };
        let mut attempts_left = if retries { 2 } else { 1 };
        // A write in a transaction has the transaction's write concern, which its commit is sent with.
        let concern = if situation.in_transaction { None } else { command.write_concern };
        let concern = concern.map(|concern| self.check_write_concern(concern));
        // The result of an attempt that was applied but whose answer was lost: a retry answers
        // with it, as a server answers a retried write it has a record of.
        let mut applied: Option<T> = None;
        loop {
            attempts_left -= 1;
            metrics::attempt_started();
            if let Some(refused) = command.refused {
                // Refused with a connection, before anything was sent: a transaction goes on.
                return Err(refused.clone());
            }
            // From here, as once a driver has its connection, a write may be applied (a fault's
            // latency and lost answer included) whatever becomes of its caller.
            metrics::sending();
            let fault = self.take_fault(&command);
            // Whether the attempt reached the data (a fault fails it before).
            let mut ran = false;
            let outcome = 'attempt: {
                if let Some(fault) = &fault {
                    if let Some(latency) = fault.latency {
                        tokio::time::sleep(latency).await;
                    }
                    if fault.close_connection {
                        break 'attempt Err(network_error(situation));
                    }
                    if let Some(code) = fault.error_code {
                        break 'attempt Err(fault_error(fault, code, situation));
                    }
                }
                let unsatisfiable = match &concern {
                    Some(Err(refused)) => break 'attempt Err(refused.clone()),
                    Some(Ok(unsatisfiable)) => unsatisfiable.as_ref(),
                    None => None,
                };
                ran = true;
                let value = match applied.take() {
                    Some(value) => value,
                    None => match self.execute(&command, session.as_deref_mut(), &mut attempt).await {
                        Ok(value) => value,
                        Err(mut error) => {
                            // The writes of a batch that were applied still meet the write concern.
                            if let (Some(unsatisfiable), ErrorKind::BulkWrite { write_concern_error: reported, .. }) =
                                (unsatisfiable, &mut error.kind)
                                && reported.is_none()
                            {
                                *reported = Some(Box::new(write_concern_error(unsatisfiable, situation, false)));
                            }
                            break 'attempt Err(error);
                        }
                    },
                };
                if let Some(fault) = &fault {
                    if let Some(concern) = &fault.write_concern_error
                        && command.write
                    {
                        applied = Some(value);
                        break 'attempt Err(write_concern_error(concern, situation, command.bulk));
                    }
                    if fault.lose_response {
                        applied = Some(value);
                        break 'attempt Err(network_error(situation));
                    }
                }
                if let Some(unsatisfiable) = unsatisfiable {
                    applied = Some(value);
                    break 'attempt Err(write_concern_error(unsatisfiable, situation, command.bulk));
                }
                Ok(value)
            };
            match outcome {
                Ok(value) => return Ok(value),
                Err(error) if attempts_left > 0 && retries_after(&error, command.retry) => {}
                Err(error) => {
                    if !ran && let Some(session) = session.as_deref_mut() {
                        session.faulted(&mut self.store.state.lock());
                    }
                    return Err(error);
                }
            }
        }
    }

    /// What the deployment says of a write concern: `Err` when it refuses the command before
    /// running it (a standalone server, which has no other members), `Ok(Some)` when it runs the
    /// command but cannot acknowledge it as asked (a replica set of one member, without tags).
    fn check_write_concern(&self, concern: &WriteConcernConfig) -> Result<Option<WriteConcernFault>> {
        let standalone = self.store.options.topology == Topology::Standalone;
        match &concern.w {
            Some(Acknowledgment::Nodes(nodes)) if *nodes > 50 => Err(Error::server(
                9,
                Some("FailedToParse".to_owned()),
                format!("w has to be a non-negative number and not greater than 50; found: {nodes}"),
            )),
            Some(Acknowledgment::Nodes(nodes)) if *nodes > 1 => {
                if standalone {
                    Err(Error::server(
                        2,
                        Some("BadValue".to_owned()),
                        "cannot use 'w' > 1 when a host is not replicated",
                    ))
                } else {
                    Ok(Some(WriteConcernFault {
                        code: 100,
                        code_name: Some("UnsatisfiableWriteConcern".to_owned()),
                        message: Some("Not enough data-bearing nodes".to_owned()),
                    }))
                }
            }
            Some(Acknowledgment::Name(mode)) if mode != "majority" => {
                if standalone {
                    Err(Error::server(
                        2,
                        Some("BadValue".to_owned()),
                        format!(
                            "cannot use non-majority 'w' mode \"{mode}\" when a host is not a member of a replica set"
                        ),
                    ))
                } else {
                    Ok(Some(WriteConcernFault {
                        code: 79,
                        code_name: Some("UnknownReplWriteConcern".to_owned()),
                        message: Some(format!(
                            "No write concern mode named '{mode}' found in replica set configuration"
                        )),
                    }))
                }
            }
            _ => Ok(None),
        }
    }

    /// A command that writes with the backend's write concern.
    fn write_command<'a>(&'a self, name: &'a str, namespace: Option<&'a Namespace>, retry: Retry) -> Command<'a> {
        Command { write_concern: self.write_concern.as_ref(), ..Command::write(name, namespace, retry) }
    }

    /// One attempt of a command: `attempt` under the lock of the data, again each time it waits
    /// for a transaction to end.
    async fn execute<T>(
        &self,
        command: &Command<'_>,
        mut session: Option<&mut MemorySession>,
        attempt: &mut (impl FnMut(&mut State, Option<&mut MemorySession>) -> Step<T> + Send),
    ) -> Result<T> {
        self.refuse(command, session.as_deref_mut())?;
        // A limit past what the clock counts is none.
        let limit = command.max_time.and_then(|limit| Instant::now().checked_add(limit));
        // The engine stops at the command's limit or at the client's timeout, whichever comes
        // first: at the client's, the client reports its own timeout.
        let client = crate::client::client_deadline();
        let engine_limit = match (limit, client) {
            (Some(limit), Some(client)) => Some(limit.min(client)),
            (limit, client) => limit.or(client),
        };
        let cut_by_client = |result: &Result<T>| {
            result.as_ref().is_err_and(|error| error.code == Some(mql::deadline::MAX_TIME_MS_EXPIRED))
                && client.is_some_and(|client| Instant::now() >= client && limit.is_none_or(|limit| client < limit))
        };
        loop {
            if self.closed.load(Ordering::Acquire) {
                return Err(Error::shutdown());
            }
            let Some((mut notified, owner, deadline)) = ({
                let mut state = self.store.state.lock();
                let recorded = state.oplog.next();
                self.expire(&mut state);
                let refused = command
                    .namespace
                    .into_iter()
                    .chain(command.namespaces.iter().copied())
                    .find_map(|namespace| views::refusal(&state, command.name, namespace, command.bulk));
                let step = match refused {
                    Some(error) => Step::Done(Err(error)),
                    None => mql::deadline::within(engine_limit, || attempt(&mut state, session.as_deref_mut())),
                };
                // A batch that a step left open (it waits for a transaction): its writes are
                // recorded one by one.
                state.split_group();
                if state.oplog.next() != recorded {
                    self.store.events.notify_waiters();
                }
                match step {
                    // Cut short by the client's timeout, which the client reports once it expires:
                    // nothing more happens here, as the client stops waiting for a server.
                    Step::Done(result) if cut_by_client(&result) => None,
                    Step::Done(result) => {
                        if let Err(error) = &result
                            && let Some(session) = session.as_deref_mut()
                        {
                            if refused_as_parsed(error) {
                                session.faulted(&mut state);
                            } else {
                                session.failed(&mut state);
                            }
                        }
                        return result;
                    }
                    Step::Blocked(owner) => {
                        let mut notified = Box::pin(self.store.changed.notified());
                        notified.as_mut().enable();
                        let lifetime = self.store.options.transaction_lifetime;
                        let deadline = state.transactions.get(&owner).map(|transaction| transaction.started + lifetime);
                        Some((notified, owner, deadline))
                    }
                }
            }) else {
                return std::future::pending().await;
            };
            let Some(deadline) = deadline else { continue };
            let wait_until = match limit {
                Some(limit) if limit < deadline => limit,
                _ => deadline,
            };
            if tokio::time::timeout_at(wait_until.into(), notified.as_mut()).await.is_err() {
                if limit.is_some_and(|limit| Instant::now() >= limit) {
                    return Err(Error::server(
                        50,
                        Some("MaxTimeMSExpired".to_owned()),
                        "operation exceeded time limit",
                    ));
                }
                // The transaction ran past its lifetime: the deployment aborts it.
                let mut state = self.store.state.lock();
                if state.aborted(owner).is_none() {
                    state.abort(owner, Aborted::Expired);
                }
                drop(state);
                self.store.changed.notify_waiters();
            }
        }
    }

    /// Aborts the transactions that ran past the transaction lifetime.
    fn expire(&self, state: &mut State) {
        let expired = state.expired(self.store.options.transaction_lifetime);
        if !expired.is_empty() {
            for id in expired {
                state.abort(id, Aborted::Expired);
            }
            self.store.changed.notify_waiters();
        }
    }

    /// Commits the transaction of `session` (`commitTransaction`), with the faults and the retry
    /// of a commit.
    async fn commit(&self, session: &mut MemorySession) -> Result<()> {
        let concern = session.write_concern.clone();
        let command =
            Command { write_concern: concern.as_ref(), ..Command::write("commitTransaction", None, Retry::Commit) };
        let result = self.run(command, None, |state, _| Step::Done(session.commit_once(state))).await;
        result.map_err(|error| {
            if unknown_commit_result(&error) { error.with_labels([UNKNOWN_TRANSACTION_COMMIT_RESULT]) } else { error }
        })
    }

    /// The attempts of an `abortTransaction`: the faults that apply to it are met (and the
    /// client retries once after a retryable one), but the driver ignores its errors: the
    /// transaction ends either way.
    async fn attempt_abort(&self) {
        let command = Command::write("abortTransaction", None, Retry::Commit);
        for _ in 0..2 {
            metrics::attempt_started();
            let Some(fault) = self.take_fault(&command) else { return };
            if let Some(latency) = fault.latency {
                tokio::time::sleep(latency).await;
            }
            let retryable = fault.close_connection
                || fault.lose_response
                || fault.error_code.is_some_and(|code| RETRYABLE_CODES.contains(&code));
            if !retryable {
                return;
            }
        }
    }

    /// The documents of a collection that `reader` sees, in the order a query reads them: of
    /// the `candidates` records only, when an index found them ([`Collection::candidates`]).
    fn documents(
        collection: &Collection,
        reader: Reader,
        order: &ReadOrder,
        candidates: Option<&[u64]>,
    ) -> Vec<(u64, Stored)> {
        let read = || match candidates {
            Some(candidates) => collection.read(candidates, reader),
            None => collection.scan(reader),
        };
        match order {
            ReadOrder::Natural { forward: true } => read(),
            ReadOrder::Natural { forward: false } => {
                let mut documents = read();
                documents.reverse();
                documents
            }
            ReadOrder::Id => {
                let mut documents = read();
                sort_by_id(&mut documents);
                documents
            }
            ReadOrder::Index(name) => match collection.index(name) {
                Some(index) => index_order(index, read()),
                None => read(),
            },
        }
    }

    /// The documents a find selects (projected when it projects), as `reader` sees them.
    fn select(
        &self,
        state: &State,
        namespace: &Namespace,
        find: &Find,
        hint: Option<&Hint>,
        reader: Reader,
        query: Query,
    ) -> Result<Vec<(u64, Stored)>> {
        let Some(collection) = state.collection(namespace) else { return Ok(Vec::new()) };
        if collection.view.is_some() {
            // A view: the find runs on what its pipeline returns (MongoDB makes it an aggregation
            // of the source), in that order, and a hint is the source's.
            if let Some(hint) = hint {
                view_hint(state, namespace, hint)?;
            }
            let (documents, _held) = views::documents(state, namespace, reader, self.engine()).map_err(engine_error)?;
            let docs: Vec<Doc<'_>> = documents.iter().map(|document| Doc::Raw(document)).collect();
            // A server sorts them in the aggregation (a `$sort` stage), which this does not count.
            let positions = find
                .select_sorting(&docs, &|error| self.query_error(error, query, namespace), false)
                .map_err(engine_error)?;
            return Ok(positions
                .into_iter()
                .map(|position| (position as u64, Arc::clone(&documents[position])))
                .collect());
        }
        let order = read_order(collection, namespace, find, hint)?;
        // Without a hint, the server reads through an index that bounds the values of an equality
        // or a `$in`, and the filter never runs on the documents outside them: nor does it here.
        // A hint reads what it names.
        let candidates = match hint {
            None => collection.candidates(&find.filter().lookups()),
            Some(_) => None,
        };
        let documents = Self::documents(collection, reader, &order, candidates.as_deref());
        let docs: Vec<Doc<'_>> = documents.iter().map(|(_, document)| Doc::Raw(document)).collect();
        // The server sorts in memory unless an index it may read through gives the sort's order
        // (the hinted one, if any). Only a find without disk use asks: the others (nearly every
        // find) skip looking through the indexes.
        let in_memory = !find.allows_disk_use() && {
            let pattern = find.sort_pattern();
            let gives = |index: &Index| index.may_give_order(&pattern);
            match (&order, hint) {
                (_, None) => !collection.indexes.iter().any(|index| !index.hidden() && gives(index)),
                (ReadOrder::Index(name), Some(_)) => !collection.index(name).is_some_and(gives),
                (ReadOrder::Id, Some(_)) => !collection.index("_id_").is_some_and(gives),
                (ReadOrder::Natural { .. }, Some(_)) => true,
            }
        };
        let positions = find
            .select_sorting(&docs, &|error| self.query_error(error, query, namespace), in_memory)
            .map_err(engine_error)?;
        Ok(positions.into_iter().map(|position| documents[position].clone()).collect())
    }

    /// An error of running a query as the server reports it for `query`.
    fn query_error(&self, error: mql::Error, query: Query, namespace: &Namespace) -> mql::Error {
        match query {
            Query::Find => mql::find::executor_error(error, &namespace.to_string(), self.store.engine.version),
            Query::FindAndModify => find_and_modify_error(error),
            Query::Distinct => mql::distinct::executor_error(error),
            Query::Other => error,
        }
    }

    /// The values a distinct returns, as `reader` sees the collection.
    fn distinct_values(
        &self,
        state: &State,
        namespace: &Namespace,
        distinct: &mql::distinct::Distinct,
        request: &DistinctRequest,
        reader: Reader,
    ) -> Result<RawArrayBuf> {
        let hint = request.options.hint.as_ref();
        let found = self.select(state, namespace, distinct.find(), hint, reader, Query::Distinct)?;
        let documents: Vec<Doc<'_>> = found.iter().map(|(_, document)| Doc::Raw(document)).collect();
        let values = distinct.collect(&documents).map_err(engine_error)?;
        let mut array = RawArrayBuf::new();
        for value in values {
            let value = RawBson::try_from(value.to_bson())
                .map_err(|error| Error::new(ErrorKind::InvalidResponse, format!("a distinct value: {error}")))?;
            array.push(value);
        }
        Ok(array)
    }

    /// `documents` as a find returns them: projected when it projects.
    fn project(&self, find: &Find, namespace: &Namespace, documents: Vec<Stored>) -> Result<Vec<Stored>> {
        if find.projection().is_none() {
            return Ok(documents);
        }
        let context = Context::default();
        let name = namespace.to_string();
        // Projected documents are new: what they hold is counted against a budget
        // ([`mql::budget`]), as the results of a pipeline are.
        mql::budget::command(|| {
            let mut held = mql::budget::Held::default();
            documents
                .into_iter()
                .map(|document| {
                    let projected = find.project(Doc::Raw(&document), &context, &name).map_err(engine_error)?;
                    let projected = raw(&projected)?;
                    held.add(projected.as_bytes().len(), "the results of the find").map_err(engine_error)?;
                    Ok(Arc::new(projected))
                })
                .collect()
        })
    }
}

/// What a find of a view returns: its documents up to the first that takes more than a result
/// may (a server runs the find as an aggregation of the view's source, and refuses it as it
/// refuses a pipeline's result, 10334), which fails the find when the first batch would hold it,
/// and the `getMore` that would read it otherwise (the error returned beside the documents).
fn view_results(mut found: Vec<Stored>, batch_size: Option<u32>) -> Result<(Vec<Stored>, Option<Error>)> {
    let Some((position, error)) = found
        .iter()
        .enumerate()
        .find_map(|(position, document)| mql::pipeline::check_result(document).err().map(|error| (position, error)))
    else {
        return Ok((found, None));
    };
    found.truncate(position);
    if cursor::fails_first_batch(&found, batch_size) {
        return Err(engine_error(mql::projection::context(error, "PlanExecutor error during aggregation")));
    }
    Ok((found, Some(engine_error(mql::projection::context(error, "Executor error during getMore")))))
}

/// An error of a `findAndModify` as it ran (its query, or its update of the document found or
/// upserted): "Plan executor error during findAndModify :: caused by :: ...".
fn find_and_modify_error(error: mql::Error) -> mql::Error {
    match error {
        mql::Error::Server { code, message } => mql::Error::Server {
            code,
            message: format!("Plan executor error during findAndModify :: caused by :: {message}"),
        },
        other => other,
    }
}

/// The command a query runs for, which decides how an error of running it reads.
#[derive(Clone, Copy, Debug)]
pub(super) enum Query {
    /// A `find`: "Executor error during find command".
    Find,
    /// A `findAndModify`: "Plan executor error during findAndModify".
    FindAndModify,
    /// A `distinct`: "Executor error during distinct command".
    Distinct,
    /// An update, a delete or a `count`: the cause alone.
    Other,
}

/// The order in which a query reads a collection's documents.
#[derive(Clone, Debug)]
enum ReadOrder {
    /// The collection's order (`$natural`), or its reverse.
    Natural { forward: bool },
    /// The order of `_id` (the index of `_id`).
    Id,
    /// The order of the keys of an index (a hint): only the documents it holds.
    Index(String),
}

/// The order a find reads documents in: its hint's, or the index of `_id` when the server reads
/// through it. Refuses a hint of an index the collection does not have (or hides).
fn read_order(collection: &Collection, namespace: &Namespace, find: &Find, hint: Option<&Hint>) -> Result<ReadOrder> {
    if let Some(hint) = hint {
        return hinted(collection, namespace, hint);
    }
    if find.reads_id_index() {
        return Ok(ReadOrder::Id);
    }
    Ok(ReadOrder::Natural { forward: true })
}

/// The order of a hint: `{$natural: 1}` (or `-1`), or an index by its name or its keys.
fn hinted(collection: &Collection, namespace: &Namespace, hint: &Hint) -> Result<ReadOrder> {
    let index = match hint {
        Hint::Name(name) => collection.index(name).filter(|index| !index.hidden()),
        Hint::Keys(keys) => {
            if let Ok(Some(direction)) = keys.get("$natural") {
                let forward = !matches!(direction, RawBsonRef::Int32(-1) | RawBsonRef::Int64(-1))
                    && !matches!(direction, RawBsonRef::Double(value) if value < 0.0);
                return Ok(ReadOrder::Natural { forward });
            }
            collection.indexes.iter().find(|index| !index.hidden() && index.keys.as_bytes() == keys.as_bytes())
        }
    };
    match index {
        Some(index) if index.name == "_id_" => Ok(ReadOrder::Id),
        // The index orders strings by its collation, which the query engine does not compare with.
        Some(index) if index.collation.is_some() => {
            Err(not_implemented("hints of indexes with a collation other than the simple one"))
        }
        Some(index) if index.is_plugin() => Err(not_implemented("hints of text and 2dsphere indexes")),
        Some(index) => Ok(ReadOrder::Index(index.name.clone())),
        None => Err(Error::server(
            2,
            Some("BadValue".to_owned()),
            format!(
                "error processing query: ns={namespace} planner returned error :: caused by :: hint provided does not \
                 correspond to an existing index"
            ),
        )),
    }
}

/// Refuses a hint of a find of a view that the view's source does not answer: an index of the
/// collection the view reads in the end (through views of views), as MongoDB checks it, or
/// `{$natural: 1}`. A reversed `$natural` reads the source backwards before the view's stages,
/// which the in-memory MongoDB does not do.
fn view_hint(state: &State, namespace: &Namespace, hint: &Hint) -> Result<()> {
    let mut source = namespace.clone();
    for _ in 0..=views::MAX_DEPTH {
        let Some(view) = state.view(&source) else { break };
        source = Namespace::new(&source.database, &view.on);
    }
    let Some(collection) = state.collection(&source) else { return Ok(()) };
    match hinted(collection, &source, hint) {
        Ok(ReadOrder::Natural { forward: false }) => {
            Err(not_implemented("a hint of {$natural: -1} in a read of a view"))
        }
        Ok(_) => Ok(()),
        Err(error) => Err(error),
    }
}

/// Sorts documents by `_id`, as the index of `_id` holds them.
fn sort_by_id(documents: &mut [(u64, Stored)]) {
    let simple = mql::Collator::simple();
    documents.sort_by(|(_, a), (_, b)| {
        let a = Doc::Raw(a).get("_id").unwrap_or(Value::Null);
        let b = Doc::Raw(b).get("_id").unwrap_or(Value::Null);
        mql::compare::compare(a, b, &simple)
    });
}

/// The documents an index holds, in the order of its keys (a document with several keys at the
/// first of them; documents with the same key in the collection's order).
fn index_order(index: &Index, documents: Vec<(u64, Stored)>) -> Vec<(u64, Stored)> {
    let descending: Vec<bool> = index
        .keys
        .iter()
        .map(|element| match element.map(|(_, value)| value) {
            Ok(RawBsonRef::Int32(value)) => value < 0,
            Ok(RawBsonRef::Int64(value)) => value < 0,
            Ok(RawBsonRef::Double(value)) => value < 0.0,
            _ => false,
        })
        .collect();
    let simple = mql::Collator::simple();
    let compare = |a: &[Bson], b: &[Bson]| {
        for (position, (a, b)) in a.iter().zip(b).enumerate() {
            let order = mql::compare::compare(a.into(), b.into(), &simple);
            let order = if descending.get(position).copied().unwrap_or(false) { order.reverse() } else { order };
            if order.is_ne() {
                return order;
            }
        }
        std::cmp::Ordering::Equal
    };
    let mut keyed: Vec<(Vec<Bson>, u64, Stored)> = documents
        .into_iter()
        .filter_map(|(record, document)| {
            let keys = index.keys_of(&document).ok()?;
            let first = keys.into_iter().min_by(|a, b| compare(a, b))?;
            Some((first, record, document))
        })
        .collect();
    keyed.sort_by(|a, b| compare(&a.0, &b.0).then(a.1.cmp(&b.1)));
    keyed.into_iter().map(|(_, record, document)| (record, document)).collect()
}

/// The collections of a database as a transaction or a read sees them, for `$lookup`.
struct StateCatalog<'s> {
    state: &'s State,
    database: &'s str,
    reader: Reader,
    options: &'s mql::Options,
    /// How many views deep the pipeline that reads through this catalog is (0: not a view's).
    depth: usize,
}

impl Catalog for StateCatalog<'_> {
    fn read(&self, collection: &str, read: &mut dyn FnMut(&[Doc<'_>]) -> mql::Result<()>) -> mql::Result<()> {
        let namespace = Namespace::new(self.database, collection);
        let (documents, _held) = views::read(self.state, &namespace, self.reader, self.options, self.depth)?;
        let docs: Vec<Doc<'_>> = documents.iter().map(|document| Doc::Raw(document)).collect();
        read(&docs)
    }

    fn read_indexed(
        &self,
        collection: &str,
        filter: &mql::filter::Filter,
        read: &mut dyn FnMut(&[Doc<'_>]) -> mql::Result<()>,
    ) -> mql::Result<bool> {
        // A collection's documents that an index finds, in its order (a view's go through its
        // pipeline, which no index of its source bounds).
        let namespace = Namespace::new(self.database, collection);
        let Some(found) = self.state.collection(&namespace).filter(|found| found.view.is_none()) else {
            return Ok(false);
        };
        let Some(candidates) = found.candidates(&filter.lookups()) else { return Ok(false) };
        let documents = found.read(&candidates, self.reader);
        let docs: Vec<Doc<'_>> = documents.iter().map(|(_, document)| Doc::Raw(document)).collect();
        read(&docs)?;
        Ok(true)
    }
}

/// An error of the query engine as MongoDB's (or, for what it does not implement,
/// [`ErrorKind::Unsupported`]).
fn engine_error(error: mql::Error) -> Error {
    let message = error.message().into_owned();
    match error {
        mql::Error::Server { code, .. } => Error::server(code, Some(code_name(code)), message),
        mql::Error::NotImplemented { .. } => Error::unsupported(message),
    }
}

/// What the in-memory backend does not implement, named.
pub(super) fn not_implemented(feature: impl fmt::Display) -> Error {
    Error::unsupported(format!(
        "bsonic's in-memory MongoDB does not implement {feature}; run this against a MongoDB server"
    ))
}

/// Refuses what is not a collation (as the driver refuses it) and a collation other than the
/// simple one, which is all the query engine compares with.
fn check_collation(collation: Option<&RawDocumentBuf>) -> Result<()> {
    match crate::backend::parse_collation(collation)? {
        Some(collation) if collation.locale != "simple" => {
            Err(not_implemented("collations other than the simple one ({\"locale\": \"simple\"})"))
        }
        _ => Ok(()),
    }
}

/// A document of the query engine as raw BSON.
fn raw(document: &bson::Document) -> Result<RawDocumentBuf> {
    RawDocumentBuf::try_from(document).map_err(|error| {
        Error::new(ErrorKind::Other, format!("internal error: a document could not be encoded: {error}"))
    })
}

/// The largest document a server stores (`maxBsonObjectSize`), which the driver checks each
/// document it inserts against.
const MAX_BSON_OBJECT_SIZE: usize = crate::validate::MAX_BSON_OBJECT_SIZE;

/// The refusal of a command whose documents to insert nest more than the server parses
/// (`depth::check_insert`, before anything is inserted), naming the first such document by its `_id`.
fn too_deep<'a>(documents: impl IntoIterator<Item = &'a RawDocument>) -> Option<Error> {
    documents.into_iter().find_map(|document| mql::depth::check_insert(Doc::Raw(document)).err()).map(engine_error)
}

/// The driver's refusal of an insert command whose documents, of these sizes, include one larger
/// than a server stores: it sends none of them. (A server refuses the larger documents of a
/// `bulkWrite`, replacements and updated documents itself.)
fn too_large(sizes: impl IntoIterator<Item = usize>) -> Option<Error> {
    let size = sizes.into_iter().find(|size| *size > MAX_BSON_OBJECT_SIZE)?;
    Some(Error::invalid_argument(format!(
        "insert document must be within {MAX_BSON_OBJECT_SIZE} bytes, but document provided is {size} bytes"
    )))
}

/// `document` with `_id` first, as MongoDB stores it.
fn id_first(document: RawDocumentBuf) -> RawDocumentBuf {
    let first_is_id = document.iter().next().is_none_or(|element| element.is_ok_and(|(key, _)| key.as_str() == "_id"));
    let Ok(Some(id)) = document.get("_id") else { return document };
    if first_is_id {
        return document;
    }
    let mut ordered = RawDocumentBuf::new();
    ordered.append(cstr!("_id"), RawBson::from(id));
    for (key, value) in document.iter().flatten() {
        if key.as_str() != "_id" {
            ordered.append(key, RawBson::from(value));
        }
    }
    ordered
}

/// Inserts `document` as a new record, refused as the server refuses an `_id` that is not valid
/// for storage (`fixDocumentForInsert`): an array, a regular expression, undefined, or a document
/// with `$`-prefixed fields but those of DBRefs.
fn insert(
    state: &mut State,
    namespace: &Namespace,
    document: &Stored,
    writer: Writer,
    version: mql::Version,
) -> Result<u64, Failure> {
    if let Err(error) = mql::update::check_insert_depth(document) {
        state.check_writer(writer)?;
        return Err(Failure::Refused(engine_error(error)));
    }
    if let Ok(Some(id)) = document.get("_id")
        && matches!(
            id,
            RawBsonRef::Document(_) | RawBsonRef::Array(_) | RawBsonRef::RegularExpression(_) | RawBsonRef::Undefined
        )
    {
        let checked = Bson::try_from(RawBson::from(id))
            .map_err(|error| Error::new(ErrorKind::InvalidArgument, error.to_string()))
            .and_then(|id| mql::update::check_insert_id(&id).map_err(engine_error));
        if let Err(error) = checked {
            state.check_writer(writer)?;
            return Err(Failure::Refused(error));
        }
    }
    if state.collection(namespace).is_none()
        && let Err(error) = namespaces::creates_buckets(namespace, version)
    {
        state.check_writer(writer)?;
        return Err(Failure::Refused(error));
    }
    if let Some(series) = timeseries::of(state, namespace) {
        let refusal = if writer == Writer::Direct {
            timeseries::check_insert(series, document)
        } else {
            Some(timeseries::in_transaction(namespace, "insert", version))
        };
        if let Some(error) = refusal {
            state.check_writer(writer)?;
            return Err(Failure::Refused(error));
        }
        if let Some(stored) = timeseries::stored(series, document) {
            return state.write(namespace, None, Some(Arc::new(stored)), writer);
        }
    }
    state.write(namespace, None, Some(Arc::clone(document)), writer)
}

/// The most documents MongoDB 8.0 inserts in one batch, and one oplog entry
/// (`internalInsertMaxBatchSize`).
const INSERT_BATCH_DOCUMENTS: usize = 500;

/// The size from which MongoDB 8.0 inserts the documents of a batch (`insertVectorMaxBytes`).
const INSERT_BATCH_BYTES: usize = 256 * 1024;

/// The end of the batch of inserts that starts at `start`, as MongoDB 8.0 writes them in one
/// storage transaction and oplog entry (`insertBatchAndHandleErrors`): documents are added until
/// there are 500, or they hold 256 KiB. `sizes` are those of the inserts from `start` on.
fn insert_batch_end(sizes: impl Iterator<Item = usize>, start: usize) -> usize {
    let (mut end, mut bytes) = (start, 0);
    for size in sizes {
        end += 1;
        bytes += size;
        if end - start >= INSERT_BATCH_DOCUMENTS || bytes >= INSERT_BATCH_BYTES {
            break;
        }
    }
    end
}

/// The most documents a delete of many documents deletes in one batch, and one oplog entry
/// (`batchedDeletesTargetBatchDocs`).
const DELETE_BATCH_DOCUMENTS: usize = 10;

/// The size of the documents from which a batch of deletes is written
/// (`batchedDeletesTargetStagedDocBytes`).
const DELETE_BATCH_BYTES: usize = 2 * 1024 * 1024;

/// Whether a write's refusal fails the whole command rather than as a write error: a transaction
/// that is gone (251), or a write MongoDB takes in no transaction (263).
fn command_level(error: &Error) -> bool {
    matches!(error.code, Some(251 | 263))
}

/// The `_id` of a stored document.
fn id_of(document: &RawDocument) -> Option<RawBson> {
    document.get("_id").ok().flatten().map(RawBson::from)
}

/// How `writer` writes for `session` (at once without one).
fn writer_of(state: &mut State, session: Option<&mut MemorySession>) -> Result<Writer> {
    match session {
        Some(session) => session.writer(state),
        None => Ok(Writer::Direct),
    }
}

/// What `session` reads (the latest versions without one).
fn reader_of(state: &mut State, session: Option<&mut MemorySession>) -> Result<Reader> {
    match session {
        Some(session) => session.reader(state),
        None => Ok(Reader::Latest),
    }
}

/// The step of a write that failed: a write error (statement `index` of a batch), a write
/// conflict, or a wait for a transaction.
fn refused<T>(failure: Failure, index: Option<usize>) -> Step<T> {
    match failure {
        Failure::Blocked(owner) => Step::Blocked(owner),
        Failure::Conflict => Step::Done(Err(write_conflict())),
        Failure::Refused(error) if command_level(&error) => Step::Done(Err(error)),
        Failure::Refused(error) => Step::Done(Err(as_write_error(error, index))),
    }
}

/// The step of a failed `findAndModify` write: a command error, a write conflict, or a wait.
fn refused_command<T>(failure: Failure) -> Step<T> {
    match failure {
        Failure::Blocked(owner) => Step::Blocked(owner),
        Failure::Conflict => Step::Done(Err(write_conflict())),
        Failure::Refused(error) => Step::Done(Err(error)),
    }
}

/// A closed connection, as the driver reports it, with the labels the driver adds.
fn network_error(situation: Situation) -> Error {
    let error =
        Error::new(ErrorKind::Network, "network error: the connection was closed (a fault of the in-memory MongoDB)");
    let mut labels = Vec::new();
    if situation.in_transaction {
        labels.push(TRANSIENT_TRANSACTION_ERROR);
    }
    if situation.retryable_write || situation.commit {
        labels.push(RETRYABLE_WRITE_ERROR);
    }
    error.with_labels(labels)
}

/// The labels MongoDB gives an error of `code`.
fn server_labels(code: i32, situation: Situation, write_concern: bool) -> Vec<&'static str> {
    let mut labels = Vec::new();
    let transient = TRANSIENT_CODES.contains(&code) && !(situation.commit && code == 251 && write_concern);
    if (situation.in_transaction || situation.commit) && transient && !write_concern {
        labels.push(TRANSIENT_TRANSACTION_ERROR);
    }
    if (situation.retryable_write || situation.commit) && RETRYABLE_CODES.contains(&code) {
        labels.push(RETRYABLE_WRITE_ERROR);
    }
    labels
}

/// The error of a fault's `errorCode`, as the driver reports the server's answer.
fn fault_error(fault: &Fault, code: i32, situation: Situation) -> Error {
    let name = code_name(code);
    let message = fault.message.clone().unwrap_or_else(|| FAIL_POINT_MESSAGE.to_owned());
    let error = if DUPLICATE_KEY_CODES.contains(&code) {
        Error::duplicate_key(None, None, None, None).with_code(code, Some(name))
    } else {
        Error::server(code, Some(name), message)
    };
    match &fault.error_labels {
        Some(labels) => error.with_labels(labels.iter().cloned()),
        None => error.with_labels(server_labels(code, situation, false)),
    }
}

/// The write concern error of a fault, after the write was applied.
fn write_concern_error(concern: &WriteConcernFault, situation: Situation, bulk: bool) -> Error {
    let message = match concern.message.as_deref() {
        Some(message) if !message.is_empty() => {
            format!("the write was not acknowledged as the write concern asks: {message}")
        }
        _ => "the write was not acknowledged as the write concern asks".to_owned(),
    };
    let labels = server_labels(concern.code, situation, true);
    let error = Error::new(ErrorKind::WriteConcern, message).with_code(concern.code, concern.code_name.clone());
    if bulk {
        let message = error.message.clone();
        Error::new(
            ErrorKind::BulkWrite {
                write_errors: Vec::new(),
                write_concern_error: Some(Box::new(error)),
                inserted: Vec::new(),
            },
            message,
        )
        .with_labels(labels)
    } else {
        error.with_labels(labels)
    }
}

/// Whether the client sends a command again after `error`, as the driver decides.
fn retries_after(error: &Error, retry: Retry) -> bool {
    match retry {
        Retry::Read => {
            error.kind == ErrorKind::Network || error.code.is_some_and(|code| RETRYABLE_CODES.contains(&code))
        }
        Retry::Write | Retry::Commit => error.kind == ErrorKind::Network || error.has_label(RETRYABLE_WRITE_ERROR),
        Retry::Never => false,
    }
}

/// Whether the driver labels a commit's error `UnknownTransactionCommitResult`: the commit may
/// have been applied.
fn unknown_commit_result(error: &Error) -> bool {
    if error.has_label(TRANSIENT_TRANSACTION_ERROR) {
        return false;
    }
    error.kind == ErrorKind::Network
        || error.has_label(RETRYABLE_WRITE_ERROR)
        || error.code.is_some_and(|code| matches!(code, 50 | 64 | 91))
}

/// Applies an update to a stored document: the updated document, with the delta the oplog
/// records of it when it records writes, or when `writer` is a transaction, which keeps its
/// changes for its commit (none for a change it records as a replacement).
fn apply_update(
    state: &mut State,
    update: &mql::update::Update,
    document: &RawDocument,
    writer: Writer,
) -> mql::Result<Option<(bson::Document, Option<RawDocumentBuf>)>> {
    let document = Doc::Raw(document).to_document();
    if writer == Writer::Direct && !state.oplog.recording() {
        return Ok(update.apply(&document, &mut state.update_clock)?.map(|updated| (updated, None)));
    }
    Ok(update.apply_logged(&document, &mut state.update_clock)?.map(|(updated, logged)| match logged {
        mql::update::Logged::Delta(delta) => (updated, Some(delta)),
        mql::update::Logged::Replacement => (updated, None),
    }))
}

/// The stages of a pipeline-style update as one array.
fn stages_of(pipeline: &[RawDocumentBuf]) -> RawArrayBuf {
    let mut stages = RawArrayBuf::new();
    for stage in pipeline {
        stages.push(stage.as_ref());
    }
    stages
}

/// What the server checks of an update's pipeline as it parses the command: an error of the
/// command, not of its statement.
fn check_pipeline(pipeline: &[RawDocumentBuf], options: &mql::Options) -> Result<()> {
    mql::update::Update::check_command(Value::Array(Arr::Raw(&stages_of(pipeline))), options).map_err(engine_error)
}

/// The update an [`UpdateRequest`] or a [`FindAndModifyRequest`] makes.
fn parse_update(
    update: &Update,
    array_filters: Option<&[RawDocumentBuf]>,
    many: bool,
    options: &mql::Options,
) -> Result<mql::update::Update> {
    match update {
        Update::Document(document) => {
            let filters: Vec<Doc<'_>> =
                array_filters.unwrap_or_default().iter().map(|filter| Doc::Raw(filter)).collect();
            mql::update::Update::parse(Value::Document(Doc::Raw(document)), &filters, many, options)
                .map_err(engine_error)
        }
        Update::Pipeline(pipeline) => {
            let stages = stages_of(pipeline);
            let filters: Vec<Doc<'_>> =
                array_filters.unwrap_or_default().iter().map(|filter| Doc::Raw(filter)).collect();
            mql::update::Update::parse(Value::Array(Arr::Raw(&stages)), &filters, many, options).map_err(engine_error)
        }
    }
}

/// A find of the documents a write changes: its filter, and for `findAndModify` its sort and
/// projection; at most one document unless `many`.
fn parse_write_find(
    filter: &RawDocument,
    sort: Option<&RawDocumentBuf>,
    projection: Option<&RawDocumentBuf>,
    many: bool,
    options: &mql::Options,
) -> Result<Find> {
    Find::parse(
        FindSpec {
            filter: Some(Doc::Raw(filter)),
            sort: sort.map(|sort| Doc::Raw(sort)),
            projection: projection.map(|projection| Doc::Raw(projection)),
            skip: None,
            limit: if many { None } else { Some(1) },
        },
        options,
    )
    .map_err(engine_error)
}

/// Refuses the filter of an upsert that holds `$expr`, as the server does whether or not a
/// document matches.
fn check_upsert_filter(filter: &RawDocument, upsert: bool, options: &mql::Options) -> Result<()> {
    if upsert {
        mql::filter::Filter::parse_upsert(Doc::Raw(filter), options).map_err(engine_error)?;
    }
    Ok(())
}

/// What an update did so far: it goes on where it was after waiting for a transaction.
#[derive(Debug, Default)]
struct Progress {
    /// The records it matched (and changed, or found unchanged).
    done: std::collections::BTreeSet<u64>,
    matched: u64,
    modified: u64,
}

/// A new `_id` for an upserted document.
fn new_id() -> Bson {
    Bson::ObjectId(bson::oid::ObjectId::from_bytes(crate::oid::generate()))
}

impl MemoryBackend {
    /// The refusal of an update of the time series collection `namespace` (`update` is `None`
    /// for a replacement): a write error (72), or in a transaction the command's (263).
    #[allow(clippy::too_many_arguments)]
    fn timeseries_update(
        &self,
        state: &State,
        session: Option<&MemorySession>,
        namespace: &Namespace,
        filter: &RawDocument,
        update: Option<&Update>,
        many: bool,
        upsert: bool,
        sent_for_retry: bool,
    ) -> Option<Error> {
        let series = timeseries::of(state, namespace)?;
        let in_transaction = session.is_some_and(MemorySession::in_transaction_now);
        // `sent_for_retry`: not in a bulk write that holds a write of many documents, which the
        // client does not retry.
        let retryable = sent_for_retry
            && self.retry_writes
            && self.store.options.topology != Topology::Standalone
            && !in_transaction;
        let version = self.engine().version;
        if let Some(error) = timeseries::check_update(series, filter, update, many, upsert, retryable, version) {
            return Some(as_write_error(error, None));
        }
        in_transaction.then(|| timeseries::in_transaction(namespace, "update", version))
    }

    /// The refusal of a delete of many documents of the time series collection `namespace` in a
    /// transaction (263).
    fn timeseries_delete(
        &self,
        state: &State,
        session: Option<&MemorySession>,
        namespace: &Namespace,
        many: bool,
    ) -> Option<Error> {
        timeseries::of(state, namespace)?;
        (many && session.is_some_and(MemorySession::in_transaction_now))
            .then(|| timeseries::in_transaction(namespace, "delete", self.engine().version))
    }
}

impl MemoryBackend {
    /// An `update` statement: the first matching document (every one when `many`) changed by
    /// `update`, or the upsert's document inserted when none matches.
    #[allow(clippy::too_many_arguments)]
    fn update_documents(
        &self,
        state: &mut State,
        session: Option<&mut MemorySession>,
        namespace: &Namespace,
        find: &Find,
        update: &mql::update::Update,
        request_upsert: bool,
        many: bool,
        hint: Option<&Hint>,
        progress: &mut Progress,
    ) -> Step<UpdateOutput> {
        let writer = match writer_of(state, session) {
            Ok(writer) => writer,
            Err(error) => return Step::Done(Err(error)),
        };
        let found = match self.select(state, namespace, find, hint, writer.reader(), Query::Other) {
            Ok(found) => found,
            Err(error) => return Step::Done(Err(as_write_error(error, None))),
        };
        for (record, document) in found {
            if progress.done.contains(&record) {
                continue;
            }
            let updated = match apply_update(state, update, &document, writer) {
                Ok(updated) => updated,
                Err(error) => return Step::Done(Err(as_write_error(engine_error(error), None))),
            };
            if let Some((updated, delta)) = updated {
                let updated = match raw(&updated) {
                    Ok(updated) => updated,
                    Err(error) => return Step::Done(Err(error)),
                };
                if let Err(failure) =
                    state.write_logged(namespace, Some(record), Some(Arc::new(updated)), writer, delta)
                {
                    return refused(failure, None);
                }
                progress.modified += 1;
            }
            progress.done.insert(record);
            progress.matched += 1;
            if !many {
                break;
            }
        }
        if progress.matched > 0 || !request_upsert {
            return Step::Done(Ok(UpdateOutput {
                matched_count: progress.matched,
                modified_count: progress.modified,
                upserted_id: None,
            }));
        }
        let inserted = match update.upsert(find.filter(), &mut state.update_clock, new_id) {
            Ok(inserted) => inserted,
            Err(error) => return Step::Done(Err(as_write_error(engine_error(error), None))),
        };
        let inserted = match raw(&inserted) {
            Ok(inserted) => inserted,
            Err(error) => return Step::Done(Err(error)),
        };
        let upserted_id = id_of(&inserted);
        if state.collection(namespace).is_none()
            && let Err(error) = namespaces::creates_buckets(namespace, self.engine().version)
        {
            return Step::Done(Err(as_write_error(error, None)));
        }
        match state.write(namespace, None, Some(Arc::new(inserted)), writer) {
            Ok(_) => Step::Done(Ok(UpdateOutput { matched_count: 0, modified_count: 0, upserted_id })),
            Err(failure) => refused(failure, None),
        }
    }
}

impl MemoryBackend {
    /// A `delete` statement: the first matching document (every one when `many`) deleted.
    /// `deleted` counts what it deleted so far, across waits for transactions.
    #[allow(clippy::too_many_arguments)]
    fn delete_documents(
        &self,
        state: &mut State,
        session: Option<&mut MemorySession>,
        namespace: &Namespace,
        find: &Find,
        many: bool,
        hint: Option<&Hint>,
        deleted: &mut u64,
    ) -> Step<u64> {
        let writer = match writer_of(state, session) {
            Ok(writer) => writer,
            Err(error) => return Step::Done(Err(error)),
        };
        if !many && *deleted > 0 {
            return Step::Done(Ok(*deleted));
        }
        let found = match self.select(state, namespace, find, hint, writer.reader(), Query::Other) {
            Ok(found) => found,
            Err(error) => return Step::Done(Err(as_write_error(error, None))),
        };
        // A delete of many documents deletes them in batches, each one oplog entry, but on a
        // collection that keeps pre-images (`BatchedDeleteStage`; its limit on the time a batch
        // takes, 5 ms, is left out).
        let batched = many
            && writer == Writer::Direct
            && found.len() > 1
            && state.collection(namespace).is_some_and(|collection| !collection.images);
        let (mut in_batch, mut batch_bytes) = (0, 0);
        for (record, document) in found {
            if batched && in_batch == 0 {
                state.begin_group();
            }
            if let Err(failure) = state.write(namespace, Some(record), None, writer) {
                state.split_group();
                return refused(failure, None);
            }
            *deleted += 1;
            if !many {
                break;
            }
            in_batch += 1;
            batch_bytes += document.as_bytes().len();
            if in_batch >= DELETE_BATCH_DOCUMENTS || batch_bytes >= DELETE_BATCH_BYTES {
                state.end_group(true);
                (in_batch, batch_bytes) = (0, 0);
            }
        }
        state.end_group(true);
        Step::Done(Ok(*deleted))
    }

    /// A write of a `bulkWrite`, parsed as the `insert`, `update` and `delete` commands parse it.
    fn plan(&self, model: &WriteModel) -> Result<Planned> {
        let engine = self.engine();
        match model {
            WriteModel::Insert(document) => {
                mql::depth::check_insert(Doc::Raw(document)).map_err(engine_error)?;
                Ok(Planned::Insert(Arc::new(id_first(document.clone()))))
            }
            WriteModel::Update(request) => {
                check_collation(request.options.collation.as_ref())?;
                // The server parses the update before the query.
                let update = parse_update(&request.update, request.array_filters.as_deref(), request.many, engine)
                    .map_err(|error| as_write_error(error, None))?;
                let find = parse_write_find(&request.filter, None, None, request.many, engine)
                    .and_then(|find| check_upsert_filter(&request.filter, request.upsert, engine).map(|()| find))
                    .map_err(|error| as_write_error(error, None))?;
                Ok(Planned::Update { find, update })
            }
            WriteModel::Replace(request) => {
                check_collation(request.options.collation.as_ref())?;
                let update = mql::update::Update::replacement(Doc::Raw(&request.replacement), engine)
                    .map_err(|error| as_write_error(engine_error(error), None))?;
                let find = parse_write_find(&request.filter, None, None, false, engine)
                    .and_then(|find| check_upsert_filter(&request.filter, request.upsert, engine).map(|()| find))
                    .map_err(|error| as_write_error(error, None))?;
                Ok(Planned::Update { find, update })
            }
            WriteModel::Delete(request) => {
                check_collation(request.options.collation.as_ref())?;
                let find = parse_write_find(&request.filter, None, None, request.many, engine)
                    .map_err(|error| as_write_error(error, None))?;
                Ok(Planned::Delete(find))
            }
        }
    }
}

/// A write of a `bulkWrite`, parsed.
enum Planned {
    /// The document to insert.
    Insert(Stored),
    /// An update or a replacement: the documents it changes, and how.
    Update { find: Find, update: mql::update::Update },
    /// A deletion: the documents it deletes.
    Delete(Find),
}

/// A duplicate key error as the driver reports it for an insert and for a write of a
/// `bulkWrite`: with the name of the index, but not its key pattern and the key, since the driver
/// does not keep the server's reply for them.
fn named_only(error: Error) -> Error {
    let ErrorKind::DuplicateKey { index, index_name, .. } = &error.kind else { return error };
    let mut named = Error::duplicate_key(*index, index_name.clone(), None, None);
    named.code = error.code;
    named.code_name = error.code_name.clone();
    named.labels = error.labels.clone();
    named.details = error.details.clone();
    named.operation = error.operation;
    named
}

/// The commands that take no part in transactions, which MongoDB 7.0 and 8.0 refuse in one with
/// 263 "Cannot run '<name>' in a multi-document transaction." (probed on 7.0.48 and 8.0.38).
const NOT_IN_TRANSACTIONS: &[&str] = &[
    "analyze",
    "cloneCollectionAsCapped",
    "collMod",
    "collStats",
    "compact",
    "convertToCapped",
    "currentOp",
    "dataSize",
    "dbHash",
    "dbStats",
    "drop",
    "dropDatabase",
    "dropIndexes",
    "endSessions",
    "explain",
    "fsync",
    "getCmdLineOpts",
    "getDefaultRWConcern",
    "getLog",
    "getParameter",
    "hostInfo",
    "killOp",
    "listCollections",
    "listDatabases",
    "listIndexes",
    "lockInfo",
    "logout",
    "mapReduce",
    "profile",
    "reIndex",
    "refreshSessions",
    "renameCollection",
    "replSetGetStatus",
    "serverStatus",
    "setParameter",
    "startSession",
    "top",
    "usersInfo",
    "validate",
];

/// The commands that MongoDB 7.0 and 8.0 refuse in a transaction with 263 "This command is not
/// supported in transactions" (9.0 words `buildInfo`'s as [`NOT_IN_TRANSACTIONS`]').
const NOT_SUPPORTED_IN_TRANSACTIONS: &[&str] = &[
    "buildInfo",
    "buildinfo",
    "configureFailPoint",
    "connectionStatus",
    "hello",
    "isMaster",
    "ismaster",
    "listCommands",
    "ping",
];

/// A server's refusal of the command `name` in a transaction whose read concern level is
/// `read_concern`, before any other check (as MongoDB 7.0.48 and 8.0.38 refuse it):
///
/// * commands that take no part in transactions (263, [`NOT_IN_TRANSACTIONS`] and
///   [`NOT_SUPPORTED_IN_TRANSACTIONS`]; `count` with a hint of what to run instead, and
///   `whatsmyuri` as the first list on 8.0 and the second on 7.0). The transaction goes on;
/// * `create` and `createIndexes` in a transaction whose read concern is not `local` (72, the
///   level as the client gave it, which a client always sends with the transaction's first
///   command). This aborts the transaction.
fn in_a_transaction(name: &str, read_concern: Option<&str>, version: mql::Version) -> Option<namespaces::Refusal> {
    let not_supported = |message: String| {
        Some(namespaces::Refusal { error: Error::server(263, Some(code_name(263)), message), aborts: false })
    };
    let cannot_run = || not_supported(format!("Cannot run '{name}' in a multi-document transaction."));
    let unsupported = || not_supported("This command is not supported in transactions".to_owned());
    match name {
        "count" => not_supported(
            "Cannot run 'count' in a multi-document transaction. Please see \
             http://dochub.mongodb.org/core/transaction-count for a recommended alternative."
                .to_owned(),
        ),
        "whatsmyuri" if version >= mql::Version::V8_0 => cannot_run(),
        "whatsmyuri" => unsupported(),
        _ if NOT_IN_TRANSACTIONS.contains(&name) => cannot_run(),
        _ if NOT_SUPPORTED_IN_TRANSACTIONS.contains(&name) => unsupported(),
        "create" | "createIndexes" => {
            let level = read_concern.filter(|level| *level != "local")?;
            let message = format!(
                "Command {name} does not support this transaction's {{ readConcern: {{ level: \"{level}\", \
                 provenance: \"clientSupplied\" }} }} :: caused by :: read concern not supported"
            );
            Some(namespaces::Refusal { error: Error::server(72, Some(code_name(72)), message), aborts: true })
        }
        _ => None,
    }
}

/// The stages that MongoDB 7.0 and 8.0 do not run in a transaction at the top of a pipeline:
/// 263 "Operation not permitted in transaction" (MongoDB 8.0 adds those of Atlas Search,
/// which 7.0 refuses outside Atlas first).
const STAGES_NOT_PERMITTED: &[&str] =
    &["$changeStream", "$currentOp", "$listLocalSessions", "$listSampledQueries", "$planCacheStats", "$queryStats"];
const STAGES_NOT_PERMITTED_8_0: &[&str] =
    &["$listSearchIndexes", "$querySettings", "$search", "$searchMeta", "$vectorSearch"];

/// A server's refusal, in a transaction, of an aggregation whose pipeline is `stages`, as
/// MongoDB 7.0.48 and 8.0.38 refuse it once every stage passed the lite parse (a pipeline that
/// does not, `None`, is refused as it parses): in this order, a stage of
/// [`STAGES_NOT_PERMITTED`] at the top, `$out` or `$merge` anywhere (in the pipelines of
/// `$lookup` and `$facet` too), and `$collStats`, `$indexStats` or `$listCatalog` as the first
/// stage of the pipeline or of a `$lookup`'s or `$unionWith`'s (where it may be; elsewhere the
/// server refuses its place, 40602). Each aborts the transaction.
fn stages_in_a_transaction(stages: &RawArray, options: &mql::Options) -> Option<namespaces::Refusal> {
    let refusal = |message: String| {
        Some(namespaces::Refusal { error: Error::server(263, Some(code_name(263)), message), aborts: true })
    };
    let top = parsed_stages(stages, options)?;
    if let Some((name, _)) = top.iter().find(|(name, _)| {
        STAGES_NOT_PERMITTED.contains(name)
            || (options.version >= mql::Version::V8_0 && STAGES_NOT_PERMITTED_8_0.contains(name))
    }) {
        return refusal(format!(
            "Operation not permitted in transaction :: caused by :: Aggregation stage {name} cannot run within a \
             multi-document transaction."
        ));
    }
    if let Some(name) = writing_stage(&top, options) {
        return refusal(format!("{name} cannot be used in a transaction"));
    }
    if let Some(name) = first_statistics_stage(&top, options) {
        return refusal(format!("Stage not supported inside of a multi-document transaction: {name}"));
    }
    None
}

/// The stages of a pipeline by name, each with its value: `None` unless each is a document of one
/// field that names a stage the server knows.
fn parsed_stages<'a>(stages: &'a RawArray, options: &mql::Options) -> Option<Vec<(&'a str, RawBsonRef<'a>)>> {
    stages
        .into_iter()
        .map(|stage| {
            let RawBsonRef::Document(stage) = stage.ok()? else { return None };
            let mut fields = stage.iter();
            let (Some(Ok((name, value))), None) = (fields.next(), fields.next()) else { return None };
            // `$out` and `$merge` take a name or a document (else 14, as they parse).
            let writes = matches!(name.as_str(), "$out" | "$merge");
            if writes && !matches!(value, RawBsonRef::String(_) | RawBsonRef::Document(_)) {
                return None;
            }
            mql::pipeline::is_known_stage(name.as_str(), options).then_some((name.as_str(), value))
        })
        .collect()
}

/// The pipelines inside a stage that the server parses with it: a `$lookup`'s or `$unionWith`'s
/// `pipeline`, and a `$facet`'s.
fn inner_pipelines<'a>(name: &str, value: RawBsonRef<'a>) -> Vec<&'a RawArray> {
    let RawBsonRef::Document(spec) = value else { return Vec::new() };
    match name {
        "$lookup" | "$unionWith" => match spec.get("pipeline") {
            Ok(Some(RawBsonRef::Array(pipeline))) => vec![pipeline],
            _ => Vec::new(),
        },
        "$facet" => spec
            .iter()
            .filter_map(|field| match field {
                Ok((_, RawBsonRef::Array(pipeline))) => Some(pipeline),
                _ => None,
            })
            .collect(),
        _ => Vec::new(),
    }
}

/// The first `$out` or `$merge` of a pipeline, its inner pipelines' included.
fn writing_stage(stages: &[(&str, RawBsonRef<'_>)], options: &mql::Options) -> Option<String> {
    stages.iter().find_map(|(name, value)| {
        if matches!(*name, "$out" | "$merge") {
            return Some((*name).to_owned());
        }
        let inner = inner_pipelines(name, *value);
        inner.into_iter().find_map(|pipeline| writing_stage(&parsed_stages(pipeline, options)?, options))
    })
}

/// `$collStats`, `$indexStats` or `$listCatalog` first in a pipeline, or in the pipeline of a
/// `$lookup` or a `$unionWith` in it.
fn first_statistics_stage(stages: &[(&str, RawBsonRef<'_>)], options: &mql::Options) -> Option<String> {
    let statistics = |name: &str| matches!(name, "$collStats" | "$indexStats" | "$listCatalog");
    if let Some((name, _)) = stages.first()
        && statistics(name)
    {
        return Some((*name).to_owned());
    }
    stages.iter().filter(|(name, _)| matches!(*name, "$lookup" | "$unionWith")).find_map(|(name, value)| {
        let inner = inner_pipelines(name, *value);
        inner.into_iter().find_map(|pipeline| first_statistics_stage(&parsed_stages(pipeline, options)?, options))
    })
}

/// Whether MongoDB refuses a command with `error` as it parses it, before the command runs in
/// the session's transaction (which a failure then leaves as a fail point does): a pipeline stage
/// that is not one, or that it does not know (checked on 8.0.38).
fn refused_as_parsed(error: &Error) -> bool {
    error.kind == ErrorKind::Command && matches!(error.code, Some(40323 | 40324))
}

/// Whether an error refuses a write rather than the command it is in.
fn is_write_error(error: &Error) -> bool {
    matches!(error.kind, ErrorKind::Write { .. } | ErrorKind::DuplicateKey { .. })
}

/// A write error at `position` in a bulk write.
fn at_position(mut error: Error, position: usize) -> Error {
    match &mut error.kind {
        ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => *index = Some(position),
        _ => {}
    }
    error
}

/// An error of an update or a delete of a `bulkWrite` as it ran (not as it was parsed), which
/// MongoDB 8.0 reports as its plan executor's: "Plan executor error during update :: caused by
/// :: ...". Duplicate keys keep bsonic's message, which names no value.
fn ran(statement: &str, mut error: Error) -> Error {
    if matches!(error.kind, ErrorKind::Write { .. }) {
        error.message = format!("Plan executor error during {statement} :: caused by :: {}", error.message);
    }
    error
}

#[async_trait]
impl Backend for MemoryBackend {
    fn name(&self) -> &'static str {
        "memory"
    }

    /// One copy of the data serves every read preference and read concern (but those a
    /// standalone server refuses); a write concern decides what the deployment answers a write
    /// with.
    fn with_concerns(&self, concerns: &Concerns) -> Result<Option<Arc<dyn Backend>>> {
        if concerns.write_concern.is_none() && concerns.read_concern.is_none() {
            return Ok(None);
        }
        Ok(Some(Arc::new(MemoryBackend {
            write_concern: concerns.write_concern.clone().or_else(|| self.write_concern.clone()),
            read_concern: concerns.read_concern.clone().or_else(|| self.read_concern.clone()),
            ..self.clone()
        })))
    }

    async fn server_version(&self) -> Result<ServerVersion> {
        if self.closed.load(Ordering::Acquire) {
            return Err(Error::shutdown());
        }
        Ok(self.store.options.server_version)
    }

    async fn start_session(&self, options: SessionOptions) -> Result<Box<dyn SessionPort>> {
        if options.snapshot == Some(true) && self.store.options.topology == Topology::Standalone {
            return Err(Error::standalone_snapshot());
        }
        Ok(Box::new(MemorySession::new(Arc::clone(&self.store), options, self.clone())))
    }

    async fn command(
        &self,
        database: &str,
        command: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawDocumentBuf> {
        let session = self.session(session)?;
        utf8::check(&command)?;
        commands::run(self, database, &command, session).await
    }

    async fn list_database_names(&self) -> Result<Vec<String>> {
        let command = Command::read("listDatabases", None, Retry::Read);
        self.run(command, None, |state, _| {
            Step::Done(Ok(state
                .databases
                .iter()
                .filter(|(_, database)| !database.is_empty())
                .map(|(name, _)| name.clone())
                .collect()))
        })
        .await
    }

    async fn drop_database(&self, database: &str) -> Result<()> {
        let command = self.write_command("dropDatabase", None, Retry::Never);
        let store = &self.store;
        self.run(command, None, |state, _| {
            state.drop_database(database);
            store.changed.notify_waiters();
            Step::Done(Ok(()))
        })
        .await
    }

    async fn list_collection_names(&self, database: &str) -> Result<Vec<String>> {
        let command = Command::read("listCollections", None, Retry::Read);
        self.run(command, None, |state, _| {
            Step::Done(Ok(commands::listed(state, database, true).into_iter().map(|(name, _)| name).collect()))
        })
        .await
    }

    async fn insert_one(
        &self,
        namespace: &Namespace,
        document: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()> {
        let session = self.session(session)?;
        utf8::check(&document)?;
        let document: Stored = Arc::new(id_first(document));
        let oversized = too_large([document.as_bytes().len()]).or_else(|| too_deep([&**document]));
        let mut command = self.write_command("insert", Some(namespace), Retry::Write);
        command.refused = oversized.as_ref();
        self.run(command, session, |state, session| {
            let writer = match writer_of(state, session) {
                Ok(writer) => writer,
                Err(error) => return Step::Done(Err(error)),
            };
            match insert(state, namespace, &document, writer, self.engine().version) {
                Ok(_) => Step::Done(Ok(())),
                Err(Failure::Refused(error)) if !command_level(&error) => {
                    Step::Done(Err(as_write_error(named_only(error), None)))
                }
                Err(failure) => refused(failure, None),
            }
        })
        .await
    }

    async fn insert_many(
        &self,
        namespace: &Namespace,
        documents: Vec<RawDocumentBuf>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()> {
        let session = self.session(session)?;
        utf8::check(&documents)?;
        let documents: Vec<Stored> = documents.into_iter().map(|document| Arc::new(id_first(document))).collect();
        let oversized = too_large(documents.iter().map(|document| document.as_bytes().len()))
            .or_else(|| too_deep(documents.iter().map(|document| &***document)));
        let mut command = self.write_command("insert", Some(namespace), Retry::Write);
        command.bulk = true;
        command.refused = oversized.as_ref();
        // Where the insert is, across waits for transactions, and the documents refused so far.
        let mut next = 0;
        let mut write_errors: Vec<Error> = Vec::new();
        let version = self.engine().version;
        self.run(command, session, |state, session| {
            let writer = match writer_of(state, session) {
                Ok(writer) => writer,
                Err(error) => return Step::Done(Err(error)),
            };
            // MongoDB 8.0 writes each batch of the documents in one oplog entry.
            let grouped = writer == Writer::Direct && version >= mql::Version::V8_0;
            let mut batch_end = next;
            while next < documents.len() {
                if grouped && next == batch_end {
                    batch_end =
                        insert_batch_end(documents[next..].iter().map(|document| document.as_bytes().len()), next);
                    state.begin_group();
                }
                match insert(state, namespace, &documents[next], writer, version) {
                    Ok(_) if next + 1 == batch_end => state.end_group(false),
                    Ok(_) => {}
                    Err(Failure::Refused(error)) if !command_level(&error) => {
                        state.split_group();
                        write_errors.push(as_write_error(named_only(error), Some(next)));
                        // In a transaction, the first error aborts it.
                        if ordered || writer != Writer::Direct {
                            next = documents.len();
                            break;
                        }
                    }
                    Err(failure) => return refused(failure, Some(next)),
                }
                next += 1;
            }
            if write_errors.is_empty() {
                return Step::Done(Ok(()));
            }
            let write_errors = std::mem::take(&mut write_errors);
            let message = match write_errors.len() {
                1 => format!("1 document was refused: {}", write_errors[0].message),
                count => format!("{count} documents were refused; the first: {}", write_errors[0].message),
            };
            Step::Done(Err(Error::new(
                ErrorKind::BulkWrite { write_errors, write_concern_error: None, inserted: Vec::new() },
                message,
            )))
        })
        .await
    }

    async fn find(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let limit = request.limit.unwrap_or(0);
        let single_batch = limit < 0;
        let parsed = check_collation(request.options.collation.as_ref()).and_then(|()| {
            Find::parse(
                FindSpec {
                    filter: Some(Doc::Raw(&request.filter)),
                    sort: request.sort.as_deref().map(Doc::Raw),
                    projection: request.projection.as_deref().map(Doc::Raw),
                    skip: request.skip,
                    limit: Some(limit.unsigned_abs()),
                },
                self.engine(),
            )
            .map(|find| if request.allow_disk_use == Some(false) { find.without_disk_use() } else { find })
            .map_err(engine_error)
        });
        let mut command = Command::read("find", Some(namespace), Retry::Read);
        command.max_time = request.max_time;
        command.read_concern = self.read_concern.as_deref();
        let found = self
            .run(command, session, |state, session| {
                let find = match &parsed {
                    Ok(find) => find,
                    Err(error) => return Step::Done(Err(error.clone())),
                };
                // A find of a view is an aggregation of its source, whose projection is a `$project`.
                let of_view;
                let find = match (state.view(namespace), request.projection.as_deref()) {
                    (Some(_), Some(projection)) => {
                        let spec = FindSpec {
                            filter: Some(Doc::Raw(&request.filter)),
                            sort: request.sort.as_deref().map(Doc::Raw),
                            projection: Some(Doc::Raw(projection)),
                            skip: request.skip,
                            limit: Some(limit.unsigned_abs()),
                        };
                        match Find::parse_of_view(spec, self.engine()) {
                            Ok(parsed) => {
                                of_view = parsed;
                                &of_view
                            }
                            Err(error) => return Step::Done(Err(engine_error(error))),
                        }
                    }
                    _ => find,
                };
                let reader = match reader_of(state, session) {
                    Ok(reader) => reader,
                    Err(error) => return Step::Done(Err(error)),
                };
                let found = self.select(state, namespace, find, request.options.hint.as_ref(), reader, Query::Find);
                let found = found.and_then(|found| {
                    self.project(find, namespace, found.into_iter().map(|(_, document)| document).collect())
                });
                Step::Done(match found {
                    Ok(found) if state.view(namespace).is_some() => view_results(found, request.batch_size),
                    found => found.map(|found| (found, None)),
                })
            })
            .await?;
        let (found, error) = found;
        if let Some(error) = error {
            return Ok(cursor::page(self, namespace, found, request.batch_size, Some(error)));
        }
        let batch_size = if single_batch { None } else { request.batch_size };
        if single_batch {
            let mut array = RawArrayBuf::new();
            for document in &found {
                array.push(document.as_ref().as_ref());
            }
            return Ok(CursorPage { batch: Batch::new(array), cursor: None });
        }
        Ok(cursor::page(self, namespace, found, batch_size, None))
    }

    async fn find_one(
        &self,
        namespace: &Namespace,
        mut request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>> {
        request.limit = Some(-1);
        request.batch_size = None;
        let page = self.find(namespace, request, session).await?;
        let documents = page.batch.documents()?;
        match documents.into_iter().next() {
            Some(document) => {
                let document = document.ok().and_then(|document| document.as_document()).ok_or_else(|| {
                    Error::new(ErrorKind::InvalidResponse, "a batch held a value that is not a document")
                })?;
                Ok(Some(document.to_owned()))
            }
            None => Ok(None),
        }
    }

    async fn update(
        &self,
        namespace: &Namespace,
        request: UpdateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let engine = self.engine();
        // The lite parse of a pipeline's stages fails the command, not the statement.
        if let Update::Pipeline(stages) = &request.update {
            check_pipeline(stages, engine)?;
        }
        // The server parses the update before the query.
        let parsed = check_collation(request.options.collation.as_ref())
            .and_then(|()| parse_update(&request.update, request.array_filters.as_deref(), request.many, engine))
            .and_then(|update| {
                let find = parse_write_find(&request.filter, None, None, request.many, engine)?;
                check_upsert_filter(&request.filter, request.upsert, engine)?;
                Ok((find, update))
            })
            .map_err(|error| as_write_error(error, None));
        let retry = if request.many { Retry::Never } else { Retry::Write };
        let command = self.write_command("update", Some(namespace), retry);
        let mut progress = Progress::default();
        self.run(command, session, |state, session| {
            let (filter, many, upsert) = (&request.filter, request.many, request.upsert);
            let changes = Some(&request.update);
            // A time series collection's refusals come before the errors of parsing the statement.
            let refused =
                self.timeseries_update(state, session.as_deref(), namespace, filter, changes, many, upsert, true);
            let (find, update) = match (&parsed, refused) {
                (_, Some(error)) => return Step::Done(Err(error)),
                (Ok(parsed), None) => parsed,
                (Err(error), None) => return Step::Done(Err(error.clone())),
            };
            self.update_documents(
                state,
                session,
                namespace,
                find,
                update,
                request.upsert,
                request.many,
                request.options.hint.as_ref(),
                &mut progress,
            )
        })
        .await
    }

    async fn replace_one(
        &self,
        namespace: &Namespace,
        request: ReplaceRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let engine = self.engine();
        let parsed = check_collation(request.options.collation.as_ref())
            .and_then(|()| {
                mql::update::Update::replacement(Doc::Raw(&request.replacement), engine).map_err(engine_error)
            })
            .and_then(|update| {
                let find = parse_write_find(&request.filter, None, None, false, engine)?;
                check_upsert_filter(&request.filter, request.upsert, engine)?;
                Ok((find, update))
            })
            .map_err(|error| as_write_error(error, None));
        let command = self.write_command("update", Some(namespace), Retry::Write);
        let mut progress = Progress::default();
        self.run(command, session, |state, session| {
            let filter = &request.filter;
            let refused =
                self.timeseries_update(state, session.as_deref(), namespace, filter, None, false, request.upsert, true);
            let (find, update) = match (&parsed, refused) {
                (_, Some(error)) => return Step::Done(Err(error)),
                (Ok(parsed), None) => parsed,
                (Err(error), None) => return Step::Done(Err(error.clone())),
            };
            self.update_documents(
                state,
                session,
                namespace,
                find,
                update,
                request.upsert,
                false,
                request.options.hint.as_ref(),
                &mut progress,
            )
        })
        .await
    }

    async fn delete(
        &self,
        namespace: &Namespace,
        request: DeleteRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let parsed = check_collation(request.options.collation.as_ref())
            .and_then(|()| parse_write_find(&request.filter, None, None, request.many, self.engine()))
            .map_err(|error| as_write_error(error, None));
        let retry = if request.many { Retry::Never } else { Retry::Write };
        let command = self.write_command("delete", Some(namespace), retry);
        let mut deleted: u64 = 0;
        self.run(command, session, |state, session| {
            let find = match &parsed {
                Ok(find) => find,
                Err(error) => return Step::Done(Err(error.clone())),
            };
            let hint = request.options.hint.as_ref();
            if let Some(error) = self.timeseries_delete(state, session.as_deref(), namespace, request.many) {
                return Step::Done(Err(error));
            }
            self.delete_documents(state, session, namespace, find, request.many, hint, &mut deleted)
        })
        .await
    }

    async fn bulk_write(
        &self,
        writes: Vec<Write>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<BulkWriteOutput> {
        let session = self.session(session)?;
        utf8::check(&writes)?;
        let count = writes.len();
        // Each write is parsed as the server parses it when its turn comes: an error of one is its
        // outcome. What the in-memory MongoDB does not implement refuses the whole bulk write
        // before any write is applied.
        let planned: Vec<Result<Planned>> = writes.iter().map(|write| self.plan(&write.model)).collect();
        let refusal = planned.iter().find_map(|plan| plan.as_ref().err().filter(|error| !is_write_error(error)));
        // Writes of several documents make the command one that the client does not retry.
        let multi = writes.iter().any(|write| match &write.model {
            WriteModel::Update(request) => request.many,
            WriteModel::Delete(request) => request.many,
            WriteModel::Insert(_) | WriteModel::Replace(_) => false,
        });
        // Faults that name a database or a collection apply when every write goes to it.
        let shared = writes
            .first()
            .map(|write| &write.namespace)
            .filter(|first| writes.iter().all(|write| write.namespace == **first));
        let mut command = self.write_command("bulkWrite", shared, if multi { Retry::Never } else { Retry::Write });
        let named: Vec<&Namespace> = writes.iter().map(|write| &write.namespace).collect();
        command.namespaces = &named;
        let version = self.engine().version;
        let mut outcomes = vec![WriteOutcome::NotSent; count];
        // Where the bulk write is, across waits for transactions: the next write, and what the
        // current one did so far.
        let mut next = 0;
        let mut progress = Progress::default();
        let mut deleted: u64 = 0;
        // What the in-memory MongoDB does not implement, found as a write ran (a regular
        // expression past its backtracking limit): that write is not sent.
        let mut stopped: Option<Error> = None;
        let answered = self
            .run(command, session, |state, mut session| {
                // Refused as the command runs, so that in a transaction the failure aborts it.
                if let Some(error) = refusal {
                    return Step::Done(Err(error.clone()));
                }
                // MongoDB 8.0 writes each batch of consecutive inserts into a collection in one
                // oplog entry.
                let mut batch_end = next;
                while next < count {
                    let Write { namespace, model } = &writes[next];
                    let writer = match writer_of(state, session.as_deref_mut()) {
                        Ok(writer) => writer,
                        Err(error) => return Step::Done(Err(error)),
                    };
                    let outcome = match (&planned[next], model) {
                        // A time series collection's refusals come before the errors of parsing.
                        (Err(error), WriteModel::Update(request)) => Err(self
                            .timeseries_update(
                                state,
                                session.as_deref(),
                                namespace,
                                &request.filter,
                                Some(&request.update),
                                request.many,
                                request.upsert,
                                !multi,
                            )
                            .unwrap_or_else(|| error.clone())),
                        (Err(error), WriteModel::Replace(request)) => Err(self
                            .timeseries_update(
                                state,
                                session.as_deref(),
                                namespace,
                                &request.filter,
                                None,
                                false,
                                request.upsert,
                                !multi,
                            )
                            .unwrap_or_else(|| error.clone())),
                        (Err(error), _) => Err(error.clone()),
                        // The driver sends a document to insert in a bulkWrite whatever its size
                        // (it checks those of insert commands), and the server refuses it.
                        (Ok(Planned::Insert(document)), _) if document.as_bytes().len() > MAX_BSON_OBJECT_SIZE => {
                            let size = document.as_bytes().len();
                            Err(as_write_error(
                                Error::server(
                                    mql::error::codes::BSON_OBJECT_TOO_LARGE,
                                    Some("BSONObjectTooLarge".to_owned()),
                                    format!(
                                        "object to insert too large. size in bytes: {size}, max size: \
                                         {MAX_BSON_OBJECT_SIZE}"
                                    ),
                                ),
                                None,
                            ))
                        }
                        (Ok(Planned::Insert(document)), _) => {
                            if writer == Writer::Direct && version >= mql::Version::V8_0 && next >= batch_end {
                                let inserts =
                                    writes[next..].iter().zip(&planned[next..]).map_while(|(write, planned)| {
                                        match planned {
                                            Ok(Planned::Insert(document))
                                                if write.namespace == *namespace
                                                    && document.as_bytes().len() <= MAX_BSON_OBJECT_SIZE =>
                                            {
                                                Some(document.as_bytes().len())
                                            }
                                            _ => None,
                                        }
                                    });
                                batch_end = insert_batch_end(inserts, next);
                                state.begin_group();
                            }
                            match insert(state, namespace, document, writer, version) {
                                Ok(_) => {
                                    if next + 1 == batch_end {
                                        state.end_group(false);
                                    }
                                    Ok(WriteOutcome::Inserted)
                                }
                                Err(Failure::Refused(error)) if !command_level(&error) => {
                                    state.split_group();
                                    Err(as_write_error(error, None))
                                }
                                Err(failure) => return refused(failure, Some(next)),
                            }
                        }
                        (Ok(Planned::Update { find, update }), WriteModel::Update(request)) => {
                            let hint = request.options.hint.as_ref();
                            let (upsert, many) = (request.upsert, request.many);
                            let (filter, changes) = (&request.filter, Some(&request.update));
                            let refused = self.timeseries_update(
                                state,
                                session.as_deref(),
                                namespace,
                                filter,
                                changes,
                                many,
                                upsert,
                                !multi,
                            );
                            if let Some(error) = refused {
                                Err(error)
                            } else {
                                match self.update_documents(
                                    state,
                                    session.as_deref_mut(),
                                    namespace,
                                    find,
                                    update,
                                    upsert,
                                    many,
                                    hint,
                                    &mut progress,
                                ) {
                                    Step::Done(done) => {
                                        done.map(WriteOutcome::Updated).map_err(|error| ran("update", error))
                                    }
                                    Step::Blocked(owner) => return Step::Blocked(owner),
                                }
                            }
                        }
                        (Ok(Planned::Update { find, update }), WriteModel::Replace(request)) => {
                            let hint = request.options.hint.as_ref();
                            let filter = &request.filter;
                            let refused = self.timeseries_update(
                                state,
                                session.as_deref(),
                                namespace,
                                filter,
                                None,
                                false,
                                request.upsert,
                                !multi,
                            );
                            if let Some(error) = refused {
                                Err(error)
                            } else {
                                match self.update_documents(
                                    state,
                                    session.as_deref_mut(),
                                    namespace,
                                    find,
                                    update,
                                    request.upsert,
                                    false,
                                    hint,
                                    &mut progress,
                                ) {
                                    Step::Done(done) => {
                                        done.map(WriteOutcome::Updated).map_err(|error| ran("update", error))
                                    }
                                    Step::Blocked(owner) => return Step::Blocked(owner),
                                }
                            }
                        }
                        (Ok(Planned::Delete(find)), WriteModel::Delete(request)) => {
                            let hint = request.options.hint.as_ref();
                            let many = request.many;
                            if let Some(error) = self.timeseries_delete(state, session.as_deref(), namespace, many) {
                                Err(error)
                            } else {
                                let session = session.as_deref_mut();
                                match self.delete_documents(state, session, namespace, find, many, hint, &mut deleted) {
                                    Step::Done(done) => {
                                        done.map(WriteOutcome::Deleted).map_err(|error| ran("delete", error))
                                    }
                                    Step::Blocked(owner) => return Step::Blocked(owner),
                                }
                            }
                        }
                        (Ok(_), _) => unreachable!("a write is planned as what it is"),
                    };
                    progress = Progress::default();
                    deleted = 0;
                    match outcome {
                        Ok(outcome) => outcomes[next] = outcome,
                        Err(error) if is_write_error(&error) => {
                            outcomes[next] = WriteOutcome::Failed(at_position(named_only(error), next));
                            // An ordered bulk write stops at the first write that fails, and so does
                            // one in a transaction, which the failure aborts.
                            if writer != Writer::Direct {
                                if let Some(session) = session.as_deref_mut() {
                                    session.failed(state);
                                }
                                next = count;
                                break;
                            }
                            if ordered {
                                next = count;
                                break;
                            }
                        }
                        Err(error) if error.kind == ErrorKind::Unsupported => {
                            stopped.get_or_insert(error);
                            if writer != Writer::Direct {
                                if let Some(session) = session.as_deref_mut() {
                                    session.failed(state);
                                }
                                next = count;
                                break;
                            }
                            if ordered {
                                next = count;
                                break;
                            }
                        }
                        // A write conflict, an aborted transaction: the command fails.
                        Err(error) => return Step::Done(Err(error)),
                    }
                    next += 1;
                }
                Step::Done(Ok(()))
            })
            .await;
        match answered {
            Ok(()) => match stopped {
                Some(error) if outcomes.iter().all(|outcome| *outcome == WriteOutcome::NotSent) => Err(error),
                error => Ok(BulkWriteOutput { outcomes, write_concern_error: None, error }),
            },
            // Applied, without the acknowledgement the write concern asks for.
            Err(error) if error.kind == ErrorKind::WriteConcern => {
                Ok(BulkWriteOutput { outcomes, write_concern_error: Some(error), error: stopped })
            }
            // Refused before it ran (a write concern a standalone server refuses, a fault), a
            // connection closed or an answer lost, or a failure of the command: as the driver
            // reports a bulk write that failed without an answer for its writes.
            Err(error) if super::bulk::never_sent(&error) => Err(error),
            Err(error) => Ok(BulkWriteOutput {
                outcomes: vec![WriteOutcome::Unknown; count],
                write_concern_error: None,
                error: Some(error),
            }),
        }
    }

    async fn find_and_modify(
        &self,
        namespace: &Namespace,
        request: FindAndModifyRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let engine = self.engine();
        let parsed = check_collation(request.options.collation.as_ref()).and_then(|()| {
            // The server parses the update before the query.
            let update = match &request.modification {
                Modification::Update { update, array_filters } => {
                    Some(parse_update(update, array_filters.as_deref(), false, engine)?)
                }
                Modification::Replace(replacement) => {
                    Some(mql::update::Update::replacement(Doc::Raw(replacement), engine).map_err(engine_error)?)
                }
                Modification::Delete => None,
            };
            let find =
                parse_write_find(&request.filter, request.sort.as_ref(), request.projection.as_ref(), false, engine)?;
            check_upsert_filter(&request.filter, request.upsert && update.is_some(), engine)?;
            Ok((find, update))
        });
        let mut command = self.write_command("findAndModify", Some(namespace), Retry::Write);
        command.max_time = request.max_time;
        let returned = self
            .run(command, session, |state, session| {
                let (find, update) = match &parsed {
                    Ok(parsed) => parsed,
                    Err(error) => return Step::Done(Err(error.clone())),
                };
                let writer = match writer_of(state, session) {
                    Ok(writer) => writer,
                    Err(error) => return Step::Done(Err(error)),
                };
                if timeseries::of(state, namespace).is_some() {
                    let retryable = writer == Writer::Direct
                        && self.retry_writes
                        && self.store.options.topology != Topology::Standalone;
                    let delete = update.is_none();
                    let version = self.engine().version;
                    if let Some(error) = timeseries::check_find_and_modify(namespace, delete, retryable, version) {
                        return Step::Done(Err(error));
                    }
                }
                let hint = request.options.hint.as_ref();
                let found = match self.select(state, namespace, find, hint, writer.reader(), Query::FindAndModify) {
                    Ok(found) => found,
                    Err(error) => return Step::Done(Err(error)),
                };
                let Some(update) = update else {
                    // A deletion returns the deleted document.
                    let Some((record, document)) = found.into_iter().next() else { return Step::Done(Ok(None)) };
                    return match state.write(namespace, Some(record), None, writer) {
                        Ok(_) => Step::Done(Ok(Some(document))),
                        Err(failure) => refused_command(failure),
                    };
                };
                match found.into_iter().next() {
                    Some((record, document)) => {
                        let updated = match apply_update(state, update, &document, writer) {
                            Ok(updated) => updated,
                            Err(error) => return Step::Done(Err(engine_error(find_and_modify_error(error)))),
                        };
                        let after = match updated {
                            Some((updated, delta)) => {
                                let updated = match raw(&updated) {
                                    Ok(updated) => Arc::new(updated),
                                    Err(error) => return Step::Done(Err(error)),
                                };
                                if let Err(failure) = state.write_logged(
                                    namespace,
                                    Some(record),
                                    Some(Arc::clone(&updated)),
                                    writer,
                                    delta,
                                ) {
                                    return refused_command(failure);
                                }
                                updated
                            }
                            None => Arc::clone(&document),
                        };
                        Step::Done(Ok(Some(if request.return_after { after } else { document })))
                    }
                    None if request.upsert => {
                        if state.collection(namespace).is_none()
                            && let Err(error) = namespaces::creates_buckets(namespace, self.engine().version)
                        {
                            return Step::Done(Err(error));
                        }
                        let inserted = match update.upsert(find.filter(), &mut state.update_clock, new_id) {
                            Ok(inserted) => inserted,
                            Err(error) => return Step::Done(Err(engine_error(find_and_modify_error(error)))),
                        };
                        let inserted = match raw(&inserted) {
                            Ok(inserted) => Arc::new(inserted),
                            Err(error) => return Step::Done(Err(error)),
                        };
                        match state.write(namespace, None, Some(Arc::clone(&inserted)), writer) {
                            Ok(_) => Step::Done(Ok(request.return_after.then_some(inserted))),
                            Err(failure) => refused_command(failure),
                        }
                    }
                    None => Step::Done(Ok(None)),
                }
            })
            .await?;
        let Some(document) = returned else { return Ok(None) };
        let (find, _) = parsed.as_ref().map_err(Clone::clone)?;
        let projected = self.project(find, namespace, vec![document])?;
        Ok(projected.into_iter().next().map(|document| (*document).clone()))
    }

    async fn count_documents(
        &self,
        namespace: &Namespace,
        request: CountRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64> {
        // The driver counts with an aggregation: the filter, the skip and the limit, and a group.
        let mut pipeline = vec![bson::rawdoc! { "$match": request.filter.clone() }];
        if let Some(skip) = request.skip {
            pipeline.push(bson::rawdoc! { "$skip": i64::try_from(skip).unwrap_or(i64::MAX) });
        }
        if let Some(limit) = request.limit {
            pipeline.push(bson::rawdoc! { "$limit": i64::try_from(limit).unwrap_or(i64::MAX) });
        }
        pipeline.push(bson::rawdoc! { "$group": { "_id": 1, "n": { "$sum": 1 } } });
        let aggregate = AggregateRequest {
            pipeline,
            batch_size: None,
            max_time: request.max_time,
            allow_disk_use: None,
            let_vars: None,
            options: request.options,
        };
        let page = self.aggregate(namespace, aggregate, session).await?;
        let documents = page.batch.documents()?;
        let count = documents
            .into_iter()
            .next()
            .and_then(|document| document.ok()?.as_document()?.get("n").ok().flatten())
            .map_or(0, |count| match count {
                RawBsonRef::Int32(count) => u64::try_from(count).unwrap_or(0),
                RawBsonRef::Int64(count) => u64::try_from(count).unwrap_or(0),
                RawBsonRef::Double(count) => count as u64,
                _ => 0,
            });
        Ok(count)
    }

    async fn distinct(
        &self,
        namespace: &Namespace,
        request: DistinctRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawArrayBuf> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let version = self.engine().version;
        let parsed = if request.options.hint.is_some() && version < mql::Version::V8_0 {
            // MongoDB 7.0's distinct has no hint (7.1 added it).
            Err(Error::server(
                40415,
                Some("IDLUnknownField".to_owned()),
                "BSON field 'distinct.hint' is an unknown field.",
            ))
        } else {
            check_collation(request.options.collation.as_ref()).and_then(|()| {
                mql::distinct::Distinct::parse(&request.key, Some(Doc::Raw(&request.filter)), self.engine())
                    .map_err(engine_error)
            })
        };
        let mut command = Command::read("distinct", Some(namespace), Retry::Read);
        command.max_time = request.max_time;
        command.read_concern = self.read_concern.as_deref();
        self.run(command, session, |state, session| {
            let distinct = match &parsed {
                Ok(distinct) => distinct,
                Err(error) => return Step::Done(Err(error.clone())),
            };
            let reader = match reader_of(state, session) {
                Ok(reader) => reader,
                Err(error) => return Step::Done(Err(error)),
            };
            Step::Done(self.distinct_values(state, namespace, distinct, &request, reader))
        })
        .await
    }

    async fn aggregate(
        &self,
        namespace: &Namespace,
        request: AggregateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage> {
        let session = self.session(session)?;
        utf8::check(&request)?;
        let mut stages = RawArrayBuf::new();
        for stage in &request.pipeline {
            stages.push(stage.as_ref());
        }
        // One time for the command: its `let` variables and stages read it as `$$NOW`.
        let context = Context::default().allowing_disk_use(request.allow_disk_use != Some(false));
        let parsed = check_collation(request.options.collation.as_ref()).and_then(|()| {
            let variables = request.let_vars.as_deref().map(Doc::Raw);
            Pipeline::parse_with_variables(Arr::Raw(&stages), variables, &namespace.database, self.engine(), &context)
                .map_err(engine_error)
        });
        let mut command = Command::read("aggregate", Some(namespace), Retry::Read);
        command.stages = Some(&stages);
        command.max_time = request.max_time;
        command.read_concern = self.read_concern.as_deref();
        let found = self
            .run(command, session, |state, session| {
                let pipeline = match &parsed {
                    Ok(pipeline) => pipeline,
                    Err(error) => return Step::Done(Err(error.clone())),
                };
                // What the command holds (the documents of a view it reads, and the results) is
                // counted against one budget.
                mql::budget::command(|| {
                    // Kept as long as the documents of a view it reads.
                    let mut _view = mql::budget::Held::default();
                    let reader = match reader_of(state, session) {
                        Ok(reader) => reader,
                        Err(error) => return Step::Done(Err(error)),
                    };
                    let documents = match state.collection(namespace) {
                        None => Vec::new(),
                        // A view: what its pipeline returns from its source.
                        Some(collection) if collection.view.is_some() => {
                            if let Some(hint) = request.options.hint.as_ref()
                                && let Err(error) = view_hint(state, namespace, hint)
                            {
                                return Step::Done(Err(error));
                            }
                            match views::documents(state, namespace, reader, self.engine()) {
                                Ok((documents, held)) => {
                                    _view = held;
                                    documents
                                        .into_iter()
                                        .enumerate()
                                        .map(|(at, document)| (at as u64, document))
                                        .collect()
                                }
                                Err(error) => return Step::Done(Err(engine_error(error))),
                            }
                        }
                        Some(collection) => {
                            let order = match request.options.hint.as_ref() {
                                Some(hint) => match hinted(collection, namespace, hint) {
                                    Ok(order) => order,
                                    Err(error) => return Step::Done(Err(error)),
                                },
                                None if pipeline.reads_id_index() => ReadOrder::Id,
                                None => ReadOrder::Natural { forward: true },
                            };
                            // As a find's (`select`): the records an index finds for the leading
                            // `$match`, without a hint.
                            let candidates = match request.options.hint {
                                None => collection.candidates(&pipeline.lookups()),
                                Some(_) => None,
                            };
                            Self::documents(collection, reader, &order, candidates.as_deref())
                        }
                    };
                    let docs: Vec<Doc<'_>> = documents.iter().map(|(_, document)| Doc::Raw(document)).collect();
                    let catalog =
                        StateCatalog { state, database: &namespace.database, reader, options: self.engine(), depth: 0 };
                    // The server reports an error of running the pipeline in the batch that would
                    // hold the next document: this command's or a getMore's.
                    let (results, _held, error) = pipeline.run_raw_until_error(&docs, &catalog, &context);
                    let results: Vec<Stored> = results.into_iter().map(Arc::new).collect();
                    let error = match error {
                        Some(error) if cursor::fails_first_batch(&results, request.batch_size) => {
                            return Step::Done(Err(engine_error(mql::projection::context(
                                error,
                                "PlanExecutor error during aggregation",
                            ))));
                        }
                        error => error.map(|error| {
                            engine_error(mql::projection::context(error, "Executor error during getMore"))
                        }),
                    };
                    Step::Done(Ok((results, error)))
                })
            })
            .await?;
        let (found, error) = found;
        Ok(cursor::page(self, namespace, found, request.batch_size, error))
    }

    async fn create_indexes(&self, namespace: &Namespace, indexes: Vec<IndexSpec>) -> Result<Vec<String>> {
        utf8::check(&indexes)?;
        let built: Result<Vec<Index>> = indexes.iter().map(|spec| Index::new(spec, self.engine())).collect();
        let command = self.write_command("createIndexes", Some(namespace), Retry::Never);
        let mut built = Some(built);
        self.run(command, None, |state, _| {
            let built = match built.take() {
                Some(Ok(built)) => built,
                Some(Err(error)) => return Step::Done(Err(error)),
                None => return Step::Done(Err(Error::new(ErrorKind::Other, "internal error: indexes built twice"))),
            };
            Step::Done(commands::create_indexes(state, namespace, built, &indexes, self.engine(), Writer::Direct))
        })
        .await
    }

    async fn list_indexes(&self, namespace: &Namespace) -> Result<CursorPage> {
        let command = Command::read("listIndexes", Some(namespace), Retry::Read);
        let specs = self
            .run(command, None, |state, _| {
                Step::Done(Ok(state
                    .collection(namespace)
                    .map(|collection| collection.indexes.iter().map(|index| Arc::new(index.spec.clone())).collect())
                    .unwrap_or_default()))
            })
            .await?;
        Ok(cursor::page(self, namespace, specs, None, None))
    }

    async fn drop_index(&self, namespace: &Namespace, name: &str) -> Result<()> {
        let command = self.write_command("dropIndexes", Some(namespace), Retry::Never);
        self.run(command, None, |state, _| Step::Done(commands::drop_indexes(state, namespace, name).map(drop))).await
    }

    async fn drop_collection(&self, namespace: &Namespace) -> Result<()> {
        let command = self.write_command("drop", Some(namespace), Retry::Never);
        let store = &self.store;
        self.run(command, None, |state, _| {
            commands::drop_collection(state, namespace);
            store.changed.notify_waiters();
            Step::Done(Ok(()))
        })
        .await
    }

    async fn watch(&self, target: WatchTarget, request: WatchRequest) -> Result<Box<dyn ChangeStreamPort>> {
        if self.store.options.topology == Topology::Standalone {
            return Err(Error::standalone_change_streams());
        }
        utf8::check(&request)?;
        check_collation(request.collation.as_ref())?;
        Ok(Box::new(change_stream::MemoryChangeStream::open(self.clone(), target, request).await?))
    }

    async fn shutdown(&self) {
        self.closed.store(true, Ordering::Release);
        self.store.changed.notify_waiters();
        self.store.events.notify_waiters();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn documents_of_up_to_16_mib_are_inserted() {
        assert!(too_large([1, MAX_BSON_OBJECT_SIZE]).is_none());
        let refused = too_large([1, MAX_BSON_OBJECT_SIZE + 1, MAX_BSON_OBJECT_SIZE + 2]).expect("refused");
        assert_eq!(refused.kind, ErrorKind::InvalidArgument);
        assert_eq!(
            refused.message,
            "insert document must be within 16777216 bytes, but document provided is 16777217 bytes"
        );
    }

    /// A collection of `count` documents `{_id: n, key: n % 100, plain: n % 100, version: 1}`,
    /// with an index of `key`.
    fn collection_of(count: i32) -> (State, Namespace) {
        let namespace = Namespace::new("test", "items");
        let mut state = State::default();
        let options = mql::Options::new(mql::Version::V8_0);
        let spec = crate::backend::IndexSpec { keys: bson::rawdoc! {"key": 1}, ..Default::default() };
        let index = Index::new(&spec, &options).expect("an index");
        state.collection_mut(&namespace).add_index(index).expect("added");
        for number in 0..count {
            let document =
                Arc::new(bson::rawdoc! {"_id": number, "key": number % 100, "plain": number % 100, "version": 1});
            state.write(&namespace, None, Some(document), Writer::Direct).expect("insert");
        }
        (state, namespace)
    }

    /// How many records an index finds for `filter` (`None`: the query reads them all), and the
    /// `_id`s of the documents it matches, as `reader` sees them.
    fn read(state: &State, namespace: &Namespace, filter: bson::Document, reader: Reader) -> (Option<usize>, Vec<i32>) {
        let options = mql::Options::new(mql::Version::V8_0);
        let raw = RawDocumentBuf::try_from(&filter).expect("raw");
        let find = parse_write_find(&raw, None, None, true, &options).expect("parses");
        let collection = state.collection(namespace).expect("collection");
        let order = read_order(collection, namespace, &find, None).expect("order");
        let candidates = collection.candidates(&find.filter().lookups());
        let documents = MemoryBackend::documents(collection, reader, &order, candidates.as_deref());
        let docs: Vec<Doc<'_>> = documents.iter().map(|(_, document)| Doc::Raw(document)).collect();
        let found = find.select(&docs, "test.items").expect("selects");
        let ids = found.into_iter().map(|position| documents[position].1.get_i32("_id").expect("an _id")).collect();
        (candidates.map(|candidates| candidates.len()), ids)
    }

    /// A write by id (`{_id: {$eq: id}}`, with the instance's version beside it) reads the one
    /// document through the index of `_id`, however many the collection holds: the time of a
    /// model write by id does not grow with the collection.
    #[test]
    fn a_write_by_id_reads_one_document_of_a_large_collection() {
        let (state, namespace) = collection_of(2000);
        let read = |filter: bson::Document| read(&state, &namespace, filter, Reader::Latest);
        for filter in [
            bson::doc! {"_id": 1500},
            bson::doc! {"_id": {"$eq": 1500}},
            bson::doc! {"_id": {"$eq": 1500}, "version": 1},
            bson::doc! {"version": 1, "_id": {"$eq": 1500}},
            bson::doc! {"_id": {"$eq": 1500.0}},
            bson::doc! {"_id": {"$eq": bson::Decimal128::from_bytes(*b"\xdc\x05\0\0\0\0\0\0\0\0\0\0\0\0\x40\x30")}},
        ] {
            assert_eq!(read(filter.clone()), (Some(1), vec![1500]), "{filter}");
        }
        assert_eq!(read(bson::doc! {"_id": {"$eq": 99_999}}), (Some(0), vec![]));
        // Not an equality of one value: the whole collection is read.
        assert_eq!(read(bson::doc! {"_id": {"$gt": 1997}}).0, None);
        assert_eq!(read(bson::doc! {"version": 1}).0, None);
    }

    /// A `$in` reads the records the index of its path finds for its values (numbers of any type),
    /// and of several, the index that finds the fewest; a path no index has reads every record,
    /// and so does a condition an index does not find exactly.
    #[test]
    fn a_query_reads_the_records_an_index_finds_for_its_equalities() {
        let (state, namespace) = collection_of(2000);
        let read = |filter: bson::Document| read(&state, &namespace, filter, Reader::Latest);
        assert_eq!(read(bson::doc! {"_id": {"$in": [1, 2.0, 3_i64, 99_999, 1]}}), (Some(3), vec![1, 2, 3]));
        assert_eq!(read(bson::doc! {"key": 7}).0, Some(20));
        assert_eq!(read(bson::doc! {"key": {"$in": [7.0, 8_i64]}}).0, Some(40));
        assert_eq!(
            read(bson::doc! {"key": {"$in": [7, 8]}, "_id": {"$in": [7, 8, 107, 9]}}),
            (Some(4), vec![7, 8, 107])
        );
        assert_eq!(read(bson::doc! {"key": 7, "plain": {"$in": [1, 2]}}), (Some(20), vec![]));
        assert_eq!(read(bson::doc! {"plain": 7}).0, None);
        assert_eq!(read(bson::doc! {"key": {"$in": [7, null]}}).0, None);
        assert_eq!(read(bson::doc! {"$or": [{"key": 7}, {"key": 8}]}).0, None);
        let (all, ids) = read(bson::doc! {"plain": {"$in": [7, 8]}});
        assert_eq!((all, ids.len()), (None, 40));
    }

    /// An index gives a sort's order when its keys hold the sort's paths one after the other, all
    /// in the sort's directions or all reversed (keys before them may be bound by equalities); a
    /// key that is not a direction may give any order.
    #[test]
    fn an_index_gives_the_orders_of_its_keys() {
        let options = mql::Options::new(mql::Version::V8_0);
        let index = |keys: RawDocumentBuf| {
            Index::new(&crate::backend::IndexSpec { keys, ..Default::default() }, &options).expect("an index")
        };
        let compound = index(bson::rawdoc! {"t": 1, "k": -1, "n.k": 1});
        assert!(compound.may_give_order(&[("t", true)]));
        assert!(compound.may_give_order(&[("t", false), ("k", true)]));
        assert!(compound.may_give_order(&[("k", false), ("n.k", true)]));
        assert!(compound.may_give_order(&[("k", true)]));
        assert!(!compound.may_give_order(&[("t", true), ("k", true)]));
        assert!(!compound.may_give_order(&[("t", true), ("n.k", true)]));
        assert!(!compound.may_give_order(&[("n", true)]));
        assert!(!compound.may_give_order(&[("n.k", true), ("x", true)]));
        assert!(index(bson::rawdoc! {"k": "hashed"}).may_give_order(&[("x", true)]));
        assert!(!index(bson::rawdoc! {"_id": 1}).may_give_order(&[("_id", true), ("k", true)]));
    }

    /// Only a find without disk use asks whether an index gives its sort's order: the others (the
    /// default) never look through the collection's indexes for it.
    #[test]
    fn only_finds_without_disk_use_look_for_an_index_of_their_sort() {
        let options = mql::Options::new(mql::Version::V8_0);
        let sort = bson::doc! {"k": 1};
        let spec = || FindSpec { sort: Some(Doc::Owned(&sort)), ..Default::default() };
        let find = Find::parse(spec(), &options).expect("a find");
        assert!(find.allows_disk_use());
        assert!(!find.without_disk_use().allows_disk_use());
    }

    /// The `_id`s of the documents of `collection` that a `$lookup` whose join filter is `filter`
    /// reads through the catalog of database `test`, in the order it reads them.
    fn joined(state: &State, collection: &str, filter: bson::Document) -> Vec<i32> {
        let options = mql::Options::new(mql::Version::V8_0);
        let catalog = StateCatalog { state, database: "test", reader: Reader::Latest, options: &options, depth: 0 };
        let filter = mql::filter::Filter::parse(&filter, &options).expect("parses");
        let mut ids = Vec::new();
        let mut collect = |documents: &[Doc<'_>]| {
            ids.extend(documents.iter().map(|document| match document.get("_id") {
                Some(Value::Int32(id)) => id,
                _ => -1,
            }));
            Ok(())
        };
        if !catalog.read_indexed(collection, &filter, &mut collect).expect("read") {
            catalog.read(collection, &mut collect).expect("read");
        }
        ids
    }

    /// A `$lookup` reads the documents that the index of `_id`, or of its `foreignField`, finds
    /// for the values it joins with, in the collection's order; every document when no index finds
    /// them (its join filter still decides which match).
    #[test]
    fn a_lookup_reads_the_documents_an_index_finds() {
        let (state, _) = collection_of(2000);
        let read = |filter: bson::Document| joined(&state, "items", filter);
        assert_eq!(read(bson::doc! {"_id": {"$eq": 1500}}), vec![1500]);
        assert_eq!(read(bson::doc! {"_id": {"$in": [1500.0, 3_i64, 99_999]}}), vec![3, 1500]);
        let keyed = read(bson::doc! {"key": {"$in": [8, 7]}});
        assert_eq!(keyed.len(), 40);
        assert!(keyed.is_sorted(), "in the collection's order: {keyed:?}");
        // No index, or values an index does not find exactly: every document.
        assert_eq!(read(bson::doc! {"plain": {"$eq": 7}}).len(), 2000);
        assert_eq!(read(bson::doc! {"key": {"$eq": null}}).len(), 2000);
        assert_eq!(read(bson::doc! {"key": {"$eq": [7]}}).len(), 2000);
        assert_eq!(read(bson::doc! {"$or": [{"key": {"$eq": 7}}, {"key": {"$eq": 8}}]}).len(), 2000);
        assert!(joined(&state, "nothing_here", bson::doc! {"_id": {"$eq": 1}}).is_empty());
    }

    /// Dropping every index (`"*"`) of a collection without indexes (a time series collection
    /// without a meta field) drops none.
    #[test]
    fn dropping_every_index_of_a_collection_without_indexes_drops_none() {
        let mut state = State::default();
        let namespace = Namespace::new("test", "series");
        let series = timeseries::TimeSeries {
            time_field: "t".to_owned(),
            meta_field: None,
            granularity: Some("seconds"),
            span: 3600,
            rounding: 60,
            expire_after: None,
        };
        state.insert_collection(&namespace, state::Collection::of_timeseries(series));
        state.oplog.start(bson::Timestamp { time: 1, increment: 0 });
        assert_eq!(commands::drop_indexes(&mut state, &namespace, "*").expect("dropped"), 0);
        assert_eq!(state.oplog.next(), 0);
    }

    /// An abort undoes the collections the transaction's writes created, as on a server: the next
    /// write creates the collection again, with a new UUID, and records its creation. The database
    /// stays without collections, as on a server, until it is dropped.
    #[test]
    fn an_aborted_transaction_undoes_the_collections_it_created() {
        let mut state = State::default();
        let namespace = Namespace::new("test", "n");
        let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
        let writer = Writer::Transaction { id: transaction, snapshot };
        state.write(&namespace, None, Some(Arc::new(bson::rawdoc! {"_id": 1})), writer).expect("an insert");
        let created = state.collection(&namespace).expect("created in the transaction").uuid;
        state.abort(transaction, state::Aborted::Replaced);
        assert!(state.collection(&namespace).is_none());
        assert!(state.databases.get("test").is_some_and(|database| database.collections.is_empty()));

        state.oplog.start(bson::Timestamp { time: 1, increment: 0 });
        state.write(&namespace, None, Some(Arc::new(bson::rawdoc! {"_id": 2})), Writer::Direct).expect("an insert");
        let uuid = state.collection(&namespace).expect("created again").uuid;
        assert_ne!(uuid, created);
        let changes: Vec<(String, Option<oplog::Uuid>)> = (state.oplog.first()..state.oplog.next())
            .filter_map(|seq| state.oplog.get(seq))
            .map(|entry| {
                let kind = match &entry.change {
                    oplog::Change::Create { .. } => "create",
                    oplog::Change::Insert { .. } => "insert",
                    _ => "other",
                };
                (kind.to_owned(), entry.uuid)
            })
            .collect();
        assert_eq!(changes, vec![("create".to_owned(), Some(uuid)), ("insert".to_owned(), Some(uuid))]);
    }

    /// A collection an aborted transaction created stays when another writer stored a document
    /// in it meanwhile.
    #[test]
    fn a_collection_an_aborted_transaction_created_stays_with_other_writes() {
        let mut state = State::default();
        let namespace = Namespace::new("test", "n");
        let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
        let writer = Writer::Transaction { id: transaction, snapshot };
        state.write(&namespace, None, Some(Arc::new(bson::rawdoc! {"_id": 1})), writer).expect("an insert");
        state.write(&namespace, None, Some(Arc::new(bson::rawdoc! {"_id": 2})), Writer::Direct).expect("an insert");
        state.abort(transaction, state::Aborted::Replaced);
        assert!(state.collection(&namespace).is_some());
        assert_eq!(state.scan(&namespace, Reader::Latest).len(), 1);
    }

    /// `listCollections` leaves out a collection an open transaction created until it commits,
    /// unless it holds what an abort would leave (a document another writer committed, an index
    /// besides `_id_`): it lists, during the transaction, what an abort keeps (#504).
    #[test]
    fn a_collection_an_open_transaction_created_is_listed_as_its_abort_would_leave_it() {
        let listed = |state: &State| -> Vec<String> {
            commands::listed(state, "test", true).into_iter().map(|(name, _)| name).collect()
        };
        let options = mql::Options::new(mql::Version::V8_0);
        for other in ["nothing", "a committed document", "an index"] {
            let mut state = State::default();
            let namespace = Namespace::new("test", "n");
            let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
            let writer = Writer::Transaction { id: transaction, snapshot };
            state.write(&namespace, None, Some(Arc::new(bson::rawdoc! {"_id": 1})), writer).expect("an insert");
            match other {
                "a committed document" => {
                    let document = Arc::new(bson::rawdoc! {"_id": 2});
                    state.write(&namespace, None, Some(document), Writer::Direct).expect("an insert");
                }
                "an index" => {
                    let spec = crate::backend::IndexSpec { keys: bson::rawdoc! {"key": 1}, ..Default::default() };
                    let index = Index::new(&spec, &options).expect("an index");
                    state.collection_mut(&namespace).add_index(index).expect("added");
                }
                _ => {}
            }
            let during = listed(&state);
            state.abort(transaction, state::Aborted::Replaced);
            let after = listed(&state);
            assert_eq!(during, after, "with {other}");
            let expected: &[&str] = if other == "nothing" { &[] } else { &["n"] };
            assert_eq!(after, expected, "with {other}");
        }
    }

    /// A transaction that began before the oplog recorded writes reports each of its writes at its
    /// commit, in order, as a server does: those it wrote before the oplog started (two changes of
    /// one document are two events, not one of its last version) and after.
    #[test]
    fn a_transaction_older_than_the_oplog_reports_each_of_its_writes() {
        let (mut state, namespace) = collection_of(2);
        let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
        let writer = Writer::Transaction { id: transaction, snapshot };
        let before = Arc::new(bson::rawdoc! {"_id": 10});
        let record = state.write(&namespace, None, Some(before), writer).expect("an insert before the oplog");
        let replaced = Arc::new(bson::rawdoc! {"_id": 10, "key": 5});
        state.write(&namespace, Some(record), Some(replaced), writer).expect("a change before the oplog");
        state.oplog.start(bson::Timestamp { time: 1, increment: 0 });
        let after = Arc::new(bson::rawdoc! {"_id": 11});
        state.write(&namespace, None, Some(after), writer).expect("an insert after it started");
        let changed = Arc::new(bson::rawdoc! {"_id": 0, "key": 1});
        state.write(&namespace, Some(1), Some(changed), writer).expect("an update after it started");
        state.commit(transaction).expect("committed");
        let changes: Vec<String> = (state.oplog.first()..state.oplog.next())
            .filter_map(|seq| state.oplog.get(seq))
            .map(|entry| match &entry.change {
                oplog::Change::Insert { document } => format!("insert {}", document.get_i32("_id").expect("an id")),
                oplog::Change::Replace { .. } => "replace".to_owned(),
                other => format!("{other:?}"),
            })
            .collect();
        assert_eq!(changes, ["insert 10", "replace", "insert 11", "replace"], "{changes:?}");
    }

    /// A transaction that the deployment aborts lets go of the changes it kept for the oplog,
    /// with the documents they hold, rather than keeping them until its session ends.
    #[test]
    fn an_aborted_transaction_lets_go_of_its_changes() {
        let (mut state, namespace) = collection_of(2);
        let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
        let writer = Writer::Transaction { id: transaction, snapshot };
        for id in 10..20 {
            let document = Arc::new(bson::rawdoc! {"_id": id});
            state.write(&namespace, None, Some(document), writer).expect("an insert");
        }
        assert_eq!(state.transactions[&transaction].recorded(), 10);
        state.abort(transaction, state::Aborted::Replaced);
        assert_eq!(state.transactions[&transaction].recorded(), 0);
    }

    /// A transaction reads the version of its snapshot, which a later write (or another
    /// transaction's commit) may have changed or deleted, and its own writes: the records whose
    /// version it reads are not those the indexes hold, which only records of several versions
    /// have, are read whatever their keys. Those are all it reads besides what the index finds, and
    /// they keep one version again once no snapshot needs the older ones.
    #[test]
    fn a_transaction_reads_the_versions_of_its_snapshot_through_an_index() {
        let (mut state, namespace) = collection_of(200);
        let (transaction, snapshot) = state.begin(oplog::Txn::new([0; 16], 1));
        // Record n + 1 holds the document of `_id` n.
        let changed = Arc::new(bson::rawdoc! {"_id": 3, "key": 50, "plain": 3, "version": 2});
        state.write(&namespace, Some(4), Some(changed), Writer::Direct).expect("an update");
        state.write(&namespace, Some(5), None, Writer::Direct).expect("a delete");
        let inserted = Arc::new(bson::rawdoc! {"_id": 1000, "key": 3, "plain": 3, "version": 1});
        state.write(&namespace, None, Some(inserted), Writer::Direct).expect("an insert");
        let own = Arc::new(bson::rawdoc! {"_id": 5, "key": 4, "plain": 5, "version": 2});
        let writer = Writer::Transaction { id: transaction, snapshot };
        state.write(&namespace, Some(6), Some(own), writer).expect("the transaction's update");
        // Another transaction moves `_id` 7 from key 7 to key 3, and commits.
        let (other, other_snapshot) = state.begin(oplog::Txn::new([1; 16], 1));
        let moved = Arc::new(bson::rawdoc! {"_id": 7, "key": 3, "plain": 7, "version": 2});
        let other_writer = Writer::Transaction { id: other, snapshot: other_snapshot };
        state.write(&namespace, Some(8), Some(moved), other_writer).expect("the other's update");
        state.commit(other).expect("committed");

        let reader = Reader::Transaction { id: transaction, snapshot };
        let ids = |filter: bson::Document, reader: Reader| {
            let (_, mut ids) = read(&state, &namespace, filter, reader);
            ids.sort_unstable();
            ids
        };
        assert_eq!(ids(bson::doc! {"key": {"$in": [3, 4]}}, reader), vec![3, 4, 5, 103, 104]);
        assert_eq!(ids(bson::doc! {"key": 7}, reader), vec![7, 107]);
        assert_eq!(ids(bson::doc! {"_id": {"$in": [3, 4, 7, 1000]}}, reader), vec![3, 4, 7]);
        assert_eq!(ids(bson::doc! {"key": {"$in": [3, 4]}}, Reader::Latest), vec![7, 103, 104, 1000]);
        assert_eq!(ids(bson::doc! {"key": 7}, Reader::Latest), vec![107]);
        // The records of `_id` 3, 4 and 7 keep their older versions for the snapshot.
        let collection = state.collection(&namespace).expect("collection");
        assert_eq!(collection.read(&[], reader).len(), 3);
        state.commit(transaction).expect("committed");
        let collection = state.collection(&namespace).expect("collection");
        assert_eq!(collection.read(&[], Reader::At(state.clock)).len(), 0);
    }

    /// A retryable non-multi update of a time series collection fails inside an internal
    /// transaction on 8.0 (a replica set), but not in a bulk write that holds a write of many
    /// documents, which the client does not retry.
    #[tokio::test]
    async fn a_bulk_write_with_a_multi_write_is_not_retryable() {
        let options = MemoryOptions { topology: Topology::ReplicaSet, ..MemoryOptions::default() };
        let store = MemoryStore::new(options).expect("a store");
        let backend = store.backend(&crate::config::ClientConfig::default());
        let create = bson::rawdoc! {"create": "readings", "timeseries": {"timeField": "t", "metaField": "m"}};
        backend.command("db", create, None).await.expect("created");
        let write = |many| crate::backend::Write {
            namespace: Namespace::new("db", "readings"),
            model: WriteModel::Update(UpdateRequest {
                filter: bson::rawdoc! {"m": 1},
                update: Update::Document(bson::rawdoc! {"$set": {"m.z": 1}}),
                many,
                upsert: false,
                array_filters: None,
                options: Default::default(),
            }),
        };
        let refusals = |outcomes: Vec<WriteOutcome>| {
            outcomes
                .into_iter()
                .map(|outcome| match outcome {
                    WriteOutcome::Failed(error) => error.message.clone(),
                    _ => String::new(),
                })
                .collect::<Vec<_>>()
        };
        let plain = "Cannot perform a non-multi update on a time-series collection";
        let wrapped = format!("Command error committing internal transaction :: caused by :: {plain}");
        let alone = backend.bulk_write(vec![write(false)], false, None).await.expect("sent");
        assert_eq!(refusals(alone.outcomes), [wrapped]);
        let mixed = backend.bulk_write(vec![write(true), write(false)], false, None).await.expect("sent");
        assert_eq!(refusals(mixed.outcomes), ["", plain]);
    }

    /// Every command that brings a string that is not valid UTF-8 is refused before it runs, as
    /// unsupported (`utf8.rs`): its writes, filters, updates, pipelines, indexes and streams.
    #[tokio::test]
    async fn every_command_that_brings_a_string_that_is_not_valid_utf8_is_refused() {
        let options = MemoryOptions { topology: Topology::ReplicaSet, ..MemoryOptions::default() };
        let store = MemoryStore::new(options).expect("a store");
        let backend = store.backend(&crate::config::ClientConfig::default());
        let namespace = Namespace::new("db", "items");
        backend.insert_one(&namespace, bson::rawdoc! {"_id": 1, "s": "x"}, None).await.expect("inserted");
        // `{s: "\xff"}`: a string whose one byte is not UTF-8.
        let bad = RawDocumentBuf::from_bytes(b"\x0e\x00\x00\x00\x02s\x00\x02\x00\x00\x00\xff\x00\x00".to_vec())
            .expect("a document");
        let filter = || bad.clone();
        let refused = |result: Result<()>| {
            let error = result.expect_err("refused");
            assert_eq!(error.kind, ErrorKind::Unsupported, "{}", error.message);
            assert!(
                error.message.contains("not valid UTF-8 (in `") && error.message.contains("s`)"),
                "{}",
                error.message
            );
        };
        let set = || Update::Document(bson::rawdoc! {"$set": {"e": filter()}});
        refused(
            backend.command("db", bson::rawdoc! {"insert": "items", "documents": [filter()]}, None).await.map(drop),
        );
        refused(backend.insert_many(&namespace, vec![bson::rawdoc! {"_id": 2}, filter()], true, None).await);
        let find = FindRequest { filter: filter(), ..FindRequest::default() };
        refused(backend.find(&namespace, find, None).await.map(drop));
        let sorted = FindRequest { sort: Some(filter()), ..FindRequest::default() };
        refused(backend.find_one(&namespace, sorted, None).await.map(drop));
        let update = UpdateRequest {
            filter: bson::rawdoc! {},
            update: set(),
            many: false,
            upsert: false,
            array_filters: None,
            options: crate::backend::QueryOptions::default(),
        };
        refused(backend.update(&namespace, update.clone(), None).await.map(drop));
        let replace = ReplaceRequest {
            filter: bson::rawdoc! {},
            replacement: filter(),
            upsert: false,
            options: crate::backend::QueryOptions::default(),
        };
        refused(backend.replace_one(&namespace, replace, None).await.map(drop));
        let delete = DeleteRequest { filter: filter(), many: true, options: crate::backend::QueryOptions::default() };
        refused(backend.delete(&namespace, delete.clone(), None).await.map(drop));
        let writes = vec![
            crate::backend::Write { namespace: namespace.clone(), model: WriteModel::Insert(bson::rawdoc! {"_id": 3}) },
            crate::backend::Write { namespace: namespace.clone(), model: WriteModel::Delete(delete) },
        ];
        refused(backend.bulk_write(writes, true, None).await.map(drop));
        let modify = FindAndModifyRequest {
            filter: bson::rawdoc! {},
            modification: Modification::Update { update: set(), array_filters: None },
            sort: None,
            projection: None,
            upsert: false,
            return_after: false,
            max_time: None,
            options: crate::backend::QueryOptions::default(),
        };
        refused(backend.find_and_modify(&namespace, modify, None).await.map(drop));
        let count = CountRequest { filter: filter(), ..CountRequest::default() };
        refused(backend.count_documents(&namespace, count, None).await.map(drop));
        let distinct = DistinctRequest { key: "s".to_owned(), filter: filter(), ..DistinctRequest::default() };
        refused(backend.distinct(&namespace, distinct, None).await.map(drop));
        let aggregate = AggregateRequest { let_vars: Some(filter()), ..AggregateRequest::default() };
        refused(backend.aggregate(&namespace, aggregate, None).await.map(drop));
        let index = IndexSpec { keys: bson::rawdoc! {"s": 1}, partial_filter: Some(filter()), ..IndexSpec::default() };
        refused(backend.create_indexes(&namespace, vec![index]).await.map(drop));
        let pipeline = vec![bson::rawdoc! {"$match": filter()}];
        let watch = WatchRequest { pipeline, ..WatchRequest::default() };
        refused(backend.watch(WatchTarget::Collection(namespace.clone()), watch).await.map(drop));
        // Nothing was written.
        let all = FindRequest { filter: bson::rawdoc! {}, ..FindRequest::default() };
        let found = backend.find(&namespace, all, None).await.expect("found");
        assert_eq!(found.batch.documents().expect("documents").into_iter().count(), 1);
    }
}
