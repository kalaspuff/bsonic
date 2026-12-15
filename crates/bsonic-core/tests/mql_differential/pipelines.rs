//! Aggregation pipelines: how the server parses them, what its optimizer moves (which shows in
//! errors and in the order of equal sort keys), and what each stage does.

use bson::{Bson, DateTime, Document, Timestamp, doc};

use crate::filters::{date, decimal, regex};
use crate::harness::{Case, aggregate, aggregate_values, find};

/// Documents with fields of several types.
fn people() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "name": "ann", "team": "x", "score": 10, "tags": ["p", "q"], "a": 1, "b": 1},
        doc! {"_id": 2, "name": "bob", "team": "y", "score": 5, "tags": [], "a": 0, "b": 2},
        doc! {"_id": 3, "name": "cid", "team": "x", "score": 7.5, "a": 2, "b": 1},
        doc! {"_id": 4, "name": "dan", "team": Bson::Null, "score": 3_i64, "tags": "solo", "a": 0, "b": 3},
        doc! {"_id": 5, "name": "eve", "score": 7, "tags": ["q"], "a": 4, "b": 1},
    ]
}

/// Documents with more fields than the stages read, some of them arrays.
fn wide() -> Vec<Document> {
    vec![
        doc! {
            "_id": 1, "a": 1, "b": 2, "c": {"d": 1, "e": 2}, "tags": ["x", "y"], "name": "n1",
            "o": [1, {"s": "a", "q": 2}, [{"s": "b"}], {"q": 3}], "z": "unread",
        },
        doc! {
            "_id": 2, "a": 2, "b": 3, "c": [{"d": 2}, {"d": 3}], "tags": [], "name": "n2", "o": {"s": "c"},
            "z": [1],
        },
        doc! {"_id": 3, "a": 1, "b": 4, "tags": "solo", "name": "n3", "z": {"q": 1}},
    ]
}

/// Documents with few distinct keys, to see where equal keys land.
fn ties(count: i32) -> Vec<Document> {
    (0..count).map(|index| doc! {"_id": index, "k": (index * 7) % 3, "j": index % 2, "arr": [index, -index]}).collect()
}

fn pipeline(rule: &str, documents: &[Document], stages: Vec<Document>) -> Case {
    aggregate(format!("pipeline/{rule}"), documents, stages)
}

fn stage(rule: &str, documents: &[Document], stages: Vec<Document>) -> Case {
    aggregate(format!("stage/{rule}"), documents, stages)
}

/// A pipeline nested `levels` deep in one `$match`.
fn deep_match(levels: usize) -> Document {
    let mut filter = doc! {"a": 1};
    for _ in 0..levels {
        filter = doc! {"$and": [filter]};
    }
    doc! {"$match": filter}
}

