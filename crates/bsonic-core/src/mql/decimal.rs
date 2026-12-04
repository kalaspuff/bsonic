//! Decimal128 arithmetic as MongoDB computes it: IEEE 754-2008 decimal128 in the binary integer
//! decimal (BID) encoding, rounding half to even, with MongoDB's conversions from doubles.
//!
//! The coefficients of the operations stay small (two 34-digit coefficients multiplied, or
//! aligned within a bounded number of digits), so a minimal unsigned big integer suffices.

use std::cmp::Ordering;

use bson::Decimal128;

/// The largest coefficient: 34 nines.
pub const MAX_COEFFICIENT: u128 = 10u128.pow(34) - 1;
/// The digits of a decimal128 coefficient.
const DIGITS: u32 = 34;
/// The exponent bias of the encoding.
const BIAS: i32 = 6176;
/// The smallest exponent (of the coefficient's last digit).
const MIN_EXPONENT: i32 = -6176;
/// The largest exponent (of the coefficient's last digit).
const MAX_EXPONENT: i32 = 6111;

/// A decoded decimal128.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Dec {
    /// Not a number (quiet or signaling, of either sign).
    NaN,
    /// An infinity.
    Infinity {
        /// Whether it is negative.
        negative: bool,
    },
    /// A finite number: `(-1)^negative × coefficient × 10^exponent`.
    Finite {
        /// The sign (zeros have one too).
        negative: bool,
        /// The coefficient, at most [`MAX_COEFFICIENT`].
        coefficient: u128,
        /// The exponent of the coefficient's last digit.
        exponent: i32,
    },
}

/// The precision of a conversion from a double (MongoDB's `Decimal128::RoundingPrecision`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Precision {
    /// 15 significant digits, kept even when they are zeros (`kRoundTo15Digits`, the default of
    /// MongoDB's conversion, used by arithmetic that mixes doubles with decimals).
    Digits15,
    /// Exact when 34 digits hold the double, else rounded to 34 (`kRoundTo34Digits`, used by
    /// comparisons).
    Digits34,
}

impl From<Decimal128> for Dec {
    fn from(value: Decimal128) -> Self {
        let bits = u128::from_le_bytes(value.bytes());
        let negative = bits >> 127 == 1;
        let combination = (bits >> 122) & 0x1f;
        if combination == 0x1f {
            return Dec::NaN;
        }
        if combination == 0x1e {
            return Dec::Infinity { negative };
        }
        let (exponent, coefficient) = if (bits >> 125) & 0x3 == 0x3 {
            // The second form's coefficients exceed 34 digits: non-canonical, read as zero.
            (((bits >> 111) & 0x3fff) as i32, 0)
        } else {
            let coefficient = bits & ((1u128 << 113) - 1);
            (((bits >> 113) & 0x3fff) as i32, if coefficient > MAX_COEFFICIENT { 0 } else { coefficient })
        };
        Dec::Finite { negative, coefficient, exponent: exponent - BIAS }
    }
}

impl From<Dec> for Decimal128 {
    fn from(value: Dec) -> Self {
        let bits: u128 = match value {
            Dec::NaN => 0x1f << 122,
            Dec::Infinity { negative } => (u128::from(negative) << 127) | (0x1e << 122),
            Dec::Finite { negative, coefficient, exponent } => {
                (u128::from(negative) << 127) | (((exponent + BIAS) as u128) << 113) | coefficient
            }
        };
        Decimal128::from_bytes(bits.to_le_bytes())
    }
}

impl Dec {
    /// Zero with exponent 0.
    pub const ZERO: Dec = Dec::Finite { negative: false, coefficient: 0, exponent: 0 };

    /// An integer, exactly.
    pub fn from_i64(value: i64) -> Self {
        Dec::Finite { negative: value < 0, coefficient: u128::from(value.unsigned_abs()), exponent: 0 }
    }

    /// A double, by MongoDB's conversion at the given precision.
    pub fn from_f64(value: f64, precision: Precision) -> Self {
        if value.is_nan() {
            return Dec::NaN;
        }
        if value.is_infinite() {
            return Dec::Infinity { negative: value < 0.0 };
        }
        let negative = value.is_sign_negative();
        if value == 0.0 {
            return Dec::Finite { negative, coefficient: 0, exponent: 0 };
        }
        let (coefficient, exponent) = exact_decimal(value.abs());
        match precision {
            Precision::Digits34 => round(negative, coefficient, exponent, DIGITS),
            Precision::Digits15 => {
                let digits = coefficient.digits();
                if digits >= 15 {
                    round(negative, coefficient, exponent, 15)
                } else {
                    // Fewer digits than 15: padded with zeros to 15 significant digits.
                    let pad = 15 - digits;
                    round(negative, coefficient.mul_pow10(pad), exponent - pad as i32, 15)
                }
            }
        }
    }

