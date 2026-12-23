//! BSON to Python and back, in Rust.
//!
//! Encoding writes a document straight into one buffer (lengths are patched once a document or
//! array is complete). Decoding reads the server's reply in place and builds Python objects; the
//! keys of a batch are created once and shared by its documents, which also saves Python from
//! hashing them again.
//!
//! The rest of the binding converts through this module's interface only: [`encode`],
//! [`decode_document`], [`decode_value`], and batches with [`BatchDecoder`] (in steps) or
//! [`decode_batch`] (at once), which [`locate`] prepares. How documents become Python objects
//! can change behind it (model instances built through a per-class plan, say) without touching
//! the client or the asyncio bridge.
//!
//! | BSON | Python |
//! | --- | --- |
//! | double | `float` |
//! | string, symbol | `str` |
//! | document | `dict` (any mapping when encoding) |
//! | array | `list` (`list` or `tuple` when encoding) |
//! | binary (subtype 0) | `bytes` (`bytes`, `bytearray` or `memoryview` when encoding) |
//! | binary (subtype 4) | `uuid.UUID` |
//! | binary (other subtypes) | `bsonic.Binary` |
//! | ObjectId | `bsonic.ObjectId` |
//! | boolean | `bool` |
//! | UTC datetime | `datetime.datetime` with `tzinfo=UTC` (aware datetimes only when encoding) |
//! | null, undefined | `None` |
//! | regular expression | `bsonic.Regex` (and `re.Pattern` when encoding) |
//! | JavaScript code (with scope) | `bsonic.Code` |
//! | 32-bit integer | `int` |
//! | 64-bit integer | `int` (`bsonic.Int64` to store a small one as 64-bit) |
//! | timestamp | `bsonic.Timestamp` |
//! | decimal128 | `decimal.Decimal` |
//! | min key, max key | `bsonic.MinKey()`, `bsonic.MaxKey()` |

use std::collections::HashMap;
use std::fmt;
use std::str::FromStr;
use std::time::Instant;

use crate::once::Cache;
use crate::once::intern;
use bsonic_core::Batch;
use bsonic_core::bson::spec::BinarySubtype;
use bsonic_core::bson::{Decimal128, RawArray, RawBsonRef, RawDocument, RawDocumentBuf};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess, PyDict, PyFloat, PyFrozenSet,
    PyInt, PyList, PyMemoryView, PySet, PyString, PyTimeAccess, PyTuple, PyType, PyTzInfoAccess,
};

use crate::encoder::{PyEncodedValue, PyRawDocument, check_key};
use crate::errors::{InvalidDocumentError, InvalidResponseError};
use crate::types::PyObjectId;

/// How deep documents and arrays may nest in what bsonic writes (MongoDB's own limit is 100 levels).
pub(crate) const MAX_DEPTH: usize = 100;
/// How deep they may nest in what bsonic reads: a server stores up to 180 levels and answers
/// with up to 200.
pub(crate) const MAX_READ_DEPTH: usize = 2 * MAX_DEPTH;

/// Python types the codec recognizes and creates, imported once.
pub(crate) struct Types {
    pub(crate) datetime: Py<PyType>,
    pub(crate) date: Py<PyType>,
    pub(crate) utc: Py<PyAny>,
    pub(crate) decimal: Py<PyType>,
    pub(crate) uuid: Py<PyType>,
    pub(crate) pattern: Py<PyType>,
    pub(crate) mapping: Py<PyType>,
    pub(crate) enumeration: Py<PyType>,
    pub(crate) int64: Py<PyType>,
    pub(crate) binary: Py<PyType>,
    pub(crate) timestamp: Py<PyType>,
    pub(crate) regex: Py<PyType>,
    /// `Regex._stored`: a regular expression with the flags a server stored, unchecked.
    pub(crate) stored_regex: Py<PyAny>,
    pub(crate) code: Py<PyType>,
    pub(crate) min_key: Py<PyType>,
    pub(crate) max_key: Py<PyType>,
    /// `bsonic.codecs.encoding_codec`: the codec of a class (`__bsonic_codec__`, `register_codec()`).
    pub(crate) type_codec: Py<PyAny>,
    /// How the encoder walks the items of a dict ([`for_each_item`]), decided by whether the
    /// interpreter ran without the GIL when the codec started.
    pub(crate) dicts: DictWalk,
}

/// How [`for_each_item`] walks a dict, safe from pyo3's panic when the dict changes meanwhile.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum DictWalk {
    /// With the GIL: only the encoder's own calls into Python can change the dict, and its size is
    /// compared after each item.
    Plain,
    /// Without the GIL: from a copy of the items. (Not in a critical section on the dict for the
    /// whole walk: a child that another thread's fork() made meanwhile would find the dict locked
    /// for good, and hang when it touches it.)
    Copied,
}

static TYPES: Cache<Types> = Cache::new();

/// The Python types of the codec, imported on first use.
pub(crate) fn types(py: Python<'_>) -> PyResult<&'static Types> {
    TYPES.get_or_try_init(py, || {
        let datetime = py.import("datetime")?;
        let utc = datetime.getattr("timezone")?.getattr("utc")?;
        let datetime_type = datetime.getattr("datetime")?.cast_into::<PyType>()?;
        let bson_types = py.import("bsonic.types")?;
        let class =
            |name: &str| -> PyResult<Py<PyType>> { Ok(bson_types.getattr(name)?.cast_into::<PyType>()?.unbind()) };
        Ok::<_, PyErr>(Types {
            datetime: datetime_type.unbind(),
            date: datetime.getattr("date")?.cast_into::<PyType>()?.unbind(),
            utc: utc.unbind(),
            decimal: py.import("decimal")?.getattr("Decimal")?.cast_into::<PyType>()?.unbind(),
            uuid: py.import("uuid")?.getattr("UUID")?.cast_into::<PyType>()?.unbind(),
            pattern: py.import("re")?.getattr("Pattern")?.cast_into::<PyType>()?.unbind(),
            mapping: py.import("collections.abc")?.getattr("Mapping")?.cast_into::<PyType>()?.unbind(),
            enumeration: py.import("enum")?.getattr("Enum")?.cast_into::<PyType>()?.unbind(),
            int64: class("Int64")?,
            binary: class("Binary")?,
            timestamp: class("Timestamp")?,
            regex: class("Regex")?,
            stored_regex: bson_types.getattr("Regex")?.getattr("_stored")?.unbind(),
            code: class("Code")?,
            min_key: class("MinKey")?,
            max_key: class("MaxKey")?,
            type_codec: py.import("bsonic.codecs")?.getattr("encoding_codec")?.unbind(),
            dicts: match py
                .import("sys")?
                .getattr("_is_gil_enabled")
                .and_then(|enabled| enabled.call0()?.is_truthy())
                .unwrap_or(true)
            {
                true => DictWalk::Plain,
                false => DictWalk::Copied,
            },
        })
    })
}

pub(crate) fn type_name(value: &Bound<'_, PyAny>) -> String {
    value.get_type().name().map_or_else(|_| "?".to_owned(), |name| name.to_string())
}

/// What a refusal calls a typed object of bsonic's (a condition, an update action, a sort key)
/// given where a document or a value goes, and what to write instead
/// (`bsonic.expressions._typed`): `None` for any other value. Asked on the way to an error only.
fn typed(value: &Bound<'_, PyAny>) -> Option<(String, String)> {
    let typed = value.py().import("bsonic.expressions").and_then(|module| module.getattr("_typed")).ok()?;
    typed.call1((value,)).and_then(|advice| advice.extract::<Option<(String, String)>>()).ok().flatten()
}

/// A value as messages name it without quoting it (it may be data): `None`, a class by its name
/// (code), anything else by its type (`a str`, `an int`).
pub(crate) fn described(value: &Bound<'_, PyAny>) -> String {
    let value = &unwrapped_choice(value);
    if value.is_none() {
        return "None".to_owned();
    }
    if let Ok(class) = value.cast::<pyo3::types::PyType>() {
        return format!("the class {}", class.name().map_or_else(|_| "?".to_owned(), |name| name.to_string()));
    }
    with_article(&type_name(value))
}

/// `a str`, `an int`.
pub(crate) fn with_article(name: &str) -> String {
    let article = if name.starts_with(['a', 'e', 'i', 'o', 'u', 'A', 'E', 'I', 'O', 'U']) { "an" } else { "a" };
    format!("{article} {name}")
}

/// What a discriminator function returned: a native model's function's value that is not a class
/// of its union comes wrapped (`bsonic._schema._NoMember`, which no tag equals), and is unwrapped.
pub(crate) fn unwrapped_choice<'py>(value: &Bound<'py, PyAny>) -> Bound<'py, PyAny> {
    if value.get_type().name().is_ok_and(|name| name == "_NoMember")
        && let Ok(found) = value.getattr("found")
    {
        return found;
    }
    value.clone()
}

