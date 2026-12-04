//! Aggregation expressions, computed by the projection of a find: each operator's values, the
//! types it refuses, null and missing arguments, and what the server folds before it runs.

use bson::{Bson, Document, doc};

use crate::filters::{date, decimal};
use crate::harness::{Case, find};

/// Values of several types in the same fields.
fn values() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": 1, "b": 2.5, "s": "Hello", "arr": [1, 2, 3], "o": {"x": 1}},
        doc! {"_id": 2, "a": 5_i64, "b": decimal("1.5"), "s": "ÄÖ ü", "arr": [], "o": {}},
        doc! {"_id": 3, "a": Bson::Null, "b": -0.0, "s": "", "arr": [[1], {"x": 2}, Bson::Null], "o": Bson::Null},
        doc! {"_id": 4},
        doc! {"_id": 5, "a": i32::MAX, "b": f64::NAN, "s": "x", "arr": ["b", "a"], "o": {"x": {"y": [1, 2]}}},
    ]
}

/// Numbers only, for operators that refuse other types.
fn numbers() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": 7, "b": 2},
        doc! {"_id": 2, "a": -7_i64, "b": 3.5},
        doc! {"_id": 3, "a": i32::MAX, "b": i32::MAX},
        doc! {"_id": 4, "a": i64::MAX, "b": 2_i64},
        doc! {"_id": 5, "a": decimal("10.5"), "b": 4},
        doc! {"_id": 6, "a": -0.0, "b": f64::INFINITY},
        doc! {"_id": 7, "a": f64::NAN, "b": 1},
        doc! {"_id": 8, "a": Bson::Null, "b": 1},
        doc! {"_id": 9, "b": 1},
        doc! {"_id": 10, "a": i32::MIN, "b": -1},
    ]
}

fn computed(rule: &str, documents: &[Document], expression: impl Into<Bson>) -> Case {
    find(format!("expression/{rule}"), documents, doc! {}).projection(doc! {"r": expression.into()})
}

pub fn cases() -> Vec<Case> {
    let mut cases = arithmetic();
    cases.extend(comparisons());
    cases.extend(logic());
    cases.extend(strings());
    cases.extend(arrays());
    cases.extend(variables());
    cases.extend(accumulators());
    cases.extend(folding());
    cases.extend(parsing());
    cases
}

fn arithmetic() -> Vec<Case> {
    let numbers = numbers();
    let values = values();
    vec![
        computed("add-numbers", &numbers, doc! {"$add": ["$a", "$b"]}),
        computed("add-three", &numbers, doc! {"$add": ["$a", "$b", 1]}),
        computed("add-nothing", &numbers, doc! {"$add": []}),
        computed("add-a-date", &[doc! {"_id": 1, "d": date(1000)}], doc! {"$add": ["$d", 1.6, 1_i64]}),
        computed("add-two-dates", &[doc! {"_id": 1, "d": date(1000)}], doc! {"$add": ["$d", "$d"]}),
        computed("add-a-string", &values, doc! {"$add": ["$s", 1]}),
        computed("add-int-overflow-to-long", &numbers, doc! {"$add": ["$a", 1]}),
        computed("add-long-overflow-to-double", &numbers, doc! {"$add": ["$a", i64::MAX]}),
        computed("subtract-numbers", &numbers, doc! {"$subtract": ["$a", "$b"]}),
        computed(
            "subtract-dates",
            &[doc! {"_id": 1, "d": date(5000), "e": date(1500)}],
            doc! {"$subtract": ["$d", "$e"]},
        ),
        computed("subtract-from-a-date", &[doc! {"_id": 1, "d": date(5000)}], doc! {"$subtract": ["$d", 1.5]}),
        computed("subtract-a-date", &[doc! {"_id": 1, "d": date(5000)}], doc! {"$subtract": [1, "$d"]}),
        computed("subtract-a-string", &values, doc! {"$subtract": ["$a", "$s"]}),
        computed("subtract-arity", &numbers, doc! {"$subtract": ["$a"]}),
        computed("multiply-numbers", &numbers, doc! {"$multiply": ["$a", "$b"]}),
        computed("multiply-nothing", &numbers, doc! {"$multiply": []}),
        computed("multiply-a-string", &values, doc! {"$multiply": ["$a", "$s"]}),
        computed("divide-numbers", &numbers, doc! {"$divide": ["$a", "$b"]}),
        computed("divide-by-zero", &numbers, doc! {"$divide": ["$a", 0]}),
        computed("divide-a-string", &values, doc! {"$divide": ["$s", 2]}),
        computed("mod-numbers", &numbers, doc! {"$mod": ["$a", "$b"]}),
        computed("mod-by-zero", &numbers, doc! {"$mod": ["$a", 0]}),
        computed("mod-by-a-double-zero", &[doc! {"_id": 1, "a": 2.5}], doc! {"$mod": ["$a", 0.0]}),
        computed("abs", &numbers, doc! {"$abs": "$a"}),
        computed("abs-of-the-least-long", &[doc! {"_id": 1, "a": i64::MIN}], doc! {"$abs": "$a"}),
        computed("abs-of-a-string", &values, doc! {"$abs": "$s"}),
        computed("abs-arity", &numbers, doc! {"$abs": ["$a", 1]}),
        computed("ceil", &numbers, doc! {"$ceil": "$b"}),
        computed("floor", &numbers, doc! {"$floor": "$a"}),
        computed(
            "floor-of-decimals",
            &[doc! {"_id": 1, "a": decimal("-2.5")}, doc! {"_id": 2, "a": decimal("1E+2")}],
            doc! {"$floor": "$a"},
        ),
        computed("ceil-of-a-string", &values, doc! {"$ceil": "$s"}),
    ]
}

