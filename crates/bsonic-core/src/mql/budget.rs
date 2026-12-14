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
//! A command also has a budget of what the engine holds at once ([`MAX_HELD_BYTES`]): the
//! documents a `$sort` holds until it has read them all, the groups of a `$group`, and the results
//! the command returns ([`Held`]). Many documents that each keep within the allowance would
//! otherwise add up past the memory there is. A document a stage builds may not take more than
//! [`MAX_DOCUMENT_BYTES`] either, so that stages that each keep up to the allowance cannot grow one
//! document stage after stage.
//!
//! The allowance and the budget are the calling thread's: the engine runs a command on one thread,
//! without awaiting, as [`super::deadline`] says.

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

/// The most bytes the engine holds at once for one command: results, the documents a `$sort`
/// holds, the groups of a `$group` (documents as they are stored count their BSON; documents a stage
/// built, as [`VALUE_BYTES`] a value and what its data holds). Ten times what a test that sorts
/// 100,000 documents of 1 KiB holds, and few enough that one command cannot take the memory of a
/// laptop or of a CI runner: servers stream results in batches and write what `$sort` and
/// `$group` hold past 100 MiB to disk, which the in-memory MongoDB has no use for.
pub const MAX_HELD_BYTES: usize = 1024 * 1024 * 1024;

/// The most bytes a document a stage builds may take, counted as [`MAX_BUILT_BYTES`] counts them:
/// a stored document of 16 MiB of small values (about 130 MiB so counted) and what a stage may keep
/// for it, with room. Servers take intermediate documents of any size and refuse results over
/// 16 MiB; past this, stages that each keep a large value would grow a document stage after stage.
/// A document is measured after each stage that kept more than [`CHECKED_GROWTH`] for it: those
/// that keep less add up to at most 64 MiB over the 1,000 stages a pipeline may have.
pub const MAX_DOCUMENT_BYTES: usize = 512 * 1024 * 1024;

/// What a stage may keep for a document without the document being measured again
/// ([`MAX_DOCUMENT_BYTES`]).
pub const CHECKED_GROWTH: usize = 64 * 1024;

/// What servers let a `$sort` or a `$group` hold without writing to disk
/// (`internalQueryMaxBlockingSortMemoryUsageBytes`, `internalDocumentSourceGroupMaxMemoryBytes`),
/// one `$push` or `$addToSet` hold (`internalQueryMaxPushBytes`, `internalQueryMaxAddToSetBytes`),
/// and a `$lookup` match for one document (`internalLookupStageIntermediateDocumentMaxSizeBytes`).
pub const SERVER_MEMORY_LIMIT: usize = 100 * 1024 * 1024;

thread_local! {
    /// What the document being built may still copy; `None` outside any.
    static REMAINING: Cell<Option<usize>> = const { Cell::new(None) };
    /// What the command being run holds; `None` outside any.
    static HELD: Cell<Option<usize>> = const { Cell::new(None) };
    /// What the allowances that ended were charged, for [`kept`].
    static KEPT: Cell<usize> = const { Cell::new(0) };
}

/// Runs `run` with an allowance of its own (a document a stage computes), then restores the one
/// it replaced, also when `run` panics.
pub fn document<T>(run: impl FnOnce() -> T) -> T {
    struct Restore(Option<usize>);
    impl Drop for Restore {
        fn drop(&mut self) {
            let remaining = REMAINING.replace(self.0).unwrap_or(MAX_BUILT_BYTES);
            KEPT.set(KEPT.get().saturating_add(MAX_BUILT_BYTES.saturating_sub(remaining)));
        }
    }
    let _restore = Restore(REMAINING.replace(Some(MAX_BUILT_BYTES)));
    run()
}

