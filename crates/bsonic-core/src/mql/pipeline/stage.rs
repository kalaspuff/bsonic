//! The stages of a pipeline, parsed as the server parses them (`DocumentSource*::createFromBson`),
//! with its errors in its order.

use bson::{Bson, Document, doc};

use super::group::Group;
use super::lookup::Lookup;
use super::{Item, Stream};
use crate::mql::Options;
use crate::mql::budget::{self, Held};
use crate::mql::dependencies::{Changes, Dependencies};
use crate::mql::display;
use crate::mql::document::Val;
use crate::mql::error::{Error, Result, codes};
use crate::mql::expression::{Context, Expression, fields_footprint};
use crate::mql::field_path;
use crate::mql::filter::{Filter, integer_to_long};
use crate::mql::order::{SortSource, SortSpec};
use crate::mql::projection::{Policy, Projection, context};
use crate::mql::size;
use crate::mql::value::{Doc, Value, type_name};

/// A stage of a pipeline.
#[derive(Clone, Debug)]
pub(super) enum Stage {
    /// `$match`.
    Match(Match),
    /// `$sort`, with the limit it took in.
    Sort(Sort),
    /// `$skip`.
    Skip(u64),
    /// `$limit`.
    Limit(u64),
    /// `$project` and `$unset`, and the second half of `$count`: an inclusion or an exclusion.
    Project(Box<Projection>),
    /// `$set` and `$addFields`.
    AddFields(Box<Projection>),
    /// `$replaceRoot` and `$replaceWith`.
    ReplaceRoot(ReplaceRoot),
    /// `$unwind`.
    Unwind(Unwind),
    /// `$group`, and the first half of `$count`.
    Group(Box<Group>),
    /// `$lookup`, with the `$unwind` of its results it took in.
    Lookup(Box<Lookup>),
}

/// A `$match` stage: the filter, and the document it was parsed from (to split and join it).
#[derive(Clone, Debug)]
pub(super) struct Match {
    pub spec: Document,
    pub filter: Filter,
}

impl Match {
    /// Parses a `$match` filter.
    pub fn new(spec: Document, options: &Options) -> Result<Match> {
        let filter = Filter::parse_match(Doc::Owned(&spec), options)?;
        Ok(Match { spec, filter })
    }

    /// Whether the filter is empty (`{}`): the optimizer removes such stages.
    pub fn is_empty(&self) -> bool {
        self.spec.is_empty()
    }
}

/// A `$sort` stage.
#[derive(Clone, Debug)]
pub(super) struct Sort {
    pub spec: SortSpec,
    /// How many sorted documents the stages after it take (a `$limit` it took in).
    pub limit: Option<u64>,
}

impl Sort {
    /// Keeps the smaller of the limits (`SortExecutor::setLimit`).
    pub fn set_limit(&mut self, limit: u64) {
        if self.limit.is_none_or(|current| limit < current) {
            self.limit = Some(limit);
        }
    }

    /// Sorts the documents, keeping as many as the limit it took in. The server makes each
    /// document's sort key as the document arrives, so a document whose key fails (two arrays to
    /// sort by) stops the sort before the documents after it are read. The engine makes the keys
    /// once all have arrived, in the same order: when reading one fails, the keys of those before
    /// it are made first, and the error of the first that fails wins.
    ///
    /// The documents are held in the command's budget ([`budget`]) until they are passed on.
    /// Without `allowDiskUse`, a server refuses to hold more than 100 MiB of them (as it counts
    /// them: a stored document its BSON, one a stage built about what [`size::Size::approximate`]
    /// counts); a sort that took in a limit holds only the documents it keeps, which are counted
    /// once sorted.
    pub fn run<'a>(&self, input: Stream<'a>, context: &Context) -> Result<Holding<'a>> {
        let mut items: Vec<(Item<'a>, usize)> = Vec::new();
        let mut held = Held::default();
        let mut used = 0usize;
        let limited = !context.allow_disk_use;
        let fail = |items: &[(Item<'a>, usize)], error: Error| -> Error {
            for (item, _) in items {
                if let Err(error) = self.spec.key(item.doc()) {
                    return error;
                }
            }
            error
        };
        for item in input {
            let item = match item {
                Ok(item) => item,
                Err(error) => return Err(fail(&items, error)),
            };
            let (bytes, counted) = held_size(&item, limited && self.limit.is_none());
            if let Err(error) = held.add(bytes, "the documents $sort sorts") {
                return Err(fail(&items, error));
            }
            items.push((item, bytes));
            used = used.saturating_add(counted);
            if used > budget::SERVER_MEMORY_LIMIT {
                return Err(fail(&items, sort_exceeded()));
            }
        }
        let limit = self.limit.map(|limit| usize::try_from(limit).unwrap_or(usize::MAX));
        let sorted = self.spec.sort(items, limit, |(item, _)| item.doc())?;
        if limit.is_some() {
            held.release(held.bytes() - sorted.iter().map(|(_, bytes)| bytes).sum::<usize>());
            if limited
                && sorted.iter().map(|(item, _)| held_size(item, true).1).sum::<usize>() > budget::SERVER_MEMORY_LIMIT
            {
                return Err(sort_exceeded());
            }
        }
        Ok(Holding { items: sorted.into_iter(), held })
    }
}

