//! Accumulators: what `$group` computes over the documents of a group (`$sum`, `$avg`, `$min`,
//! ...), and what the expressions of the same names compute over their arguments.
//!
//! Sums follow the server's summation: integers and doubles add in double-double arithmetic
//! (`DoubleDoubleSummation`, about 106 bits), decimals apart, and the result takes the widest
//! type of the inputs. MongoDB 8.0's classic engine adds a literal constant (`{$sum: 1}`) without
//! it, as plain integers that widen on overflow.
//!
//! MongoDB 8.0's slot-based engine, which runs the `$group` stages at the front of most
//! pipelines, differs ([`Engine::Slots`]): it adds constants in double-double arithmetic too,
//! evaluates the argument of `$first` for every document, keeps the last of equal values in
//! `$min` and `$max`, and refuses what `$mergeObjects` cannot merge with an error of its own.

use std::cmp::Ordering;

use bson::{Bson, Decimal128};

use super::Version;
use super::budget::SERVER_MEMORY_LIMIT;
use super::collation::Collator;
use super::compare::compare;
use super::decimal::{Dec, Precision};
use super::display::{self, Length};
use super::document::{Fields, Val};
use super::error::{Error, Result, codes};
use super::expression::Engine;
use super::size::{self, Size};
use super::value::{Value, type_name};

/// An accumulator operator.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// `$sum`
    Sum,
    /// `$avg`
    Avg,
    /// `$min`
    Min,
    /// `$max`
    Max,
    /// `$first`
    First,
    /// `$last`
    Last,
    /// `$push`
    Push,
    /// `$addToSet`
    AddToSet,
    /// `$mergeObjects`
    MergeObjects,
}

impl Kind {
    /// The accumulator of a `$group` operator name, such as `$sum`.
    pub fn from_name(name: &str) -> Option<Kind> {
        Some(match name {
            "$sum" => Kind::Sum,
            "$avg" => Kind::Avg,
            "$min" => Kind::Min,
            "$max" => Kind::Max,
            "$first" => Kind::First,
            "$last" => Kind::Last,
            "$push" => Kind::Push,
            "$addToSet" => Kind::AddToSet,
            "$mergeObjects" => Kind::MergeObjects,
            _ => return None,
        })
    }

    /// The operator's name.
    pub fn name(self) -> &'static str {
        match self {
            Kind::Sum => "$sum",
            Kind::Avg => "$avg",
            Kind::Min => "$min",
            Kind::Max => "$max",
            Kind::First => "$first",
            Kind::Last => "$last",
            Kind::Push => "$push",
            Kind::AddToSet => "$addToSet",
            Kind::MergeObjects => "$mergeObjects",
        }
    }
}

/// The state of an accumulator over one group.
#[derive(Clone, Debug)]
pub struct Accumulator {
    state: State,
    engine: Engine,
    version: Version,
    /// What the accumulator keeps, counted as a `$group` counts it ([`Accumulator::counted`]).
    kept: Option<Size>,
    /// What a server counts of what a `$push` or an `$addToSet` keeps, which it refuses past
    /// [`SERVER_MEMORY_LIMIT`]: the classic engine counts the accumulator and each value
    /// (`Value::getApproximateSize` and the place the value takes), the slot-based engine each
    /// value ([`size::slots`]).
    memory: usize,
}

#[derive(Clone, Debug)]
enum State {
    Sum(Sum),
    Avg {
        sum: Sum,
        count: i64,
    },
    MinMax {
        value: Option<Val>,
        max: bool,
    },
    /// The first input (even a missing one), once there is one.
    First(Option<Option<Val>>),
    Last(Option<Val>),
    Push(Vec<Val>),
    AddToSet(Vec<Val>),
    MergeObjects(Fields),
}

impl Accumulator {
    /// A new accumulator. `constant` is the literal argument of a `$sum` (`{$sum: 1}`), which
    /// MongoDB 8.0 adds without double-double arithmetic.
    pub fn new(kind: Kind, constant: Option<&Bson>, version: Version) -> Accumulator {
        Accumulator::in_engine(kind, constant, version, Engine::Classic)
    }