    /// Whether this is a zero.
    pub fn is_zero(&self) -> bool {
        matches!(self, Dec::Finite { coefficient: 0, .. })
    }

    /// Whether this is NaN.
    pub fn is_nan(&self) -> bool {
        matches!(self, Dec::NaN)
    }

    /// The absolute value: the sign cleared, of zeros too.
    pub fn abs(self) -> Self {
        match self {
            Dec::NaN => Dec::NaN,
            Dec::Infinity { .. } => Dec::Infinity { negative: false },
            Dec::Finite { coefficient, exponent, .. } => Dec::Finite { negative: false, coefficient, exponent },
        }
    }

    /// The negation.
    pub fn negate(self) -> Self {
        match self {
            Dec::NaN => Dec::NaN,
            Dec::Infinity { negative } => Dec::Infinity { negative: !negative },
            Dec::Finite { negative, coefficient, exponent } => {
                Dec::Finite { negative: !negative, coefficient, exponent }
            }
        }
    }

    /// Compares by value. NaN equals NaN and is less than every other value; zeros are equal.
    pub fn compare(&self, other: &Dec) -> Ordering {
        match (*self, *other) {
            (Dec::NaN, Dec::NaN) => Ordering::Equal,
            (Dec::NaN, _) => Ordering::Less,
            (_, Dec::NaN) => Ordering::Greater,
            (Dec::Infinity { negative: a }, Dec::Infinity { negative: b }) => b.cmp(&a),
            (Dec::Infinity { negative }, _) => {
                if negative {
                    Ordering::Less
                } else {
                    Ordering::Greater
                }
            }
            (_, Dec::Infinity { negative }) => {
                if negative {
                    Ordering::Greater
                } else {
                    Ordering::Less
                }
            }
            (
                Dec::Finite { negative: na, coefficient: ca, exponent: ea },
                Dec::Finite { negative: nb, coefficient: cb, exponent: eb },
            ) => {
                let sign_a = if ca == 0 {
                    0
                } else if na {
                    -1
                } else {
                    1
                };
                let sign_b = if cb == 0 {
                    0
                } else if nb {
                    -1
                } else {
                    1
                };
                if sign_a != sign_b || sign_a == 0 {
                    return sign_a.cmp(&sign_b);
                }
                let magnitude = compare_magnitudes(ca, ea, cb, eb);
                if sign_a < 0 { magnitude.reverse() } else { magnitude }
            }
        }
    }

    fn sum(self, other: Dec) -> Dec {
        match (self, other) {
            (Dec::NaN, _) | (_, Dec::NaN) => Dec::NaN,
            (Dec::Infinity { negative: a }, Dec::Infinity { negative: b }) => {
                if a == b {
                    Dec::Infinity { negative: a }
                } else {
                    Dec::NaN
                }
            }
            (infinity @ Dec::Infinity { .. }, _) | (_, infinity @ Dec::Infinity { .. }) => infinity,
            (
                Dec::Finite { negative: na, coefficient: ca, exponent: ea },
                Dec::Finite { negative: nb, coefficient: cb, exponent: eb },
            ) => add_finite(na, ca, ea, nb, cb, eb),
        }
    }

    fn product(self, other: Dec) -> Dec {
        match (self, other) {
            (Dec::NaN, _) | (_, Dec::NaN) => Dec::NaN,
            (Dec::Infinity { negative: a }, Dec::Infinity { negative: b }) => Dec::Infinity { negative: a != b },
            (Dec::Infinity { negative: a }, Dec::Finite { negative: b, coefficient, .. })
            | (Dec::Finite { negative: b, coefficient, .. }, Dec::Infinity { negative: a }) => {
                if coefficient == 0 {
                    Dec::NaN
                } else {
                    Dec::Infinity { negative: a != b }
                }
            }
            (
                Dec::Finite { negative: na, coefficient: ca, exponent: ea },
                Dec::Finite { negative: nb, coefficient: cb, exponent: eb },
            ) => {
                let product = BigUint::from_u128(ca).mul(&BigUint::from_u128(cb));
                round(na != nb, product, ea + eb, DIGITS)
            }
        }
    }

