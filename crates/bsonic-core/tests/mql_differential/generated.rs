//! Generated cases: random documents and requests, run on the engine and on mongod.

use std::cell::Cell;

use bson::{Bson, Document, doc};
use proptest::prelude::*;
use proptest::sample::select;
use proptest::test_runner::{Config, RngAlgorithm, TestCaseError, TestRng, TestRunner};

use crate::filters::{date, decimal, regex};
use crate::harness::{self, Case, Target};

fn runner(cases: u32, seed: u64) -> TestRunner {
    let config = Config { cases, failure_persistence: None, max_shrink_iters: 1_000, ..Config::default() };
    let mut bytes = [0_u8; 32];
    bytes[..8].copy_from_slice(&seed.to_le_bytes());
    TestRunner::new_with_rng(config, TestRng::from_seed(RngAlgorithm::ChaCha, &bytes))
}

/// Runs generated cases until one differs, then shrinks it.
fn run<T: std::fmt::Debug>(
    target: &Target,
    cases: u32,
    seed: u64,
    strategy: impl Strategy<Value = T>,
    case: impl Fn(T) -> Case,
) -> Result<(), String> {
    // How the server answered, to see that the cases do not all end in the same error.
    let (errors, unchanged, changed) = (Cell::new(0_u32), Cell::new(0_u32), Cell::new(0_u32));
    let result = runner(cases, seed)
        .run(&strategy, |input| {
            let case = case(input);
            let server = harness::normalize(harness::run_on_server(&target.database, &case), case.unordered);
            let engine = harness::normalize(
                harness::run_on_engine(&case, target.version, target.database.name()),
                case.unordered,
            );
            let counter = match &server {
                harness::Answer::Error { .. } | harness::Answer::WriteError { .. } => &errors,
                harness::Answer::Updated { modified: 0, upserted: None, .. } => &unchanged,
                harness::Answer::Documents(found) if found.is_empty() => &unchanged,
                _ => &changed,
            };
            counter.set(counter.get() + 1);
            if harness::same(&engine, &server, case.unordered) {
                Ok(())
            } else {
                Err(TestCaseError::fail(format!(
                    "\n  documents: {}\n  {}\n  server: {}\n  engine: {}\n",
                    harness::shell(&Bson::Array(case.documents.iter().cloned().map(Bson::Document).collect())),
                    harness::describe_request(&case.request),
                    harness::describe(&server),
                    harness::describe(&engine)
                )))
            }
        })
        .map_err(|error| match error {
            proptest::test_runner::TestError::Fail(reason, _) => reason.to_string(),
            other => other.to_string(),
        });
    if result.is_ok() {
        println!(
            "mql_differential: {}: the server answered {} with an error, {} with nothing found or changed, {} with \
             documents found or changed",
            target.database.name(),
            errors.get(),
            unchanged.get(),
            changed.get()
        );
    }
    result
}

pub fn scalar() -> impl Strategy<Value = Bson> + Clone {
    prop_oneof![
        3 => (-3_i32..4).prop_map(Bson::Int32),
        1 => (-3_i64..4).prop_map(Bson::Int64),
        2 => select(vec![-1.5, 0.0, -0.0, 1.0, 2.0, 2.5, f64::NAN, f64::INFINITY]).prop_map(Bson::Double),
        1 => select(vec!["1", "1.0", "-0", "NaN", "2.50", "-Infinity"]).prop_map(decimal),
        3 => select(vec!["", "a", "b", "ab", "B", "1"]).prop_map(|text| Bson::String(text.to_owned())),
        2 => Just(Bson::Null),
        1 => any::<bool>().prop_map(Bson::Boolean),
        1 => select(vec![Bson::MinKey, Bson::MaxKey]),
        1 => select(vec![0_i64, 1]).prop_map(date),
    ]
}

pub fn value() -> impl Strategy<Value = Bson> + Clone {
    scalar().prop_recursive(3, 16, 4, |inner| {
        prop_oneof![
            prop::collection::vec(inner.clone(), 0..4).prop_map(Bson::Array),
            prop::collection::vec((select(vec!["a", "b", "0", "1"]), inner), 0..3).prop_map(|entries| {
                let mut document = Document::new();
                for (key, value) in entries {
                    document.insert(key, value);
                }
                Bson::Document(document)
            }),
        ]
    })
}

pub fn documents() -> impl Strategy<Value = Vec<Document>> {
    prop::collection::vec((proptest::option::of(value()), proptest::option::of(value())), 1..8).prop_map(|fields| {
        fields
            .into_iter()
            .enumerate()
            .map(|(index, (a, b))| {
                let mut document = doc! {"_id": index as i32};
                if let Some(a) = a {
                    document.insert("a", a);
                }
                if let Some(b) = b {
                    document.insert("b", b);
                }
                document
            })
            .collect()
    })
}

