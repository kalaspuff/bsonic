//! The update operators that change one field (the server's leaf `ModifierNode`s): how each
//! parses its argument, changes an existing value, and makes the value of a field it creates.

use std::cmp::Ordering;

use bson::{Bson, Document, doc};

use super::Clock;
use super::number::Num;
use super::storage::element_string;
use crate::mql::collation::Collator;
use crate::mql::compare::{compare, identical};
use crate::mql::display::{self, Length};
use crate::mql::error::{Error, Result, codes};
use crate::mql::filter::{Filter, integer_to_long, is_path_accepting_keyword};
use crate::mql::sort;
use crate::mql::value::{Value, type_name};
use crate::mql::{Options, Version};

/// An update operator applied to one path.
#[derive(Clone, Debug)]
pub(crate) enum Modifier {
    Set(Bson),
    SetOnInsert(Bson),
    Unset,
    Inc(Num),
    Mul(Num),
    Min(Bson),
    Max(Bson),
    CurrentDate {
        date: bool,
    },
    Push(Box<Push>),
    AddToSet(Vec<Bson>),
    Pull(Box<PullMatcher>),
    PullAll(Vec<Bson>),
    Pop {
        front: bool,
    },
    /// `$rename`, at its destination (`to`): moves the value at `from` here.
    Rename {
        from: Vec<String>,
        to: String,
    },
    /// The source of a `$rename`: it does nothing, but other operators may not touch its path.
    Placeholder,
}

/// The arguments of `$push`.
#[derive(Clone, Debug)]
pub(crate) struct Push {
    values: Vec<Bson>,
    slice: Option<i64>,
    sort: Option<PushSort>,
    position: Option<i64>,
}

/// The `$sort` of `$push`.
#[derive(Clone, Debug)]
enum PushSort {
    /// `$sort: 1` or `-1`: by the elements themselves.
    Whole { descending: bool },
    /// `$sort: {field: 1, ...}`: by fields of the elements.
    Pattern(Vec<(String, bool)>),
}

/// What `$pull` removes.
#[derive(Clone, Debug)]
pub(crate) enum PullMatcher {
    /// Documents that match a filter.
    Object(Filter),
    /// Elements that match conditions (`{$gt: 1}`, a regex), each read as `{"": element}`.
    Wrapped(Filter),
    /// Elements equal to a value.
    Equal(Bson),
}

/// A failure whose message may name the document's `_id`, which the caller fills in.
pub(crate) enum Fault {
    Error(Error),
    /// The message takes `_id: 1`, or `no id`.
    WithId(Box<dyn FnOnce(&str) -> Error>),
}

impl From<Error> for Fault {
    fn from(error: Error) -> Self {
        Fault::Error(error)
    }
}

impl Fault {
    fn with_id(make: impl FnOnce(&str) -> Error + 'static) -> Self {
        Fault::WithId(Box::new(make))
    }

    /// The error, naming the `_id` of `document`.
    pub(crate) fn resolve(self, document: &Bson) -> Error {
        match self {
            Fault::Error(error) => error,
            Fault::WithId(make) => {
                let id = match document {
                    Bson::Document(document) => document.get("_id").map(|id| element_string("_id", id)),
                    _ => None,
                };
                make(id.as_deref().unwrap_or("no id"))
            }
        }
    }
}

/// The element a modifier changes, for messages.
pub(crate) struct Target<'a> {
    /// The path taken to it, as the update wrote it (`a.01`).
    pub(crate) path: &'a str,
    /// Its own name (`1` in an array).
    pub(crate) name: &'a str,
}

/// What a modifier needs while it applies.
pub(crate) struct Env<'a> {
    pub(crate) collator: &'a Collator,
    pub(crate) clock: &'a mut dyn Clock,
    /// The release, whose oplog records some changes differently.
    pub(crate) version: Version,
}