    fn quotient(self, other: Dec) -> Dec {
        match (self, other) {
            (Dec::NaN, _) | (_, Dec::NaN) => Dec::NaN,
            (Dec::Infinity { .. }, Dec::Infinity { .. }) => Dec::NaN,
            (Dec::Infinity { negative: a }, Dec::Finite { negative: b, .. }) => Dec::Infinity { negative: a != b },
            (Dec::Finite { negative: a, .. }, Dec::Infinity { negative: b }) => {
                Dec::Finite { negative: a != b, coefficient: 0, exponent: MIN_EXPONENT }
            }
            (
                Dec::Finite { negative: na, coefficient: ca, exponent: ea },
                Dec::Finite { negative: nb, coefficient: cb, exponent: eb },
            ) => {
                let negative = na != nb;
                if cb == 0 {
                    return if ca == 0 { Dec::NaN } else { Dec::Infinity { negative } };
                }
                let preferred = ea - eb;
                if ca == 0 {
                    return clamp_zero(negative, preferred);
                }
                let dividend = BigUint::from_u128(ca);
                let divisor = BigUint::from_u128(cb);
                // Enough digits for 34 and a rounding digit.
                let scale = (DIGITS + 1 + divisor.digits()).saturating_sub(dividend.digits());
                let (mut quotient, remainder) = dividend.mul_pow10(scale).divmod(&divisor);
                let mut exponent = preferred - scale as i32;
                if remainder.is_zero() {
                    while exponent < preferred {
                        let (smaller, digit) = quotient.divmod_small(10);
                        if digit != 0 {
                            break;
                        }
                        quotient = smaller;
                        exponent += 1;
                    }
                    round(negative, quotient, exponent, DIGITS)
                } else {
                    // Inexact: a sticky digit below the quotient keeps the rounding correct.
                    let sticky = quotient.mul_small(10).add(&BigUint::from_u128(1));
                    exponent -= 1;
                    round(negative, sticky, exponent, DIGITS)
                }
            }
        }
    }

    /// The value as a double, rounded to nearest.
    pub fn to_f64(self) -> f64 {
        match self {
            Dec::NaN => f64::NAN,
            Dec::Infinity { negative } => {
                if negative {
                    f64::NEG_INFINITY
                } else {
                    f64::INFINITY
                }
            }
            Dec::Finite { negative, coefficient, exponent } => {
                let text = format!("{}{coefficient}e{exponent}", if negative { "-" } else { "" });
                text.parse().unwrap_or(f64::NAN)
            }
        }
    }

    /// The value as an `i64` when it is an integer in range, by truncation of zeros only.
    pub fn to_i64_exact(self) -> Option<i64> {
        let Dec::Finite { negative, coefficient, exponent } = self else { return None };
        let mut value = BigUint::from_u128(coefficient);
        if exponent >= 0 {
            if exponent > 20 && coefficient != 0 {
                return None;
            }
            value = value.mul_pow10(exponent as u32);
        } else {
            for _ in 0..exponent.unsigned_abs() {
                let (quotient, digit) = value.divmod_small(10);
                if digit != 0 {
                    return None;
                }
                value = quotient;
            }
        }
        let magnitude = value.to_u128()?;
        if negative {
            if magnitude <= 1u128 << 63 { Some((magnitude as i128).wrapping_neg() as i64) } else { None }
        } else {
            i64::try_from(magnitude).ok()
        }
    }

    /// Whether the value is an integer (finite with no fractional digits).
    pub fn is_integer(self) -> bool {
        let Dec::Finite { coefficient, exponent, .. } = self else { return false };
        if exponent >= 0 || coefficient == 0 {
            return true;
        }
        let mut value = coefficient;
        for _ in 0..exponent.unsigned_abs() {
            if value % 10 != 0 {
                return false;
            }
            value /= 10;
        }
        true
    }

    /// The value rounded to an integer, half to even (`Decimal128::toLong`); `None` for NaN, the
    /// infinities and values beyond an `i64`.
    pub fn to_i64_rounded(self) -> Option<i64> {
        let Dec::Finite { negative, coefficient, exponent } = self else { return None };
        let magnitude = if coefficient == 0 {
            0
        } else if exponent >= 0 {
            coefficient.checked_mul(*POW10.get(exponent as usize)?)?
        } else {
            match POW10.get(exponent.unsigned_abs() as usize) {
                // Below 10^-4: rounds to zero.
                None => 0,
                Some(&divisor) => {
                    let (quotient, remainder) = (coefficient / divisor, coefficient % divisor);
                    match (remainder * 2).cmp(&divisor) {
                        Ordering::Less => quotient,
                        Ordering::Greater => quotient + 1,
                        Ordering::Equal => quotient + (quotient & 1),
                    }
                }
            }
        };
        if negative {
            if magnitude <= 1 << 63 { Some((magnitude as i128).wrapping_neg() as i64) } else { None }
        } else {
            i64::try_from(magnitude).ok()
        }
    }

    /// The integer next to the value toward positive infinity (`up`) or negative infinity, at
    /// exponent 0 (`quantize` to `0`, as `$ceil` and `$floor` round): the sign stays, even on a
    /// zero; NaN when it takes more than 34 digits, and for NaN and the infinities.
    pub fn to_integral(self, up: bool) -> Dec {
        let Dec::Finite { negative, coefficient, exponent } = self else { return Dec::NaN };
        if coefficient == 0 {
            return Dec::Finite { negative, coefficient: 0, exponent: 0 };
        }
        if exponent >= 0 {
            return match POW10.get(exponent as usize).and_then(|power| coefficient.checked_mul(*power)) {
                Some(value) if value <= MAX_COEFFICIENT => Dec::Finite { negative, coefficient: value, exponent: 0 },
                _ => Dec::NaN,
            };
        }
        let (quotient, inexact) = match POW10.get(exponent.unsigned_abs() as usize) {
            None => (0, true),
            Some(&divisor) => (coefficient / divisor, coefficient % divisor != 0),
        };
        // Away from zero when the direction is the sign's.
        let away = inexact && up != negative;
        Dec::Finite { negative, coefficient: quotient + u128::from(away), exponent: 0 }
    }

