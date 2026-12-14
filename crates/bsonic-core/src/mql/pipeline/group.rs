//! The `$group` stage: documents grouped by the value of an `_id` expression, with accumulators
//! over each group.
//!
//! Groups are equal as MongoDB compares values (`1`, `1.0` and `NumberLong(1)` are one group,
//! whose `_id` is the first of them seen; null and a missing value are one group). The server
//! returns groups in the order of its hash table, which differs between releases and between its
//! two query engines; the engine returns them in the order their first documents arrived. An
//! `_id` of several fields (`{a: "$a", b: "$b"}`) leaves out the fields whose values are missing.

use std::collections::HashMap;
use std::hash::{Hash, Hasher};

use bson::{Bson, Document};

use super::Item;
use super::stage::Holding;
use crate::mql::accumulator::{Accumulator, Kind};
use crate::mql::budget::{self, Held, SERVER_MEMORY_LIMIT, VALUE_BYTES};
use crate::mql::collation::Collator;
use crate::mql::compare::compare;
use crate::mql::decimal::Dec;
use crate::mql::dependencies::{Changes, Dependencies, Modified};
use crate::mql::display::{self, Length};
use crate::mql::document::{Fields, Val};
use crate::mql::error::{Error, Result, codes};
use crate::mql::expression::{Context, Engine, Expression};
use crate::mql::field_path;
use crate::mql::size::{self, Size};
use crate::mql::value::{Doc, Value, canonical_rank};
use crate::mql::{Options, Version};

/// A parsed `$group` stage.
#[derive(Clone, Debug)]
pub(crate) struct Group {
    id: Id,
    statements: Vec<Statement>,
    collator: Collator,
    /// Whether MongoDB 8.0's slot-based engine compiles every expression the pipeline parsed up
    /// to the stage, its own included (`DocumentSourceGroupBase::sbeCompatibility`).
    pub slots: bool,
    version: Version,
}

/// What the engine holds of a group besides its key and what its accumulators keep: the group,
/// its place in the index of groups and its accumulators.
const GROUP_BYTES: usize = 4 * VALUE_BYTES;

/// The `_id` of the groups.
#[derive(Clone, Debug)]
enum Id {
    /// `_id: <expression>`.
    Single(Expression),
    /// `_id: {a: <expression>, ...}`, evaluated field by field.
    Fields(Vec<(String, Expression)>),
}

/// An output field and its accumulator (`AccumulationStatement`).
#[derive(Clone, Debug)]
struct Statement {
    name: String,
    kind: Kind,
    argument: Expression,
    /// `$sum`'s literal number (`{$sum: 1}`), which MongoDB 8.0 sums without double-double
    /// arithmetic.
    constant: Option<Bson>,
    version: Version,
}

/// The accumulators of MongoDB 7.0 and 8.0 (`REGISTER_ACCUMULATOR`); the engine implements those
/// [`Kind`] names.
const KNOWN_ACCUMULATORS: [&str; 25] = [
    "$_internalConstructStats",
    "$_internalJsReduce",
    "$accumulator",
    "$addToSet",
    "$avg",
    "$bottom",
    "$bottomN",
    "$count",
    "$first",
    "$firstN",
    "$last",
    "$lastN",
    "$max",
    "$maxN",
    "$median",
    "$mergeObjects",
    "$min",
    "$minN",
    "$percentile",
    "$push",
    "$stdDevPop",
    "$stdDevSamp",
    "$sum",
    "$top",
    "$topN",
];

impl Group {
    /// Parses a `$group` stage (`DocumentSourceGroupBase::initializeFromBson`).
    pub fn parse(spec: Value<'_>, options: &Options) -> Result<Group> {
        let Value::Document(spec) = spec else {
            return Err(Error::server(15947, "a group's fields must be specified in an object"));
        };
        let mut id = None;
        let mut statements = Vec::new();
        for (name, value) in spec.iter() {
            if name == "_id" {
                if id.is_some() {
                    return Err(Error::server(15948, "a group's _id may only be specified once"));
                }
                id = Some(parse_id(value, options)?);
            } else if name == "$doingMerge" {
                return Err(Error::not_implemented("$group's $doingMerge"));
            } else {
                statements.push(Statement::parse(name, value, options)?);
            }
        }
        let Some(id) = id else {
            return Err(Error::server(15955, "a group specification must include an _id"));
        };
        Ok(Group { id, statements, collator: options.collator.clone(), slots: false, version: options.version })
    }