/// How a modifier changed an existing value (`ModifyResult`), which decides how the oplog
/// records the change.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Modified {
    /// Nothing changed.
    Nothing,
    /// The value changed: the oplog records its new value.
    Value,
    /// Elements were appended to the array: the oplog records each of them at its index.
    Appended(usize),
}

/// The update operators, as the server's `modifiertable` names them.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Op {
    AddToSet,
    Bit,
    CurrentDate,
    Inc,
    Max,
    Min,
    Mul,
    Pop,
    Pull,
    PullAll,
    Push,
    Rename,
    Set,
    SetOnInsert,
    Unset,
}

impl Op {
    pub(crate) fn from_name(name: &str) -> Option<Op> {
        Some(match name {
            "$addToSet" => Op::AddToSet,
            "$bit" => Op::Bit,
            "$currentDate" => Op::CurrentDate,
            "$inc" => Op::Inc,
            "$max" => Op::Max,
            "$min" => Op::Min,
            "$mul" => Op::Mul,
            "$pop" => Op::Pop,
            "$pull" => Op::Pull,
            "$pullAll" => Op::PullAll,
            "$push" => Op::Push,
            "$rename" => Op::Rename,
            "$set" => Op::Set,
            "$setOnInsert" => Op::SetOnInsert,
            "$unset" => Op::Unset,
            _ => return None,
        })
    }
}

impl Modifier {
    /// `init`: parses the argument of an operator for one field.
    pub(crate) fn parse(op: Op, field: &str, value: Value<'_>, options: &Options) -> Result<Modifier> {
        let shown = || display::element(field, value, Length::Short);
        Ok(match op {
            Op::Set => Modifier::Set(value.to_bson()),
            Op::SetOnInsert => Modifier::SetOnInsert(value.to_bson()),
            Op::Unset => Modifier::Unset,
            Op::Min => Modifier::Min(value.to_bson()),
            Op::Max => Modifier::Max(value.to_bson()),
            Op::Inc | Op::Mul => {
                let Some(number) = Num::from_value(value) else {
                    let verb = if op == Op::Inc { "increment" } else { "multiply" };
                    return Err(Error::type_mismatch(format!(
                        "Cannot {verb} with non-numeric argument: {{{}}}",
                        shown()
                    )));
                };
                if op == Op::Inc { Modifier::Inc(number) } else { Modifier::Mul(number) }
            }
            Op::CurrentDate => Modifier::CurrentDate { date: parse_current_date(value)? },
            Op::Push => Modifier::Push(Box::new(Push::parse(value)?)),
            Op::AddToSet => Modifier::AddToSet(parse_add_to_set(value, &options.collator)?),
            Op::Pull => Modifier::Pull(Box::new(PullMatcher::parse(value, options)?)),
            Op::PullAll => {
                let Value::Array(array) = value else {
                    return Err(Error::bad_value(format!(
                        "$pullAll requires an array argument but was given a {}",
                        type_name(value.element_type())
                    )));
                };
                Modifier::PullAll(array.iter().map(|element| element.to_bson()).collect())
            }
            Op::Pop => {
                let number = integer_to_long(field, value)?;
                if number != 1 && number != -1 {
                    return Err(Error::failed_to_parse(format!("$pop expects 1 or -1, found: {number}")));
                }
                Modifier::Pop { front: number == -1 }
            }
            Op::Bit => return Err(Error::not_implemented("the $bit update operator")),
            Op::Rename => unreachable!("$rename is parsed with its paths"),
        })
    }

    /// `$setOnInsert` changes documents only when an upsert inserts them.
    pub(crate) fn insert_only(&self) -> bool {
        matches!(self, Modifier::SetOnInsert(_))
    }

