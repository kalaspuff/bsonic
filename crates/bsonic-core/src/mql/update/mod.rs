//! Updates: documents of update operators (`{$set: {...}, $inc: {...}}`), replacement documents
//! and upserts, applied as the server applies them.
//!
//! [`Update::parse`] reads the `u` of an update statement with its `arrayFilters`, refusing what
//! the server refuses with its codes and messages: unknown operators, conflicting paths, unused
//! array filters, invalid arguments. [`Update::apply`] changes one stored document and
//! [`Update::upsert`] makes the document an upsert inserts when its filter matches nothing.
//!
//! What it covers: `$set`, `$setOnInsert`, `$unset`, `$inc`, `$mul`, `$min`, `$max`, `$rename`,
//! `$currentDate`, `$push` (with `$each`, `$slice`, `$sort` and `$position`), `$addToSet` (with
//! `$each`), `$pull`, `$pullAll` and `$pop`; `$[]` and `$[<identifier>]` with array filters;
//! replacements, with the immutable `_id`; pipeline-style updates (`[{$set: ...}, {$unset: ...}]`)
//! of the stages an update takes, whose result replaces the document. The positional `$` and
//! `$bit` are refused with [`Error::NotImplemented`].
//!
//! The server's own order is kept where it is visible: fields an update creates come in the
//! order of its paths (numeric names by value, then by bytes), equal elements of a `$push` with
//! `$sort` end up where the server's sort puts them, and a document that fails part-way is
//! left unchanged. One order is not the server's: the fields an upsert copies from its filter.
//! The server writes them in the order of a hash table whose seed changes when it restarts; the
//! engine writes them sorted by path.

pub mod diff;
mod modifier;
mod number;
mod storage;
mod tree;

pub(crate) use self::storage::{check_insert_depth, check_insert_id};

use std::collections::BTreeMap;

use bson::{Bson, DateTime, Document, RawDocumentBuf, Timestamp};

use self::modifier::{Env, Op};
use self::tree::{Apply, ArrayFilters, Internal, Parse};
use super::compare::compare;
use super::depth;
use super::display::{self, Length};
use super::error::{Error, Result, codes};
use super::expression::Context;
use super::filter::{Filter, Node};
use super::pipeline::UpdatePipeline;
use super::value::{Doc, Value, type_name};
use super::{Collator, Options, Version};

/// The clock of `$currentDate` and of the empty timestamps (`Timestamp(0, 0)`) at the top level
/// of replacements.
pub trait Clock {
    /// The current time, for dates.
    fn now(&mut self) -> DateTime;

    /// A new timestamp, later than every one before it (the server's cluster time).
    fn tick(&mut self) -> Timestamp;
}

/// The clock of the operating system. Its timestamps count up within a second, as the server's
/// cluster time does.
#[derive(Clone, Debug, Default)]
pub struct SystemClock {
    last: Option<Timestamp>,
}

impl Clock for SystemClock {
    fn now(&mut self) -> DateTime {
        DateTime::now()
    }

    fn tick(&mut self) -> Timestamp {
        let seconds = u32::try_from(DateTime::now().timestamp_millis() / 1000).unwrap_or(u32::MAX);
        let next = match self.last {
            Some(last) if last.time >= seconds => Timestamp { time: last.time, increment: last.increment + 1 },
            _ => Timestamp { time: seconds, increment: 1 },
        };
        self.last = Some(next);
        next
    }
}

/// A parsed update.
#[derive(Clone, Debug)]
pub struct Update {
    kind: Kind,
    filters: ArrayFilters,
    collator: Collator,
    version: Version,
}

/// What the oplog records of a document an update changed (`UpdateDriver::update`).
#[derive(Clone, Debug, PartialEq)]
pub enum Logged {
    /// The changes, as a `$v: 2` delta (`diff`): an update event.
    Delta(RawDocumentBuf),
    /// The whole new document: a replace event.
    Replacement,
}

#[derive(Clone, Debug)]
enum Kind {
    Operators(Internal),
    Replacement(Document),
    /// The stages, and the `$$NOW` of the command (the same for every document it changes).
    Pipeline(Box<UpdatePipeline>, DateTime),
}