    /// Optimizes the expressions: the `_id`'s, then the accumulators' arguments.
    pub fn optimize(&mut self) -> Result<()> {
        match &mut self.id {
            Id::Single(expression) => expression.optimize()?,
            Id::Fields(fields) => {
                for (_, expression) in fields {
                    expression.optimize()?;
                }
            }
        }
        for statement in &mut self.statements {
            statement.argument.optimize()?;
        }
        Ok(())
    }

    /// Whether MongoDB 8.0's slot-based engine compiles the stage's expressions: the `_id`'s and
    /// the accumulators' arguments, as they are (the server checks them again once optimized).
    pub fn is_sbe_compatible(&self) -> bool {
        let id = match &self.id {
            Id::Single(expression) => expression.is_sbe_compatible(),
            Id::Fields(fields) => fields.iter().all(|(_, expression)| expression.is_sbe_compatible()),
        };
        id && self.statements.iter().all(|statement| statement.argument.is_sbe_compatible())
    }

    /// What the stage changes: every path, but the fields the `_id` reads as they are
    /// (`{_id: "$a"}`) are renamed.
    pub fn changes(&self) -> Changes {
        let mut renames = Vec::new();
        match &self.id {
            Id::Single(expression) => {
                if let Some(path) = expression.as_renamed_path().filter(|path| !path.contains('.')) {
                    renames.push(("_id".to_owned(), path));
                }
            }
            Id::Fields(fields) => {
                for (name, expression) in fields {
                    if let Some(path) = expression.as_renamed_path().filter(|path| !path.contains('.')) {
                        renames.push((format!("_id.{name}"), path));
                    }
                }
            }
        }
        Changes { modified: Modified::AllExcept(Vec::new()), renames }
    }

    /// The number of fields of the `_id` (`getIdFields`): one for an expression.
    pub fn id_fields(&self) -> usize {
        match &self.id {
            Id::Single(_) => 1,
            Id::Fields(fields) => fields.len(),
        }
    }

    /// Records what the stage reads: what the `_id` and the accumulators' arguments read.
    pub fn add_dependencies(&self, dependencies: &mut Dependencies) {
        match &self.id {
            Id::Single(expression) => expression.add_dependencies(dependencies),
            Id::Fields(fields) => {
                for (_, expression) in fields {
                    expression.add_dependencies(dependencies);
                }
            }
        }
        for statement in &self.statements {
            statement.argument.add_dependencies(dependencies);
        }
    }

