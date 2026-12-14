//! What values take: as MongoDB counts them against its memory limits, as the engine holds them
//! ([`super::budget`]), and as BSON.

use super::budget::VALUE_BYTES;
use super::document::{Fields, Val};
use super::value::{Arr, Doc, Value};

/// What a value holds: the values it is made of (itself, and every value it nests) and the bytes
/// of their data (strings, binary data, field names, ...).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Size {
    /// The values, the value itself included.
    pub values: usize,
    /// The bytes of their data.
    pub data: usize,
}

impl Size {
    /// About what a server counts of the value (`Value::getApproximateSize`): 16 bytes a value,
    /// and its data.
    pub fn approximate(self) -> usize {
        self.data.saturating_add(self.values.saturating_mul(16))
    }

    /// What the engine holds of a copy of the value ([`super::budget`]): [`VALUE_BYTES`] a value
    /// (a `Bson` and its place in a document or an array), and its data.
    pub fn footprint(self) -> usize {
        self.data.saturating_add(self.values.saturating_mul(VALUE_BYTES))
    }

    fn add(&mut self, other: Size) {
        self.values = self.values.saturating_add(other.values);
        self.data = self.data.saturating_add(other.data);
    }
}

/// What `value` holds. Every kind of value is named, so that none that holds data of any size
/// counts as one value alone.
pub fn of(value: Value<'_>) -> Size {
    let mut size = Size { values: 1, data: 0 };
    match value {
        Value::String(text) | Value::Symbol(text) | Value::JavaScriptCode(text) => size.data = text.len(),
        Value::Binary(_, bytes) => size.data = bytes.len(),
        Value::Regex(pattern, options) => size.data = pattern.len() + options.len(),
        Value::JavaScriptCodeWithScope(code, scope) => {
            size.data = code.len();
            size.add(of_fields(scope));
        }
        Value::DbPointer(pointer) => size.data = pointer.bytes().len(),
        Value::Document(document) => size.add(of_fields(document)),
        Value::Array(items) => {
            for item in items.iter() {
                size.add(of(item));
            }
        }
        Value::Double(_)
        | Value::Boolean(_)
        | Value::Null
        | Value::Int32(_)
        | Value::Int64(_)
        | Value::Timestamp(_)
        | Value::ObjectId(_)
        | Value::DateTime(_)
        | Value::Decimal128(_)
        | Value::Undefined
        | Value::MaxKey
        | Value::MinKey => {}
    }
    size
}

/// What the fields of a document hold (their names, and their values as [`of`] counts them),
/// without the document itself.
pub fn of_fields(document: Doc<'_>) -> Size {
    let mut size = Size::default();
    for (name, value) in document.iter() {
        size.data = size.data.saturating_add(name.len());
        size.add(of(value));
    }
    size
}

/// [`of`] a value of a document a stage built.
pub fn of_val(value: &Val) -> Size {
    of(value.as_value())
}

/// [`of`] a document a stage built.
pub fn of_document(fields: &Fields) -> Size {
    of(Value::Document(Doc::Fields(fields)))
}

/// The bytes of a document as BSON, as a server stores it or writes it into a reply.
pub fn bson_document(document: Doc<'_>) -> usize {
    match document {
        Doc::Raw(raw) => raw.as_bytes().len(),
        other => 5 + other.iter().map(|(name, value)| element(name.len(), value)).sum::<usize>(),
    }
}

/// The bytes of an element of a document as BSON: its type, its name and its NUL, and its value.
fn element(name: usize, value: Value<'_>) -> usize {
    2 + name + bson(value)
}

/// The bytes of a value as BSON, without the type and the name of its element.
pub fn bson(value: Value<'_>) -> usize {
    match value {
        Value::Double(_) | Value::DateTime(_) | Value::Timestamp(_) | Value::Int64(_) => 8,
        Value::String(text) | Value::Symbol(text) | Value::JavaScriptCode(text) => 5 + text.len(),
        Value::Document(document) => bson_document(document),
        Value::Array(Arr::Raw(raw)) => raw.as_bytes().len(),
        Value::Array(items) => {
            5 + items.iter().enumerate().map(|(index, item)| element(digits(index), item)).sum::<usize>()
        }
        // The old binary subtype repeats the length of its bytes.
        Value::Binary(subtype, bytes) => 5 + bytes.len() + if subtype == 2 { 4 } else { 0 },
        Value::Undefined | Value::Null | Value::MinKey | Value::MaxKey => 0,
        Value::ObjectId(_) => 12,
        Value::Boolean(_) => 1,
        Value::Regex(pattern, options) => pattern.len() + options.len() + 2,
        Value::DbPointer(pointer) => pointer.bytes().len(),
        Value::JavaScriptCodeWithScope(code, scope) => 4 + 5 + code.len() + bson_document(scope),
        Value::Int32(_) => 4,
        Value::Decimal128(_) => 16,
    }
}

/// The digits of a position in an array, its name in BSON.
fn digits(index: usize) -> usize {
    index.checked_ilog10().map_or(1, |log| log as usize + 1)
}

/// What MongoDB 8.0's slot-based engine counts of a value it adds to an array or a set
/// (`sbe::value::getApproximateSize`): its tag and its 8 bytes, and the bytes of what a string,
/// a document or an array, binary data and other values that do not fit in 8 bytes hold, as BSON.
/// Exact for the values of stored documents and for strings; about the same for documents an
/// expression built, which the engine holds in a form of its own.
pub fn slots(value: Value<'_>) -> usize {
    9 + match value {
        Value::Double(_)
        | Value::DateTime(_)
        | Value::Timestamp(_)
        | Value::Int64(_)
        | Value::Int32(_)
        | Value::Boolean(_)
        | Value::Undefined
        | Value::Null
        | Value::MinKey
        | Value::MaxKey => 0,
        other => bson(other),
    }
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    #[test]
    fn documents_are_counted_as_their_bson() {
        let document = doc! {
            "a": 1, "b": "text", "c": [1, "x", {"d": Bson::Null}], "e": 1.5_f64, "f": i64::MAX,
            "g": bson::Binary { subtype: bson::spec::BinarySubtype::Generic, bytes: vec![1, 2, 3] },
            "h": bson::Regex { pattern: bson::cstr!("a.c").into(), options: bson::cstr!("i").into() }, "i": true,
            "j": bson::oid::ObjectId::new(), "k": Bson::MaxKey, "l": (0..12).collect::<Vec<i32>>(),
        };
        let bytes = document.to_vec().unwrap();
        assert_eq!(bson_document(Doc::Owned(&document)), bytes.len());
        let raw = bson::RawDocumentBuf::from_bytes(bytes).unwrap();
        assert_eq!(bson_document(Doc::Raw(&raw)), raw.as_bytes().len());
        let fields = Fields::from(document.clone());
        assert_eq!(bson_document(Doc::Fields(&fields)), raw.as_bytes().len());
    }

    #[test]
    fn values_and_data_are_counted_once_each() {
        let value = Bson::Document(doc! {"ab": "xyz", "c": [1, 2]});
        // The document, "xyz", the array and its two elements; "ab", "c" and "xyz".
        assert_eq!(of(Value::from(&value)), Size { values: 5, data: 6 });
        assert_eq!(of(Value::from(&value)).approximate(), 6 + 5 * 16);
        assert_eq!(of(Value::from(&value)).footprint(), 6 + 5 * VALUE_BYTES);
        assert_eq!(slots(Value::String("x".repeat(1_000_000).as_str())), 1_000_014);
    }
}
