//! MongoDB 8.0's slot-based engine, where its answers to expressions differ from the classic
//! engine's (its expression builder, `sbe_stage_builder_expression.cpp`, and its arithmetic,
//! `sbe/values/arith_common.cpp` and `sbe/vm/arith.cpp`).
//!
//! - `$add`, `$multiply`, `$concat` and `$concatArrays` evaluate every argument, the last first,
//!   and return null when one is null or missing before they look at the types of the others:
//!   `{$add: ["x", null]}` is null where the classic engine fails on `"x"`.
//! - `$add`, `$subtract` and `$multiply` work on two values at a time, each in the wider of their
//!   types, an integer that does not fit widening to the next type: `[-2147483648, -1, 1]` adds up
//!   to `NumberLong(-2147483648)`, where the classic engine gives back an `int`. A date minus a
//!   date that overflows is an error, where the classic engine wraps around.
//! - `$add` and `$multiply` of 100 arguments or more check each as it comes and combine them as a
//!   balanced tree, which refuses null too.
//! - A comparison with a missing value orders it below every value but `undefined`, `MinKey`
//!   included.
//! - `$toLower` and `$toUpper` print a timestamp as `Timestamp(5, 1)`, a date the server cannot
//!   print as the text of the error, and refuse JavaScript code.
//! - Errors have codes and messages of their own: "only numbers and dates are allowed in an $add
//!   expression" (7157723) for "$add only supports numeric or date types, not string" (14), and
//!   so on.

use bson::{Bson, DateTime};

use super::{ArrayUsage, Comparison, Engine, Node, Num, Op, Rounding, Scope};
use super::{
    abs, compare_values, date_millis, date_overflow, date_string, divide, modulo, nullish, object_to_array, round,
};
use crate::mql::Version;
use crate::mql::error::{Error, Result};

/// The longest string the in-memory MongoDB makes in the slot-based engine, which has no limit of
/// its own on MongoDB 8.0 (the classic engine stops at 16 MiB).
const MAX_SLOTS_STRING_BYTES: usize = 64 * 1024 * 1024;

/// `kArgumentCountForBinaryTree`: from this many arguments on, `$add` and `$multiply` check each
/// argument as it comes and combine them as a balanced tree.
const BINARY_TREE: usize = 100;

/// The operations of `genericArithmeticOp`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Arithmetic {
    Add,
    Subtract,
    Multiply,
}

impl Scope<'_, '_> {
    /// Evaluates an operator the slot-based engine answers in its own way; `None` for those it
    /// answers as the classic engine does.
    pub(super) fn slots_op(&mut self, op: &Op) -> Option<Result<Option<Bson>>> {
        debug_assert_eq!(self.context.engine, Engine::Slots);
        Some(match op {
            Op::Add(arguments) => self.slots_add(arguments),
            Op::Multiply(arguments) => self.slots_multiply(arguments),
            Op::Subtract(a, b) => self.slots_subtract(a, b),
            Op::Divide(a, b) => self.slots_divide(a, b),
            Op::Mod(a, b) => self.slots_mod(a, b),
            Op::Abs(a) => self.slots_abs(a),
            Op::Round(rounding, a) => self.slots_round(*rounding, a),
            Op::Compare(comparison, a, b) => self.slots_compare(*comparison, a, b),
            Op::Concat(arguments) => self.slots_concat(arguments),
            Op::ConcatArrays(arguments) => self.slots_concat_arrays(arguments),
            Op::Case(upper, a) => self.slots_case(*upper, a),
            Op::StrLen("$strLenBytes", a) => self.slots_str_len_bytes(a),
            Op::ReverseArray(a) => self.slots_reverse_array(a),
            Op::ObjectToArray(a) => self.slots_object_to_array(a),
            _ => return None,
        })
    }

    /// Evaluates the arguments in the order the engine binds them, the last first.
    fn last_first(&mut self, arguments: &[Node]) -> Result<Vec<Option<Bson>>> {
        let mut values = vec![None; arguments.len()];
        for (index, argument) in arguments.iter().enumerate().rev() {
            values[index] = self.eval(argument)?;
        }
        Ok(values)
    }