// ---- encoding -------------------------------------------------------------------------------

/// Where a value is in the document being encoded, for messages (`address.zip`, `tags[2]`).
pub(crate) enum Segment {
    /// A key shown as it is: a model's field, or a key of a document the application gave as it is
    /// to be sent (a raw document, filter or update).
    Key(String),
    /// A key of data, which may hold personal data: a dict field's, and the keys below the top of
    /// the values a model writes or `from_document()` is given (shown as `[…]`, as the decoder's
    /// messages show the keys of dict fields).
    Masked,
    Index(usize),
}

/// Why a value cannot be encoded, and where it is.
pub(crate) struct EncodeError {
    message: String,
    cause: Option<PyErr>,
    /// Innermost first.
    path: Vec<Segment>,
}

pub(crate) type Encoded<T = ()> = Result<T, Box<EncodeError>>;

pub(crate) fn refuse(message: impl Into<String>) -> Box<EncodeError> {
    Box::new(EncodeError { message: message.into(), cause: None, path: Vec::new() })
}

/// A refusal found by the application's code (a discriminator function), whose exception becomes
/// the error's `__cause__`: its text may quote the document, and stays out of the message.
pub(crate) fn refuse_because(message: impl Into<String>, cause: PyErr) -> Box<EncodeError> {
    Box::new(EncodeError { message: message.into(), cause: Some(cause), path: Vec::new() })
}

/// An exception that a codec's `validate()` or `encode()` raised: a `ValueError` or a `TypeError`
/// says what the value may be, as `bsonic.Codec` asks (without quoting it), and keeps its message;
/// any other `Exception` (an `AttributeError`, a `KeyError`) is incidental, its text may quote the
/// value, and the message names its class only, the exception being the error's `__cause__`.
/// `MemoryError`, and what is not an `Exception`, propagate as they are.
pub(crate) fn codec_raised(error: PyErr) -> Box<EncodeError> {
    Python::attach(|py| {
        if error.is_instance_of::<PyValueError>(py)
            || error.is_instance_of::<PyTypeError>(py)
            || !error.is_instance_of::<pyo3::exceptions::PyException>(py)
            || error.is_instance_of::<pyo3::exceptions::PyMemoryError>(py)
        {
            return python(error);
        }
        let kind = error.get_type(py).qualname().map_or_else(|_| "an exception".to_owned(), |name| name.to_string());
        refuse_because(format!("its codec raised {kind}"), error)
    })
}

pub(crate) fn python(error: PyErr) -> Box<EncodeError> {
    Box::new(EncodeError { message: String::new(), cause: Some(error), path: Vec::new() })
}

/// Calls `write` with each item of a dict that is being encoded, refused with an error (never
/// pyo3's panic) when keys are added or removed while they are written: by a codec or a hook, or
/// another thread.
///
/// pyo3's iterator panics when a dict changes size during iteration, or yields more items than it
/// held. This compares the dict's size after each item, which costs a read of a field (pyo3's own
/// iterator reads the same), and refuses an item past the dict's length, as Python's own iteration
/// of a dict raises `RuntimeError` there. With the GIL, only the encoder's own calls into Python (in
/// `write`) can change the dict between that comparison and pyo3's.
///
/// Without the GIL, another thread could: the items are copied first (`PyDict_Items`, under the
/// dict's lock) and written as they were ([`DictWalk::Copied`]). A critical section held on the
/// dict for the whole walk would stay locked in a child that another thread's `fork()` made
/// meanwhile (CPython does not release it at the fork), which then hangs when it touches the dict.
#[inline]
pub(crate) fn for_each_item<'py>(
    dict: &Bound<'py, PyDict>,
    types: &Types,
    write: impl FnMut(Bound<'py, PyAny>, Bound<'py, PyAny>) -> Encoded,
) -> Encoded {
    match types.dicts {
        DictWalk::Plain => walk(dict, write),
        DictWalk::Copied => walk_copied(dict, write),
    }
}

/// [`for_each_item`]'s walk, comparing the dict's size after each item.
#[inline(always)]
fn walk<'py>(
    dict: &Bound<'py, PyDict>,
    mut write: impl FnMut(Bound<'py, PyAny>, Bound<'py, PyAny>) -> Encoded,
) -> Encoded {
    let len = dict.len();
    let mut items = dict.iter();
    for _ in 0..len {
        let Some((key, value)) = items.next() else {
            return Ok(());
        };
        write(key, value)?;
        if dict.len() != len {
            return Err(changed_while_encoded());
        }
    }
    // As many items as the dict held are written: one more means that keys were swapped.
    match items.next() {
        Some(_) => Err(changed_while_encoded()),
        None => Ok(()),
    }
}

/// [`for_each_item`] from a copy of the items ([`DictWalk::Copied`]), refused when the dict's size
/// changes before the last of them is written, or as it is.
#[inline(never)]
fn walk_copied<'py>(
    dict: &Bound<'py, PyDict>,
    mut write: impl FnMut(Bound<'py, PyAny>, Bound<'py, PyAny>) -> Encoded,
) -> Encoded {
    let items = dict.items();
    let len = items.len();
    for pair in items {
        if dict.len() != len {
            return Err(changed_while_encoded());
        }
        let (key, value) = pair.extract::<(Bound<'py, PyAny>, Bound<'py, PyAny>)>().map_err(python)?;
        write(key, value)?;
    }
    // A change made as the last item was written is refused too, as with the GIL.
    if dict.len() != len {
        return Err(changed_while_encoded());
    }
    Ok(())
}

