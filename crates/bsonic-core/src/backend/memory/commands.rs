//! The database commands an in-memory deployment answers (`Database.command`), and the changes
//! of indexes and collections that commands and the backend's operations share.
//!
//! It answers the commands bsonic itself sends (`count`, `collMod` of an index or a view), `distinct`, those of
//! deployments' metadata (`ping`, `buildInfo`, `hello`, `listCollections`, `listDatabases`,
//! `listIndexes`, `dbStats`), `create` (of a collection or a view, `views.rs`), `drop` and `dropDatabase`, and `configureFailPoint` with
//! the `failCommand` fail point. Other commands MongoDB has are refused as not implemented, and
//! unknown ones as a server refuses them (59, `CommandNotFound`).

use bson::{Bson, RawArrayBuf, RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr, rawdoc};

use super::faults::Fault;
use super::index::Index;
use super::oplog::{self, Change};
use super::session::MemorySession;
use super::state::{Collection, Reader, State, Writer};
use super::{Command, MemoryBackend, Retry, Step, Topology, engine_error, not_implemented};
use super::{timeseries, views};
use crate::backend::{DistinctRequest, IndexSpec, Namespace, QueryOptions};
use crate::error::{Error, Result};
use crate::mql;
use crate::mql::display::{self, Length};
use crate::mql::distinct::Distinct;
use crate::mql::find::{Find, FindSpec};
use crate::mql::value::Doc;

/// The commands of MongoDB the in-memory deployment does not answer: refused as not implemented
/// rather than as unknown. bsonic sends the commands of documents through its own operations.
const NOT_IMPLEMENTED: &[&str] = &[
    "abortTransaction",
    "aggregate",
    "analyze",
    "applyOps",
    "authenticate",
    "bulkWrite",
    "cloneCollectionAsCapped",
    "collStats",
    "commitTransaction",
    "compact",
    "connectionStatus",
    "convertToCapped",
    "createRole",
    "createUser",
    "currentOp",
    "dataSize",
    "dbHash",
    "delete",
    "dropIndexes",
    "dropUser",
    "explain",
    "find",
    "findAndModify",
    "fsync",
    "getCmdLineOpts",
    "getDefaultRWConcern",
    "getLog",
    "getParameter",
    "hostInfo",
    "insert",
    "killOp",
    "listCommands",
    "lockInfo",
    "logout",
    "mapReduce",
    "profile",
    "reIndex",
    "refreshSessions",
    "renameCollection",
    "replSetGetStatus",
    "saslStart",
    "serverStatus",
    "setParameter",
    "startSession",
    "top",
    "update",
    "usersInfo",
    "validate",
    "whatsmyuri",
];

/// The fields of a command that every command takes and none of them reads here.
const GENERIC_FIELDS: &[&str] = &[
    "$db",
    "lsid",
    "txnNumber",
    "autocommit",
    "startTransaction",
    "writeConcern",
    "readConcern",
    "comment",
    "maxTimeMS",
    "$readPreference",
    "apiVersion",
    "apiStrict",
    "apiDeprecationErrors",
];

/// The commands that read, answer or manage the session: a server refuses a write concern on them
/// (72), and on every other command that does not write. `create`, `collMod`, `drop` and
/// `dropDatabase` take one. (Those that check their arguments before it, `listCollections`,
/// `listDatabases` and `configureFailPoint`, refuse it where they have.)
const NO_WRITE_CONCERN: &[&str] = &[
    "ping",
    "buildInfo",
    "buildinfo",
    "hello",
    "isMaster",
    "ismaster",
    "count",
    "distinct",
    "listIndexes",
    "dbStats",
    "endSessions",
    "killSessions",
    "killAllSessions",
    "killCursors",
    "getMore",
];

/// The refusal of a write concern on a command that does not write, as a server refuses it
/// (72, whatever the write concern says).
fn refuse_write_concern(command: &RawDocument) -> Result<()> {
    match command.get("writeConcern") {
        Ok(Some(_)) => {
            Err(Error::server(72, Some("InvalidOptions".to_owned()), "Command does not support writeConcern"))
        }
        _ => Ok(()),
    }
}

/// The commands the driver sends without a session, and refuses to send with one it was given
/// (`"{name} does not support sessions"`), by their names in lower case.
const SESSIONS_NOT_TAKEN: &[&str] = &["killcursors", "parallelcollectionscan"];

/// The commands that take a write concern, which a server refuses in a transaction (whose
/// commit has it) with 72 "writeConcern is not allowed within a multi-statement transaction".
/// Those a transaction does not run at all (`drop`, `collMod`, ...) are refused for that first.
const TAKE_WRITE_CONCERN: &[&str] = &["create", "createIndexes", "delete", "findAndModify", "insert", "update"];

/// A server's refusal of the write concern of `command` (named `name`) in a transaction, as
/// MongoDB 7.0.48 and 8.0.38 refuse it (72), after what a transaction does not run (263) and
/// before a read concern `create` and `createIndexes` do not take (72, which aborts it).
fn write_concern_in_a_transaction(name: &str, command: &RawDocument, version: mql::Version) -> Option<Error> {
    if !matches!(command.get("writeConcern"), Ok(Some(_))) || super::in_a_transaction(name, None, version).is_some() {
        return None;
    }
    let message = if NO_WRITE_CONCERN.contains(&name) {
        "Command does not support writeConcern"
    } else if TAKE_WRITE_CONCERN.contains(&name) {
        "writeConcern is not allowed within a multi-statement transaction"
    } else {
        return None;
    };
    Some(Error::server(72, Some("InvalidOptions".to_owned()), message))
}