impl Update {
    /// Parses the `u` of an update statement as the `update` command does: a document whose
    /// first field starts with `$` holds update operators, any other document replaces the
    /// stored one, and an array is a pipeline, whose `$$NOW` is the time it is parsed at.
    /// `multi` refuses replacements, as `updateMany` does.
    ///
    /// One that nests deeper than the server takes is refused first, as the `u` and the
    /// `arrayFilters` of an update statement that drivers send in a document sequence
    /// ([`depth::check`]).
    pub fn parse(update: Value<'_>, array_filters: &[Doc<'_>], multi: bool, options: &Options) -> Result<Update> {
        check_depth(update, array_filters)?;
        let filters = parse_array_filters(array_filters, options)?;
        match update {
            Value::Array(stages) => {
                if !array_filters.is_empty() {
                    return Err(Error::failed_to_parse("arrayFilters may not be specified for pipeline-style updates"));
                }
                let pipeline = UpdatePipeline::parse(stages, options)?;
                Ok(Update {
                    kind: Kind::Pipeline(Box::new(pipeline), DateTime::now()),
                    filters,
                    collator: options.collator.clone(),
                    version: options.version,
                })
            }
            Value::Document(document) if document.first().is_some_and(|(key, _)| key.starts_with('$')) => {
                Self::operators_with(document, filters, options)
            }
            Value::Document(document) => {
                if multi {
                    return Err(Error::failed_to_parse("multi update is not supported for replacement-style update"));
                }
                Ok(Update {
                    kind: Kind::Replacement(document.to_document()),
                    filters,
                    collator: options.collator.clone(),
                    version: options.version,
                })
            }
            other => Err(Error::type_mismatch(format!(
                "Update argument must be either an object or an array, not {}",
                type_name(other.element_type())
            ))),
        }
    }

    /// What the server checks of an update's `u` as it parses the command, whose failure fails
    /// the command rather than the statement (a write error): the lite parse of a pipeline's
    /// stages. [`Update::parse`] checks it too.
    pub fn check_command(update: Value<'_>, options: &Options) -> Result<()> {
        match update {
            Value::Array(stages) => UpdatePipeline::check_command(stages, options),
            _ => Ok(()),
        }
    }

    /// Parses a document of update operators (nested no deeper than [`Update::parse`] takes).
    pub fn operators(update: Doc<'_>, array_filters: &[Doc<'_>], options: &Options) -> Result<Update> {
        check_depth(Value::Document(update), array_filters)?;
        let filters = parse_array_filters(array_filters, options)?;
        Self::operators_with(update, filters, options)
    }

    /// Parses a replacement document (nested no deeper than [`Update::parse`] takes).
    pub fn replacement(replacement: Doc<'_>, options: &Options) -> Result<Update> {
        check_depth(Value::Document(replacement), &[])?;
        Ok(Update {
            kind: Kind::Replacement(replacement.to_document()),
            filters: BTreeMap::new(),
            collator: options.collator.clone(),
            version: options.version,
        })
    }

    fn operators_with(update: Doc<'_>, filters: ArrayFilters, options: &Options) -> Result<Update> {
        let mut root = Internal::root();
        let mut parse = Parse { filters: &filters, found: Default::default(), options, positional: false };
        for (name, fields) in update.iter() {
            let Some(op) = Op::from_name(name) else {
                return Err(Error::failed_to_parse(format!(
                    "Unknown modifier: {name}. Expected a valid update modifier or pipeline-style update specified \
                     as an array"
                )));
            };
            let Value::Document(fields) = fields else {
                return Err(Error::failed_to_parse(format!(
                    "Modifiers operate on fields but we found type {} instead. For example: {{$mod: {{<field>: ...}}}} \
                     not {{{}}}",
                    type_name(fields.element_type()),
                    display::element(name, fields, Length::Short)
                )));
            };
            for (field, value) in fields.iter() {
                parse.merge(&mut root, op, field, value)?;
            }
        }
        for identifier in filters.keys() {
            if !parse.found.contains(identifier) {
                return Err(Error::failed_to_parse(format!(
                    "The array filter for identifier '{identifier}' was not used in the update {}",
                    display::document(update, Length::Short)
                )));
            }
        }
        if parse.positional {
            return Err(Error::not_implemented("the positional $ update operator"));
        }
        Ok(Update {
            kind: Kind::Operators(root),
            filters,
            collator: options.collator.clone(),
            version: options.version,
        })
    }

    /// Whether this is a replacement document.
    pub fn is_replacement(&self) -> bool {
        matches!(self.kind, Kind::Replacement(_))
    }

    /// The context the stages of a pipeline-style update run in.
    fn context(now: DateTime) -> Context {
        Context { now, ..Context::default() }
    }

    /// Applies the update to a stored document: the updated document, or `None` when the update
    /// changes nothing. On an error the document is not changed.
    pub fn apply(&self, document: &Document, clock: &mut dyn Clock) -> Result<Option<Document>> {
        Ok(self.apply_with(document, clock, false)?.map(|(updated, _)| updated))
    }

    /// [`Update::apply`], with what the oplog records of the change: the changes the operators
    /// made, as the server logs them; the whole document for a replacement; for a pipeline, the
    /// difference between the two documents unless it is no smaller than the new document
    /// (`doc_diff::computeOplogDiff`).
    pub fn apply_logged(&self, document: &Document, clock: &mut dyn Clock) -> Result<Option<(Document, Logged)>> {
        Ok(self
            .apply_with(document, clock, true)?
            .map(|(updated, logged)| (updated, logged.unwrap_or(Logged::Replacement))))
    }

    fn apply_with(
        &self,
        document: &Document,
        clock: &mut dyn Clock,
        log: bool,
    ) -> Result<Option<(Document, Option<Logged>)>> {
        let mut logged = None;
        let updated = match &self.kind {
            Kind::Operators(tree) => {
                let mut root = Bson::Document(document.clone());
                let env = Env { collator: &self.collator, clock, version: self.version };
                let mut apply = Apply::new(&mut root, false, true, &self.filters, env);
                if log {
                    apply = apply.logged();
                }
                if !apply.run(tree)? {
                    return Ok(None);
                }
                logged = apply.log.take().map(|log| Logged::Delta(log.diff()));
                into_document(root)
            }
            Kind::Replacement(replacement) => {
                let replacement = with_cluster_times(replacement, clock);
                // The same bytes change nothing; nor does an empty replacement of a document that
                // has only its `_id`, which the replacement keeps: nothing is removed or added.
                if bytes(document) == bytes(&replacement)
                    || (replacement.is_empty() && document.keys().all(|key| key == "_id"))
                {
                    return Ok(None);
                }
                let updated = replace(document, &replacement, true)?;
                id_first(updated)
            }
            Kind::Pipeline(pipeline, now) => {
                // `PipelineExecutor`: the stages' result replaces the document, and the same bytes
                // change nothing.
                let replacement = pipeline.apply(Doc::Owned(document), &Self::context(*now))?;
                if bytes(document) == bytes(&replacement) {
                    return Ok(None);
                }
                let updated = id_first(replace(document, &replacement, true)?);
                if log
                    && let (Ok(pre), Ok(post)) =
                        (RawDocumentBuf::try_from(document), RawDocumentBuf::try_from(&updated))
                {
                    logged = diff::compute_oplog_diff(&pre, &post, diff::DELTA_METADATA).map(Logged::Delta);
                }
                updated
            }
        };
        if storage::size(&updated) > storage::MAX_SIZE {
            return Err(Error::server(
                17419,
                format!("Resulting document after update is larger than {}", storage::MAX_SIZE),
            ));
        }
        Ok(Some((updated, logged)))
    }

    /// The document an upsert inserts when its filter matches nothing: the filter's equality
    /// conditions (only those on `_id` for a replacement), then the update. `new_id` makes the
    /// `_id` when neither gives one; `_id` comes first.
    pub fn upsert(&self, filter: &Filter, clock: &mut dyn Clock, new_id: impl FnOnce() -> Bson) -> Result<Document> {
        let base = query_document(filter, self.is_replacement())?;
        let mut root = Bson::Document(base);
        let mut id_built = false;
        match &self.kind {
            Kind::Operators(tree) => {
                let env = Env { collator: &self.collator, clock, version: self.version };
                let mut apply = Apply::new(&mut root, true, false, &self.filters, env);
                apply.run(tree)?;
                id_built = apply.id_built;
            }
            Kind::Replacement(replacement) => {
                let replacement = with_cluster_times(replacement, clock);
                let base = into_document(root);
                root = Bson::Document(replace(&base, &replacement, false)?);
            }
            Kind::Pipeline(pipeline, now) => {
                // The stages run on the document of the filter's equalities.
                let base = into_document(root);
                let replacement = pipeline.apply(Doc::Owned(&base), &Self::context(*now))?;
                root = Bson::Document(replace(&base, &replacement, false)?);
            }
        }
        let mut document = into_document(root);
        if !document.contains_key("_id") {
            let mut with_id = Document::new();
            with_id.insert("_id", new_id());
            with_id.extend(document);
            document = with_id;
        }
        let document = id_first(document);
        let id_is_array = matches!(document.get("_id"), Some(Bson::Array(_)));
        storage::scan_document(&document, true, !(id_built && id_is_array))?;
        if id_is_array {
            return Err(Error::server(
                codes::NOT_SINGLE_VALUE_FIELD,
                "After applying the update to the document, the field '_id' was found to be an array or array \
                 descendant.",
            ));
        }
        if storage::size(&document) > storage::MAX_SIZE {
            return Err(Error::server(17420, format!("Document to upsert is larger than {}", storage::MAX_SIZE)));
        }
        Ok(document)
    }
}