/// What the engine holds of a document a `$sort` holds, and, when `counted`, what a server counts
/// of it: a stored document is the engine's (it holds a reference) and its BSON on a server; one a
/// stage built counts its values as both count them ([`size::Size`]).
fn held_size(item: &Item<'_>, counted: bool) -> (usize, usize) {
    let size = match item {
        Item::Stored(document) => {
            return (budget::VALUE_BYTES, if counted { size::bson_document(*document) } else { 0 });
        }
        Item::Bson(document) => size::of(Value::Document(Doc::Owned(document))),
        Item::Fields(fields) => size::of_document(fields),
    };
    (size.footprint(), if counted { size.approximate() } else { 0 })
}

/// A server's refusal of a sort that holds more than it holds in memory, without `allowDiskUse`.
fn sort_exceeded() -> Error {
    Error::server(
        codes::NO_DISK_USE_ALLOWED,
        format!(
            "Sort exceeded memory limit of {} bytes, but did not opt in to external sorting.",
            budget::SERVER_MEMORY_LIMIT
        ),
    )
}

/// The documents a blocking stage (`$sort`, `$group`) passes on, each with the bytes it holds in
/// the command's budget, given back as the document goes on to the next stage.
pub(super) struct Holding<'a> {
    pub(super) items: std::vec::IntoIter<(Item<'a>, usize)>,
    pub(super) held: Held,
}

impl<'a> Iterator for Holding<'a> {
    type Item = Result<Item<'a>>;

    fn next(&mut self) -> Option<Self::Item> {
        let (item, bytes) = self.items.next()?;
        self.held.release(bytes);
        Some(Ok(item))
    }
}

/// A `$replaceRoot` or `$replaceWith` stage.
#[derive(Clone, Debug)]
pub(super) struct ReplaceRoot {
    pub expression: Expression,
    /// How its error names the new root.
    pub opener: &'static str,
}

impl ReplaceRoot {
    /// The document the expression makes of a document, which must be an object
    /// (`ReplaceRootTransformation::applyTransformation`).
    pub fn apply<'a>(&self, item: Item<'a>, context: &Context) -> Result<Item<'a>> {
        let value = self.expression.evaluate_val(item.doc(), context)?;
        let value = match value.map(Item::from_val_or_value) {
            Some(Ok(document)) => return Ok(document),
            Some(Err(value)) => Some(value),
            None => None,
        };
        let shown = value.as_ref().map(Val::as_value);
        Err(Error::server(
            40228,
            format!(
                "{} must evaluate to an object, but resulting value was: {}. Type of resulting value: '{}'. \
                 Input document: {}",
                self.opener,
                display::pipeline_value(shown),
                shown.map_or("missing", |value| type_name(value.element_type())),
                display::pipeline_value(Some(Value::Document(item.doc()))),
            ),
        ))
    }
}

/// An `$unwind` stage.
#[derive(Clone, Debug)]
pub(super) struct Unwind {
    /// The dotted path to the array, without its `$`.
    pub path: String,
    pub parts: Vec<String>,
    /// `includeArrayIndex`, split.
    pub index: Option<Vec<String>>,
    pub preserve: bool,
    /// The smallest `$limit` the optimizer copied in front of it.
    pub smallest_limit_pushed: Option<u64>,
}