    /// The remainder of the division truncated toward zero (`fmod`, as `$mod` computes it):
    /// exact, with the dividend's sign, at the smaller exponent of the two; the dividend itself
    /// when the divisor is infinite or larger than it at the dividend's exponent; NaN for NaN,
    /// an infinite dividend, or a zero divisor.
    pub fn remainder(self, divisor: Dec) -> Dec {
        let (Dec::Finite { negative, coefficient: cx, exponent: ex }, divisor) = (self, divisor) else {
            return Dec::NaN;
        };
        let (cy, ey) = match divisor {
            Dec::NaN => return Dec::NaN,
            Dec::Infinity { .. } => return self,
            Dec::Finite { coefficient: 0, .. } => return Dec::NaN,
            Dec::Finite { coefficient, exponent, .. } => (coefficient, exponent),
        };
        if cx == 0 {
            return Dec::Finite { negative, coefficient: 0, exponent: ex.min(ey) };
        }
        if ex <= ey {
            // The divisor at the dividend's exponent; larger than any coefficient when it
            // overflows.
            let scaled = POW10.get((ey - ex) as usize).and_then(|power| cy.checked_mul(*power));
            return match scaled {
                Some(scaled) => Dec::Finite { negative, coefficient: cx % scaled, exponent: ex },
                None => self,
            };
        }
        // The dividend at the divisor's exponent, reduced as it grows: `r × 10^4` stays below
        // `10^34 × 10^4`, which a `u128` holds.
        let mut remainder = cx % cy;
        let mut shift = (ex - ey) as usize;
        while shift > 0 && remainder != 0 {
            let step = shift.min(4);
            remainder = remainder * POW10[step] % cy;
            shift -= step;
        }
        Dec::Finite { negative, coefficient: remainder, exponent: ey }
    }

    /// The value without trailing zeros in the coefficient (the same value, its shortest form).
    pub fn normalize(self) -> Dec {
        match self {
            Dec::Finite { negative, coefficient: 0, .. } => Dec::Finite { negative, coefficient: 0, exponent: 0 },
            Dec::Finite { negative, mut coefficient, mut exponent } => {
                while coefficient % 10 == 0 && exponent < MAX_EXPONENT {
                    coefficient /= 10;
                    exponent += 1;
                }
                Dec::Finite { negative, coefficient, exponent }
            }
            other => other,
        }
    }
}

/// Compares `ca × 10^ea` with `cb × 10^eb` (both positive).
fn compare_magnitudes(ca: u128, ea: i32, cb: u128, eb: i32) -> Ordering {
    let da = digits_u128(ca) as i32;
    let db = digits_u128(cb) as i32;
    // The exponent of the most significant digit decides first.
    match (ea + da).cmp(&(eb + db)) {
        Ordering::Equal => {}
        other => return other,
    }
    // Same magnitude: pad both coefficients to 34 digits and compare.
    let pa = ca * POW10[(DIGITS as i32 - da) as usize];
    let pb = cb * POW10[(DIGITS as i32 - db) as usize];
    pa.cmp(&pb)
}

impl std::ops::Add for Dec {
    type Output = Dec;

    /// The sum, rounded to 34 digits.
    fn add(self, other: Dec) -> Dec {
        self.sum(other)
    }
}

impl std::ops::Sub for Dec {
    type Output = Dec;

    /// The difference, rounded to 34 digits.
    fn sub(self, other: Dec) -> Dec {
        self.sum(other.negate())
    }
}

impl std::ops::Mul for Dec {
    type Output = Dec;

    /// The product, rounded to 34 digits.
    fn mul(self, other: Dec) -> Dec {
        self.product(other)
    }
}

impl std::ops::Div for Dec {
    type Output = Dec;

    /// The quotient, rounded to 34 digits; exact quotients take the exponent nearest to the
    /// difference of the operands' exponents.
    fn div(self, other: Dec) -> Dec {
        self.quotient(other)
    }
}

