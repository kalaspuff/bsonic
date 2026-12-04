//! Benchmarks of the in-memory query engine: filters, sorts, projections and aggregation
//! pipelines over 100,000 documents, and updates of one document.
//!
//! ```bash
//! cargo bench -p bsonic-core --bench mql
//! cargo bench -p bsonic-core --bench mql -- filter/   # only the filters
//! ```

use std::collections::HashMap;
use std::hint::black_box;

use bson::{Bson, DateTime, Document, RawDocumentBuf, doc};
use bsonic_core::mql::depth;
use bsonic_core::mql::expression::Context;
use bsonic_core::mql::filter::Filter;
use bsonic_core::mql::find::{Find, FindSpec};
use bsonic_core::mql::pipeline::Pipeline;
use bsonic_core::mql::projection::{Policy, Projection};
use bsonic_core::mql::update::{Clock, Update};
use bsonic_core::mql::value::{Arr, Doc};
use bsonic_core::mql::{Options, Version};
use criterion::{BenchmarkId, Criterion, Throughput, criterion_group, criterion_main};

const DOCUMENTS: usize = 100_000;

/// A user with an address, tags and a few orders: the shape of documents bsonic stores.
fn user(index: usize) -> Document {
    let cities = ["Stockholm", "Göteborg", "Malmö", "Uppsala", "Lund"];
    let tags = ["admin", "beta", "staff", "trial", "vip", "legacy"];
    let orders: Vec<Bson> = (0..index % 4)
        .map(|order| {
            Bson::Document(doc! {
                "sku": format!("sku-{}", (index + order) % 50),
                "quantity": i32::try_from((index + order) % 7).expect("a small number") + 1,
                "price": ((index * 31 + order * 17) % 10_000) as f64 / 100.0,
            })
        })
        .collect();
    doc! {
        "_id": i64::try_from(index).expect("a small number"),
        "name": format!("user {index}"),
        "email": format!("user{index}@example.com"),
        "age": i32::try_from(index % 90).expect("a small number"),
        "active": !index.is_multiple_of(3),
        "created": DateTime::from_millis(1_700_000_000_000 + i64::try_from(index).expect("a small number") * 60_000),
        "address": {"city": cities[index % cities.len()], "zip": format!("{:05}", index % 99_999)},
        "tags": [tags[index % tags.len()], tags[(index / 7) % tags.len()]],
        "orders": orders,
    }
}

fn documents() -> Vec<Document> {
    (0..DOCUMENTS).map(user).collect()
}

fn raw(documents: &[Document]) -> Vec<RawDocumentBuf> {
    documents.iter().map(|document| RawDocumentBuf::try_from(document).expect("a valid document")).collect()
}

fn filters() -> Vec<(&'static str, Document)> {
    vec![
        ("equality", doc! {"email": "user4242@example.com"}),
        ("range", doc! {"age": {"$gte": 30, "$lt": 40}}),
        ("in", doc! {"address.city": {"$in": ["Malmö", "Lund"]}}),
        ("array-element", doc! {"tags": "vip"}),
        ("path-through-array", doc! {"orders.sku": "sku-7"}),
        ("elem-match", doc! {"orders": {"$elemMatch": {"quantity": {"$gte": 5}, "price": {"$lt": 20.0}}}}),
        ("regex", doc! {"name": {"$regex": "^user 42"}}),
        (
            "and-or",
            doc! {"active": true, "$or": [{"age": {"$lt": 18}}, {"address.city": "Uppsala", "tags": {"$all": ["staff", "beta"]}}]},
        ),
        ("no-match-by-type", doc! {"age": "thirty"}),
    ]
}

