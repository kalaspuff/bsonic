//! MongoDB's comparison of BSON values ([comparison order][order]): values of different types
//! compare by type, all numeric types compare by value, documents compare field by field.
//!
//! [order]: https://www.mongodb.com/docs/v8.0/reference/bson-type-comparison-order/

use std::cmp::Ordering;

use super::collation::Collator;
use super::decimal::{Dec, Precision};
use super::value::{Arr, Doc, Value, canonical_rank};

/// Compares two values as MongoDB does (`BSONElement::woCompare` without field names), with
/// strings compared by the collator.
pub fn compare(a: Value<'_>, b: Value<'_>, collator: &Collator) -> Ordering {
    let rank_a = canonical_rank(a.element_type());
    let rank_b = canonical_rank(b.element_type());
    if rank_a != rank_b {
        return rank_a.cmp(&rank_b);
    }
    match (a, b) {
        _ if a.is_number() => compare_numbers(a, b),
        (Value::String(x) | Value::Symbol(x), Value::String(y) | Value::Symbol(y)) => collator.compare(x, y),
        (Value::Document(x), Value::Document(y)) => compare_documents(x, y, collator),
        (Value::Array(x), Value::Array(y)) => compare_arrays(x, y, collator),
        (Value::Binary(subtype_a, bytes_a), Value::Binary(subtype_b, bytes_b)) => {
            bytes_a.len().cmp(&bytes_b.len()).then_with(|| subtype_a.cmp(&subtype_b)).then_with(|| bytes_a.cmp(bytes_b))
        }
        (Value::ObjectId(x), Value::ObjectId(y)) => x.bytes().cmp(&y.bytes()),
        (Value::Boolean(x), Value::Boolean(y)) => x.cmp(&y),
        (Value::DateTime(x), Value::DateTime(y)) => x.cmp(&y),
        (Value::Timestamp(x), Value::Timestamp(y)) => (x.time, x.increment).cmp(&(y.time, y.increment)),
        (Value::Regex(pattern_a, options_a), Value::Regex(pattern_b, options_b)) => {
            pattern_a.as_bytes().cmp(pattern_b.as_bytes()).then_with(|| options_a.as_bytes().cmp(options_b.as_bytes()))
        }
        (Value::DbPointer(x), Value::DbPointer(y)) => {
            let (x, y) = (x.bytes(), y.bytes());
            x.len().cmp(&y.len()).then_with(|| x.cmp(&y))
        }
        (Value::JavaScriptCode(x), Value::JavaScriptCode(y)) => x.as_bytes().cmp(y.as_bytes()),
        (Value::JavaScriptCodeWithScope(code_a, scope_a), Value::JavaScriptCodeWithScope(code_b, scope_b)) => code_a
            .as_bytes()
            .cmp(code_b.as_bytes())
            .then_with(|| compare_documents(scope_a, scope_b, &Collator::simple())),
        // Null, undefined, MinKey and MaxKey: one value each.
        _ => Ordering::Equal,
    }
}

/// Whether two values are equal as `$eq` compares them.
pub fn equal(a: Value<'_>, b: Value<'_>, collator: &Collator) -> bool {
    compare(a, b, collator) == Ordering::Equal
}

/// Compares documents field by field: the type of each value first, then the field name, then
/// the value; a document that runs out of fields first is less.
pub fn compare_documents(a: Doc<'_>, b: Doc<'_>, collator: &Collator) -> Ordering {
    let mut left = a.iter();
    let mut right = b.iter();
    loop {
        match (left.next(), right.next()) {
            (None, None) => return Ordering::Equal,
            (None, Some(_)) => return Ordering::Less,
            (Some(_), None) => return Ordering::Greater,
            (Some((key_a, value_a)), Some((key_b, value_b))) => {
                let order = canonical_rank(value_a.element_type())
                    .cmp(&canonical_rank(value_b.element_type()))
                    .then_with(|| key_a.as_bytes().cmp(key_b.as_bytes()))
                    .then_with(|| compare(value_a, value_b, collator));
                if order != Ordering::Equal {
                    return order;
                }
            }
        }
    }
}

