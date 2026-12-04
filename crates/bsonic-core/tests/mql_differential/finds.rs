//! Finds with sorts, skips, limits and projections.

use bson::{Bson, Document, JavaScriptCodeWithScope, doc};

use crate::filters::{date, decimal, regex};
use crate::harness::{Case, find};

/// Values of every kind, to sort by type.
fn mixed() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": "b"},
        doc! {"_id": 2, "a": 2},
        doc! {"_id": 3, "a": Bson::Null},
        doc! {"_id": 4},
        doc! {"_id": 5, "a": []},
        doc! {"_id": 6, "a": [3, 1]},
        doc! {"_id": 7, "a": {"b": 1}},
        doc! {"_id": 8, "a": true},
        doc! {"_id": 9, "a": date(5)},
        doc! {"_id": 10, "a": 1.5},
        doc! {"_id": 11, "a": decimal("-1")},
        doc! {"_id": 12, "a": Bson::MinKey},
        doc! {"_id": 13, "a": Bson::MaxKey},
        doc! {"_id": 14, "a": regex("a", "")},
        doc! {"_id": 15, "a": [[0], 5]},
        doc! {"_id": 16, "a": Bson::Undefined},
        doc! {"_id": 17, "a": f64::NAN},
        doc! {"_id": 18, "a": "A"},
    ]
}

/// Documents with few distinct keys, to see where equal keys land.
fn ties(count: i32) -> Vec<Document> {
    (0..count).map(|index| doc! {"_id": index, "k": (index * 7) % 3, "j": index % 2}).collect()
}

fn nested() -> Vec<Document> {
    vec![
        doc! {"_id": 1, "a": [{"b": 3}, {"b": 1}], "c": 1},
        doc! {"_id": 2, "a": [{"b": 2}], "c": [2, 0]},
        doc! {"_id": 3, "a": {"b": [5, -1]}, "c": 3},
        doc! {"_id": 4, "a": [{"c": 1}, 4], "c": Bson::Null},
        doc! {"_id": 5, "a": [[{"b": 0}]], "c": [[1, 2]]},
        doc! {"_id": 6, "a": [], "c": []},
        doc! {"_id": 7, "a": [{"b": [6, 7]}, {"b": 0.5}]},
        doc! {"_id": 8, "a": {"0": {"b": 9}}},
    ]
}

fn sorted(rule: &str, documents: &[Document], filter: Document, sort: Document) -> Case {
    find(format!("find/sort/{rule}"), documents, filter).sort(sort)
}

