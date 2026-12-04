//! The optimizer of pipelines (`Pipeline::optimizePipeline`): it moves, merges and removes stages
//! as the server does, which shows in the results where the order of equal sort keys depends on a
//! `$limit` the `$sort` took in, and in errors, when a `$match` moved ahead of a stage keeps it
//! from reading documents it would have failed on.
//!
//! The rules are the server's `doOptimizeAt` of each stage, run from the first stage on
//! (`optimizeContainer`), then each stage's own optimization (`optimizeEachStage`), which folds
//! constant expressions. The server's `$group` also moves a `$match` on the renamed fields of a
//! projection that follows it (`pushDotRenamedMatch`); the engine does not, which shows only in
//! errors of expressions of that projection on documents the `$match` would have dropped.

use bson::{Bson, Document, doc};

use super::group;
use super::split;
use super::stage::{Match, Stage};
use crate::mql::Options;
use crate::mql::dependencies::{Modified, is_path_prefix_of};
use crate::mql::error::Result;
use crate::mql::projection::context;

/// Optimizes the stages as the server does.
pub(super) fn optimize(stages: &mut Vec<Stage>, options: &Options) -> Result<()> {
    optimize_container(stages, options)?;
    optimize_each(stages)
}

/// `Pipeline::optimizeContainer`.
fn optimize_container(stages: &mut Vec<Stage>, options: &Options) -> Result<()> {
    let mut at = 0;
    while at < stages.len() {
        at = optimize_at(stages, at, options).map_err(|error| context(error, "Failed to optimize pipeline"))?;
    }
    Ok(())
}

/// `Pipeline::optimizeEachStage`: each stage on its own, and the stages that do nothing removed.
fn optimize_each(stages: &mut Vec<Stage>) -> Result<()> {
    let mut kept = Vec::with_capacity(stages.len());
    for mut stage in stages.drain(..) {
        let keep = match &mut stage {
            Stage::Match(stage) => {
                stage.filter.optimize().map_err(|error| context(error, "Failed to optimize pipeline"))?;
                !stage.is_empty()
            }
            Stage::Skip(skip) => *skip != 0,
            Stage::Project(projection) | Stage::AddFields(projection) => {
                projection.optimize().map_err(|error| context(error, "Failed to optimize pipeline"))?;
                true
            }
            Stage::ReplaceRoot(replace) => {
                replace.expression.optimize().map_err(|error| context(error, "Failed to optimize pipeline"))?;
                true
            }
            Stage::Group(group) => {
                group.optimize().map_err(|error| context(error, "Failed to optimize pipeline"))?;
                true
            }
            Stage::Sort(_) | Stage::Limit(_) | Stage::Unwind(_) | Stage::Lookup(_) => true,
        };
        if keep {
            kept.push(stage);
        }
    }
    *stages = kept;
    Ok(())
}

/// Where to go on after changing the stages before `at`: the stage before, if there is one.
fn back(at: usize) -> usize {
    at.saturating_sub(1)
}

/// `DocumentSource::optimizeAt`: a `$match` after the stage moves ahead of it as far as it can,
/// or the stage's own rule applies. Returns the position to go on from.
fn optimize_at(stages: &mut Vec<Stage>, at: usize, options: &Options) -> Result<usize> {
    if at + 1 < stages.len() && push_match_before(stages, at, options)? {
        // The moved `$match` is at `at`, the stage after it: go on from the stage before it.
        return Ok(back(at));
    }
    do_optimize_at(stages, at, options)
}

/// `DocumentSource::pushMatchBefore`.
fn push_match_before(stages: &mut Vec<Stage>, at: usize, options: &Options) -> Result<bool> {
    if !stages[at].can_swap_with_match() {
        return Ok(false);
    }
    let Stage::Match(next) = &stages[at + 1] else { return Ok(false) };
    if let Stage::Group(group) = &stages[at]
        && group.id_fields() == 1
        && group::tests_id_existence(&next.spec)
    {
        return Ok(false);
    }
    let (moved, stays) = split::split(&next.spec, &stages[at].changes());
    let Some(moved) = moved else { return Ok(false) };
    let moved = Match::new(moved, options)?;
    let stays = stays.map(|stays| Match::new(stays, options)).transpose()?;
    stages.remove(at + 1);
    stages.insert(at, Stage::Match(moved));
    if let Some(stays) = stays {
        stages.insert(at + 2, Stage::Match(stays));
    }
    Ok(true)
}