/// How the server parses pipelines, its optimizer and its query layer.
pub fn cases() -> Vec<Case> {
    let docs = people();
    // `$size` of a string fails as it runs (17124).
    let sized = vec![doc! {"_id": 1, "a": [1]}, doc! {"_id": 2, "a": [2]}, doc! {"_id": 3, "a": "x"}];
    let mut cases = vec![
        // Parsing, in passes: every stage an object, the depth, the names, then each stage.
        pipeline("parse/empty-pipeline-returns-the-collection", &docs, vec![]),
        aggregate_values("pipeline/parse/stage-must-be-an-object", &docs, vec![Bson::Int32(1)]),
        aggregate_values(
            "pipeline/parse/objects-are-checked-before-names",
            &docs,
            vec![Bson::Document(doc! {"$nope": 1}), Bson::String("x".into())],
        ),
        pipeline("parse/stage-with-two-fields", &docs, vec![doc! {"$match": {}, "$limit": 1}]),
        pipeline("parse/empty-stage", &docs, vec![doc! {}]),
        pipeline("parse/unknown-stage", &docs, vec![doc! {"$nope": 1}]),
        pipeline("parse/stage-without-dollar", &docs, vec![doc! {"match": {}}]),
        pipeline("parse/names-are-checked-before-stages", &docs, vec![doc! {"$match": 1}, doc! {"$nope": 1}]),
        pipeline("parse/stages-parse-in-order", &docs, vec![doc! {"$limit": 0}, doc! {"$match": 1}]),
        pipeline("parse/too-deep", &docs, vec![deep_match(200)]),
        pipeline("parse/deep-enough", &docs, vec![deep_match(90)]),
        // At most 1,000 stages: 8.0 counts them before it parses them and again after (a $count
        // is two), 7.0 only after.
        pipeline("parse/a-thousand-stages", &docs, vec![doc! {"$match": {}}; 1000]),
        pipeline("parse/more-than-a-thousand-stages", &docs, vec![doc! {"$match": {}}; 1001]),
        pipeline("parse/stage-names-are-checked-before-the-length", &docs, {
            let mut stages = vec![doc! {"$match": {}}; 1000];
            stages.push(doc! {"$nope": 1});
            stages
        }),
        pipeline("parse/stages-parse-after-the-length-in-8.0", &docs, {
            let mut stages = vec![doc! {"$match": {}}; 1000];
            stages.push(doc! {"$match": {"$bad": 1}});
            stages
        }),
        pipeline("parse/a-count-is-two-stages-of-the-length", &docs, {
            let mut stages = vec![doc! {"$match": {}}; 999];
            stages.push(doc! {"$count": "n"});
            stages
        }),
        pipeline("parse/a-count-within-the-length", &docs, {
            let mut stages = vec![doc! {"$match": {}}; 998];
            stages.push(doc! {"$count": "n"});
            stages
        }),
        pipeline("parse/internal-stage", &docs, vec![doc! {"$_internalInhibitOptimization": {}}]).refused(),
        pipeline("parse/unimplemented-stage", &docs, vec![doc! {"$facet": {"a": []}}]).refused(),
        // The names of every stage are checked before any stage is parsed: an unknown one after a
        // stage the engine does not run is refused as the server refuses it (#583).
        pipeline(
            "parse/names-are-checked-before-unimplemented-stages",
            &docs,
            vec![doc! {"$sample": {"size": 1}}, doc! {"$nope": 1}],
        ),
        pipeline("parse/names-are-checked-before-out", &docs, vec![doc! {"$out": "o"}, doc! {"$nope": 1}]),
        pipeline(
            "parse/names-are-checked-before-merge",
            &docs,
            vec![doc! {"$merge": {"into": "o"}}, doc! {"$nope": 1}],
        ),
        pipeline(
            "parse/stages-are-parsed-in-order-before-unimplemented-ones",
            &docs,
            vec![doc! {"$match": 1}, doc! {"$sample": {"size": 1}}],
        ),
        pipeline("parse/out-takes-a-name-or-a-document", &docs, vec![doc! {"$out": 5}, doc! {"$nope": 1}]),
        pipeline("parse/merge-takes-a-name-or-a-document", &docs, vec![doc! {"$merge": 5}, doc! {"$nope": 1}]),
        pipeline(
            "parse/names-are-checked-after-out-to-a-database",
            &docs,
            vec![doc! {"$out": {"db": "d", "coll": "o"}}, doc! {"$nope": 1}],
        ),
        pipeline(
            "parse/a-stage-that-checks-its-specification-is-refused-at-once",
            &docs,
            vec![doc! {"$unionWith": 5}, doc! {"$nope": 1}],
        )
        .refused(),
        // $match.
        pipeline("match/not-an-object", &docs, vec![doc! {"$match": 1}]),
        pipeline("match/where-is-refused", &docs, vec![doc! {"$match": {"$where": "true"}}]),
        pipeline("match/unknown-operator", &docs, vec![doc! {"$match": {"$nope": 1}}]),
        pipeline("match/filters", &docs, vec![doc! {"$match": {"team": "x"}}]),
        pipeline("match/two-matches-join", &docs, vec![doc! {"$match": {"team": "x"}}, doc! {"$match": {"a": 2}}]),
        // $sort.
        pipeline("sort/not-an-object", &docs, vec![doc! {"$sort": 1}]),
        pipeline("sort/empty", &docs, vec![doc! {"$sort": {}}]),
        pipeline("sort/bad-direction", &docs, vec![doc! {"$sort": {"a": 2}}]),
        pipeline("sort/dollar-field", &docs, vec![doc! {"$sort": {"$a": 1}}]),
        pipeline("sort/by-two-fields", &docs, vec![doc! {"$sort": {"a": 1, "_id": -1}}]),
        pipeline(
            "sort/parallel-arrays",
            &[doc! {"_id": 1, "x": [1], "y": [2]}],
            vec![doc! {"$sort": {"x": 1, "y": 1}}],
        ),
        // $skip and $limit.
        pipeline("skip/negative", &docs, vec![doc! {"$skip": -1}]),
        pipeline("skip/string", &docs, vec![doc! {"$skip": "1"}]),
        pipeline("skip/fraction", &docs, vec![doc! {"$skip": 1.5}]),
        pipeline("skip/integral-double", &docs, vec![doc! {"$skip": 2.0}]),
        pipeline("skip/decimal", &docs, vec![doc! {"$skip": decimal("2")}]),
        pipeline("skip/too-large", &docs, vec![doc! {"$skip": 1e30}]),
        pipeline("skip/long", &docs, vec![doc! {"$skip": 3_i64}]),
        pipeline("skip/zero", &docs, vec![doc! {"$skip": 0}]),
        pipeline("skip/more-than-there-are", &docs, vec![doc! {"$skip": 10}]),
        pipeline("limit/zero", &docs, vec![doc! {"$limit": 0}]),
        pipeline("limit/negative", &docs, vec![doc! {"$limit": -2}]),
        pipeline("limit/null", &docs, vec![doc! {"$limit": Bson::Null}]),
        pipeline("limit/fraction", &docs, vec![doc! {"$limit": 0.5}]),
        pipeline("limit/limits", &docs, vec![doc! {"$limit": 2}]),
        pipeline("limit/then-skip", &docs, vec![doc! {"$limit": 3}, doc! {"$skip": 2}]),
        pipeline("limit/then-larger-skip", &docs, vec![doc! {"$limit": 2}, doc! {"$skip": 5}]),
        pipeline("limit/then-equal-skip", &docs, vec![doc! {"$limit": 2}, doc! {"$skip": 2}]),
        pipeline("limit/skip-limit-skip", &docs, vec![doc! {"$skip": 1}, doc! {"$limit": 3}, doc! {"$skip": 1}]),
        pipeline("limit/two-limits", &docs, vec![doc! {"$limit": 4}, doc! {"$limit": 2}]),
        pipeline("skip/two-skips", &docs, vec![doc! {"$skip": 1}, doc! {"$skip": 2}]),
        // The optimizer moves a $match ahead of the stages whose changes it does not read: the
        // stages then never see the documents it drops.
        pipeline(
            "optimize/match-moves-ahead-of-set",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$match": {"b": 1}}],
        ),
        pipeline(
            "optimize/match-on-what-set-makes-stays",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$match": {"x": {"$gt": 0}}}],
        ),
        pipeline(
            "optimize/match-splits-its-and",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$match": {"b": 1, "x": {"$gt": 0}}}],
        ),
        pipeline(
            "optimize/or-moves-whole-or-not-at-all",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$match": {"$or": [{"b": 1}, {"x": 1}]}}],
        ),
        pipeline(
            "optimize/nor-children-move-apart",
            &docs,
            vec![
                doc! {"$set": {"x": {"$divide": [1, "$a"]}}},
                doc! {"$match": {"$nor": [{"b": {"$ne": 1}}, {"x": 5}]}},
            ],
        ),
        pipeline(
            "optimize/match-renamed-through-project",
            &docs,
            vec![doc! {"$project": {"y": "$b", "z": {"$divide": [1, "$a"]}}}, doc! {"$match": {"y": 1}}],
        ),
        pipeline(
            "optimize/match-after-inclusion-reads-dropped-fields",
            &docs,
            vec![doc! {"$project": {"a": 1, "z": {"$divide": [1, "$a"]}}}, doc! {"$match": {"b": 1}}],
        ),
        pipeline(
            "optimize/match-moves-ahead-of-exclusion",
            &docs,
            vec![doc! {"$project": {"tags": 0}}, doc! {"$match": {"team": "x"}}],
        ),
        pipeline(
            "optimize/match-moves-ahead-of-unwind",
            &docs,
            vec![doc! {"$unwind": "$tags"}, doc! {"$match": {"team": "x"}}],
        ),
        pipeline(
            "optimize/match-on-unwound-path-stays",
            &docs,
            vec![doc! {"$unwind": "$tags"}, doc! {"$match": {"tags": "q"}}],
        ),
        pipeline(
            "optimize/match-renamed-through-group",
            &docs,
            vec![doc! {"$group": {"_id": "$b", "r": {"$sum": {"$divide": [1, "$a"]}}}}, doc! {"$match": {"_id": 1}}],
        ),
        pipeline(
            "optimize/existence-of-group-id-stays",
            &docs,
            vec![
                doc! {"$group": {"_id": "$team"}},
                doc! {"$match": {"_id": {"$exists": true}}},
                doc! {"$sort": {"_id": 1}},
            ],
        ),
        pipeline("optimize/match-does-not-pass-a-limit", &docs, vec![doc! {"$limit": 2}, doc! {"$match": {"b": 1}}]),
        pipeline("optimize/match-does-not-pass-a-skip", &docs, vec![doc! {"$skip": 1}, doc! {"$match": {"b": 1}}]),
        pipeline("optimize/match-passes-a-sort", &ties(6), vec![doc! {"$sort": {"k": 1}}, doc! {"$match": {"j": 1}}]),
        pipeline(
            "optimize/match-does-not-pass-a-top-k-sort",
            &ties(6),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$limit": 3}, doc! {"$match": {"j": 1}}],
        ),
        // A $skip moves ahead of projections, and a $limit up to the query layer: the projection
        // never computes the documents they drop.
        pipeline(
            "optimize/skip-moves-ahead-of-a-projection",
            &docs,
            vec![doc! {"$project": {"x": {"$divide": [1, "$a"]}}}, doc! {"$skip": 4}],
        ),
        pipeline(
            "optimize/limit-moves-ahead-of-a-projection",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$limit": 1}],
        ),
        pipeline(
            "optimize/limit-stops-at-an-unwind",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$unwind": "$tags"}, doc! {"$limit": 1}],
        ),
        pipeline(
            "optimize/limit-after-a-skip-after-a-projection",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$skip": 2}, doc! {"$limit": 2}],
        ),
        // The leading $match, $skip and $limit go to the query layer, which stops reading once it
        // has the documents they keep: an $expr that would fail on a later document never runs on
        // it (a count is such a pipeline, with a $group).
        pipeline(
            "optimize/a-limit-stops-the-match-before-a-document-that-fails",
            &sized,
            vec![doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}}, doc! {"$limit": 2}],
        ),
        pipeline(
            "optimize/a-skip-and-a-limit-stop-a-count-before-a-document-that-fails",
            &sized,
            vec![
                doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}},
                doc! {"$skip": 1},
                doc! {"$limit": 1},
                doc! {"$group": {"_id": 1, "n": {"$sum": 1}}},
            ],
        ),
        pipeline(
            "optimize/a-larger-limit-reaches-a-document-that-fails",
            &sized,
            vec![doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}}, doc! {"$limit": 3}],
        ),
        // A $skip past the $limit before it leaves nothing, and the query layer then reads nothing,
        // not even a document the limit keeps that would fail; a $sort before them still sorts,
        // and fails as the sort does.
        pipeline(
            "optimize/a-skip-past-the-limit-never-reads-a-document-that-fails",
            &sized,
            vec![doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}}, doc! {"$limit": 3}, doc! {"$skip": 5}],
        ),
        pipeline(
            "optimize/a-skip-past-the-limit-reads-no-further",
            &sized,
            vec![doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}}, doc! {"$limit": 2}, doc! {"$skip": 5}],
        ),
        pipeline(
            "optimize/a-skip-past-a-sorts-limit-still-sorts",
            &[doc! {"_id": 1, "a": [1, 2], "b": [3, 4]}, doc! {"_id": 2, "a": 1, "b": 1}],
            vec![doc! {"$sort": {"a": 1, "b": 1}}, doc! {"$limit": 2}, doc! {"$skip": 5}],
        ),
        // Consecutive $match stages join into one $and of their predicates, however many.
        pipeline("optimize/a-thousand-matches-join", &docs, vec![doc! {"$match": {"a": {"$gte": 0}}}; 1000]),
        pipeline(
            "optimize/matches-of-several-fields-and-ands-join",
            &docs,
            vec![doc! {"$match": {"a": {"$gte": 0}, "$and": [{"_id": {"$gte": 0}}, {}]}}; 700],
        ),
        // A $sort takes in the $limit after it: equal keys land where a top-k sort puts them.
        pipeline("optimize/top-k-sort", &ties(12), vec![doc! {"$sort": {"k": 1}}, doc! {"$limit": 5}]),
        pipeline(
            "optimize/top-k-sort-counts-skips",
            &ties(12),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$skip": 3}, doc! {"$limit": 4}],
        ),
        pipeline(
            "optimize/top-k-sort-through-a-projection",
            &ties(12),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$project": {"k": 1}}, doc! {"$limit": 4}],
        ),
        pipeline("optimize/full-sort", &ties(12), vec![doc! {"$sort": {"k": 1}}]),
        pipeline(
            "optimize/second-sort-replaces-the-first",
            &ties(12),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$sort": {"j": 1}}],
        ),
        pipeline(
            "optimize/sorts-with-the-same-keys-merge",
            &ties(12),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$limit": 6}, doc! {"$sort": {"k": 1}}, doc! {"$limit": 4}],
        ),
        pipeline(
            "optimize/sort-with-a-limit-stays-before-another",
            &ties(12),
            vec![doc! {"$sort": {"k": 1}}, doc! {"$limit": 6}, doc! {"$sort": {"j": 1}}],
        ),
        pipeline(
            "optimize/sort-moves-ahead-of-unwind",
            &ties(6),
            vec![doc! {"$unwind": "$arr"}, doc! {"$sort": {"k": 1}}],
        ),
        pipeline(
            "optimize/sort-on-unwound-path-stays",
            &ties(6),
            vec![doc! {"$unwind": "$arr"}, doc! {"$sort": {"arr": 1}}],
        ),
        pipeline(
            "optimize/top-k-sort-and-unwind",
            &ties(6),
            vec![doc! {"$unwind": "$arr"}, doc! {"$sort": {"k": 1}}, doc! {"$limit": 3}],
        ),
        pipeline(
            "optimize/limit-copied-ahead-of-a-preserving-unwind",
            &docs,
            vec![
                doc! {"$set": {"x": {"$divide": [1, "$a"]}}},
                doc! {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": true}},
                doc! {"$limit": 1},
            ],
        ),
        // Expressions are folded before the pipeline runs.
        pipeline(
            "optimize/constant-error-fails-before-running",
            &[],
            vec![doc! {"$project": {"x": {"$divide": [1, 0]}}}],
        ),
        pipeline(
            "optimize/constant-error-in-a-later-stage-first",
            &docs,
            vec![doc! {"$project": {"x": {"$divide": [1, "$a"]}}}, doc! {"$set": {"y": {"$divide": [1, 0]}}}],
        ),
        // Errors of running are reported in the order documents reach the stages.
        pipeline(
            "run/first-failing-document-wins",
            &docs,
            vec![doc! {"$set": {"x": {"$divide": [1, "$a"]}}}, doc! {"$set": {"y": {"$add": ["$name", 1]}}}],
        ),
        pipeline(
            "run/sort-reads-everything-first",
            &docs,
            vec![
                doc! {"$set": {"x": {"$divide": [1, "$a"]}}},
                doc! {"$sort": {"score": 1}},
                doc! {"$set": {"y": {"$add": ["$name", 1]}}},
            ],
        ),
        // A $sort makes each document's key as the document arrives.
        pipeline(
            "run/sort-key-fails-before-a-later-document-fails",
            &[doc! {"_id": 1, "x": [1, 2], "y": [3, 4]}, doc! {"_id": 2, "a": 0}],
            vec![doc! {"$set": {"q": {"$divide": [1, "$a"]}}}, doc! {"$sort": {"x": 1, "y": 1}}],
        ),
        pipeline(
            "run/document-fails-before-a-later-sort-key-fails",
            &[doc! {"_id": 1, "a": 0}, doc! {"_id": 2, "x": [1, 2], "y": [3, 4]}],
            vec![doc! {"$set": {"q": {"$divide": [1, "$a"]}}}, doc! {"$sort": {"x": 1, "y": 1}}],
        ),
        // The query layer reads one `_id` by its index and sorts nothing.
        pipeline(
            "query/id-equality-sorts-nothing",
            &[doc! {"_id": 1, "x": [1], "y": [2]}],
            vec![doc! {"$match": {"_id": 1}}, doc! {"$sort": {"x": 1, "y": 1}}],
        ),
        pipeline(
            "query/id-range-sorts",
            &[doc! {"_id": 1, "x": [1], "y": [2]}],
            vec![doc! {"$match": {"_id": {"$gte": 1}}}, doc! {"$sort": {"x": 1, "y": 1}}],
        ),
        // A $replaceRoot that fails prints the document it read: what the query layer fetched.
        pipeline("query/fetches-what-replace-root-reads", &docs, vec![doc! {"$replaceRoot": {"newRoot": "$a"}}]),
        pipeline(
            "query/fetches-what-the-stages-before-read",
            &docs,
            vec![doc! {"$set": {"x": "$score"}}, doc! {"$replaceRoot": {"newRoot": "$a"}}],
        ),
        pipeline(
            "query/fetches-nothing-for-a-constant",
            &docs,
            vec![doc! {"$replaceRoot": {"newRoot": {"$literal": 5}}}],
        ),
        pipeline("query/fetches-id-when-read", &docs, vec![doc! {"$replaceRoot": {"newRoot": "$_id"}}]),
        pipeline(
            "query/fetches-parents-of-paths",
            &[doc! {"_id": 1, "a": {"b": 1, "c": 2}, "d": 3}],
            vec![doc! {"$replaceRoot": {"newRoot": {"$add": ["$a.b", "$a"]}}}],
        ),
        pipeline(
            "query/fetches-whole-documents-for-root",
            &docs,
            vec![doc! {"$replaceRoot": {"newRoot": {"$cond": [{"$eq": ["$$ROOT", 1]}, {}, 1]}}}],
        ),
        pipeline(
            "query/match-paths-count",
            &docs,
            vec![
                doc! {"$sort": {"a": 1}},
                doc! {"$limit": 2},
                doc! {"$match": {"b": 1}},
                doc! {"$replaceRoot": {"newRoot": "$name"}},
            ],
        ),
        // The stages see only the fields they read (and the engine fetches no more when a stage
        // copies documents).
        pipeline(
            "query/fetch-keeps-the-id-of-an-inclusion",
            &wide(),
            vec![doc! {"$unwind": "$tags"}, doc! {"$project": {"tags": 1}}],
        ),
        pipeline(
            "query/fetch-without-the-id-of-an-inclusion",
            &wide(),
            vec![doc! {"$unwind": "$tags"}, doc! {"$project": {"tags": 1, "_id": 0}}],
        ),
        pipeline(
            "query/fetch-keeps-what-a-computed-field-reads",
            &wide(),
            vec![
                doc! {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": true}},
                doc! {"$project": {"_id": 0, "t": {"$concat": ["$tags", "-", "$name"]}}},
            ],
        ),
        pipeline(
            "query/fetch-keeps-what-is-read-after-a-set",
            &wide(),
            vec![
                doc! {"$set": {"x": "$a"}},
                doc! {"$group": {"_id": "$x", "s": {"$sum": "$b"}, "f": {"$push": "$c.d"}}},
                doc! {"$sort": {"_id": 1}},
            ],
        ),
        pipeline(
            "query/fetch-of-paths-through-arrays",
            &wide(),
            vec![
                doc! {"$set": {"n": 1}},
                doc! {"$group": {"_id": null, "s": {"$push": "$o.s"}, "q": {"$push": "$o.q"}}},
            ],
        ),
        pipeline(
            "query/fetch-after-an-exclusion",
            &wide(),
            vec![doc! {"$unset": "a"}, doc! {"$group": {"_id": "$a", "b": {"$push": "$b"}}}],
        ),
        pipeline(
            "query/fetch-nothing-before-a-count",
            &wide(),
            vec![doc! {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": true}}, doc! {"$count": "n"}],
        ),
        pipeline(
            "query/fetch-whole-documents-for-root-after-a-set",
            &wide(),
            vec![doc! {"$set": {"x": 1}}, doc! {"$group": {"_id": null, "docs": {"$push": "$$ROOT"}}}],
        ),
        pipeline(
            "query/fetch-with-an-unwind-index",
            &wide(),
            vec![
                doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "i"}},
                doc! {"$group": {"_id": "$i", "tags": {"$push": "$tags"}}},
                doc! {"$sort": {"_id": 1}},
            ],
        ),
    ];
    cases.extend(sorts_after_limits());
    cases.extend(expr_matches());
    cases.extend(results_depth());
    cases.extend(read_ahead());
    cases
}

