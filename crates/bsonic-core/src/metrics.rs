//! Lock-free metrics per operation and per connection pool, read as a snapshot on demand
//! (`client.metrics()` in Python), and the statistics of one call ([`CallStats`]) for a caller
//! that observes it (the Python layer's operation records and spans).
//!
//! # Attempts
//!
//! The driver retries a read or a write once after a retryable error, inside one operation, and
//! says nothing of it. Each attempt checks a connection out of a pool, in the task that runs the
//! operation: the driver backend reports each checkout it starts ([`attempt_started`]) and
//! [`counting_attempts`] counts those of a future in a task-local, so an operation knows how many
//! commands it sent without command monitoring (whose events carry the documents). The attempts
//! beyond the commands an operation sends without a retry (one, or each batch of a large insert)
//! are its retries.
//!
//! # Sends
//!
//! A write that failed may have been applied only if its request may have reached the server.
//! The driver backend reports each connection an operation checks out, from which a command is
//! sent at once ([`sending`]), and [`watching_sends`] counts those of a future in a counter that
//! outlives it, so that a write knows whether it may have been sent: when it failed without the
//! server's answer, and when its caller stopped waiting for it.

use std::cell::Cell;
use std::future::Future;
use std::sync::Arc;
use std::sync::atomic::{AtomicI64, AtomicU32, AtomicU64, Ordering};
use std::time::Duration;

use parking_lot::RwLock;

/// Upper bounds of the latency histogram buckets, in milliseconds (the last bucket is open).
pub const LATENCY_BUCKETS_MS: [f64; 14] =
    [1.0, 2.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0, f64::INFINITY];

macro_rules! operations {
    ($($variant:ident => $name:literal),+ $(,)?) => {
        /// Every operation the client performs (the Python method names; `get_more` is a cursor
        /// fetching its next batch).
        #[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
        #[repr(u8)]
        pub enum Operation {
            $(#[doc = concat!("`", $name, "`")] $variant),+
        }

        impl Operation {
            /// All operations, in declaration order.
            pub const ALL: &'static [Operation] = &[$(Operation::$variant),+];

            /// The name (`"insert_one"`).
            pub fn as_str(self) -> &'static str {
                match self { $(Operation::$variant => $name),+ }
            }
        }
    };
}

operations! {
    Ping => "ping",
    ServerVersion => "server_version",
    Command => "command",
    ListDatabaseNames => "list_database_names",
    DropDatabase => "drop_database",
    ListCollectionNames => "list_collection_names",
    InsertOne => "insert_one",
    InsertMany => "insert_many",
    BulkWrite => "bulk_write",
    FindOne => "find_one",
    Find => "find",
    GetMore => "get_more",
    UpdateOne => "update_one",
    UpdateMany => "update_many",
    ReplaceOne => "replace_one",
    DeleteOne => "delete_one",
    DeleteMany => "delete_many",
    FindOneAndUpdate => "find_one_and_update",
    FindOneAndReplace => "find_one_and_replace",
    FindOneAndDelete => "find_one_and_delete",
    CountDocuments => "count_documents",
    Distinct => "distinct",
    Aggregate => "aggregate",
    CreateIndexes => "create_indexes",
    ListIndexes => "list_indexes",
    DropIndex => "drop_index",
    Drop => "drop",
    StartSession => "start_session",
    CommitTransaction => "commit_transaction",
    AbortTransaction => "abort_transaction",
    Watch => "watch",
    WatchGetMore => "watch_get_more",
}

tokio::task_local! {
    /// The attempts of the operation the current task runs ([`counting_attempts`]).
    static ATTEMPTS: Cell<u32>;
    /// The statistics of the call the current task runs, when its caller observes them.
    static CALL: Arc<CallStats>;
    /// The connections the write the current task runs checked out ([`watching_sends`]).
    static SENDS: Arc<AtomicU32>;
}