/// The filter of two `$match` stages joined (`DocumentSourceMatch::joinMatchWith`): one `$and` of
/// the predicates of both, each top-level field a clause of its own and the clauses of an `$and`
/// taken in, so that a run of stages joins into one level however long it is. An empty filter
/// is a clause `{}`.
fn join_matches(first: &Document, second: &Document) -> Document {
    let mut clauses = Vec::new();
    for spec in [first, second] {
        if spec.is_empty() {
            clauses.push(Bson::Document(Document::new()));
        }
        for (name, value) in spec {
            match (name.as_str(), value) {
                ("$and", Bson::Array(children)) => clauses.extend(children.iter().cloned()),
                _ => {
                    let mut clause = Document::new();
                    clause.insert(name.clone(), value.clone());
                    clauses.push(Bson::Document(clause));
                }
            }
        }
    }
    doc! {"$and": clauses}
}

/// Each stage's `doOptimizeAt`.
fn do_optimize_at(stages: &mut Vec<Stage>, at: usize, options: &Options) -> Result<usize> {
    let next = at + 1;
    match &stages[at] {
        Stage::Match(_) => {
            if next < stages.len()
                && let Stage::Match(_) = &stages[next]
            {
                let Stage::Match(second) = stages.remove(next) else { unreachable!() };
                let Stage::Match(first) = &stages[at] else { unreachable!() };
                let joined = join_matches(&first.spec, &second.spec);
                stages[at] = Stage::Match(Match::new(joined, options)?);
                return Ok(back(at));
            }
            Ok(next)
        }
        Stage::Sort(_) => Ok(optimize_sort(stages, at)),
        Stage::Skip(skip) => {
            if next < stages.len()
                && let Stage::Skip(other) = stages[next]
                && skip.checked_add(other).is_some_and(|sum| sum <= i64::MAX as u64)
            {
                stages[at] = Stage::Skip(skip + other);
                stages.remove(next);
                return Ok(at);
            }
            Ok(next)
        }
        Stage::Limit(limit) => {
            if next < stages.len()
                && let Stage::Limit(other) = stages[next]
            {
                stages[at] = Stage::Limit((*limit).min(other));
                stages.remove(next);
                return Ok(back(at));
            }
            Ok(next)
        }
        Stage::Project(_) | Stage::AddFields(_) | Stage::ReplaceRoot(_) => {
            // A `$skip` moves ahead of a transformation.
            if next < stages.len() && matches!(stages[next], Stage::Skip(_)) {
                stages.swap(at, next);
                return Ok(back(at));
            }
            Ok(next)
        }
        Stage::Unwind(_) => Ok(optimize_unwind(stages, at)),
        Stage::Group(_) => Ok(next),
        Stage::Lookup(_) => Ok(optimize_lookup(stages, at)),
    }
}

/// `DocumentSourceSort::doOptimizeAt`: the sort takes in the `$limit`s after it (counting the
/// `$skip`s on the way), and a sort right after it replaces it.
fn optimize_sort(stages: &mut Vec<Stage>, at: usize) -> usize {
    if let Some(limit) = extract_limit_for_pushdown(stages, at + 1)
        && let Stage::Sort(sort) = &mut stages[at]
    {
        sort.set_limit(limit);
    }
    let next = at + 1;
    if next >= stages.len() {
        return stages.len();
    }
    let Stage::Sort(sort) = &stages[at] else { return next };
    let limit = sort.limit;
    let same_pattern = match &stages[next] {
        Stage::Sort(other) => Some(sort.spec.pattern().eq(other.spec.pattern())),
        _ => None,
    };
    match (limit, same_pattern) {
        // An unstable sort without a limit is undone by the next one.
        (None, Some(_)) => {
            stages.remove(at);
            at
        }
        (Some(limit), Some(true)) => {
            if let Stage::Sort(other) = &mut stages[next] {
                other.set_limit(limit);
            }
            stages.remove(at);
            at
        }
        _ => next,
    }
}

/// `extractLimitForPushdown`: removes the `$limit`s that could move up to `from` (past `$skip`s,
/// whose counts they add, and stages that pass one document for each they take) and returns the
/// smallest.
pub(super) fn extract_limit_for_pushdown(stages: &mut Vec<Stage>, from: usize) -> Option<u64> {
    const MAX: u64 = i64::MAX as u64;
    let mut skipped: u64 = 0;
    let mut smallest: Option<u64> = None;
    let mut at = from;
    while at < stages.len() {
        match &stages[at] {
            Stage::Skip(skip) if skipped.checked_add(*skip).is_some_and(|sum| sum <= MAX) => {
                skipped += skip;
                at += 1;
            }
            Stage::Limit(limit) if limit.checked_add(skipped).is_some_and(|sum| sum <= MAX) => {
                let limit = limit + skipped;
                smallest = Some(smallest.map_or(limit, |smallest| smallest.min(limit)));
                stages.remove(at);
            }
            stage if !stage.can_swap_with_skip_or_limit() => break,
            _ => at += 1,
        }
    }
    smallest
}

