//! Aggregation expressions, computed by the projection of a find: each operator's values, the
//! types it refuses, null and missing arguments, and what the server folds before it runs.

use bson::{Bson, DateTime, Document, Timestamp, doc};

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
    cases.extend(date_arithmetic());
    cases.extend(decimal_arithmetic());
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
        computed("mod-of-a-string", &values, doc! {"$mod": ["$s", 2]}),
        computed("mod-of-constants-that-are-not-numbers", &values, doc! {"$mod": [[1], 2]}),
        computed("abs", &numbers, doc! {"$abs": "$a"}),
        computed("abs-of-the-least-long", &[doc! {"_id": 1, "a": i64::MIN}], doc! {"$abs": "$a"}),
        computed("abs-of-a-string", &values, doc! {"$abs": "$s"}),
        computed(
            "abs-clears-the-sign-of-zeros-and-infinities",
            &[
                doc! {"_id": 1, "a": decimal("-0")},
                doc! {"_id": 2, "a": decimal("-0E+3")},
                doc! {"_id": 3, "a": -0.0},
                doc! {"_id": 4, "a": decimal("-Infinity")},
                doc! {"_id": 5, "a": decimal("-NaN")},
            ],
            doc! {"$abs": "$a"},
        ),
        computed("abs-of-a-constant-negative-zero", &values, doc! {"$abs": decimal("-0E-2")}),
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

/// Documents with a date `d` (5 seconds after the epoch) and a number `n` each.
fn dated(numbers: Vec<Bson>) -> Vec<Document> {
    numbers.into_iter().enumerate().map(|(index, n)| doc! {"_id": index as i32 + 1, "d": date(5000), "n": n}).collect()
}

/// Documents with a decimal `a` and a number `b` each.
fn decimal_pairs(pairs: &[(&str, Bson)]) -> Vec<Document> {
    pairs
        .iter()
        .enumerate()
        .map(|(index, (a, b))| doc! {"_id": index as i32 + 1, "a": decimal(a), "b": b.clone()})
        .collect()
}

/// Dates and numbers: each number after the date becomes milliseconds on its own, the numbers
/// before it are summed first, and what is no 64-bit integer overflows.
fn date_arithmetic() -> Vec<Case> {
    let on_a_date = [doc! {"_id": 1, "d": date(5000)}];
    vec![
        computed(
            "add-a-number-to-a-date",
            &dated(vec![
                1.5.into(),
                2.5.into(),
                (-2.5).into(),
                decimal("1.5"),
                decimal("2.5"),
                decimal("-0.5"),
                (-(2f64.powi(63))).into(),
                i64::MIN.into(),
            ]),
            doc! {"$add": ["$d", "$n"]},
        ),
        computed(
            "subtract-a-number-from-a-date",
            &dated(vec![
                1.5.into(),
                2.5.into(),
                (-2.5).into(),
                0.499_999_999_999_999_94.into(),
                decimal("2.5"),
                decimal("-2.5"),
                decimal("3.5"),
                9.2e18.into(),
                i64::MAX.into(),
            ]),
            doc! {"$subtract": ["$d", "$n"]},
        ),
        computed("add-rounds-each-number-after-a-date", &on_a_date, doc! {"$add": ["$d", 0.7, 0.7]}),
        computed("add-sums-the-numbers-before-a-date", &on_a_date, doc! {"$add": [0.7, 0.7, "$d", 0.7, 0.7]}),
        computed("add-sums-decimals-before-a-date", &on_a_date, doc! {"$add": [decimal("0.7"), decimal("0.8"), "$d"]}),
        computed("add-to-a-date-overflows", &on_a_date, doc! {"$add": ["$d", i64::MAX]}),
        computed("add-nan-to-a-date-overflows", &on_a_date, doc! {"$add": ["$d", f64::NAN]}),
        computed("add-2-to-the-63-to-a-date-overflows", &on_a_date, doc! {"$add": ["$d", 2f64.powi(63)]}),
        computed("add-a-large-decimal-to-a-date-overflows", &on_a_date, doc! {"$add": ["$d", decimal("1E+20")]}),
        computed("add-a-long-sum-that-overflowed-to-a-date", &on_a_date, doc! {"$add": [i64::MAX, 1, "$d"]}),
        computed("subtract-from-a-date-overflows", &on_a_date, doc! {"$subtract": ["$d", i64::MIN]}),
        computed("subtract-nan-from-a-date-overflows", &on_a_date, doc! {"$subtract": ["$d", f64::NAN]}),
        computed("subtract-a-string-from-a-date", &on_a_date, doc! {"$subtract": ["$d", "x"]}),
        computed(
            "subtract-dates-wraps-around",
            &[doc! {"_id": 1, "d": date(i64::MAX), "e": date(i64::MIN)}],
            doc! {"$subtract": ["$d", "$e"]},
        ),
    ]
}

