//! Query filters: parsing a filter document into a tree, and matching documents against it.
//!
//! The tree follows the server's match expressions: `{a: {$gt: 1, $lt: 5}}` is two conditions
//! on `a`, each reading the path on its own, so different array elements may satisfy them;
//! `$ne`, `$nin`, `$not` and `$exists: false` negate the condition they wrap.

use std::cell::OnceCell;
use std::cmp::Ordering;

use bson::spec::ElementType;
use bson::{Bson, Document};

use super::collation::Collator;
use super::compare::compare;
use super::decimal::Dec;
use super::depth;
use super::display::{self, Length};
use super::error::{Error, Result, codes};
use super::expression::{Context, Expression};
use super::geo;
use super::path::{Leaf, Path, any_value, is_all_digits};
use super::regex::Regex;
use super::value::{Arr, Doc, Value, type_from_name, type_from_number};
use super::{Options, Version};

/// The most parts MongoDB accepts in a path (`BSONDepth::getMaxDepthForUserStorage`).
const MAX_PATH_PARTS: usize = 180;

/// A parsed filter.
#[derive(Clone, Debug)]
pub struct Filter {
    root: Node,
    collator: Collator,
    version: Version,
    /// `$$NOW` in its `$expr`: the time it was parsed, as a server reads the clock once for a
    /// command.
    now: bson::DateTime,
}

/// Where `$expr` may stand.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Expr {
    /// At the top of the filter (a query, a `$match`).
    Allowed,
    /// Nowhere: an array filter, the condition of a `$pull`, a partial index.
    Banned,
}

impl Filter {
    /// Parses a filter as MongoDB 8.0 does, with the simple collation.
    pub fn new(filter: &Document) -> Result<Self> {
        Self::parse(filter, &Options::default())
    }

    /// Parses a filter. One that nests deeper than the server takes is refused as the `filter`
    /// of a `find` ([`depth::check`]): check the filter of another command with its own field
    /// first (`"q"` in an update statement).
    pub fn parse<'a>(filter: impl Into<Doc<'a>>, options: &Options) -> Result<Self> {
        let filter = filter.into();
        depth::check(filter, "filter")?;
        Self::build(filter, options, false, Expr::Allowed)?.optimized()
    }

    /// Parses the filter of an upsert, which may not hold `$expr` (the document the upsert
    /// inserts is built from the filter's equalities).
    pub fn parse_upsert<'a>(filter: impl Into<Doc<'a>>, options: &Options) -> Result<Self> {
        let filter = filter.into();
        depth::check(filter, "filter")?;
        Self::build(filter, options, false, Expr::Banned).map_err(|error| match error {
            Error::Server { code: codes::QUERY_FEATURE_NOT_ALLOWED, .. } => Error::server(
                codes::QUERY_FEATURE_NOT_ALLOWED,
                "$expr is not allowed in the query predicate for an upsert",
            ),
            other => other,
        })
    }

    /// Parses the filter of a partial index, which may not hold `$expr`.
    pub fn parse_partial<'a>(filter: impl Into<Doc<'a>>, options: &Options) -> Result<Self> {
        let filter = filter.into();
        depth::check(filter, "filter")?;
        Self::build(filter, options, false, Expr::Banned)
    }

    /// Parses the filter of a query in a request [`depth::check`] has read (a find's), which
    /// may hold `$expr` when `expr` says so.
    pub(crate) fn parse_query(filter: Doc<'_>, options: &Options, expr: bool) -> Result<Self> {
        Self::build(filter, options, false, if expr { Expr::Allowed } else { Expr::Banned })?.optimized()
    }

    /// Parses a filter that stands in a document [`depth::check`] has read: an array filter,
    /// the condition of a `$pull` (neither may hold `$expr`).
    pub(crate) fn parse_checked(filter: Doc<'_>, options: &Options) -> Result<Self> {
        Self::build(filter, options, false, Expr::Banned)
    }

    /// Parses the filter of a `$match` stage, in a pipeline [`depth::check`] has read: as a
    /// find's, but `$where` is not allowed there. The pipeline optimizes it
    /// ([`Filter::optimize`]) once every stage parsed.
    pub(crate) fn parse_match(filter: Doc<'_>, options: &Options) -> Result<Self> {
        Self::build(filter, options, true, Expr::Allowed)
    }

    fn build(filter: Doc<'_>, options: &Options, in_match: bool, expr: Expr) -> Result<Self> {
        // One time for every `$expr` of the filter, which their optimizer folds as `$$NOW`: the
        // command's when the options have it.
        let timed;
        let (options, now) = match options.constants.now {
            Some(now) => (options, now),
            None => {
                let now = bson::DateTime::now();
                timed = options.at(now);
                (&timed, now)
            }
        };
        let parser = Parser { level: Level::Top, version: options.version, in_match, expr, options };
        let root = parser.document(filter)?;
        Ok(Filter { root, collator: options.collator.clone(), version: options.version, now })
    }

    fn optimized(mut self) -> Result<Self> {
        self.optimize()?;
        Ok(self)
    }

    /// Optimizes the filter as the server optimizes a query once the whole of it parsed
    /// (`MatchExpression::normalize`): the expressions of its `$expr`s, in the order of the
    /// filter (a constant part that fails fails the query, before it reads a document), then the
    /// order of its conditions, which the errors of `$expr` show.
    pub(crate) fn optimize(&mut self) -> Result<()> {
        if self.root.has_expr() {
            self.root.optimize_expressions(1)?;
            self.root.normalize();
        }
        Ok(())
    }

    /// Whether a document matches. A regular expression that runs out of backtracking steps
    /// on one of its values makes this an error: the answer would be a guess.
    pub fn matches<'a>(&self, document: impl Into<Doc<'a>>) -> Result<bool> {
        self.matches_value(Value::Document(document.into()))
    }

    /// Whether a value matches, as an array element matches the filter of `$elemMatch` or of a
    /// `$pull` (documents and arrays are read by their fields; other values match nothing but
    /// conditions on no path).
    pub fn matches_value(&self, value: Value<'_>) -> Result<bool> {
        let context = Context { now: self.now, ..Context::default() };
        self.matches_in(value, &context)
    }

    /// Whether a value matches, with the `$$NOW` and the engine of `context` (a pipeline's).
    pub(crate) fn matches_in(&self, value: Value<'_>, context: &Context) -> Result<bool> {
        let cx = Cx { collator: &self.collator, exhausted: OnceCell::new(), context: *context };
        let matched = self.root.matches(value, &cx);
        match cx.exhausted.into_inner() {
            Some(error) => Err(error),
            None => Ok(matched),
        }
    }

    /// The collator.
    pub fn collator(&self) -> &Collator {
        &self.collator
    }

    /// The position of the first element of an array that the filter's `$elemMatch` matches, when
    /// the filter is a single `{field: {$elemMatch: ...}}` (a find's `$elemMatch` projection; the
    /// server's `elemMatchKey`).
    pub(crate) fn elem_match_position(&self, items: Arr<'_>) -> Result<Option<usize>> {
        let Node::Leaf { test, .. } = &self.root else { return Ok(None) };
        let context = Context { now: self.now, ..Context::default() };
        let cx = Cx { collator: &self.collator, exhausted: OnceCell::new(), context };
        let position = match test {
            Test::ElemMatchObject(filter) => items.iter().position(|element| {
                matches!(element, Value::Document(_) | Value::Array(_)) && filter.matches(element, &cx)
            }),
            Test::ElemMatchValue(conditions) => items
                .iter()
                .position(|element| conditions.iter().all(|condition| condition.matches_single(Some(element), &cx))),
            _ => None,
        };
        match cx.exhausted.into_inner() {
            Some(error) => Err(error),
            None => Ok(position),
        }
    }

    /// The tree of conditions.
    pub(crate) fn root(&self) -> &Node {
        &self.root
    }

    /// Whether MongoDB 8.0's slot-based engine compiles the filter: every expression of its
    /// `$expr` (`expressionCompatibleWithSbe`).
    pub(crate) fn is_sbe_compatible(&self) -> bool {
        let mut compatible = true;
        self.root.walk(&mut |node| {
            if let Node::Expr(expression) = node {
                compatible &= expression.is_sbe_compatible();
            }
        });
        compatible
    }

    /// The conditions on a path that every matching document meets, at the top level of the
    /// filter or under `$and`, whose values an index finds exactly: an equality (`{a: 1}`,
    /// `$eq`) or a `$in` of values none of which is null, an array or a regular expression (null
    /// also matches a missing field, an array also the array whole, which an index holds as its
    /// elements, and a regular expression matches by pattern), on a path without a numeric part
    /// (which may name a position in an array). A document matches only if one of its index keys
    /// on the path equals one of the values (as [`compare`] compares them, numbers across types),
    /// so the records an index holds with those keys are every candidate. None with a collation
    /// other than the simple one, which compares strings as an index does not.
    pub(crate) fn lookups(&self) -> Vec<(&Path, Vec<&Bson>)> {
        let mut found = Vec::new();
        if self.collator.is_simple() {
            lookups(&self.root, &mut found);
        }
        found
    }

    /// The equality conditions that every matching document meets, as the server's query
    /// optimizer leaves them for an upsert to copy: `{a: 1}`, `$eq`, `$in` of one value, the
    /// values of `$all`, and an `$or` of equal values on one path, at the top level or under
    /// `$and`. None when a condition can never match (`$alwaysFalse`, `$all: []`, and on 8.0
    /// `$in: []`), as the optimizer then drops the whole `$and`.
    pub(crate) fn equalities(&self) -> Vec<(&Path, &Bson)> {
        match Shape::of(&self.root, &self.collator, self.version) {
            Shape::Eq(path, value) => vec![(path, value)],
            Shape::And(children) => children
                .into_iter()
                .filter_map(|child| match child {
                    Shape::Eq(path, value) => Some((path, value)),
                    _ => None,
                })
                .collect(),
            _ => Vec::new(),
        }
    }
}