impl Unwind {
    /// What the stage changes: the unwound path and the index path.
    pub fn changes(&self) -> Changes {
        let mut paths = vec![self.path.clone()];
        if let Some(index) = &self.index {
            paths.push(index.join("."));
        }
        Changes::paths(paths)
    }

    /// Unwinds one document (`DocumentSourceUnwind::Unwinder`): one document for each element
    /// of the array at the path, which does not go through arrays on the way. A value that is
    /// not an array passes as it is, and null, a missing value or an empty array only with
    /// `preserveNullAndEmptyArrays` (an empty array removed). The index is a long, or null for
    /// a document that was not unwound.
    ///
    /// The documents of one document are made at once: refused (as what the engine does not
    /// implement) when its copies would take more than [`MAX_UNWOUND_BYTES`].
    pub fn apply<'a>(&self, item: Item<'a>, out: &mut Vec<Item<'a>>) -> Result<()> {
        let empty = match nested(item.doc(), &self.parts) {
            Some(Value::Array(items)) => items.iter().next().is_none(),
            Some(Value::Null | Value::Undefined) | None if !self.preserve => return Ok(()),
            _ => {
                // Not an array, or null or missing and preserved.
                match &self.index {
                    None => out.push(item),
                    Some(index) => {
                        let mut fields = item.into_fields();
                        fields.set_nested(index, Some(Val::Bson(Bson::Null)));
                        out.push(Item::Fields(fields));
                    }
                }
                return Ok(());
            }
        };
        if empty {
            if self.preserve {
                let mut fields = item.into_fields();
                fields.set_nested(&self.parts, None);
                if let Some(index) = &self.index {
                    fields.set_nested(index, Some(Val::Bson(Bson::Null)));
                }
                out.push(Item::Fields(fields));
            }
            return Ok(());
        }
        // The array leaves the document before it is copied for each element, and the last
        // element takes the document itself.
        let mut base = item.into_fields();
        let elements: Vec<Val> = match base.take_nested(&self.parts) {
            Some(Val::Array(items)) => items,
            Some(Val::Bson(Bson::Array(items))) => items.into_iter().map(Val::Bson).collect(),
            _ => Vec::new(),
        };
        let last = elements.len().saturating_sub(1);
        if last > 0 && last.saturating_mul(fields_footprint(&base)) > MAX_UNWOUND_BYTES {
            return Err(Error::not_implemented(format!(
                "$unwind of an array of {} elements in a document whose other fields take {} bytes: more than \
                 {MAX_UNWOUND_BYTES} bytes of copies of one document (servers stream the documents $unwind makes)",
                elements.len(),
                fields_footprint(&base)
            )));
        }
        out.reserve(elements.len());
        for (position, element) in elements.into_iter().enumerate() {
            let mut fields = if position == last { std::mem::take(&mut base) } else { base.clone() };
            fields.set_nested(&self.parts, Some(element));
            if let Some(index) = &self.index {
                fields.set_nested(index, Some(Val::Bson(Bson::Int64(i64::try_from(position).unwrap_or(i64::MAX)))));
            }
            out.push(Item::Fields(fields));
        }
        Ok(())
    }
}

/// The most bytes, as MongoDB counts them, of the copies of one document that `$unwind` makes
/// for the elements of its array after the first: the in-memory MongoDB makes them at once and
/// holds them, where servers stream them ([`budget::MAX_BUILT_BYTES`]).
const MAX_UNWOUND_BYTES: usize = budget::MAX_BUILT_BYTES;

/// The value at a dotted path, through documents only (`Document::getNestedField`).
fn nested<'d>(document: Doc<'d>, parts: &[String]) -> Option<Value<'d>> {
    let (last, path) = parts.split_last()?;
    let mut current = document;
    for part in path {
        match current.get(part)? {
            Value::Document(next) => current = next,
            _ => return None,
        }
    }
    current.get(last)
}

impl Stage {
    /// What the stage changes of the documents it passes on (`getModifiedPaths`).
    pub fn changes(&self) -> Changes {
        match self {
            Stage::Match(_) | Stage::Skip(_) | Stage::Limit(_) | Stage::Sort(_) => Changes::paths(Vec::<String>::new()),
            Stage::Project(projection) | Stage::AddFields(projection) => projection.changes(),
            Stage::ReplaceRoot(_) => Changes::all(),
            Stage::Unwind(unwind) => unwind.changes(),
            Stage::Group(group) => group.changes(),
            Stage::Lookup(lookup) => lookup.changes(),
        }
    }

