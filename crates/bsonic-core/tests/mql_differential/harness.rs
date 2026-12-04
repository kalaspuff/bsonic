//! Runs each case on the engine and on mongod, compares the answers, and reports.

use std::fmt::Write as _;
use std::time::Instant;

use bson::{Bson, Document, doc};
use bsonic_core::mql;
use mongodb::error::ErrorKind;
use mongodb::sync::{Client, Database};

/// What a case asks.
#[derive(Clone, Debug)]
pub enum Request {
    /// A `find` command.
    Find(Find),
    /// An `update` command of one statement.
    Update(Update),
    /// An `aggregate` command.
    Aggregate { pipeline: Vec<Document>, collation: Option<Document> },
}

/// The options of a `find` command.
#[derive(Clone, Debug, Default)]
pub struct Find {
    pub filter: Document,
    pub sort: Option<Document>,
    pub projection: Option<Document>,
    pub skip: Option<i64>,
    pub limit: Option<i64>,
    pub collation: Option<Document>,
}

/// One statement of an `update` command.
#[derive(Clone, Debug)]
pub struct Update {
    pub filter: Document,
    /// A document of operators, a replacement, or a pipeline (an array).
    pub update: Bson,
    pub multi: bool,
    pub upsert: bool,
    pub array_filters: Option<Vec<Document>>,
    pub collation: Option<Document>,
}

/// A request, the documents it runs on, and its name: the rule it documents.
#[derive(Clone, Debug)]
pub struct Case {
    pub name: String,
    pub documents: Vec<Document>,
    /// Other collections, for `$lookup`.
    pub collections: Vec<(String, Vec<Document>)>,
    pub request: Request,
    /// The engine refuses this on purpose (`NotImplemented`); the server's answer is recorded.
    pub refused: bool,
}

/// A `find` case.
pub fn find(name: impl Into<String>, documents: &[Document], filter: Document) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Find(Find { filter, ..Find::default() }),
        refused: false,
    }
}

/// An `update` case (one document unless `multi()`).
pub fn update(name: impl Into<String>, documents: &[Document], filter: Document, update: impl Into<Bson>) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Update(Update {
            filter,
            update: update.into(),
            multi: false,
            upsert: false,
            array_filters: None,
            collation: None,
        }),
        refused: false,
    }
}

/// An `aggregate` case.
pub fn aggregate(name: impl Into<String>, documents: &[Document], pipeline: Vec<Document>) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Aggregate { pipeline, collation: None },
        refused: false,
    }
}

#[allow(dead_code)]
impl Case {
    fn find_mut(&mut self) -> &mut Find {
        match &mut self.request {
            Request::Find(find) => find,
            _ => panic!("{} is not a find case", self.name),
        }
    }

    fn update_mut(&mut self) -> &mut Update {
        match &mut self.request {
            Request::Update(update) => update,
            _ => panic!("{} is not an update case", self.name),
        }
    }

    pub fn sort(mut self, sort: Document) -> Self {
        self.find_mut().sort = Some(sort);
        self
    }

    pub fn projection(mut self, projection: Document) -> Self {
        self.find_mut().projection = Some(projection);
        self
    }

    pub fn skip(mut self, skip: i64) -> Self {
        self.find_mut().skip = Some(skip);
        self
    }

    pub fn limit(mut self, limit: i64) -> Self {
        self.find_mut().limit = Some(limit);
        self
    }

    pub fn collation(mut self, collation: Document) -> Self {
        match &mut self.request {
            Request::Find(find) => find.collation = Some(collation),
            Request::Update(update) => update.collation = Some(collation),
            Request::Aggregate { collation: slot, .. } => *slot = Some(collation),
        }
        self
    }

    pub fn multi(mut self) -> Self {
        self.update_mut().multi = true;
        self
    }

    pub fn upsert(mut self) -> Self {
        self.update_mut().upsert = true;
        self
    }

    pub fn array_filters(mut self, filters: Vec<Document>) -> Self {
        self.update_mut().array_filters = Some(filters);
        self
    }

    pub fn with_collection(mut self, name: &str, documents: &[Document]) -> Self {
        self.collections.push((name.to_owned(), documents.to_vec()));
        self
    }