/// Adds the conditions of [`Filter::lookups`] in `node`.
fn lookups<'a>(node: &'a Node, found: &mut Vec<(&'a Path, Vec<&'a Bson>)>) {
    match node {
        Node::And(children) => {
            for child in children {
                lookups(child, found);
            }
        }
        Node::Leaf { path, test } if !path.is_empty() && !path.parts().iter().any(|part| is_all_digits(part)) => {
            let values: Option<Vec<&Bson>> = match test {
                Test::Compare(Op::Eq, value, _) => Some(vec![value]),
                Test::In(set) if set.regexes.is_empty() && !set.has_null => Some(set.values.iter().collect()),
                _ => None,
            };
            if let Some(values) = values
                && values.iter().all(|value| looked_up_exactly(value))
            {
                found.push((path, values));
            }
        }
        _ => {}
    }
}

/// Whether an equality with `value` matches exactly the documents with an index key equal to it
/// (`Indexability::isExactBoundsGenerating`, and no symbol, which an index holds as a string).
fn looked_up_exactly(value: &Bson) -> bool {
    matches!(
        value,
        Bson::Int32(_)
            | Bson::Int64(_)
            | Bson::Double(_)
            | Bson::Decimal128(_)
            | Bson::String(_)
            | Bson::Document(_)
            | Bson::Boolean(_)
            | Bson::DateTime(_)
            | Bson::Timestamp(_)
            | Bson::ObjectId(_)
            | Bson::Binary(_)
            | Bson::JavaScriptCode(_)
            | Bson::JavaScriptCodeWithScope(_)
            | Bson::MinKey
            | Bson::MaxKey
    )
}

/// A condition as the server's optimizer (`MatchExpression::optimize`) leaves it, as far as an
/// upsert's equalities go.
enum Shape<'a> {
    True,
    False,
    Eq(&'a Path, &'a Bson),
    And(Vec<Shape<'a>>),
    Or(Vec<Shape<'a>>),
    Other,
}

impl<'a> Shape<'a> {
    fn of(node: &'a Node, collator: &Collator, version: Version) -> Shape<'a> {
        match node {
            Node::AlwaysTrue => Shape::True,
            Node::AlwaysFalse => Shape::False,
            Node::Leaf { path, test: Test::Compare(Op::Eq, value, _) } => Shape::Eq(path, value),
            Node::Leaf { path, test: Test::In(set) } if set.regexes.is_empty() => match set.values.first() {
                // `$in: []` is always false from 8.0 on.
                None if version >= Version::V8_0 => Shape::False,
                Some(first) if set.values.iter().all(|value| compare(value.into(), first.into(), collator).is_eq()) => {
                    Shape::Eq(path, first)
                }
                _ => Shape::Other,
            },
            Node::And(children) => {
                let mut list = Vec::new();
                for child in children {
                    match Shape::of(child, collator, version) {
                        Shape::And(grandchildren) => list.extend(grandchildren),
                        Shape::True => {}
                        shape => list.push(shape),
                    }
                }
                if list.iter().any(|shape| matches!(shape, Shape::False)) {
                    return Shape::False;
                }
                match list.len() {
                    0 => Shape::True,
                    1 => list.pop().unwrap_or(Shape::True),
                    _ => Shape::And(list),
                }
            }
            Node::Or(children) => {
                let mut list = Vec::new();
                for child in children {
                    match Shape::of(child, collator, version) {
                        Shape::Or(grandchildren) => list.extend(grandchildren),
                        Shape::False => {}
                        shape => list.push(shape),
                    }
                }
                if list.iter().any(|shape| matches!(shape, Shape::True)) {
                    return Shape::True;
                }
                match list.len() {
                    0 => Shape::False,
                    1 => list.pop().unwrap_or(Shape::False),
                    // Equalities on one path become `$in`, which 8.0 (not 7.0) optimizes again
                    // into an equality when its values are all equal.
                    _ => match list.first() {
                        Some(Shape::Eq(path, first))
                            if version >= Version::V8_0
                                && list.iter().all(|shape| {
                                    matches!(shape, Shape::Eq(other, value)
                                    if other.dotted() == path.dotted()
                                        && !matches!(value, Bson::RegularExpression(_))
                                        && compare((*value).into(), (*first).into(), collator).is_eq())
                                }) =>
                        {
                            Shape::Eq(path, first)
                        }
                        _ => Shape::Or(list),
                    },
                }
            }
            Node::Nor(_) | Node::Not(_) | Node::Leaf { .. } | Node::Expr(_) => Shape::Other,
        }
    }
}

/// A condition of a filter.
#[derive(Clone, Debug)]
pub(crate) enum Node {
    And(Vec<Node>),
    Or(Vec<Node>),
    Nor(Vec<Node>),
    Not(Box<Node>),
    AlwaysTrue,
    AlwaysFalse,
    /// A test of the values a path reads.
    Leaf {
        path: Path,
        test: Test,
    },
    /// `$expr`: the truth of an expression of the document.
    Expr(Box<Expression>),
}

/// What a leaf tests each value for.
#[derive(Clone, Debug)]
pub(crate) enum Test {
    Compare(Op, Bson, NullMatches),
    In(InSet),
    Regex(Box<Regex>),
    Exists,
    Type(TypeSet),
    Mod(i64, i64),
    Size(i64),
    ElemMatchObject(Box<Node>),
    ElemMatchValue(Vec<Node>),
    Geo(Box<GeoTest>),
}

/// `$geoWithin` or `$geoIntersects` of a region: the engine answers for stored points (GeoJSON
/// `Point` and `MultiPoint` values, and legacy coordinate pairs), and refuses the query for other
/// stored geometries and for a point too close to the region's boundary to tell its side.
#[derive(Clone, Debug)]
pub(crate) struct GeoTest {
    /// `$geoWithin` (every point inside) rather than `$geoIntersects` (one point inside).
    within: bool,
    region: geo::Region,
}

impl GeoTest {
    fn operator(&self) -> &'static str {
        if self.within { "$geoWithin" } else { "$geoIntersects" }
    }

    fn matches(&self, value: Value<'_>, cx: &Cx<'_>) -> bool {
        if !matches!(value, Value::Document(_) | Value::Array(_)) {
            return false;
        }
        // A value that is no geometry matches nothing, as on a server without an index (with a
        // 2dsphere index, no such value is stored).
        let Ok(geometry) = geo::stored("", value) else { return false };
        let Some(points) = geo::points(&geometry) else {
            let _ = cx.exhausted.set(Error::not_implemented(format!(
                "{} of stored {} values (only points)",
                self.operator(),
                geo::kind(&geometry)
            )));
            return false;
        };
        let (mut inside, mut outside, mut boundary) = (false, false, false);
        for point in points {
            match self.region.side(*point) {
                geo::Side::Inside => inside = true,
                geo::Side::Outside => outside = true,
                geo::Side::Boundary => boundary = true,
            }
        }
        let decided = if self.within { outside || !boundary } else { inside || !boundary };
        if !decided {
            let _ = cx.exhausted.set(Error::not_implemented(format!(
                "{} of a point within a centimeter of the region's boundary, whose side only S2's exact \
                 predicates tell",
                self.operator()
            )));
            return false;
        }
        if self.within { !outside } else { inside }
    }
}

/// What matching reads besides the values: the collation, and the refusal of the first regular
/// expression that ran out of backtracking steps (which then matched nothing, so that the
/// answer is refused rather than guessed).
pub(crate) struct Cx<'a> {
    pub(crate) collator: &'a Collator,
    exhausted: OnceCell<Error>,
    /// `$$NOW` and the engine of `$expr`.
    context: Context,
}

/// A comparison operator.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Op {
    Eq,
    Lt,
    Lte,
    Gt,
    Gte,
}

/// What null in a filter matches besides null: MongoDB 7.0 also matches undefined.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum NullMatches {
    Missing,
    MissingOrUndefined,
}

/// The values of `$in`.
#[derive(Clone, Debug)]
pub(crate) struct InSet {
    values: Vec<Bson>,
    regexes: Vec<Regex>,
    has_null: bool,
    null_matches: NullMatches,
    /// The values but null, in the order [`compare`] gives them with the simple collation, each
    /// once (`None` with another collation): a value of the document is one of them if a binary
    /// search finds it, which reads `log n` of them rather than all.
    sorted: Option<Vec<Bson>>,
}