    /// Records what the stage reads (`getDependencies`). Returns whether the stage passes on
    /// nothing it does not read itself (`EXHAUSTIVE_FIELDS`): what later stages read does not
    /// count then.
    pub fn add_dependencies(&self, dependencies: &mut Dependencies) -> bool {
        match self {
            Stage::Match(stage) => {
                super::split::add_filter_dependencies(&stage.spec, dependencies);
                false
            }
            Stage::Sort(sort) => {
                for (path, _) in sort.spec.pattern() {
                    dependencies.add(path);
                }
                false
            }
            Stage::Skip(_) | Stage::Limit(_) => false,
            Stage::Project(projection) | Stage::AddFields(projection) => projection.add_dependencies(dependencies),
            Stage::ReplaceRoot(replace) => {
                replace.expression.add_dependencies(dependencies);
                true
            }
            Stage::Unwind(unwind) => {
                dependencies.add(&unwind.path);
                false
            }
            Stage::Group(group) => {
                group.add_dependencies(dependencies);
                true
            }
            Stage::Lookup(lookup) => {
                dependencies.add(&lookup.local_dependency());
                false
            }
        }
    }

    /// Whether the stage copies the documents it passes on (`$project`, `$set`, `$unwind`,
    /// `$lookup`), with every field it does not remove.
    pub fn copies_documents(&self) -> bool {
        matches!(self, Stage::Project(_) | Stage::AddFields(_) | Stage::Unwind(_) | Stage::Lookup(_))
    }

    /// Whether a `$match` after the stage may move ahead of it (`canSwapWithMatch`).
    pub fn can_swap_with_match(&self) -> bool {
        match self {
            Stage::Project(_)
            | Stage::AddFields(_)
            | Stage::ReplaceRoot(_)
            | Stage::Unwind(_)
            | Stage::Group(_)
            | Stage::Lookup(_) => true,
            Stage::Sort(sort) => sort.limit.is_none(),
            Stage::Match(_) | Stage::Skip(_) | Stage::Limit(_) => false,
        }
    }

    /// Whether a `$skip` or `$limit` after the stage may move ahead of it
    /// (`canSwapWithSkippingOrLimitingStage`): the stage passes one document on for each it takes.
    pub fn can_swap_with_skip_or_limit(&self) -> bool {
        match self {
            Stage::Project(_) | Stage::AddFields(_) | Stage::ReplaceRoot(_) => true,
            Stage::Lookup(lookup) => lookup.unwind.is_none(),
            _ => false,
        }
    }
}

/// The names of the stages of MongoDB 7.0 and 8.0 (`REGISTER_DOCUMENT_SOURCE`), which the lite
/// parse knows; the engine implements some of them.
const KNOWN_STAGES: [&str; 47] = [
    "$addFields",
    "$bucket",
    "$bucketAuto",
    "$changeStream",
    "$changeStreamSplitLargeEvent",
    "$collStats",
    "$count",
    "$currentOp",
    "$densify",
    "$documents",
    "$facet",
    "$fill",
    "$geoNear",
    "$graphLookup",
    "$group",
    "$indexStats",
    "$limit",
    "$listCatalog",
    "$listLocalSessions",
    "$listSampledQueries",
    "$listSearchIndexes",
    "$listSessions",
    "$lookup",
    "$match",
    "$merge",
    "$mergeCursors",
    "$out",
    "$planCacheStats",
    "$project",
    "$queryStats",
    "$redact",
    "$replaceRoot",
    "$replaceWith",
    "$sample",
    "$search",
    "$searchMeta",
    "$set",
    "$setVariableFromSubPipeline",
    "$setWindowFields",
    "$shardedDataDistribution",
    "$skip",
    "$sort",
    "$sortByCount",
    "$unionWith",
    "$unset",
    "$unwind",
    "$vectorSearch",
];

/// The stages MongoDB 8.0 adds.
const KNOWN_STAGES_8_0: [&str; 4] = ["$querySettings", "$listClusterCatalog", "$searchBeta", "$rankFusion"];

