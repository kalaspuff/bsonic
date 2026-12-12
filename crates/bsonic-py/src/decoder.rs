//! Raw BSON to model instances, through [`DocumentPlan`]s.
//!
//! The decoder walks each document once, in stored order. Documents that bsonic wrote keep their
//! fields in declaration order, so the next expected field is checked first, with one comparison
//! of bytes, before the plan's table of keys. Each value is checked against its field's [`Kind`]
//! as it is converted straight from its bytes to a Python object: reads are exact, and a stored
//! value of another type is never converted with a loss (api.md section 3.4). Instances are built
//! through [`crate::instance`], without `__init__` or `__setattr__`.
//!
//! A document that does not fit its plan raises `bsonic.DocumentDecodeError`, which lists every
//! field that failed (`.errors`), and names fields and BSON types, never values.

use std::sync::atomic::Ordering;

use crate::once::Cache;
use crate::once::intern;
use bsonic_core::bson::Decimal128;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyBytes, PyDate, PyDateTime, PyDelta, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString,
    PyTuple, PyTzInfo,
};

use crate::codec::{Types, types};
use crate::errors::InvalidResponseError;
use crate::instance::Builder;
use crate::plan::{Body, DocumentPlan, Kind, Missing, Pydantic, Tag, Undeclared};
use crate::reader::{self, Element, Elements, Invalid};
use crate::reference::{Id, PyReference};
use crate::types::PyObjectId;

/// How deep documents and arrays may nest (MongoDB's own limit is 100 levels).
const MAX_DEPTH: usize = 100;
/// The most key strings a decoder keeps for the dicts it builds.
const MAX_CACHED_KEYS: usize = 4096;
/// Integers a double holds exactly (2^53).
const EXACT_DOUBLE: i64 = 1 << 53;

/// Where a value is in a document, for messages (`address.city`, `tags[2]`).
#[derive(Clone, Debug)]
pub enum Segment {
    /// A field (its Python name).
    Field(String),
    /// A key of a `dict` field.
    Key(String),
    /// A position in an array.
    Index(usize),
}

/// A field of a document that does not fit its plan.
#[derive(Debug)]
pub struct FieldProblem {
    /// Where, innermost first.
    pub path: Vec<Segment>,
    /// What is wrong, without the value.
    pub message: String,
    /// The value, when one is at hand (the `FieldError`'s `.value`; never in the message).
    pub value: Option<Py<PyAny>>,
    /// The exception of the application's code that found it (a discriminator function's), which
    /// becomes the error's `__cause__` rather than a part of its message: its text may quote the
    /// document.
    pub cause: Option<PyErr>,
}

impl FieldProblem {
    /// The segments of the path, outermost first, each with its separator (`.name`, `[key]`,
    /// `[2]`), with each key of a dict as `key` writes it.
    fn parts(&self, key: impl Fn(&str) -> String) -> Vec<String> {
        let mut parts: Vec<String> = Vec::with_capacity(self.path.len());
        for segment in self.path.iter().rev() {
            parts.push(match segment {
                Segment::Field(name) if parts.is_empty() => name.clone(),
                Segment::Field(name) => format!(".{name}"),
                Segment::Key(name) => format!("[{}]", key(name)),
                Segment::Index(index) => format!("[{index}]"),
            });
        }
        parts
    }

    /// The path, outermost first, with each key of a dict as `key` writes it.
    pub fn render(&self, key: impl Fn(&str) -> String) -> String {
        self.parts(key).concat()
    }

    /// The path as messages show it: keys masked (they may be data), and a long path (a deeply
    /// nested document) cut in the middle.
    pub fn render_short(&self) -> String {
        crate::codec::elide_path(self.parts(|_| "…".to_owned()))
    }
}

/// Why a document could not be decoded.
pub enum Problem {
    /// Its fields do not fit the plan.
    Fields(Vec<FieldProblem>),
    /// Not valid BSON, or a Python error: the read stops.
    Fatal(PyErr),
}

impl From<PyErr> for Problem {
    fn from(error: PyErr) -> Self {
        Self::Fatal(error)
    }
}

impl From<Invalid> for Problem {
    fn from(error: Invalid) -> Self {
        Self::Fatal(InvalidResponseError::new_err(format!("invalid BSON: {error}")))
    }
}

/// A decoding result.
pub type Decoded<T> = Result<T, Problem>;

fn problem<T>(message: impl Into<String>) -> Decoded<T> {
    Err(Problem::Fields(vec![FieldProblem { path: Vec::new(), message: message.into(), value: None, cause: None }]))
}

/// A problem with the value it is about (kept out of the message) and the exception that found it.
fn problem_of<T>(message: impl Into<String>, value: Option<Py<PyAny>>, cause: Option<PyErr>) -> Decoded<T> {
    Err(Problem::Fields(vec![FieldProblem { path: Vec::new(), message: message.into(), value, cause }]))
}

/// A document nested deeper than a model reads (another writer stored it, or a raw update): that
/// document's problem, so that a query's `on_decode_error` applies to it, never the read's.
fn too_deep<T>() -> Decoded<T> {
    problem(format!("documents and arrays nest more than {MAX_DEPTH} levels deep"))
}

fn mismatch<T>(kind: &Kind, tag: u8) -> Decoded<T> {
    problem(format!("expected {}, got BSON {}", kind.describe(), reader::type_name(tag)))
}

/// Adds a segment to the paths of a decoding error's problems.
fn at<T>(result: Decoded<T>, segment: impl Fn() -> Segment) -> Decoded<T> {
    result.map_err(|problem| match problem {
        Problem::Fields(mut problems) => {
            for problem in &mut problems {
                problem.path.push(segment());
            }
            Problem::Fields(problems)
        }
        fatal => fatal,
    })
}