#[cold]
fn changed_while_encoded() -> Box<EncodeError> {
    refuse(
        "the dict changed while it was encoded (keys were added or removed, by a codec or another thread): \
         leave a value unchanged while it is written, or write a copy of it",
    )
}

pub(crate) trait At<T> {
    fn at(self, segment: impl FnOnce() -> Segment) -> Encoded<T>;
}

impl<T> At<T> for Encoded<T> {
    fn at(self, segment: impl FnOnce() -> Segment) -> Encoded<T> {
        self.map_err(|mut error| {
            error.path.push(segment());
            error
        })
    }
}

/// The longest path that messages show whole, in segments.
const MAX_SHOWN_SEGMENTS: usize = 12;
/// The segments kept at the start and at the end of a longer path.
const SHOWN_HEAD: usize = 6;
const SHOWN_TAIL: usize = 5;

/// A path written out from its segments (each with its separator: `.key`, `[2]`), a long one
/// (an over-deep or cyclic document) cut in the middle: its first and last segments are kept.
pub(crate) fn elide_path(mut parts: Vec<String>) -> String {
    if parts.len() > MAX_SHOWN_SEGMENTS {
        let hidden = parts.len() - SHOWN_HEAD - SHOWN_TAIL;
        parts.splice(SHOWN_HEAD..parts.len() - SHOWN_TAIL, [format!("…({hidden} more levels)…")]);
    }
    parts.concat()
}

impl EncodeError {
    pub(crate) fn into_py(self, py: Python<'_>, what: &str) -> PyErr {
        let parts = self.path.iter().rev().map(|segment| match segment {
            Segment::Key(key) => format!(".{key}"),
            Segment::Masked => "[…]".to_owned(),
            Segment::Index(index) => format!("[{index}]"),
        });
        let path = elide_path(parts.collect());
        let location = format!("{what}{path}");
        // The problem at its path within `what`, which the error's `.errors` lists
        // (`ValidationError.errors` in Python).
        let refused = |problem: String| {
            let error = InvalidDocumentError::new_err(format!("{location}: {problem}"));
            let field = path.strip_prefix('.').unwrap_or(&path);
            let field = if field.is_empty() { "__model__" } else { field };
            let marked = error.value(py).setattr(intern!(py, "_field"), (field, problem));
            debug_assert!(marked.is_ok(), "{marked:?}");
            error
        };
        match self.cause {
            Some(cause) if !self.message.is_empty() => {
                let error = refused(self.message);
                error.set_cause(py, Some(cause));
                error
            }
            // Errors of bsonic's own checks (a nested ObjectId(...) call, ...) keep their class, and
            // `MemoryError` and what is not an `Exception` (`KeyboardInterrupt`) propagate as they
            // are: they say nothing of the value.
            Some(cause)
                if cause.is_instance_of::<InvalidDocumentError>(py)
                    || cause.is_instance_of::<pyo3::exceptions::PyMemoryError>(py)
                    || !cause.is_instance_of::<pyo3::exceptions::PyException>(py) =>
            {
                cause
            }
            Some(cause) => {
                let error = refused(cause.value(py).to_string());
                error.set_cause(py, Some(cause));
                error
            }
            None => refused(self.message),
        }
    }
}

/// Writes Python values as BSON into one buffer.
pub(crate) struct Encoder<'py> {
    pub(crate) py: Python<'py>,
    pub(crate) types: &'static Types,
    pub(crate) buffer: Vec<u8>,
    /// Refuse keys that MongoDB would read as operators or paths (empty, `$...`, with a `.`): the
    /// keys of values that models write.
    pub(crate) strict: bool,
    /// Reads the slots of model instances (created on first use).
    pub(crate) builder: Option<crate::instance::Builder<'py>>,
    /// Reads back what a discriminator function is given (created on first use: models without one never need it).
    pub(crate) decoder: Option<crate::decoder::Decoder<'py>>,
    /// Where the discriminator functions of unions are checked against what is encoded (what a
    /// write stores, never a filter or a document to compare with): `None` nowhere.
    pub(crate) check: Option<Check>,
    /// The keys of the documents being encoded down to the value being encoded (kept only for
    /// `Check::Paths`); an array's elements add [`ELEMENTS`].
    pub(crate) path: Vec<String>,
    /// Whether it wrote what its own limit of `MAX_DEPTH` levels does not bound: bytes it did not
    /// walk (a raw document, an encoded value), or a code with scope (two levels to a server).
    pub(crate) opaque: bool,
}

/// Where a write checks the unions told apart by a function.
pub(crate) enum Check {
    /// Everywhere: a document stored whole.
    All,
    /// Where these paths (keys, from the top of the document) meet: what a save sets or unsets.
    /// Sorted ([`Check::paths`]).
    Paths(Vec<Vec<String>>),
}

/// The path segment of an array's elements: no key holds a NUL.
pub(crate) const ELEMENTS: &str = "\0";

impl Check {
    /// A check where `paths` meet. They are sorted, so that each union looks its own up: a save may
    /// change any number of keys (the extra values of a pydantic model are data) of a document with
    /// any number of unions.
    pub(crate) fn paths(mut paths: Vec<Vec<String>>) -> Self {
        paths.sort_unstable();
        Self::Paths(paths)
    }

    /// Whether a union at `path` is checked: a changed path leads to it, or into it.
    pub(crate) fn covers(&self, path: &[String]) -> bool {
        match self {
            Self::All => true,
            Self::Paths(paths) => {
                // The paths into it follow it in the order; one that leads to it is a start of it.
                let from = paths.partition_point(|changed| changed.as_slice() < path);
                paths.get(from).is_some_and(|changed| changed.starts_with(path))
                    || (0..path.len())
                        .any(|length| paths.binary_search_by(|changed| changed.as_slice().cmp(&path[..length])).is_ok())
            }
        }
    }
}

/// Refuses a raw document written `below` levels below the root of what is encoded when its
/// documents and arrays would nest more than a server reads ([`MAX_READ_DEPTH`] levels, which
/// a document that bsonic read never passes). A raw document is written as its bytes, unwalked,
/// so its levels are counted here, without recursion.
fn raw_fits(raw: &PyRawDocument, below: usize) -> Encoded {
    let allowed = MAX_READ_DEPTH.saturating_sub(below);
    let bytes = raw.as_bytes();
    // Known without walking it (bsonic encoded it, or RawDocument(data) walked it), or too short.
    if raw.levels().is_some_and(|levels| levels <= allowed) || bytes.len() < crate::reader::least_bytes(allowed + 1) {
        return Ok(());
    }
    match crate::reader::depth(bytes, allowed) {
        Ok(levels) if levels <= allowed => Ok(()),
        Ok(_) => Err(refuse(format!("documents and arrays nest more than {MAX_READ_DEPTH} levels deep"))),
        Err(error) => Err(refuse(format!("invalid BSON: {error}"))),
    }
}