    /// `allowCreation`: whether the operator creates a missing field.
    pub(crate) fn allows_creation(&self) -> bool {
        matches!(
            self,
            Modifier::Set(_)
                | Modifier::SetOnInsert(_)
                | Modifier::Inc(_)
                | Modifier::Mul(_)
                | Modifier::Min(_)
                | Modifier::Max(_)
                | Modifier::CurrentDate { .. }
                | Modifier::Push(_)
                | Modifier::AddToSet(_)
                | Modifier::Rename { .. }
        )
    }

    /// `allowNonViablePath`: `$unset` of a path through a value that cannot hold fields does
    /// nothing; `$pull` and `$pop` there are errors.
    pub(crate) fn allows_non_viable_path(&self) -> bool {
        matches!(self, Modifier::Unset)
    }

    /// Whether a changed value is checked for storage (`$unset`, `$pull` and `$pop` only remove).
    pub(crate) fn validates(&self) -> bool {
        !matches!(self, Modifier::Unset | Modifier::Pull(_) | Modifier::PullAll(_) | Modifier::Pop { .. })
    }

    /// `operatorName`.
    fn name(&self) -> &'static str {
        match self {
            Modifier::Set(_) | Modifier::Rename { .. } => "$set",
            Modifier::SetOnInsert(_) => "$setOnInsert",
            Modifier::Unset => "$unset",
            Modifier::Inc(_) => "$inc",
            Modifier::Mul(_) => "$mul",
            Modifier::Min(_) => "$min",
            Modifier::Max(_) => "$max",
            Modifier::CurrentDate { .. } => "$currentDate",
            Modifier::Push(_) => "$push",
            Modifier::AddToSet(_) => "$addToSet",
            Modifier::Pull(_) => "$pull",
            Modifier::PullAll(_) => "$pullAll",
            Modifier::Pop { .. } => "$pop",
            Modifier::Placeholder => "",
        }
    }

    /// `updateExistingElement`: changes an existing value, and says how.
    /// `$unset`, `$rename` and the placeholder are applied by the tree.
    pub(crate) fn update_existing(
        &self,
        element: &mut Bson,
        target: &Target<'_>,
        env: &mut Env<'_>,
    ) -> Result<Modified, Fault> {
        let changed = |changed: bool| if changed { Modified::Value } else { Modified::Nothing };
        match self {
            Modifier::Set(value) | Modifier::SetOnInsert(value) => {
                if identical(Value::from(&*element), Value::from(value)) {
                    return Ok(Modified::Nothing);
                }
                *element = value.clone();
                Ok(Modified::Value)
            }
            Modifier::Inc(operand) | Modifier::Mul(operand) => {
                let Some(original) = Num::from_value(Value::from(&*element)) else {
                    let operator = self.name();
                    let name = target.name.to_owned();
                    let type_name = type_name(Value::from(&*element).element_type());
                    return Err(Fault::with_id(move |id| {
                        Error::type_mismatch(format!(
                            "Cannot apply {operator} to a value of non-numeric type. {{{id}}} has the field '{name}' of \
                             non-numeric type {type_name}"
                        ))
                    }));
                };
                let result =
                    if matches!(self, Modifier::Inc(_)) { operand.add(original) } else { operand.mul(original) };
                match result {
                    Some(result) if result.identical(original) => Ok(Modified::Nothing),
                    Some(result) => {
                        *element = result.to_bson();
                        Ok(Modified::Value)
                    }
                    None => {
                        let operator = self.name();
                        Err(Fault::with_id(move |id| {
                            Error::bad_value(format!(
                                "Failed to apply {operator} operations to current value ({}) for document {{{id}}}",
                                original.debug_string()
                            ))
                        }))
                    }
                }
            }
            Modifier::Min(value) | Modifier::Max(value) => {
                let order = compare(Value::from(&*element), Value::from(value), env.collator);
                let keep = match self {
                    Modifier::Max(_) => order != Ordering::Less,
                    _ => order != Ordering::Greater,
                };
                if keep {
                    return Ok(Modified::Nothing);
                }
                *element = value.clone();
                Ok(Modified::Value)
            }
            Modifier::CurrentDate { date } => {
                *element = current_date(*date, env);
                Ok(Modified::Value)
            }
            Modifier::Push(push) => {
                let Bson::Array(array) = element else {
                    let path = target.path.to_owned();
                    let type_name = type_name(Value::from(&*element).element_type());
                    return Err(Fault::with_id(move |id| {
                        Error::bad_value(format!(
                            "The field '{path}' must be an array but is of type {type_name} in document {{{id}}}"
                        ))
                    }));
                };
                Ok(push.perform(array, env.collator))
            }
            Modifier::AddToSet(values) => {
                let Bson::Array(array) = element else {
                    return Err(Error::bad_value(format!(
                        "Cannot apply $addToSet to non-array field. Field named '{}' has non-array type {}",
                        target.name,
                        type_name(Value::from(&*element).element_type())
                    ))
                    .into());
                };
                let added: Vec<Bson> = values
                    .iter()
                    .filter(|value| {
                        !array
                            .iter()
                            .any(|existing| compare(Value::from(existing), Value::from(*value), env.collator).is_eq())
                    })
                    .cloned()
                    .collect();
                if added.is_empty() {
                    return Ok(Modified::Nothing);
                }
                let count = added.len();
                array.extend(added);
                // 7.0 records the whole array, 8.0 the elements appended.
                Ok(match env.version {
                    Version::V7_0 => Modified::Value,
                    Version::V8_0 => Modified::Appended(count),
                })
            }
            Modifier::Pull(_) | Modifier::PullAll(_) => {
                let Bson::Array(array) = element else {
                    return Err(Error::bad_value("Cannot apply $pull to a non-array value").into());
                };
                let before = array.len();
                let items = std::mem::take(array);
                for item in items {
                    let (item, remove) = self.culls(item, env.collator)?;
                    if !remove {
                        array.push(item);
                    }
                }
                Ok(changed(array.len() != before))
            }
            Modifier::Pop { front } => {
                let Bson::Array(array) = element else {
                    return Err(Error::type_mismatch(format!(
                        "Path '{}' contains an element of non-array type '{}'",
                        target.path,
                        type_name(Value::from(&*element).element_type())
                    ))
                    .into());
                };
                if array.is_empty() {
                    return Ok(Modified::Nothing);
                }
                if *front {
                    array.remove(0);
                } else {
                    array.pop();
                }
                Ok(Modified::Value)
            }
            Modifier::Unset | Modifier::Rename { .. } | Modifier::Placeholder => {
                unreachable!("applied by the update tree")
            }
        }
    }

    /// `setValueForNewElement`: the value of a field the operator creates.
    pub(crate) fn new_value(&self, env: &mut Env<'_>) -> Bson {
        match self {
            Modifier::Set(value) | Modifier::SetOnInsert(value) | Modifier::Min(value) | Modifier::Max(value) => {
                value.clone()
            }
            Modifier::Inc(operand) => operand.to_bson(),
            Modifier::Mul(operand) => operand.mul(Num::Int(0)).unwrap_or(*operand).to_bson(),
            Modifier::CurrentDate { date } => current_date(*date, env),
            Modifier::Push(push) => {
                let mut array = Vec::new();
                push.perform(&mut array, env.collator);
                Bson::Array(array)
            }
            Modifier::AddToSet(values) => Bson::Array(values.clone()),
            _ => Bson::Null,
        }
    }

    /// Whether the modifier inserts elements into the array it changes (`$push` with values).
    pub(crate) fn inserts(&self) -> bool {
        matches!(self, Modifier::Push(push) if !push.values.is_empty())
    }

    /// Whether the value of a new field is built element by element (`$push` and `$addToSet`
    /// with values): the server's storage check then sees no value of an array `_id` to refuse
    /// with 53, and the upsert refuses it with 54 after.
    pub(crate) fn builds_array(&self) -> bool {
        match self {
            Modifier::Push(push) => !push.values.is_empty(),
            Modifier::AddToSet(values) => !values.is_empty(),
            _ => false,
        }
    }

    /// Whether `$pull` or `$pullAll` removes an element (handed back with the answer).
    fn culls(&self, item: Bson, collator: &Collator) -> Result<(Bson, bool)> {
        Ok(match self {
            Modifier::Pull(matcher) => match &**matcher {
                PullMatcher::Object(filter) => {
                    let remove = match &item {
                        Bson::Document(document) => filter.matches(document)?,
                        _ => false,
                    };
                    (item, remove)
                }
                PullMatcher::Wrapped(filter) => {
                    let mut wrapper = Document::new();
                    wrapper.insert("", item);
                    let remove = filter.matches(&wrapper)?;
                    (wrapper.remove("").unwrap_or(Bson::Null), remove)
                }
                PullMatcher::Equal(value) => {
                    let remove = compare(Value::from(&item), Value::from(value), collator).is_eq();
                    (item, remove)
                }
            },
            Modifier::PullAll(values) => {
                let remove =
                    values.iter().any(|value| compare(Value::from(&item), Value::from(value), collator).is_eq());
                (item, remove)
            }
            _ => (item, false),
        })
    }
}