fn comparisons() -> Vec<Case> {
    let values = values();
    let mut cases = Vec::new();
    for operator in ["$cmp", "$eq", "$ne", "$gt", "$gte", "$lt", "$lte"] {
        let name = &operator[1..];
        cases.push(computed(&format!("{name}-of-fields"), &values, doc! {operator: ["$a", "$b"]}));
        cases.push(computed(&format!("{name}-with-a-constant"), &values, doc! {operator: ["$a", 1]}));
    }
    cases.extend([
        computed("eq-missing-and-null", &values, doc! {"$eq": ["$nope", Bson::Null]}),
        computed("lt-missing-and-null", &values, doc! {"$lt": ["$nope", Bson::Null]}),
        computed("eq-missing-and-missing", &values, doc! {"$eq": ["$nope", "$other"]}),
        computed("cmp-arrays", &values, doc! {"$cmp": ["$arr", [1, 2]]}),
        computed("eq-numbers-of-other-types", &values, doc! {"$eq": ["$a", 1.0]}),
        computed("cmp-arity", &values, doc! {"$cmp": ["$a"]}),
        computed("eq-not-an-array", &values, doc! {"$eq": "$a"}),
    ]);
    cases
}

fn logic() -> Vec<Case> {
    let values = values();
    vec![
        computed("and-of-fields", &values, doc! {"$and": ["$a", "$s"]}),
        computed("and-of-nothing", &values, doc! {"$and": []}),
        computed("or-of-fields", &values, doc! {"$or": ["$a", "$o"]}),
        computed("or-of-nothing", &values, doc! {"$or": []}),
        computed("not-of-a-field", &values, doc! {"$not": "$a"}),
        computed("not-of-an-array", &values, doc! {"$not": ["$arr"]}),
        computed("not-arity", &values, doc! {"$not": [1, 2]}),
        computed("truthiness", &values, doc! {"$and": ["$b"]}),
        computed("cond-array-form", &values, doc! {"$cond": ["$a", "yes", "no"]}),
        computed("cond-object-form", &values, doc! {"$cond": {"if": "$s", "then": "$s", "else": "$$REMOVE"}}),
        computed("cond-missing-then", &values, doc! {"$cond": {"if": "$s", "else": 1}}),
        computed("cond-unknown-argument", &values, doc! {"$cond": {"if": 1, "then": 1, "else": 1, "x": 1}}),
        computed("cond-arity", &values, doc! {"$cond": [1, 2]}),
        computed("if-null", &values, doc! {"$ifNull": ["$a", "$s", "none"]}),
        computed("if-null-of-missing", &values, doc! {"$ifNull": ["$nope", "$a"]}),
        computed("if-null-arity", &values, doc! {"$ifNull": ["$a"]}),
        computed(
            "switch",
            &values,
            doc! {"$switch": {"branches": [{"case": {"$eq": ["$a", 1]}, "then": "one"}, {"case": "$s", "then": "$s"}], "default": "other"}},
        ),
        computed(
            "switch-without-a-default",
            &values,
            doc! {"$switch": {"branches": [{"case": {"$eq": ["$a", 1]}, "then": "one"}]}},
        ),
        computed("switch-without-branches", &values, doc! {"$switch": {"branches": [], "default": 1}}),
        computed("switch-not-an-object", &values, doc! {"$switch": 1}),
        computed("switch-branch-without-a-case", &values, doc! {"$switch": {"branches": [{"then": 1}]}}),
        computed("switch-unknown-argument", &values, doc! {"$switch": {"branches": [], "x": 1}}),
    ]
}