fn into_document(root: Bson) -> Document {
    match root {
        Bson::Document(document) => document,
        _ => Document::new(),
    }
}

fn bytes(document: &Document) -> Vec<u8> {
    document.to_vec().unwrap_or_default()
}

/// `_id` moved to the front, as the server stores it.
fn id_first(document: Document) -> Document {
    if document.keys().next().is_none_or(|key| key == "_id") || !document.contains_key("_id") {
        return document;
    }
    let mut document = document;
    let id = document.remove("_id").unwrap_or(Bson::Null);
    let mut out = Document::new();
    out.insert("_id", id);
    out.extend(document);
    out
}

/// A replacement with its top-level empty timestamps (not `_id`) set to the cluster time.
fn with_cluster_times(replacement: &Document, clock: &mut dyn Clock) -> Document {
    let mut replacement = replacement.clone();
    for (key, value) in replacement.iter_mut() {
        if key != "_id" && matches!(value, Bson::Timestamp(Timestamp { time: 0, increment: 0 })) {
            *value = Bson::Timestamp(clock.tick());
        }
    }
    replacement
}

/// `ObjectReplaceExecutor::applyReplacementUpdate`: the replacement's fields, keeping the
/// original `_id` when it has none; `_id` may not change.
fn replace(original: &Document, replacement: &Document, validate: bool) -> Result<Document> {
    let mut updated = Document::new();
    if !replacement.contains_key("_id")
        && let Some(id) = original.get("_id")
    {
        updated.insert("_id", id.clone());
    }
    for (key, value) in replacement {
        updated.insert(key.clone(), value.clone());
    }
    if validate {
        storage::scan_document(&updated, false, true)?;
    }
    // The immutable `_id`: an upsert, which checks the whole document only after, finds an array
    // here (54) rather than in the storage check (53).
    if let Some(Bson::Array(_)) = updated.get("_id") {
        return Err(Error::server(
            codes::NOT_SINGLE_VALUE_FIELD,
            "After applying the update to the document, the (immutable) field '_id' was found to be an array or array \
             descendant.",
        ));
    }
    if let (Some(old), Some(new)) = (original.get("_id"), updated.get("_id"))
        && !compare(Value::from(new), Value::from(old), &Collator::simple()).is_eq()
    {
        return Err(Error::server(
            codes::IMMUTABLE_FIELD,
            format!(
                "After applying the update, the (immutable) field '_id' was found to have been altered to {}",
                storage::element_string("_id", new)
            ),
        ));
    }
    Ok(updated)
}

