//! Differential cases of change streams: each case opens a stream on a replica set and on the
//! in-memory MongoDB, makes the same writes, and the events (and errors) the two report must be
//! the same, but for what each deployment makes up: resume tokens, cluster times (numbered in
//! the order they first appear, so that events that share one still do), wall clock times and
//! session ids.
//!
//! They run on a replica set only (change streams need one): `python scripts/mongodb.py run
//! --topology replset -- cargo test -p bsonic-core --test mql_differential -- streams/`.

use std::collections::HashMap;
use std::fmt::Write as _;
use std::time::Duration;

use bson::{Bson, Document, doc};
use bsonic_core::mql;
use mongodb::error::ErrorKind;
use mongodb::options::{Acknowledgment, WriteConcern};
use mongodb::sync::{Client, ClientSession, Database};

use crate::harness::{Outcome, shell, shell_document};

/// What a stream watches.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Watch {
    /// The collection `c` of the case's database.
    Collection,
    /// The case's database.
    Database,
    /// The deployment (its events of the case's database only).
    Deployment,
}

/// A write of a case: commands on the case's database, alone or as one transaction.
#[derive(Clone, Debug)]
pub enum Step {
    Command(Document),
    /// `renameCollection` of a collection of the case's database to another name.
    Rename(&'static str, &'static str),
    Transaction(Vec<Document>),
    /// A transaction that is aborted after its commands.
    Aborted(Vec<Document>),
}

/// Where a second stream starts, after the first one read its events.
#[derive(Clone, Debug)]
pub enum Resume {
    /// `resumeAfter` the token of the first stream's event (by its index).
    After(usize),
    /// `startAfter` the token of the first stream's event.
    StartAfter(usize),
    /// `startAtOperationTime` the cluster time of the first stream's event.
    At(usize),
    /// `resumeAfter` the token of the first stream's last batch.
    AfterBatch,
    /// A `$changeStream` field given as it is (`resumeAfter: {_data: 1}`).
    Raw(Document),
    /// `resumeAfter` (or `startAfter`, `true`) the token of the first stream's event with its
    /// cluster time moved by seconds and increments: a token of another deployment, which this
    /// one does not have (the cluster time is the first part of every deployment's tokens).
    Moved { index: usize, seconds: i64, increments: i64, start_after: bool },
}

/// A case.
#[derive(Clone, Debug)]
pub struct StreamCase {
    pub name: String,
    pub watch: Watch,
    /// The collection a collection stream watches (`c`).
    pub collection: &'static str,
    /// The `$changeStream` options (`fullDocument`, `fullDocumentBeforeChange`).
    pub options: Document,
    pub pipeline: Vec<Document>,
    /// Commands run before the stream opens.
    pub setup: Vec<Step>,
    /// Writes made while it is open.
    pub steps: Vec<Step>,
    /// A second stream, after the first one read its events.
    pub resume: Option<Resume>,
    /// What the second stream watches, when not what the first does (and its collection).
    pub resume_on: Option<(Watch, &'static str)>,
    /// The events of each batch (none: the server's default).
    pub batch_size: Option<i32>,
    /// The in-memory MongoDB refuses it on purpose (`ErrorKind::Unsupported`).
    pub refused: bool,
}

/// A case of a stream on `c` that sees `steps`.
pub fn stream(name: impl Into<String>, steps: Vec<Step>) -> StreamCase {
    StreamCase {
        name: name.into(),
        watch: Watch::Collection,
        collection: "c",
        options: Document::new(),
        pipeline: Vec::new(),
        setup: vec![Step::Command(doc! {"create": "c"})],
        steps,
        resume: None,
        resume_on: None,
        batch_size: None,
        refused: false,
    }
}

impl StreamCase {
    pub fn watch(mut self, watch: Watch) -> Self {
        self.watch = watch;
        self
    }

    pub fn on(mut self, collection: &'static str) -> Self {
        self.collection = collection;
        self
    }

    pub fn options(mut self, options: Document) -> Self {
        self.options = options;
        self
    }

    pub fn pipeline(mut self, pipeline: Vec<Document>) -> Self {
        self.pipeline = pipeline;
        self
    }

    pub fn setup(mut self, setup: Vec<Step>) -> Self {
        self.setup = setup;
        self
    }

    pub fn resume(mut self, resume: Resume) -> Self {
        self.resume = Some(resume);
        self
    }

    /// The second stream watches `watch` (`collection` for a collection stream).
    pub fn resume_on(mut self, watch: Watch, collection: &'static str) -> Self {
        self.resume_on = Some((watch, collection));
        self
    }

    /// The case of the second stream: what it watches.
    fn resumed(&self) -> StreamCase {
        let mut case = self.clone();
        if let Some((watch, collection)) = self.resume_on {
            case.watch = watch;
            case.collection = collection;
        }
        case
    }

    pub fn batch_size(mut self, size: i32) -> Self {
        self.batch_size = Some(size);
        self
    }

    pub fn refused(mut self) -> Self {
        self.refused = true;
        self
    }
}

/// A command on the case's database.
pub fn command(command: Document) -> Step {
    Step::Command(command)
}

/// `insert` into `c`.
pub fn insert(documents: Vec<Document>) -> Step {
    Step::Command(doc! {"insert": "c", "documents": documents})
}

/// `update` of `c`, one statement.
pub fn update(filter: Document, update: impl Into<Bson>, multi: bool, upsert: bool) -> Step {
    Step::Command(
        doc! {"update": "c", "updates": [{"q": filter, "u": update.into(), "multi": multi, "upsert": upsert}]},
    )
}

/// `delete` from `c`.
pub fn delete(filter: Document, many: bool) -> Step {
    Step::Command(doc! {"delete": "c", "deletes": [{"q": filter, "limit": if many { 0 } else { 1 }}]})
}

/// What a stream reported: its events and errors, in order, each error as `{error: code,
/// message}`, and `{resumed: ...}` before the events of the second stream.
type Transcript = Vec<Bson>;

fn error_entry(code: i32, message: &str) -> Bson {
    Bson::Document(doc! {"error": code, "message": message})
}

// ---- the server ----------------------------------------------------------------------------------

fn majority() -> WriteConcern {
    WriteConcern::builder().w(Acknowledgment::Majority).build()
}

/// Runs a command, or the server's error.
fn server_command(database: &Database, command: Document) -> Result<Document, (i32, String)> {
    answer(database.run_command(command).run())
}

/// Runs a command of a stream: in its session, which its cursor belongs to.
fn stream_command(
    database: &Database,
    session: &mut ClientSession,
    command: Document,
) -> Result<Document, (i32, String)> {
    answer(database.run_command(command).session(session).run())
}

fn answer(reply: mongodb::error::Result<Document>) -> Result<Document, (i32, String)> {
    match reply {
        Ok(reply) => Ok(reply),
        Err(error) => match *error.kind {
            ErrorKind::Command(error) => Err((error.code, error.message)),
            _ => panic!("the server failed: {error}"),
        },
    }
}

/// The error of a write's reply (its first write error).
fn write_error(reply: &Document) -> Option<(i32, String)> {
    let first = reply.get_array("writeErrors").ok()?.first()?.as_document()?;
    Some((first.get_i32("code").unwrap_or(0), first.get_str("errmsg").unwrap_or("").to_owned()))
}

fn server_step(client: &Client, database: &Database, step: &Step) -> Option<(i32, String)> {
    match step {
        Step::Command(command) => {
            let mut command = command.clone();
            // Not on a command that does not write: a server refuses a write concern there (72).
            let reads = ["listCollections", "listIndexes", "count", "distinct"];
            let name = command.keys().next().map(String::as_str);
            if !matches!(name, Some("create" | "collMod" | "createIndexes"))
                && !name.is_some_and(|name| reads.contains(&name))
            {
                command.insert("writeConcern", doc! {"w": "majority"});
            }
            match server_command(database, command) {
                Ok(reply) => write_error(&reply),
                Err(error) => Some(error),
            }
        }
        Step::Rename(from, to) => {
            let name = database.name();
            let command = doc! {
                "renameCollection": format!("{name}.{from}"),
                "to": format!("{name}.{to}"),
                "writeConcern": {"w": "majority"},
            };
            server_command(&client.database("admin"), command).err()
        }
        Step::Transaction(commands) | Step::Aborted(commands) => {
            let mut session = client.start_session().run().expect("a session");
            session.start_transaction().write_concern(majority()).run().expect("a transaction");
            for command in commands {
                match database.run_command(command.clone()).session(&mut session).run() {
                    Ok(reply) => {
                        if let Some(error) = write_error(&reply) {
                            return Some(error);
                        }
                    }
                    Err(error) => match *error.kind {
                        ErrorKind::Command(error) => return Some((error.code, error.message)),
                        _ => panic!("the server failed: {error}"),
                    },
                }
            }
            if matches!(step, Step::Aborted(_)) {
                session.abort_transaction().run().expect("an abort");
            } else {
                session.commit_transaction().run().expect("a commit");
            }
            None
        }
    }
}

/// The `$changeStream` stage and the stages after it.
fn stages(case: &StreamCase, start: Option<(&str, Bson)>) -> Vec<Document> {
    let mut spec = case.options.clone();
    if let Some((name, value)) = start {
        spec.insert(name, value);
    }
    if case.watch == Watch::Deployment {
        spec.insert("allChangesForCluster", true);
    }
    let mut stages = vec![doc! {"$changeStream": spec}];
    stages.extend(case.pipeline.iter().cloned());
    stages
}

/// What a stream read: its events, the token of its last batch, and the error that ended it.
#[derive(Default)]
struct Read {
    events: Vec<Document>,
    /// How many events each batch that had any held.
    batches: Vec<usize>,
    token: Option<Document>,
    error: Option<(i32, String)>,
}

impl Read {
    fn push_batch(&mut self, events: impl IntoIterator<Item = Document>) -> bool {
        let before = self.events.len();
        self.events.extend(events);
        let count = self.events.len() - before;
        if count > 0 {
            self.batches.push(count);
        }
        count > 0
    }