fn current_date(date: bool, env: &mut Env<'_>) -> Bson {
    if date { Bson::DateTime(env.clock.now()) } else { Bson::Timestamp(env.clock.tick()) }
}

fn parse_current_date(value: Value<'_>) -> Result<bool> {
    match value {
        Value::Boolean(_) => Ok(true),
        Value::Document(options) => {
            let mut date = None;
            for (key, option) in options.iter() {
                if key != "$type" {
                    return Err(Error::bad_value(format!("Unrecognized $currentDate option: {key}")));
                }
                match option {
                    Value::String("date") => date = Some(true),
                    Value::String("timestamp") => date = Some(false),
                    _ => {}
                }
            }
            date.ok_or_else(|| {
                Error::bad_value(
                    "The '$type' string field is required to be 'date' or 'timestamp': {$currentDate: {field : {$type: \
                     'date'}}}",
                )
            })
        }
        other => Err(Error::bad_value(format!(
            "{} is not valid type for $currentDate. Please use a boolean ('true') or a $type expression ({{$type: \
             'timestamp/date'}}).",
            type_name(other.element_type())
        ))),
    }
}

fn parse_add_to_set(value: Value<'_>, collator: &Collator) -> Result<Vec<Bson>> {
    let mut elements = Vec::new();
    match value {
        Value::Document(document) if document.first().is_some_and(|(key, _)| key == "$each") => {
            let Some((_, each)) = document.first() else { unreachable!("checked above") };
            let Value::Array(array) = each else {
                return Err(Error::type_mismatch(format!(
                    "The argument to $each in $addToSet must be an array but it was of type {}",
                    type_name(each.element_type())
                )));
            };
            if document.len() > 1 {
                return Err(Error::bad_value(format!(
                    "Found unexpected fields after $each in $addToSet: {}",
                    display::document(document, Length::Short)
                )));
            }
            for element in array.iter() {
                elements.push(element.to_bson());
            }
        }
        other => elements.push(other.to_bson()),
    }
    // Duplicates in the argument are added once.
    let mut unique: Vec<Bson> = Vec::with_capacity(elements.len());
    for element in elements {
        if !unique.iter().any(|kept| compare(Value::from(kept), Value::from(&element), collator).is_eq()) {
            unique.push(element);
        }
    }
    Ok(unique)
}