/// A pipeline of `count` stages that each nest the document in `wrapper`.
fn nested(count: usize, wrapper: &Document) -> Vec<Document> {
    (0..count).map(|_| doc! {"$replaceWith": wrapper.clone()}).collect()
}

/// A document nested `levels` deep (the root included) in fields `a`.
fn deep_document(id: i32, levels: usize) -> Document {
    let mut inner = doc! {"x": 1};
    for _ in 2..levels {
        inner = doc! {"a": inner};
    }
    let mut document = doc! {"_id": id};
    document.insert("a", inner);
    document
}

/// The results a pipeline returns nest no deeper than the server converts to BSON: 200 levels,
/// the root included. The documents stages build are checked as they are returned; stored ones,
/// and parts of them, are returned as they are.
fn results_depth() -> Vec<Case> {
    let docs = vec![doc! {"_id": 1}, doc! {"_id": 2}];
    let wrap = doc! {"a": "$$ROOT"};
    let in_array = doc! {"a": ["$$ROOT"]};
    let deep = vec![deep_document(1, 150), doc! {"_id": 2}];
    let mut cases = vec![
        pipeline("results/nest-200-levels", &docs, nested(199, &wrap)),
        pipeline("results/may-not-nest-201-levels", &docs, nested(200, &wrap)),
        pipeline("results/arrays-count-as-levels", &docs, nested(99, &in_array)),
        pipeline("results/arrays-count-as-levels-past-200", &docs, nested(100, &in_array)),
        pipeline("results/stored-documents-count-in-what-stages-build", &deep, nested(50, &wrap)),
        pipeline("results/stored-documents-count-in-what-stages-build-past-200", &deep, nested(51, &wrap)),
        pipeline("results/a-stored-part-is-returned-as-it-is", &deep, vec![doc! {"$replaceWith": "$a"}]),
    ];
    let mut grouped = nested(198, &wrap);
    grouped.push(doc! {"$group": {"_id": null, "all": {"$push": "$$ROOT"}}});
    cases.push(pipeline("results/groups-are-checked-as-they-are-returned", &docs, grouped));
    let mut later = vec![doc! {"$set": {"deep": {"$eq": ["$_id", 2]}}}];
    later.extend(nested(200, &doc! {"$cond": ["$deep", {"deep": true, "a": "$$ROOT"}, "$$ROOT"]}));
    cases.push(pipeline("results/only-the-documents-too-deep-fail", &[doc! {"_id": 1}], later.clone()));
    cases.push(pipeline("results/the-first-document-too-deep-fails", &docs, later));
    cases
}

/// The stages the query layer does not run read its documents ahead, in batches: an error of the
/// query layer comes before the errors later stages meet with the documents before it in its
/// batch. MongoDB 7.0 reads 4 MiB at a time; 8.0 reads 32 documents, then 64, 128, ...
fn read_ahead() -> Vec<Case> {
    // A `$match` of the query layer fails on the document `query` (dividing by zero), a `$set`
    // after it on `stage` (adding a string).
    let failing = |count: i32, query: i32, stage: i32| -> Vec<Document> {
        (0..count)
            .map(|id| {
                let w = if id == stage { Bson::from("x") } else { Bson::from(1) };
                doc! {"_id": id, "z": i32::from(id != query), "w": w}
            })
            .collect()
    };
    let stages = vec![
        doc! {"$match": {"$expr": {"$gt": [{"$divide": [1, "$z"]}, 0]}}},
        doc! {"$set": {"v": {"$add": [1, "$w"]}}},
    ];
    vec![
        pipeline("read-ahead/query-errors-come-before-later-stages-errors", &failing(10, 5, 2), stages.clone()),
        pipeline("read-ahead/later-stages-errors-of-documents-read-before", &failing(40, 35, 2), stages.clone()),
        pipeline("read-ahead/the-second-batch-is-read-after-the-first", &failing(100, 90, 40), stages.clone()),
        pipeline("read-ahead/the-third-batch-is-read-after-the-second", &failing(150, 120, 95), stages),
        // Without stages after it, the query layer's documents are returned as they are read.
        pipeline(
            "read-ahead/not-without-later-stages",
            &failing(10, 5, 2),
            vec![doc! {"$match": {"$expr": {"$gt": [{"$divide": [1, "$z"]}, {"$add": [-1, "$w"]}]}}}],
        ),
    ]
}

/// `$match` with `$expr`: where the optimizer moves it, its errors, and the engine that runs it.
fn expr_matches() -> Vec<Case> {
    let docs = vec![
        doc! {"_id": 1, "a": 1, "b": 2, "list": [1, 5, 9]},
        doc! {"_id": 2, "a": 3, "b": 2, "list": []},
        doc! {"_id": 3, "a": 5, "b": 9, "list": "x"},
    ];
    let greater = doc! {"$match": {"$expr": {"$gt": ["$a", "$b"]}}};
    vec![
        pipeline("expr/match", &docs, vec![greater.clone(), doc! {"$project": {"a": 1}}]),
        pipeline(
            "expr/match-after-a-stage-that-changes-what-it-reads",
            &docs,
            vec![doc! {"$set": {"a": {"$multiply": ["$a", 10]}}}, greater.clone()],
        ),
        pipeline(
            "expr/match-after-a-stage-that-renames-what-it-reads",
            &docs,
            vec![doc! {"$project": {"a": "$b", "b": "$a"}}, greater.clone()],
        ),
        pipeline(
            "expr/match-after-a-stage-that-changes-something-else",
            &docs,
            vec![doc! {"$set": {"c": {"$size": "$list"}}}, greater.clone()],
        ),
        pipeline(
            "expr/match-reading-root-after-a-stage",
            &docs,
            vec![doc! {"$set": {"c": 1}}, doc! {"$match": {"$expr": {"$eq": [{"$type": "$$ROOT.c"}, "int"]}}}],
        ),
        pipeline("expr/an-error-while-it-runs", &docs, vec![doc! {"$match": {"$expr": {"$add": ["$list", 1]}}}]),
        pipeline(
            "expr/a-constant-error-fails-the-optimizer",
            &docs,
            vec![doc! {"$match": {"$expr": {"$divide": [1, 0]}}}],
        ),
        pipeline(
            "expr/a-later-stage-that-does-not-parse-comes-first",
            &docs,
            vec![doc! {"$match": {"$expr": {"$divide": [1, 0]}}}, doc! {"$nope": 1}],
        ),
    ]
}

/// `$match` with `$expr` before a `$group`: MongoDB 8.0 runs both in its slot-based engine when
/// it compiles the expressions of both.
fn expr_slots() -> Vec<Case> {
    let docs = vec![
        doc! {"_id": 1, "a": 1, "b": 2, "list": [1, 5, 9]},
        doc! {"_id": 2, "a": 3, "b": 2, "list": []},
        doc! {"_id": 3, "a": 5, "b": 9, "list": "x"},
    ];
    let count = doc! {"$group": {"_id": null, "n": {"$sum": 1}}};
    vec![
        slot(
            "expr/a-match-before-a-group-runs-in-the-slot-engine",
            &docs,
            vec![doc! {"$match": {"$expr": {"$add": ["$list", 1]}}}, count.clone()],
        ),
        slot(
            "expr/a-match-before-a-group-counts",
            &docs,
            vec![doc! {"$match": {"$expr": {"$gt": ["$a", "$b"]}}}, count.clone()],
        ),
        slot(
            "expr/an-expression-the-slot-engine-does-not-compile-keeps-the-classic-engine",
            &docs,
            vec![
                doc! {"$match": {"$expr": {"$and": [{"$add": ["$list", 1]}, {"$size": {"$ifNull": ["$nope", []]}}]}}},
                count,
            ],
        ),
    ]
}

/// Sorts whose limits move: the same documents in every order the optimizer can make.
fn sorts_after_limits() -> Vec<Case> {
    let docs = ties(20);
    vec![
        pipeline("optimize/top-k-of-twenty", &docs, vec![doc! {"$sort": {"k": -1}}, doc! {"$limit": 7}]),
        pipeline(
            "optimize/skip-past-top-k",
            &docs,
            vec![doc! {"$sort": {"k": -1}}, doc! {"$limit": 7}, doc! {"$skip": 9}],
        ),
        pipeline(
            "optimize/skip-inside-top-k",
            &docs,
            vec![doc! {"$sort": {"k": -1}}, doc! {"$limit": 7}, doc! {"$skip": 4}],
        ),
        pipeline(
            "optimize/match-then-top-k",
            &docs,
            vec![doc! {"$match": {"j": 0}}, doc! {"$sort": {"k": 1}}, doc! {"$limit": 3}],
        ),
    ]
}