/// Whether the server knows a stage of the name (the lite parse refuses others, 40324).
pub fn is_known(name: &str, options: &Options) -> bool {
    KNOWN_STAGES.contains(&name) || (options.version >= crate::mql::Version::V8_0 && KNOWN_STAGES_8_0.contains(&name))
}

/// The lite parse of one stage (`LiteParsedPipeline`): the stage is an object of one field
/// whose name the server knows. Returns the stage's name and value. A stage the engine does not
/// run passes it, as on a server, which lite-parses every stage of a pipeline before it parses
/// any: such a stage is refused as it is parsed ([`parse`]), after every name was checked, so that
/// an unknown stage after it is refused as a server refuses it (40324).
pub(super) fn lite_parse<'a>(stage: Doc<'a>, database: &str, options: &Options) -> Result<(&'a str, Value<'a>)> {
    let mut fields = stage.iter();
    let (Some((name, value)), None) = (fields.next(), fields.next()) else {
        return Err(Error::server(40323, "A pipeline stage specification object must contain exactly one field."));
    };
    if !is_known(name, options) {
        // The server's internal stages (`$_internal...`) are known to it, but not for users.
        if name.starts_with("$_") {
            return Err(Error::not_implemented(format!("the {name} stage")));
        }
        return Err(Error::server(40324, format!("Unrecognized pipeline stage name: '{name}'")));
    }
    if name == "$lookup" {
        Lookup::lite_parse(value, database, options.version)?;
    } else if !deferred(name, value)? {
        return Err(Error::not_implemented(format!("the {name} stage")));
    }
    Ok((name, value))
}

/// The stages a server lite-parses with checks of their own (their specification, the namespace),
/// besides `$lookup`, `$out` and `$merge`:
/// probed on 7.0.48 and 8.0.38 with a number, a string, an empty object and an object of an
/// unknown field, each followed by an unknown stage, which the others never refused before it; and
/// the stages of 8.0 that were not probed.
const OWN_LITE_PARSE: [&str; 19] = [
    "$changeStream",
    "$collStats",
    "$currentOp",
    "$facet",
    "$graphLookup",
    "$listCatalog",
    "$listClusterCatalog",
    "$listLocalSessions",
    "$listSampledQueries",
    "$listSearchIndexes",
    "$listSessions",
    "$queryStats",
    "$querySettings",
    "$rankFusion",
    "$search",
    "$searchBeta",
    "$searchMeta",
    "$unionWith",
    "$vectorSearch",
];

/// Whether a stage the engine does not run passes its lite parse as on a server, to be refused
/// as it is parsed (after the names of the stages after it were checked): `false` refuses it at
/// once, where the server's lite parse may refuse what the engine does not check. `$out` and
/// `$merge` refuse what is not a string or an object as a server does, and pass a plain name (or
/// `{db, coll}` and `{into}` of plain names).
fn deferred(name: &str, value: Value<'_>) -> Result<bool> {
    let plain = |value: Option<Value<'_>>| {
        matches!(value, Some(Value::String(name))
            if !name.is_empty() && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'))
    };
    let fields = |spec: Doc<'_>| spec.iter().map(|(field, _)| field.to_owned()).collect::<Vec<_>>();
    match (name, value) {
        ("$out", Value::String(_)) => Ok(plain(Some(value))),
        ("$out", Value::Document(spec)) => {
            Ok(fields(spec) == ["db", "coll"] && plain(spec.get("db")) && plain(spec.get("coll")))
        }
        ("$out", _) => Err(Error::server(
            16990,
            format!("$out only supports a string or object argument, but found {}", type_name(value.element_type())),
        )),
        ("$merge", Value::String(_)) => Ok(plain(Some(value))),
        ("$merge", Value::Document(spec)) => Ok(fields(spec) == ["into"] && plain(spec.get("into"))),
        ("$merge", _) => Err(Error::type_mismatch(format!(
            "$merge requires a string or object argument, but found {}",
            type_name(value.element_type())
        ))),
        _ => Ok(!name.starts_with("$_") && !OWN_LITE_PARSE.contains(&name)),
    }
}