pub fn cases() -> Vec<Case> {
    let mut cases = vec![
        sorted("ascending-by-type-then-value", &mixed(), doc! {}, doc! {"a": 1}),
        sorted("descending-by-type-then-value", &mixed(), doc! {}, doc! {"a": -1}),
        sorted("two-fields", &ties(12), doc! {}, doc! {"k": 1, "j": -1}),
        sorted("integral-double-direction", &mixed(), doc! {}, doc! {"a": 1.0}),
        sorted("fraction-truncates-to-ascending", &mixed(), doc! {}, doc! {"a": 1.5}),
        sorted("fraction-truncates-to-descending", &mixed(), doc! {}, doc! {"a": -1.9}),
        sorted("decimal-direction", &mixed(), doc! {}, doc! {"a": decimal("-1.0")}),
        sorted("long-direction", &mixed(), doc! {}, doc! {"a": 1_i64}),
        sorted("direction-two", &mixed(), doc! {}, doc! {"a": 2}),
        sorted("direction-zero", &mixed(), doc! {}, doc! {"a": 0}),
        sorted("direction-nan", &mixed(), doc! {}, doc! {"a": f64::NAN}),
        sorted("direction-string", &mixed(), doc! {}, doc! {"a": "1"}),
        sorted("direction-boolean", &mixed(), doc! {}, doc! {"a": true}),
        sorted("direction-null", &mixed(), doc! {}, doc! {"a": Bson::Null}),
        sorted("document-other-than-meta", &mixed(), doc! {}, doc! {"a": {"x": 1}}),
        sorted("meta-with-another-key", &mixed(), doc! {}, doc! {"a": {"x": 1, "$meta": "textScore"}}),
        sorted("dollar-field", &mixed(), doc! {}, doc! {"$a": 1}),
        sorted("dbref-field-is-a-path", &mixed(), doc! {}, doc! {"a.$id": 1}),
        sorted("empty-field", &mixed(), doc! {}, doc! {"": 1}),
        sorted("empty-part", &mixed(), doc! {}, doc! {"a..b": 1}),
        sorted("trailing-dot", &mixed(), doc! {}, doc! {"a.": 1}),
        sorted("natural-order", &ties(5), doc! {}, doc! {"$natural": 1}),
        sorted("natural-reverse", &ties(5), doc! {}, doc! {"$natural": -1}),
        sorted("natural-with-a-field", &ties(5), doc! {}, doc! {"$natural": 1, "k": 1}),
        sorted("natural-two", &ties(5), doc! {}, doc! {"$natural": 2}),
        sorted("empty-sort-keeps-the-collection-order", &ties(5), doc! {}, doc! {}),
        sorted("path-through-array-of-documents", &nested(), doc! {}, doc! {"a.b": 1}),
        sorted("path-through-array-of-documents-descending", &nested(), doc! {}, doc! {"a.b": -1}),
        sorted("array-holding-arrays", &nested(), doc! {}, doc! {"c": 1}),
        sorted("array-holding-arrays-descending", &nested(), doc! {}, doc! {"c": -1}),
        sorted("position-in-array", &nested(), doc! {}, doc! {"a.0": 1}),
        sorted("field-of-position-in-array", &nested(), doc! {}, doc! {"a.0.b": 1}),
        sorted("field-of-position-in-array-descending", &nested(), doc! {}, doc! {"a.1.b": -1}),
        sorted("same-array-twice", &nested(), doc! {"_id": {"$lt": 4}}, doc! {"a.b": 1, "a.c": -1}),
        sorted("parallel-arrays", &nested(), doc! {}, doc! {"a": 1, "c": 1}),
        sorted("parallel-arrays-in-one-document", &nested(), doc! {"_id": 2}, doc! {"a": 1, "c": 1}),
        sorted("parallel-arrays-not-in-the-matches", &nested(), doc! {"_id": {"$in": [3, 8]}}, doc! {"a.b": 1, "c": 1}),
        sorted(
            "numeric-field-in-array-element-is-ambiguous",
            &[doc! {"_id": 1, "x": [{"0": 1}]}, doc! {"_id": 2, "x": [5]}],
            doc! {"x": {"$exists": true}},
            doc! {"x.0": 1},
        ),
        sorted(
            "numeric-field-of-a-document-is-a-field",
            &[doc! {"_id": 1, "x": {"0": 2}}, doc! {"_id": 2, "x": {"0": 1}}],
            doc! {"x": {"$exists": true}},
            doc! {"x.0": 1},
        ),
        sorted("ties-of-few-documents-keep-their-order", &ties(10), doc! {}, doc! {"k": 1}),
        sorted("ties-of-many-documents-move", &ties(40), doc! {}, doc! {"k": 1}),
        sorted("ties-of-many-documents-move-descending", &ties(40), doc! {}, doc! {"k": -1}),
        sorted("ties-of-very-many-documents", &ties(300), doc! {}, doc! {"k": 1, "j": 1}),
        sorted("ties-after-a-filter", &ties(60), doc! {"j": 0}, doc! {"k": -1}),
        sorted(
            "ties-of-missing-and-null",
            &[doc! {"_id": 1}, doc! {"_id": 2, "a": Bson::Null}, doc! {"_id": 3}],
            doc! {},
            doc! {"a": 1},
        ),
    ];
    for (limit, skip) in [(1, 0), (2, 0), (5, 0), (5, 3), (17, 0), (17, 10), (40, 0), (100, 0), (1, 7)] {
        cases.push(
            find(format!("find/limit/{limit}-after-skipping-{skip}-of-ties"), &ties(40), doc! {})
                .sort(doc! {"k": 1})
                .skip(skip)
                .limit(limit),
        );
    }
    cases.extend([
        find("find/limit/without-a-sort", &ties(10), doc! {}).limit(3),
        find("find/limit/zero-is-no-limit", &ties(10), doc! {}).limit(0),
        find("find/skip/without-a-sort", &ties(10), doc! {}).skip(4),
        find("find/skip/past-the-end", &ties(10), doc! {}).skip(40),
        find("find/skip/with-a-sort-and-no-limit", &ties(40), doc! {}).sort(doc! {"k": -1}).skip(5),
        find("find/limit/one-of-equal-keys-is-the-first", &ties(40), doc! {}).sort(doc! {"j": 1}).limit(1),
        find("find/limit/parallel-arrays-still-fail", &nested(), doc! {}).sort(doc! {"a": 1, "c": 1}).limit(1),
        sorted(
            "two-empty-arrays-are-parallel",
            &[doc! {"_id": 1, "a": 1, "c": 2}, doc! {"_id": 2, "a": [], "c": []}],
            doc! {},
            doc! {"a": 1, "c": 1},
        ),
        sorted(
            "an-empty-array-and-another-are-parallel",
            &[doc! {"_id": 1, "a": [], "c": [1]}],
            doc! {"_id": {"$gte": 1}},
            doc! {"a": 1, "c": 1},
        ),
    ]);
    cases.push(sorted("meta-text-score", &mixed(), doc! {}, doc! {"a": {"$meta": "textScore"}}).refused());
    cases.extend(natural());
    cases.extend(id_lookups());
    cases.extend(id_index_order());
    cases.extend(parse_order());
    cases.extend(nesting());
    cases.extend(stops_at_the_limit());
    cases
}