/// Reports that the operation the current task runs holds a connection to send a command on: a
/// backend calls it as each command may start to reach the server (the driver backend, for each
/// connection the operation checks out). Does nothing outside [`watching_sends`].
pub fn sending() {
    let _ = SENDS.try_with(|sends| sends.fetch_add(1, Ordering::Relaxed));
}

/// Runs `future`, counting in `sends` the connections it checks out to send commands on
/// ([`sending`]). The count stays readable once `future` has ended or was dropped: none means
/// that nothing was sent.
pub async fn watching_sends<F: Future>(sends: Arc<AtomicU32>, future: F) -> F::Output {
    SENDS.scope(sends, future).await
}

/// Reports that the operation the current task runs started an attempt: a backend calls it for
/// each command it sends (the driver backend, for each connection the operation checks out).
/// Does nothing outside [`counting_attempts`].
pub fn attempt_started() {
    let _ = ATTEMPTS.try_with(|count| count.set(count.get().saturating_add(1)));
}

/// Runs `future` and counts the attempts it started ([`attempt_started`]); they count for an
/// enclosing [`counting_attempts`] too.
pub async fn counting_attempts<F: Future>(future: F) -> (F::Output, u32) {
    let (output, attempts) = ATTEMPTS
        .scope(Cell::new(0), async move {
            let output = future.await;
            (output, ATTEMPTS.with(Cell::get))
        })
        .await;
    let _ = ATTEMPTS.try_with(|count| count.set(count.get().saturating_add(attempts)));
    (output, attempts)
}

/// What one call did: filled by the [`Client`](crate::Client)'s operations that run inside
/// [`CallStats::observe`]. Cheap to share; read once the call has finished.
#[derive(Debug, Default)]
pub struct CallStats {
    duration_nanos: AtomicU64,
    attempts: AtomicU32,
    retries: AtomicU32,
    documents_read: AtomicU64,
    bytes_read: AtomicU64,
    documents_written: AtomicU64,
    bytes_written: AtomicU64,
}

impl CallStats {
    /// Runs `future` (an operation of the client), recording what it does here.
    ///
    /// The future it returns holds `future` once (an `async fn` would hold it twice: as its
    /// argument, and as what it awaits).
    pub fn observe<F: Future>(self: Arc<Self>, future: F) -> impl Future<Output = F::Output> {
        CALL.scope(self, future)
    }

    /// How long the operation took (the time the client's metrics record).
    pub fn duration(&self) -> Duration {
        Duration::from_nanos(self.duration_nanos.load(Ordering::Relaxed))
    }

    /// The commands the operation sent: one, and one for each retry of the driver (zero for an
    /// operation that sends none, such as a cached `server_version`).
    pub fn attempts(&self) -> u32 {
        self.attempts.load(Ordering::Relaxed)
    }

    /// The commands the operation sent again after a retryable error: its attempts beyond those
    /// it sends without a retry (one, or each command bsonic splits a large insert into).
    pub fn retries(&self) -> u32 {
        self.retries.load(Ordering::Relaxed)
    }

    /// The documents the server returned.
    pub fn documents_read(&self) -> u64 {
        self.documents_read.load(Ordering::Relaxed)
    }

    /// The BSON size of the documents the server returned (a batch: its array).
    pub fn bytes_read(&self) -> u64 {
        self.bytes_read.load(Ordering::Relaxed)
    }

    /// The documents the server reported inserted, modified, replaced, upserted or deleted.
    pub fn documents_written(&self) -> u64 {
        self.documents_written.load(Ordering::Relaxed)
    }

    /// The BSON size of the documents, replacements and updates sent to be written (counted as
    /// they are sent, whether the write was applied or not).
    pub fn bytes_written(&self) -> u64 {
        self.bytes_written.load(Ordering::Relaxed)
    }

    fn finish(&self, duration: Duration, attempts: u32, retries: u32) {
        self.duration_nanos.fetch_add(u64::try_from(duration.as_nanos()).unwrap_or(u64::MAX), Ordering::Relaxed);
        self.attempts.fetch_add(attempts, Ordering::Relaxed);
        self.retries.fetch_add(retries, Ordering::Relaxed);
    }
}