fn strings() -> Vec<Case> {
    let values = values();
    vec![
        computed("concat", &values, doc! {"$concat": ["$s", "-", "$s"]}),
        computed("concat-of-nothing", &values, doc! {"$concat": []}),
        computed("concat-a-number", &values, doc! {"$concat": ["$s", "$a"]}),
        computed("to-lower", &values, doc! {"$toLower": "$s"}),
        computed("to-upper", &values, doc! {"$toUpper": "$s"}),
        computed("to-upper-of-other-types", &values, doc! {"$toUpper": "$b"}),
        computed("to-upper-of-an-array", &values, doc! {"$toUpper": ["$arr"]}),
        computed("str-len-bytes", &values, doc! {"$strLenBytes": "$s"}),
        computed("str-len-code-points", &values, doc! {"$strLenCP": "$s"}),
        computed("str-len-of-a-number", &values, doc! {"$strLenCP": "$a"}),
        computed("type", &values, doc! {"$type": "$a"}),
        computed(
            "type-of-every-field",
            &values,
            doc! {"$concat": [{"$type": "$o"}, {"$type": "$arr"}, {"$type": "$b"}]},
        ),
    ]
}

fn arrays() -> Vec<Case> {
    let values = values();
    vec![
        computed("array-elem-at", &values, doc! {"$arrayElemAt": ["$arr", 1]}),
        computed("array-elem-at-from-the-end", &values, doc! {"$arrayElemAt": ["$arr", -1]}),
        computed("array-elem-at-past-the-end", &values, doc! {"$arrayElemAt": ["$arr", 9]}),
        computed("array-elem-at-of-a-number", &values, doc! {"$arrayElemAt": ["$a", 0]}),
        computed("array-elem-at-fraction", &values, doc! {"$arrayElemAt": ["$arr", 0.5]}),
        computed("concat-arrays", &values, doc! {"$concatArrays": ["$arr", [9], "$arr"]}),
        computed("concat-arrays-of-a-number", &values, doc! {"$concatArrays": ["$arr", "$a"]}),
        computed("filter", &values, doc! {"$filter": {"input": "$arr", "as": "v", "cond": {"$gte": ["$$v", 2]}}}),
        computed("filter-this", &values, doc! {"$filter": {"input": "$arr", "cond": "$$this"}}),
        computed("filter-limit", &values, doc! {"$filter": {"input": "$arr", "cond": true, "limit": 1}}),
        computed("filter-of-a-number", &values, doc! {"$filter": {"input": "$a", "cond": true}}),
        computed("filter-without-a-cond", &values, doc! {"$filter": {"input": "$arr"}}),
        computed("first", &values, doc! {"$first": "$arr"}),
        computed("last", &values, doc! {"$last": "$arr"}),
        computed("first-of-a-number", &values, doc! {"$first": "$a"}),
        computed("in", &values, doc! {"$in": [2, "$arr"]}),
        computed("in-of-a-number", &values, doc! {"$in": [2, "$a"]}),
        computed("is-array", &values, doc! {"$isArray": "$arr"}),
        computed("is-array-of-a-literal-array", &values, doc! {"$isArray": [[1]]}),
        computed("map", &values, doc! {"$map": {"input": "$arr", "as": "v", "in": {"$type": "$$v"}}}),
        computed("map-this", &values, doc! {"$map": {"input": "$arr", "in": ["$$this", "$_id"]}}),
        computed("map-of-a-number", &values, doc! {"$map": {"input": "$a", "in": 1}}),
        computed("map-bad-variable", &values, doc! {"$map": {"input": "$arr", "as": "V", "in": 1}}),
        computed("reverse-array", &values, doc! {"$reverseArray": "$arr"}),
        computed("reverse-array-of-a-number", &values, doc! {"$reverseArray": "$a"}),
        computed("size", &values, doc! {"$size": "$arr"}),
        computed("size-of-a-number", &values, doc! {"$size": "$a"}),
        computed("slice", &values, doc! {"$slice": ["$arr", 1]}),
        computed("slice-from-the-end", &values, doc! {"$slice": ["$arr", -2]}),
        computed("slice-position-and-count", &values, doc! {"$slice": ["$arr", 1, 1]}),
        computed("slice-negative-position", &values, doc! {"$slice": ["$arr", -2, 1]}),
        computed("slice-zero-count", &values, doc! {"$slice": ["$arr", 0, 0]}),
        computed("slice-of-a-number", &values, doc! {"$slice": ["$a", 1]}),
        computed("slice-fraction", &values, doc! {"$slice": ["$arr", 1.5]}),
    ]
}