/// What each stage does.
pub fn stages() -> Vec<Case> {
    let docs = people();
    vec![
        // $project, $unset, $set and $addFields.
        stage("project/not-an-object", &docs, vec![doc! {"$project": 1}]),
        stage("project/empty", &docs, vec![doc! {"$project": {}}]),
        stage("project/inclusion", &docs, vec![doc! {"$project": {"name": 1, "tags": 1}}]),
        stage("project/exclusion", &docs, vec![doc! {"$project": {"name": 0, "_id": 0}}]),
        stage(
            "project/computed",
            &docs,
            vec![doc! {"$project": {"_id": 0, "n": {"$toUpper": "$name"}, "s": "$score"}}],
        ),
        stage("project/mixed-is-refused", &docs, vec![doc! {"$project": {"a": 1, "b": 0}}]),
        stage("project/positional-is-refused", &docs, vec![doc! {"$project": {"tags.$": 1}}]),
        stage("unset/one-field", &docs, vec![doc! {"$unset": "tags"}]),
        stage("unset/fields", &docs, vec![doc! {"$unset": ["tags", "score", "_id"]}]),
        stage("unset/not-a-string", &docs, vec![doc! {"$unset": 1}]),
        stage("unset/empty-array", &docs, vec![doc! {"$unset": []}]),
        stage("unset/array-of-other-values", &docs, vec![doc! {"$unset": ["a", 1]}]),
        stage("unset/dollar-path", &docs, vec![doc! {"$unset": "$a"}]),
        stage("set/not-an-object", &docs, vec![doc! {"$set": 1}]),
        stage("add-fields/not-an-object", &docs, vec![doc! {"$addFields": []}]),
        stage("set/empty", &docs, vec![doc! {"$set": {}}]),
        stage("set/adds-at-the-end", &docs, vec![doc! {"$set": {"z": 1, "a": "$score"}}]),
        stage("set/nested", &docs, vec![doc! {"$set": {"o.p": 1, "name.q": 2}}]),
        stage("add-fields/remove", &docs, vec![doc! {"$addFields": {"name": "$$REMOVE"}}]),
        stage("add-fields/dollar-name", &docs, vec![doc! {"$addFields": {"$x": 1}}]),
        // A field a stage removes from a document it changed comes back in its place; from a
        // stored document, at the end.
        stage("set/after-unset-of-stored", &docs, vec![doc! {"$unset": "name"}, doc! {"$set": {"name": 1}}]),
        stage(
            "set/after-unset-of-changed",
            &docs,
            vec![doc! {"$set": {"x": 1}}, doc! {"$unset": "name"}, doc! {"$set": {"name": 1}}],
        ),
        stage("set/after-remove", &docs, vec![doc! {"$set": {"name": "$$REMOVE"}}, doc! {"$set": {"name": 2}}]),
        // $replaceRoot and $replaceWith.
        stage("replace-root/not-an-object", &docs, vec![doc! {"$replaceRoot": 1}]),
        stage("replace-root/missing-new-root", &docs, vec![doc! {"$replaceRoot": {}}]),
        stage("replace-root/unknown-field", &docs, vec![doc! {"$replaceRoot": {"newRoot": "$a", "x": 1}}]),
        stage("replace-root/unknown-field-first", &docs, vec![doc! {"$replaceRoot": {"x": 1, "newRoot": "$a"}}]),
        stage("replace-root/bad-expression", &docs, vec![doc! {"$replaceRoot": {"newRoot": {"$nope": 1}}}]),
        stage(
            "replace-root/sub-document",
            &[doc! {"_id": 1, "o": {"x": 1, "y": [1]}}, doc! {"_id": 2, "o": {}}],
            vec![doc! {"$replaceRoot": {"newRoot": "$o"}}],
        ),
        stage("replace-root/missing-value", &docs, vec![doc! {"$replaceRoot": {"newRoot": "$nope"}}]),
        stage(
            "replace-root/array-value",
            &docs,
            vec![doc! {"$match": {"_id": 1}}, doc! {"$replaceRoot": {"newRoot": "$tags"}}],
        ),
        stage(
            "replace-root/object-expression",
            &docs,
            vec![doc! {"$replaceRoot": {"newRoot": {"n": "$name", "t": "$team", "m": "$missing"}}}],
        ),
        stage("replace-root/root", &docs, vec![doc! {"$replaceRoot": {"newRoot": "$$ROOT"}}]),
        stage("replace-with/value", &docs, vec![doc! {"$replaceWith": {"n": "$name"}}]),
        stage("replace-with/not-an-object", &docs, vec![doc! {"$replaceWith": "$name"}]),
        stage(
            "replace-with/after-a-change",
            &docs,
            vec![doc! {"$set": {"x": {"y": 1}}}, doc! {"$unset": "name"}, doc! {"$replaceWith": "$score"}],
        ),
        // $unwind.
        stage("unwind/not-a-string-or-object", &docs, vec![doc! {"$unwind": 1}]),
        stage("unwind/without-dollar", &docs, vec![doc! {"$unwind": "tags"}]),
        stage("unwind/empty-path", &docs, vec![doc! {"$unwind": ""}]),
        stage("unwind/no-path", &docs, vec![doc! {"$unwind": {}}]),
        stage("unwind/path-not-a-string", &docs, vec![doc! {"$unwind": {"path": 1}}]),
        stage("unwind/unknown-option", &docs, vec![doc! {"$unwind": {"path": "$tags", "x": 1}}]),
        stage(
            "unwind/preserve-not-a-boolean",
            &docs,
            vec![doc! {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": 1}}],
        ),
        stage("unwind/index-not-a-string", &docs, vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": 1}}]),
        stage("unwind/index-empty", &docs, vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": ""}}]),
        stage("unwind/index-with-dollar", &docs, vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "$i"}}]),
        stage("unwind/bad-path", &docs, vec![doc! {"$unwind": "$a..b"}]),
        stage("unwind/dollar-part", &docs, vec![doc! {"$unwind": "$a.$b"}]),
        stage("unwind/string", &docs, vec![doc! {"$unwind": "$tags"}]),
        stage("unwind/document", &docs, vec![doc! {"$unwind": {"path": "$tags"}}]),
        stage(
            "unwind/preserving",
            &docs,
            vec![doc! {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": true}}],
        ),
        stage("unwind/with-index", &docs, vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "i"}}]),
        stage(
            "unwind/preserving-with-index",
            &docs,
            vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "i", "preserveNullAndEmptyArrays": true}}],
        ),
        stage(
            "unwind/index-replaces-a-field-in-place",
            &docs,
            vec![doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "name", "preserveNullAndEmptyArrays": true}}],
        ),
        stage(
            "unwind/nested-index",
            &docs,
            vec![
                doc! {"$unwind": {"path": "$tags", "includeArrayIndex": "name.i", "preserveNullAndEmptyArrays": true}},
            ],
        ),
        stage(
            "unwind/nested-path",
            &[
                doc! {"_id": 1, "a": {"b": [1, {"c": 2}, [3, 4]], "d": 1}},
                doc! {"_id": 2, "a": [{"b": [5]}]},
                doc! {"_id": 3, "a": {"b": Bson::Null}},
                doc! {"_id": 4, "a": {"b": 7}},
                doc! {"_id": 5, "a": 1},
            ],
            vec![doc! {"$unwind": {"path": "$a.b", "preserveNullAndEmptyArrays": true, "includeArrayIndex": "a.i"}}],
        ),
        stage(
            "unwind/twice",
            &[doc! {"_id": 1, "a": [[1, 2], [3]]}],
            vec![doc! {"$unwind": "$a"}, doc! {"$unwind": {"path": "$a", "includeArrayIndex": "i"}}],
        ),
        stage(
            "unwind/undefined-is-null",
            &[doc! {"_id": 1, "a": Bson::Undefined}, doc! {"_id": 2, "a": Bson::Null}],
            vec![doc! {"$unwind": {"path": "$a", "preserveNullAndEmptyArrays": true, "includeArrayIndex": "i"}}],
        ),
        stage(
            "unwind/empty-array-then-set",
            &[doc! {"_id": 1, "a": [], "b": 1}],
            vec![doc! {"$unwind": {"path": "$a", "preserveNullAndEmptyArrays": true}}, doc! {"$set": {"a": 1}}],
        ),
        // $count.
        stage("count/counts", &docs, vec![doc! {"$count": "n"}]),
        stage("count/after-match", &docs, vec![doc! {"$match": {"team": "x"}}, doc! {"$count": "n"}]),
        stage("count/nothing", &[], vec![doc! {"$count": "n"}]),
        stage("count/not-a-string", &docs, vec![doc! {"$count": 1}]),
        stage("count/empty", &docs, vec![doc! {"$count": ""}]),
        stage("count/dollar", &docs, vec![doc! {"$count": "$n"}]),
        stage("count/dot", &docs, vec![doc! {"$count": "a.b"}]),
        stage("count/id", &docs, vec![doc! {"$count": "_id"}]),
        stage("count/nul", &docs, vec![doc! {"$count": "a\0b"}]),
    ]
}

fn group(rule: &str, documents: &[Document], stages: Vec<Document>) -> Case {
    aggregate(format!("group/{rule}"), documents, stages)
}

/// Values that group together or apart.
fn keys() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "k": 1, "v": 1},
        doc! {"_id": 2, "k": 1.0, "v": 2},
        doc! {"_id": 3, "k": 1_i64, "v": 3.5},
        doc! {"_id": 4, "k": decimal("1.00"), "v": 4_i64},
        doc! {"_id": 5, "k": Bson::Null, "v": 5},
        doc! {"_id": 6, "v": 6},
        doc! {"_id": 7, "k": "1", "v": "x"},
        doc! {"_id": 8, "k": {"a": 1, "b": 2}, "v": [1]},
        doc! {"_id": 9, "k": {"b": 2, "a": 1}, "v": Bson::Null},
        doc! {"_id": 10, "k": [1, 2], "v": 10},
        doc! {"_id": 11, "k": [1, 2.0], "v": 11},
        doc! {"_id": 12, "k": -0.0, "v": 12},
        doc! {"_id": 13, "k": 0, "v": 13},
        doc! {"_id": 14, "k": f64::NAN, "v": 14},
        doc! {"_id": 15, "k": decimal("NaN"), "v": 15},
    ]
}

