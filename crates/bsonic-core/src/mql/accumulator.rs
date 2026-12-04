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
use super::collation::Collator;
use super::compare::compare;
use super::decimal::{Dec, Precision};
use super::display::{self, Length};
use super::document::{Fields, Val};
use super::error::{Error, Result};
use super::expression::Engine;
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
        Accumulator { state, engine }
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
                    *value = Some(input);
                }
            }
            State::First(first) => {
                if first.is_none() {
                    *first = Some(input);
                }
            }
            State::Last(last) => *last = input,
            State::Push(items) => {
                if let Some(input) = input {
                    items.push(input);
                }
            }
            State::AddToSet(items) => {
                if let Some(input) = input
                    && !items.iter().any(|item| compare(item.as_value(), input.as_value(), collator).is_eq())
                {
                    items.push(input);
                }
            }
            State::MergeObjects(out) => {
                let Some(input) = input else { return Ok(()) };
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