/// Parses one stage whose lite parse passed (`$count` gives two stages).
pub(super) fn parse(name: &str, value: Value<'_>, database: &str, options: &Options) -> Result<Vec<Stage>> {
    let stage = match name {
        "$match" => {
            let Value::Document(spec) = value else {
                return Err(Error::server(15959, "the match filter must be an expression in an object"));
            };
            Stage::Match(Match::new(spec.to_document(), options)?)
        }
        "$sort" => {
            let Value::Document(spec) = value else {
                return Err(Error::server(15973, "the $sort key specification must be an object"));
            };
            let sort = SortSpec::parse(spec, SortSource::Stage, options)?;
            Stage::Sort(Sort { spec: sort, limit: None })
        }
        "$skip" => Stage::Skip(parse_count("$skip", 5_107_200, value)?),
        "$limit" => {
            let limit = parse_count("$limit", 5_107_201, value)?;
            if limit == 0 {
                return Err(Error::server(15958, "the limit must be positive"));
            }
            Stage::Limit(limit)
        }
        "$project" => {
            let Value::Document(spec) = value else {
                return Err(Error::server(15969, "$project specification must be an object"));
            };
            let projection = Projection::parse(spec, Policy::Project, options)
                .map_err(|error| context(error, "Invalid $project"))?;
            Stage::Project(Box::new(projection))
        }
        "$unset" => Stage::Project(Box::new(Projection::parse_unset(value, options)?)),
        "$set" | "$addFields" => {
            let Value::Document(spec) = value else {
                return Err(Error::server(
                    40272,
                    format!("{name} specification stage must be an object, got {}", type_name(value.element_type())),
                ));
            };
            let projection = Projection::parse_add_fields(spec, options)
                .map_err(|error| context(error, &format!("Invalid {name}")))?;
            Stage::AddFields(Box::new(projection))
        }
        "$replaceRoot" => Stage::ReplaceRoot(parse_replace_root(value, options)?),
        "$replaceWith" => Stage::ReplaceRoot(ReplaceRoot {
            expression: Expression::parse(value, options)?,
            opener: "'replacement document' ",
        }),
        "$unwind" => Stage::Unwind(parse_unwind(value, options)?),
        "$group" => Stage::Group(Box::new(Group::parse(value, options)?)),
        "$count" => return parse_count_stage(value, options),
        "$lookup" => Stage::Lookup(Box::new(Lookup::parse(value, database, options)?)),
        _ => return Err(Error::not_implemented(format!("the {name} stage"))),
    };
    Ok(vec![stage])
}

/// The count of `$skip` and `$limit` (`parseIntegerElementToNonNegativeLong`).
fn parse_count(name: &str, code: i32, value: Value<'_>) -> Result<u64> {
    let problem = match integer_to_long(name, value) {
        Ok(number) => match u64::try_from(number) {
            Ok(number) => return Ok(number),
            Err(_) => format!(
                "Expected a non-negative number in: {}",
                crate::mql::display::element(name, value, crate::mql::display::Length::Full)
            ),
        },
        Err(error) => error.message().into_owned(),
    };
    Err(Error::server(code, format!("invalid argument to {name} stage: {problem}")))
}

/// `$replaceRoot: {newRoot: <expression>}` (`ReplaceRootSpec`, an IDL struct).
fn parse_replace_root(value: Value<'_>, options: &Options) -> Result<ReplaceRoot> {
    let Value::Document(spec) = value else {
        return Err(Error::server(
            40229,
            format!(
                "expected an object as specification for $replaceRoot stage, got {}",
                type_name(value.element_type())
            ),
        ));
    };
    let mut new_root = None;
    for (name, value) in spec.iter() {
        match name {
            "newRoot" if new_root.is_some() => {
                return Err(Error::server(40413, "BSON field '$replaceRoot.newRoot' is a duplicate field"));
            }
            "newRoot" => new_root = Some(value),
            _ => return Err(Error::server(40415, format!("BSON field '$replaceRoot.{name}' is an unknown field."))),
        }
    }
    let Some(new_root) = new_root else {
        return Err(Error::server(40414, "BSON field '$replaceRoot.newRoot' is missing but a required field"));
    };
    Ok(ReplaceRoot { expression: Expression::parse(new_root, options)?, opener: "'newRoot' expression " })
}