/// `$group`: what groups together and what the accumulators make.
pub fn groups() -> Vec<Case> {
    let docs = people();
    let sorted = doc! {"$sort": {"_id": 1}};
    let long = crate::expressions::long_string();
    let length = doc! {"$strLenBytes": {"$concat": ["$s", "$s", "x", "x"]}};
    vec![
        // MongoDB 8.0's slot-based engine makes a string of 16 MiB, which 7.0's group refuses.
        group("expression/a-string-of-16-mib-in-a-key", &long, vec![doc! {"$group": {"_id": length.clone()}}]),
        group(
            "expression/a-string-of-16-mib-in-an-accumulator",
            &long,
            vec![doc! {"$group": {"_id": null, "n": {"$max": length}}}],
        ),
        group("parse/not-an-object", &docs, vec![doc! {"$group": 1}]),
        group("parse/without-id", &docs, vec![doc! {"$group": {"n": {"$sum": 1}}}]),
        group("parse/inclusion-style-id", &docs, vec![doc! {"$group": {"_id": {"a": 1}}}]),
        group("parse/dotted-field", &docs, vec![doc! {"$group": {"_id": 1, "a.b": {"$sum": 1}}}]),
        group("parse/dollar-field", &docs, vec![doc! {"$group": {"_id": 1, "$a": {"$sum": 1}}}]),
        group("parse/accumulator-not-an-object", &docs, vec![doc! {"$group": {"_id": 1, "n": 1}}]),
        group("parse/two-accumulators", &docs, vec![doc! {"$group": {"_id": 1, "n": {"$sum": 1, "$avg": 1}}}]),
        group("parse/unknown-accumulator", &docs, vec![doc! {"$group": {"_id": 1, "n": {"$nope": 1}}}]),
        group("parse/expression-as-accumulator", &docs, vec![doc! {"$group": {"_id": 1, "n": {"$add": [1, 2]}}}]),
        group("parse/empty-accumulator", &docs, vec![doc! {"$group": {"_id": 1, "n": {}}}]),
        group("parse/bad-id-field-name", &docs, vec![doc! {"$group": {"_id": {"a.b": "$a"}}}]),
        group("parse/bad-id-expression", &docs, vec![doc! {"$group": {"_id": {"$nope": 1}}}]),
        group(
            "parse/unimplemented-accumulator",
            &docs,
            vec![doc! {"$group": {"_id": 1, "n": {"$topN": {"n": 1, "sortBy": {"a": 1}, "output": "$a"}}}}],
        )
        .refused(),
        group("id/null", &docs, vec![doc! {"$group": {"_id": Bson::Null, "n": {"$sum": 1}}}]),
        group("id/constant", &docs, vec![doc! {"$group": {"_id": "x", "n": {"$sum": 1}}}]),
        group("id/empty-object", &docs, vec![doc! {"$group": {"_id": {}, "n": {"$sum": 1}}}]),
        group("id/field", &docs, vec![doc! {"$group": {"_id": "$team", "n": {"$sum": 1}}}, sorted.clone()]),
        group(
            "id/numbers-of-every-type-are-one-group",
            &keys(),
            vec![doc! {"$group": {"_id": "$k", "ids": {"$push": "$_id"}}}, sorted.clone()],
        ),
        group(
            "id/fields",
            &docs,
            vec![doc! {"$group": {"_id": {"t": "$team", "b": "$b"}, "n": {"$sum": 1}}}, sorted.clone()],
        ),
        group(
            "id/one-field-with-missing-values",
            &docs,
            vec![doc! {"$group": {"_id": {"t": "$team"}, "n": {"$sum": 1}}}, sorted.clone()],
        ),
        group(
            "id/expression",
            &docs,
            vec![doc! {"$group": {"_id": {"$mod": ["$a", 2]}, "n": {"$sum": 1}}}, sorted.clone()],
        ),
        group("id/expression-error", &docs, vec![doc! {"$group": {"_id": {"$divide": [1, "$a"]}}}]),
        group(
            "accumulate/sum",
            &keys(),
            vec![doc! {"$group": {"_id": Bson::Null, "s": {"$sum": "$v"}, "c": {"$sum": 1}}}],
        ),
        group(
            "accumulate/sum-overflows-to-long-then-double",
            &[doc! {"_id": 1, "v": i32::MAX}, doc! {"_id": 2, "v": i32::MAX}, doc! {"_id": 3, "v": i64::MAX}],
            vec![
                doc! {"$group": {"_id": Bson::Null, "two": {"$sum": {"$cond": [{"$lt": ["$_id", 3]}, "$v", 0]}}, "all": {"$sum": "$v"}}},
            ],
        ),
        group(
            "accumulate/avg",
            &keys(),
            vec![doc! {"$group": {"_id": Bson::Null, "a": {"$avg": "$v"}, "none": {"$avg": "$nope"}}}],
        ),
        group(
            "accumulate/first-and-last",
            &docs,
            vec![doc! {"$group": {"_id": "$b", "f": {"$first": "$team"}, "l": {"$last": "$tags"}}}, sorted.clone()],
        ),
        group(
            "accumulate/min-and-max",
            &keys(),
            vec![
                doc! {"$group": {"_id": Bson::Null, "min": {"$min": "$k"}, "max": {"$max": "$k"}, "none": {"$max": "$nope"}}},
            ],
        ),
        group("accumulate/push", &docs, vec![doc! {"$group": {"_id": "$b", "p": {"$push": "$tags"}}}, sorted.clone()]),
        group(
            "accumulate/add-to-set-of-one",
            &docs,
            vec![doc! {"$group": {"_id": "$b", "s": {"$addToSet": "$b"}}}, sorted.clone()],
        ),
        group(
            "accumulate/merge-objects",
            &[
                doc! {"_id": 1, "g": 1, "o": {"a": 1, "b": 1}},
                doc! {"_id": 2, "g": 1, "o": {"b": 2, "c": 3}},
                doc! {"_id": 3, "g": 1},
                doc! {"_id": 4, "g": 2, "o": Bson::Null},
            ],
            vec![doc! {"$group": {"_id": "$g", "m": {"$mergeObjects": "$o"}}}, sorted.clone()],
        ),
        group(
            "accumulate/merge-objects-of-a-number",
            &[doc! {"_id": 1, "o": 5}],
            vec![doc! {"$group": {"_id": Bson::Null, "m": {"$mergeObjects": "$o"}}}],
        ),
        group(
            "accumulate/argument-error",
            &docs,
            vec![doc! {"$group": {"_id": Bson::Null, "s": {"$sum": {"$divide": [1, "$a"]}}}}],
        ),
        group(
            "accumulate/first-stops-reading-in-the-classic-engine",
            &docs,
            vec![
                doc! {"$sort": {"a": -1}},
                doc! {"$group": {"_id": Bson::Null, "f": {"$first": {"$divide": [1, "$a"]}}}},
            ],
        ),
        group(
            "accumulate/after-a-stage",
            &docs,
            vec![
                doc! {"$unwind": "$tags"},
                doc! {"$group": {"_id": "$tags", "who": {"$push": "$name"}, "n": {"$sum": 1}}},
                sorted.clone(),
            ],
        ),
        group("order/any", &docs, vec![doc! {"$group": {"_id": "$name"}}]).any_order(),
        group(
            "then/project",
            &docs,
            vec![
                doc! {"$group": {"_id": "$team", "n": {"$sum": 1}}},
                doc! {"$project": {"_id": 0, "team": "$_id", "n": 1}},
                doc! {"$sort": {"team": 1}},
            ],
        ),
    ]
}

fn lookup(rule: &str, documents: &[Document], stages: Vec<Document>) -> Case {
    aggregate(format!("lookup/{rule}"), documents, stages)
}

fn orders() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "item": "a", "qty": 2},
        doc! {"_id": 2, "item": ["b", "c"], "qty": 1},
        doc! {"_id": 3, "qty": 5},
        doc! {"_id": 4, "item": Bson::Null},
        doc! {"_id": 5, "item": "z"},
        doc! {"_id": 6, "item": regex("^a", "")},
        doc! {"_id": 7, "item": [{"x": "a"}, {"x": "b"}], "o": {"item": "c"}},
    ]
}

fn items() -> Vec<Document> {
    vec![
        doc! {"_id": 10, "sku": "c", "n": 1},
        doc! {"_id": 11, "sku": "a", "n": 2},
        doc! {"_id": 12, "sku": ["a", "b"], "n": 3},
        doc! {"_id": 13, "n": 4},
        doc! {"_id": 14, "sku": Bson::Null, "n": 5},
        doc! {"_id": 15, "sku": regex("^a", ""), "n": 6},
        doc! {"_id": 16, "sku": "A", "n": 7},
    ]
}

fn joined(local: &str, foreign: &str, as_path: &str) -> Document {
    doc! {"$lookup": {"from": "items", "localField": local, "foreignField": foreign, "as": as_path}}
}

/// `$lookup` in its equality form.
pub fn lookups() -> Vec<Case> {
    let docs = orders();
    let with_items = |case: Case| case.with_collection("items", &items());
    let mut cases = vec![
        lookup("parse/not-an-object", &docs, vec![doc! {"$lookup": 1}]),
        lookup(
            "parse/from-not-a-string",
            &docs,
            vec![doc! {"$lookup": {"from": 1, "as": "r", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/from-empty",
            &docs,
            vec![doc! {"$lookup": {"from": "", "as": "r", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/without-from-or-pipeline",
            &docs,
            vec![doc! {"$lookup": {"as": "r", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/without-as",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/empty-as",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/without-foreign-field",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "r", "localField": "a"}}],
        ),
        lookup(
            "parse/field-not-a-string",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "r", "localField": 1, "foreignField": "b"}}],
        ),
        lookup(
            "parse/unknown-argument",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "r", "localField": "a", "foreignField": "b", "x": 1}}],
        ),
        lookup(
            "parse/dollar-as",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "$r", "localField": "a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/dollar-local-field",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "r", "localField": "$a", "foreignField": "b"}}],
        ),
        lookup(
            "parse/let-without-pipeline",
            &docs,
            vec![doc! {"$lookup": {"from": "items", "as": "r", "localField": "a", "foreignField": "b", "let": {}}}],
        ),
        lookup("parse/pipeline", &docs, vec![doc! {"$lookup": {"from": "items", "as": "r", "pipeline": []}}]).refused(),
        with_items(lookup("joins/equal-values", &docs, vec![joined("item", "sku", "found")])),
        with_items(lookup(
            "joins/missing-local-is-null",
            &docs,
            vec![doc! {"$match": {"_id": {"$in": [3, 4]}}}, joined("item", "sku", "found")],
        )),
        with_items(lookup("joins/nested-as", &docs, vec![joined("item", "sku", "o.found")])),
        with_items(lookup("joins/as-replaces-a-field-in-place", &docs, vec![joined("item", "sku", "qty")])),
        with_items(lookup("joins/local-path-through-arrays", &docs, vec![joined("item.x", "sku", "found")])),
        with_items(lookup("joins/local-path-into-a-document", &docs, vec![joined("o.item", "sku", "found")])),
        with_items(lookup("joins/foreign-path-through-arrays", &docs, vec![joined("item", "sku.0", "found")])),
        lookup(
            "joins/collection-that-does-not-exist",
            &docs,
            vec![
                doc! {"$lookup": {"from": "nothing_here", "localField": "item", "foreignField": "sku", "as": "found"}},
            ],
        ),
        lookup(
            "joins/self",
            &docs,
            vec![
                doc! {"$lookup": {"from": "c", "localField": "item", "foreignField": "item", "as": "same"}},
                doc! {"$project": {"same._id": 1}},
            ],
        ),
        with_items(lookup("unwind/taken-in", &docs, vec![joined("item", "sku", "found"), doc! {"$unwind": "$found"}])),
        with_items(lookup(
            "unwind/taken-in-preserving-with-index",
            &docs,
            vec![
                joined("item", "sku", "found"),
                doc! {"$unwind": {"path": "$found", "preserveNullAndEmptyArrays": true, "includeArrayIndex": "i"}},
            ],
        )),
        with_items(lookup(
            "unwind/of-another-path",
            &docs,
            vec![joined("item", "sku", "found"), doc! {"$unwind": "$item"}],
        )),
        with_items(lookup(
            "sort/moves-ahead",
            &docs,
            vec![joined("item", "sku", "found"), doc! {"$sort": {"qty": -1}}],
        )),
        with_items(lookup(
            "sort/on-results-stays",
            &docs,
            vec![joined("item", "sku", "found"), doc! {"$sort": {"found.n": -1, "_id": 1}}],
        )),
        with_items(lookup(
            "match/on-other-fields-moves-ahead",
            &docs,
            vec![joined("item", "sku", "found"), doc! {"$match": {"qty": {"$gte": 2}}}],
        )),
        with_items(lookup(
            "match/on-results",
            &docs,
            vec![joined("item", "sku", "found"), doc! {"$match": {"found.n": 2}}],
        )),
    ];
    cases.extend(through_indexes());
    cases
}

/// Documents with values at `a` that an index of `foreignField` finds, or must not be asked
/// for: numbers of each type, arrays (with duplicates, nested, empty, with null), null and
/// missing values, a date, a document, a string and a regular expression.
fn joining() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": 1},
        doc! {"_id": 2, "a": 2.0},
        doc! {"_id": 3, "a": decimal("1")},
        doc! {"_id": 4, "a": [2, 1]},
        doc! {"_id": 5, "a": Bson::Null},
        doc! {"_id": 6},
        doc! {"_id": 7, "a": date(0)},
        doc! {"_id": 8, "a": [1, 1]},
        doc! {"_id": 9, "a": [[1]]},
        doc! {"_id": 10, "a": {"x": 1}},
        doc! {"_id": 11, "a": "1"},
        doc! {"_id": 12, "a": []},
        doc! {"_id": 13, "a": 3_i64},
        doc! {"_id": 14, "a": [2, Bson::Null]},
        doc! {"_id": 15, "a": regex("^1", "")},
        doc! {"_id": 16, "a": [regex("^1", ""), 2]},
        doc! {"_id": 17, "a": [{"b": 1}, {"b": [2, 3]}, {"c": 1}]},
        doc! {"_id": 18, "a": f64::NAN},
    ]
}