    /// The engine refuses this on purpose.
    pub fn refused(mut self) -> Self {
        self.refused = true;
        self
    }
}

/// What the engine or the server answered.
#[derive(Clone, Debug)]
pub enum Answer {
    Documents(Vec<Document>),
    Updated {
        matched: i64,
        modified: i64,
        upserted: Option<Bson>,
        documents: Vec<Document>,
    },
    Error {
        code: i32,
        message: String,
    },
    /// The engine does not implement what the case asks.
    NotImplemented(String),
}

impl From<mql::Error> for Answer {
    fn from(error: mql::Error) -> Self {
        match error {
            mql::Error::Server { code, message } => Answer::Error { code, message },
            mql::Error::NotImplemented { feature } => Answer::NotImplemented(feature),
        }
    }
}

fn bytes(document: &Document) -> Vec<u8> {
    document.to_vec().expect("a document encodes")
}

fn same_documents(a: &[Document], b: &[Document]) -> bool {
    a.len() == b.len() && a.iter().zip(b).all(|(a, b)| bytes(a) == bytes(b))
}

/// Whether two answers are the same: documents byte for byte, errors by code and message.
pub fn same(a: &Answer, b: &Answer) -> bool {
    match (a, b) {
        (Answer::Documents(a), Answer::Documents(b)) => same_documents(a, b),
        (
            Answer::Updated { matched, modified, upserted, documents },
            Answer::Updated {
                matched: other_matched,
                modified: other_modified,
                upserted: other_upserted,
                documents: others,
            },
        ) => {
            matched == other_matched
                && modified == other_modified
                && bytes(&doc! {"id": upserted.clone()}) == bytes(&doc! {"id": other_upserted.clone()})
                && same_documents(documents, others)
        }
        (Answer::Error { code, message }, Answer::Error { code: other_code, message: other_message }) => {
            code == other_code && message == other_message
        }
        _ => false,
    }
}

/// An answer in the shell's notation.
pub fn describe(answer: &Answer) -> String {
    match answer {
        Answer::Documents(documents) => shell_documents(documents),
        Answer::Updated { matched, modified, upserted, documents } => {
            let mut out = format!("matched {matched}, modified {modified}");
            if let Some(id) = upserted {
                let _ = write!(out, ", upserted {}", shell(id));
            }
            let _ = write!(out, "; documents: {}", shell_documents(documents));
            out
        }
        Answer::Error { code, message } => format!("error {code}: {message}"),
        Answer::NotImplemented(feature) => format!("not implemented: {feature}"),
    }
}

/// A request in the shell's notation.
pub fn describe_request(request: &Request) -> String {
    match request {
        Request::Find(find) => {
            let mut out = format!("find: {{ filter: {}", shell_document(&find.filter));
            if let Some(sort) = &find.sort {
                let _ = write!(out, ", sort: {}", shell_document(sort));
            }
            if let Some(projection) = &find.projection {
                let _ = write!(out, ", projection: {}", shell_document(projection));
            }
            if let Some(skip) = find.skip {
                let _ = write!(out, ", skip: {skip}");
            }
            if let Some(limit) = find.limit {
                let _ = write!(out, ", limit: {limit}");
            }
            if let Some(collation) = &find.collation {
                let _ = write!(out, ", collation: {}", shell_document(collation));
            }
            out.push_str(" }");
            out
        }
        Request::Update(update) => {
            let mut out = format!("update: {{ q: {}, u: {}", shell_document(&update.filter), shell(&update.update));
            if update.multi {
                out.push_str(", multi: true");
            }
            if update.upsert {
                out.push_str(", upsert: true");
            }
            if let Some(filters) = &update.array_filters {
                let _ = write!(out, ", arrayFilters: {}", shell_documents(filters));
            }
            if let Some(collation) = &update.collation {
                let _ = write!(out, ", collation: {}", shell_document(collation));
            }
            out.push_str(" }");
            out
        }
        Request::Aggregate { pipeline, collation } => {
            let mut out = format!("aggregate: {}", shell_documents(pipeline));
            if let Some(collation) = collation {
                let _ = write!(out, ", collation: {}", shell_document(collation));
            }
            out
        }
    }
}

