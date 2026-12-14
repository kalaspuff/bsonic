//! Aggregation pipelines (`aggregate`), parsed, optimized and run as a MongoDB 7.0 or 8.0 server
//! runs them.
//!
//! The server parses a pipeline in passes: every stage must be an object, the whole must not
//! nest too deep, every stage must have one known name, and then each stage is parsed in turn.
//! It optimizes the stages ([`optimize`]): a `$match` moves ahead of the stages whose changes it
//! does not read, a `$sort` takes in the `$limit` after it, a `$skip` moves ahead of a
//! projection, and so on. It hands the first stages to its query layer, which runs them as a
//! find (the leading `$match`, a `$sort`, and the `$skip` and `$limit` that can move up to it),
//! and pulls the documents through the other stages one at a time. The engine does the same, so
//! that a pipeline that fails on some document fails on the same one with the same error, and a
//! `$limit` keeps the stages before it from reading documents it would not pass on.
//!
//! MongoDB 8.0 runs the `$group` and `$lookup` stages at the front of a pipeline, with the query
//! before them, in its slot-based engine when that engine compiles every expression the pipeline
//! parsed up to them; the engine answers as it does there ([`Engine`]), and as the classic engine
//! everywhere else.
//!
//! The server returns the groups of `$group` in the order of its hash table, which differs
//! between releases; the engine returns them in the order their first documents arrived.

mod change_stream;
mod group;
mod lookup;
mod optimize;
mod split;
mod stage;

use std::sync::Arc;

use bson::{Bson, Document, RawDocumentBuf};

pub use self::change_stream::{Applied, ChangeStreamPipeline, SPLIT_STAGE};
use self::stage::Stage;
pub use self::stage::is_known as is_known_stage;
use super::budget::{self, Held};
use super::dependencies::{Dependencies, Modified, is_path_prefix_of};
use super::depth;
use super::display::{self, Length};
use super::document::{Fields, Val};
use super::error::{Error, Result, codes};
use super::expression::{Context, Engine, Expression, evaluate_variables};
use super::field_path;
use super::find::{is_simple_id_query, reads_id_index};
use super::path::is_strict_position;
use super::projection::{self, Policy, Projection};
use super::size;
use super::value::{Arr, Doc, Value};
use super::{Options, Version};

/// The most stages a pipeline may have (`internalPipelineLengthLimit`).
const MAX_STAGES: usize = 1000;

