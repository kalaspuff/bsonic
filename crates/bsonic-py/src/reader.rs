//! A minimal BSON reader for the hot paths of the model plans: it walks the elements of a
//! document without allocating, checking every length against the buffer, and hands each
//! element's type, key and value bytes to the caller.
//!
//! The `bson` crate's raw iterator validates UTF-8 as it goes, and CPython validates it again when
//! it creates the string; walking the bytes here does it once (docs/design/performance.md).

use std::fmt;

/// BSON element types.
pub const DOUBLE: u8 = 0x01;
pub const STRING: u8 = 0x02;
pub const DOCUMENT: u8 = 0x03;
pub const ARRAY: u8 = 0x04;
pub const BINARY: u8 = 0x05;
pub const UNDEFINED: u8 = 0x06;
pub const OBJECT_ID: u8 = 0x07;
pub const BOOLEAN: u8 = 0x08;
pub const DATETIME: u8 = 0x09;
pub const NULL: u8 = 0x0A;
pub const REGEX: u8 = 0x0B;
pub const DB_POINTER: u8 = 0x0C;
pub const JAVASCRIPT: u8 = 0x0D;
pub const SYMBOL: u8 = 0x0E;
pub const CODE_WITH_SCOPE: u8 = 0x0F;
pub const INT32: u8 = 0x10;
pub const TIMESTAMP: u8 = 0x11;
pub const INT64: u8 = 0x12;
pub const DECIMAL128: u8 = 0x13;
pub const MIN_KEY: u8 = 0xFF;
pub const MAX_KEY: u8 = 0x7F;

/// The name MongoDB's `$type` uses for a BSON type (`"string"`, `"int"`, ...), for messages.
pub fn type_name(tag: u8) -> &'static str {
    match tag {
        DOUBLE => "double",
        STRING => "string",
        DOCUMENT => "object",
        ARRAY => "array",
        BINARY => "binData",
        UNDEFINED => "undefined",
        OBJECT_ID => "objectId",
        BOOLEAN => "bool",
        DATETIME => "date",
        NULL => "null",
        REGEX => "regex",
        DB_POINTER => "dbPointer",
        JAVASCRIPT => "javascript",
        SYMBOL => "symbol",
        CODE_WITH_SCOPE => "javascriptWithScope",
        INT32 => "int",
        TIMESTAMP => "timestamp",
        INT64 => "long",
        DECIMAL128 => "decimal",
        MIN_KEY => "minKey",
        MAX_KEY => "maxKey",
        _ => "unknown",
    }
}

/// Bytes that are not valid BSON.
#[derive(Debug, Clone)]
pub struct Invalid(pub &'static str);

impl fmt::Display for Invalid {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}

pub type Read<T> = Result<T, Invalid>;

#[inline(always)]
pub fn i32_at(buf: &[u8], at: usize) -> Read<i32> {
    match buf.get(at..at + 4) {
        Some(bytes) => Ok(i32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]])),
        None => Err(Invalid("truncated")),
    }
}

/// The little-endian `i32` that `value` starts with (callers checked its length).
#[inline(always)]
pub fn i32_le(value: &[u8]) -> i32 {
    i32::from_le_bytes([value[0], value[1], value[2], value[3]])
}

/// The little-endian `i64` that `value` starts with (callers checked its length).
#[inline(always)]
pub fn i64_le(value: &[u8]) -> i64 {
    let mut bytes = [0u8; 8];
    bytes.copy_from_slice(&value[..8]);
    i64::from_le_bytes(bytes)
}

/// The little-endian `f64` that `value` starts with (callers checked its length).
#[inline(always)]
pub fn f64_le(value: &[u8]) -> f64 {
    f64::from_bits(i64_le(value) as u64)
}

/// Checks that `doc` is one whole document: its length prefix is its length, and it ends with 0.
pub fn check_document(doc: &[u8]) -> Read<()> {
    let length = i32_at(doc, 0)?;
    if length < 5 || length as usize != doc.len() {
        return Err(Invalid("a document's length does not match its bytes"));
    }
    if doc[doc.len() - 1] != 0 {
        return Err(Invalid("a document is not terminated"));
    }
    Ok(())
}

/// The text of a string value (its length prefix, the bytes, a 0), without the terminator.
#[inline(always)]
pub fn string_value(value: &[u8]) -> &[u8] {
    &value[4..value.len() - 1]
}

/// The subtype and data of a binary value. The old binary subtype (2) repeats the data's length
/// inside the data, which MongoDB's drivers check and strip, as this does.
#[inline(always)]
pub fn binary_value(value: &[u8]) -> Read<(u8, &[u8])> {
    let (subtype, data) = (value[4], &value[5..]);
    if subtype != 2 {
        return Ok((subtype, data));
    }
    match data.split_at_checked(4) {
        Some((length, inner)) if i32_at(length, 0)? as usize == inner.len() => Ok((subtype, inner)),
        _ => Err(Invalid("old binary data (subtype 2) whose inner length does not match its bytes")),
    }
}

/// One element of a document: its type, its key and its value's bytes.
#[derive(Clone, Copy)]
pub struct Element<'a> {
    pub tag: u8,
    pub key: &'a [u8],
    pub value: &'a [u8],
}

/// The elements of one document, in stored order.
pub struct Elements<'a> {
    buf: &'a [u8],
    pos: usize,
    end: usize,
}

