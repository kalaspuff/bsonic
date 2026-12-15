# 0047: In-memory queries read the documents an index finds for their equalities

Status: Accepted

## Context

[ADR 0019](0019-in-memory-mongodb.md) had the in-memory MongoDB scan its collections: indexes were
kept for what they refuse and for the order of a hinted one, and only a write by `_id` read its one
document through the index of `_id`. A `$in` also compared each value of a document with every value
of its list. A command with a `$in` of 1,000 values against a collection of 100,000 documents cost
about 100 million comparisons, 850 to 860 ms on the release build; an `atomic=False` delete whose cascade
deletes 50,000 documents sends its reads and deletes in chunks of 1,000 ids, which grew with the
square of the cascade: 10.3 s, against about 1.2 s on a local `mongod` (as the issue measured it)
([issue #297](https://github.com/kalaspuff/bsonic/issues/297)). Applications test on the in-memory
MongoDB, so tests of real-sized data crawled.

What a faster read may not do is answer otherwise: the engine's comparison rules (numbers across
types, signed zeros, NaN, arrays matched by an element and as a whole, `null` matching a missing
field, regular expressions in `$in`, symbols, collations) have to hold exactly.

## Decision

* **A `$in` matches through its values sorted.** The parser sorts the values of a `$in` but `null`
  in MongoDB's order of comparison ([`compare`](../../crates/bsonic-core/src/mql/compare.rs), with
  the simple collation), each once, and a value of a document is one of them when a binary search
  finds one that compares equal: `log n` comparisons rather than `n`. That order is the one `$eq`
  matches by (equal means the same canonical type and `compare` equal), so the answer is the same;
  `null` and undefined values match only the list's `null` as before, regular expressions stay
  beside the sorted values, and a collation other than the simple one would compare the list's
  values one by one (the engine refuses such collations today, [ADR 0025](0025-in-memory-collations.md)).
* **A query reads the records an index finds.** Every index keeps its entries (unique indexes did
  already): the records whose latest version or pending change has each key. The filter names the
  conditions an index finds exactly (`Filter::lookups`): at its top level or under `$and`, an
  equality or a `$in` of values that are not `null`, arrays, regular expressions or symbols, on a
  path without a numeric part. The index of `_id`, or another whose first field is the path and
  that holds every document that may match (not partial, not hidden, no collation; a sparse index
  leaves out only documents without its fields), gives the records with a key whose first part
  equals one of the values, and of several such conditions the one that finds the fewest is read.
  The full filter still runs on each of them, so a candidate too many changes nothing, and a
  condition an index cannot find exactly reads every record, as before. Finds, counts, `distinct`,
  updates, deletes, `findAndModify` and an aggregate's leading `$match` read this way; a hint reads
  what it names.
* **Snapshots read what the indexes no longer hold.** A transaction or a snapshot read sees
  versions older than the latest, which only a record that keeps several committed versions has
  (while a reader holds an older one): each collection keeps the set of those records, and a
  snapshot reads them besides what the index finds, whatever their keys, so that a document changed
  or deleted since the snapshot is still found by the value it had. A record of one version is read
  as its latest or not at all, and the indexes hold its keys. A read by `_id` or through an index in
  a transaction therefore reads the records found and those changed since the oldest open snapshot,
  rather than scan the collection as it did.
* **`$lookup` reads the same way** (added for [issue #667](https://github.com/kalaspuff/bsonic/issues/667)).
  The filter a `$lookup` builds for each document (`$eq` of the value at `localField`, `$in` of
  several) goes to the other collection's indexes as a find's does, through the catalog the
  pipeline reads (`Catalog::read_indexed`); a view, a value the index cannot find exactly, or no
  index of `foreignField` reads every document, in the same loop as before. The matches come in
  the collection's order either way.
* **Held to the server.** The differential tests run cases with indexes on the in-memory MongoDB
  too (`index/...`), on 7.0 and 8.0, for each rule above, and the cases of `$in` on the engine.

## Consequences

* Measured with `scripts/benchmark_memory.py` on the 4-CPU sandbox VM, pinned to two CPUs, main
  against this change: a find, update or delete by a `$in` of 1,000 values on a collection of
  100,000 documents takes 1.3 to 5.2 ms when an index (or `_id`) holds the path, and 19 to 22 ms
  when none does, against 850 to 860 ms (the median of three calls; with the release build that
  `uv run` makes, and 1.3 to 4.9 ms against 770 to 780 ms with the `--profile dist` wheel). The
  `atomic=False` delete whose cascade deletes 50,000 documents took 0.16 s rather than 10.3 s in
  one call; the same cascade in a transaction (the default) deletes by the cascade's filter alone
  and took about 0.1 s before as after. [Pull request #300](https://github.com/kalaspuff/bsonic/pull/300)
  has every figure.
* Writes keep the entries of every index, not only unique ones: a little more work per write for
  each index a collection has.
* A query whose filter an index answers no longer runs on the other documents, so an `$expr` that
  would fail on one of them no longer fails the query, as on a server that reads through the index.
  The documents still come in the collection's order, not the index's (the parity notes list that
  difference).
* A `join()` of 100 documents over a collection of 2,000 took 13.5 ms of CPU and takes 0.71 ms,
  and one whose `$lookup` runs for all 2,000 took 262 ms and takes 5.0 ms (`--profile dist` wheels,
  Python 3.15); a `$lookup` no index serves reads as fast as before, which keeping its loop where
  it was, rather than passing it through the new read, was needed for (that form was 35% slower).
