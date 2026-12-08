//! Reads through indexes: the in-memory MongoDB reads only the documents that the index of `_id`,
//! or an index whose first field is the path, holds with a key equal to a value of an equality or
//! a `$in`, and these cases hold it to the server's answers for every rule such a lookup must keep:
//! numbers across types, signed zeros and NaNs, arrays (an element, and the array whole), null and
//! missing fields, regular expressions, symbols, documents, paths through arrays and numeric
//! parts, compound, sparse, partial, hidden and collated indexes. Each also runs on the engine
//! alone, which reads every document.

use bson::{Bson, Document, doc};

use crate::filters::{decimal, mixed, nested, regex};
use crate::harness::{Case, aggregate, find, update};

/// A find on documents with an index of `keys` (any order: the server returns what it reads
/// through an index in the order of its keys).
fn through(name: &str, documents: &[Document], keys: Document, options: Document, filter: Document) -> Case {
    find(format!("index/{name}"), documents, filter).with_index(keys, options).any_order()
}

/// Documents whose `_id`s are numbers of every type, and other values.
fn ids() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": 1},
        doc! {"_id": 2_i64, "a": 2},
        doc! {"_id": 3.0, "a": 3},
        doc! {"_id": decimal("4.00"), "a": 4},
        doc! {"_id": -0.0, "a": 5},
        doc! {"_id": f64::NAN, "a": 6},
        doc! {"_id": "1", "a": 7},
        doc! {"_id": {"x": 1}, "a": 8},
        doc! {"_id": {"x": 1, "y": 2}, "a": 9},
        doc! {"_id": 9_007_199_254_740_993_i64, "a": 10},
        doc! {"_id": Bson::MinKey, "a": 11},
        doc! {"_id": true, "a": 12},
    ]
}