/// Runs `run` (a stage building one document), and returns with what it returns what the
/// allowances that ended within it were charged: about what the stage added to the document.
pub fn kept<T>(run: impl FnOnce() -> T) -> (T, usize) {
    let before = KEPT.replace(0);
    let result = run();
    let kept = KEPT.replace(before);
    KEPT.set(before.saturating_add(kept));
    (result, kept)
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

/// Runs `run` as a command with a budget of what it holds, or within the budget of the command
/// that runs it (a view's pipeline that a command reads, a pipeline that a command runs), then
/// ends the budget it started, also when `run` panics.
pub fn command<T>(run: impl FnOnce() -> T) -> T {
    struct End;
    impl Drop for End {
        fn drop(&mut self) {
            HELD.set(None);
        }
    }
    if HELD.get().is_some() {
        return run();
    }
    HELD.set(Some(0));
    let _end = End;
    run()
}

/// Bytes a command holds: charged to its budget as they are added, and given back when released
/// or dropped.
#[derive(Debug, Default)]
pub struct Held(usize);

impl Held {
    /// Holds `bytes` more, refused once the command would hold more than [`MAX_HELD_BYTES`]
    /// (nothing is held then); `what` names what holds them, for the refusal. Outside a command,
    /// nothing is refused.
    pub fn add(&mut self, bytes: usize, what: &str) -> Result<()> {
        if let Some(held) = HELD.get() {
            let total = held.saturating_add(bytes);
            if total > MAX_HELD_BYTES {
                return Err(too_much_held(what));
            }
            HELD.set(Some(total));
        }
        self.0 = self.0.saturating_add(bytes);
        Ok(())
    }

    /// Gives back `bytes` of what is held.
    pub fn release(&mut self, bytes: usize) {
        let bytes = bytes.min(self.0);
        self.0 -= bytes;
        if let Some(held) = HELD.get() {
            HELD.set(Some(held.saturating_sub(bytes)));
        }
    }

    /// The bytes held.
    pub fn bytes(&self) -> usize {
        self.0
    }
}

impl Drop for Held {
    fn drop(&mut self) {
        self.release(self.0);
    }
}

/// What the running command holds now, `None` outside a command.
#[cfg(test)]
pub(crate) fn held_now() -> Option<usize> {
    HELD.get()
}

/// The refusal of a command that would hold more than [`MAX_HELD_BYTES`] at once.
fn too_much_held(what: &str) -> Error {
    Error::not_implemented(format!(
        "commands that hold more than {MAX_HELD_BYTES} bytes of documents at once (here {what}; documents as they \
         are stored count their BSON, documents a stage built {VALUE_BYTES} bytes a value and what its data holds): \
         servers return results in batches and write large sorts and groups to disk. Match fewer documents, \
         $project only the fields you need before a $sort or a $group, or page through the results with a $limit"
    ))
}

/// The refusal of a document a stage built that takes more than [`MAX_DOCUMENT_BYTES`].
pub fn document_too_large(bytes: usize) -> Error {
    Error::not_implemented(format!(
        "documents of more than {MAX_DOCUMENT_BYTES} bytes between stages (a stage built one of {bytes} bytes, \
         {VALUE_BYTES} bytes a value and what its data holds: stages that each add a large value to a document add \
         up; servers take intermediate documents of any size but return none over 16 MiB). Keep fewer copies of \
         large values, or $unset those the stages after no longer need"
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

    #[test]
    fn what_a_stage_kept_is_what_the_allowances_ending_within_it_were_charged() {
        let ((), kept) = kept(|| {
            document(|| assert!(charge(10).is_ok()));
            evaluation(|| assert!(charge(5).is_ok()));
            let ((), inner) = kept(|| document(|| assert!(charge(7).is_ok())));
            assert_eq!(inner, 7);
        });
        assert_eq!(kept, 22);
        assert_eq!(super::kept(|| ()).1, 0);
    }

    #[test]
    fn a_command_holds_within_its_budget_and_gives_back_what_it_releases() {
        let mut outside = Held::default();
        assert!(outside.add(usize::MAX, "x").is_ok()); // no budget outside a command
        drop(outside);
        command(|| {
            let mut sort = Held::default();
            assert!(sort.add(MAX_HELD_BYTES - 10, "a sort").is_ok());
            command(|| {
                // A pipeline the command runs shares its budget.
                let mut results = Held::default();
                let refused = results.add(11, "the results");
                assert!(matches!(&refused, Err(Error::NotImplemented { feature }) if feature.contains("the results")));
                assert!(results.add(10, "the results").is_ok());
            });
            // Dropped, the results gave back what they held.
            assert!(Held::default().add(10, "x").is_ok());
            sort.release(MAX_HELD_BYTES);
            assert_eq!(sort.bytes(), 0);
            assert!(Held::default().add(MAX_HELD_BYTES, "x").is_ok());
        });
        assert_eq!(HELD.get(), None);
    }
}