/// Without a sort, the server stops reading documents once it has those it returns (the
/// documents it skips count): the filter never runs on the others, so an `$expr` that would fail
/// on one fails nothing. A sort reads every document first.
fn stops_at_the_limit() -> Vec<Case> {
    // `$size` of a string fails as it runs (17124); the documents in the order of `_id` differ
    // from the order of the collection.
    let documents = vec![
        doc! {"_id": 3, "a": [3]},
        doc! {"_id": 1, "a": [1]},
        doc! {"_id": 4, "a": "x"},
        doc! {"_id": 2, "a": [2]},
    ];
    let sized = doc! {"$gt": [{"$size": "$a"}, 0]};
    let scan = |rule: &str| find(format!("find/limit/{rule}"), &documents, doc! {"$expr": sized.clone()});
    let id_scan =
        |rule: &str| find(format!("find/limit/{rule}"), &documents, doc! {"_id": {"$gte": 0}, "$expr": sized.clone()});
    vec![
        scan("the-scan-stops-before-a-document-that-fails").limit(2),
        scan("the-scan-reaches-a-document-that-fails").limit(3),
        scan("skipped-documents-count-towards-the-limit").skip(1).limit(2),
        scan("without-a-limit-the-scan-reads-every-document"),
        scan("the-reverse-scan-stops-at-the-limit").sort(doc! {"$natural": -1}).limit(1),
        scan("a-sort-reads-every-document").sort(doc! {"b": 1}).limit(1),
        id_scan("the-scan-of-the-id-index-stops-at-the-limit").limit(3),
        id_scan("the-scan-of-the-id-index-reaches-a-document-that-fails").limit(4),
    ]
}

/// `{a: {a: ... 1}}` with `levels` documents.
pub fn nested_value(levels: usize) -> Bson {
    (0..levels).fold(Bson::Int32(1), |value, _| Bson::Document(doc! {"a": value}))
}

/// `[[... [1] ...]]` with `levels` arrays.
fn nested_arrays(levels: usize) -> Bson {
    (0..levels).fold(Bson::Int32(1), |value, _| Bson::Array(vec![value]))
}