impl InSet {
    /// Sorts the values for [`InSet::contains`], when strings compare as bytes.
    fn seal(&mut self, collator: &Collator) {
        if !collator.is_simple() {
            return;
        }
        let mut sorted: Vec<Bson> = self.values.iter().filter(|value| !matches!(value, Bson::Null)).cloned().collect();
        sorted.sort_by(|a, b| compare(a.into(), b.into(), collator));
        sorted.dedup_by(|a, b| compare((&*a).into(), (&*b).into(), collator).is_eq());
        self.sorted = Some(sorted);
    }

    /// Whether `value` equals a value of the set, as `$eq` compares them (the regular expressions
    /// aside). Null and undefined match only the set's null; any other value only a value of the
    /// set of its canonical type that [`compare`] finds equal, which the sorted values find.
    fn contains(&self, value: Value<'_>, collator: &Collator) -> bool {
        let rank = super::value::canonical_rank(value.element_type());
        let null_rank = super::value::canonical_rank(ElementType::Null);
        let undefined_rank = super::value::canonical_rank(ElementType::Undefined);
        match &self.sorted {
            Some(sorted) if collator.is_simple() => {
                if rank == null_rank || rank == undefined_rank {
                    self.has_null && compare_matches(Op::Eq, Some(value), &Bson::Null, self.null_matches, collator)
                } else {
                    sorted.binary_search_by(|candidate| compare(candidate.into(), value, collator)).is_ok()
                }
            }
            _ => self
                .values
                .iter()
                .any(|candidate| compare_matches(Op::Eq, Some(value), candidate, self.null_matches, collator)),
        }
    }
}

/// The types of `$type`.
#[derive(Clone, Debug, Default)]
pub(crate) struct TypeSet {
    numbers: bool,
    types: Vec<ElementType>,
}

impl Test {
    fn leaf(&self) -> Leaf {
        match self {
            Test::Size(_) | Test::ElemMatchObject(_) | Test::ElemMatchValue(_) => Leaf::Whole,
            _ => Leaf::Traverse,
        }
    }

    /// `matchesSingleElement`.
    fn matches(&self, value: Option<Value<'_>>, cx: &Cx<'_>) -> bool {
        match self {
            Test::Compare(op, operand, null_matches) => {
                compare_matches(*op, value, operand, *null_matches, cx.collator)
            }
            Test::In(set) => {
                let Some(value) = value else { return set.has_null };
                set.contains(value, cx.collator) || set.regexes.iter().any(|regex| regex_matches(regex, value, cx))
            }
            Test::Regex(regex) => value.is_some_and(|value| regex_matches(regex, value, cx)),
            Test::Exists => value.is_some(),
            Test::Type(types) => value.is_some_and(|value| types.contains(value.element_type())),
            Test::Mod(divisor, remainder) => value.is_some_and(|value| mod_matches(value, *divisor, *remainder)),
            Test::Size(size) => match value {
                Some(Value::Array(array)) => *size >= 0 && array.len() as i64 == *size,
                _ => false,
            },
            Test::ElemMatchObject(filter) => match value {
                Some(Value::Array(array)) => array.iter().any(|element| {
                    matches!(element, Value::Document(_) | Value::Array(_)) && filter.matches(element, cx)
                }),
                _ => false,
            },
            Test::ElemMatchValue(conditions) => match value {
                Some(Value::Array(array)) => array
                    .iter()
                    .any(|element| conditions.iter().all(|condition| condition.matches_single(Some(element), cx))),
                _ => false,
            },
            Test::Geo(test) => value.is_some_and(|value| test.matches(value, cx)),
        }
    }
}

impl Node {
    /// Whether the document (or the array element read as one) matches.
    pub(crate) fn matches(&self, root: Value<'_>, cx: &Cx<'_>) -> bool {
        match self {
            Node::And(children) => children.iter().all(|child| child.matches(root, cx)),
            Node::Or(children) => children.iter().any(|child| child.matches(root, cx)),
            Node::Nor(children) => !children.iter().any(|child| child.matches(root, cx)),
            Node::Not(child) => !child.matches(root, cx),
            Node::AlwaysTrue => true,
            Node::AlwaysFalse => false,
            Node::Leaf { path, test } => {
                any_value(root, path.parts(), test.leaf(), &mut |value| test.matches(value, cx))
            }
            Node::Expr(expression) => {
                let Value::Document(document) = root else { return false };
                match expression.evaluate(document, &cx.context) {
                    Ok(value) => value.as_ref().is_some_and(|value| Value::from(value).truthy()),
                    Err(error) => {
                        // The first error ends the query; what matched until then does not count.
                        let _ = cx.exhausted.set(error);
                        false
                    }
                }
            }
        }
    }

    /// Calls `visit` on the node and on every node under it, `$elemMatch` included.
    fn walk(&self, visit: &mut dyn FnMut(&Node)) {
        visit(self);
        match self {
            Node::And(children) | Node::Or(children) | Node::Nor(children) => {
                for child in children {
                    child.walk(visit);
                }
            }
            Node::Not(child) => child.walk(visit),
            Node::Leaf { test: Test::ElemMatchObject(child), .. } => child.walk(visit),
            Node::Leaf { test: Test::ElemMatchValue(children), .. } => {
                for child in children {
                    child.walk(visit);
                }
            }
            Node::AlwaysTrue | Node::AlwaysFalse | Node::Leaf { .. } | Node::Expr(_) => {}
        }
    }

    /// Whether a `$expr` stands in the tree.
    fn has_expr(&self) -> bool {
        let mut found = false;
        self.walk(&mut |node| found |= matches!(node, Node::Expr(_)));
        found
    }

    /// Optimizes the expressions of the `$expr`s, in the order of the filter, as the server
    /// optimizes a query before it runs it (constant parts that fail fail the query). The server
    /// optimizes each condition of the tree in a call of its own that puts its context on an
    /// error: an error has one "Failed to optimize expression" for each of `levels`.
    fn optimize_expressions(&mut self, levels: usize) -> Result<()> {
        match self {
            Node::And(children) | Node::Or(children) | Node::Nor(children) => {
                children.iter_mut().try_for_each(|child| child.optimize_expressions(levels + 1))
            }
            Node::Not(child) => child.optimize_expressions(levels + 1),
            Node::Expr(expression) => expression.optimize().map_err(|mut error| {
                for _ in 0..levels {
                    error = super::projection::context(error, "Failed to optimize expression");
                }
                error
            }),
            Node::AlwaysTrue | Node::AlwaysFalse | Node::Leaf { .. } => Ok(()),
        }
    }

    /// Orders the conditions as the server's normalized tree does (`sortMatchExpressionTree`,
    /// after `$and`s in `$and`s and `$or`s in `$or`s are flattened): by the kind of condition,
    /// `$and` and `$or` first and `$expr` after the conditions on paths. A condition after one
    /// that decides the answer is not evaluated, which the errors of `$expr` show.
    fn normalize(&mut self) {
        match self {
            Node::And(children) | Node::Or(children) | Node::Nor(children) => {
                for child in children.iter_mut() {
                    child.normalize();
                }
            }
            Node::Not(child) => child.normalize(),
            _ => return,
        }
        match self {
            Node::And(children) => flatten(children, |node| matches!(node, Node::And(_))),
            Node::Or(children) => flatten(children, |node| matches!(node, Node::Or(_))),
            _ => {}
        }
        if let Node::And(children) | Node::Or(children) | Node::Nor(children) = self {
            children.sort_by_key(Node::rank);
        }
    }

    /// The position of the kind of condition in the server's order (`MatchExpression::MatchType`).
    fn rank(&self) -> u8 {
        match self {
            Node::And(_) => 0,
            Node::Or(_) => 1,
            Node::Leaf { test, .. } => match test {
                Test::ElemMatchObject(_) => 2,
                Test::ElemMatchValue(_) => 3,
                Test::Size(_) => 4,
                Test::Compare(Op::Eq, ..) => 5,
                Test::Compare(Op::Lte, ..) => 6,
                Test::Compare(Op::Lt, ..) => 7,
                Test::Compare(Op::Gt, ..) => 8,
                Test::Compare(Op::Gte, ..) => 9,
                Test::Regex(_) => 10,
                Test::Mod(..) => 11,
                Test::Exists => 12,
                Test::In(_) => 13,
                Test::Type(_) => 20,
                Test::Geo(_) => 21,
            },
            Node::Not(_) => 18,
            Node::Nor(_) => 19,
            Node::Expr(_) => 23,
            Node::AlwaysFalse => 24,
            Node::AlwaysTrue => 25,
        }
    }

    /// Whether one value matches a condition on no path (inside `$elemMatch` and `$not`).
    pub(crate) fn matches_single(&self, value: Option<Value<'_>>, cx: &Cx<'_>) -> bool {
        match self {
            Node::And(children) => children.iter().all(|child| child.matches_single(value, cx)),
            Node::Or(children) => children.iter().any(|child| child.matches_single(value, cx)),
            Node::Nor(children) => !children.iter().any(|child| child.matches_single(value, cx)),
            Node::Not(child) => !child.matches_single(value, cx),
            Node::AlwaysTrue => true,
            Node::AlwaysFalse => false,
            Node::Leaf { test, .. } => test.matches(value, cx),
            // `$expr` stands only at the top of a filter.
            Node::Expr(_) => false,
        }
    }
}

