//! The client: every operation of a [`Backend`], with the checks that keep values from becoming
//! operators, `_id`s for new documents, the client-side time limit, metrics and slow operation
//! events; and [`Session`]s, in which operations see each other's writes and run transactions.

use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};

use bson::{RawBson, RawDocument, RawDocumentBuf, cstr};
use tokio::sync::{Mutex, MutexGuard, OnceCell};

use crate::backend::driver::DriverBackend;
use crate::backend::{
    AggregateRequest, Backend, Batch, CountRequest, CursorPage, CursorPort, DeleteRequest, FindRequest, IndexSpec,
    Namespace, ReplaceRequest, ServerVersion, SessionOptions, SessionPort, TransactionOptions, Update, UpdateOutput,
    UpdateRequest,
};
use crate::config::ClientConfig;
use crate::error::{Error, ErrorKind, Result};
use crate::events::{Event, EventBus, EventKind};
use crate::metrics::{Metrics, Operation};
use crate::{oid, validate};

#[derive(Debug)]
struct Inner {
    backend: Arc<dyn Backend>,
    events: Arc<EventBus>,
    metrics: Metrics,
    timeout: Option<Duration>,
    slow_operation_threshold: Option<Duration>,
    closed: AtomicBool,
    /// The deployment's version, once [`Client::server_version`] has asked for it.
    server_version: OnceCell<ServerVersion>,
}

/// A client of one deployment. Cheap to clone: clones share the connections.
#[derive(Clone, Debug)]
pub struct Client {
    inner: Arc<Inner>,
}

/// A session of a [`Client`] ([`Client::start_session`]): the operations given it see each
/// other's writes in order (causal consistency), and it runs one transaction at a time.
///
/// Cheap to clone: clones are the same session. One operation uses it at a time; the others wait
/// their turn, within their `timeout`. The session ends when its last clone is dropped, and a
/// transaction still in progress then is aborted.
#[derive(Clone, Debug)]
pub struct Session {
    inner: Arc<SessionInner>,
}

#[derive(Debug)]
struct SessionInner {
    /// The client that started the session (a `Weak`, so that its address stays its own).
    client: Weak<Inner>,
    port: Mutex<Box<dyn SessionPort>>,
    in_transaction: AtomicBool,
}

type SessionGuard<'s> = Option<MutexGuard<'s, Box<dyn SessionPort>>>;

/// The session of a guard, as the backend takes it.
fn port<'g>(guard: &'g mut SessionGuard<'_>) -> Option<&'g mut dyn SessionPort> {
    match guard {
        Some(guard) => Some(guard.as_mut()),
        None => None,
    }
}

impl Session {
    /// Whether a transaction is in progress: started, and neither committed nor aborted.
    pub fn in_transaction(&self) -> bool {
        self.inner.in_transaction.load(Ordering::Acquire)
    }