/// Whether the current task runs a call whose statistics are observed (so that what only they
/// need is not computed otherwise).
pub(crate) fn observed() -> bool {
    CALL.try_with(|_| ()).is_ok()
}

/// Adds documents and bytes read to the observed call, if any.
pub(crate) fn read(documents: u64, bytes: usize) {
    let _ = CALL.try_with(|stats| {
        stats.documents_read.fetch_add(documents, Ordering::Relaxed);
        stats.bytes_read.fetch_add(bytes as u64, Ordering::Relaxed);
    });
}

/// Adds the bytes of documents or updates sent to be written to the observed call, if any.
pub(crate) fn sent(bytes: usize) {
    let _ = CALL.try_with(|stats| stats.bytes_written.fetch_add(bytes as u64, Ordering::Relaxed));
}

/// Adds documents the server wrote to the observed call, if any.
pub(crate) fn written(documents: u64) {
    let _ = CALL.try_with(|stats| stats.documents_written.fetch_add(documents, Ordering::Relaxed));
}

/// Records the duration, attempts and retries of an operation in the observed call, if any.
pub(crate) fn finished(duration: Duration, attempts: u32, retries: u32) {
    let _ = CALL.try_with(|stats| stats.finish(duration, attempts, retries));
}

#[derive(Debug, Default)]
struct Counters {
    calls: AtomicU64,
    errors: AtomicU64,
    attempts: AtomicU64,
    retries: AtomicU64,
    duration_micros: AtomicU64,
    latency: [AtomicU64; LATENCY_BUCKETS_MS.len()],
}

/// Counters of one operation at the time of a snapshot.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct OperationMetrics {
    /// Completed calls (successful or not).
    pub calls: u64,
    /// Calls that ended with an error.
    pub errors: u64,
    /// Commands sent, the driver's retries included ([`CallStats::attempts`]).
    pub attempts: u64,
    /// Commands sent again after a retryable error ([`CallStats::retries`]).
    pub retries: u64,
    /// Total time spent, in seconds.
    pub duration: f64,
    /// Calls per latency bucket (upper bounds in [`LATENCY_BUCKETS_MS`]).
    pub latency_buckets: Vec<u64>,
}

/// A snapshot of every counter.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct MetricsSnapshot {
    /// Operations that were called at least once, with their counters.
    pub operations: Vec<(&'static str, OperationMetrics)>,
    /// Calls in progress.
    pub in_flight: i64,
    /// The connection pools, one per server (`host:port`), in the order they were created.
    pub pools: Vec<PoolSnapshot>,
}

/// Metrics of a client.
#[derive(Debug)]
pub struct Metrics {
    counters: Vec<Counters>,
    in_flight: AtomicI64,
    pools: Arc<PoolMetrics>,
}

impl Default for Metrics {
    fn default() -> Self {
        Self {
            counters: Operation::ALL.iter().map(|_| Counters::default()).collect(),
            in_flight: AtomicI64::new(0),
            pools: Arc::default(),
        }
    }
}

