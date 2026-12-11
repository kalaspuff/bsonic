//! Sessions of an in-memory deployment, and their transactions.
//!
//! A session follows the driver's transaction states: a transaction starts on the deployment at
//! its first operation (its snapshot is then), a commit applies its changes at one time, and a
//! transaction the deployment aborted (an operation of it failed, it conflicted with another, or
//! it ran past the transaction lifetime) answers its later operations and its commit with
//! `NoSuchTransaction`, as MongoDB does.

use std::any::Any;
use std::sync::Arc;

use async_trait::async_trait;

use super::oplog::{Txn, random_uuid};
use super::state::{Aborted, Reader, State, Writer, no_such_transaction};
use super::{Shared, Topology};
use crate::backend::{SessionOptions, SessionPort, TransactionOptions};
use crate::config::WriteConcernConfig;
use crate::error::{Error, Result};

/// Where a session's transaction is (the driver's `TransactionState`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Transaction {
    /// None was started.
    None,
    /// Started, without an operation yet.
    Starting,
    /// Running on the deployment as `id`.
    InProgress { id: u64 },
    /// Its commit was sent (`id`: the deployment's transaction, if it ran an operation; whether
    /// the commit was applied).
    Committed { id: Option<u64>, applied: bool },
    /// Aborted by the client.
    Aborted,
}

/// A session of an in-memory deployment.
#[derive(Debug)]
pub(super) struct MemorySession {
    store: Arc<Shared>,
    options: SessionOptions,
    transaction: Transaction,
    /// The number of the session's latest transaction (`txnNumber`).
    number: u64,
    /// The session's id (`lsid`), which the change events of its transactions carry: made at its
    /// first transaction.
    id: Option<[u8; 16]>,
    /// The time a snapshot session reads at, from its first read on.
    snapshot: Option<u64>,
    /// The client's backend, for the faults and retries of commits.
    pub(super) backend: Option<super::MemoryBackend>,
    /// The write concern the transaction's commit is sent with: the transaction's, the
    /// session's default, or the client's.
    pub(super) write_concern: Option<WriteConcernConfig>,
    /// The read concern level of the transaction: the transaction's, the session's default, or
    /// the client's (`None`: none sent, the server's default `local` applies).
    pub(super) read_concern: Option<String>,
}

impl MemorySession {
    pub(super) fn new(store: Arc<Shared>, options: SessionOptions, backend: super::MemoryBackend) -> Self {
        MemorySession {
            store,
            options,
            transaction: Transaction::None,
            number: 0,
            id: None,
            snapshot: None,
            backend: Some(backend),
            write_concern: None,
            read_concern: None,
        }
    }

    /// Whether `store` is the deployment of this session.
    pub(super) fn belongs_to(&self, store: &Arc<Shared>) -> bool {
        Arc::ptr_eq(&self.store, store)
    }

    /// Whether an operation of the session runs in a transaction.
    pub(super) fn in_transaction_now(&self) -> bool {
        matches!(self.transaction, Transaction::Starting | Transaction::InProgress { .. })
    }

    /// The session and number of its transaction, as its change events carry them.
    fn txn(&mut self) -> Txn {
        let id = *self.id.get_or_insert_with(random_uuid);
        Txn::new(id, self.number)
    }

    /// The deployment's transaction the session runs, starting it at its first operation; refuses
    /// one the deployment aborted.
    fn running(&mut self, state: &mut State) -> Result<Option<(u64, u64)>> {
        match self.transaction {
            Transaction::Starting => {
                let txn = self.txn();
                let (id, snapshot) = state.begin(txn);
                self.transaction = Transaction::InProgress { id };
                Ok(Some((id, snapshot)))
            }
            Transaction::InProgress { id } => {
                if state.aborted(id).is_some() {
                    return Err(no_such_transaction(self.number));
                }
                let snapshot = state.transactions.get(&id).map_or(state.clock, |transaction| transaction.snapshot);
                Ok(Some((id, snapshot)))
            }
            _ => Ok(None),
        }
    }

    /// What the session's operation reads: its transaction's snapshot, its snapshot time, or the
    /// latest versions.
    pub(super) fn reader(&mut self, state: &mut State) -> Result<Reader> {
        if let Some((id, snapshot)) = self.running(state)? {
            return Ok(Reader::Transaction { id, snapshot });
        }
        if self.options.snapshot == Some(true) {
            if self.store.options.topology == Topology::Standalone {
                return Err(Error::standalone_snapshot());
            }
            let time = match self.snapshot {
                Some(time) => time,
                None => {
                    let time = state.clock;
                    state.hold(time);
                    self.snapshot = Some(time);
                    time
                }
            };
            return Ok(Reader::At(time));
        }
        Ok(Reader::Latest)
    }

    /// How the session's operation writes: in its transaction, or at once.
    pub(super) fn writer(&mut self, state: &mut State) -> Result<Writer> {
        Ok(match self.running(state)? {
            Some((id, snapshot)) => Writer::Transaction { id, snapshot },
            None => Writer::Direct,
        })
    }

