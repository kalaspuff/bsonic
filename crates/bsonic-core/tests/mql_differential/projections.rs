//! Projections of finds: inclusions, exclusions, computed fields, find's `$slice` and
//! `$elemMatch`, and what the server refuses.

use bson::{Bson, Document, doc};

use crate::filters::decimal;
use crate::harness::{Case, find};

fn people() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "name": "ada", "b": 2, "a": {"x": 1, "y": 2}, "tags": ["a", "b", "c", "d"]},
        doc! {"_id": 2, "a": [{"x": 3, "y": 4}, {"y": 5}, 7, [{"x": 8}]], "b": "s", "name": "bo"},
        doc! {"_id": 3, "name": Bson::Null, "a": 5},
        doc! {"_id": 4, "tags": [], "a": []},
        doc! {"_id": 5},
    ]
}

fn scores() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "s": [{"k": 1, "v": 10}, {"k": 2, "v": 20}, {"k": 2, "v": 30}], "n": [1, 5, 9]},
        doc! {"_id": 2, "s": [{"k": 3}], "n": [[5], 6, {"k": 2}]},
        doc! {"_id": 3, "s": {"k": 2}, "n": 5},
        doc! {"_id": 4, "s": [[{"k": 2}], 2, {"k": 2, "v": 0}], "n": []},
    ]
}

fn projected(rule: &str, documents: &[Document], projection: Document) -> Case {
    find(format!("projection/{rule}"), documents, doc! {}).projection(projection)
}

pub fn cases() -> Vec<Case> {
    let mut cases = inclusions();
    cases.extend(exclusions());
    cases.extend(computed());
    cases.extend(refusals());
    cases.extend(long_paths());
    cases.extend(slices());
    cases.extend(elem_matches());
    cases.push(
        find("projection/expr/not-in-an-elem-match-projection", &[doc! {"_id": 1, "a": [1, 2]}], doc! {})
            .projection(doc! {"a": {"$elemMatch": {"$expr": true}}}),
    );
    cases.push(
        find(
            "projection/expr/a-filter-with-expr-and-a-positional-projection",
            &[doc! {"_id": 1, "a": [1, 5, 9], "b": 2}, doc! {"_id": 2, "a": [4], "b": 1}],
            doc! {"a": {"$gt": 3}, "$expr": {"$gt": [{"$size": "$a"}, "$b"]}},
        )
        .projection(doc! {"a.$": 1}),
    );
    cases
}

fn inclusions() -> Vec<Case> {
    let people = people();
    vec![
        projected("include-a-field", &people, doc! {"name": 1}),
        projected("include-keeps-the-document-order", &people, doc! {"b": 1, "name": 1, "a": 1}),
        projected("include-without-id", &people, doc! {"name": 1, "_id": 0}),
        projected("include-only-id", &people, doc! {"_id": 1}),
        projected("include-with-true", &people, doc! {"b": true}),
        projected("include-with-a-fraction", &people, doc! {"b": 0.5}),
        projected("include-with-minus-one", &people, doc! {"b": -1}),
        projected("include-with-a-long", &people, doc! {"b": 1_i64}),
        projected("include-with-a-decimal", &people, doc! {"b": decimal("2")}),
        projected("include-with-nan", &people, doc! {"b": f64::NAN}),
        projected("include-a-dotted-path", &people, doc! {"a.x": 1}),
        projected("include-a-sub-projection", &people, doc! {"a": {"x": 1}}),
        projected("include-two-paths-of-a-field", &people, doc! {"a.y": 1, "a.x": 1}),
        projected("include-through-arrays-drops-other-values", &people, doc! {"a.x": 1, "_id": 0}),
        projected("include-an-id-field", &[doc! {"_id": {"x": 1, "y": 2}, "a": 1}], doc! {"_id.x": 1}),
        projected("include-a-missing-field", &people, doc! {"zz": 1}),
        projected("include-a-position-is-a-field-name", &people, doc! {"tags.0": 1}),
    ]
}

fn exclusions() -> Vec<Case> {
    let people = people();
    vec![
        projected("exclude-a-field", &people, doc! {"name": 0}),
        projected("exclude-id", &people, doc! {"_id": 0}),
        projected("exclude-with-false", &people, doc! {"b": false}),
        projected("exclude-with-a-double-zero", &people, doc! {"b": 0.0}),
        projected("exclude-with-a-decimal-zero", &people, doc! {"b": decimal("0")}),
        projected("exclude-a-dotted-path", &people, doc! {"a.x": 0}),
        projected("exclude-a-sub-projection", &people, doc! {"a": {"y": 0}, "b": 0}),
        projected("exclude-and-include-id", &people, doc! {"_id": 1, "name": 0}),
        projected("exclude-an-id-field", &[doc! {"_id": {"x": 1, "y": 2}, "a": 1}], doc! {"_id.x": 0}),
        projected("include-then-exclude-is-refused", &people, doc! {"name": 1, "b": 0}),
        projected("exclude-then-include-is-refused", &people, doc! {"b": 0, "name": 1}),
        projected("exclude-id-in-an-inclusion", &people, doc! {"_id": 0, "b": 1}),
    ]
}