/// The documents [`joining`] joins with, at `k` and at the nested path `n.k`: a document with
/// `k` 2 comes first, so that the collection's order differs from the order of the keys.
fn keyed() -> Vec<Document> {
    vec![
        doc! {"_id": 20, "k": 2, "n": {"k": 2}},
        doc! {"_id": 21, "k": 1, "n": {"k": 1}},
        doc! {"_id": 22, "k": 1.0, "n": [{"k": 3}, {"k": 1.0}]},
        doc! {"_id": 23, "k": decimal("1.0"), "n": {"k": decimal("1")}},
        doc! {"_id": 24, "k": 1_i64},
        doc! {"_id": 25, "k": "1"},
        doc! {"_id": 26, "k": [1, 2, 1]},
        doc! {"_id": 27, "k": Bson::Null, "n": {"k": Bson::Null}},
        doc! {"_id": 28, "n": {}},
        doc! {"_id": 29, "k": [[1], 3]},
        doc! {"_id": 30, "k": date(0)},
        doc! {"_id": 31, "k": [Bson::Null, 2]},
        doc! {"_id": 32, "k": {"x": 1}},
        doc! {"_id": 33, "k": []},
        doc! {"_id": 34, "k": 3, "n": [{"k": [3, 1]}]},
        doc! {"_id": 35, "k": regex("^1", "")},
        doc! {"_id": 36, "k": f64::NAN},
        doc! {"_id": 37, "k": decimal("NaN")},
        doc! {"_id": 38, "k": 2_i64, "n": {"k": 2.0}},
    ]
}

/// A `$lookup` of `localField` in `keyed`, keeping only the `_id`s of what each document found.
fn keyed_lookup(local: &str, foreign: &str) -> Vec<Document> {
    vec![
        doc! {"$lookup": {"from": "keyed", "localField": local, "foreignField": foreign, "as": "found"}},
        doc! {"$project": {"found": "$found._id"}},
    ]
}

/// [`keyed_lookup`], with one document for each match, sorted: a server that reads through an
/// index returns the matches of several values in the order it probes the index for them (and
/// those of one value in the order of the index's keys), where the in-memory MongoDB returns them
/// in the collection's order, as a server does without an index.
fn keyed_matches(local: &str, foreign: &str) -> Vec<Document> {
    vec![
        doc! {"$lookup": {"from": "keyed", "localField": local, "foreignField": foreign, "as": "found"}},
        doc! {"$unwind": {"path": "$found", "preserveNullAndEmptyArrays": true}},
        doc! {"$project": {"found": "$found._id"}},
        doc! {"$sort": {"_id": 1, "found": 1}},
    ]
}

/// `$lookup` in its equality form reads the other collection through the index of `_id`, or one
/// whose first key is `foreignField`, when one finds the values it joins with exactly (no null,
/// array or regular expression): it finds the same documents as it does without one, in the
/// collection's order.
fn through_indexes() -> Vec<Case> {
    let docs = joining();
    let joined = |rule: &str, local: &str, foreign: &str| {
        lookup(rule, &docs, keyed_matches(local, foreign)).with_collection("keyed", &keyed())
    };
    // The documents with one value at `a` (or none), which a server finds through an index of one
    // key in the collection's order too.
    let one_value = doc! {"$match": {"a": {"$not": {"$type": "array"}}}};
    let in_order = |rule: &str, foreign: &str| {
        let mut stages = vec![one_value.clone()];
        stages.extend(keyed_lookup("a", foreign));
        lookup(rule, &docs, stages).with_collection("keyed", &keyed())
    };
    let ids: Vec<Document> = joining()
        .into_iter()
        .map(|mut document| {
            let id = document.get("_id").cloned().unwrap_or(Bson::Null);
            document.insert("_id", Bson::Int32(id.as_i32().unwrap_or(0) + 100));
            document.insert("ref", document.get("a").cloned().unwrap_or(Bson::Null));
            document.remove("a");
            document
        })
        .collect();
    // One document for each value an index of `_id` can hold (no arrays, null or regular
    // expressions; 1 and 1.0 are the same key), in another order than their keys'.
    let by_id = vec![
        doc! {"_id": 2_i64},
        doc! {"_id": 1.0},
        doc! {"_id": "1"},
        doc! {"_id": date(0)},
        doc! {"_id": {"x": 1}},
        doc! {"_id": 3},
        doc! {"_id": f64::NAN},
    ];
    vec![
        lookup("indexed/without-an-index", &docs, keyed_lookup("a", "k"))
            .with_collection("keyed", &keyed())
            .in_memory(),
        in_order("indexed/one-value-in-the-collections-order", "k").with_index_of("keyed", doc! {"k": 1}, doc! {}),
        in_order("indexed/one-value-of-a-nested-field-in-the-collections-order", "n.k").with_index_of(
            "keyed",
            doc! {"n.k": -1},
            doc! {},
        ),
        joined("indexed/foreign-field", "a", "k").with_index_of("keyed", doc! {"k": 1}, doc! {}),
        joined("indexed/foreign-field-descending", "a", "k").with_index_of("keyed", doc! {"k": -1}, doc! {}),
        joined("indexed/first-of-a-compound-index", "a", "k").with_index_of("keyed", doc! {"k": 1, "n": 1}, doc! {}),
        joined("indexed/second-of-a-compound-index", "a", "k").with_index_of("keyed", doc! {"n.k": 1, "k": 1}, doc! {}),
        joined("indexed/sparse", "a", "k").with_index_of("keyed", doc! {"k": 1}, doc! {"sparse": true}),
        joined("indexed/partial", "a", "k").with_index_of(
            "keyed",
            doc! {"k": 1},
            doc! {"partialFilterExpression": {"k": {"$gt": 1}}},
        ),
        joined("indexed/hidden", "a", "k").with_index_of("keyed", doc! {"k": 1}, doc! {"hidden": true}),
        joined("indexed/of-another-collation", "a", "k").with_index_of(
            "keyed",
            doc! {"k": 1},
            doc! {"collation": {"locale": "en", "strength": 2}},
        ),
        joined("indexed/nested-foreign-field", "a", "n.k").with_index_of("keyed", doc! {"n.k": 1}, doc! {}),
        joined("indexed/nested-local-field", "a.b", "k").with_index_of("keyed", doc! {"k": 1}, doc! {}),
        joined("indexed/local-field-by-position", "a.1", "k").with_index_of("keyed", doc! {"k": 1}, doc! {}),
        joined("indexed/foreign-field-by-position", "a", "k.0").with_index_of("keyed", doc! {"k.0": 1}, doc! {}),
        lookup(
            "indexed/of-the-collection-itself",
            &docs,
            vec![
                doc! {"$lookup": {"from": "c", "localField": "a", "foreignField": "a", "as": "found"}},
                doc! {"$unwind": {"path": "$found", "preserveNullAndEmptyArrays": true}},
                doc! {"$project": {"found": "$found._id"}},
                doc! {"$sort": {"_id": 1, "found": 1}},
            ],
        )
        .with_index(doc! {"a": 1}, doc! {}),
        lookup(
            "indexed/by-id",
            &ids,
            vec![
                doc! {"$lookup": {"from": "keyed", "localField": "ref", "foreignField": "_id", "as": "found"}},
                doc! {"$unwind": {"path": "$found", "preserveNullAndEmptyArrays": true}},
                doc! {"$project": {"found": "$found._id"}},
                doc! {"$sort": {"_id": 1, "found": 1}},
            ],
        )
        .with_collection("keyed", &by_id)
        .in_memory(),
    ]
}

fn slot(rule: &str, documents: &[Document], stages: Vec<Document>) -> Case {
    aggregate(format!("slots/{rule}"), documents, stages)
}

/// A document of values MongoDB 8.0's slot-based engine answers differently.
fn odd_values() -> Vec<Document> {
    vec![doc! {
        "_id": 1,
        "a": 1,
        "s": "x",
        "n": Bson::Null,
        "z": 0,
        "imin": i32::MIN,
        "lmin": i64::MIN,
        "d": DateTime::from_millis(0),
        "latest": DateTime::from_millis(i64::MAX),
        "before": DateTime::from_millis(-1),
        "year10000": DateTime::from_millis(253_402_300_800_000),
        "t": Timestamp { time: 5, increment: 1 },
        "arr": [1, 2],
        "mk": Bson::MinKey,
    }]
}

/// A `$group` of the documents by an expression: at the front of the pipeline, MongoDB 8.0's
/// slot-based engine runs it.
fn by(expression: impl Into<Bson>) -> Document {
    doc! {"$group": {"_id": expression.into()}}
}

/// `$add` of `count` arguments: `$a`, then `last`.
fn many(operator: &str, count: usize, last: &str) -> Document {
    let mut arguments: Vec<Bson> = (1..count).map(|_| Bson::from("$a")).collect();
    arguments.push(Bson::from(last));
    doc! {operator: arguments}
}

/// MongoDB 8.0's slot-based engine, which runs the `$group` and `$lookup` stages at the front of
/// a pipeline when it compiles every expression parsed up to them: its answers (MongoDB 7.0 and
/// the classic engine give the others), and what keeps a pipeline in the classic engine.
pub fn slots() -> Vec<Case> {
    let mut cases = expr_slots();
    cases.extend(slots_of_groups());
    cases
}