/// Compares arrays element by element (as documents with the keys "0", "1", ...).
pub fn compare_arrays(a: Arr<'_>, b: Arr<'_>, collator: &Collator) -> Ordering {
    let mut left = a.iter();
    let mut right = b.iter();
    loop {
        match (left.next(), right.next()) {
            (None, None) => return Ordering::Equal,
            (None, Some(_)) => return Ordering::Less,
            (Some(_), None) => return Ordering::Greater,
            (Some(value_a), Some(value_b)) => {
                let order = compare(value_a, value_b, collator);
                if order != Ordering::Equal {
                    return order;
                }
            }
        }
    }
}

/// Compares two numbers of any numeric types by value, as MongoDB does: NaN equals NaN and is
/// less than every other number; doubles compare with decimals after rounding to 34 digits.
pub fn compare_numbers(a: Value<'_>, b: Value<'_>) -> Ordering {
    match (a, b) {
        (Value::Int32(x), Value::Int32(y)) => x.cmp(&y),
        (Value::Int32(x), Value::Int64(y)) => i64::from(x).cmp(&y),
        (Value::Int64(x), Value::Int32(y)) => x.cmp(&i64::from(y)),
        (Value::Int64(x), Value::Int64(y)) => x.cmp(&y),
        (Value::Double(x), Value::Double(y)) => compare_doubles(x, y),
        (Value::Int32(x), Value::Double(y)) => compare_doubles(f64::from(x), y),
        (Value::Double(x), Value::Int32(y)) => compare_doubles(x, f64::from(y)),
        (Value::Int64(x), Value::Double(y)) => compare_long_double(x, y),
        (Value::Double(x), Value::Int64(y)) => compare_long_double(y, x).reverse(),
        (Value::Decimal128(x), Value::Decimal128(y)) => Dec::from(x).compare(&Dec::from(y)),
        (Value::Decimal128(x), Value::Int32(y)) => Dec::from(x).compare(&Dec::from_i64(i64::from(y))),
        (Value::Int32(x), Value::Decimal128(y)) => Dec::from_i64(i64::from(x)).compare(&Dec::from(y)),
        (Value::Decimal128(x), Value::Int64(y)) => Dec::from(x).compare(&Dec::from_i64(y)),
        (Value::Int64(x), Value::Decimal128(y)) => Dec::from_i64(x).compare(&Dec::from(y)),
        (Value::Decimal128(x), Value::Double(y)) => compare_decimal_double(Dec::from(x), y),
        (Value::Double(x), Value::Decimal128(y)) => compare_decimal_double(Dec::from(y), x).reverse(),
        _ => Ordering::Equal,
    }
}

/// MongoDB's `compareDoubles`: NaN is equal to NaN and less than any other double.
pub fn compare_doubles(x: f64, y: f64) -> Ordering {
    if x < y {
        Ordering::Less
    } else if x > y {
        Ordering::Greater
    } else if x == y {
        Ordering::Equal
    } else if x.is_nan() {
        if y.is_nan() { Ordering::Equal } else { Ordering::Less }
    } else {
        Ordering::Greater
    }
}

/// MongoDB's `compareLongToDouble`: exact.
fn compare_long_double(x: i64, y: f64) -> Ordering {
    if y.is_nan() {
        return Ordering::Greater;
    }
    const PRECISE: i64 = 1 << 53;
    if (-PRECISE..=PRECISE).contains(&x) {
        return compare_doubles(x as f64, y);
    }
    const BOUND: f64 = 9_223_372_036_854_775_808.0; // 2^63
    if y >= BOUND {
        return Ordering::Less;
    }
    if y < -BOUND {
        return Ordering::Greater;
    }
    // y's integer part fits an i64, and a fractional part cannot change the order here.
    x.cmp(&(y as i64))
}

/// MongoDB's `compareDecimalToDouble`: the double rounded to 34 digits.
fn compare_decimal_double(x: Dec, y: f64) -> Ordering {
    if y.is_nan() {
        return if x.is_nan() { Ordering::Equal } else { Ordering::Greater };
    }
    x.compare(&Dec::from_f64(y, Precision::Digits34))
}