    /// A new accumulator that answers as `engine` does.
    pub(crate) fn in_engine(kind: Kind, constant: Option<&Bson>, version: Version, engine: Engine) -> Accumulator {
        let constant = if version >= Version::V8_0 && engine == Engine::Classic { constant } else { None };
        let state = match kind {
            Kind::Sum => State::Sum(Sum::new(constant)),
            Kind::Avg => State::Avg { sum: Sum::new(None), count: 0 },
            Kind::Min => State::MinMax { value: None, max: false },
            Kind::Max => State::MinMax { value: None, max: true },
            Kind::First => State::First(None),
            Kind::Last => State::Last(None),
            Kind::Push => State::Push(Vec::new()),
            Kind::AddToSet => State::AddToSet(Vec::new()),
            Kind::MergeObjects => State::MergeObjects(Fields::new()),
        };
        Accumulator { state, engine, version, kept: None, memory: 0 }
    }

    /// The accumulator of a `$group`, which counts what it keeps ([`Accumulator::kept`]) and
    /// refuses to keep more than a server keeps in a `$push` or an `$addToSet`.
    pub(crate) fn counted(mut self) -> Accumulator {
        self.kept = Some(Size::default());
        if matches!(self.state, State::Push(_) | State::AddToSet(_)) && self.engine == Engine::Classic {
            self.memory = match self.version {
                Version::V7_0 => CLASSIC_7_0.0,
                Version::V8_0 => CLASSIC_8_0.0,
            };
        }
        self
    }

    /// What the accumulator keeps, if it counts it ([`Accumulator::counted`]).
    pub(crate) fn kept(&self) -> Size {
        self.kept.unwrap_or_default()
    }

    /// Takes one input; `None` is a missing value.
    pub fn process(&mut self, input: Option<Val>, collator: &Collator) -> Result<()> {
        match &mut self.state {
            State::Sum(sum) => {
                if let Some(input) = &input {
                    sum.add(input.as_value());
                }
            }
            State::Avg { sum, count } => {
                if let Some(input) = &input
                    && input.as_value().is_number()
                {
                    sum.add(input.as_value());
                    *count += 1;
                }
            }
            State::MinMax { value, max } => {
                let Some(input) = input else { return Ok(()) };
                if matches!(input.as_value(), Value::Null | Value::Undefined) {
                    return Ok(());
                }
                // The classic engine keeps the first of equal values, the slot-based engine the
                // last (`aggMin` and `aggMax`).
                let replace = match value {
                    None => true,
                    Some(current) => {
                        let order = compare(current.as_value(), input.as_value(), collator);
                        let keep = if *max { Ordering::Greater } else { Ordering::Less };
                        match self.engine {
                            Engine::Classic => order == keep.reverse(),
                            Engine::Slots => order != keep,
                        }
                    }
                };
                if replace {
                    if let Some(kept) = &mut self.kept {
                        *kept = size::of_val(&input);
                    }
                    *value = Some(input);
                }
            }
            State::First(first) => {
                if first.is_none() {
                    if let Some(kept) = &mut self.kept {
                        *kept = input.as_ref().map(size::of_val).unwrap_or_default();
                    }
                    *first = Some(input);
                }
            }
            State::Last(last) => {
                if let Some(kept) = &mut self.kept {
                    *kept = input.as_ref().map(size::of_val).unwrap_or_default();
                }
                *last = input;
            }
            State::Push(items) => {
                if let Some(input) = input {
                    if let Some(kept) = &mut self.kept {
                        keep(kept, &mut self.memory, items.len(), &input, "$push", self.engine, self.version)?;
                    }
                    items.push(input);
                }
            }
            State::AddToSet(items) => {
                if let Some(input) = input
                    && !items.iter().any(|item| compare(item.as_value(), input.as_value(), collator).is_eq())
                {
                    if let Some(kept) = &mut self.kept {
                        keep(kept, &mut self.memory, items.len(), &input, "$addToSet", self.engine, self.version)?;
                    }
                    items.push(input);
                }
            }
            State::MergeObjects(out) => {
                let Some(input) = input else { return Ok(()) };
                // What it merges, counted whole: a field it sets again is counted twice.
                if let Some(kept) = &mut self.kept {
                    let mut added = size::of_val(&input);
                    added.values = added.values.saturating_sub(1);
                    kept.values = kept.values.saturating_add(added.values);
                    kept.data = kept.data.saturating_add(added.data);
                }
                match input.as_value() {
                    Value::Null | Value::Undefined => {}
                    Value::Document(document) => {
                        for (name, value) in document.iter() {
                            out.set(name, Some(Val::from_value(value)));
                        }
                    }
                    _ if self.engine == Engine::Slots => {
                        return Err(Error::server(5911200, "$mergeObjects only supports objects"));
                    }
                    other => {
                        return Err(Error::server(
                            40400,
                            format!(
                                "$mergeObjects requires object inputs, but input {} is of type {}",
                                display::value(other, Length::Short),
                                type_name(other.element_type())
                            ),
                        ));
                    }
                }
            }
        }
        Ok(())
    }

