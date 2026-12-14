//! Views (`create` with `viewOn` and `pipeline`), as MongoDB 7.0 and 8.0 answer them (probed
//! against 7.0.48, 8.0.38 and 9.0.8):
//!
//! * a view reads the documents of its source (a collection or another view of the database, which
//!   need not exist) through its pipeline: a find, a count, a distinct and an aggregation of a
//!   view run on what the pipeline returns, and a `$lookup` reads a view the same way; a find of a
//!   view projects as a `$project` stage (none of find's projection operators), and a hint of a
//!   read names an index of the source collection (`{$natural: -1}`, a read of the source
//!   backwards, is refused as unsupported);
//! * a view holds no documents and no indexes: inserts, updates and deletes are refused with
//!   166 as write errors ("Namespace db.v is a view, not a collection"), and `findAndModify`,
//!   `createIndexes`, `listIndexes` and `dropIndexes` with 166 (`CommandNotSupportedOnView`);
//! * `create` and `collMod` refuse a pipeline that writes (`$out`, `$merge`: 167), and a view
//!   whose sources (`viewOn`, and what `$lookup` and the like read) lead back to it (5,
//!   `GraphContainsCycle`) or more than 20 deep (165); `create` refuses a name that exists with
//!   other options (48); `collMod` changes a view's `viewOn` and `pipeline`, and refuses them on
//!   a collection (72).

use bson::{RawArrayBuf, RawBsonRef, RawDocument, RawDocumentBuf};

use super::oplog::Change;
use super::state::{Collection, Reader, State, Stored, View, as_write_error};
use super::{Arc, StateCatalog, engine_error};
use crate::backend::Namespace;
use crate::error::{Error, ErrorKind, Result};
use crate::mql;
use crate::mql::budget::Held;
use crate::mql::display::{self, Length};
use crate::mql::expression::Context;
use crate::mql::pipeline::Pipeline;
use crate::mql::value::{Arr, Doc};

/// The deepest chain of views MongoDB reads through.
pub(super) const MAX_DEPTH: usize = 20;

/// The stages a view's pipeline cannot have: they write.
const WRITING_STAGES: &[&str] = &["$out", "$merge"];

/// The view that the `viewOn` and `pipeline` fields of a `create` declare, if they declare one.
pub(super) fn declared(command: &RawDocument, namespace: &Namespace, options: &mql::Options) -> Result<Option<View>> {
    let on = match command.get("viewOn") {
        Ok(None) => None,
        Ok(Some(RawBsonRef::String(on))) => Some(on.to_owned()),
        Ok(Some(other)) => {
            return Err(type_mismatch(format!(
                "BSON field 'create.viewOn' is the wrong type '{}', expected type 'string'",
                type_name(other)
            )));
        }
        Err(error) => return Err(Error::invalid_argument(format!("invalid create: {error}"))),
    };
    let pipeline = pipeline_of(command, "create")?;
    let Some(on) = on else {
        if pipeline.is_some() {
            return Err(invalid_options("'pipeline' requires 'viewOn' to also be specified"));
        }
        return Ok(None);
    };
    if on.is_empty() {
        return Err(Error::server(2, Some("BadValue".to_owned()), "'viewOn' cannot be empty"));
    }
    let pipeline = pipeline.unwrap_or_default();
    check_pipeline(&pipeline, namespace, options)?;
    Ok(Some(View { on, pipeline }))
}

/// The `pipeline` field of a `create` or a `collMod`, checked to be an array of documents.
fn pipeline_of(command: &RawDocument, name: &str) -> Result<Option<RawArrayBuf>> {
    let array = match command.get("pipeline") {
        Ok(None) => return Ok(None),
        Ok(Some(RawBsonRef::Array(array))) => array,
        Ok(Some(other)) => {
            return Err(type_mismatch(format!(
                "BSON field '{name}.pipeline' is the wrong type '{}', expected type 'array'",
                type_name(other)
            )));
        }
        Err(error) => return Err(Error::invalid_argument(format!("invalid {name}: {error}"))),
    };
    let mut pipeline = RawArrayBuf::new();
    for (position, stage) in array.into_iter().enumerate() {
        match stage {
            Ok(RawBsonRef::Document(stage)) => pipeline.push(stage),
            Ok(other) => {
                return Err(type_mismatch(format!(
                    "BSON field '{name}.pipeline.{position}' is the wrong type '{}', expected type 'object'",
                    type_name(other)
                )));
            }
            Err(error) => return Err(Error::invalid_argument(format!("invalid {name}: {error}"))),
        }
    }
    Ok(Some(pipeline))
}