/// Moves the children of the nodes `nested` picks into `children`, in their place.
fn flatten(children: &mut Vec<Node>, nested: impl Fn(&Node) -> bool) {
    if !children.iter().any(&nested) {
        return;
    }
    let mut flat = Vec::with_capacity(children.len());
    for child in children.drain(..) {
        if nested(&child) {
            match child {
                Node::And(grandchildren) | Node::Or(grandchildren) => flat.extend(grandchildren),
                other => flat.push(other),
            }
        } else {
            flat.push(child);
        }
    }
    *children = flat;
}

impl TypeSet {
    fn contains(&self, element_type: ElementType) -> bool {
        (self.numbers
            && matches!(
                element_type,
                ElementType::Double | ElementType::Int32 | ElementType::Int64 | ElementType::Decimal128
            ))
            || self.types.contains(&element_type)
    }
}

/// `ComparisonMatchExpression::matchesSingleElement`.
fn compare_matches(
    op: Op,
    value: Option<Value<'_>>,
    operand: &Bson,
    null_matches: NullMatches,
    collator: &Collator,
) -> bool {
    let operand = Value::from(operand);
    let operand_rank = super::value::canonical_rank(operand.element_type());
    let value_rank = value.map_or(0, |value| super::value::canonical_rank(value.element_type()));
    let Some(value) = value.filter(|_| value_rank == operand_rank) else {
        if value_rank != operand_rank {
            // Null in the filter matches a missing value for $eq, $lte and $gte (and undefined in
            // MongoDB 7.0).
            if value_rank + operand_rank == 5 {
                let missing = value.is_none()
                    || (null_matches == NullMatches::MissingOrUndefined && matches!(value, Some(Value::Undefined)));
                return missing && matches!(op, Op::Eq | Op::Lte | Op::Gte);
            }
            match operand {
                Value::MaxKey => return matches!(op, Op::Lt | Op::Lte),
                Value::MinKey => return matches!(op, Op::Gt | Op::Gte),
                _ => return false,
            }
        }
        return false;
    };
    if op != Op::Eq {
        let value_nan = is_nan(value);
        let operand_nan = is_nan(operand);
        if value_nan || operand_nan {
            let both = value_nan && operand_nan;
            return match op {
                Op::Lt | Op::Gt => false,
                _ => both,
            };
        }
    }
    let order = compare(value, operand, collator);
    match op {
        Op::Eq => order == Ordering::Equal,
        Op::Lt => order == Ordering::Less,
        Op::Lte => order != Ordering::Greater,
        Op::Gt => order == Ordering::Greater,
        Op::Gte => order != Ordering::Less,
    }
}

fn is_nan(value: Value<'_>) -> bool {
    match value {
        Value::Double(number) => number.is_nan(),
        Value::Decimal128(number) => Dec::from(number).is_nan(),
        _ => false,
    }
}

fn regex_matches(regex: &Regex, value: Value<'_>, cx: &Cx<'_>) -> bool {
    match value {
        // Once a match failed (past its steps, or the command's time limit), the answer is
        // refused: the document's other matches would only take time.
        Value::String(_) | Value::Symbol(_) if cx.exhausted.get().is_some() => false,
        Value::String(text) | Value::Symbol(text) => regex.is_match(text).unwrap_or_else(|error| {
            // Matching nothing: the caller refuses the answer.
            let _ = cx.exhausted.set(error);
            false
        }),
        Value::Regex(pattern, options) => pattern == regex.pattern() && options == regex.options(),
        _ => false,
    }
}

/// `ModMatchExpression::matchesSingleElement`.
fn mod_matches(value: Value<'_>, divisor: i64, remainder: i64) -> bool {
    let dividend = match value {
        Value::Int32(number) => i64::from(number),
        Value::Int64(number) => number,
        Value::Double(number) => {
            if !number.is_finite() {
                return false;
            }
            let truncated = number.trunc();
            if !(-9_223_372_036_854_775_808.0..9_223_372_036_854_775_808.0).contains(&truncated) {
                return false;
            }
            truncated as i64
        }
        Value::Decimal128(number) => {
            let Some(truncated) = truncate_decimal(Dec::from(number)) else { return false };
            truncated
        }
        _ => return false,
    };
    dividend.wrapping_rem(divisor) == remainder
}

/// A decimal rounded toward zero, if it fits an `i64`.
fn truncate_decimal(value: Dec) -> Option<i64> {
    let Dec::Finite { negative, coefficient, exponent } = value else { return None };
    let mut magnitude = coefficient;
    if exponent < 0 {
        for _ in 0..exponent.unsigned_abs().min(40) {
            magnitude /= 10;
        }
    } else {
        for _ in 0..exponent {
            magnitude = magnitude.checked_mul(10)?;
        }
    }
    if negative {
        if magnitude <= 1u128 << 63 { Some((magnitude as i128).wrapping_neg() as i64) } else { None }
    } else {
        i64::try_from(magnitude).ok()
    }
}

/// Where a filter document is parsed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Level {
    /// The filter itself.
    Top,
    /// A filter inside `$elemMatch` (and `$pull`).
    Sub,
}

struct Parser<'o> {
    level: Level,
    version: Version,
    /// The filter of a `$match` stage, which may not run JavaScript (`$where`).
    in_match: bool,
    /// Whether `$expr` may stand at the top.
    expr: Expr,
    /// The release and the collation of `$expr`'s expressions.
    options: &'o Options,
}