impl<'a> Elements<'a> {
    /// The elements of `doc`, a whole document (see [`check_document`]; embedded documents and
    /// arrays that [`Elements::next`] returns are whole documents).
    #[inline(always)]
    pub fn new(doc: &'a [u8]) -> Self {
        Self { buf: doc, pos: 4, end: doc.len().saturating_sub(1) }
    }

    /// The next element, or `None` at the end of the document.
    #[inline(always)]
    pub fn next(&mut self) -> Read<Option<Element<'a>>> {
        if self.pos >= self.end {
            return Ok(None);
        }
        let buf = self.buf;
        let tag = buf[self.pos];
        let key_start = self.pos + 1;
        let Some(nul) = buf[key_start..self.end].iter().position(|&byte| byte == 0) else {
            return Err(Invalid("a key is not terminated"));
        };
        let key = &buf[key_start..key_start + nul];
        let start = key_start + nul + 1;
        let length = value_len(tag, buf, start, self.end)?;
        let value = buf
            .get(start..start + length)
            .filter(|_| start + length <= self.end)
            .ok_or(Invalid("a value extends beyond its document"))?;
        self.pos = start + length;
        Ok(Some(Element { tag, key, value }))
    }
}

/// How many bytes the value of type `tag` at `at` takes (checked against `end`).
#[inline(always)]
fn value_len(tag: u8, buf: &[u8], at: usize, end: usize) -> Read<usize> {
    Ok(match tag {
        DOUBLE | DATETIME | INT64 | TIMESTAMP => 8,
        INT32 => 4,
        STRING | JAVASCRIPT | SYMBOL => {
            let length = i32_at(buf, at)?;
            if length < 1 {
                return Err(Invalid("a string has a negative length"));
            }
            let total = 4 + length as usize;
            if at + total > end || buf[at + total - 1] != 0 {
                return Err(Invalid("a string is not terminated"));
            }
            total
        }
        DOCUMENT | ARRAY | CODE_WITH_SCOPE => {
            let length = i32_at(buf, at)?;
            if length < 5 || at + length as usize > end || buf[at + length as usize - 1] != 0 {
                return Err(Invalid("an embedded document has a wrong length"));
            }
            length as usize
        }
        BINARY => {
            let length = i32_at(buf, at)?;
            if length < 0 {
                return Err(Invalid("binary data has a negative length"));
            }
            5 + length as usize
        }
        OBJECT_ID => 12,
        BOOLEAN => 1,
        NULL | UNDEFINED | MIN_KEY | MAX_KEY => 0,
        DECIMAL128 => 16,
        REGEX => {
            let first = buf[at..end]
                .iter()
                .position(|&byte| byte == 0)
                .ok_or(Invalid("a regular expression is not terminated"))?;
            let second = buf[at + first + 1..end]
                .iter()
                .position(|&byte| byte == 0)
                .ok_or(Invalid("a regular expression is not terminated"))?;
            first + 1 + second + 1
        }
        DB_POINTER => {
            let length = i32_at(buf, at)?;
            if length < 1 {
                return Err(Invalid("a DBPointer has a negative length"));
            }
            4 + length as usize + 12
        }
        _ => return Err(Invalid("an element has an unknown type")),
    })
}

/// How many levels below `doc`'s root its documents and arrays nest (`0` for a document of
/// plain values), counted as a server counts them: a code with scope is a level, and its scope
/// one more. It is walked without recursion so that a hostile document cannot overflow the
/// stack, and reading stops once it passes `limit`, saying `limit + 1`. Every embedded document
/// and array is checked as [`Elements::next`] checks the elements of `doc`.
pub fn depth(doc: &[u8], limit: usize) -> Read<usize> {
    // Each document being read, with how many levels below the root it stands.
    let mut levels = vec![(Elements::new(doc), 0)];
    let mut deepest = 0;
    while let Some((elements, at)) = levels.last_mut() {
        let at = *at;
        let Some(element) = elements.next()? else {
            levels.pop();
            continue;
        };
        let (inner, below) = match element.tag {
            DOCUMENT | ARRAY => (element.value, at + 1),
            CODE_WITH_SCOPE => {
                // The total length, the code (a string), then the scope (a document).
                let code = i32_at(element.value, 4)?;
                let scope = usize::try_from(code).ok().and_then(|code| element.value.get(8 + code..));
                (scope.ok_or(Invalid("a code with scope has a wrong length"))?, at + 2)
            }
            _ => continue,
        };
        check_document(inner)?;
        if below > limit {
            return Ok(limit + 1);
        }
        levels.push((Elements::new(inner), below));
        deepest = deepest.max(below);
    }
    Ok(deepest)
}

/// The fewest bytes of a document that nests `levels` levels below its root: each level takes
/// a length, a type, an empty key and an end, and the innermost document is empty.
pub fn least_bytes(levels: usize) -> usize {
    7 * levels + 5
}

/// Finds the value of `key` among the top-level elements of `doc`.
pub fn find<'a>(doc: &'a [u8], key: &[u8]) -> Read<Option<Element<'a>>> {
    let mut elements = Elements::new(doc);
    while let Some(element) = elements.next()? {
        if element.key == key {
            return Ok(Some(element));
        }
    }
    Ok(None)
}