    /// Whether the accumulator still reads its input: `$first` stops after the first document
    /// of its group, and the classic engine does not evaluate its argument for the others (the
    /// slot-based engine does).
    pub fn needs_input(&self) -> bool {
        self.engine == Engine::Slots || !matches!(self.state, State::First(Some(_)))
    }

    /// The result, without copying what the accumulator kept ([`Accumulator::value`]).
    pub fn into_value(self) -> Option<Val> {
        match self.state {
            State::MinMax { value, .. } => Some(value.unwrap_or(Val::Bson(Bson::Null))),
            State::First(first) => first.flatten(),
            State::Last(last) => last,
            State::Push(items) | State::AddToSet(items) => Some(Val::Array(items)),
            State::MergeObjects(out) => Some(Val::Doc(out)),
            _ => self.value(),
        }
    }

    /// The result; `None` is missing (a `$first` or `$last` of a missing value).
    pub fn value(&self) -> Option<Val> {
        match &self.state {
            State::Sum(sum) => Some(Val::Bson(sum.value())),
            State::Avg { sum, count } => Some(Val::Bson(if *count == 0 { Bson::Null } else { sum.average(*count) })),
            State::MinMax { value, .. } => Some(value.clone().unwrap_or(Val::Bson(Bson::Null))),
            State::First(first) => first.clone().flatten(),
            State::Last(last) => last.clone(),
            State::Push(items) | State::AddToSet(items) => Some(Val::Array(items.clone())),
            State::MergeObjects(out) => Some(Val::Doc(out.clone())),
        }
    }
}

/// What MongoDB's classic engine counts of a `$push` or an `$addToSet` before it keeps anything,
/// and of each value it keeps besides the value's approximate size (measured with the `Used:` of
/// the refusals of `$addToSet` of long strings).
const CLASSIC_7_0: (usize, usize) = (104, 16);
const CLASSIC_8_0: (usize, usize) = (96, 24);

/// Counts `input`, which a `$push` or an `$addToSet` that holds `count` values keeps: refused, as a
/// server refuses it whether or not it may write to disk, when the server would hold more than
/// [`SERVER_MEMORY_LIMIT`] for it.
fn keep(
    kept: &mut Size,
    memory: &mut usize,
    count: usize,
    input: &Val,
    name: &str,
    engine: Engine,
    version: Version,
) -> Result<()> {
    let size = size::of_val(input);
    match engine {
        Engine::Classic => {
            let extra = match version {
                Version::V7_0 => CLASSIC_7_0.1,
                Version::V8_0 => CLASSIC_8_0.1,
            };
            *memory = memory.saturating_add(size.approximate() + extra);
            if *memory > SERVER_MEMORY_LIMIT {
                let used = if name == "$addToSet" { format!(" Used: {memory} bytes.") } else { String::new() };
                return Err(Error::server(
                    codes::EXCEEDED_MEMORY_LIMIT,
                    format!(
                        "{name} used too much memory and cannot spill to disk.{used} Memory limit: \
                         {SERVER_MEMORY_LIMIT} bytes"
                    ),
                ));
            }
        }
        Engine::Slots => {
            let element = size::slots(input.as_value());
            if memory.saturating_add(element) > SERVER_MEMORY_LIMIT {
                let what = if name == "$addToSet" { "set" } else { "array" };
                return Err(Error::server(
                    codes::EXCEEDED_MEMORY_LIMIT,
                    format!(
                        "Used too much memory for a single {what}. Memory limit: {SERVER_MEMORY_LIMIT} bytes. The \
                         {what} contains {count} elements and is of size {memory} bytes. The element being added has \
                         size {element} bytes."
                    ),
                ));
            }
            *memory += element;
        }
    }
    kept.values = kept.values.saturating_add(size.values);
    kept.data = kept.data.saturating_add(size.data);
    Ok(())
}

/// The numeric types, narrowest first (`Value::getWidestNumeric`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Width {
    Int,
    Long,
    Double,
    Decimal,
}

/// `$sum`'s state: a constant sum of plain numbers, or double-double and decimal totals.
#[derive(Clone, Debug)]
struct Sum {
    width: Width,
    total: Total,
}