impl<'o> Parser<'o> {
    /// The parser of a filter inside `$elemMatch`.
    fn sub(&self) -> Parser<'o> {
        Parser {
            level: Level::Sub,
            version: self.version,
            in_match: self.in_match,
            expr: self.expr,
            options: self.options,
        }
    }

    fn null_matches(&self) -> NullMatches {
        match self.version {
            Version::V7_0 => NullMatches::MissingOrUndefined,
            Version::V8_0 => NullMatches::Missing,
        }
    }

    /// The message of the release.
    fn says(&self, v7_0: impl Into<String>, v8_0: impl Into<String>) -> String {
        match self.version {
            Version::V7_0 => v7_0.into(),
            Version::V8_0 => v8_0.into(),
        }
    }

    /// A comparison of a path's values with an operand.
    fn comparison(&self, op: Op, name: &str, operand: Value<'_>) -> Result<Test> {
        if op != Op::Eq && matches!(operand, Value::Regex(..)) {
            return Err(Error::bad_value(self.says(
                format!("Can't have RegEx as arg to predicate over field '{name}'."),
                format!("Can't have RegEx as arg to non-equality predicate over field '{name}'."),
            )));
        }
        if matches!(operand, Value::Undefined) {
            return Err(Error::bad_value("cannot compare to undefined"));
        }
        Ok(Test::Compare(op, operand.to_bson(), self.null_matches()))
    }

    /// `parse`: a document of conditions, all of which must hold.
    fn document(&self, filter: Doc<'_>) -> Result<Node> {
        let mut children = Vec::new();
        for (key, value) in filter.iter() {
            if let Some(name) = key.strip_prefix('$') {
                if let Some(node) = self.pathless(name, key, value)? {
                    children.push(node);
                }
                continue;
            }
            if key.bytes().filter(|byte| *byte == b'.').count() + 1 > MAX_PATH_PARTS {
                return Err(Error::server(5729100, "FieldPath is too long"));
            }
            let path = Path::parse(key);
            if is_expression_document(value, false) {
                let Value::Document(operators) = value else { unreachable!("an expression document is a document") };
                self.operators(&path, operators, &mut children)?;
                continue;
            }
            if let Value::Regex(pattern, options) = value {
                children.push(Node::Leaf { path, test: Test::Regex(Box::new(Regex::new(pattern, options)?)) });
                continue;
            }
            children.push(Node::Leaf { path, test: self.comparison(Op::Eq, key, value)? });
        }
        Ok(if children.len() == 1 { children.pop().unwrap_or(Node::AlwaysTrue) } else { Node::And(children) })
    }

    /// A top-level operator (`$and`, `$or`, ...); `None` for `$comment`.
    fn pathless(&self, name: &str, key: &str, value: Value<'_>) -> Result<Option<Node>> {
        Ok(Some(match name {
            "and" | "or" | "nor" => {
                let Value::Array(array) = value else {
                    return Err(Error::bad_value(
                        self.says(format!("${name} must be an array"), format!("${name} argument must be an array")),
                    ));
                };
                if array.is_empty() {
                    return Err(Error::bad_value(self.says(
                        "$and/$or/$nor must be a nonempty array",
                        format!("${name} argument must be a non-empty array"),
                    )));
                }
                let mut children = Vec::new();
                for entry in array.iter() {
                    let Value::Document(entry) = entry else {
                        return Err(Error::bad_value(self.says(
                            "$or/$and/$nor entries need to be full objects",
                            format!("${name} argument's entries must be objects"),
                        )));
                    };
                    children.push(self.document(entry)?);
                }
                match name {
                    "and" => Node::And(children),
                    "or" => Node::Or(children),
                    _ => Node::Nor(children),
                }
            }
            "comment" => return Ok(None),
            "alwaysTrue" | "alwaysFalse" => {
                let number = integer_to_long(key, value)?;
                if number != 1 {
                    return Err(Error::failed_to_parse(format!("${name} must be an integer value of 1")));
                }
                if name == "alwaysTrue" { Node::AlwaysTrue } else { Node::AlwaysFalse }
            }
            "ref" | "id" | "db" => Node::Leaf { path: Path::parse(key), test: self.comparison(Op::Eq, key, value)? },
            "expr" | "where" | "text" | "sampleRate" if self.level == Level::Sub => {
                return Err(Error::bad_value(format!("${name} can only be applied to the top-level document")));
            }
            "where" if self.in_match => return Err(Error::bad_value("$where is not allowed in this context")),
            "expr" if self.expr == Expr::Banned => {
                return Err(Error::server(codes::QUERY_FEATURE_NOT_ALLOWED, "$expr is not allowed in this context"));
            }
            // Optimized once the whole filter parsed.
            "expr" => Node::Expr(Box::new(Expression::parse(value, self.options)?)),
            "where" | "text" | "jsonSchema" | "sampleRate" => {
                return Err(Error::not_implemented(format!("the ${name} query operator")));
            }
            _ if name.starts_with('_') && is_internal_pathless(name) => {
                return Err(Error::not_implemented(format!("the ${name} query operator")));
            }
            _ => {
                let hint = if name == "not" {
                    ". If you are trying to negate an entire expression, use $nor."
                } else {
                    ". If you have a field name that starts with a '$' symbol, consider using $getField or $setField."
                };
                return Err(Error::bad_value(format!("unknown top level operator: {key}{hint}")));
            }
        }))
    }

    /// `parseSub`: the operators of one path (`{$gt: 1, $lt: 5}`).
    fn operators(&self, path: &Path, operators: Doc<'_>, out: &mut Vec<Node>) -> Result<()> {
        if let Some((first, Value::Document(_) | Value::Array(_))) = operators.first()
            && matches!(first, "$near" | "$nearSphere" | "$geoNear")
        {
            return Err(Error::not_implemented(format!("the {first} query operator")));
        }
        for (key, value) in operators.iter() {
            // The operators that hold filters recurse; the others go through a function of their
            // own, whose frame is not on the stack once per level of a deep filter.
            let node = match key {
                "$not" => Some(self.not(path, value)?),
                "$elemMatch" => Some(self.elem_match(path, value)?),
                "$all" => Some(self.all(path, value)?),
                _ => self.operator(path, operators, key, value)?,
            };
            if let Some(node) = node {
                out.push(node);
            }
        }
        Ok(())
    }

    /// `parseSubField`: one operator of a path, other than `$not`, `$elemMatch` and `$all`.
    #[inline(never)]
    fn operator(&self, path: &Path, context: Doc<'_>, key: &str, value: Value<'_>) -> Result<Option<Node>> {
        let leaf = |test| Ok(Some(Node::Leaf { path: path.clone(), test }));
        let name = path.dotted();
        match key {
            "$eq" => leaf(self.comparison(Op::Eq, &name, value)?),
            "$lt" => leaf(self.comparison(Op::Lt, &name, value)?),
            "$lte" => leaf(self.comparison(Op::Lte, &name, value)?),
            "$gt" => leaf(self.comparison(Op::Gt, &name, value)?),
            "$gte" => leaf(self.comparison(Op::Gte, &name, value)?),
            "$ne" => {
                if matches!(value, Value::Regex(..)) {
                    return Err(Error::bad_value("Can't have regex as arg to $ne."));
                }
                Ok(Some(Node::Not(Box::new(Node::Leaf {
                    path: path.clone(),
                    test: self.comparison(Op::Eq, &name, value)?,
                }))))
            }
            "$in" | "$nin" => {
                let Value::Array(array) = value else {
                    return Err(Error::bad_value(format!("{key} needs an array")));
                };
                let mut set = InSet {
                    values: Vec::new(),
                    regexes: Vec::new(),
                    has_null: false,
                    null_matches: self.null_matches(),
                    sorted: None,
                };
                for element in array.iter() {
                    if is_expression_document(element, false) {
                        return Err(Error::bad_value("cannot nest $ under $in"));
                    }
                    match element {
                        Value::Regex(pattern, options) => set.regexes.push(Regex::new(pattern, options)?),
                        Value::Undefined => {
                            return Err(Error::bad_value(self.says(
                                "InMatchExpression equality cannot be undefined",
                                "Cannot insert undefined into InListData",
                            )));
                        }
                        Value::Null => {
                            set.has_null = true;
                            set.values.push(Bson::Null);
                        }
                        other => set.values.push(other.to_bson()),
                    }
                }
                set.seal(&self.options.collator);
                let node = Node::Leaf { path: path.clone(), test: Test::In(set) };
                Ok(Some(if key == "$nin" { Node::Not(Box::new(node)) } else { node }))
            }
            "$size" => {
                let size = integer_to_non_negative_int(key, value)
                    .map_err(|error| Error::bad_value(format!("Failed to parse $size. {}", error.message())))?;
                leaf(Test::Size(size))
            }
            "$exists" => {
                let node = Node::Leaf { path: path.clone(), test: Test::Exists };
                Ok(Some(if value.truthy() || matches!(value, Value::Document(_) | Value::Array(_)) {
                    node
                } else {
                    Node::Not(Box::new(node))
                }))
            }
            "$type" => {
                let types = parse_type_set(value)?;
                if types.types.is_empty() && !types.numbers {
                    return Err(Error::failed_to_parse(format!("{name} must match at least one type")));
                }
                leaf(Test::Type(types))
            }
            "$mod" => leaf(parse_mod(value)?),
            "$options" => {
                if context.iter().any(|(key, _)| key == "$regex") {
                    Ok(None)
                } else {
                    Err(Error::bad_value("$options needs a $regex"))
                }
            }
            "$regex" => leaf(Test::Regex(Box::new(parse_regex_document(context)?))),
            "$not" | "$elemMatch" | "$all" => unreachable!("{key} is parsed by `operators`"),
            "$within" | "$geoWithin" | "$geoIntersects" => leaf(Test::Geo(Box::new(parse_geo(key, value)?))),
            "$near" | "$nearSphere" | "$geoNear" | "$minDistance" | "$maxDistance" | "$bitsAllClear"
            | "$bitsAllSet" | "$bitsAnyClear" | "$bitsAnySet" => {
                Err(Error::not_implemented(format!("the {key} query operator")))
            }
            _ if key.starts_with("$_internal") && is_internal_path_operator(&key[1..]) => {
                Err(Error::not_implemented(format!("the {key} query operator")))
            }
            "$where" => Err(Error::bad_value("$where cannot be applied to a field")),
            _ => Err(Error::bad_value(format!("unknown operator: {key}"))),
        }
    }

    /// `$not`: a regex, or a document of operators.
    fn not(&self, path: &Path, value: Value<'_>) -> Result<Node> {
        if let Value::Regex(pattern, options) = value {
            let regex = Regex::new(pattern, options)?;
            return Ok(Node::Not(Box::new(Node::Leaf { path: path.clone(), test: Test::Regex(Box::new(regex)) })));
        }
        let Value::Document(operators) = value else {
            return Err(Error::bad_value(
                self.says("$not needs a regex or a document", "$not argument must be a regex or an object"),
            ));
        };
        if operators.is_empty() {
            return Err(Error::bad_value(
                self.says("$not cannot be empty", "$not argument must be a non-empty object"),
            ));
        }
        let mut children = Vec::new();
        self.operators(path, operators, &mut children)?;
        Ok(Node::Not(Box::new(Node::And(children))))
    }

    fn elem_match(&self, path: &Path, value: Value<'_>) -> Result<Node> {
        let Value::Document(object) = value else {
            return Err(Error::bad_value("$elemMatch needs an Object"));
        };
        let value_form = is_expression_document(value, true)
            && object.first().is_some_and(|(key, _)| !is_pathless_operator(&key[1..]));
        if value_form {
            let mut children = Vec::new();
            self.sub().operators(&Path::empty(), object, &mut children)?;
            return Ok(Node::Leaf { path: path.clone(), test: Test::ElemMatchValue(children) });
        }
        let sub = self.sub().document(object)?;
        Ok(Node::Leaf { path: path.clone(), test: Test::ElemMatchObject(Box::new(sub)) })
    }

    fn all(&self, path: &Path, value: Value<'_>) -> Result<Node> {
        let Value::Array(array) = value else {
            return Err(Error::bad_value("$all needs an array"));
        };
        let first_is_elem_match = matches!(array.get(0), Some(Value::Document(first))
            if first.first().is_some_and(|(key, _)| key == "$elemMatch"));
        let mut children = Vec::new();
        if first_is_elem_match {
            for element in array.iter() {
                let Value::Document(object) = element else {
                    return Err(Error::bad_value("$all/$elemMatch has to be consistent"));
                };
                match object.first() {
                    Some(("$elemMatch", inner)) => children.push(self.elem_match(path, inner)?),
                    _ => return Err(Error::bad_value("$all/$elemMatch has to be consistent")),
                }
            }
            return Ok(Node::And(children));
        }
        for element in array.iter() {
            match element {
                Value::Regex(pattern, options) => children.push(Node::Leaf {
                    path: path.clone(),
                    test: Test::Regex(Box::new(Regex::new(pattern, options)?)),
                }),
                Value::Document(object) if object.first().is_some_and(|(key, _)| is_path_accepting_keyword(key)) => {
                    return Err(Error::bad_value("no $ expressions in $all"));
                }
                other => children
                    .push(Node::Leaf { path: path.clone(), test: self.comparison(Op::Eq, &path.dotted(), other)? }),
            }
        }
        Ok(if children.is_empty() { Node::AlwaysFalse } else { Node::And(children) })
    }
}

