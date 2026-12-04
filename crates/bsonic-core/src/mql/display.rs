//! Values written the way MongoDB writes them into error messages (`BSONElement::toString`).

use std::fmt::Write;

use super::decimal::Dec;
use super::value::{Arr, Doc, Value};

/// How much of a long value to write: MongoDB shortens strings, code and binary data unless it
/// writes them in full.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Length {
    /// Shortened, as `toString()` does by default.
    Short,
    /// In full.
    Full,
}

/// `{ a: 1, b: "x" }`.
pub fn document(document: Doc<'_>, length: Length) -> String {
    let mut out = String::new();
    write_document(&mut out, document, length);
    out
}

/// A value without a field name.
pub fn value(value: Value<'_>, length: Length) -> String {
    let mut out = String::new();
    write_value(&mut out, value, length);
    out
}

/// `name: value`.
pub fn element(name: &str, value: Value<'_>, length: Length) -> String {
    let mut out = String::new();
    out.push_str(name);
    out.push_str(": ");
    write_value(&mut out, value, length);
    out
}

fn write_document(out: &mut String, document: Doc<'_>, length: Length) {
    if document.is_empty() {
        out.push_str("{}");
        return;
    }
    out.push_str("{ ");
    for (index, (key, value)) in document.iter().enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        out.push_str(key);
        out.push_str(": ");
        write_value(out, value, length);
    }
    out.push_str(" }");
}

fn write_array(out: &mut String, array: Arr<'_>, length: Length) {
    if array.is_empty() {
        out.push_str("[]");
        return;
    }
    out.push_str("[ ");
    for (index, value) in array.iter().enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        write_value(out, value, length);
    }
    out.push_str(" ]");
}

fn write_value(out: &mut String, value: Value<'_>, length: Length) {
    match value {
        Value::Document(document) => write_document(out, document, length),
        Value::Array(array) => write_array(out, array, length),
        Value::DateTime(millis) => {
            let _ = write!(out, "new Date({millis})");
        }
        Value::Regex(pattern, options) => {
            let _ = write!(out, "/{pattern}/{options}");
        }
        Value::Double(number) => out.push_str(&double(number)),
        Value::Int64(number) => {
            let _ = write!(out, "{number}");
        }
        Value::Int32(number) => {
            let _ = write!(out, "{number}");
        }
        Value::Decimal128(number) => out.push_str(&decimal_string(Dec::from(number))),
        Value::Boolean(flag) => out.push_str(if flag { "true" } else { "false" }),
        Value::Undefined => out.push_str("undefined"),
        Value::Null => out.push_str("null"),
        Value::MaxKey => out.push_str("MaxKey"),
        Value::MinKey => out.push_str("MinKey"),
        Value::JavaScriptCodeWithScope(code, scope) => {
            let _ = write!(out, "CodeWScope( {code}, {})", document(scope, Length::Short));
        }
        Value::JavaScriptCode(code) => {
            // `valuestrsize()` counts the terminating NUL.
            if length == Length::Short && code.len() + 1 > 80 {
                out.push_str(truncate(code, 70));
                out.push_str("...");
            } else {
                out.push_str(code);
            }
        }
        Value::String(text) | Value::Symbol(text) => {
            out.push('"');
            if length == Length::Short && text.len() + 1 > 160 {
                out.push_str(truncate(text, 150));
                out.push_str("...\"");
            } else {
                out.push_str(text);
                out.push('"');
            }
        }
        Value::DbPointer(_) => out.push_str("DBRef(...)"),
        Value::ObjectId(id) => {
            let _ = write!(out, "ObjectId('{}')", id.to_hex());
        }
        Value::Binary(subtype, bytes) => {
            if subtype == 4 && bytes.len() == 16 {
                let hex = hex_lower(bytes);
                let _ = write!(
                    out,
                    "UUID(\"{}-{}-{}-{}-{}\")",
                    &hex[0..8],
                    &hex[8..12],
                    &hex[12..16],
                    &hex[16..20],
                    &hex[20..32]
                );
            } else {
                let _ = write!(out, "BinData({subtype}, ");
                if length == Length::Short && bytes.len() > 80 {
                    out.push_str(&hex_upper(&bytes[..70]));
                    out.push_str("...)");
                } else {
                    out.push_str(&hex_upper(bytes));
                    out.push(')');
                }
            }
        }
        Value::Timestamp(timestamp) => {
            let _ = write!(out, "Timestamp({}, {})", timestamp.time, timestamp.increment);
        }
    }
}

/// A value as the documents of a pipeline write it (`Value::toString`, `Document::toString`):
/// `{a: 1, b: "x"}`, without the spaces of BSON's form, and `MISSING` for no value.
pub fn pipeline_value(value: Option<Value<'_>>) -> String {
    let mut out = String::new();
    match value {
        None => out.push_str("MISSING"),
        Some(value) => write_pipeline_value(&mut out, value),
    }
    out
}