    /// Groups the documents (all of them: `$group` blocks), returning the groups in the order
    /// their first documents arrived.
    ///
    /// What the groups hold (their keys and what their accumulators keep) is held in the
    /// command's budget until the stage passes each on ([`crate::mql::budget`]). Without `allowDiskUse`, a
    /// server refuses to hold more than 100 MiB of groups (as it counts them: about what
    /// [`Size::approximate`] counts); MongoDB 7.0 checks before it reads each document, 8.0 after.
    pub fn run<'a>(&self, input: impl Iterator<Item = Result<Item<'a>>>, context: &Context) -> Result<Holding<'a>> {
        let mut groups: Vec<(Key, Vec<Accumulator>)> = Vec::new();
        let mut index: HashMap<u64, Vec<usize>> = HashMap::new();
        let mut held = Held::default();
        let mut used = 0usize;
        let limited = !context.allow_disk_use;
        for item in input {
            let item = item?;
            if limited && self.version == Version::V7_0 && used > SERVER_MEMORY_LIMIT {
                return Err(self.exceeded(context));
            }
            let document = item.doc();
            let key = self.key(document, context)?;
            let hash = key.hash(&self.collator);
            let slots = index.entry(hash).or_default();
            let found = slots.iter().copied().find(|slot| groups[*slot].0.equals(&key, &self.collator));
            let slot = match found {
                Some(slot) => slot,
                None => {
                    let size = key.size();
                    held.add(size.footprint().saturating_add(GROUP_BYTES), "the groups of $group")?;
                    used = used.saturating_add(size.approximate());
                    let accumulators = self
                        .statements
                        .iter()
                        .map(|statement| {
                            let constant = statement.constant.as_ref();
                            Accumulator::in_engine(statement.kind, constant, statement.version, context.engine)
                                .counted()
                        })
                        .collect();
                    groups.push((key, accumulators));
                    slots.push(groups.len() - 1);
                    groups.len() - 1
                }
            };
            let accumulators = &mut groups[slot].1;
            for (statement, accumulator) in self.statements.iter().zip(accumulators.iter_mut()) {
                if accumulator.needs_input() {
                    let value = statement.argument.evaluate_val(document, context)?;
                    let before = accumulator.kept();
                    accumulator.process(value, &self.collator)?;
                    let after = accumulator.kept();
                    if after.footprint() >= before.footprint() {
                        held.add(after.footprint() - before.footprint(), "the groups of $group")?;
                    } else {
                        held.release(before.footprint() - after.footprint());
                    }
                    used = (used + after.approximate()).saturating_sub(before.approximate());
                }
            }
            if limited && self.version >= Version::V8_0 && used > SERVER_MEMORY_LIMIT {
                return Err(self.exceeded(context));
            }
        }
        // What a group keeps adds up across the stages a document goes through, as what stages
        // keep for it does ([`budget::MAX_DOCUMENT_BYTES`]). Each group stays held until it goes
        // on to the next stage: what it holds is what was charged for it above.
        let mut output = Vec::with_capacity(groups.len());
        for (key, accumulators) in groups {
            let mut size = key.size();
            for accumulator in &accumulators {
                size.values += accumulator.kept().values;
                size.data += accumulator.kept().data;
            }
            if size.footprint() > budget::MAX_DOCUMENT_BYTES {
                return Err(budget::document_too_large(size.footprint()));
            }
            let bytes = size.footprint().saturating_add(GROUP_BYTES);
            output.push((Item::Fields(self.output(key, accumulators)), bytes));
        }
        Ok(Holding { items: output.into_iter(), held })
    }

    /// A server's refusal of groups that hold more than it holds in memory, without
    /// `allowDiskUse`.
    fn exceeded(&self, context: &Context) -> Error {
        let message = match (self.version, context.engine) {
            (Version::V8_0, Engine::Slots) => {
                "Exceeded memory limit for $group, but didn't allow external spilling; pass allowDiskUse:true to opt in"
            }
            _ => "Exceeded memory limit for $group, but didn't allow external sort. Pass allowDiskUse:true to opt in.",
        };
        Error::server(codes::NO_DISK_USE_ALLOWED, message)
    }

    /// The group's `_id` value (`computeId`): a missing value of a single expression is null; an
    /// `_id` of several fields keeps the missing ones.
    fn key(&self, document: Doc<'_>, context: &Context) -> Result<Key> {
        match &self.id {
            Id::Single(expression) => Ok(Key::One(or_null(expression.evaluate_val(document, context)?))),
            Id::Fields(fields) if fields.len() == 1 => {
                Ok(Key::One(or_null(fields[0].1.evaluate_val(document, context)?)))
            }
            Id::Fields(fields) => {
                let mut values = Vec::with_capacity(fields.len());
                for (_, expression) in fields {
                    values.push(expression.evaluate_val(document, context)?);
                }
                Ok(Key::Many(values))
            }
        }
    }

    /// The output document of a group (`makeDocument`): the `_id`, then the accumulators' results
    /// in the order of the specification, null for a missing one.
    fn output(&self, key: Key, accumulators: Vec<Accumulator>) -> Fields {
        let mut out = Fields::new();
        let id = match (key, &self.id) {
            (Key::One(value), Id::Single(_)) => value,
            (Key::One(value), Id::Fields(fields)) => {
                let mut id = Fields::new();
                id.add(&fields[0].0, Some(value));
                Val::Doc(id)
            }
            (Key::Many(values), Id::Fields(fields)) => {
                let mut id = Fields::new();
                for ((name, _), value) in fields.iter().zip(values) {
                    if value.is_some() {
                        id.add(name, value);
                    }
                }
                Val::Doc(id)
            }
            (Key::Many(_), Id::Single(_)) => Val::Bson(Bson::Null),
        };
        out.add("_id", Some(id));
        for (statement, accumulator) in self.statements.iter().zip(accumulators) {
            out.add(&statement.name, Some(accumulator.into_value().unwrap_or(Val::Bson(Bson::Null))));
        }
        out
    }
}