impl Metrics {
    /// Marks a call as in flight until the returned guard is dropped.
    pub fn start(&self) -> InFlight<'_> {
        self.in_flight.fetch_add(1, Ordering::Relaxed);
        InFlight(self)
    }

    /// The counters of the connection pools, which a backend that has pools updates.
    pub fn pools(&self) -> &Arc<PoolMetrics> {
        &self.pools
    }

    /// Records a finished call that sent `attempts` commands, `retries` of them again after a
    /// retryable error.
    pub fn record(&self, operation: Operation, duration: Duration, failed: bool, attempts: u32, retries: u32) {
        let counters = &self.counters[operation as usize];
        counters.calls.fetch_add(1, Ordering::Relaxed);
        if failed {
            counters.errors.fetch_add(1, Ordering::Relaxed);
        }
        if attempts > 0 {
            counters.attempts.fetch_add(u64::from(attempts), Ordering::Relaxed);
        }
        if retries > 0 {
            counters.retries.fetch_add(u64::from(retries), Ordering::Relaxed);
        }
        let micros = u64::try_from(duration.as_micros()).unwrap_or(u64::MAX);
        counters.duration_micros.fetch_add(micros, Ordering::Relaxed);
        let millis = duration.as_secs_f64() * 1000.0;
        let bucket =
            LATENCY_BUCKETS_MS.iter().position(|bound| millis <= *bound).unwrap_or(LATENCY_BUCKETS_MS.len() - 1);
        counters.latency[bucket].fetch_add(1, Ordering::Relaxed);
    }

    /// The counters of every operation that was called at least once.
    pub fn snapshot(&self) -> MetricsSnapshot {
        let operations = Operation::ALL
            .iter()
            .zip(&self.counters)
            .filter(|(_, counters)| counters.calls.load(Ordering::Relaxed) > 0)
            .map(|(operation, counters)| {
                (
                    operation.as_str(),
                    OperationMetrics {
                        calls: counters.calls.load(Ordering::Relaxed),
                        errors: counters.errors.load(Ordering::Relaxed),
                        attempts: counters.attempts.load(Ordering::Relaxed),
                        retries: counters.retries.load(Ordering::Relaxed),
                        duration: counters.duration_micros.load(Ordering::Relaxed) as f64 / 1_000_000.0,
                        latency_buckets: counters.latency.iter().map(|count| count.load(Ordering::Relaxed)).collect(),
                    },
                )
            })
            .collect();
        MetricsSnapshot { operations, in_flight: self.in_flight.load(Ordering::Relaxed), pools: self.pools.snapshot() }
    }

    /// Resets every counter (calls in flight stay counted, and so do the connections, the
    /// connections in use and the checkouts waiting of the pools).
    pub fn reset(&self) {
        self.pools.reset();
        for counters in &self.counters {
            for counter in
                [&counters.calls, &counters.errors, &counters.attempts, &counters.retries, &counters.duration_micros]
            {
                counter.store(0, Ordering::Relaxed);
            }
            for counter in &counters.latency {
                counter.store(0, Ordering::Relaxed);
            }
        }
    }
}

/// A call in flight; dropping it ends the call.
#[derive(Debug)]
pub struct InFlight<'a>(&'a Metrics);

/// The counters of one connection pool (the connections to one server), which the backend
/// updates as the driver reports what its pools do.
#[derive(Debug)]
pub struct PoolCounters {
    address: String,
    max_size: AtomicU64,
    connections: AtomicI64,
    in_use: AtomicI64,
    pending: AtomicI64,
    checkouts: AtomicU64,
    checkout_failures: AtomicU64,
    timeouts: AtomicU64,
    wait_micros: AtomicU64,
    cleared: AtomicU64,
}

impl PoolCounters {
    /// A connection is being opened.
    pub fn connection_created(&self) {
        self.connections.fetch_add(1, Ordering::Relaxed);
    }

    /// A connection was closed.
    pub fn connection_closed(&self) {
        self.connections.fetch_sub(1, Ordering::Relaxed);
    }

    /// An operation started waiting for a connection.
    pub fn checkout_started(&self) {
        self.pending.fetch_add(1, Ordering::Relaxed);
    }

    /// An operation got a connection after waiting `waited`.
    pub fn checked_out(&self, waited: Duration) {
        self.pending.fetch_sub(1, Ordering::Relaxed);
        self.in_use.fetch_add(1, Ordering::Relaxed);
        self.checkouts.fetch_add(1, Ordering::Relaxed);
        self.wait_micros.fetch_add(u64::try_from(waited.as_micros()).unwrap_or(u64::MAX), Ordering::Relaxed);
    }

    /// An operation got no connection after waiting `waited` (`timed_out`: none was free in time).
    pub fn checkout_failed(&self, waited: Duration, timed_out: bool) {
        self.pending.fetch_sub(1, Ordering::Relaxed);
        self.checkout_failures.fetch_add(1, Ordering::Relaxed);
        if timed_out {
            self.timeouts.fetch_add(1, Ordering::Relaxed);
        }
        self.wait_micros.fetch_add(u64::try_from(waited.as_micros()).unwrap_or(u64::MAX), Ordering::Relaxed);
    }