fn bench_filters(c: &mut Criterion) {
    let documents = documents();
    let raw = raw(&documents);
    let options = Options::new(Version::V8_0);
    let mut group = c.benchmark_group("filter");
    group.throughput(Throughput::Elements(DOCUMENTS as u64));
    for (name, filter) in filters() {
        let parsed = Filter::parse(&filter, &options).expect("a valid filter");
        group.bench_function(BenchmarkId::new("documents", name), |b| {
            b.iter(|| documents.iter().filter(|document| parsed.matches(*document).unwrap_or(false)).count());
        });
        group.bench_function(BenchmarkId::new("raw", name), |b| {
            b.iter(|| raw.iter().filter(|document| parsed.matches(document.as_ref()).unwrap_or(false)).count());
        });
    }
    group.finish();

    let mut group = c.benchmark_group("filter-parse");
    for (name, filter) in filters() {
        group.bench_function(name, |b| b.iter(|| Filter::parse(black_box(&filter), &options).expect("a valid filter")));
    }
    group.finish();

    // The check of how deep a filter nests, which parsing makes first.
    let mut group = c.benchmark_group("depth-check");
    for (name, filter) in filters() {
        let raw = RawDocumentBuf::try_from(&filter).expect("a valid document");
        group.bench_function(BenchmarkId::new("document", name), |b| {
            b.iter(|| depth::check(black_box(&filter).into(), "filter").expect("not too deep"));
        });
        group.bench_function(BenchmarkId::new("raw", name), |b| {
            b.iter(|| depth::check(black_box(raw.as_ref()).into(), "filter").expect("not too deep"));
        });
    }
    group.finish();
}

fn bench_finds(c: &mut Criterion) {
    let documents = documents();
    let raw = raw(&documents);
    let docs: Vec<Doc<'_>> = raw.iter().map(|document| Doc::Raw(document.as_ref())).collect();
    let options = Options::new(Version::V8_0);
    let finds: Vec<(&str, Document, Document, Option<u64>)> = vec![
        ("sort-all-by-a-field", doc! {}, doc! {"age": 1}, None),
        ("sort-all-by-two-fields", doc! {}, doc! {"address.city": 1, "created": -1}, None),
        ("sort-by-an-array-field", doc! {}, doc! {"orders.price": -1}, None),
        ("top-10", doc! {}, doc! {"age": -1, "_id": 1}, Some(10)),
        ("top-1000", doc! {}, doc! {"created": -1}, Some(1000)),
        ("filter-then-sort", doc! {"active": true, "age": {"$gte": 60}}, doc! {"name": 1}, None),
    ];
    let mut group = c.benchmark_group("find");
    group.throughput(Throughput::Elements(DOCUMENTS as u64));
    group.sample_size(20);
    for (name, filter, sort, limit) in finds {
        let find = Find::parse(
            FindSpec { filter: Some((&filter).into()), sort: Some((&sort).into()), limit, ..FindSpec::default() },
            &options,
        )
        .expect("a valid find");
        group.bench_function(name, |b| b.iter(|| find.select(&docs, "db.users").expect("a valid sort").len()));
    }
    group.finish();
}

fn bench_projections(c: &mut Criterion) {
    let documents = documents();
    let raw = raw(&documents);
    let options = Options::new(Version::V8_0);
    let context = Context::default();
    let projections: Vec<(&str, Document)> = vec![
        ("include-two-fields", doc! {"name": 1, "email": 1}),
        ("include-a-nested-field", doc! {"address.city": 1}),
        ("exclude-a-field", doc! {"orders": 0}),
        ("slice", doc! {"tags": {"$slice": 1}}),
        ("elem-match", doc! {"orders": {"$elemMatch": {"quantity": {"$gte": 5}}}}),
        ("concat", doc! {"label": {"$concat": ["$name", " <", "$email", ">"]}}),
        ("sum-of-an-array", doc! {"total": {"$sum": "$orders.price"}}),
        (
            "map-of-a-filter",
            doc! {"skus": {"$map": {
                "input": {"$filter": {"input": "$orders", "cond": {"$gte": ["$$this.quantity", 3]}}},
                "in": "$$this.sku",
            }}},
        ),
        (
            "cond-and-arithmetic",
            doc! {"name": 1, "band": {"$cond": [{"$gte": ["$age", 65]}, "senior", {"$multiply": [{"$floor": {"$divide": ["$age", 10]}}, 10]}]}},
        ),
    ];
    let mut group = c.benchmark_group("projection");
    group.throughput(Throughput::Elements(DOCUMENTS as u64));
    group.sample_size(20);
    for (name, spec) in projections {
        let mut projection = Projection::parse((&spec).into(), Policy::Find, &options).expect("a valid projection");
        projection.optimize().expect("a projection that optimizes");
        group.bench_function(name, |b| {
            b.iter(|| {
                raw.iter()
                    .map(|document| {
                        projection
                            .apply_find(Doc::Raw(document.as_ref()), &context)
                            .expect("a projection that applies")
                            .len()
                    })
                    .sum::<usize>()
            });
        });
    }
    group.finish();
}