fn computed() -> Vec<Case> {
    let people = people();
    vec![
        projected("computed-field-path", &people, doc! {"n": "$name"}),
        projected("computed-fields-come-after-included-ones", &people, doc! {"n": "$name", "b": 1, "_id": 0}),
        projected("computed-literal-string", &people, doc! {"s": "text"}),
        projected("computed-literal-operator", &people, doc! {"s": {"$literal": 1}}),
        projected("computed-null", &people, doc! {"s": Bson::Null}),
        projected("computed-expression", &people, doc! {"c": {"$concat": ["$name", "!"]}}),
        projected("computed-remove", &people, doc! {"c": "$$REMOVE", "b": 1}),
        projected("computed-root", &people, doc! {"r": "$$ROOT", "_id": 0}),
        projected("computed-id", &people, doc! {"_id": "$name"}),
        projected("computed-nested-path", &people, doc! {"a.z": "$_id"}),
        projected("computed-nested-object", &people, doc! {"a": {"z": "$_id", "x": 1}}),
        projected("computed-in-an-exclusion-is-refused", &people, doc! {"b": 0, "c": "$name"}),
        projected("expression-in-an-exclusion-is-refused", &people, doc! {"b": 0, "c": {"$toUpper": "$name"}}),
        projected("exclusion-after-a-computed-field-is-refused", &people, doc! {"c": "$name", "b": 0}),
        projected("constant-error-at-parse", &people, doc! {"c": {"$add": [1, "x"]}}),
        projected("error-while-the-find-runs", &people, doc! {"c": {"$add": ["$b", 1]}}),
        find("projection/error-in-a-skipped-document", &people, doc! {})
            .projection(doc! {"c": {"$add": ["$b", 1]}})
            .skip(2),
        find("projection/error-after-the-limit", &people, doc! {}).projection(doc! {"c": {"$add": ["$b", 1]}}).limit(1),
        find("projection/sort-error-before-projection-error", &scores(), doc! {})
            .projection(doc! {"c": {"$add": ["$s", 1]}})
            .sort(doc! {"s": 1, "n": 1}),
        find("projection/sort-by-an-excluded-field", &people, doc! {}).projection(doc! {"b": 0}).sort(doc! {"b": -1}),
        projected("constant-folded-before-the-sort-is-parsed", &people, doc! {"c": {"$add": [1, "x"]}}),
        find("projection/sort-error-before-folding-error", &people, doc! {})
            .projection(doc! {"c": {"$add": [1, "x"]}})
            .sort(doc! {"a": "x"}),
        find("projection/filter-error-before-projection-error", &people, doc! {"$bad": 1})
            .projection(doc! {"a": 1, "b": 0}),
        find("projection/projection-error-before-sort-error", &people, doc! {})
            .projection(doc! {"a": 1, "b": 0})
            .sort(doc! {"a": "x"}),
    ]
}

fn refusals() -> Vec<Case> {
    let people = people();
    vec![
        projected("empty-is-no-projection", &people, doc! {}),
        projected("empty-sub-projection", &people, doc! {"a": {}}),
        projected("path-collision-prefix-first", &people, doc! {"a": 1, "a.x": 1}),
        projected("path-collision-prefix-last", &people, doc! {"a.x": 1, "a": 1}),
        projected("path-collision-in-a-sub-projection", &people, doc! {"a": {"x": 1, "x.y": 1}}),
        projected("path-collision-of-a-computed-field", &people, doc! {"a": "$b", "a.x": 1}),
        projected("unknown-expression", &people, doc! {"a": {"$foo": 1}}),
        projected("dollar-field-in-a-sub-projection", &people, doc! {"a": {"x": 1, "$y": 1}}),
        projected("dollar-field", &people, doc! {"$a": 1}),
        projected("empty-field-name", &people, doc! {"": 1}),
        projected("empty-part", &people, doc! {"a..x": 1}),
        projected("dollar-part", &people, doc! {"a.$x": 1}),
        projected("positional-in-the-middle", &people, doc! {"a.$.x": 1}),
        projected("positional-exclusion", &people, doc! {"tags.$": 0}),
        projected("positional-sub-object", &people, doc! {"tags.$": {"x": 1}}),
        projected("positional-literal", &people, doc! {"tags.$": "x"}),
        find("projection/positional", &people, doc! {"tags": "b"}).projection(doc! {"tags.$": 1}).refused(),
        projected("meta", &people, doc! {"s": {"$meta": "textScore"}}).refused(),
    ]
}