/// Decimals: doubles beside them take 15 digits in arithmetic and their exact value in sums, and
/// `$mod`, `$floor` and `$ceil` keep exponents as the server does.
fn decimal_arithmetic() -> Vec<Case> {
    let mixed = decimal_pairs(&[("0", 4.0.into()), ("1", 0.1.into()), ("3", 7.5.into()), ("1E+30", 1e300.into())]);
    let remainders = decimal_pairs(&[
        ("10.5", 4.into()),
        ("-7", decimal("2.5")),
        ("7", decimal("-2.5")),
        ("1E+40", decimal("3")),
        ("0.1", decimal("1E+30")),
        ("NaN", 1.into()),
        ("Infinity", 2.into()),
        ("5", decimal("Infinity")),
        ("5.00", decimal("0.3")),
        ("-0", decimal("3")),
        ("1E+2", decimal("300")),
        ("1E+2", decimal("3E+1")),
        ("-6", decimal("3")),
        ("6.0", decimal("3")),
        ("1E+6000", decimal("7")),
        ("1E-6000", decimal("1E+6000")),
        ("1E+6144", decimal("1E-6176")),
        ("0E+5", decimal("3")),
        ("-0E-5", decimal("Infinity")),
        ("7.5E+1", decimal("2E-1")),
        ("9999999999999999999999999999999999E+10", decimal("7")),
        ("5E+40", decimal("3E+40")),
        ("7", 2.5.into()),
    ]);
    let edges: Vec<Document> = [
        "10.5",
        "-2.5",
        "1E+2",
        "1E+40",
        "1.5E+33",
        "-0.5",
        "0.5",
        "NaN",
        "Infinity",
        "-Infinity",
        "1E-6176",
        "-1E-6176",
        "123456789012345678901234567890.55",
        "-0E+3",
        "-0E-3",
        "9999999999999999999999999999999999E-1",
        "1E+33",
        "1E+34",
        "99E+32",
    ]
    .iter()
    .enumerate()
    .map(|(index, a)| doc! {"_id": index as i32 + 1, "a": decimal(a)})
    .collect();
    let integers = [doc! {"_id": 1, "a": 10}, doc! {"_id": 2, "a": 10_i64}];
    vec![
        computed("add-a-decimal-and-a-double", &mixed, doc! {"$add": ["$a", "$b"]}),
        computed("add-a-double-then-a-decimal", &mixed, doc! {"$add": ["$b", "$a"]}),
        computed("subtract-a-double-from-a-decimal", &mixed, doc! {"$subtract": ["$a", "$b"]}),
        computed("multiply-a-decimal-by-a-double", &mixed, doc! {"$multiply": ["$a", "$b"]}),
        computed("divide-a-double-by-a-decimal", &mixed, doc! {"$divide": ["$b", {"$add": ["$a", 1]}]}),
        computed("sum-of-a-decimal-and-a-double", &mixed, doc! {"$sum": ["$a", "$b"]}),
        computed("mod-of-decimals", &remainders, doc! {"$mod": ["$a", "$b"]}),
        computed("mod-of-a-double-by-a-decimal", &mixed, doc! {"$mod": ["$b", {"$add": ["$a", 1]}]}),
        computed("mod-by-a-decimal-zero", &integers, doc! {"$mod": ["$a", decimal("-0E+3")]}),
        computed("mod-of-a-decimal-by-zero", &integers, doc! {"$mod": [decimal("5"), 0]}),
        computed("mod-by-an-integral-double", &integers, doc! {"$mod": ["$a", 4.0]}),
        computed("mod-by-a-double-beyond-an-int", &integers, doc! {"$mod": ["$a", 3e10]}),
        computed("floor-of-decimal-edges", &edges, doc! {"$floor": "$a"}),
        computed("ceil-of-decimal-edges", &edges, doc! {"$ceil": "$a"}),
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

/// A document whose `s` is a string of 8 MiB less one byte: two of them and two bytes make 16 MiB.
pub fn long_string() -> Vec<Document> {
    vec![doc! {"_id": 1, "s": "x".repeat(8 * 1024 * 1024 - 1)}]
}

fn strings() -> Vec<Case> {
    let values = values();
    let long = long_string();
    vec![
        computed("concat-of-16-mib-is-refused", &long, doc! {"$strLenBytes": {"$concat": ["$s", "$s", "x", "x"]}}),
        computed("concat-of-a-byte-less-is-made", &long, doc! {"$strLenBytes": {"$concat": ["$s", "$s", "x"]}}),
        computed("concat", &values, doc! {"$concat": ["$s", "-", "$s"]}),
        computed("concat-of-nothing", &values, doc! {"$concat": []}),
        computed("concat-a-number", &values, doc! {"$concat": ["$s", "$a"]}),
        computed("to-lower", &values, doc! {"$toLower": "$s"}),
        computed("to-upper", &values, doc! {"$toUpper": "$s"}),
        computed("to-upper-of-other-types", &values, doc! {"$toUpper": "$b"}),
        computed("to-upper-of-an-array", &values, doc! {"$toUpper": ["$arr"]}),
        // The server prints a timestamp as `ctime` prints its seconds, without the day of the
        // week and the year, then its increment.
        computed(
            "to-upper-of-a-timestamp-prints-its-seconds-as-a-date",
            &[
                doc! {"_id": 1, "t": Timestamp { time: 5, increment: 1 }},
                doc! {"_id": 2, "t": Timestamp { time: 1_700_000_000, increment: 7 }},
                doc! {"_id": 3, "t": Timestamp { time: u32::MAX, increment: u32::MAX }},
            ],
            doc! {"$toUpper": "$t"},
        ),
        computed(
            "to-lower-of-dates-of-years-0-to-9999",
            &[
                doc! {"_id": 1, "d": DateTime::from_millis(-62_167_219_200_000)},
                doc! {"_id": 2, "d": DateTime::from_millis(253_402_300_799_999)},
                doc! {"_id": 3, "d": DateTime::from_millis(-1)},
            ],
            doc! {"$toLower": "$d"},
        ),
        computed(
            "to-lower-of-a-date-after-year-9999",
            &[doc! {"_id": 1, "d": DateTime::from_millis(253_402_300_800_000)}],
            doc! {"$toLower": "$d"},
        ),
        computed(
            "to-upper-of-a-date-before-year-0",
            &[doc! {"_id": 1, "d": DateTime::from_millis(-62_167_219_200_001)}],
            doc! {"$toUpper": "$d"},
        ),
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
        computed("object-to-array-of-documents-null-and-missing", &values, doc! {"$objectToArray": "$o"}),
        computed("object-to-array-of-a-number", &values, doc! {"$objectToArray": "$a"}),
        computed("object-to-array-of-an-array", &[doc! {"_id": 1, "arr": [{"x": 1}]}], doc! {"$objectToArray": "$arr"}),
        computed("object-to-array-of-a-string", &values, doc! {"$objectToArray": "$s"}),
        computed(
            "object-to-array-of-undefined-is-null",
            &[doc! {"_id": 1, "u": Bson::Undefined}],
            doc! {"$objectToArray": "$u"},
        ),
        computed("object-to-array-of-the-root-keeps-the-field-order", &values, doc! {"$objectToArray": "$$ROOT"}),
        computed(
            "object-to-array-keeps-dotted-and-dollar-names",
            &[doc! {"_id": 1, "o": {"a.b": 1, "$c": 2, "": 3}}],
            doc! {"$objectToArray": "$o"},
        ),
        computed(
            "object-to-array-of-an-object-expression-leaves-out-missing-fields",
            &values,
            doc! {"$objectToArray": {"b": "$a", "a": "$nope", "c": "$s"}},
        ),
        computed(
            "object-to-array-of-a-constant-is-folded",
            &values,
            doc! {"$objectToArray": {"$literal": {"z": 1, "y": [2]}}},
        ),
        computed("object-to-array-of-a-constant-number-fails-when-folded", &values, doc! {"$objectToArray": 1}),
        computed("object-to-array-in-an-argument-list", &values, doc! {"$objectToArray": ["$o"]}),
        computed("object-to-array-arity", &values, doc! {"$objectToArray": ["$o", "$o"]}),
        computed(
            "object-to-array-size-counts-fields",
            &values,
            doc! {"$size": {"$objectToArray": {"$ifNull": ["$o", {}]}}},
        ),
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
        computed("let-name-with-a-hyphen", &values, doc! {"$let": {"vars": {"x-y": 1}, "in": 1}}),
        computed("let-empty-name", &values, doc! {"$let": {"vars": {"": 1}, "in": 1}}),
        computed("read-of-a-name-starting-with-a-digit", &values, doc! {"$let": {"vars": {"x": 1}, "in": "$$1x"}}),
        computed("read-of-a-name-with-a-hyphen", &values, doc! {"$let": {"vars": {"x": 1}, "in": "$$x-y"}}),
        computed("read-of-an-upper-case-name", &values, doc! {"$let": {"vars": {"x": 1}, "in": "$$X"}}),
        computed("let-missing-in", &values, doc! {"$let": {"vars": {}}}),
        computed("current", &values, doc! {"$ifNull": ["$$CURRENT.o.x", "none"]}),
        computed(
            "let-may-rebind-current-which-field-paths-read",
            &values,
            doc! {"$let": {"vars": {"CURRENT": "$o"}, "in": ["$x", "$$CURRENT.x", "$$ROOT.a", "$$CURRENT"]}},
        ),
        computed(
            "let-binds-current-after-reading-its-values",
            &values,
            doc! {"$let": {"vars": {"CURRENT": "$o", "y": "$a"}, "in": {"$let": {"vars": {"CURRENT": "$$ROOT"}, "in": ["$a", "$$y"]}}}},
        ),
        computed("let-may-rebind-current-to-a-number", &values, doc! {"$let": {"vars": {"CURRENT": 5}, "in": "$x"}}),
        computed(
            "map-may-name-its-variable-current",
            &values,
            doc! {"$map": {"input": [{"x": 1}, {"x": 2}], "as": "CURRENT", "in": {"$add": ["$x", 1]}}},
        ),
        computed(
            "filter-may-name-its-variable-current",
            &values,
            doc! {"$filter": {"input": "$arr", "as": "CURRENT", "cond": {"$eq": ["$x", 2]}}},
        ),
        computed("let-may-not-rebind-root", &values, doc! {"$let": {"vars": {"ROOT": 1}, "in": 1}}),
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

/// Orders of lines, as `bsonic.expr.sum_of()` reads them: numbers of each type, null and missing
/// fields, and arrays that are null, missing or empty.
fn lines() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "fee": 1.5, "lines": [
            {"qty": 2, "price": 2.5, "p": {"x": 1}, "parts": [{"q": 2}, {"q": 3}]},
            {"qty": 1_i64, "price": 4, "p": null, "parts": []},
        ]},
        doc! {"_id": 2, "fee": 1, "lines": [
            {"qty": 3, "price": decimal("1.10")},
            {"qty": 1, "price": decimal("0.20"), "p": {"x": 2.5}},
        ]},
        doc! {"_id": 3, "fee": 0, "lines": [{"qty": 2, "price": null}, {"price": 3.0}, {"qty": i32::MAX, "price": 2}]},
        doc! {"_id": 4, "fee": 0, "lines": []},
        doc! {"_id": 5, "fee": 0, "lines": null},
        doc! {"_id": 6, "fee": 0},
    ]
}

/// `{$sum: {$map: {input: "$lines", in: {$multiply: ["$$this.qty", "$$this.price"]}}}}`.
fn line_totals_of_lines() -> Document {
    doc! {"$sum": {"$map": {"input": "$lines", "in": {"$multiply": ["$$this.qty", "$$this.price"]}}}}
}

fn accumulators() -> Vec<Case> {
    let numbers = numbers();
    let values = values();
    let lines = lines();
    let line_totals = line_totals_of_lines();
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
        computed("sum-of-a-map-of-element-fields", &lines, line_totals.clone()),
        computed("sum-of-a-map-of-element-fields-plus-a-field", &lines, doc! {"$add": [line_totals, "$fee"]}),
        computed(
            "sum-of-a-map-of-an-embedded-document-of-each-element",
            &lines,
            doc! {"$sum": {"$map": {"input": "$lines", "in": "$$this.p.x"}}},
        ),
        computed(
            "sum-of-a-map-of-nested-maps",
            &lines,
            doc! {"$sum": {"$map": {"input": "$lines", "in": {"$sum": {"$map": {"input": "$$this.parts", "in": "$$this.q"}}}}}},
        ),
        computed(
            "sum-of-a-map-with-a-condition-of-each-element",
            &lines,
            doc! {"$sum": {"$map": {"input": "$lines", "in": {"$cond": {
                "if": {"$gt": ["$$this.qty", {"$literal": 1}]},
                "then": "$$this.qty",
                "else": {"$literal": 0},
            }}}}},
        ),
        computed("sum-of-a-map-of-a-document-fails", &[doc! {"_id": 1, "lines": {"qty": 1}}], line_totals_of_lines()),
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
