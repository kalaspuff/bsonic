# Parity of the query engine with MongoDB

bsonic's in-memory query engine (`bsonic_core::mql`, [ADR 0008](../adr/0008-query-engine-differential-tests.md))
answers as MongoDB 7.0 and 8.0 do. Its differential tests (`crates/bsonic-core/tests/mql_differential`)
run each case on the engine and on a real `mongod` and compare the answers: documents byte for byte
(field order included), errors by code and message, and the matched and modified counts and
upserted `_id` of updates. CI runs them against MongoDB 7.0.48 and 8.0.38.

The two logs record every hand-written case as the server answered it: the documents, the request
and the answer. Where the logs differ, the releases differ.

- [mongod-7.0.log](mongod-7.0.log): MongoDB 7.0.48.
- [mongod-8.0.log](mongod-8.0.log): MongoDB 8.0.38.

## What the cases cover

Each hand-written case is named for the rule it shows (`filter/null/matches-missing-fields`,
`update/push/sort-by-a-field-of-documents`), and runs on documents chosen to show it. Generated
cases (proptest, with a fixed seed) add filters and updates over random documents; CI runs 1,000 of
each against each release.

| Group | Cases | What they cover |
| --- | --- | --- |
| `filter` | 471 | Comparison across types (numbers by value, arrays by element and as a whole, `null` and missing fields), `$in`/`$nin`, `$exists`, `$type`, `$size`, `$all`, `$elemMatch`, `$mod`, `$regex` (and the syntax of PCRE2 the engine translates), `$not`, `$and`/`$or`/`$nor`, paths through arrays and array positions, and the errors of malformed filters |
| `find` | 104 | Sort order across types, arrays (least or greatest element), missing fields, positions, parallel arrays, directions, `$natural`, the order of equal keys, skips and limits (a limit changes which equal keys come first), the `_id` lookup that sorts nothing, the order in which a find reports its errors, and how deep a find may nest |
| `projection` | 136 | Inclusion and exclusion (and how they may mix), `_id`, dotted paths and paths through arrays, path collisions, how long paths may grow across sub-projections, `$slice` (both forms), `$elemMatch`, computed fields and the order they come in, and the order in which a find reports the errors of its filter, sort and projection |
| `expression` | 231 | The aggregation expressions a projection computes: arithmetic (the widest type, overflow, dates and decimals), comparison, logic, strings, arrays, variables (`$$CURRENT` rebound too), accumulators, what the server folds before it runs, and the errors of each |
| `update` | 372 | Every update operator (`$set`, `$unset`, `$inc`, `$mul`, `$min`, `$max`, `$rename`, `$currentDate`, `$setOnInsert`, `$push` with `$each`/`$slice`/`$sort`/`$position`, `$addToSet`, `$pull`, `$pullAll`, `$pop`), `$[]` and `$[<id>]` with array filters, replacements, upserts (the document built from the filter's equalities), `multi`, modified counts, how deep an update may nest and how long its paths may be, and the errors of each |
| `generated-filter` | 300 locally, 1,000 in CI | Random filters over random documents |
| `generated-update` | 300 locally, 1,000 in CI | Random updates (a quarter of them upserts) over random documents |

## What the engine refuses

The engine answers `Error::NotImplemented`, naming what it does not implement, rather than
guess. These cases are in the logs too (marked "the engine refuses this on purpose"), so that what
the server does there is on record:

- Query operators: `$expr`, `$where`, `$text`, `$jsonSchema`, `$sampleRate`, the geospatial
  operators, the bitwise operators (`$bitsAllSet` and the others) and the server's internal ones.
- Regular expressions that use what PCRE has and the engine's regular expressions do not: `\C`,
  `\G`, `\K`, `\X`, recursion and subroutine calls, callouts, conditional groups, backtracking
  control verbs, branch reset groups, duplicate group names (`(?J)`), references to groups that
  come later in the pattern and a few Unicode properties; groups nested more than about 60 deep
  (PCRE2 takes 250); and a match that takes more than 10 million backtracking steps on one value,
  which refuses the whole query rather than answer it without that value.
- Sorts by `$meta`, positional (`$`) updates, pipeline-style updates and the `$bit` operator.
- The positional (`$`) projection, `$meta`, and the expression operators the engine does not
  implement yet (the error names the operator).
- Aggregation pipelines and collations other than the simple one: they come next.

## Where the releases differ

The engine takes the release to follow (`mql::Version`) and gives that release's answers:

- **Error messages.** Field paths (in sorts) and find's executor errors are worded differently.
- **The order of equal sort keys.** 7.0 sorts query results with `std::stable_sort`, which keeps
  equal keys in the collection's order; 8.0 with `std::sort`, which moves them once there are more
  than 16 documents.
- **`null` and `undefined`.** In 7.0 `{a: null}` also matches `undefined`; in 8.0 it does not.
- **Upserts.** The document an upsert inserts takes the equalities of the filter as the query
  optimizer leaves it: 8.0 reads `{$in: []}` as matching nothing and an `$or` of equalities to one
  value as that equality, 7.0 does neither.

## Running the tests

```bash
make test-parity    # against MongoDB 7.0 and 8.0
python scripts/mongodb.py run --server-version 8.0 -- cargo test -p bsonic-core --test mql_differential
# only the cases whose names contain a text:
python scripts/mongodb.py run --server-version 7.0 -- cargo test -p bsonic-core --test mql_differential -- find/sort
# more generated cases, with another seed:
BSONIC_PROPTEST_CASES=5000 BSONIC_PROPTEST_SEED=7 python scripts/mongodb.py run --server-version 8.0 -- \
    cargo test -p bsonic-core --test mql_differential -- generated
```

A failing case prints the request and both answers. After a change to the cases, write the logs
again:

```bash
for version in 7.0 8.0; do
    BSONIC_PARITY_LOG=$PWD/docs/parity/mongod-$version.log python scripts/mongodb.py run --server-version $version -- \
        cargo test -p bsonic-core --test mql_differential
done
```
