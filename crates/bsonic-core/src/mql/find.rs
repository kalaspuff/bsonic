//! The `find` command over a collection's documents: a filter, a sort, a skip, a limit and a
//! projection, checked in the order the server checks them and run the way it runs them.
//!
//! The server refuses a find that nests too deep first ([`depth`](super::depth)), then checks
//! `$natural` in the sort, then parses the filter, the projection and the sort, and then folds
//! the constant parts of the projection's expressions, so that a find with several mistakes
//! reports the same one. Sorting and projecting can still fail while the find runs (two sort
//! fields that both go through arrays, an expression on a value of the wrong type), and the
//! server reports such errors inside an "Executor error". A find on `_id` equality alone,
//! without a skip and with the collection's collation, reads the document by its `_id` and
//! sorts nothing (the server's `IDHACK` plan), so its sort never fails.

use bson::Document;

use super::budget;
use super::collation::Collator;
use super::compare::compare;
use super::depth;
use super::error::{Error, Result, codes};
use super::expression::Context;
use super::filter::Filter;
use super::order::{SortSource, SortSpec};
use super::projection::{Policy, Projection};
use super::size;
use super::value::{Doc, Value};
use super::{Options, Version};

/// What a `find` asks for, as the command spells it.
#[derive(Clone, Copy, Debug, Default)]
pub struct FindSpec<'a> {
    /// The filter; none matches every document.
    pub filter: Option<Doc<'a>>,
    /// The sort: `{a: 1, b: -1}`, or `{$natural: 1}` (`-1`) for the collection's order (reversed).
    pub sort: Option<Doc<'a>>,
    /// The projection.
    pub projection: Option<Doc<'a>>,
    /// How many matching documents to skip.
    pub skip: Option<u64>,
    /// How many documents to return at most; 0 is no limit.
    pub limit: Option<u64>,
}

/// A parsed `find`.
#[derive(Clone, Debug)]
pub struct Find {
    filter: Filter,
    projection: Option<Projection>,
    order: Order,
    skip: u64,
    limit: Option<u64>,
    /// The filter is `_id` equality alone and nothing stops the server from reading the
    /// document by `_id` (`isIdHackEligibleQuery`).
    id_lookup: bool,
    /// The server reads the documents through the index of `_id` (see [`reads_id_index`]).
    id_index: bool,
    /// The find lets a sort write to disk (`allowDiskUse`, the server's default): see
    /// [`Find::without_disk_use`].
    disk_use: bool,
    version: Version,
}

/// The order a find returns documents in.
#[derive(Clone, Debug)]
enum Order {
    /// The collection's order (`{$natural: 1}`, or no sort), or its reverse.
    Natural { forward: bool },
    /// A sort.
    Sort(SortSpec),
}

impl Find {
    /// Parses a find, with the server's errors in the server's order.
    pub fn parse(spec: FindSpec<'_>, options: &Options) -> Result<Find> {
        Find::parse_with(spec, options, Policy::Find)
    }

    /// Parses a find of a view, which MongoDB runs as an aggregation of the view's source: its
    /// projection is a `$project` stage, which takes none of find's operators (`$elemMatch`,
    /// `$slice` of a count, positional `a.$`).
    pub fn parse_of_view(spec: FindSpec<'_>, options: &Options) -> Result<Find> {
        Find::parse_with(spec, options, Policy::Project)
    }