/// Runs a database command.
pub(super) async fn run(
    backend: &MemoryBackend,
    database: &str,
    command: &RawDocument,
    session: Option<&mut MemorySession>,
) -> Result<RawDocumentBuf> {
    let Some(Ok((name, argument))) = command.iter().next() else {
        return Err(Error::invalid_argument("a command is a document whose first field names it"));
    };
    let name = name.as_str();
    let mut session = session;
    let in_transaction = session.as_deref().is_some_and(MemorySession::in_transaction_now);
    // What the driver refuses before it sends a command: a read concern in a transaction, whose
    // read concern its first command carries (before anything else, leaving the transaction as it
    // was), and a session on the commands that take none (once it has a connection, after it
    // counted the transaction as started, which the server then never started).
    if in_transaction && matches!(command.get("readConcern"), Ok(Some(_))) {
        return Err(Error::invalid_argument("Cannot set read concern after starting a transaction"));
    }
    if let Some(session) = session.as_deref_mut()
        && SESSIONS_NOT_TAKEN.contains(&name.to_ascii_lowercase().as_str())
    {
        session.faulted(&mut backend.store.state.lock());
        return Err(Error::invalid_argument(format!("{name} does not support sessions")));
    }
    // What a server refuses as it parses the command, before it looks at the transaction (whose
    // first command it never starts, and which goes on): an option of `create` that no server
    // knows (40415), and a command of the admin database on another (13; MongoDB 8.0 refuses what
    // a transaction does not run first, 263).
    let version = backend.engine().version;
    let refused = match name {
        "create" => unknown_create_option(command, version),
        "getParameter" | "renameCollection" if database != "admin" && version < mql::Version::V8_0 => {
            Some(unauthorized(&format!("{name} may only be run against the admin database.")))
        }
        _ => None,
    };
    if let Some(error) = refused {
        if let Some(session) = session.as_deref_mut() {
            session.faulted(&mut backend.store.state.lock());
        }
        return Err(error);
    }
    if in_transaction {
        if let Some(error) = write_concern_in_a_transaction(name, command, backend.engine().version)
            && let Some(session) = session.as_deref_mut()
        {
            // Refused before the command runs: as a fault, it never starts a transaction it
            // would have started, and leaves a running one going.
            session.faulted(&mut backend.store.state.lock());
            return Err(error);
        }
    } else if NO_WRITE_CONCERN.contains(&name) {
        refuse_write_concern(command)?;
    }
    let argument = RawBson::from(argument);
    let namespace = argument.as_str().map(|collection| Namespace::new(database, collection));
    let store = &backend.store;
    let call = |retry| Command::read(name, namespace.as_ref(), retry);
    match name {
        "ping" => backend.run(call(Retry::Never), session, |_, _| Step::Done(Ok(ok()))).await,
        "buildInfo" | "buildinfo" => {
            let version = store.options.server_version;
            backend
                .run(call(Retry::Never), session, |_, _| {
                    Step::Done(Ok(rawdoc! {
                        "version": version.to_string(),
                        "gitVersion": "bsonic-memory",
                        "versionArray": [version.major as i32, version.minor as i32, version.patch as i32, 0],
                        "bits": 64,
                        "maxBsonObjectSize": 16_777_216,
                        "ok": 1.0,
                    }))
                })
                .await
        }
        "hello" | "isMaster" | "ismaster" => {
            let reply = hello(store.options.topology, store.options.server_version, name != "hello");
            backend.run(call(Retry::Never), session, |_, _| Step::Done(Ok(reply.clone()))).await
        }
        "count" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            let parsed = count_find(command, backend.engine());
            backend
                .run(call(Retry::Never), session, |state, session| {
                    let find = match &parsed {
                        Ok(find) => find,
                        Err(error) => return Step::Done(Err(error.clone())),
                    };
                    let reader = match super::reader_of(state, session) {
                        Ok(reader) => reader,
                        Err(error) => return Step::Done(Err(error)),
                    };
                    let hint = hint_of(command);
                    let found = backend.select(state, namespace, find, hint.as_ref(), reader, super::Query::Other);
                    Step::Done(found.map(|found| rawdoc! { "n": found.len() as i32, "ok": 1.0 }))
                })
                .await
        }
        "distinct" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            let request = distinct_request(command, backend.engine())?;
            backend
                .run(call(Retry::Never), session, |state, session| {
                    let (distinct, request) = match &request {
                        Ok(parsed) => parsed,
                        Err(error) => return Step::Done(Err(error.clone())),
                    };
                    let reader = match super::reader_of(state, session) {
                        Ok(reader) => reader,
                        Err(error) => return Step::Done(Err(error)),
                    };
                    let values = backend.distinct_values(state, namespace, distinct, request, reader);
                    Step::Done(values.map(|values| rawdoc! { "values": values, "ok": 1.0 }))
                })
                .await
        }
        "collMod" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            check_fields(
                command,
                &["collMod", "index", IMAGES, "viewOn", "pipeline", "expireAfterSeconds", "timeseries"],
            )?;
            if let Some((on, pipeline)) = views::modification(command)? {
                let engine = backend.engine();
                let write = Command::write(name, Some(namespace), Retry::Never);
                return backend
                    .run(write, session, |state, _| {
                        Step::Done(views::modify(state, namespace, on.clone(), pipeline.clone(), engine).map(|()| ok()))
                    })
                    .await;
            }
            if timeseries::modifies(command) {
                let images = images_option(command)?.is_some();
                let owned = command.to_owned();
                let version = backend.engine().version;
                let write = Command::write(name, Some(namespace), Retry::Never);
                return backend
                    .run(write, session, |state, _| {
                        Step::Done(timeseries::modify(state, namespace, &owned, images, version).map(|()| ok()))
                    })
                    .await;
            }
            let change = match command.get("index") {
                Ok(Some(RawBsonRef::Document(change))) => Some(change.to_owned()),
                Ok(None) => None,
                _ => return Err(bad_value("collMod's index must be a document")),
            };
            let images = images_option(command)?;
            let write = Command::write(name, Some(namespace), Retry::Never);
            backend
                .run(write, session, |state, _| Step::Done(coll_mod(state, namespace, change.as_deref(), images)))
                .await
        }
        "create" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            check_fields(command, &["create", IMAGES, "viewOn", "pipeline", "timeseries", "expireAfterSeconds"])?;
            let images = images_option(command)?;
            let version = backend.engine().version;
            let series = timeseries::declared(
                command,
                namespace,
                version,
                images.is_some(),
                matches!(command.get("viewOn"), Ok(Some(_))),
            )?;
            let view = views::declared(command, namespace, backend.engine())?;
            if view.is_some() && images.is_some() {
                return Err(Error::server(
                    72,
                    Some("InvalidOptions".to_owned()),
                    format!("option not supported on a view: {IMAGES}"),
                ));
            }
            let write = Command::write(name, Some(namespace), Retry::Never);
            let engine = backend.engine();
            backend
                .run(write, session, |state, session| {
                    if session.as_deref().is_some_and(MemorySession::in_transaction_now)
                        && let Some(error) = create_in_a_transaction(state, namespace, view.is_some(), series.is_some())
                    {
                        return Step::Done(Err(error));
                    }
                    if let Some(view) = &view {
                        return Step::Done(views::create(state, namespace, view.clone()).map(|()| ok()));
                    }
                    if let Some(series) = &series {
                        return Step::Done(timeseries::create(state, namespace, series.clone(), engine).map(|()| ok()));
                    }
                    if let Err(error) = views::refuse_collection(state, namespace, version)
                        .and_then(|()| timeseries::refuse_collection(state, namespace, version))
                    {
                        return Step::Done(Err(error));
                    }
                    if state.collection(namespace).is_none()
                        && let Err(error) = super::namespaces::creates_buckets(namespace, version)
                    {
                        return Step::Done(Err(error));
                    }
                    match state.existing_mut(namespace) {
                        Some(collection) => {
                            if let Some(images) = images {
                                collection.images = images;
                            }
                        }
                        None => {
                            // In a transaction, the transaction's: an abort undoes it.
                            let writer = match super::writer_of(state, session) {
                                Ok(writer) => writer,
                                Err(error) => return Step::Done(Err(error)),
                            };
                            state.create_collection(namespace, Collection::plain(images.unwrap_or(false)), writer);
                        }
                    }
                    Step::Done(Ok(ok()))
                })
                .await
        }
        "drop" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            let write = Command::write(name, Some(namespace), Retry::Never);
            backend
                .run(write, session, |state, _| {
                    let dropped = drop_collection(state, namespace);
                    store.changed.notify_waiters();
                    Step::Done(Ok(match dropped {
                        Some(indexes) => {
                            rawdoc! { "nIndexesWas": indexes as i32, "ns": namespace.to_string(), "ok": 1.0 }
                        }
                        None => ok(),
                    }))
                })
                .await
        }
        "dropDatabase" => {
            backend
                .run(Command::write(name, None, Retry::Never), session, |state, _| {
                    state.drop_database(database);
                    store.changed.notify_waiters();
                    Step::Done(Ok(ok()))
                })
                .await
        }
        "listCollections" => {
            let name_only = command.get_bool("nameOnly").unwrap_or(false);
            let filter = match command.get("filter") {
                Ok(Some(RawBsonRef::Document(filter))) => {
                    Some(mql::filter::Filter::parse(Doc::Raw(filter), backend.engine()).map_err(engine_error)?)
                }
                Ok(None) => None,
                _ => return Err(type_mismatch("listCollections' filter must be a document")),
            };
            refuse_write_concern(command)?;
            backend
                .run(call(Retry::Never), session, |state, _| {
                    let entries = listed(state, database, name_only);
                    let mut batch = RawArrayBuf::new();
                    for (_, entry) in entries {
                        let keep = match &filter {
                            Some(filter) => match filter.matches(Doc::Raw(&entry)) {
                                Ok(keep) => keep,
                                Err(error) => return Step::Done(Err(engine_error(error))),
                            },
                            None => true,
                        };
                        if keep {
                            batch.push(entry);
                        }
                    }
                    Step::Done(Ok(cursor_reply(&format!("{database}.$cmd.listCollections"), batch)))
                })
                .await
        }
        "listDatabases" => {
            if database != "admin" {
                return Err(unauthorized("listDatabases may only be run against the admin database."));
            }
            refuse_write_concern(command)?;
            let name_only = command.get_bool("nameOnly").unwrap_or(false);
            backend
                .run(call(Retry::Never), session, |state, _| {
                    let mut databases = RawArrayBuf::new();
                    for (name, database) in &state.databases {
                        if database.is_empty() {
                            continue;
                        }
                        if name_only {
                            databases.push(rawdoc! { "name": name.as_str() });
                        } else {
                            databases.push(rawdoc! { "name": name.as_str(), "sizeOnDisk": 0_i64, "empty": false });
                        }
                    }
                    let mut reply = rawdoc! { "databases": databases };
                    if !name_only {
                        reply.append(cstr!("totalSize"), 0_i64);
                        reply.append(cstr!("totalSizeMb"), 0_i64);
                    }
                    reply.append(cstr!("ok"), 1.0);
                    Step::Done(Ok(reply))
                })
                .await
        }
        "listIndexes" => {
            let namespace = collection_namespace(namespace.as_ref(), name)?;
            backend
                .run(call(Retry::Never), session, |state, _| {
                    let Some(collection) = state.collection(namespace) else {
                        return Step::Done(Err(Error::server(
                            26,
                            Some("NamespaceNotFound".to_owned()),
                            format!("ns does not exist: {namespace}"),
                        )));
                    };
                    let mut batch = RawArrayBuf::new();
                    for index in &collection.indexes {
                        batch.push(index.spec.clone());
                    }
                    Step::Done(Ok(cursor_reply(&namespace.to_string(), batch)))
                })
                .await
        }
        "dbStats" => {
            backend.run(call(Retry::Never), session, |state, _| Step::Done(Ok(db_stats(state, database)))).await
        }
        "createIndexes" => create_indexes_command(backend, database, command, session).await,
        "configureFailPoint" => {
            if database != "admin" {
                return Err(unauthorized("configureFailPoint may only be run against the admin database."));
            }
            refuse_write_concern(command)?;
            let fault = Fault::from_fail_point(command)?;
            backend
                .run(call(Retry::Never), session, |_, _| {
                    store.faults.lock().fail_command = fault.clone();
                    Step::Done(Ok(rawdoc! { "count": 0, "ok": 1.0 }))
                })
                .await
        }
        "endSessions" | "killSessions" | "killAllSessions" => {
            backend.run(call(Retry::Never), session, |_, _| Step::Done(Ok(ok()))).await
        }
        "killCursors" => {
            let cursors = command.get_array("cursors").map(ToOwned::to_owned).unwrap_or_default();
            backend
                .run(call(Retry::Never), session, |_, _| {
                    Step::Done(Ok(rawdoc! {
                        "cursorsKilled": [],
                        "cursorsNotFound": cursors.clone(),
                        "cursorsAlive": [],
                        "cursorsUnknown": [],
                        "ok": 1.0,
                    }))
                })
                .await
        }
        "getMore" => {
            let id = match command.get("getMore") {
                Ok(Some(RawBsonRef::Int64(id))) => id,
                _ => return Err(type_mismatch("getMore's cursor id must be a 64-bit integer")),
            };
            // An error of the command, which aborts the transaction it runs in, once the
            // transaction answered for itself (251 when it was aborted).
            let error = Error::server(43, Some("CursorNotFound".to_owned()), format!("cursor id {id} not found"));
            backend
                .run(call(Retry::Never), session, |state, session| match super::reader_of(state, session) {
                    Ok(_) => Step::Done(Err(error.clone())),
                    Err(error) => Step::Done(Err(error)),
                })
                .await
        }
        _ if NOT_IMPLEMENTED.contains(&name) => {
            // A collectionless `$listCatalog` on a database other than `admin`: an error of the
            // command, which aborts the transaction it runs in, once the transaction answered for
            // itself (251 when it was aborted).
            if name == "aggregate"
                && database != "admin"
                && let Some(error) = collectionless_list_catalog(argument.as_raw_bson_ref(), command, backend.engine())
            {
                return backend
                    .run(call(Retry::Never), session, |state, session| match super::reader_of(state, session) {
                        Ok(_) => Step::Done(Err(error.clone())),
                        Err(error) => Step::Done(Err(error)),
                    })
                    .await;
            }
            // What a server refuses before it runs one: a command a transaction does not run, the
            // stages of an aggregation that a transaction does not run (which it aborts), a name.
            let mut refused = Command::write(name, namespace.as_ref(), Retry::Never);
            if name == "aggregate"
                && let Ok(stages) = command.get_array("pipeline")
            {
                refused.stages = Some(stages);
            }
            backend.refuse(&refused, session)?;
            // MongoDB 8.0, outside a transaction.
            if name == "getParameter" && database != "admin" {
                return Err(unauthorized("getParameter may only be run against the admin database."));
            }
            Err(not_implemented(format!(
                "the {name} command (bsonic sends the commands of documents, indexes and transactions through its own \
                 methods, which it implements)"
            )))
        }
        _ => Err(Error::server(59, Some("CommandNotFound".to_owned()), format!("no such command: '{name}'"))),
    }
}