fn or_null(value: Option<Val>) -> Val {
    value.unwrap_or(Val::Bson(Bson::Null))
}

/// `parseIdExpression`: `{}` is a constant, an operator object an expression, any other object
/// one expression per field, and anything else an operand.
fn parse_id(value: Value<'_>, options: &Options) -> Result<Id> {
    let Value::Document(object) = value else {
        return Ok(Id::Single(Expression::parse(value, options)?));
    };
    let Some((first, _)) = object.first() else {
        return Ok(Id::Single(Expression::constant(Bson::Document(Document::new()))));
    };
    if first.starts_with('$') {
        return Ok(Id::Single(Expression::parse_operator(object, options)?));
    }
    for (_, field) in object.iter() {
        if field.is_number() || matches!(field, Value::Boolean(_)) {
            return Err(Error::server(17390, "$group does not support inclusion-style expressions"));
        }
    }
    // `ExpressionObject::parse`, whose fields the group keeps apart (`setIdExpression`).
    let mut fields: Vec<(String, Expression)> = Vec::new();
    for (name, field) in object.iter() {
        field_path::validate_name(name, options.version)?;
        if fields.iter().any(|(existing, _)| existing == name) {
            return Err(Error::server(
                16406,
                format!(
                    "duplicate field name specified in object literal: {}",
                    display::document(object, Length::Short)
                ),
            ));
        }
        fields.push((name.to_owned(), Expression::parse(field, options)?));
    }
    Ok(Id::Fields(fields))
}

impl Statement {
    /// `AccumulationStatement::parseAccumulationStatement`.
    fn parse(name: &str, value: Value<'_>, options: &Options) -> Result<Statement> {
        let spec = match value {
            Value::Document(spec) if spec.first().is_some_and(|(key, _)| key.starts_with('$')) => spec,
            _ => return Err(Error::server(40234, format!("The field '{name}' must be an accumulator object"))),
        };
        if name.contains('.') {
            return Err(Error::server(40235, format!("The field name '{name}' cannot contain '.'")));
        }
        if name.starts_with('$') {
            return Err(Error::server(40236, format!("The field name '{name}' cannot be an operator name")));
        }
        if spec.len() != 1 {
            let message = match options.version {
                Version::V7_0 => format!("The field '{name}' must specify one accumulator"),
                Version::V8_0 => format!(
                    "The field '{name}' must specify one accumulator: {}",
                    display::element(name, value, Length::Short)
                ),
            };
            return Err(Error::server(40238, message));
        }
        let Some((operator, argument)) = spec.first() else {
            return Err(Error::server(40234, format!("The field '{name}' must be an accumulator object")));
        };
        if matches!(argument, Value::Array(_)) {
            return Err(Error::server(40237, format!("The {operator} accumulator is a unary operator")));
        }
        if !KNOWN_ACCUMULATORS.contains(&operator) {
            return Err(Error::server(15952, format!("unknown group operator '{operator}'")));
        }
        let Some(kind) = Kind::from_name(operator) else {
            return Err(Error::not_implemented(format!("the {operator} accumulator")));
        };
        let argument = Expression::parse(argument, options)?;
        // MongoDB 8.0 decides on a constant sum as it parses, before it folds expressions.
        let constant = match argument.as_constant() {
            Some(constant @ (Bson::Int32(_) | Bson::Int64(_) | Bson::Double(_))) if kind == Kind::Sum => {
                Some(constant.clone())
            }
            _ => None,
        };
        Ok(Statement { name: name.to_owned(), kind, argument, constant, version: options.version })
    }
}

