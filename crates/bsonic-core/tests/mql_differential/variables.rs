//! The `let` variables of `aggregate`: each is evaluated once, before any document is read, and
//! the stages read it as `$$name`, as a constant.

use bson::{Bson, Document, doc};

use crate::harness::{Case, aggregate};

fn people() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "name": "ann", "team": "x", "score": 10, "a": 1},
        doc! {"_id": 2, "name": "bob", "team": "y", "score": 5, "a": 0},
        doc! {"_id": 3, "name": "cid", "team": "x", "score": 7, "a": 2},
    ]
}

fn case(rule: &str, documents: &[Document], stages: Vec<Document>, variables: Document) -> Case {
    aggregate(format!("let/{rule}"), documents, stages).variables(variables)
}

/// A `$project` of the variable `v` only.
fn shown(expression: impl Into<Bson>) -> Document {
    doc! {"$project": {"v": expression.into()}}
}

/// The `let` variables of `aggregate`.
pub fn cases() -> Vec<Case> {
    let docs = people();
    vec![
        // The stages read them, in every expression.
        case("project-reads-a-variable", &docs, vec![shown("$$x")], doc! {"x": 5}),
        case(
            "match-expr-reads-a-variable",
            &docs,
            vec![doc! {"$match": {"$expr": {"$gte": ["$score", "$$min"]}}}],
            doc! {"min": 7},
        ),
        case("match-without-expr-takes-the-text", &docs, vec![doc! {"$match": {"name": "$$x"}}], doc! {"x": "ann"}),
        case("set-reads-a-variable", &docs, vec![doc! {"$set": {"a": {"$add": ["$a", "$$step"]}}}], doc! {"step": 10}),
        case(
            "group-reads-variables",
            &docs,
            vec![
                doc! {"$group": {"_id": "$$key", "n": {"$sum": "$$one"}, "s": {"$max": {"$add": ["$score", "$$one"]}}}},
            ],
            doc! {"key": "all", "one": 1},
        ),
        case(
            "replace-root-reads-a-variable",
            &docs,
            vec![doc! {"$replaceRoot": {"newRoot": "$$doc"}}],
            doc! {"doc": {"a": 1, "b": [1, 2]}},
        ),
        case(
            "paths-into-variables",
            &docs,
            vec![shown(doc! {"b": "$$x.a.b", "c": "$$x.arr.c", "none": "$$x.nope"})],
            doc! {"x": {"a": {"b": 1}, "arr": [{"c": 1}, {"c": 2}, {"d": 3}]}},
        ),
        case("a-literal-keeps-a-dollar-string", &docs, vec![shown("$$label")], doc! {"label": {"$literal": "$name"}}),
        case("remove-makes-a-missing-variable", &docs, vec![shown("$$x")], doc! {"x": "$$REMOVE"}),
        case("an-empty-let", &docs, vec![shown("$name")], doc! {}),
        // Each is evaluated once, before the stages: $$NOW is the same in both, and the
        // variable a constant.
        case(
            "now-is-available",
            &docs,
            vec![shown(doc! {"same": {"$eq": ["$$t", "$$NOW"]}, "type": {"$type": "$$t"}})],
            doc! {"t": "$$NOW"},
        ),
        aggregate("let/now-folds-as-a-constant", &docs, vec![shown(doc! {"$add": ["$$NOW", "x"]})]),
        aggregate("let/now-folds-where-documents-are-not-read", &[], vec![shown(doc! {"$add": ["$$NOW", "x"]})]),
        case(
            "later-variables-read-earlier-ones",
            &docs,
            vec![shown(doc! {"a": "$$a", "b": "$$b"})],
            doc! {"a": 1, "b": {"$add": ["$$a", 1]}},
        ),
        case("earlier-variables-cannot-read-later-ones", &docs, vec![shown("$$b")], doc! {"b": "$$a", "a": 1}),
        case("errors-of-variables-come-before-any-document", &[], vec![], doc! {"x": {"$divide": [1, 0]}}),
        case(
            "errors-of-variables-come-before-stages-are-parsed",
            &docs,
            vec![doc! {"$match": 1}],
            doc! {"x": {"$divide": [1, 0]}},
        ),
        case("unknown-stages-come-before-variables", &docs, vec![doc! {"$nope": 1}], doc! {"x": {"$divide": [1, 0]}}),
        case("variables-fold-as-constants", &docs, vec![shown(doc! {"$divide": [1, "$$zero"]})], doc! {"zero": 0}),
        case(
            "variables-fold-where-documents-are-not-read",
            &[],
            vec![shown(doc! {"$divide": [1, "$$zero"]})],
            doc! {
                "zero": 0
            },
        ),
        case(
            "folded-variables-decide-a-cond",
            &docs,
            vec![shown(doc! {"$cond": ["$$flag", "$name", {"$divide": [1, 0]}]})],
            doc! {"flag": true},
        ),
        // They read no field of a document.
        case("field-paths-are-refused", &docs, vec![], doc! {"x": "$a"}),
        case("root-is-refused", &docs, vec![], doc! {"x": "$$ROOT"}),
        case("current-is-refused", &docs, vec![], doc! {"x": "$$CURRENT.a"}),
        case("a-field-path-deep-in-an-expression-is-refused", &docs, vec![], doc! {"x": {"$add": [1, "$a"]}}),
        // Names: as `$let` takes them, and what system variables may be set.
        case("undefined-variables-of-stages", &docs, vec![shown("$$nope")], doc! {"x": 1}),
        case("names-start-with-a-lowercase-letter", &docs, vec![], doc! {"Upper": 1}),
        case("names-have-letters-digits-and-underscores", &docs, vec![], doc! {"a-b": 1}),
        case("names-are-not-empty", &docs, vec![], doc! {"": 1}),
        case("names-may-not-start-with-an-underscore", &docs, vec![], doc! {"_a": 1}),
        case("names-may-have-non-ascii-letters", &docs, vec![shown("$$é")], doc! {"é": 1}),
        case("root-is-not-a-name-to-set", &docs, vec![], doc! {"ROOT": 1}),
        case("remove-is-not-a-name-to-set", &docs, vec![], doc! {"REMOVE": 1}),
        case("now-is-not-a-name-to-set", &docs, vec![], doc! {"NOW": 1}),
        case("cluster-time-is-not-a-name-to-set", &docs, vec![], doc! {"CLUSTER_TIME": 1}),
        case("user-roles-is-not-a-name-to-set", &docs, vec![], doc! {"USER_ROLES": 1}),
        case("search-meta-is-not-a-name-to-set", &docs, vec![], doc! {"SEARCH_META": 1}),
        case("names-are-checked-before-values", &docs, vec![], doc! {"Upper": {"$divide": [1, 0]}}),
        case("variables-are-checked-in-order", &docs, vec![], doc! {"a": {"$divide": [1, 0]}, "Upper": 1}),
        case("internal-constants-are-checked-in-order", &docs, vec![], doc! {"a": "$b", "NOW": 1}),
        // CURRENT may be set: field paths read it rather than the document.
        case(
            "current-may-be-set-and-field-paths-read-it",
            &docs,
            vec![shown(doc! {"a": "$a", "root": "$$ROOT.a"}), doc! {"$match": {"_id": {"$gt": 1}}}],
            doc! {"CURRENT": {"a": 5}},
        ),
        // Variables of expressions hide them.
        case("let-hides-a-variable", &docs, vec![shown(doc! {"$let": {"vars": {"x": 2}, "in": "$$x"}})], doc! {"x": 1}),
        case(
            "map-hides-a-variable",
            &docs,
            vec![shown(doc! {"$map": {"input": [1, 2], "as": "x", "in": {"$add": ["$$x", "$$y"]}}})],
            doc! {"x": 9, "y": 10},
        ),
        // Values of every kind, and errors of their use as the stages run.
        case(
            "an-array-variable",
            &docs,
            vec![shown(doc! {"size": {"$size": "$$list"}, "has": {"$in": ["$name", "$$list"]}})],
            doc! {"list": ["ann", "cid"]},
        ),
        case(
            "errors-of-use-come-as-documents-are-read",
            &docs,
            vec![shown(doc! {"$add": ["$score", "$$text"]})],
            doc! {"text": "x"},
        ),
        // MongoDB 8.0 runs a leading `$group` in its slot-based engine, whose messages differ.
        case(
            "group-errors-of-use",
            &docs,
            vec![doc! {"$group": {"_id": null, "s": {"$sum": {"$add": ["$score", "$$text"]}}}}],
            doc! {"text": "x"},
        ),
        case(
            "variables-the-slot-engine-cannot-compile-keep-a-group-classic",
            &docs,
            vec![doc! {"$group": {"_id": null, "s": {"$sum": {"$add": ["$score", "$$text"]}}}}],
            doc! {"text": {"$arrayElemAt": [["x"], 0]}},
        ),
    ]
}