/// The `createIndexes` command, as MongoDB 7.0 and 8.0 answer it (probed on 7.0.48 and 8.0.38):
/// its fields and each index specification are checked first (refusals that leave a transaction
/// running), then the indexes are created as [`create_indexes`] creates them. In a transaction
/// (whose read concern is `local`: [`super::in_a_transaction`]), only on a collection that the
/// transaction creates, or created and holds no documents yet; on another, it is refused (263)
/// unless every index exists already, and the refusal aborts the transaction.
async fn create_indexes_command(
    backend: &MemoryBackend,
    database: &str,
    command: &RawDocument,
    session: Option<&mut MemorySession>,
) -> Result<RawDocumentBuf> {
    let collection = match command.get("createIndexes") {
        Ok(Some(RawBsonRef::String(collection))) => collection,
        // 2 on MongoDB 7.0, 14 on 8.0.
        Ok(Some(other)) => {
            let message = format!("collection name has invalid type {}", mql::value::type_name(other.element_type()));
            return Err(if backend.engine().version < mql::Version::V8_0 {
                bad_value(message)
            } else {
                type_mismatch(message)
            });
        }
        _ => return Err(bad_value("collection name has invalid type missing")),
    };
    let namespace = Namespace::new(database, collection);
    let mut indexes = None;
    let mut quorum = None;
    for element in command.iter() {
        let (key, value) = element.map_err(|error| bad_value(format!("invalid command: {error}")))?;
        match key.as_str() {
            "createIndexes" => {}
            "indexes" => indexes = Some(value),
            "commitQuorum" => quorum = Some(value),
            key if GENERIC_FIELDS.contains(&key) => {}
            key => {
                return Err(Error::server(
                    40415,
                    Some("IDLUnknownField".to_owned()),
                    format!("BSON field 'createIndexes.{key}' is an unknown field."),
                ));
            }
        }
    }
    let indexes = match indexes {
        Some(RawBsonRef::Array(indexes)) => indexes,
        Some(other) => {
            return Err(type_mismatch(format!(
                "BSON field 'createIndexes.indexes' is the wrong type '{}', expected type 'array'",
                mql::value::type_name(other.element_type())
            )));
        }
        None => {
            return Err(Error::server(
                40414,
                Some("IDLFailedToParse".to_owned()),
                "BSON field 'createIndexes.indexes' is missing but a required field",
            ));
        }
    };
    let mut specs = Vec::new();
    for (position, element) in indexes.into_iter().enumerate() {
        match element.map_err(|error| bad_value(format!("invalid command: {error}")))? {
            RawBsonRef::Document(spec) => specs.push(spec),
            other => {
                return Err(type_mismatch(format!(
                    "BSON field 'createIndexes.indexes.{position}' is the wrong type '{}', expected type 'object'",
                    mql::value::type_name(other.element_type())
                )));
            }
        }
    }
    let quorum = match quorum {
        None => None,
        Some(value @ (RawBsonRef::String(_) | RawBsonRef::Int32(_) | RawBsonRef::Int64(_) | RawBsonRef::Double(_))) => {
            Some(RawBson::from(value))
        }
        Some(RawBsonRef::Decimal128(_)) => {
            return Err(not_implemented("a commitQuorum of type decimal in the createIndexes command"));
        }
        Some(other) => {
            return Err(type_mismatch(format!(
                "BSON field 'createIndexes.commitQuorum' is the wrong type '{}', expected types '[decimal, int, long, \
                 double, string']",
                mql::value::type_name(other.element_type())
            )));
        }
    };
    let replicated = backend.store.options.topology != Topology::Standalone;
    if quorum.is_some() && !replicated {
        return Err(bad_value("Standalones can't specify commitQuorum"));
    }
    if specs.is_empty() {
        return Err(bad_value("Must specify at least one index to create"));
    }
    let engine = backend.engine();
    // Each specification as the server parses it, then (in each attempt) as an index; a refusal
    // of either is the command's, which runs in the transaction (and aborts it there).
    let parsed: Result<Vec<IndexSpec>> = specs.iter().map(|spec| index_spec(spec)).collect();
    let write = Command::write("createIndexes", Some(&namespace), Retry::Never);
    backend
        .run(write, session, |state, session| {
            let built = parsed.as_ref().map_err(Clone::clone).and_then(|parsed| {
                parsed
                    .iter()
                    .map(|spec| Index::new(spec, engine))
                    .collect::<Result<Vec<Index>>>()
                    .map(|built| (parsed, built))
            });
            let (parsed, built) = match built {
                Ok(built) => built,
                Err(error) => return Step::Done(Err(error)),
            };
            let writer = match super::writer_of(state, session) {
                Ok(writer) => writer,
                Err(error) => return Step::Done(Err(error)),
            };
            let before = state.collection(&namespace).map(|collection| {
                let new = built.iter().filter(|index| !collection.indexes.iter().any(|known| known.same_spec(index)));
                (collection.indexes.len(), new.count())
            });
            let in_transaction = matches!(writer, Writer::Transaction { .. });
            let mut created = before.is_none();
            if let Writer::Transaction { id, snapshot } = writer {
                match before {
                    Some((_, 0)) => {}
                    Some(_) if !state.created_by(id, &namespace) => {
                        return Step::Done(Err(Error::server(
                            263,
                            Some(super::code_name(263)),
                            format!(
                                "Cannot create new indexes on existing collection {namespace} in a multi-document \
                                 transaction."
                            ),
                        )));
                    }
                    Some(_) => {
                        let reader = Reader::Transaction { id, snapshot };
                        if !state.scan(&namespace, reader).is_empty() {
                            return Step::Done(Err(Error::server(
                                263,
                                Some(super::code_name(263)),
                                format!(
                                    "Cannot create new indexes on non-empty collection {namespace} in a \
                                     multi-document transaction."
                                ),
                            )));
                        }
                    }
                    None => {
                        if let Err(error) = super::namespaces::creates_buckets(&namespace, engine.version) {
                            return Step::Done(Err(error));
                        }
                        state.create_collection(&namespace, Collection::plain(false), writer);
                    }
                }
                // A server reports a collection a transaction creates, or created, as created
                // by the command.
                created = true;
            }
            let (count_before, new) = before.unwrap_or((1, built.len()));
            let requested = built.len();
            if let Err(error) = create_indexes(state, &namespace, built, parsed, engine, writer) {
                return Step::Done(Err(error));
            }
            let after = state.collection(&namespace).map_or(0, |collection| collection.indexes.len());
            let mut reply = rawdoc! { "numIndexesBefore": count_before as i32, "numIndexesAfter": after as i32 };
            if new > 0 {
                reply.append(cstr!("createdCollectionAutomatically"), created && (in_transaction || before.is_none()));
            }
            if replicated {
                reply.append(
                    cstr!("commitQuorum"),
                    quorum.clone().unwrap_or_else(|| RawBson::String("votingMembers".to_owned())),
                );
            }
            if new == 0 {
                reply.append(cstr!("note"), "all indexes already exist");
            } else if new < requested {
                reply.append(cstr!("note"), "index already exists");
            }
            reply.append(cstr!("ok"), 1.0);
            Step::Done(Ok(reply))
        })
        .await
}

