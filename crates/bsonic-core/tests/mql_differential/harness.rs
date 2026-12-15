//! Runs each case on the engine and on mongod, compares the answers, and reports.

use std::collections::HashMap;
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
    /// An `aggregate` command (its stages are documents, but for cases of what else they may be),
    /// with its `let` variables and its `allowDiskUse` (the server's default when `None`).
    Aggregate {
        pipeline: Vec<Bson>,
        collation: Option<Document>,
        variables: Option<Document>,
        allow_disk_use: Option<bool>,
    },
    /// A `distinct` command: the key (a string, but for cases of what else it may be) and the
    /// query. Its values are compared as the one document `{values: [...]}`.
    Distinct { key: Bson, query: Option<Bson> },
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
    /// `allowDiskUse` (the server's default, which lets a sort use the disk, when `None`).
    pub allow_disk_use: Option<bool>,
    /// The index to read through: its name, or `{$natural: 1}`.
    pub hint: Option<Bson>,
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
    /// Fields are compared without their order: an upsert copies several fields from its
    /// filter, which the server writes in the order of a hash table seeded at startup.
    pub unordered: bool,
    /// Documents are compared in any order: the server returns the groups of `$group` in the
    /// order of its hash table.
    pub any_order: bool,
    /// The indexes of the collection, as `createIndexes` takes them (`{key: {a: 1}, name: "a_1"}`):
    /// a case with indexes also runs on the in-memory MongoDB, which reads the documents an index
    /// (or the index of `_id`) finds for the query's equalities, and must answer as the server
    /// does.
    pub indexes: Vec<Document>,
    /// The request reads a view `v` of `c` with this pipeline rather than `c` (the engine runs a
    /// find of it as the aggregation a server makes of it): a case with one also runs on the
    /// in-memory MongoDB.
    pub view: Option<Vec<Document>>,
    /// Indexes of the other collections (their names, and the indexes as `createIndexes` takes
    /// them), which a `$lookup` reads through: a case with them also runs on the in-memory
    /// MongoDB.
    pub other_indexes: Vec<(String, Document)>,
    /// The case also runs on the in-memory MongoDB (as every case with indexes does).
    pub memory: bool,
}

/// A `find` case.
pub fn find(name: impl Into<String>, documents: &[Document], filter: Document) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Find(Find { filter, ..Find::default() }),
        refused: false,
        unordered: false,
        any_order: false,
        indexes: Vec::new(),
        view: None,
        other_indexes: Vec::new(),
        memory: false,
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
        unordered: false,
        any_order: false,
        indexes: Vec::new(),
        view: None,
        other_indexes: Vec::new(),
        memory: false,
    }
}

/// An `aggregate` case.
pub fn aggregate(name: impl Into<String>, documents: &[Document], pipeline: Vec<Document>) -> Case {
    aggregate_values(name, documents, pipeline.into_iter().map(Bson::Document).collect())
}

/// An `aggregate` case whose stages may be other values than documents.
pub fn aggregate_values(name: impl Into<String>, documents: &[Document], pipeline: Vec<Bson>) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Aggregate { pipeline, collation: None, variables: None, allow_disk_use: None },
        refused: false,
        unordered: false,
        any_order: false,
        indexes: Vec::new(),
        view: None,
        other_indexes: Vec::new(),
        memory: false,
    }
}

/// A `distinct` case: the values of `key` among the documents `query` matches (none: every one).
pub fn distinct(name: impl Into<String>, documents: &[Document], key: impl Into<Bson>, query: Option<Bson>) -> Case {
    Case {
        name: name.into(),
        documents: documents.to_vec(),
        collections: Vec::new(),
        request: Request::Distinct { key: key.into(), query },
        refused: false,
        unordered: false,
        any_order: false,
        indexes: Vec::new(),
        view: None,
        other_indexes: Vec::new(),
        memory: false,
    }
}