/// The document an upsert starts from: the filter's equalities, by path
/// (`populateDocumentWithQueryFields`).
fn query_document(filter: &Filter, only_id: bool) -> Result<Document> {
    let mut equalities: Vec<(String, &[String], &Bson)> = filter
        .equalities()
        .into_iter()
        .filter(|(path, _)| !only_id || path.parts().first().is_some_and(|first| first == "_id"))
        .map(|(path, value)| (path.dotted(), path.parts(), value))
        .collect();
    // The server's optimizer sorts the conditions by path, so a path is always checked against
    // its prefixes.
    equalities.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
    let mut seen = std::collections::BTreeSet::new();
    for (dotted, parts, _) in &equalities {
        for end in (1..=parts.len()).rev() {
            let prefix = parts[..end].join(".");
            if seen.contains(&prefix) {
                let message = if end == parts.len() {
                    format!("cannot infer query fields to set, path '{dotted}' is matched twice")
                } else {
                    format!("cannot infer query fields to set, both paths '{dotted}' and '{prefix}' are matched")
                };
                return Err(Error::server(codes::NOT_SINGLE_VALUE_FIELD, message));
            }
        }
        seen.insert(dotted.clone());
    }
    let mut root = Bson::Document(Document::new());
    for (_, parts, value) in equalities {
        tree::set_element_at_path(&mut root, parts, value.clone())?;
    }
    Ok(into_document(root))
}