fn shell_documents(documents: &[Document]) -> String {
    if documents.is_empty() {
        return "[]".to_owned();
    }
    let items: Vec<String> = documents.iter().map(shell_document).collect();
    format!("[ {} ]", items.join(", "))
}

/// A document in the shell's notation, with the types the shell would lose written out.
pub fn shell_document(document: &Document) -> String {
    if document.is_empty() {
        return "{}".to_owned();
    }
    let items: Vec<String> =
        document.iter().map(|(key, value)| format!("{}: {}", shell_key(key), shell(value))).collect();
    format!("{{ {} }}", items.join(", "))
}

fn shell_key(key: &str) -> String {
    let plain = !key.is_empty()
        && !key.starts_with(|c: char| c.is_ascii_digit())
        && key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '$');
    if plain { key.to_owned() } else { quote(key) }
}

fn quote(text: &str) -> String {
    if text.len() > 120 {
        let cut: String = text.chars().take(40).collect();
        return format!("{}...\" ({} bytes)", &quote(&cut)[..quote(&cut).len() - 1], text.len());
    }
    let mut out = String::from("\"");
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// A value in the shell's notation.
pub fn shell(value: &Bson) -> String {
    match value {
        Bson::Double(number) => {
            if number.is_nan() {
                "NaN".to_owned()
            } else if number.is_infinite() {
                if *number > 0.0 { "Infinity".to_owned() } else { "-Infinity".to_owned() }
            } else if number.fract() == 0.0 && number.abs() < 1e16 {
                format!("{number:.1}")
            } else {
                format!("{number:?}")
            }
        }
        Bson::String(text) => quote(text),
        Bson::Array(items) => {
            if items.is_empty() {
                return "[]".to_owned();
            }
            let items: Vec<String> = items.iter().map(shell).collect();
            format!("[ {} ]", items.join(", "))
        }
        Bson::Document(document) => shell_document(document),
        Bson::Boolean(flag) => flag.to_string(),
        Bson::Null => "null".to_owned(),
        Bson::RegularExpression(regex) => format!("/{}/{}", regex.pattern, regex.options),
        Bson::JavaScriptCode(code) => format!("Code({})", quote(code)),
        Bson::JavaScriptCodeWithScope(code) => {
            format!("Code({}, {})", quote(&code.code), shell_document(&code.scope))
        }
        Bson::Int32(number) => number.to_string(),
        Bson::Int64(number) => format!("Long({number})"),
        Bson::Timestamp(timestamp) => format!("Timestamp({}, {})", timestamp.time, timestamp.increment),
        Bson::Binary(binary) => {
            let hex: String = binary.bytes.iter().map(|byte| format!("{byte:02x}")).collect();
            format!("BinData({}, '{hex}')", u8::from(binary.subtype))
        }
        Bson::ObjectId(id) => format!("ObjectId('{}')", id.to_hex()),
        Bson::DateTime(date) => format!("Date({})", date.timestamp_millis()),
        Bson::Symbol(text) => format!("Symbol({})", quote(text)),
        Bson::Decimal128(number) => format!("Decimal128('{number}')"),
        Bson::Undefined => "undefined".to_owned(),
        Bson::MaxKey => "MaxKey".to_owned(),
        Bson::MinKey => "MinKey".to_owned(),
        Bson::DbPointer(pointer) => format!("{pointer:?}"),
    }
}

/// The server.
pub struct Server {
    client: Client,
    /// mongod's version.
    pub version: String,
}

impl Server {
    fn connect(uri: &str) -> Server {
        let client = Client::with_uri_str(uri).expect("BSONIC_TEST_MONGODB_URI is a MongoDB URI");
        let info = client
            .database("admin")
            .run_command(doc! {"buildInfo": 1})
            .run()
            .expect("the server at BSONIC_TEST_MONGODB_URI answers");
        let version = info.get_str("version").unwrap_or("unknown").to_owned();
        Server { client, version }
    }

    /// The database of a group of cases: groups run in parallel.
    pub fn database(&self, group: &str) -> Database {
        let name: String = group.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '_' }).collect();
        self.client.database(&format!("bsonic_mql_{name}"))
    }
}

