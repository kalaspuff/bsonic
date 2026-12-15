# Parity of the query engine with MongoDB

bsonic's in-memory query engine (`bsonic_core::mql`, [ADR 0008](../adr/0008-query-engine-differential-tests.md))
answers as MongoDB 7.0 and 8.0 do. Its differential tests (`crates/bsonic-core/tests/mql_differential`)
run each case on the engine and on a real `mongod` and compare the answers: documents byte for byte
(field order included), errors by code and message, and the matched and modified counts and
upserted `_id` of updates. The cases cover finds, updates, aggregation pipelines and `distinct`. Cases that
declare indexes (the `index` group) also run on the in-memory MongoDB with those indexes, which reads
the documents an index finds for a query's equalities and `$in`s ([ADR 0047](../adr/0047-in-memory-queries-read-through-indexes.md)),
and its answers must be the server's too; so do the cases that read a view (`memory/view/...`),
which the engine runs as the aggregation a server makes of a find of a view. The cases of change streams (the `stream` group) open the
same stream on the server and on the in-memory MongoDB, make the same writes, and compare the events
and errors byte for byte ([ADR 0057](../adr/0057-change-streams-in-the-in-memory-mongodb.md)). CI runs them against
replica sets of MongoDB 7.0.48 and 8.0.38 (the cases of change streams need a replica set, and are
skipped on a standalone server unless `BSONIC_TEST_MQL_REQUIRED` is set).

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
| `filter` | 521 | Comparison across types (numbers by value, arrays by element and as a whole, `null` and missing fields), `$in`/`$nin`, `$exists`, `$type`, `$size`, `$all`, `$elemMatch`, `$mod`, `$regex` (and the syntax of PCRE2 the engine translates), `$not`, `$and`/`$or`/`$nor`, `$expr` (the truth of its value, its errors while it runs and when the optimizer folds it, and the order in which the server evaluates the conditions beside it), paths through arrays and array positions, and the errors of malformed filters |
| `find` | 129 | Sort order across types, arrays (least or greatest element), missing fields, positions, parallel arrays, directions, `$natural`, the order of equal keys, skips and limits (a limit changes which equal keys come first, and without a sort stops the scan before the documents it does not need, which an `$expr` that would fail on them never reaches), the `_id` lookup that sorts nothing, the order in which a find reports its errors, and how deep a find may nest |
| `projection` | 138 | Inclusion and exclusion (and how they may mix), `_id`, dotted paths and paths through arrays, path collisions, how long paths may grow across sub-projections, `$slice` (both forms), `$elemMatch`, computed fields and the order they come in, and the order in which a find reports the errors of its filter, sort and projection |
| `expression` | 256 | The aggregation expressions a projection computes: arithmetic (the widest type, overflow, dates and decimals), comparison, logic, strings (dates and timestamps as strings too), arrays, documents as arrays of their fields (`$objectToArray`), variables (`$$CURRENT` rebound too), accumulators, what the server folds before it runs, and the errors of each |
| `update` | 449 | Every update operator (`$set`, `$unset`, `$inc`, `$mul`, `$min`, `$max`, `$rename`, `$currentDate`, `$setOnInsert`, `$push` with `$each`/`$slice`/`$sort`/`$position`, `$addToSet`, `$pull`, `$pullAll`, `$pop`), `$[]` and `$[<id>]` with array filters, replacements, upserts (the document built from the filter's equalities), `multi`, modified counts, `$expr` in the filter (not in an upsert's, array filters or `$pull`), pipelines (the stages an update takes, what each reads, the `_id` that may not change, when nothing changes, `$$NOW`, upserts, and the stages and lite-parse errors that fail the command), how deep an update may nest and how long its paths may be, and the errors of each (an element an update padded an array with has no name in them) |
| `pipeline` | 148 | How a pipeline is parsed (every stage an object of one known name, checked for every stage before one the engine does not run is refused, how deep it may nest, how many stages it may have), how the server optimizes it (a `$match` (with `$expr` too) that moves ahead of the stages whose changes it does not read, consecutive `$match` stages that join, a `$sort` that takes in the `$limit` after it, skips and limits that move ahead, sorts that merge), the query layer (the leading `$match`, `$sort`, `$skip` and `$limit`, which stop reading once they have their documents, the `_id` lookup that sorts nothing, the fields it fetches), the order in which documents reach the stages and report their errors (the stages after the query layer read its documents ahead, in batches: 4 MiB at a time on 7.0; 32 documents, then twice as many each time, on 8.0), and how deep the results may nest (200 levels, the root included, where stages build them; stored documents are returned as they are) |
| `stage` | 68 | Each stage's specification and its errors, and what it does: `$match`, `$sort`, `$skip`, `$limit`, `$project`, `$unset`, `$set`/`$addFields`, `$replaceRoot`/`$replaceWith`, `$unwind` (`includeArrayIndex`, `preserveNullAndEmptyArrays`, nested paths) and `$count` |
| `group` | 38 | `$group`: its specification and errors, single and compound `_id`s (missing values, numbers of every type as one key), and the accumulators `$sum`, `$avg`, `$min`, `$max`, `$first`, `$last`, `$push`, `$addToSet` and `$mergeObjects` with their types and errors |
| `lookup` | 46 | `$lookup` by `localField` and `foreignField`: arrays, `null`, missing values and regular expressions on either side, paths through arrays and positions in them, `as` paths, the `$unwind` it takes in, and the errors of its specification; and through an index of `foreignField` (ascending, descending, compound, sparse, partial, hidden, with a collation, of a nested path or a position) or of `_id`, on the in-memory MongoDB too: numbers of each type that compare equal, dates, documents, `NaN`, arrays with duplicates, nested arrays, empty arrays and `null` in them, and the same documents found as without the index |
| `slots` | 64 | Where MongoDB 8.0 runs `$group` and `$lookup` in its slot-based engine and what that engine answers differently (below): arithmetic, errors of its own, accumulators, and what keeps a pipeline in the classic engine |
| `memory` | 60 | What servers hold in memory for one command and refuse past it: a `$sort` and a `$group` without disk use (`allowDiskUse: false`) past 100 MiB (`292`; with a limit a sort holds only what it keeps), `$push` and `$addToSet` past 100 MiB with disk use or not (`146`), `$lookup` matches past 100 MiB (`4568` in the classic engine, `146` in 8.0's slot-based engine) and with an `$unwind` it took in of any size, results up to 16 MiB and 16 KiB and one byte past (`10334`, naming the first element), in both engines of 8.0, and a find of a view the same (the view's documents may be larger than what the find returns: its filter, limit, skip and projection count); and a find's sort without disk use past 100 MiB (`292`, with "Aborting operation. Pass allowDiskUse:true to opt in." when it has a limit) of the documents it matches or, with a limit, keeps with its skip, as stored or as projected when the server projects first (a projection that only includes or excludes fields and keeps the sort's paths), where the order is filter errors and the sort's as the documents come, and not when the index of `_id` or another gives the order (or the hinted one does); on the in-memory MongoDB too |
| `let` | 47 | The `let` variables of `aggregate`: each evaluated once, in order, before any document is read (their errors come after the names of the stages and before the stages are parsed), the variables before it visible, field paths refused (`4890500`); stages read them, and paths into them, as constants the optimizer folds, and so is `$$NOW`; their names as `$let` takes them, the system variables they may not set (`4738901`), `CURRENT`, which they may; and the slot-based engine they leave a `$group` in |
| `distinct` | 32 | `distinct`: what a field gives (an array its elements, an array inside it one value, a missing field nothing, `null` a value), paths through embedded documents, arrays of documents and positions, equal values of several numeric types (the first read is kept), the order the values come in (MongoDB's order of comparison, not the order read), the query (and its errors while it runs), and what the command refuses: its fields' types (named `distinct.` on 7.0 and `distinctCommandRequest.` on 8.0), the key as a field path, checked after the query |
| `index` | 76 | Reads through the index of `_id` and through other indexes, on the in-memory MongoDB too: equalities and `$in`s of numbers of every type (signed zeros, NaN of both types, a long beyond 2^53 and the nearest double, a decimal and the double it prints as), arrays (an element, and the array whole, which an index holds as its elements), `null` and missing fields, regular expressions beside values, strings and symbols, documents (their fields' order), MinKey and MaxKey, an empty `$in`, conditions beside them, under `$and` and `$or`, `$nin` and `$not`; paths through arrays and numeric parts, compound, sparse, partial, hidden and collated indexes; updates, an upsert and an aggregate's leading `$match` |
| `geo` | 69 | `$geoWithin` of a polygon (holes, a multipolygon, a ring in either direction, a large one whose edges are great circles rather than parallels, points a thousandth of a degree from an edge) or of a `$centerSphere` (across the antimeridian, of no radius), the legacy `$within`, and `$geoIntersects` of a polygon, on GeoJSON points and multipoints, legacy pairs and arrays of them, values that are no geometry, paths through arrays, `$elemMatch`, `$not`, `$or`, an aggregate's `$match` and an update; the polygons S2 refuses, with the server's error (code 2): a ring that crosses itself (the first pair of edges, their locations to seven decimals, the ring as given), a vertex twice (but in a row, which counts once), a hole outside its polygon or across its edge, the rings in their order, in a multipolygon and of `$geoIntersects`; without an index and with a 2dsphere index, on the in-memory MongoDB too; and what the engine refuses (stored lines, a point on an edge, `$box`, `$near`, a polygon larger than a hemisphere) |
| `stream` | 125 | Change streams, on the in-memory MongoDB (the server's events of the same writes): inserts, updates (the `updateDescription` of each operator and of pipeline updates), replacements, deletes, upserts, `findAndModify`, failed writes; the cluster times events share (a transaction's, a batch of an insert of several documents on 8.0, a batch of a delete of many documents, last first, but on a collection with pre-images); transactions on collection and database streams, aborted and empty ones; drops and `dropDatabase` and the invalidations they bring; `resumeAfter`, `startAfter` (an invalidation too, of a stream of another kind or collection) and `startAtOperationTime`, tokens of another deployment (not found, or later than every event), and tokens that are not tokens; `fullDocument` and `fullDocumentBeforeChange` with and without images, and the error of a missing one; the stages a stream takes and what changing `_id` does, the stages it refuses and under which name; `$changeStreamSplitLargeEvent` and an event too large without it; batch sizes; views and system collections; expanded events (`showExpandedEvents`): the creations of collections, views and time series collections (by a first write and in a transaction too, and undone by its abort), indexes created and dropped, `collMod` of a collection, an index and a view, the `create` and `collMod` of a time series collection that a server refuses (no events), view and time series drops, `collectionUUID` and `disambiguatedPaths` |
| `generated-filter` | 300 locally, 1,000 in CI | Random filters over random documents |
| `generated-update` | 300 locally, 1,000 in CI | Random updates (a quarter of them upserts) over random documents |

## What the engine refuses

The engine answers `Error::NotImplemented`, naming what it does not implement, rather than
guess. These cases are in the logs too (marked "the engine refuses this on purpose"), so that what
the server does there is on record:

- Query operators: `$where`, `$text`, `$jsonSchema`, `$sampleRate`, `$near` and `$nearSphere`,
  `$geoWithin` and `$geoIntersects` of stored lines and polygons (they answer for stored points
  only), of polygons larger than a hemisphere or that S2 would refuse, and of the legacy `$box`,
  `$polygon` and `$center`, or of a point within a centimeter of the region's boundary (whose side
  only S2's exact arithmetic tells: [ADR 0048](../adr/0048-text-and-geospatial-indexes-on-models.md)),
  the bitwise operators (`$bitsAllSet` and the others) and the server's internal ones.
- Regular expressions that use what PCRE has and the engine's regular expressions do not: `\C`,
  `\G`, `\K`, `\X`, recursion and subroutine calls, callouts, conditional groups, backtracking
  control verbs, branch reset groups, duplicate group names (`(?J)`), references to groups that
  come later in the pattern and a few Unicode properties; groups nested more than about 60 deep
  (PCRE2 takes 250); and a match that takes more than 10 million backtracking steps on one value,
  which refuses the whole query rather than answer it without that value.
- Sorts by `$meta`, positional (`$`) updates and the `$bit` operator.
- The positional (`$`) projection, `$meta`, and the expression operators the engine does not
  implement yet (the error names the operator).
- Pipeline stages other than `$match`, `$sort`, `$skip`, `$limit`, `$project`, `$unset`, `$set`,
  `$addFields`, `$replaceRoot`, `$replaceWith`, `$unwind`, `$group`, `$count` and `$lookup` (the
  error names the stage); `$lookup` with a `pipeline` (and `let`), without `from` or from another
  database; accumulators other than `$sum`, `$avg`, `$min`, `$max`, `$first`, `$last`, `$push`,
  `$addToSet` and `$mergeObjects`; and `$group`'s `$doingMerge`.
- Collations other than the simple one, in finds, updates and pipelines: a server's come from
  ICU 57.1 ([ADR 0025](../adr/0025-in-memory-collations.md)).
- `$concatArrays` of arrays that take more than 64 MiB (servers take up to 2 GiB, about 16 bytes
  an element, before they refuse with `146`), and `$concat` of more than 64 MiB in 8.0's
  slot-based engine, which has no bound of its own: an expression that doubles a value at each
  stage would otherwise take all the memory there is.
- Expressions that keep more than 256 MiB of values to build one document, counted as the engine
  holds them (64 bytes a value, and what its strings and other data hold): what array and object
  literals and `$map` hold, and what a stage keeps of each expression (a field of `$project` or
  `$set`, every field and array element of one document together; a new root; an accumulator's
  argument), so that `$map`, literals and `$let` variables that repeat a value, stage after stage,
  cannot grow a document past the memory there is. What an expression only reads (`$filter`,
  `$size`, comparisons) is not counted. Servers stream what stages make and take intermediate
  documents of any size. And `$unwind` whose copies of the rest of one document, for the elements
  after the first, take more than 256 MiB together: the engine makes them at once.
- Commands that hold more than 1 GiB of documents at once: the results of a pipeline or a find
  before they are returned, the documents a `$sort` sorts and the groups of a `$group` (with disk
  use, which servers write to disk past 100 MiB), counted as the engine holds them (a stored
  document its BSON, a document a stage built 64 bytes a value and what its data holds). A
  document between stages of more than 512 MiB, and a `$lookup` with an `$unwind` it took in
  whose copies of one document take more than 256 MiB, are refused too. Servers stream results
  in batches and spill to disk; the engine holds what a command makes in memory, and these bounds
  keep one command from taking all the memory a test process has.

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
- **The length of a pipeline.** A pipeline has at most 1,000 stages. 8.0 counts the stages as
  given before it parses them (`7749501`) and again once parsed, when a `$count` has become two
  (`5054701`); 7.0 counts them once parsed, as a `FailedToParse` error.
- **`$$NOW` in `let` variables.** 7.0 gives them the command's time, which the stages read too;
  8.0 evaluates them before it sets the time and refuses `$$NOW` there (`51144`).
- **Reading ahead.** The stages the query layer does not run read its documents in batches: 7.0
  4 MiB at a time, 8.0 32 documents first and twice as many each time after (up to 4 MiB). An
  error of the query layer fails the read of the batch that meets it, so it comes before the
  errors later stages meet with the documents before it in that batch, and fails the cursor's
  batch that would hold that batch's first document.
- **`$sum` of a constant.** 8.0's classic engine adds a literal (`{$sum: 1}`) as plain integers
  that widen on overflow, not in the double-double arithmetic of other sums.
- **The engine that runs a pipeline.** 7.0 runs every pipeline in its classic engine. 8.0 runs the
  `$group` and `$lookup` stages at the front of a pipeline, with the query before them, in its
  slot-based engine (SBE), when that engine compiles every expression the pipeline parsed up to
  them; the engine decides as 8.0 does and answers as the engine that runs each stage would:
  - Arithmetic works on two values at a time: `$add`, `$subtract` and `$multiply` widen an int
    that overflows to a long, and a long to a double, at each step rather than over all the
    arguments at once. A date minus a date that overflows is an error (the classic engine wraps
    around), and `$add` and `$multiply` of 100 arguments or more check each as it comes and
    combine them as a balanced tree.
  - `$add`, `$multiply`, `$concat` and `$concatArrays` evaluate their arguments last first, so
    the error of a later argument wins, and `null` wins over a wrong type.
  - A comparison orders a missing value below every value but `undefined`, `MinKey` included.
  - Errors have codes of their own: `7157723` (`$add` of a value that is not a number or a date),
    `7157722` (two dates), `7157720` (`$subtract`), `7157721` (`$multiply`), `7157719` and
    `4848401` (`$divide`), `7157718` and `4848403` (`$mod`), `7157700` and `7157701` (`$abs`),
    `7157702` and `7157703` (`$ceil`, `$floor`), `7158303` (`$switch`), `7158201` (`$concat`),
    `7158000` (`$concatArrays`), `5155800` (`$strLenBytes`), `7158002` (`$reverseArray`), `5153215` (`$objectToArray`), `7158200`
    (`$toUpper`, `$toLower`) and `5911200` (`$mergeObjects`).
  - `$concat` makes strings of 16 MiB and more, which the classic engine refuses (`16493`).
  - `$toUpper` and `$toLower` print a timestamp as `Timestamp(5, 1)` (the classic engine prints
    its seconds as a date), and a date they cannot print as the text of the classic engine's
    error.
  - `$first` evaluates its argument for every document, `$min` and `$max` keep the last of equal
    values, and `$sum` adds constants in double-double arithmetic too.
  - Memory limits have messages of their own: a `$group` past 100 MiB without disk use says
    "didn't allow external spilling" (`292`), `$push` and `$addToSet` past 100 MiB "Used too much
    memory for a single array" (or "set") with the sizes of the array and of the element (`146`,
    checked before the element is added), and `$lookup` matches past 100 MiB the same (`146`,
    each match counted as its BSON and 9 bytes), where the classic engine answers `4568`. 8.0
    counts a `$group`'s memory after each document, 7.0 before it.
  - A pipeline stays in the classic engine when the query reads one `_id` by its index, sorts by a
    position in an array (`a.0`), or the stages before a `$group` compute what the slot-based
    engine does not compile (`$arrayElemAt`, `$first` and `$last` of arrays, the accumulator
    expressions, `$filter`, `$in`, `$map`, `$size`, `$slice`, `$strLenCP`, `$type` and the
    conversion to a boolean the optimizer makes of `$and` and `$or`), or so does a `let`
    variable of the command (all its stages then stay classic). A `$lookup` stays there when
    it took in an `$unwind` or either of its fields has a position in an array.

## Known differences

What the engine does not reproduce, on purpose or not yet:

- **The order of groups.** The server returns the groups of `$group` and the values of
  `$addToSet` in the order of its hash tables, which differs between releases and engines; the
  engine returns them in the order of their first documents. Tests sort them first.
- **The order of indexes.** A find or a `$match` whose filter the server answers from the
  `_id` index (a range of `_id`s, an `$in` of them) returns the documents in the order of `_id`, and
  a `$lookup` that reads through the index of `_id`, or one of its `foreignField`, finds them in the
  order it probes the index for each value of `localField` (and those of one value in the order of
  the index's keys); the engine, and the in-memory MongoDB, which reads through the same indexes,
  return them in the collection's order.
- **`$min` of `MinKey`.** 8.0's slot-based engine returns `{"": MinKey}` as the `$min` of a group
  whose least value is `MinKey`; the engine returns `MinKey`.
- **Optimizations that show only in errors.** The server moves a `$match` on a field that a
  `$project` after a `$group` renamed from the group's `_id` ahead of the `$group`
  (`pushDotRenamedMatch`), so that the groups it filters out never see their documents; and 7.0
  works out the fields a `$replaceRoot` reads from its expression before it optimizes it, which
  shows in the document its error (40228) prints. The engine does neither: a pipeline that fails
  may report another error, or print other fields.
- **Which of two failing arguments fails first.** The classic engine evaluates the two arguments
  of `$subtract` and `$divide` in the order the server's compiler chose (they are the arguments
  of one C++ call): x86-64 builds report the error of the second argument when both fail, arm64
  builds that of the first. The engine reports the first's.
- **The bytes of a read ahead.** The server counts the 4 MiB of a batch it reads ahead in its own
  representation of the documents; the engine counts the stored documents' BSON, about the same,
  and does not count documents the query layer projected.
- **Results past 16 MiB in the slot-based engine.** 8.0 refuses a result past 16 MiB and 16 KiB
  of a pipeline it runs whole in its slot-based engine as it writes the reply ("BSON size limit
  hit while building Message", `10334`); the engine gives the classic engine's message, with the
  same code.
- **What servers leave out of a sort or a group.** A server counts the memory of `$sort` and
  `$group` in its own representation of the documents; the engine counts a stored document's
  BSON and a built document's approximate size, about the same, and refuses at 100 MiB of its
  count. Near the limit the two may disagree by a few documents.
- **Timestamps as strings.** The classic engine's `$toUpper` and `$toLower` print a timestamp as
  the date of its seconds in the server's time zone; the engine prints it in UTC, the time zone
  servers usually run in.

## Running the tests

```bash
make test-parity    # against MongoDB 7.0 and 8.0
python scripts/mongodb.py run --server-version 8.0 --topology replset -- cargo test -p bsonic-core --test mql_differential
# only the cases whose names contain a text:
python scripts/mongodb.py run --server-version 7.0 --topology replset -- cargo test -p bsonic-core --test mql_differential -- find/sort
# more generated cases, with another seed:
BSONIC_PROPTEST_CASES=5000 BSONIC_PROPTEST_SEED=7 python scripts/mongodb.py run --server-version 8.0 -- \
    cargo test -p bsonic-core --test mql_differential -- generated
```

A failing case prints the request and both answers. After a change to the cases, write the logs
again:

```bash
for version in 7.0 8.0; do
    BSONIC_PARITY_LOG=$PWD/docs/parity/mongod-$version.log python scripts/mongodb.py run --server-version $version --topology replset -- \
        cargo test -p bsonic-core --test mql_differential
done
```