    /// `$add`: null when an argument is null or missing; else numbers and at most one date,
    /// added from the first on.
    fn slots_add(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        if arguments.is_empty() {
            return Ok(Some(Bson::Int32(0)));
        }
        if arguments.len() >= BINARY_TREE {
            return self.tree(arguments, Arithmetic::Add).map(|total| Some(total.to_bson()));
        }
        let values = self.last_first(arguments)?;
        if values.iter().any(nullish) {
            return Ok(Some(Bson::Null));
        }
        let mut operands = Vec::with_capacity(values.len());
        for value in values.iter().flatten() {
            let operand = Operand::of(value)
                .ok_or_else(|| Error::server(7157723, "only numbers and dates are allowed in an $add expression"))?;
            operands.push(operand);
        }
        if operands.iter().filter(|operand| matches!(operand, Operand::Date(_))).count() > 1 {
            return Err(Error::server(7157722, "only one date allowed in an $add expression"));
        }
        fold(&operands, Arithmetic::Add)
    }

    /// `$multiply`: null when an argument is null or missing; else numbers, multiplied from the
    /// first on.
    fn slots_multiply(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        if arguments.is_empty() {
            return Ok(Some(Bson::Int32(1)));
        }
        if arguments.len() >= BINARY_TREE {
            return self.tree(arguments, Arithmetic::Multiply).map(|total| Some(total.to_bson()));
        }
        let values = self.last_first(arguments)?;
        if values.iter().any(nullish) {
            return Ok(Some(Bson::Null));
        }
        let mut operands = Vec::with_capacity(values.len());
        for value in values.iter().flatten() {
            let number = Num::of(value)
                .ok_or_else(|| Error::server(7157721, "only numbers are allowed in an $multiply expression"))?;
            operands.push(Operand::Number(number));
        }
        fold(&operands, Arithmetic::Multiply)
    }

    /// `$add` and `$multiply` of [`BINARY_TREE`] arguments or more (`makeBalancedTree`): halves
    /// combined, the first half first, each argument checked as it is evaluated, null included.
    fn tree(&mut self, arguments: &[Node], operation: Arithmetic) -> Result<Operand> {
        if let [argument] = arguments {
            let value = self.eval(argument)?;
            let operand = value.as_ref().and_then(Operand::of);
            return match (operand, operation) {
                (Some(operand @ Operand::Date(_)), Arithmetic::Add) | (Some(operand @ Operand::Number(_)), _) => {
                    Ok(operand)
                }
                (_, Arithmetic::Add) => {
                    Err(Error::server(7315401, "only numbers and dates are allowed in an $add expression"))
                }
                _ => Err(Error::server(7315403, "only numbers are allowed in an $multiply expression")),
            };
        }
        let (first, second) = arguments.split_at(arguments.len() / 2);
        let left = self.tree(first, operation)?;
        let right = self.tree(second, operation)?;
        if let (Operand::Date(_), Operand::Date(_)) = (left, right) {
            return Err(Error::server(7315402, "only one date allowed in an $add expression"));
        }
        arithmetic(operation, left, right)
    }

    /// `$subtract`: null when an argument is null or missing; else a number from a number, or a
    /// number or a date from a date.
    fn slots_subtract(&mut self, a: &Node, b: &Node) -> Result<Option<Bson>> {
        let (a, b) = (self.eval(a)?, self.eval(b)?);
        if nullish(&a) || nullish(&b) {
            return Ok(Some(Bson::Null));
        }
        match (a.as_ref().and_then(Operand::of), b.as_ref().and_then(Operand::of)) {
            (Some(x @ Operand::Number(_)), Some(y @ Operand::Number(_))) | (Some(x @ Operand::Date(_)), Some(y)) => {
                arithmetic(Arithmetic::Subtract, x, y).map(|difference| Some(difference.to_bson()))
            }
            _ => Err(Error::server(
                7157720,
                "Only numbers and dates are allowed in an $subtract expression. To subtract a number from a date, \
                 the date must be the first argument.",
            )),
        }
    }

    /// `$divide`, as the classic engine divides.
    fn slots_divide(&mut self, a: &Node, b: &Node) -> Result<Option<Bson>> {
        let (a, b) = (self.eval(a)?, self.eval(b)?);
        if nullish(&a) || nullish(&b) {
            return Ok(Some(Bson::Null));
        }
        if !is_number(&a) || !is_number(&b) {
            return Err(Error::server(7157719, "$divide only supports numeric types"));
        }
        divide(&a, &b).map_err(|_| Error::server(4848401, "can't $divide by zero"))
    }