/// The value a group is found by.
#[derive(Debug)]
enum Key {
    /// The value of a single expression (null for a missing one).
    One(Val),
    /// The values of several fields, missing ones included.
    Many(Vec<Option<Val>>),
}

impl Key {
    /// What the key holds.
    fn size(&self) -> Size {
        let mut size = Size::default();
        let values: &[Option<Val>] = match self {
            Key::One(value) => return size::of_val(value),
            Key::Many(values) => values,
        };
        for value in values.iter().flatten() {
            let value = size::of_val(value);
            size.values += value.values;
            size.data += value.data;
        }
        size
    }

    fn equals(&self, other: &Key, collator: &Collator) -> bool {
        match (self, other) {
            (Key::One(a), Key::One(b)) => compare(a.as_value(), b.as_value(), collator).is_eq(),
            (Key::Many(a), Key::Many(b)) => {
                a.len() == b.len()
                    && a.iter().zip(b).all(|(a, b)| {
                        compare_missing(a.as_ref().map(Val::as_value), b.as_ref().map(Val::as_value), collator)
                    })
            }
            _ => false,
        }
    }

    fn hash(&self, collator: &Collator) -> u64 {
        let mut state = std::collections::hash_map::DefaultHasher::new();
        match self {
            Key::One(value) => hash_value(value.as_value(), collator, &mut state),
            Key::Many(values) => {
                for value in values {
                    match value {
                        // A missing value is equal to undefined, as the elements of the key compare.
                        None => hash_value(Value::Undefined, collator, &mut state),
                        Some(value) => hash_value(value.as_value(), collator, &mut state),
                    }
                }
            }
        }
        state.finish()
    }
}

/// Whether two values of a key of several fields are equal (`Value::compare`, where a missing
/// value is of the rank of undefined).
fn compare_missing(a: Option<Value<'_>>, b: Option<Value<'_>>, collator: &Collator) -> bool {
    let a = a.unwrap_or(Value::Undefined);
    let b = b.unwrap_or(Value::Undefined);
    compare(a, b, collator).is_eq()
}

/// Hashes a value so that values MongoDB compares equal hash alike: numbers of every type by
/// their nearest double, strings by their bytes under the simple collation.
fn hash_value(value: Value<'_>, collator: &Collator, state: &mut impl Hasher) {
    canonical_rank(value.element_type()).hash(state);
    match value {
        Value::Int32(number) => hash_number(f64::from(number), state),
        Value::Int64(number) => hash_number(number as f64, state),
        Value::Double(number) => hash_number(number, state),
        Value::Decimal128(number) => hash_number(Dec::from(number).to_f64(), state),
        Value::String(text) | Value::Symbol(text) => {
            if collator.is_simple() {
                text.hash(state);
            }
        }
        Value::Document(document) => {
            for (name, value) in document.iter() {
                name.hash(state);
                hash_value(value, collator, state);
            }
        }
        Value::Array(items) => {
            for item in items.iter() {
                hash_value(item, collator, state);
            }
        }
        Value::ObjectId(id) => id.bytes().hash(state),
        Value::Boolean(flag) => flag.hash(state),
        Value::DateTime(millis) => millis.hash(state),
        Value::Timestamp(timestamp) => (timestamp.time, timestamp.increment).hash(state),
        _ => {}
    }
}

fn hash_number(number: f64, state: &mut impl Hasher) {
    let bits = if number.is_nan() {
        f64::NAN.to_bits()
    } else if number == 0.0 {
        0
    } else {
        number.to_bits()
    };
    bits.hash(state);
}