/// Adds two finite numbers exactly, then rounds.
fn add_finite(na: bool, ca: u128, ea: i32, nb: bool, cb: u128, eb: i32) -> Dec {
    let exponent = ea.min(eb);
    if ca == 0 && cb == 0 {
        return clamp_zero(na && nb, exponent);
    }
    // Keep the alignment bounded: an operand far below the other's last digit only matters as a
    // sticky digit for the rounding.
    let (mut na, mut ca, mut ea, mut nb, mut cb, mut eb) = (na, ca, ea, nb, cb, eb);
    if ea < eb {
        std::mem::swap(&mut na, &mut nb);
        std::mem::swap(&mut ca, &mut cb);
        std::mem::swap(&mut ea, &mut eb);
    }
    // Now `ea >= eb`: `a` has the larger exponent.
    if ca == 0 {
        // Zero plus a number: the number, whose exponent is the smaller one.
        return Dec::Finite { negative: nb, coefficient: cb, exponent: eb };
    }
    if cb == 0 {
        // A number plus zero: the number at the zero's smaller exponent, as far as 34 digits allow.
        let shift = ((ea - eb) as u32).min(DIGITS - digits_u128(ca));
        return Dec::Finite { negative: na, coefficient: ca * POW10[shift as usize], exponent: ea - shift as i32 };
    }
    if ea - eb > 2 * DIGITS as i32 + 4 {
        // `b` is smaller than one unit two digits below the 36 digits of `a` that the rounding
        // reads: replace it by that unit.
        cb = 1;
        eb = ea - (DIGITS as i32 + 3) - 1;
    }
    let shift = (ea - eb) as u32;
    let big_a = BigUint::from_u128(ca).mul_pow10(shift);
    let big_b = BigUint::from_u128(cb);
    let (negative, magnitude) = if na == nb {
        (na, big_a.add(&big_b))
    } else {
        match big_a.cmp(&big_b) {
            Ordering::Greater => (na, big_a.sub(&big_b)),
            Ordering::Less => (nb, big_b.sub(&big_a)),
            Ordering::Equal => return clamp_zero(false, exponent),
        }
    };
    let result_exponent = eb;
    if magnitude.is_zero() {
        return clamp_zero(false, exponent);
    }
    round(negative, magnitude, result_exponent, DIGITS)
}

/// A zero with the exponent clamped into range.
fn clamp_zero(negative: bool, exponent: i32) -> Dec {
    Dec::Finite { negative, coefficient: 0, exponent: exponent.clamp(MIN_EXPONENT, MAX_EXPONENT) }
}

/// Rounds `coefficient × 10^exponent` to `digits` significant digits (half to even) and into the
/// exponent range.
fn round(negative: bool, coefficient: BigUint, exponent: i32, digits: u32) -> Dec {
    let mut coefficient = coefficient;
    let mut exponent = exponent;
    let count = coefficient.digits();
    let mut drop = count.saturating_sub(digits) as i32;
    // Below the smallest exponent, digits go too (subnormal results).
    if exponent + drop < MIN_EXPONENT {
        drop = MIN_EXPONENT - exponent;
    }
    if drop > 0 {
        let drop = drop as u32;
        let (quotient, remainder) = if drop > coefficient.digits() + 1 {
            (BigUint::zero(), Some(Ordering::Less))
        } else {
            let divisor = BigUint::from_u128(1).mul_pow10(drop);
            let (quotient, remainder) = coefficient.divmod(&divisor);
            let half = BigUint::from_u128(5).mul_pow10(drop - 1);
            (quotient, if remainder.is_zero() { None } else { Some(remainder.cmp(&half)) })
        };
        let round_up = match remainder {
            None | Some(Ordering::Less) => false,
            Some(Ordering::Greater) => true,
            Some(Ordering::Equal) => quotient.is_odd(),
        };
        coefficient = if round_up { quotient.add(&BigUint::from_u128(1)) } else { quotient };
        exponent += drop as i32;
        if coefficient.digits() > digits {
            // Rounded up to a power of ten with one digit more.
            coefficient = coefficient.divmod_small(10).0;
            exponent += 1;
        }
    }
    let Some(mut value) = coefficient.to_u128() else { return Dec::Infinity { negative } };
    if exponent > MAX_EXPONENT {
        // Clamp by padding the coefficient with zeros, when 34 digits leave room.
        if value == 0 {
            exponent = MAX_EXPONENT;
        } else {
            while exponent > MAX_EXPONENT && value <= MAX_COEFFICIENT / 10 {
                value *= 10;
                exponent -= 1;
            }
            if exponent > MAX_EXPONENT {
                return Dec::Infinity { negative };
            }
        }
    }
    Dec::Finite { negative, coefficient: value, exponent }
}

