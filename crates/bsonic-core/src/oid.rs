//! ObjectId generation.
//!
//! An ObjectId is 12 bytes: the creation time in seconds (4 bytes, big-endian), a value random per
//! process (5 bytes) and a counter that starts at a random value (3 bytes, big-endian).
//!
//! bsonic generates its own rather than the `bson` crate's: a process started by `fork()` inherits
//! the parent's random value and counter, so parent and child would generate the same ObjectIds.
//! [`reset_after_fork`] draws new ones (the Python package calls it in every child process).

use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

/// No process value yet (outside the 40-bit range of a real one).
const UNSET: u64 = u64::MAX;

static PROCESS_UNIQUE: AtomicU64 = AtomicU64::new(UNSET);
static COUNTER: AtomicU32 = AtomicU32::new(0);

/// A new ObjectId, as its 12 bytes.
pub fn generate() -> [u8; 12] {
    let unique = process_unique();
    next(&COUNTER, unique)
}

/// The next ObjectId of a process value and a counter.
fn next(counter: &AtomicU32, unique: u64) -> [u8; 12] {
    let seconds = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |since| since.as_secs());
    // The timestamp is 32 bits and wraps in 2106, as everywhere else. The counter's last 24 bits
    // count: it wraps at 2^32, a multiple of 2^24.
    from_parts(seconds as u32, unique, counter.fetch_add(1, Ordering::Relaxed))
}

/// The bytes of an ObjectId with the given creation time and nothing else (`ObjectId.from_datetime`),
/// for range queries on `_id` by creation time.
pub fn from_timestamp(seconds: u32) -> [u8; 12] {
    from_parts(seconds, 0, 0)
}

fn from_parts(seconds: u32, unique: u64, counter: u32) -> [u8; 12] {
    let mut bytes = [0u8; 12];
    bytes[..4].copy_from_slice(&seconds.to_be_bytes());
    bytes[4..9].copy_from_slice(&unique.to_be_bytes()[3..]);
    bytes[9..].copy_from_slice(&counter.to_be_bytes()[1..]);
    bytes
}

fn process_unique() -> u64 {
    match PROCESS_UNIQUE.load(Ordering::Relaxed) {
        UNSET => initialize(),
        unique => unique,
    }
}

#[cold]
fn initialize() -> u64 {
    let random = random_u64();
    let unique = random & 0xFF_FFFF_FFFF;
    match PROCESS_UNIQUE.compare_exchange(UNSET, unique, Ordering::Relaxed, Ordering::Relaxed) {
        Ok(_) => {
            COUNTER.store((random >> 40) as u32, Ordering::Relaxed);
            unique
        }
        // Another thread initialized it first.
        Err(current) => current,
    }
}

fn random_u64() -> u64 {
    let mut bytes = [0u8; 8];
    if getrandom::fill(&mut bytes).is_err() {
        // No randomness from the operating system (it does not happen on supported platforms):
        // the time and process id still make the value unlikely to repeat.
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |since| since.as_nanos());
        return (nanos as u64) ^ (u64::from(std::process::id()) << 32);
    }
    u64::from_ne_bytes(bytes)
}

/// Draws a new process value and counter: call it in a child process after `fork()`.
pub fn reset_after_fork() {
    PROCESS_UNIQUE.store(UNSET, Ordering::Relaxed);
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The tests share the process value: one at a time.
    static SERIAL: parking_lot::Mutex<()> = parking_lot::Mutex::new(());

    #[test]
    fn ids_are_unique_and_ordered_by_time() {
        let _serial = SERIAL.lock();
        let first = generate();
        let second = generate();
        assert_ne!(first, second);
        assert_eq!(first[4..9], second[4..9], "same process value");
        let counter = |id: [u8; 12]| u32::from_be_bytes([0, id[9], id[10], id[11]]);
        // The next value of the counter, or a few later: other tests of this binary generate ids too.
        let step = counter(second).wrapping_sub(counter(first)) & 0xFF_FFFF;
        assert!((1..64).contains(&step), "{step}");
        let seconds = u32::from_be_bytes(first[..4].try_into().unwrap());
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs() as u32;
        assert!(now - seconds <= 1);
    }

    #[test]
    fn the_counter_wraps_at_24_bits() {
        // A counter of its own: other tests of this binary generate ids with the process's.
        for top in [0xFF_FFFE, u32::MAX - 1] {
            let counter = AtomicU32::new(top);
            let ids = [next(&counter, 7), next(&counter, 7), next(&counter, 7)];
            assert_eq!(ids.map(|id| [id[9], id[10], id[11]]), [[0xFF, 0xFF, 0xFE], [0xFF; 3], [0; 3]]);
            assert!(ids.iter().all(|id| id[4..9] == [0, 0, 0, 0, 7]), "the process value");
        }
    }

    #[test]
    fn reset_draws_a_new_process_value() {
        let _serial = SERIAL.lock();
        let before = generate();
        reset_after_fork();
        let after = generate();
        assert_ne!(before[4..9], after[4..9]);
    }

    #[test]
    fn timestamps_only() {
        assert_eq!(from_timestamp(0x0102_0304), [1, 2, 3, 4, 0, 0, 0, 0, 0, 0, 0, 0]);
    }
}