    /// After an operation of the session failed: MongoDB aborts the transaction it ran in, and
    /// answers its later operations and its commit with `NoSuchTransaction`. So it does when the
    /// operation was the transaction's first, which started it (before reading or writing
    /// anything, if it failed parsing).
    pub(super) fn failed(&mut self, state: &mut State) {
        let id = match self.transaction {
            Transaction::InProgress { id } => id,
            Transaction::Starting => {
                let txn = self.txn();
                let (id, _) = state.begin(txn);
                self.transaction = Transaction::InProgress { id };
                id
            }
            _ => return,
        };
        state.abort(id, Aborted::Failed);
        self.store.changed.notify_waiters();
    }

    /// After a fault failed an operation before it ran: a server whose `failCommand` fail point
    /// fails the first operation of a transaction never starts it, though the client sent its
    /// `startTransaction`, and answers the later ones with `NoSuchTransaction`; a later operation
    /// that a fail point fails leaves the transaction as it was.
    pub(super) fn faulted(&mut self, state: &mut State) {
        if self.transaction == Transaction::Starting {
            self.failed(state);
        }
    }

    /// The commit as one attempt (`commitTransaction`): applies the transaction's changes, once
    /// (a commit sent again answers as the first did), or refuses a transaction the deployment
    /// aborted.
    pub(super) fn commit_once(&mut self, state: &mut State) -> Result<()> {
        let Transaction::Committed { id: Some(id), applied } = self.transaction else { return Ok(()) };
        if applied {
            return Ok(());
        }
        match state.commit(id) {
            Ok(()) => {
                self.transaction = Transaction::Committed { id: Some(id), applied: true };
                self.store.changed.notify_waiters();
                Ok(())
            }
            Err(_) => Err(no_such_transaction(self.number)),
        }
    }
}

#[async_trait]
impl SessionPort for MemorySession {
    fn in_transaction(&self) -> bool {
        self.in_transaction_now()
    }

    async fn start_transaction(&mut self, options: TransactionOptions) -> Result<()> {
        if self.store.options.topology == Topology::Standalone {
            return Err(Error::standalone("transactions"));
        }
        if self.options.snapshot == Some(true) {
            return Err(Error::invalid_argument("Transactions are not supported in snapshot sessions"));
        }
        if self.in_transaction_now() {
            return Err(Error::invalid_argument("transaction already in progress"));
        }
        // The deployment's transaction of the previous one (a commit that did not apply, or an
        // abort) is let go.
        if let Transaction::Committed { id: Some(id), .. } = self.transaction {
            self.store.state.lock().forget(id);
            self.store.changed.notify_waiters();
        }
        self.number += 1;
        self.transaction = Transaction::Starting;
        self.write_concern = options
            .write_concern
            .or_else(|| self.options.default_transaction.as_ref().and_then(|defaults| defaults.write_concern.clone()))
            .or_else(|| self.backend.as_ref().and_then(|backend| backend.write_concern.clone()));
        self.read_concern = options
            .read_concern
            .or_else(|| self.options.default_transaction.as_ref().and_then(|defaults| defaults.read_concern.clone()))
            .or_else(|| self.backend.as_ref().and_then(|backend| backend.read_concern.clone()));
        Ok(())
    }

    async fn commit_transaction(&mut self) -> Result<()> {
        match self.transaction {
            Transaction::None => return Err(Error::invalid_argument("no transaction started")),
            Transaction::Aborted => {
                return Err(Error::invalid_argument("Cannot call commitTransaction after calling abortTransaction"));
            }
            Transaction::Starting => {
                self.transaction = Transaction::Committed { id: None, applied: true };
                return Ok(());
            }
            Transaction::InProgress { id } => {
                self.transaction = Transaction::Committed { id: Some(id), applied: false }
            }
            Transaction::Committed { id: None, .. } => return Ok(()),
            Transaction::Committed { .. } => {}
        }
        let backend = self.backend.clone().expect("a session has its backend");
        backend.commit(self).await
    }

    async fn abort_transaction(&mut self) -> Result<()> {
        match self.transaction {
            Transaction::None => Err(Error::invalid_argument("no transaction started")),
            Transaction::Committed { .. } => {
                Err(Error::invalid_argument("Cannot call abortTransaction after calling commitTransaction"))
            }
            Transaction::Aborted => Err(Error::invalid_argument("cannot call abortTransaction twice")),
            Transaction::Starting => {
                self.transaction = Transaction::Aborted;
                Ok(())
            }
            Transaction::InProgress { id } => {
                self.transaction = Transaction::Aborted;
                // The driver ignores the errors of an abort: the transaction ends either way.
                if let Some(backend) = self.backend.clone() {
                    backend.attempt_abort().await;
                }
                self.store.state.lock().forget(id);
                self.store.changed.notify_waiters();
                Ok(())
            }
        }
    }

    fn as_any_mut(&mut self) -> &mut dyn Any {
        self
    }
}

impl Drop for MemorySession {
    fn drop(&mut self) {
        let transaction = match self.transaction {
            Transaction::InProgress { id } | Transaction::Committed { id: Some(id), .. } => Some(id),
            _ => None,
        };
        if transaction.is_none() && self.snapshot.is_none() {
            return;
        }
        let mut state = self.store.state.lock();
        if let Some(id) = transaction {
            state.forget(id);
        }
        if let Some(time) = self.snapshot.take() {
            state.release(time);
        }
        drop(state);
        self.store.changed.notify_waiters();
    }
}