/// `$unwind: "$path"` or `{path, includeArrayIndex, preserveNullAndEmptyArrays}`.
fn parse_unwind(value: Value<'_>, options: &Options) -> Result<Unwind> {
    let mut path = "";
    let mut index: Option<&str> = None;
    let mut preserve = false;
    match value {
        Value::String(text) => path = text,
        Value::Document(spec) => {
            for (name, value) in spec.iter() {
                match name {
                    "path" => {
                        let Value::String(text) = value else {
                            return Err(Error::server(
                                28808,
                                format!(
                                    "expected a string as the path for $unwind stage, got {}",
                                    type_name(value.element_type())
                                ),
                            ));
                        };
                        path = text;
                    }
                    "preserveNullAndEmptyArrays" => {
                        let Value::Boolean(flag) = value else {
                            return Err(Error::server(
                                28809,
                                format!(
                                    "expected a boolean for the preserveNullAndEmptyArrays option to $unwind stage, got {}",
                                    type_name(value.element_type())
                                ),
                            ));
                        };
                        preserve = flag;
                    }
                    "includeArrayIndex" => {
                        let text = match value {
                            Value::String(text) if !text.is_empty() => text,
                            _ => {
                                return Err(Error::server(
                                    28810,
                                    format!(
                                        "expected a non-empty string for the includeArrayIndex  option to $unwind stage, got {}",
                                        type_name(value.element_type())
                                    ),
                                ));
                            }
                        };
                        if text.starts_with('$') {
                            return Err(Error::server(
                                28822,
                                format!(
                                    "includeArrayIndex option to $unwind stage should not be prefixed with a '$': {text}"
                                ),
                            ));
                        }
                        index = Some(text);
                    }
                    _ => return Err(Error::server(28811, format!("unrecognized option to $unwind stage: {name}"))),
                }
            }
        }
        _ => {
            return Err(Error::server(
                15981,
                format!(
                    "expected either a string or an object as specification for $unwind stage, got {}",
                    type_name(value.element_type())
                ),
            ));
        }
    }
    if path.is_empty() {
        return Err(Error::server(28812, "no path specified to $unwind stage"));
    }
    if !path.starts_with('$') {
        return Err(Error::server(
            28818,
            format!("path option to $unwind stage should be prefixed with a '$': {path}"),
        ));
    }
    // `Expression::removeFieldPrefix`.
    if path.contains('\0') {
        return Err(Error::server(16419, "field path must not contain embedded null characters"));
    }
    let path = &path[1..];
    field_path::validate(path, options.version)?;
    if let Some(index) = index {
        field_path::validate(index, options.version)?;
    }
    Ok(Unwind {
        path: path.to_owned(),
        parts: path.split('.').map(str::to_owned).collect(),
        index: index.map(|index| index.split('.').map(str::to_owned).collect()),
        preserve,
        smallest_limit_pushed: None,
    })
}

/// `$count: "name"`: `$group: {_id: null, name: {$sum: 1}}` and `$project: {_id: 0, name: 1}`.
fn parse_count_stage(value: Value<'_>, options: &Options) -> Result<Vec<Stage>> {
    let name = match value {
        Value::String(name) => name,
        _ => return Err(Error::server(40156, "the count field must be a non-empty string")),
    };
    if name.is_empty() {
        return Err(Error::server(40157, "the count field must be a non-empty string"));
    }
    if name.starts_with('$') {
        return Err(Error::server(40158, "the count field cannot be a $-prefixed path"));
    }
    if name.contains('\0') {
        return Err(Error::server(40159, "the count field cannot contain a null byte"));
    }
    if name.contains('.') {
        return Err(Error::server(40160, "the count field cannot contain '.'"));
    }
    if name == "_id" {
        // `{_id: null, _id: {$sum: 1}}`.
        return Err(Error::server(15948, "a group's _id may only be specified once"));
    }
    let mut group = doc! {"_id": Bson::Null};
    group.insert(name, doc! {"$sum": 1});
    let mut project = doc! {"_id": 0};
    project.insert(name, 1);
    let group = Group::parse(Value::Document(Doc::Owned(&group)), options)?;
    let project = Projection::parse(Doc::Owned(&project), Policy::Project, options)
        .map_err(|error| context(error, "Invalid $project"))?;
    Ok(vec![Stage::Group(Box::new(group)), Stage::Project(Box::new(project))])
}