fn write_pipeline_value(out: &mut String, value: Value<'_>) {
    match value {
        Value::Document(document) => {
            if document.is_empty() {
                out.push_str("{}");
                return;
            }
            let mut prefix = "{";
            for (name, value) in document.iter() {
                let _ = write!(out, "{prefix}{name}: ");
                write_pipeline_value(out, value);
                prefix = ", ";
            }
            out.push('}');
        }
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push_str(", ");
                }
                write_pipeline_value(out, item);
            }
            out.push(']');
        }
        Value::String(text) => {
            let _ = write!(out, "\"{text}\"");
        }
        Value::Symbol(text) => {
            let _ = write!(out, "Symbol(\"{text}\")");
        }
        Value::JavaScriptCode(code) => {
            let _ = write!(out, "Code(\"{code}\")");
        }
        Value::Double(number) => out.push_str(&printf_g(number, 6)),
        Value::ObjectId(id) => out.push_str(&id.to_hex()),
        Value::DateTime(millis) => {
            let time = bson::DateTime::from_millis(millis);
            match time.try_to_rfc3339_string() {
                Ok(text) => out.push_str(text.get(..19).unwrap_or(&text)),
                Err(_) => {
                    let _ = write!(out, "{millis}");
                }
            }
        }
        Value::Binary(subtype, bytes) => {
            let _ = write!(out, "BinData({subtype}, \"{}\")", hex_upper(bytes));
        }
        other => write_value(out, other, Length::Full),
    }
}

/// The first bytes of a string, as many as `limit` allows (MongoDB cuts bytes; this cuts at a
/// character boundary at or before the limit).
fn truncate(text: &str, limit: usize) -> &str {
    let mut end = limit.min(text.len());
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn hex_upper(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02X}")).collect()
}

/// A double as MongoDB writes it (`appendDoubleNice`): `printf("%.16g")`, then `.0` when the
/// text has no `.`, `E` or `N`.
pub fn double(number: f64) -> String {
    let mut text = printf_g(number, 16);
    if !text.contains('.') && !text.contains('E') && !text.contains('N') {
        text.push_str(".0");
    }
    text
}

/// C's `%.<precision>g`.
pub fn printf_g(number: f64, precision: usize) -> String {
    if number.is_nan() {
        return if number.is_sign_negative() { "-nan".to_owned() } else { "nan".to_owned() };
    }
    if number.is_infinite() {
        return if number < 0.0 { "-inf".to_owned() } else { "inf".to_owned() };
    }
    let precision = precision.max(1);
    if number == 0.0 {
        return if number.is_sign_negative() { "-0".to_owned() } else { "0".to_owned() };
    }
    // Round to `precision` significant digits in scientific notation to find the exponent.
    let scientific = format!("{:.*e}", precision - 1, number);
    let (mantissa, exponent) = scientific.split_once('e').unwrap_or((&scientific, "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    if exponent < -4 || exponent >= precision as i32 {
        let mantissa = strip_zeros(mantissa);
        let sign = if exponent < 0 { '-' } else { '+' };
        format!("{mantissa}e{sign}{:02}", exponent.unsigned_abs())
    } else {
        let decimals = (precision as i32 - 1 - exponent).max(0) as usize;
        strip_zeros(&format!("{number:.decimals$}")).to_owned()
    }
}

fn strip_zeros(text: &str) -> &str {
    if text.contains('.') { text.trim_end_matches('0').trim_end_matches('.') } else { text }
}

/// A decimal128 as MongoDB writes it (`Decimal128::toString`).
pub fn decimal_string(value: Dec) -> String {
    bson::Decimal128::from(value).to_string()
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    #[test]
    fn doubles_as_mongodb_writes_them() {
        assert_eq!(double(1.0), "1.0");
        assert_eq!(double(1.5), "1.5");
        assert_eq!(double(0.1), "0.1");
        assert_eq!(double(1e20), "1e+20.0");
        assert_eq!(double(1e-5), "1e-05.0");
        assert_eq!(double(f64::INFINITY), "inf.0");
        assert_eq!(double(f64::NAN), "nan.0");
        assert_eq!(double(123456789012345680.0), "1.234567890123457e+17");
        assert_eq!(double(-2.5), "-2.5");
    }

    #[test]
    fn documents_as_mongodb_writes_them() {
        let doc = doc! {"_id": 1, "a": "x", "b": [1, {"c": Bson::Null}], "d": {}};
        assert_eq!(document(Doc::Owned(&doc), Length::Short), r#"{ _id: 1, a: "x", b: [ 1, { c: null } ], d: {} }"#);
    }
}