fn command(database: &Database, command: Document) -> Result<Document, Answer> {
    match database.run_command(command).run() {
        Ok(reply) => Ok(reply),
        Err(error) => match *error.kind {
            ErrorKind::Command(error) => Err(Answer::Error { code: error.code, message: error.message }),
            _ => panic!("the server failed: {error}"),
        },
    }
}

fn reset(database: &Database, collection: &str, documents: &[Document]) {
    command(database, doc! {"delete": collection, "deletes": [{"q": {}, "limit": 0}], "writeConcern": {"w": 1}})
        .unwrap_or_else(|error| panic!("cannot empty {collection}: {}", describe(&error)));
    if documents.is_empty() {
        return;
    }
    let reply = command(database, doc! {"insert": collection, "documents": documents, "writeConcern": {"w": 1}})
        .unwrap_or_else(|error| panic!("cannot insert into {collection}: {}", describe(&error)));
    if let Ok(errors) = reply.get_array("writeErrors") {
        panic!("cannot insert the documents of a case: {}", shell(&Bson::Array(errors.clone())));
    }
}

fn first_batch(reply: &Document) -> Vec<Document> {
    let cursor = reply.get_document("cursor").expect("a cursor reply");
    assert_eq!(cursor.get_i64("id").unwrap_or(0), 0, "the reply holds every document");
    cursor
        .get_array("firstBatch")
        .expect("a first batch")
        .iter()
        .map(|value| value.as_document().expect("documents").clone())
        .collect()
}

fn all_documents(database: &Database) -> Vec<Document> {
    let reply = command(database, doc! {"find": "c", "sort": {"_id": 1}, "batchSize": 100_000, "singleBatch": true})
        .unwrap_or_else(|error| panic!("cannot read the collection: {}", describe(&error)));
    first_batch(&reply)
}

/// Runs a case on the server.
pub fn run_on_server(database: &Database, case: &Case) -> Answer {
    reset(database, "c", &case.documents);
    for (name, documents) in &case.collections {
        reset(database, name, documents);
    }
    match &case.request {
        Request::Find(find) => {
            let mut request = doc! {"find": "c", "filter": find.filter.clone()};
            request.insert("sort", find.sort.clone().unwrap_or_else(|| doc! {"_id": 1}));
            if let Some(projection) = &find.projection {
                request.insert("projection", projection.clone());
            }
            if let Some(skip) = find.skip {
                request.insert("skip", skip);
            }
            if let Some(limit) = find.limit {
                request.insert("limit", limit);
            }
            if let Some(collation) = &find.collation {
                request.insert("collation", collation.clone());
            }
            request.insert("batchSize", 100_000);
            request.insert("singleBatch", true);
            match command(database, request) {
                Ok(reply) => Answer::Documents(first_batch(&reply)),
                Err(error) => error,
            }
        }
        Request::Update(update) => {
            let mut statement = doc! {
                "q": update.filter.clone(),
                "u": update.update.clone(),
                "multi": update.multi,
                "upsert": update.upsert,
            };
            if let Some(filters) = &update.array_filters {
                statement.insert("arrayFilters", filters.clone());
            }
            if let Some(collation) = &update.collation {
                statement.insert("collation", collation.clone());
            }
            let request = doc! {"update": "c", "updates": [statement], "ordered": true, "writeConcern": {"w": 1}};
            let reply = match command(database, request) {
                Ok(reply) => reply,
                Err(error) => return error,
            };
            if let Ok(errors) = reply.get_array("writeErrors") {
                let error = errors[0].as_document().expect("a write error");
                return Answer::Error {
                    code: error.get_i32("code").expect("a code"),
                    message: error.get_str("errmsg").unwrap_or_default().to_owned(),
                };
            }
            let upserted = reply
                .get_array("upserted")
                .ok()
                .and_then(|upserted| upserted.first())
                .and_then(|entry| entry.as_document())
                .and_then(|entry| entry.get("_id"))
                .cloned();
            let n = i64::from(reply.get_i32("n").expect("n"));
            let modified = i64::from(reply.get_i32("nModified").expect("nModified"));
            Answer::Updated {
                matched: n - i64::from(upserted.is_some()),
                modified,
                upserted,
                documents: all_documents(database),
            }
        }
        Request::Aggregate { pipeline, collation } => {
            let mut request = doc! {"aggregate": "c", "pipeline": pipeline.clone(), "cursor": {"batchSize": 100_000}};
            if let Some(collation) = collation {
                request.insert("collation", collation.clone());
            }
            match command(database, request) {
                Ok(reply) => Answer::Documents(first_batch(&reply)),
                Err(error) => error,
            }
        }
    }
}