/// The exact decimal value of a positive finite double: coefficient and exponent, in the shortest
/// form that keeps an integer at exponent 0 (`4.0` is `4`, `1.5` is `15E-1`, `1e20` is `10^20`), as
/// MongoDB's conversion gives it.
fn exact_decimal(value: f64) -> (BigUint, i32) {
    let bits = value.to_bits();
    let biased = ((bits >> 52) & 0x7ff) as i32;
    let fraction = bits & ((1u64 << 52) - 1);
    let (mantissa, exponent2) = if biased == 0 { (fraction, -1074) } else { (fraction | (1u64 << 52), biased - 1075) };
    // Without trailing zero bits: `m × 5^k` then has no trailing zero digits.
    let zeros = mantissa.trailing_zeros();
    let (mantissa, exponent2) = (mantissa >> zeros, exponent2 + zeros as i32);
    if exponent2 >= 0 {
        let mut value = BigUint::from_u128(u128::from(mantissa));
        for _ in 0..exponent2 {
            value = value.mul_small(2);
        }
        (value, 0)
    } else {
        // m × 2^-k = m × 5^k × 10^-k
        let mut value = BigUint::from_u128(u128::from(mantissa));
        for _ in 0..(-exponent2) {
            value = value.mul_small(5);
        }
        (value, exponent2)
    }
}

/// The decimal digits of a `u128` (1 for zero).
fn digits_u128(value: u128) -> u32 {
    if value == 0 { 1 } else { value.ilog10() + 1 }
}

/// Powers of ten that fit a `u128`.
const POW10: [u128; 39] = {
    let mut table = [1u128; 39];
    let mut index = 1;
    while index < 39 {
        table[index] = table[index - 1] * 10;
        index += 1;
    }
    table
};

/// A minimal unsigned big integer: little-endian 64-bit limbs, no leading zero limbs.
#[derive(Clone, Debug, PartialEq, Eq)]
struct BigUint {
    limbs: Vec<u64>,
}

impl BigUint {
    fn zero() -> Self {
        BigUint { limbs: Vec::new() }
    }

    fn from_u128(value: u128) -> Self {
        let mut number = BigUint { limbs: vec![value as u64, (value >> 64) as u64] };
        number.trim();
        number
    }

    fn trim(&mut self) {
        while self.limbs.last() == Some(&0) {
            self.limbs.pop();
        }
    }

    fn is_zero(&self) -> bool {
        self.limbs.is_empty()
    }

    fn is_odd(&self) -> bool {
        self.limbs.first().is_some_and(|limb| limb & 1 == 1)
    }

    fn to_u128(&self) -> Option<u128> {
        match self.limbs.len() {
            0 => Some(0),
            1 => Some(u128::from(self.limbs[0])),
            2 => Some(u128::from(self.limbs[0]) | (u128::from(self.limbs[1]) << 64)),
            _ => None,
        }
    }

    fn mul_small(&self, factor: u64) -> Self {
        let mut carry = 0u128;
        let mut limbs = Vec::with_capacity(self.limbs.len() + 1);
        for &limb in &self.limbs {
            let product = u128::from(limb) * u128::from(factor) + carry;
            limbs.push(product as u64);
            carry = product >> 64;
        }
        if carry > 0 {
            limbs.push(carry as u64);
        }
        let mut number = BigUint { limbs };
        number.trim();
        number
    }

    fn mul_pow10(&self, power: u32) -> Self {
        let mut number = self.clone();
        let mut left = power;
        while left >= 19 {
            number = number.mul_small(10u64.pow(19));
            left -= 19;
        }
        if left > 0 {
            number = number.mul_small(10u64.pow(left));
        }
        number
    }

    fn mul(&self, other: &BigUint) -> Self {
        let mut limbs = vec![0u64; self.limbs.len() + other.limbs.len()];
        for (i, &a) in self.limbs.iter().enumerate() {
            let mut carry = 0u128;
            for (j, &b) in other.limbs.iter().enumerate() {
                let current = u128::from(limbs[i + j]) + u128::from(a) * u128::from(b) + carry;
                limbs[i + j] = current as u64;
                carry = current >> 64;
            }
            let mut k = i + other.limbs.len();
            while carry > 0 {
                let current = u128::from(limbs[k]) + carry;
                limbs[k] = current as u64;
                carry = current >> 64;
                k += 1;
            }
        }
        let mut number = BigUint { limbs };
        number.trim();
        number
    }

    fn add(&self, other: &BigUint) -> Self {
        let length = self.limbs.len().max(other.limbs.len());
        let mut limbs = Vec::with_capacity(length + 1);
        let mut carry = 0u128;
        for index in 0..length {
            let a = u128::from(self.limbs.get(index).copied().unwrap_or(0));
            let b = u128::from(other.limbs.get(index).copied().unwrap_or(0));
            let sum = a + b + carry;
            limbs.push(sum as u64);
            carry = sum >> 64;
        }
        if carry > 0 {
            limbs.push(carry as u64);
        }
        let mut number = BigUint { limbs };
        number.trim();
        number
    }