/// `isExpressionDocument`: a non-empty document whose first field starts with `$`, and that is
/// not a DBRef.
fn is_expression_document(value: Value<'_>, allow_incomplete_dbref: bool) -> bool {
    let Value::Document(document) = value else { return false };
    let Some((first, _)) = document.first() else { return false };
    if !first.starts_with('$') {
        return false;
    }
    !is_dbref_document(document, allow_incomplete_dbref)
}

fn is_dbref_document(document: Doc<'_>, allow_incomplete: bool) -> bool {
    let (mut has_ref, mut has_id, mut has_db) = (false, false, false);
    for (key, _) in document.iter() {
        match key {
            "$ref" => has_ref = true,
            "$id" => has_id = true,
            "$db" => has_db = true,
            _ => {}
        }
        if has_ref && has_id {
            break;
        }
    }
    if allow_incomplete { has_ref || has_id || has_db } else { has_ref && has_id }
}

/// The operators that take no path (`retrievePathlessParser`).
fn is_pathless_operator(name: &str) -> bool {
    matches!(
        name,
        "alwaysFalse"
            | "alwaysTrue"
            | "and"
            | "comment"
            | "db"
            | "expr"
            | "id"
            | "jsonSchema"
            | "nor"
            | "or"
            | "ref"
            | "sampleRate"
            | "text"
            | "where"
    ) || is_internal_pathless(name)
}

fn is_internal_pathless(name: &str) -> bool {
    matches!(
        name,
        "_internalBucketGeoWithin"
            | "_internalPath"
            | "_internalSchemaAllowedProperties"
            | "_internalSchemaCond"
            | "_internalSchemaMaxProperties"
            | "_internalSchemaMinProperties"
            | "_internalSchemaRootDocEq"
            | "_internalSchemaXor"
    )
}

fn is_internal_path_operator(name: &str) -> bool {
    matches!(
        name,
        "_internalExprEq"
            | "_internalExprGt"
            | "_internalExprGte"
            | "_internalExprLt"
            | "_internalExprLte"
            | "_internalEqHash"
            | "_internalSchemaAllElemMatchFromIndex"
            | "_internalSchemaBinDataEncryptedType"
            | "_internalSchemaBinDataSubType"
            | "_internalSchemaEq"
            | "_internalSchemaFmod"
            | "_internalSchemaMatchArrayIndex"
            | "_internalSchemaMaxItems"
            | "_internalSchemaMaxLength"
            | "_internalSchemaMinItems"
            | "_internalSchemaMinLength"
            | "_internalSchemaObjectMatch"
            | "_internalSchemaType"
            | "_internalSchemaUniqueItems"
    )
}

/// Whether a field name is an operator that takes a path (`parsePathAcceptingKeyword`).
pub(crate) fn is_path_accepting_keyword(key: &str) -> bool {
    let Some(name) = key.strip_prefix('$') else { return false };
    matches!(
        name,
        "all"
            | "bitsAllClear"
            | "bitsAllSet"
            | "bitsAnyClear"
            | "bitsAnySet"
            | "elemMatch"
            | "eq"
            | "exists"
            | "geoIntersects"
            | "geoNear"
            | "geoWithin"
            | "gt"
            | "gte"
            | "in"
            | "lt"
            | "lte"
            | "mod"
            | "ne"
            | "near"
            | "nearSphere"
            | "nin"
            | "options"
            | "regex"
            | "size"
            | "type"
            | "within"
    ) || is_internal_path_operator(name)
}

/// `parseRegexDocument`: `$regex` with `$options`, in either order.
fn parse_regex_document(context: Doc<'_>) -> Result<Regex> {
    let mut pattern: &str = "";
    let mut options: &str = "";
    for (key, value) in context.iter() {
        match key {
            "$regex" => match value {
                Value::String(text) => pattern = text,
                Value::Regex(regex_pattern, flags) => {
                    pattern = regex_pattern;
                    if !flags.is_empty() {
                        if !options.is_empty() {
                            return Err(Error::server(51074, "options set in both $regex and $options"));
                        }
                        options = flags;
                    }
                }
                _ => return Err(Error::bad_value("$regex has to be a string")),
            },
            "$options" => {
                let Value::String(text) = value else {
                    return Err(Error::bad_value("$options has to be a string"));
                };
                if !options.is_empty() {
                    return Err(Error::server(51075, "options set in both $regex and $options"));
                }
                options = text;
            }
            _ => {}
        }
    }
    Regex::new(pattern, options)
}

/// `$geoWithin` (`$within`) of a `$geometry` polygon or multipolygon or of a `$centerSphere`, and
/// `$geoIntersects` of a `$geometry` polygon or multipolygon. Other forms (`$box`, `$polygon`,
/// `$center`, big polygons with a `crs`, other geometries), and those a server would refuse, are
/// refused by name: the engine does not reproduce what S2 answers or says of them.
fn parse_geo(key: &str, value: Value<'_>) -> Result<GeoTest> {
    let within = key != "$geoIntersects";
    let refuse = |what: &str| Err(Error::not_implemented(format!("{key} of {what}")));
    let Value::Document(operand) = value else { return refuse("a value that is not a document") };
    let mut entries = operand.iter();
    let (Some((name, shape)), None) = (entries.next(), entries.next()) else {
        return refuse("a document of other than one operator");
    };
    let region = match (name, shape) {
        ("$geometry", Value::Document(geometry)) => {
            if geometry.get("crs").is_some() {
                return refuse("a polygon with a crs (a big polygon)");
            }
            let parsed = match geo::stored("$geometry", shape) {
                Ok(parsed) => parsed,
                Err(message) => return refuse(&format!("a $geometry MongoDB refuses ({message})")),
            };
            match geo::Region::polygons(&parsed) {
                Ok(region) => region,
                Err(geo::Unanswered::Unsupported(what)) => return refuse(&what),
                // S2's refusals, with the rings as the query gives them.
                Err(geo::Unanswered::InvalidLoop { polygon, ring, reason }) => {
                    let shown = shown_ring(geometry, polygon, ring);
                    return Err(Error::bad_value(format!("Loop is not valid: {shown} {reason}")));
                }
                Err(geo::Unanswered::NotAHole { polygon, ring }) => {
                    return Err(Error::bad_value(format!(
                        "Secondary loops not contained by first exterior loop - secondary loops must be holes: {} \
                         first loop: {}",
                        shown_ring(geometry, polygon, ring),
                        shown_ring(geometry, polygon, 0)
                    )));
                }
            }
        }
        ("$centerSphere", Value::Array(array)) if within && array.len() == 2 => {
            let center = array.get(0).and_then(geo::query_position);
            let radius = array.get(1).filter(|radius| radius.is_number()).map(geo::as_f64);
            match (center, radius) {
                (Some(center), Some(radius)) if radius.is_finite() && radius >= 0.0 => geo::Region::cap(center, radius),
                _ => return refuse("a $centerSphere MongoDB refuses"),
            }
        }
        (name, _) => return refuse(name),
    };
    Ok(GeoTest { within, region })
}

/// A ring of a `$geometry`'s polygon as MongoDB shows it in its errors: as the query gives it.
fn shown_ring(geometry: Doc<'_>, polygon: usize, ring: usize) -> String {
    let mut coordinates = geometry.get("coordinates");
    if matches!(geometry.get("type"), Some(Value::String("MultiPolygon"))) {
        coordinates = coordinates.and_then(|value| element(value, polygon));
    }
    coordinates
        .and_then(|value| element(value, ring))
        .map(|value| display::value(value, Length::Short))
        .unwrap_or_default()
}