/// The fields of an index specification that MongoDB knows and the in-memory MongoDB does not
/// take: refused as not implemented, where MongoDB refuses other fields (197).
const INDEX_OPTIONS_NOT_IMPLEMENTED: &[&str] = &[
    "textIndexVersion",
    "2dsphereIndexVersion",
    "bits",
    "min",
    "max",
    "bucketSize",
    "storageEngine",
    "wildcardProjection",
    "coarsestIndexedLevel",
    "finestIndexedLevel",
    "dropDups",
    "prepareUnique",
    "clustered",
    "columnstoreProjection",
    "columnstoreCompressor",
    "ns",
];

/// An index specification of `createIndexes` as MongoDB parses it (7.0.48 and 8.0.38): `key` and
/// `name` are required, a field it does not know is refused (197), and the options of indexes the
/// in-memory MongoDB does not implement are refused as such.
fn index_spec(spec: &RawDocument) -> Result<IndexSpec> {
    let shown = show(spec);
    let refused = |code: i32, reason: String| {
        Error::server(
            code,
            Some(super::code_name(code)),
            format!("Error in specification {shown} :: caused by :: {reason}"),
        )
    };
    let not_supported = |field: &str| not_implemented(format!("the {field:?} option of an index specification"));
    let truth = |field: &str, value: RawBsonRef<'_>| match value {
        RawBsonRef::Boolean(value) => Ok(value),
        RawBsonRef::Int32(value) => Ok(value != 0),
        RawBsonRef::Int64(value) => Ok(value != 0),
        RawBsonRef::Double(value) => Ok(value != 0.0),
        RawBsonRef::String(_) => Err(refused(
            14,
            format!(
                "The field '{field} has value {field}: {}, which is not convertible to bool",
                display::value(value.into(), Length::Short)
            ),
        )),
        _ => Err(not_supported(field)),
    };
    let document = |field: &str, value: RawBsonRef<'_>| match value {
        RawBsonRef::Document(value) => Ok(value.to_owned()),
        _ => Err(not_supported(field)),
    };
    let text = |field: &str, value: RawBsonRef<'_>| match value {
        RawBsonRef::String(value) => Ok(value.to_owned()),
        _ => Err(not_supported(field)),
    };
    let mut keys = None;
    let mut parsed = IndexSpec::default();
    let mut named = false;
    for element in spec.iter() {
        let (field, value) = element.map_err(|error| bad_value(format!("invalid index specification: {error}")))?;
        match field.as_str() {
            "key" => match value {
                RawBsonRef::Document(value) => keys = Some(value.to_owned()),
                _ => return Err(not_supported("key")),
            },
            "name" => match value {
                RawBsonRef::String(name) => {
                    parsed.name = Some(name.to_owned());
                    named = true;
                }
                other => {
                    return Err(refused(
                        14,
                        format!(
                            "The field 'name' must be a string, but got {}",
                            mql::value::type_name(other.element_type())
                        ),
                    ));
                }
            },
            "v" => {
                if !matches!(value, RawBsonRef::Int32(2) | RawBsonRef::Int64(2)) && value.as_f64() != Some(2.0) {
                    return Err(not_implemented("indexes of a version other than 2 (an index specification's \"v\")"));
                }
            }
            // Ignored by MongoDB since 4.2.
            "background" => {}
            "unique" => parsed.unique = Some(truth("unique", value)?),
            "sparse" => parsed.sparse = Some(truth("sparse", value)?),
            "hidden" => parsed.hidden = Some(truth("hidden", value)?),
            "expireAfterSeconds" => {
                let seconds = match value {
                    RawBsonRef::Int32(seconds) => i64::from(seconds),
                    RawBsonRef::Int64(seconds) => seconds,
                    _ => return Err(not_supported("expireAfterSeconds")),
                };
                if seconds < 0 {
                    return Err(Error::server(
                        67,
                        Some(super::code_name(67)),
                        format!(
                            ". Index spec: {shown} :: caused by :: TTL index 'expireAfterSeconds' option cannot be \
                             less than 0"
                        ),
                    ));
                }
                if seconds > i64::from(i32::MAX) {
                    return Err(not_supported("expireAfterSeconds"));
                }
                parsed.expire_after = Some(std::time::Duration::from_secs(seconds as u64));
            }
            "partialFilterExpression" => parsed.partial_filter = Some(document("partialFilterExpression", value)?),
            "collation" => parsed.collation = Some(document("collation", value)?),
            "weights" => parsed.weights = Some(document("weights", value)?),
            "default_language" => parsed.default_language = Some(text("default_language", value)?),
            "language_override" => parsed.language_override = Some(text("language_override", value)?),
            field if INDEX_OPTIONS_NOT_IMPLEMENTED.contains(&field) => return Err(not_supported(field)),
            field => {
                return Err(refused(
                    197,
                    format!("The field '{field}' is not valid for an index specification. Specification: {shown}"),
                ));
            }
        }
    }
    let Some(keys) = keys else {
        return Err(refused(9, "The 'key' field is a required property of an index specification".to_owned()));
    };
    if !named {
        return Err(refused(9, "The 'name' field is a required property of an index specification".to_owned()));
    }
    if keys.is_empty() {
        return Err(refused(67, "Index keys cannot be empty.".to_owned()));
    }
    parsed.keys = keys;
    Ok(parsed)
}

