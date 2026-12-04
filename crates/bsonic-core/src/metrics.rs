//! Lock-free metrics per operation, read as a snapshot on demand (`client.metrics()` in Python).

use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};
use std::time::Duration;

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

#[derive(Debug, Default)]
struct Counters {
    calls: AtomicU64,
    errors: AtomicU64,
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
}

/// Metrics of a client.
#[derive(Debug)]
pub struct Metrics {
    counters: Vec<Counters>,
    in_flight: AtomicI64,
}

impl Default for Metrics {
    fn default() -> Self {
        Self { counters: Operation::ALL.iter().map(|_| Counters::default()).collect(), in_flight: AtomicI64::new(0) }
    }
}

impl Metrics {
    /// Marks a call as in flight until the returned guard is dropped.
    pub fn start(&self) -> InFlight<'_> {
        self.in_flight.fetch_add(1, Ordering::Relaxed);
        InFlight(self)
    }

    /// Records a finished call.
    pub fn record(&self, operation: Operation, duration: Duration, failed: bool) {
        let counters = &self.counters[operation as usize];
        counters.calls.fetch_add(1, Ordering::Relaxed);
        if failed {
            counters.errors.fetch_add(1, Ordering::Relaxed);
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
                        duration: counters.duration_micros.load(Ordering::Relaxed) as f64 / 1_000_000.0,
                        latency_buckets: counters.latency.iter().map(|count| count.load(Ordering::Relaxed)).collect(),
                    },
                )
            })
            .collect();
        MetricsSnapshot { operations, in_flight: self.in_flight.load(Ordering::Relaxed) }
    }

    /// Resets every counter (calls in flight stay counted).
    pub fn reset(&self) {
        for counters in &self.counters {
            for counter in [&counters.calls, &counters.errors, &counters.duration_micros] {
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
            metrics.record(Operation::InsertOne, Duration::from_millis(3), false);
            metrics.record(Operation::InsertOne, Duration::from_secs(20), true);
        }
        let snapshot = metrics.snapshot();
        assert_eq!(snapshot.in_flight, 0);
        assert_eq!(snapshot.operations.len(), 1);
        let (name, insert) = &snapshot.operations[0];
        assert_eq!(*name, "insert_one");
        assert_eq!((insert.calls, insert.errors), (2, 1));
        assert!((insert.duration - 20.003).abs() < 1e-9);
        assert_eq!(insert.latency_buckets[2], 1, "3 ms is in the 5 ms bucket");
        assert_eq!(insert.latency_buckets[LATENCY_BUCKETS_MS.len() - 1], 1, "20 s is in the open bucket");
        metrics.reset();
        assert!(metrics.snapshot().operations.is_empty());
    }

    #[test]
    fn names_are_unique() {
        let mut names: Vec<_> = Operation::ALL.iter().map(|operation| operation.as_str()).collect();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), Operation::ALL.len());
    }
}
