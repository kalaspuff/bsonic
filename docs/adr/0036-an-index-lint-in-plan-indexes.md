# 0036: An index lint in `plan_indexes()` and `ensure_indexes()`

Status: Accepted

## Context

A backend that moved to bsonic declared one model with 19 indexes: 7 started with `_id` (useless,
since `_id` is unique and indexed), and several duplicated a prefix of another. Every index costs
every write and memory, and MongoDB creates them all without a word.

## Decision

* `plan_indexes()` and `ensure_indexes()` lint the declared indexes of each collection and report
  what they find as `IndexLint` entries in `report.warnings`, and as `bsonic.IndexWarning`
  (a `UserWarning`) warnings raised at the caller, before anything is created. They are warnings,
  not refusals: the indexes are created, so that adopting the lint never breaks a deployment, and
  a test run that wants them fatal says `filterwarnings = error::bsonic.IndexWarning`.
* Two findings: `id_prefix` (a non-hashed index starting with the id's stored key `_id`, whatever
  the id field is called, [ADR 0030](0030-the-id-under-any-name.md); a hashed key and the indexes
  that start with the collection's shard key, added by bsonic or declared, are exempt), and `redundant` (another index of the collection starts
  with its keys, with equal partial filters and collations). A single key is read in either
  direction; compound indexes must match directions. An index is never redundant if it is unique
  (it enforces something the longer one does not, though a unique longer index makes a shorter
  plain one redundant), has a TTL, or is hidden (hiding is how an index is tried out for
  removal); an index beside a hidden longer one is not redundant either, since the planner
  ignores that one.
* Silencing: `Index(..., allow="redundant")` or `allow="id_prefix"` (or a list) for one index, and
  Python's `warnings` filters for all. Indexes declared by field options have no `Index` to carry
  `allow=`: they are silenced by the filter, or declared as an `Index`. The option is not part of
  the index's definition, so it never takes part in the comparison with an existing index.
* The lint reads the declared indexes only, not those a collection has beyond them
  (`report.undeclared`), which `ensure_indexes()` leaves alone.

## Consequences

* The report grows a field and `bsonic` two names (`IndexLint`, `IndexWarning`); no existing call
  changes behavior except that it may warn.
* The pytest plugin ensures indexes for each test, so a test run shows each warning (once per
  location under Python's default filters).