/// The problems that a Python check found, as `(path, message)` pairs whose path lists field
/// names, positions and keys of dicts (`bsonic._schema.Key`, a subclass of `str`), outermost
/// first (as pydantic's `loc` does).
fn problems_of(found: &Bound<'_, PyAny>) -> PyResult<Vec<FieldProblem>> {
    let mut problems = Vec::new();
    for item in found.try_iter()? {
        let (path, message): (Bound<'_, PyAny>, String) = item?.extract()?;
        let mut segments = Vec::new();
        for segment in path.try_iter()? {
            let segment = segment?;
            if segment.is_instance_of::<PyInt>() {
                segments.push(Segment::Index(segment.extract()?));
            } else if segment.is_instance_of::<PyString>() && !segment.is_exact_instance_of::<PyString>() {
                segments.push(Segment::Key(segment.str()?.to_str()?.to_owned()));
            } else {
                segments.push(Segment::Field(segment.str()?.to_str()?.to_owned()));
            }
        }
        segments.reverse();
        problems.push(FieldProblem { path: segments, message, value: None, cause: None });
    }
    Ok(problems)
}

/// A problem as messages show it: `path: message`, and a model validator's (whose path ends in
/// `__model__`) at the document it validates, as `bsonic.errors.problem_text` writes it.
fn problem_text(path: &str, message: &str) -> String {
    if path == "__model__" {
        message.to_owned()
    } else if let Some(document) = path.strip_suffix(".__model__") {
        format!("{document}: {message}")
    } else {
        format!("{path}: {message}")
    }
}

/// `bsonic.errors.DocumentDecodeError` and `bsonic.errors.FieldError`.
static ERRORS: Cache<(Py<PyAny>, Py<PyAny>)> = Cache::new();

fn error_classes(py: Python<'_>) -> PyResult<&'static (Py<PyAny>, Py<PyAny>)> {
    ERRORS.get_or_try_init(py, || {
        let errors = py.import("bsonic.errors")?;
        Ok::<_, PyErr>((errors.getattr("DocumentDecodeError")?.unbind(), errors.getattr("FieldError")?.unbind()))
    })
}

/// The `DocumentDecodeError` of a document that does not fit `plan`: it names the model and the
/// fields, and carries the document's `_id` (`.id`) and a `FieldError` per field (`.errors`).
pub fn decode_error(py: Python<'_>, plan: &DocumentPlan, doc: &[u8], problems: Vec<FieldProblem>) -> PyErr {
    let build = || -> PyResult<PyErr> {
        let (error_class, field_error) = error_classes(py)?;
        let errors = PyList::empty(py);
        let mut summary = Vec::with_capacity(problems.len());
        let mut cause = None;
        // Keys as Python writes them (`labels['de']`), as in validation errors.
        let repr =
            |key: &str| PyString::new(py, key).repr().map_or_else(|_| format!("{key:?}"), |text| text.to_string());
        for problem in problems {
            let path = problem.render(repr);
            summary.push(problem_text(&problem.render_short(), &problem.message));
            errors.append(field_error.bind(py).call1((path, problem.message.as_str(), problem.value))?)?;
            cause = cause.or(problem.cause);
        }
        let id = match reader::find(doc, b"_id") {
            Ok(Some(element)) => Decoder::new(py)?.any(element.tag, element.value, 1).ok(),
            _ => None,
        };
        let message = format!("{}: a stored document does not fit the model: {}", plan.name, summary.join("; "));
        let kwargs = PyDict::new(py);
        kwargs.set_item(intern!(py, "model"), plan.cls.bind(py))?;
        kwargs.set_item(intern!(py, "id"), id)?;
        kwargs.set_item(intern!(py, "errors"), PyTuple::new(py, errors)?)?;
        let error = PyErr::from_value(error_class.bind(py).call((message,), Some(&kwargs))?);
        error.set_cause(py, cause);
        Ok(error)
    };
    build().unwrap_or_else(|error| error)
}

/// What a top-level document gets besides its fields.
pub struct Top<'a, 'py> {
    /// Keep the document's bytes in the plan's raw slot (for `save()`'s diff).
    pub keep_raw: bool,
    /// Leave fields the document lacks empty, rather than defaulted (a projection read them).
    pub partial: bool,
    /// Slots to set on the instance (its repository).
    pub bind: &'a [(Bound<'py, PyString>, Bound<'py, PyAny>)],
    /// Fill this instance rather than a new one (`refresh()`).
    pub target: Option<&'a Bound<'py, PyAny>>,
}

/// The value of `field` (the one that chooses the member of a union) in `doc`: under its key or
/// an old name, else its default's tag. A whole double in an `int` field is the int it holds, as
/// the field reads it (other writers store integers as doubles).
fn sibling_of(doc: &[u8], field: &crate::plan::Field, default: Option<&Tag>) -> Decoded<Sibling> {
    for key in std::iter::once(&field.key).chain(&field.read_names) {
        if let Some(element) = reader::find(doc, key)? {
            let mut tag = Tag::read(element.tag, element.value);
            if tag.is_none() && element.tag == reader::DOUBLE && matches!(field.kind, Kind::Int) {
                let number = reader::f64_le(element.value);
                if number.fract() == 0.0 && (-9.223_372_036_854_776e18..9.223_372_036_854_776e18).contains(&number) {
                    tag = Some(Tag::Int(number as i64));
                }
            }
            return Ok(Sibling::Found(tag));
        }
    }
    Ok(default.map_or(Sibling::Missing, |tag| Sibling::Found(Some(tag.clone()))))
}

/// Turns raw BSON into Python objects, for one call: it shares the key strings of the dicts it
/// builds.
pub struct Decoder<'py> {
    pub py: Python<'py>,
    types: &'static Types,
    utc: Bound<'py, PyTzInfo>,
    builder: Builder<'py>,
    keys: crate::plan::FxMap<Box<[u8]>, Py<PyString>>,
    /// Field values of the documents being decoded (a stack shared by nested documents).
    values: Vec<Option<Bound<'py, PyAny>>>,
    /// Whether the document being read validates what it builds (its model's
    /// `validate_reads=True`): pydantic validates the exact pydantic models it embeds too.
    validating: bool,
    /// Whether the call builds every pydantic model as `model_construct()` does, validating
    /// nothing (`decode_model(..., construct=True)`): the document as stored, which `save()`
    /// compares with, so that what a validated read changed is a change.
    constructing: bool,
    /// The repository reading the documents: the references they hold fetch through it.
    pub source: Option<Bound<'py, PyAny>>,
    /// What the field that chooses the member of the union being decoded holds (its holder's
    /// field, `field(chosen_by=...)`), set by [`Decoder::instance`] for that union alone.
    sibling: Sibling,
}

/// The value of the field that chooses the member of a union in another field of its document.
enum Sibling {
    /// No document is being read around the union (a value decoded alone).
    Unknown,
    /// The document has no such field, and the field has no default to read it as.
    Missing,
    /// The stored value (`None`: one that is not a str, an int or a bool).
    Found(Option<Tag>),
}

impl<'py> Decoder<'py> {
    /// A decoder for the current call.
    pub fn new(py: Python<'py>) -> PyResult<Self> {
        Ok(Self {
            py,
            types: types(py)?,
            utc: PyTzInfo::utc(py)?.to_owned(),
            builder: Builder::new(py)?,
            keys: crate::plan::FxMap::default(),
            values: Vec::with_capacity(64),
            validating: false,
            constructing: false,
            source: None,
            sibling: Sibling::Unknown,
        })
    }

    fn key(&mut self, key: &[u8]) -> Decoded<Bound<'py, PyString>> {
        if let Some(cached) = self.keys.get(key) {
            return Ok(cached.bind(self.py).clone());
        }
        let Ok(text) = PyString::from_bytes(self.py, key) else {
            return problem("a key is not valid UTF-8");
        };
        if self.keys.len() < MAX_CACHED_KEYS {
            self.keys.insert(key.into(), text.clone().unbind());
        }
        Ok(text)
    }

    fn text(&self, bytes: &[u8]) -> Decoded<Bound<'py, PyAny>> {
        match PyString::from_bytes(self.py, bytes) {
            Ok(text) => Ok(text.into_any()),
            // A problem of its document (another writer stored it), not of the response: the
            // read can go on with the next one.
            Err(_) => problem("a string is not valid UTF-8"),
        }
    }

    fn int(&self, value: i64) -> Decoded<Bound<'py, PyAny>> {
        let Ok(number) = value.into_pyobject(self.py);
        Ok(number.into_any())
    }

    fn datetime(&self, millis: i64) -> Decoded<Bound<'py, PyAny>> {
        let civil = bsonic_core::datetime::civil_from_millis(millis);
        if !(1..=9999).contains(&civil.year) {
            return problem("a date outside the years 1 to 9999 that Python supports");
        }
        Ok(PyDateTime::new(
            self.py,
            civil.year as i32,
            civil.month as u8,
            civil.day as u8,
            civil.hour as u8,
            civil.minute as u8,
            civil.second as u8,
            civil.microsecond as u32,
            Some(&self.utc),
        )?
        .into_any())
    }

    fn date(&self, millis: i64) -> Decoded<Bound<'py, PyAny>> {
        if millis.rem_euclid(86_400_000) != 0 {
            return problem("expected date, got a date that is not at midnight UTC");
        }
        let civil = bsonic_core::datetime::civil_from_millis(millis);
        if !(1..=9999).contains(&civil.year) {
            return problem("a date outside the years 1 to 9999 that Python supports");
        }
        Ok(PyDate::new(self.py, civil.year as i32, civil.month as u8, civil.day as u8)?.into_any())
    }

    fn timedelta(&self, millis: i64) -> Decoded<Bound<'py, PyAny>> {
        let days = millis.div_euclid(86_400_000);
        let rest = millis.rem_euclid(86_400_000);
        let Ok(days) = i32::try_from(days) else {
            return problem("a duration beyond what timedelta holds");
        };
        match PyDelta::new(self.py, days, (rest / 1000) as i32, (rest % 1000 * 1000) as i32, true) {
            Ok(delta) => Ok(delta.into_any()),
            Err(_) => problem("a duration beyond what timedelta holds"),
        }
    }

    fn uuid(&self, bytes: &[u8]) -> Decoded<Bound<'py, PyAny>> {
        let py = self.py;
        let arguments = PyDict::new(py);
        arguments.set_item(intern!(py, "bytes"), PyBytes::new(py, bytes))?;
        Ok(self.types.uuid.bind(py).call((), Some(&arguments))?)
    }

    fn decimal(&self, value: &[u8]) -> Decoded<Bound<'py, PyAny>> {
        let mut bytes = [0u8; 16];
        bytes.copy_from_slice(&value[..16]);
        let text = Decimal128::from_bytes(bytes).to_string();
        Ok(self.types.decimal.bind(self.py).call1((text,))?)
    }

    fn object_id(&self, value: &[u8]) -> Decoded<Bound<'py, PyAny>> {
        let mut bytes = [0u8; 12];
        bytes.copy_from_slice(&value[..12]);
        Ok(Bound::new(self.py, PyObjectId { bytes })?.into_any())
    }

    /// Any BSON value, as bsonic decodes documents without a model (ADR 0005).
    pub fn any(&mut self, tag: u8, value: &[u8], depth: usize) -> Decoded<Bound<'py, PyAny>> {
        let py = self.py;
        let types = self.types;
        Ok(match tag {
            reader::DOUBLE => PyFloat::new(py, reader::f64_le(value)).into_any(),
            reader::STRING | reader::SYMBOL => self.text(reader::string_value(value))?,
            reader::DOCUMENT => self.dict(value, depth + 1, None)?.into_any(),
            reader::ARRAY => {
                if depth > MAX_DEPTH {
                    return too_deep();
                }
                let list = PyList::empty(py);
                let mut elements = Elements::new(value);
                while let Some(element) = elements.next()? {
                    list.append(self.any(element.tag, element.value, depth + 1)?)?;
                }
                list.into_any()
            }
            reader::BINARY => {
                let (subtype, data) = reader::binary_value(value)?;
                match subtype {
                    0 => PyBytes::new(py, data).into_any(),
                    4 if data.len() == 16 => self.uuid(data)?,
                    _ => types.binary.bind(py).call1((PyBytes::new(py, data), subtype))?,
                }
            }
            reader::UNDEFINED | reader::NULL => py.None().into_bound(py),
            reader::OBJECT_ID => self.object_id(value)?,
            reader::BOOLEAN => PyBool::new(py, value[0] != 0).to_owned().into_any(),
            reader::DATETIME => {
                let millis = reader::i64_le(value);
                match self.datetime(millis) {
                    Ok(datetime) => datetime,
                    Err(_) => {
                        // (Its instant is a stored value: left out of the message.)
                        return Err(Problem::Fatal(InvalidResponseError::new_err(
                            "a datetime outside the years 1 to 9999 that Python supports",
                        )));
                    }
                }
            }
            reader::REGEX => {
                let first = value.iter().position(|&byte| byte == 0).unwrap_or(0);
                let pattern =
                    std::str::from_utf8(&value[..first]).map_err(|_| Invalid("a regex is not valid UTF-8"))?;
                let options = std::str::from_utf8(&value[first + 1..value.len() - 1])
                    .map_err(|_| Invalid("regex options are not valid UTF-8"))?;
                types.stored_regex.bind(py).call1((pattern, options))?
            }
            reader::JAVASCRIPT => types.code.bind(py).call1((self.text(reader::string_value(value))?,))?,
            reader::CODE_WITH_SCOPE => {
                let code_length = reader::i32_at(value, 4)?;
                if code_length < 1 || 8 + code_length as usize > value.len() {
                    return Err(Invalid("JavaScript code with scope has a wrong length").into());
                }
                let code_end = 8 + code_length as usize;
                let code = self.text(&value[8..code_end - 1])?;
                let scope = &value[code_end..];
                reader::check_document(scope)?;
                let scope = self.dict(scope, depth + 1, None)?;
                types.code.bind(py).call1((code, scope))?
            }
            reader::INT32 => self.int(i64::from(reader::i32_le(value)))?,
            reader::INT64 => self.int(reader::i64_le(value))?,
            reader::TIMESTAMP => {
                let increment = reader::i32_le(value) as u32;
                let time = reader::i32_le(&value[4..]) as u32;
                types.timestamp.bind(py).call1((time, increment))?
            }
            reader::DECIMAL128 => self.decimal(value)?,
            reader::MIN_KEY => types.min_key.bind(py).call0()?,
            reader::MAX_KEY => types.max_key.bind(py).call0()?,
            reader::DB_POINTER => {
                return Err(Problem::Fatal(InvalidResponseError::new_err(
                    "a DBPointer value (deprecated since MongoDB 1.x) cannot be read: convert it to a DBRef document",
                )));
            }
            _ => return Err(Invalid("an element has an unknown type").into()),
        })
    }

    /// A document as a dict of its stored names and values, as a discriminator function is given
    /// it (`Kind::Tagged`'s `choose`); `None` when a value has no Python form (a date beyond year 9999).
    pub fn stored(&mut self, doc: &[u8], depth: usize) -> PyResult<Option<Bound<'py, PyDict>>> {
        match self.dict(doc, depth, None) {
            Ok(dict) => Ok(Some(dict)),
            Err(Problem::Fields(_)) => Ok(None),
            Err(Problem::Fatal(error)) => Err(error),
        }
    }

    /// A document as a dict, its values decoded as `kind` (any value when `None`).
    fn dict(&mut self, doc: &[u8], depth: usize, kind: Option<&Kind>) -> Decoded<Bound<'py, PyDict>> {
        if depth > MAX_DEPTH {
            return too_deep();
        }
        let dict = PyDict::new(self.py);
        let mut elements = Elements::new(doc);
        let mut problems = Vec::new();
        while let Some(element) = elements.next()? {
            let key = self.key(element.key)?;
            let value = match kind {
                None => self.any(element.tag, element.value, depth),
                Some(kind) => at(self.value(kind, element.tag, element.value, depth), || Segment::Key(key.to_string())),
            };
            match value {
                Ok(value) => dict.set_item(key, value)?,
                Err(Problem::Fields(found)) => problems.extend(found),
                Err(fatal) => return Err(fatal),
            }
        }
        if problems.is_empty() { Ok(dict) } else { Err(Problem::Fields(problems)) }
    }

    /// The elements of an array, decoded as `kind`.
    fn elements(&mut self, array: &[u8], kind: &Kind, depth: usize) -> Decoded<Vec<Bound<'py, PyAny>>> {
        if depth > MAX_DEPTH {
            return too_deep();
        }
        let mut items = Vec::new();
        let mut problems = Vec::new();
        let mut elements = Elements::new(array);
        let mut index = 0;
        while let Some(element) = elements.next()? {
            match at(self.value(kind, element.tag, element.value, depth + 1), || Segment::Index(index)) {
                Ok(item) => items.push(item),
                Err(Problem::Fields(found)) => problems.extend(found),
                Err(fatal) => return Err(fatal),
            }
            index += 1;
        }
        if problems.is_empty() { Ok(items) } else { Err(Problem::Fields(problems)) }
    }

    /// A `bsonic.Ref` of the stored id `value` (of BSON type `tag`) of a document of `reference.model`.
    fn reference(
        &mut self,
        reference: &crate::plan::Reference,
        tag: u8,
        value: &[u8],
        depth: usize,
    ) -> Decoded<Bound<'py, PyAny>> {
        let py = self.py;
        let id = match (&reference.inner, tag) {
            // The bytes, without an ObjectId object (built when `ref.id` is read).
            (Kind::ObjectId, reader::OBJECT_ID) => {
                let mut bytes = [0u8; 12];
                bytes.copy_from_slice(&value[..12]);
                Id::ObjectId(bytes)
            }
            (inner, _) => Id::of(self.value(inner, tag, value, depth)?),
        };
        let source = self.source.as_ref().map(|source| source.clone().unbind());
        Ok(Bound::new(py, PyReference::read(reference.model.clone_ref(py), id, source))?.into_any())
    }

    /// A value of a field of kind `kind`, checked against it.
    pub fn value(&mut self, kind: &Kind, tag: u8, value: &[u8], depth: usize) -> Decoded<Bound<'py, PyAny>> {
        let py = self.py;
        match kind {
            Kind::Any => self.any(tag, value, depth),
            Kind::Str => match tag {
                reader::STRING | reader::SYMBOL => self.text(reader::string_value(value)),
                _ => mismatch(kind, tag),
            },
            Kind::Int => match tag {
                reader::INT32 => self.int(i64::from(reader::i32_le(value))),
                reader::INT64 => self.int(reader::i64_le(value)),
                reader::DOUBLE => {
                    let number = reader::f64_le(value);
                    // Whole doubles in the range of int64: other writers store integers as doubles.
                    if number.fract() == 0.0 && (-9.223_372_036_854_776e18..9.223_372_036_854_776e18).contains(&number)
                    {
                        self.int(number as i64)
                    } else {
                        problem("expected int, got a double that is not a whole number")
                    }
                }
                reader::DECIMAL128 => {
                    let decimal = self.decimal(value)?;
                    let whole = decimal.call_method0(intern!(py, "to_integral_value"))?;
                    if decimal.call_method0(intern!(py, "is_finite"))?.is_truthy()? && decimal.eq(&whole)? {
                        Ok(py.get_type::<pyo3::types::PyInt>().call1((whole,))?)
                    } else {
                        problem("expected int, got a decimal that is not a whole number")
                    }
                }
                _ => mismatch(kind, tag),
            },
            Kind::Float => match tag {
                reader::DOUBLE => Ok(PyFloat::new(py, reader::f64_le(value)).into_any()),
                reader::INT32 => Ok(PyFloat::new(py, f64::from(reader::i32_le(value))).into_any()),
                reader::INT64 => {
                    let number = reader::i64_le(value);
                    if (-EXACT_DOUBLE..=EXACT_DOUBLE).contains(&number) {
                        Ok(PyFloat::new(py, number as f64).into_any())
                    } else {
                        problem("expected float, got an int64 that a double cannot hold exactly")
                    }
                }
                _ => mismatch(kind, tag),
            },
            Kind::Decimal => match tag {
                reader::DECIMAL128 => self.decimal(value),
                reader::INT32 => Ok(self.types.decimal.bind(py).call1((reader::i32_le(value),))?),
                reader::INT64 => Ok(self.types.decimal.bind(py).call1((reader::i64_le(value),))?),
                _ => mismatch(kind, tag),
            },
            Kind::Bool => match tag {
                reader::BOOLEAN => Ok(PyBool::new(py, value[0] != 0).to_owned().into_any()),
                _ => mismatch(kind, tag),
            },
            Kind::Bytes => match tag {
                reader::BINARY => match reader::binary_value(value)? {
                    (0, data) => Ok(PyBytes::new(py, data).into_any()),
                    (subtype, _) => problem(format!("expected bytes (binary subtype 0), got binary subtype {subtype}")),
                },
                _ => mismatch(kind, tag),
            },
            Kind::Binary => match tag {
                reader::BINARY => {
                    let (subtype, data) = reader::binary_value(value)?;
                    Ok(self.types.binary.bind(py).call1((PyBytes::new(py, data), subtype))?)
                }
                _ => mismatch(kind, tag),
            },
            Kind::DateTime => match tag {
                reader::DATETIME => self.datetime(reader::i64_le(value)),
                _ => mismatch(kind, tag),
            },
            Kind::Date => match tag {
                reader::DATETIME => self.date(reader::i64_le(value)),
                _ => mismatch(kind, tag),
            },
            Kind::TimeDelta => match tag {
                reader::INT64 => self.timedelta(reader::i64_le(value)),
                reader::INT32 => self.timedelta(i64::from(reader::i32_le(value))),
                _ => mismatch(kind, tag),
            },
            Kind::Uuid => match tag {
                reader::BINARY => match reader::binary_value(value)? {
                    (4, data) if data.len() == 16 => self.uuid(data),
                    (4, data) => problem(format!(
                        "expected a UUID of 16 bytes (binary subtype 4), got {} bytes of binary subtype 4",
                        data.len()
                    )),
                    (3, _) => problem(
                        "expected UUID (binary subtype 4), got binary subtype 3, the legacy representation of older \
                         drivers: declare the field with codec=bsonic.UUIDCodec(legacy=\"python\", \"java\" or \
                         \"csharp\") to read it",
                    ),
                    (subtype, _) => problem(format!("expected UUID (binary subtype 4), got binary subtype {subtype}")),
                },
                _ => mismatch(kind, tag),
            },
            Kind::ObjectId => match tag {
                reader::OBJECT_ID => self.object_id(value),
                _ => mismatch(kind, tag),
            },
            Kind::Enum(choices) | Kind::Literal(choices) => match Tag::read(tag, value) {
                Some(found) => match choices.by_tag.get(&found) {
                    Some(member) => Ok(member.bind(py).clone()),
                    None => problem(format!("a value that {} does not declare", choices.name)),
                },
                None => mismatch(kind, tag),
            },
            Kind::List(inner) | Kind::Tuple(inner) | Kind::Set(inner) | Kind::FrozenSet(inner) => {
                if tag != reader::ARRAY {
                    return mismatch(kind, tag);
                }
                let items = self.elements(value, inner, depth)?;
                let count = items.len();
                Ok(match kind {
                    Kind::List(_) => PyList::new(py, items)?.into_any(),
                    Kind::Tuple(_) => PyTuple::new(py, items)?.into_any(),
                    Kind::Set(_) => {
                        let set = PySet::new(py, items)?;
                        if set.len() != count {
                            return problem("expected a set, got an array with duplicates");
                        }
                        set.into_any()
                    }
                    _ => {
                        let set = PyFrozenSet::new(py, items)?;
                        if set.len() != count {
                            return problem("expected a frozenset, got an array with duplicates");
                        }
                        set.into_any()
                    }
                })
            }
            Kind::Dict(inner) => match tag {
                reader::DOCUMENT => Ok(self.dict(value, depth + 1, Some(inner))?.into_any()),
                _ => mismatch(kind, tag),
            },
            Kind::Document(plan) => match tag {
                reader::DOCUMENT => {
                    if depth > MAX_DEPTH {
                        return too_deep();
                    }
                    self.instance(plan.bind(py), value, None, depth + 1, false)
                }
                _ => mismatch(kind, tag),
            },
            Kind::Optional(inner) => match tag {
                reader::NULL | reader::UNDEFINED => Ok(py.None().into_bound(py)),
                _ => self.value(inner, tag, value, depth),
            },
            Kind::Union(union) => match union.by_type[tag as usize] {
                0 => mismatch(kind, tag),
                position => self.value(&union.members[position as usize - 1], tag, value, depth),
            },
            Kind::Tagged(tagged) => {
                if tag != reader::DOCUMENT {
                    return mismatch(kind, tag);
                }
                if let Some(sibling) = &tagged.sibling {
                    let name = String::from_utf8_lossy(sibling);
                    let plan = match std::mem::replace(&mut self.sibling, Sibling::Unknown) {
                        Sibling::Found(Some(found)) => match tagged.plans.get(&found) {
                            Some(plan) => plan,
                            // The value may be data (a free `str` from a request): its type only,
                            // and the value in the `FieldError`'s `.value`.
                            None => {
                                return problem_of(
                                    format!(
                                        "the document's {name} is {} that chooses no member of {}",
                                        crate::codec::with_article(found.type_name()),
                                        tagged.name
                                    ),
                                    Some(found.to_python(py)?),
                                    None,
                                );
                            }
                        },
                        Sibling::Found(None) => {
                            return problem(format!(
                                "the document's {name} is not a value that chooses a member of {}",
                                tagged.name
                            ));
                        }
                        Sibling::Missing => {
                            return problem(format!(
                                "a document without {name}, which chooses the member of {}",
                                tagged.name
                            ));
                        }
                        Sibling::Unknown => {
                            return problem(format!(
                                "{} is chosen by {name}, a field of the document that holds it, and was read without \
                                 that document",
                                tagged.name
                            ));
                        }
                    };
                    if depth > MAX_DEPTH {
                        return too_deep();
                    }
                    return self.instance(plan.bind(py), value, None, depth + 1, false);
                }
                if let Some(choose) = &tagged.choose {
                    let stored = self.dict(value, depth + 1, None)?;
                    let chosen = match choose.bind(py).call1((stored,)) {
                        Ok(chosen) => chosen,
                        // As a codec's `decode()`: any `Exception` but `MemoryError` (a `KeyError` of a
                        // document that lacks a key) is a document it cannot read, which
                        // `on_decode_error` decides about; what is not an `Exception` stops the read.
                        Err(error)
                            if error.is_instance_of::<pyo3::exceptions::PyException>(py)
                                && !error.is_instance_of::<pyo3::exceptions::PyMemoryError>(py) =>
                        {
                            // Its text may quote the document: the exception is the error's
                            // `__cause__`, the message names its class.
                            let kind = error.get_type(py).qualname().map(|name| name.to_string());
                            let kind = kind.unwrap_or_else(|_| "an exception".to_owned());
                            return problem_of(
                                format!(
                                    "the discriminator function of {} cannot read the stored document: it raised {kind}",
                                    tagged.name
                                ),
                                None,
                                Some(error),
                            );
                        }
                        Err(error) => return Err(Problem::Fatal(error)),
                    };
                    return match Tag::of(&chosen)?.and_then(|found| tagged.plans.get(&found)) {
                        Some(plan) => {
                            if depth > MAX_DEPTH {
                                return too_deep();
                            }
                            self.instance(plan.bind(py), value, None, depth + 1, false)
                        }
                        None => problem_of(
                            format!(
                                "a document whose discriminator function gave {}, a tag that {} does not declare",
                                crate::codec::described(&chosen),
                                tagged.name
                            ),
                            Some(crate::codec::unwrapped_choice(&chosen).unbind()),
                            None,
                        ),
                    };
                }
                let Some(element) = reader::find(value, &tagged.key)? else {
                    return problem(format!(
                        "a document without the discriminator {:?} that {} needs",
                        String::from_utf8_lossy(&tagged.key),
                        tagged.name
                    ));
                };
                match Tag::read(element.tag, element.value).and_then(|found| tagged.plans.get(&found)) {
                    Some(plan) => {
                        if depth > MAX_DEPTH {
                            return too_deep();
                        }
                        self.instance(plan.bind(py), value, None, depth + 1, false)
                    }
                    None => problem(format!("a discriminator value that {} does not declare", tagged.name)),
                }
            }
            Kind::Ref(reference) => self.reference(reference, tag, value, depth),
            Kind::Refs(references) => {
                if tag != reader::DOCUMENT {
                    return mismatch(kind, tag);
                }
                // Exactly `{"model": name, "id": id}`, in that order: what conditions compare.
                let mut elements = reader::Elements::new(value);
                let first = elements.next()?;
                let second = elements.next()?;
                let (Some(model), Some(id), None) = (first, second, elements.next()?) else {
                    return problem(format!(
                        "{} is stored as {{\"model\": name, \"id\": id}}, got a document of other keys",
                        references.name
                    ));
                };
                if model.key != b"model" || id.key != b"id" {
                    // (The keys are another writer's: left out of the message.)
                    return problem(format!(
                        "{} is stored as {{\"model\": name, \"id\": id}}, in that order, got a document of two other \
                         keys, or of these in another order",
                        references.name,
                    ));
                }
                if model.tag != reader::STRING {
                    return problem(format!(
                        "{} names its model with a string, got {}",
                        references.name,
                        reader::type_name(model.tag)
                    ));
                }
                let name = reader::string_value(model.value);
                match references.members.iter().find(|(stored, _)| **stored == *name) {
                    Some((_, reference)) => self.reference(reference, id.tag, id.value, depth),
                    // The stored name is the document's (another writer's): its `.value`, not the message.
                    None => problem_of(
                        format!("a reference to a model that {} does not declare", references.name),
                        Some(PyString::new(py, &String::from_utf8_lossy(name)).into_any().unbind()),
                        None,
                    ),
                }
            }
            Kind::Codec(codec) => {
                let stored = self.value(&codec.inner, tag, value, depth)?;
                let found = codec.codec.bind(py);
                // A value that a validated read leaves in its stored form for pydantic (a type
                // stored as pydantic dumps it): built here, since nothing validates it after.
                let method = if self.constructing && found.hasattr(intern!(py, "__bsonic_construct__"))? {
                    intern!(py, "__bsonic_construct__")
                } else {
                    intern!(py, "decode")
                };
                match found.call_method1(method, (stored,)) {
                    Ok(decoded) => Ok(decoded),
                    Err(error)
                        if error.is_instance_of::<PyValueError>(py)
                            || error.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
                    {
                        problem(format!("{} cannot read the stored value: {}", codec.name, error.value(py)))
                    }
                    // Any other exception of a codec's `decode()` (a `KeyError` of a document that
                    // lacks a key, an `AttributeError`, ...) is a value it cannot read too, which
                    // `on_decode_error` decides about, named by its class: its text is incidental and
                    // may quote the stored value (a `KeyError` quotes a key of the document), so the
                    // exception is the error's `__cause__`. Not `MemoryError`, nor what is not an
                    // `Exception` (`KeyboardInterrupt`, `SystemExit`): those stop the read.
                    Err(error)
                        if error.is_instance_of::<pyo3::exceptions::PyException>(py)
                            && !error.is_instance_of::<pyo3::exceptions::PyMemoryError>(py) =>
                    {
                        let kind = error.get_type(py).qualname().map(|name| name.to_string());
                        let kind = kind.unwrap_or_else(|_| "an exception".to_owned());
                        problem_of(
                            format!("{} cannot read the stored value: it raised {kind}", codec.name),
                            None,
                            Some(error),
                        )
                    }
                    Err(error) => Err(Problem::Fatal(error)),
                }
            }
        }
    }

    /// The plan a document of a polymorphic model is read with: its entity's, else `plan` itself.
    fn entity_plan(&self, plan: &Bound<'py, DocumentPlan>, doc: &[u8]) -> Decoded<Option<Bound<'py, DocumentPlan>>> {
        let body = plan.get().body()?;
        let Some(entities) = &body.entities else { return Ok(None) };
        if !entities.active.load(Ordering::Acquire) && entities.fallback {
            return Ok(None); // not polymorphic (yet): no need to search the document
        }
        let found = reader::find(doc, &entities.key)?;
        if let Some(element) = found
            && let Some(tag) = Tag::read(element.tag, element.value)
            && let Some(sub) = entities.plans.read().get(&tag).map(|plan| plan.clone_ref(self.py))
        {
            return Ok(Some(sub.into_bound(self.py)));
        }
        if entities.fallback {
            return Ok(None);
        }
        problem(format!(
            "{} is abstract, and the document's {:?} names no class",
            plan.get().name,
            String::from_utf8_lossy(&entities.key)
        ))
    }

    /// A document as an instance of `plan`'s class (or of the class its entity names).
    pub fn instance(
        &mut self,
        plan: &Bound<'py, DocumentPlan>,
        doc: &[u8],
        top: Option<&Top<'_, 'py>>,
        depth: usize,
        resolved: bool,
    ) -> Decoded<Bound<'py, PyAny>> {
        if !resolved
            && let Some(sub) = self.entity_plan(plan, doc)?
            && !sub.is(plan)
        {
            return self.instance(&sub, doc, top, depth, true);
        }
        let py = self.py;
        let plan_ref = plan.get();
        let body = plan_ref.body()?;
        if top.is_some() {
            self.validating = body.validate_reads && !self.constructing;
        }
        let fields = &body.fields;
        let count = fields.len();
        let base = self.values.len();
        self.values.resize(base + count, None);
        // Whether a field's value came from one of its old names (its own key wins).
        let mut from_old = 0u64;
        let mut extras: Option<Bound<'py, PyDict>> = None;
        let mut problems: Vec<FieldProblem> = Vec::new();
        // The type attribute of a class that has an entity: the encoder writes it back. (A class
        // without one keeps the key with the undeclared ones, so that `put()` keeps it.)
        let entity_key = body.entity.as_ref().map(|(key, _)| key);
        let pydantic = body.pydantic.as_ref();
        // Which fields the document holds (an exact pydantic model's fields set).
        let mut present: Vec<bool> = Vec::new();
        let result = (|| -> Decoded<()> {
            let mut elements = Elements::new(doc);
            let mut expected = 0usize;
            while let Some(Element { tag, key, value }) = elements.next()? {
                let found = if expected < count && *fields[expected].key == *key {
                    Some((expected, false))
                } else {
                    body.by_key.get(key).copied()
                };
                let Some((position, old)) = found else {
                    if entity_key.is_some_and(|entity| **entity == *key) {
                        continue;
                    }
                    match body.undeclared {
                        Undeclared::Keep => {
                            let masked = || Segment::Key(String::from_utf8_lossy(key).into_owned());
                            let decoded = match at(self.key(key), masked) {
                                Ok(name) => at(self.any(tag, value, depth), masked).map(|decoded| (name, decoded)),
                                Err(problem) => Err(problem),
                            };
                            match decoded {
                                Ok((name, decoded)) => {
                                    extras.get_or_insert_with(|| PyDict::new(py)).set_item(name, decoded)?;
                                }
                                Err(Problem::Fields(found)) => problems.extend(found),
                                Err(fatal) => return Err(fatal),
                            }
                        }
                        // The key, a stored name that another writer chose, is data: messages
                        // mask it (`[…]`), and the `FieldError`'s path holds it.
                        Undeclared::Forbid => problems.push(FieldProblem {
                            path: vec![Segment::Key(String::from_utf8_lossy(key).into_owned())],
                            message: "a key that no field declares (the model is undeclared=\"forbid\")".to_owned(),
                            value: None,
                            cause: None,
                        }),
                    }
                    continue;
                };
                expected = position + 1;
                let slot = base + position;
                if self.values[slot].is_some() && (old || position >= 64 || from_old & (1 << position) == 0) {
                    continue; // read already, under its own key
                }
                let field = &fields[position];
                if matches!(field.missing, Missing::Computed) {
                    continue; // computed again by the instance's property
                }
                if let Some(chosen) = &field.chosen_by {
                    self.sibling = sibling_of(doc, &fields[chosen.position], chosen.default.as_ref())?;
                }
                let decoded = self.value(&field.kind, tag, value, depth);
                self.sibling = Sibling::Unknown;
                match at(decoded, || Segment::Field(field.label.clone())) {
                    Ok(decoded) => {
                        self.values[slot] = Some(decoded);
                        if old && position < 64 {
                            from_old |= 1 << position;
                        } else if position < 64 {
                            from_old &= !(1 << position);
                        }
                    }
                    Err(Problem::Fields(found)) => problems.extend(found),
                    Err(fatal) => return Err(fatal),
                }
            }
            if let Some(pydantic) = pydantic {
                if (!pydantic.exact || self.validating) && !self.constructing {
                    return Ok(()); // pydantic gives defaults, and reports the fields it needs
                }
                present = (base..base + count).map(|slot| self.values[slot].is_some()).collect();
            }
            let partial = top.is_some_and(|top| top.partial);
            for (position, field) in fields.iter().enumerate() {
                let slot = base + position;
                if self.values[slot].is_some() || partial {
                    continue;
                }
                match &field.missing {
                    // Pydantic would fill it (a factory that takes the validated data): left out.
                    Missing::Required if self.constructing => {}
                    // (Unless its stored value was the problem.)
                    Missing::Required
                        if !problems.iter().any(|problem| {
                            matches!(problem.path.last(), Some(Segment::Field(label)) if *label == field.label)
                        }) =>
                    {
                        problems.push(FieldProblem {
                            path: vec![Segment::Field(field.label.clone())],
                            message: "a required field is missing".to_owned(),
                            value: None,
                            cause: None,
                        })
                    }
                    Missing::Required => {}
                    Missing::Empty | Missing::Computed => {}
                    Missing::Value(value) => self.values[slot] = Some(value.bind(py).clone()),
                    Missing::Factory(factory) => self.values[slot] = Some(factory.bind(py).call0()?),
                    // The document does not fit already: the factory would read what is not there.
                    Missing::FactoryValues(_) if !problems.is_empty() => {}
                    Missing::FactoryValues(factory) => {
                        // The values of the fields before this one, as they read (defaults included).
                        let earlier = PyDict::new(py);
                        for (before, other) in fields[..position].iter().enumerate() {
                            if let Some(value) = &self.values[base + before] {
                                earlier.set_item(other.name.bind(py), value)?;
                            }
                        }
                        self.values[slot] = Some(factory.bind(py).call1((earlier,))?);
                    }
                }
            }
            Ok(())
        })();
        if let Err(fatal) = result {
            self.values.truncate(base);
            return Err(fatal);
        }
        if !problems.is_empty() {
            self.values.truncate(base);
            return Err(Problem::Fields(problems));
        }
        if let Some(pydantic) = pydantic {
            let built = if (pydantic.exact && !self.validating) || self.constructing {
                self.construct(plan_ref, body, base, &present, extras.as_ref(), top, doc).map_err(Problem::from)
            } else {
                self.validated(body, pydantic, base, extras, top, doc)
            };
            self.values.truncate(base);
            return built;
        }
        let built = (|| -> PyResult<Bound<'py, PyAny>> {
            let instance = match top.and_then(|top| top.target) {
                Some(target) => target.clone(),
                None => self.builder.new_instance(plan_ref.cls.bind(py))?,
            };
            let refill = top.is_some_and(|top| top.target.is_some());
            for (position, field) in fields.iter().enumerate() {
                match &self.values[base + position] {
                    Some(value) => self.builder.set_field(&instance, field.name.bind(py), value)?,
                    None if refill && !matches!(field.missing, Missing::Computed) => {
                        self.builder.clear_field(&instance, field.name.bind(py))?
                    }
                    None => {}
                }
            }
            self.state(&instance, body, extras.as_ref(), top, doc)?;
            Ok(instance)
        })();
        self.values.truncate(base);
        let instance = built?;
        if let (Some(check), Some(_), false) = (&body.check, top, self.constructing) {
            let found = check.bind(py).call1((&instance,))?;
            if !found.is_none() {
                return Err(Problem::Fields(problems_of(&found)?));
            }
        }
        Ok(instance)
    }

    /// An instance of an exact pydantic model, built as `model_construct()` builds one: its
    /// `__dict__` holds the field values, and its fields set the fields that the document holds.
    #[allow(clippy::too_many_arguments)]
    fn construct(
        &self,
        plan: &DocumentPlan,
        body: &Body,
        base: usize,
        present: &[bool],
        extras: Option<&Bound<'py, PyDict>>,
        top: Option<&Top<'_, 'py>>,
        doc: &[u8],
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        let dict = PyDict::new(py);
        let fields_set = PySet::empty(py)?;
        for (position, field) in body.fields.iter().enumerate() {
            if let Some(value) = &self.values[base + position] {
                let name = field.name.bind(py);
                dict.set_item(name, value)?;
                if present.get(position).copied().unwrap_or(true) {
                    fields_set.add(name)?;
                }
            }
        }
        let instance = match top.and_then(|top| top.target) {
            Some(target) => target.clone(),
            None => self.builder.new_instance(plan.cls.bind(py))?,
        };
        let none = py.None().into_bound(py);
        self.builder.set_pydantic(&instance, dict.as_any(), fields_set.as_any(), &none, &none)?;
        self.state(&instance, body, extras, top, doc)?;
        Ok(instance)
    }

    /// An instance of a pydantic model that pydantic validates: from a dict of the values the
    /// document holds, under the keys pydantic reads them from.
    fn validated(
        &self,
        body: &Body,
        pydantic: &Pydantic,
        base: usize,
        extras: Option<Bound<'py, PyDict>>,
        top: Option<&Top<'_, 'py>>,
        doc: &[u8],
    ) -> Decoded<Bound<'py, PyAny>> {
        let py = self.py;
        let input = PyDict::new(py);
        for (position, key) in pydantic.inputs.iter().enumerate() {
            if let Some(value) = &self.values[base + position] {
                input.set_item(key.bind(py), value)?;
            }
        }
        let mut kept = extras;
        if pydantic.extra_allow
            && let Some(found) = kept.take()
        {
            // To pydantic, which keeps them in `__pydantic_extra__`: but a key that pydantic would
            // read as a field's (another field's alias) stays bsonic's.
            for (key, value) in found.iter() {
                if input.contains(&key)? {
                    kept.get_or_insert_with(|| PyDict::new(py)).set_item(key, value)?;
                } else {
                    input.set_item(key, value)?;
                }
            }
        }
        let validate = pydantic.validate.bind(py);
        let validated = if pydantic.exact {
            // An exact model that a read validates (`validate_reads=True`): its inputs are its
            // fields' names, which pydantic reads whatever its aliases.
            let by_name = PyDict::new(py);
            by_name.set_item(intern!(py, "by_alias"), false)?;
            by_name.set_item(intern!(py, "by_name"), true)?;
            validate.call((input,), Some(&by_name))
        } else {
            validate.call1((input,))
        };
        let validated = match validated {
            Ok(instance) => instance,
            Err(error) if error.is_instance(py, pydantic.error.bind(py)) => {
                let found = pydantic.problems.bind(py).call1((error.value(py),))?;
                return Err(Problem::Fields(problems_of(&found)?));
            }
            Err(error) => return Err(Problem::Fatal(error)),
        };
        let instance = match top.and_then(|top| top.target) {
            Some(target) => {
                let state = |name: &Bound<'py, PyString>| -> PyResult<Bound<'py, PyAny>> {
                    Ok(self.builder.get_slot(&validated, name)?.unwrap_or_else(|| py.None().into_bound(py)))
                };
                self.builder.set_pydantic(
                    target,
                    &state(intern!(py, "__dict__"))?,
                    &state(intern!(py, "__pydantic_fields_set__"))?,
                    &state(intern!(py, "__pydantic_extra__"))?,
                    &state(intern!(py, "__pydantic_private__"))?,
                )?;
                target.clone()
            }
            None => validated,
        };
        self.state(&instance, body, kept.as_ref(), top, doc)?;
        Ok(instance)
    }

    /// Sets bsonic's own state of an instance built (or refilled): its undeclared keys, and for a
    /// top-level instance its stored document and its repository. Slots of native models and of
    /// `bsonic.PydanticModel`; a plain pydantic model (embedded) keeps its undeclared keys in its
    /// `__dict__`, whose keys pydantic leaves out of `model_dump()` and comparisons, or with its
    /// private attributes when it is `extra="allow"` ([`Body::private_extra`]).
    fn state(
        &self,
        instance: &Bound<'py, PyAny>,
        body: &Body,
        extras: Option<&Bound<'py, PyDict>>,
        top: Option<&Top<'_, 'py>>,
        doc: &[u8],
    ) -> PyResult<()> {
        let py = self.py;
        let refill = top.is_some_and(|top| top.target.is_some());
        if let Some(slot) = &body.extra_slot {
            // Left empty when there are none: one call less for each instance read (the encoder
            // reads an empty slot as no undeclared keys).
            match extras {
                Some(extras) if body.private_extra() => {
                    self.builder.set_private(instance, slot.bind(py), extras.as_any())?
                }
                Some(extras) => self.builder.set_field(instance, slot.bind(py), extras.as_any())?,
                None if refill => self.builder.set_field(instance, slot.bind(py), &py.None().into_bound(py))?,
                None => {}
            }
        }
        if let Some(top) = top {
            if let Some(slot) = &body.raw_slot {
                if top.keep_raw {
                    self.builder.set_field(instance, slot.bind(py), PyBytes::new(py, doc).as_any())?;
                } else if refill {
                    self.builder.clear_field(instance, slot.bind(py))?;
                }
            }
            for (name, value) in top.bind {
                self.builder.set_field(instance, name, value)?;
            }
        }
        Ok(())
    }
}