/// Encodes `value` (a mapping) as a BSON document; `what` names it in messages (`"filter"`).
/// With `add_id`, a document without `_id` gets a new ObjectId first.
pub fn encode(value: &Bound<'_, PyAny>, what: &str, add_id: bool) -> PyResult<RawDocumentBuf> {
    let py = value.py();
    if let Ok(raw) = value.cast_exact::<PyRawDocument>() {
        let bytes = raw.get().with_id(add_id);
        return RawDocumentBuf::from_bytes(bytes)
            .map_err(|error| InvalidDocumentError::new_err(format!("{what}: invalid BSON: {error}")));
    }
    let mut encoder = Encoder::new(py, false)?;
    encoder.document(value, 1, add_id).map_err(|error| error.into_py(py, what))?;
    RawDocumentBuf::from_bytes(encoder.buffer)
        .map_err(|error| InvalidDocumentError::new_err(format!("{what}: invalid BSON: {error}")))
}

/// Encodes `value` (a mapping, not raw BSON) as a BSON document, refusing keys that MongoDB would
/// read as operators or paths at every level; `what` names it in messages.
pub fn encode_strict(value: &Bound<'_, PyAny>, what: &str) -> PyResult<Vec<u8>> {
    let py = value.py();
    let mut encoder = Encoder::new(py, true)?;
    encoder.document(value, 1, false).map_err(|error| error.into_py(py, what))?;
    Ok(encoder.buffer)
}

impl<'py> Encoder<'py> {
    /// An encoder with an empty buffer; `strict` refuses keys that MongoDB reads as operators or
    /// paths.
    pub(crate) fn new(py: Python<'py>, strict: bool) -> PyResult<Self> {
        Ok(Self {
            py,
            types: types(py)?,
            buffer: Vec::with_capacity(256),
            strict,
            builder: None,
            decoder: None,
            check: None,
            path: Vec::new(),
            opaque: false,
        })
    }

    pub(crate) fn document(&mut self, value: &Bound<'py, PyAny>, depth: usize, add_id: bool) -> Encoded {
        if depth > MAX_DEPTH {
            return Err(refuse(format!("documents and arrays nest more than {MAX_DEPTH} levels deep")));
        }
        // A raw document is written as its bytes, never walked as the mapping it also is: its
        // values would be decoded and encoded again (an int64 that fits would become an int32).
        // A strict encoder walks it instead, so that its keys are checked like any document's.
        if !self.strict
            && let Ok(raw) = value.cast::<PyRawDocument>()
        {
            raw_fits(raw.get(), depth - 1)?;
            self.opaque = true;
            self.buffer.extend_from_slice(&raw.get().with_id(add_id));
            return Ok(());
        }
        let start = self.buffer.len();
        self.buffer.extend_from_slice(&[0; 4]);
        if let Ok(dict) = value.cast::<PyDict>() {
            if add_id && !dict.contains(intern!(self.py, "_id")).map_err(python)? {
                self.new_id();
            }
            for_each_item(dict, self.types, |key, item| self.element(&key, &item, depth))?;
        } else if value.is_instance(self.types.mapping.bind(self.py)).map_err(python)? {
            if add_id && !value.contains(intern!(self.py, "_id")).map_err(python)? {
                self.new_id();
            }
            let items = value.call_method0(intern!(self.py, "items")).map_err(python)?;
            for pair in items.try_iter().map_err(python)? {
                let (key, item): (Bound<'py, PyAny>, Bound<'py, PyAny>) =
                    pair.and_then(|pair| pair.extract()).map_err(python)?;
                self.element(&key, &item, depth)?;
            }
        } else {
            return Err(refuse(match typed(value) {
                Some((name, advice)) => format!("must be a dict (or another mapping), got {name}: {advice}"),
                None => format!("must be a dict (or another mapping), got {}", type_name(value)),
            }));
        }
        self.buffer.push(0);
        self.patch_length(start)
    }

    pub(crate) fn patch_length(&mut self, start: usize) -> Encoded {
        let length = i32::try_from(self.buffer.len() - start)
            .map_err(|_| refuse("the document is larger than BSON allows (2 GiB)"))?;
        self.buffer[start..start + 4].copy_from_slice(&length.to_le_bytes());
        Ok(())
    }

    fn new_id(&mut self) {
        self.buffer.push(0x07);
        self.buffer.extend_from_slice(b"_id\0");
        self.buffer.extend_from_slice(&bsonic_core::oid::generate());
    }

    pub(crate) fn element(&mut self, key: &Bound<'py, PyAny>, value: &Bound<'py, PyAny>, depth: usize) -> Encoded {
        // The messages never quote the key, which may be data (an email address as a key).
        let Ok(key) = key.cast::<PyString>() else {
            return Err(refuse(format!("document keys must be str, got {}", type_name(key))));
        };
        let key = key.to_str().map_err(python)?;
        if key.as_bytes().contains(&0) {
            return Err(refuse("keys must not contain NUL characters"));
        }
        if self.strict {
            check_key(key)?;
        }
        let tag_at = self.buffer.len();
        self.buffer.push(0);
        self.buffer.extend_from_slice(key.as_bytes());
        self.buffer.push(0);
        // Below the top of a strict document (a model's values, a document from_document() is
        // given), keys are data: messages mask them. A top-level key names a field.
        let masked = self.strict && depth > 1;
        let tag =
            self.value(value, depth).at(|| if masked { Segment::Masked } else { Segment::Key(key.to_owned()) })?;
        self.buffer[tag_at] = tag;
        Ok(())
    }

    pub(crate) fn array(&mut self, items: impl Iterator<Item = Bound<'py, PyAny>>, depth: usize) -> Encoded {
        if depth > MAX_DEPTH {
            return Err(refuse(format!("documents and arrays nest more than {MAX_DEPTH} levels deep")));
        }
        let start = self.buffer.len();
        self.buffer.extend_from_slice(&[0; 4]);
        for (index, item) in items.enumerate() {
            let tag_at = self.buffer.len();
            self.buffer.push(0);
            write_index(&mut self.buffer, index);
            self.buffer.push(0);
            let tag = self.value(&item, depth).at(|| Segment::Index(index))?;
            self.buffer[tag_at] = tag;
        }
        self.buffer.push(0);
        self.patch_length(start)
    }

    pub(crate) fn string(&mut self, value: &Bound<'py, PyString>) -> Encoded {
        let text = value.to_str().map_err(python)?;
        self.cstring_or_string(text);
        Ok(())
    }

    /// A BSON string: its length (with the terminating NUL), its UTF-8 bytes and a NUL.
    pub(crate) fn cstring_or_string(&mut self, text: &str) {
        let length = text.len() as i32 + 1;
        self.buffer.extend_from_slice(&length.to_le_bytes());
        self.buffer.extend_from_slice(text.as_bytes());
        self.buffer.push(0);
    }

    fn cstring(&mut self, text: &str, what: &str) -> Encoded {
        if text.as_bytes().contains(&0) {
            return Err(refuse(format!("{what} must not contain NUL characters")));
        }
        self.buffer.extend_from_slice(text.as_bytes());
        self.buffer.push(0);
        Ok(())
    }