/// The collections of the database a pipeline runs in, which `$lookup` reads.
pub trait Catalog {
    /// Calls `read` with the documents of a collection, in the collection's order; a collection
    /// that does not exist has none.
    fn read(&self, collection: &str, read: &mut dyn FnMut(&[Doc<'_>]) -> Result<()>) -> Result<()>;

    /// Calls `read` with the documents of a collection that an index finds for the equalities of
    /// `filter` ([`Filter::lookups`](super::filter::Filter::lookups)), in the collection's order,
    /// and returns `true`; returns `false` without calling it when no index finds them. `filter`
    /// still decides which of them match.
    fn read_indexed(
        &self,
        collection: &str,
        filter: &super::filter::Filter,
        read: &mut dyn FnMut(&[Doc<'_>]) -> Result<()>,
    ) -> Result<bool> {
        let _ = (collection, filter, read);
        Ok(false)
    }
}

/// A database without collections: every `$lookup` finds nothing.
#[derive(Clone, Copy, Debug, Default)]
pub struct NoCollections;

impl Catalog for NoCollections {
    fn read(&self, _collection: &str, read: &mut dyn FnMut(&[Doc<'_>]) -> Result<()>) -> Result<()> {
        read(&[])
    }
}

impl Catalog for std::collections::HashMap<String, Vec<Document>> {
    fn read(&self, collection: &str, read: &mut dyn FnMut(&[Doc<'_>]) -> Result<()>) -> Result<()> {
        let documents: Vec<Doc<'_>> =
            self.get(collection).map(|documents| documents.iter().map(Doc::Owned).collect()).unwrap_or_default();
        read(&documents)
    }
}

/// A document on its way through a pipeline.
#[derive(Clone, Debug)]
pub(crate) enum Item<'a> {
    /// A document as the collection stores it.
    Stored(Doc<'a>),
    /// A document a stage built from stored ones without changing them (a projection of a stored
    /// document, a document inside one): it keeps no places of removed fields either.
    Bson(Document),
    /// A document a stage changed.
    Fields(Fields),
}

impl<'a> Item<'a> {
    /// A view of the document.
    pub fn doc(&self) -> Doc<'_> {
        match self {
            Item::Stored(document) => *document,
            Item::Bson(document) => Doc::Owned(document),
            Item::Fields(fields) => Doc::Fields(fields),
        }
    }

    /// Whether the document is as stored (`Document::toBsonIfTriviallyConvertible`): projections
    /// then leave out the fields they remove rather than keeping their places.
    pub fn is_stored(&self) -> bool {
        !matches!(self, Item::Fields(_))
    }

    /// A document a stage made, from its value; `None` if the value is not a document.
    pub fn from_val(value: Val) -> Option<Item<'a>> {
        match value {
            Val::Doc(fields) => Some(Item::Fields(fields)),
            Val::Bson(Bson::Document(document)) => Some(Item::Bson(document)),
            Val::Bson(_) | Val::Array(_) => None,
        }
    }

    /// A document a stage made, from its value, or the value if it is not a document.
    pub fn from_val_or_value(value: Val) -> Result<Item<'a>, Val> {
        match value {
            Val::Doc(fields) => Ok(Item::Fields(fields)),
            Val::Bson(Bson::Document(document)) => Ok(Item::Bson(document)),
            other => Err(other),
        }
    }

    /// The fields of the document, to change.
    pub fn into_fields(self) -> Fields {
        match self {
            Item::Stored(document) => Fields::from_doc(document),
            Item::Bson(document) => Fields::from(document),
            Item::Fields(fields) => fields,
        }
    }

    /// The document as the pipeline returns it: removed fields left out.
    pub fn into_document(self) -> Document {
        match self {
            Item::Stored(document) => document.to_document(),
            Item::Bson(document) => document,
            Item::Fields(fields) => fields.into_document(),
        }
    }
}

/// The documents a stage passes on, pulled one at a time.
pub(crate) type Stream<'a> = Box<dyn Iterator<Item = Result<Item<'a>>> + 'a>;

/// The stages that a pipeline-style update takes (`isAllowedWithinUpdatePipeline`).
const UPDATE_STAGES: [&str; 6] = ["$addFields", "$set", "$project", "$unset", "$replaceRoot", "$replaceWith"];

/// The pipeline of a pipeline-style update (`[{$set: {...}}, {$unset: [...]}]`), which makes
/// the new document of one document (`PipelineExecutor`).
#[derive(Clone, Debug)]
pub struct UpdatePipeline {
    stages: Vec<Stage>,
}

impl UpdatePipeline {
    /// Parses the stages as the server parses an update's pipeline: every stage first, then
    /// what an update does not take is refused (`InvalidOptions`).
    pub fn parse(pipeline: Arr<'_>, options: &Options) -> Result<UpdatePipeline> {
        UpdatePipeline::check_command(pipeline, options)?;
        let mut named = Vec::with_capacity(pipeline.len());
        for stage in pipeline.iter() {
            if let Value::Document(stage) = stage {
                named.push(stage::lite_parse(stage, "", options)?);
            }
        }
        let mut stages = Vec::with_capacity(named.len());
        for (name, value) in named {
            stages.extend(stage::parse(name, value, "", options)?);
            if !UPDATE_STAGES.contains(&name) {
                return Err(Error::server(
                    codes::INVALID_OPTIONS,
                    format!("{name} is not allowed to be used within an update"),
                ));
            }
        }
        Ok(UpdatePipeline { stages })
    }

    /// What the server checks of an update's pipeline as it parses the command, whose failure
    /// fails the command rather than the statement: every stage is an object of one field whose
    /// name it knows (the lite parse).
    pub fn check_command(pipeline: Arr<'_>, options: &Options) -> Result<()> {
        for stage in pipeline.iter() {
            if !matches!(stage, Value::Document(_)) {
                return Err(Error::type_mismatch("Each element of the 'pipeline' array must be an object"));
            }
        }
        for stage in pipeline.iter() {
            if let Value::Document(stage) = stage {
                stage::lite_parse(stage, "", options)?;
            }
        }
        Ok(())
    }

    /// The document the stages make of `document`, as the classic engine runs them.
    pub fn apply(&self, document: Doc<'_>, context: &Context) -> Result<Document> {
        let mut item = Item::Stored(document);
        for stage in &self.stages {
            let (built, kept) = budget::kept(|| match stage {
                Stage::Project(projection) | Stage::AddFields(projection) => {
                    let projected = projection.apply(item.doc(), item.is_stored(), context)?;
                    Ok(Item::from_val(projected).unwrap_or_else(|| Item::Bson(Document::new())))
                }
                Stage::ReplaceRoot(replace) => replace.apply(item, context),
                _ => unreachable!("an update's pipeline holds the stages an update takes only"),
            });
            item = within_stage_levels(built?, kept)?;
        }
        // Converted to BSON as an aggregation's result is (`PipelineExecutor`), and refused the
        // same way when it nests too deep, before anything reads it whole.
        into_result(item)
    }
}

/// A parsed and optimized pipeline.
#[derive(Clone, Debug)]
pub struct Pipeline {
    /// The stages the query layer runs: a `$match`, a `$sort`, a `$skip` and a `$limit` (which
    /// may be 0 here: `[{$limit: 2}, {$skip: 5}]` returns nothing).
    query: Vec<Stage>,
    /// What the query layer fetches of each document.
    fetch: Fetch,
    /// The other stages.
    stages: Vec<Stage>,
    /// How many of `stages`, from the first, MongoDB 8.0's slot-based engine runs, with the
    /// query; none in the classic engine.
    slots: usize,
    /// The query layer reads the documents through the index of `_id`.
    id_index: bool,
    /// The release whose engine runs it.
    version: Version,
}

/// What the query layer fetches of the documents (`buildProjectionForPushdown`): the fields the
/// stages read, which shows only in the messages of `$replaceRoot`, whose errors print the
/// document they read.
#[derive(Clone, Debug)]
enum Fetch {
    /// Whole documents.
    Whole,
    /// The fields the stages read (`{a: 1, b.c: 1, _id: 0}`).
    Fields(Box<Projection>),
    /// Empty documents: the stages read no field.
    Nothing,
}

impl Pipeline {
    /// Parses a pipeline for a collection of `database` (for the messages of `$lookup`), with
    /// the server's errors in the server's order, and optimizes it as the server does.
    pub fn parse(pipeline: Arr<'_>, database: &str, options: &Options) -> Result<Pipeline> {
        Pipeline::parse_with_variables(pipeline, None, database, options, &Context::default())
    }

    /// [`Pipeline::parse`] with the `let` variables of the `aggregate` command, for a command
    /// that runs in `context` (whose `$$NOW` the variables and the stages read). The variables
    /// are evaluated once, after the names of the stages are checked and before the stages are
    /// parsed, and the stages read them as constants (see [`super::expression`]).
    pub fn parse_with_variables(
        pipeline: Arr<'_>,
        variables: Option<Doc<'_>>,
        database: &str,
        options: &Options,
        context: &Context,
    ) -> Result<Pipeline> {
        for stage in pipeline.iter() {
            if !matches!(stage, Value::Document(_)) {
                return Err(Error::type_mismatch("Each element of the 'pipeline' array must be an object"));
            }
        }
        depth::check_value(Value::Array(pipeline), "pipeline")?;
        let mut named = Vec::with_capacity(pipeline.len());
        for stage in pipeline.iter() {
            if let Value::Document(stage) = stage {
                named.push(stage::lite_parse(stage, database, options)?);
            }
        }
        // 8.0 counts the stages before it parses them, both releases after (a `$count` is two).
        if options.version >= Version::V8_0 && named.len() > MAX_STAGES {
            return Err(Error::server(
                7_749_501,
                format!("Pipeline length must be no longer than {MAX_STAGES} stages."),
            ));
        }
        let (options, compatible) = match variables {
            Some(variables) => {
                let (constants, compatible) = evaluate_variables(variables, &options.at(context.now), context)?;
                (Options { constants: Arc::new(constants), ..options.clone() }, compatible)
            }
            None => (options.at(context.now), true),
        };
        let options = &options;
        let mut stages = Vec::with_capacity(named.len());
        for (name, value) in named {
            stages.extend(stage::parse(name, value, database, options)?);
        }
        if stages.len() > MAX_STAGES {
            let message = format!("Pipeline length must be no longer than {MAX_STAGES} stages");
            return Err(match options.version {
                Version::V7_0 => Error::failed_to_parse(message),
                Version::V8_0 => Error::server(5_054_701, message),
            });
        }
        mark_slots(&mut stages, compatible);
        optimize::optimize(&mut stages, options)?;
        let (query, id_lookup) = query_layer(&mut stages, options)?;
        let (fetch, no_fields) = fetch(&stages, options)?;
        let slots =
            if id_lookup || options.version < Version::V8_0 { 0 } else { slot_stages(&query, &stages, no_fields) };
        let id_index = options.collator.is_simple()
            && matches!(query.first(), Some(Stage::Match(stage)) if reads_id_index(Doc::Owned(&stage.spec)));
        Ok(Pipeline { query, fetch, stages, slots, id_index, version: options.version })
    }

    /// Whether the server's query layer reads the documents through the index of `_id` when it is
    /// the collection's only index, in the order of `_id` rather than the collection's: the
    /// caller passes the documents to [`Pipeline::run`] in that order.
    pub fn reads_id_index(&self) -> bool {
        self.id_index
    }

    /// The conditions of the `$match` the query layer runs first that an index finds exactly
    /// ([`super::filter::Filter::lookups`]): the pipeline reads no document that misses one of them.
    pub(crate) fn lookups(&self) -> Vec<(&super::path::Path, Vec<&bson::Bson>)> {
        match self.query.first() {
            Some(Stage::Match(stage)) => stage.filter.lookups(),
            _ => Vec::new(),
        }
    }

    /// Runs the pipeline over a collection's documents, given in the collection's order, reading
    /// the collections `$lookup` names from `catalog`. Errors are the server's, which reports
    /// those of running the pipeline inside a "PlanExecutor error".
    pub fn run(&self, documents: &[Doc<'_>], catalog: &dyn Catalog, context: &Context) -> Result<Vec<Document>> {
        match self.run_until_error(documents, catalog, context) {
            (results, None) => Ok(results),
            (_, Some(error)) => Err(projection::context(error, "PlanExecutor error during aggregation")),
        }
    }

    /// Runs the pipeline as [`Pipeline::run`] does, and returns the documents it returned before
    /// it failed, with its failure: the server reports that failure in the batch that would
    /// have held the next document (the first batch: "PlanExecutor error during aggregation";
    /// a `getMore`: "Executor error during getMore"), and the error is returned without that
    /// context.
    pub fn run_until_error(
        &self,
        documents: &[Doc<'_>],
        catalog: &dyn Catalog,
        context: &Context,
    ) -> (Vec<Document>, Option<Error>) {
        let (results, _held, error) = self.run_raw_until_error(documents, catalog, context);
        let mut documents = Vec::with_capacity(results.len());
        for result in &results {
            match Document::try_from(result.as_ref()) {
                Ok(document) => documents.push(document),
                Err(error) => return (documents, Some(not_bson(&error))),
            }
        }
        (documents, error)
    }

    /// Runs the pipeline as [`Pipeline::run_until_error`] does, returning the documents as BSON
    /// with what they hold of the command's budget ([`budget`]), which the caller keeps for as
    /// long as it keeps the documents: a command that runs the pipeline shares its budget with
    /// the pipeline, which runs within one of its own otherwise.
    pub fn run_raw_until_error(
        &self,
        documents: &[Doc<'_>],
        catalog: &dyn Catalog,
        context: &Context,
    ) -> (Vec<RawDocumentBuf>, Held, Option<Error>) {
        self.run_raw(documents, catalog, context, Some(MAX_RESULT_BYTES))
    }

    /// Runs the pipeline of a view as [`Pipeline::run_raw_until_error`] does, for the command
    /// that reads the view: a server puts the view's pipeline in front of the command's own, so
    /// its documents are not results, and may take more than a result may until a stage of the
    /// command makes them small. What the command returns is limited as a result.
    pub fn run_view_until_error(
        &self,
        documents: &[Doc<'_>],
        catalog: &dyn Catalog,
        context: &Context,
    ) -> (Vec<RawDocumentBuf>, Held, Option<Error>) {
        self.run_raw(documents, catalog, context, None)
    }

    /// Runs the pipeline, refusing a document of more than `limit` bytes (results) or none.
    fn run_raw(
        &self,
        documents: &[Doc<'_>],
        catalog: &dyn Catalog,
        context: &Context,
        limit: Option<usize>,
    ) -> (Vec<RawDocumentBuf>, Held, Option<Error>) {
        budget::command(|| {
            let mut results = Vec::new();
            let mut held = Held::default();
            for item in self.stream(documents, catalog, context) {
                let result = item.and_then(|item| into_raw_result(item, limit)).and_then(|result| {
                    held.add(result.as_bytes().len(), "the results of the pipeline")?;
                    Ok(result)
                });
                match result {
                    Ok(result) => results.push(result),
                    Err(error) => return (results, held, Some(error)),
                }
            }
            (results, held, None)
        })
    }

    /// The documents the pipeline returns, pulled through its stages one at a time.
    fn stream<'a>(&'a self, documents: &'a [Doc<'a>], catalog: &'a dyn Catalog, context: &'a Context) -> Stream<'a> {
        let classic = context.in_engine(Engine::Classic);
        let slots = context.in_engine(Engine::Slots);
        let mut stream: Stream<'a> = Box::new(documents.iter().map(|document| Ok(Item::Stored(*document))));
        for stage in &self.query {
            stream = run_stage(stage, stream, catalog, if self.slots > 0 { slots } else { classic });
        }
        stream = match &self.fetch {
            Fetch::Whole => stream,
            Fetch::Fields(projection) => Box::new(stream.map(move |item| {
                let item = item?;
                let projected = projection.apply(item.doc(), item.is_stored(), &classic)?;
                Ok(Item::from_val(projected).unwrap_or_else(|| Item::Bson(Document::new())))
            })),
            Fetch::Nothing => Box::new(stream.map(|item| item.map(|_| Item::Bson(Document::new())))),
        };
        for (index, stage) in self.stages.iter().enumerate() {
            if index == self.slots {
                // The stages the query layer does not run read its documents ahead.
                stream = Box::new(ReadAhead::new(stream, self.version));
            }
            stream = run_stage(stage, stream, catalog, if index < self.slots { slots } else { classic });
        }
        stream
    }
}

/// The documents of the query layer as the stages after it read them (`DocumentSourceCursor`):
/// in batches, so that an error of the query layer fails the read of the first document of the
/// batch that meets it, and the documents of that batch before it are lost. MongoDB 7.0 reads 4
/// MiB of documents at a time; 8.0 reads 32 documents first and twice as many each time after,
/// up to 4 MiB (`internalDocumentSourceCursorInitialBatchSize`). The bytes are counted as the
/// documents' BSON where the query layer returns stored documents, as a server counts its own
/// representation of them: about the same.
struct ReadAhead<'a> {
    inner: Stream<'a>,
    batch: std::vec::IntoIter<Item<'a>>,
    next_size: Option<usize>,
    done: bool,
}

/// The most bytes of documents a read ahead holds (`internalDocumentSourceCursorBatchSizeBytes`).
const READ_AHEAD_BYTES: usize = 4 * 1024 * 1024;

impl<'a> ReadAhead<'a> {
    fn new(inner: Stream<'a>, version: Version) -> Self {
        let next_size = match version {
            Version::V7_0 => None,
            Version::V8_0 => Some(32),
        };
        ReadAhead { inner, batch: Vec::new().into_iter(), next_size, done: false }
    }
}

impl<'a> Iterator for ReadAhead<'a> {
    type Item = Result<Item<'a>>;

    fn next(&mut self) -> Option<Self::Item> {
        if let Some(item) = self.batch.next() {
            return Some(Ok(item));
        }
        if self.done {
            return None;
        }
        let mut batch = Vec::new();
        let mut bytes = 0;
        while self.next_size.is_none_or(|size| batch.len() < size) && bytes < READ_AHEAD_BYTES {
            match self.inner.next() {
                Some(Ok(item)) => {
                    if let Item::Stored(Doc::Raw(document)) = &item {
                        bytes += document.as_bytes().len();
                    }
                    batch.push(item);
                }
                Some(Err(error)) => {
                    self.done = true;
                    return Some(Err(error));
                }
                None => {
                    self.done = true;
                    break;
                }
            }
        }
        self.next_size = self.next_size.map(|size| size.saturating_mul(2));
        self.batch = batch.into_iter();
        self.batch.next().map(Ok)
    }
}

/// The most levels a result may nest, the root included (`BSONDepth::getMaxAllowableDepth`).
const MAX_RESULT_LEVELS: usize = 200;

/// A document the pipeline returns, as the server converts it to BSON for its reply
/// (`Document::toBson`): refused when a document or array it built stands more than
/// [`MAX_RESULT_LEVELS`] levels deep, the root included. Stored documents, and the parts of them
/// a stage put in a document it built, are appended as they are: each counts as one level where
/// it stands, and what nests inside it is not counted.
fn into_result(item: Item<'_>) -> Result<Document> {
    if let Item::Fields(fields) = &item
        && fields_too_deep(fields, 1, MAX_RESULT_LEVELS)
    {
        return Err(too_deep_result());
    }
    Ok(item.into_document())
}

/// The most bytes of a document a server returns (`BSONObjMaxInternalSize`): 16 MiB, and 16 KiB
/// for what a reply adds around it.
const MAX_RESULT_BYTES: usize = 16 * 1024 * 1024 + 16 * 1024;

/// A document the pipeline returns, as BSON ([`into_result`]): a stored document as it is, and
/// one a stage built converted; refused, as a server refuses it, when it takes more than `limit`
/// ([`MAX_RESULT_BYTES`] for a result). A stored document of a collection never does (a write
/// refuses more than 16 MiB), one of a view may.
fn into_raw_result(item: Item<'_>, limit: Option<usize>) -> Result<RawDocumentBuf> {
    let result = match &item {
        Item::Stored(Doc::Raw(document)) => (*document).to_owned(),
        _ => RawDocumentBuf::try_from(&into_result(item)?).map_err(|error| not_bson(&error))?,
    };
    match limit {
        Some(limit) if result.as_bytes().len() > limit => Err(result_too_large(&result)),
        _ => Ok(result),
    }
}

/// Refuses a document a read of a view returns that takes more than a result may
/// ([`MAX_RESULT_BYTES`]), as a server refuses it: a find of a view runs as an aggregation of the
/// view's source, whose results are limited as [`Pipeline::run_raw_until_error`]'s are.
pub fn check_result(result: &RawDocumentBuf) -> Result<()> {
    if result.as_bytes().len() > MAX_RESULT_BYTES {
        return Err(result_too_large(result));
    }
    Ok(())
}

/// A server's refusal of a result of more than [`MAX_RESULT_BYTES`]. MongoDB 8.0 reports a result
/// of a pipeline that runs whole in its slot-based engine as it writes the reply ("BSON size
/// limit hit while building Message"), with the size of the reply.
fn result_too_large(result: &RawDocumentBuf) -> Error {
    let size = result.as_bytes().len();
    let first = Doc::Raw(result)
        .iter()
        .next()
        .map(|(name, value)| display::element(name, value, Length::Short))
        .unwrap_or_default();
    Error::server(
        codes::BSON_OBJECT_TOO_LARGE,
        format!(
            "BSONObj size: {size} (0x{size:X}) is invalid. Size must be between 0 and {MAX_RESULT_BYTES}(16MB) \
             First element: {first}"
        ),
    )
}

/// The refusal of a document the `bson` crate cannot write (such as a field name with a NUL).
fn not_bson(error: &impl std::fmt::Display) -> Error {
    Error::not_implemented(format!("results that cannot be written as BSON ({error})"))
}

/// The levels past which a pipeline refuses what a stage built, before the next stage reads
/// it: more than a result may have ([`MAX_RESULT_LEVELS`]), and few enough for the engine's
/// recursive reads and copies. A release build reads and copies documents of 500 levels below
/// the frames of 1,000 stages (the most a pipeline has) within half the 2 MiB stack of
/// a Tokio thread.
const MAX_STAGE_LEVELS: usize = 500;

/// `item`, built by a stage, unless it nests more than [`MAX_STAGE_LEVELS`] levels or takes more
/// than [`budget::MAX_DOCUMENT_BYTES`].
///
/// What a stage built is read by the next one, and copied as deep as it nests, so a document
/// far deeper than any result may be is refused before it is, with the error of a result that
/// nests too deep (no server takes such a pipeline either: MongoDB 8.0 stops on one, from a
/// stack overflow). Past the levels of a result but within these, a later stage may still
/// remove what nests too deep, as on a server. What a stage keeps for one document is bounded
/// ([`budget::MAX_BUILT_BYTES`]), but a document goes through up to 1,000 stages: its size is
/// bounded too ([`budget::MAX_DOCUMENT_BYTES`]), so that it cannot grow by that much at each of
/// them.
///
/// `kept` is what the stage kept for the document ([`budget::kept`]): the document is measured
/// only when that is more than [`budget::CHECKED_GROWTH`].
pub(crate) fn within_stage_levels(item: Item<'_>, kept: usize) -> Result<Item<'_>> {
    if let Item::Fields(fields) = &item {
        if fields_too_deep(fields, 1, MAX_STAGE_LEVELS) {
            return Err(too_deep_result());
        }
        if kept > budget::CHECKED_GROWTH {
            within_document_bytes(fields)?;
        }
    }
    Ok(item)
}

/// Refuses a document a stage built that takes more than [`budget::MAX_DOCUMENT_BYTES`].
pub(crate) fn within_document_bytes(fields: &Fields) -> Result<()> {
    let bytes = size::of_document(fields).footprint();
    if bytes > budget::MAX_DOCUMENT_BYTES { Err(budget::document_too_large(bytes)) } else { Ok(()) }
}

/// The server's refusal of a result that nests more than [`MAX_RESULT_LEVELS`] levels.
fn too_deep_result() -> Error {
    Error::server(
        codes::OVERFLOW,
        format!(
            "cannot convert document to BSON because it exceeds the limit of {MAX_RESULT_LEVELS} levels of nesting"
        ),
    )
}

/// Whether a document a stage built, at `level`, nests more than `max` levels. The recursion
/// stops past `max`, however deep the value.
fn fields_too_deep(fields: &Fields, level: usize, max: usize) -> bool {
    level > max || fields.iter().any(|(_, value)| val_too_deep(value, level + 1, max))
}

fn val_too_deep(value: &Val, level: usize, max: usize) -> bool {
    match value {
        Val::Doc(fields) => fields_too_deep(fields, level, max),
        Val::Array(items) => level > max || items.iter().any(|item| val_too_deep(item, level + 1, max)),
        Val::Bson(value) => stored_too_deep(value, level, max),
    }
}

/// Whether a value as stored, at `level` in a document a stage built, stands too deep: a
/// document is appended as it is, an array element by element.
fn stored_too_deep(value: &Bson, level: usize, max: usize) -> bool {
    match value {
        Bson::Document(_) => level > max,
        Bson::Array(items) => level > max || items.iter().any(|item| stored_too_deep(item, level + 1, max)),
        _ => false,
    }
}

/// Takes the stages the query layer runs off the front of the pipeline (`createCanonicalQuery`):
/// the leading `$match`, then the `$limit`s and `$skip`s that can move to the front, or a leading
/// `$sort` with the `$skip`s after it. Also returns whether the query reads one document by its
/// `_id` (`IDHACK`: an `_id` equality and no skip), which sorts nothing.
fn query_layer(stages: &mut Vec<Stage>, options: &Options) -> Result<(Vec<Stage>, bool)> {
    let mut query = Vec::new();
    let mut simple_id = false;
    if let Some(Stage::Match(stage)) = stages.first() {
        simple_id = options.collator.is_simple() && is_simple_id_query(Doc::Owned(&stage.spec), options.version);
        query.push(stages.remove(0));
    }
    let leading_sort = matches!(stages.first(), Some(Stage::Sort(_)));
    let limit = optimize::extract_limit_for_pushdown(stages, 0);
    let skip = optimize::extract_skip_for_pushdown(stages, 0);
    let (mut skip, mut limit) = flip(limit, skip);
    if skip.is_some() || limit.is_some() {
        // Removing stages may let others move.
        optimize::optimize(stages, options)?;
    }
    if leading_sort && let Some(Stage::Sort(_)) = stages.first() {
        let sort = stages.remove(0);
        let after = optimize::extract_skip_for_pushdown(stages, 0);
        if after.is_some() {
            optimize::optimize(stages, options)?;
        }
        let Stage::Sort(sort) = sort else { unreachable!("the stage is a $sort") };
        (skip, limit) = flip(sort.limit, after);
        // A skip past the sort's limit leaves nothing, but the server still sorts (and fails as
        // the sort does), where a $limit before a larger $skip without a sort reads nothing.
        limit = limit.filter(|limit| *limit > 0);
        if !(simple_id && skip.is_none()) {
            query.push(Stage::Sort(sort));
        }
    }
    if let Some(skip) = skip {
        query.push(Stage::Skip(skip));
    }
    if let Some(limit) = limit {
        query.push(Stage::Limit(limit));
    }
    Ok((query, simple_id && skip.is_none()))
}

/// Marks the `$group` and `$lookup` stages that MongoDB 8.0's slot-based engine compiles, as the
/// server marks them while it parses (`ExpressionContext::sbeCompatibility`): those that it
/// compiles every expression parsed before them, and their own. The expressions of `$match` and
/// `$replaceRoot` do not count; those of a `$project` or a `$set` count for every later stage,
/// and those of the command's `let` variables (`compatible`) for all.
fn mark_slots(stages: &mut [Stage], compatible: bool) {
    let mut compatible = compatible;
    for stage in stages {
        match stage {
            Stage::Project(projection) | Stage::AddFields(projection) => {
                compatible &= projection.expressions().into_iter().all(Expression::is_sbe_compatible);
            }
            Stage::Group(group) => {
                compatible &= group.is_sbe_compatible();
                group.slots = compatible;
            }
            Stage::Lookup(lookup) => lookup.slots = compatible,
            _ => {}
        }
    }
}

/// How many of the stages after the query MongoDB 8.0 runs in its slot-based engine, with the
/// query (`findSbeCompatibleStagesForPushdown` and `isQuerySbeCompatible`, in its default
/// `trySbeRestricted` mode): the `$group` and `$lookup` stages at the front that it compiles,
/// once optimized too, and before them a leading inclusion `$project` that the query layer takes
/// in. None when no such stage is at the front, or the query sorts by a position in an array.
fn slot_stages(query: &[Stage], stages: &[Stage], no_fields: bool) -> usize {
    let positional_sort = query.iter().any(|stage| {
        matches!(stage, Stage::Sort(sort) if sort.spec.pattern().any(|(path, _)| path.split('.').any(is_strict_position)))
    });
    // A query the engine does not compile (an expression of its `$expr`) runs in the classic
    // engine, and so do the stages after it.
    let compiled = query.iter().all(|stage| !matches!(stage, Stage::Match(stage) if !stage.filter.is_sbe_compatible()));
    if positional_sort || !compiled {
        return 0;
    }
    // The query layer takes in a leading inclusion (`buildProjectionForPushdown`) when the stages
    // read fields, and computes nothing after a sort, a skip or a limit of its own.
    let projection = match stages.first() {
        Some(Stage::Project(projection)) if projection.is_inclusion() && !no_fields => {
            projection.is_plain()
                || !query.iter().any(|stage| matches!(stage, Stage::Sort(_) | Stage::Skip(_) | Stage::Limit(_)))
        }
        _ => false,
    };
    let from = usize::from(projection);
    let pushed = stages[from..]
        .iter()
        .take_while(|stage| match stage {
            Stage::Group(group) => group.slots && group.is_sbe_compatible(),
            Stage::Lookup(lookup) => lookup.slots && lookup.is_sbe_compatible(),
            _ => false,
        })
        .count();
    if pushed == 0 { 0 } else { from + pushed }
}

/// A limit followed by a skip as the skip and limit that do the same (`LimitThenSkip::flip`): a
/// skip of more than the limit skips the limit's documents, leaving a limit of 0.
fn flip(limit: Option<u64>, skip: Option<u64>) -> (Option<u64>, Option<u64>) {
    let skip = skip.map(|skip| limit.map_or(skip, |limit| skip.min(limit)));
    let limit = limit.map(|limit| limit - skip.unwrap_or(0));
    (skip, limit)
}

/// What the query layer fetches for the stages (`getDependenciesForContainer` and
/// `buildProjectionForPushdown`). Only a `$replaceRoot` shows it, in the document its error
/// prints. Elsewhere the engine fetches whole documents, which the stages read in place, unless a
/// stage would copy the fields no stage reads; it checks the paths as the server does either way.
///
/// Also returns whether the stages read no field at all, when the query layer passes empty
/// documents (`shouldProduceEmptyDocs`).
fn fetch(stages: &[Stage], options: &Options) -> Result<(Fetch, bool)> {
    let mut dependencies = Dependencies::new();
    let mut generated: Vec<String> = Vec::new();
    let mut exhaustive = None;
    for (index, stage) in stages.iter().enumerate() {
        let mut local = Dependencies::new();
        let stops = stage.add_dependencies(&mut local);
        for path in local.paths() {
            if !generated.iter().any(|made| made == path || is_path_prefix_of(made, path)) {
                dependencies.add(path);
            }
        }
        dependencies.whole_document |= local.whole_document;
        if stops {
            exhaustive = Some(index);
            break;
        }
        let changes = stage.changes();
        let exclusion = matches!(stage, Stage::Project(projection) if projection.is_exclusion());
        if let Modified::Paths(paths) = &changes.modified
            && !exclusion
        {
            generated.extend(paths.iter().cloned());
            generated.extend(changes.renames.iter().map(|(new, _)| new.clone()));
        }
    }
    let Some(exhaustive) = exhaustive else { return Ok((Fetch::Whole, false)) };
    if dependencies.whole_document {
        return Ok((Fetch::Whole, false));
    }
    // Fetching fewer fields pays when a stage before the last that reads copies documents.
    let shown = matches!(stages[exhaustive], Stage::ReplaceRoot(_));
    let narrow = shown || stages[..exhaustive].iter().any(Stage::copies_documents);
    if dependencies.paths().is_empty() {
        return Ok((if narrow { Fetch::Nothing } else { Fetch::Whole }, true));
    }
    // A leading inclusion goes to the query layer in place of the fields read.
    if matches!(stages.first(), Some(Stage::Project(projection)) if projection.is_inclusion()) {
        return Ok((Fetch::Whole, false));
    }
    let mut spec = Document::new();
    let mut has_id = false;
    for path in dependencies.simplified() {
        field_path::validate(&path, options.version)?;
        has_id |= path == "_id" || path.starts_with("_id.");
        spec.insert(path, 1);
    }
    if !narrow {
        return Ok((Fetch::Whole, false));
    }
    if !has_id {
        spec.insert("_id", 0);
    }
    let projection = Projection::parse(Doc::Owned(&spec), Policy::Project, options)?;
    Ok((Fetch::Fields(Box::new(projection)), false))
}

/// A stage over the documents of the stage before it.
fn run_stage<'a>(stage: &'a Stage, upstream: Stream<'a>, catalog: &'a dyn Catalog, context: Context) -> Stream<'a> {
    match stage {
        Stage::Match(stage) => Box::new(upstream.filter_map(move |item| match item {
            Ok(item) => match stage.filter.matches_in(Value::Document(item.doc()), &context) {
                Ok(true) => Some(Ok(item)),
                Ok(false) => None,
                Err(error) => Some(Err(error)),
            },
            Err(error) => Some(Err(error)),
        })),
        Stage::Sort(sort) => blocking(sort.run(upstream, &context)),
        Stage::Skip(count) => Box::new(Skip { upstream, remaining: *count }),
        Stage::Limit(count) => Box::new(upstream.take(usize::try_from(*count).unwrap_or(usize::MAX))),
        Stage::Project(projection) | Stage::AddFields(projection) => Box::new(upstream.map(move |item| {
            let item = item?;
            let (projected, kept) = budget::kept(|| projection.apply(item.doc(), item.is_stored(), &context));
            within_stage_levels(Item::from_val(projected?).unwrap_or_else(|| Item::Bson(Document::new())), kept)
        })),
        Stage::ReplaceRoot(replace) => Box::new(upstream.map(move |item| {
            let (replaced, kept) = budget::kept(|| replace.apply(item?, &context));
            within_stage_levels(replaced?, kept)
        })),
        Stage::Unwind(unwind) => Box::new(Expand::new(upstream, move |item, out| unwind.apply(item, out))),
        // A group's size is checked as it is made.
        Stage::Group(group) => {
            Box::new(blocking(group.run(upstream, &context)).map(|item| within_stage_levels(item?, 0)))
        }
        Stage::Lookup(lookup) => {
            Box::new(Expand::new(upstream, move |item, out| lookup.apply(item, catalog, &context, out)))
        }
    }
}

/// `$skip`: the documents after the first ones, whose errors still stop the pipeline.
struct Skip<'a> {
    upstream: Stream<'a>,
    remaining: u64,
}

impl<'a> Iterator for Skip<'a> {
    type Item = Result<Item<'a>>;

    fn next(&mut self) -> Option<Self::Item> {
        while self.remaining > 0 {
            match self.upstream.next()? {
                Ok(_) => self.remaining -= 1,
                Err(error) => return Some(Err(error)),
            }
        }
        self.upstream.next()
    }
}

/// What a stage that reads all its documents before it passes any on (`$sort`, `$group`)
/// passes on: each document stays held in the command's budget until it goes on to the next
/// stage.
///
/// Such a stage runs as the pipeline's stream is built rather than when the stage after it first
/// reads: the stages before it are then read by its own frame, at the top of the stack, rather
/// than at the bottom of the stages after it, so that a pipeline's stack holds only the stages
/// since its last `$sort` or `$group` however many stages it has (up to 1,000 of them). Its
/// error is passed on as the first document, which only a stage that reads it returns; and every
/// stage after one reads, as on a server: a `$limit` is never 0 there (a `$limit` before a larger
/// `$skip` leaves the query layer one of 0 only where no `$sort` runs, and `query_layer` drops it
/// after a `$sort`, whose server still sorts).
fn blocking<'a>(output: Result<stage::Holding<'a>>) -> Stream<'a> {
    match output {
        Ok(items) => Box::new(items),
        Err(error) => Box::new(std::iter::once(Err(error))),
    }
}

/// A stage that passes on any number of documents for each it reads (`$unwind`, `$lookup`).
struct Expand<'a, F> {
    upstream: Stream<'a>,
    apply: F,
    pending: std::vec::IntoIter<Item<'a>>,
}

impl<'a, F> Expand<'a, F>
where
    F: FnMut(Item<'a>, &mut Vec<Item<'a>>) -> Result<()>,
{
    fn new(upstream: Stream<'a>, apply: F) -> Self {
        Expand { upstream, apply, pending: Vec::new().into_iter() }
    }
}

impl<'a, F> Iterator for Expand<'a, F>
where
    F: FnMut(Item<'a>, &mut Vec<Item<'a>>) -> Result<()>,
{
    type Item = Result<Item<'a>>;

    fn next(&mut self) -> Option<Self::Item> {
        loop {
            if let Some(item) = self.pending.next() {
                return Some(Ok(item));
            }
            let item = match self.upstream.next()? {
                Ok(item) => item,
                Err(error) => return Some(Err(error)),
            };
            let mut out = Vec::new();
            if let Err(error) = (self.apply)(item, &mut out) {
                return Some(Err(error));
            }
            self.pending = out.into_iter();
        }
    }
}

#[cfg(test)]
mod tests {
    use bson::{Bson, Document, doc};

    use super::*;

    /// The documents `stages` return of one stored document, run as the in-memory MongoDB runs
    /// them on a Tokio thread: with a stack of 2 MiB in a release build, and eight times that in a
    /// debug build, whose frames are several times larger.
    fn run(stages: Vec<Bson>) -> Result<Vec<Document>> {
        run_on(doc! {"_id": 1, "x": 1}, stages)
    }

    /// The documents `stages` return of `stored`, run as [`run`] runs them.
    fn run_on(stored: Document, stages: Vec<Bson>) -> Result<Vec<Document>> {
        let stack = if cfg!(debug_assertions) { 16 << 20 } else { 2 << 20 };
        let thread = std::thread::Builder::new().stack_size(stack).spawn(move || {
            let pipeline = Bson::Array(stages);
            let Value::Array(stages) = Value::from(&pipeline) else { unreachable!() };
            Pipeline::parse(stages, "db", &Options::default())?.run(
                &[Doc::Owned(&stored)],
                &NoCollections,
                &Context::default(),
            )
        });
        thread.unwrap().join().unwrap()
    }

    /// `inner` in a document `levels` levels deep.
    fn nested(levels: usize, inner: &str) -> Bson {
        (0..levels).fold(Bson::String(inner.to_owned()), |inner, _| Bson::Document(doc! {"a": inner}))
    }

    #[test]
    fn stages_that_nest_documents_deeper_are_refused_whichever_stage_builds_them() {
        let too_deep = |result: Result<Vec<Document>>| {
            let error = result.unwrap_err();
            assert_eq!(error.code(), Some(codes::OVERFLOW));
            assert!(error.message().ends_with("exceeds the limit of 200 levels of nesting"), "{}", error.message());
        };
        for stage in [
            doc! {"$group": {"_id": nested(90, "$$ROOT")}},
            doc! {"$replaceWith": nested(90, "$$ROOT")},
            doc! {"$set": {"y": nested(90, "$$ROOT")}},
        ] {
            for count in [3, 100, 1000] {
                too_deep(run(vec![Bson::Document(stage.clone()); count]));
            }
        }
        // Past 200 levels and within 500, a later stage may still take away what nests too deep.
        let mut stages = vec![Bson::Document(doc! {"$group": {"_id": nested(90, "$$ROOT")}}); 5];
        stages.push(Bson::Document(doc! {"$replaceWith": {"b": 1}}));
        assert_eq!(run(stages).unwrap(), vec![doc! {"b": 1}]);
        let mut stages = vec![Bson::Document(doc! {"$group": {"_id": nested(90, "$$ROOT")}}); 6];
        stages.push(Bson::Document(doc! {"$replaceWith": {"b": 1}}));
        too_deep(run(stages));
    }

    /// Whether `result` is the refusal of what copies too much of a document.
    fn copies_too_much(result: &Result<Vec<Document>>, what: &str) -> bool {
        matches!(result, Err(Error::NotImplemented { feature }) if feature.contains(what))
    }

    #[test]
    fn stages_that_multiply_a_document_are_refused_before_they_take_the_memory() {
        // #581: each stage copies the document four times over; the 11th made ~1.4 GiB of values,
        // and the process aborted on a failed allocation. A stage refuses once it copied more
        // than 256 MiB for one document: the 10th, whose input takes ~77 MB so counted.
        let stored = doc! {"_id": 1, "s": "x".repeat(100)};
        let copy = |stages: Vec<Bson>| run_on(stored.clone(), stages);
        let map = Bson::Document(doc! {"$set": {"a": {"$map": {"input": [1, 2, 3, 4], "in": "$$ROOT"}}}});
        let literal = Bson::Document(doc! {"$set": {"a": ["$$ROOT", "$$ROOT", "$$ROOT", "$$ROOT"]}});
        for stage in [map, literal] {
            // Of 44 MB: a result that large is refused as a server refuses it, a stage later.
            let mut stages = vec![stage.clone(); 9];
            stages.push(Bson::Document(doc! {"$project": {"_id": 1}}));
            assert_eq!(copy(stages).unwrap().len(), 1);
            assert_eq!(copy(vec![stage.clone(); 9]).unwrap_err().code(), Some(codes::BSON_OBJECT_TOO_LARGE));
            for count in [10, 11, 20] {
                assert!(copies_too_much(&copy(vec![stage.clone(); count]), "bytes of values to build one document"));
            }
        }
        // Within one expression: a $let variable read twice, nested.
        let nested_let = |levels: usize| {
            let mut inner = Bson::String("$$ROOT".to_owned());
            for _ in 0..levels {
                inner = Bson::Document(doc! {"$let": {"vars": {"v": [inner.clone(), inner]}, "in": ["$$v", "$$v"]}});
            }
            inner
        };
        let project = |levels| copy(vec![Bson::Document(doc! {"$project": {"a": nested_let(levels)}})]);
        assert_eq!(project(7).unwrap().len(), 1);
        assert!(copies_too_much(&project(12), "bytes of values to build one document"));
        // Across the fields of a stage: each field alone copies the document once.
        let fields: Document =
            (0..1000).map(|index| (format!("a{index}"), Bson::String("$$ROOT".to_owned()))).collect();
        let many = Bson::Document(doc! {"$set": fields});
        assert_eq!(copy(vec![many.clone()]).unwrap().len(), 1);
        assert!(copies_too_much(&copy(vec![many; 2]), "bytes of values to build one document"));
        // And across the elements of an array that a field computes in.
        let elements = |count: usize| {
            let stored = doc! {"_id": 1, "s": "x".repeat(100_000), "arr": vec![Bson::Document(doc! {}); count]};
            let stages =
                vec![Bson::Document(doc! {"$set": {"arr.f": "$s"}}), Bson::Document(doc! {"$project": {"_id": 1}})];
            run_on(stored, stages)
        };
        assert_eq!(elements(1000).unwrap().len(), 1);
        assert!(copies_too_much(&elements(3000), "bytes of values to build one document"));
        // An expression outside a stage that builds documents has an allowance of its own.
        let compare = |levels| {
            let size = Bson::Document(doc! {"$size": [nested_let(levels)]});
            copy(vec![Bson::Document(doc! {"$match": {"$expr": {"$eq": [size, 4]}}})])
        };
        assert_eq!(compare(7).unwrap().len(), 0);
        assert!(copies_too_much(&compare(12), "bytes of values to build one document"));
    }

    #[test]
    fn what_an_expression_only_reads_is_not_charged() {
        // A large stored array read once, or kept twice: nothing multiplies it, and servers answer.
        let stored = doc! {"_id": 1, "a": (0..1_400_000).collect::<Vec<i32>>()};
        let filter = doc! {"$size": {"$filter": {"input": "$a", "cond": {"$gt": ["$$this", 0]}}}};
        let mapped = doc! {"$size": {"$map": {"input": "$a", "in": {"$add": ["$$this", 1]}}}};
        let stages = vec![
            Bson::Document(doc! {"$set": {"n": filter.clone(), "m": mapped}}),
            Bson::Document(doc! {"$match": {"$expr": {"$gt": [filter, 0]}}}),
            Bson::Document(doc! {"$set": {"b": "$a", "c": "$a"}}),
            Bson::Document(doc! {"$project": {"n": 1, "m": 1}}),
        ];
        assert_eq!(run_on(stored, stages).unwrap(), vec![doc! {"_id": 1, "n": 1_399_999, "m": 1_400_000}]);
    }

    #[test]
    fn an_unwind_that_copies_a_large_document_for_each_element_is_refused() {
        // #581: one copy of the document for each element after the first, made at once.
        let unwind = Bson::Document(doc! {"$unwind": "$u"});
        let stored =
            |elements: i32, size: usize| doc! {"_id": 1, "s": "x".repeat(size), "u": (0..elements).collect::<Vec<_>>()};
        assert_eq!(run_on(stored(1000, 10_000), vec![unwind.clone()]).unwrap().len(), 1000);
        let project = Bson::Document(doc! {"$project": {"_id": 1}});
        assert_eq!(run_on(stored(1, 100 << 20), vec![unwind.clone(), project]).unwrap().len(), 1); // no copy
        let refused = run_on(stored(1000, 300_000), vec![unwind.clone()]);
        assert!(copies_too_much(&refused, "$unwind of an array of 1000 elements"), "{refused:?}");
        // A small document unwinds a large array.
        assert_eq!(run_on(stored(100_000, 0), vec![unwind]).unwrap().len(), 100_000);
    }

    #[test]
    fn a_pipeline_of_1000_stages_runs_within_the_stack_of_a_thread() {
        // `$sort` and `$group` run before the stages after them rather than beneath them, and a
        // document of 455 levels is read and copied under the frames of the other stages.
        let group = Bson::Document(doc! {"$group": {"_id": "$_id", "x": {"$first": "$x"}}});
        assert_eq!(run(vec![group; 1000]).unwrap(), vec![doc! {"_id": 1, "x": 1}]);
        let sort = Bson::Document(doc! {"$sort": {"x": 1, "_id": -1}});
        let unwind = Bson::Document(doc! {"$unwind": {"path": "$u", "preserveNullAndEmptyArrays": true}});
        let stages = [sort, unwind].into_iter().cycle().take(1000).collect();
        assert_eq!(run(stages).unwrap(), vec![doc! {"_id": 1, "x": 1}]);
        let mut stages = vec![Bson::Document(doc! {"$replaceWith": {"a": nested(90, "$$ROOT"), "x": 1}}); 5];
        let compare = Bson::Document(doc! {"$match": {"$expr": {"$eq": ["$$ROOT", "$$ROOT"]}}});
        let copy = Bson::Document(doc! {"$set": {"c": "$a"}});
        stages.extend([compare, copy].into_iter().cycle().take(994));
        stages.push(Bson::Document(doc! {"$replaceWith": {"b": 1}}));
        assert_eq!(run(stages).unwrap(), vec![doc! {"b": 1}]);
    }

    #[test]
    fn a_sort_before_a_skip_past_its_limit_still_sorts() {
        // As on a server: a $sort runs, and fails, though the $skip after its limit leaves
        // nothing; without a $sort, the query layer reads nothing.
        let run = |stages: Vec<Document>, stored: &[Document]| {
            let pipeline = Bson::Array(stages.into_iter().map(Bson::Document).collect());
            let Value::Array(stages) = Value::from(&pipeline) else { unreachable!() };
            let docs: Vec<Doc<'_>> = stored.iter().map(Doc::Owned).collect();
            Pipeline::parse(stages, "db", &Options::default())?.run(&docs, &NoCollections, &Context::default())
        };
        let parallel = [doc! {"_id": 1, "a": [1, 2], "b": [3, 4]}, doc! {"_id": 2, "a": 1, "b": 1}];
        let sort = doc! {"$sort": {"a": 1, "b": 1}};
        let error = run(vec![sort.clone(), doc! {"$limit": 2}, doc! {"$skip": 5}], &parallel).unwrap_err();
        assert!(error.message().ends_with("cannot sort with keys that are parallel arrays"), "{error}");
        let sized = [doc! {"_id": 1, "a": [1]}, doc! {"_id": 2, "a": [2]}, doc! {"_id": 3, "a": "x"}];
        let size = doc! {"$match": {"$expr": {"$gt": [{"$size": "$a"}, 0]}}};
        assert_eq!(run(vec![size.clone(), doc! {"$limit": 2}, doc! {"$skip": 5}], &sized).unwrap(), vec![]);
        assert_eq!(run(vec![size.clone(), doc! {"$limit": 3}, doc! {"$skip": 5}], &sized).unwrap(), vec![]);
        let error = run(vec![size, doc! {"$sort": {"_id": 1}}, doc! {"$limit": 2}, doc! {"$skip": 5}], &sized);
        assert_eq!(error.unwrap_err().code(), Some(17124));
    }
}