/// Decodes one whole document (`doc`) as an instance of `plan`'s class, or raises
/// `DocumentDecodeError`.
pub fn decode_instance<'py>(
    decoder: &mut Decoder<'py>,
    plan: &Bound<'py, DocumentPlan>,
    doc: &[u8],
    top: &Top<'_, 'py>,
) -> PyResult<Bound<'py, PyAny>> {
    reader::check_document(doc).map_err(|error| InvalidResponseError::new_err(format!("invalid BSON: {error}")))?;
    match decoder.instance(plan, doc, Some(top), 1, false) {
        Ok(instance) => Ok(instance),
        Err(Problem::Fatal(error)) => Err(error),
        Err(Problem::Fields(problems)) => Err(decode_error(decoder.py, plan.get(), doc, problems)),
    }
}

/// Slots set on every instance a call decodes: `(slot name, value)` pairs.
type Bind<'py> = Option<Vec<(Bound<'py, PyString>, Bound<'py, PyAny>)>>;

/// The repository that `bind` binds the instances to (`_bsonic_repo`): the references they hold
/// fetch through it.
fn repository<'py>(bind: &[(Bound<'py, PyString>, Bound<'py, PyAny>)]) -> Option<Bound<'py, PyAny>> {
    bind.iter().find(|(name, _)| name.to_str().is_ok_and(|name| name == "_bsonic_repo")).map(|(_, value)| value.clone())
}