// Not every case uses every option.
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
            Request::Distinct { .. } => panic!("{} takes no collation", self.name),
        }
        self
    }

    /// The `let` variables of an `aggregate` case.
    pub fn variables(mut self, variables: Document) -> Self {
        match &mut self.request {
            Request::Aggregate { variables: slot, .. } => *slot = Some(variables),
            _ => panic!("{} is not an aggregate case", self.name),
        }
        self
    }

    /// A `find` case that reads through an index (its name) or scans (`{$natural: 1}`).
    pub fn hint(mut self, hint: impl Into<Bson>) -> Self {
        self.find_mut().hint = Some(hint.into());
        self
    }

    /// An `aggregate` or `find` case with `allowDiskUse: false`.
    pub fn without_disk_use(mut self) -> Self {
        match &mut self.request {
            Request::Aggregate { allow_disk_use, .. } => *allow_disk_use = Some(false),
            Request::Find(find) => find.allow_disk_use = Some(false),
            _ => panic!("{} is neither an aggregate nor a find case", self.name),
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

    /// Compares documents without the order of their fields.
    pub fn unordered(mut self) -> Self {
        self.unordered = true;
        self
    }

    /// Compares the documents in any order.
    pub fn any_order(mut self) -> Self {
        self.any_order = true;
        self
    }

    /// An index of the collection: its key pattern, with the options of `createIndexes`
    /// (`sparse`, `partialFilterExpression`, `hidden`, `collation`, ...), named after its keys.
    /// The server returns what it reads through an index in the order of its keys, which the
    /// in-memory MongoDB does not: a case that finds documents through one compares them in any
    /// order, unless it sorts them.
    pub fn with_index(mut self, keys: Document, options: Document) -> Self {
        let name: Vec<String> = keys.iter().map(|(field, kind)| format!("{field}_{}", shell(kind))).collect();
        let mut spec = doc! {"key": keys, "name": name.join("_")};
        spec.extend(options);
        self.indexes.push(spec);
        self.memory = true;
        self
    }

    /// An index of `collection`, one of the case's other collections, as [`Case::with_index`]
    /// makes one of the case's own.
    pub fn with_index_of(mut self, collection: &str, keys: Document, options: Document) -> Self {
        let name: Vec<String> = keys.iter().map(|(field, kind)| format!("{field}_{}", shell(kind))).collect();
        let mut spec = doc! {"key": keys, "name": name.join("_")};
        spec.extend(options);
        self.other_indexes.push((collection.to_owned(), spec));
        self.memory = true;
        self
    }

    /// Reads a view `v` of `c` with this pipeline, on the in-memory MongoDB too.
    pub fn on_view(mut self, pipeline: Vec<Document>) -> Self {
        self.view = Some(pipeline);
        self.memory = true;
        self
    }

    /// Also runs on the in-memory MongoDB, which must answer as the server does.
    pub fn in_memory(mut self) -> Self {
        self.memory = true;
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
    /// An update failed: the error, and the documents as it left them (a multi-update keeps
    /// the documents it changed before the error).
    WriteError {
        code: i32,
        message: String,
        documents: Vec<Document>,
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

fn bytes_of(document: &Document) -> usize {
    bytes(document).len()
}

fn same_documents(a: &[Document], b: &[Document]) -> bool {
    a.len() == b.len() && a.iter().zip(b).all(|(a, b)| bytes(a) == bytes(b))
}

/// Whether two answers are the same: documents byte for byte, errors by code and message.
/// Whether two answers are the same. Cases without field order compare messages by their
/// characters too: a message may hold a document the server built in its hash order.
pub fn same(a: &Answer, b: &Answer, unordered: bool) -> bool {
    let same_message = |a: &str, b: &str| {
        a == b
            || (unordered && {
                let (mut a, mut b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
                a.sort_unstable();
                b.sort_unstable();
                a == b
            })
    };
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
            code == other_code && same_message(message, other_message)
        }
        (
            Answer::WriteError { code, message, documents },
            Answer::WriteError { code: other_code, message: other_message, documents: others },
        ) => code == other_code && same_message(message, other_message) && same_documents(documents, others),
        _ => false,
    }
}

/// Values that the server makes up as it answers (`$currentDate`, the cluster time of empty
/// timestamps, `_id`s of upserts) are replaced by placeholders on both sides; fields are sorted
/// for cases that compare them without their order.
pub fn normalize(answer: Answer, unordered: bool) -> Answer {
    let documents = |documents: Vec<Document>| -> Vec<Document> {
        documents.into_iter().map(|document| normalize_document(document, unordered)).collect()
    };
    match answer {
        Answer::Documents(found) => Answer::Documents(documents(found)),
        Answer::Updated { matched, modified, upserted, documents: found } => Answer::Updated {
            matched,
            modified,
            upserted: upserted.map(|id| normalize_value(id, unordered)),
            documents: documents(found),
        },
        Answer::WriteError { code, message, documents: found } => Answer::WriteError {
            code,
            message: normalize_message(&without_namespace(message)),
            documents: documents(found),
        },
        Answer::Error { code, message } => {
            Answer::Error { code, message: normalize_message(&without_namespace(message)) }
        }
        other => other,
    }
}

/// Dates and timestamps the server made, as messages write them (`new Date(1796348027479)`,
/// `Timestamp(1796348027, 1)`), replaced like those in documents.
fn normalize_message(message: &str) -> String {
    let dates = fancy_regex::Regex::new(r"new Date\((\d+)\)").expect("a valid pattern");
    let timestamps = fancy_regex::Regex::new(r"Timestamp\((\d+), (\d+)\)").expect("a valid pattern");
    let message =
        dates.replace_all(message, |captures: &fancy_regex::Captures<'_, str>| match captures[1].parse::<i64>() {
            Ok(millis) if millis >= RECENT_SECONDS * 1000 => "new Date(4102444800000)".to_owned(),
            _ => captures[0].to_owned(),
        });
    timestamps
        .replace_all(&message, |captures: &fancy_regex::Captures<'_, str>| match captures[1].parse::<i64>() {
            Ok(seconds) if seconds >= RECENT_SECONDS => "Timestamp(4102444800, 0)".to_owned(),
            _ => captures[0].to_owned(),
        })
        .into_owned()
}

/// The namespace in a duplicate key error, which the harness names per group.
const NAMESPACE: &str = "<namespace>";

fn without_namespace(message: String) -> String {
    const FIND: &str = "Executor error during find command: ";
    if let Some(rest) = message.strip_prefix(FIND)
        && let Some(end) = rest.find(" :: caused by :: ")
    {
        return format!("{FIND}{NAMESPACE}{}", &rest[end..]);
    }
    let Some(rest) = message.strip_prefix("E11000 duplicate key error collection: ") else { return message };
    let Some(end) = rest.find(" index: ") else { return message };
    format!("E11000 duplicate key error collection: {NAMESPACE}{}", &rest[end..])
}

/// 2020-01-01: dates, timestamps and ObjectIds from after it were made while the case ran.
const RECENT_SECONDS: i64 = 1_577_836_800;

fn normalize_document(document: Document, unordered: bool) -> Document {
    let mut fields: Vec<(String, Bson)> =
        document.into_iter().map(|(key, value)| (key, normalize_value(value, unordered))).collect();
    if unordered {
        fields.sort_by(|a, b| a.0.cmp(&b.0));
    }
    fields.into_iter().collect()
}

fn normalize_value(value: Bson, unordered: bool) -> Bson {
    match value {
        Bson::Document(document) => Bson::Document(normalize_document(document, unordered)),
        Bson::Array(array) => Bson::Array(array.into_iter().map(|value| normalize_value(value, unordered)).collect()),
        Bson::DateTime(date) if date.timestamp_millis() >= RECENT_SECONDS * 1000 => {
            Bson::DateTime(bson::DateTime::from_millis(4_102_444_800_000))
        }
        Bson::Timestamp(timestamp) if i64::from(timestamp.time) >= RECENT_SECONDS => {
            Bson::Timestamp(bson::Timestamp { time: 4_102_444_800, increment: 0 })
        }
        Bson::ObjectId(id) if id.timestamp().timestamp_millis() / 1000 >= RECENT_SECONDS => {
            Bson::ObjectId(bson::oid::ObjectId::from_bytes([0xee; 12]))
        }
        other => other,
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
        Answer::WriteError { code, message, documents } => {
            format!("error {code}: {message}; documents: {}", shell_documents(documents))
        }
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
            if let Some(hint) = &find.hint {
                let _ = write!(out, ", hint: {}", shell(hint));
            }
            if let Some(allow) = find.allow_disk_use {
                let _ = write!(out, ", allowDiskUse: {allow}");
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
        Request::Aggregate { pipeline, collation, variables, allow_disk_use } => {
            let mut out = format!("aggregate: {}", shell(&Bson::Array(pipeline.clone())));
            if let Some(collation) = collation {
                let _ = write!(out, ", collation: {}", shell_document(collation));
            }
            if let Some(variables) = variables {
                let _ = write!(out, ", let: {}", shell_document(variables));
            }
            if let Some(allow) = allow_disk_use {
                let _ = write!(out, ", allowDiskUse: {allow}");
            }
            out
        }
        Request::Distinct { key, query } => {
            let mut out = format!("distinct: {{ key: {}", shell(key));
            if let Some(query) = query {
                let _ = write!(out, ", query: {}", shell(query));
            }
            out.push_str(" }");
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
    pub client: Client,
    /// mongod's version.
    pub version: String,
}

impl Server {
    fn connect(uri: &str) -> Server {
        let client = Client::with_uri_str(uri).expect("BSONIC_TEST_URI is a MongoDB URI");
        let info = client
            .database("admin")
            .run_command(doc! {"buildInfo": 1})
            .run()
            .expect("the server at BSONIC_TEST_URI answers");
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
    // In commands of up to about 8 MiB: the cases of memory limits insert more than a command
    // takes.
    let mut start = 0;
    while start < documents.len() {
        let mut end = start + 1;
        let mut size = bytes_of(&documents[start]);
        while end < documents.len() && size + bytes_of(&documents[end]) <= 8 * 1024 * 1024 {
            size += bytes_of(&documents[end]);
            end += 1;
        }
        let batch = &documents[start..end];
        let reply = command(database, doc! {"insert": collection, "documents": batch, "writeConcern": {"w": 1}})
            .unwrap_or_else(|error| panic!("cannot insert into {collection}: {}", describe(&error)));
        if let Ok(errors) = reply.get_array("writeErrors") {
            panic!("cannot insert the documents of a case: {}", shell(&Bson::Array(errors.clone())));
        }
        start = end;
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
    if let Some(pipeline) = &case.view {
        let _ = command(database, doc! {"drop": "v"});
        command(database, doc! {"create": "v", "viewOn": "c", "pipeline": pipeline.clone()})
            .unwrap_or_else(|error| panic!("cannot create the view of {}: {}", case.name, describe(&error)));
        let answer = server_answer(database, case);
        let _ = command(database, doc! {"drop": "v"});
        return answer;
    }
    let indexed: Vec<(&str, Vec<Document>)> = std::iter::once(("c", case.indexes.clone()))
        .chain(case.other_indexes.iter().map(|(collection, spec)| (collection.as_str(), vec![spec.clone()])))
        .filter(|(_, specs)| !specs.is_empty())
        .collect();
    if indexed.is_empty() {
        return server_answer(database, case);
    }
    for (collection, specs) in &indexed {
        command(database, doc! {"createIndexes": *collection, "indexes": specs.clone()})
            .unwrap_or_else(|error| panic!("cannot create the indexes of {}: {}", case.name, describe(&error)));
    }
    let answer = server_answer(database, case);
    for (collection, _) in &indexed {
        command(database, doc! {"dropIndexes": *collection, "index": "*"})
            .unwrap_or_else(|error| panic!("cannot drop the indexes of {}: {}", case.name, describe(&error)));
    }
    answer
}

fn server_answer(database: &Database, case: &Case) -> Answer {
    let read = if case.view.is_some() { "v" } else { "c" };
    match &case.request {
        Request::Find(find) => {
            let mut request = doc! {"find": read, "filter": find.filter.clone()};
            if let Some(sort) = &find.sort {
                request.insert("sort", sort.clone());
            }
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
            if let Some(allow) = find.allow_disk_use {
                request.insert("allowDiskUse", allow);
            }
            if let Some(hint) = &find.hint {
                request.insert("hint", hint.clone());
            }
            request.insert("batchSize", 100_000);
            // A server refuses `singleBatch` in a find of a view (168), which it runs as an
            // aggregation; a batch of 16 MiB may not hold its documents either.
            if case.view.is_none() {
                request.insert("singleBatch", true);
            }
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
                return Answer::WriteError {
                    code: error.get_i32("code").expect("a code"),
                    message: error.get_str("errmsg").unwrap_or_default().to_owned(),
                    documents: all_documents(database),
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
        Request::Aggregate { pipeline, collation, variables, allow_disk_use } => {
            let mut request = doc! {"aggregate": read, "pipeline": pipeline.clone(), "cursor": {"batchSize": 100_000}};
            if let Some(collation) = collation {
                request.insert("collation", collation.clone());
            }
            if let Some(variables) = variables {
                request.insert("let", variables.clone());
            }
            if let Some(allow) = allow_disk_use {
                request.insert("allowDiskUse", *allow);
            }
            match command(database, request) {
                Ok(reply) => Answer::Documents(first_batch(&reply)),
                Err(error) => error,
            }
        }
        Request::Distinct { key, query } => {
            let mut request = doc! {"distinct": "c", "key": key.clone()};
            if let Some(query) = query {
                request.insert("query", query.clone());
            }
            match command(database, request) {
                Ok(reply) => {
                    let values = reply.get_array("values").expect("the values").clone();
                    Answer::Documents(vec![doc! {"values": values}])
                }
                Err(error) => error,
            }
        }
    }
}

/// Runs a case on the engine, as on a collection `c` of `database`.
pub fn run_on_engine(case: &Case, version: mql::Version, database: &str) -> Answer {
    let options = mql::Options::new(version);
    if let Some(view) = &case.view {
        // A server reads a view through its pipeline, followed by the request's own stages.
        let mut pipeline: Vec<Bson> = view.iter().cloned().map(Bson::Document).collect();
        let (variables, allow_disk_use) = match &case.request {
            Request::Find(find) => {
                assert!(find.collation.is_none(), "a find of a view with a collation");
                pipeline.push(Bson::Document(doc! {"$match": find.filter.clone()}));
                if let Some(sort) = &find.sort {
                    pipeline.push(Bson::Document(doc! {"$sort": sort.clone()}));
                }
                if let Some(skip) = find.skip {
                    pipeline.push(Bson::Document(doc! {"$skip": skip}));
                }
                if let Some(limit) = find.limit {
                    pipeline.push(Bson::Document(doc! {"$limit": limit.abs()}));
                }
                if let Some(projection) = &find.projection {
                    pipeline.push(Bson::Document(doc! {"$project": projection.clone()}));
                }
                (None, None)
            }
            Request::Aggregate { pipeline: stages, collation: None, variables, allow_disk_use } => {
                pipeline.extend(stages.iter().cloned());
                (variables.as_ref(), *allow_disk_use)
            }
            _ => panic!("{}: only finds and aggregations read views", case.name),
        };
        return engine_aggregate(case, &pipeline, variables, allow_disk_use, &options, database)
            .unwrap_or_else(Answer::from);
    }
    match &case.request {
        Request::Find(find) => engine_find(case, find, &options).unwrap_or_else(Answer::from),
        Request::Update(update) => engine_update(&case.documents, update, &options),
        Request::Aggregate { pipeline, collation, variables, allow_disk_use } => {
            if collation.is_some() {
                return Answer::NotImplemented("collations".to_owned());
            }
            engine_aggregate(case, pipeline, variables.as_ref(), *allow_disk_use, &options, database)
                .unwrap_or_else(Answer::from)
        }
        Request::Distinct { key, query } => {
            engine_distinct(&case.documents, key, query.as_ref(), &options).unwrap_or_else(Answer::from)
        }
    }
}

/// Runs a case on the in-memory MongoDB of the release, as on a collection `c` of `database`
/// with the case's indexes: through its backend, which reads the documents an index finds.
pub fn run_on_memory(case: &Case, version: mql::Version, database: &str) -> Answer {
    let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build().expect("a runtime");
    runtime.block_on(memory_answer(case, version, database))
}

async fn memory_answer(case: &Case, version: mql::Version, database: &str) -> Answer {
    use bsonic_core::backend::memory::{MemoryOptions, MemoryStore};
    use bsonic_core::backend::{
        AggregateRequest, Backend, DistinctRequest, FindRequest, IndexSpec, QueryOptions, Update as Change,
        UpdateRequest,
    };
    use bsonic_core::{ClientConfig, Namespace, ServerVersion};

    let raw = |document: &Document| bson::RawDocumentBuf::try_from(document).expect("raw BSON");
    let server_version = match version {
        mql::Version::V7_0 => ServerVersion::new(7, 0, 0),
        mql::Version::V8_0 => ServerVersion::new(8, 0, 0),
    };
    let store = MemoryStore::new(MemoryOptions { server_version, ..MemoryOptions::default() }).expect("a store");
    let backend = store.backend(&ClientConfig::default());
    let namespace = Namespace::new(database, "c");
    let collections = std::iter::once(("c", &case.documents))
        .chain(case.collections.iter().map(|(name, documents)| (name.as_str(), documents)));
    for (name, documents) in collections {
        if !documents.is_empty() {
            let documents = documents.iter().map(raw).collect();
            backend.insert_many(&Namespace::new(database, name), documents, true, None).await.expect("inserted");
        }
    }
    let spec_of = |spec: &Document| IndexSpec {
        keys: raw(spec.get_document("key").expect("a key pattern")),
        name: spec.get_str("name").ok().map(str::to_owned),
        unique: spec.get_bool("unique").ok(),
        sparse: spec.get_bool("sparse").ok(),
        partial_filter: spec.get_document("partialFilterExpression").ok().map(raw),
        hidden: spec.get_bool("hidden").ok(),
        collation: spec.get_document("collation").ok().map(raw),
        weights: spec.get_document("weights").ok().map(raw),
        default_language: spec.get_str("default_language").ok().map(str::to_owned),
        language_override: spec.get_str("language_override").ok().map(str::to_owned),
        ..IndexSpec::default()
    };
    backend.create_indexes(&namespace, case.indexes.iter().map(spec_of).collect()).await.expect("the indexes");
    for (collection, spec) in &case.other_indexes {
        backend
            .create_indexes(&Namespace::new(database, collection), vec![spec_of(spec)])
            .await
            .expect("the indexes of another collection");
    }
    // The request reads the view, when it has one.
    let namespace = match &case.view {
        Some(pipeline) => {
            let create = doc! {"create": "v", "viewOn": "c", "pipeline": pipeline.clone()};
            backend.command(database, raw(&create), None).await.expect("the view");
            Namespace::new(database, "v")
        }
        None => namespace,
    };
    let answer = |error: bsonic_core::Error| match error.code {
        Some(code) => Answer::Error { code, message: error.message.clone() },
        None => Answer::NotImplemented(error.message.clone()),
    };
    let documents_of = |page: bsonic_core::CursorPage| -> Vec<Document> {
        assert!(page.cursor.is_none(), "the first batch holds every document");
        batch_documents(&page.batch)
    };
    match &case.request {
        Request::Find(find) => {
            let request = FindRequest {
                filter: raw(&find.filter),
                projection: find.projection.as_ref().map(raw),
                sort: find.sort.as_ref().map(raw),
                skip: find.skip.map(|skip| u64::try_from(skip).expect("a skip of at least 0")),
                limit: find.limit,
                batch_size: Some(100_000),
                allow_disk_use: find.allow_disk_use,
                options: QueryOptions {
                    collation: find.collation.as_ref().map(raw),
                    hint: find.hint.as_ref().map(|hint| match hint {
                        Bson::String(name) => bsonic_core::backend::Hint::Name(name.clone()),
                        Bson::Document(keys) => bsonic_core::backend::Hint::Keys(raw(keys)),
                        other => panic!("a hint of {other}"),
                    }),
                    ..QueryOptions::default()
                },
                ..FindRequest::default()
            };
            // Documents of a view may fill a batch of 16 MiB: read the batches after it too.
            match backend.find(&namespace, request, None).await {
                Ok(page) => match every_batch(page).await {
                    Ok(documents) => Answer::Documents(documents),
                    Err(error) => answer(error),
                },
                Err(error) => answer(error),
            }
        }
        Request::Update(update) => {
            let change = match &update.update {
                Bson::Document(document) => Change::Document(raw(document)),
                Bson::Array(stages) => Change::Pipeline(
                    stages.iter().map(|stage| raw(stage.as_document().expect("a stage document"))).collect(),
                ),
                other => return Answer::NotImplemented(format!("an update of {other}")),
            };
            let request = UpdateRequest {
                filter: raw(&update.filter),
                update: change,
                many: update.multi,
                upsert: update.upsert,
                array_filters: update.array_filters.as_ref().map(|filters| filters.iter().map(raw).collect()),
                options: QueryOptions { collation: update.collation.as_ref().map(raw), ..QueryOptions::default() },
            };
            let result = backend.update(&namespace, request, None).await;
            let all = FindRequest {
                sort: Some(bson::rawdoc! {"_id": 1}),
                batch_size: Some(100_000),
                ..FindRequest::default()
            };
            let documents = documents_of(backend.find(&namespace, all, None).await.expect("the documents"));
            match result {
                Ok(output) => Answer::Updated {
                    matched: i64::try_from(output.matched_count).expect("a count"),
                    modified: i64::try_from(output.modified_count).expect("a count"),
                    upserted: output.upserted_id.map(|id| Bson::try_from(id).expect("an _id")),
                    documents,
                },
                // An error of the command (the lite parse of a pipeline) rather than of the statement.
                Err(error) if matches!(error.kind, bsonic_core::ErrorKind::Command) => answer(error),
                Err(error) => match error.code {
                    Some(code) => Answer::WriteError { code, message: error.message.clone(), documents },
                    None => Answer::NotImplemented(error.message.clone()),
                },
            }
        }
        Request::Aggregate { pipeline, collation, variables, allow_disk_use } => {
            let Some(stages) = pipeline.iter().map(|stage| stage.as_document().map(raw)).collect::<Option<Vec<_>>>()
            else {
                return Answer::NotImplemented("a stage that is not a document".to_owned());
            };
            let request = AggregateRequest {
                pipeline: stages,
                batch_size: Some(100_000),
                allow_disk_use: *allow_disk_use,
                let_vars: variables.as_ref().map(raw),
                options: QueryOptions { collation: collation.as_ref().map(raw), ..QueryOptions::default() },
                ..AggregateRequest::default()
            };
            match backend.aggregate(&namespace, request, None).await {
                Ok(page) => Answer::Documents(documents_of(page)),
                Err(error) => answer(error),
            }
        }
        Request::Distinct { key, query } => {
            let filter = match query {
                None => bson::RawDocumentBuf::new(),
                Some(Bson::Document(query)) => raw(query),
                Some(_) => return Answer::NotImplemented("a query that is not a document".to_owned()),
            };
            let Bson::String(key) = key else {
                return Answer::NotImplemented("a key that is not a string".to_owned());
            };
            let request =
                DistinctRequest { key: key.clone(), filter, max_time: None, options: QueryOptions::default() };
            match backend.distinct(&namespace, request, None).await {
                Ok(values) => {
                    let values = bson::Array::try_from(values.as_ref()).expect("the values");
                    Answer::Documents(vec![doc! {"values": values}])
                }
                Err(error) => answer(error),
            }
        }
    }
}

/// The documents of a batch.
fn batch_documents(batch: &bsonic_core::backend::Batch) -> Vec<Document> {
    batch
        .documents()
        .expect("a batch")
        .into_iter()
        .map(|value| value.expect("a value").as_document().expect("a document").try_into().expect("BSON"))
        .collect()
}

/// The documents of every batch of a cursor.
async fn every_batch(page: bsonic_core::CursorPage) -> Result<Vec<Document>, bsonic_core::Error> {
    let mut documents = batch_documents(&page.batch);
    if let Some(mut cursor) = page.cursor {
        while let Some(batch) = cursor.next_batch(None).await? {
            documents.extend(batch_documents(&batch));
        }
    }
    Ok(documents)
}

fn engine_distinct(
    documents: &[Document],
    key: &Bson,
    query: Option<&Bson>,
    options: &mql::Options,
) -> Result<Answer, mql::Error> {
    let command = match query {
        Some(query) => doc! {"distinct": "c", "key": key.clone(), "query": query.clone()},
        None => doc! {"distinct": "c", "key": key.clone()},
    };
    let (key, filter) = mql::distinct::Distinct::arguments((&command).into(), options.version)?;
    let parsed = mql::distinct::Distinct::parse(key, filter, options)?;
    let mut docs: Vec<mql::value::Doc<'_>> = documents.iter().map(Into::into).collect();
    if parsed.find().reads_id_index() {
        in_id_order(&mut docs);
    }
    let values = parsed.values(&docs)?;
    let values: Vec<Bson> = values.iter().map(mql::value::Value::to_bson).collect();
    Ok(Answer::Documents(vec![doc! {"values": values}]))
}

fn engine_aggregate(
    case: &Case,
    pipeline: &[Bson],
    variables: Option<&Document>,
    allow_disk_use: Option<bool>,
    options: &mql::Options,
    database: &str,
) -> Result<Answer, mql::Error> {
    let stages = pipeline.to_vec();
    let context = mql::expression::Context::default().allowing_disk_use(allow_disk_use != Some(false));
    let parsed = mql::pipeline::Pipeline::parse_with_variables(
        mql::value::Arr::Owned(&stages),
        variables.map(Into::into),
        database,
        options,
        &context,
    )?;
    let mut catalog: HashMap<String, Vec<Document>> = case.collections.iter().cloned().collect();
    catalog.insert("c".to_owned(), case.documents.clone());
    let mut docs: Vec<mql::value::Doc<'_>> = case.documents.iter().map(Into::into).collect();
    if parsed.reads_id_index() {
        in_id_order(&mut docs);
    }
    Ok(Answer::Documents(parsed.run(&docs, &catalog, &context)?))
}

/// The documents in the order of the index of `_id`, as the server reads them through it.
fn in_id_order(documents: &mut [mql::value::Doc<'_>]) {
    let simple = mql::collation::Collator::default();
    let null = mql::value::Value::Null;
    documents
        .sort_by(|a, b| mql::compare::compare(a.get("_id").unwrap_or(null), b.get("_id").unwrap_or(null), &simple));
}

fn engine_find(case: &Case, find: &Find, options: &mql::Options) -> Result<Answer, mql::Error> {
    let documents = &case.documents;
    if find.collation.is_some() {
        return Ok(Answer::NotImplemented("collations".to_owned()));
    }
    let spec = mql::find::FindSpec {
        filter: Some((&find.filter).into()),
        sort: find.sort.as_ref().map(Into::into),
        projection: find.projection.as_ref().map(Into::into),
        skip: find.skip.map(|skip| u64::try_from(skip).expect("a skip of at least 0")),
        limit: find.limit.map(|limit| u64::try_from(limit).expect("a limit of at least 0")),
    };
    let mut parsed = mql::find::Find::parse(spec, options)?;
    if find.allow_disk_use == Some(false) {
        parsed = parsed.without_disk_use();
    }
    let mut docs: Vec<mql::value::Doc<'_>> = documents.iter().map(Into::into).collect();
    if parsed.reads_id_index() {
        in_id_order(&mut docs);
    }
    // The server sorts in memory unless an index gives the order: that of `_id` for a sort by
    // `_id`, or of the case's indexes one whose first key is the sort's first path (the in-memory
    // MongoDB decides it in full); with a hint, the hinted one.
    let first = parsed.sort_pattern().first().map(|(path, _)| (*path).to_owned());
    let gives = |spec: &Document| {
        spec.get_document("key").ok().and_then(|key| key.keys().next()).is_some_and(|key| Some(key) == first.as_ref())
    };
    let indexed = match &find.hint {
        None => parsed.sorts_by_id() || case.indexes.iter().any(gives),
        Some(Bson::String(name)) if name == "_id_" => parsed.sorts_by_id(),
        Some(Bson::String(name)) => {
            case.indexes.iter().any(|spec| spec.get_str("name").ok() == Some(name.as_str()) && gives(spec))
        }
        Some(_) => false,
    };
    let version = options.version;
    let found =
        parsed.select_sorting(&docs, &|error| mql::find::executor_error(error, NAMESPACE, version), !indexed)?;
    let context = mql::expression::Context::default();
    let projected: Result<Vec<Document>, mql::Error> =
        found.into_iter().map(|index| parsed.project(docs[index], &context, NAMESPACE)).collect();
    Ok(Answer::Documents(projected?))
}

fn engine_update(documents: &[Document], update: &Update, options: &mql::Options) -> Answer {
    let failed = |error: mql::Error, mut documents: Vec<Document>| match error {
        mql::Error::Server { code, message } => {
            documents.sort_by(by_id);
            Answer::WriteError { code, message, documents }
        }
        mql::Error::NotImplemented { feature } => Answer::NotImplemented(feature),
    };
    let array_filters: Vec<mql::value::Doc<'_>> =
        update.array_filters.iter().flatten().map(mql::value::Doc::from).collect();
    // The server refuses the command when it nests too deep, before it reads any of it.
    // `run_on_server` sends the statement in the command, whose body is the root (drivers send
    // statements beside it, each a root of its own), with its fields in this order.
    let mut nesting = vec![
        ("updates.0.q".to_owned(), mql::value::Value::Document((&update.filter).into())),
        ("updates.0.u".to_owned(), (&update.update).into()),
    ];
    for (index, filter) in array_filters.iter().enumerate() {
        nesting.push((format!("updates.0.arrayFilters.{index}"), mql::value::Value::Document(*filter)));
    }
    for (field, value) in nesting {
        if let Err(error) = mql::depth::check_value(value, &field) {
            return Answer::from(error);
        }
    }
    // The lite parse of a pipeline's stages fails the command, not the statement.
    if let Err(error) = mql::update::Update::check_command((&update.update).into(), options) {
        return Answer::from(error);
    }
    let parsed = match mql::update::Update::parse((&update.update).into(), &array_filters, update.multi, options) {
        Ok(parsed) => parsed,
        Err(error) => return failed(error, documents.to_vec()),
    };
    if update.collation.is_some() {
        return Answer::NotImplemented("collations".to_owned());
    }
    let filter = if update.upsert {
        mql::filter::Filter::parse_upsert(&update.filter, options)
    } else {
        mql::filter::Filter::parse(&update.filter, options)
    };
    let filter = match filter {
        Ok(filter) => filter,
        Err(error) => return failed(error, documents.to_vec()),
    };
    let mut documents = documents.to_vec();
    let mut clock = mql::update::SystemClock::default();
    let (mut matched, mut modified) = (0, 0);
    for index in 0..documents.len() {
        match filter.matches(&documents[index]) {
            Ok(true) => {}
            Ok(false) => continue,
            Err(error) => return failed(error, documents),
        }
        matched += 1;
        match parsed.apply(&documents[index], &mut clock) {
            Ok(Some(updated)) => {
                documents[index] = updated;
                modified += 1;
            }
            Ok(None) => {}
            Err(error) => return failed(error, documents),
        }
        if !update.multi {
            break;
        }
    }
    let mut upserted = None;
    if matched == 0 && update.upsert {
        match parsed.upsert(&filter, &mut clock, || Bson::ObjectId(bson::oid::ObjectId::new())) {
            Ok(document) => {
                let id = document.get("_id").cloned().unwrap_or(Bson::Null);
                // The unique index on `_id`, which the backend keeps.
                let simple = mql::collation::Collator::simple();
                if documents.iter().any(|existing| {
                    existing
                        .get("_id")
                        .is_some_and(|other| mql::compare::compare(other.into(), (&id).into(), &simple).is_eq())
                }) {
                    let key = mql::display::document((&doc! {"_id": id}).into(), mql::display::Length::Short);
                    let message =
                        format!("E11000 duplicate key error collection: {NAMESPACE} index: _id_ dup key: {key}");
                    return failed(mql::Error::Server { code: 11000, message }, documents);
                }
                upserted = Some(id);
                documents.push(document);
            }
            Err(error) => return failed(error, documents),
        }
    }
    documents.sort_by(by_id);
    Answer::Updated { matched, modified, upserted, documents }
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
    let mut server = normalize(run_on_server(&target.database, case), case.unordered);
    let mut engine = normalize(run_on_engine(case, target.version, target.database.name()), case.unordered);
    let mut memory =
        case.memory.then(|| normalize(run_on_memory(case, target.version, target.database.name()), case.unordered));
    if case.any_order {
        for answer in [&mut server, &mut engine].into_iter().chain(memory.as_mut()) {
            if let Answer::Documents(documents) = answer {
                documents.sort_by_key(bytes);
            }
        }
    }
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
    for index in &case.indexes {
        let _ = writeln!(log, "index: {}", shell_document(index));
    }
    for (collection, index) in &case.other_indexes {
        let _ = writeln!(log, "index of {collection}: {}", shell_document(index));
    }
    if let Some(pipeline) = &case.view {
        let _ = writeln!(
            log,
            "view v of c: {}",
            shell(&Bson::Array(pipeline.iter().cloned().map(Bson::Document).collect()))
        );
    }
    let _ = writeln!(log, "{}", describe_request(&case.request));
    let _ = writeln!(log, "answer: {}", describe(&server));
    if case.refused {
        log.push_str("the engine refuses this on purpose\n");
    }
    let log = log.lines().map(shorten).collect::<Vec<_>>().join("\n") + "\n";
    let failure = if case.refused {
        match engine {
            Answer::NotImplemented(_) => None,
            other => Some(format!("the engine was to refuse this, and answered {}", describe(&other))),
        }
    } else if let Some(memory) = memory.as_ref().filter(|memory| !same(memory, &server, case.unordered)) {
        Some(format!(
            "{}\n  server: {}\n  in-memory MongoDB, with the indexes: {}",
            describe_request(&case.request),
            describe(&server),
            describe(memory)
        ))
    } else if same(&engine, &server, case.unordered) {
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

/// The longest line of the parity log: longer ones keep their start and say how long they were.
const LONGEST_LOG_LINE: usize = 2000;

fn shorten(line: &str) -> String {
    if line.chars().count() <= LONGEST_LOG_LINE {
        return line.to_owned();
    }
    let start: String = line.chars().take(LONGEST_LOG_LINE).collect();
    format!("{start} ... ({} characters in all)", line.chars().count())
}

/// A group of hand-written cases.
pub type Group = (&'static str, fn() -> Vec<Case>);

/// A group of generated cases: runs `cases` cases with the seed, and returns the description of
/// the smallest failing case.
pub type GeneratedGroup = (&'static str, fn(&Target, u32, u64) -> Result<(), String>);

fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|value| !value.is_empty())
}

/// A group of change stream cases, which need a replica set.
pub type StreamGroup = (&'static str, fn() -> Vec<crate::streams::StreamCase>);

/// Runs every group and exits with a failure if any case failed.
pub fn main(groups: &[Group], generated: &[GeneratedGroup], stream_groups: &[StreamGroup]) {
    // CI sets BSONIC_TEST_MQL_REQUIRED, so that a missing or other server fails rather than skips.
    let skip = |reason: String| {
        let message = format!(
            "mql_differential: skipped, {reason}: run `python scripts/mongodb.py run --server-version 8.0 --topology replset -- cargo test -p \
             bsonic-core --test mql_differential` (or --server-version 7.0)"
        );
        assert!(env("BSONIC_TEST_MQL_REQUIRED").is_none(), "{message}");
        eprintln!("{message}");
    };
    let Some(uri) = env("BSONIC_TEST_URI") else {
        skip("BSONIC_TEST_URI is not set".to_owned());
        return;
    };
    let selection: Vec<String> = std::env::args().skip(1).filter(|argument| !argument.starts_with('-')).collect();
    let selected = |name: &str| selection.is_empty() || selection.iter().any(|text| name.contains(text.as_str()));
    let server = Server::connect(&uri);
    let Some(version) = mql::Version::from_server_version(&server.version) else {
        skip(format!("mongod {} is not a release the engine follows (7.0 or 8.0)", server.version));
        return;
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

    // Change streams need a replica set: their groups are skipped on a standalone server.
    let hello = server.client.database("admin").run_command(doc! {"hello": 1}).run().expect("hello");
    if hello.contains_key("setName") {
        let stream_outcomes: Vec<(&'static str, Vec<Outcome>)> = std::thread::scope(|scope| {
            let handles: Vec<_> = stream_groups
                .iter()
                .map(|(group, cases)| {
                    let server = &server;
                    let selected = &selected;
                    scope.spawn(move || {
                        let database = server.database(group);
                        let outcomes = cases()
                            .iter()
                            .inspect(|case| {
                                assert!(
                                    case.name.starts_with(&format!("{group}/")),
                                    "{} is not named for its group",
                                    case.name
                                );
                            })
                            .filter(|case| selected(&case.name))
                            .map(|case| crate::streams::check(&server.client, &database, version, case))
                            .collect();
                        let _ = database.drop().run();
                        (*group, outcomes)
                    })
                })
                .collect();
            handles.into_iter().map(|handle| handle.join().expect("a group of streams panicked")).collect()
        });
        outcomes.extend(stream_outcomes);
    } else {
        let message = "mql_differential: the change stream cases skipped, the server is not a replica set: run \
                       `python scripts/mongodb.py run --topology replset --server-version 8.0 -- cargo test -p \
                       bsonic-core --test mql_differential`";
        assert!(env("BSONIC_TEST_MQL_REQUIRED").is_none(), "{message}");
        eprintln!("{message}");
    }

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