/// A projection's paths add up across its sub-projections, and the server refuses those of more
/// than 200 parts: a sub-projection as it reads it, any other once it has read them all.
fn long_paths() -> Vec<Case> {
    let people = people();
    let path = |name: &str, parts: usize| vec![name; parts].join(".");
    let nested = |outer: usize, inner: usize, value: Bson| {
        let mut inner_projection = Document::new();
        inner_projection.insert(path("b", inner), value);
        let mut projection = Document::new();
        projection.insert(path("a", outer), inner_projection);
        projection
    };
    let three_levels = |first: usize, second: usize, third: usize| {
        let mut projection = Document::new();
        projection.insert(path("a", first), nested(second, third, Bson::Int32(1)));
        projection
    };
    vec![
        projected("path-of-200-parts-across-sub-projections", &people, three_levels(100, 99, 1)),
        projected("path-of-201-parts-across-sub-projections", &people, three_levels(100, 99, 2)),
        projected("sub-projection-at-200-parts", &people, three_levels(100, 100, 1)),
        projected("sub-projection-beyond-200-parts", &people, three_levels(100, 101, 1)),
        projected("path-of-200-parts-under-a-sub-projection", &people, nested(199, 1, Bson::Int32(1))),
        projected("path-of-201-parts-under-a-sub-projection", &people, nested(150, 51, Bson::Int32(1))),
        projected("sub-projection-of-200-parts", &people, nested(200, 1, Bson::Int32(1))),
        projected("long-exclusion-path", &people, nested(150, 51, Bson::Int32(0))),
        projected("long-computed-path", &people, nested(150, 51, Bson::Document(doc! {"$literal": 1}))),
        projected("long-slice-path", &people, nested(150, 51, Bson::Document(doc! {"$slice": 1}))),
        projected("long-path-is-refused-after-the-fields-are-read", &people, {
            let mut projection = nested(150, 51, Bson::Int32(1));
            projection.insert("b", 0);
            projection
        }),
        projected("long-path-is-refused-before-constants-fold", &people, {
            let mut projection = doc! {"x": {"$divide": [1, 0]}};
            projection.extend(nested(150, 52, Bson::Int32(1)));
            projection
        }),
        projected("long-path-is-refused-before-the-sort", &people, nested(150, 51, Bson::Int32(1))).sort(doc! {"a": 2}),
        projected("sub-projection-beyond-200-parts-is-refused-before-its-fields", &people, {
            let mut projection = doc! {"b": 0};
            projection.extend(three_levels(100, 101, 1));
            projection
        }),
        projected("empty-sub-projection-is-refused-before-its-path-length", &people, {
            let mut projection = Document::new();
            projection.insert(path("a", 100), doc! {path("b", 100): {}});
            projection
        }),
    ]
}