fn variables() -> Vec<Case> {
    let values = values();
    vec![
        computed("let", &values, doc! {"$let": {"vars": {"x": "$a", "y": 2}, "in": ["$$x", "$$y"]}}),
        computed(
            "let-shadows",
            &values,
            doc! {"$let": {"vars": {"x": 1}, "in": {"$let": {"vars": {"x": 2}, "in": "$$x"}}}},
        ),
        computed("let-undefined-variable", &values, doc! {"$let": {"vars": {}, "in": "$$x"}}),
        computed("let-bad-name", &values, doc! {"$let": {"vars": {"X": 1}, "in": 1}}),
        computed("let-missing-in", &values, doc! {"$let": {"vars": {}}}),
        computed("current", &values, doc! {"$ifNull": ["$$CURRENT.o.x", "none"]}),
        computed("root-path", &values, "$$ROOT.s"),
        computed("now-is-a-date", &values, doc! {"$type": "$$NOW"}),
        computed("remove-in-an-array", &values, doc! {"$literal": 1}),
        computed("array-with-a-missing-value", &values, ["$nope", "$a"]),
        computed("path-through-an-array", &values, "$arr.x"),
        computed("path-through-nested-arrays", &[doc! {"_id": 1, "a": [[{"b": 1}], {"b": 2}, 3]}], "$a.b"),
        computed("system-variable-that-is-unknown", &values, "$$FOO"),
        computed("undefined-user-variable", &values, "$$foo"),
    ]
}

fn accumulators() -> Vec<Case> {
    let numbers = numbers();
    let values = values();
    vec![
        computed("sum-of-fields", &numbers, doc! {"$sum": ["$a", "$b"]}),
        computed("sum-of-an-array", &values, doc! {"$sum": "$arr"}),
        computed("sum-of-one-field", &numbers, doc! {"$sum": "$a"}),
        computed("sum-of-strings-is-zero", &values, doc! {"$sum": ["$s", "$o"]}),
        computed(
            "sum-of-tenths",
            &[doc! {"_id": 1, "a": [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]}],
            doc! {"$sum": "$a"},
        ),
        computed("sum-of-long-overflow", &[doc! {"_id": 1, "a": [i64::MAX, 1_i64]}], doc! {"$sum": "$a"}),
        computed("sum-of-int-overflow", &[doc! {"_id": 1, "a": [i32::MAX, 1]}], doc! {"$sum": "$a"}),
        computed("sum-with-a-decimal", &[doc! {"_id": 1, "a": [0.1, decimal("0.2"), 1_i64]}], doc! {"$sum": "$a"}),
        computed("avg-of-fields", &numbers, doc! {"$avg": ["$a", "$b"]}),
        computed("avg-of-an-array", &values, doc! {"$avg": "$arr"}),
        computed("avg-of-nothing-is-null", &values, doc! {"$avg": []}),
        computed("min-of-fields", &values, doc! {"$min": ["$a", "$b", "$s"]}),
        computed("max-of-fields", &values, doc! {"$max": ["$a", "$b", "$s"]}),
        computed("max-of-an-array", &values, doc! {"$max": "$arr"}),
        computed("min-of-nothing-is-null", &values, doc! {"$min": "$nope"}),
        computed("merge-objects", &values, doc! {"$mergeObjects": ["$o", {"y": "$a"}]}),
        computed("merge-objects-of-an-array", &values, doc! {"$mergeObjects": [[{"x": 5}]]}),
        computed("merge-objects-of-a-number", &values, doc! {"$mergeObjects": ["$o", "$a"]}),
        computed("merge-objects-keeps-the-first-place", &values, doc! {"$mergeObjects": [{"x": 1, "y": 2}, {"x": 3}]}),
    ]
}