/// Whether two values are the same value of the same type, bit for bit: what makes an update a
/// change (`binaryEqualValues`).
pub fn identical(a: Value<'_>, b: Value<'_>) -> bool {
    if a.element_type() != b.element_type() {
        return false;
    }
    match (a, b) {
        (Value::Double(x), Value::Double(y)) => x.to_bits() == y.to_bits(),
        (Value::String(x), Value::String(y))
        | (Value::Symbol(x), Value::Symbol(y))
        | (Value::JavaScriptCode(x), Value::JavaScriptCode(y)) => x == y,
        (Value::Document(x), Value::Document(y)) => identical_documents(x, y),
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y.iter()).all(|(x, y)| identical(x, y))
        }
        (Value::Binary(subtype_a, bytes_a), Value::Binary(subtype_b, bytes_b)) => {
            subtype_a == subtype_b && bytes_a == bytes_b
        }
        (Value::ObjectId(x), Value::ObjectId(y)) => x == y,
        (Value::Boolean(x), Value::Boolean(y)) => x == y,
        (Value::DateTime(x), Value::DateTime(y)) => x == y,
        (Value::Regex(pattern_a, options_a), Value::Regex(pattern_b, options_b)) => {
            pattern_a == pattern_b && options_a == options_b
        }
        (Value::DbPointer(x), Value::DbPointer(y)) => x.bytes() == y.bytes(),
        (Value::JavaScriptCodeWithScope(code_a, scope_a), Value::JavaScriptCodeWithScope(code_b, scope_b)) => {
            code_a == code_b && identical_documents(scope_a, scope_b)
        }
        (Value::Int32(x), Value::Int32(y)) => x == y,
        (Value::Int64(x), Value::Int64(y)) => x == y,
        (Value::Timestamp(x), Value::Timestamp(y)) => x == y,
        (Value::Decimal128(x), Value::Decimal128(y)) => x.bytes() == y.bytes(),
        _ => true,
    }
}

/// Whether two documents have the same fields in the same order with identical values.
pub fn identical_documents(a: Doc<'_>, b: Doc<'_>) -> bool {
    let mut left = a.iter();
    let mut right = b.iter();
    loop {
        match (left.next(), right.next()) {
            (None, None) => return true,
            (Some((key_a, value_a)), Some((key_b, value_b))) => {
                if key_a != key_b || !identical(value_a, value_b) {
                    return false;
                }
            }
            _ => return false,
        }
    }
}

#[cfg(test)]
mod tests {
    use bson::{Bson, Decimal128, doc};

    use super::*;

    fn cmp(a: &Bson, b: &Bson) -> Ordering {
        compare(Value::from(a), Value::from(b), &Collator::simple())
    }

    #[test]
    fn numbers_compare_by_value_across_types() {
        assert_eq!(cmp(&Bson::Int32(1), &Bson::Double(1.0)), Ordering::Equal);
        assert_eq!(cmp(&Bson::Int64(1), &Bson::Decimal128("1.0".parse::<Decimal128>().unwrap())), Ordering::Equal);
        assert_eq!(cmp(&Bson::Int64(9_007_199_254_740_993), &Bson::Double(9_007_199_254_740_992.0)), Ordering::Greater);
        assert_eq!(cmp(&Bson::Double(f64::NAN), &Bson::Double(f64::NEG_INFINITY)), Ordering::Less);
        assert_eq!(cmp(&Bson::Double(f64::NAN), &Bson::Double(f64::NAN)), Ordering::Equal);
        assert_eq!(cmp(&Bson::Double(0.1), &Bson::Decimal128("0.1".parse::<Decimal128>().unwrap())), Ordering::Greater);
    }

    #[test]
    fn types_compare_in_mongodbs_order() {
        let order = [
            Bson::MinKey,
            Bson::Null,
            Bson::Int32(5),
            Bson::String("a".into()),
            Bson::Document(doc! {}),
            Bson::Array(vec![]),
            Bson::ObjectId(bson::oid::ObjectId::from_bytes([0; 12])),
            Bson::Boolean(false),
            Bson::DateTime(bson::DateTime::from_millis(0)),
            Bson::MaxKey,
        ];
        for pair in order.windows(2) {
            assert_eq!(cmp(&pair[0], &pair[1]), Ordering::Less, "{:?} < {:?}", pair[0], pair[1]);
        }
    }

    #[test]
    fn documents_compare_types_before_names() {
        assert_eq!(cmp(&Bson::Document(doc! {"b": 1}), &Bson::Document(doc! {"a": "x"})), Ordering::Less);
        assert_eq!(cmp(&Bson::Document(doc! {"a": 1}), &Bson::Document(doc! {"b": 1})), Ordering::Less);
        assert_eq!(cmp(&Bson::Document(doc! {"a": 1}), &Bson::Document(doc! {"a": 1, "b": 1})), Ordering::Less);
    }
}
