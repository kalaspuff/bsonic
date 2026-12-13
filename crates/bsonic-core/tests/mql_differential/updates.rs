//! Updates: each operator, paths that create fields and arrays, `$[]` and array filters,
//! replacements, upserts, and what the parser refuses.

use bson::{Bson, Document, Timestamp, doc};

use crate::filters::{date, decimal, regex};
use crate::finds::nested_value;
use crate::harness::{Case, update};

fn one(document: Document) -> Vec<Document> {
    vec![document]
}

/// Cases on one document `{_id: 1, ...}`, each `(rule, update)`.
fn on(group: &str, document: Document, updates: Vec<(&str, Bson)>) -> Vec<Case> {
    updates
        .into_iter()
        .map(|(rule, change)| update(format!("update/{group}/{rule}"), &one(document.clone()), doc! {}, change))
        .collect()
}

fn ops(document: Document) -> Bson {
    Bson::Document(document)
}

/// A value `{x: {x: ... 1}}` with `levels` documents.
fn deep_value(levels: usize) -> Bson {
    let mut value = Bson::Int32(1);
    for _ in 0..levels {
        value = Bson::Document(doc! {"x": value});
    }
    value
}

/// An array of documents `{k: <key>, i: <position>}`, to see where a sort puts equal keys.
fn keyed(keys: &[i32]) -> Vec<Bson> {
    keys.iter().enumerate().map(|(index, key)| Bson::Document(doc! {"k": *key, "i": index as i32})).collect()
}