    pub(crate) fn int(&mut self, value: &Bound<'py, PyAny>) -> Encoded<u8> {
        match value.extract::<i64>() {
            Ok(number) => Ok(match i32::try_from(number) {
                Ok(small) => {
                    self.buffer.extend_from_slice(&small.to_le_bytes());
                    0x10
                }
                Err(_) => {
                    self.buffer.extend_from_slice(&number.to_le_bytes());
                    0x12
                }
            }),
            Err(_) => Err(refuse(
                "integers must fit in 64 bits (-2**63 to 2**63 - 1); store larger ones as decimal.Decimal or str",
            )),
        }
    }

    pub(crate) fn binary(&mut self, data: &[u8], subtype: u8) -> Encoded<u8> {
        if subtype == 2 {
            // The old binary subtype repeats the length inside the data.
            let length = i32::try_from(data.len() + 4).map_err(|_| refuse("binary data is too large"))?;
            self.buffer.extend_from_slice(&length.to_le_bytes());
            self.buffer.push(subtype);
            self.buffer.extend_from_slice(&(length - 4).to_le_bytes());
        } else {
            let length = i32::try_from(data.len()).map_err(|_| refuse("binary data is too large"))?;
            self.buffer.extend_from_slice(&length.to_le_bytes());
            self.buffer.push(subtype);
        }
        self.buffer.extend_from_slice(data);
        Ok(0x05)
    }

    pub(crate) fn datetime(&mut self, value: &Bound<'py, PyAny>) -> Encoded<u8> {
        let millis = self.datetime_millis(value)?;
        self.buffer.extend_from_slice(&millis.to_le_bytes());
        Ok(0x09)
    }

    /// The milliseconds since 1970-01-01 UTC of an aware datetime (microseconds are truncated).
    pub(crate) fn datetime_millis(&self, value: &Bound<'py, PyAny>) -> Encoded<i64> {
        let py = self.py;
        let datetime = value.cast::<PyDateTime>().map_err(|error| python(error.into()))?;
        let Some(tzinfo) = datetime.get_tzinfo() else {
            return Err(refuse(
                "datetimes must be aware (have a time zone), such as datetime.now(UTC): BSON stores UTC, \
                 and a naive datetime does not say which time it is",
            ));
        };
        let offset = if tzinfo.is(self.types.utc.bind(py)) {
            0
        } else {
            let offset = value.call_method0(intern!(py, "utcoffset")).map_err(python)?;
            let Ok(offset) = offset.cast::<PyDelta>() else {
                return Err(refuse("the datetime's time zone has no UTC offset: give it one (datetime.now(UTC))"));
            };
            micros_of(offset)
        };
        let days = bsonic_core::datetime::days_from_civil(
            i64::from(datetime.get_year()),
            u32::from(datetime.get_month()),
            u32::from(datetime.get_day()),
        );
        let local = days * 86_400_000_000
            + i64::from(datetime.get_hour()) * 3_600_000_000
            + i64::from(datetime.get_minute()) * 60_000_000
            + i64::from(datetime.get_second()) * 1_000_000
            + i64::from(datetime.get_microsecond());
        let millis = (local - offset).div_euclid(1000);
        if !(FIRST_MILLIS..=LAST_MILLIS).contains(&millis) {
            // A read could not return it: Python's datetime has no year 0 or 10000.
            return Err(refuse(
                "the datetime is outside the years 1 to 9999 in UTC, which Python's datetime holds: bsonic could \
                 not read it back",
            ));
        }
        Ok(millis)
    }

    pub(crate) fn decimal(&mut self, value: &Bound<'py, PyAny>) -> Encoded<u8> {
        let text = value.str().map_err(python)?;
        let text = text.to_str().map_err(python)?;
        let inexact = || {
            refuse(
                "the Decimal cannot be stored exactly as a BSON decimal128 (34 significant digits, exponents -6176 \
                 to 6111, and a NaN that is quiet, unsigned and without a payload)",
            )
        };
        // decimal128 would round more than 34 digits (zeros too), clamp an exponent beyond its range,
        // and store every NaN as the same one.
        if !exact_decimal128(value).map_err(python)? {
            return Err(inexact());
        }
        let decimal = Decimal128::from_str(text).map_err(|_| inexact())?;
        self.buffer.extend_from_slice(&decimal.bytes());
        Ok(0x13)
    }

    fn regex(&mut self, pattern: &str, flags: &str) -> Encoded<u8> {
        if let Some(flag) = flags.chars().find(|flag| !"ilmsux".contains(*flag)) {
            return Err(refuse(format!("regular expression flags may be i, l, m, s, u and x, got {flag:?}")));
        }
        let mut sorted: Vec<char> = flags.chars().collect();
        sorted.sort_unstable();
        sorted.dedup();
        self.cstring(pattern, "regular expression patterns")?;
        self.cstring(&sorted.into_iter().collect::<String>(), "regular expression flags")?;
        Ok(0x0B)
    }

