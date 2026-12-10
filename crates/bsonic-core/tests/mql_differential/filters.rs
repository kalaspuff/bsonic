//! Filters: comparisons, paths through arrays, the operators, and what the parser refuses.

use bson::spec::BinarySubtype;
use bson::{Binary, Bson, Decimal128, Document, JavaScriptCodeWithScope, Regex, Timestamp, doc, oid::ObjectId};

use crate::harness::{Case, find};

pub fn decimal(text: &str) -> Bson {
    Bson::Decimal128(text.parse::<Decimal128>().expect("a decimal"))
}

pub fn regex(pattern: &str, options: &str) -> Bson {
    Bson::RegularExpression(Regex {
        pattern: pattern.try_into().expect("a pattern without NUL"),
        options: options.try_into().expect("options without NUL"),
    })
}

pub fn date(millis: i64) -> Bson {
    Bson::DateTime(bson::DateTime::from_millis(millis))
}

pub fn binary(subtype: u8, bytes: &[u8]) -> Bson {
    Bson::Binary(Binary { subtype: BinarySubtype::from(subtype), bytes: bytes.to_vec() })
}

pub fn oid(hex: &str) -> Bson {
    Bson::ObjectId(ObjectId::parse_str(hex).expect("an object id"))
}

fn cases_on(prefix: &str, documents: &[Document], filters: Vec<(&str, Document)>) -> Vec<Case> {
    filters.into_iter().map(|(rule, filter)| find(format!("filter/{prefix}/{rule}"), documents, filter)).collect()
}

/// A value of every type, and the numbers in each numeric type.
pub fn mixed() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": 1},
        doc! {"_id": 2, "a": 1_i64},
        doc! {"_id": 3, "a": 1.0},
        doc! {"_id": 4, "a": decimal("1.00")},
        doc! {"_id": 5, "a": 2.5},
        doc! {"_id": 6, "a": "1"},
        doc! {"_id": 7, "a": Bson::Null},
        doc! {"_id": 8},
        doc! {"_id": 9, "a": [1, 2]},
        doc! {"_id": 10, "a": [[1, 2], 3]},
        doc! {"_id": 11, "a": {"b": 1}},
        doc! {"_id": 12, "a": []},
        doc! {"_id": 13, "a": true},
        doc! {"_id": 14, "a": f64::NAN},
        doc! {"_id": 15, "a": Bson::MinKey},
        doc! {"_id": 16, "a": Bson::MaxKey},
        doc! {"_id": 17, "a": Bson::Undefined},
        doc! {"_id": 18, "a": date(0)},
        doc! {"_id": 19, "a": Timestamp { time: 1, increment: 1 }},
        doc! {"_id": 20, "a": oid("000000000000000000000001")},
        doc! {"_id": 21, "a": regex("ab", "i")},
        doc! {"_id": 22, "a": binary(0, &[1, 2])},
        doc! {"_id": 23, "a": "abc"},
        doc! {"_id": 24, "a": -0.0},
        doc! {"_id": 25, "a": f64::INFINITY},
        doc! {"_id": 26, "a": decimal("NaN")},
        doc! {"_id": 27, "a": [Bson::Null]},
        doc! {"_id": 28, "a": [{"b": 1}, {"b": 2}]},
        doc! {"_id": 29, "a": Bson::Symbol("abc".to_owned())},
        doc! {"_id": 30, "a": Bson::JavaScriptCode("x".to_owned())},
        doc! {"_id": 31, "a": 9_007_199_254_740_993_i64},
        doc! {"_id": 32, "a": 9_007_199_254_740_992.0},
        doc! {"_id": 33, "a": decimal("0.1")},
        doc! {"_id": 34, "a": 0.1},
        doc! {"_id": 35, "a": {"b": 1, "c": 2}},
        doc! {"_id": 36, "a": {"c": 2, "b": 1}},
        doc! {"_id": 37, "a": binary(4, &[0; 16])},
        doc! {"_id": 38, "a": Bson::JavaScriptCodeWithScope(JavaScriptCodeWithScope { code: "y".to_owned(), scope: doc! {"v": 1} })},
        doc! {"_id": 39, "a": [Bson::MinKey, 5]},
        doc! {"_id": 40, "a": -1_i64},
    ]
}

/// Embedded documents and arrays, for paths.
pub fn nested() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": {"b": 1}},
        doc! {"_id": 2, "a": {"b": [1, 2]}},
        doc! {"_id": 3, "a": [{"b": 1}, {"b": 3}]},
        doc! {"_id": 4, "a": [{"b": [1]}, {"c": 1}]},
        doc! {"_id": 5, "a": [1, 2]},
        doc! {"_id": 6, "a": [[{"b": 1}]]},
        doc! {"_id": 7, "a": {"0": {"b": 1}}},
        doc! {"_id": 8, "a": [{"0": {"b": 2}}, {"b": 5}]},
        doc! {"_id": 9, "a": 1},
        doc! {"_id": 10, "a": Bson::Null},
        doc! {"_id": 11},
        doc! {"_id": 12, "a": [Bson::Null, {"b": Bson::Null}]},
        doc! {"_id": 13, "a": {"b": {"c": [1, {"d": 2}]}}},
        doc! {"_id": 14, "a": [{"b": {"c": 1}}, {"b": [{"c": 2}, {"c": [3]}]}]},
        doc! {"_id": 15, "a": [[1, 2], [3]]},
        doc! {"_id": 16, "a": []},
        doc! {"_id": 17, "a": [{}]},
        doc! {"_id": 18, "a": {"b": []}},
        doc! {"_id": 19, "a": [{"b": 1}, 2, {"b": 2}]},
        doc! {"_id": 20, "a": {"1": "one", "01": "zero-one"}},
        doc! {"_id": 21, "a": ["x", "y", "z"]},
        doc! {"_id": 22, "a": [[], [[2]]]},
        doc! {"_id": 23, "": 1, "a": {"": 2}},
    ]
}

/// Arrays, for `$elemMatch`, `$all` and `$size`.
pub fn arrays() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": [1, 5, 10]},
        doc! {"_id": 2, "a": [3]},
        doc! {"_id": 3, "a": [{"b": 1, "c": 2}, {"b": 2, "c": 1}]},
        doc! {"_id": 4, "a": [{"b": 1, "c": 1}]},
        doc! {"_id": 5, "a": [[1, 2], [3, 4]]},
        doc! {"_id": 6, "a": []},
        doc! {"_id": 7, "a": 5},
        doc! {"_id": 8, "a": {"b": 1}},
        doc! {"_id": 9, "a": [Bson::Null]},
        doc! {"_id": 10, "a": ["x", "y"]},
        doc! {"_id": 11, "a": [{"b": [1, 2]}]},
        doc! {"_id": 12, "a": [[1, 2]]},
        doc! {"_id": 13, "a": [1, [5]]},
        doc! {"_id": 14},
        doc! {"_id": 15, "a": [{"b": {"c": 1}}, {"b": {"c": 2}}]},
        doc! {"_id": 16, "a": [{"0": 1}, [7]]},
    ]
}

/// Strings, for `$regex`.
pub fn strings() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "s": "abc"},
        doc! {"_id": 2, "s": "ABC"},
        doc! {"_id": 3, "s": "a\nbc"},
        doc! {"_id": 4, "s": "x abc\n"},
        doc! {"_id": 5, "s": ["xyz", "abc"]},
        doc! {"_id": 6, "s": Bson::Symbol("abc".to_owned())},
        doc! {"_id": 7, "s": regex("abc", "i")},
        doc! {"_id": 8, "s": 1},
        doc! {"_id": 9, "s": "über"},
        doc! {"_id": 10, "s": "a1_b"},
        doc! {"_id": 11},
        doc! {"_id": 12, "s": "line1\nline2\n"},
        doc! {"_id": 13, "s": "ÜBER straße"},
        doc! {"_id": 14, "s": "aa bb"},
        doc! {"_id": 15, "s": "a.c"},
        doc! {"_id": 16, "s": "٣"},
        doc! {"_id": 17, "s": "tab\there"},
        doc! {"_id": 18, "s": ""},
        doc! {"_id": 19, "s": regex("abc", "")},
        doc! {"_id": 20, "s": "a\r\nb"},
    ]
}