/// What a server refuses of a `create` in a transaction (whose read concern is `local`; MongoDB
/// 7.0.48 and 8.0.38): a view or a time series collection (263), then a namespace that exists,
/// even one the transaction created (48). Both abort the transaction.
fn create_in_a_transaction(state: &State, namespace: &Namespace, view: bool, series: bool) -> Option<Error> {
    let refused = |code: i32, message: String| Some(Error::server(code, Some(super::code_name(code)), message));
    if view {
        return refused(263, "Cannot create a view in a multi-document transaction.".to_owned());
    }
    if series {
        return refused(263, "Cannot create a time-series collection in a multi-document transaction.".to_owned());
    }
    let existing = state.collection(namespace)?;
    let message = if existing.view.is_some() {
        format!("A view already exists. NS: {namespace}")
    } else if existing.timeseries.is_some() {
        format!("A timeseries collection already exists. NS: {namespace}")
    } else {
        format!("Collection {namespace} already exists.")
    };
    refused(48, message)
}

/// What `listCollections` lists of a database, by name: its collections, views and time series
/// collections, and what MongoDB 7.0 and 8.0 list beside them: the collection of each time
/// series collection's buckets, and `system.views` once a view or a time series collection was
/// created (it stays when they are dropped). Not the collections that open transactions created,
/// which a server lists once they commit.
pub(super) fn listed(state: &super::state::State, database: &str, name_only: bool) -> Vec<(String, RawDocumentBuf)> {
    let mut entries: Vec<(String, RawDocumentBuf)> = Vec::new();
    if let Some(collections) = state.databases.get(database) {
        let uncommitted = state.uncommitted(database);
        for (name, collection) in &collections.collections {
            if uncommitted.contains(name.as_str()) {
                continue;
            }
            let entry = if let Some(view) = &collection.view {
                super::views::entry(name, view, name_only)
            } else if let Some(series) = &collection.timeseries {
                // MongoDB 7.0 and 8.0 list the buckets' collection too.
                entries.push((format!("system.buckets.{name}"), timeseries::buckets_entry(name, series, name_only)));
                timeseries::entry(name, series, name_only)
            } else if name_only {
                rawdoc! { "name": name.as_str(), "type": "collection" }
            } else {
                let options = if collection.images {
                    rawdoc! { "changeStreamPreAndPostImages": { "enabled": true } }
                } else {
                    rawdoc! {}
                };
                rawdoc! {
                    "name": name.as_str(),
                    "type": "collection",
                    "options": options,
                    "info": { "readOnly": false },
                    "idIndex": { "v": 2, "key": { "_id": 1 }, "name": "_id_" },
                }
            };
            entries.push((name.clone(), entry));
        }
        // The collection a view or a time series collection creates (and keeps).
        if (collections.views_made || collections.timeseries_made)
            && !collections.collections.contains_key("system.views")
        {
            let views = if name_only {
                rawdoc! { "name": "system.views", "type": "collection" }
            } else {
                rawdoc! {
                    "name": "system.views",
                    "type": "collection",
                    "options": {},
                    "info": { "readOnly": false },
                    "idIndex": { "v": 2, "key": { "_id": 1 }, "name": "_id_" },
                }
            };
            entries.push(("system.views".to_owned(), views));
        }
    }
    entries.sort_by(|left, right| left.0.cmp(&right.0));
    entries
}

/// A command's `{ok: 1}`.
fn ok() -> RawDocumentBuf {
    rawdoc! { "ok": 1.0 }
}

/// A command's reply with a cursor of one batch.
fn cursor_reply(namespace: &str, batch: RawArrayBuf) -> RawDocumentBuf {
    rawdoc! { "cursor": { "id": 0_i64, "ns": namespace, "firstBatch": batch }, "ok": 1.0 }
}

/// `hello` (or the legacy `isMaster`, which says `ismaster` rather than `isWritablePrimary`).
fn hello(topology: Topology, version: crate::backend::ServerVersion, legacy: bool) -> RawDocumentBuf {
    let mut reply = RawDocumentBuf::new();
    let host = "memory:27017";
    if topology == Topology::ReplicaSet {
        reply.append(cstr!("hosts"), {
            let mut hosts = RawArrayBuf::new();
            hosts.push(host);
            hosts
        });
        reply.append(cstr!("setName"), "bsonic-memory");
        reply.append(cstr!("setVersion"), 1);
    }
    if legacy {
        reply.append(cstr!("ismaster"), true);
    } else {
        reply.append(cstr!("isWritablePrimary"), true);
    }
    if topology == Topology::ReplicaSet {
        reply.append(cstr!("secondary"), false);
        reply.append(cstr!("primary"), host);
        reply.append(cstr!("me"), host);
    }
    reply.append(cstr!("maxBsonObjectSize"), 16_777_216);
    reply.append(cstr!("maxMessageSizeBytes"), 48_000_000);
    reply.append(cstr!("maxWriteBatchSize"), 100_000);
    reply.append(cstr!("localTime"), bson::DateTime::now());
    reply.append(cstr!("logicalSessionTimeoutMinutes"), 30);
    reply.append(cstr!("connectionId"), 1);
    reply.append(cstr!("minWireVersion"), 0);
    reply.append(cstr!("maxWireVersion"), if version.major >= 8 { 25 } else { 21 });
    reply.append(cstr!("readOnly"), false);
    reply.append(cstr!("ok"), 1.0);
    reply
}

/// `dbStats` of a database: its collections, documents, their sizes, and its indexes.
fn db_stats(state: &State, database: &str) -> RawDocumentBuf {
    let (mut collections, mut views, mut objects, mut size, mut indexes) = (0_i64, 0_i64, 0_i64, 0_i64, 0_i64);
    if let Some(found) = state.databases.get(database) {
        for collection in found.collections.values() {
            if collection.view.is_some() {
                views += 1;
                continue;
            }
            collections += 1;
            indexes += collection.indexes.len() as i64;
            for (_, document) in collection.scan(Reader::Latest) {
                objects += 1;
                size += document.as_bytes().len() as i64;
            }
        }
    }
    let average = if objects > 0 { size as f64 / objects as f64 } else { 0.0 };
    rawdoc! {
        "db": database,
        "collections": collections,
        "views": views,
        "objects": objects,
        "avgObjSize": average,
        "dataSize": size as f64,
        "storageSize": size as f64,
        "indexes": indexes,
        "indexSize": 0.0,
        "totalSize": size as f64,
        "scaleFactor": 1,
        "fsUsedSize": 0.0,
        "fsTotalSize": 0.0,
        "ok": 1.0,
    }
}

/// The collection a command names (as its first field's value).
fn collection_namespace<'n>(namespace: Option<&'n Namespace>, command: &str) -> Result<&'n Namespace> {
    namespace.ok_or_else(|| {
        Error::server(
            73,
            Some("InvalidNamespace".to_owned()),
            format!("collection name has invalid type for the {command} command: give the collection's name"),
        )
    })
}

/// The option of `create` and `collMod` that makes a collection keep pre- and post-images.
const IMAGES: &str = "changeStreamPreAndPostImages";