    pub(crate) fn value(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> Encoded<u8> {
        // The common types first, by exact type.
        if let Ok(string) = value.cast_exact::<PyString>() {
            self.string(string)?;
            return Ok(0x02);
        }
        if value.is_none() {
            return Ok(0x0A);
        }
        if let Ok(flag) = value.cast_exact::<PyBool>() {
            self.buffer.push(u8::from(flag.is_true()));
            return Ok(0x08);
        }
        if value.is_exact_instance_of::<PyInt>() {
            return self.int(value);
        }
        if let Ok(float) = value.cast_exact::<PyFloat>() {
            self.buffer.extend_from_slice(&float.value().to_le_bytes());
            return Ok(0x01);
        }
        if value.is_exact_instance_of::<PyDict>() {
            self.document(value, depth + 1, false)?;
            return Ok(0x03);
        }
        if let Ok(list) = value.cast_exact::<PyList>() {
            self.array(list.iter(), depth + 1)?;
            return Ok(0x04);
        }
        if let Ok(id) = value.cast_exact::<PyObjectId>() {
            self.buffer.extend_from_slice(&id.get().bytes);
            return Ok(0x07);
        }
        if value.get_type().is(self.types.datetime.bind(self.py)) {
            return self.datetime(value);
        }
        self.other(value, depth)
    }

    /// Subclasses of the common types, and the rare ones.
    fn other(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> Encoded<u8> {
        let py = self.py;
        let types = self.types;
        let is = |class: &Py<PyType>| value.is_instance(class.bind(py)).map_err(python);
        if let Ok(reference) = value.cast::<crate::reference::PyReference>() {
            // A reference is stored as its id (a filter or a document of the dict-level API).
            return self.value(&reference.get().id.object(py).map_err(python)?, depth);
        }
        if is(&types.int64)? {
            let number =
                value.extract::<i64>().map_err(|_| refuse("Int64 values must fit in 64 bits (-2**63 to 2**63 - 1)"))?;
            self.buffer.extend_from_slice(&number.to_le_bytes());
            return Ok(0x12);
        }
        if value.is_instance_of::<PyBool>() {
            self.buffer.push(u8::from(value.is_truthy().map_err(python)?));
            return Ok(0x08);
        }
        if value.is_instance_of::<PyInt>() {
            return self.int(value);
        }
        if let Ok(string) = value.cast::<PyString>() {
            self.string(string)?;
            return Ok(0x02);
        }
        if let Ok(float) = value.cast::<PyFloat>() {
            self.buffer.extend_from_slice(&float.value().to_le_bytes());
            return Ok(0x01);
        }
        if value.is_instance_of::<PyDict>() {
            self.document(value, depth + 1, false)?;
            return Ok(0x03);
        }
        if let Ok(list) = value.cast::<PyList>() {
            self.array(list.iter(), depth + 1)?;
            return Ok(0x04);
        }
        if let Ok(tuple) = value.cast::<PyTuple>() {
            self.array(tuple.iter(), depth + 1)?;
            return Ok(0x04);
        }
        if let Ok(bytes) = value.cast::<PyBytes>() {
            return self.binary(bytes.as_bytes(), 0);
        }
        if let Ok(bytes) = value.cast::<PyByteArray>() {
            return self.binary(&bytes.to_vec(), 0);
        }
        if value.is_instance_of::<PyMemoryView>() {
            let bytes = value.call_method0(intern!(py, "tobytes")).map_err(python)?;
            let bytes = bytes.cast::<PyBytes>().map_err(|error| python(error.into()))?;
            return self.binary(bytes.as_bytes(), 0);
        }
        if is(&types.datetime)? {
            return self.datetime(value);
        }
        if is(&types.date)? {
            return Err(refuse(
                "BSON has no date type: store a datetime (datetime.combine(day, time(), UTC)) or an ISO date string",
            ));
        }
        if is(&types.decimal)? {
            return self.decimal(value);
        }
        if is(&types.uuid)? {
            let bytes = value.getattr(intern!(py, "bytes")).map_err(python)?;
            let bytes = bytes.cast::<PyBytes>().map_err(|error| python(error.into()))?;
            return self.binary(bytes.as_bytes(), 4);
        }
        if is(&types.binary)? {
            let data = value.getattr(intern!(py, "data")).map_err(python)?;
            let data = data.cast::<PyBytes>().map_err(|_| refuse("Binary.data must be bytes"))?;
            let subtype = value
                .getattr(intern!(py, "subtype"))
                .and_then(|subtype| subtype.extract::<u8>())
                .map_err(|_| refuse("Binary.subtype must be an int from 0 to 255"))?;
            return self.binary(data.as_bytes(), subtype);
        }
        if is(&types.timestamp)? {
            let part = |name: &Bound<'py, PyString>| {
                value
                    .getattr(name)
                    .and_then(|part| part.extract::<u32>())
                    .map_err(|_| refuse("Timestamp.time and Timestamp.increment must be ints from 0 to 2**32 - 1"))
            };
            let time = part(intern!(py, "time"))?;
            let increment = part(intern!(py, "increment"))?;
            self.buffer.extend_from_slice(&increment.to_le_bytes());
            self.buffer.extend_from_slice(&time.to_le_bytes());
            return Ok(0x11);
        }
        if is(&types.regex)? {
            let pattern: String =
                value.getattr(intern!(py, "pattern")).and_then(|part| part.extract()).map_err(python)?;
            let flags: String = value.getattr(intern!(py, "flags")).and_then(|part| part.extract()).map_err(python)?;
            return self.regex(&pattern, &flags);
        }
        if is(&types.pattern)? {
            let pattern = value.getattr(intern!(py, "pattern")).map_err(python)?;
            let Ok(pattern) = pattern.extract::<String>() else {
                return Err(refuse("regular expressions of bytes cannot be stored: use a str pattern"));
            };
            let flags: i64 = value.getattr(intern!(py, "flags")).and_then(|flags| flags.extract()).map_err(python)?;
            let mut options = String::new();
            for (flag, option) in [(2, 'i'), (8, 'm'), (16, 's'), (64, 'x')] {
                if flags & flag != 0 {
                    options.push(option);
                }
            }
            return self.regex(&pattern, &options);
        }
        if is(&types.code)? {
            let code: String = value.getattr(intern!(py, "code")).and_then(|part| part.extract()).map_err(python)?;
            let scope = value.getattr(intern!(py, "scope")).map_err(python)?;
            if scope.is_none() {
                self.cstring_or_string(&code);
                return Ok(0x0D);
            }
            // A server counts a code with scope two levels and its own limit one: a chain of them
            // nests past what it bounds.
            self.opaque = true;
            let start = self.buffer.len();
            self.buffer.extend_from_slice(&[0; 4]);
            self.cstring_or_string(&code);
            self.document(&scope, depth + 1, false).at(|| Segment::Key("scope".to_owned()))?;
            self.patch_length(start)?;
            return Ok(0x0F);
        }
        if is(&types.min_key)? {
            return Ok(0xFF);
        }
        if is(&types.max_key)? {
            return Ok(0x7F);
        }
        // Before the mapping test: a raw document is a mapping too, and goes as its bytes (a
        // strict encoder walks it as a mapping, to check its keys).
        if !self.strict
            && let Ok(raw) = value.cast::<PyRawDocument>()
        {
            raw_fits(raw.get(), depth)?;
            self.opaque = true;
            self.buffer.extend_from_slice(raw.get().as_bytes());
            return Ok(0x03);
        }
        if is(&types.mapping)? {
            self.document(value, depth + 1, false)?;
            return Ok(0x03);
        }
        if let Ok(encoded) = value.cast::<PyEncodedValue>() {
            self.opaque = true;
            self.buffer.extend_from_slice(encoded.get().as_bytes());
            return Ok(encoded.get().tag());
        }
        if let Some(plan) = crate::encoder::plan_of(value).map_err(python)? {
            self.instance(&plan, value, depth + 1, None)?;
            return Ok(0x03);
        }
        if value.is_instance_of::<PySet>() || value.is_instance_of::<PyFrozenSet>() {
            return Err(refuse("BSON has no set type: store a list (sorted(values))"));
        }
        // Last: a value that would be refused is stored by the codec of its type, if it has one.
        if let Some(tag) = self.by_type_codec(value, depth)? {
            return Ok(tag);
        }
        if let Some((name, advice)) = typed(value) {
            return Err(refuse(format!("cannot store {name} as BSON: {advice}")));
        }
        Err(refuse(format!(
            "cannot store a value of type {} as BSON; use str, int, float, bool, None, dict, list, tuple, bytes, \
             datetime (aware), Decimal, UUID, ObjectId or the types of bsonic.types, or give the class a codec \
             (__bsonic_codec__ on the class, or bsonic.register_codec())",
            type_name(value)
        )))
    }
}

impl<'py> Encoder<'py> {
    /// Writes `value` as the codec of its class stores it (ADR 0040), or `None` when the class has
    /// no codec. What the codec returns is a value, never an operator: its keys are checked as
    /// strictly as a model's (no `$...`, no `.`, none empty), whatever this encoder checks.
    fn by_type_codec(&mut self, value: &Bound<'py, PyAny>, depth: usize) -> Encoded<Option<u8>> {
        let py = self.py;
        let class = value.get_type();
        let refused = |error: PyErr| {
            if error.is_instance_of::<PyValueError>(py) || error.is_instance_of::<PyTypeError>(py) {
                refuse(format!("{}: {}", type_name(value), error.value(py)))
            } else {
                codec_raised(error)
            }
        };
        let codec = self.types.type_codec.bind(py).call1((&class,)).map_err(refused)?;
        if codec.is_none() {
            return Ok(None);
        }
        if depth > MAX_DEPTH {
            return Err(refuse(format!(
                "codecs nest more than {MAX_DEPTH} levels deep (does the codec of {} return a value of its own type?)",
                type_name(value)
            )));
        }
        let checked = codec.call_method1(intern!(py, "validate"), (value,)).map_err(refused)?;
        let stored = codec.call_method1(intern!(py, "encode"), (checked,)).map_err(refused)?;
        let strict = std::mem::replace(&mut self.strict, true);
        let tag = self.value(&stored, depth + 1);
        self.strict = strict;
        tag.map(Some).map_err(|mut error| {
            if !error.message.is_empty() {
                error.message =
                    format!("{} (in the value that the codec of {} returned)", error.message, type_name(value));
            }
            error
        })
    }
}

/// The first and last instants Python's `datetime` holds (0001-01-01 and 9999-12-31 in UTC), in
/// milliseconds since 1970.
const FIRST_MILLIS: i64 = -62_135_596_800_000;
const LAST_MILLIS: i64 = 253_402_300_799_999;

/// Whether a `Decimal` is one that decimal128 stores as it is: finite with at most 34 digits and an
/// exponent from -6176 to 6111, an infinity, or the quiet NaN without sign or payload.
fn exact_decimal128(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    let py = value.py();
    let parts = value.call_method0(intern!(py, "as_tuple"))?;
    let (sign, digits, exponent): (u8, Bound<'_, PyTuple>, Bound<'_, PyAny>) = parts.extract()?;
    if let Ok(exponent) = exponent.extract::<i64>() {
        return Ok(digits.len() <= 34 && (-6176..=6111).contains(&exponent));
    }
    // "F" (an infinity), "n" (a quiet NaN) or "N" (a signaling NaN).
    let kind: String = exponent.extract()?;
    Ok(kind == "F" || (kind == "n" && sign == 0 && digits.is_empty()))
}

/// The length of a `timedelta` in whole milliseconds, rounded down: every `timedelta` has a number
/// of them that fits in 64 bits (its microseconds may not).
pub(crate) fn millis_of(delta: &Bound<'_, PyDelta>) -> i64 {
    // Python keeps 0 <= seconds < 86,400 and 0 <= microseconds < 1,000,000.
    i64::from(delta.get_days()) * 86_400_000
        + i64::from(delta.get_seconds()) * 1000
        + i64::from(delta.get_microseconds()) / 1000
}

/// The length of a `timedelta` of less than a day or so (a UTC offset) in microseconds.
pub(crate) fn micros_of(delta: &Bound<'_, PyDelta>) -> i64 {
    i64::from(delta.get_days()) * 86_400_000_000
        + i64::from(delta.get_seconds()) * 1_000_000
        + i64::from(delta.get_microseconds())
}

/// Writes the decimal digits of an array index (the keys of BSON arrays).
fn write_index(buffer: &mut Vec<u8>, index: usize) {
    if index < 10 {
        buffer.push(b'0' + index as u8);
        return;
    }
    let mut digits = [0u8; 20];
    let mut position = digits.len();
    let mut rest = index;
    while rest > 0 {
        position -= 1;
        digits[position] = b'0' + (rest % 10) as u8;
        rest /= 10;
    }
    buffer.extend_from_slice(&digits[position..]);
}

// ---- decoding -------------------------------------------------------------------------------

/// Key strings created so far, by the bytes of the key: the caches of the two decoders (this one
/// and the models' [`crate::decoder::Decoder`]). Keys are data, which users may choose (the labels
/// of a dict field), so they are hashed with std's randomly keyed hash: with a fixed one, keys
/// made to collide have each lookup compare with every key kept, for seconds per document.
pub(crate) type Keys = HashMap<Box<[u8]>, Py<PyString>>;

/// The most keys a decoder keeps (documents with ever new keys do not grow it without bound).
pub(crate) const MAX_CACHED_KEYS: usize = 4096;

fn invalid(error: impl fmt::Display) -> PyErr {
    InvalidResponseError::new_err(format!("invalid BSON from the server: {error}"))
}

/// Converts BSON values to Python objects, sharing the key strings between documents.
struct Decoder<'py, 'k> {
    py: Python<'py>,
    types: &'static Types,
    /// The key strings of a batch, shared by its documents (`None` for a single document, whose
    /// keys are rarely repeated: caching them would cost more than it saves).
    keys: Option<&'k mut Keys>,
}

/// Decodes one document.
pub fn decode_document<'py>(py: Python<'py>, document: &RawDocument) -> PyResult<Bound<'py, PyDict>> {
    Decoder { py, types: types(py)?, keys: None }.document(document, 1)
}