    /// `$mod`, as MongoDB 8.0's classic engine divides.
    fn slots_mod(&mut self, a: &Node, b: &Node) -> Result<Option<Bson>> {
        let (a, b) = (self.eval(a)?, self.eval(b)?);
        if nullish(&a) || nullish(&b) {
            return Ok(Some(Bson::Null));
        }
        if !is_number(&a) || !is_number(&b) {
            return Err(Error::server(7157718, "$mod only supports numeric types"));
        }
        modulo(&a, &b, Version::V8_0).map_err(|_| Error::server(4848403, "can't $mod by zero"))
    }

    /// `$abs`.
    fn slots_abs(&mut self, a: &Node) -> Result<Option<Bson>> {
        let a = self.eval(a)?;
        if nullish(&a) {
            return Ok(Some(Bson::Null));
        }
        match a {
            Some(Bson::Int64(i64::MIN)) => Err(Error::server(7157701, "can't take $abs of long long min")),
            ref value if is_number(value) => abs(value),
            _ => Err(Error::server(7157700, "$abs only supports numeric types")),
        }
    }

    /// `$ceil` and `$floor`.
    fn slots_round(&mut self, rounding: Rounding, a: &Node) -> Result<Option<Bson>> {
        let a = self.eval(a)?;
        if nullish(&a) {
            return Ok(Some(Bson::Null));
        }
        if !is_number(&a) {
            return Err(match rounding {
                Rounding::Ceil => Error::server(7157702, "$ceil only supports numeric types"),
                Rounding::Floor => Error::server(7157703, "$floor only supports numeric types"),
            });
        }
        round(rounding, &a)
    }

    /// The comparisons (`generateExpressionCompare`): with a missing value, values that exist and
    /// are not `undefined` are greater, `MinKey` too.
    fn slots_compare(&mut self, comparison: Comparison, a: &Node, b: &Node) -> Result<Option<Bson>> {
        let (a, b) = (self.eval(a)?, self.eval(b)?);
        let ordering = if a.is_none() || b.is_none() {
            let exists = |value: &Option<Bson>| matches!(value, Some(value) if !matches!(value, Bson::Undefined));
            exists(&a).cmp(&exists(&b))
        } else {
            compare_values(&a, &b, self.collator)
        };
        Ok(Some(comparison.result(ordering)))
    }

    /// `$concat`: null when an argument is null or missing; else strings.
    fn slots_concat(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        let values = self.last_first(arguments)?;
        if values.iter().any(nullish) {
            return Ok(Some(Bson::Null));
        }
        let mut texts = Vec::with_capacity(values.len());
        for value in values {
            let Some(Bson::String(text)) = value else {
                return Err(Error::server(7158201, "$concat supports only strings"));
            };
            texts.push(text);
        }
        // MongoDB 8.0's slot-based engine makes strings of any length; the in-memory MongoDB
        // refuses past 64 MiB rather than run out of memory.
        if texts.iter().map(String::len).sum::<usize>() > MAX_SLOTS_STRING_BYTES {
            return Err(Error::not_implemented(format!(
                "$concat of strings longer than {MAX_SLOTS_STRING_BYTES} bytes in the slot-based engine"
            )));
        }
        Ok(Some(Bson::String(texts.concat())))
    }

    /// `$concatArrays`: the arrays joined; else null when an argument is null or missing.
    fn slots_concat_arrays(&mut self, arguments: &[Node]) -> Result<Option<Bson>> {
        let values = self.last_first(arguments)?;
        if !values.iter().all(|value| matches!(value, Some(Bson::Array(_)))) {
            if values.iter().any(nullish) {
                return Ok(Some(Bson::Null));
            }
            return Err(Error::server(7158000, "$concatArrays only supports arrays"));
        }
        let mut out = Vec::new();
        let mut usage = ArrayUsage::default();
        for value in values {
            if let Some(Bson::Array(items)) = value {
                usage.add(&items)?;
                out.extend(items);
            }
        }
        Ok(Some(Bson::Array(out)))
    }