/// `changeStreamPreAndPostImages: {enabled: <bool>}` of a `create` or `collMod`, if it has one.
fn images_option(command: &RawDocument) -> Result<Option<bool>> {
    match command.get(IMAGES) {
        Ok(None) => Ok(None),
        Ok(Some(RawBsonRef::Document(option))) => {
            for element in option.iter() {
                let (key, _) = element.map_err(|error| bad_value(format!("invalid {IMAGES}: {error}")))?;
                if key.as_str() != "enabled" {
                    return Err(Error::server(
                        40415,
                        Some("Location40415".to_owned()),
                        format!("BSON field '{IMAGES}.{}' is an unknown field.", key.as_str()),
                    ));
                }
            }
            match option.get("enabled") {
                Ok(Some(RawBsonRef::Boolean(enabled))) => Ok(Some(enabled)),
                Ok(None) => Err(Error::server(
                    40414,
                    Some("Location40414".to_owned()),
                    "BSON field 'changeStreamPreAndPostImages.enabled' is missing but a required field",
                )),
                _ => Err(type_mismatch(
                    "BSON field 'changeStreamPreAndPostImages.enabled' is the wrong type, expected type 'bool'",
                )),
            }
        }
        _ => Err(type_mismatch("BSON field 'changeStreamPreAndPostImages' is the wrong type, expected type 'object'")),
    }
}

/// Refuses the fields of a command that the in-memory deployment does not implement.
/// The options of `create` that MongoDB 7.0 and 8.0 know (`CreateCommand`), whether or not the
/// in-memory MongoDB implements them; 8.0 adds `recordIdsReplicated`.
const CREATE_OPTIONS: &[&str] = &[
    "capped",
    "autoIndexId",
    "idIndex",
    "size",
    "max",
    "storageEngine",
    "validator",
    "validationLevel",
    "validationAction",
    "indexOptionDefaults",
    "viewOn",
    "pipeline",
    "collation",
    "changeStreamPreAndPostImages",
    "timeseries",
    "clusteredIndex",
    "expireAfterSeconds",
    "encryptedFields",
    "temp",
    "flags",
];

/// The arguments every command of MongoDB 7.0 or 8.0 takes (`generic_argument.idl`), most of them
/// for the servers of a cluster themselves.
const SERVER_GENERIC_ARGUMENTS: &[&str] = &[
    "apiVersion",
    "apiStrict",
    "apiDeprecationErrors",
    "$db",
    "maxTimeMS",
    "readConcern",
    "writeConcern",
    "lsid",
    "clientOperationKey",
    "txnNumber",
    "autocommit",
    "startTransaction",
    "stmtId",
    "comment",
    "$readPreference",
    "$clusterTime",
    "$audit",
    "$client",
    "$configServerState",
    "allowImplicitCollectionCreation",
    "$oplogQueryData",
    "$queryOptions",
    "$replData",
    "databaseVersion",
    "help",
    "shardVersion",
    "tracking_info",
    "coordinator",
    "maxTimeMSOpOnly",
    "usesDefaultMaxTimeMS",
    "$configTime",
    "$topologyTime",
    "txnRetryCounter",
    "mayBypassWriteBlocking",
    "$tenant",
    "expectPrefix",
    "placementConflictTime",
    "requestGossipRoutingCache",
    "startOrContinueTransaction",
];

/// A server's refusal of an option of `create` that it does not know (40415), as MongoDB 7.0.48
/// and 8.0.38 refuse it while they parse the command, before anything else: the first such
/// option, when every field before it parses as the server parses it (the name of the collection,
/// whatever it is, a `comment`, and `viewOn`, `pipeline` and `expireAfterSeconds` of the right
/// types, a `writeConcern` document). After another field, whose checks the in-memory MongoDB does
/// not make in the server's order, the option is refused as not implemented.
fn unknown_create_option(command: &RawDocument, version: mql::Version) -> Option<Error> {
    let known = |key: &str| {
        CREATE_OPTIONS.contains(&key)
            || SERVER_GENERIC_ARGUMENTS.contains(&key)
            || (key == "recordIdsReplicated" && version >= mql::Version::V8_0)
    };
    for element in command.iter() {
        let (key, value) = element.ok()?;
        let key = key.as_str();
        if key != "create" && !known(key) {
            return Some(Error::server(
                40415,
                Some("IDLUnknownField".to_owned()),
                format!("BSON field 'create.{key}' is an unknown field."),
            ));
        }
        let parsed = match key {
            "create" | "comment" => true,
            "writeConcern" => matches!(value, RawBsonRef::Document(_)),
            "viewOn" => matches!(value, RawBsonRef::String(_)),
            "expireAfterSeconds" => matches!(value, RawBsonRef::Int32(_) | RawBsonRef::Int64(_)),
            "pipeline" => matches!(value, RawBsonRef::Array(stages)
                if stages.into_iter().all(|stage| matches!(stage, Ok(RawBsonRef::Document(_))))),
            _ => false,
        };
        if !parsed {
            // An unknown option after it is refused as not implemented, before what the
            // in-memory MongoDB checks of the command would answer in its place.
            return command.iter().filter_map(|element| element.ok()).find_map(|(key, _)| {
                let key = key.as_str();
                (key != "create" && !known(key))
                    .then(|| not_implemented(format!("the {key:?} option of the create command")))
            });
        }
    }
    None
}

/// A server's refusal of a collectionless aggregation (`{aggregate: 1}`) on a database other than
/// `admin` whose pipeline has `$listCatalog` at the top (73), as MongoDB 7.0.48 and 8.0.38 refuse
/// it as they parse its stages in order: after stages the in-memory MongoDB does not know to parse
/// as a server does, `None`.
fn collectionless_list_catalog(
    argument: RawBsonRef<'_>,
    command: &RawDocument,
    options: &mql::Options,
) -> Option<Error> {
    let collectionless = match argument {
        RawBsonRef::Int32(value) => value == 1,
        RawBsonRef::Int64(value) => value == 1,
        RawBsonRef::Double(value) => value == 1.0,
        _ => false,
    };
    if !collectionless {
        return None;
    }
    let stages = command.get_array("pipeline").ok()?;
    for stage in stages {
        let RawBsonRef::Document(stage) = stage.ok()? else { return None };
        let mut fields = stage.iter();
        let (Some(Ok((name, value))), None) = (fields.next(), fields.next()) else { return None };
        let name = name.as_str();
        if name == "$listCatalog" && matches!(value, RawBsonRef::Document(_)) {
            return Some(Error::server(
                73,
                Some("InvalidNamespace".to_owned()),
                "Collectionless $listCatalog must be run against the 'admin' database with {aggregate: 1}",
            ));
        }
        // The stages whose lite parse checks nothing but their name.
        let simple = matches!(
            name,
            "$match"
                | "$sort"
                | "$skip"
                | "$limit"
                | "$project"
                | "$unset"
                | "$set"
                | "$addFields"
                | "$count"
                | "$group"
                | "$replaceRoot"
                | "$replaceWith"
                | "$unwind"
        );
        if !simple || !mql::pipeline::is_known_stage(name, options) {
            return None;
        }
    }
    None
}

fn check_fields(command: &RawDocument, known: &[&str]) -> Result<()> {
    for element in command.iter() {
        let (key, _) = element.map_err(|error| bad_value(format!("invalid command: {error}")))?;
        let key = key.as_str();
        if !known.contains(&key) && !GENERIC_FIELDS.contains(&key) {
            let command = command.iter().next().and_then(|element| element.ok()).map_or("", |(name, _)| name.as_str());
            return Err(not_implemented(format!("the {key:?} option of the {command} command")));
        }
    }
    Ok(())
}