/// Decodes one value.
pub fn decode_value<'py>(py: Python<'py>, value: RawBsonRef<'_>) -> PyResult<Bound<'py, PyAny>> {
    Decoder { py, types: types(py)?, keys: None }.value(value, 1)
}

impl<'py> Decoder<'py, '_> {
    fn key(&mut self, key: &str) -> Bound<'py, PyString> {
        let Some(keys) = self.keys.as_deref_mut() else {
            return PyString::new(self.py, key);
        };
        if let Some(cached) = keys.get(key.as_bytes()) {
            return cached.bind(self.py).clone();
        }
        let created = PyString::new(self.py, key);
        if keys.len() < MAX_CACHED_KEYS {
            keys.insert(key.as_bytes().into(), created.clone().unbind());
        }
        created
    }

    fn document(&mut self, document: &RawDocument, depth: usize) -> PyResult<Bound<'py, PyDict>> {
        if depth > MAX_READ_DEPTH {
            return Err(invalid("documents and arrays nest too deep"));
        }
        let dict = PyDict::new(self.py);
        for element in document {
            let (key, value) = element.map_err(invalid)?;
            let key = self.key(key.as_str());
            dict.set_item(key, self.value(value, depth)?)?;
        }
        Ok(dict)
    }

    fn array(&mut self, array: &RawArray, depth: usize) -> PyResult<Bound<'py, PyList>> {
        // Each level takes stack space: arrays count as documents do, so that a hostile value
        // (a page cursor or a resume token handed back by a client) cannot overflow the stack.
        if depth > MAX_READ_DEPTH {
            return Err(invalid("documents and arrays nest too deep"));
        }
        let list = PyList::empty(self.py);
        for element in array {
            list.append(self.value(element.map_err(invalid)?, depth)?)?;
        }
        Ok(list)
    }

    fn value(&mut self, value: RawBsonRef<'_>, depth: usize) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        let types = self.types;
        Ok(match value {
            RawBsonRef::String(text) | RawBsonRef::Symbol(text) => PyString::new(py, text).into_any(),
            RawBsonRef::Int32(number) => number.into_pyobject(py)?.into_any(),
            RawBsonRef::Int64(number) => number.into_pyobject(py)?.into_any(),
            RawBsonRef::Double(number) => PyFloat::new(py, number).into_any(),
            RawBsonRef::Boolean(flag) => PyBool::new(py, flag).to_owned().into_any(),
            RawBsonRef::Null | RawBsonRef::Undefined => py.None().into_bound(py),
            RawBsonRef::Document(document) => self.document(document, depth + 1)?.into_any(),
            RawBsonRef::Array(array) => self.array(array, depth + 1)?.into_any(),
            RawBsonRef::ObjectId(id) => Bound::new(py, PyObjectId { bytes: id.bytes() })?.into_any(),
            RawBsonRef::DateTime(datetime) => datetime_to_py(py, datetime.timestamp_millis())?,
            RawBsonRef::Binary(binary) => match binary.subtype {
                BinarySubtype::Generic => PyBytes::new(py, binary.bytes).into_any(),
                BinarySubtype::Uuid if binary.bytes.len() == 16 => {
                    let arguments = PyDict::new(py);
                    arguments.set_item(intern!(py, "bytes"), PyBytes::new(py, binary.bytes))?;
                    types.uuid.bind(py).call((), Some(&arguments))?
                }
                subtype => types.binary.bind(py).call1((PyBytes::new(py, binary.bytes), u8::from(subtype)))?,
            },
            RawBsonRef::Decimal128(decimal) => types.decimal.bind(py).call1((decimal.to_string(),))?,
            RawBsonRef::RegularExpression(regex) => {
                types.stored_regex.bind(py).call1((regex.pattern.as_str(), regex.options.as_str()))?
            }
            RawBsonRef::Timestamp(timestamp) => {
                types.timestamp.bind(py).call1((timestamp.time, timestamp.increment))?
            }
            RawBsonRef::JavaScriptCode(code) => types.code.bind(py).call1((code,))?,
            RawBsonRef::JavaScriptCodeWithScope(code) => {
                let scope = self.document(code.scope, depth + 1)?;
                types.code.bind(py).call1((code.code, scope))?
            }
            RawBsonRef::MinKey => types.min_key.bind(py).call0()?,
            RawBsonRef::MaxKey => types.max_key.bind(py).call0()?,
            RawBsonRef::DbPointer(_) => {
                return Err(InvalidResponseError::new_err(
                    "a DBPointer value (deprecated since MongoDB 1.x) cannot be read: convert it to a DBRef document",
                ));
            }
        })
    }
}

