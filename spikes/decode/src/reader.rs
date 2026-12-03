//! A minimal BSON reader: walks the elements of a document without allocating, checking every
//! length against the buffer. Decoders get each element's type, key bytes and value bytes.

use pyo3::PyResult;
use pyo3::exceptions::PyValueError;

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

pub fn invalid(what: &str) -> pyo3::PyErr {
    PyValueError::new_err(format!("invalid BSON: {what}"))
}

#[inline(always)]
pub fn i32_at(buf: &[u8], at: usize) -> PyResult<i32> {
    match buf.get(at..at + 4) {
        Some(bytes) => Ok(i32::from_le_bytes(bytes.try_into().unwrap())),
        None => Err(invalid("truncated")),
    }
}

#[inline(always)]
pub fn i64_le(bytes: &[u8]) -> i64 {
    i64::from_le_bytes(bytes[..8].try_into().unwrap())
}

#[inline(always)]
pub fn f64_le(bytes: &[u8]) -> f64 {
    f64::from_le_bytes(bytes[..8].try_into().unwrap())
}

/// The bytes of the document that starts at `at` (its length prefix through its final 0).
#[inline]
pub fn document_at(buf: &[u8], at: usize) -> PyResult<&[u8]> {
    let len = i32_at(buf, at)?;
    if len < 5 {
        return Err(invalid("document too short"));
    }
    let doc = buf.get(at..at + len as usize).ok_or_else(|| invalid("document length beyond the buffer"))?;
    if doc[doc.len() - 1] != 0 {
        return Err(invalid("document not terminated"));
    }
    Ok(doc)
}

/// The text of a string value (`int32 length`, bytes, `0`), without its terminator.
#[inline(always)]
pub fn string_value(value: &[u8]) -> &[u8] {
    &value[4..value.len() - 1]
}

/// An element: its BSON type, its key and its value's bytes.
pub type Element<'a> = (u8, &'a [u8], &'a [u8]);

/// The elements of one document.
pub struct Elements<'a> {
    buf: &'a [u8],
    pos: usize,
    end: usize,
}

impl<'a> Elements<'a> {
    /// `doc` is a whole document, as returned by [`document_at`].
    #[inline(always)]
    pub fn new(doc: &'a [u8]) -> Self {
        Self { buf: doc, pos: 4, end: doc.len() - 1 }
    }

    /// Goes on at `pos` (from [`Elements::pos`]) in the same document.
    #[inline(always)]
    pub fn resume(doc: &'a [u8], pos: usize) -> Self {
        Self { buf: doc, pos, end: doc.len() - 1 }
    }

    /// Where the next element starts.
    #[inline(always)]
    pub fn pos(&self) -> usize {
        self.pos
    }

    /// The next element: its type, its key and its value's bytes.
    #[inline(always)]
    pub fn next(&mut self) -> PyResult<Option<Element<'a>>> {
        if self.pos >= self.end {
            return Ok(None);
        }
        let buf = self.buf;
        let kind = buf[self.pos];
        let key_start = self.pos + 1;
        let Some(nul) = buf[key_start..self.end].iter().position(|&b| b == 0) else {
            return Err(invalid("unterminated key"));
        };
        let key = &buf[key_start..key_start + nul];
        let start = key_start + nul + 1;
        let len = value_len(kind, buf, start, self.end)?;
        let value = buf
            .get(start..start + len)
            .filter(|_| start + len <= self.end)
            .ok_or_else(|| invalid("value beyond its document"))?;
        self.pos = start + len;
        Ok(Some((kind, key, value)))
    }
}

/// How many bytes the value of type `kind` at `at` takes.
#[inline(always)]
fn value_len(kind: u8, buf: &[u8], at: usize, end: usize) -> PyResult<usize> {
    Ok(match kind {
        DOUBLE | DATETIME | INT64 | TIMESTAMP => 8,
        INT32 => 4,
        STRING | JAVASCRIPT | SYMBOL => {
            let len = i32_at(buf, at)?;
            if len < 1 {
                return Err(invalid("bad string length"));
            }
            let total = 4 + len as usize;
            if at + total > end || buf[at + total - 1] != 0 {
                return Err(invalid("string not terminated"));
            }
            total
        }
        DOCUMENT | ARRAY | CODE_WITH_SCOPE => {
            let len = i32_at(buf, at)?;
            if len < 5 || at + len as usize > end || buf[at + len as usize - 1] != 0 {
                return Err(invalid("bad embedded document"));
            }
            len as usize
        }
        BINARY => {
            let len = i32_at(buf, at)?;
            if len < 0 {
                return Err(invalid("bad binary length"));
            }
            5 + len as usize
        }
        OBJECT_ID => 12,
        BOOLEAN => 1,
        NULL | UNDEFINED | MIN_KEY | MAX_KEY => 0,
        DECIMAL128 => 16,
        REGEX => {
            let first = buf[at..end].iter().position(|&b| b == 0).ok_or_else(|| invalid("bad regex"))?;
            let second = buf[at + first + 1..end].iter().position(|&b| b == 0).ok_or_else(|| invalid("bad regex"))?;
            first + 1 + second + 1
        }
        DB_POINTER => {
            let len = i32_at(buf, at)?;
            if len < 1 {
                return Err(invalid("bad dbpointer"));
            }
            4 + len as usize + 12
        }
        other => return Err(invalid(&format!("unknown element type 0x{other:02x}"))),
    })
}

/// The documents of a buffer: either documents one after another (`bson.encode` output joined,
/// as in an OP_MSG document sequence) or, with `array`, the elements of one BSON array (a
/// server reply's `firstBatch`/`nextBatch`).
pub fn documents(buf: &[u8], array: bool) -> PyResult<Vec<&[u8]>> {
    let mut docs = Vec::new();
    if array {
        let outer = document_at(buf, 0)?;
        let mut elements = Elements::new(outer);
        while let Some((kind, _, value)) = elements.next()? {
            if kind != DOCUMENT {
                return Err(invalid("a batch element is not a document"));
            }
            docs.push(value);
        }
    } else {
        let mut at = 0;
        while at < buf.len() {
            let doc = document_at(buf, at)?;
            at += doc.len();
            docs.push(doc);
        }
    }
    Ok(docs)
}