pub fn cases() -> Vec<Case> {
    let a = || doc! {"a": 1};
    let none = Document::new;
    let mut cases = Vec::new();

    // The index of `_id`: the server reads through it, in the order of `_id`.
    for (rule, filter) in [
        ("id-eq-of-another-numeric-type", doc! {"_id": 3}),
        ("id-eq-decimal-of-a-double", doc! {"_id": decimal("3.0")}),
        ("id-in-numbers-of-every-type", doc! {"_id": {"$in": [1.0, 2, decimal("3"), 4_i64, 99]}}),
        ("id-in-signed-zero", doc! {"_id": {"$in": [0]}}),
        ("id-in-nan", doc! {"_id": {"$in": [decimal("NaN")]}}),
        ("id-in-large-long-is-not-the-nearest-double", doc! {"_id": {"$in": [9_007_199_254_740_992.0]}}),
        ("id-in-documents-of-equal-fields", doc! {"_id": {"$in": [{"x": 1.0}]}}),
        ("id-in-string-is-not-a-number", doc! {"_id": {"$in": ["1", 7]}}),
        ("id-in-minkey", doc! {"_id": {"$in": [Bson::MinKey]}}),
        ("id-in-beside-other-conditions", doc! {"_id": {"$in": [1, 2, 3, 4]}, "a": {"$gte": 2}}),
        ("id-in-and-eq-of-another-value", doc! {"_id": {"$in": [1, 2]}, "a": 3}),
        ("id-in-under-and", doc! {"$and": [{"_id": {"$in": [1, 2, 3]}}, {"_id": {"$in": [3.0, 4]}}]}),
        ("id-in-under-or", doc! {"$or": [{"_id": 1}, {"_id": {"$in": [2, 3]}}]}),
        ("id-in-empty", doc! {"_id": {"$in": []}}),
        ("id-in-regex", doc! {"_id": {"$in": [regex("^1", ""), 2]}}),
        ("id-in-null-matches-nothing-here", doc! {"_id": {"$in": [Bson::Null, 1]}}),
    ] {
        cases.push(find(format!("index/{rule}"), &ids(), filter).in_memory());
    }

    // A single-field index over a value of every type.
    for (rule, filter) in [
        ("eq-numbers-of-every-type", doc! {"a": 1}),
        ("eq-decimal-operand", doc! {"a": decimal("1.0")}),
        ("in-numbers-of-every-type", doc! {"a": {"$in": [1_i64, 2.5, decimal("-1")]}}),
        ("in-signed-zeros", doc! {"a": {"$in": [0]}}),
        ("eq-negative-zero", doc! {"a": -0.0}),
        ("in-nan-of-both-types", doc! {"a": {"$in": [f64::NAN]}}),
        ("eq-decimal-nan", doc! {"a": decimal("NaN")}),
        ("in-large-long-is-not-the-nearest-double", doc! {"a": {"$in": [9_007_199_254_740_993_i64]}}),
        ("in-nearest-double-is-not-the-large-long", doc! {"a": {"$in": [9_007_199_254_740_992.0]}}),
        ("in-decimal-is-not-the-nearest-double", doc! {"a": {"$in": [decimal("0.1")]}}),
        ("in-infinity", doc! {"a": {"$in": [f64::INFINITY, f64::NEG_INFINITY]}}),
        ("in-matches-array-elements", doc! {"a": {"$in": [2, 3]}}),
        ("in-of-an-array-matches-the-array-whole", doc! {"a": {"$in": [[1, 2]]}}),
        ("eq-array-matches-the-array-whole", doc! {"a": [1, 2]}),
        ("eq-empty-array", doc! {"a": []}),
        ("in-null-matches-missing-and-null", doc! {"a": {"$in": [Bson::Null, 5]}}),
        ("in-regex-beside-values", doc! {"a": {"$in": [regex("^a", ""), 1]}}),
        ("in-string-matches-symbol", doc! {"a": {"$in": ["abc"]}}),
        ("eq-symbol-matches-string", doc! {"a": Bson::Symbol("abc".to_owned())}),
        ("in-documents-compare-field-order", doc! {"a": {"$in": [{"b": 1, "c": 2}]}}),
        ("in-document-of-an-array-element", doc! {"a": {"$in": [{"b": 2}]}}),
        ("in-minkey-and-maxkey", doc! {"a": {"$in": [Bson::MinKey, Bson::MaxKey]}}),
        ("in-empty", doc! {"a": {"$in": []}}),
        ("in-duplicates", doc! {"a": {"$in": [1, 1.0, 1_i64, "abc", "abc"]}}),
        ("in-beside-other-conditions", doc! {"a": {"$in": [1, "abc"]}, "_id": {"$gt": 2}}),
        ("in-on-two-indexed-paths", doc! {"a": {"$in": [1, 2.5]}, "_id": {"$in": [1, 5, 6, 7]}}),
        ("in-under-and", doc! {"$and": [{"a": {"$in": [1, "abc"]}}, {"a": {"$in": [1.0, 2.5]}}]}),
        ("in-under-or", doc! {"$or": [{"a": 1}, {"a": "abc"}]}),
        ("nin-reads-every-document", doc! {"a": {"$nin": [1, "abc"]}}),
        ("not-in-reads-every-document", doc! {"a": {"$not": {"$in": [1]}}}),
        ("in-under-elem-match", doc! {"a": {"$elemMatch": {"$in": [1, 2]}}}),
    ] {
        cases.push(through(rule, &mixed(), a(), none(), filter));
    }
    let every: Vec<Bson> = mixed()
        .into_iter()
        .filter_map(|document| document.get("a").cloned())
        .filter(|value| !matches!(value, Bson::Undefined | Bson::Null))
        .collect();
    cases.push(through("in-every-type-at-once", &mixed(), a(), none(), doc! {"a": {"$in": every}}));
    cases.push(
        find("index/in-sorted-by-another-field", &mixed(), doc! {"a": {"$in": [1, 2, "abc"]}})
            .with_index(a(), none())
            .sort(doc! {"_id": -1}),
    );
    cases.push(
        find("index/in-limited-after-a-sort", &mixed(), doc! {"a": {"$in": [1, 2, "abc"]}})
            .with_index(a(), none())
            .sort(doc! {"_id": 1})
            .skip(1)
            .limit(2),
    );

    // Paths through arrays, and numeric parts, which may name a position.
    let b = || doc! {"a.b": 1};
    for (rule, filter) in [
        ("dotted-eq-through-arrays", doc! {"a.b": 1}),
        ("dotted-in-through-arrays", doc! {"a.b": {"$in": [2, 3]}}),
        ("dotted-in-of-an-array", doc! {"a.b": {"$in": [[1, 2]]}}),
        ("dotted-in-null", doc! {"a.b": {"$in": [Bson::Null, 3]}}),
    ] {
        cases.push(through(rule, &nested(), b(), none(), filter));
    }
    let positions = vec![
        doc! {"_id": 1, "a": [{"b": 1}, {"b": 3}]},
        doc! {"_id": 2, "a": {"0": {"b": 1}}},
        doc! {"_id": 3, "a": [{"b": 3}, {"b": 1}]},
        doc! {"_id": 4, "a": [[{"b": 1}]]},
        doc! {"_id": 5, "a": {"0": {"b": [1, 2]}}},
        doc! {"_id": 6, "a": [{"c": 1}]},
    ];
    let position = || doc! {"a.0.b": 1};
    cases.push(through("numeric-part-may-name-a-position", &positions, position(), none(), doc! {"a.0.b": 1}));
    cases.push(through("numeric-part-in", &positions, position(), none(), doc! {"a.0.b": {"$in": [1, 3]}}));

    // Compound indexes: a lookup of the first field.
    let compound = vec![
        doc! {"_id": 1, "a": 1, "b": 1},
        doc! {"_id": 2, "a": 1.0, "b": 2},
        doc! {"_id": 3, "a": [1, 2], "b": 3},
        doc! {"_id": 4, "a": 2, "b": [1, 2]},
        doc! {"_id": 5, "b": 1},
        doc! {"_id": 6, "a": Bson::Null, "b": 1},
        doc! {"_id": 7, "a": {"c": 1}, "b": Bson::MaxKey},
        doc! {"_id": 8, "a": 1, "b": Bson::MinKey},
    ];
    let ab = || doc! {"a": 1, "b": -1};
    for (rule, filter) in [
        ("compound-first-field", doc! {"a": {"$in": [1, 2]}}),
        ("compound-both-fields", doc! {"a": 1, "b": 2}),
        ("compound-second-field-alone", doc! {"b": {"$in": [1]}}),
        ("compound-first-field-of-minkey-and-maxkey-keys", doc! {"a": 1, "b": {"$in": [Bson::MinKey, 1]}}),
        ("compound-document-key", doc! {"a": {"c": 1}}),
    ] {
        cases.push(through(rule, &compound, ab(), none(), filter));
    }

    // Indexes that do not hold every document, or that compare otherwise.
    let some = vec![
        doc! {"_id": 1, "a": 1, "b": 1},
        doc! {"_id": 2, "a": 1, "b": 0},
        doc! {"_id": 3, "a": 1},
        doc! {"_id": 4},
        doc! {"_id": 5, "a": Bson::Null},
        doc! {"_id": 6, "a": "abc"},
        doc! {"_id": 7, "a": "ABC"},
        doc! {"_id": 8, "a": [1, "Abc"]},
    ];
    let sparse = || doc! {"sparse": true};
    let partial = || doc! {"partialFilterExpression": {"b": {"$gt": 0}}};
    let hidden = || doc! {"hidden": true};
    let collated = || doc! {"collation": {"locale": "en", "strength": 2}};
    for (rule, options, filter) in [
        ("sparse-eq", sparse(), doc! {"a": 1}),
        ("sparse-in", sparse(), doc! {"a": {"$in": [1, "abc"]}}),
        ("sparse-null-matches-what-it-leaves-out", sparse(), doc! {"a": Bson::Null}),
        ("sparse-in-null", sparse(), doc! {"a": {"$in": [Bson::Null, 1]}}),
        ("partial-eq-matches-what-it-leaves-out", partial(), doc! {"a": 1}),
        ("partial-in", partial(), doc! {"a": {"$in": [1, "abc"]}}),
        ("hidden-eq", hidden(), doc! {"a": 1}),
        ("collated-eq-compares-strings-as-bytes", collated(), doc! {"a": "abc"}),
        ("collated-in-compares-strings-as-bytes", collated(), doc! {"a": {"$in": ["abc", "abC", 1]}}),
    ] {
        cases.push(through(rule, &some, a(), options, filter));
    }

    // Writes and pipelines read through indexes too.
    cases.push(
        update("index/update-many-in", &mixed(), doc! {"a": {"$in": [1, 2.5, "abc"]}}, doc! {"$set": {"hit": true}})
            .multi()
            .with_index(a(), none()),
    );
    cases.push(
        update(
            "index/update-many-id-in",
            &ids(),
            doc! {"_id": {"$in": [1.0, 2, decimal("3")]}},
            doc! {"$inc": {"a": 10}},
        )
        .multi()
        .in_memory(),
    );
    cases.push(
        update("index/update-one-id-eq", &ids(), doc! {"_id": 2.0, "a": 2}, doc! {"$inc": {"a": 10}}).in_memory(),
    );
    cases.push(
        update("index/upsert-of-an-id-in-of-one", &ids(), doc! {"_id": {"$in": [99]}}, doc! {"$set": {"a": 0}})
            .upsert()
            .in_memory(),
    );
    cases.push(
        aggregate(
            "index/aggregate-leading-match-in",
            &mixed(),
            vec![doc! {"$match": {"a": {"$in": [1, "abc", [1, 2]]}}}, doc! {"$project": {"a": 1}}],
        )
        .with_index(a(), none())
        .any_order(),
    );
    cases.push(
        aggregate(
            "index/aggregate-id-in-in-the-order-of-id",
            &ids(),
            vec![doc! {"$match": {"_id": {"$in": [4, 3, 2, 1]}}}, doc! {"$project": {"a": 1}}],
        )
        .in_memory(),
    );
    cases
}