    fn parse_with(spec: FindSpec<'_>, options: &Options, policy: Policy) -> Result<Find> {
        // One time for the filter and the projection, which their optimizer folds as `$$NOW`.
        let timed;
        let options = match options.constants.now {
            Some(_) => options,
            None => {
                timed = options.at(bson::DateTime::now());
                &timed
            }
        };
        // What nests too deep is refused before anything is read.
        for (field, document) in [("filter", spec.filter), ("sort", spec.sort), ("projection", spec.projection)] {
            if let Some(document) = document {
                depth::check(document, field)?;
            }
        }
        let natural = match spec.sort {
            Some(sort) => natural_direction(sort)?,
            None => None,
        };
        let empty = Document::new();
        let filter_document = spec.filter.unwrap_or(Doc::Owned(&empty));
        // A positional projection (`a.$`) reads the array position the filter matched, which a
        // `$expr` does not give: the server refuses `$expr` in its filter.
        let positional =
            spec.projection.is_some_and(|projection| projection.iter().any(|(key, _)| key.ends_with(".$")));
        let filter = Filter::parse_query(filter_document, options, !positional)?;
        let mut projection = match spec.projection {
            Some(projection) if !projection.is_empty() => Some(match policy {
                Policy::Find => Projection::parse(projection, policy, options)?,
                Policy::Project => Projection::parse(projection, policy, options)
                    .map_err(|error| crate::mql::projection::context(error, "Invalid $project"))?,
            }),
            _ => None,
        };
        let order = match (natural, spec.sort) {
            (Some(forward), _) => Order::Natural { forward },
            (None, Some(sort)) if !sort.is_empty() => Order::Sort(SortSpec::parse(sort, SortSource::Find, options)?),
            (None, _) => Order::Natural { forward: true },
        };
        // The server optimizes the projection as it makes the canonical query, after the sort.
        if let Some(projection) = &mut projection {
            projection.optimize()?;
        }
        let id_lookup = natural.is_none()
            && spec.skip.unwrap_or(0) == 0
            && options.collator.is_simple()
            && is_simple_id_query(filter_document, options.version);
        let id_index = natural.is_none() && options.collator.is_simple() && reads_id_index(filter_document);
        Ok(Find {
            filter,
            projection,
            order,
            skip: spec.skip.unwrap_or(0),
            limit: spec.limit.filter(|limit| *limit > 0),
            id_lookup,
            id_index,
            disk_use: true,
            version: options.version,
        })
    }

    /// The find with `allowDiskUse: false`: a sort the server runs in memory (no index gives the
    /// order) is refused when what it holds takes more than 100 MiB (292), as
    /// [`Find::select_sorting`] says.
    #[must_use]
    pub fn without_disk_use(mut self) -> Find {
        self.disk_use = false;
        self
    }

    /// Whether a sort of the find may write to disk (`allowDiskUse` unset or true): only a find
    /// without disk use asks whether the server sorts in memory ([`Find::select_sorting`]).
    pub fn allows_disk_use(&self) -> bool {
        self.disk_use
    }

    /// The paths of the find's sort, with whether each is ascending; none without a sort (or
    /// with a `$natural` one, which scans the collection).
    pub fn sort_pattern(&self) -> Vec<(&str, bool)> {
        match &self.order {
            Order::Sort(sort) => sort.pattern().collect(),
            Order::Natural { .. } => Vec::new(),
        }
    }

    /// The filter.
    pub fn filter(&self) -> &Filter {
        &self.filter
    }

    /// The projection, if the find has one (an empty projection is none).
    pub fn projection(&self) -> Option<&Projection> {
        self.projection.as_ref()
    }

    /// What the find returns of a document it found: the document, projected. `namespace`
    /// (`database.collection`) goes into the messages of errors.
    pub fn project(&self, document: Doc<'_>, context: &Context, namespace: &str) -> Result<Document> {
        match &self.projection {
            None => Ok(document.to_document()),
            Some(projection) => {
                projection.apply_find(document, context).map_err(|error| executor_error(error, namespace, self.version))
            }
        }
    }

    /// Whether the find reads one document by its `_id` (the filter is `_id` equality alone):
    /// the server sorts nothing then.
    pub fn is_id_lookup(&self) -> bool {
        self.id_lookup
    }

    /// Whether the server reads the documents through the index of `_id` when it is the
    /// collection's only index, in the order of `_id` rather than the collection's: the caller
    /// passes the documents to [`Find::select`] in that order. Not with a `$natural` sort, which
    /// scans the collection.
    pub fn reads_id_index(&self) -> bool {
        self.id_index
    }