    /// `$toUpper` and `$toLower` (`generateStringCaseConversionExpression`): the empty string for
    /// null and missing, and strings, symbols, numbers, dates and timestamps as `coerceToString`
    /// prints them.
    fn slots_case(&mut self, upper: bool, a: &Node) -> Result<Option<Bson>> {
        let value = self.eval(a)?;
        let text = match &value {
            value if nullish(value) => String::new(),
            Some(Bson::Timestamp(timestamp)) => format!("Timestamp({}, {})", timestamp.time, timestamp.increment),
            // The engine prints the error the classic engine raises (`Status::toString`).
            Some(Bson::DateTime(date)) => date_string(date.timestamp_millis())
                .unwrap_or_else(|year| format!("Location18537: {}", super::unprintable_date(year))),
            Some(Bson::String(_) | Bson::Symbol(_) | Bson::Int32(_) | Bson::Int64(_))
            | Some(Bson::Double(_) | Bson::Decimal128(_)) => super::coerce_to_string(&value)?,
            _ => {
                let name = if upper { "toUpper" } else { "toLower" };
                return Err(Error::server(7158200, format!("${name} input type is not supported")));
            }
        };
        Ok(Some(Bson::String(if upper { text.to_ascii_uppercase() } else { text.to_ascii_lowercase() })))
    }

    /// `$strLenBytes`.
    fn slots_str_len_bytes(&mut self, a: &Node) -> Result<Option<Bson>> {
        match self.eval(a)? {
            Some(Bson::String(text)) => Ok(Some(super::int_or_long(text.len() as i64))),
            _ => Err(Error::server(5155800, "$strLenBytes requires a string argument")),
        }
    }

    /// `$reverseArray`.
    fn slots_reverse_array(&mut self, a: &Node) -> Result<Option<Bson>> {
        match self.eval(a)? {
            value if nullish(&value) => Ok(Some(Bson::Null)),
            Some(Bson::Array(mut items)) => {
                items.reverse();
                Ok(Some(Bson::Array(items)))
            }
            _ => Err(Error::server(7158002, "$reverseArray argument must be an array")),
        }
    }

    /// `$objectToArray`: its own error for what is not a document.
    fn slots_object_to_array(&mut self, a: &Node) -> Result<Option<Bson>> {
        match self.eval(a)? {
            value if nullish(&value) => Ok(Some(Bson::Null)),
            Some(Bson::Document(fields)) => Ok(Some(object_to_array(fields))),
            _ => Err(Error::server(5153215, "$objectToArray requires an object input")),
        }
    }
}

fn is_number(value: &Option<Bson>) -> bool {
    value.as_ref().and_then(Num::of).is_some()
}

/// A value `$add`, `$subtract` and `$multiply` take.
#[derive(Clone, Copy, Debug)]
enum Operand {
    Number(Num),
    /// A date, in milliseconds.
    Date(i64),
}

impl Operand {
    fn of(value: &Bson) -> Option<Operand> {
        match value {
            Bson::DateTime(date) => Some(Operand::Date(date.timestamp_millis())),
            value => Num::of(value).map(Operand::Number),
        }
    }

    fn to_bson(self) -> Bson {
        match self {
            Operand::Number(number) => number.to_bson(),
            Operand::Date(millis) => Bson::DateTime(DateTime::from_millis(millis)),
        }
    }
}

/// Combines the operands from the first on.
fn fold(operands: &[Operand], operation: Arithmetic) -> Result<Option<Bson>> {
    let Some((first, rest)) = operands.split_first() else { return Ok(Some(Bson::Null)) };
    let mut total = *first;
    for operand in rest {
        total = arithmetic(operation, total, *operand)?;
    }
    Ok(Some(total.to_bson()))
}

/// `genericArithmeticOp`: two numbers in the wider of their types, an integer result that does
/// not fit going on in the next type (`int`, then `long`, then `double`); a number added to or
/// subtracted from a date as milliseconds, rounded as the classic engine rounds them; and a date
/// minus a date in milliseconds, a `long`. "date overflow" when a date does not fit.
fn arithmetic(operation: Arithmetic, a: Operand, b: Operand) -> Result<Operand> {
    let (left, right) = match (a, b) {
        (Operand::Number(x), Operand::Number(y)) => return Ok(Operand::Number(numbers(operation, x, y))),
        (Operand::Date(x), Operand::Date(y)) => {
            return integers(operation, x, y)
                .map(|millis| Operand::Number(Num::Long(millis)))
                .ok_or_else(date_overflow);
        }
        (Operand::Date(date), Operand::Number(number)) => (date, date_millis(number)?),
        (Operand::Number(number), Operand::Date(date)) => (date_millis(number)?, date),
    };
    integers(operation, left, right).map(Operand::Date).ok_or_else(date_overflow)
}