fn path() -> impl Strategy<Value = &'static str> {
    select(vec!["a", "b", "a.b", "a.0", "a.1", "a.b.0", "a.0.b", "b.a", "a.a", "a.b.a"])
}

/// What a filter asks of a path.
fn condition() -> impl Strategy<Value = Bson> {
    prop_oneof![
        3 => value(),
        4 => (select(vec!["$eq", "$ne", "$gt", "$gte", "$lt", "$lte"]), value())
            .prop_map(|(operator, value)| Bson::Document(doc! {operator: value})),
        2 => (select(vec!["$in", "$nin"]), prop::collection::vec(value(), 0..4))
            .prop_map(|(operator, values)| Bson::Document(doc! {operator: values})),
        1 => any::<bool>().prop_map(|exists| Bson::Document(doc! {"$exists": exists})),
        1 => select(vec!["number", "string", "array", "object", "null", "double", "int", "long", "decimal", "bool", "minKey", "date"])
            .prop_map(|alias| Bson::Document(doc! {"$type": alias})),
        1 => (0_i32..3).prop_map(|size| Bson::Document(doc! {"$size": size})),
        1 => prop::collection::vec(value(), 0..3).prop_map(|values| Bson::Document(doc! {"$all": values})),
        1 => value().prop_map(|value| Bson::Document(doc! {"$elemMatch": {"$gte": value}})),
        1 => (select(vec!["a", "b"]), value()).prop_map(|(key, value)| Bson::Document(doc! {"$elemMatch": {key: value}})),
        1 => (select(vec![2, 3]), 0_i32..2).prop_map(|(divisor, remainder)| Bson::Document(doc! {"$mod": [divisor, remainder]})),
        1 => value().prop_map(|value| Bson::Document(doc! {"$not": {"$gt": value}})),
        1 => (select(vec!["^a", "b$", "A", "^$", "^.$"]), select(vec!["", "i"])).prop_map(|(pattern, options)| regex(pattern, options)),
    ]
}

pub fn filter() -> impl Strategy<Value = Document> {
    let leaf = (path(), condition()).prop_map(|(path, condition)| doc! {path: condition});
    leaf.prop_recursive(2, 8, 3, |inner| {
        prop_oneof![
            (select(vec!["$and", "$or", "$nor"]), prop::collection::vec(inner.clone(), 1..3))
                .prop_map(|(operator, filters)| doc! {operator: filters}),
            (inner.clone(), inner).prop_map(|(mut first, second)| {
                for (key, value) in second {
                    if !first.contains_key(&key) {
                        first.insert(key, value);
                    }
                }
                first
            }),
        ]
    })
}

/// Random filters over random documents.
pub fn filters(target: &Target, cases: u32, seed: u64) -> Result<(), String> {
    run(target, cases, seed, (documents(), filter()), |(documents, filter)| {
        harness::find("generated-filter", &documents, filter)
    })
}

/// Paths of generated updates: fields, array elements, padding, `$[]` and `$[x]`.
fn update_path() -> impl Strategy<Value = &'static str> + Clone {
    prop_oneof![
        8 => select(vec!["a", "b", "c", "a.b", "b.a", "c.d"]),
        3 => select(vec!["a.0", "a.1", "a.3", "a.b.0", "a.0.b"]),
        3 => select(vec!["a.$[]", "a.$[].b", "a.$[x]", "a.$[x].b", "b.$[]"]),
        1 => Just("_id"),
    ]
}

/// Operands of `$inc` and `$mul`: every numeric type, their limits, and a string.
fn number() -> impl Strategy<Value = Bson> + Clone {
    prop_oneof![
        3 => (-3_i32..4).prop_map(Bson::Int32),
        1 => select(vec![i32::MAX, i32::MIN]).prop_map(Bson::Int32),
        1 => select(vec![-2_i64, 0, 3, i64::MAX, i64::MIN]).prop_map(Bson::Int64),
        2 => select(vec![-1.5, 0.0, -0.0, 0.5, 2.0, f64::NAN, f64::INFINITY]).prop_map(Bson::Double),
        1 => select(vec!["1", "-0", "0.10", "NaN", "2.50"]).prop_map(decimal),
        1 => Just(Bson::String("1".to_owned())),
    ]
}

/// The fields of one modifier, each with an argument.
fn fields(argument: impl Strategy<Value = Bson> + Clone) -> impl Strategy<Value = Document> {
    let count = prop_oneof![4 => Just(1_usize), 1 => Just(2_usize)];
    count.prop_flat_map(move |count| prop::collection::vec((update_path(), argument.clone()), count)).prop_map(
        |entries| {
            let mut document = Document::new();
            for (path, argument) in entries {
                document.insert(path, argument);
            }
            document
        },
    )
}