/// `safeApproximateAbs`: the absolute value, with `i64::MIN` taken as `i64::MAX`.
fn approximate_abs(value: i64) -> i64 {
    if value == i64::MIN { i64::MAX } else { value.abs() }
}

impl Push {
    fn parse(value: Value<'_>) -> Result<Push> {
        let Value::Document(document) = value else {
            return Ok(Push { values: vec![value.to_bson()], slice: None, sort: None, position: None });
        };
        if document.get("$each").is_none() {
            return Ok(Push { values: vec![value.to_bson()], slice: None, sort: None, position: None });
        }
        let mut each = None;
        let mut slice = None;
        let mut sort = None;
        let mut position = None;
        for (key, clause) in document.iter() {
            let slot = match key {
                "$each" => &mut each,
                "$slice" => &mut slice,
                "$sort" => &mut sort,
                "$position" => &mut position,
                _ => return Err(Error::bad_value(format!("Unrecognized clause in $push: {key}"))),
            };
            if slot.is_some() {
                return Err(Error::bad_value(format!("Only one {key} is supported.")));
            }
            *slot = Some(clause);
        }
        let Some(Value::Array(each)) = each else {
            let type_name = each.map_or("missing", |each| type_name(each.element_type()));
            return Err(Error::bad_value(format!(
                "The argument to $each in $push must be an array but it was of type: {type_name}"
            )));
        };
        let integer = |name: &str, clause: Value<'_>, message: &str| {
            integer_to_long(name, clause)
                .map_err(|_| Error::bad_value(format!("{message}{}", type_name(clause.element_type()))))
        };
        let slice = slice
            .map(|clause| {
                integer("$slice", clause, "The value for $slice must be an integer value but was given type: ")
            })
            .transpose()?;
        let sort = sort.map(parse_push_sort).transpose()?;
        let position = position
            .map(|clause| {
                integer("$position", clause, "The value for $position must be an integer value, not of type: ")
            })
            .transpose()?;
        Ok(Push { values: each.iter().map(|value| value.to_bson()).collect(), slice, sort, position })
    }

    /// `performPush`: inserts, sorts and slices; how the array changed.
    fn perform(&self, array: &mut Vec<Bson>, collator: &Collator) -> Modified {
        let mut changed = Modified::Nothing;
        if !self.values.is_empty() {
            let size = array.len() as i64;
            // `insertElementsWithPosition`: values pushed at the end of a non-empty array are
            // appended.
            changed = match self.position {
                _ if size == 0 => Modified::Value,
                None => Modified::Appended(self.values.len()),
                Some(position) if position > size => Modified::Appended(self.values.len()),
                Some(_) => Modified::Value,
            };
            let at = match self.position {
                _ if size == 0 => 0,
                None => size,
                Some(position) if position > size => size,
                Some(position) if position > 0 => position,
                Some(position) if position < 0 && approximate_abs(position) < size => size - approximate_abs(position),
                Some(_) => 0,
            };
            let at = at as usize;
            array.splice(at..at, self.values.iter().cloned());
        }
        if let Some(order) = &self.sort {
            changed = Modified::Value;
            sort_elements(array, order, collator);
        }
        if let Some(slice) = self.slice {
            let keep = approximate_abs(slice);
            if array.len() as i64 > keep {
                changed = Modified::Value;
                let keep = keep as usize;
                if slice >= 0 {
                    array.truncate(keep);
                } else {
                    array.drain(..array.len() - keep);
                }
            }
        }
        changed
    }
}