#[derive(Clone, Debug)]
enum Total {
    /// MongoDB 8.0's sum of a literal constant.
    Constant(Constant),
    Summed {
        non_decimal: DoubleDouble,
        decimal: Dec,
    },
}

#[derive(Clone, Copy, Debug)]
enum Constant {
    Int(i32),
    Long(i64),
    Double(f64),
}

impl Sum {
    fn new(constant: Option<&Bson>) -> Sum {
        match constant {
            Some(Bson::Int32(_)) => Sum { width: Width::Int, total: Total::Constant(Constant::Int(0)) },
            Some(Bson::Int64(_)) => Sum { width: Width::Long, total: Total::Constant(Constant::Long(0)) },
            Some(Bson::Double(_)) => Sum { width: Width::Double, total: Total::Constant(Constant::Double(0.0)) },
            _ => Sum {
                width: Width::Int,
                total: Total::Summed { non_decimal: DoubleDouble::default(), decimal: Dec::from_i64(0) },
            },
        }
    }

    fn add(&mut self, input: Value<'_>) {
        match &mut self.total {
            Total::Constant(constant) => add_constant(constant, &mut self.width, input),
            Total::Summed { non_decimal, decimal } => match input {
                Value::Int32(number) => {
                    self.width = self.width.max(Width::Int);
                    non_decimal.add_double(f64::from(number));
                }
                Value::Int64(number) => {
                    self.width = self.width.max(Width::Long);
                    non_decimal.add_long(number);
                }
                Value::Double(number) => {
                    self.width = self.width.max(Width::Double);
                    non_decimal.add_double(number);
                }
                Value::Decimal128(number) => {
                    self.width = Width::Decimal;
                    *decimal = *decimal + Dec::from(number);
                }
                _ => {}
            },
        }
    }

    fn value(&self) -> Bson {
        match &self.total {
            Total::Constant(Constant::Int(total)) => Bson::Int32(*total),
            Total::Constant(Constant::Long(total)) => Bson::Int64(*total),
            Total::Constant(Constant::Double(total)) => Bson::Double(*total),
            Total::Summed { non_decimal, decimal } => match self.width {
                Width::Int if non_decimal.fits_long() => {
                    let total = non_decimal.long();
                    i32::try_from(total).map_or(Bson::Int64(total), Bson::Int32)
                }
                Width::Int | Width::Long if non_decimal.fits_long() => Bson::Int64(non_decimal.long()),
                Width::Int | Width::Long | Width::Double => Bson::Double(non_decimal.double()),
                Width::Decimal => Bson::Decimal128(Decimal128::from(*decimal + non_decimal.decimal())),
            },
        }
    }

    /// `$avg`'s result: the total over the count.
    fn average(&self, count: i64) -> Bson {
        match &self.total {
            Total::Summed { non_decimal, decimal } if self.width == Width::Decimal => {
                Bson::Decimal128(Decimal128::from((*decimal + non_decimal.decimal()) / Dec::from_i64(count)))
            }
            Total::Summed { non_decimal, .. } => Bson::Double(non_decimal.double() / count as f64),
            Total::Constant(_) => Bson::Null,
        }
    }
}

/// `AccumulatorSum::_processInternalConstant`: plain sums that widen on overflow.
fn add_constant(constant: &mut Constant, width: &mut Width, input: Value<'_>) {
    // The input is always the constant, of the sum's first type.
    let (as_int, as_long, as_double) = match input {
        Value::Int32(number) => (number, i64::from(number), f64::from(number)),
        Value::Int64(number) => (number as i32, number, number as f64),
        Value::Double(number) => (number as i32, number as i64, number),
        _ => return,
    };
    if let Constant::Int(total) = *constant {
        match total.checked_add(as_int) {
            Some(sum) => {
                *constant = Constant::Int(sum);
                return;
            }
            None => {
                *constant = Constant::Long(i64::from(total));
                *width = Width::Long;
            }
        }
    }
    if let Constant::Long(total) = *constant {
        match total.checked_add(as_long) {
            Some(sum) => {
                *constant = Constant::Long(sum);
                return;
            }
            None => {
                *constant = Constant::Double(total as f64);
                *width = Width::Double;
            }
        }
    }
    if let Constant::Double(total) = *constant {
        *constant = Constant::Double(total + as_double);
    }
}

/// The server's `DoubleDoubleSummation`: a compensated sum of doubles, exact for sums of integers
/// below 2^106.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct DoubleDouble {
    sum: f64,
    addend: f64,
    /// A plain sum, the result when the compensated one is NaN (infinities of both signs).
    special: f64,
}