/// The server folds the parts of an expression that read nothing before it runs: their errors
/// come before any document is read, and constant conditions decide which branch runs.
fn folding() -> Vec<Case> {
    let values = values();
    let none: Vec<Document> = Vec::new();
    vec![
        computed("constant-error-without-documents", &none, doc! {"$add": [1, "x"]}),
        computed("field-error-without-documents", &none, doc! {"$add": ["$a", "x"]}),
        computed("constant-condition-skips-the-other-branch", &values, doc! {"$cond": [true, 1, {"$add": ["$s", 1]}]}),
        computed("constant-condition-folds-the-other-branch", &values, doc! {"$cond": [true, 1, {"$add": [1, "x"]}]}),
        computed("and-decided-by-a-constant", &values, doc! {"$and": ["$a", false, {"$add": ["$s", 1]}]}),
        computed("or-decided-by-a-constant", &values, doc! {"$or": [{"$add": ["$s", 1]}, true]}),
        computed("and-drops-true-constants", &values, doc! {"$and": ["$a", true]}),
        computed("if-null-cut-after-a-constant", &values, doc! {"$ifNull": ["$a", 5, {"$add": ["$s", 1]}]}),
        computed(
            "switch-all-false-without-default",
            &values,
            doc! {"$switch": {"branches": [{"case": false, "then": 1}]}},
        ),
        computed("switch-constant-true", &values, doc! {"$switch": {"branches": [{"case": true, "then": "$s"}]}}),
        computed("add-folds-leading-constants", &values, doc! {"$add": [1, 2, "$a", "x"]}),
        computed("add-folds-only-leading-constants", &values, doc! {"$add": ["$a", 1, "x"]}),
        computed("multiply-overflows-when-folded", &values, doc! {"$multiply": [i32::MAX, 2, "$a"]}),
        computed("concat-folds-adjacent-constants", &values, doc! {"$concat": ["$s", "a", 1]}),
        computed("concat-arrays-folds-adjacent-constants", &values, doc! {"$concatArrays": ["$arr", [1], 2]}),
        computed("sum-of-constants-in-8", &values, doc! {"$sum": [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]}),
        computed(
            "sum-of-a-constant-array",
            &values,
            doc! {"$sum": [[0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1]]},
        ),
        computed("sum-of-a-literal", &values, doc! {"$sum": {"$literal": 2_i64}}),
        computed("max-of-constants-and-fields", &values, doc! {"$max": [1, "$a", 2]}),
        computed("let-of-constants", &values, doc! {"$let": {"vars": {"x": 1}, "in": {"$add": ["$$x", "x"]}}}),
        computed("map-of-a-constant-input", &values, doc! {"$map": {"input": [1, 2], "in": {"$add": ["$$this", "x"]}}}),
        computed("object-of-constants", &values, doc! {"$mergeObjects": [{"a": {"$add": [1, 1]}}, {"b": "$$REMOVE"}]}),
        computed("divide-by-a-constant-zero", &values, doc! {"$divide": ["$a", 0]}),
        computed("divide-constants-by-zero", &values, doc! {"$divide": [1, 0]}),
    ]
}

fn parsing() -> Vec<Case> {
    let values = values();
    vec![
        computed("unknown-operator", &values, doc! {"$add": [{"$foo": 1}]}),
        computed("operator-and-field", &values, doc! {"$add": [{"$abs": 1, "x": 1}]}),
        computed("field-path-empty", &values, "$"),
        computed("field-path-dollar-part", &values, "$a.$b"),
        computed("field-path-empty-part", &values, "$a..b"),
        computed("literal-of-a-path", &values, doc! {"$literal": "$a"}),
        computed("const-of-a-path", &values, doc! {"$const": "$a"}),
        computed("not-implemented-operator", &values, doc! {"$sqrt": "$a"}).refused(),
        computed("nested-object", &values, doc! {"$ifNull": [Bson::Null, {"x": {"y": "$a", "z": "$$REMOVE"}}]}),
        computed("object-with-a-dotted-field", &values, doc! {"$ifNull": [Bson::Null, {"x.y": 1}]}),
        computed("object-with-a-dollar-field", &values, doc! {"$ifNull": [Bson::Null, {"x": {"$a": 1, "b": 1}}]}),
    ]
}
