//! Work that goes on after its caller stopped waiting for it, and waiting for it to end.
//!
//! A write whose call is cancelled after it was sent finishes on a task of its own (see
//! [`crate::client`]): its caller is gone, but what it does still lands on the server. Whoever
//! decides from a read whether that write was applied (bsonic settles an instance's write whose
//! outcome is unknown that way) must read only once it ended, or the read can come before the
//! write and find it not applied. [`detached_writes`] tracks those writes in the process, and
//! [`Tracker::ended_before`] waits for the ones begun before a [`Tracker::mark`].

use std::collections::BTreeSet;
use std::sync::{Arc, LazyLock};

use parking_lot::Mutex;
use tokio::sync::Notify;

/// Work in progress that nobody awaits any more, so that a later caller can wait for what began
/// before it (and only for that: work begun meanwhile never makes it wait longer).
#[derive(Debug, Default)]
pub struct Tracker {
    state: Mutex<State>,
    ended: Notify,
}

#[derive(Debug, Default)]
struct State {
    next: u64,
    running: BTreeSet<u64>,
}

impl Tracker {
    /// Records work that begins now: it ends when the ticket is dropped.
    pub fn begin(self: &Arc<Self>) -> Ticket {
        let mut state = self.state.lock();
        let id = state.next;
        state.next += 1;
        state.running.insert(id);
        Ticket { tracker: Arc::clone(self), id }
    }

    /// A mark of the work begun so far, for [`Tracker::ended_before`].
    pub fn mark(&self) -> u64 {
        self.state.lock().next
    }

    /// Whether no work is in progress.
    pub fn is_idle(&self) -> bool {
        self.state.lock().running.is_empty()
    }

    /// Forgets the work in progress: in a child process after `fork()`, where the threads that
    /// would end it do not exist (their tickets are never dropped there).
    pub fn reset(&self) {
        self.state.lock().running.clear();
        self.ended.notify_waiters();
    }

    /// Waits until the work begun before `mark` ([`Tracker::mark`]) has ended.
    pub async fn ended_before(&self, mark: u64) {
        loop {
            let notified = self.ended.notified();
            let mut notified = std::pin::pin!(notified);
            // Registered before the check: an end between the check and the wait still wakes it.
            notified.as_mut().enable();
            if self.state.lock().running.first().is_none_or(|first| *first >= mark) {
                return;
            }
            notified.await;
        }
    }
}

/// Work in progress of a [`Tracker`]: it ends when this is dropped.
#[derive(Debug)]
pub struct Ticket {
    tracker: Arc<Tracker>,
    id: u64,
}

impl Drop for Ticket {
    fn drop(&mut self) {
        self.tracker.state.lock().running.remove(&self.id);
        self.tracker.ended.notify_waiters();
    }
}

static DETACHED_WRITES: LazyLock<Arc<Tracker>> = LazyLock::new(Arc::default);

/// The writes of the process that finish on their own after their callers stopped waiting for
/// them (a cancelled call): until each ends, a read may not show what it does.
pub fn detached_writes() -> &'static Arc<Tracker> {
    &DETACHED_WRITES
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    #[tokio::test(start_paused = true)]
    async fn waits_for_the_work_begun_before_its_mark_only() {
        let tracker = Arc::new(Tracker::default());
        assert!(tracker.is_idle());
        tracker.ended_before(tracker.mark()).await; // nothing to wait for

        let earlier = tracker.begin();
        let mark = tracker.mark();
        let later = tracker.begin(); // begun after the mark: not waited for
        let waiting = tokio::spawn({
            let tracker = Arc::clone(&tracker);
            async move { tracker.ended_before(mark).await }
        });
        tokio::time::sleep(Duration::from_millis(10)).await;
        assert!(!waiting.is_finished());
        drop(earlier);
        tokio::time::timeout(Duration::from_secs(1), waiting).await.unwrap().unwrap();
        assert!(!tracker.is_idle());
        drop(later);
        assert!(tracker.is_idle());
    }

    #[tokio::test]
    async fn a_reset_forgets_the_work_in_progress() {
        let tracker = Arc::new(Tracker::default());
        let inherited = tracker.begin();
        tracker.reset();
        assert!(tracker.is_idle());
        tracker.ended_before(tracker.mark()).await;
        drop(inherited); // a ticket dropped after the reset changes nothing
        assert!(tracker.is_idle());
    }
}