impl DoubleDouble {
    pub(crate) fn add_double(&mut self, x: f64) {
        self.special += x;
        let (x, addend) = fast_two_sum(x, self.addend);
        self.addend = addend;
        let (sum, x) = two_sum(self.sum, x);
        self.sum = sum;
        self.addend += x;
    }

    /// Adds a 64-bit integer as two doubles, so that the sum stays exact.
    pub(crate) fn add_long(&mut self, x: i64) {
        let high = x / (1 << 32) * (1 << 32);
        let low = x - high;
        self.add_double(low as f64);
        self.add_double(high as f64);
    }

    pub(crate) fn double(&self) -> f64 {
        if self.sum.is_nan() { self.special } else { self.sum }
    }

    pub(crate) fn decimal(&self) -> Dec {
        if !self.sum.is_finite() {
            Dec::from_f64(self.special, Precision::Digits34)
        } else {
            Dec::from_f64(self.sum, Precision::Digits34) + Dec::from_f64(self.addend, Precision::Digits34)
        }
    }

    pub(crate) fn fits_long(&self) -> bool {
        const MIN: f64 = i64::MIN as f64;
        const MAX: f64 = i64::MAX as f64;
        if self.sum > MIN && self.sum < MAX {
            return true;
        }
        if self.sum == MAX {
            return self.addend < -0.5;
        }
        if self.sum == MIN {
            return self.addend >= -0.5;
        }
        false
    }

    /// The sum rounded to the nearest integer, halves away from zero; only when it
    /// [fits](DoubleDouble::fits_long).
    pub(crate) fn long(&self) -> i64 {
        if self.sum == i64::MAX as f64 {
            return (self.addend.round() as i64).wrapping_sub(i64::MIN);
        }
        let sum = self.sum.round() as i64;
        sum.wrapping_add(((self.sum - sum as f64) + self.addend).round() as i64)
    }
}

/// Dekker's sum of `a` and `b` (with |b| <= |a|): the nearest double and the remainder.
fn fast_two_sum(a: f64, b: f64) -> (f64, f64) {
    let s = a + b;
    let z = s - a;
    (s, b - z)
}

/// Møller and Knuth's sum of `a` and `b`: the nearest double and the remainder.
fn two_sum(a: f64, b: f64) -> (f64, f64) {
    let s = a + b;
    let a_prime = s - b;
    let b_prime = s - a_prime;
    (s, (a - a_prime) + (b - b_prime))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sum_of(values: &[Bson], constant: Option<&Bson>, version: Version) -> Bson {
        let mut accumulator = Accumulator::new(Kind::Sum, constant, version);
        for value in values {
            accumulator.process(Some(Val::Bson(value.clone())), &Collator::simple()).expect("a sum");
        }
        accumulator.value().expect("a value").to_bson()
    }

    #[test]
    fn compensated_sums_of_doubles() {
        let tenths = vec![Bson::Double(0.1); 10];
        assert_eq!(sum_of(&tenths, None, Version::V8_0), Bson::Double(1.0));
        // MongoDB 8.0 adds a literal constant as plain doubles.
        assert_eq!(sum_of(&tenths, Some(&Bson::Double(0.1)), Version::V8_0), Bson::Double(0.9999999999999999));
        assert_eq!(sum_of(&tenths, Some(&Bson::Double(0.1)), Version::V7_0), Bson::Double(1.0));
    }

    #[test]
    fn integer_sums_widen() {
        assert_eq!(sum_of(&[Bson::Int32(i32::MAX), Bson::Int32(1)], None, Version::V8_0), Bson::Int64(2_147_483_648));
        assert_eq!(
            sum_of(&[Bson::Int64(i64::MAX), Bson::Int64(1)], None, Version::V8_0),
            Bson::Double(9_223_372_036_854_775_808.0)
        );
        assert_eq!(sum_of(&[Bson::Int64(1), Bson::Int32(2)], None, Version::V8_0), Bson::Int64(3));
        assert_eq!(sum_of(&[Bson::String("x".into())], None, Version::V8_0), Bson::Int32(0));
    }

    #[test]
    fn double_double_keeps_the_bits_a_double_loses() {
        let mut sum = DoubleDouble::default();
        sum.add_long(i64::MAX);
        sum.add_long(-1);
        assert!(sum.fits_long());
        assert_eq!(sum.long(), i64::MAX - 1);
    }
}
