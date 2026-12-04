//! A view of BSON values that reads owned documents ([`bson::Document`]) and raw ones
//! ([`bson::RawDocument`]) alike, so that the engine evaluates either without converting.

use bson::oid::ObjectId;
use bson::raw::{RawArray, RawBsonRef, RawDocument};
use bson::spec::ElementType;
use bson::{Bson, Decimal128, Document, Timestamp};

use super::document::{Fields, Val};

/// A borrowed BSON value.
#[derive(Clone, Copy, Debug)]
pub enum Value<'a> {
    /// `double`
    Double(f64),
    /// `string`
    String(&'a str),
    /// `object`
    Document(Doc<'a>),
    /// `array`
    Array(Arr<'a>),
    /// `binData`: the subtype and the bytes.
    Binary(u8, &'a [u8]),
    /// `undefined` (deprecated)
    Undefined,
    /// `objectId`
    ObjectId(ObjectId),
    /// `bool`
    Boolean(bool),
    /// `date`: milliseconds since the Unix epoch.
    DateTime(i64),
    /// `null`
    Null,
    /// `regex`: the pattern and the options.
    Regex(&'a str, &'a str),
    /// `dbPointer` (deprecated), compared by its bytes.
    DbPointer(DbPointerRef<'a>),
    /// `javascript`
    JavaScriptCode(&'a str),
    /// `symbol` (deprecated)
    Symbol(&'a str),
    /// `javascriptWithScope` (deprecated)
    JavaScriptCodeWithScope(&'a str, Doc<'a>),
    /// `int`
    Int32(i32),
    /// `timestamp`
    Timestamp(Timestamp),
    /// `long`
    Int64(i64),
    /// `decimal`
    Decimal128(Decimal128),
    /// `minKey`
    MinKey,
    /// `maxKey`
    MaxKey,
}

/// A `dbPointer`, which the `bson` crate keeps opaque.
#[derive(Clone, Copy, Debug)]
pub enum DbPointerRef<'a> {
    /// From an owned value.
    Owned(&'a bson::DbPointer),
    /// From raw bytes.
    Raw(bson::raw::RawDbPointerRef<'a>),
}

impl DbPointerRef<'_> {
    /// The value's BSON bytes (string length, namespace, NUL, ObjectId).
    pub fn bytes(&self) -> Vec<u8> {
        let value = match self {
            Self::Owned(pointer) => Bson::DbPointer((*pointer).clone()),
            Self::Raw(pointer) => Bson::try_from(RawBsonRef::DbPointer(*pointer)).unwrap_or(Bson::Null),
        };
        let mut document = Document::new();
        document.insert("", value);
        // A document of one element with an empty key: 4 bytes of length, the type, the key's NUL,
        // the value, and the closing NUL.
        document.to_vec().map(|bytes| bytes[6..bytes.len() - 1].to_vec()).unwrap_or_default()
    }
}

/// A borrowed document.
#[derive(Clone, Copy, Debug)]
pub enum Doc<'a> {
    /// An owned document.
    Owned(&'a Document),
    /// A raw document.
    Raw(&'a RawDocument),
    /// A document an aggregation stage changed (its removed fields are not read).
    Fields(&'a Fields),
}

/// A borrowed array.
#[derive(Clone, Copy, Debug)]
pub enum Arr<'a> {
    /// An owned array. The `Vec` rather than its slice: two empty slices may share an address,
    /// and the address tells the arrays of a document apart (sorts refuse two of them).
    Owned(&'a Vec<Bson>),
    /// A raw array.
    Raw(&'a RawArray),
    /// An array of an aggregation stage's values (the `Vec`, as for owned arrays).
    Vals(&'a Vec<Val>),
}

impl<'a> From<&'a Bson> for Value<'a> {
    fn from(value: &'a Bson) -> Self {
        match value {
            Bson::Double(number) => Value::Double(*number),
            Bson::String(text) => Value::String(text),
            Bson::Array(array) => Value::Array(Arr::Owned(array)),
            Bson::Document(document) => Value::Document(Doc::Owned(document)),
            Bson::Boolean(flag) => Value::Boolean(*flag),
            Bson::Null => Value::Null,
            Bson::RegularExpression(regex) => Value::Regex(regex.pattern.as_str(), regex.options.as_str()),
            Bson::JavaScriptCode(code) => Value::JavaScriptCode(code),
            Bson::JavaScriptCodeWithScope(code) => Value::JavaScriptCodeWithScope(&code.code, Doc::Owned(&code.scope)),
            Bson::Int32(number) => Value::Int32(*number),
            Bson::Int64(number) => Value::Int64(*number),
            Bson::Timestamp(timestamp) => Value::Timestamp(*timestamp),
            Bson::Binary(binary) => Value::Binary(u8::from(binary.subtype), &binary.bytes),
            Bson::ObjectId(id) => Value::ObjectId(*id),
            Bson::DateTime(date) => Value::DateTime(date.timestamp_millis()),
            Bson::Symbol(symbol) => Value::Symbol(symbol),
            Bson::Decimal128(number) => Value::Decimal128(*number),
            Bson::Undefined => Value::Undefined,
            Bson::MaxKey => Value::MaxKey,
            Bson::MinKey => Value::MinKey,
            Bson::DbPointer(pointer) => Value::DbPointer(DbPointerRef::Owned(pointer)),
        }
    }
}

impl<'a> From<RawBsonRef<'a>> for Value<'a> {
    fn from(value: RawBsonRef<'a>) -> Self {
        match value {
            RawBsonRef::Double(number) => Value::Double(number),
            RawBsonRef::String(text) => Value::String(text),
            RawBsonRef::Array(array) => Value::Array(Arr::Raw(array)),
            RawBsonRef::Document(document) => Value::Document(Doc::Raw(document)),
            RawBsonRef::Boolean(flag) => Value::Boolean(flag),
            RawBsonRef::Null => Value::Null,
            RawBsonRef::RegularExpression(regex) => Value::Regex(regex.pattern.as_str(), regex.options.as_str()),
            RawBsonRef::JavaScriptCode(code) => Value::JavaScriptCode(code),
            RawBsonRef::JavaScriptCodeWithScope(code) => {
                Value::JavaScriptCodeWithScope(code.code, Doc::Raw(code.scope))
            }
            RawBsonRef::Int32(number) => Value::Int32(number),
            RawBsonRef::Int64(number) => Value::Int64(number),
            RawBsonRef::Timestamp(timestamp) => Value::Timestamp(timestamp),
            RawBsonRef::Binary(binary) => Value::Binary(u8::from(binary.subtype), binary.bytes),
            RawBsonRef::ObjectId(id) => Value::ObjectId(id),
            RawBsonRef::DateTime(date) => Value::DateTime(date.timestamp_millis()),
            RawBsonRef::Symbol(symbol) => Value::Symbol(symbol),
            RawBsonRef::Decimal128(number) => Value::Decimal128(number),
            RawBsonRef::Undefined => Value::Undefined,
            RawBsonRef::MaxKey => Value::MaxKey,
            RawBsonRef::MinKey => Value::MinKey,
            RawBsonRef::DbPointer(pointer) => Value::DbPointer(DbPointerRef::Raw(pointer)),
        }
    }
}

impl<'a> From<&'a Document> for Doc<'a> {
    fn from(document: &'a Document) -> Self {
        Doc::Owned(document)
    }
}

impl<'a> From<&'a RawDocument> for Doc<'a> {
    fn from(document: &'a RawDocument) -> Self {
        Doc::Raw(document)
    }
}

impl<'a> Value<'a> {
    /// The BSON type.
    pub fn element_type(&self) -> ElementType {
        match self {
            Value::Double(_) => ElementType::Double,
            Value::String(_) => ElementType::String,
            Value::Document(_) => ElementType::EmbeddedDocument,
            Value::Array(_) => ElementType::Array,
            Value::Binary(..) => ElementType::Binary,
            Value::Undefined => ElementType::Undefined,
            Value::ObjectId(_) => ElementType::ObjectId,
            Value::Boolean(_) => ElementType::Boolean,
            Value::DateTime(_) => ElementType::DateTime,
            Value::Null => ElementType::Null,
            Value::Regex(..) => ElementType::RegularExpression,
            Value::DbPointer(_) => ElementType::DbPointer,
            Value::JavaScriptCode(_) => ElementType::JavaScriptCode,
            Value::Symbol(_) => ElementType::Symbol,
            Value::JavaScriptCodeWithScope(..) => ElementType::JavaScriptCodeWithScope,
            Value::Int32(_) => ElementType::Int32,
            Value::Timestamp(_) => ElementType::Timestamp,
            Value::Int64(_) => ElementType::Int64,
            Value::Decimal128(_) => ElementType::Decimal128,
            Value::MinKey => ElementType::MinKey,
            Value::MaxKey => ElementType::MaxKey,
        }
    }

    /// The value as an owned [`Bson`].
    pub fn to_bson(&self) -> Bson {
        match *self {
            Value::Double(number) => Bson::Double(number),
            Value::String(text) => Bson::String(text.to_owned()),
            Value::Document(document) => Bson::Document(document.to_document()),
            Value::Array(array) => Bson::Array(array.iter().map(|value| value.to_bson()).collect()),
            Value::Binary(subtype, bytes) => {
                Bson::Binary(bson::Binary { subtype: subtype.into(), bytes: bytes.to_vec() })
            }
            Value::Undefined => Bson::Undefined,
            Value::ObjectId(id) => Bson::ObjectId(id),
            Value::Boolean(flag) => Bson::Boolean(flag),
            Value::DateTime(millis) => Bson::DateTime(bson::DateTime::from_millis(millis)),
            Value::Null => Bson::Null,
            Value::Regex(pattern, options) => {
                let regex = bson::Regex::from_strings(pattern, options);
                regex.map(Bson::RegularExpression).unwrap_or(Bson::Null)
            }
            Value::DbPointer(DbPointerRef::Owned(pointer)) => Bson::DbPointer(pointer.clone()),
            Value::DbPointer(DbPointerRef::Raw(pointer)) => {
                Bson::try_from(RawBsonRef::DbPointer(pointer)).unwrap_or(Bson::Null)
            }
            Value::JavaScriptCode(code) => Bson::JavaScriptCode(code.to_owned()),
            Value::Symbol(symbol) => Bson::Symbol(symbol.to_owned()),
            Value::JavaScriptCodeWithScope(code, scope) => {
                Bson::JavaScriptCodeWithScope(bson::JavaScriptCodeWithScope {
                    code: code.to_owned(),
                    scope: scope.to_document(),
                })
            }
            Value::Int32(number) => Bson::Int32(number),
            Value::Timestamp(timestamp) => Bson::Timestamp(timestamp),
            Value::Int64(number) => Bson::Int64(number),
            Value::Decimal128(number) => Bson::Decimal128(number),
            Value::MinKey => Bson::MinKey,
            Value::MaxKey => Bson::MaxKey,
        }
    }

    /// Whether the value is a number (`int`, `long`, `double` or `decimal`).
    pub fn is_number(&self) -> bool {
        matches!(self, Value::Double(_) | Value::Int32(_) | Value::Int64(_) | Value::Decimal128(_))
    }

    /// The document, if the value is one.
    pub fn as_document(&self) -> Option<Doc<'a>> {
        match self {
            Value::Document(document) => Some(*document),
            _ => None,
        }
    }

    /// The array, if the value is one.
    pub fn as_array(&self) -> Option<Arr<'a>> {
        match self {
            Value::Array(array) => Some(*array),
            _ => None,
        }
    }

    /// The value as a `bool`, by MongoDB's rules for aggregation expressions: false, null,
    /// undefined, a missing value and zero of any numeric type are false, everything else is true.
    pub fn truthy(&self) -> bool {
        match *self {
            Value::Boolean(flag) => flag,
            Value::Null | Value::Undefined => false,
            Value::Int32(number) => number != 0,
            Value::Int64(number) => number != 0,
            Value::Double(number) => number != 0.0,
            Value::Decimal128(number) => !crate::mql::decimal::Dec::from(number).is_zero(),
            _ => true,
        }
    }
}

/// Builds a [`bson::Regex`] without the `bson` crate's sorting of the options, which MongoDB
/// keeps as given.
trait RegexFromStrings: Sized {
    fn from_strings(pattern: &str, options: &str) -> Option<Self>;
}

impl RegexFromStrings for bson::Regex {
    fn from_strings(pattern: &str, options: &str) -> Option<Self> {
        Some(bson::Regex {
            pattern: bson::raw::CString::try_from(pattern).ok()?,
            options: bson::raw::CString::try_from(options).ok()?,
        })
    }
}

impl<'a> Doc<'a> {
    /// The value of a field.
    pub fn get(self, key: &str) -> Option<Value<'a>> {
        match self {
            Doc::Owned(document) => document.get(key).map(Value::from),
            Doc::Raw(document) => document
                .iter_elements()
                .map_while(Result::ok)
                .find(|element| element.key().as_str() == key)
                .and_then(|element| element.value().ok())
                .map(Value::from),
            Doc::Fields(fields) => fields.get(key).map(Value::from),
        }
    }

    /// The fields, in order.
    pub fn iter(self) -> DocIter<'a> {
        match self {
            Doc::Owned(document) => DocIter::Owned(document.iter()),
            Doc::Raw(document) => DocIter::Raw(document.iter_elements()),
            Doc::Fields(fields) => DocIter::Fields(fields.entries().iter()),
        }
    }

    /// Whether the document has no fields.
    pub fn is_empty(self) -> bool {
        match self {
            Doc::Owned(document) => document.is_empty(),
            Doc::Raw(document) => document.is_empty(),
            Doc::Fields(fields) => fields.is_empty(),
        }
    }

    /// The number of fields.
    pub fn len(self) -> usize {
        match self {
            Doc::Owned(document) => document.len(),
            Doc::Raw(_) => self.iter().count(),
            Doc::Fields(fields) => fields.len(),
        }
    }

    /// The first field.
    pub fn first(self) -> Option<(&'a str, Value<'a>)> {
        self.iter().next()
    }

    /// An owned copy.
    pub fn to_document(self) -> Document {
        match self {
            Doc::Owned(document) => document.clone(),
            Doc::Raw(_) => self.iter().map(|(key, value)| (key.to_owned(), value.to_bson())).collect(),
            Doc::Fields(fields) => fields.to_document(),
        }
    }
}

/// The fields of a [`Doc`].
pub enum DocIter<'a> {
    /// Of an owned document.
    Owned(bson::document::Iter<'a>),
    /// Of a raw document.
    Raw(bson::raw::RawIter<'a>),
    /// Of a document a stage changed.
    Fields(std::slice::Iter<'a, (String, Option<Val>)>),
}

impl<'a> Iterator for DocIter<'a> {
    type Item = (&'a str, Value<'a>);

    fn next(&mut self) -> Option<Self::Item> {
        match self {
            DocIter::Owned(iter) => iter.next().map(|(key, value)| (key.as_str(), Value::from(value))),
            DocIter::Raw(iter) => match iter.next()?.and_then(|element| Ok((element.key(), element.value()?))) {
                Ok((key, value)) => Some((key.as_str(), Value::from(value))),
                // A malformed document ends where it breaks: stored documents are validated when
                // they are written.
                Err(_) => None,
            },
            DocIter::Fields(iter) => {
                iter.find_map(|(key, value)| value.as_ref().map(|value| (key.as_str(), Value::from(value))))
            }
        }
    }
}

impl<'a> Arr<'a> {
    /// The elements, in order.
    pub fn iter(self) -> ArrIter<'a> {
        match self {
            Arr::Owned(array) => ArrIter::Owned(array.iter()),
            Arr::Raw(array) => ArrIter::Raw(array.into_iter()),
            Arr::Vals(items) => ArrIter::Vals(items.iter()),
        }
    }

    /// The element at an index.
    pub fn get(self, index: usize) -> Option<Value<'a>> {
        match self {
            Arr::Owned(array) => array.get(index).map(Value::from),
            Arr::Raw(array) => array.get(index).ok().flatten().map(Value::from),
            Arr::Vals(items) => items.get(index).map(Value::from),
        }
    }

    /// The number of elements.
    pub fn len(self) -> usize {
        match self {
            Arr::Owned(array) => array.len(),
            Arr::Raw(_) => self.iter().count(),
            Arr::Vals(items) => items.len(),
        }
    }

    /// Whether the array has no elements.
    pub fn is_empty(self) -> bool {
        match self {
            Arr::Owned(array) => array.is_empty(),
            Arr::Raw(array) => array.is_empty(),
            Arr::Vals(items) => items.is_empty(),
        }
    }
}

/// The elements of an [`Arr`].
pub enum ArrIter<'a> {
    /// Of an owned array.
    Owned(std::slice::Iter<'a, Bson>),
    /// Of a raw array.
    Raw(bson::raw::RawArrayIter<'a>),
    /// Of an array of a stage's values.
    Vals(std::slice::Iter<'a, Val>),
}

impl<'a> Iterator for ArrIter<'a> {
    type Item = Value<'a>;

    fn next(&mut self) -> Option<Self::Item> {
        match self {
            ArrIter::Owned(iter) => iter.next().map(Value::from),
            ArrIter::Raw(iter) => match iter.next()? {
                Ok(value) => Some(Value::from(value)),
                Err(_) => None,
            },
            ArrIter::Vals(iter) => iter.next().map(Value::from),
        }
    }
}

/// MongoDB's name of a BSON type, as `$type` takes it and as error messages give it.
pub fn type_name(element_type: ElementType) -> &'static str {
    match element_type {
        ElementType::Double => "double",
        ElementType::String => "string",
        ElementType::EmbeddedDocument => "object",
        ElementType::Array => "array",
        ElementType::Binary => "binData",
        ElementType::Undefined => "undefined",
        ElementType::ObjectId => "objectId",
        ElementType::Boolean => "bool",
        ElementType::DateTime => "date",
        ElementType::Null => "null",
        ElementType::RegularExpression => "regex",
        ElementType::DbPointer => "dbPointer",
        ElementType::JavaScriptCode => "javascript",
        ElementType::Symbol => "symbol",
        ElementType::JavaScriptCodeWithScope => "javascriptWithScope",
        ElementType::Int32 => "int",
        ElementType::Timestamp => "timestamp",
        ElementType::Int64 => "long",
        ElementType::Decimal128 => "decimal",
        ElementType::MinKey => "minKey",
        ElementType::MaxKey => "maxKey",
    }
}

/// The BSON type of a `$type` alias, such as `"string"`.
pub fn type_from_name(name: &str) -> Option<ElementType> {
    Some(match name {
        "double" => ElementType::Double,
        "string" => ElementType::String,
        "object" => ElementType::EmbeddedDocument,
        "array" => ElementType::Array,
        "binData" => ElementType::Binary,
        "undefined" => ElementType::Undefined,
        "objectId" => ElementType::ObjectId,
        "bool" => ElementType::Boolean,
        "date" => ElementType::DateTime,
        "null" => ElementType::Null,
        "regex" => ElementType::RegularExpression,
        "dbPointer" => ElementType::DbPointer,
        "javascript" => ElementType::JavaScriptCode,
        "symbol" => ElementType::Symbol,
        "javascriptWithScope" => ElementType::JavaScriptCodeWithScope,
        "int" => ElementType::Int32,
        "timestamp" => ElementType::Timestamp,
        "long" => ElementType::Int64,
        "decimal" => ElementType::Decimal128,
        "minKey" => ElementType::MinKey,
        "maxKey" => ElementType::MaxKey,
        _ => return None,
    })
}

/// The BSON type of a `$type` number, such as `2`.
pub fn type_from_number(number: i32) -> Option<ElementType> {
    Some(match number {
        1 => ElementType::Double,
        2 => ElementType::String,
        3 => ElementType::EmbeddedDocument,
        4 => ElementType::Array,
        5 => ElementType::Binary,
        6 => ElementType::Undefined,
        7 => ElementType::ObjectId,
        8 => ElementType::Boolean,
        9 => ElementType::DateTime,
        10 => ElementType::Null,
        11 => ElementType::RegularExpression,
        12 => ElementType::DbPointer,
        13 => ElementType::JavaScriptCode,
        14 => ElementType::Symbol,
        15 => ElementType::JavaScriptCodeWithScope,
        16 => ElementType::Int32,
        17 => ElementType::Timestamp,
        18 => ElementType::Int64,
        19 => ElementType::Decimal128,
        -1 => ElementType::MinKey,
        127 => ElementType::MaxKey,
        _ => return None,
    })
}

/// The rank of a type in MongoDB's comparison order (`canonicalizeBSONType`): values of
/// different ranks compare by rank, and all numbers share one.
pub fn canonical_rank(element_type: ElementType) -> i32 {
    match element_type {
        ElementType::MinKey => -1,
        ElementType::Undefined => 0,
        ElementType::Null => 5,
        ElementType::Double | ElementType::Int32 | ElementType::Int64 | ElementType::Decimal128 => 10,
        ElementType::String | ElementType::Symbol => 15,
        ElementType::EmbeddedDocument => 20,
        ElementType::Array => 25,
        ElementType::Binary => 30,
        ElementType::ObjectId => 35,
        ElementType::Boolean => 40,
        ElementType::DateTime => 45,
        ElementType::Timestamp => 47,
        ElementType::RegularExpression => 50,
        ElementType::DbPointer => 55,
        ElementType::JavaScriptCode => 60,
        ElementType::JavaScriptCodeWithScope => 65,
        ElementType::MaxKey => 127,
    }
}