fn slices() -> Vec<Case> {
    let people = people();
    let scores = scores();
    vec![
        projected("slice-first", &people, doc! {"tags": {"$slice": 2}}),
        projected("slice-last", &people, doc! {"tags": {"$slice": -3}}),
        projected("slice-zero", &people, doc! {"tags": {"$slice": 0}}),
        projected("slice-more-than-there-are", &people, doc! {"tags": {"$slice": 10}}),
        projected("slice-skip-and-limit", &people, doc! {"tags": {"$slice": [1, 2]}}),
        projected("slice-negative-skip", &people, doc! {"tags": {"$slice": [-3, 2]}}),
        projected("slice-skip-past-the-end", &people, doc! {"tags": {"$slice": [9, 2]}}),
        projected("slice-negative-skip-past-the-start", &people, doc! {"tags": {"$slice": [-9, 2]}}),
        projected("slice-fraction-truncates", &people, doc! {"tags": {"$slice": 1.9}}),
        projected("slice-long", &people, doc! {"tags": {"$slice": -1_i64}}),
        projected("slice-decimal", &people, doc! {"tags": {"$slice": decimal("2.5")}}),
        projected("slice-nan-is-zero", &people, doc! {"tags": {"$slice": f64::NAN}}),
        projected("slice-huge", &people, doc! {"tags": {"$slice": 1e20}}),
        projected("slice-of-a-value-that-is-not-an-array", &people, doc! {"name": {"$slice": 1}}),
        projected("slice-keeps-every-other-field", &people, doc! {"tags": {"$slice": 1}}),
        projected("slice-with-an-inclusion", &people, doc! {"tags": {"$slice": 1}, "name": 1}),
        projected("slice-with-an-exclusion", &people, doc! {"tags": {"$slice": 1}, "name": 0}),
        projected("slice-with-id-included", &people, doc! {"tags": {"$slice": 1}, "_id": 1}),
        projected("slice-with-id-excluded", &people, doc! {"tags": {"$slice": 1}, "_id": 0}),
        projected("slice-two-fields", &scores, doc! {"s": {"$slice": 1}, "n": {"$slice": -1}}),
        projected("slice-through-arrays-of-documents", &people, doc! {"a.x": {"$slice": 1}}),
        projected("slice-nested", &scores, doc! {"s.v": {"$slice": 1}}),
        projected("slice-with-a-computed-field", &people, doc! {"tags": {"$slice": 1}, "n": "$name"}),
        projected("slice-limit-zero-is-refused", &people, doc! {"tags": {"$slice": [1, 0]}}),
        projected("slice-negative-limit-is-refused", &people, doc! {"tags": {"$slice": [1, -1]}}),
        projected("slice-string-is-refused", &people, doc! {"tags": {"$slice": "x"}}),
        projected("slice-one-element-array", &people, doc! {"tags": {"$slice": [1]}}),
        projected("slice-three-element-array", &people, doc! {"tags": {"$slice": [1, 2, 3]}}),
        projected("slice-string-skip", &people, doc! {"tags": {"$slice": ["x", 1]}}),
        projected("slice-string-limit", &people, doc! {"tags": {"$slice": [1, "x"]}}),
        projected("slice-expression-form", &people, doc! {"t": {"$slice": ["$tags", 1, 2]}}),
        projected("slice-expression-form-of-a-path", &people, doc! {"tags": {"$slice": ["$tags", -1]}}),
        projected("slice-in-a-sub-projection", &people, doc! {"a": {"x": {"$slice": 1}}}),
        projected("slice-after-an-exclusion-is-refused", &people, doc! {"b": 0, "tags": {"$slice": "x"}}),
    ]
}

fn elem_matches() -> Vec<Case> {
    let scores = scores();
    vec![
        projected("elem-match-first-matching-document", &scores, doc! {"s": {"$elemMatch": {"k": 2}}}),
        projected("elem-match-value", &scores, doc! {"n": {"$elemMatch": {"$gt": 4}}}),
        projected("elem-match-no-match", &scores, doc! {"s": {"$elemMatch": {"k": 9}}}),
        projected("elem-match-empty-matches-documents-and-arrays", &scores, doc! {"n": {"$elemMatch": {}}}),
        projected("elem-match-with-an-inclusion", &scores, doc! {"s": {"$elemMatch": {"k": 2}}, "n": 1}),
        projected("elem-match-is-added-last", &scores, doc! {"n": {"$elemMatch": {"$gte": 5}}, "s": 1}),
        projected("elem-match-without-id", &scores, doc! {"s": {"$elemMatch": {"k": 2}}, "_id": 0}),
        projected("elem-match-with-an-exclusion", &scores, doc! {"s": {"$elemMatch": {"k": 2}}, "n": 0}),
        projected("elem-match-and-slice", &scores, doc! {"s": {"$elemMatch": {"k": 2}}, "n": {"$slice": 1}}),
        projected(
            "elem-match-and-slice-with-id",
            &scores,
            doc! {"s": {"$elemMatch": {"k": 2}}, "n": {"$slice": 1}, "_id": 1},
        ),
        projected("elem-match-not-an-object", &scores, doc! {"s": {"$elemMatch": 1}}),
        projected("elem-match-dotted", &scores, doc! {"s.k": {"$elemMatch": {"k": 2}}}),
        projected("elem-match-in-a-sub-projection", &scores, doc! {"s": {"k": {"$elemMatch": {"k": 2}}}}),
        projected("elem-match-bad-filter", &scores, doc! {"s": {"$elemMatch": {"$foo": 1}}}),
        projected("elem-match-and-operator", &scores, doc! {"s": {"$elemMatch": {"k": 2, "v": {"$gt": 20}}}}),
        find("projection/elem-match-with-a-filter", &scores, doc! {"n": 5})
            .projection(doc! {"n": {"$elemMatch": {"$lt": 6}}}),
    ]
}