/// A BSON datetime (milliseconds since the epoch) as an aware `datetime` in UTC.
fn datetime_to_py(py: Python<'_>, millis: i64) -> PyResult<Bound<'_, PyAny>> {
    let types = types(py)?;
    let civil = bsonic_core::datetime::civil_from_millis(millis);
    if !(1..=9999).contains(&civil.year) {
        // (Its instant is a stored value: left out of the message.)
        return Err(InvalidResponseError::new_err("a datetime outside the years 1 to 9999 that Python supports"));
    }
    types.datetime.bind(py).call1((
        civil.year,
        civil.month,
        civil.day,
        civil.hour,
        civil.minute,
        civil.second,
        civil.microsecond,
        types.utc.bind(py),
    ))
}

/// Where each document of a batch is in the batch's array: `(start, end)` byte offsets.
pub type Locations = Vec<(usize, usize)>;

/// Locates the documents of `batch` (off the event loop's thread: it reads their lengths).
pub fn locate(batch: &Batch) -> bsonic_core::Result<Locations> {
    let array = batch.documents()?;
    let base = array.as_bytes().as_ptr() as usize;
    let mut documents = Vec::new();
    for element in array {
        let element = element.map_err(|error| {
            bsonic_core::Error::new(bsonic_core::ErrorKind::InvalidResponse, format!("invalid BSON: {error}"))
        })?;
        let RawBsonRef::Document(document) = element else {
            return Err(bsonic_core::Error::new(
                bsonic_core::ErrorKind::InvalidResponse,
                "a cursor batch holds a value that is not a document",
            ));
        };
        let start = document.as_bytes().as_ptr() as usize - base;
        documents.push((start, start + document.as_bytes().len()));
    }
    Ok(documents)
}

/// Documents decoded between two checks of the step's deadline.
const DOCUMENTS_PER_CHECK: usize = 16;

/// Decodes the documents of `batch` at `locations[*done..]` into `list`, sharing `keys`, until all
/// are (`true`) or `deadline` has passed (`false`; at least some documents are decoded first, so
/// that steps make progress).
fn decode_into(
    py: Python<'_>,
    list: &Bound<'_, PyList>,
    batch: &Batch,
    locations: &[(usize, usize)],
    done: &mut usize,
    keys: &mut Keys,
    deadline: Option<Instant>,
) -> PyResult<bool> {
    let bytes = batch.documents().map_err(|error| invalid(&error.message))?.as_bytes();
    let mut decoder = Decoder { py, types: types(py)?, keys: Some(keys) };
    let mut decoded = false;
    while *done < locations.len() {
        if decoded && deadline.is_some_and(|deadline| Instant::now() >= deadline) {
            return Ok(false);
        }
        let end = (*done + DOCUMENTS_PER_CHECK).min(locations.len());
        for &(start, stop) in &locations[*done..end] {
            let document = RawDocument::from_bytes(&bytes[start..stop]).map_err(invalid)?;
            list.append(decoder.document(document, 1)?)?;
        }
        *done = end;
        decoded = true;
    }
    Ok(true)
}

/// Decodes the documents of `batch` (at `locations`) at once, sharing key strings between them.
pub fn decode_batch<'py>(py: Python<'py>, batch: &Batch, locations: &[(usize, usize)]) -> PyResult<Bound<'py, PyList>> {
    let list = PyList::empty(py);
    decode_into(py, &list, batch, locations, &mut 0, &mut Keys::default(), None)?;
    Ok(list)
}

/// The documents of a batch, decoded in steps on the event loop's thread (see
/// [`crate::runtime::Deferred::in_steps`]).
pub struct BatchDecoder {
    batch: Batch,
    locations: Locations,
    done: usize,
    list: Option<Py<PyList>>,
    keys: Keys,
}

impl BatchDecoder {
    /// Locates the documents of `batch` (off the event loop's thread: it reads their lengths).
    pub fn new(batch: Batch) -> bsonic_core::Result<Self> {
        let locations = locate(&batch)?;
        Ok(Self { batch, locations, done: 0, list: None, keys: Keys::default() })
    }

    /// The number of documents.
    pub fn len(&self) -> usize {
        self.locations.len()
    }

    /// Decodes documents until all are (returning the list) or `deadline` has passed (`None`:
    /// call it again). Each call decodes some documents, so that steps make progress.
    pub fn step<'py>(&mut self, py: Python<'py>, deadline: Instant) -> PyResult<Option<Bound<'py, PyList>>> {
        let list = match &self.list {
            Some(list) => list.bind(py).clone(),
            None => {
                let list = PyList::empty(py);
                self.list = Some(list.clone().unbind());
                list
            }
        };
        if !decode_into(py, &list, &self.batch, &self.locations, &mut self.done, &mut self.keys, Some(deadline))? {
            return Ok(None);
        }
        self.list = None;
        Ok(Some(list))
    }
}