    /// `self - other`, for `self >= other`.
    fn sub(&self, other: &BigUint) -> Self {
        let mut limbs = Vec::with_capacity(self.limbs.len());
        let mut borrow = 0i128;
        for (index, limb) in self.limbs.iter().enumerate() {
            let a = i128::from(*limb);
            let b = i128::from(other.limbs.get(index).copied().unwrap_or(0));
            let mut difference = a - b - borrow;
            if difference < 0 {
                difference += 1i128 << 64;
                borrow = 1;
            } else {
                borrow = 0;
            }
            limbs.push(difference as u64);
        }
        let mut number = BigUint { limbs };
        number.trim();
        number
    }

    fn divmod_small(&self, divisor: u64) -> (Self, u64) {
        let mut limbs = vec![0u64; self.limbs.len()];
        let mut remainder = 0u128;
        for index in (0..self.limbs.len()).rev() {
            let current = (remainder << 64) | u128::from(self.limbs[index]);
            limbs[index] = (current / u128::from(divisor)) as u64;
            remainder = current % u128::from(divisor);
        }
        let mut number = BigUint { limbs };
        number.trim();
        (number, remainder as u64)
    }

    /// Long division by bits; the numbers are small.
    fn divmod(&self, divisor: &BigUint) -> (Self, Self) {
        if let (Some(a), Some(b)) = (self.to_u128(), divisor.to_u128()) {
            return (BigUint::from_u128(a / b), BigUint::from_u128(a % b));
        }
        let bits = self.limbs.len() * 64;
        let mut quotient = vec![0u64; self.limbs.len()];
        let mut remainder = BigUint::zero();
        for bit in (0..bits).rev() {
            remainder = remainder.mul_small(2);
            if (self.limbs[bit / 64] >> (bit % 64)) & 1 == 1 {
                remainder = remainder.add(&BigUint::from_u128(1));
            }
            if remainder.cmp(divisor) != Ordering::Less {
                remainder = remainder.sub(divisor);
                quotient[bit / 64] |= 1 << (bit % 64);
            }
        }
        let mut quotient = BigUint { limbs: quotient };
        quotient.trim();
        (quotient, remainder)
    }

    fn cmp(&self, other: &BigUint) -> Ordering {
        self.limbs.len().cmp(&other.limbs.len()).then_with(|| {
            for index in (0..self.limbs.len()).rev() {
                match self.limbs[index].cmp(&other.limbs[index]) {
                    Ordering::Equal => {}
                    other => return other,
                }
            }
            Ordering::Equal
        })
    }