/// A clock that always says the same, so that updates do the same work each time.
struct FixedClock;

impl Clock for FixedClock {
    fn now(&mut self) -> DateTime {
        DateTime::from_millis(1_800_000_000_000)
    }

    fn tick(&mut self) -> bson::Timestamp {
        bson::Timestamp { time: 1_800_000_000, increment: 1 }
    }
}

fn bench_updates(c: &mut Criterion) {
    let options = Options::new(Version::V8_0);
    let document = user(4243);
    let updates: Vec<(&str, Bson, Vec<Document>)> = vec![
        ("set-a-field", Bson::Document(doc! {"$set": {"name": "Ada"}}), vec![]),
        ("set-a-nested-field", Bson::Document(doc! {"$set": {"address.city": "Kiruna"}}), vec![]),
        ("set-unchanged", Bson::Document(doc! {"$set": {"age": 13}}), vec![]),
        ("inc-and-current-date", Bson::Document(doc! {"$inc": {"age": 1}, "$currentDate": {"updated": true}}), vec![]),
        (
            "push-each-sort-slice",
            Bson::Document(doc! {"$push": {"tags": {"$each": ["new", "next"], "$sort": 1, "$slice": -5}}}),
            vec![],
        ),
        ("add-to-set", Bson::Document(doc! {"$addToSet": {"tags": {"$each": ["vip", "gold"]}}}), vec![]),
        ("pull-matching", Bson::Document(doc! {"$pull": {"orders": {"quantity": {"$gte": 4}}}}), vec![]),
        ("all-elements", Bson::Document(doc! {"$mul": {"orders.$[].price": 1.25}}), vec![]),
        (
            "filtered-elements",
            Bson::Document(doc! {"$set": {"orders.$[cheap].price": 0.0}}),
            vec![doc! {"cheap.price": {"$lt": 50.0}}],
        ),
        ("rename", Bson::Document(doc! {"$rename": {"email": "contact.email"}}), vec![]),
        ("replace", Bson::Document(doc! {"name": "Ada", "email": "ada@example.com", "age": 36}), vec![]),
    ];
    let mut group = c.benchmark_group("update");
    for (name, update, array_filters) in &updates {
        let filters: Vec<Doc<'_>> = array_filters.iter().map(Into::into).collect();
        let parsed = Update::parse(update.into(), &filters, false, &options).expect("a valid update");
        group.bench_function(BenchmarkId::new("apply", name), |b| {
            b.iter(|| parsed.apply(black_box(&document), &mut FixedClock).expect("a valid update"));
        });
        group.bench_function(BenchmarkId::new("parse-and-apply", name), |b| {
            b.iter(|| {
                let parsed =
                    Update::parse(black_box(update).into(), &filters, false, &options).expect("a valid update");
                parsed.apply(&document, &mut FixedClock).expect("a valid update")
            });
        });
    }
    group.finish();

    let documents = documents();
    let filter = Filter::parse(&doc! {"active": true}, &options).expect("a valid filter");
    let update = Update::parse((&Bson::Document(doc! {"$inc": {"age": 1}})).into(), &[], true, &options)
        .expect("a valid update");
    let mut group = c.benchmark_group("update-many");
    group.throughput(Throughput::Elements(DOCUMENTS as u64));
    group.sample_size(20);
    group.bench_function("inc-where-active", |b| {
        b.iter(|| {
            documents
                .iter()
                .filter(|document| filter.matches(*document).unwrap_or(false))
                .filter_map(|document| update.apply(document, &mut FixedClock).expect("a valid update"))
                .count()
        });
    });
    group.finish();
}