/// Two numbers in the wider of their types.
fn numbers(operation: Arithmetic, x: Num, y: Num) -> Num {
    match (x, y) {
        (Num::Decimal(_), _) | (_, Num::Decimal(_)) => {
            let (x, y) = (x.to_decimal(), y.to_decimal());
            Num::Decimal(match operation {
                Arithmetic::Add => x + y,
                Arithmetic::Subtract => x - y,
                Arithmetic::Multiply => x * y,
            })
        }
        (Num::Double(_), _) | (_, Num::Double(_)) => Num::Double(doubles(operation, x.to_double(), y.to_double())),
        (Num::Int(a), Num::Int(b)) => {
            let result = match operation {
                Arithmetic::Add => a.checked_add(b),
                Arithmetic::Subtract => a.checked_sub(b),
                Arithmetic::Multiply => a.checked_mul(b),
            };
            result.map_or_else(|| longs(operation, x, y), Num::Int)
        }
        _ => longs(operation, x, y),
    }
}

/// Two integers as `long`s, or as doubles when the result does not fit.
fn longs(operation: Arithmetic, x: Num, y: Num) -> Num {
    match integers(operation, x.to_long(), y.to_long()) {
        Some(result) => Num::Long(result),
        None => Num::Double(doubles(operation, x.to_double(), y.to_double())),
    }
}

fn integers(operation: Arithmetic, a: i64, b: i64) -> Option<i64> {
    match operation {
        Arithmetic::Add => a.checked_add(b),
        Arithmetic::Subtract => a.checked_sub(b),
        Arithmetic::Multiply => a.checked_mul(b),
    }
}

fn doubles(operation: Arithmetic, a: f64, b: f64) -> f64 {
    match operation {
        Arithmetic::Add => a + b,
        Arithmetic::Subtract => a - b,
        Arithmetic::Multiply => a * b,
    }
}

#[cfg(test)]
mod tests {
    use bson::{Bson, DateTime, Document, doc};

    use crate::mql::error::Result;
    use crate::mql::expression::{Context, Engine, Expression};
    use crate::mql::value::{Doc, Value};
    use crate::mql::{Options, Version};

    /// Evaluates an expression of `document` in an engine.
    fn evaluate(engine: Engine, expression: Bson, document: &Document) -> Result<Option<Bson>> {
        let wrapper = doc! {"_": expression};
        let value = Doc::Owned(&wrapper).get("_").unwrap_or(Value::Null);
        let expression = Expression::parse(value, &Options::new(Version::V8_0))?;
        expression.evaluate(Doc::Owned(document), &Context::default().in_engine(engine))
    }

    fn both(expression: Bson, document: &Document) -> (Result<Option<Bson>>, Result<Option<Bson>>) {
        (evaluate(Engine::Classic, expression.clone(), document), evaluate(Engine::Slots, expression, document))
    }

    fn code(result: &Result<Option<Bson>>) -> Option<i32> {
        result.as_ref().err().and_then(|error| error.code())
    }

