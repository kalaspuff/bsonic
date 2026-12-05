//! Typed events. The core records them in a bounded buffer; the Python layer pulls them and
//! routes them to logging and hooks, so Rust threads never call into Python.
//!
//! The driver's connection pool (CMAP) and server monitoring (SDAM) events are turned into
//! these kinds where they matter to an application (a pool cleared after an error, a server that
//! changed its role or stopped answering); command monitoring is never enabled, since commands
//! carry documents.
//!
//! When adding a kind: add a line to `event_kinds!` and the same member, at the same position,
//! to `EventKind` in `python/bsonic/events.py` (`scripts/check_consistency.py` compares them),
//! then run `uv run python scripts/generate_reference.py`.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use parking_lot::Mutex;
use tokio::sync::Notify;

/// Severity of an event (maps to a Python logging level).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Level {
    /// Detailed diagnostics.
    Debug,
    /// Normal milestones.
    Info,
    /// Something unexpected that was handled.
    Warning,
    /// A failure that needs attention.
    Error,
}

impl Level {
    /// Lowercase name.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Debug => "debug",
            Self::Info => "info",
            Self::Warning => "warning",
            Self::Error => "error",
        }
    }
}

macro_rules! event_kinds {
    ($($variant:ident => ($name:literal, $level:ident, $doc:literal)),+ $(,)?) => {
        /// Every kind of event the core can emit.
        #[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
        #[repr(u8)]
        pub enum EventKind {
            $(#[doc = $doc] $variant),+
        }

        impl EventKind {
            /// All kinds, in declaration order.
            pub const ALL: &'static [EventKind] = &[$(EventKind::$variant),+];

            /// Stable dotted name, e.g. `server.changed`.
            pub fn as_str(self) -> &'static str {
                match self { $(EventKind::$variant => $name),+ }
            }

            /// Default severity.
            pub fn default_level(self) -> Level {
                match self { $(EventKind::$variant => Level::$level),+ }
            }

            /// One-line description (also used for the generated reference docs).
            pub fn description(self) -> &'static str {
                match self { $(EventKind::$variant => $doc),+ }
            }

            /// Parses a dotted name.
            pub fn parse(name: &str) -> Option<Self> {
                match name { $($name => Some(EventKind::$variant),)+ _ => None }
            }
        }
    };
}

event_kinds! {
    OperationSlow => ("operation.slow", Warning, "An operation took longer than slow_operation_threshold."),
    PoolCleared => ("pool.cleared", Warning, "The connection pool of a server was cleared after an error (a network failure, a failover): its connections are closed and opened again."),
    PoolCheckoutFailed => ("pool.checkout_failed", Warning, "No connection to a server could be checked out of its pool (the server could not be reached, or the pool was cleared or closed)."),
    ServerChanged => ("server.changed", Info, "A server changed its role (a new primary was elected, a member became a secondary or unreachable): a warning when it became unreachable (Unknown), info otherwise."),
    ServerHeartbeatFailed => ("server.heartbeat_failed", Debug, "A server did not answer the monitor's heartbeat: it is unreachable or not responding (each check that fails; server.changed reports when a server becomes unreachable)."),
    ChangeStreamResumed => ("change_stream.resumed", Info, "A change stream was opened again from its last resume token after a resumable error (a failover, a network error)."),
    OperationRetried => ("operation.retried", Info, "The driver sent an operation again after a retryable error (a network error, a failover, a cleared pool): the event says how many commands it sent, how many of them again, and its outcome."),
    TopologyChanged => ("topology.changed", Info, "The deployment's topology changed its type (a replica set lost or found its primary, servers were discovered)."),
    ClientCloseTimedOut => ("client.close_timed_out", Warning, "close() waited 5 s for the MongoDB driver to stop and it had not (a race in the driver can deadlock its shutdown): the client is closed, and the driver's tasks are left behind with the connections they hold, until they stop or the process exits."),
    OperationCancelled => ("operation.cancelled", Warning, "A write was cancelled (task.cancel(), asyncio.timeout()) after its request was sent: it finished on its own, within the client's timeout, and the event says its outcome: applied, refused (with the error and its code) or unknown. A write of several (a batch, an insert_many) finished the commands it sent and sent no others: the event counts its writes applied, refused, unknown and unsent."),
}

/// One event. Fields carry addresses, names, codes and durations - never document contents (they may hold
/// personal data).
#[derive(Clone, Debug, PartialEq)]
pub struct Event {
    /// What happened.
    pub kind: EventKind,
    /// Human readable summary.
    pub message: String,
    /// Structured context.
    pub fields: Vec<(&'static str, String)>,
}

impl Event {
    /// Creates an event without fields.
    pub fn new(kind: EventKind, message: impl Into<String>) -> Self {
        Self { kind, message: message.into(), fields: Vec::new() }
    }