/// `extractSkipForPushdown`: removes the `$skip`s that could move up to `from` and returns their
/// sum.
pub(super) fn extract_skip_for_pushdown(stages: &mut Vec<Stage>, from: usize) -> Option<u64> {
    const MAX: u64 = i64::MAX as u64;
    let mut skipped: Option<u64> = None;
    let mut at = from;
    while at < stages.len() {
        match &stages[at] {
            Stage::Skip(skip) => match skipped.unwrap_or(0).checked_add(*skip).filter(|sum| *sum <= MAX) {
                Some(sum) => {
                    skipped = Some(sum);
                    stages.remove(at);
                }
                None => at += 1,
            },
            stage if !stage.can_swap_with_skip_or_limit() => break,
            _ => at += 1,
        }
    }
    skipped
}

/// `DocumentSourceUnwind::doOptimizeAt`: a `$sort` that does not read the unwound path moves
/// ahead (a top-k sort leaving its `$limit` after the `$unwind`), and a `$limit` after an
/// `$unwind` that keeps documents without values is copied ahead of it.
fn optimize_unwind(stages: &mut Vec<Stage>, at: usize) -> usize {
    let next = at + 1;
    if next >= stages.len() {
        return stages.len();
    }
    let Stage::Unwind(unwind) = &stages[at] else { return next };
    if let Stage::Sort(sort) = &stages[next] {
        let changed = unwind.changes();
        let can_push = (sort.limit.is_none() || unwind.preserve)
            && !sort.spec.pattern().any(|(path, _)| changes_path(&changed.modified, path));
        if can_push {
            if let Some(limit) = sort.limit {
                stages.insert(next + 1, Stage::Limit(limit));
            }
            stages.swap(at, next);
            return back(at);
        }
    }
    if let Stage::Limit(limit) = stages[next]
        && unwind.preserve
        && unwind.smallest_limit_pushed.is_none_or(|smallest| limit < smallest)
    {
        if let Stage::Unwind(unwind) = &mut stages[at] {
            unwind.smallest_limit_pushed = Some(limit);
        }
        stages.insert(at, Stage::Limit(limit));
        return back(at);
    }
    next
}

/// Whether a stage that changes `modified` may change `path` (`GetModPathsReturn::canModify`).
fn changes_path(modified: &Modified, path: &str) -> bool {
    match modified {
        Modified::All => true,
        Modified::Paths(paths) => paths.iter().any(|changed| crate::mql::dependencies::overlap(changed, path)),
        Modified::AllExcept(kept) => !kept.iter().any(|kept| kept == path || is_path_prefix_of(kept, path)),
    }
}

/// `DocumentSourceLookUp::doOptimizeAt`: a `$sort` that does not read the results moves ahead
/// (`tryReorderingWithSort`), and an `$unwind` of the results moves into the stage.
fn optimize_lookup(stages: &mut Vec<Stage>, at: usize) -> usize {
    let next = at + 1;
    if next >= stages.len() {
        return stages.len();
    }
    let Stage::Lookup(lookup) = &stages[at] else { return next };
    if lookup.unwind.is_none()
        && let Stage::Sort(sort) = &stages[next]
    {
        let changed = lookup.changes();
        let Modified::Paths(paths) = &changed.modified else { return next };
        let reorder = sort.spec.pattern().all(|(path, _)| {
            let first = path.split('.').next().unwrap_or(path);
            !paths.iter().any(|changed| {
                first == changed || is_path_prefix_of(first, changed) || is_path_prefix_of(changed, first)
            })
        });
        if reorder {
            stages.swap(at, next);
            return back(at);
        }
    }
    if let Stage::Unwind(unwind) = &stages[next]
        && lookup.unwind.is_none()
        && unwind.path == lookup.as_path
    {
        let Stage::Unwind(unwind) = stages.remove(next) else { unreachable!() };
        if let Stage::Lookup(lookup) = &mut stages[at] {
            lookup.unwind = Some(unwind);
        }
        return at;
    }
    next
}