fn parse_push_sort(clause: Value<'_>) -> Result<PushSort> {
    match clause {
        Value::Document(pattern) => {
            if pattern.is_empty() {
                return Err(Error::bad_value("The sort pattern is empty when it should be a set of fields."));
            }
            let mut fields = Vec::new();
            for (key, direction) in pattern.iter() {
                let number = if direction.is_number() { crate::mql::filter::number_as_f64(direction) } else { 0.0 };
                if number != 1.0 && number != -1.0 {
                    return Err(Error::bad_value("The sort element value must be either 1 or -1"));
                }
                if key.is_empty() {
                    return Err(Error::bad_value("The sort field cannot be empty"));
                }
                if key.split('.').any(str::is_empty) {
                    return Err(Error::bad_value(format!(
                        "The sort field is a dotted field but has an empty part: {key}"
                    )));
                }
                fields.push((key.to_owned(), number < 0.0));
            }
            Ok(PushSort::Pattern(fields))
        }
        other if other.is_number() => {
            let number = crate::mql::filter::number_as_f64(other);
            if number == 1.0 || number == -1.0 {
                Ok(PushSort::Whole { descending: number < 0.0 })
            } else {
                Err(Error::bad_value("The $sort element value must be either 1 or -1"))
            }
        }
        _ => Err(Error::bad_value(
            "The $sort is invalid: use 1/-1 to sort the whole element, or {field:1/-1} to sort embedded fields",
        )),
    }
}