fn push_argument() -> impl Strategy<Value = Bson> + Clone {
    let sort = prop_oneof![
        select(vec![1, -1]).prop_map(Bson::Int32),
        (select(vec!["a", "b", "a.b", "0"]), select(vec![1, -1]))
            .prop_map(|(key, order)| Bson::Document(doc! {key: order})),
    ];
    prop_oneof![
        2 => value(),
        3 => (
            prop::collection::vec(value(), 0..4),
            proptest::option::of(-3_i32..4),
            proptest::option::of(sort),
            proptest::option::of(-3_i32..4),
        )
            .prop_map(|(each, slice, sort, position)| {
                let mut clauses = doc! {"$each": each};
                if let Some(slice) = slice {
                    clauses.insert("$slice", slice);
                }
                if let Some(sort) = sort {
                    clauses.insert("$sort", sort);
                }
                if let Some(position) = position {
                    clauses.insert("$position", position);
                }
                Bson::Document(clauses)
            }),
    ]
}

fn pull_argument() -> impl Strategy<Value = Bson> + Clone {
    prop_oneof![
        2 => value(),
        2 => condition(),
        1 => (select(vec!["a", "b"]), condition()).prop_map(|(key, condition)| Bson::Document(doc! {key: condition})),
    ]
}

/// An update document: one to three modifiers, or now and then a replacement.
fn update_document() -> impl Strategy<Value = Document> {
    let modifier = prop_oneof![
        3 => fields(value()).prop_map(|fields| ("$set", fields)),
        1 => fields(value()).prop_map(|fields| ("$setOnInsert", fields)),
        2 => fields(Just(Bson::String(String::new()))).prop_map(|fields| ("$unset", fields)),
        2 => fields(number()).prop_map(|fields| ("$inc", fields)),
        1 => fields(number()).prop_map(|fields| ("$mul", fields)),
        1 => fields(value()).prop_map(|fields| ("$min", fields)),
        1 => fields(value()).prop_map(|fields| ("$max", fields)),
        1 => fields(Just(Bson::Boolean(true))).prop_map(|fields| ("$currentDate", fields)),
        2 => fields(push_argument()).prop_map(|fields| ("$push", fields)),
        1 => fields(
            prop_oneof![2 => value(), 1 => prop::collection::vec(value(), 0..4).prop_map(|each| Bson::Document(doc! {"$each": each}))]
        )
        .prop_map(|fields| ("$addToSet", fields)),
        2 => fields(pull_argument()).prop_map(|fields| ("$pull", fields)),
        1 => fields(prop::collection::vec(value(), 0..3).prop_map(Bson::Array)).prop_map(|fields| ("$pullAll", fields)),
        1 => fields(select(vec![1, -1]).prop_map(Bson::Int32)).prop_map(|fields| ("$pop", fields)),
        1 => fields(select(vec!["a", "b", "c", "a.b", "b.a", "c.d"]).prop_map(|to| Bson::String(to.to_owned())))
            .prop_map(|fields| ("$rename", fields)),
    ];
    prop_oneof![
        5 => prop_oneof![3 => Just(1_usize), 1 => Just(2_usize)]
            .prop_flat_map(move |count| prop::collection::vec(modifier.clone(), count))
            .prop_map(|modifiers| {
            let mut update = Document::new();
            for (name, fields) in modifiers {
                update.insert(name, fields);
            }
            update
        }),
        1 => prop::collection::vec((select(vec!["a", "b", "c", "_id"]), value()), 0..3).prop_map(|entries| {
            let mut replacement = Document::new();
            for (key, value) in entries {
                replacement.insert(key, value);
            }
            replacement
        }),
    ]
}

/// Random updates (most of them multi-updates, some upserts) over random documents.
pub fn updates(target: &Target, cases: u32, seed: u64) -> Result<(), String> {
    let filter = prop_oneof![3 => Just(Document::new()), 1 => filter()];
    let identifier = prop_oneof![
        condition().prop_map(|condition| doc! {"x": condition}),
        condition().prop_map(|condition| doc! {"x.b": condition}),
    ];
    let strategy = (documents(), filter, update_document(), identifier, any::<bool>(), 0_u8..4);
    run(target, cases, seed, strategy, |(documents, filter, update, identifier, multi, upsert)| {
        let uses_identifier = update.iter().any(|(name, fields)| {
            name.starts_with('$')
                && fields.as_document().is_some_and(|fields| fields.keys().any(|path| path.contains("$[x]")))
        });
        let replacement = update.keys().next().is_none_or(|name| !name.starts_with('$'));
        let mut case = harness::update("generated-update", &documents, filter, update);
        if uses_identifier {
            case = case.array_filters(vec![identifier]);
        }
        if multi && !replacement {
            case = case.multi();
        }
        if upsert == 0 {
            case = case.upsert().unordered();
        }
        case
    })
}
