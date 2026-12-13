//! The bytes of values that the engine copies to build one document, so that a pipeline that
//! multiplies a value (an array literal, `$map`, a `$let` variable read several times, the same
//! field computed under many names, stage after stage) is refused before it takes the process's
//! memory, where it would abort on a failed allocation.
//!
//! Servers stream what stages make and take intermediate documents of any size; the in-memory
//! MongoDB copies every value an expression keeps, and holds what a pipeline makes. Each value
//! that an evaluation keeps in what it builds (an element or a field of an array or object
//! literal, an element of `$map`'s result, what an expression gives a stage: a field of a
//! `$project` or `$set`, a new root, an accumulator's argument) is charged, as
//! `expression::footprint` counts what the engine holds of it, against an allowance of
//! [`MAX_BUILT_BYTES`] for each document a stage computes (every field of a `$project` or a `$set`
//! together, and every element of an array they compute in), or for each evaluation of an
//! expression outside such a stage. What an evaluation only reads (an array `$filter` or `$size`
//! walks, the operands of a comparison) is not charged. Past the allowance, the command is refused
//! as what the engine does not implement.
//!
//! The allowance is the calling thread's: the engine runs a command on one thread, without
//! awaiting, as [`super::deadline`] says.

use std::cell::Cell;

use super::error::{Error, Result};

/// The most bytes of values the engine keeps to build one document, or for one evaluation outside
/// a stage that builds documents, counted as the engine holds them (a value counts
/// [`VALUE_BYTES`], and what its strings, binary data and other data hold): a few copies of the
/// largest array a stored document may hold (16 MiB of small values take about 90 MiB so
/// counted).
pub const MAX_BUILT_BYTES: usize = 256 * 1024 * 1024;

/// What the engine holds of a value besides its data: a `Bson` and its place in a document or an
/// array take about this much (a server counts 16 bytes).
pub const VALUE_BYTES: usize = 64;

thread_local! {
    /// What the document being built may still copy; `None` outside any.
    static REMAINING: Cell<Option<usize>> = const { Cell::new(None) };
}

/// Runs `run` with an allowance of its own (a document a stage computes), then restores the one
/// it replaced, also when `run` panics.
pub fn document<T>(run: impl FnOnce() -> T) -> T {
    struct Restore(Option<usize>);
    impl Drop for Restore {
        fn drop(&mut self) {
            REMAINING.set(self.0);
        }
    }
    let _restore = Restore(REMAINING.replace(Some(MAX_BUILT_BYTES)));
    run()
}

/// Runs `run` within the allowance of the document being built, or with one of its own when
/// there is none (an evaluation outside a stage that builds documents).
pub fn evaluation<T>(run: impl FnOnce() -> T) -> T {
    if REMAINING.get().is_some() { run() } else { document(run) }
}

/// Charges `bytes` to the allowance, refused once the document has copied more than
/// [`MAX_BUILT_BYTES`].
#[inline]
pub fn charge(bytes: usize) -> Result<()> {
    match REMAINING.get() {
        Some(remaining) if bytes > remaining => Err(exceeded()),
        Some(remaining) => {
            REMAINING.set(Some(remaining - bytes));
            Ok(())
        }
        None => Ok(()),
    }
}

/// The refusal of a document whose values take more than [`MAX_BUILT_BYTES`].
pub fn exceeded() -> Error {
    Error::not_implemented(format!(
        "expressions that keep more than {MAX_BUILT_BYTES} bytes of values to build one document ({VALUE_BYTES} \
         bytes a value and what its data holds: array and object literals, $map, $let variables and fields that \
         repeat a value add up; servers stream what stages make and take intermediate documents of any size)"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_allowance_is_charged_within_and_restored_after() {
        assert!(charge(usize::MAX).is_ok()); // none outside a document
        document(|| {
            assert!(charge(MAX_BUILT_BYTES - 1).is_ok());
            evaluation(|| assert!(charge(1).is_ok())); // the document's allowance
            assert!(matches!(charge(1), Err(Error::NotImplemented { .. })));
            document(|| assert!(charge(MAX_BUILT_BYTES).is_ok())); // a document of its own
            assert!(charge(1).is_err());
        });
        evaluation(|| assert!(charge(MAX_BUILT_BYTES).is_ok() && charge(1).is_err()));
        assert!(charge(usize::MAX).is_ok());
    }
}