    /// A connection went back to the pool.
    pub fn checked_in(&self) {
        self.in_use.fetch_sub(1, Ordering::Relaxed);
    }

    /// The pool was cleared (its connections are closed and opened again).
    pub fn cleared(&self) {
        self.cleared.fetch_add(1, Ordering::Relaxed);
    }

    fn snapshot(&self) -> PoolSnapshot {
        let gauge = |value: &AtomicI64| u64::try_from(value.load(Ordering::Relaxed)).unwrap_or(0);
        PoolSnapshot {
            address: self.address.clone(),
            max_size: self.max_size.load(Ordering::Relaxed),
            connections: gauge(&self.connections),
            in_use: gauge(&self.in_use),
            pending: gauge(&self.pending),
            checkouts: self.checkouts.load(Ordering::Relaxed),
            checkout_failures: self.checkout_failures.load(Ordering::Relaxed),
            timeouts: self.timeouts.load(Ordering::Relaxed),
            wait_time: self.wait_micros.load(Ordering::Relaxed) as f64 / 1_000_000.0,
            cleared: self.cleared.load(Ordering::Relaxed),
        }
    }

    fn reset(&self) {
        for counter in [&self.checkouts, &self.checkout_failures, &self.timeouts, &self.wait_micros, &self.cleared] {
            counter.store(0, Ordering::Relaxed);
        }
    }
}

/// A connection pool's counters at the time of a snapshot.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct PoolSnapshot {
    /// The server, `host:port`.
    pub address: String,
    /// The most connections the pool opens (`max_pool_size`; 0: no limit).
    pub max_size: u64,
    /// Connections open or being opened.
    pub connections: u64,
    /// Connections checked out by operations.
    pub in_use: u64,
    /// Operations waiting for a connection.
    pub pending: u64,
    /// Connections checked out.
    pub checkouts: u64,
    /// Checkouts that got no connection (the server could not be reached, the pool was cleared
    /// or closed, or none was free in time).
    pub checkout_failures: u64,
    /// Checkouts that got no connection because none was free in time.
    pub timeouts: u64,
    /// Seconds operations spent waiting for connections, in total.
    pub wait_time: f64,
    /// Times the pool was cleared after an error.
    pub cleared: u64,
}

/// The connection pools of a client.
#[derive(Debug, Default)]
pub struct PoolMetrics {
    pools: RwLock<Vec<Arc<PoolCounters>>>,
}

impl PoolMetrics {
    /// A pool to `address` was created, with at most `max_size` connections (0: no limit).
    pub fn created(&self, address: String, max_size: u64) -> Arc<PoolCounters> {
        let counters = Arc::new(PoolCounters {
            address,
            max_size: AtomicU64::new(max_size),
            connections: AtomicI64::new(0),
            in_use: AtomicI64::new(0),
            pending: AtomicI64::new(0),
            checkouts: AtomicU64::new(0),
            checkout_failures: AtomicU64::new(0),
            timeouts: AtomicU64::new(0),
            wait_micros: AtomicU64::new(0),
            cleared: AtomicU64::new(0),
        });
        let mut pools = self.pools.write();
        pools.retain(|pool| pool.address != counters.address);
        pools.push(Arc::clone(&counters));
        counters
    }

    /// The pool to `address` was closed (the server left the deployment, or the client closed).
    pub fn closed(&self, address: &str) {
        self.pools.write().retain(|pool| pool.address != address);
    }

    /// The pools, in the order they were created.
    pub fn snapshot(&self) -> Vec<PoolSnapshot> {
        self.pools.read().iter().map(|pool| pool.snapshot()).collect()
    }

    fn reset(&self) {
        for pool in self.pools.read().iter() {
            pool.reset();
        }
    }
}