/// `$expr` over a value of every type: the truth of what the expression gives.
fn expr_on_values() -> Vec<(&'static str, Document)> {
    vec![
        ("truth-of-a-field-false-null-missing-undefined-and-zeros-are-false", doc! {"$expr": "$a"}),
        ("truth-of-a-negation", doc! {"$expr": {"$not": ["$a"]}}),
        ("compares-as-expressions-do-without-type-brackets", doc! {"$expr": {"$gt": ["$a", 1]}}),
        ("equality-of-expressions-does-not-read-into-arrays", doc! {"$expr": {"$eq": ["$a", 1]}}),
        ("a-constant-true-matches-every-document", doc! {"$expr": true}),
        ("a-constant-zero-matches-none", doc! {"$expr": 0}),
        ("an-array-is-true", doc! {"$expr": [0]}),
        ("reads-the-whole-document-as-root", doc! {"$expr": {"$eq": [{"$type": "$$ROOT"}, "object"]}}),
        ("now-is-a-date", doc! {"$expr": {"$lt": ["$$NOW", date(4_102_444_800_000)]}}),
        ("with-conditions-on-paths", doc! {"a": {"$type": "number"}, "$expr": {"$gte": ["$a", 1]}}),
    ]
}

/// Documents with arrays of each length, and fields that are not arrays.
fn expr_documents() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": [], "b": 1},
        doc! {"_id": 2, "a": [1], "b": 2},
        doc! {"_id": 3, "a": [1, 2], "b": 3},
        doc! {"_id": 4, "a": [[1, 2, 3]], "b": 4},
        doc! {"_id": 5, "a": "ab", "b": 5},
        doc! {"_id": 6, "b": 6},
        doc! {"_id": 7, "a": {"b": [1, 2]}, "b": 7},
    ]
}

/// Documents with embedded documents of each number of fields, and fields that are not documents.
fn key_documents() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "d": {}},
        doc! {"_id": 2, "d": {"a": 1}},
        doc! {"_id": 3, "d": {"a": 1, "b": Bson::Null}},
        doc! {"_id": 4, "d": {"b": 1, "c": {"x": 1}, "e": []}},
        doc! {"_id": 5, "d": Bson::Null},
        doc! {"_id": 6},
    ]
}

/// `$expr` over the fields of embedded documents (`$objectToArray`): how many there are (as bsonic
/// counts the keys of a dict), and its error on what is not a document.
fn expr_on_keys() -> Vec<(&'static str, Document)> {
    let count = doc! {"$size": {"$objectToArray": {"$ifNull": ["$d", {}]}}};
    vec![
        ("number-of-fields-at-most", doc! {"$expr": {"$lte": [count.clone(), 1]}}),
        (
            "number-of-fields-below-a-bound-or-holds-the-key",
            doc! {"$expr": {"$or": [
                {"$ne": [{"$type": "$d.b"}, "missing"]},
                {"$lt": [count.clone(), 2]},
            ]}},
        ),
        ("object-to-array-of-a-number-fails-the-find", doc! {"$expr": {"$objectToArray": "$_id"}}),
        (
            "object-to-array-of-null-and-missing-is-null",
            doc! {"$expr": {"$eq": [{"$objectToArray": "$d"}, Bson::Null]}},
        ),
    ]
}

/// `$expr` over arrays: their sizes (as bsonic counts them), errors while it runs, and the order
/// the server evaluates conditions in.
fn expr_on_documents() -> Vec<(&'static str, Document)> {
    let sized = |operator: &str, bound: i32| {
        doc! {"$expr": {"$and": [{"$isArray": "$a"}, {operator: [{"$size": "$a"}, bound]}]}}
    };
    vec![
        ("sizes-of-arrays-guarded-by-is-array-at-least", sized("$gte", 2)),
        ("sizes-of-arrays-guarded-by-is-array-at-most", sized("$lte", 1)),
        ("negated-size-guard-matches-what-is-not-an-array", doc! {"$nor": [sized("$gte", 1)]}),
        ("compares-two-fields-of-a-document", doc! {"$expr": {"$gt": ["$b", {"$size": {"$ifNull": ["$a", []]}}]}}),
        ("an-error-while-it-runs-fails-the-find", doc! {"$expr": {"$gt": [{"$size": "$a"}, 0]}}),
        (
            "runs-after-the-conditions-on-paths-whatever-their-order",
            doc! {"$expr": {"$gt": [{"$size": "$a"}, 0]}, "a": {"$type": "array"}},
        ),
        (
            "runs-after-a-condition-on-a-path-inside-and",
            doc! {"$and": [{"$expr": {"$gt": [{"$size": "$a"}, 0]}}], "a": {"$type": "array"}},
        ),
        (
            "an-or-runs-before-the-conditions-on-paths",
            doc! {"b": 2, "$or": [{"$expr": {"$gt": [{"$size": "$a"}, 0]}}, {"c": 1}]},
        ),
        (
            "or-stops-at-a-path-condition-that-matches",
            doc! {"$or": [{"$expr": {"$gt": [{"$size": "$a"}, 0]}}, {"a": {"$type": "array"}}]},
        ),
        ("a-constant-error-fails-before-any-document", doc! {"$expr": {"$divide": [1, 0]}, "b": 99}),
        (
            "an-error-of-the-parser-comes-before-an-optimization-error",
            doc! {"$expr": {"$divide": [1, 0]}, "b": {"$bad": 1}},
        ),
        ("an-undefined-variable", doc! {"$expr": {"$eq": ["$$x", 1]}}),
        ("an-unknown-operator", doc! {"$expr": {"$nope": 1}}),
        ("only-at-the-top-not-in-elem-match", doc! {"a": {"$elemMatch": {"$expr": true}}}),
        ("not-an-operator-of-a-path", doc! {"a": {"$not": {"$expr": true}}}),
        ("not-an-operator-of-a-path-alone", doc! {"a": {"$expr": true}}),
    ]
}