fn element(value: Value<'_>, index: usize) -> Option<Value<'_>> {
    match value {
        Value::Array(array) => array.get(index),
        _ => None,
    }
}

/// `parseMOD`.
fn parse_mod(value: Value<'_>) -> Result<Test> {
    let Value::Array(array) = value else {
        return Err(Error::bad_value("malformed mod, needs to be an array"));
    };
    let mut elements = array.iter();
    let Some(divisor) = elements.next() else {
        return Err(Error::bad_value("malformed mod, not enough elements"));
    };
    if !divisor.is_number() {
        return Err(Error::bad_value("malformed mod, divisor not a number"));
    }
    let Some(remainder) = elements.next() else {
        return Err(Error::bad_value("malformed mod, not enough elements"));
    };
    if !remainder.is_number() {
        return Err(Error::bad_value("malformed mod, remainder not a number"));
    }
    if elements.next().is_some() {
        return Err(Error::bad_value("malformed mod, too many elements"));
    }
    let divisor = coerce_to_long(divisor).map_err(|reason| {
        Error::bad_value(format!("malformed mod, divisor value is invalid :: caused by :: {reason}"))
    })?;
    let remainder = coerce_to_long(remainder).map_err(|reason| {
        Error::bad_value(format!("malformed mod, remainder value is invalid :: caused by :: {reason}"))
    })?;
    if divisor == 0 {
        return Err(Error::bad_value("divisor cannot be 0"));
    }
    Ok(Test::Mod(divisor, remainder))
}

/// `BSONElement::tryCoerce` to a `long long`: numbers truncated toward zero.
fn coerce_to_long(value: Value<'_>) -> std::result::Result<i64, String> {
    match value {
        Value::Int32(number) => Ok(i64::from(number)),
        Value::Int64(number) => Ok(number),
        Value::Double(number) => {
            if number.is_nan() || number.is_infinite() {
                return Err("Unable to coerce NaN/Inf to integral type".to_owned());
            }
            let truncated = number.trunc();
            if !(-9_223_372_036_854_775_808.0..9_223_372_036_854_775_808.0).contains(&truncated) {
                return Err("Out of bounds coercing to integral value".to_owned());
            }
            Ok(truncated as i64)
        }
        Value::Decimal128(number) => {
            let value = Dec::from(number);
            if matches!(value, Dec::NaN | Dec::Infinity { .. }) {
                return Err("Unable to coerce NaN/Inf to integral type".to_owned());
            }
            truncate_decimal(value).ok_or_else(|| "Out of bounds coercing to integral value".to_owned())
        }
        _ => Err("Unable to coerce value to integral type".to_owned()),
    }
}

/// `MatcherTypeSet::parse`.
fn parse_type_set(value: Value<'_>) -> Result<TypeSet> {
    let mut types = TypeSet::default();
    match value {
        Value::Array(array) => {
            for element in array.iter() {
                add_type(element, &mut types)?;
            }
        }
        other => add_type(other, &mut types)?,
    }
    Ok(types)
}

fn add_type(value: Value<'_>, types: &mut TypeSet) -> Result<()> {
    match value {
        Value::String(alias) => {
            if alias == "number" {
                types.numbers = true;
                return Ok(());
            }
            match type_from_name(alias) {
                Some(element_type) => types.types.push(element_type),
                None if alias == "missing" => {
                    return Err(Error::bad_value(
                        "'missing' is not a legal type name. To query for non-existence of a field, use {$exists:false}.",
                    ));
                }
                None => return Err(Error::bad_value(format!("Unknown type name alias: {alias}"))),
            }
            Ok(())
        }
        number if number.is_number() => {
            let display_number = display::printf_g(number_as_f64(number), 6);
            let code = integer_to_long("", number).ok().and_then(|code| i32::try_from(code).ok());
            match code {
                Some(0) => Err(Error::bad_value(format!(
                    "Invalid numerical type code: {display_number}. Instead use {{$exists:false}}."
                ))),
                Some(code) => match type_from_number(code) {
                    Some(element_type) => {
                        types.types.push(element_type);
                        Ok(())
                    }
                    None => Err(Error::bad_value(format!("Invalid numerical type code: {display_number}"))),
                },
                None => Err(Error::bad_value(format!("Invalid numerical type code: {display_number}"))),
            }
        }
        _ => Err(Error::type_mismatch("type must be represented as a number or a string")),
    }
}

/// A number as a double (`BSONElement::number()`).
pub(crate) fn number_as_f64(value: Value<'_>) -> f64 {
    match value {
        Value::Int32(number) => f64::from(number),
        Value::Int64(number) => number as f64,
        Value::Double(number) => number,
        Value::Decimal128(number) => Dec::from(number).to_f64(),
        _ => 0.0,
    }
}

/// `BSONElement::parseIntegerElementToLong`, with the element's name for messages.
pub(crate) fn integer_to_long(name: &str, value: Value<'_>) -> Result<i64> {
    let shown = || display::element(name, value, Length::Full);
    match value {
        Value::Int32(number) => Ok(i64::from(number)),
        Value::Int64(number) => Ok(number),
        Value::Double(number) => {
            if number.is_nan() {
                return Err(Error::failed_to_parse(format!("Expected an integer, but found NaN in: {}", shown())));
            }
            if number >= 9_223_372_036_854_775_808.0 || number < -9_223_372_036_854_775_808.0 {
                return Err(Error::failed_to_parse(format!("Cannot represent as a 64-bit integer: {}", shown())));
            }
            if number != (number as i64) as f64 {
                return Err(Error::failed_to_parse(format!("Expected an integer: {}", shown())));
            }
            Ok(number as i64)
        }
        Value::Decimal128(number) => Dec::from(number)
            .to_i64_exact()
            .ok_or_else(|| Error::failed_to_parse(format!("Cannot represent as a 64-bit integer: {}", shown()))),
        _ => Err(Error::failed_to_parse(format!("Expected a number in: {}", shown()))),
    }
}

/// `BSONElement::parseIntegerElementToNonNegativeInt`.
fn integer_to_non_negative_int(name: &str, value: Value<'_>) -> Result<i64> {
    let number = integer_to_long(name, value)?;
    if number < i64::from(i32::MIN) || number > i64::from(i32::MAX) {
        return Err(Error::failed_to_parse(format!(
            "Cannot represent {} in an int",
            display::element(name, value, Length::Full)
        )));
    }
    if number < 0 {
        return Err(Error::failed_to_parse(format!(
            "Expected a non-negative number in: {}",
            display::element(name, value, Length::Full)
        )));
    }
    Ok(number)
}

#[cfg(test)]
mod tests {
    use bson::doc;

    use super::*;

    fn matches(filter: Document, document: Document) -> bool {
        Filter::new(&filter).unwrap().matches(&document).unwrap()
    }

    #[test]
    fn equality_reads_array_elements() {
        assert!(matches(doc! {"a": 1}, doc! {"a": [3, 1]}));
        assert!(matches(doc! {"a": [3, 1]}, doc! {"a": [3, 1]}));
        assert!(matches(doc! {"a": {"$eq": 1.0}}, doc! {"a": 1_i64}));
        assert!(!matches(doc! {"a": 1}, doc! {"a": "1"}));
    }

    /// A pool of values that MongoDB compares across types: numbers of every type, signed zeros
    /// and NaNs, strings and symbols, documents, arrays, null, undefined, MinKey and MaxKey.
    fn pool() -> Vec<Bson> {
        let decimal = |text: &str| Bson::Decimal128(text.parse().unwrap());
        vec![
            Bson::Int32(5),
            Bson::Int64(5),
            Bson::Double(5.0),
            decimal("5.00"),
            Bson::Double(5.5),
            Bson::Int64(9_007_199_254_740_993),
            Bson::Double(9_007_199_254_740_992.0),
            Bson::Double(0.1),
            decimal("0.1"),
            Bson::Double(0.0),
            Bson::Double(-0.0),
            decimal("-0"),
            Bson::Int32(0),
            Bson::Double(f64::NAN),
            decimal("NaN"),
            Bson::Double(f64::INFINITY),
            Bson::String("a".into()),
            Bson::Symbol("a".into()),
            Bson::String("b".into()),
            Bson::Document(doc! {"x": 1}),
            Bson::Document(doc! {"x": 1.0}),
            Bson::Document(doc! {"y": 1}),
            Bson::Array(vec![Bson::Int32(5), Bson::String("a".into())]),
            Bson::Array(vec![]),
            Bson::Null,
            Bson::Undefined,
            Bson::MinKey,
            Bson::MaxKey,
            Bson::Boolean(false),
            Bson::ObjectId(bson::oid::ObjectId::from_bytes([1; 12])),
        ]
    }

    #[test]
    fn in_matches_through_its_sorted_values_as_equality_with_each_does() {
        let pool = pool();
        // Lists of the pool's values that can stand in `$in` (not undefined), of every length.
        let listed: Vec<Bson> = pool.iter().filter(|value| !matches!(value, Bson::Undefined)).cloned().collect();
        let lists: Vec<Vec<Bson>> = (0..listed.len())
            .map(|start| listed.iter().cycle().skip(start).step_by(3).take(start % 9 + 1).cloned().collect())
            .chain([listed.clone(), Vec::new()])
            .collect();
        let documents: Vec<Document> = pool
            .iter()
            .map(|value| doc! {"a": value.clone()})
            .chain([doc! {}, doc! {"a": [1, [5], {"x": 1}]}, doc! {"a": [Bson::Null]}])
            .collect();
        for version in [Version::V7_0, Version::V8_0] {
            let options = Options::new(version);
            for list in &lists {
                let filter = Filter::parse(&doc! {"a": {"$in": list.clone()}}, &options).unwrap();
                let Node::Leaf { test: Test::In(set), .. } = filter.root() else { panic!("a $in") };
                assert!(set.sorted.is_some(), "the simple collation sorts the values");
                for document in &documents {
                    let each = list.iter().any(|value| {
                        Filter::parse(&doc! {"a": {"$eq": value.clone()}}, &options).unwrap().matches(document).unwrap()
                    });
                    assert_eq!(filter.matches(document).unwrap(), each, "{list:?} on {document} ({version:?})");
                }
            }
        }
    }

    #[test]
    fn in_keeps_its_regular_expressions_beside_its_sorted_values() {
        let regex =
            Bson::RegularExpression(bson::Regex { pattern: bson::cstr!("^b").into(), options: bson::cstr!("").into() });
        let filter = doc! {"a": {"$in": [5, regex.clone(), null]}};
        assert!(matches(filter.clone(), doc! {"a": "bc"}));
        assert!(matches(filter.clone(), doc! {"a": 5.0}));
        assert!(matches(filter.clone(), doc! {"a": regex}));
        assert!(matches(filter.clone(), doc! {}));
        assert!(!matches(filter, doc! {"a": "cb"}));
    }

    fn lookups(filter: Document) -> Vec<(String, Vec<Bson>)> {
        let parsed = Filter::parse(&filter, &Options::new(Version::V8_0)).unwrap();
        parsed
            .lookups()
            .into_iter()
            .map(|(path, values)| (path.dotted(), values.into_iter().cloned().collect()))
            .collect()
    }

    #[test]
    fn equalities_and_ins_of_exact_values_are_lookups() {
        let id = bson::oid::ObjectId::new();
        let one = |path: &str, value: Bson| vec![(path.to_owned(), vec![value])];
        assert_eq!(lookups(doc! {"_id": id}), one("_id", Bson::ObjectId(id)));
        assert_eq!(lookups(doc! {"_id": {"$eq": id}}), one("_id", Bson::ObjectId(id)));
        assert_eq!(lookups(doc! {"_id": {"a": 1}}), one("_id", Bson::Document(doc! {"a": 1})));
        assert_eq!(lookups(doc! {"a.b": {"$in": [1, "x"]}}), vec![("a.b".to_owned(), vec![1.into(), "x".into()])]);
        assert_eq!(lookups(doc! {"a": {"$in": []}}), vec![("a".to_owned(), vec![])]);
        // Beside other conditions, which still apply to the documents found.
        assert_eq!(
            lookups(doc! {"_id": {"$eq": 1, "$ne": 2}, "version": 3, "b": {"$gt": 1}}),
            vec![("_id".to_owned(), vec![1.into()]), ("version".to_owned(), vec![3.into()])]
        );
        assert_eq!(
            lookups(doc! {"$and": [{"a": 1}, {"$and": [{"b": {"$in": [2]}}]}]}),
            vec![("a".to_owned(), vec![1.into()]), ("b".to_owned(), vec![2.into()])]
        );
    }

    #[test]
    fn what_matches_more_than_index_keys_equal_to_a_value_is_no_lookup() {
        let regex =
            Bson::RegularExpression(bson::Regex { pattern: bson::cstr!("a").into(), options: bson::cstr!("").into() });
        for filter in [
            doc! {},
            doc! {"a": null},
            doc! {"a": {"$in": [1, null]}},
            doc! {"a": regex.clone()},
            doc! {"a": {"$in": [1, regex]}},
            doc! {"a": [1, 2]},
            doc! {"a": {"$in": [1, [2]]}},
            doc! {"a": Bson::Symbol("x".into())},
            doc! {"a.0": 1},
            doc! {"a.0.b": {"$in": [1]}},
            doc! {"a": {"$gt": 1}},
            doc! {"a": {"$ne": 1}},
            doc! {"a": {"$nin": [1]}},
            doc! {"a": {"$not": {"$eq": 1}}},
            doc! {"a": {"$elemMatch": {"$eq": 1}}},
            doc! {"$or": [{"a": 1}, {"a": 2}]},
            doc! {"$nor": [{"a": 1}]},
        ] {
            assert_eq!(lookups(filter.clone()), vec![], "{filter}");
        }
    }

    #[test]
    fn every_expr_of_a_filter_reads_one_time() {
        let now = doc! {"$expr": {"$eq": ["$$NOW", "$t"]}};
        let filter = doc! {"$and": [now.clone(), {"$expr": {"$eq": [{"$add": ["$$NOW", 0]}, "$t"]}}]};
        let parsed = Filter::parse(&filter, &Options::default()).unwrap();
        assert!(parsed.matches(&doc! {"t": parsed.now}).unwrap());
        // The command's time, when the options have one.
        let then = bson::DateTime::from_millis(1_000);
        let at = Filter::parse(&now, &Options::default().at(then)).unwrap();
        assert!(at.matches(&doc! {"t": then}).unwrap());
    }

    #[test]
    fn null_matches_missing() {
        assert!(matches(doc! {"a": null}, doc! {}));
        assert!(matches(doc! {"a.b": null}, doc! {"a": [{"c": 1}]}));
        assert!(!matches(doc! {"a.b": null}, doc! {"a": [1, 2]}));
        assert!(matches(doc! {"a": {"$ne": null}}, doc! {"a": 1}));
    }

    #[test]
    fn conditions_on_one_path_read_it_separately() {
        assert!(matches(doc! {"a": {"$gt": 1, "$lt": 5}}, doc! {"a": [0, 10]}));
        assert!(!matches(doc! {"a": {"$elemMatch": {"$gt": 1, "$lt": 5}}}, doc! {"a": [0, 10]}));
    }

    #[test]
    fn refusals() {
        let error = Filter::new(&doc! {"$foo": 1}).unwrap_err();
        assert_eq!(error.code(), Some(2));
        assert!(error.message().starts_with("unknown top level operator: $foo."));
        assert_eq!(Filter::new(&doc! {"a": {"$in": 1}}).unwrap_err().message(), "$in needs an array");
        assert!(matches!(Filter::new(&doc! {"$text": {"$search": "x"}}), Err(Error::NotImplemented { .. })));
    }

    #[test]
    fn filters_that_nest_too_deep_are_refused() {
        // `{$and: [{$and: [... {x: 1}]}]}`, 10,000 deep: refused, not a stack overflow.
        let deep = depth::nest(&[("$and", 0x04), ("0", 0x03)].repeat(10_000));
        let error = Filter::parse(deep.as_ref(), &Options::default()).unwrap_err();
        assert_eq!(error.code(), Some(15));
        assert!(error.message().starts_with("BSONObj exceeds maximum nested object depth in element with field name"));
        let deep = depth::nest(&[("$and", 0x04), ("0", 0x03)].repeat(99));
        assert!(Filter::parse(deep.as_ref(), &Options::default()).is_ok());
    }

    #[test]
    fn the_deepest_filters_the_server_takes_run() {
        // On a test thread's 2 MiB stack, unoptimized: filters nested as deep as the server
        // takes them in a find, matched against documents nested as deep as it stores them.
        let options = Options::default();
        let stored = depth::nest(&[("a", 0x04), ("0", 0x03)].repeat(90));
        let owned = Document::try_from(stored.as_ref()).unwrap();
        let mut equal = [("a", 0x04), ("0", 0x03)].repeat(99);
        equal.push(("x", 0x03));
        let path = bson::RawDocumentBuf::try_from(&doc! {vec!["a"; 180].join("."): 1}).unwrap();
        let filters = [
            depth::nest(&[("$and", 0x04), ("0", 0x03)].repeat(99)),
            depth::nest(&[("$nor", 0x04), ("0", 0x03)].repeat(99)),
            depth::nest(&[("a", 0x03), ("$elemMatch", 0x03)].repeat(99)),
            depth::nest(&[("a", 0x03), ("$not", 0x03), ("$elemMatch", 0x03)].repeat(66)),
            depth::nest(&[("a", 0x03), ("$all", 0x04), ("0", 0x03), ("$elemMatch", 0x03)].repeat(49)),
            depth::nest(
                &[&[("a", 0x03)], &[("$elemMatch", 0x03), ("$not", 0x03)].repeat(98)[..], &[("$elemMatch", 0x03)]]
                    .concat(),
            ),
            depth::nest(&equal),
            path,
        ];
        for filter in &filters {
            let filter = Filter::parse(filter.as_ref(), &options).unwrap();
            filter.matches(stored.as_ref()).unwrap();
            filter.matches(&owned).unwrap();
        }
    }

    #[test]
    fn a_regex_that_runs_out_of_steps_refuses_the_answer() {
        // Under `$not` and `$nor`, a regex that gave up would otherwise make the document match.
        let text = format!("{}!", "a".repeat(40));
        let pattern = r"^((?=\w)\w+)+$";
        let regex = bson::Regex {
            pattern: bson::raw::CString::try_from(pattern).unwrap(),
            options: bson::raw::CString::try_from("").unwrap(),
        };
        for (filter, document) in [
            (doc! {"a": {"$regex": pattern}}, doc! {"a": text.as_str()}),
            (doc! {"a": {"$not": {"$regex": pattern}}}, doc! {"a": text.as_str()}),
            (doc! {"$nor": [{"a": {"$regex": pattern}}]}, doc! {"a": text.as_str()}),
            (doc! {"a": {"$nin": [regex]}}, doc! {"a": text.as_str()}),
            (doc! {"a": {"$elemMatch": {"$not": {"$regex": pattern}}}}, doc! {"a": [text.as_str()]}),
        ] {
            let error = Filter::new(&filter).unwrap().matches(&document).unwrap_err();
            assert!(matches!(error, Error::NotImplemented { .. }), "{filter}: {error:?}");
        }
        // A document the regex settles quickly still matches.
        assert!(matches(doc! {"a": {"$not": {"$regex": pattern}}}, doc! {"a": "!"}));
    }
}