/// Whether a `$match` tests `_id` for existence (`hasExistencePredicateOnPath`): the optimizer
/// does not move such a filter ahead of a `$group` with one `_id` field.
pub(super) fn tests_id_existence(filter: &Document) -> bool {
    filter.iter().any(|(name, value)| match (name.as_str(), value) {
        ("$and" | "$or" | "$nor", Bson::Array(items)) => {
            items.iter().any(|item| matches!(item, Bson::Document(document) if tests_id_existence(document)))
        }
        ("_id", Bson::Document(operators)) => operators_test_existence(operators),
        _ => false,
    })
}

fn operators_test_existence(operators: &Document) -> bool {
    operators.iter().any(|(name, value)| match (name.as_str(), value) {
        ("$exists", _) => true,
        ("$not", Bson::Document(inner)) => operators_test_existence(inner),
        ("$elemMatch", Bson::Document(inner)) => tests_id_existence(inner),
        _ => false,
    })
}

#[cfg(test)]
mod tests {
    use bson::doc;

    use super::*;

    fn same_group(a: Bson, b: Bson) -> bool {
        let collator = Collator::simple();
        let (a, b) = (Key::One(Val::Bson(a)), Key::One(Val::Bson(b)));
        let equal = a.equals(&b, &collator);
        if equal {
            assert_eq!(a.hash(&collator), b.hash(&collator), "equal keys hash alike");
        }
        equal
    }

    #[test]
    fn numbers_of_every_type_are_one_group() {
        assert!(same_group(Bson::Int32(1), Bson::Double(1.0)));
        assert!(same_group(Bson::Int64(1), Bson::Decimal128("1.00".parse().expect("a decimal"))));
        assert!(same_group(Bson::Double(-0.0), Bson::Int32(0)));
        assert!(same_group(Bson::Double(f64::NAN), Bson::Decimal128("NaN".parse().expect("a decimal"))));
        assert!(same_group(
            Bson::Int64(9_007_199_254_740_993),
            Bson::Decimal128("9007199254740993".parse().expect("a decimal"))
        ));
        assert!(!same_group(Bson::Int64(9_007_199_254_740_993), Bson::Double(9_007_199_254_740_992.0)));
        assert!(same_group(Bson::Document(doc! {"a": 1}), Bson::Document(doc! {"a": 1.0})));
        assert!(!same_group(Bson::Document(doc! {"a": 1, "b": 1}), Bson::Document(doc! {"b": 1, "a": 1})));
    }

    #[test]
    fn finds_existence_tests_of_id() {
        assert!(tests_id_existence(&doc! {"_id": {"$exists": true}}));
        assert!(tests_id_existence(&doc! {"$or": [{"a": 1}, {"_id": {"$not": {"$exists": false}}}]}));
        assert!(!tests_id_existence(&doc! {"_id": 1, "a": {"$exists": true}}));
    }

    #[test]
    fn groups_stay_held_until_they_are_passed_on() {
        let spec = doc! {"_id": "$k", "v": {"$push": "$s"}};
        let group = Group::parse(Value::Document(Doc::Owned(&spec)), &Options::default()).expect("a group");
        budget::command(|| {
            let input = (0..4).map(|n| Ok(Item::Bson(doc! {"k": n % 2, "s": "x".repeat(1000)})));
            let mut groups = group.run(input, &Context::default()).expect("groups");
            let held = budget::held_now().expect("a command");
            assert!(held > 4000, "the groups hold their values: {held}");
            assert!(groups.next().is_some());
            let after_one = budget::held_now().expect("a command");
            assert!(after_one < held && after_one > 2000, "the first group is given back: {after_one}");
            assert_eq!(groups.count(), 1);
            assert_eq!(budget::held_now(), Some(0));
        });
    }

    #[test]
    fn documents_compare_by_field_order() {
        let a = doc! {"a": 1, "b": 2};
        let b = doc! {"b": 2, "a": 1};
        assert!(crate::mql::compare::compare_documents(Doc::Owned(&a), Doc::Owned(&b), &Collator::simple()).is_ne());
    }
}
