//! Generated cases: random documents and requests, run on the engine and on mongod.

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
    runner(cases, seed)
        .run(&strategy, |input| {
            let case = case(input);
            let server = harness::run_on_server(&target.database, &case);
            let engine = harness::run_on_engine(&case, target.version);
            if harness::same(&engine, &server) {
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
        })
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