/// The distinct of a `distinct` command, and its request. Errors of the command's fields come at
/// once; those of its query and key when it runs, as a server reports them.
#[allow(clippy::type_complexity)]
fn distinct_request(
    command: &RawDocument,
    options: &mql::Options,
) -> Result<std::result::Result<(Distinct, DistinctRequest), Error>> {
    check_fields(command, &["distinct", "key", "query", "hint", "collation"])?;
    let collation = match command.get("collation") {
        Ok(Some(RawBsonRef::Document(collation))) => Some(collation.to_owned()),
        _ => None,
    };
    super::check_collation(collation.as_ref())?;
    let hint = hint_of(command);
    if hint.is_some() && options.version < mql::Version::V8_0 {
        return Err(Error::server(
            40415,
            Some("IDLUnknownField".to_owned()),
            "BSON field 'distinct.hint' is an unknown field.",
        ));
    }
    let parsed = Distinct::arguments(Doc::Raw(command), options.version).and_then(|(key, query)| {
        let distinct = Distinct::parse(key, query, options)?;
        let filter = match query {
            Some(Doc::Raw(query)) => query.to_owned(),
            _ => RawDocumentBuf::new(),
        };
        let request = DistinctRequest {
            key: key.to_owned(),
            filter,
            max_time: None,
            options: QueryOptions { hint, collation, comment: None },
        };
        Ok((distinct, request))
    });
    Ok(parsed.map_err(super::engine_error))
}

/// The find of a `count` command: its query, skip and limit (a negative limit counts as its
/// absolute value).
fn count_find(command: &RawDocument, options: &mql::Options) -> Result<Find> {
    check_fields(command, &["count", "query", "skip", "limit", "hint", "collation"])?;
    if let Ok(Some(collation)) = command.get("collation") {
        let collation = collation.as_document().map(ToOwned::to_owned);
        super::check_collation(collation.as_ref())?;
    }
    let number = |field: &str| -> Result<Option<i64>> {
        match command.get(field) {
            Ok(None) => Ok(None),
            Ok(Some(RawBsonRef::Int32(value))) => Ok(Some(i64::from(value))),
            Ok(Some(RawBsonRef::Int64(value))) => Ok(Some(value)),
            Ok(Some(RawBsonRef::Double(value))) if value.fract() == 0.0 => Ok(Some(value as i64)),
            _ => Err(type_mismatch(format!("count's {field} must be a number"))),
        }
    };
    let skip = number("skip")?;
    if skip.is_some_and(|skip| skip < 0) {
        return Err(bad_value("skip value is negative in count query"));
    }
    let limit = number("limit")?;
    let filter = match command.get("query") {
        Ok(Some(RawBsonRef::Document(filter))) => Some(filter),
        Ok(None | Some(RawBsonRef::Null)) => None,
        _ => return Err(type_mismatch("count's query must be a document")),
    };
    Find::parse(
        FindSpec {
            filter: filter.map(Doc::Raw),
            sort: None,
            projection: None,
            skip: skip.map(|skip| skip as u64),
            limit: limit.map(i64::unsigned_abs),
        },
        options,
    )
    .map_err(engine_error)
}

/// The hint of a command (`hint`: a name or a key pattern).
fn hint_of(command: &RawDocument) -> Option<crate::backend::Hint> {
    match command.get("hint") {
        Ok(Some(RawBsonRef::String(name))) => Some(crate::backend::Hint::Name(name.to_owned())),
        Ok(Some(RawBsonRef::Document(keys))) if !keys.is_empty() => Some(crate::backend::Hint::Keys(keys.to_owned())),
        _ => None,
    }
}

/// `collMod` of a collection: whether it keeps change stream images, and of an index: hides it (or
/// shows it), or sets its TTL. Expanded change streams report it (a `modify` event).
fn coll_mod(
    state: &mut State,
    namespace: &Namespace,
    change: Option<&RawDocument>,
    images: Option<bool>,
) -> Result<RawDocumentBuf> {
    let recording = state.oplog.recording();
    let Some(collection) = state.existing_mut(namespace) else {
        return Err(Error::server(26, Some("NamespaceNotFound".to_owned()), "ns does not exist"));
    };
    let uuid = collection.logged_uuid();
    // The collection's options before, which the event reports (`stateBeforeChange`).
    let mut options = rawdoc! { "uuid": oplog::uuid_value(&collection.uuid) };
    if collection.images {
        options.append(cstr!("changeStreamPreAndPostImages"), rawdoc! { "enabled": true });
    }
    if let Some(images) = images {
        collection.images = images;
    }
    let images_changed = images.map(|enabled| rawdoc! { "enabled": enabled });
    let Some(change) = change else {
        if recording && let Some(uuid) = uuid {
            let mut description = RawDocumentBuf::new();
            if let Some(images) = images_changed {
                description.append(cstr!("changeStreamPreAndPostImages"), images);
            }
            let before = rawdoc! { "collectionOptions": options };
            state.log_catalog(namespace, Some(uuid), Change::Modify { description, before: Some(before) });
        }
        return Ok(ok());
    };
    let mut name = None;
    let mut keys = None;
    let mut hidden = None;
    let mut expire_after = None;
    for element in change.iter() {
        let (key, value) = element.map_err(|error| bad_value(format!("invalid collMod index: {error}")))?;
        match (key.as_str(), value) {
            ("name", RawBsonRef::String(value)) => name = Some(value.to_owned()),
            ("keyPattern", RawBsonRef::Document(value)) => keys = Some(value.to_owned()),
            ("hidden", RawBsonRef::Boolean(value)) => hidden = Some(value),
            ("expireAfterSeconds", value) => match value {
                RawBsonRef::Int32(_) | RawBsonRef::Int64(_) | RawBsonRef::Double(_) => {
                    expire_after = Some(Bson::try_from(value).unwrap_or(Bson::Null));
                }
                _ => return Err(type_mismatch("expireAfterSeconds must be a number")),
            },
            ("name" | "keyPattern" | "hidden", _) => {
                return Err(type_mismatch(format!("collMod's index {} has the wrong type", key.as_str())));
            }
            (other, _) => return Err(not_implemented(format!("the {other:?} option of collMod's index"))),
        }
    }
    let position = collection.indexes.iter().position(|index| match (&name, &keys) {
        (Some(name), _) => &index.name == name,
        (None, Some(keys)) => index.keys == *keys,
        (None, None) => false,
    });
    let Some(position) = position else {
        let which = name
            .unwrap_or_else(|| keys.map(|keys| display::document(Doc::Raw(&keys), Length::Short)).unwrap_or_default());
        return Err(Error::server(
            27,
            Some("IndexNotFound".to_owned()),
            format!("cannot find index {which} for ns {namespace}"),
        ));
    };
    let index = &mut collection.indexes[position];
    let mut reply = RawDocumentBuf::new();
    // What the event says of the index: the TTL whenever the command sets one, whether it is
    // hidden when that changes, and what they were before.
    let mut described = rawdoc! { "name": index.name.as_str() };
    let mut index_before = RawDocumentBuf::new();
    if let Some(seconds) = expire_after {
        let old = index.spec.get("expireAfterSeconds").ok().flatten().map(RawBson::from);
        let new = RawBson::try_from(seconds.clone()).unwrap_or(RawBson::Null);
        if let Some(old) = &old {
            index_before.append(cstr!("expireAfterSeconds"), logged_seconds(old));
        }
        described.append(cstr!("expireAfterSeconds"), logged_seconds(&new));
        if old.as_ref() != Some(&new) {
            if let Some(old) = old {
                reply.append(cstr!("expireAfterSeconds_old"), old);
            }
            reply.append(cstr!("expireAfterSeconds_new"), new);
            index.set_expire_after(seconds);
        }
    }
    if let Some(hidden) = hidden {
        if index.name == "_id_" {
            return Err(bad_value("can't hide _id index"));
        }
        if index.hidden() != hidden {
            reply.append(cstr!("hidden_old"), index.hidden());
            reply.append(cstr!("hidden_new"), hidden);
            described.append(cstr!("hidden"), hidden);
            index_before.append(cstr!("hidden"), index.hidden());
            index.set_hidden(hidden);
        }
    }
    reply.append(cstr!("ok"), 1.0);
    if recording && let Some(uuid) = uuid {
        let mut description = RawDocumentBuf::new();
        let mut before = rawdoc! { "collectionOptions": options };
        if described.iter().count() > 1 {
            description.append(cstr!("index"), described);
            before.append(cstr!("indexOptions"), index_before);
        }
        if let Some(images) = images_changed {
            description.append(cstr!("changeStreamPreAndPostImages"), images);
        }
        state.log_catalog(namespace, Some(uuid), Change::Modify { description, before: Some(before) });
    }
    Ok(reply)
}