/// Decodes the BSON document `data` as an instance of `plan`'s class (or of the class its entity
/// names), without running `__init__` or validation.
///
/// `keep_raw` keeps `data` in the plan's raw slot (for `save()`'s diff); `partial` leaves the
/// fields that `data` lacks empty, rather than defaulted (a projection read them); `bind` sets
/// slots of the instance (the repository in `_bsonic_repo` is also what the references it holds
/// fetch through); `target` fills that instance rather than a new one; `construct` builds every
/// pydantic model it holds as `model_construct()` does, validating nothing and checking no bounds
/// (the document as stored, before what validators change; a field that only pydantic fills is
/// left out). Raises `DocumentDecodeError` when the document does not fit.
#[pyfunction]
#[pyo3(signature = (plan, data, *, keep_raw = true, partial = false, bind = None, target = None, construct = false))]
pub fn decode_model<'py>(
    plan: &Bound<'py, DocumentPlan>,
    data: &[u8],
    keep_raw: bool,
    partial: bool,
    bind: Bind<'py>,
    target: Option<Bound<'py, PyAny>>,
    construct: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let py = plan.py();
    let bind = bind.unwrap_or_default();
    let top = Top { keep_raw, partial, bind: &bind, target: target.as_ref() };
    let mut decoder = Decoder::new(py)?;
    decoder.constructing = construct;
    decoder.source = repository(&bind);
    decode_instance(&mut decoder, plan, data, &top)
}

