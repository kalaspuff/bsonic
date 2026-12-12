//! The time limit of what the engine runs: a command's `maxTimeMS`, or the client's timeout, which
//! the engine's loops check (after each match of a regular expression, and before each document a
//! filter reads), so that a slow command stops at its limit as a server's does, rather than
//! running to its end under the lock of the data.
//!
//! The limit is the calling thread's: the engine runs a command on one thread, without awaiting,
//! and [`within`] sets the limit for what it runs there.

use std::cell::Cell;
use std::time::Instant;

use super::error::{Error, Result};

/// `MaxTimeMSExpired`.
pub const MAX_TIME_MS_EXPIRED: i32 = 50;

thread_local! {
    static DEADLINE: Cell<Option<Instant>> = const { Cell::new(None) };
}

/// Runs `run` with the time limit `deadline` (none: no limit), then restores the limit it
/// replaced, also when `run` panics.
pub fn within<T>(deadline: Option<Instant>, run: impl FnOnce() -> T) -> T {
    struct Restore(Option<Instant>);
    impl Drop for Restore {
        fn drop(&mut self) {
            DEADLINE.set(self.0);
        }
    }
    let _restore = Restore(DEADLINE.replace(deadline));
    run()
}

/// Refuses to go on past the time limit, with a server's `MaxTimeMSExpired` (50).
#[inline]
pub fn check() -> Result<()> {
    match DEADLINE.get() {
        Some(deadline) if Instant::now() >= deadline => Err(expired()),
        _ => Ok(()),
    }
}

/// A server's error of a command that ran past its `maxTimeMS`.
pub fn expired() -> Error {
    Error::server(MAX_TIME_MS_EXPIRED, "operation exceeded time limit")
}

/// Whether `error` is the refusal of [`check`].
pub fn is_expired(error: &Error) -> bool {
    error.code() == Some(MAX_TIME_MS_EXPIRED)
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;

    #[test]
    fn the_limit_applies_within_and_is_restored_after() {
        assert!(check().is_ok());
        let past = Instant::now().checked_sub(Duration::from_millis(1));
        within(past, || {
            assert!(check().is_err_and(|error| is_expired(&error)));
            within(None, || assert!(check().is_ok()));
            assert!(check().is_err());
        });
        assert!(check().is_ok());
        let later = Instant::now() + Duration::from_secs(60);
        within(Some(later), || assert!(check().is_ok()));
    }
}