/// Refuses a view's pipeline that writes, or that MongoDB would not parse.
fn check_pipeline(pipeline: &RawArrayBuf, namespace: &Namespace, options: &mql::Options) -> Result<()> {
    for (position, stage) in pipeline.into_iter().enumerate() {
        let Ok(RawBsonRef::Document(stage)) = stage else { continue };
        if let Some(Ok((name, _))) = stage.iter().next()
            && WRITING_STAGES.contains(&name.as_str())
        {
            return Err(Error::server(
                167,
                Some("OptionNotSupportedOnView".to_owned()),
                format!(
                    "Invalid pipeline for view {namespace} :: caused by :: The aggregation stage {} in location \
                     {position} of the pipeline cannot be used in the view definition of {namespace} because it \
                     writes to disk",
                    name.as_str()
                ),
            ));
        }
    }
    Pipeline::parse(Arr::Raw(pipeline), &namespace.database, options).map(drop).map_err(engine_error)
}

/// Creates the view `namespace` (`create`), or leaves the one that exists with the same options;
/// refuses a name that exists with others, and a view that would read itself or read through
/// too many views.
pub(super) fn create(state: &mut State, namespace: &Namespace, view: View) -> Result<()> {
    if let Some(existing) = state.collection(namespace) {
        return match &existing.view {
            None => {
                Err(namespace_exists(format!("namespace {namespace} already exists, but with different options: {{}}")))
            }
            Some(existing) if existing.on != view.on => Err(namespace_exists(format!(
                "namespace {namespace} already exists, but is a view on {}.{} rather than {}.{}",
                namespace.database, existing.on, namespace.database, view.on
            ))),
            Some(existing) if existing.pipeline != view.pipeline => Err(namespace_exists(format!(
                "namespace {namespace} already exists, but with pipeline {} rather than {}",
                show(&existing.pipeline),
                show(&view.pipeline)
            ))),
            Some(_) => Ok(()),
        };
    }
    check_chain(state, namespace, &view)?;
    state.insert_collection(namespace, Collection::of_view(view));
    Ok(())
}

/// A view's definition, as the change events of its creation and of its `collMod` describe it.
pub(super) fn definition(view: &View) -> RawDocumentBuf {
    let mut definition = RawDocumentBuf::new();
    definition.append(bson::cstr!("viewOn"), view.on.as_str());
    definition.append(bson::cstr!("pipeline"), view.pipeline.clone());
    definition
}

/// The refusal of a `create` of a collection where a view exists (MongoDB 7.0 ends its message
/// with the name of the database and a dot, 8.0 without the dot).
pub(super) fn refuse_collection(state: &State, namespace: &Namespace, version: mql::Version) -> Result<()> {
    let dot = if version < mql::Version::V8_0 { "." } else { "" };
    match state.view(namespace) {
        Some(existing) => Err(namespace_exists(format!(
            "namespace {namespace} already exists, but is a view on {}.{} rather than {}{dot}",
            namespace.database, existing.on, namespace.database
        ))),
        None => Ok(()),
    }
}

/// The change of a view that a `collMod` asks for (`viewOn`, `pipeline`), if it asks for one.
pub(super) fn modification(command: &RawDocument) -> Result<Option<(Option<String>, Option<RawArrayBuf>)>> {
    let on = match command.get("viewOn") {
        Ok(None) => None,
        Ok(Some(RawBsonRef::String(on))) => Some(on.to_owned()),
        Ok(Some(other)) => {
            return Err(type_mismatch(format!(
                "BSON field 'collMod.viewOn' is the wrong type '{}', expected type 'string'",
                type_name(other)
            )));
        }
        Err(error) => return Err(Error::invalid_argument(format!("invalid collMod: {error}"))),
    };
    let pipeline = pipeline_of(command, "collMod")?;
    Ok((on.is_some() || pipeline.is_some()).then_some((on, pipeline)))
}

/// Changes the view `namespace` (`collMod` with `viewOn` or `pipeline`).
pub(super) fn modify(
    state: &mut State,
    namespace: &Namespace,
    on: Option<String>,
    pipeline: Option<RawArrayBuf>,
    options: &mql::Options,
) -> Result<()> {
    let Some(collection) = state.collection(namespace) else {
        return Err(Error::server(26, Some("NamespaceNotFound".to_owned()), "ns does not exist"));
    };
    let Some(existing) = &collection.view else {
        let option = if pipeline.is_some() { "pipeline" } else { "viewOn" };
        return Err(invalid_options(format!("option only supported on a view: {option}")));
    };
    if on.as_deref() == Some("") {
        return Err(Error::server(2, Some("BadValue".to_owned()), "'viewOn' cannot be empty"));
    }
    let view = View {
        on: on.unwrap_or_else(|| existing.on.clone()),
        pipeline: pipeline.unwrap_or_else(|| existing.pipeline.clone()),
    };
    check_pipeline(&view.pipeline, namespace, options)?;
    check_chain(state, namespace, &view)?;
    if state.oplog.recording() {
        let description = definition(&view);
        state.log_catalog(namespace, None, Change::Modify { description, before: None });
    }
    if let Some(collection) = state.existing_mut(namespace) {
        collection.view = Some(view);
    }
    Ok(())
}