/// Decodes the documents of a raw batch as instances of `plan`'s class (see [`decode_model`]).
///
/// With `errors` (a list), a document that does not fit is left out, and `(position,
/// DocumentDecodeError)` is appended to it; without, the first such document raises.
#[pyfunction]
#[pyo3(signature = (plan, batch, *, keep_raw = true, partial = false, bind = None, errors = None))]
pub fn decode_models<'py>(
    plan: &Bound<'py, DocumentPlan>,
    batch: &crate::raw::PyRawBatch,
    keep_raw: bool,
    partial: bool,
    bind: Bind<'py>,
    errors: Option<Bound<'py, PyList>>,
) -> PyResult<Bound<'py, PyList>> {
    let py = plan.py();
    let bind = bind.unwrap_or_default();
    let top = Top { keep_raw, partial, bind: &bind, target: None };
    let mut decoder = Decoder::new(py)?;
    decoder.source = repository(&bind);
    let list = PyList::empty(py);
    for (position, doc) in batch.each()?.enumerate() {
        match decode_instance(&mut decoder, plan, doc, &top) {
            Ok(instance) => list.append(instance)?,
            Err(error) => match &errors {
                Some(errors) if error.is_instance(py, error_classes(py)?.0.bind(py)) => {
                    errors.append((position, error.value(py)))?;
                }
                _ => return Err(error),
            },
        }
    }
    Ok(list)
}