/// A time to live as a `collMod`'s change event reports it: a 64-bit integer of whole seconds, at
/// most the largest of 32 bits.
fn logged_seconds(seconds: &RawBson) -> i64 {
    let seconds = match seconds {
        RawBson::Int32(seconds) => i64::from(*seconds),
        RawBson::Int64(seconds) => *seconds,
        RawBson::Double(seconds) => *seconds as i64,
        _ => 0,
    };
    seconds.min(i64::from(i32::MAX))
}

/// Creates `built` (made of `specs`) on the collection, creating the collection if it does not
/// exist, as `createIndexes` does: refuses on MongoDB 8.0 to create a `system.buckets.*`
/// collection that way, and on a time series collection the indexes it does not take.
pub(super) fn create_indexes(
    state: &mut State,
    namespace: &Namespace,
    mut built: Vec<Index>,
    specs: &[IndexSpec],
    engine: &mql::Options,
    writer: Writer,
) -> Result<Vec<String>> {
    if state.collection(namespace).is_none() {
        super::namespaces::creates_buckets(namespace, engine.version)?;
    }
    if let Some(series) = timeseries::of(state, namespace) {
        if let Some(error) = specs.iter().find_map(|spec| timeseries::check_index(series, spec)) {
            return Err(error);
        }
        if engine.version < mql::Version::V8_0 {
            for (index, spec) in built.iter_mut().zip(specs) {
                if timeseries::sphere_of_measurements(series, spec) {
                    index.forget_sphere_version();
                }
            }
        }
    }
    add_indexes(state, namespace, built, writer)
}

/// Creates indexes on a collection (created if it does not exist), all or none: an index that
/// exists with the same specification is left as it is; one that conflicts with an index of the
/// same name, or of the same keys under another name, is refused as MongoDB refuses it, and so is
/// a unique index of keys that repeat. Returns the names of the indexes.
/// (By `writer`: a transaction's are its own, which an abort undoes with the collection it
/// created, and the oplog records their creation as it commits.)
fn add_indexes(state: &mut State, namespace: &Namespace, indexes: Vec<Index>, writer: Writer) -> Result<Vec<String>> {
    let recording = state.oplog.recording();
    let collection = state.collection_mut(namespace);
    let mut names = Vec::with_capacity(indexes.len());
    let mut added: Vec<String> = Vec::new();
    let mut outcome = Ok(());
    for index in indexes {
        names.push(index.name.clone());
        if let Some(existing) = collection.index(&index.name) {
            if existing.same_spec(&index) {
                continue;
            }
            outcome = Err(if existing.same_keys(&index) {
                Error::server(
                    85,
                    Some("IndexOptionsConflict".to_owned()),
                    format!(
                        "An equivalent index already exists with the same name but different options. Requested \
                         index: {}, existing index: {}",
                        show(&index.spec),
                        show(&existing.spec)
                    ),
                )
            } else {
                Error::server(
                    86,
                    Some("IndexKeySpecsConflict".to_owned()),
                    format!(
                        "An existing index has the same name as the requested index. When index names are not \
                         specified, they are auto generated and can cause conflicts. Please refer to our \
                         documentation. Requested index: {}, existing index: {}",
                        show(&index.spec),
                        show(&existing.spec)
                    ),
                )
            });
            break;
        }
        if let Some(existing) = collection.indexes.iter().find(|existing| existing.same_keys(&index)) {
            outcome = Err(if without_name(&existing.spec) == without_name(&index.spec) {
                Error::server(
                    85,
                    Some("IndexOptionsConflict".to_owned()),
                    format!("Index already exists with a different name: {}", existing.name),
                )
            } else {
                Error::server(
                    85,
                    Some("IndexOptionsConflict".to_owned()),
                    format!(
                        "An equivalent index already exists with a different name and options. Requested index: {}, \
                         existing index: {}",
                        show(&index.spec),
                        show(&existing.spec)
                    ),
                )
            });
            break;
        }
        if index.is_text()
            && let Some(existing) = collection.indexes.iter().find(|existing| existing.is_text())
        {
            outcome = Err(Error::server(
                67,
                Some("CannotCreateIndex".to_owned()),
                format!("only one text index per collection allowed, found existing text index \"{}\"", existing.name),
            ));
            break;
        }
        let name = index.name.clone();
        if let Err(error) = collection.add_index(index) {
            outcome = Err(error);
            break;
        }
        added.push(name);
    }
    if let Err(error) = outcome {
        collection.indexes.retain(|index| !added.contains(&index.name));
        return Err(error);
    }
    // Each index created is an event of expanded change streams (`createIndexes`).
    let uuid = collection.logged_uuid();
    let specs: Vec<RawDocumentBuf> = match uuid {
        Some(_) if recording || writer != Writer::Direct => collection
            .indexes
            .iter()
            .filter(|index| added.contains(&index.name))
            .map(|index| index.logged.clone())
            .collect(),
        _ => Vec::new(),
    };
    match writer {
        Writer::Direct => {
            for spec in specs {
                state.log_catalog(namespace, uuid, Change::CreateIndex { spec });
            }
        }
        Writer::Transaction { id, .. } => {
            let changes =
                specs.into_iter().map(|spec| (namespace.clone(), uuid, Change::CreateIndex { spec })).collect();
            state.indexed_in(id, namespace, added, changes);
        }
    }
    Ok(names)
}

/// An index specification as MongoDB prints it.
fn show(spec: &RawDocument) -> String {
    display::document(Doc::Raw(spec), Length::Short)
}

/// An index specification without its name.
fn without_name(spec: &RawDocument) -> RawDocumentBuf {
    let mut rest = RawDocumentBuf::new();
    for (key, value) in spec.iter().flatten() {
        if key.as_str() != "name" {
            rest.append(key, RawBson::from(value));
        }
    }
    rest
}

/// Drops an index by name (`"*"`: every index but that of `_id`); returns how many indexes the
/// collection had.
pub(super) fn drop_indexes(state: &mut State, namespace: &Namespace, name: &str) -> Result<usize> {
    let recording = state.oplog.recording();
    let Some(collection) = state.existing_mut(namespace) else {
        return Err(Error::server(26, Some("NamespaceNotFound".to_owned()), format!("ns not found {namespace}")));
    };
    let count = collection.indexes.len();
    let uuid = collection.logged_uuid().filter(|_| recording);
    let dropped: Vec<Index> = if name == "*" {
        // Every index but the first (that of `_id`; a time series collection may have none).
        collection.indexes.drain(1.min(collection.indexes.len())..).collect()
    } else {
        if name == "_id_" {
            return Err(Error::server(72, Some("InvalidOptions".to_owned()), "cannot drop _id index"));
        }
        match collection.indexes.iter().position(|index| index.name == name) {
            Some(position) => vec![collection.indexes.remove(position)],
            None => {
                return Err(Error::server(
                    27,
                    Some("IndexNotFound".to_owned()),
                    format!("index not found with name [{name}]"),
                ));
            }
        }
    };
    // Each index dropped is an event of expanded change streams (`dropIndexes`).
    if let Some(uuid) = uuid {
        for index in dropped {
            state.log_catalog(namespace, Some(uuid), Change::DropIndex { spec: index.logged });
        }
    }
    Ok(count)
}

/// Drops a collection, aborting the open transactions that changed it; returns how many indexes
/// it had, or `None` when it did not exist. A database without collections stays, as on a server,
/// until it is dropped: `dropDatabase` reports its drop to change streams.
pub(super) fn drop_collection(state: &mut State, namespace: &Namespace) -> Option<usize> {
    state.abort_writers(&namespace.database, Some(&namespace.collection));
    let database = state.databases.get_mut(&namespace.database)?;
    let collection = database.collections.remove(&namespace.collection)?;
    state.log_drop(namespace, &collection);
    Some(collection.indexes.len())
}

fn bad_value(message: impl Into<String>) -> Error {
    Error::server(2, Some("BadValue".to_owned()), message)
}

fn type_mismatch(message: impl Into<String>) -> Error {
    Error::server(14, Some("TypeMismatch".to_owned()), message)
}

fn unauthorized(message: &str) -> Error {
    Error::server(13, Some("Unauthorized".to_owned()), message)
}