    /// The decimal digits (1 for zero).
    fn digits(&self) -> u32 {
        if let Some(value) = self.to_u128() {
            return digits_u128(value);
        }
        let mut count = 0;
        let mut number = self.clone();
        while number.limbs.len() > 2 {
            number = number.divmod_small(10u64.pow(19)).0;
            count += 19;
        }
        count + digits_u128(number.to_u128().unwrap_or(0))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dec(text: &str) -> Dec {
        Dec::from(text.parse::<Decimal128>().unwrap())
    }

    fn text(value: Dec) -> String {
        Decimal128::from(value).to_string()
    }

    #[test]
    fn round_trips_through_the_encoding() {
        for value in ["0", "-0", "1", "1.50", "-123.456E+20", "9999999999999999999999999999999999", "1E-6176", "NaN"] {
            assert_eq!(text(dec(value)), value.parse::<Decimal128>().unwrap().to_string());
        }
        assert_eq!(text(dec("Infinity")), "Infinity");
        assert_eq!(text(dec("-Infinity")), "-Infinity");
    }

    #[test]
    fn compares_by_value() {
        assert_eq!(dec("1.0").compare(&dec("1")), Ordering::Equal);
        assert_eq!(dec("0.1").compare(&dec("0.10000")), Ordering::Equal);
        assert_eq!(dec("-0").compare(&dec("0E+5")), Ordering::Equal);
        assert_eq!(dec("2").compare(&dec("10")), Ordering::Less);
        assert_eq!(dec("-2").compare(&dec("-10")), Ordering::Greater);
        assert_eq!(dec("NaN").compare(&dec("-Infinity")), Ordering::Less);
        assert_eq!(dec("1E+6111").compare(&dec("Infinity")), Ordering::Less);
    }

    #[test]
    fn adds_with_ieee_exponents() {
        assert_eq!(text(dec("1") + dec("1.50")), "2.50");
        assert_eq!(text(dec("1.5") + dec("-1.5")), "0.0");
        assert_eq!(text(dec("1") + dec("1E-100")), "1.000000000000000000000000000000000");
        assert_eq!(
            text(dec("9999999999999999999999999999999999") + dec("1")),
            "1.000000000000000000000000000000000E+34"
        );
        assert_eq!(text(dec("10") - dec("0.001")), "9.999");
    }

    #[test]
    fn multiplies_and_divides() {
        assert_eq!(text(dec("1.5") * dec("2")), "3.0");
        assert_eq!(text(dec("10") / dec("4")), "2.5");
        assert_eq!(text(dec("1.00") / dec("2")), "0.50");
        assert_eq!(text(dec("1") / dec("3")), "0.3333333333333333333333333333333333");
        assert_eq!(text(dec("2") / dec("3")), "0.6666666666666666666666666666666667");
    }

    #[test]
    fn converts_doubles_as_mongodb_does() {
        assert_eq!(text(Dec::from_f64(0.1, Precision::Digits15)), "0.100000000000000");
        assert_eq!(text(Dec::from_f64(1.0, Precision::Digits15)), "1.00000000000000");
        assert_eq!(text(Dec::from_f64(0.1, Precision::Digits34)), "0.1000000000000000055511151231257827");
        assert_eq!(dec("0.1").compare(&Dec::from_f64(0.1, Precision::Digits34)), Ordering::Less);
        assert_eq!(dec("0.5").compare(&Dec::from_f64(0.5, Precision::Digits34)), Ordering::Equal);
        // 34 digits keep the exact value in its shortest form, integers at exponent 0.
        assert_eq!(text(Dec::from_f64(4.0, Precision::Digits34)), "4");
        assert_eq!(text(Dec::from_f64(1.5, Precision::Digits34)), "1.5");
        assert_eq!(text(Dec::from_f64(1e20, Precision::Digits34)), "100000000000000000000");
        assert_eq!(text(Dec::from_f64(2f64.powi(70), Precision::Digits34)), "1180591620717411303424");
        assert_eq!(text(Dec::from_f64(1e20, Precision::Digits15)), "1.00000000000000E+20");
    }

    #[test]
    fn rounds_to_i64_half_to_even() {
        for (value, rounded) in
            [("1.5", 2), ("2.5", 2), ("-0.5", 0), ("-2.5", -2), ("3.5", 4), ("1E+2", 100), ("1E-40", 0)]
        {
            assert_eq!(dec(value).to_i64_rounded(), Some(rounded), "{value}");
        }
        assert_eq!(dec("-9223372036854775808").to_i64_rounded(), Some(i64::MIN));
        assert_eq!(dec("9223372036854775807.5").to_i64_rounded(), None);
        assert_eq!(dec("1E+20").to_i64_rounded(), None);
        assert_eq!(dec("NaN").to_i64_rounded(), None);
        assert_eq!(dec("-Infinity").to_i64_rounded(), None);
    }

    #[test]
    fn floors_and_ceils_to_exponent_0() {
        let floor = |value: &str| text(dec(value).to_integral(false));
        let ceil = |value: &str| text(dec(value).to_integral(true));
        assert_eq!((floor("10.5"), ceil("10.5")), ("10".to_owned(), "11".to_owned()));
        assert_eq!((floor("-2.5"), ceil("-2.5")), ("-3".to_owned(), "-2".to_owned()));
        assert_eq!((floor("-0.5"), ceil("-0.5")), ("-1".to_owned(), "-0".to_owned()));
        assert_eq!((floor("1E-6176"), ceil("-1E-6176")), ("0".to_owned(), "-0".to_owned()));
        assert_eq!(floor("1E+2"), "100");
        assert_eq!(ceil("9999999999999999999999999999999999E-1"), "1000000000000000000000000000000000");
        assert_eq!(floor("1E+34"), "NaN");
        assert_eq!(ceil("Infinity"), "NaN");
    }

    #[test]
    fn remainders_keep_the_dividends_sign_at_the_smaller_exponent() {
        let remainder = |a: &str, b: &str| text(dec(a).remainder(dec(b)));
        assert_eq!(remainder("10.5", "4"), "2.5");
        assert_eq!(remainder("-7", "2.5"), "-2.0");
        assert_eq!(remainder("5.00", "0.3"), "0.20");
        assert_eq!(remainder("-6", "3"), "-0");
        assert_eq!(remainder("1E+2", "3E+1"), "1E+1");
        assert_eq!(remainder("1E+6000", "7"), "1");
        assert_eq!(remainder("1E+6144", "1E-6176"), "0E-6176");
        assert_eq!(remainder("1E-6000", "1E+6000"), "1E-6000");
        assert_eq!(remainder("0E+5", "3"), "0");
        assert_eq!(remainder("-0E-5", "Infinity"), "-0.00000");
        assert_eq!(remainder("Infinity", "2"), "NaN");
        assert_eq!(remainder("5", "NaN"), "NaN");
    }

    #[test]
    fn integers() {
        assert_eq!(dec("1.000").to_i64_exact(), Some(1));
        assert_eq!(dec("1.5").to_i64_exact(), None);
        assert_eq!(dec("-9223372036854775808").to_i64_exact(), Some(i64::MIN));
        assert_eq!(dec("9223372036854775808").to_i64_exact(), None);
        assert!(dec("12E+3").is_integer());
        assert!(!dec("0.5").is_integer());
    }
}