    /// Runs the find over a collection's documents, given in the collection's order. Returns
    /// the positions of the documents found, in the order the find returns them. `namespace`
    /// (`database.collection`) goes into the messages of errors.
    pub fn select(&self, documents: &[Doc<'_>], namespace: &str) -> Result<Vec<usize>> {
        let version = self.version;
        self.select_with(documents, &|error| executor_error(error, namespace, version))
    }

    /// Runs the query of another command over a collection's documents (an update's, a
    /// `findAndModify`'s, a `count`'s): as [`Find::select`], with the errors of running it
    /// (of `$expr`, of a sort) as `report` gives them.
    pub fn select_with(&self, documents: &[Doc<'_>], report: &dyn Fn(Error) -> Error) -> Result<Vec<usize>> {
        self.select_sorting(documents, report, !self.disk_use && !self.sorts_by_id())
    }

    /// Whether the find sorts by `_id` alone, an order the index of `_id` gives (`{_id: 1}` or
    /// `{_id: -1}`): without a hint of another index, the server sorts nothing.
    pub fn sorts_by_id(&self) -> bool {
        matches!(self.sort_pattern().as_slice(), [("_id", _)])
    }

    /// Runs the find as [`Find::select_with`] does, where `in_memory` says whether the server
    /// sorts the documents in memory: no index it reads through gives the sort's order.
    ///
    /// Without `allowDiskUse` ([`Find::without_disk_use`]), a server refuses a sort in memory
    /// that holds more than 100 MiB (292): of the documents the filter matches, as they come, or
    /// with a limit, of the documents it keeps (limit and skip), with the words "Aborting
    /// operation. Pass allowDiskUse:true to opt in." added. It holds the documents as they are
    /// stored, or as projected when the projection only includes or excludes fields and keeps
    /// the sort's paths (the server projects before it sorts then). It counts a little more of
    /// each document than its BSON (about 1% of a document of 1 MiB); this counts the BSON, so
    /// what it refuses a server refuses too.
    pub fn select_sorting(
        &self,
        documents: &[Doc<'_>],
        report: &dyn Fn(Error) -> Error,
        in_memory: bool,
    ) -> Result<Vec<usize>> {
        let skip = usize::try_from(self.skip).unwrap_or(usize::MAX);
        let limit = self.limit.map(|limit| usize::try_from(limit).unwrap_or(usize::MAX));
        // The documents the find skips count towards its limit.
        let keep = limit.map(|limit| limit.saturating_add(skip));
        // Without a sort, the server stops reading once it has the documents it returns: the
        // filter never runs on the others (nor fails on them, through `$expr`).
        let found: Vec<usize> = match &self.order {
            Order::Natural { forward: false } => self.matching(documents, (0..documents.len()).rev(), keep, report)?,
            Order::Natural { forward: true } => self.matching(documents, 0..documents.len(), keep, report)?,
            Order::Sort(_) if self.id_lookup => self.matching(documents, 0..documents.len(), keep, report)?,
            Order::Sort(sort) => {
                let held = (!self.disk_use && in_memory).then(|| self.held_bytes(sort));
                let matched = match &held {
                    Some(held) if keep.is_none() => self.matching_held(documents, sort, held, report)?,
                    _ => self.matching(documents, 0..documents.len(), None, report)?,
                };
                let order = sort.order(&matched, keep, |index| documents[*index]).map_err(report)?;
                if let Some(held) = &held
                    && keep.is_some()
                {
                    let mut bytes = 0usize;
                    for position in &order {
                        bytes = bytes.saturating_add(held(documents[matched[*position]])?);
                    }
                    if bytes > budget::SERVER_MEMORY_LIMIT {
                        return Err(report(sort_exceeded(true)));
                    }
                }
                order.into_iter().map(|position| matched[position]).collect()
            }
        };
        Ok(found.into_iter().skip(skip).take(limit.unwrap_or(usize::MAX)).collect())
    }

    /// What a server's sort holds of a document (see [`Find::select_sorting`]): its BSON, or that
    /// of its projection when the server projects before it sorts.
    fn held_bytes<'s>(&'s self, sort: &SortSpec) -> Box<dyn Fn(Doc<'_>) -> Result<usize> + 's> {
        match &self.projection {
            Some(projection) if projects_before_sort(projection, sort) => Box::new(|document| {
                let projected = projection.apply_find(document, &Context::default())?;
                Ok(size::bson_document(Doc::Owned(&projected)))
            }),
            _ => Box::new(|document| Ok(size::bson_document(document))),
        }
    }

    /// The positions of the documents the filter matches, in the collection's order, refusing
    /// them as a server's sort refuses what it holds past 100 MiB, at the document that takes it
    /// past (after the error of reading the sort key of one before it, which the server makes as
    /// each document arrives).
    fn matching_held(
        &self,
        documents: &[Doc<'_>],
        sort: &SortSpec,
        held: &dyn Fn(Doc<'_>) -> Result<usize>,
        report: &dyn Fn(Error) -> Error,
    ) -> Result<Vec<usize>> {
        let mut found = Vec::new();
        let mut bytes = 0usize;
        for (read, position) in (0..documents.len()).enumerate() {
            if read % 16 == 0 {
                super::deadline::check()?;
            }
            if !self.filter.matches(documents[position]).map_err(report)? {
                continue;
            }
            found.push(position);
            bytes = bytes.saturating_add(held(documents[position]).map_err(report)?);
            if bytes > budget::SERVER_MEMORY_LIMIT {
                for position in &found {
                    sort.key(documents[*position]).map_err(report)?;
                }
                return Err(report(sort_exceeded(false)));
            }
        }
        Ok(found)
    }

    /// The positions of the documents the filter matches, in the order given, up to `keep` of
    /// them; an error of `$expr` as `report` gives it.
    fn matching(
        &self,
        documents: &[Doc<'_>],
        positions: impl Iterator<Item = usize>,
        keep: Option<usize>,
        report: &dyn Fn(Error) -> Error,
    ) -> Result<Vec<usize>> {
        let mut found = Vec::new();
        for (read, position) in positions.enumerate() {
            if keep.is_some_and(|keep| found.len() >= keep) {
                break;
            }
            // The clock, every few documents (a regular expression reads it after each match).
            if read % 16 == 0 {
                super::deadline::check()?;
            }
            if self.filter.matches(documents[position]).map_err(report)? {
                found.push(position);
            }
        }
        Ok(found)
    }
}

/// Whether the server projects the documents before it sorts them
/// (`QueryPlannerAnalysis::analyzeProjection`): when the projection only includes or excludes
/// fields and keeps every path of the sort whole: an inclusion including the path or a part of
/// it on the way (`n` for `n.k`, but not `n.k` for `n`), an exclusion excluding neither, nor a
/// path inside it.
fn projects_before_sort(projection: &Projection, sort: &SortSpec) -> bool {
    if !projection.is_plain() {
        return false;
    }
    let paths = projection.projected_paths();
    // Whether `inner` is `outer` or a path inside it.
    let within = |inner: &str, outer: &str| {
        inner.strip_prefix(outer).is_some_and(|rest| rest.is_empty() || rest.starts_with('.'))
    };
    sort.pattern().all(|(sorted, _)| {
        // An inclusion keeps `_id` unless it excludes it: its paths name `_id` then.
        if projection.is_inclusion() {
            paths.iter().any(|path| within(sorted, path))
        } else {
            !paths.iter().any(|path| within(sorted, path) || within(path, sorted))
        }
    })
}

/// A server's refusal of a sort that holds more than 100 MiB without `allowDiskUse`; a sort with
/// a limit (a top-k sort) adds what to do.
fn sort_exceeded(limited: bool) -> Error {
    let suffix = if limited { " Aborting operation. Pass allowDiskUse:true to opt in." } else { "" };
    Error::server(
        codes::NO_DISK_USE_ALLOWED,
        format!(
            "Sort exceeded memory limit of {} bytes, but did not opt in to external sorting.{suffix}",
            budget::SERVER_MEMORY_LIMIT
        ),
    )
}

/// The direction of a `{$natural: 1}` or `{$natural: -1}` sort; anything else with `$natural`
/// is refused (`hasInvalidNaturalParam`).
fn natural_direction(sort: Doc<'_>) -> Result<Option<bool>> {
    let Some(direction) = sort.get("$natural") else {
        return Ok(None);
    };
    let simple = Collator::simple();
    if direction.is_number() && sort.len() == 1 {
        if compare(direction, Value::Int32(1), &simple).is_eq() {
            return Ok(Some(true));
        }
        if compare(direction, Value::Int32(-1), &simple).is_eq() {
            return Ok(Some(false));
        }
    }
    Err(Error::bad_value("$natural sort cannot be set to a value other than -1 or 1."))
}

/// Whether a filter is `_id` equality alone (`CanonicalQuery::isSimpleIdQuery`): `{_id: 5}`,
/// `{_id: {a: 1}}`, but not `{_id: {$eq: 5}}` or `{_id: null}`.
pub(crate) fn is_simple_id_query(filter: Doc<'_>, version: Version) -> bool {
    let mut has_id = false;
    for (name, value) in filter.iter() {
        if name != "_id" || (has_id && version >= Version::V8_0) {
            return false;
        }
        has_id = true;
        let exact = match value {
            Value::Document(document) => document.first().is_none_or(|(name, _)| !name.starts_with('$')),
            // `Indexability::isExactBoundsGenerating`.
            Value::Int64(_)
            | Value::Double(_)
            | Value::Int32(_)
            | Value::Decimal128(_)
            | Value::String(_)
            | Value::Boolean(_)
            | Value::DateTime(_)
            | Value::Timestamp(_)
            | Value::ObjectId(_)
            | Value::Binary(..)
            | Value::JavaScriptCode(_)
            | Value::JavaScriptCodeWithScope(..)
            | Value::MinKey
            | Value::MaxKey => true,
            _ => false,
        };
        if !exact {
            return false;
        }
    }
    has_id
}

/// Whether the server reads the documents a filter matches through the index of `_id`, in the
/// order of `_id`, when that is the collection's only index: the filter has a predicate on `_id`
/// that makes index bounds (`QueryPlannerIXSelect::compatible`), at its top level or in a top-level
/// `$and`, and the query planner prefers any index scan to a collection scan.
pub fn reads_id_index(filter: Doc<'_>) -> bool {
    filter.iter().any(|(name, value)| match name {
        "_id" => makes_bounds(value),
        "$and" => match value {
            Value::Array(clauses) => clauses.iter().any(|clause| match clause {
                Value::Document(clause) => reads_id_index(clause),
                _ => false,
            }),
            _ => false,
        },
        _ => false,
    })
}

/// Whether the predicate of a field makes index bounds: an equality (to anything but an object of
/// operators), or an operator of comparison, membership, type, remainder or pattern.
fn makes_bounds(predicate: Value<'_>) -> bool {
    let Value::Document(operators) = predicate else { return true };
    if operators.first().is_none_or(|(name, _)| !name.starts_with('$')) {
        return true;
    }
    operators.iter().any(|(operator, argument)| match operator {
        "$eq" | "$gt" | "$gte" | "$lt" | "$lte" | "$ne" | "$in" | "$regex" | "$type" | "$mod" | "$all" | "$exists" => {
            true
        }
        "$nin" => match argument {
            Value::Array(values) => !values.iter().any(|value| matches!(value, Value::Regex(..))),
            _ => false,
        },
        "$not" => match argument {
            Value::Document(inner) => {
                inner.iter().all(|(name, _)| matches!(name, "$eq" | "$gt" | "$gte" | "$lt" | "$lte" | "$in"))
                    && makes_bounds(argument)
            }
            _ => false,
        },
        _ => false,
    })
}

/// The error the server gives when a find fails while it runs, around the cause.
pub fn executor_error(error: Error, namespace: &str, version: Version) -> Error {
    match error {
        Error::Server { code, message } => {
            let message = match version {
                Version::V7_0 => format!("Executor error during find command :: caused by :: {message}"),
                Version::V8_0 => format!("Executor error during find command: {namespace} :: caused by :: {message}"),
            };
            Error::Server { code, message }
        }
        other => other,
    }
}