    /// Adds a field.
    #[must_use]
    pub fn field(mut self, name: &'static str, value: impl ToString) -> Self {
        self.fields.push((name, value.to_string()));
        self
    }
}

/// Bounded event buffer. Emitting a disabled kind costs one atomic load.
#[derive(Debug)]
pub struct EventBus {
    enabled: AtomicU64,
    buffer: Mutex<VecDeque<Event>>,
    capacity: usize,
    dropped: AtomicU64,
    notify: Notify,
}

impl EventBus {
    /// A bus that keeps at most `capacity` events; every kind is disabled.
    pub fn new(capacity: usize) -> Self {
        const { assert!(EventKind::ALL.len() <= 64, "the enabled set is a 64-bit mask") };
        Self {
            enabled: AtomicU64::new(0),
            buffer: Mutex::new(VecDeque::new()),
            capacity,
            dropped: AtomicU64::new(0),
            notify: Notify::new(),
        }
    }

    /// Enables exactly `kinds` (the Python layer passes what logging and hooks want).
    pub fn set_enabled(&self, kinds: &[EventKind]) {
        let mask = kinds.iter().fold(0u64, |mask, kind| mask | 1 << *kind as u8);
        self.enabled.store(mask, Ordering::Relaxed);
    }

    /// Whether events of `kind` are recorded.
    pub fn is_enabled(&self, kind: EventKind) -> bool {
        self.enabled.load(Ordering::Relaxed) & (1 << kind as u8) != 0
    }

    /// Records an event; `build` only runs when the kind is enabled.
    pub fn emit(&self, kind: EventKind, build: impl FnOnce() -> Event) {
        if !self.is_enabled(kind) {
            return;
        }
        self.record(build());
    }

    /// Records `event` whether its kind is enabled or not: for an event whose kind was enabled
    /// when what it reports began (closing the client disables every kind first).
    pub fn record(&self, event: Event) {
        {
            let mut buffer = self.buffer.lock();
            if buffer.len() >= self.capacity {
                self.dropped.fetch_add(1, Ordering::Relaxed);
                return;
            }
            buffer.push_back(event);
        }
        self.notify.notify_waiters();
    }

    /// Takes up to `max` buffered events without waiting.
    pub fn drain(&self, max: usize) -> Vec<Event> {
        let mut buffer = self.buffer.lock();
        let count = max.min(buffer.len());
        buffer.drain(..count).collect()
    }

    /// Waits up to `timeout` until at least one event is buffered, without taking any.
    ///
    /// Returns whether events are buffered. The Python layer waits with this and then drains
    /// synchronously, so no batch of events is ever in flight between two consumers.
    pub async fn wait(&self, timeout: Duration) -> bool {
        let notified = self.notify.notified();
        tokio::pin!(notified);
        // Register before checking the buffer so that an event emitted in between wakes us.
        notified.as_mut().enable();
        if !self.buffer.lock().is_empty() {
            return true;
        }
        let _ = tokio::time::timeout(timeout, notified).await;
        !self.buffer.lock().is_empty()
    }

    /// Returns and resets the number of events dropped because the buffer was full.
    pub fn take_dropped(&self) -> u64 {
        self.dropped.swap(0, Ordering::Relaxed)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;

    #[test]
    fn names_are_unique_and_parse_back() {
        for kind in EventKind::ALL {
            assert_eq!(EventKind::parse(kind.as_str()), Some(*kind));
        }
    }

    #[test]
    fn disabled_kinds_are_not_built_and_overflow_is_counted() {
        let bus = EventBus::new(1);
        bus.emit(EventKind::OperationSlow, || unreachable!("disabled kinds are not built"));
        bus.set_enabled(&[EventKind::OperationSlow]);
        bus.emit(EventKind::OperationSlow, || Event::new(EventKind::OperationSlow, "one"));
        bus.emit(EventKind::OperationSlow, || Event::new(EventKind::OperationSlow, "two"));
        assert_eq!(bus.drain(10).len(), 1);
        assert_eq!(bus.take_dropped(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn wait_returns_when_events_are_buffered_or_times_out() {
        let bus = Arc::new(EventBus::new(10));
        bus.set_enabled(EventKind::ALL);
        assert!(!bus.wait(Duration::from_secs(1)).await);
        let emitter = Arc::clone(&bus);
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(100)).await;
            emitter.emit(EventKind::ServerChanged, || Event::new(EventKind::ServerChanged, "created"));
        });
        assert!(bus.wait(Duration::from_secs(5)).await);
        assert!(bus.wait(Duration::from_secs(5)).await, "waiting takes nothing");
        assert_eq!(bus.drain(10).len(), 1);
    }
}
