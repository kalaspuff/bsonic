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

use bson::{Bson, Document, RawBsonRef, RawDocument};

use super::collation::Collator;
use super::compare::compare;
use super::depth;
use super::error::{Error, Result};
use super::expression::Context;
use super::filter::Filter;
use super::order::{SortSource, SortSpec};
use super::projection::{Policy, Projection};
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
    /// The collection's collation is the simple one: strings compare as bytes, so a lookup in the
    /// index of `_id` finds what the filter's equality matches.
    simple_collation: bool,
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
            Some(projection) if !projection.is_empty() => Some(Projection::parse(projection, Policy::Find, options)?),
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
            simple_collation: options.collator.is_simple(),
            version: options.version,
        })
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

    /// The `_id` that every document the filter matches has, when the filter says so at its top
    /// level: `{_id: <value>}` or `{_id: {$eq: <value>}}`, next to any other conditions, which
    /// still apply to the document found. `_id` is unique, so the index of `_id` holds the only
    /// candidate, whatever order the server would read the collection in (at most one document
    /// matches either way). `None` for what matches by more than equality of one exact value: a
    /// null, a regular expression, an array or a document of operators, and for a collation other
    /// than the simple one.
    pub fn id_candidate(&self, filter: &RawDocument) -> Option<Bson> {
        if !self.simple_collation {
            return None;
        }
        let value = match filter.get("_id") {
            Ok(Some(RawBsonRef::Document(operators))) if operators.iter().next().is_some_and(is_operator) => {
                // Each operator of the document must hold as well, so its first `$eq` is a sound
                // candidate.
                operators.iter().flatten().find(|(name, _)| name.as_str() == "$eq")?.1
            }
            Ok(Some(value)) => value,
            _ => return None,
        };
        exact_id(value).then(|| Bson::try_from(value).ok()).flatten()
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
                let matched = self.matching(documents, 0..documents.len(), None, report)?;
                let order = sort.order(&matched, keep, |index| documents[*index]).map_err(report)?;
                order.into_iter().map(|position| matched[position]).collect()
            }
        };
        Ok(found.into_iter().skip(skip).take(limit.unwrap_or(usize::MAX)).collect())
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
        for position in positions {
            if keep.is_some_and(|keep| found.len() >= keep) {
                break;
            }
            if self.filter.matches(documents[position]).map_err(report)? {
                found.push(position);
            }
        }
        Ok(found)
    }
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

/// Whether an element of a document is an operator (`$eq`).
fn is_operator(element: std::result::Result<(&bson::raw::CStr, RawBsonRef<'_>), bson::error::Error>) -> bool {
    element.is_ok_and(|(name, _)| name.as_str().starts_with('$'))
}

/// Whether equality with a value is an exact lookup in the index of `_id`
/// (`Indexability::isExactBoundsGenerating`): a document only when none of its keys starts with
/// `$`; not a null, a regular expression or an array, whose matching is not plain equality.
fn exact_id(value: RawBsonRef<'_>) -> bool {
    match value {
        RawBsonRef::Document(document) => {
            document.iter().all(|element| element.is_ok_and(|(name, _)| !name.as_str().starts_with('$')))
        }
        RawBsonRef::Int64(_)
        | RawBsonRef::Double(_)
        | RawBsonRef::Int32(_)
        | RawBsonRef::Decimal128(_)
        | RawBsonRef::String(_)
        | RawBsonRef::Boolean(_)
        | RawBsonRef::DateTime(_)
        | RawBsonRef::Timestamp(_)
        | RawBsonRef::ObjectId(_)
        | RawBsonRef::Binary(_)
        | RawBsonRef::JavaScriptCode(_)
        | RawBsonRef::JavaScriptCodeWithScope(_)
        | RawBsonRef::MinKey
        | RawBsonRef::MaxKey => true,
        _ => false,
    }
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

#[cfg(test)]
mod tests {
    use bson::{Regex, cstr, doc, oid::ObjectId};

    use super::*;

    fn candidate(filter: Document) -> Option<Bson> {
        let options = Options::new(Version::V8_0);
        let parsed = Find::parse(FindSpec { filter: Some(Doc::Owned(&filter)), ..FindSpec::default() }, &options)
            .expect("parses");
        let raw = bson::RawDocumentBuf::try_from(&filter).expect("raw");
        parsed.id_candidate(&raw)
    }

    #[test]
    fn an_equality_on_id_has_its_value_as_the_candidate() {
        let id = ObjectId::new();
        assert_eq!(candidate(doc! {"_id": id}), Some(Bson::ObjectId(id)));
        assert_eq!(candidate(doc! {"_id": {"$eq": id}}), Some(Bson::ObjectId(id)));
        assert_eq!(candidate(doc! {"_id": 5}), Some(Bson::Int32(5)));
        assert_eq!(candidate(doc! {"_id": "k"}), Some(Bson::String("k".into())));
        assert_eq!(candidate(doc! {"_id": {"a": 1}}), Some(Bson::Document(doc! {"a": 1})));
        assert_eq!(candidate(doc! {"_id": {"$eq": {"a": 1}}}), Some(Bson::Document(doc! {"a": 1})));
    }

    #[test]
    fn other_conditions_beside_the_equality_still_apply_to_the_candidate() {
        let id = ObjectId::new();
        assert_eq!(candidate(doc! {"_id": {"$eq": id}, "version": 3}), Some(Bson::ObjectId(id)));
        assert_eq!(candidate(doc! {"version": 3, "_id": id}), Some(Bson::ObjectId(id)));
        assert_eq!(candidate(doc! {"_id": {"$eq": 1, "$ne": 2}}), Some(Bson::Int32(1)));
        assert_eq!(candidate(doc! {"_id": {"$ne": 2, "$eq": 1}}), Some(Bson::Int32(1)));
    }

    #[test]
    fn what_matches_by_more_than_equality_of_a_value_has_no_candidate() {
        let any = Bson::RegularExpression(Regex { pattern: cstr!("a").into(), options: cstr!("").into() });
        assert_eq!(candidate(doc! {}), None);
        assert_eq!(candidate(doc! {"a": 1}), None);
        assert_eq!(candidate(doc! {"_id": Bson::Null}), None);
        assert_eq!(candidate(doc! {"_id": {"$eq": Bson::Null}}), None);
        assert_eq!(candidate(doc! {"_id": any.clone()}), None);
        assert_eq!(candidate(doc! {"_id": {"$eq": any}}), None);
        assert_eq!(candidate(doc! {"_id": [1, 2]}), None);
        assert_eq!(candidate(doc! {"_id": {"$eq": [1, 2]}}), None);
        assert_eq!(candidate(doc! {"_id": {"$in": [1]}}), None);
        assert_eq!(candidate(doc! {"_id": {"$gt": 1}}), None);
        assert_eq!(candidate(doc! {"_id": {"$not": {"$eq": 1}}}), None);
        assert_eq!(candidate(doc! {"$or": [{"_id": 1}, {"_id": 2}]}), None);
        assert_eq!(candidate(doc! {"$and": [{"_id": 1}]}), None);
        assert_eq!(candidate(doc! {"_id": {"$eq": {"$a": 1}}}), None);
    }
}