fn slots_of_groups() -> Vec<Case> {
    let docs = odd_values();
    let null_and_text = doc! {"$add": ["$s", "$n"]};
    let one = |rule: &str, expression: Document| slot(rule, &docs, vec![by(expression)]);
    let with_items = |case: Case| case.with_collection("items", &[doc! {"_id": 1, "k": 1}]);
    vec![
        // Answers that differ.
        one("add-is-null-before-it-checks-types", null_and_text.clone()),
        one("multiply-is-null-before-it-checks-types", doc! {"$multiply": ["$s", "$n"]}),
        one("concat-is-null-before-it-checks-types", doc! {"$concat": ["$s", "$a", "$n"]}),
        one("concat-arrays-is-null-before-it-checks-types", doc! {"$concatArrays": ["$a", "$n"]}),
        one("arguments-evaluate-last-first", doc! {"$add": [{"$divide": [1, "$z"]}, {"$mod": [1, "$z"]}]}),
        one("concat-arguments-evaluate-last-first", doc! {"$concat": [{"$toUpper": "$arr"}, {"$divide": [1, "$z"]}]}),
        one("add-widens-at-each-step", doc! {"$add": ["$imin", -1, 1]}),
        one("multiply-widens-at-each-step", doc! {"$multiply": ["$imin", -1, -1]}),
        one("dates-that-differ-by-more-than-a-long-overflow", doc! {"$subtract": ["$latest", "$before"]}),
        one("a-number-and-a-date-add-up-to-a-date", doc! {"$add": [1.5, "$d", 2]}),
        one("missing-is-below-min-key", doc! {"$lt": ["$nope", "$mk"]}),
        one("missing-compares-below-min-key", doc! {"$cmp": ["$nope", "$mk"]}),
        one("to-upper-of-a-timestamp", doc! {"$toUpper": "$t"}),
        one("to-lower-of-a-date-it-cannot-print", doc! {"$toLower": "$year10000"}),
        one("add-of-100-arguments-refuses-null", many("$add", 100, "$n")),
        one("add-of-100-arguments-with-two-dates", {
            let mut add = many("$add", 100, "$d");
            if let Ok(arguments) = add.get_array_mut("$add") {
                arguments[0] = Bson::from("$d");
            }
            add
        }),
        one("multiply-of-100-arguments-refuses-null", many("$multiply", 100, "$n")),
        one("add-of-99-arguments-is-null", many("$add", 99, "$n")),
        // Errors of its own.
        one("error-add", doc! {"$add": ["$s", 1]}),
        one("error-add-two-dates", doc! {"$add": ["$d", "$d"]}),
        one("error-add-types-before-dates", doc! {"$add": ["$d", "$d", "$s"]}),
        one("error-subtract", doc! {"$subtract": ["$a", "$d"]}),
        one("error-multiply", doc! {"$multiply": ["$d", 1]}),
        one("error-divide", doc! {"$divide": ["$d", 1]}),
        one("error-divide-by-zero", doc! {"$divide": ["$a", "$z"]}),
        one("error-mod", doc! {"$mod": ["$s", 2]}),
        one("error-mod-by-zero", doc! {"$mod": ["$a", "$z"]}),
        one("error-abs", doc! {"$abs": "$s"}),
        one("error-abs-of-the-least-long", doc! {"$abs": "$lmin"}),
        one("error-ceil", doc! {"$ceil": "$s"}),
        one("error-floor", doc! {"$floor": "$s"}),
        one("error-switch", doc! {"$switch": {"branches": [{"case": "$n", "then": 1}]}}),
        one("error-concat", doc! {"$concat": ["$s", "$a"]}),
        one("error-concat-arrays", doc! {"$concatArrays": ["$arr", "$a"]}),
        one("error-to-upper", doc! {"$toUpper": "$arr"}),
        one("error-str-len-bytes", doc! {"$strLenBytes": "$n"}),
        one("error-reverse-array", doc! {"$reverseArray": "$s"}),
        one("error-object-to-array", doc! {"$objectToArray": "$s"}),
        one("object-to-array-of-null-is-null", doc! {"$objectToArray": "$n"}),
        // Accumulators.
        slot(
            "min-and-max-keep-the-last-of-equal-values",
            &[
                doc! {"_id": 1, "x": 1},
                doc! {"_id": 2, "x": 1.0},
                doc! {"_id": 3, "x": 1_i64},
                doc! {"_id": 4, "x": decimal("1.0")},
            ],
            vec![doc! {"$group": {"_id": Bson::Null, "min": {"$min": "$x"}, "max": {"$max": "$x"}}}],
        ),
        slot(
            "first-reads-every-document",
            &[doc! {"_id": 1, "z": 1}, doc! {"_id": 2, "z": 0}],
            vec![doc! {"$group": {"_id": Bson::Null, "f": {"$first": {"$divide": [1, "$z"]}}}}],
        ),
        slot(
            "sum-of-a-constant-adds-in-double-double",
            &ties(10),
            vec![doc! {"$group": {"_id": Bson::Null, "s": {"$sum": 0.1}}}],
        ),
        // What keeps a pipeline in the classic engine.
        slot(
            "a-set-before-the-group-keeps-it-classic",
            &ties(10),
            vec![doc! {"$set": {"k": 1}}, doc! {"$group": {"_id": Bson::Null, "s": {"$sum": 0.1}}}],
        ),
        slot(
            "an-expression-it-does-not-compile-before-the-group",
            &docs,
            vec![doc! {"$project": {"s": 1, "n": 1, "size": {"$size": "$arr"}}}, by(null_and_text.clone())],
        ),
        slot(
            "an-object-to-array-before-the-group",
            &docs,
            vec![doc! {"$project": {"s": 1, "n": 1, "o": {"$objectToArray": "$$ROOT"}}}, by(null_and_text.clone())],
        ),
        slot(
            "an-expression-it-does-not-compile-after-the-group",
            &docs,
            vec![by(null_and_text.clone()), doc! {"$project": {"t": {"$type": "$_id"}}}],
        ),
        slot(
            "an-expression-it-does-not-compile-in-the-group",
            &docs,
            vec![doc! {"$group": {"_id": null_and_text.clone(), "f": {"$first": {"$size": "$arr"}}}}],
        ),
        slot("a-leading-projection-runs-in-it", &docs, vec![doc! {"$project": {"v": null_and_text.clone()}}, by("$v")]),
        slot(
            "a-computing-projection-after-a-limit-keeps-it-classic",
            &docs,
            vec![doc! {"$limit": 5}, doc! {"$project": {"v": null_and_text.clone()}}, by("$v")],
        ),
        slot(
            "a-plain-projection-after-a-limit-runs-in-it",
            &docs,
            vec![doc! {"$limit": 5}, doc! {"$project": {"s": 1, "n": 1}}, by(null_and_text.clone())],
        ),
        slot("a-read-of-one-id-keeps-it-classic", &docs, vec![doc! {"$match": {"_id": 1}}, by(null_and_text.clone())]),
        slot(
            "a-read-of-ids-runs-in-it",
            &docs,
            vec![doc! {"$match": {"_id": {"$in": [1]}}}, by(null_and_text.clone())],
        ),
        slot(
            "a-sort-by-a-position-keeps-it-classic",
            &docs,
            vec![doc! {"$sort": {"arr.0": 1}}, by(null_and_text.clone())],
        ),
        slot("a-sort-by-a-field-runs-in-it", &docs, vec![doc! {"$sort": {"a": 1}}, by(null_and_text.clone())]),
        slot(
            "an-and-the-optimizer-shortens-keeps-it-classic",
            &docs,
            vec![by(doc! {"$and": [true, null_and_text.clone()]})],
        ),
        slot("an-and-of-two-runs-in-it", &docs, vec![by(doc! {"$and": ["$a", null_and_text.clone()]})]),
        slot(
            "a-group-after-a-classic-group-is-classic",
            &docs,
            vec![
                doc! {"$group": {"_id": {"$size": "$arr"}, "s": {"$first": "$s"}, "n": {"$first": "$n"}}},
                by(null_and_text.clone()),
            ],
        ),
        slot(
            "two-groups-run-in-it",
            &docs,
            vec![doc! {"$group": {"_id": "$s", "n": {"$first": "$n"}}}, by(doc! {"$add": ["$_id", "$n"]})],
        ),
        with_items(slot(
            "a-group-after-a-lookup-runs-in-it",
            &docs,
            vec![
                doc! {"$lookup": {"from": "items", "localField": "a", "foreignField": "k", "as": "j"}},
                by(null_and_text.clone()),
            ],
        )),
        with_items(slot(
            "a-lookup-by-a-position-keeps-it-classic",
            &docs,
            vec![
                doc! {"$lookup": {"from": "items", "localField": "arr.0", "foreignField": "k", "as": "j"}},
                by(null_and_text.clone()),
            ],
        )),
        with_items(slot(
            "a-lookup-with-an-unwind-keeps-it-classic",
            &docs,
            vec![
                doc! {"$lookup": {"from": "items", "localField": "a", "foreignField": "k", "as": "j"}},
                doc! {"$unwind": "$j"},
                by(null_and_text.clone()),
            ],
        )),
    ]
}

const MIB: usize = 1024 * 1024;

/// A document of 1 MiB that unwinds to `copies` documents: as many MiB for a stage to hold.
fn unwinding(copies: i32) -> Vec<Document> {
    vec![doc! {"_id": 1, "s": "x".repeat(MIB), "u": (0..copies).map(|copy| format!("{copy:03}")).collect::<Vec<_>>()}]
}

/// `count` documents of 1 MiB, which a `$group` or a `$lookup` at the front of a pipeline reads
/// as stored (MongoDB 8.0 runs such a stage in its slot-based engine).
fn stored(count: i32, key: impl Fn(i32) -> i32) -> Vec<Document> {
    (0..count).map(|id| doc! {"_id": id, "k": key(id), "t": id.to_string(), "s": "y".repeat(MIB)}).collect()
}

