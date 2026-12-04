//! The arithmetic of `$inc` and `$mul` (the server's `SafeNum`): `int` results that overflow
//! become `long`, `long` results that overflow are errors, any `decimal` makes the result a
//! decimal (doubles converted at 15 digits), and any other `double` makes it a double.

use bson::{Bson, Decimal128};

use crate::mql::decimal::{Dec, Precision};
use crate::mql::display::{decimal_string, printf_g};
use crate::mql::value::Value;

/// A number of one of BSON's four numeric types.
#[derive(Clone, Copy, Debug)]
pub(crate) enum Num {
    Int(i32),
    Long(i64),
    Double(f64),
    Decimal(Dec),
}

impl Num {
    /// The number, if the value is one.
    pub(crate) fn from_value(value: Value<'_>) -> Option<Num> {
        Some(match value {
            Value::Int32(number) => Num::Int(number),
            Value::Int64(number) => Num::Long(number),
            Value::Double(number) => Num::Double(number),
            Value::Decimal128(number) => Num::Decimal(Dec::from(number)),
            _ => return None,
        })
    }

    pub(crate) fn to_bson(self) -> Bson {
        match self {
            Num::Int(number) => Bson::Int32(number),
            Num::Long(number) => Bson::Int64(number),
            Num::Double(number) => Bson::Double(number),
            Num::Decimal(number) => Bson::Decimal128(Decimal128::from(number)),
        }
    }

    fn as_long(self) -> Option<i64> {
        match self {
            Num::Int(number) => Some(i64::from(number)),
            Num::Long(number) => Some(number),
            _ => None,
        }
    }

    fn as_double(self) -> f64 {
        match self {
            Num::Int(number) => f64::from(number),
            Num::Long(number) => number as f64,
            Num::Double(number) => number,
            Num::Decimal(number) => number.to_f64(),
        }
    }

    fn as_decimal(self) -> Dec {
        match self {
            Num::Int(number) => Dec::from_i64(i64::from(number)),
            Num::Long(number) => Dec::from_i64(number),
            Num::Double(number) => Dec::from_f64(number, Precision::Digits15),
            Num::Decimal(number) => number,
        }
    }

    /// The sum; `None` when a `long` sum overflows.
    pub(crate) fn add(self, other: Num) -> Option<Num> {
        match (self, other) {
            (Num::Int(a), Num::Int(b)) => Some(int_or_long(i64::from(a) + i64::from(b))),
            (Num::Decimal(_), _) | (_, Num::Decimal(_)) => Some(Num::Decimal(self.as_decimal() + other.as_decimal())),
            (Num::Double(_), _) | (_, Num::Double(_)) => Some(Num::Double(self.as_double() + other.as_double())),
            _ => self.as_long()?.checked_add(other.as_long()?).map(Num::Long),
        }
    }

    /// The product; `None` when a `long` product overflows.
    pub(crate) fn mul(self, other: Num) -> Option<Num> {
        match (self, other) {
            (Num::Int(a), Num::Int(b)) => Some(int_or_long(i64::from(a) * i64::from(b))),
            (Num::Decimal(_), _) | (_, Num::Decimal(_)) => Some(Num::Decimal(self.as_decimal() * other.as_decimal())),
            (Num::Double(_), _) | (_, Num::Double(_)) => Some(Num::Double(self.as_double() * other.as_double())),
            _ => self.as_long()?.checked_mul(other.as_long()?).map(Num::Long),
        }
    }

    /// `isIdentical`: the same type and the same value (doubles by `==`, so NaN is never
    /// identical and -0.0 is 0.0; decimals by value, so 1.0 is 1).
    pub(crate) fn identical(self, other: Num) -> bool {
        match (self, other) {
            (Num::Int(a), Num::Int(b)) => a == b,
            (Num::Long(a), Num::Long(b)) => a == b,
            (Num::Double(a), Num::Double(b)) => a == b,
            (Num::Decimal(a), Num::Decimal(b)) => {
                !a.is_nan() && !b.is_nan() && a.compare(&b) == std::cmp::Ordering::Equal
            }
            _ => false,
        }
    }

    /// `SafeNum::debugString`: `(NumberLong)9223372036854775807`.
    pub(crate) fn debug_string(self) -> String {
        match self {
            Num::Int(number) => format!("(NumberInt){number}"),
            Num::Long(number) => format!("(NumberLong){number}"),
            Num::Double(number) => format!("(NumberDouble){}", printf_g(number, 6)),
            Num::Decimal(number) => format!("(NumberDecimal){}", decimal_string(number)),
        }
    }
}

fn int_or_long(number: i64) -> Num {
    i32::try_from(number).map(Num::Int).unwrap_or(Num::Long(number))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ints_grow_into_longs_and_longs_overflow() {
        assert!(matches!(Num::Int(i32::MAX).add(Num::Int(1)), Some(Num::Long(2_147_483_648))));
        assert!(Num::Int(1).add(Num::Long(i64::MAX)).is_none());
        assert!(Num::Long(i64::MIN).mul(Num::Int(-1)).is_none());
        assert!(matches!(Num::Int(3).mul(Num::Double(0.5)), Some(Num::Double(1.5))));
    }

    #[test]
    fn decimals_win() {
        let Some(Num::Decimal(sum)) = Num::Double(0.1).add(Num::Decimal(Dec::from_i64(1))) else { panic!() };
        assert_eq!(decimal_string(sum), "1.100000000000000");
    }

    #[test]
    fn identity_is_by_type_and_value() {
        assert!(Num::Double(-0.0).identical(Num::Double(0.0)));
        assert!(!Num::Double(f64::NAN).identical(Num::Double(f64::NAN)));
        assert!(!Num::Int(1).identical(Num::Long(1)));
    }
}