    /// Its batches (`{batch: count}`), events and error.
    fn transcribe(&self, transcript: &mut Transcript) {
        let mut events = self.events.iter();
        for count in &self.batches {
            transcript.push(Bson::Document(doc! {"batch": *count as i64}));
            transcript.extend(events.by_ref().take(*count).cloned().map(Bson::Document));
        }
        if let Some((code, message)) = &self.error {
            transcript.push(error_entry(*code, message));
        }
    }
}

fn server_open(
    session: &mut ClientSession,
    database: &Database,
    admin: &Database,
    case: &StreamCase,
    start: Option<(&str, Bson)>,
) -> Result<(i64, Read), (i32, String)> {
    let target = match case.watch {
        Watch::Collection => Bson::String(case.collection.to_owned()),
        _ => Bson::Int32(1),
    };
    let mut cursor = doc! {};
    if let Some(size) = case.batch_size {
        cursor.insert("batchSize", size);
    }
    let mut pipeline = stages(case, start);
    if case.watch == Watch::Deployment {
        pipeline.insert(1, doc! {"$match": {"ns.db": database.name()}});
    }
    let command = doc! {"aggregate": target, "pipeline": pipeline, "cursor": cursor};
    let on = if case.watch == Watch::Deployment { admin } else { database };
    let reply = stream_command(on, session, command)?;
    let cursor = reply.get_document("cursor").expect("a cursor");
    let events = cursor.get_array("firstBatch").expect("a first batch");
    let mut read = Read { token: cursor.get_document("postBatchResumeToken").ok().cloned(), ..Read::default() };
    read.push_batch(events.iter().filter_map(|event| event.as_document().cloned()));
    Ok((cursor.get_i64("id").unwrap_or(0), read))
}

/// Reads the events that are there: `getMore`s until one comes back empty or the cursor ends.
fn server_read(
    session: &mut ClientSession,
    on: &Database,
    collection: &str,
    mut id: i64,
    case: &StreamCase,
    read: &mut Read,
) {
    while id != 0 {
        let mut command = doc! {"getMore": id, "collection": collection, "maxTimeMS": 300};
        if let Some(size) = case.batch_size {
            command.insert("batchSize", size);
        }
        match stream_command(on, session, command) {
            Ok(reply) => {
                let cursor = reply.get_document("cursor").expect("a cursor");
                let batch = cursor.get_array("nextBatch").expect("a batch");
                read.token = cursor.get_document("postBatchResumeToken").ok().cloned().or(read.token.take());
                id = cursor.get_i64("id").unwrap_or(0);
                if !read.push_batch(batch.iter().filter_map(|event| event.as_document().cloned())) {
                    break;
                }
            }
            Err(error) => {
                read.error = Some(error);
                return;
            }
        }
    }
    if id != 0 {
        let _ = server_command(on, doc! {"killCursors": collection, "cursors": [id]});
    }
}

/// Runs a case on the server.
pub fn run_on_server(client: &Client, database: &Database, case: &StreamCase) -> Transcript {
    database.drop().run().expect("the case's database dropped");
    let admin = client.database("admin");
    let mut transcript = Transcript::new();
    for step in &case.setup {
        if let Some((code, message)) = server_step(client, database, step) {
            panic!("{}: the setup failed: {code} {message}", case.name);
        }
    }
    let on = if case.watch == Watch::Deployment { &admin } else { database };
    let collection = if case.watch == Watch::Collection { case.collection } else { "$cmd.aggregate" };
    let mut session = client.start_session().run().expect("a session");
    let (id, mut read) = match server_open(&mut session, database, &admin, case, None) {
        Ok(opened) => opened,
        Err((code, message)) => return vec![error_entry(code, &message)],
    };
    for step in &case.steps {
        if server_step(client, database, step).is_some() {
            transcript.push(Bson::Document(doc! {"stepFailed": describe_step(step)}));
        }
    }
    server_read(&mut session, on, collection, id, case, &mut read);
    read.transcribe(&mut transcript);
    if let Some(resume) = &case.resume {
        transcript.push(Bson::Document(doc! {"resumed": format!("{resume:?}")}));
        let Some(start) = start_of(resume, &read) else {
            transcript.push(Bson::Document(doc! {"missing": "the first stream had no such event"}));
            return transcript;
        };
        let second = case.resumed();
        let on = if second.watch == Watch::Deployment { &admin } else { database };
        let collection = if second.watch == Watch::Collection { second.collection } else { "$cmd.aggregate" };
        match server_open(&mut session, database, &admin, &second, Some((start.0, start.1))) {
            Ok((id, mut again)) => {
                server_read(&mut session, on, collection, id, &second, &mut again);
                again.transcribe(&mut transcript);
            }
            Err((code, message)) => transcript.push(error_entry(code, &message)),
        }
    }
    let _ = database.drop().run();
    transcript
}

/// The start of the second stream.
fn start_of(resume: &Resume, read: &Read) -> Option<(&'static str, Bson)> {
    let event = |index: usize| read.events.get(index);
    Some(match resume {
        Resume::After(index) => ("resumeAfter", event(*index)?.get("_id")?.clone()),
        Resume::StartAfter(index) => ("startAfter", event(*index)?.get("_id")?.clone()),
        Resume::At(index) => ("startAtOperationTime", event(*index)?.get("clusterTime")?.clone()),
        Resume::AfterBatch => ("resumeAfter", Bson::Document(read.token.clone()?)),
        Resume::Moved { index, seconds, increments, start_after } => {
            let name = if *start_after { "startAfter" } else { "resumeAfter" };
            (
                name,
                moved(event(*index)?.get_document("_id").ok()?, |(time, increment)| {
                    ((i64::from(time) + seconds) as u32, (i64::from(increment) + increments) as u32)
                })?,
            )
        }
        Resume::Raw(spec) => {
            let (name, value) = spec.iter().next()?;
            let name: &'static str = match name.as_str() {
                "resumeAfter" => "resumeAfter",
                "startAfter" => "startAfter",
                _ => "startAtOperationTime",
            };
            (name, value.clone())
        }
    })
}

/// A token with its cluster time (the 8 bytes after `82` at the start of its `_data`) changed.
fn moved(token: &Document, change: impl Fn((u32, u32)) -> (u32, u32)) -> Option<Bson> {
    let data = token.get_str("_data").ok()?;
    let time = u32::from_str_radix(data.get(2..10)?, 16).ok()?;
    let increment = u32::from_str_radix(data.get(10..18)?, 16).ok()?;
    let (time, increment) = change((time, increment));
    Some(Bson::Document(doc! {"_data": format!("82{time:08X}{increment:08X}{}", data.get(18..)?)}))
}

// ---- the in-memory MongoDB ---------------------------------------------------------------------

/// Runs a case on the in-memory MongoDB of the release.
pub fn run_on_memory(case: &StreamCase, version: mql::Version, database: &str) -> Transcript {
    let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build().expect("a runtime");
    runtime.block_on(memory_transcript(case, version, database))
}

type Raw = bson::RawDocumentBuf;

fn raw(document: &Document) -> Raw {
    Raw::try_from(document).expect("raw BSON")
}

fn memory_error(error: &bsonic_core::Error) -> (i32, String) {
    // A refused insert: its first write error.
    if let bsonic_core::ErrorKind::BulkWrite { write_errors, .. } = &error.kind
        && let Some(first) = write_errors.first()
    {
        return (first.code.unwrap_or(-1), first.message.clone());
    }
    (error.code.unwrap_or(-1), error.message.clone())
}

