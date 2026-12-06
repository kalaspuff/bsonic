//! State that a process forked with `fork()` never shares with its parent: a value of its own.
//!
//! A child process starts with a copy of its parent's memory, but with only the thread that called
//! `fork()`. Whatever the parent's other threads were doing at that moment stays half done in the
//! child for good: a lock one of them held stays locked (a `parking_lot` or `std` mutex, the waiter
//! list inside Tokio's `Notify`), and a `LazyLock` one of them was initializing never finishes. A
//! child that locks, waits for or initializes such state waits forever, as it starts (a worker of a
//! pre-fork server that never answers). The runtime's threads take these locks at any moment (as a
//! cancelled write ends, for instance), so nothing a child does after `fork()` may touch what they
//! use: [`PerProcess`] leaves the parent's value as it is, never locked, read or dropped in the
//! child, and gives the child a new one.

use std::sync::OnceLock;

/// A value each process has its own of: a child process forked with `fork()` gets a new one
/// ([`PerProcess::after_fork`]) and never touches its parent's.
///
/// The values of a process and of the processes it descends from form a chain, the current
/// process's last: a process only ever adds to the chain after `fork()`, in the child, while its
/// only thread is the one that forked. So the link a child adds was never initialized in its parent
/// (no thread there can have left it half done), and the chain's links are read without locks
/// ([`OnceLock::get`] never waits).
///
/// # Examples
///
/// ```
/// use bsonic_core::fork::PerProcess;
/// use std::sync::atomic::{AtomicU32, Ordering};
///
/// static COUNT: PerProcess<AtomicU32> = PerProcess::new(AtomicU32::new(0));
///
/// COUNT.get().fetch_add(1, Ordering::Relaxed);
/// COUNT.after_fork(); // in a child process, from an `os.register_at_fork` hook
/// assert_eq!(COUNT.get().load(Ordering::Relaxed), 0);
/// ```
#[derive(Debug)]
pub struct PerProcess<T> {
    value: T,
    /// The value of a child process (set in the child only).
    child: OnceLock<Box<PerProcess<T>>>,
}

impl<T: Default> PerProcess<T> {
    /// `value` for the process that starts with it; forked children start from `T::default()`.
    pub const fn new(value: T) -> Self {
        Self { value, child: OnceLock::new() }
    }

    /// The value of the current process.
    pub fn get(&self) -> &T {
        &self.current().value
    }

    /// Gives the current process a new value, leaving its parent's untouched: call it in a child
    /// process right after `fork()`, before it starts threads (an `os.register_at_fork`
    /// `after_in_child` hook). Never call it in a process that kept the threads using the value.
    pub fn after_fork(&self) {
        let _ = self.current().child.set(Box::new(Self::new(T::default())));
    }

    fn current(&self) -> &Self {
        let mut current = self;
        while let Some(child) = current.child.get() {
            current = child;
        }
        current
    }
}

#[cfg(test)]
mod tests {
    use parking_lot::Mutex;

    use super::*;

    #[test]
    fn a_child_never_touches_its_parents_value() {
        let value = PerProcess::new(Mutex::new(vec![1]));
        value.get().lock().push(2);
        // A thread of the parent holds the lock at fork() and never releases it in the child.
        let held = value.get().lock();
        value.after_fork();
        assert_eq!(*value.get().lock(), Vec::<i32>::new(), "a new value, not the parent's");
        value.get().lock().push(3);
        value.after_fork(); // a grandchild
        assert!(value.get().lock().is_empty());
        assert_eq!(*held, [1, 2], "the parent's value is left as it was");
    }
}