fn pipelines() -> Vec<(&'static str, Vec<Bson>)> {
    let stages = |stages: Vec<Document>| stages.into_iter().map(Bson::Document).collect();
    vec![
        (
            "match-and-project",
            stages(vec![doc! {"$match": {"active": true}}, doc! {"$project": {"name": 1, "email": 1}}]),
        ),
        ("sort-and-limit", stages(vec![doc! {"$sort": {"created": -1}}, doc! {"$limit": 10}])),
        ("count", stages(vec![doc! {"$match": {"age": {"$gte": 30}}}, doc! {"$count": "n"}])),
        ("group-and-count", stages(vec![doc! {"$group": {"_id": "$address.city", "n": {"$sum": 1}}}])),
        (
            "group-accumulators",
            stages(vec![doc! {"$group": {
                "_id": "$address.city",
                "age": {"$avg": "$age"},
                "oldest": {"$max": "$age"},
                "first": {"$first": "$name"},
                "emails": {"$push": "$email"},
            }}]),
        ),
        (
            "unwind-group-sort",
            stages(vec![
                doc! {"$unwind": "$orders"},
                doc! {"$group": {
                    "_id": "$orders.sku",
                    "quantity": {"$sum": "$orders.quantity"},
                    "revenue": {"$sum": {"$multiply": ["$orders.price", "$orders.quantity"]}},
                }},
                doc! {"$sort": {"revenue": -1}},
                doc! {"$limit": 10},
            ]),
        ),
        (
            "set-and-unset",
            stages(vec![
                doc! {"$set": {"label": {"$concat": ["$name", " <", "$email", ">"]}}},
                doc! {"$unset": ["orders", "tags"]},
            ]),
        ),
        ("replace-root", stages(vec![doc! {"$replaceRoot": {"newRoot": "$address"}}])),
        (
            "lookup-of-1000",
            stages(vec![
                doc! {"$limit": 1000},
                doc! {"$lookup": {"from": "skus", "localField": "orders.sku", "foreignField": "_id", "as": "products"}},
            ]),
        ),
    ]
}

/// The products the orders of `user` name, for `$lookup`.
fn skus() -> Vec<Document> {
    (0..50).map(|sku| doc! {"_id": format!("sku-{sku}"), "title": format!("product {sku}"), "stock": sku * 3}).collect()
}

fn bench_pipelines(c: &mut Criterion) {
    let documents = documents();
    let raw = raw(&documents);
    let docs: Vec<Doc<'_>> = raw.iter().map(|document| Doc::Raw(document.as_ref())).collect();
    let catalog: HashMap<String, Vec<Document>> = HashMap::from([("skus".to_owned(), skus())]);
    let context = Context::default();
    // MongoDB 7.0 runs every stage in its classic engine, 8.0 the `$group` and `$lookup` stages
    // at the front in its slot-based one: the engine answers as each does.
    let versions = [("7.0", Version::V7_0), ("8.0", Version::V8_0)];
    let mut group = c.benchmark_group("aggregate");
    group.throughput(Throughput::Elements(DOCUMENTS as u64));
    group.sample_size(20);
    for (name, stages) in pipelines() {
        for (label, version) in versions {
            let pipeline =
                Pipeline::parse(Arr::Owned(&stages), "db", &Options::new(version)).expect("a valid pipeline");
            group.bench_function(BenchmarkId::new(name, label), |b| {
                b.iter(|| pipeline.run(&docs, &catalog, &context).expect("a pipeline that runs").len());
            });
        }
    }
    group.finish();

    let options = Options::new(Version::V8_0);
    let mut group = c.benchmark_group("aggregate-parse");
    for (name, stages) in pipelines() {
        group.bench_function(name, |b| {
            b.iter(|| Pipeline::parse(Arr::Owned(black_box(&stages)), "db", &options).expect("a valid pipeline"));
        });
    }
    group.finish();
}

criterion_group!(benches, bench_filters, bench_finds, bench_projections, bench_updates, bench_pipelines);
criterion_main!(benches);