/// Refuses an update statement's `u` and `arrayFilters` when they nest deeper than the server
/// takes.
fn check_depth(update: Value<'_>, array_filters: &[Doc<'_>]) -> Result<()> {
    depth::check_value(update, "u")?;
    for (index, filter) in array_filters.iter().enumerate() {
        depth::check(*filter, &format!("arrayFilters.{index}"))?;
    }
    Ok(())
}

/// Parses `arrayFilters`: each filter names one identifier, its top-level field.
fn parse_array_filters(filters: &[Doc<'_>], options: &Options) -> Result<ArrayFilters> {
    let context = |error: Error| match error {
        Error::Server { code, message } => {
            Error::server(code, format!("Error parsing array filter :: caused by :: {message}"))
        }
        other => other,
    };
    let mut parsed = BTreeMap::new();
    for filter in filters {
        let filter = Filter::parse_checked(*filter, options).map_err(context)?;
        let identifier = placeholder(filter.root()).map_err(context)?;
        if let Some(identifier) = &identifier {
            let mut bytes = identifier.bytes();
            let valid = bytes.next().is_some_and(|first| first.is_ascii_lowercase())
                && bytes.all(|byte| byte.is_ascii_alphanumeric());
            if !valid {
                return Err(context(Error::bad_value(format!(
                    "The top-level field name must be an alphanumeric string beginning with a lowercase letter, found \
                     '{identifier}'"
                ))));
            }
        }
        let Some(identifier) = identifier else {
            return Err(Error::failed_to_parse(
                "Cannot use an expression without a top-level field name in arrayFilters",
            ));
        };
        if parsed.contains_key(&identifier) {
            return Err(Error::failed_to_parse(format!(
                "Found multiple array filters with the same top-level field name {identifier}"
            )));
        }
        parsed.insert(identifier, filter);
    }
    Ok(parsed)
}

/// `parseTopLevelFieldName`: the first part of the filter's paths, which must all agree.
fn placeholder(node: &Node) -> Result<Option<String>> {
    match node {
        Node::Leaf { path, .. } => Ok(path.parts().first().cloned()),
        Node::And(children) | Node::Or(children) | Node::Nor(children) => {
            let mut found: Option<String> = None;
            for child in children {
                let Some(name) = placeholder(child)? else { continue };
                match &found {
                    None => found = Some(name),
                    Some(first) if *first != name => {
                        return Err(Error::failed_to_parse(format!(
                            "Expected a single top-level field name, found '{first}' and '{name}'"
                        )));
                    }
                    Some(_) => {}
                }
            }
            Ok(found)
        }
        Node::Not(child) => placeholder(child),
        // Array filters may not hold `$expr`.
        Node::AlwaysTrue | Node::AlwaysFalse | Node::Expr(_) => Ok(None),
    }
}

#[cfg(test)]
mod tests {
    use bson::{bson, doc};

    use super::*;

    #[test]
    fn updates_that_nest_too_deep_are_refused() {
        let options = Options::default();
        // `{$set: {v: {a: ... {x: 1}}}}`, 10,000 deep: refused, not a stack overflow.
        let mut levels = vec![("$set", 0x03), ("v", 0x03)];
        levels.extend(std::iter::repeat_n(("a", 0x03), 10_000));
        let deep = depth::nest(&levels);
        let error = Update::parse(Value::Document(deep.as_ref().into()), &[], false, &options).unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        assert!(error.message().contains("field name 'u.$set.v.a.a."), "{}", error.message());
        let error = Update::operators(deep.as_ref().into(), &[], &options).unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        let replacement = depth::nest(&[("a", 0x03)].repeat(10_000));
        let error = Update::replacement(replacement.as_ref().into(), &options).unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        let filter = depth::nest(&[("e", 0x03)].repeat(10_000));
        let update = doc! {"$set": {"a.$[e]": 1}};
        let error =
            Update::parse(Value::Document((&update).into()), &[filter.as_ref().into()], false, &options).unwrap_err();
        assert!(error.message().contains("field name 'arrayFilters.0.e.e."), "{}", error.message());
    }

    #[test]
    fn the_deepest_updates_the_server_takes_run() {
        // On a test thread's 2 MiB stack, unoptimized: updates nested as deep as the server
        // takes them in an update statement, on a document nested as deep as it stores them.
        let options = Options::default();
        let owned = |raw: bson::RawDocumentBuf| Document::try_from(raw.as_ref()).unwrap();
        let stored = owned(depth::nest(&[&[("_id", 0x03)], &[("a", 0x04), ("0", 0x03)].repeat(89)[..]].concat()));
        let stored = doc! {"_id": 1, "a": stored.get("_id").unwrap().clone(), "b": [1]};
        let value = |levels: usize| owned(depth::nest(&[("a", 0x03)].repeat(levels)));
        let path = vec!["a"; 255].join(".");
        let updates = [
            doc! {"$set": {"v": value(197)}},
            doc! {"$set": {path.as_str(): value(197)}},
            doc! {"$set": {"a": value(197)}},
            doc! {"$push": {"b": {"$each": [value(195)]}}},
            doc! {"$addToSet": {"b": {"$each": [value(195)]}}},
            doc! {"$max": {"a": value(197)}},
            doc! {"$pull": {"a": owned(depth::nest(&[("$elemMatch", 0x03), ("a", 0x03)].repeat(98)))}},
            value(198),
        ];
        let mut clock = SystemClock::default();
        for update in &updates {
            let parsed = Update::parse(Value::Document(update.into()), &[], false, &options).unwrap();
            let _ = parsed.apply(&stored, &mut clock);
        }
        let filter = Filter::parse(&doc! {"_id": value(198)}, &options).unwrap();
        let parsed = Update::parse(Value::Document((&doc! {"$set": {"v": 1}}).into()), &[], false, &options).unwrap();
        let _ = parsed.upsert(&filter, &mut clock, || Bson::Int32(1));
    }

    #[test]
    fn a_pipeline_that_builds_a_document_too_deep_is_refused_not_a_stack_overflow() {
        // Each stage nests `y` 40 levels deeper: the result is refused past 200 levels as the
        // server refuses it, and what a stage built is refused before the next reads it, however
        // many stages there are.
        let options = Options::default();
        let mut clock = SystemClock::default();
        let stored = doc! {"_id": 1, "x": 1};
        let mut run = |stages: usize| {
            let wrap = (0..40).fold(Bson::String("$y".to_owned()), |inner, _| Bson::Document(doc! {"a": inner}));
            let pipeline: Vec<Bson> = (0..stages).map(|_| Bson::Document(doc! {"$set": {"y": wrap.clone()}})).collect();
            let pipeline = Bson::Array(pipeline);
            Update::parse(Value::from(&pipeline), &[], false, &options).unwrap().apply(&stored, &mut clock)
        };
        assert!(run(4).is_ok());
        for stages in [5, 30, 900] {
            let error = run(stages).unwrap_err();
            assert_eq!(error.code(), Some(codes::OVERFLOW));
            assert_eq!(
                error.message(),
                "cannot convert document to BSON because it exceeds the limit of 200 levels of nesting"
            );
        }
    }

    #[test]
    fn a_push_that_inserts_counts_as_a_change_even_when_its_slice_removes_what_it_inserted() {
        // Servers count a document modified when `$push` inserted an element, though `$slice`
        // takes it off again and the array stays empty (found by the generated differential
        // cases); a `$sort` or `$slice` of an empty array that inserts nothing changes nothing.
        let options = Options::default();
        let mut clock = SystemClock::default();
        let stored = doc! {"_id": 0, "b": []};
        let apply = |update: Document, clock: &mut SystemClock| {
            Update::parse(Value::Document((&update).into()), &[], false, &options)
                .unwrap()
                .apply(&stored, clock)
                .unwrap()
        };
        let pushed = apply(doc! {"$push": {"b": {"$each": [0], "$slice": 0}}}, &mut clock);
        assert_eq!(pushed, Some(stored.clone()));
        for unchanged in [
            doc! {"$push": {"b": {"$each": [], "$slice": 0}}},
            doc! {"$push": {"b": {"$each": [], "$sort": 1}}},
            doc! {"$push": {"b": {"$each": [], "$sort": 1, "$slice": -1}}},
        ] {
            assert_eq!(apply(unchanged.clone(), &mut clock), None, "{unchanged}");
        }
    }

    #[test]
    fn update_paths_have_at_most_255_parts() {
        let options = Options::default();
        let path = |parts: usize| vec!["a"; parts].join(".");
        for update in
            [doc! {"$set": {path(50_000): 1}}, doc! {"$rename": {"b": path(256)}}, doc! {"$inc": {path(256): "x"}}]
        {
            let error = Update::operators((&update).into(), &[], &options).unwrap_err();
            assert_eq!(error.code(), Some(10396001), "{update}");
            assert_eq!(error.message(), "Field paths cannot contain more than 255 '.'");
        }
        assert!(Update::operators((&doc! {"$set": {path(255): 1}}).into(), &[], &options).is_ok());
    }

    /// Compact text of a document, for comparing with the JSON a server gave.
    fn compact(text: impl std::fmt::Display) -> String {
        text.to_string().chars().filter(|c| !c.is_whitespace()).collect()
    }

    /// Applies updates one after the other to `document`, checking what the oplog records of
    /// each against what a change stream of MongoDB 8.0 reported of it (`None`: no change).
    fn check_logged(mut document: Document, cases: &[(Bson, Option<&str>)], version: Version) -> Document {
        let options = Options::new(version);
        let mut clock = SystemClock::default();
        for (update, expected) in cases {
            let parsed = Update::parse(Value::from(update), &[], false, &options).unwrap();
            let applied = parsed.apply_logged(&document, &mut clock).unwrap();
            match (applied, expected) {
                (None, None) => {}
                (Some((updated, Logged::Replacement)), Some("replace")) => document = updated,
                (Some((updated, Logged::Delta(delta))), Some(expected)) => {
                    let described = Document::try_from(diff::describe(&delta, false).as_ref()).unwrap();
                    let mut text = compact(&described);
                    if let Ok(when) =
                        described.get_document("updatedFields").and_then(|fields| fields.get_datetime("when"))
                    {
                        text = text.replace(&compact(Bson::DateTime(*when)), "\"D\"");
                    }
                    assert_eq!(text, *expected, "{update}");
                    document = updated;
                }
                (applied, expected) => panic!("{update}: {applied:?}, not {expected:?}"),
            }
        }
        document
    }

    #[test]
    fn operator_updates_log_what_the_server_logs() {
        let document = doc! {"_id": 1, "a": 1, "b": {"x": 1, "y": [1, 2]}, "arr": [1, 2, 3], "objs": [{"k": 1}, {"k": 2}], "s": "t"};
        let cases = [
            (
                bson!({"$set": {"n.m.o": 1}}),
                Some(r#"{"updatedFields":{"n":{"m":{"o":1}}},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"b.x": 2}}),
                Some(r#"{"updatedFields":{"b.x":2},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"b.z": 2}}),
                Some(r#"{"updatedFields":{"b.z":2},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"b": {"x": 1, "q": 1}}}),
                Some(r#"{"updatedFields":{"b":{"x":1,"q":1}},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!({"$unset": {"s": ""}}), Some(r#"{"updatedFields":{},"removedFields":["s"],"truncatedArrays":[]}"#)),
            (bson!({"$unset": {"nope": ""}}), None),
            (
                bson!({"$push": {"arr": 4}}),
                Some(r#"{"updatedFields":{"arr.3":4},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$push": {"arr": {"$each": [5, 6]}}}),
                Some(r#"{"updatedFields":{"arr.4":5,"arr.5":6},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$push": {"arr": {"$each": [0], "$position": 0}}}),
                Some(r#"{"updatedFields":{"arr":[0,1,2,3,4,5,6]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$pop": {"arr": 1}}),
                Some(r#"{"updatedFields":{"arr":[0,1,2,3,4,5]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$pop": {"arr": -1}}),
                Some(r#"{"updatedFields":{"arr":[1,2,3,4,5]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$pull": {"arr": 2}}),
                Some(r#"{"updatedFields":{"arr":[1,3,4,5]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$addToSet": {"arr": 9}}),
                Some(r#"{"updatedFields":{"arr.4":9},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!({"$addToSet": {"arr": 9}}), None),
            (bson!({"$inc": {"a": 1}}), Some(r#"{"updatedFields":{"a":2},"removedFields":[],"truncatedArrays":[]}"#)),
            (
                bson!({"$rename": {"a": "aa"}}),
                Some(r#"{"updatedFields":{"aa":2},"removedFields":["a"],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"arr.1": 77}}),
                Some(r#"{"updatedFields":{"arr.1":77},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"arr.10": 7}}),
                Some(r#"{"updatedFields":{"arr.10":7},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$unset": {"arr.1": ""}}),
                Some(r#"{"updatedFields":{"arr.1":null},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"objs.1.k": 5}}),
                Some(r#"{"updatedFields":{"objs.1.k":5},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"objs.$[].k": 6}}),
                Some(r#"{"updatedFields":{"objs":[{"k":6},{"k":6}]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!({"$min": {"aa": 0}}), Some(r#"{"updatedFields":{"aa":0},"removedFields":[],"truncatedArrays":[]}"#)),
            (bson!({"$set": {"aa": 0}}), None),
            (
                bson!({"$set": {"z": 1, "y": 2, "b.x": 3}}),
                Some(r#"{"updatedFields":{"y":2,"z":1,"b.x":3},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"1": "num", "b.1": "x"}}),
                Some(r#"{"updatedFields":{"1":"num","b.1":"x"},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"arr": [1]}}),
                Some(r#"{"updatedFields":{"arr":[1]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$currentDate": {"when": true}}),
                Some(r#"{"updatedFields":{"when":"D"},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!({"$mul": {"aa": 2}}), None),
            (
                bson!({"$pullAll": {"arr": [1]}}),
                Some(r#"{"updatedFields":{"arr":[]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$push": {"arr": {"$each": [3, 1, 2], "$sort": 1}}}),
                Some(r#"{"updatedFields":{"arr":[1,2,3]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$push": {"arr": {"$each": [8], "$slice": -2}}}),
                Some(r#"{"updatedFields":{"arr":[3,8]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!({"$set": {"new": [1, {"d": 2}]}}),
                Some(r#"{"updatedFields":{"new":[1,{"d":2}]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!({"$setOnInsert": {"q": 1}}), None),
        ];
        check_logged(document, &cases, Version::V8_0);
        // MongoDB 7.0 logs the whole array of an `$addToSet`.
        let document = doc! {"_id": 1, "arr": [1, 3]};
        let cases = [(
            bson!({"$addToSet": {"arr": {"$each": [3, 9]}}}),
            Some(r#"{"updatedFields":{"arr":[1,3,9]},"removedFields":[],"truncatedArrays":[]}"#),
        )];
        check_logged(document.clone(), &cases, Version::V7_0);
        let cases = [(
            bson!({"$addToSet": {"arr": {"$each": [3, 9]}}}),
            Some(r#"{"updatedFields":{"arr.2":9},"removedFields":[],"truncatedArrays":[]}"#),
        )];
        check_logged(document, &cases, Version::V8_0);
    }

    #[test]
    fn pipeline_updates_log_their_difference_unless_it_is_larger() {
        let small = doc! {"_id": 1, "a": 1};
        let cases = [(bson!([{"$set": {"a": 2}}]), Some(r#"replace"#))];
        check_logged(small, &cases, Version::V8_0);
        let large = doc! {"_id": 2, "a": 1, "long": "x".repeat(200), "arr": (0..10).collect::<Vec<i32>>(), "o": {"p": 1, "q": 2}};
        let cases = [
            (bson!([{"$set": {"a": 2}}]), Some(r#"{"updatedFields":{"a":2},"removedFields":[],"truncatedArrays":[]}"#)),
            (
                bson!([{"$set": {"arr": {"$slice": ["$arr", 5]}}}]),
                Some(r#"{"updatedFields":{},"removedFields":[],"truncatedArrays":[{"field":"arr","newSize":5}]}"#),
            ),
            (
                bson!([{"$set": {"arr": {"$concatArrays": ["$arr", [99]]}}}]),
                Some(r#"{"updatedFields":{"arr.5":99},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!([{"$set": {"o.q": 3}}]),
                Some(r#"{"updatedFields":{"o":{"p":1,"q":3}},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!([{"$unset": "o"}]), Some(r#"{"updatedFields":{},"removedFields":["o"],"truncatedArrays":[]}"#)),
            (
                bson!([{"$replaceWith": {"_id": "$_id", "long": "$long", "a": "$a", "arr": "$arr"}}]),
                Some(r#"{"updatedFields":{"a":2,"arr":[0,1,2,3,4,99]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (
                bson!([{"$set": {"arr": {"$map": {"input": "$arr", "in": {"$multiply": ["$$this", 2]}}}}}]),
                Some(r#"{"updatedFields":{"arr":[0,2,4,6,8,198]},"removedFields":[],"truncatedArrays":[]}"#),
            ),
            (bson!([{"$set": {"a": "$a"}}]), None),
        ];
        check_logged(large, &cases, Version::V8_0);
    }
}