/// Decodes the top-level fields of the BSON document `data`, each with the kind (a
/// `ValueKind`) that `kind_of(key)` returns for its key, or as bsonic decodes documents without
/// a model when it returns `None`: the fields of a change event's document key and of its
/// update, whose paths a model's fields declare or not.
///
/// A value that does not fit its kind is left out of the result, and `(path, message)` appended
/// to `errors` for it (the path starts with its key; messages name types, never values).
#[pyfunction]
pub fn decode_fields<'py>(
    py: Python<'py>,
    data: &[u8],
    kind_of: &Bound<'py, PyAny>,
    errors: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyDict>> {
    reader::check_document(data).map_err(|error| InvalidResponseError::new_err(format!("invalid BSON: {error}")))?;
    let mut decoder = Decoder::new(py)?;
    let fields = PyDict::new(py);
    let mut elements = Elements::new(data);
    while let Some(element) =
        elements.next().map_err(|error| InvalidResponseError::new_err(format!("invalid BSON: {error}")))?
    {
        let key = std::str::from_utf8(element.key)
            .map_err(|_| InvalidResponseError::new_err("invalid BSON: a key is not UTF-8"))?;
        let name = PyString::new(py, key);
        let kind = kind_of.call1((&name,))?;
        let decoded = if kind.is_none() {
            decoder.any(element.tag, element.value, 1)
        } else {
            let kind = kind.cast::<crate::encoder::PyValueKind>()?;
            decoder.value(&kind.get().kind, element.tag, element.value, 1)
        };
        match decoded {
            Ok(value) => fields.set_item(name, value)?,
            Err(Problem::Fatal(error)) => return Err(error),
            Err(Problem::Fields(problems)) => {
                let repr = |key: &str| {
                    PyString::new(py, key).repr().map_or_else(|_| format!("{key:?}"), |text| text.to_string())
                };
                for problem in &problems {
                    let inner = problem.render(repr);
                    let path = if inner.is_empty() {
                        key.to_owned()
                    } else if inner.starts_with('[') {
                        format!("{key}{inner}")
                    } else {
                        format!("{key}.{inner}")
                    };
                    errors.append((path, problem.message.as_str()))?;
                }
            }
        }
    }
    Ok(fields)
}