/// The server refuses a find that nests objects or arrays more than 200 levels below the
/// command, before it reads any of it, and names the first that stands too deep.
fn nesting() -> Vec<Case> {
    let documents = ties(3);
    let case = |rule: &str, filter: Document| find(format!("find/nesting/{rule}"), &documents, filter);
    let and = |levels: usize| (0..levels).fold(doc! {"k": 1}, |filter, _| doc! {"$and": [filter]});
    let scope = |levels: usize| {
        let Bson::Document(scope) = nested_value(levels) else { unreachable!("a document") };
        Bson::JavaScriptCodeWithScope(JavaScriptCodeWithScope { code: "f".to_owned(), scope })
    };
    vec![
        case("filter-200-levels-below-the-command", doc! {"x": nested_value(199)}),
        case("filter-201-levels-below-the-command-is-refused", doc! {"x": nested_value(200)}),
        case("arrays-are-levels", doc! {"x": nested_arrays(200)}),
        case("and-99-deep", and(99)),
        case("and-100-deep-is-refused", and(100)),
        case("code-with-scope-is-a-level-and-its-scope-another", doc! {"x": scope(198)}),
        case("code-with-scope-nested-too-deep-is-refused", doc! {"x": scope(199)}),
        case("sort-nested-too-deep-is-refused", doc! {}).sort(doc! {"a": nested_value(200)}),
        case("projection-nested-too-deep-is-refused", doc! {}).projection(doc! {"x": nested_value(200)}),
        case("refused-before-the-filter-is-parsed", doc! {"$bad": 1}).projection(doc! {"x": nested_value(200)}),
        case("refused-before-natural-is-checked", doc! {"x": nested_value(200)}).sort(doc! {"$natural": 2}),
    ]
}

/// `{$natural: 1}` and `{$natural: -1}` are the collection's order and its reverse; nothing else
/// with `$natural` is a sort.
fn natural() -> Vec<Case> {
    let natural = |rule: &str, direction: Bson| sorted(rule, &ties(6), doc! {}, doc! {"$natural": direction});
    vec![
        natural("natural-double-one", Bson::Double(1.0)),
        natural("natural-long-minus-one", Bson::Int64(-1)),
        natural("natural-decimal-minus-one", decimal("-1.0")),
        natural("natural-fraction-is-refused", Bson::Double(1.5)),
        natural("natural-nan-is-refused", Bson::Double(f64::NAN)),
        natural("natural-string-is-refused", Bson::String("1".to_owned())),
        natural("natural-zero-is-refused", Bson::Int32(0)),
        sorted("natural-after-a-field", &ties(5), doc! {}, doc! {"k": 1, "$natural": 1}),
        sorted("natural-reverse-after-a-filter", &ties(9), doc! {"j": 1}, doc! {"$natural": -1}),
        find("find/sort/natural-reverse-with-skip-and-limit", &ties(9), doc! {})
            .sort(doc! {"$natural": -1})
            .skip(2)
            .limit(3),
        sorted("natural-with-an-id-filter", &nested(), doc! {"_id": 2}, doc! {"$natural": -1}),
    ]
}