async fn memory_step(
    backend: &bsonic_core::backend::memory::MemoryBackend,
    database: &str,
    command: &Document,
    session: Option<&mut dyn bsonic_core::backend::SessionPort>,
) -> Option<(i32, String)> {
    use bsonic_core::Namespace;
    use bsonic_core::backend::{Backend, DeleteRequest, FindAndModifyRequest, Modification, Update, UpdateRequest};

    let (name, target) = command.iter().next().expect("a command");
    let namespace = Namespace::new(database, target.as_str().unwrap_or_default());
    let change = |value: &Bson| match value {
        Bson::Array(stages) => Update::Pipeline(stages.iter().filter_map(Bson::as_document).map(raw).collect()),
        Bson::Document(document) => Update::Document(raw(document)),
        other => panic!("an update of {other}"),
    };
    let result = match name.as_str() {
        "insert" => {
            let documents = command.get_array("documents").expect("documents");
            let documents = documents.iter().filter_map(Bson::as_document).map(raw).collect();
            let ordered = command.get_bool("ordered").unwrap_or(true);
            backend.insert_many(&namespace, documents, ordered, session).await.map(drop)
        }
        "update" => {
            let statement = command.get_array("updates").expect("updates")[0].as_document().expect("a statement");
            let request = UpdateRequest {
                filter: raw(statement.get_document("q").expect("q")),
                update: change(statement.get("u").expect("u")),
                many: statement.get_bool("multi").unwrap_or(false),
                upsert: statement.get_bool("upsert").unwrap_or(false),
                array_filters: None,
                options: Default::default(),
            };
            backend.update(&namespace, request, session).await.map(drop)
        }
        "delete" => {
            let statement = command.get_array("deletes").expect("deletes")[0].as_document().expect("a statement");
            let request = DeleteRequest {
                filter: raw(statement.get_document("q").expect("q")),
                many: statement.get_i32("limit").unwrap_or(0) == 0,
                options: Default::default(),
            };
            backend.delete(&namespace, request, session).await.map(drop)
        }
        "findAndModify" => {
            let modification = if command.get_bool("remove").unwrap_or(false) {
                Modification::Delete
            } else {
                match command.get("update").expect("an update") {
                    Bson::Document(document) if !document.keys().next().is_some_and(|key| key.starts_with('$')) => {
                        Modification::Replace(raw(document))
                    }
                    other => Modification::Update { update: change(other), array_filters: None },
                }
            };
            let request = FindAndModifyRequest {
                filter: raw(command.get_document("query").unwrap_or(&Document::new())),
                modification,
                sort: None,
                projection: None,
                upsert: command.get_bool("upsert").unwrap_or(false),
                return_after: command.get_bool("new").unwrap_or(false),
                max_time: None,
                options: Default::default(),
            };
            backend.find_and_modify(&namespace, request, session).await.map(drop)
        }
        "createIndexes" => {
            let specs = command.get_array("indexes").expect("indexes").iter().filter_map(Bson::as_document);
            let specs = specs.map(index_spec).collect();
            backend.create_indexes(&namespace, specs).await.map(drop)
        }
        "dropIndexes" => match command.get("index").expect("an index") {
            Bson::Array(names) => {
                let mut dropped = Ok(());
                for name in names.iter().filter_map(Bson::as_str) {
                    dropped = backend.drop_index(&namespace, name).await;
                    if dropped.is_err() {
                        break;
                    }
                }
                dropped
            }
            Bson::String(name) => backend.drop_index(&namespace, name).await,
            other => panic!("dropIndexes of {other}"),
        },
        _ => backend.command(database, raw(command), session).await.map(drop),
    };
    result.err().map(|error| memory_error(&error))
}

/// The index of a `createIndexes` command's `indexes`, as bsonic's `create_indexes()` takes it.
fn index_spec(index: &Document) -> bsonic_core::backend::IndexSpec {
    let string = |key: &str| index.get_str(key).ok().map(str::to_owned);
    let seconds = |value: &Bson| match value {
        Bson::Int32(seconds) => Duration::from_secs(*seconds as u64),
        Bson::Int64(seconds) => Duration::from_secs(*seconds as u64),
        other => panic!("expireAfterSeconds of {other}"),
    };
    bsonic_core::backend::IndexSpec {
        keys: raw(index.get_document("key").expect("a key")),
        name: string("name"),
        unique: index.get_bool("unique").ok(),
        sparse: index.get_bool("sparse").ok(),
        expire_after: index.get("expireAfterSeconds").map(seconds),
        partial_filter: index.get_document("partialFilterExpression").ok().map(raw),
        hidden: index.get_bool("hidden").ok(),
        collation: None,
        weights: index.get_document("weights").ok().map(raw),
        default_language: string("default_language"),
        language_override: string("language_override"),
    }
}

async fn memory_open(
    backend: &bsonic_core::backend::memory::MemoryBackend,
    database: &str,
    case: &StreamCase,
    start: Option<(&str, Bson)>,
) -> Result<(Box<dyn bsonic_core::backend::ChangeStreamPort>, Read), (i32, String)> {
    use bsonic_core::Namespace;
    use bsonic_core::backend::{
        Backend, FullDocument, FullDocumentBeforeChange, StartPoint, WatchRequest, WatchTarget,
    };

    let target = match case.watch {
        Watch::Collection => WatchTarget::Collection(Namespace::new(database, case.collection)),
        Watch::Database => WatchTarget::Database(database.to_owned()),
        Watch::Deployment => WatchTarget::Deployment,
    };
    let mut pipeline: Vec<Raw> = case.pipeline.iter().map(raw).collect();
    if case.watch == Watch::Deployment {
        pipeline.insert(0, raw(&doc! {"$match": {"ns.db": database}}));
    }
    let full_document = match case.options.get_str("fullDocument").unwrap_or("default") {
        "updateLookup" => FullDocument::UpdateLookup,
        "whenAvailable" => FullDocument::WhenAvailable,
        "required" => FullDocument::Required,
        _ => FullDocument::Default,
    };
    let full_document_before_change = match case.options.get_str("fullDocumentBeforeChange").unwrap_or("off") {
        "whenAvailable" => FullDocumentBeforeChange::WhenAvailable,
        "required" => FullDocumentBeforeChange::Required,
        _ => FullDocumentBeforeChange::Off,
    };
    let token = |value: Bson| match value {
        Bson::Document(document) => raw(&document),
        other => raw(&doc! {"_data": other}),
    };
    let start = start.map(|(name, value)| match name {
        "resumeAfter" => StartPoint::ResumeAfter(token(value)),
        "startAfter" => StartPoint::StartAfter(token(value)),
        _ => StartPoint::OperationTime(value.as_timestamp().expect("a cluster time")),
    });
    let request = WatchRequest {
        pipeline,
        full_document,
        full_document_before_change,
        start,
        batch_size: case.batch_size.map(|size| size as u32),
        max_await_time: Some(Duration::from_millis(20)),
        show_expanded_events: case.options.get_bool("showExpandedEvents").ok(),
        ..WatchRequest::default()
    };
    let mut port = backend.watch(target, request).await.map_err(|error| memory_error(&error))?;
    let mut read = Read::default();
    take(&mut read, port.next_batch().await);
    Ok((port, read))
}

/// Takes in a batch; whether it had events.
fn take(read: &mut Read, batch: bsonic_core::Result<Option<bsonic_core::backend::ChangeBatch>>) -> bool {
    match batch {
        Ok(Some(batch)) => {
            let events = batch.batch.documents().expect("a batch");
            if let Some(token) = batch.resume_token {
                read.token = Some(Document::try_from(token.as_ref()).expect("a token"));
            }
            read.push_batch(events.into_iter().map(|event| {
                let event = event.expect("an event").as_document().expect("a document");
                Document::try_from(event).expect("an event of valid BSON")
            }))
        }
        Ok(None) => false,
        Err(error) => {
            read.error = Some(memory_error(&error));
            false
        }
    }
}

async fn memory_read(port: &mut Box<dyn bsonic_core::backend::ChangeStreamPort>, read: &mut Read) {
    while read.error.is_none() && !port.is_exhausted() && take(read, port.next_batch().await) {}
}

async fn memory_transcript(case: &StreamCase, version: mql::Version, database: &str) -> Transcript {
    use bsonic_core::backend::memory::{MemoryOptions, MemoryStore};
    use bsonic_core::{ClientConfig, ServerVersion};

    let server_version = match version {
        mql::Version::V7_0 => ServerVersion::new(7, 0, 0),
        mql::Version::V8_0 => ServerVersion::new(8, 0, 0),
    };
    let store = MemoryStore::new(MemoryOptions { server_version, ..MemoryOptions::default() }).expect("a store");
    let backend = store.backend(&ClientConfig::default());
    let mut transcript = Transcript::new();
    for step in &case.setup {
        if let Some((code, message)) = memory_run(&backend, database, step).await {
            panic!("{}: the setup failed on the in-memory MongoDB: {code} {message}", case.name);
        }
    }
    let (mut port, mut read) = match memory_open(&backend, database, case, None).await {
        Ok(opened) => opened,
        Err((code, message)) => return vec![error_entry(code, &message)],
    };
    for step in &case.steps {
        match memory_run(&backend, database, step).await {
            // What the in-memory MongoDB does not implement.
            Some((-1, message)) => transcript.push(error_entry(-1, &message)),
            Some(_) => transcript.push(Bson::Document(doc! {"stepFailed": describe_step(step)})),
            None => {}
        }
    }
    memory_read(&mut port, &mut read).await;
    drop(port);
    read.transcribe(&mut transcript);
    if let Some(resume) = &case.resume {
        transcript.push(Bson::Document(doc! {"resumed": format!("{resume:?}")}));
        let Some(start) = start_of(resume, &read) else {
            transcript.push(Bson::Document(doc! {"missing": "the first stream had no such event"}));
            return transcript;
        };
        match memory_open(&backend, database, &case.resumed(), Some(start)).await {
            Ok((mut port, mut again)) => {
                memory_read(&mut port, &mut again).await;
                again.transcribe(&mut transcript);
            }
            Err((code, message)) => transcript.push(error_entry(code, &message)),
        }
    }
    transcript
}