/// Refuses a view `namespace` whose sources lead back to it, or that reads through more than
/// [`MAX_DEPTH`] views. Its sources are its `viewOn` and the collections its pipeline reads
/// (`$lookup`, `$graphLookup`, `$unionWith`, in `$facet` and sub-pipelines too), as MongoDB's
/// view graph has them: "View cycle detected: db.v2 => db.v2 => db.v1 => db.v2".
fn check_chain(state: &State, namespace: &Namespace, view: &View) -> Result<()> {
    let mut path = vec![namespace.to_string()];
    visit(state, namespace, view, &mut path)
}

/// Walks the sources of `view` (the last of `path`), depth first.
fn visit(state: &State, namespace: &Namespace, view: &View, path: &mut Vec<String>) -> Result<()> {
    let mut sources = vec![view.on.clone()];
    read_collections(&view.pipeline, &mut sources);
    for on in sources {
        let source = Namespace::new(&namespace.database, &on);
        let name = source.to_string();
        if name == path[0] {
            path.push(name);
            return Err(Error::server(
                5,
                Some("GraphContainsCycle".to_owned()),
                format!("View cycle detected: {} => {}", path[0], path.join(" => ")),
            ));
        }
        let Some(next) = state.view(&source) else { continue };
        if path.contains(&name) {
            continue; // a cycle that does not pass through the new view: refused when it was made
        }
        if path.len() + 1 > MAX_DEPTH {
            return Err(depth_exceeded());
        }
        path.push(name);
        visit(state, namespace, next, path)?;
        path.pop();
    }
    Ok(())
}

