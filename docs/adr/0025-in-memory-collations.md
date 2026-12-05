# 0025: The in-memory MongoDB keeps refusing collations other than the simple one

Status: Accepted

## Context

[ADR 0019](0019-in-memory-mongodb.md) left collations other than the simple one for later: the
in-memory MongoDB refuses them by name in queries, updates and pipelines
([issue #44](https://github.com/kalaspuff/bsonic/issues/44) asked again for pipelines: `$match`,
`$sort`, `$group` and `$lookup`). The query engine already passes a collator to every comparison,
so the open question is what that collator would compare with.

MongoDB 7.0 and 8.0 compare strings with ICU 57.1, which every collation they report says
(`listIndexes` shows `version: "57.1"` on both, checked against 7.0.48 and 8.0.38). ICU 57.1
carries Unicode 8.0 and CLDR 29: the root collation order, about 100 locales with their
tailorings and variants (`de@collation=phonebook`, `es@collation=traditional`, ...), and the
options MongoDB exposes (`strength`, `caseLevel`, `caseFirst`, `numericOrdering`, `alternate`,
`maxVariable`, `backwards`, `normalization`). The servers also refuse locales they do not know,
with messages of their own (`Field 'locale' is invalid in: ...`).

The engine never answers with a guess (ADR 0019). The ways to give a collator its answers were:

* **ICU4X** (`icu_collator`), the maintained Rust collator: it follows current Unicode and CLDR
  (16.0 and 46 or later), whose root order and tailorings changed since CLDR 29 for characters
  that existed in Unicode 8.0, and which orders the characters added since. Its answers would
  differ from a server's where the data changed, without a way to tell which strings those are.
* **The tables of ICU 57.1**, compiled into the engine: the root order and the tailoring rules of
  every locale, and an implementation of the collation algorithm with every option above. That is
  a collation library of its own, larger than the rest of the query engine, to keep identical to a
  release of ICU from 2016.
* **A subset**, such as root-like locales for ASCII text: refusals would then depend on the data
  (an accented name in one document), so a test could pass with one fixture and fail with the
  next.

## Decision

The in-memory MongoDB keeps refusing collations other than the simple one by name
(`UnsupportedFeatureError`, "collations other than the simple one"), in queries, updates and
pipelines alike, when the command is parsed and before it reads any document. A collation that is
the simple one (`{"locale": "simple"}`) runs, and indexes may still declare one, since no query
uses it. Tests of collations run against a server; the testing guide says so.

## Consequences

* An application's tests of case-insensitive or language-aware queries need a server, and are
  marked as such; the refusal names the collation, so such a test fails with a clear message
  rather than a wrong order.
* Implementing collations later means ICU 57.1's behaviour, held to servers by differential cases
  as the rest of the engine is ([ADR 0008](0008-query-engine-differential-tests.md)); this ADR is
  superseded when that is done, or when MongoDB moves to another ICU release that a maintained
  Rust collator follows.