async fn memory_run(
    backend: &bsonic_core::backend::memory::MemoryBackend,
    database: &str,
    step: &Step,
) -> Option<(i32, String)> {
    use bsonic_core::backend::{Backend, SessionOptions, TransactionOptions};
    match step {
        Step::Command(command) => memory_step(backend, database, command, None).await,
        Step::Rename(from, to) => {
            let command = bson::rawdoc! {
                "renameCollection": format!("{database}.{from}"),
                "to": format!("{database}.{to}"),
            };
            backend.command("admin", command, None).await.err().map(|error| memory_error(&error))
        }
        Step::Transaction(commands) | Step::Aborted(commands) => {
            let mut session = backend.start_session(SessionOptions::default()).await.expect("a session");
            session.start_transaction(TransactionOptions::default()).await.expect("a transaction");
            for command in commands {
                if let Some(error) = memory_step(backend, database, command, Some(session.as_mut())).await {
                    return Some(error);
                }
            }
            if matches!(step, Step::Aborted(_)) {
                session.abort_transaction().await.expect("an abort");
            } else {
                session.commit_transaction().await.expect("a commit");
            }
            None
        }
    }
}

// ---- comparing ----------------------------------------------------------------------------------

/// Whether two transcripts are the same byte for byte: events in the same field order (`==` of
/// documents leaves their order out).
fn same_transcript(a: &Transcript, b: &Transcript) -> bool {
    let bytes = |entry: &Bson| doc! {"entry": entry.clone()}.to_vec().expect("an entry encodes");
    a.len() == b.len() && a.iter().zip(b).all(|(a, b)| bytes(a) == bytes(b))
}