/// Adds the collections that the stages of `pipeline` read to `into`: `$lookup` and
/// `$graphLookup`'s `from`, `$unionWith`'s collection, and those of their sub-pipelines and
/// of `$facet`'s.
fn read_collections(pipeline: &RawArrayBuf, into: &mut Vec<String>) {
    fn stages(pipeline: &bson::RawArray, into: &mut Vec<String>) {
        for stage in pipeline.into_iter().flatten() {
            let RawBsonRef::Document(stage) = stage else { continue };
            for (name, value) in stage.into_iter().flatten() {
                match (name.as_str(), value) {
                    ("$lookup" | "$graphLookup", RawBsonRef::Document(spec)) => {
                        if let Ok(Some(RawBsonRef::String(from))) = spec.get("from") {
                            into.push(from.to_owned());
                        }
                        if let Ok(Some(RawBsonRef::Array(inner))) = spec.get("pipeline") {
                            stages(inner, into);
                        }
                    }
                    ("$unionWith", RawBsonRef::String(from)) => into.push(from.to_owned()),
                    ("$unionWith", RawBsonRef::Document(spec)) => {
                        if let Ok(Some(RawBsonRef::String(from))) = spec.get("coll") {
                            into.push(from.to_owned());
                        }
                        if let Ok(Some(RawBsonRef::Array(inner))) = spec.get("pipeline") {
                            stages(inner, into);
                        }
                    }
                    ("$facet", RawBsonRef::Document(facets)) => {
                        for (_, inner) in facets.into_iter().flatten() {
                            if let RawBsonRef::Array(inner) = inner {
                                stages(inner, into);
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
    }
    stages(pipeline, into);
}

/// The documents of `namespace` as `reader` sees them: a view's are what its pipeline returns
/// from its source's (read the same way); a collection's are its own. What a view's documents
/// hold of the command's budget ([`mql::budget`]) is held until the [`Held`] is dropped: keep it
/// as long as the documents.
pub(super) fn documents(
    state: &State,
    namespace: &Namespace,
    reader: Reader,
    options: &mql::Options,
) -> mql::Result<(Vec<Stored>, Held)> {
    read(state, namespace, reader, options, 0)
}

/// The documents of `namespace`, read `depth` views deep: past [`MAX_DEPTH`], refused (165).
pub(super) fn read(
    state: &State,
    namespace: &Namespace,
    reader: Reader,
    options: &mql::Options,
    depth: usize,
) -> mql::Result<(Vec<Stored>, Held)> {
    let Some(view) = state.view(namespace) else {
        let documents = state.scan(namespace, reader).into_iter().map(|(_, document)| document).collect();
        return Ok((documents, Held::default()));
    };
    if depth >= MAX_DEPTH {
        return Err(mql::Error::server(165, "View depth limit exceeded; maximum depth is 20"));
    }
    let source = Namespace::new(&namespace.database, &view.on);
    let (documents, _source) = read(state, &source, reader, options, depth + 1)?;
    let context = Context::default();
    let pipeline =
        Pipeline::parse_with_variables(Arr::Raw(&view.pipeline), None, &namespace.database, options, &context)?;
    let docs: Vec<Doc<'_>> = documents.iter().map(|document| Doc::Raw(document)).collect();
    // What the pipeline reads (`$lookup`, `$unionWith`) is a level deeper, as its source is.
    let catalog = StateCatalog { state, database: &namespace.database, reader, options, depth: depth + 1 };
    match pipeline.run_view_until_error(&docs, &catalog, &context) {
        (results, held, None) => Ok((results.into_iter().map(Arc::new).collect(), held)),
        (_, _, Some(error)) => Err(mql::projection::context(error, "PlanExecutor error during aggregation")),
    }
}

/// The refusal of a command that writes to a view, or that reads or changes its indexes: as
/// MongoDB refuses it, a write error of an insert, an update or a delete (of a batch, when
/// `bulk`), else a command error.
pub(super) fn refusal(state: &State, command: &str, namespace: &Namespace, bulk: bool) -> Option<Error> {
    state.view(namespace)?;
    let message = format!("Namespace {namespace} is a view, not a collection");
    match command {
        "insert" | "update" | "delete" | "bulkWrite" => {
            let error = as_write_error(Error::server(166, None, message.clone()), if bulk { Some(0) } else { None });
            if !bulk {
                return Some(error);
            }
            Some(Error::new(
                ErrorKind::BulkWrite { write_errors: vec![error], write_concern_error: None, inserted: Vec::new() },
                format!("1 document was refused: {message}"),
            ))
        }
        "findAndModify" | "createIndexes" | "listIndexes" | "dropIndexes" => {
            Some(Error::server(166, Some("CommandNotSupportedOnView".to_owned()), message))
        }
        _ => None,
    }
}

/// A view's entry of `listCollections` (`nameOnly`: its name and type only).
pub(super) fn entry(name: &str, view: &View, name_only: bool) -> RawDocumentBuf {
    if name_only {
        return bson::rawdoc! { "name": name, "type": "view" };
    }
    bson::rawdoc! {
        "name": name,
        "type": "view",
        "options": { "viewOn": view.on.as_str(), "pipeline": view.pipeline.clone() },
        "info": { "readOnly": true },
    }
}

/// A pipeline as MongoDB prints it (`{ 0: { $match: { k: 1 } } }`).
fn show(pipeline: &RawArrayBuf) -> String {
    match RawDocument::from_bytes(pipeline.as_bytes()) {
        Ok(document) => display::document(Doc::Raw(document), Length::Short),
        Err(_) => String::new(),
    }
}

fn depth_exceeded() -> Error {
    Error::server(165, Some("ViewDepthLimitExceeded".to_owned()), "View depth limit exceeded; maximum depth is 20")
}

fn namespace_exists(message: String) -> Error {
    Error::server(48, Some("NamespaceExists".to_owned()), message)
}

fn invalid_options(message: impl Into<String>) -> Error {
    Error::server(72, Some("InvalidOptions".to_owned()), message)
}

fn type_mismatch(message: String) -> Error {
    Error::server(14, Some("TypeMismatch".to_owned()), message)
}

/// The name MongoDB gives a BSON value's type in its messages.
pub(super) fn type_name(value: RawBsonRef<'_>) -> &'static str {
    match value {
        RawBsonRef::Double(_) => "double",
        RawBsonRef::String(_) => "string",
        RawBsonRef::Document(_) => "object",
        RawBsonRef::Array(_) => "array",
        RawBsonRef::Binary(_) => "binData",
        RawBsonRef::ObjectId(_) => "objectId",
        RawBsonRef::Boolean(_) => "bool",
        RawBsonRef::DateTime(_) => "date",
        RawBsonRef::Null => "null",
        RawBsonRef::RegularExpression(_) => "regex",
        RawBsonRef::Int32(_) => "int",
        RawBsonRef::Timestamp(_) => "timestamp",
        RawBsonRef::Int64(_) => "long",
        RawBsonRef::Decimal128(_) => "decimal",
        _ => "unknown",
    }
}