    /// Starts a transaction: the operations given this session until
    /// [`Client::commit_transaction`] (or [`Client::abort_transaction`]) are applied together, or
    /// not at all. Transactions need a replica set or a sharded cluster.
    pub async fn start_transaction(&self, options: TransactionOptions) -> Result<()> {
        let mut port = self.inner.port.lock().await;
        let result = port.start_transaction(options).await;
        self.inner.in_transaction.store(port.in_transaction(), Ordering::Release);
        result.map_err(|error| error.with_operation("start_transaction"))
    }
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
        let backend = DriverBackend::connect(&config, events.clone()).await?;
        Ok(Self::with_backend(&config, Arc::new(backend), events))
    }

    /// A client of `backend`, whose events go to `events`.
    pub fn with_backend(config: &ClientConfig, backend: Arc<dyn Backend>, events: Arc<EventBus>) -> Self {
        Self {
            inner: Arc::new(Inner {
                backend,
                events,
                metrics: Metrics::default(),
                timeout: config.timeout(),
                slow_operation_threshold: config.slow_operation_threshold(),
                closed: AtomicBool::new(false),
                server_version: OnceCell::new(),
            }),
        }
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

    /// Closes the client: new calls fail with a shutdown error, calls in progress are
    /// interrupted, and the connections are closed.
    pub async fn shutdown(&self) {
        if !self.inner.closed.swap(true, Ordering::AcqRel) {
            // The driver's monitors and pools report their own shutdown as failures (a heartbeat
            // that got no answer): those are not events of the deployment.
            self.inner.events.set_enabled(&[]);
            self.inner.backend.shutdown().await;
        }
    }

    /// Starts a session.
    pub async fn start_session(&self, options: SessionOptions) -> Result<Session> {
        let port = self.call(Operation::StartSession, None, self.inner.backend.start_session(options)).await?;
        Ok(Session {
            inner: Arc::new(SessionInner {
                client: Arc::downgrade(&self.inner),
                in_transaction: AtomicBool::new(port.in_transaction()),
                port: Mutex::new(port),
            }),
        })
    }

    /// Commits the transaction of `session`. An error labelled `UnknownTransactionCommitResult`
    /// leaves the outcome open: committing again is safe.
    pub async fn commit_transaction(&self, session: &Session) -> Result<()> {
        self.call(Operation::CommitTransaction, None, async {
            let mut guard = self.lock(Some(session)).await?;
            let port = port(&mut guard).expect("a session was given");
            let result = port.commit_transaction().await;
            session.inner.in_transaction.store(port.in_transaction(), Ordering::Release);
            result
        })
        .await
    }

    /// Aborts the transaction of `session`: its writes are discarded.
    pub async fn abort_transaction(&self, session: &Session) -> Result<()> {
        self.call(Operation::AbortTransaction, None, async {
            let mut guard = self.lock(Some(session)).await?;
            let port = port(&mut guard).expect("a session was given");
            let result = port.abort_transaction().await;
            session.inner.in_transaction.store(port.in_transaction(), Ordering::Release);
            result
        })
        .await
    }

    /// The session's turn: waits for the operation using it, if any. Refuses a session of
    /// another client.
    async fn lock<'s>(&self, session: Option<&'s Session>) -> Result<SessionGuard<'s>> {
        let Some(session) = session else { return Ok(None) };
        if !std::ptr::eq(session.inner.client.as_ptr(), Arc::as_ptr(&self.inner)) {
            return Err(Error::invalid_argument(
                "the session was started by another client: use it with the client that started it",
            ));
        }
        Ok(Some(session.inner.port.lock().await))
    }

    /// Runs `future` as `operation`: refused once the client is closed, limited to the client's
    /// `timeout`, measured, and its error names the operation.
    async fn call<T>(
        &self,
        operation: Operation,
        namespace: Option<&Namespace>,
        future: impl Future<Output = Result<T>>,
    ) -> Result<T> {
        if self.is_closed() {
            return Err(Error::shutdown());
        }
        let _in_flight = self.inner.metrics.start();
        let started = Instant::now();
        let result = match self.inner.timeout {
            Some(limit) => tokio::time::timeout(limit, future).await.unwrap_or_else(|_| {
                Err(Error::new(
                    ErrorKind::Timeout,
                    format!(
                        "the operation did not finish within the client's timeout ({} s); a write may have been applied",
                        limit.as_secs_f64()
                    ),
                ))
            }),
            None => future.await,
        };
        let elapsed = started.elapsed();
        self.inner.metrics.record(operation, elapsed, result.is_err());
        if let Some(threshold) = self.inner.slow_operation_threshold
            && elapsed >= threshold
        {
            self.inner.events.emit(EventKind::OperationSlow, || {
                let mut event = Event::new(
                    EventKind::OperationSlow,
                    format!("{} took {:.3} s", operation.as_str(), elapsed.as_secs_f64()),
                )
                .field("operation", operation.as_str())
                .field("duration", elapsed.as_secs_f64());
                if let Some(namespace) = namespace {
                    event = event.field("database", &namespace.database).field("collection", &namespace.collection);
                }
                event
            });
        }
        result.map_err(|error| error.with_operation(operation.as_str()))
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
            let mut guard = self.lock(session).await?;
            self.inner.backend.command(database, command, port(&mut guard)).await
        })
        .await
    }

    /// The names of the databases.
    pub async fn list_database_names(&self) -> Result<Vec<String>> {
        self.call(Operation::ListDatabaseNames, None, self.inner.backend.list_database_names()).await
    }

    /// Drops a database.
    pub async fn drop_database(&self, database: &str) -> Result<()> {
        self.call(Operation::DropDatabase, None, self.inner.backend.drop_database(database)).await
    }

    /// The names of the collections of a database.
    pub async fn list_collection_names(&self, database: &str) -> Result<Vec<String>> {
        self.call(Operation::ListCollectionNames, None, self.inner.backend.list_collection_names(database)).await
    }

    /// Inserts a document and returns its `_id` (a new ObjectId, put first, when it has none).
    pub async fn insert_one(
        &self,
        namespace: &Namespace,
        document: RawDocumentBuf,
        session: Option<&Session>,
    ) -> Result<RawBson> {
        let (document, id) = with_id(document).map_err(|error| error.with_operation("insert_one"))?;
        self.call(Operation::InsertOne, Some(namespace), async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.insert_one(namespace, document, port(&mut guard)).await
        })
        .await?;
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
            .map_err(|error| error.with_operation("insert_many"))?
            .into_iter()
            .unzip();
        let inserting = async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.insert_many(namespace, documents, ordered, port(&mut guard)).await
        };
        match self.call(Operation::InsertMany, Some(namespace), inserting).await {
            Ok(()) => Ok(ids),
            Err(mut error) => {
                if let ErrorKind::BulkWrite { write_errors, inserted, .. } = &mut error.kind {
                    *inserted = inserted_positions(count, ordered, write_errors);
                }
                Err(error)
            }
        }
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
            let mut guard = self.lock(session).await?;
            self.inner.backend.find(namespace, request, port(&mut guard)).await
        })
        .await
    }

    /// Finds the first matching document.
    pub async fn find_one(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&Session>,
    ) -> Result<Option<RawDocumentBuf>> {
        self.call(Operation::FindOne, Some(namespace), async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.find_one(namespace, request, port(&mut guard)).await
        })
        .await
    }

    /// The next batch of a cursor, or `None` when there are no more. `session` is the session the
    /// cursor was opened in, if any.
    pub async fn get_more(&self, cursor: &mut dyn CursorPort, session: Option<&Session>) -> Result<Option<Batch>> {
        self.call(Operation::GetMore, None, async {
            let mut guard = self.lock(session).await?;
            cursor.next_batch(port(&mut guard)).await
        })
        .await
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
        .map_err(|error| error.with_operation(operation.as_str()))?;
        self.call(operation, Some(namespace), async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.update(namespace, request, port(&mut guard)).await
        })
        .await
    }

    /// Replaces the first matching document.
    pub async fn replace_one(
        &self,
        namespace: &Namespace,
        request: ReplaceRequest,
        session: Option<&Session>,
    ) -> Result<UpdateOutput> {
        validate::replacement(&request.replacement).map_err(|error| error.with_operation("replace_one"))?;
        self.call(Operation::ReplaceOne, Some(namespace), async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.replace_one(namespace, request, port(&mut guard)).await
        })
        .await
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
        self.call(operation, Some(namespace), async {
            let mut guard = self.lock(session).await?;
            self.inner.backend.delete(namespace, request, port(&mut guard)).await
        })
        .await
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
            let mut guard = self.lock(session).await?;
            self.inner.backend.count_documents(namespace, request, port(&mut guard)).await
        })
        .await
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
            let mut guard = self.lock(session).await?;
            self.inner.backend.aggregate(namespace, request, port(&mut guard)).await
        })
        .await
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
        self.call(Operation::CreateIndexes, Some(namespace), self.inner.backend.create_indexes(namespace, indexes))
            .await
    }

    /// The indexes of a collection (none when it does not exist).
    pub async fn list_indexes(&self, namespace: &Namespace) -> Result<CursorPage> {
        self.call(Operation::ListIndexes, Some(namespace), self.inner.backend.list_indexes(namespace)).await
    }

    /// Drops an index by name.
    pub async fn drop_index(&self, namespace: &Namespace, name: &str) -> Result<()> {
        if name == "*" {
            return Err(Error::invalid_argument("drop_index takes the name of one index, not \"*\"")
                .with_operation("drop_index"));
        }
        self.call(Operation::DropIndex, Some(namespace), self.inner.backend.drop_index(namespace, name)).await
    }

    /// Drops a collection with its indexes (no error when it does not exist).
    pub async fn drop_collection(&self, namespace: &Namespace) -> Result<()> {
        self.call(Operation::Drop, Some(namespace), self.inner.backend.drop_collection(namespace)).await
    }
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
}