pub fn cases() -> Vec<Case> {
    let mut cases = Vec::new();
    cases.extend(cases_on(
        "compare",
        &mixed(),
        vec![
            ("eq-numbers-compare-by-value-across-types", doc! {"a": 1}),
            ("eq-explicit", doc! {"a": {"$eq": 1}}),
            ("eq-double-operand", doc! {"a": 1.0}),
            ("eq-long-operand", doc! {"a": 1_i64}),
            ("eq-decimal-operand", doc! {"a": decimal("1.0")}),
            ("eq-decimal-tenth-is-not-the-double-tenth", doc! {"a": decimal("0.1")}),
            ("eq-double-tenth", doc! {"a": 0.1}),
            ("eq-long-beyond-double-precision", doc! {"a": 9_007_199_254_740_993_i64}),
            ("eq-double-near-long", doc! {"a": 9_007_199_254_740_992.0}),
            ("eq-negative-zero-is-zero", doc! {"a": 0}),
            ("gt-number", doc! {"a": {"$gt": 1}}),
            ("gte-number", doc! {"a": {"$gte": 1}}),
            ("lt-number", doc! {"a": {"$lt": 2}}),
            ("lte-number", doc! {"a": {"$lte": 1}}),
            ("ne-number", doc! {"a": {"$ne": 1}}),
            ("gt-negative-infinity", doc! {"a": {"$gt": f64::NEG_INFINITY}}),
            ("lt-infinity", doc! {"a": {"$lt": f64::INFINITY}}),
            ("gte-infinity", doc! {"a": {"$gte": f64::INFINITY}}),
            ("eq-nan", doc! {"a": f64::NAN}),
            ("eq-decimal-nan", doc! {"a": decimal("NaN")}),
            ("gt-nan", doc! {"a": {"$gt": f64::NAN}}),
            ("gte-nan", doc! {"a": {"$gte": f64::NAN}}),
            ("lt-nan", doc! {"a": {"$lt": f64::NAN}}),
            ("lte-nan", doc! {"a": {"$lte": f64::NAN}}),
            ("ne-nan", doc! {"a": {"$ne": f64::NAN}}),
            ("null-matches-null-and-missing", doc! {"a": Bson::Null}),
            ("ne-null", doc! {"a": {"$ne": Bson::Null}}),
            ("gt-null", doc! {"a": {"$gt": Bson::Null}}),
            ("gte-null", doc! {"a": {"$gte": Bson::Null}}),
            ("lt-null", doc! {"a": {"$lt": Bson::Null}}),
            ("lte-null", doc! {"a": {"$lte": Bson::Null}}),
            ("gt-minkey-matches-all-but-minkey", doc! {"a": {"$gt": Bson::MinKey}}),
            ("gte-minkey", doc! {"a": {"$gte": Bson::MinKey}}),
            ("lt-maxkey", doc! {"a": {"$lt": Bson::MaxKey}}),
            ("lte-maxkey", doc! {"a": {"$lte": Bson::MaxKey}}),
            ("eq-minkey", doc! {"a": Bson::MinKey}),
            ("lt-minkey", doc! {"a": {"$lt": Bson::MinKey}}),
            ("gt-maxkey", doc! {"a": {"$gt": Bson::MaxKey}}),
            ("eq-string", doc! {"a": "1"}),
            ("gt-string-stays-in-strings", doc! {"a": {"$gt": "1"}}),
            ("gte-empty-string", doc! {"a": {"$gte": ""}}),
            ("eq-symbol-matches-string", doc! {"a": Bson::Symbol("abc".to_owned())}),
            ("eq-array-whole-and-element", doc! {"a": [1, 2]}),
            ("gt-array", doc! {"a": {"$gt": [1]}}),
            ("lt-array", doc! {"a": {"$lt": [1, 3]}}),
            ("eq-empty-array", doc! {"a": []}),
            ("eq-array-of-null", doc! {"a": [Bson::Null]}),
            ("gt-empty-document", doc! {"a": {"$gt": {}}}),
            ("eq-document-is-order-sensitive", doc! {"a": {"b": 1, "c": 2}}),
            ("eq-document", doc! {"a": {"b": 1}}),
            ("lt-document", doc! {"a": {"$lt": {"b": 2}}}),
            ("eq-bool", doc! {"a": true}),
            ("gt-false", doc! {"a": {"$gt": false}}),
            ("gt-date", doc! {"a": {"$gt": date(-1)}}),
            ("gte-timestamp", doc! {"a": {"$gte": Timestamp { time: 0, increment: 0 }}}),
            ("gt-objectid", doc! {"a": {"$gt": oid("000000000000000000000000")}}),
            ("gte-bindata-compares-length-first", doc! {"a": {"$gte": binary(0, &[9])}}),
            ("eq-uuid", doc! {"a": binary(4, &[0; 16])}),
            ("gt-code", doc! {"a": {"$gt": Bson::JavaScriptCode("a".to_owned())}}),
            ("regex-operand-matches-strings-and-equal-regexes", doc! {"a": regex("ab", "i")}),
            ("eq-regex-operand-is-equality", doc! {"a": {"$eq": regex("ab", "i")}}),
            ("eq-regex-different-options", doc! {"a": {"$eq": regex("ab", "")}}),
            ("eq-minkey-in-array", doc! {"a": {"$lt": 0}}),
            ("eq-undefined-is-refused", doc! {"a": Bson::Undefined}),
            ("gt-undefined-is-refused", doc! {"a": {"$gt": Bson::Undefined}}),
            ("gt-regex-is-refused", doc! {"a": {"$gt": regex("a", "")}}),
            ("ne-regex-is-refused", doc! {"a": {"$ne": regex("a", "")}}),
            ("ne-undefined-is-refused", doc! {"a": {"$ne": Bson::Undefined}}),
            ("document-with-later-dollar-key-is-equality", doc! {"a": {"b": 1, "$c": 2}}),
            ("unknown-operator", doc! {"a": {"$foo": 1}}),
            ("operator-document-with-plain-key", doc! {"a": {"$eq": 1, "b": 1}}),
            ("lone-dollar-operator", doc! {"a": {"$": 1}}),
            ("where-on-a-field", doc! {"a": {"$where": "true"}}),
            ("two-conditions", doc! {"a": {"$gt": 0, "$lt": 2}}),
            ("conditions-on-array-elements-separately", doc! {"a": {"$gt": 1, "$lt": 2}}),
            ("eq-and-ne-together", doc! {"a": {"$gte": 1, "$ne": 1_i64}}),
            ("empty-filter", doc! {}),
            ("empty-operator-document-is-equality", doc! {"a": {}}),
        ],
    ));
    cases.extend(cases_on(
        "in",
        &mixed(),
        vec![
            ("in-values", doc! {"a": {"$in": [1, "abc"]}}),
            ("in-null-matches-missing", doc! {"a": {"$in": [Bson::Null]}}),
            ("nin-null", doc! {"a": {"$nin": [Bson::Null]}}),
            ("in-empty-matches-nothing", doc! {"a": {"$in": []}}),
            ("nin-empty-matches-everything", doc! {"a": {"$nin": []}}),
            ("in-regex", doc! {"a": {"$in": [regex("^a", "")]}}),
            ("in-regex-ignores-case", doc! {"a": {"$in": [regex("^AB", "i")]}}),
            ("in-array-value", doc! {"a": {"$in": [[1, 2]]}}),
            ("in-document-value", doc! {"a": {"$in": [{"b": 1}]}}),
            ("in-nan", doc! {"a": {"$in": [f64::NAN]}}),
            ("in-minkey", doc! {"a": {"$in": [Bson::MinKey]}}),
            ("nin-values", doc! {"a": {"$nin": [1, Bson::Null, "abc"]}}),
            ("in-not-an-array", doc! {"a": {"$in": 1}}),
            ("nin-not-an-array", doc! {"a": {"$nin": {"b": 1}}}),
            ("in-nested-operator", doc! {"a": {"$in": [{"$gt": 1}]}}),
            ("in-undefined", doc! {"a": {"$in": [Bson::Undefined]}}),
            ("in-dbref-document-is-a-value", doc! {"a": {"$in": [{"$ref": "c", "$id": 1}]}}),
            ("in-numbers-compare-by-value-across-types", doc! {"a": {"$in": [1_i64, decimal("2.50"), -1.0]}}),
            ("in-signed-zeros-are-equal", doc! {"a": {"$in": [decimal("-0E+3")]}}),
            ("in-nan-of-either-type", doc! {"a": {"$in": [decimal("NaN"), 7]}}),
            ("in-large-long-is-not-the-nearest-double", doc! {"a": {"$in": [9_007_199_254_740_992_i64]}}),
            ("in-double-is-not-the-decimal-it-prints-as", doc! {"a": {"$in": [0.1, decimal("2.5")]}}),
            ("in-string-matches-symbol", doc! {"a": {"$in": ["abc", "1"]}}),
            ("in-symbol-matches-string", doc! {"a": {"$in": [Bson::Symbol("abc".to_owned())]}}),
            ("in-documents-compare-field-order", doc! {"a": {"$in": [{"c": 2, "b": 1}, {"b": 2}]}}),
            ("in-array-and-elements", doc! {"a": {"$in": [[1, 2], 3, [Bson::Null]]}}),
            ("in-maxkey-and-minkey", doc! {"a": {"$in": [Bson::MaxKey, Bson::MinKey]}}),
            ("in-null-and-values", doc! {"a": {"$in": [5, Bson::Null, "x"]}}),
            ("nin-null-and-values", doc! {"a": {"$nin": [5, Bson::Null, 1.0, "abc"]}}),
            ("in-regexes-and-values", doc! {"a": {"$in": [regex("^A", "i"), 2.5, regex("b", "")]}}),
            ("in-duplicates", doc! {"a": {"$in": [1, 1.0, decimal("1"), "abc", "abc"]}}),
            (
                "in-many-values-of-every-type",
                doc! {"a": {"$in": [
                    Bson::MinKey, 1_i64, 2.5, decimal("NaN"), -0.0, 9_007_199_254_740_993_i64, 0.1, "abc", "1",
                    {"b": 1, "c": 2}, [1, 2], true, date(0), Timestamp { time: 1, increment: 1 },
                    oid("000000000000000000000001"), binary(0, &[1, 2]), Bson::JavaScriptCode("x".to_owned()),
                    Bson::MaxKey, -1, f64::INFINITY,
                ]}},
            ),
        ],
    ));
    cases.extend(cases_on(
        "exists",
        &mixed(),
        vec![
            ("exists-true", doc! {"a": {"$exists": true}}),
            ("exists-false", doc! {"a": {"$exists": false}}),
            ("exists-one", doc! {"a": {"$exists": 1}}),
            ("exists-zero", doc! {"a": {"$exists": 0}}),
            ("exists-string-is-true", doc! {"a": {"$exists": "no"}}),
            ("exists-null-is-false", doc! {"a": {"$exists": Bson::Null}}),
            ("exists-document-is-true", doc! {"a": {"$exists": {}}}),
            ("exists-nested-path", doc! {"a.b": {"$exists": true}}),
            ("not-exists-nested-path", doc! {"a.b": {"$exists": false}}),
        ],
    ));
    cases.extend(cases_on(
        "type",
        &mixed(),
        vec![
            ("type-number-alias", doc! {"a": {"$type": "number"}}),
            ("type-double", doc! {"a": {"$type": "double"}}),
            ("type-code-1", doc! {"a": {"$type": 1}}),
            ("type-code-as-double", doc! {"a": {"$type": 16.0}}),
            ("type-code-as-long", doc! {"a": {"$type": 18_i64}}),
            ("type-code-as-decimal", doc! {"a": {"$type": decimal("2")}}),
            ("type-array-matches-arrays", doc! {"a": {"$type": "array"}}),
            ("type-of-elements", doc! {"a": {"$type": "int"}}),
            ("type-list", doc! {"a": {"$type": ["string", "null"]}}),
            ("type-undefined", doc! {"a": {"$type": "undefined"}}),
            ("type-minkey", doc! {"a": {"$type": "minKey"}}),
            ("type-minkey-code", doc! {"a": {"$type": -1}}),
            ("type-maxkey-code", doc! {"a": {"$type": 127}}),
            ("type-decimal", doc! {"a": {"$type": "decimal"}}),
            ("type-javascript", doc! {"a": {"$type": "javascript"}}),
            ("type-javascript-with-scope", doc! {"a": {"$type": "javascriptWithScope"}}),
            ("type-symbol", doc! {"a": {"$type": "symbol"}}),
            ("type-bindata", doc! {"a": {"$type": "binData"}}),
            ("type-object", doc! {"a": {"$type": "object"}}),
            ("type-regex", doc! {"a": {"$type": 11}}),
            ("type-timestamp", doc! {"a": {"$type": "timestamp"}}),
            ("type-date", doc! {"a": {"$type": "date"}}),
            ("type-missing-is-refused", doc! {"a": {"$type": "missing"}}),
            ("type-zero-is-refused", doc! {"a": {"$type": 0}}),
            ("type-unknown-code", doc! {"a": {"$type": 100}}),
            ("type-fractional-code", doc! {"a": {"$type": 2.5}}),
            ("type-empty-list", doc! {"a": {"$type": []}}),
            ("type-document-is-refused", doc! {"a": {"$type": {}}}),
            ("type-unknown-alias", doc! {"a": {"$type": "foo"}}),
            ("type-null-is-refused", doc! {"a": {"$type": Bson::Null}}),
            ("type-list-with-bad-entry", doc! {"a": {"$type": ["string", true]}}),
            ("type-code-too-large", doc! {"a": {"$type": 4_294_967_297_i64}}),
            ("type-nan-code", doc! {"a": {"$type": f64::NAN}}),
        ],
    ));
    cases.extend(cases_on(
        "path",
        &nested(),
        vec![
            ("dotted-through-documents-and-arrays", doc! {"a.b": 1}),
            ("dotted-null-matches-missing-in-elements", doc! {"a.b": Bson::Null}),
            ("dotted-exists", doc! {"a.b": {"$exists": true}}),
            ("dotted-not-exists", doc! {"a.b": {"$exists": false}}),
            ("dotted-ne", doc! {"a.b": {"$ne": 1}}),
            ("dotted-ne-null", doc! {"a.b": {"$ne": Bson::Null}}),
            ("index-of-array", doc! {"a.0": 1}),
            ("index-then-field", doc! {"a.0.b": 1}),
            ("index-of-nested-array", doc! {"a.0.0": 1}),
            ("index-exists", doc! {"a.1": {"$exists": true}}),
            ("index-not-exists", doc! {"a.1": {"$exists": false}}),
            ("index-with-leading-zero-is-a-field-name", doc! {"a.01": "zero-one"}),
            ("index-with-leading-zero-on-an-array", doc! {"a.01": "y"}),
            ("numeric-field-of-a-document", doc! {"a.1": "one"}),
            ("index-past-the-end", doc! {"a.5": {"$exists": true}}),
            ("deep-path", doc! {"a.b.c": 1}),
            ("deep-path-through-two-arrays", doc! {"a.b.c": 3}),
            ("deeper-path", doc! {"a.b.c.d": 2}),
            ("dotted-empty-array", doc! {"a.b": []}),
            ("dotted-size", doc! {"a.b": {"$size": 1}}),
            ("dotted-type-array", doc! {"a.b": {"$type": "array"}}),
            ("size-of-top-level", doc! {"a": {"$size": 2}}),
            ("dotted-in-null", doc! {"a.b": {"$in": [Bson::Null]}}),
            ("dotted-gt", doc! {"a.b": {"$gt": 1}}),
            ("dotted-elem-match", doc! {"a.b": {"$elemMatch": {"$gt": 1}}}),
            ("elem-match-on-field", doc! {"a": {"$elemMatch": {"b": 1}}}),
            ("index-one-then-field", doc! {"a.1.b": 3}),
            ("nested-array-elements-are-not-traversed", doc! {"a": 2}),
            ("nested-array-element-whole", doc! {"a": [2]}),
            ("empty-field-name", doc! {"": 1}),
            ("empty-path-part", doc! {"a.": 2}),
            ("type-null-through-path", doc! {"a.b": {"$type": "null"}}),
            ("eq-document-with-numeric-key", doc! {"a.0": {"b": 2}}),
            ("index-then-index-of-empty", doc! {"a.1.0.0": 2}),
            ("dotted-regex-in-array", doc! {"a": regex("^[xz]$", "")}),
            ("path-of-181-parts-is-too-long", {
                let mut filter = Document::new();
                filter.insert(vec!["a"; 181].join("."), 1);
                filter
            }),
            ("path-of-180-parts", {
                let mut filter = Document::new();
                filter.insert(vec!["a"; 180].join("."), 1);
                filter
            }),
        ],
    ));
    cases.extend(cases_on(
        "array",
        &arrays(),
        vec![
            ("elem-match-value-conditions-together", doc! {"a": {"$elemMatch": {"$gt": 1, "$lt": 5}}}),
            ("elem-match-object", doc! {"a": {"$elemMatch": {"b": 1, "c": 2}}}),
            ("elem-match-one-field", doc! {"a": {"$elemMatch": {"b": 1}}}),
            ("elem-match-empty-matches-documents-and-arrays", doc! {"a": {"$elemMatch": {}}}),
            ("elem-match-in", doc! {"a": {"$elemMatch": {"$in": [1, 3]}}}),
            ("elem-match-nested", doc! {"a": {"$elemMatch": {"$elemMatch": {"$gt": 3}}}}),
            ("elem-match-and", doc! {"a": {"$elemMatch": {"$and": [{"b": 1}]}}}),
            ("elem-match-or", doc! {"a": {"$elemMatch": {"$or": [{"b": 2}, {"c": 2}]}}}),
            ("elem-match-not", doc! {"a": {"$elemMatch": {"$not": {"$gt": 1}}}}),
            ("elem-match-exists", doc! {"a": {"$elemMatch": {"$exists": true}}}),
            ("elem-match-type", doc! {"a": {"$elemMatch": {"$type": "number"}}}),
            ("elem-match-eq-null", doc! {"a": {"$elemMatch": {"$eq": Bson::Null}}}),
            ("elem-match-size", doc! {"a": {"$elemMatch": {"$size": 2}}}),
            ("elem-match-field-elem-match", doc! {"a": {"$elemMatch": {"b": {"$elemMatch": {"$gt": 1}}}}}),
            ("elem-match-regex", doc! {"a": {"$elemMatch": {"$regex": "x"}}}),
            ("elem-match-dotted", doc! {"a": {"$elemMatch": {"b.c": 1}}}),
            ("elem-match-numeric-field", doc! {"a": {"$elemMatch": {"0": 1}}}),
            ("elem-match-not-a-document", doc! {"a": {"$elemMatch": 1}}),
            ("elem-match-where", doc! {"a": {"$elemMatch": {"$where": "true"}}}),
            ("elem-match-expr", doc! {"a": {"$elemMatch": {"$expr": {"$eq": [1, 1]}}}}),
            ("elem-match-text", doc! {"a": {"$elemMatch": {"$text": {"$search": "x"}}}}),
            ("elem-match-and-where", doc! {"a": {"$elemMatch": {"$and": [{"$where": "true"}]}}}),
            ("elem-match-mixed-operator-then-field", doc! {"a": {"$elemMatch": {"$gt": 1, "b": 1}}}),
            ("elem-match-mixed-field-then-operator", doc! {"a": {"$elemMatch": {"b": 1, "$gt": 1}}}),
            ("elem-match-unknown-operator", doc! {"a": {"$elemMatch": {"$foo": 1}}}),
            ("elem-match-dbref-fields", doc! {"a": {"$elemMatch": {"$id": 1}}}),
            ("all-values", doc! {"a": {"$all": [1, 5]}}),
            ("all-empty-matches-nothing", doc! {"a": {"$all": []}}),
            ("all-nested-array", doc! {"a": {"$all": [[1, 2]]}}),
            ("all-elem-match", doc! {"a": {"$all": [{"$elemMatch": {"b": 1}}, {"$elemMatch": {"c": 1}}]}}),
            ("all-scalar-field", doc! {"a": {"$all": [5]}}),
            ("all-regex", doc! {"a": {"$all": [regex("x", "")]}}),
            ("all-elem-match-then-value", doc! {"a": {"$all": [{"$elemMatch": {"b": 1}}, 1]}}),
            ("all-value-then-elem-match", doc! {"a": {"$all": [1, {"$elemMatch": {"b": 1}}]}}),
            ("all-not-an-array", doc! {"a": {"$all": 1}}),
            ("all-operator-document", doc! {"a": {"$all": [{"$gt": 1}]}}),
            ("all-document-value", doc! {"a": {"$all": [{"b": 1, "c": 1}]}}),
            ("all-null", doc! {"a": {"$all": [Bson::Null]}}),
            ("size-one", doc! {"a": {"$size": 1}}),
            ("size-zero", doc! {"a": {"$size": 0}}),
            ("size-negative", doc! {"a": {"$size": -1}}),
            ("size-fractional", doc! {"a": {"$size": 1.5}}),
            ("size-integral-double", doc! {"a": {"$size": 2.0}}),
            ("size-long", doc! {"a": {"$size": 2_i64}}),
            ("size-decimal", doc! {"a": {"$size": decimal("1")}}),
            ("size-string", doc! {"a": {"$size": "1"}}),
            ("size-too-large", doc! {"a": {"$size": 4_294_967_296_i64}}),
            ("size-nan", doc! {"a": {"$size": f64::NAN}}),
            ("size-of-nested-arrays", doc! {"a.0": {"$size": 2}}),
            ("not-size", doc! {"a": {"$not": {"$size": 1}}}),
            ("eq-on-index-of-documents", doc! {"a.0": 1}),
            ("dotted-index-into-nested-array", doc! {"a.1.0": 5}),
        ],
    ));
    cases.extend(cases_on(
        "logical",
        &arrays(),
        vec![
            ("or", doc! {"$or": [{"a": 3}, {"a": 5}]}),
            ("and", doc! {"$and": [{"a": {"$gt": 1}}, {"a": {"$lt": 5}}]}),
            ("nor", doc! {"$nor": [{"a": 3}, {"a": 5}]}),
            ("and-empty", doc! {"$and": []}),
            ("or-empty", doc! {"$or": []}),
            ("nor-empty", doc! {"$nor": []}),
            ("and-not-an-array", doc! {"$and": {"a": 1}}),
            ("or-entry-not-a-document", doc! {"$or": [1]}),
            ("or-empty-entry-matches-all", doc! {"$or": [{}]}),
            ("nested-logical", doc! {"$or": [{"$and": [{"a": 1}, {"a": 10}]}, {"$nor": [{"a": {"$exists": true}}]}]}),
            ("not-gt", doc! {"a": {"$not": {"$gt": 1}}}),
            ("not-regex", doc! {"a": {"$not": regex("^x", "")}}),
            ("not-regex-operator", doc! {"a": {"$not": {"$regex": "x"}}}),
            ("not-empty", doc! {"a": {"$not": {}}}),
            ("not-a-value", doc! {"a": {"$not": 1}}),
            ("not-equality-document", doc! {"a": {"$not": {"b": 1}}}),
            ("not-eq-null", doc! {"a": {"$not": {"$eq": Bson::Null}}}),
            ("not-in", doc! {"a": {"$not": {"$in": [3, 5]}}}),
            ("not-two-conditions", doc! {"a": {"$not": {"$gt": 1, "$lt": 5}}}),
            ("not-elem-match", doc! {"a": {"$not": {"$elemMatch": {"b": 1}}}}),
            ("not-not", doc! {"a": {"$not": {"$not": {"$gt": 4}}}}),
            ("top-level-not", doc! {"$not": {"a": 1}}),
            ("unknown-top-level", doc! {"$foo": 1}),
            ("comment-is-ignored", doc! {"$comment": "anything", "a": 5}),
            ("always-true", doc! {"$alwaysTrue": 1}),
            ("always-false", doc! {"$alwaysFalse": 1}),
            ("always-true-not-one", doc! {"$alwaysTrue": 2}),
            ("always-false-not-a-number", doc! {"$alwaysFalse": true}),
            ("and-with-always-false", doc! {"$and": [{"$alwaysFalse": 1}]}),
        ],
    ));
    cases.extend(cases_on(
        "mod",
        &mixed(),
        vec![
            ("mod", doc! {"a": {"$mod": [2, 1]}}),
            ("mod-negative-remainder", doc! {"a": {"$mod": [2, -1]}}),
            ("mod-fractional-divisor-truncates", doc! {"a": {"$mod": [2.9, 1]}}),
            ("mod-fractional-remainder-truncates", doc! {"a": {"$mod": [2, 1.9]}}),
            ("mod-decimal-arguments", doc! {"a": {"$mod": [decimal("2"), decimal("1")]}}),
            ("mod-one-element", doc! {"a": {"$mod": [5]}}),
            ("mod-three-elements", doc! {"a": {"$mod": [5, 0, 1]}}),
            ("mod-empty", doc! {"a": {"$mod": []}}),
            ("mod-zero-divisor", doc! {"a": {"$mod": [0, 0]}}),
            ("mod-fraction-truncating-to-zero", doc! {"a": {"$mod": [0.5, 0]}}),
            ("mod-string-divisor", doc! {"a": {"$mod": ["5", 0]}}),
            ("mod-string-remainder", doc! {"a": {"$mod": [5, "0"]}}),
            ("mod-nan-divisor", doc! {"a": {"$mod": [f64::NAN, 0]}}),
            ("mod-infinite-remainder", doc! {"a": {"$mod": [2, f64::INFINITY]}}),
            ("mod-huge-divisor", doc! {"a": {"$mod": [1e20, 0]}}),
            ("mod-not-an-array", doc! {"a": {"$mod": 5}}),
            ("mod-negative-divisor", doc! {"a": {"$mod": [-2, 1]}}),
        ],
    ));
    cases.extend(cases_on(
        "regex",
        &strings(),
        vec![
            ("regex", doc! {"s": regex("abc", "")}),
            ("anchored", doc! {"s": regex("^abc$", "")}),
            ("ignore-case", doc! {"s": regex("abc", "i")}),
            ("ignore-case-non-ascii", doc! {"s": regex("über", "i")}),
            ("ignore-case-sharp-s", doc! {"s": regex("STRASSE", "i")}),
            ("regex-operator-with-options", doc! {"s": {"$regex": "abc", "$options": "i"}}),
            ("options-before-regex", doc! {"s": {"$options": "i", "$regex": "abc"}}),
            ("regex-operator-with-regex-value", doc! {"s": {"$regex": regex("abc", "i")}}),
            ("options-in-both", doc! {"s": {"$regex": regex("abc", "i"), "$options": "m"}}),
            ("options-in-both-options-first", doc! {"s": {"$options": "m", "$regex": regex("abc", "i")}}),
            ("options-empty-with-regex-value", doc! {"s": {"$regex": regex("abc", "i"), "$options": ""}}),
            ("options-without-regex", doc! {"s": {"$options": "i"}}),
            ("regex-not-a-string", doc! {"s": {"$regex": 1}}),
            ("options-not-a-string", doc! {"s": {"$regex": "a", "$options": 1}}),
            ("multiline-anchor", doc! {"s": regex("^bc", "m")}),
            ("anchor-without-multiline", doc! {"s": regex("^bc", "")}),
            ("dot-all", doc! {"s": regex("a.bc", "s")}),
            ("dot-excludes-newline", doc! {"s": regex("a.bc", "")}),
            ("extended", doc! {"s": regex("a b c # comment", "x")}),
            ("extended-class-keeps-spaces", doc! {"s": regex("a[ ]b", "x")}),
            ("word-class-is-ascii", doc! {"s": regex("^\\w+$", "")}),
            ("digit-class-is-ascii", doc! {"s": regex("\\d", "")}),
            ("literal-non-ascii", doc! {"s": regex("ü", "")}),
            ("dollar-before-final-newline", doc! {"s": regex("line2$", "")}),
            ("dollar-multiline", doc! {"s": regex("line1$", "m")}),
            ("caret-multiline-second-line", doc! {"s": regex("^line2", "m")}),
            ("caret-multiline-after-final-newline", doc! {"s": regex("^$", "m")}),
            ("start-of-subject", doc! {"s": regex("\\Aline", "m")}),
            ("end-before-final-newline", doc! {"s": regex("2\\Z", "")}),
            ("end-of-subject", doc! {"s": regex("2\\z", "")}),
            ("posix-class", doc! {"s": regex("^[[:alpha:]]+$", "")}),
            ("inline-ignore-case", doc! {"s": regex("(?i)abc", "")}),
            ("lookahead", doc! {"s": regex("a(?=b)", "")}),
            ("lookbehind", doc! {"s": regex("(?<=a)b", "")}),
            ("backreference", doc! {"s": regex("(a)\\1", "")}),
            ("word-boundary", doc! {"s": regex("\\bbb", "")}),
            ("escaped-dot", doc! {"s": regex("a\\.c", "")}),
            ("unicode-property", doc! {"s": regex("^\\p{L}+$", "")}),
            ("hex-escape", doc! {"s": regex("\\x{fc}", "")}),
            ("tab-escape", doc! {"s": regex("\\t", "")}),
            ("crlf", doc! {"s": regex("a\\r$", "m")}),
            ("matches-empty-string", doc! {"s": regex("^$", "")}),
            ("empty-pattern-matches-strings-and-symbols", doc! {"s": regex("", "")}),
            ("unicode-option-is-ignored", doc! {"s": {"$regex": "abc", "$options": "u"}}),
            ("in-with-regexes", doc! {"s": {"$in": [regex("^A", ""), "abc"]}}),
            ("nin-regex", doc! {"s": {"$nin": [regex("b", "")]}}),
            ("not-regex", doc! {"s": {"$not": regex("b", "")}}),
            ("eq-regex-value", doc! {"s": {"$eq": regex("abc", "i")}}),
            ("eq-regex-value-no-options", doc! {"s": {"$eq": regex("abc", "")}}),
            ("all-regexes", doc! {"s": {"$all": [regex("x", ""), regex("a", "")]}}),
            ("unclosed-group", doc! {"s": regex("(", "")}),
            ("unmatched-parenthesis", doc! {"s": regex("a)", "")}),
            ("invalid-flag", doc! {"s": regex("a", "z")}),
            ("invalid-flag-in-options", doc! {"s": {"$regex": "a", "$options": "iq"}}),
            ("unclosed-class", doc! {"s": regex("[a-", "")}),
            ("quantifier-out-of-order", doc! {"s": regex("a{2,1}", "")}),
            ("nothing-to-repeat", doc! {"s": regex("*a", "")}),
            ("trailing-backslash", doc! {"s": regex("a\\", "")}),
            ("class-range-out-of-order", doc! {"s": regex("[z-a]", "")}),
            ("unknown-escape", doc! {"s": regex("\\i", "")}),
            ("nul-in-pattern", doc! {"s": {"$regex": "a\u{0}b"}}),
            ("pattern-of-32764-bytes", doc! {"s": {"$regex": "a".repeat(32_764)}}),
            ("pattern-of-32765-bytes-is-too-long", doc! {"s": {"$regex": "a".repeat(32_765)}}),
            ("pattern-length-counts-bytes", doc! {"s": {"$regex": "é".repeat(16_383)}}),
            ("quantifier-number-too-big", doc! {"s": regex("a{65536}", "")}),
            ("quantifier-largest-number", doc! {"s": regex("a{2,65535}", "")}),
            ("brace-without-low-count-is-literal", doc! {"s": regex("a{,2}", "")}),
            ("brace-with-space-is-literal", doc! {"s": regex("a{ 1}", "")}),
        ],
    ));
    let nested_groups = |depth: usize| format!("{}a{}", "(".repeat(depth), ")".repeat(depth));
    cases.extend(cases_on(
        "regex-syntax",
        &[
            doc! {"_id": 1, "s": "a<b"},
            doc! {"_id": 2, "s": "c>d"},
            doc! {"_id": 3, "s": "abbb"},
            doc! {"_id": 4, "s": "abab"},
            doc! {"_id": 5, "s": "aA"},
            doc! {"_id": 6, "s": "Aa"},
            doc! {"_id": 7, "s": "a"},
            doc! {"_id": 8, "s": "É"},
            doc! {"_id": 9, "s": "é"},
            doc! {"_id": 10, "s": "ab"},
            doc! {"_id": 11, "s": "aa"},
            doc! {"_id": 12, "s": "aaa"},
            doc! {"_id": 13, "s": "x"},
        ],
        vec![
            ("angle-brackets-are-literal", doc! {"s": regex("a<b|c>", "")}),
            ("angle-brackets-in-a-class", doc! {"s": regex("[<>]", "")}),
            ("quantifier-after-a-quotation-repeats-its-last-character", doc! {"s": regex("^\\Qab\\E+$", "")}),
            ("quantifier-after-an-empty-quotation", doc! {"s": regex("^a\\Q\\E+$", "")}),
            ("quantifier-after-a-comment", doc! {"s": regex("^a(?#c)+$", "")}),
            ("quantifier-after-extended-space", doc! {"s": regex("^a +$", "x")}),
            ("lazy-modifier-after-a-comment", doc! {"s": regex("^(a+(?#c)?)(a*)$", "")}),
            ("quantified-option-setting-is-refused", doc! {"s": regex("^a(?i)+$", "")}),
            ("back-reference-follows-the-i-option", doc! {"s": regex("^(a)\\1$", "i")}),
            ("back-reference-follows-inline-i", doc! {"s": regex("^(a)(?i)\\1$", "")}),
            ("back-reference-outside-inline-i", doc! {"s": regex("^(?i:(a))\\1$", "")}),
            ("named-back-reference-follows-the-i-option", doc! {"s": regex("^(?<n>a)\\k<n>$", "i")}),
            ("any-property", doc! {"s": regex("^\\p{Any}$", "")}),
            ("any-property-in-a-class", doc! {"s": regex("^[\\p{Any}]$", "")}),
            ("negated-any-property-in-a-class", doc! {"s": regex("^[^\\p{Any}]$", "")}),
            ("not-any-property-beside-a-character", doc! {"s": regex("^[x\\P{Any}]$", "")}),
            ("properties-ignore-the-i-option", doc! {"s": regex("^\\p{Lu}$", "i")}),
            ("properties-in-a-class-ignore-the-i-option", doc! {"s": regex("^[\\p{Lu}x]$", "i")}),
            ("negated-class-of-a-property-and-a-character", doc! {"s": regex("^[^\\p{Lu}a]$", "i")}),
            ("groups-nest-40-deep", doc! {"s": regex(&nested_groups(40), "")}),
            ("groups-nested-251-deep-are-refused", doc! {"s": regex(&nested_groups(251), "")}),
            ("groups-nested-10000-deep-are-refused", doc! {"s": regex(&nested_groups(10_000), "")}),
            ("quantified-caret-is-refused", doc! {"s": regex("^+a", "")}),
            ("quantified-start-of-subject-is-refused", doc! {"s": regex("\\A{2}a", "")}),
            ("quantified-dollar-is-refused", doc! {"s": regex("a$+", "")}),
            ("quantified-word-boundary-is-refused", doc! {"s": regex("\\b*a", "")}),
            ("quantified-assertion-after-a-comment-is-refused", doc! {"s": regex("a\\z(?#c)?", "")}),
            ("quantified-lookahead", doc! {"s": regex("^(?=a)+a", "")}),
            ("optional-negative-lookahead", doc! {"s": regex("^(?!b)?a", "")}),
            ("lookahead-repeated-at-least-twice", doc! {"s": regex("^(?=a){2,5}.b", "")}),
            ("lookahead-repeated-zero-times-is-never-obeyed", doc! {"s": regex("^(?=b){0}a", "")}),
            ("optional-lookahead-sets-its-group", doc! {"s": regex("^(?=(a))?\\1", "")}),
            ("lazy-optional-lookahead-sets-its-group", doc! {"s": regex("^(?=(a))??\\1", "")}),
            ("lookahead-never-obeyed-keeps-its-group-number", doc! {"s": regex("^(?=(b)){0}(a)\\2", "")}),
            ("repeated-lookbehind", doc! {"s": regex("b(?<=b)+$", "")}),
            ("repeated-named-group", doc! {"s": regex("^(?<n>a)+$", "")}),
            ("lookbehind-of-alternatives-of-different-lengths", doc! {"s": regex("(?<=a|bc)b", "")}),
            ("lookbehind-of-a-reference", doc! {"s": regex("(a)(?<=\\1)b", "")}),
        ],
    ));
    // PCRE2 refuses a lookbehind that is not of a fixed length (51091); fancy-regex takes variable
    // lengths with its `variable-lookbehinds` feature, which bsonic builds it without.
    for (name, pattern) in [
        ("repeat", "(?<=a+)b"),
        ("optional", "(?<=ab?)b"),
        ("bounded-repeat", "(?<=a{1,2})b"),
        ("negative-class-repeat", "(?<!\\w*)b"),
    ] {
        cases.push(
            find(
                format!("filter/regex-syntax/lookbehind-of-a-{name}-is-not-fixed-length"),
                &[doc! {"_id": 1, "s": "ab"}],
                doc! {"s": regex(pattern, "")},
            )
            .refused(),
        );
    }
    cases.push(
        find(
            "filter/regex-syntax/groups-nest-250-deep",
            &[doc! {"_id": 1, "s": "a"}],
            doc! {"s": regex(&nested_groups(250), "")},
        )
        .refused(),
    );
    let regex_texts = [
        "a-b", "x.y@z", "-", ":", "5", "z", "ab", "a b", "[", "]", "89g", "A", "aa", "abb", "aba", "aa2", "\u{1}8",
        "ab:]]", "AAA", "1-2", "a.b-c@d", "@000",
    ];
    let regex_documents: Vec<Document> =
        regex_texts.iter().enumerate().map(|(index, text)| doc! {"_id": index as i32 + 1, "s": *text}).collect();
    cases.extend(cases_on(
        "regex-classes",
        &regex_documents,
        vec![
            ("hyphen-after-a-class-escape-is-refused", doc! {"s": regex("[\\w-.]+@", "")}),
            ("hyphen-after-a-digit-class-is-refused", doc! {"s": regex("[\\d-z]", "")}),
            ("hyphen-after-a-property-is-refused", doc! {"s": regex("[\\p{L}-z]", "")}),
            ("hyphen-after-a-posix-class-is-refused", doc! {"s": regex("[[:alpha:]-z]", "")}),
            ("hyphen-after-a-class-before-an-escape-is-refused", doc! {"s": regex("[\\d-\\-]", "")}),
            ("range-to-a-posix-class-is-refused", doc! {"s": regex("[a-[:digit:]]", "")}),
            ("range-to-a-class-escape-is-refused", doc! {"s": regex("[a-\\d]", "")}),
            ("hyphen-ending-a-class-after-an-escape", doc! {"s": regex("^[\\w-]+$", "")}),
            ("hyphen-ending-a-class-after-a-posix-class", doc! {"s": regex("^[[:digit:]-]+$", "")}),
            ("hyphen-at-the-end-of-a-class-of-escapes", doc! {"s": regex("^[\\w.-]+@", "")}),
            ("posix-class-outside-a-class-is-refused", doc! {"s": regex("[:alpha:]+", "")}),
            ("unknown-posix-class-outside-a-class-is-refused", doc! {"s": regex("[:foo:]", "")}),
            ("collating-element-outside-a-class-is-refused", doc! {"s": regex("[.a.]", "")}),
            ("posix-name-with-an-escaped-bracket-outside-a-class-is-refused", doc! {"s": regex("[:a\\]:]", "")}),
            ("colon-without-its-closing-is-a-character", doc! {"s": regex("^[:a]$", "")}),
            ("bracket-before-the-closing-ends-a-posix-name", doc! {"s": regex("^[[:a]b:]]$", "")}),
            ("second-posix-opening-ends-the-first", doc! {"s": regex("^[[:a[:digit:]]+$", "")}),
            ("escaped-bracket-in-a-posix-name-is-refused", doc! {"s": regex("[[:a\\]b:]]", "")}),
            ("start-of-a-word", doc! {"s": regex("[[:<:]]a", "")}),
            ("end-of-a-word", doc! {"s": regex("a[[:>:]]", "")}),
            ("repeated-start-of-a-word", doc! {"s": regex("[[:<:]]*b", "")}),
            ("word-edge-inside-a-class-is-refused", doc! {"s": regex("[a[:<:]]", "")}),
            ("escapes-of-literals-in-a-class", doc! {"s": regex("^[\\8\\9\\g]+$", "")}),
            ("named-code-point-in-a-class", doc! {"s": regex("^[\\N{U+41}]+$", "")}),
            ("any-but-newline-in-a-class-is-refused", doc! {"s": regex("[\\N]", "")}),
            ("counted-any-but-newline-in-a-class-is-refused", doc! {"s": regex("[\\N{2}]", "")}),
            ("back-reference-escape-in-a-class-is-refused", doc! {"s": regex("[\\k]", "")}),
            ("single-byte-escape-in-a-class-is-refused", doc! {"s": regex("[\\C]", "")}),
            ("case-escape-in-a-class-is-refused", doc! {"s": regex("[\\u]", "")}),
            ("unknown-escape-in-a-class-is-refused", doc! {"s": regex("[\\i]", "")}),
        ],
    ));
    let long_name = |length: usize| format!("^(?<{}>a)", "n".repeat(length));
    cases.extend(cases_on(
        "regex-escapes",
        &regex_documents,
        vec![
            ("case-escape-is-refused", doc! {"s": regex("\\L", "")}),
            ("braced-code-points", doc! {"s": regex("^\\x{0041}\\o{101}\\N{U+41}$", "")}),
            ("repeated-named-code-point", doc! {"s": regex("^\\N{U+41}+$", "")}),
            ("counted-any-but-newline", doc! {"s": regex("^\\N{2}$", "")}),
            ("named-character-is-refused", doc! {"s": regex("\\N{name}", "")}),
            ("hex-escape-without-digits-is-refused", doc! {"s": regex("\\x{}", "")}),
            ("hex-escape-without-its-brace-is-refused", doc! {"s": regex("\\x{41", "")}),
            ("hex-escape-with-a-space-is-refused", doc! {"s": regex("\\x{ 41}", "")}),
            ("code-point-beyond-unicode-is-refused", doc! {"s": regex("\\x{110000}", "")}),
            ("surrogate-code-point-is-refused", doc! {"s": regex("\\x{d800}", "")}),
            ("octal-surrogate-is-refused", doc! {"s": regex("\\o{154000}", "")}),
            ("non-octal-digit-is-refused", doc! {"s": regex("\\o{8}", "")}),
            ("named-code-point-without-digits-is-refused", doc! {"s": regex("\\N{U+}", "")}),
            ("octal-escape", doc! {"s": regex("^\\101+$", "")}),
            ("octal-escape-then-a-digit", doc! {"s": regex("^\\18$", "")}),
            ("octal-escape-of-a-number-too-big-for-a-group", doc! {"s": regex("^\\100000$", "")}),
            ("reference-starting-with-9-too-big-is-refused", doc! {"s": regex("\\99999", "")}),
            ("reference-starting-with-8-too-big-is-refused", doc! {"s": regex("(a)\\800000", "")}),
            ("reference-too-big-before-a-later-error", doc! {"s": regex("\\99999[", "")}),
        ],
    ));
    cases.extend(cases_on(
        "regex-groups",
        &regex_documents,
        vec![
            ("duplicate-names-are-refused", doc! {"s": regex("(?<n>a)(?<n>b)", "")}),
            ("duplicate-names-in-alternatives-are-refused", doc! {"s": regex("(?P<n>a)|(?P<n>b)", "")}),
            ("duplicate-names-of-two-syntaxes-are-refused", doc! {"s": regex("(?'n'a)(?<n>b)", "")}),
            ("duplicate-name-before-a-later-error", doc! {"s": regex("(?<n>a)(?<n>b)[", "")}),
            ("unicode-group-name", doc! {"s": regex("^(?<é>a)\\k<é>$", "")}),
            ("name-of-32-bytes", doc! {"s": regex(&long_name(32), "")}),
            ("name-of-33-bytes-is-refused", doc! {"s": regex(&long_name(33), "")}),
            ("name-starting-with-a-digit-is-refused", doc! {"s": regex("(?<1a>x)", "")}),
            ("name-with-a-hyphen-is-refused", doc! {"s": regex("(?<a-b>x)", "")}),
            ("empty-name-is-refused", doc! {"s": regex("(?<>a)", "")}),
            ("unknown-python-group-is-refused", doc! {"s": regex("(?Px)", "")}),
            ("reference-by-a-number-in-angle-brackets-is-refused", doc! {"s": regex("(a)\\k<1>", "")}),
            ("relative-back-reference", doc! {"s": regex("^(a)(b)\\g{-1}$", "")}),
            ("relative-back-reference-without-braces", doc! {"s": regex("^(a)(b)\\g-2$", "")}),
            ("back-reference-by-g-and-a-number", doc! {"s": regex("^(a)\\g1$", "")}),
            ("named-back-references", doc! {"s": regex("^(?<n>a)\\g{n}(?P=n)$", "")}),
            ("digit-after-a-reference-is-a-literal", doc! {"s": regex("^(a)\\g{1}2$", "")}),
            ("reference-to-no-group-is-refused", doc! {"s": regex("\\8", "")}),
            ("reference-to-a-later-number-that-never-opens-is-refused", doc! {"s": regex("(a)\\2", "")}),
            ("reference-to-group-zero-is-refused", doc! {"s": regex("\\g{0}", "")}),
            ("relative-reference-before-any-group-is-refused", doc! {"s": regex("\\g{-1}", "")}),
            ("forward-relative-reference-to-no-group-is-refused", doc! {"s": regex("\\g+1", "")}),
            ("reference-to-no-name-is-refused", doc! {"s": regex("\\k<x>", "")}),
            ("relative-zero-is-refused", doc! {"s": regex("(a)\\g{+0}", "")}),
            ("group-number-too-big-is-refused", doc! {"s": regex("(a)\\g{65536}", "")}),
            ("syntax-error-before-a-reference-to-no-group", doc! {"s": regex("\\8[", "")}),
        ],
    ));
    for (name, pattern) in [
        ("reference-to-a-later-group", "\\2(a)(b)"),
        ("reference-to-a-later-name", "\\k<x>(?<x>a)"),
        ("subroutine-call", "^(a|b)\\g<1>$"),
        ("duplicate-names-allowed-by-j", "(?J)(?<n>a)|(?<n>b)"),
    ] {
        cases.push(
            find(format!("filter/regex-groups/{name}"), &regex_documents, doc! {"s": regex(pattern, "")}).refused(),
        );
    }
    cases.extend(cases_on(
        "dbref",
        &[
            doc! {"_id": 1, "r": {"$ref": "c", "$id": 1}},
            doc! {"_id": 2, "r": {"$ref": "c", "$id": 2, "$db": "d"}},
            doc! {"_id": 3, "r": [{"$ref": "c", "$id": 1}, {"$ref": "o", "$id": 3}]},
            doc! {"_id": 4, "r": {"$id": 1}},
        ],
        vec![
            ("dbref-field-id", doc! {"r.$id": 1}),
            ("dbref-field-ref", doc! {"r.$ref": "o"}),
            ("dbref-field-db", doc! {"r.$db": "d"}),
            ("dbref-document-equality", doc! {"r": {"$ref": "c", "$id": 1}}),
            ("dbref-document-in-elem-match", doc! {"r": {"$elemMatch": {"$ref": "c"}}}),
            ("top-level-dbref-fields", doc! {"$id": 1}),
            ("dbref-id-alone-is-an-operator", doc! {"r": {"$id": 1}}),
        ],
    ));
    cases.extend(cases_on("expr", &mixed(), expr_on_values()));
    cases.extend(cases_on("expr", &expr_documents(), expr_on_documents()));
    cases.extend(cases_on("expr", &key_documents(), expr_on_keys()));
    cases.extend(
        cases_on(
            "refused",
            &mixed(),
            vec![
                ("where", doc! {"$where": "this.a == 1"}),
                ("text", doc! {"$text": {"$search": "a"}}),
                ("json-schema", doc! {"$jsonSchema": {}}),
                ("geo-within", doc! {"a": {"$geoWithin": {"$center": [[0, 0], 1]}}}),
                ("near", doc! {"a": {"$near": [0, 0]}}),
                ("bits-all-set", doc! {"a": {"$bitsAllSet": 1}}),
                ("sample-rate", doc! {"$sampleRate": 0.5}),
            ],
        )
        .into_iter()
        .map(Case::refused),
    );
    cases
}