/// What servers hold in memory, and what they refuse past it: results over 16 MiB (and 16 KiB),
/// `$push`, `$addToSet` and `$lookup` past 100 MiB, and, without `allowDiskUse`, `$sort` and
/// `$group` past 100 MiB. The in-memory MongoDB refuses the same, as the server does.
pub fn memory() -> Vec<Case> {
    let unwind = doc! {"$unwind": "$u"};
    let lengths = doc! {"$project": {"u": 1, "l": {"$strLenBytes": "$s"}}};
    let ids = doc! {"$project": {"_id": 1}};
    let sort = doc! {"$sort": {"u": -1}};
    let lookup = doc! {"$lookup": {"from": "f", "localField": "k", "foreignField": "k", "as": "m"}};
    let sizes = doc! {"$project": {"n": {"$size": "$m"}}};
    // An expression the slot-based engine does not compile keeps the stages after it classic.
    let classic = doc! {"$set": {"z": {"$type": "$_id"}}};
    let quadruple = doc! {"$concat": ["$s", "$s", "$s", "$s"]};
    let first_of_each = doc! {"$group": {"_id": "$u", "v": {"$first": "$s"}}};
    let mut cases = vec![
        // $sort holds what it sorts.
        aggregate(
            "memory/sort/refused-past-100-mib-without-disk-use",
            &unwinding(120),
            vec![unwind.clone(), sort.clone(), lengths.clone()],
        )
        .without_disk_use(),
        aggregate(
            "memory/sort/takes-more-with-disk-use",
            &unwinding(120),
            vec![unwind.clone(), sort.clone(), lengths.clone()],
        ),
        aggregate(
            "memory/sort/takes-up-to-100-mib-without-disk-use",
            &unwinding(80),
            vec![unwind.clone(), sort.clone(), lengths.clone()],
        )
        .without_disk_use(),
        aggregate(
            "memory/sort/with-a-limit-holds-what-it-keeps",
            &unwinding(120),
            vec![unwind.clone(), sort.clone(), doc! {"$limit": 3}, lengths.clone()],
        )
        .without_disk_use(),
        // $group holds its groups.
        aggregate(
            "memory/group/refused-past-100-mib-without-disk-use",
            &unwinding(120),
            vec![unwind.clone(), first_of_each.clone(), ids.clone()],
        )
        .without_disk_use()
        .any_order(),
        aggregate(
            "memory/group/takes-more-with-disk-use",
            &unwinding(120),
            vec![unwind.clone(), first_of_each.clone(), ids.clone()],
        )
        .any_order(),
        aggregate(
            "memory/group/takes-up-to-100-mib-without-disk-use",
            &unwinding(80),
            vec![unwind.clone(), first_of_each, ids.clone()],
        )
        .without_disk_use()
        .any_order(),
        aggregate(
            "memory/group/slots-refused-past-100-mib-without-disk-use",
            &stored(30, |_| 1),
            vec![doc! {"$group": {"_id": "$t", "v": {"$first": quadruple.clone()}}}, ids.clone()],
        )
        .without_disk_use()
        .any_order(),
        aggregate(
            "memory/group/slots-takes-up-to-100-mib-without-disk-use",
            &stored(30, |_| 1),
            vec![
                doc! {"$match": {"_id": {"$lt": 20}}},
                doc! {"$group": {"_id": "$t", "v": {"$first": quadruple.clone()}}},
                ids.clone(),
            ],
        )
        .without_disk_use()
        .any_order(),
        // $push and $addToSet keep their values, which servers never write to disk.
        aggregate(
            "memory/push/refused-past-100-mib",
            &unwinding(120),
            vec![unwind.clone(), doc! {"$group": {"_id": Bson::Null, "v": {"$push": "$s"}}}, ids.clone()],
        ),
        aggregate(
            "memory/push/takes-up-to-100-mib",
            &unwinding(90),
            vec![unwind.clone(), doc! {"$group": {"_id": Bson::Null, "v": {"$push": "$s"}}}, ids.clone()],
        ),
        aggregate(
            "memory/add-to-set/refused-past-100-mib-with-what-it-used",
            &unwinding(120),
            vec![
                unwind.clone(),
                doc! {"$group": {"_id": Bson::Null, "v": {"$addToSet": {"$concat": ["$s", "$u"]}}}},
                ids.clone(),
            ],
        ),
        aggregate(
            "memory/add-to-set/counts-what-it-adds",
            &unwinding(120),
            vec![unwind.clone(), doc! {"$group": {"_id": Bson::Null, "v": {"$addToSet": "$s"}}}, ids.clone()],
        ),
        aggregate(
            "memory/push/slots-refused-past-100-mib",
            &stored(30, |_| 1),
            vec![doc! {"$group": {"_id": Bson::Null, "v": {"$push": quadruple.clone()}}}, ids.clone()],
        ),
        aggregate(
            "memory/add-to-set/slots-refused-past-100-mib",
            &stored(30, |_| 1),
            vec![
                doc! {"$group": {"_id": Bson::Null, "v": {"$addToSet": {"$concat": ["$s", "$s", "$s", "$s", "$t"]}}}},
                ids.clone(),
            ],
        ),
        // Results take up to 16 MiB and 16 KiB.
        aggregate(
            "memory/result/refused-past-16-mib",
            &unwinding(1),
            vec![doc! {"$set": {"b": vec![Bson::String("$s".to_owned()); 16]}}],
        ),
        aggregate(
            "memory/result/refused-past-16-mib-naming-its-first-element",
            &unwinding(1),
            vec![doc! {"$replaceWith": {"b": {"$concat": ["$s", "$s"]}, "c": vec![Bson::String("$s".to_owned()); 15]}}],
        ),
        aggregate(
            "memory/result/what-a-later-stage-makes-small-is-not-a-result",
            &unwinding(1),
            vec![doc! {"$set": {"b": vec![Bson::String("$s".to_owned()); 16]}}, ids.clone()],
        ),
    ];
    // A result of exactly 16 MiB and 16 KiB, and one byte more (strings of 15 MiB and of the rest).
    for (name, extra) in [("memory/result/takes-16-mib-and-16-kib", 0), ("memory/result/refused-one-byte-past", 1)] {
        // The document's length, "b" and "c" with their types, lengths and NULs, and its NUL.
        let fill = MIB + 16 * 1024 - 21 + extra;
        cases.push(aggregate(name, &unwinding(1), vec![
            doc! {"$replaceWith": {"b": {"$concat": vec![Bson::String("$s".to_owned()); 15]}, "c": "z".repeat(fill)}},
        ]));
    }
    // $lookup matches up to 100 MiB of documents for each document: the first 95 documents have
    // `k: 1`, the others `k: 2`, and a document with `k: [1, 2]` matches all 105.
    let foreign = stored(105, |id| if id < 95 { 1 } else { 2 });
    let all = vec![doc! {"_id": 1, "k": [1, 2]}];
    let some = vec![doc! {"_id": 1, "k": 1}];
    cases.extend([
        aggregate(
            "memory/lookup/refused-past-100-mib-of-matches",
            &all,
            vec![classic.clone(), lookup.clone(), sizes.clone()],
        )
        .with_collection("f", &foreign),
        aggregate("memory/lookup/slots-refused-past-100-mib-of-matches", &all, vec![lookup.clone(), sizes.clone()])
            .with_collection("f", &foreign),
        aggregate("memory/lookup/matches-up-to-100-mib", &some, vec![classic, lookup.clone(), sizes.clone()])
            .with_collection("f", &foreign),
        aggregate("memory/lookup/slots-matches-up-to-100-mib", &some, vec![lookup.clone(), sizes])
            .with_collection("f", &foreign),
        aggregate(
            "memory/lookup/with-unwind-matches-any-size",
            &all,
            vec![lookup, doc! {"$unwind": "$m"}, doc! {"$project": {"_id": 0, "m": "$m._id"}}],
        )
        .with_collection("f", &foreign),
    ]);
    cases.extend(view_results());
    cases.extend(find_sorts());
    cases
}

/// What a find of a view returns takes up to 16 MiB and 16 KiB, as the results of an
/// aggregation do: a server runs it as an aggregation of the view's source, the view's pipeline
/// first, so only what the find returns counts (its filter, limit and projection may leave out
/// or make small a document of the view that is larger).
fn view_results() -> Vec<Case> {
    let large = vec![doc! {"$set": {"b": vec![Bson::String("$s".to_owned()); 16]}}];
    let small_first: Vec<Document> = std::iter::once(doc! {"_id": 0, "s": "x", "u": []}).chain(unwinding(1)).collect();
    let mut cases = vec![
        find("memory/view/find-refused-past-16-mib", &unwinding(1), doc! {}).on_view(large.clone()),
        find("memory/view/find-refused-with-the-documents-before", &small_first, doc! {}).on_view(large.clone()),
        find("memory/view/find-projecting-it-small", &small_first, doc! {})
            .projection(doc! {"b": 0})
            .on_view(large.clone()),
        find("memory/view/find-projecting-it-small-by-inclusion", &small_first, doc! {})
            .projection(doc! {"u": 1})
            .on_view(large.clone()),
        find("memory/view/find-filtering-it-out", &small_first, doc! {"_id": 0}).on_view(large.clone()),
        find("memory/view/find-limited-before-it", &small_first, doc! {}).limit(1).on_view(large.clone()),
        find("memory/view/find-sorted-and-limited-before-it", &small_first, doc! {})
            .sort(doc! {"_id": 1})
            .limit(1)
            .on_view(large.clone()),
        find("memory/view/find-skipping-it", &small_first, doc! {})
            .sort(doc! {"_id": -1})
            .skip(1)
            .on_view(large.clone()),
        aggregate("memory/view/aggregate-refused-past-16-mib", &unwinding(1), vec![doc! {"$match": {}}]).on_view(large),
    ];
    // A result of exactly 16 MiB and 16 KiB, and one byte more (as `memory/result/...`).
    for (name, extra) in
        [("memory/view/find-takes-16-mib-and-16-kib", 0), ("memory/view/find-refused-one-byte-past", 1)]
    {
        let fill = MIB + 16 * 1024 - 21 + extra;
        let view = vec![
            doc! {"$replaceWith": {"b": {"$concat": vec![Bson::String("$s".to_owned()); 15]}, "c": "z".repeat(fill)}},
        ];
        cases.push(find(name, &unwinding(1), doc! {}).on_view(view));
    }
    cases
}

/// A find's sort without `allowDiskUse` holds up to 100 MiB, as `$sort` does, when no index gives
/// its order: of the documents it sorts as stored, or as projected when the server projects them
/// first (a projection that only includes or excludes fields and keeps the sort's paths), and of
/// the documents a limit keeps (with the skip). The documents are of 1 MiB; a projection that
/// computes a field keeps what the finds return small, and the server projects after the sort.
fn find_sorts() -> Vec<Case> {
    let mut docs = stored(120, |id| (id * 7) % 120);
    for (id, document) in (0..).zip(&mut docs) {
        document.insert("n", doc! {"k": id % 13, "x": id});
    }
    let small = doc! {"k": 1, "l": {"$strLenBytes": "$s"}};
    let sorted = |name: &str, filter: Document| {
        find(format!("memory/find-sort/{name}"), &docs, filter).sort(doc! {"k": 1}).projection(small.clone())
    };
    // `$expr` that fails on the document of `_id` `at` (a division by zero).
    let fails_at = |at: i32| doc! {"$expr": {"$gt": [{"$divide": [1, {"$subtract": ["$_id", at]}]}, -100]}};
    vec![
        sorted("refused-past-100-mib-without-disk-use", doc! {}).without_disk_use(),
        sorted("takes-more-with-disk-use", doc! {}),
        sorted("takes-up-to-100-mib", doc! {"_id": {"$lt": 95}}).without_disk_use(),
        sorted("refused-past-100-mib-of-the-documents-it-matches", doc! {"_id": {"$lt": 105}}).without_disk_use(),
        sorted("with-a-limit-holds-what-it-keeps", doc! {}).limit(3).without_disk_use(),
        sorted("with-a-limit-refused-past-100-mib", doc! {}).limit(105).without_disk_use(),
        sorted("with-a-skip-and-a-limit-holds-both", doc! {}).skip(50).limit(55).without_disk_use(),
        sorted("with-a-skip-and-a-limit-up-to-100-mib", doc! {}).skip(50).limit(40).without_disk_use(),
        sorted("refused-when-it-fills-before-an-error-of-the-filter", fails_at(110)).without_disk_use(),
        sorted("an-error-of-the-filter-before-it-fills-comes-first", fails_at(5)).without_disk_use(),
        sorted("by-id-sorts-nothing", doc! {}).sort(doc! {"_id": -1}).without_disk_use(),
        sorted("by-id-and-another-path-sorts", doc! {}).sort(doc! {"_id": 1, "k": 1}).without_disk_use(),
        sorted("through-an-index-of-its-path-sorts-nothing", doc! {})
            .with_index(doc! {"k": 1}, doc! {})
            .without_disk_use(),
        sorted("by-id-sorts-through-a-hint-of-the-index-of-id", doc! {})
            .sort(doc! {"_id": -1})
            .hint("_id_")
            .without_disk_use(),
        sorted("by-id-sorts-in-memory-through-a-hint-of-a-scan", doc! {})
            .sort(doc! {"_id": 1})
            .hint(doc! {"$natural": 1})
            .without_disk_use(),
        sorted("by-id-sorts-in-memory-through-a-hint-of-another-index", doc! {})
            .sort(doc! {"_id": 1})
            .with_index(doc! {"t": 1}, doc! {})
            .hint("t_1")
            .without_disk_use(),
        sorted("through-a-hint-of-an-index-of-its-path-sorts-nothing", doc! {})
            .with_index(doc! {"k": 1}, doc! {})
            .hint("k_1")
            .without_disk_use(),
        find("memory/find-sort/projected-first-when-it-keeps-the-sort-path", &docs, doc! {})
            .sort(doc! {"k": 1})
            .projection(doc! {"k": 1})
            .without_disk_use(),
        find("memory/find-sort/projected-first-when-it-excludes-other-paths", &docs, doc! {})
            .sort(doc! {"k": 1})
            .projection(doc! {"s": 0})
            .without_disk_use(),
        find("memory/find-sort/projected-after-when-it-leaves-out-the-sort-path", &docs, doc! {})
            .sort(doc! {"k": 1})
            .projection(doc! {"t": 1})
            .without_disk_use(),
        find("memory/find-sort/projected-after-when-it-includes-only-a-path-inside-the-sort-path", &docs, doc! {})
            .sort(doc! {"n": 1})
            .projection(doc! {"n.k": 1})
            .without_disk_use(),
        find("memory/find-sort/projected-first-when-it-includes-the-path-the-sort-path-is-in", &docs, doc! {})
            .sort(doc! {"n.k": 1})
            .projection(doc! {"n": 1})
            .without_disk_use(),
        find("memory/find-sort/projected-after-when-it-excludes-the-sort-path", &docs, doc! {})
            .sort(doc! {"k": 1})
            .projection(doc! {"k": 0, "s": 0})
            .without_disk_use(),
        find("memory/find-sort/projected-first-holds-what-it-keeps", &docs, doc! {})
            .sort(doc! {"k": 1})
            .projection(doc! {"k": 1, "s": 1})
            .limit(105)
            .without_disk_use(),
    ]
    .into_iter()
    .map(Case::in_memory)
    .collect()
}