pub fn cases() -> Vec<Case> {
    let mut cases = Vec::new();

    cases.extend(on(
        "parse",
        doc! {"_id": 1, "a": 1},
        vec![
            ("unknown-modifier", ops(doc! {"$foo": {"a": 1}})),
            ("modifier-takes-a-document", ops(doc! {"$set": 1})),
            ("empty-modifier-changes-nothing", ops(doc! {"$set": {}})),
            ("plain-field-after-a-modifier-is-unknown", ops(doc! {"$set": {"b": 1}, "c": 1})),
            ("empty-path", ops(doc! {"$set": {"": 1}})),
            ("empty-part", ops(doc! {"$set": {"a..b": 1}})),
            ("trailing-dot", ops(doc! {"$set": {"a.": 1}})),
            ("two-positional-parts", ops(doc! {"$set": {"a.$.b.$": 1}})),
            ("positional-first", ops(doc! {"$set": {"$.a": 1}})),
            ("identifier-first", ops(doc! {"$set": {"$[].a": 1}})),
            ("identifier-without-filter", ops(doc! {"$set": {"a.$[x]": 1}})),
            ("same-path-twice", ops(doc! {"$set": {"a": 1}, "$inc": {"a": 1}})),
            ("prefix-conflict", ops(doc! {"$set": {"a.b": 1}, "$unset": {"a": 1}})),
            ("prefix-conflict-other-order", ops(doc! {"$set": {"a": 1}, "$unset": {"a.b": 1}})),
            ("array-and-object-paths-conflict", ops(doc! {"$set": {"a.$[].b": 1, "a.b": 1}})),
            ("index-and-all-elements-conflict", ops(doc! {"$set": {"a.$[]": 0, "a.0": 1}})),
            ("argument-errors-come-in-order", ops(doc! {"$inc": {"a": "x"}, "$foo": {"b": 1}})),
            ("parse-before-conflict", ops(doc! {"$set": {"a": 1}, "$inc": {"a": "x"}})),
        ],
    ));
    cases.push(
        update(
            "update/parse/bit-is-not-implemented",
            &one(doc! {"_id": 1, "a": 1}),
            doc! {},
            doc! {"$bit": {"a": {"and": 1}}},
        )
        .refused(),
    );
    cases.push(
        update(
            "update/parse/positional-is-not-implemented",
            &one(doc! {"_id": 1, "a": [1]}),
            doc! {"a": 1},
            doc! {"$set": {"a.$": 2}},
        )
        .refused(),
    );
    cases.push(
        update(
            "update/parse/pipeline-takes-no-array-filters",
            &one(doc! {"_id": 1}),
            doc! {},
            Bson::Array(vec![Bson::Document(doc! {"$set": {"b": 1}})]),
        )
        .array_filters(vec![doc! {"x": 1}]),
    );
    cases.push(update("update/parse/multi-replacement", &one(doc! {"_id": 1}), doc! {}, doc! {"b": 1}).multi());
    cases.push(update(
        "update/parse/filter-errors-after-update-errors",
        &one(doc! {"_id": 1}),
        doc! {"$foo": 1},
        doc! {"$bar": {"a": 1}},
    ));
    cases.push(update("update/parse/filter-error", &one(doc! {"_id": 1}), doc! {"$foo": 1}, doc! {"$set": {"a": 1}}));

    let array_filter = |rule: &str, change: Document, filters: Vec<Document>| {
        update(format!("update/array-filters/{rule}"), &one(doc! {"_id": 1, "a": [1, 2, 3]}), doc! {}, change)
            .array_filters(filters)
    };
    cases.extend([
        array_filter("matches-elements", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": {"$gte": 2}}]),
        array_filter("name-starts-lowercase", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"X": 1}]),
        array_filter("name-is-alphanumeric", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x_1": 1}]),
        array_filter("one-name-per-filter", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"y": 1, "x": 2}]),
        array_filter("one-name-in-or", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"$or": [{"y": 1}, {"x": 2}]}]),
        array_filter("empty-filter", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {}]),
        array_filter("filter-without-a-name", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"$alwaysTrue": 1}]),
        array_filter("two-filters-one-name", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": 1}, doc! {"x": 2}]),
        array_filter("unused-filter", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": 1}, doc! {"y": 2}]),
        array_filter("filter-errors-before-update-errors", doc! {"$foo": {"a": 0}}, vec![doc! {"X": 1}]),
        array_filter("filter-parse-error", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": {"$foo": 1}}]),
        array_filter("filter-with-ne", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": {"$ne": 2}}]),
        array_filter("filter-with-in", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": {"$in": [1, 3]}}]),
        array_filter("filter-with-nor", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"$nor": [{"x": 1}, {"x": 3}]}]),
        array_filter("no-element-matches", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": 9}]),
    ]);

    cases.extend(on(
        "set",
        doc! {"_id": 1, "a": 1, "b": {"c": 1}, "d": [1, {"e": 1}], "f": 1.0},
        vec![
            ("same-value-changes-nothing", ops(doc! {"$set": {"a": 1}})),
            ("same-number-other-type-changes", ops(doc! {"$set": {"a": 1.0}})),
            ("negative-zero-changes-zero", ops(doc! {"$set": {"f": -0.0}})),
            ("replaces-in-place", ops(doc! {"$set": {"a": "x"}})),
            ("new-field-goes-last", ops(doc! {"$set": {"z": 1}})),
            ("creates-documents-along-the-path", ops(doc! {"$set": {"x.y.z": 1}})),
            ("into-an-embedded-document", ops(doc! {"$set": {"b.d": 2}})),
            ("through-a-scalar", ops(doc! {"$set": {"a.b": 1}})),
            ("through-a-scalar-deeper", ops(doc! {"$set": {"b.c.d": 1}})),
            ("array-element", ops(doc! {"$set": {"d.0": 5}})),
            ("array-element-field", ops(doc! {"$set": {"d.1.e": 5}})),
            ("array-index-with-leading-zero", ops(doc! {"$set": {"d.01.e": 6}})),
            ("array-past-the-end-pads-with-null", ops(doc! {"$set": {"d.4": 5}})),
            ("array-past-the-end-creates-a-document", ops(doc! {"$set": {"d.3.x": 5}})),
            ("array-name-that-is-not-an-index", ops(doc! {"$set": {"d.x": 5}})),
            ("array-element-scalar-holds-no-field", ops(doc! {"$set": {"d.0.x": 5}})),
            ("array-padding-limit", ops(doc! {"$set": {"d.1500002": 1}})),
            (
                "fields-created-in-path-order",
                ops(doc! {"$set": {"z": 1, "10": 1, "9": 1, "y.b": 1, "y.a": 1, "09": 1, "_x": 1}}),
            ),
            ("numeric-fields-in-embedded-documents", ops(doc! {"$set": {"n.10": 1, "n.9": 1, "n.1a": 1}})),
            ("dollar-field-at-the-top", ops(doc! {"$set": {"$x": 1}})),
            ("dollar-field-in-a-document-below", ops(doc! {"$set": {"b.$x": 1}})),
            ("dollar-field-at-the-top-of-a-new-path", ops(doc! {"$set": {"$x.y": 1}})),
            ("dollar-field-inside-the-value", ops(doc! {"$set": {"g": {"$x": 1}}})),
            ("dbref-fields-at-the-top", ops(doc! {"$set": {"$ref": "c", "$id": 1}})),
            ("dbref-id-alone", ops(doc! {"$set": {"$id": 1}})),
            ("dotted-field-name-in-value", ops(doc! {"$set": {"g": {"x.y": 1}}})),
            ("id-same-value", ops(doc! {"$set": {"_id": 1}})),
            ("id-same-number-other-type", ops(doc! {"$set": {"_id": 1.0}})),
            ("id-other-value", ops(doc! {"$set": {"_id": 2}})),
            ("id-field", ops(doc! {"$set": {"_id.x": 2}})),
            ("set-on-insert-does-nothing-on-update", ops(doc! {"$setOnInsert": {"a.b": 1, "z": 1}})),
        ],
    ));
    // 180 levels deep is the limit.
    let deep = deep_value(179);
    let deeper = deep_value(180);
    cases.extend(on(
        "set",
        doc! {"_id": 1},
        vec![
            ("nesting-up-to-the-limit", ops(doc! {"$set": {"a": deep}})),
            ("nesting-past-the-limit", ops(doc! {"$set": {"a": deeper}})),
        ],
    ));

    cases.extend(on(
        "unset",
        doc! {"_id": 1, "a": 1, "b": {"c": 1, "d": 2}, "e": [1, 2, 3]},
        vec![
            ("removes-a-field", ops(doc! {"$unset": {"a": ""}})),
            ("removes-an-embedded-field", ops(doc! {"$unset": {"b.c": 1}})),
            ("missing-field-changes-nothing", ops(doc! {"$unset": {"z": 1}})),
            ("array-element-becomes-null", ops(doc! {"$unset": {"e.1": 1}})),
            ("past-the-end-changes-nothing", ops(doc! {"$unset": {"e.9": 1}})),
            ("through-a-scalar-changes-nothing", ops(doc! {"$unset": {"a.b": 1}})),
            ("through-an-array-by-name-changes-nothing", ops(doc! {"$unset": {"e.x": 1}})),
            ("id", ops(doc! {"$unset": {"_id": 1}})),
            ("several", ops(doc! {"$unset": {"a": 1, "b.d": 1, "e.0": 1}})),
        ],
    ));

    cases.extend(on(
        "inc",
        doc! {
            "_id": 1, "i": 1, "big": i32::MAX, "l": 1_i64, "max": i64::MAX, "d": 1.5, "m": decimal("1.0"),
            "s": "x", "n": Bson::Null, "arr": [1, "x"], "nan": f64::NAN, "z": 0.0
        },
        vec![
            ("int-and-int", ops(doc! {"$inc": {"i": 2}})),
            ("int-overflows-into-long", ops(doc! {"$inc": {"big": 1}})),
            ("long-and-int", ops(doc! {"$inc": {"l": 1}})),
            ("long-overflow", ops(doc! {"$inc": {"max": 1}})),
            ("long-overflow-of-an-int", ops(doc! {"$inc": {"i": i64::MAX}})),
            ("int-and-double", ops(doc! {"$inc": {"i": 0.5}})),
            ("double-and-int", ops(doc! {"$inc": {"d": 1}})),
            ("decimal-and-int", ops(doc! {"$inc": {"m": 1}})),
            ("decimal-and-double-at-15-digits", ops(doc! {"$inc": {"m": 0.1}})),
            ("int-and-decimal", ops(doc! {"$inc": {"i": decimal("0.10")}})),
            ("zero-changes-nothing", ops(doc! {"$inc": {"i": 0}})),
            ("zero-of-another-type-changes-the-type", ops(doc! {"$inc": {"i": 0_i64}})),
            ("zero-decimal-to-decimal-changes-nothing", ops(doc! {"$inc": {"m": decimal("0.000")}})),
            ("nan-changes-every-time", ops(doc! {"$inc": {"nan": 0}})),
            ("negative-zero-is-zero", ops(doc! {"$inc": {"z": -0.0}})),
            ("missing-field-takes-the-operand", ops(doc! {"$inc": {"new": 2_i64}})),
            ("string-argument", ops(doc! {"$inc": {"i": "1"}})),
            ("null-argument", ops(doc! {"$inc": {"i": Bson::Null}})),
            ("string-field", ops(doc! {"$inc": {"s": 1}})),
            ("null-field", ops(doc! {"$inc": {"n": 1}})),
            ("array-element", ops(doc! {"$inc": {"arr.0": 1}})),
            ("array-element-string", ops(doc! {"$inc": {"arr.1": 1}})),
            ("array-element-past-the-end", ops(doc! {"$inc": {"arr.3": 1}})),
        ],
    ));
    cases.extend(on(
        "mul",
        doc! {"_id": 1, "i": 3, "l": 3_i64, "d": 1.5, "m": decimal("2.50"), "s": "x", "max": i64::MAX},
        vec![
            ("int-and-int", ops(doc! {"$mul": {"i": 2}})),
            ("int-overflows-into-long", ops(doc! {"$mul": {"i": i32::MAX}})),
            ("long-overflow", ops(doc! {"$mul": {"max": 2}})),
            ("by-one-changes-nothing", ops(doc! {"$mul": {"i": 1}})),
            ("double", ops(doc! {"$mul": {"d": 2}})),
            ("decimal", ops(doc! {"$mul": {"m": 2}})),
            ("string-field", ops(doc! {"$mul": {"s": 2}})),
            ("string-argument", ops(doc! {"$mul": {"i": "2"}})),
            ("missing-int-is-zero", ops(doc! {"$mul": {"x": 5}})),
            ("missing-long-is-zero", ops(doc! {"$mul": {"x": 5_i64}})),
            ("missing-negative-double-is-negative-zero", ops(doc! {"$mul": {"x": -2.5}})),
            ("missing-decimal-keeps-its-exponent", ops(doc! {"$mul": {"x": decimal("-2.50")}})),
        ],
    ));

    cases.extend(on(
        "min-max",
        doc! {"_id": 1, "a": 5, "s": "b", "d": date(10)},
        vec![
            ("min-lower", ops(doc! {"$min": {"a": 3}})),
            ("min-higher-changes-nothing", ops(doc! {"$min": {"a": 7}})),
            ("min-equal-other-type-changes-nothing", ops(doc! {"$min": {"a": 5.0}})),
            ("max-higher", ops(doc! {"$max": {"a": 7_i64}})),
            ("max-lower-changes-nothing", ops(doc! {"$max": {"a": 3}})),
            ("max-by-type-order", ops(doc! {"$max": {"a": "x"}})),
            ("min-by-type-order", ops(doc! {"$min": {"a": Bson::Null}})),
            ("max-strings", ops(doc! {"$max": {"s": "c"}})),
            ("max-dates", ops(doc! {"$max": {"d": date(20)}})),
            ("missing-field-takes-the-value", ops(doc! {"$max": {"x": 1}, "$min": {"y": 2}})),
        ],
    ));

    cases.extend(on(
        "current-date",
        doc! {"_id": 1, "a": 1},
        vec![
            ("true-is-a-date", ops(doc! {"$currentDate": {"a": true}})),
            ("false-is-a-date-too", ops(doc! {"$currentDate": {"b": false}})),
            ("type-date", ops(doc! {"$currentDate": {"a": {"$type": "date"}}})),
            ("type-timestamp", ops(doc! {"$currentDate": {"a": {"$type": "timestamp"}, "b": {"$type": "timestamp"}}})),
            ("unknown-option", ops(doc! {"$currentDate": {"a": {"$type": "date", "x": 1}}})),
            ("unknown-type", ops(doc! {"$currentDate": {"a": {"$type": "month"}}})),
            ("type-not-a-string", ops(doc! {"$currentDate": {"a": {"$type": 1}}})),
            ("argument-of-wrong-type", ops(doc! {"$currentDate": {"a": 1}})),
        ],
    ));

    let ties = keyed(&[3, 1, 2, 1, 3, 2, 1, 2, 3, 1, 2, 3, 1, 1, 2, 3, 2, 1, 3, 2, 1, 2, 3, 1, 2]);
    cases.extend(on(
        "push",
        doc! {"_id": 1, "a": [1, 2], "s": 5, "docs": [{"k": 2}, {"k": 1}, {"x": 1}, 3], "e": [], "one": [1]},
        vec![
            ("appends", ops(doc! {"$push": {"a": 3}})),
            ("appends-an-array-as-one-element", ops(doc! {"$push": {"a": [3, 4]}})),
            ("to-missing-field", ops(doc! {"$push": {"n": 1}})),
            ("to-a-scalar", ops(doc! {"$push": {"s": 1}})),
            ("each", ops(doc! {"$push": {"a": {"$each": [3, 4]}}})),
            ("each-empty-changes-nothing", ops(doc! {"$push": {"a": {"$each": []}}})),
            ("each-not-an-array", ops(doc! {"$push": {"a": {"$each": 3}}})),
            ("document-without-each-is-a-value", ops(doc! {"$push": {"a": {"$slice": 1}}})),
            ("each-not-first", ops(doc! {"$push": {"a": {"$slice": 3, "$each": [3]}}})),
            ("unknown-clause", ops(doc! {"$push": {"a": {"$each": [3], "$foo": 1}}})),
            ("plain-field-is-unknown-clause", ops(doc! {"$push": {"a": {"$each": [3], "b": 1}}})),
            ("duplicate-clause", ops(doc! {"$push": {"a": {"$each": [3], "$each": [4]}}})),
            ("slice-positive", ops(doc! {"$push": {"a": {"$each": [3, 4], "$slice": 3}}})),
            ("slice-negative", ops(doc! {"$push": {"a": {"$each": [3, 4], "$slice": -3}}})),
            ("slice-zero", ops(doc! {"$push": {"a": {"$each": [3], "$slice": 0}}})),
            ("slice-only-trims", ops(doc! {"$push": {"a": {"$each": [], "$slice": 1}}})),
            ("slice-longer-changes-nothing", ops(doc! {"$push": {"a": {"$each": [], "$slice": 5}}})),
            ("slice-integral-double", ops(doc! {"$push": {"a": {"$each": [3], "$slice": 1.0}}})),
            ("slice-fraction", ops(doc! {"$push": {"a": {"$each": [3], "$slice": 1.5}}})),
            ("slice-string", ops(doc! {"$push": {"a": {"$each": [3], "$slice": "1"}}})),
            ("position-zero", ops(doc! {"$push": {"a": {"$each": [3, 4], "$position": 0}}})),
            ("position-inside", ops(doc! {"$push": {"a": {"$each": [3], "$position": 1}}})),
            ("position-past-the-end", ops(doc! {"$push": {"a": {"$each": [3], "$position": 9}}})),
            ("position-negative", ops(doc! {"$push": {"a": {"$each": [3], "$position": -1}}})),
            ("position-negative-past-the-start", ops(doc! {"$push": {"a": {"$each": [3], "$position": -5}}})),
            ("position-double", ops(doc! {"$push": {"a": {"$each": [3], "$position": 0.5}}})),
            ("sort-ascending", ops(doc! {"$push": {"a": {"$each": [0, 5, 3], "$sort": 1}}})),
            ("sort-descending", ops(doc! {"$push": {"a": {"$each": [0, 5, 3], "$sort": -1}}})),
            ("sort-alone-always-changes", ops(doc! {"$push": {"a": {"$each": [], "$sort": 1}}})),
            ("sort-of-one-element-changes", ops(doc! {"$push": {"one": {"$each": [], "$sort": 1}}})),
            ("sort-of-an-empty-array-changes-nothing", ops(doc! {"$push": {"e": {"$each": [], "$sort": 1}}})),
            ("sort-of-an-empty-array-with-other-changes", ops(doc! {"$push": {"e": {"$each": [], "$sort": 1}}, "$set": {"z": 1}})),
            ("slice-of-an-empty-array-changes-nothing", ops(doc! {"$push": {"e": {"$each": [], "$slice": 1}}})),
            ("slice-of-what-it-pushed-to-an-empty-array-changes", ops(doc! {"$push": {"e": {"$each": [3], "$slice": 0}}})),
            ("sort-then-slice", ops(doc! {"$push": {"a": {"$each": [0, 5, 3], "$sort": -1, "$slice": 2}}})),
            ("sort-by-field-reads-others-as-null", ops(doc! {"$push": {"docs": {"$each": [], "$sort": {"k": 1}}}})),
            ("sort-by-field-descending", ops(doc! {"$push": {"docs": {"$each": [{"k": 0}], "$sort": {"k": -1}}}})),
            ("sort-whole-values-of-mixed-types", ops(doc! {"$push": {"docs": {"$each": ["x", Bson::Null], "$sort": 1}}})),
            ("sort-value-not-one", ops(doc! {"$push": {"a": {"$each": [3], "$sort": 2}}})),
            ("sort-string", ops(doc! {"$push": {"a": {"$each": [3], "$sort": "1"}}})),
            ("sort-empty-pattern", ops(doc! {"$push": {"a": {"$each": [3], "$sort": {}}}})),
            ("sort-pattern-value-not-one", ops(doc! {"$push": {"a": {"$each": [3], "$sort": {"k": 0}}}})),
            ("sort-pattern-empty-field", ops(doc! {"$push": {"a": {"$each": [3], "$sort": {"": 1}}}})),
            ("sort-pattern-empty-part", ops(doc! {"$push": {"a": {"$each": [3], "$sort": {"k.": 1}}}})),
            ("sort-of-17-moves-equal-elements-like-the-server", ops(doc! {"$push": {"n": {"$each": keyed(&[2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2, 1, 2]), "$sort": {"k": 1}}}})),
            ("sort-of-25-moves-equal-elements-like-the-server", ops(doc! {"$push": {"n": {"$each": ties.clone(), "$sort": {"k": 1}}}})),
            ("sort-of-25-descending", ops(doc! {"$push": {"n": {"$each": ties.clone(), "$sort": {"k": -1}}}})),
            ("sort-of-25-whole-documents", ops(doc! {"$push": {"n": {"$each": ties, "$sort": -1}}})),
        ],
    ));

    cases.extend(on(
        "add-to-set",
        doc! {"_id": 1, "a": [1, "x", {"b": 1}], "s": 5},
        vec![
            ("adds-a-new-value", ops(doc! {"$addToSet": {"a": 2}})),
            ("present-value-changes-nothing", ops(doc! {"$addToSet": {"a": 1}})),
            ("numbers-are-equal-across-types", ops(doc! {"$addToSet": {"a": 1.0}})),
            ("documents-compare-whole", ops(doc! {"$addToSet": {"a": {"b": 1.0}}})),
            ("each", ops(doc! {"$addToSet": {"a": {"$each": [2, 1, 3, 2]}}})),
            ("each-of-equal-numbers-adds-the-first", ops(doc! {"$addToSet": {"a": {"$each": [4, 4.0]}}})),
            ("each-not-an-array", ops(doc! {"$addToSet": {"a": {"$each": 2}}})),
            ("fields-after-each", ops(doc! {"$addToSet": {"a": {"$each": [2], "x": 1}}})),
            ("each-not-first-is-a-value", ops(doc! {"$addToSet": {"a": {"x": 1, "$each": [2]}}})),
            ("to-missing-field", ops(doc! {"$addToSet": {"n": {"$each": [1, 1, 2]}}})),
            ("to-a-scalar", ops(doc! {"$addToSet": {"s": 1}})),
        ],
    ));

    cases.extend(on(
        "pull",
        doc! {"_id": 1, "a": [1, 2, 3, 2, "x", [2], {"b": 1}, {"b": 2, "c": 1}], "s": 5},
        vec![
            ("a-value", ops(doc! {"$pull": {"a": 2}})),
            ("numbers-are-equal-across-types", ops(doc! {"$pull": {"a": 2.0}})),
            ("a-condition", ops(doc! {"$pull": {"a": {"$gte": 2}}})),
            ("a-condition-reads-into-arrays", ops(doc! {"$pull": {"a": {"$lt": 3}}})),
            ("in", ops(doc! {"$pull": {"a": {"$in": [1, "x"]}}})),
            ("a-regex", ops(doc! {"$pull": {"a": regex("^x", "")}})),
            ("documents-by-field", ops(doc! {"$pull": {"a": {"b": 2}}})),
            ("documents-by-condition-on-a-field", ops(doc! {"$pull": {"a": {"b": {"$gte": 1}}}})),
            ("empty-document-removes-every-document", ops(doc! {"$pull": {"a": {}}})),
            ("elem-match-of-nested-arrays", ops(doc! {"$pull": {"a": {"$elemMatch": {"$eq": 2}}}})),
            ("and-of-documents", ops(doc! {"$pull": {"a": {"$and": [{"b": 2}, {"c": 1}]}}})),
            ("unknown-operator", ops(doc! {"$pull": {"a": {"$foo": 1}}})),
            ("nothing-matches", ops(doc! {"$pull": {"a": 9}})),
            ("missing-field", ops(doc! {"$pull": {"n": 1}})),
            ("from-a-scalar", ops(doc! {"$pull": {"s": 1}})),
            ("through-a-scalar", ops(doc! {"$pull": {"s.b": 1}})),
            ("pull-all", ops(doc! {"$pullAll": {"a": [2, "x"]}})),
            ("pull-all-numbers-across-types", ops(doc! {"$pullAll": {"a": [1_i64, 3.0]}})),
            ("pull-all-not-an-array", ops(doc! {"$pullAll": {"a": 2}})),
            ("pull-all-from-a-scalar", ops(doc! {"$pullAll": {"s": [1]}})),
        ],
    ));

    cases.extend(on(
        "pop",
        doc! {"_id": 1, "a": [1, 2, 3], "e": [], "s": 5},
        vec![
            ("last", ops(doc! {"$pop": {"a": 1}})),
            ("first", ops(doc! {"$pop": {"a": -1}})),
            ("integral-double", ops(doc! {"$pop": {"a": -1.0}})),
            ("empty-changes-nothing", ops(doc! {"$pop": {"e": 1}})),
            ("missing-changes-nothing", ops(doc! {"$pop": {"n": 1}})),
            ("two", ops(doc! {"$pop": {"a": 2}})),
            ("zero", ops(doc! {"$pop": {"a": 0}})),
            ("string", ops(doc! {"$pop": {"a": "1"}})),
            ("fraction", ops(doc! {"$pop": {"a": 0.5}})),
            ("scalar", ops(doc! {"$pop": {"s": 1}})),
            ("through-a-scalar", ops(doc! {"$pop": {"s.x": 1}})),
            ("array-element-by-name", ops(doc! {"$pop": {"a.x": 1}})),
        ],
    ));

    cases.extend(on(
        "rename",
        doc! {"_id": 1, "a": 1, "b": {"c": 2}, "d": 3, "arr": [{"x": 1}], "s": 5},
        vec![
            ("moves-to-the-end", ops(doc! {"$rename": {"a": "z"}})),
            ("over-an-existing-field-keeps-its-place", ops(doc! {"$rename": {"d": "a"}})),
            ("into-an-embedded-document", ops(doc! {"$rename": {"a": "b.e"}})),
            ("out-of-an-embedded-document", ops(doc! {"$rename": {"b.c": "e"}})),
            ("creates-documents", ops(doc! {"$rename": {"a": "x.y"}})),
            ("missing-source-changes-nothing", ops(doc! {"$rename": {"q": "r"}})),
            ("same-value-still-changes", ops(doc! {"$rename": {"a": "a2"}, "$set": {"a2": 1}})),
            ("to-not-a-string", ops(doc! {"$rename": {"a": 1}})),
            ("to-itself", ops(doc! {"$rename": {"a": "a"}})),
            ("onto-its-own-path", ops(doc! {"$rename": {"b": "b.c"}})),
            ("from-its-own-path", ops(doc! {"$rename": {"b.c": "b"}})),
            ("source-dynamic", ops(doc! {"$rename": {"arr.$[]": "x"}})),
            ("destination-dynamic", ops(doc! {"$rename": {"a": "arr.$[].y"}})),
            ("destination-positional", ops(doc! {"$rename": {"a": "arr.$"}})),
            ("source-in-an-array", ops(doc! {"$rename": {"arr.0.x": "y"}})),
            ("destination-in-an-array", ops(doc! {"$rename": {"a": "arr.0.y"}})),
            ("source-through-a-scalar", ops(doc! {"$rename": {"s.x": "y"}})),
            ("destination-through-a-scalar", ops(doc! {"$rename": {"a": "s.x"}})),
            ("conflicts-with-set-on-the-source", ops(doc! {"$rename": {"a": "z"}, "$set": {"a": 2}})),
            ("conflicts-with-set-on-the-destination", ops(doc! {"$rename": {"a": "z"}, "$set": {"z": 2}})),
            ("to-id", ops(doc! {"$rename": {"a": "_id"}})),
            ("from-id", ops(doc! {"$rename": {"_id": "x"}})),
            ("empty-destination", ops(doc! {"$rename": {"a": ""}})),
            ("two-renames", ops(doc! {"$rename": {"a": "z", "d": "y"}})),
            ("swap-is-a-conflict", ops(doc! {"$rename": {"a": "d", "d": "a"}})),
        ],
    ));

    // The elements an update pads an array with have no name: messages print them `{: null}`
    // (#543, found by the generated cases).
    cases.extend(on(
        "padded",
        doc! {"_id": 1, "a": [], "n": [null]},
        vec![
            ("rename-through-an-element-inc-padded", ops(doc! {"$inc": {"a.1": 0}, "$rename": {"a.0.b": "b"}})),
            ("rename-through-an-element-max-padded", ops(doc! {"$rename": {"a.0.b": "b"}, "$max": {"a.1": 0}})),
            ("rename-through-an-element-min-padded", ops(doc! {"$min": {"a.1": 0}, "$rename": {"a.0.b": "b"}})),
            ("rename-through-an-element-push-padded", ops(doc! {"$rename": {"a.0.b": "b"}, "$push": {"a.1": 0}})),
            ("rename-through-one-of-several-padded", ops(doc! {"$set": {"a.3": 1}, "$rename": {"a.1.b": "b"}})),
            ("padded-by-an-index-with-a-leading-zero", ops(doc! {"$set": {"a.02": 1}, "$rename": {"a.1.b": "b"}})),
            ("rename-through-a-null-of-the-document", ops(doc! {"$rename": {"n.0.b": "b"}})),
            ("rename-through-the-element-the-update-set", ops(doc! {"$set": {"a.1": 1}, "$rename": {"a.1.b": "b"}})),
        ],
    ));

    cases.extend(on(
        "all-elements",
        doc! {"_id": 1, "a": [1, 2, 3], "docs": [{"b": 1}, {"b": 2}, {"c": 1}], "s": 5, "e": [], "m": [1, "x"]},
        vec![
            ("set-each", ops(doc! {"$set": {"a.$[]": 0}})),
            ("inc-each", ops(doc! {"$inc": {"a.$[]": 10}})),
            ("inc-each-stops-at-a-string", ops(doc! {"$inc": {"m.$[]": 10}})),
            ("unset-each-makes-nulls", ops(doc! {"$unset": {"a.$[]": 1}})),
            ("field-of-each", ops(doc! {"$set": {"docs.$[].b": 0}})),
            ("field-created-in-each", ops(doc! {"$set": {"docs.$[].z": 0}})),
            ("empty-array-changes-nothing", ops(doc! {"$set": {"e.$[]": 0}})),
            ("on-a-scalar", ops(doc! {"$set": {"s.$[]": 0}})),
            ("on-a-missing-field", ops(doc! {"$set": {"n.$[].b": 0}})),
            ("on-a-missing-field-below", ops(doc! {"$set": {"docs.0.n.$[]": 0}})),
            ("on-elements-that-are-not-arrays", ops(doc! {"$set": {"a.$[].$[]": 0}})),
            ("push-into-each", ops(doc! {"$push": {"docs.$[].l": 1}})),
            ("same-field-twice-conflicts", ops(doc! {"$set": {"docs.$[].b": 0}, "$inc": {"docs.$[].b": 1}})),
        ],
    ));
    cases.push(update(
        "update/push/sort-of-an-empty-array-still-checks-the-id",
        &one(doc! {"_id": {"x": []}}),
        doc! {},
        doc! {"$push": {"_id.x": {"$each": [], "$sort": 1}}},
    ));
    cases.push(update(
        "update/unset/null-array-element-still-changes",
        &one(doc! {"_id": 1, "a": [Bson::Null]}),
        doc! {},
        doc! {"$unset": {"a.0": 1}},
    ));
    let filtered = |rule: &str, change: Document, filters: Vec<Document>| {
        update(
            format!("update/filtered-elements/{rule}"),
            &one(doc! {"_id": 1, "a": [1, 2, 3], "docs": [{"b": 1, "l": [1, 2]}, {"b": 2, "l": [3]}], "nest": [[1, 2], [3]]}),
            doc! {},
            change,
        )
        .array_filters(filters)
    };
    cases.extend([
        filtered("by-value", doc! {"$set": {"a.$[x]": 0}}, vec![doc! {"x": {"$gt": 1}}]),
        filtered("by-field", doc! {"$set": {"docs.$[d].b": 0}}, vec![doc! {"d.b": 2}]),
        filtered("by-field-creates-in-matches", doc! {"$set": {"docs.$[d].z": 0}}, vec![doc! {"d.b": 2}]),
        filtered("nested-identifiers", doc! {"$set": {"docs.$[d].l.$[v]": 0}}, vec![doc! {"d.b": 1}, doc! {"v": 2}]),
        filtered("element-arrays-are-traversed", doc! {"$set": {"nest.$[x]": 0}}, vec![doc! {"x": 1}]),
        filtered(
            "all-and-filtered-on-different-fields",
            doc! {"$set": {"docs.$[].y": 1, "docs.$[d].z": 2}},
            vec![doc! {"d.b": 2}],
        ),
        filtered(
            "all-and-filtered-on-the-same-field",
            doc! {"$set": {"docs.$[].b": 1, "docs.$[d].b": 2}},
            vec![doc! {"d.b": 2}],
        ),
        filtered(
            "two-filters-on-the-same-field",
            doc! {"$set": {"a.$[x]": 1, "a.$[y]": 2}},
            vec![doc! {"x": {"$gt": 1}}, doc! {"y": {"$lt": 3}}],
        ),
        filtered(
            "two-filters-on-different-elements",
            doc! {"$set": {"a.$[x]": 0, "a.$[y]": 9}},
            vec![doc! {"x": 1}, doc! {"y": 3}],
        ),
        filtered("pull-in-matches", doc! {"$pull": {"docs.$[d].l": 1}}, vec![doc! {"d.b": 1}]),
        filtered(
            "identifier-names-a-document-path",
            doc! {"$inc": {"docs.$[d].b": 10}},
            vec![doc! {"d": {"$elemMatch": {"$gt": 0}}}],
        ),
    ]);

    let replace = |rule: &str, documents: Vec<Document>, replacement: Document| {
        update(format!("update/replace/{rule}"), &documents, doc! {}, replacement)
    };
    cases.extend([
        replace("keeps-the-id", one(doc! {"_id": 1, "a": 1}), doc! {"b": 2}),
        replace("same-id", one(doc! {"_id": 1, "a": 1}), doc! {"_id": 1, "b": 2}),
        replace("id-moves-first", one(doc! {"_id": 1, "a": 1}), doc! {"b": 2, "_id": 1}),
        replace("same-id-number-other-type", one(doc! {"_id": 1, "a": 1}), doc! {"_id": 1.0, "b": 2}),
        replace("other-id", one(doc! {"_id": 1, "a": 1}), doc! {"_id": 2, "b": 2}),
        replace("identical-changes-nothing", one(doc! {"_id": 1, "a": 1}), doc! {"_id": 1, "a": 1}),
        replace("same-fields-without-id-changes", one(doc! {"_id": 1, "a": 1}), doc! {"a": 1}),
        replace("empty", one(doc! {"_id": 1, "a": 1}), doc! {}),
        replace("empty-on-only-an-id-changes-nothing", one(doc! {"_id": 1}), doc! {}),
        replace("only-the-id-on-only-an-id-changes-nothing", one(doc! {"_id": 1}), doc! {"_id": 1}),
        replace("dollar-field", one(doc! {"_id": 1}), doc! {"a": 1, "$x": 1}),
        replace("dollar-field-below", one(doc! {"_id": 1}), doc! {"a": {"$x": 1}}),
        replace("dollar-field-in-id", one(doc! {"_id": {"x": 1}}), doc! {"_id": {"$x": 1}}),
        replace("array-id", one(doc! {"_id": 1}), doc! {"_id": [1]}),
        replace("regex-id", one(doc! {"_id": 1}), doc! {"_id": regex("a", "")}),
        replace("dbref", one(doc! {"_id": 1}), doc! {"a": 1, "$ref": "c", "$id": 1}),
        replace("dbref-without-id", one(doc! {"_id": 1}), doc! {"a": 1, "$ref": "c"}),
        replace(
            "empty-timestamp-takes-the-time",
            one(doc! {"_id": 1}),
            doc! {"t": Timestamp { time: 0, increment: 0 }, "u": {"t": Timestamp { time: 0, increment: 0 }}},
        ),
        replace("dotted-field", one(doc! {"_id": 1}), doc! {"a.b": 1}),
    ]);

    let upsert = |rule: &str, filter: Document, change: Bson| {
        update(format!("update/upsert/{rule}"), &one(doc! {"_id": 0, "z": 0}), filter, change).upsert()
    };
    cases.extend([
        upsert("copies-an-equality", doc! {"a": 1}, ops(doc! {"$set": {"b": 2}})),
        upsert("set-on-insert-applies", doc! {"a": 1}, ops(doc! {"$setOnInsert": {"b": 2}, "$inc": {"c": 1}})),
        upsert("id-from-the-filter", doc! {"_id": 5}, ops(doc! {"$set": {"b": 2}})),
        upsert("id-set-by-the-update", doc! {"a": 1}, ops(doc! {"$set": {"_id": 7}})),
        upsert("id-changed-by-the-update", doc! {"_id": 5}, ops(doc! {"$set": {"_id": 6}})),
        upsert("id-field-added-by-the-update", doc! {"_id": {"b": 1}}, ops(doc! {"$set": {"_id.a": 1}})),
        upsert("id-array", doc! {"_id": [1]}, ops(doc! {"$set": {"b": 2}})),
        upsert("id-array-set-by-the-update", doc! {"a": 1}, ops(doc! {"$set": {"_id": [1]}})),
        upsert("id-array-built-by-push", doc! {"a": 1}, ops(doc! {"$push": {"_id": 1}})),
        upsert(
            "id-array-built-by-push-and-emptied",
            doc! {"a": 1},
            ops(doc! {"$push": {"_id": {"$each": [1], "$slice": 0}}}),
        ),
        upsert("id-array-pushed-empty", doc! {"a": 1}, ops(doc! {"$push": {"_id": {"$each": []}}})),
        upsert("id-array-built-by-add-to-set", doc! {"a": 1}, ops(doc! {"$addToSet": {"_id": {"$each": [1, 2]}}})),
        upsert(
            "id-array-built-then-a-deep-document",
            doc! {"a": 1},
            ops(doc! {"$push": {"_id": 1}, "$set": {"b": deep_value(181)}}),
        ),
        upsert("id-array-moved-by-rename", doc! {"a": [1]}, ops(doc! {"$rename": {"a": "_id"}})),
        upsert("dollar-fields-allowed", doc! {"a": 1}, ops(doc! {"$set": {"$x": 1}})),
        upsert("dotted-equality-creates-documents", doc! {"a.b": 1}, ops(doc! {"$set": {"c": 1}})),
        upsert("eq-operator", doc! {"a": {"$eq": 1}}, ops(doc! {"$set": {"c": 1}})),
        upsert("in-of-one-value", doc! {"a": {"$in": [1]}}, ops(doc! {"$set": {"c": 1}})),
        upsert("in-of-two-values-copies-nothing", doc! {"a": {"$in": [1, 2]}}, ops(doc! {"$set": {"c": 1}})),
        upsert("all-of-one-value", doc! {"a": {"$all": [1]}}, ops(doc! {"$set": {"c": 1}})),
        upsert("all-of-two-values", doc! {"a": {"$all": [1, 2]}}, ops(doc! {"$set": {"c": 1}})),
        upsert("or-of-one-condition", doc! {"$or": [{"a": 1}]}, ops(doc! {"$set": {"c": 1}})),
        upsert("or-of-two-conditions-copies-nothing", doc! {"$or": [{"a": 1}, {"b": 1}]}, ops(doc! {"$set": {"c": 1}})),
        upsert("comparisons-copy-nothing", doc! {"a": {"$gt": 1}}, ops(doc! {"$set": {"c": 1}})),
        upsert("null-equality", doc! {"a": Bson::Null}, ops(doc! {"$set": {"c": 1}})),
        upsert("regex-copies-nothing", doc! {"a": regex("x", "")}, ops(doc! {"$set": {"c": 1}})),
        upsert("eq-of-a-regex", doc! {"a": {"$eq": regex("x", "")}}, ops(doc! {"$set": {"c": 1}})),
        upsert("always-false-copies-nothing", doc! {"a": 1, "$alwaysFalse": 1}, ops(doc! {"$set": {"c": 1}})),
        upsert("all-of-nothing-copies-nothing", doc! {"b": 0, "a": {"$all": []}}, ops(doc! {"$set": {"c": 1}})),
        upsert("in-of-nothing-copies-nothing-from-8-0", doc! {"b": 0, "a": {"$in": []}}, ops(doc! {"$set": {"c": 1}})),
        upsert("always-true-is-dropped", doc! {"a": 1, "$alwaysTrue": 1}, ops(doc! {"$set": {"c": 1}})),
        upsert(
            "or-of-one-condition-and-always-false",
            doc! {"$or": [{"a": 1}, {"$alwaysFalse": 1}]},
            ops(doc! {"$set": {"c": 1}}),
        ),
        upsert("or-of-equal-values-from-8-0", doc! {"$or": [{"a": 1.0}, {"a": 1}]}, ops(doc! {"$set": {"c": 1}})),
        upsert(
            "or-of-different-values-copies-nothing",
            doc! {"$or": [{"a": 1}, {"a": 2}]},
            ops(doc! {"$set": {"c": 1}}),
        ),
        upsert(
            "or-of-equal-regexes-copies-nothing",
            doc! {"$or": [{"a": {"$eq": regex("x", "")}}, {"a": {"$eq": regex("x", "")}}]},
            ops(doc! {"$set": {"c": 1}}),
        ),
        upsert(
            "nested-and",
            doc! {"$and": [{"$and": [{"a": 1}, {"b.c": 2}]}, {"$or": [{"d": 3}]}]},
            ops(doc! {"$set": {"x": 1}}),
        )
        .unordered(),
        upsert(
            "or-with-always-true-copies-nothing",
            doc! {"$or": [{"a": 1}, {"$alwaysTrue": 1}]},
            ops(doc! {"$set": {"c": 1}}),
        ),
        upsert("matched-twice", doc! {"$and": [{"a": 1}, {"a": 1}]}, ops(doc! {"$set": {"c": 1}})),
        upsert("path-and-its-prefix", doc! {"a": 1, "a.b": 2}, ops(doc! {"$set": {"c": 1}})),
        upsert("prefix-after-path", doc! {"a.b": 2, "a": 1}, ops(doc! {"$set": {"c": 1}})),
        upsert("update-on-a-copied-field", doc! {"a": 1}, ops(doc! {"$inc": {"a": 1}})),
        upsert("error-names-no-id", doc! {"a": 1}, ops(doc! {"$push": {"a": 2}})),
        upsert("mul-creates-zeros", doc! {"a": 1}, ops(doc! {"$mul": {"x": -2.5, "y": decimal("-2.50"), "w": 3_i64}})),
        upsert("replacement-takes-only-the-id", doc! {"_id": 5, "a.b": 1}, ops(doc! {"x": 1})),
        upsert("replacement-without-id-in-filter", doc! {"a": 1}, ops(doc! {"x": 1})),
        upsert("replacement-other-id", doc! {"_id": 5}, ops(doc! {"_id": 6, "x": 1})),
        upsert("replacement-same-id", doc! {"_id": 5}, ops(doc! {"_id": 5, "x": 1})),
        upsert("replacement-array-id", doc! {"a": 1}, ops(doc! {"_id": [], "x": 1})),
        upsert("replacement-regex-id", doc! {"a": 1}, ops(doc! {"_id": regex("a", ""), "x": 1})),
        upsert("replacement-dollar-field", doc! {"a": 1}, ops(doc! {"x": 1, "$y": 1})),
        upsert("existing-document-is-updated", doc! {"z": 0}, ops(doc! {"$set": {"b": 1}})),
        upsert("duplicate-id", doc! {"z": 1}, ops(doc! {"$set": {"_id": 0}})),
        upsert("duplicate-id-of-another-numeric-type", doc! {"z": 1}, ops(doc! {"$setOnInsert": {"_id": 0.0}})),
        upsert("duplicate-id-from-a-replacement", doc! {"z": 1}, ops(doc! {"_id": 0_i64, "x": 1})),
        upsert("array-filters-on-insert", doc! {"a": [1, 2]}, ops(doc! {"$set": {"a.$[]": 0}})),
    ]);
    cases.push(
        update(
            "update/upsert/several-equalities",
            &one(doc! {"_id": 0}),
            doc! {"b": 1, "a": 2, "c.d": 3, "c.e": 4},
            doc! {"$set": {"x": 1}},
        )
        .upsert()
        .unordered(),
    );
    cases.push(
        update(
            "update/upsert/equalities-in-and-or-in-all",
            &one(doc! {"_id": 0}),
            doc! {"_id": {"$in": [5]}, "a": {"$all": [3]}, "$or": [{"b": 4}]},
            doc! {"$set": {"z": 1}},
        )
        .upsert()
        .unordered(),
    );

    cases.extend(nesting());

    let many =
        vec![doc! {"_id": 1, "a": 1}, doc! {"_id": 2, "a": 2}, doc! {"_id": 3, "a": "x"}, doc! {"_id": 4, "a": 4}];
    cases.extend([
        update("update/multi/every-match", &many, doc! {"a": {"$type": "number"}}, doc! {"$inc": {"a": 1}}).multi(),
        update("update/multi/counts-only-changes", &many, doc! {}, doc! {"$max": {"a": 2}}).multi(),
        update("update/multi/stops-at-an-error", &many, doc! {}, doc! {"$inc": {"a": 1}}).multi(),
        update("update/multi/one-without-multi", &many, doc! {}, doc! {"$inc": {"b": 1}}),
        update("update/multi/no-match", &many, doc! {"a": 9}, doc! {"$inc": {"b": 1}}).multi(),
    ]);
    cases.extend(expr_updates());
    cases.extend(pipeline_updates());
    cases
}

/// An update's pipeline (`[{$set: ...}, ...]`): stages of one document whose result replaces it.
fn pipeline_updates() -> Vec<Case> {
    let stages = |stages: Vec<Document>| Bson::Array(stages.into_iter().map(Bson::Document).collect());
    let document = doc! {"_id": 1, "a": 1, "b": {"c": 2, "d": "y"}, "s": "x", "n": null};
    let mut cases: Vec<Case> = on(
        "pipeline",
        document.clone(),
        vec![
            ("set-computes-a-field", stages(vec![doc! {"$set": {"t": {"$add": ["$a", 1]}}}])),
            (
                "set-reads-the-document-before-the-stage",
                stages(vec![doc! {"$set": {"a": {"$add": ["$a", 1]}, "t": "$a"}}]),
            ),
            (
                "a-stage-reads-what-the-one-before-set",
                stages(vec![doc! {"$set": {"a": {"$add": ["$a", 1]}}}, doc! {"$set": {"t": "$a"}}]),
            ),
            ("add-fields", stages(vec![doc! {"$addFields": {"t": {"$concat": ["$s", "$b.d"]}}}])),
            ("the-same-value-changes-nothing", stages(vec![doc! {"$set": {"a": 1}}])),
            ("the-same-value-computed-changes-nothing", stages(vec![doc! {"$set": {"a": {"$abs": "$a"}}}])),
            ("a-literal-keeps-a-dollar-string", stages(vec![doc! {"$set": {"s": {"$literal": "$a"}}}])),
            ("a-dollar-string-is-a-path", stages(vec![doc! {"$set": {"s": "$a"}}])),
            ("a-missing-path-removes-the-field", stages(vec![doc! {"$set": {"s": "$nothing"}}])),
            ("null-stays", stages(vec![doc! {"$set": {"t": {"$add": ["$n", 1]}}}])),
            (
                "if-null-and-cond",
                stages(vec![doc! {"$set": {"t": {"$cond": {
                    "if": {"$gt": ["$a", 0]},
                    "then": {"$ifNull": ["$nothing", {"$literal": "d"}]},
                    "else": null,
                }}}}]),
            ),
            ("set-of-an-embedded-field", stages(vec![doc! {"$set": {"b.c": {"$multiply": ["$b.c", 3]}}}])),
            ("set-below-a-missing-field-makes-a-document", stages(vec![doc! {"$set": {"m.n": 1}}])),
            ("set-below-a-scalar-makes-a-document", stages(vec![doc! {"$set": {"a.x": 1}}])),
            ("unset-a-field", stages(vec![doc! {"$unset": "b"}])),
            ("unset-fields", stages(vec![doc! {"$unset": ["b.c", "s"]}])),
            ("unset-a-missing-field-changes-nothing", stages(vec![doc! {"$unset": "nothing"}])),
            ("set-then-unset", stages(vec![doc! {"$set": {"t": "$a"}}, doc! {"$unset": "a"}])),
            ("project-an-inclusion-keeps-id", stages(vec![doc! {"$project": {"a": 1}}])),
            ("project-an-exclusion", stages(vec![doc! {"$project": {"b": 0}}])),
            ("project-a-computed-field", stages(vec![doc! {"$project": {"t": {"$toUpper": "$s"}}}])),
            ("replace-with-keeps-id", stages(vec![doc! {"$replaceWith": {"x": "$a"}}])),
            ("replace-root", stages(vec![doc! {"$replaceRoot": {"newRoot": "$b"}}])),
            ("replace-with-a-value-that-is-not-a-document", stages(vec![doc! {"$replaceWith": "$a"}])),
            ("id-set-to-the-same-value", stages(vec![doc! {"$set": {"_id": 1}}])),
            ("id-set-to-another-value", stages(vec![doc! {"$set": {"_id": 2}}])),
            ("id-of-a-replacement-may-not-change", stages(vec![doc! {"$replaceWith": {"_id": 2}}])),
            ("id-unset-is-kept", stages(vec![doc! {"$unset": "_id"}])),
            ("id-moves-to-the-front", stages(vec![doc! {"$replaceWith": {"a": 3, "_id": 1}}])),
            ("now-is-a-date", stages(vec![doc! {"$set": {"t": {"$type": "$$NOW"}}}])),
            ("root-is-the-document", stages(vec![doc! {"$set": {"t": {"$type": "$$ROOT"}, "u": "$$ROOT.a"}}])),
            ("empty-pipeline-changes-nothing", stages(vec![])),
            ("an-error-of-an-expression", stages(vec![doc! {"$set": {"a": {"$divide": ["$a", 0]}}}])),
            ("match-is-not-allowed", stages(vec![doc! {"$match": {"a": 1}}])),
            ("limit-is-not-allowed", stages(vec![doc! {"$limit": 1}])),
            ("sort-is-not-allowed", stages(vec![doc! {"$set": {"t": 1}}, doc! {"$sort": {"a": 1}}])),
            ("group-is-not-allowed", stages(vec![doc! {"$group": {"_id": null}}])),
            ("a-stage-is-parsed-before-what-updates-take", stages(vec![doc! {"$match": 1}])),
            ("unknown-stage", stages(vec![doc! {"$nope": {}}])),
            (
                "unknown-stage-after-an-unimplemented-one",
                stages(vec![doc! {"$sample": {"size": 1}}, doc! {"$nope": {}}]),
            ),
            ("stage-of-two-fields", stages(vec![doc! {"$set": {"t": 1}, "$unset": "a"}])),
            ("set-of-a-dollar-field-is-refused", stages(vec![doc! {"$set": {"$t": 1}}])),
            ("set-takes-a-document", stages(vec![doc! {"$set": 1}])),
        ],
    );
    let many =
        vec![doc! {"_id": 1, "a": 1}, doc! {"_id": 2, "a": 2}, doc! {"_id": 3, "a": "x"}, doc! {"_id": 4, "a": 4}];
    let double = stages(vec![doc! {"$set": {"a": {"$multiply": ["$a", 2]}}}]);
    cases.extend([
        update("update/pipeline/multi-every-match", &many, doc! {"a": {"$type": "number"}}, double.clone()).multi(),
        update("update/pipeline/multi-stops-at-an-error", &many, doc! {}, double.clone()).multi(),
        update("update/pipeline/one-without-multi", &many, doc! {"a": {"$gt": 1}}, double.clone()),
        update("update/pipeline/no-array-filters", &many, doc! {}, double.clone()).array_filters(vec![doc! {"x": 1}]),
        update("update/pipeline/upsert-runs-on-the-equalities", &many, doc! {"_id": 7, "a": 5}, double.clone())
            .upsert(),
        update("update/pipeline/upsert-of-a-match", &many, doc! {"_id": 2}, double.clone()).upsert(),
        update(
            "update/pipeline/upsert-keeps-the-id-of-the-filter",
            &many,
            doc! {"_id": 8},
            stages(vec![doc! {"$replaceWith": {"z": 1}}]),
        )
        .upsert(),
        update(
            "update/pipeline/upsert-may-not-change-the-id-of-the-filter",
            &many,
            doc! {"_id": 8},
            stages(vec![doc! {"$set": {"_id": 9}}]),
        )
        .upsert(),
    ]);
    // The result is converted to BSON as an aggregation's is: refused past 200 levels, the root
    // included, before the check of what an update may store (180 levels below the root).
    let wrapped = |levels: usize| stages((0..levels).map(|_| doc! {"$replaceWith": {"a": "$$ROOT"}}).collect());
    let mut removed = (0..250).map(|_| doc! {"$replaceWith": {"a": "$$ROOT"}}).collect::<Vec<_>>();
    removed.push(doc! {"$replaceWith": {"b": 1}});
    cases.extend(on(
        "pipeline",
        doc! {"_id": 1},
        vec![
            ("result-may-nest-180-levels", wrapped(179)),
            ("result-past-180-levels-cannot-be-stored", wrapped(180)),
            ("result-past-200-levels-cannot-be-converted", wrapped(200)),
            ("a-later-stage-may-remove-what-nests-too-deep", stages(removed)),
        ],
    ));
    let mut cases: Vec<Case> = cases.into_iter().map(Case::in_memory).collect();
    // The in-memory MongoDB's requests hold stages as documents: the engine alone.
    cases.extend(on("pipeline", document, vec![("a-stage-that-is-not-a-document", Bson::Array(vec![Bson::Int32(1)]))]));
    // bsonic.expr.sum_of(): the sum of a value of each element of an array of documents.
    let lines = doc! {"_id": 1, "a": 1.5, "l": [{"q": 2, "p": 2.5}, {"q": 1, "p": null}, {"p": 1}]};
    cases.extend(on(
        "pipeline",
        lines,
        vec![(
            "set-of-a-sum-of-the-elements-of-an-array",
            stages(vec![doc! {"$set": {"t": {"$add": [
                {"$sum": {"$map": {"input": "$l", "in": {"$multiply": ["$$this.q", "$$this.p"]}}}},
                "$a",
            ]}}}]),
        )],
    ));
    cases
}

/// `$expr` in what an update reads: its filter, not its array filters, its `$pull` conditions or
/// the filter of an upsert.
fn expr_updates() -> Vec<Case> {
    let many = vec![
        doc! {"_id": 1, "a": 1, "b": 2, "list": [1, 5, 9]},
        doc! {"_id": 2, "a": 3, "b": 2, "list": []},
        doc! {"_id": 3, "a": 5, "b": 9, "list": [7]},
    ];
    let greater = doc! {"$expr": {"$gt": ["$a", "$b"]}};
    vec![
        update("update/expr/filters-the-documents", &many, greater.clone(), doc! {"$set": {"x": 1}}).multi(),
        update("update/expr/filters-the-first-document", &many, greater.clone(), doc! {"$set": {"x": 1}}),
        update(
            "update/expr/an-error-while-it-runs-is-a-write-error",
            &many,
            doc! {"$expr": {"$add": ["$list", 1]}},
            doc! {"$set": {"x": 1}},
        )
        .multi(),
        update(
            "update/expr/a-constant-error-is-a-write-error",
            &many,
            doc! {"$expr": {"$divide": [1, 0]}},
            doc! {"$set": {"x": 1}},
        ),
        update("update/expr/not-in-the-filter-of-an-upsert", &many, greater.clone(), doc! {"$set": {"x": 1}}).upsert(),
        update(
            "update/expr/not-in-the-filter-of-an-upsert-under-and",
            &many,
            doc! {"$and": [{"a": 7}, greater.clone()]},
            doc! {"$set": {"x": 1}},
        )
        .upsert(),
        update("update/expr/not-in-the-filter-of-a-replacing-upsert", &many, greater.clone(), doc! {"y": 1}).upsert(),
        update(
            "update/expr/the-update-is-parsed-before-the-filter",
            &many,
            doc! {"$expr": {"$divide": [1, 0]}},
            doc! {"$nope": {"x": 1}},
        ),
        update("update/expr/not-in-array-filters", &many, doc! {}, doc! {"$set": {"list.$[x]": 0}})
            .array_filters(vec![doc! {"$expr": {"$gt": ["$x", 1]}}]),
        update(
            "update/expr/not-in-array-filters-beside-an-identifier",
            &many,
            doc! {},
            doc! {"$set": {"list.$[x]": 0}},
        )
        .array_filters(vec![doc! {"x": {"$gt": 1}, "$expr": true}]),
        update("update/expr/not-in-pull", &many, doc! {}, doc! {"$pull": {"list": {"$expr": true}}}),
        update(
            "update/expr/number-of-fields-of-a-document-below-a-bound-or-holds-the-key",
            &[
                doc! {"_id": 1, "d": {"a": 1, "b": 2}},
                doc! {"_id": 2, "d": {"a": 1, "c": 2}},
                doc! {"_id": 3, "d": {"a": 1}},
                doc! {"_id": 4},
            ],
            doc! {"$expr": {"$or": [
                {"$ne": [{"$type": "$d.b"}, "missing"]},
                {"$lt": [{"$size": {"$objectToArray": {"$ifNull": ["$d", {}]}}}, 2]},
            ]}},
            doc! {"$inc": {"d.b": 1}},
        )
        .multi(),
    ]
}

/// The server refuses an update that nests objects or arrays more than 200 levels below the
/// command (whose `updates` hold the statement here: `updates.0.u` is three levels down), before
/// it reads any of it; and a path of more than 255 parts, before anything else it checks of a
/// path.
fn nesting() -> Vec<Case> {
    let documents = one(doc! {"_id": 1, "a": 1});
    let case = |rule: &str, filter: Document, change: Bson| {
        update(format!("update/nesting/{rule}"), &documents, filter, change)
    };
    let path = |parts: usize| vec!["a"; parts].join(".");
    let Bson::Document(replacement) = nested_value(201) else { unreachable!("a document") };
    vec![
        case("update-200-levels-below-the-command", doc! {}, ops(doc! {"$set": {"v": nested_value(196)}})),
        case("update-201-levels-below-the-command-is-refused", doc! {}, ops(doc! {"$set": {"v": nested_value(197)}})),
        case("filter-nested-too-deep-is-refused", doc! {"x": nested_value(200)}, ops(doc! {"$set": {"v": 1}})),
        case("refused-before-the-update-is-parsed", doc! {"x": nested_value(200)}, ops(doc! {"$bad": {"v": 1}})),
        case("replacement-nested-too-deep-is-refused", doc! {}, ops(replacement)),
        case(
            "pipeline-nested-too-deep-is-refused",
            doc! {},
            Bson::Array(vec![Bson::Document(doc! {"$set": {"v": {"$literal": nested_value(197)}}})]),
        ),
        update(
            "update/nesting/array-filter-nested-too-deep-is-refused",
            &documents,
            doc! {},
            doc! {"$set": {"a.$[e]": 1}},
        )
        .array_filters(vec![doc! {"e": nested_value(199)}]),
        case("path-of-255-parts", doc! {}, ops(doc! {"$set": {path(255): 1}})),
        case("path-of-256-parts-is-refused", doc! {}, ops(doc! {"$set": {path(256): 1}})),
        case("path-of-256-empty-parts-is-refused", doc! {}, ops(doc! {"$set": {".".repeat(255): 1}})),
        case("path-of-255-empty-parts", doc! {}, ops(doc! {"$set": {".".repeat(254): 1}})),
        case("rename-to-256-parts-is-refused", doc! {}, ops(doc! {"$rename": {"a": path(256)}})),
        case("path-length-before-the-value", doc! {}, ops(doc! {"$inc": {path(256): "x"}})),
        case("path-length-before-a-conflict", doc! {}, ops(doc! {"$set": {"a": 1, path(256): 1}})),
        update(
            "update/nesting/path-length-before-an-unused-array-filter",
            &documents,
            doc! {},
            doc! {"$set": {path(256): 1}},
        )
        .array_filters(vec![doc! {"e": 1}]),
    ]
}