/// What each deployment makes up, replaced: tokens, cluster times and collection UUIDs (numbered
/// by first appearance), wall clock times, transactions (their session id and number, numbered by
/// transaction: a server's driver hands a later transaction the session of an earlier one or a
/// new one, depending on when the abort of the earlier one returned it); and the drops of a
/// database's collections, which a server logs in no fixed order, sorted.
fn normalize(transcript: Transcript) -> Transcript {
    let mut times: HashMap<(u32, u32), u32> = HashMap::new();
    let mut transactions: HashMap<(Vec<u8>, i64), i64> = HashMap::new();
    let mut collections: HashMap<Vec<u8>, u8> = HashMap::new();
    // A collection's UUID, numbered by first appearance: the same collection keeps its number,
    // one created again gets another.
    let mut collection = |value: Option<&mut Bson>| {
        if let Some(Bson::Binary(uuid)) = value {
            let next = collections.len() as u8 + 1;
            let number = *collections.entry(uuid.bytes.clone()).or_insert(next);
            uuid.bytes = vec![number; 16];
        }
    };
    let sizes = fancy_regex::Regex::new(r"\d+ \(0x[0-9A-Fa-f]+\)").expect("a valid pattern");
    // The server cuts long strings in messages short (`"8263...5F..."`).
    let tokens = fancy_regex::Regex::new(r#"_data: "[0-9A-Fa-f]+(\.\.\.)?""#).expect("a valid pattern");
    let transaction_numbers = fancy_regex::Regex::new(r"txnNumber: \d+").expect("a valid pattern");
    let timestamps = fancy_regex::Regex::new(r"Timestamp\((\d+), (\d+)\)").expect("a valid pattern");
    let object_ids = fancy_regex::Regex::new(r"ObjectId\('[0-9a-f]{24}'\)").expect("a valid pattern");
    let mut out: Transcript = transcript
        .into_iter()
        .map(|entry| {
            let Bson::Document(mut entry) = entry else { return entry };
            if let Ok(message) = entry.get_str("message") {
                let message = tokens.replace_all(message, r#"_data: "…""#);
                let message = timestamps.replace_all(&message, "Timestamp(…)");
                let message = object_ids.replace_all(&message, "ObjectId(…)");
                let message = sizes.replace_all(&message, "<size>");
                let message = transaction_numbers.replace_all(&message, "txnNumber: …").into_owned();
                entry.insert("message", message);
                return Bson::Document(entry);
            }
            if entry.contains_key("_id") {
                entry.insert("_id", doc! {"_data": "…"});
            }
            if let Ok(time) = entry.get_timestamp("clusterTime") {
                let next = times.len() as u32 + 1;
                let number = *times.entry((time.time, time.increment)).or_insert(next);
                entry.insert("clusterTime", bson::Timestamp { time: number, increment: 0 });
            }
            if let Ok(number) = entry.get_i64("txnNumber") {
                let session = match entry.get_document("lsid").ok().and_then(|lsid| lsid.get("id")) {
                    Some(Bson::Binary(id)) => id.bytes.clone(),
                    _ => Vec::new(),
                };
                let next = transactions.len() as i64 + 1;
                let transaction = *transactions.entry((session, number)).or_insert(next);
                entry.insert("txnNumber", transaction);
                if let Ok(lsid) = entry.get_document_mut("lsid") {
                    let id = vec![u8::try_from(transaction).unwrap_or(u8::MAX); 16];
                    lsid.insert("id", bson::Binary { subtype: bson::spec::BinarySubtype::Uuid, bytes: id });
                }
            }
            if entry.contains_key("wallTime") {
                entry.insert("wallTime", bson::DateTime::from_millis(0));
            }
            collection(entry.get_mut("collectionUUID"));
            if let Ok(before) = entry.get_document_mut("stateBeforeChange")
                && let Ok(options) = before.get_document_mut("collectionOptions")
            {
                collection(options.get_mut("uuid"));
            }
            Bson::Document(shorten(entry))
        })
        .collect();
    // Runs of drops of one database's collections, sorted by name.
    let is_drop =
        |entry: &Bson| entry.as_document().and_then(|event| event.get_str("operationType").ok()) == Some("drop");
    let mut start = 0;
    while start < out.len() {
        if !is_drop(&out[start]) {
            start += 1;
            continue;
        }
        let end = (start..out.len()).find(|index| !is_drop(&out[*index])).unwrap_or(out.len());
        let times: Vec<Option<Bson>> = out[start..end]
            .iter()
            .map(|entry| entry.as_document().and_then(|event| event.get("clusterTime")).cloned())
            .collect();
        out[start..end].sort_by_key(|entry| entry.as_document().and_then(|event| event.get("ns")).map(shell));
        for (entry, time) in out[start..end].iter_mut().zip(times) {
            if let (Bson::Document(event), Some(time)) = (entry, time) {
                event.insert("clusterTime", time);
            }
        }
        start = end;
    }
    out
}

/// Strings longer than 100 characters, as their start and length (large events hold megabytes),
/// and dates of this century, which `$currentDate` made, as one.
fn shorten(document: Document) -> Document {
    fn value(field: Bson) -> Bson {
        match field {
            Bson::DateTime(date) if date.timestamp_millis() > 1_577_836_800_000 => {
                Bson::DateTime(bson::DateTime::from_millis(4_102_444_800_000))
            }
            Bson::String(text) if text.len() > 100 => {
                Bson::String(format!("{}… ({} bytes)", text.chars().take(20).collect::<String>(), text.len()))
            }
            Bson::Document(document) => Bson::Document(shorten(document)),
            Bson::Array(values) => Bson::Array(values.into_iter().map(value).collect()),
            other => other,
        }
    }
    document.into_iter().map(|(key, field)| (key, value(field))).collect()
}

/// An entry of a transcript, an error with its whole message.
fn describe_entry(entry: &Bson) -> String {
    match entry.as_document().map(|entry| (entry.get_i32("error"), entry.get_str("message"))) {
        Some((Ok(code), Ok(message))) => format!("error {code}: {message}"),
        _ => shell(entry),
    }
}

fn describe_step(step: &Step) -> String {
    match step {
        Step::Command(command) => shell(&Bson::Document(shorten(command.clone()))),
        Step::Rename(from, to) => format!("renameCollection {from} to {to}"),
        Step::Transaction(commands) => {
            format!("transaction [{}]", commands.iter().map(shell_document).collect::<Vec<_>>().join(", "))
        }
        Step::Aborted(commands) => {
            format!("aborted transaction [{}]", commands.iter().map(shell_document).collect::<Vec<_>>().join(", "))
        }
    }
}

/// Runs a case on both and compares.
pub fn check(client: &Client, database: &Database, version: mql::Version, case: &StreamCase) -> Outcome {
    let server = normalize(run_on_server(client, database, case));
    let memory = normalize(run_on_memory(case, version, database.name()));
    let mut log = format!("### {}\n", case.name);
    for step in &case.setup {
        let _ = writeln!(log, "setup: {}", describe_step(step));
    }
    let watched = match case.watch {
        Watch::Collection => "collection",
        Watch::Database => "database",
        Watch::Deployment => "deployment",
    };
    let _ = writeln!(
        log,
        "watch: {watched} {}",
        shell(&Bson::Array(stages(case, None).into_iter().map(Bson::Document).collect()))
    );
    if let Some(size) = case.batch_size {
        let _ = writeln!(log, "batchSize: {size}");
    }
    for step in &case.steps {
        let _ = writeln!(log, "step: {}", describe_step(step));
    }
    if let Some(resume) = &case.resume {
        let _ = writeln!(log, "then: {resume:?}");
    }
    for entry in &server {
        let _ = writeln!(log, "event: {}", describe_entry(entry));
    }
    if case.refused {
        log.push_str("the in-memory MongoDB refuses this on purpose\n");
    }
    let unsupported =
        memory.iter().any(|entry| entry.as_document().is_some_and(|entry| entry.get_i32("error").ok() == Some(-1)));
    let differs = if case.refused { !unsupported } else { !same_transcript(&server, &memory) };
    let failure = differs.then(|| {
        let mut text = String::from("server:\n");
        for entry in &server {
            let _ = writeln!(text, "    {}", describe_entry(entry));
        }
        text.push_str("  in-memory MongoDB:\n");
        for entry in &memory {
            let _ = writeln!(text, "    {}", describe_entry(entry));
        }
        text
    });
    Outcome { name: case.name.clone(), log, failure }
}

// ---- the cases ------------------------------------------------------------------------------------

/// An insert of a document of 6 MiB, then an update that adds 5.5 MiB to it: its event, with the
/// document, is larger than 16 MiB.
fn large() -> Vec<Step> {
    vec![
        insert(vec![doc! {"_id": 1, "a": "x".repeat(6 << 20)}]),
        update(doc! {"_id": 1}, doc! {"$set": {"b": "y".repeat(11 << 19)}}, false, false),
    ]
}

/// The cases of change streams.
pub fn cases() -> Vec<StreamCase> {
    let images = || command(doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": true}});
    let mut cases = vec![
        stream(
            "stream/insert, update, replace and delete",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1, "b": {"x": 1}}, doc! {"_id": 2}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                update(doc! {"_id": 1}, doc! {"z": 1}, false, false),
                delete(doc! {"_id": 1}, false),
            ],
        ),
        stream(
            "stream/an update that changes nothing is no event",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 1}}, false, false),
                update(doc! {"_id": 2}, doc! {"$set": {"a": 1}}, false, false),
                delete(doc! {"_id": 2}, false),
            ],
        ),
        stream(
            "stream/update descriptions of operators",
            vec![
                insert(vec![doc! {"_id": 1, "a": {"b": 1, "c": [1, 2, 3]}, "d": [{"e": 1}, {"e": 2}], "f": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a.b": 2, "g": {"h": 1}}, "$unset": {"f": ""}}, false, false),
                update(doc! {"_id": 1}, doc! {"$push": {"a.c": 4}}, false, false),
                update(doc! {"_id": 1}, doc! {"$pop": {"a.c": 1}}, false, false),
                update(doc! {"_id": 1}, doc! {"$pull": {"a.c": 1}}, false, false),
                update(doc! {"_id": 1}, doc! {"$inc": {"d.1.e": 5}}, false, false),
                update(doc! {"_id": 1}, doc! {"$set": {"d.5": 1}}, false, false),
                update(doc! {"_id": 1}, doc! {"$rename": {"g": "i"}}, false, false),
                update(doc! {"_id": 1}, doc! {"$currentDate": {"j": {"$type": "date"}}}, false, false),
            ],
        ),
        stream(
            "stream/update descriptions of pipeline updates",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1, "b": [1, 2, 3], "c": {"d": 1, "e": 2}}]),
                update(doc! {"_id": 1}, vec![doc! {"$set": {"a": 2, "c.d": 5}}], false, false),
                update(doc! {"_id": 1}, vec![doc! {"$set": {"b": {"$slice": ["$b", 2]}}}], false, false),
                update(doc! {"_id": 1}, vec![doc! {"$unset": ["c"]}], false, false),
                update(doc! {"_id": 1}, vec![doc! {"$replaceWith": {"_id": 1, "z": 1}}], false, false),
            ],
        ),
        stream(
            "stream/updateMany and deleteMany",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}, doc! {"_id": 2, "a": 1}, doc! {"_id": 3, "a": 2}]),
                update(doc! {"a": 1}, doc! {"$inc": {"n": 1}}, true, false),
                delete(doc! {"a": 1}, true),
            ],
        ),
        stream(
            "stream/a delete of many documents deletes them in batches of 10",
            vec![delete(doc! {"a": 1}, true)],
        )
        .setup(vec![
            command(doc! {"create": "c"}),
            command(doc! {"insert": "c", "documents": (1..=25).map(|id| doc! {"_id": id, "a": 1}).collect::<Vec<_>>()}),
        ]),
        stream(
            "stream/a delete of many documents deletes them in batches of 2 MiB",
            vec![delete(doc! {}, true)],
        )
        .setup(vec![
            command(doc! {"create": "c"}),
            command(doc! {"insert": "c", "documents": (1..=4).map(|id| doc! {"_id": id, "a": "x".repeat(700_000)}).collect::<Vec<_>>()}),
            command(doc! {"insert": "c", "documents": (5..=7).map(|id| doc! {"_id": id, "a": "x".repeat(1_100_000)}).collect::<Vec<_>>()}),
        ]),
        stream(
            "stream/a delete of many documents of a collection with pre-images deletes them one by one",
            vec![delete(doc! {"a": 1}, true)],
        )
        .setup(vec![
            command(doc! {"create": "c"}),
            images(),
            command(doc! {"insert": "c", "documents": (1..=4).map(|id| doc! {"_id": id, "a": 1}).collect::<Vec<_>>()}),
        ]),
        stream(
            "stream/a delete of many documents in a transaction",
            vec![Step::Transaction(vec![doc! {"delete": "c", "deletes": [{"q": {"a": 1}, "limit": 0}]}])],
        )
        .setup(vec![
            command(doc! {"create": "c"}),
            command(doc! {"insert": "c", "documents": (1..=4).map(|id| doc! {"_id": id, "a": 1}).collect::<Vec<_>>()}),
        ]),
        stream(
            "stream/an insert of many documents in batches of 256 KiB",
            vec![insert((1..=30).map(|id| doc! {"_id": id, "a": "x".repeat(20_000)}).collect())],
        ),
        stream(
            "stream/an insert whose batch fails inserts its documents one by one",
            vec![
                Step::Command(doc! {"insert": "c", "documents": (1..=6).map(|id| doc! {"_id": id}).collect::<Vec<_>>(), "ordered": false}),
                Step::Command(doc! {"insert": "c", "documents": (6..=9).map(|id| doc! {"_id": id}).collect::<Vec<_>>()}),
                Step::Command(doc! {"insert": "c", "documents": (10..=12).map(|id| doc! {"_id": id}).collect::<Vec<_>>()}),
            ],
        )
        .setup(vec![command(doc! {"insert": "c", "documents": [{"_id": 3}]})]),
        stream(
            "stream/upserts insert",
            vec![
                update(doc! {"_id": 1}, doc! {"$set": {"a": 1}}, false, true),
                update(doc! {"a": 2}, doc! {"_id": 2, "b": 1}, false, true),
                update(doc! {"_id": 3}, vec![doc! {"$set": {"c": 1}}], false, true),
            ],
        ),
        stream(
            "stream/findAndModify",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                command(doc! {"findAndModify": "c", "query": {"_id": 1}, "update": {"$set": {"a": 2}}}),
                command(doc! {"findAndModify": "c", "query": {"_id": 1}, "update": {"_id": 1, "b": 1}, "new": true}),
                command(doc! {"findAndModify": "c", "query": {"_id": 2}, "update": {"$set": {"a": 1}}, "upsert": true}),
                command(doc! {"findAndModify": "c", "query": {"_id": 1}, "remove": true}),
            ],
        ),
        stream(
            "stream/a failed write is no event",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                insert(vec![doc! {"_id": 1}]),
                update(doc! {"_id": 1}, doc! {"$inc": {"a": "x"}}, false, false),
            ],
        ),
        stream(
            "stream/the events of another collection are not seen",
            vec![
                command(doc! {"insert": "other", "documents": [{"_id": 1}]}),
                insert(vec![doc! {"_id": 1}]),
            ],
        ),
        stream(
            "stream/a database stream sees each collection",
            vec![
                insert(vec![doc! {"_id": 1}]),
                command(doc! {"insert": "other", "documents": [{"_id": 1}]}),
                command(doc! {"update": "other", "updates": [{"q": {}, "u": {"$set": {"a": 1}}}]}),
            ],
        )
        .watch(Watch::Database),
        stream(
            "stream/a deployment stream sees each collection",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"insert": "other", "documents": [{"_id": 1}]})],
        )
        .watch(Watch::Deployment),
        // Transactions.
        stream(
            "stream/a transaction's events at its commit",
            vec![
                Step::Transaction(vec![
                    doc! {"insert": "c", "documents": [{"_id": 1}]},
                    doc! {"update": "c", "updates": [{"q": {"_id": 1}, "u": {"$set": {"a": 1}}}]},
                    doc! {"insert": "other", "documents": [{"_id": 1}]},
                    doc! {"delete": "c", "deletes": [{"q": {"_id": 1}, "limit": 1}]},
                ]),
                insert(vec![doc! {"_id": 5}]),
            ],
        )
        .setup(vec![command(doc! {"create": "c"}), command(doc! {"create": "other"})]),
        stream(
            "stream/a database stream sees a transaction's every collection",
            vec![Step::Transaction(vec![
                doc! {"insert": "c", "documents": [{"_id": 1}]},
                doc! {"insert": "other", "documents": [{"_id": 1}]},
                doc! {"update": "c", "updates": [{"q": {"_id": 1}, "u": {"_id": 1, "r": 1}}]},
            ])],
        )
        .setup(vec![command(doc! {"create": "c"}), command(doc! {"create": "other"})])
        .watch(Watch::Database),
        stream(
            "stream/an aborted transaction is no event",
            vec![
                Step::Aborted(vec![doc! {"insert": "c", "documents": [{"_id": 1}]}]),
                Step::Transaction(vec![doc! {"insert": "c", "documents": [{"_id": 2}]}]),
                Step::Transaction(vec![doc! {"insert": "c", "documents": [{"_id": 3}]}]),
            ],
        ),
        stream(
            "stream/a transaction that writes nothing is no event",
            vec![
                Step::Transaction(vec![doc! {"update": "c", "updates": [{"q": {"_id": 9}, "u": {"$set": {"a": 1}}}]}]),
                insert(vec![doc! {"_id": 1}]),
            ],
        ),
        // Invalidation.
        stream(
            "stream/a drop invalidates a collection stream",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"drop": "c"}), insert(vec![doc! {"_id": 2}])],
        ),
        stream(
            "stream/a rename invalidates a collection stream",
            vec![
                insert(vec![doc! {"_id": 1}]),
                Step::Rename("c", "renamed"),
                insert(vec![doc! {"_id": 2}]),
            ],
        )
        .refused(),
        stream(
            "stream/a database stream sees drops and renames and ends at dropDatabase",
            vec![
                command(doc! {"insert": "other", "documents": [{"_id": 1}]}),
                command(doc! {"drop": "other"}),
                Step::Rename("c", "renamed"),
                command(doc! {"dropDatabase": 1}),
                insert(vec![doc! {"_id": 2}]),
            ],
        )
        .watch(Watch::Database)
        .refused(),
        stream(
            "stream/a database stream sees drops and ends at dropDatabase",
            vec![
                command(doc! {"insert": "other", "documents": [{"_id": 1}]}),
                command(doc! {"drop": "other"}),
                command(doc! {"dropDatabase": 1}),
                insert(vec![doc! {"_id": 2}]),
            ],
        )
        .watch(Watch::Database),
        stream(
            "stream/a deployment stream sees dropDatabase and goes on",
            vec![
                insert(vec![doc! {"_id": 1}]),
                command(doc! {"dropDatabase": 1}),
                insert(vec![doc! {"_id": 2}]),
            ],
        )
        .watch(Watch::Deployment),
        stream("stream/dropping a collection that does not exist is no event", vec![command(doc! {"drop": "nothing"})])
            .watch(Watch::Database),
        stream("stream/dropDatabase drops each collection", vec![command(doc! {"dropDatabase": 1})])
            .setup(vec![
                command(doc! {"create": "c"}),
                command(doc! {"create": "b"}),
                command(doc! {"insert": "a", "documents": [{"_id": 1}]}),
            ])
            .watch(Watch::Database),
        // Where streams start.
        stream(
            "stream/resumeAfter an event",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}, doc! {"_id": 3}])],
        )
        .resume(Resume::After(0)),
        stream(
            "stream/resumeAfter a batch's token",
            vec![insert(vec![doc! {"_id": 1}]), update(doc! {"_id": 1}, doc! {"$set": {"a": 1}}, false, false)],
        )
        .resume(Resume::AfterBatch),
        stream(
            "stream/startAtOperationTime of an event",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}, doc! {"_id": 3}])],
        )
        .resume(Resume::At(1)),
        stream(
            "stream/startAfter an event",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}, doc! {"_id": 3}])],
        )
        .resume(Resume::StartAfter(1)),
        stream(
            "stream/resumeAfter a transaction's event",
            vec![Step::Transaction(vec![
                doc! {"insert": "c", "documents": [{"_id": 1}]},
                doc! {"insert": "c", "documents": [{"_id": 2}]},
                doc! {"insert": "c", "documents": [{"_id": 3}]},
            ])],
        )
        .resume(Resume::After(1)),
        stream(
            "stream/startAtOperationTime of a transaction",
            vec![
                insert(vec![doc! {"_id": 0}]),
                Step::Transaction(vec![
                    doc! {"insert": "c", "documents": [{"_id": 1}]},
                    doc! {"insert": "c", "documents": [{"_id": 2}]},
                ]),
            ],
        )
        .resume(Resume::At(2)),
        stream(
            "stream/resumeAfter an invalidate is refused",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"drop": "c"})],
        )
        .resume(Resume::After(2)),
        stream(
            "stream/startAfter an invalidate",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"drop": "c"}), insert(vec![doc! {"_id": 2}])],
        )
        .resume(Resume::StartAfter(2)),
        stream(
            "stream/resumeAfter a drop",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"drop": "c"}), insert(vec![doc! {"_id": 2}])],
        )
        .resume(Resume::After(1)),
        // Tokens this deployment did not give (another deployment's, #447): an event's is not found
        // at the first event after its cluster time, and one later than every event waits. (A
        // batch's token resumes from its cluster time on, but 7.0 gives the last event's token as
        // the batch's where 8.0 gives a high-water mark, so no case moves one.)
        stream(
            "stream/resumeAfter an event token of another deployment",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}, doc! {"_id": 3}])],
        )
        .resume(Resume::Moved { index: 0, seconds: 0, increments: 1, start_after: false }),
        stream(
            "stream/startAfter an event token of another deployment",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}, doc! {"_id": 3}])],
        )
        .resume(Resume::Moved { index: 1, seconds: 0, increments: -1, start_after: true }),
        stream(
            "stream/resumeAfter an event token of another deployment later than every event",
            vec![insert(vec![doc! {"_id": 1}, doc! {"_id": 2}])],
        )
        .resume(Resume::Moved { index: 1, seconds: 100_000, increments: 0, start_after: false }),
        // startAfter an invalidation: of a stream of the same kind and target only.
        stream(
            "stream/startAfter a database stream's invalidate on a collection",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"dropDatabase": 1}), command(doc! {"create": "c"})],
        )
        .watch(Watch::Database)
        .resume(Resume::StartAfter(3))
        .resume_on(Watch::Collection, "c"),
        stream(
            "stream/startAfter a collection stream's invalidate on its database",
            vec![
                insert(vec![doc! {"_id": 1}]),
                command(doc! {"drop": "c"}),
                command(doc! {"insert": "d", "documents": [{"_id": 2}]}),
            ],
        )
        .resume(Resume::StartAfter(2))
        .resume_on(Watch::Database, "c"),
        stream(
            "stream/startAfter a collection stream's invalidate on the deployment",
            vec![
                insert(vec![doc! {"_id": 1}]),
                command(doc! {"drop": "c"}),
                command(doc! {"insert": "d", "documents": [{"_id": 2}]}),
            ],
        )
        .resume(Resume::StartAfter(2))
        .resume_on(Watch::Deployment, "c"),
        stream(
            "stream/startAfter a collection stream's invalidate on another collection",
            vec![
                insert(vec![doc! {"_id": 1}]),
                command(doc! {"drop": "c"}),
                command(doc! {"insert": "d", "documents": [{"_id": 2}]}),
            ],
        )
        .resume(Resume::StartAfter(2))
        .resume_on(Watch::Collection, "d"),
        stream("stream/a resume token without _data", vec![insert(vec![doc! {"_id": 1}])])
            .resume(Resume::Raw(doc! {"resumeAfter": {"x": 1}})),
        stream("stream/a resume token of other text", vec![insert(vec![doc! {"_id": 1}])])
            .resume(Resume::Raw(doc! {"resumeAfter": {"_data": "zz"}})),
        stream("stream/a resume token of a number", vec![insert(vec![doc! {"_id": 1}])])
            .resume(Resume::Raw(doc! {"resumeAfter": {"_data": 1}})),
        // Documents.
        stream(
            "stream/updateLookup reads the document as it is now",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 3}}, false, false),
                delete(doc! {"_id": 1}, false),
            ],
        )
        .options(doc! {"fullDocument": "updateLookup"}),
        stream(
            "stream/whenAvailable without post-images",
            vec![insert(vec![doc! {"_id": 1, "a": 1}]), update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false)],
        )
        .options(doc! {"fullDocument": "whenAvailable", "fullDocumentBeforeChange": "whenAvailable"}),
        stream(
            "stream/required without post-images",
            vec![insert(vec![doc! {"_id": 1, "a": 1}]), update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false)],
        )
        .options(doc! {"fullDocument": "required"}),
        stream(
            "stream/required without pre-images",
            vec![insert(vec![doc! {"_id": 1, "a": 1}]), delete(doc! {"_id": 1}, false)],
        )
        .options(doc! {"fullDocumentBeforeChange": "required"}),
        stream(
            "stream/a transaction's event without the pre-image it requires",
            vec![Step::Transaction(vec![
                doc! {"insert": "c", "documents": [{"_id": 1}]},
                doc! {"delete": "c", "deletes": [{"q": {"_id": 1}, "limit": 1}]},
            ])],
        )
        .options(doc! {"fullDocumentBeforeChange": "required"}),
        stream(
            "stream/pre- and post-images",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                update(doc! {"_id": 1}, doc! {"b": 1}, false, false),
                command(doc! {"findAndModify": "c", "query": {"_id": 1}, "update": {"$set": {"c": 1}}}),
                delete(doc! {"_id": 1}, false),
            ],
        )
        .setup(vec![command(doc! {"create": "c"}), images()])
        .options(doc! {"fullDocument": "required", "fullDocumentBeforeChange": "required"}),
        stream(
            "stream/pre- and post-images of a transaction",
            vec![Step::Transaction(vec![
                doc! {"update": "c", "updates": [{"q": {"_id": 1}, "u": {"$set": {"a": 2}}}]},
                doc! {"update": "c", "updates": [{"q": {"_id": 1}, "u": {"$set": {"a": 3}}}]},
                doc! {"delete": "c", "deletes": [{"q": {"_id": 1}, "limit": 1}]},
            ])],
        )
        .setup(vec![
            command(doc! {"create": "c"}),
            images(),
            command(doc! {"insert": "c", "documents": [{"_id": 1, "a": 1}]}),
        ])
        .options(doc! {"fullDocument": "whenAvailable", "fullDocumentBeforeChange": "whenAvailable"}),
        stream(
            "stream/images are kept from when they are turned on",
            vec![
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                images(),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 3}}, false, false),
            ],
        )
        .setup(vec![command(doc! {"create": "c"}), command(doc! {"insert": "c", "documents": [{"_id": 1, "a": 1}]})])
        .options(doc! {"fullDocument": "whenAvailable", "fullDocumentBeforeChange": "whenAvailable"}),
        // Pipelines.
        stream(
            "stream/$match on the operation",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                delete(doc! {"_id": 1}, false),
            ],
        )
        .pipeline(vec![doc! {"$match": {"operationType": {"$in": ["insert", "delete"]}}}]),
        stream(
            "stream/$match on the update description",
            vec![
                insert(vec![doc! {"_id": 1, "a": 1}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a": 2}}, false, false),
                update(doc! {"_id": 1}, doc! {"$set": {"b": 2}}, false, false),
            ],
        )
        .pipeline(vec![doc! {"$match": {"updateDescription.updatedFields.b": {"$exists": true}}}]),
        stream(
            "stream/$match with $expr",
            vec![insert(vec![doc! {"_id": 1, "a": 1}, doc! {"_id": 2, "a": 5}])],
        )
        .pipeline(vec![doc! {"$match": {"$expr": {"$gt": ["$fullDocument.a", 2]}}}]),
        stream("stream/$project keeps _id", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$project": {"fullDocument.a": 1, "operationType": 1}}]),
        stream("stream/$addFields, $set and $unset", vec![insert(vec![doc! {"_id": 1, "a": 1}])]).pipeline(vec![
            doc! {"$addFields": {"x": {"$add": ["$fullDocument.a", 1]}}},
            doc! {"$set": {"y": "$operationType"}},
            doc! {"$unset": ["ns", "wallTime"]},
        ]),
        stream("stream/$replaceRoot keeping _id", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$replaceRoot": {"newRoot": {"_id": "$_id", "doc": "$fullDocument"}}}]),
        stream("stream/$redact", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$redact": "$$KEEP"}])
            .refused(),
        stream("stream/$project removing _id", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$project": {"_id": 0}}]),
        stream("stream/$replaceRoot of the document", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$replaceRoot": {"newRoot": "$fullDocument"}}]),
        stream("stream/$set of _id", vec![insert(vec![doc! {"_id": 1, "a": 1}])])
            .pipeline(vec![doc! {"$set": {"_id": 1}}]),
        stream(
            "stream/$match that drops the invalidate",
            vec![insert(vec![doc! {"_id": 1}]), command(doc! {"drop": "c"}), insert(vec![doc! {"_id": 2}])],
        )
        .pipeline(vec![doc! {"$match": {"operationType": "insert"}}]),
        stream("stream/$match with $where", vec![insert(vec![doc! {"_id": 1}])])
            .pipeline(vec![doc! {"$match": {"$where": "1"}}]),
        stream("stream/$match with $text", vec![insert(vec![doc! {"_id": 1}])])
            .pipeline(vec![doc! {"$match": {"$text": {"$search": "a"}}}]),
        stream("stream/$changeStream twice", vec![insert(vec![doc! {"_id": 1}])])
            .pipeline(vec![doc! {"$changeStream": {}}]),
        stream("stream/an unknown stage", vec![insert(vec![doc! {"_id": 1}])])
            .pipeline(vec![doc! {"$everything": {}}]),
        // Splitting large events.
        stream(
            "stream/$changeStreamSplitLargeEvent leaves small events whole",
            vec![insert(vec![doc! {"_id": 1, "a": 1}])],
        )
        .pipeline(vec![doc! {"$changeStreamSplitLargeEvent": {}}]),
        stream(
            "stream/$changeStreamSplitLargeEvent must come last",
            vec![insert(vec![doc! {"_id": 1, "a": 1}])],
        )
        .pipeline(vec![doc! {"$changeStreamSplitLargeEvent": {}}, doc! {"$match": {}}]),
        stream(
            "stream/$changeStreamSplitLargeEvent takes no options",
            vec![insert(vec![doc! {"_id": 1, "a": 1}])],
        )
        .pipeline(vec![doc! {"$changeStreamSplitLargeEvent": {"x": 1}}]),
        stream("stream/$changeStreamSplitLargeEvent splits a large event", large())
            .options(doc! {"fullDocument": "updateLookup"})
            .pipeline(vec![doc! {"$changeStreamSplitLargeEvent": {}}]),
        stream("stream/$changeStreamSplitLargeEvent of a large event a stage made small", large())
            .options(doc! {"fullDocument": "updateLookup"})
            .pipeline(vec![doc! {"$project": {"fullDocument.a": 0}}, doc! {"$changeStreamSplitLargeEvent": {}}]),
        stream("stream/an event too large to send", large()).options(doc! {"fullDocument": "updateLookup"}),
        // Batches.
        stream(
            "stream/batches of a size",
            vec![insert((1..=5).map(|id| doc! {"_id": id}).collect())],
        )
        .batch_size(2)
        .resume(Resume::AfterBatch),
        // What may not be watched.
        stream("stream/a view", vec![])
            .setup(vec![command(doc! {"create": "c"}), command(doc! {"create": "v", "viewOn": "c", "pipeline": []})])
            .on("v"),
        stream("stream/a system collection", vec![])
            .setup(vec![command(doc! {"create": "c"}), command(doc! {"create": "v", "viewOn": "c", "pipeline": []})])
            .on("system.views"),
    ];
    cases.extend(expanded_cases());
    let refused = [
        doc! {"$group": {"_id": null}},
        doc! {"$count": "n"},
        doc! {"$sort": {"a": 1}},
        doc! {"$limit": 1},
        doc! {"$skip": 1},
        doc! {"$lookup": {"from": "x", "localField": "a", "foreignField": "b", "as": "c"}},
        doc! {"$unwind": "$a"},
        doc! {"$out": "x"},
        doc! {"$merge": "x"},
        doc! {"$sample": {"size": 1}},
        doc! {"$unionWith": "x"},
        doc! {"$documents": []},
        doc! {"$geoNear": {"near": [0, 0], "distanceField": "d"}},
        doc! {"$indexStats": {}},
        doc! {"$bucket": {"groupBy": "$a", "boundaries": [0, 1]}},
        doc! {"$bucketAuto": {"groupBy": "$a", "buckets": 2}},
        doc! {"$sortByCount": "$a"},
        doc! {"$densify": {"field": "a", "range": {"step": 1, "bounds": "full"}}},
        doc! {"$setWindowFields": {"output": {}}},
        doc! {"$setWindowFields": {"sortBy": {"a": 1}, "output": {"n": {"$documentNumber": {}}}}},
        doc! {"$facet": {"a": [{"$match": {}}]}},
        doc! {"$graphLookup": {"from": "x", "startWith": "$a", "connectFromField": "a", "connectToField": "b", "as": "c"}},
        doc! {"$collStats": {}},
    ];
    for stage in refused {
        let name = stage.keys().next().expect("a stage").clone();
        let label = match stage.get_document("$setWindowFields") {
            Ok(spec) if spec.contains_key("sortBy") => format!("{name} with sortBy"),
            _ => name,
        };
        cases.push(stream(format!("stream/{label} is refused"), vec![]).pipeline(vec![stage]));
    }
    cases
}

/// A database stream that shows expanded events, opened before anything exists.
fn expanded(name: &str, steps: Vec<Step>) -> StreamCase {
    stream(format!("stream/expanded/{name}"), steps)
        .watch(Watch::Database)
        .options(doc! {"showExpandedEvents": true})
        .setup(vec![])
}

/// `createIndexes` of `c`.
fn create_indexes(indexes: Vec<Document>) -> Step {
    command(doc! {"createIndexes": "c", "indexes": indexes})
}

/// The cases of streams that show expanded events (`showExpandedEvents`): the creations, indexes
/// and `collMod`s of collections, views and time series collections, and `collectionUUID`.
fn expanded_cases() -> Vec<StreamCase> {
    let ttl = |seconds: i64| Bson::Int64(seconds);
    let time = bson::DateTime::from_millis(1_704_067_200_000);
    vec![
        expanded("an insert creates its collection", vec![insert(vec![doc! {"_id": 1}])]),
        expanded(
            "an upsert creates its collection",
            vec![update(doc! {"_id": 1}, doc! {"$set": {"a": 1}}, false, true)],
        ),
        expanded("the inserts of a new collection", vec![insert((1..=3).map(|id| doc! {"_id": id}).collect())]),
        expanded(
            "createIndexes creates its collection, then reports each index",
            vec![create_indexes(vec![
                doc! {"key": {"x": 1}, "name": "x_1"},
                doc! {"key": {"y": -1}, "name": "y", "unique": true, "sparse": true},
            ])],
        ),
        expanded(
            "index specifications in the server's order",
            vec![
                command(doc! {"create": "c"}),
                create_indexes(vec![
                    doc! {"key": {"t": 1}, "name": "ttl", "expireAfterSeconds": ttl(60)},
                    doc! {"key": {"p": 1}, "name": "partial", "partialFilterExpression": {"p": {"$gt": 1}}, "hidden": true},
                    doc! {"key": {"s": "text"}, "name": "text"},
                    doc! {"key": {"g": "2dsphere"}, "name": "geo"},
                    doc! {"key": {"h": "hashed"}, "name": "hash"},
                    doc! {"key": {"a": 1, "b": -1}, "name": "ab", "unique": true, "partialFilterExpression": {"a": {"$exists": true}}},
                ]),
            ],
        ),
        expanded(
            "dropIndexes reports each index dropped",
            vec![
                command(doc! {"create": "c"}),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
                create_indexes(vec![doc! {"key": {"y": 1}, "name": "y_1", "hidden": true}]),
                create_indexes(vec![doc! {"key": {"z": 1}, "name": "z_1"}]),
                command(doc! {"dropIndexes": "c", "index": "z_1"}),
                command(doc! {"dropIndexes": "c", "index": "*"}),
            ],
        ),
        expanded(
            "an index or a collection that exists already is no event",
            vec![
                command(doc! {"create": "c"}),
                command(doc! {"create": "c"}),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
            ],
        ),
        expanded(
            "a createIndexes that fails creates no index",
            vec![
                command(doc! {"create": "c"}),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
                create_indexes(vec![doc! {"key": {"y": 1}, "name": "y_1"}, doc! {"key": {"x": 1}, "name": "other"}]),
            ],
        ),
        expanded(
            "a collection that keeps images",
            vec![command(doc! {"create": "c", "changeStreamPreAndPostImages": {"enabled": true}})],
        ),
        expanded(
            "collMod of images: what it sets, and what was before",
            vec![
                command(doc! {"create": "c", "changeStreamPreAndPostImages": {"enabled": true}}),
                command(doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": false}}),
                command(doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": false}}),
                command(doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": true}}),
                command(doc! {"collMod": "c"}),
            ],
        ),
        expanded(
            "collMod of an index: its TTL whenever set, whether it is hidden when that changes",
            vec![
                command(doc! {"create": "c"}),
                create_indexes(vec![doc! {"key": {"t": 1}, "name": "t_1", "expireAfterSeconds": ttl(5)}]),
                command(doc! {"collMod": "c", "index": {"keyPattern": {"t": 1}, "expireAfterSeconds": ttl(9)}}),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "expireAfterSeconds": ttl(9)}}),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "hidden": true}}),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "hidden": true}}),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "hidden": false, "expireAfterSeconds": ttl(7)}}),
                command(
                    doc! {"collMod": "c", "index": {"name": "t_1", "hidden": true}, "changeStreamPreAndPostImages": {"enabled": true}},
                ),
                command(
                    doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": false}, "index": {"name": "t_1", "hidden": false}},
                ),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "expireAfterSeconds": 11}}),
                command(doc! {"collMod": "c", "index": {"name": "t_1", "expireAfterSeconds": ttl(12)}}),
                command(doc! {"collMod": "c", "index": {"name": "missing", "hidden": true}}),
            ],
        ),
        expanded(
            "a view's creation, collMod and drop",
            vec![
                command(doc! {"create": "c"}),
                command(doc! {"create": "v", "viewOn": "c", "pipeline": [{"$project": {"a": 1}}]}),
                command(doc! {"collMod": "v", "viewOn": "c", "pipeline": [{"$match": {"a": 1}}]}),
                command(doc! {"collMod": "v", "viewOn": "c"}),
                command(doc! {"drop": "v"}),
            ],
        ),
        expanded(
            "a time series collection: its creation, its span and its drop",
            vec![
                command(doc! {
                    "create": "ts",
                    "timeseries": {"timeField": "t", "metaField": "m", "granularity": "minutes"},
                    "expireAfterSeconds": 100,
                }),
                command(doc! {"insert": "ts", "documents": [{"t": time, "m": 1}]}),
                command(doc! {"collMod": "ts", "expireAfterSeconds": 200}),
                command(doc! {"collMod": "ts", "timeseries": {"granularity": "minutes"}}),
                command(doc! {"collMod": "ts", "timeseries": {"granularity": "hours"}}),
                command(doc! {"createIndexes": "ts", "indexes": [{"key": {"m": 1}, "name": "m_1"}]}),
                command(doc! {"drop": "ts"}),
            ],
        ),
        expanded(
            "time series collections of a bucket span and without a meta field",
            vec![
                command(doc! {"create": "ts", "timeseries": {"timeField": "t", "granularity": "seconds"}}),
                command(doc! {
                    "create": "spans",
                    "timeseries": {"timeField": "t", "metaField": "m", "bucketMaxSpanSeconds": 500, "bucketRoundingSeconds": 500},
                }),
                command(
                    doc! {"collMod": "spans", "timeseries": {"bucketMaxSpanSeconds": 700, "bucketRoundingSeconds": 700}},
                ),
            ],
        ),
        expanded(
            "a time series collection's expiry beyond the time since 1970, and a rounding other than its span, are refused",
            vec![
                command(doc! {"create": "ts", "timeseries": {"timeField": "t"}, "expireAfterSeconds": ttl(1 << 40)}),
                command(doc! {"create": "ts", "timeseries": {"timeField": "t"}, "expireAfterSeconds": i32::MAX}),
                command(doc! {
                    "create": "ts",
                    "timeseries": {"timeField": "t", "bucketMaxSpanSeconds": 500, "bucketRoundingSeconds": 60},
                }),
                command(doc! {
                    "create": "ts",
                    "timeseries": {"timeField": "t", "bucketMaxSpanSeconds": 500, "bucketRoundingSeconds": 500},
                    "expireAfterSeconds": 100,
                }),
                command(doc! {"collMod": "ts", "expireAfterSeconds": i32::MAX}),
                command(doc! {"collMod": "ts", "expireAfterSeconds": "never"}),
                command(
                    doc! {"collMod": "ts", "timeseries": {"bucketMaxSpanSeconds": 700, "bucketRoundingSeconds": 600}},
                ),
                command(doc! {"collMod": "ts", "expireAfterSeconds": 200}),
            ],
        ),
        expanded(
            "a database's drop reports its collections, not its views",
            vec![
                command(doc! {"create": "c"}),
                command(doc! {"create": "v", "viewOn": "c", "pipeline": []}),
                command(doc! {"create": "ts", "timeseries": {"timeField": "t"}}),
                command(doc! {"dropDatabase": 1}),
            ],
        ),
        expanded(
            "updates disambiguate their paths",
            vec![
                insert(vec![doc! {"_id": 1, "a": {"1": {"x": 1}}, "arr": [{"b.c": 1}], "o": {"d.e": 1}}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a.1.x": 2, "arr.0.z": 5}}, false, false),
                update(doc! {"_id": 1}, vec![doc! {"$set": {"o": {"$literal": {"d.e": 7}}}}], false, false),
                update(doc! {"_id": 1}, doc! {"$unset": {"a.1": ""}}, false, false),
                update(doc! {"_id": 1}, doc! {"$set": {"5": 1}}, false, false),
            ],
        ),
        expanded(
            "a transaction's write creates its collection in the transaction",
            vec![
                command(doc! {"create": "other"}),
                Step::Transaction(vec![
                    doc! {"insert": "n", "documents": [{"_id": 1}]},
                    doc! {"insert": "n", "documents": [{"_id": 2}]},
                ]),
            ],
        ),
        expanded(
            "an aborted transaction's creation is undone, and the next write creates the collection",
            vec![
                command(doc! {"create": "other"}),
                Step::Aborted(vec![doc! {"insert": "n", "documents": [{"_id": 1}]}]),
                command(doc! {"insert": "n", "documents": [{"_id": 2}]}),
            ],
        ),
        expanded(
            "a stream resumes after a creation",
            vec![command(doc! {"create": "c"}), create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}])],
        )
        .resume(Resume::After(0)),
        stream(
            "stream/expanded/a collection stream sees its collection's creation and catalog",
            vec![
                insert(vec![doc! {"_id": 1}]),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
                command(doc! {"collMod": "c", "changeStreamPreAndPostImages": {"enabled": true}}),
                command(doc! {"dropIndexes": "c", "index": "x_1"}),
                command(doc! {"drop": "c"}),
            ],
        )
        .options(doc! {"showExpandedEvents": true})
        .setup(vec![]),
        stream(
            "stream/expanded/a deployment stream",
            vec![command(doc! {"create": "c"}), insert(vec![doc! {"_id": 1}])],
        )
        .watch(Watch::Deployment)
        .options(doc! {"showExpandedEvents": true})
        .setup(vec![]),
        stream(
            "stream/expanded/a stream without expanded events sees none of them",
            vec![
                command(doc! {"create": "c"}),
                create_indexes(vec![doc! {"key": {"x": 1}, "name": "x_1"}]),
                command(doc! {"collMod": "c", "index": {"name": "x_1", "hidden": true}}),
                insert(vec![doc! {"_id": 1, "a": {"1": 1}}]),
                update(doc! {"_id": 1}, doc! {"$set": {"a.1": 2}}, false, false),
                command(doc! {"create": "v", "viewOn": "c", "pipeline": []}),
                command(doc! {"drop": "v"}),
                command(doc! {"create": "ts", "timeseries": {"timeField": "t"}}),
                command(doc! {"drop": "ts"}),
                command(doc! {"dropIndexes": "c", "index": "x_1"}),
                command(doc! {"drop": "c"}),
            ],
        )
        .watch(Watch::Database)
        .setup(vec![]),
    ]
}