/// Runs a case on the engine.
pub fn run_on_engine(case: &Case, version: mql::Version) -> Answer {
    let options = mql::Options::new(version);
    match &case.request {
        Request::Find(find) => engine_find(&case.documents, find, &options).unwrap_or_else(Answer::from),
        Request::Update(_) => Answer::NotImplemented("updates".to_owned()),
        Request::Aggregate { .. } => Answer::NotImplemented("aggregation".to_owned()),
    }
}

fn engine_find(documents: &[Document], find: &Find, options: &mql::Options) -> Result<Answer, mql::Error> {
    let filter = mql::filter::Filter::parse(&find.filter, options)?;
    if find.sort.is_some()
        || find.projection.is_some()
        || find.skip.is_some()
        || find.limit.is_some()
        || find.collation.is_some()
    {
        return Ok(Answer::NotImplemented("find options".to_owned()));
    }
    let mut out: Vec<Document> = documents.iter().filter(|document| filter.matches(*document)).cloned().collect();
    out.sort_by(by_id);
    Ok(Answer::Documents(out))
}

fn by_id(a: &Document, b: &Document) -> std::cmp::Ordering {
    let simple = mql::collation::Collator::simple();
    let missing = Bson::Null;
    mql::compare::compare(a.get("_id").unwrap_or(&missing).into(), b.get("_id").unwrap_or(&missing).into(), &simple)
}

/// How a case went.
pub struct Outcome {
    pub name: String,
    /// What the parity log records: the request and the server's answer.
    pub log: String,
    /// Why the case failed.
    pub failure: Option<String>,
}

/// Where the cases of a group run: a database of the server, and the release it is.
pub struct Target {
    pub database: Database,
    pub version: mql::Version,
}

/// Runs a case on both and compares.
pub fn check(target: &Target, case: &Case, previous_documents: Option<&[Document]>) -> Outcome {
    let started = Instant::now();
    let server = run_on_server(&target.database, case);
    let engine = run_on_engine(case, target.version);
    let elapsed = started.elapsed();
    let mut log = format!("### {}\n", case.name);
    if previous_documents.is_some_and(|previous| same_documents(previous, &case.documents)) {
        log.push_str("documents: as above\n");
    } else {
        let _ = writeln!(log, "documents: {}", shell_documents(&case.documents));
    }
    for (name, documents) in &case.collections {
        let _ = writeln!(log, "collection {name}: {}", shell_documents(documents));
    }
    let _ = writeln!(log, "{}", describe_request(&case.request));
    let _ = writeln!(log, "answer: {}", describe(&server));
    let failure = if case.refused {
        match engine {
            Answer::NotImplemented(_) => None,
            other => Some(format!("the engine was to refuse this, and answered {}", describe(&other))),
        }
    } else if same(&engine, &server) {
        None
    } else {
        Some(format!(
            "{}\n  server: {}\n  engine: {}",
            describe_request(&case.request),
            describe(&server),
            describe(&engine)
        ))
    };
    if elapsed.as_secs() > 5 {
        eprintln!("slow case {}: {elapsed:?}", case.name);
    }
    Outcome { name: case.name.clone(), log, failure }
}

/// A group of hand-written cases.
pub type Group = (&'static str, fn() -> Vec<Case>);

/// A group of generated cases: runs `cases` cases with the seed, and returns the description of
/// the smallest failing case.
pub type GeneratedGroup = (&'static str, fn(&Target, u32, u64) -> Result<(), String>);

fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|value| !value.is_empty())
}

