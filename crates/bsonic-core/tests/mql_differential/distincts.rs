//! `distinct` cases: which values a field gives through arrays, embedded documents and missing
//! keys, how equal values of different types count, in what order the values come, and what the
//! command refuses.

use bson::{Bson, doc};

use crate::harness::{Case, distinct};

pub fn cases() -> Vec<Case> {
    let scalars = [
        doc! {"_id": 1, "a": "pear"},
        doc! {"_id": 2, "a": "apple"},
        doc! {"_id": 3, "a": "pear"},
        doc! {"_id": 4},
        doc! {"_id": 5, "a": null},
    ];
    let arrays = [
        doc! {"_id": 1, "a": [3, 1, 2]},
        doc! {"_id": 2, "a": [[4, 5], 1]},
        doc! {"_id": 3, "a": []},
        doc! {"_id": 4, "a": 6},
        doc! {"_id": 5, "a": [null]},
    ];
    let nested = [
        doc! {"_id": 1, "a": [{"b": "x"}, {"b": ["y", "x"]}, {"c": 1}, 5, [{"b": "w"}]]},
        doc! {"_id": 2, "a": {"b": "z"}},
        doc! {"_id": 3, "a": [{"b": {"c": 1}}, {"b": {"c": 1}}]},
        doc! {"_id": 4, "a": "b"},
    ];
    let numbers = [
        doc! {"_id": 1, "n": 2.0},
        doc! {"_id": 2, "n": 2_i64},
        doc! {"_id": 3, "n": 2},
        doc! {"_id": 4, "n": [1, 1.0, bson::Decimal128::from_bytes([0; 16])]},
        doc! {"_id": 5, "n": f64::NAN},
    ];
    let mixed = [
        doc! {"_id": 1, "v": "text"},
        doc! {"_id": 2, "v": 7},
        doc! {"_id": 3, "v": {"k": 1}},
        doc! {"_id": 4, "v": true},
        doc! {"_id": 5, "v": bson::DateTime::from_millis(0)},
        doc! {"_id": 6, "v": [false, "abc"]},
        doc! {"_id": 7, "v": null},
    ];
    let dotted = [doc! {"_id": 1, "a.b": 1, "a": {"b": 2}}, doc! {"_id": 2, "a": {"b": 3}}];
    let positions = [
        doc! {"_id": 1, "a": [{"b": 1}, {"b": 2}]},
        doc! {"_id": 2, "a": [[10, 11], [12]]},
        doc! {"_id": 3, "a": {"0": {"b": 9}}},
        doc! {"_id": 4, "a": [{"0": {"b": 8}}]},
    ];
    let filtered = [
        doc! {"_id": 1, "kind": "fruit", "name": "pear"},
        doc! {"_id": 2, "kind": "fruit", "name": "apple"},
        doc! {"_id": 3, "kind": "nut", "name": "almond"},
    ];
    vec![
        // What a field gives.
        distinct("distinct/missing-keys-give-nothing-and-null-is-a-value", &scalars, "a", None),
        distinct("distinct/equal-values-count-once", &scalars, "a", Some(doc! {"a": {"$ne": null}}.into())),
        distinct("distinct/an-array-gives-its-elements", &arrays, "a", None),
        distinct("distinct/no-document-gives-no-values", &scalars, "a", Some(doc! {"_id": 99}.into())),
        distinct("distinct/an-unknown-field-gives-no-values", &scalars, "nothing", None),
        // Paths.
        distinct("distinct/paths-go-through-arrays-of-documents", &nested, "a.b", None),
        distinct("distinct/paths-end-in-documents", &nested, "a.b.c", None),
        distinct("distinct/a-dotted-field-name-is-read-first", &dotted, "a.b", None),
        distinct("distinct/a-position-reads-that-element", &positions, "a.0.b", None),
        distinct("distinct/a-position-at-the-end-reads-the-element", &positions, "a.1", None),
        distinct("distinct/a-position-with-a-leading-zero", &positions, "a.01", None),
        distinct("distinct/the-id", &scalars, "_id", None),
        distinct("distinct/the-whole-document-path-of-an-embedded-document", &nested, "a", None),
        // Comparison and order.
        distinct("distinct/numbers-of-different-types-count-once", &numbers, "n", None),
        distinct("distinct/values-come-in-the-order-of-comparison", &mixed, "v", None),
        distinct("distinct/the-order-is-not-the-order-read", &filtered, "name", None),
        // The query.
        distinct("distinct/the-query-picks-the-documents", &filtered, "name", Some(doc! {"kind": "fruit"}.into())),
        distinct("distinct/a-query-on-the-id", &filtered, "name", Some(doc! {"_id": {"$gte": 2}}.into())),
        distinct("distinct/a-null-query-is-none", &filtered, "kind", Some(Bson::Null)),
        distinct("distinct/an-expr-query", &filtered, "kind", Some(doc! {"$expr": {"$eq": ["$kind", "nut"]}}.into())),
        distinct(
            "distinct/an-expr-query-that-fails",
            &filtered,
            "kind",
            Some(doc! {"$expr": {"$divide": [1, "$_id"]}, "kind": {"$exists": false}}.into()),
        ),
        distinct(
            "distinct/an-expr-error-while-it-runs",
            &filtered,
            "kind",
            Some(doc! {"$expr": {"$add": ["$name", 1]}}.into()),
        ),
        distinct("distinct/an-invalid-query", &filtered, "kind", Some(doc! {"kind": {"$bogus": 1}}.into())),
        // What the command refuses.
        distinct("distinct/a-query-of-the-wrong-type", &filtered, "kind", Some(Bson::Int32(1))),
        distinct("distinct/a-key-of-the-wrong-type", &filtered, 1, None),
        distinct("distinct/an-empty-key", &[doc! {"_id": 1, "": 5}], "", None),
        distinct("distinct/an-empty-part", &filtered, "a..b", None),
        distinct("distinct/a-key-that-ends-with-a-dot", &filtered, "kind.", None),
        distinct("distinct/a-key-that-starts-with-a-dollar", &filtered, "$kind", None),
        distinct("distinct/a-part-that-starts-with-a-dollar", &filtered, "kind.$x", None),
        distinct(
            "distinct/the-key-is-checked-before-the-query",
            &filtered,
            "",
            Some(doc! {"kind": {"$bogus": 1}}.into()),
        ),
        distinct("distinct/a-missing-key", &filtered, Bson::Null, None),
    ]
}
