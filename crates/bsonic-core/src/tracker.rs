//! Work that goes on after its caller stopped waiting for it, and waiting for it to end.
//!
//! A write whose call is cancelled after it was sent finishes on a task of its own (see
//! [`crate::client`]): its caller is gone, but what it does still lands on the server. Whoever
//! decides from a read whether that write was applied (bsonic settles an instance's write whose
//! outcome is unknown that way) must read only once it ended, or the read can come before the
//! write and find it not applied. [`detached_writes`] tracks those writes in the process, and
//! [`Tracker::ended_before`] waits for the ones begun before a [`Tracker::mark`].
//!
//! A child process forked with `fork()` never ends its parent's work (the threads doing it are
//! not there): it gets trackers of its own ([`reset_after_fork`]) and never touches the parent's,
//! whose locks the parent's threads may have held at that moment ([`crate::fork`]).

use std::collections::BTreeSet;

use parking_lot::Mutex;
use tokio::sync::Notify;

use crate::fork::PerProcess;

/// Work in progress that nobody awaits any more, so that a later caller can wait for what began
/// before it (and only for that: work begun meanwhile never makes it wait longer).
#[derive(Debug)]
pub struct Tracker {
    state: Mutex<State>,
    ended: Notify,
}

#[derive(Debug)]
struct State {
    next: u64,
    running: BTreeSet<u64>,
}

impl Default for Tracker {
    fn default() -> Self {
        Self::new()
    }
}

impl Tracker {
    /// A tracker of no work.
    pub const fn new() -> Self {
        Self { state: Mutex::new(State { next: 0, running: BTreeSet::new() }), ended: Notify::const_new() }
    }

    /// Records work that begins now: it ends when the ticket is dropped.
    pub fn begin(&'static self) -> Ticket {
        let mut state = self.state.lock();
        let id = state.next;
        state.next += 1;
        state.running.insert(id);
        Ticket { tracker: self, id }
    }

    /// A mark of the work begun so far, for [`Tracker::ended_before`].
    pub fn mark(&self) -> u64 {
        self.state.lock().next
    }

    /// Whether no work is in progress.
    pub fn is_idle(&self) -> bool {
        self.state.lock().running.is_empty()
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
    tracker: &'static Tracker,
    id: u64,
}

impl Drop for Ticket {
    fn drop(&mut self) {
        self.tracker.state.lock().running.remove(&self.id);
        self.tracker.ended.notify_waiters();
    }
}

/// Constant, not lazy: a `LazyLock` that a runtime thread was initializing at `fork()` (as the
/// first detached write began) would never finish initializing in the child.
static DETACHED_WRITES: PerProcess<Tracker> = PerProcess::new(Tracker::new());

/// The writes of the process that finish on their own after their callers stopped waiting for
/// them (a cancelled call): until each ends, a read may not show what it does.
pub fn detached_writes() -> &'static Tracker {
    DETACHED_WRITES.get()
}

/// Gives a child process forked with `fork()` a tracker of detached writes of its own: the
/// parent's writes never end in the child (the threads finishing them are not there), and the
/// parent's tracker may be locked by one of them forever. Call it in the child, before it starts
/// threads.
pub fn reset_after_fork() {
    DETACHED_WRITES.after_fork();
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    fn tracker() -> &'static Tracker {
        Box::leak(Box::default())
    }

    #[tokio::test(start_paused = true)]
    async fn waits_for_the_work_begun_before_its_mark_only() {
        let tracker = tracker();
        assert!(tracker.is_idle());
        tracker.ended_before(tracker.mark()).await; // nothing to wait for

        let earlier = tracker.begin();
        let mark = tracker.mark();
        let later = tracker.begin(); // begun after the mark: not waited for
        let waiting = tokio::spawn(tracker.ended_before(mark));
        tokio::time::sleep(Duration::from_millis(10)).await;
        assert!(!waiting.is_finished());
        drop(earlier);
        tokio::time::timeout(Duration::from_secs(1), waiting).await.unwrap().unwrap();
        assert!(!tracker.is_idle());
        drop(later);
        assert!(tracker.is_idle());
    }

    #[tokio::test]
    #[expect(clippy::await_holding_lock, reason = "the lock of a thread of the parent, held at fork()")]
    async fn a_forked_child_has_a_tracker_of_its_own() {
        static TRACKER: PerProcess<Tracker> = PerProcess::new(Tracker::new());
        let inherited = TRACKER.get().begin();
        // A thread of the parent was ending work at fork(): its lock stays held in the child.
        let _held = TRACKER.get().state.lock();
        TRACKER.after_fork();
        let tracker = TRACKER.get();
        assert!(tracker.is_idle());
        tracker.ended_before(tracker.mark()).await;
        let own = tracker.begin();
        assert!(!tracker.is_idle());
        drop(own);
        assert!(tracker.is_idle());
        std::mem::forget(inherited); // never ends in the child
    }
}