/// A filter with a predicate on `_id` that makes index bounds reads the documents through the
/// index of `_id`, the collection's only index here, so that they come in the order of `_id`;
/// other filters scan the collection, in the order documents were inserted.
fn id_index_order() -> Vec<Case> {
    let documents = vec![
        doc! {"_id": 3, "a": 1, "k": 0},
        doc! {"_id": "b", "a": 2, "k": 0},
        doc! {"_id": 1, "a": 1, "k": 0},
        doc! {"_id": 2.5, "a": 2, "k": 0},
        doc! {"_id": "a", "a": 1, "k": 0},
        doc! {"_id": {"x": 1}, "a": 2, "k": 0},
    ];
    let order = |rule: &str, filter: Document| find(format!("find/id-index/{rule}"), &documents, filter);
    vec![
        order("range", doc! {"_id": {"$gte": 1}}),
        order("in", doc! {"_id": {"$in": ["b", 3, "a", 1]}}),
        order("not-equal", doc! {"_id": {"$ne": 2.5}}),
        order("not-in", doc! {"_id": {"$nin": [2.5]}}),
        order("not-in-with-a-regex-scans", doc! {"_id": {"$nin": [regex("^b", "")]}}),
        order("regex", doc! {"_id": regex("^[ab]", "")}),
        order("type", doc! {"_id": {"$type": "number"}}),
        order("not-of-a-range", doc! {"_id": {"$not": {"$gt": 2}}}),
        order("exists", doc! {"_id": {"$exists": true}}),
        order("in-a-top-level-and", doc! {"$and": [{"a": 1}, {"_id": {"$lt": 10}}]}),
        order("with-another-field", doc! {"a": 2, "_id": {"$gt": 0}}),
        order("another-field-scans", doc! {"a": 1}),
        order("or-scans", doc! {"$or": [{"_id": {"$gt": 0}}, {"a": 2}]}),
        order("everything-scans", doc! {}),
        order("ties-of-a-sort-follow-the-index", doc! {"_id": {"$gte": 1}}).sort(doc! {"k": 1}),
        order("natural-order-scans", doc! {"_id": {"$gte": 1}}).sort(doc! {"$natural": 1}),
        order("a-skip-and-limit-count-in-the-index", doc! {"_id": {"$gte": 0}}).skip(1).limit(2),
    ]
}

/// A find on `_id` equality alone reads the document by `_id` and sorts nothing: a sort that
/// would fail on the document does not run.
fn id_lookups() -> Vec<Case> {
    let parallel = vec![
        doc! {"_id": 2, "a": [1, 2], "c": [3, 4]},
        doc! {"_id": {"x": 1}, "a": [1, 2], "c": [3, 4]},
        doc! {"_id": Bson::Null, "a": [1, 2], "c": [3, 4]},
        doc! {"_id": "s", "a": [1, 2], "c": [3, 4]},
        doc! {"_id": Bson::MinKey, "a": [1, 2], "c": [3, 4]},
    ];
    let lookup = |rule: &str, filter: Document| {
        find(format!("find/id-lookup/{rule}"), &parallel, filter).sort(doc! {"a": 1, "c": 1})
    };
    vec![
        lookup("number-sorts-nothing", doc! {"_id": 2}),
        lookup("double-sorts-nothing", doc! {"_id": 2.0}),
        lookup("string-sorts-nothing", doc! {"_id": "s"}),
        lookup("document-sorts-nothing", doc! {"_id": {"x": 1}}),
        lookup("min-key-sorts-nothing", doc! {"_id": Bson::MinKey}),
        lookup("no-match-sorts-nothing", doc! {"_id": 7}),
        lookup("with-a-limit-sorts-nothing", doc! {"_id": 2}).limit(1),
        lookup("null-sorts", doc! {"_id": Bson::Null}),
        lookup("eq-operator-sorts", doc! {"_id": {"$eq": 2}}),
        lookup("in-operator-sorts", doc! {"_id": {"$in": [2]}}),
        lookup("another-field-sorts", doc! {"_id": 2, "a": 1}),
        lookup("a-skip-of-zero-sorts-nothing", doc! {"_id": 2}).skip(0),
        lookup("a-skip-of-one-sorts", doc! {"_id": 2}).skip(1),
        lookup("regex-sorts", doc! {"_id": regex("s", "")}),
    ]
}

/// The server parses `$natural` in the sort first, then the filter, the projection and the sort.
fn parse_order() -> Vec<Case> {
    let both = |rule: &str, filter: Document, sort: Document| {
        find(format!("find/parse-order/{rule}"), &ties(3), filter).sort(sort)
    };
    vec![
        both("filter-before-sort", doc! {"$bad": 1}, doc! {"a": "x"}),
        both("natural-before-filter", doc! {"$bad": 1}, doc! {"$natural": 2}),
        both("sort-direction-before-field-name", doc! {}, doc! {"$a": "x"}),
        both("first-bad-sort-field", doc! {}, doc! {"$a": 1, "b": 0}),
    ]
}