/// Sorts the elements of an array for `$push`, as the server's `PatternElementCmp` orders them.
fn sort_elements(array: &mut Vec<Bson>, order: &PushSort, collator: &Collator) {
    match order {
        PushSort::Whole { descending } => sort::sort_by(array, |a, b| {
            let order = compare(Value::from(a), Value::from(b), collator);
            if *descending { order.is_gt() } else { order.is_lt() }
        }),
        PushSort::Pattern(fields) => {
            let mut keyed: Vec<(Vec<Bson>, Bson)> = std::mem::take(array)
                .into_iter()
                .map(|element| {
                    let key = fields
                        .iter()
                        .map(|(path, _)| match &element {
                            Bson::Document(_) => at_dotted_path(&element, path).cloned().unwrap_or(Bson::Null),
                            // Other values are read as `{"": value}`, which has none of the fields.
                            _ => Bson::Null,
                        })
                        .collect();
                    (key, element)
                })
                .collect();
            sort::sort_by(&mut keyed, |(a, _), (b, _)| {
                for ((a, b), (_, descending)) in a.iter().zip(b).zip(fields) {
                    let order = compare(Value::from(a), Value::from(b), collator);
                    if order != Ordering::Equal {
                        return if *descending { order.is_gt() } else { order.is_lt() };
                    }
                }
                false
            });
            array.extend(keyed.into_iter().map(|(_, element)| element));
        }
    }
}

/// `extractElementAtDottedPath`: the whole path as a field name first, then part by part
/// through documents and arrays (by exact index names), without traversing arrays.
pub(crate) fn at_dotted_path<'a>(container: &'a Bson, path: &str) -> Option<&'a Bson> {
    fn get<'a>(container: &'a Bson, key: &str) -> Option<&'a Bson> {
        match container {
            Bson::Document(document) => document.get(key),
            Bson::Array(array) => {
                let index: usize = key.parse().ok()?;
                if index.to_string() != key {
                    return None;
                }
                array.get(index)
            }
            _ => None,
        }
    }
    if let Some(value) = get(container, path) {
        return Some(value);
    }
    let (left, right) = path.split_once('.')?;
    match get(container, left)? {
        sub @ Bson::Document(document) if !document.is_empty() => at_dotted_path(sub, right),
        sub @ Bson::Array(array) if !array.is_empty() => at_dotted_path(sub, right),
        _ => None,
    }
}

impl PullMatcher {
    fn parse(value: Value<'_>, options: &Options) -> Result<PullMatcher> {
        Ok(match value {
            Value::Document(document) if !document.first().is_some_and(|(key, _)| is_path_accepting_keyword(key)) => {
                PullMatcher::Object(Filter::parse_checked(document, options)?)
            }
            Value::Document(_) | Value::Regex(..) => {
                let wrapped = doc! {"": value.to_bson()};
                PullMatcher::Wrapped(Filter::parse_checked((&wrapped).into(), options)?)
            }
            other => PullMatcher::Equal(other.to_bson()),
        })
    }
}

/// The modifier's code for refusals of the `$rename` arguments.
pub(crate) fn rename_error(message: String) -> Error {
    Error::server(codes::BAD_VALUE, message)
}