/// Runs every group and exits with a failure if any case failed.
pub fn main(groups: &[Group], generated: &[GeneratedGroup]) {
    let Some(uri) = env("BSONIC_TEST_MONGODB_URI") else {
        eprintln!("mql_differential: skipped, BSONIC_TEST_MONGODB_URI is not set");
        return;
    };
    let selection: Vec<String> = std::env::args().skip(1).filter(|argument| !argument.starts_with('-')).collect();
    let selected = |name: &str| selection.is_empty() || selection.iter().any(|text| name.contains(text.as_str()));
    let server = Server::connect(&uri);
    let Some(version) = mql::Version::from_server_version(&server.version) else {
        panic!("mongod {} is not a release the engine follows (7.0 or 8.0)", server.version);
    };
    let started = Instant::now();
    println!("mql_differential: mongod {}", server.version);

    let mut outcomes: Vec<(&'static str, Vec<Outcome>)> = std::thread::scope(|scope| {
        let handles: Vec<_> = groups
            .iter()
            .map(|(group, cases)| {
                let server = &server;
                let selected = &selected;
                scope.spawn(move || {
                    let target = Target { database: server.database(group), version };
                    let mut outcomes = Vec::new();
                    let mut previous: Option<Vec<Document>> = None;
                    for case in cases() {
                        assert!(
                            case.name.starts_with(&format!("{group}/")),
                            "{} is not named for its group",
                            case.name
                        );
                        if !selected(&case.name) {
                            continue;
                        }
                        for document in case.documents.iter().chain(case.collections.iter().flat_map(|(_, d)| d)) {
                            assert_eq!(
                                document.keys().next().map(String::as_str),
                                Some("_id"),
                                "{}: _id comes first",
                                case.name
                            );
                        }
                        outcomes.push(check(&target, &case, previous.as_deref()));
                        previous = Some(case.documents.clone());
                    }
                    let _ = target.database.drop().run();
                    (*group, outcomes)
                })
            })
            .collect();
        handles.into_iter().map(|handle| handle.join().expect("a group panicked")).collect()
    });
    outcomes.sort_by_key(|(group, _)| groups.iter().position(|(name, _)| name == group));

    let seed = env("BSONIC_PROPTEST_SEED").and_then(|seed| seed.parse().ok()).unwrap_or(0);
    let cases = env("BSONIC_PROPTEST_CASES").and_then(|cases| cases.parse().ok()).unwrap_or(300);
    let generated_failures: Vec<(&str, String)> = std::thread::scope(|scope| {
        let handles: Vec<_> = generated
            .iter()
            .filter(|(group, _)| selected(group))
            .map(|(group, run)| {
                let server = &server;
                scope.spawn(move || {
                    let target = Target { database: server.database(group), version };
                    let result = run(&target, cases, seed);
                    let _ = target.database.drop().run();
                    (*group, result)
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|handle| handle.join().expect("a generated group panicked"))
            .filter_map(|(group, result)| result.err().map(|failure| (group, failure)))
            .collect()
    });

    if let Some(path) = env("BSONIC_PARITY_LOG") {
        let mut text =
            format!("# What mongod {} answered to the differential tests of bsonic's query engine\n\n", server.version);
        for (group, group_outcomes) in &outcomes {
            let _ = writeln!(text, "## {group}\n");
            for outcome in group_outcomes {
                text.push_str(&outcome.log);
                text.push('\n');
            }
        }
        std::fs::write(&path, text).unwrap_or_else(|error| panic!("cannot write {path}: {error}"));
        println!("mql_differential: wrote {path}");
    }

    let total: usize = outcomes.iter().map(|(_, outcomes)| outcomes.len()).sum();
    let failed: Vec<&Outcome> =
        outcomes.iter().flat_map(|(_, outcomes)| outcomes).filter(|outcome| outcome.failure.is_some()).collect();
    for outcome in &failed {
        println!("FAILED {}\n  {}\n", outcome.name, outcome.failure.as_deref().unwrap_or_default());
    }
    for (group, failure) in &generated_failures {
        println!("FAILED {group} (generated; seed {seed})\n  {failure}\n");
    }
    println!(
        "mql_differential: mongod {}: {} of {total} cases passed, {} generated groups of {cases} cases ({} failed), {:.1?}",
        server.version,
        total - failed.len(),
        generated.iter().filter(|(group, _)| selected(group)).count(),
        generated_failures.len(),
        started.elapsed()
    );
    if !failed.is_empty() || !generated_failures.is_empty() {
        std::process::exit(1);
    }
}