impl Drop for InFlight<'_> {
    fn drop(&mut self) {
        self.0.in_flight.fetch_sub(1, Ordering::Relaxed);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn records_calls_errors_and_latency() {
        let metrics = Metrics::default();
        {
            let _call = metrics.start();
            assert_eq!(metrics.snapshot().in_flight, 1);
            metrics.record(Operation::InsertOne, Duration::from_millis(3), false, 1, 0);
            metrics.record(Operation::InsertOne, Duration::from_secs(20), true, 3, 2);
        }
        let snapshot = metrics.snapshot();
        assert_eq!(snapshot.in_flight, 0);
        assert_eq!(snapshot.operations.len(), 1);
        let (name, insert) = &snapshot.operations[0];
        assert_eq!(*name, "insert_one");
        assert_eq!((insert.calls, insert.errors, insert.attempts, insert.retries), (2, 1, 4, 2));
        assert!((insert.duration - 20.003).abs() < 1e-9);
        assert_eq!(insert.latency_buckets[2], 1, "3 ms is in the 5 ms bucket");
        assert_eq!(insert.latency_buckets[LATENCY_BUCKETS_MS.len() - 1], 1, "20 s is in the open bucket");
        metrics.reset();
        assert!(metrics.snapshot().operations.is_empty());
    }

    #[tokio::test]
    async fn attempts_are_counted_per_task_and_add_up_when_nested() {
        attempt_started(); // outside a count: ignored
        let ((), outer) = counting_attempts(async {
            attempt_started();
            let ((), inner) = counting_attempts(async {
                attempt_started();
                attempt_started();
            })
            .await;
            assert_eq!(inner, 2);
            // Another task's attempts are its own.
            tokio::spawn(async { attempt_started() }).await.unwrap();
        })
        .await;
        assert_eq!(outer, 3);
    }

    #[tokio::test]
    async fn an_observed_call_records_what_it_did() {
        read(1, 10); // outside an observed call: ignored
        let stats = Arc::new(CallStats::default());
        Arc::clone(&stats)
            .observe(async {
                assert!(observed());
                read(2, 100);
                sent(40);
                written(1);
                finished(Duration::from_millis(5), 2, 1);
            })
            .await;
        assert!(!observed());
        assert_eq!((stats.documents_read(), stats.bytes_read()), (2, 100));
        assert_eq!((stats.documents_written(), stats.bytes_written()), (1, 40));
        assert_eq!((stats.duration(), stats.attempts(), stats.retries()), (Duration::from_millis(5), 2, 1));
    }

    #[test]
    fn pools_count_connections_checkouts_and_waits() {
        let metrics = Metrics::default();
        let pool = metrics.pools().created("db:27017".to_owned(), 100);
        pool.connection_created();
        pool.connection_created();
        pool.checkout_started();
        pool.checked_out(Duration::from_millis(2));
        pool.checkout_started();
        pool.checkout_started();
        pool.checkout_failed(Duration::from_millis(3), true);
        pool.cleared();
        let snapshot = &metrics.snapshot().pools[0];
        assert_eq!(snapshot.address, "db:27017");
        assert_eq!((snapshot.max_size, snapshot.connections, snapshot.in_use, snapshot.pending), (100, 2, 1, 1));
        assert_eq!((snapshot.checkouts, snapshot.checkout_failures, snapshot.timeouts, snapshot.cleared), (1, 1, 1, 1));
        assert!((snapshot.wait_time - 0.005).abs() < 1e-9);
        pool.checked_in();
        pool.connection_closed();
        metrics.reset();
        let snapshot = &metrics.snapshot().pools[0];
        assert_eq!((snapshot.connections, snapshot.in_use, snapshot.pending, snapshot.checkouts), (1, 0, 1, 0));
        metrics.pools().closed("db:27017");
        assert!(metrics.snapshot().pools.is_empty());
    }

    #[test]
    fn names_are_unique() {
        let mut names: Vec<_> = Operation::ALL.iter().map(|operation| operation.as_str()).collect();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), Operation::ALL.len());
    }
}