    #[test]
    fn concat_makes_strings_up_to_16_mib_in_the_classic_engine() {
        let long = "x".repeat(8 * 1024 * 1024 - 1);
        let document = doc! {"s": long};
        let length = |extra: &str| Bson::Document(doc! {"$strLenBytes": {"$concat": ["$s", "$s", extra]}});
        let (classic, slots) = both(length("x"), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Int32(16 * 1024 * 1024 - 1))));
        assert_eq!(slots.ok(), Some(Some(Bson::Int32(16 * 1024 * 1024 - 1))));
        // The classic engine refuses 16 MiB; MongoDB 8.0's slot-based engine has no limit.
        let (classic, slots) = both(length("xx"), &document);
        let error = classic.unwrap_err();
        assert_eq!(error.code(), Some(16493));
        assert_eq!(error.message(), "RCString too large. Requires size=16777216 < limit=16777216");
        assert_eq!(slots.ok(), Some(Some(Bson::Int32(16 * 1024 * 1024))));
        let wrapper = doc! {"_": length("xx")};
        let value = Doc::Owned(&wrapper).get("_").unwrap_or(Value::Null);
        let error = Expression::parse(value, &Options::new(Version::V7_0))
            .and_then(|expression| expression.evaluate(Doc::Owned(&document), &Context::default()))
            .unwrap_err();
        assert_eq!(error.message(), "Tried to create string longer than 16MB");
        // Past 64 MiB the in-memory MongoDB refuses it in both, as what it does not implement.
        let many = Bson::Document(doc! {"$concat": ["$s", "$s", "$s", "$s", "$s", "$s", "$s", "$s", "$s"]});
        let (classic, slots) = both(many, &document);
        assert_eq!(code(&classic), Some(16493));
        assert!(slots.unwrap_err().code().is_none());
    }

    #[test]
    fn concat_arrays_refuses_arrays_past_64_mib() {
        // 33 strings of 1 MiB, twice: past 64 MiB as servers count them, which take up to 2 GiB.
        let document = doc! {"a": vec![Bson::String("x".repeat(1024 * 1024)); 33]};
        let size = |arrays: Vec<&str>| Bson::Document(doc! {"$size": {"$concatArrays": arrays}});
        let (classic, slots) = both(size(vec!["$a"]), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Int32(33))));
        assert_eq!(slots.ok(), Some(Some(Bson::Int32(33))));
        let (classic, slots) = both(size(vec!["$a", "$a"]), &document);
        for result in [classic, slots] {
            let error = result.unwrap_err();
            assert!(error.code().is_none(), "{error}");
            assert!(error.message().contains("$concatArrays of arrays that take more than 67108864 bytes"), "{error}");
        }
    }

    #[test]
    fn concat_arrays_counts_what_regular_expressions_code_and_pointers_hold() {
        // Each kind of value that holds data of any size counts it, as strings do: 33 values of
        // 1 MiB, twice, are past 64 MiB whatever their kind.
        let mib = "x".repeat(1024 * 1024);
        // A document of one dbPointer to a namespace of 1 MiB (`{p: DBPointer(namespace, id)}`).
        let mut bytes = vec![0; 4];
        bytes.extend([0x0c, b'p', 0]);
        bytes.extend(i32::try_from(mib.len() + 1).unwrap().to_le_bytes());
        bytes.extend(mib.as_bytes());
        bytes.extend([0; 13]);
        bytes.push(0);
        let length = i32::try_from(bytes.len()).unwrap().to_le_bytes();
        bytes[..4].copy_from_slice(&length);
        let pointer = bson::raw::RawDocument::from_bytes(&bytes).unwrap().get("p").unwrap().unwrap();
        let pointer = Bson::try_from(pointer).unwrap();
        assert!(matches!(pointer, Bson::DbPointer(_)));
        for value in [
            Bson::RegularExpression(bson::Regex {
                pattern: bson::raw::CString::try_from(mib.clone()).unwrap(),
                options: bson::cstr!("").into(),
            }),
            Bson::JavaScriptCodeWithScope(bson::JavaScriptCodeWithScope { code: mib.clone(), scope: doc! {} }),
            Bson::JavaScriptCodeWithScope(bson::JavaScriptCodeWithScope {
                code: String::new(),
                scope: doc! {"s": mib.clone()},
            }),
            pointer,
        ] {
            let document = doc! {"a": vec![value; 33]};
            let concat = Bson::Document(doc! {"$size": {"$concatArrays": ["$a", "$a"]}});
            let (classic, slots) = both(concat, &document);
            for result in [classic, slots] {
                let error = result.unwrap_err();
                assert!(error.message().contains("$concatArrays of arrays that take more than"), "{error}");
            }
        }
    }

    #[test]
    fn null_comes_before_types() {
        let document = doc! {"s": "x", "n": Bson::Null};
        let (classic, slots) = both(Bson::Document(doc! {"$add": ["$s", "$n"]}), &document);
        assert_eq!(code(&classic), Some(14));
        assert_eq!(slots.ok(), Some(Some(Bson::Null)));
        let (classic, slots) = both(Bson::Document(doc! {"$concatArrays": [1, "$n"]}), &document);
        assert_eq!(code(&classic), Some(28664));
        assert_eq!(slots.ok(), Some(Some(Bson::Null)));
    }

    #[test]
    fn integers_widen_at_each_step() {
        let document = doc! {"i": i32::MIN};
        let (classic, slots) = both(Bson::Document(doc! {"$add": ["$i", -1, 1]}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Int32(i32::MIN))));
        assert_eq!(slots.ok(), Some(Some(Bson::Int64(i64::from(i32::MIN)))));
        let (_, slots) = both(Bson::Document(doc! {"$multiply": [i64::MAX, "$i"]}), &document);
        assert_eq!(slots.ok(), Some(Some(Bson::Double(i64::MAX as f64 * f64::from(i32::MIN)))));
    }

    #[test]
    fn arguments_evaluate_last_first() {
        let document = doc! {"z": 0};
        let expression = Bson::Document(doc! {"$add": [{"$divide": [1, "$z"]}, {"$mod": [1, "$z"]}]});
        let (classic, slots) = both(expression, &document);
        assert_eq!(code(&classic), Some(2));
        assert_eq!(code(&slots), Some(4848403));
    }

    #[test]
    fn dates() {
        let document = doc! {"d": DateTime::from_millis(i64::MAX), "e": DateTime::from_millis(-1), "zero": DateTime::from_millis(0)};
        let (classic, slots) = both(Bson::Document(doc! {"$subtract": ["$d", "$e"]}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Int64(i64::MIN))));
        assert_eq!(code(&slots), Some(15));
        let (_, slots) = both(Bson::Document(doc! {"$add": [1.5, "$zero", 2]}), &document);
        assert_eq!(slots.ok(), Some(Some(Bson::DateTime(DateTime::from_millis(4)))));
        let (_, slots) = both(Bson::Document(doc! {"$add": ["$zero", "$zero"]}), &document);
        assert_eq!(code(&slots), Some(7157722));
    }

    #[test]
    fn many_arguments_combine_as_a_tree() {
        let mut arguments: Vec<Bson> = (0..99).map(|_| Bson::from("$a")).collect();
        arguments.push(Bson::from("$n"));
        let document = doc! {"a": 1, "n": Bson::Null};
        let (classic, slots) = both(Bson::Document(doc! {"$add": arguments.clone()}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Null)));
        assert_eq!(code(&slots), Some(7315401));
        arguments.pop();
        let (_, slots) = both(Bson::Document(doc! {"$add": arguments}), &document);
        assert_eq!(slots.ok(), Some(Some(Bson::Int32(99))));
    }

    #[test]
    fn missing_compares_below_min_key() {
        let document = doc! {"k": Bson::MinKey, "u": Bson::Undefined};
        let (classic, slots) = both(Bson::Document(doc! {"$cmp": ["$nope", "$k"]}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Int32(1))));
        assert_eq!(slots.ok(), Some(Some(Bson::Int32(-1))));
        let (classic, slots) = both(Bson::Document(doc! {"$eq": ["$nope", "$u"]}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::Boolean(true))));
        assert_eq!(slots.ok(), Some(Some(Bson::Boolean(true))));
    }

    #[test]
    fn case_conversion_prints_timestamps_and_dates() {
        let document = doc! {
            "t": bson::Timestamp { time: 5, increment: 1 },
            "d": DateTime::from_millis(253_402_300_800_000),
        };
        let (classic, slots) = both(Bson::Document(doc! {"$toUpper": "$t"}), &document);
        assert_eq!(classic.ok(), Some(Some(Bson::String("JAN  1 00:00:05:1".into()))));
        assert_eq!(slots.ok(), Some(Some(Bson::String("TIMESTAMP(5, 1)".into()))));
        let (classic, slots) = both(Bson::Document(doc! {"$toLower": "$d"}), &document);
        assert_eq!(code(&classic), Some(18537));
        assert_eq!(
            slots.ok(),
            Some(Some(Bson::String(
                "location18537: could not convert date to string: date component was outside the supported range of \
                 0-9999: 10000"
                    .into()
            )))
        );
    }
}
