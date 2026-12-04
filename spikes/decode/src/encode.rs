//! Python to BSON: model instances through their [`Plan`] (typed, checked) and dicts
//! generically. Keys of dicts that start with `$` are refused, so that no value from user input
//! is ever read as an operator.

use pyo3::exceptions::{PyOverflowError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDateTime, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyTzInfo};
use pyo3::{ffi, intern};

use crate::objectid::ObjectId;
use crate::plan::{Kind, Plan, Storage};
use crate::reader;

const MAX_DEPTH: usize = 100;

pub struct Writer {
    pub buf: Vec<u8>,
    /// Safe PyO3 calls only (no raw FFI, no slot offsets): see `configure(safe=...)`.
    pub safe: bool,
}

impl Writer {
    fn new(capacity: usize) -> Self {
        Self { buf: Vec::with_capacity(capacity), safe: crate::decode::safe() }
    }
}

impl Writer {
    #[inline(always)]
    fn start(&mut self) -> usize {
        let at = self.buf.len();
        self.buf.extend_from_slice(&[0; 4]);
        at
    }

    #[inline(always)]
    fn end(&mut self, at: usize) -> PyResult<()> {
        self.buf.push(0);
        let len = i32::try_from(self.buf.len() - at).map_err(|_| PyValueError::new_err("document too large"))?;
        self.buf[at..at + 4].copy_from_slice(&len.to_le_bytes());
        Ok(())
    }

    #[inline(always)]
    fn key(&mut self, tag: u8, key: &[u8]) {
        self.buf.push(tag);
        self.buf.extend_from_slice(key);
        self.buf.push(0);
    }

    #[inline(always)]
    fn string(&mut self, key: &[u8], text: &[u8]) {
        self.key(reader::STRING, key);
        self.buf.extend_from_slice(&((text.len() + 1) as i32).to_le_bytes());
        self.buf.extend_from_slice(text);
        self.buf.push(0);
    }
}

/// The UTF-8 of a `str` (cached by CPython: no copy for ASCII strings).
#[inline(always)]
fn utf8<'a>(safe: bool, value: &'a Bound<'_, PyAny>) -> PyResult<&'a [u8]> {
    if safe {
        return Ok(value.cast::<PyString>()?.to_str()?.as_bytes());
    }
    let mut size: ffi::Py_ssize_t = 0;
    // SAFETY: `value` is a str; the buffer lives as long as the string.
    unsafe {
        let data = ffi::PyUnicode_AsUTF8AndSize(value.as_ptr(), &mut size);
        if data.is_null() {
            return Err(PyErr::fetch(value.py()));
        }
        Ok(std::slice::from_raw_parts(data.cast::<u8>(), size as usize))
    }
}

/// An array index as a key ("0", "1", ...).
#[inline(always)]
fn index_key(index: usize, scratch: &mut [u8; 20]) -> &[u8] {
    let mut at = scratch.len();
    let mut rest = index;
    loop {
        at -= 1;
        scratch[at] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    &scratch[at..]
}

#[inline(always)]
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let yoe = year - era * 400;
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Milliseconds since the epoch of a `datetime` (naive ones are taken as UTC, as PyMongo does).
fn datetime_millis(value: &Bound<'_, PyAny>) -> PyResult<i64> {
    use pyo3::types::{PyDateAccess, PyTimeAccess, PyTzInfoAccess};
    let py = value.py();
    let datetime = value.cast::<PyDateTime>()?;
    let days =
        days_from_civil(i64::from(datetime.get_year()), i64::from(datetime.get_month()), i64::from(datetime.get_day()));
    let mut millis = days * 86_400_000
        + i64::from(datetime.get_hour()) * 3_600_000
        + i64::from(datetime.get_minute()) * 60_000
        + i64::from(datetime.get_second()) * 1000
        + i64::from(datetime.get_microsecond()) / 1000;
    if let Some(tzinfo) = datetime.get_tzinfo()
        && !tzinfo.is(&*PyTzInfo::utc(py)?)
    {
        let offset = value.call_method0(intern!(py, "utcoffset"))?;
        if !offset.is_none() {
            let seconds: f64 = offset.call_method0(intern!(py, "total_seconds"))?.extract()?;
            millis -= (seconds * 1000.0) as i64;
        }
    }
    Ok(millis)
}

#[inline(always)]
fn write_int(w: &mut Writer, key: &[u8], value: &Bound<'_, PyAny>) -> PyResult<()> {
    let number: i64 =
        value.extract().map_err(|_| PyOverflowError::new_err("BSON can only handle up to 8-byte ints"))?;
    if let Ok(small) = i32::try_from(number) {
        w.key(reader::INT32, key);
        w.buf.extend_from_slice(&small.to_le_bytes());
    } else {
        w.key(reader::INT64, key);
        w.buf.extend_from_slice(&number.to_le_bytes());
    }
    Ok(())
}

fn write_object_id(w: &mut Writer, key: &[u8], value: &Bound<'_, PyAny>) -> PyResult<bool> {
    if let Ok(oid) = value.cast::<ObjectId>() {
        w.key(reader::OBJECT_ID, key);
        w.buf.extend_from_slice(&oid.get().bytes);
        return Ok(true);
    }
    // bson.ObjectId (PyMongo's), by its `binary` property.
    let py = value.py();
    if value.get_type().name()?.to_str()? == "ObjectId"
        && let Ok(binary) = value.getattr(intern!(py, "binary"))
        && let Ok(bytes) = binary.cast::<PyBytes>()
        && bytes.as_bytes().len() == 12
    {
        w.key(reader::OBJECT_ID, key);
        w.buf.extend_from_slice(bytes.as_bytes());
        return Ok(true);
    }
    Ok(false)
}

/// Any Python value of the types `decode` returns.
fn value(w: &mut Writer, key: &[u8], value: &Bound<'_, PyAny>, depth: usize) -> PyResult<()> {
    if depth > MAX_DEPTH {
        return Err(PyValueError::new_err("documents nest too deeply"));
    }
    let py = value.py();
    if value.is_exact_instance_of::<PyString>() {
        let text = utf8(w.safe, value)?;
        w.string(key, text);
    } else if value.is_exact_instance_of::<PyInt>() {
        write_int(w, key, value)?;
    } else if value.is_exact_instance_of::<PyFloat>() {
        w.key(reader::DOUBLE, key);
        w.buf.extend_from_slice(&value.cast::<PyFloat>()?.value().to_le_bytes());
    } else if value.is(&*pyo3::types::PyBool::new(py, true)) || value.is(&*pyo3::types::PyBool::new(py, false)) {
        w.key(reader::BOOLEAN, key);
        w.buf.push(u8::from(value.is_truthy()?));
    } else if value.is_none() {
        w.key(reader::NULL, key);
    } else if let Ok(dict) = value.cast::<PyDict>() {
        w.key(reader::DOCUMENT, key);
        document(w, dict, depth + 1)?;
    } else if let Ok(list) = value.cast::<PyList>() {
        w.key(reader::ARRAY, key);
        let at = w.start();
        let mut scratch = [0u8; 20];
        locked(list, || {
            for (index, item) in list.iter().enumerate() {
                self::value(w, index_key(index, &mut scratch), &item, depth + 1)?;
            }
            Ok::<_, PyErr>(())
        })?;
        w.end(at)?;
    } else if value.is_instance_of::<PyInt>() && !value.is_instance_of::<pyo3::types::PyBool>() {
        // bson.Int64 (an int subclass PyMongo decodes int64 values into) stays an int64.
        let number: i64 = value.extract()?;
        if value.get_type().name()?.to_str()? == "Int64" {
            w.key(reader::INT64, key);
            w.buf.extend_from_slice(&number.to_le_bytes());
        } else {
            write_int(w, key, value)?;
        }
    } else if value.is_instance_of::<PyDateTime>() {
        w.key(reader::DATETIME, key);
        w.buf.extend_from_slice(&datetime_millis(value)?.to_le_bytes());
    } else if write_object_id(w, key, value)? {
    } else if let Ok(bytes) = value.cast::<PyBytes>() {
        w.key(reader::BINARY, key);
        w.buf.extend_from_slice(&(bytes.as_bytes().len() as i32).to_le_bytes());
        w.buf.push(0);
        w.buf.extend_from_slice(bytes.as_bytes());
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        w.key(reader::ARRAY, key);
        let at = w.start();
        let mut scratch = [0u8; 20];
        for (index, item) in tuple.iter().enumerate() {
            self::value(w, index_key(index, &mut scratch), &item, depth + 1)?;
        }
        w.end(at)?;
    } else {
        return Err(PyTypeError::new_err(format!("cannot encode an object of type {}", value.get_type().name()?)));
    }
    Ok(())
}

/// A dict as a document. Keys must be `str` without NUL characters, and must not start with `$`.
fn document(w: &mut Writer, dict: &Bound<'_, PyDict>, depth: usize) -> PyResult<()> {
    let at = w.start();
    locked(dict, || document_items(w, dict, depth))?;
    w.end(at)
}

fn document_items(w: &mut Writer, dict: &Bound<'_, PyDict>, depth: usize) -> PyResult<()> {
    for (key, item) in dict.iter() {
        if !key.is_instance_of::<PyString>() {
            return Err(PyTypeError::new_err("document keys must be str"));
        }
        let key = utf8(w.safe, &key)?;
        if key.first() == Some(&b'$') {
            return Err(PyValueError::new_err("document keys must not start with '$' (they would read as operators)"));
        }
        if key.contains(&0) {
            return Err(PyValueError::new_err("document keys must not contain NUL characters"));
        }
        value(w, key, &item, depth)?;
    }
    Ok(())
}

/// Runs `f` holding `object`'s critical section: on free-threaded Python, PyO3's iterators then
/// re-enter it instead of locking the container for every item. A no-op with the GIL.
#[inline(always)]
fn locked<T, R>(object: &Bound<'_, T>, f: impl FnOnce() -> R) -> R {
    pyo3::sync::critical_section::with_critical_section(object.as_any(), f)
}

fn wrong_type(key: &[u8], kind: &Kind, value: &Bound<'_, PyAny>) -> PyErr {
    let type_name = value.get_type().name().map(|name| name.to_string()).unwrap_or_default();
    PyTypeError::new_err(format!("{}: expected {}, got {type_name}", String::from_utf8_lossy(key), kind.name()))
}

/// A field's value, checked against its declared type.
fn typed(w: &mut Writer, key: &[u8], kind: &Kind, item: &Bound<'_, PyAny>, depth: usize) -> PyResult<()> {
    let py = item.py();
    match kind {
        Kind::Str if item.is_instance_of::<PyString>() => {
            let text = utf8(w.safe, item)?;
            w.string(key, text)
        }
        Kind::Int if item.is_instance_of::<PyInt>() && !item.is_instance_of::<pyo3::types::PyBool>() => {
            write_int(w, key, item)?
        }
        Kind::Float if item.is_exact_instance_of::<PyFloat>() => {
            w.key(reader::DOUBLE, key);
            w.buf.extend_from_slice(&item.cast::<PyFloat>()?.value().to_le_bytes());
        }
        Kind::Float if item.is_instance_of::<PyInt>() && !item.is_instance_of::<pyo3::types::PyBool>() => {
            let number: f64 = item.extract()?;
            w.key(reader::DOUBLE, key);
            w.buf.extend_from_slice(&number.to_le_bytes());
        }
        Kind::Bool if item.is_instance_of::<pyo3::types::PyBool>() => {
            w.key(reader::BOOLEAN, key);
            w.buf.push(u8::from(item.is_truthy()?));
        }
        Kind::DateTime if item.is_instance_of::<PyDateTime>() => {
            w.key(reader::DATETIME, key);
            w.buf.extend_from_slice(&datetime_millis(item)?.to_le_bytes());
        }
        Kind::ObjectId => {
            if !write_object_id(w, key, item)? {
                return Err(wrong_type(key, kind, item));
            }
        }
        Kind::Model(plan) => {
            let plan = plan.get();
            if !item.is_instance(plan.cls.bind(py))? {
                return Err(wrong_type(key, kind, item));
            }
            w.key(reader::DOCUMENT, key);
            model(w, plan, item, depth + 1)?;
        }
        Kind::List(inner) => {
            let Ok(list) = item.cast::<PyList>() else { return Err(wrong_type(key, kind, item)) };
            w.key(reader::ARRAY, key);
            let at = w.start();
            let mut scratch = [0u8; 20];
            locked(list, || {
                for (index, element) in list.iter().enumerate() {
                    typed(w, index_key(index, &mut scratch), inner, &element, depth + 1)?;
                }
                Ok::<_, PyErr>(())
            })?;
            w.end(at)?;
        }
        Kind::Optional(_) if item.is_none() => w.key(reader::NULL, key),
        Kind::Optional(inner) => typed(w, key, inner, item, depth)?,
        Kind::Any => value(w, key, item, depth)?,
        _ => return Err(wrong_type(key, kind, item)),
    }
    Ok(())
}

/// An instance as a document, field by field in the plan's order.
pub fn model(w: &mut Writer, plan: &Plan, instance: &Bound<'_, PyAny>, depth: usize) -> PyResult<()> {
    if depth > MAX_DEPTH {
        return Err(PyValueError::new_err("documents nest too deeply"));
    }
    let py = instance.py();
    // The slot offsets (and the attribute names) are the plan's class's: an object of another
    // class has other memory at those offsets. isinstance() also believes an object's
    // `__class__` (which `Mock(spec=...)` fakes), so the raw reads check the real type.
    let is_instance = if w.safe {
        instance.is_instance(plan.cls.bind(py))?
    } else {
        // SAFETY: two valid type objects.
        unsafe { ffi::PyType_IsSubtype(instance.get_type().as_type_ptr(), plan.cls.bind(py).as_type_ptr()) != 0 }
    };
    if !is_instance {
        let name = instance.get_type().name()?;
        return Err(PyTypeError::new_err(format!("expected an instance of {}, got {name}", plan.cls.bind(py).name()?)));
    }
    let at = w.start();
    for field in &plan.fields {
        let item = match (plan.storage, field.offset) {
            _ if w.safe => instance.getattr(field.attr.bind(py))?,
            (Storage::Slots, Some(offset)) => {
                // SAFETY: an object slot of the plan's class (the instance's type is the class or
                // a subtype, checked above, and subtypes keep their bases' slots at the same
                // offsets); NULL when unset.
                // Sound with the GIL only: on free-threaded Python another thread may replace and
                // free the value between this read and the reference taken below.
                let ptr = unsafe { *instance.as_ptr().cast::<u8>().offset(offset).cast::<*mut ffi::PyObject>() };
                if ptr.is_null() {
                    return Err(PyValueError::new_err(format!("{}: not set", String::from_utf8_lossy(&field.key))));
                }
                // SAFETY: a valid object owned by the instance.
                unsafe { Bound::from_borrowed_ptr(py, ptr) }
            }
            // SAFETY: object.__getattribute__ with an interned name.
            _ => unsafe {
                Bound::from_owned_ptr_or_err(py, ffi::PyObject_GenericGetAttr(instance.as_ptr(), field.attr.as_ptr()))?
            },
        };
        typed(w, &field.key, &field.kind, &item, depth)?;
    }
    w.end(at)
}

fn finish<'py>(py: Python<'py>, w: Writer, ends: Vec<usize>, out: &str) -> PyResult<Bound<'py, PyAny>> {
    match out {
        // One bytes object per document, as `[bson.encode(d) for d in docs]` returns.
        "list" => {
            let mut start = 0;
            let list = PyList::empty(py);
            for end in ends {
                list.append(PyBytes::new(py, &w.buf[start..end]))?;
                start = end;
            }
            Ok(list.into_any())
        }
        // The documents one after another, in one bytes object.
        "bytes" => Ok(PyBytes::new(py, &w.buf).into_any()),
        // Kept in Rust (as bsonic would hand them to the driver): only their size returns.
        "rust" => Ok(w.buf.len().into_pyobject(py)?.into_any()),
        other => Err(PyValueError::new_err(format!("unknown output {other:?}"))),
    }
}

/// Instances (of the plan's class) to BSON.
#[pyfunction]
#[pyo3(signature = (instances, plan, *, out = "list"))]
pub fn encode_models<'py>(
    py: Python<'py>,
    instances: &Bound<'py, PyList>,
    plan: &Bound<'py, Plan>,
    out: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let plan = plan.get();
    let mut w = Writer::new(instances.len() * 512);
    let mut ends = Vec::with_capacity(instances.len());
    locked(instances, || {
        for instance in instances.iter() {
            model(&mut w, plan, &instance, 0)?;
            ends.push(w.buf.len());
        }
        Ok::<_, PyErr>(())
    })?;
    finish(py, w, ends, out)
}

/// One instance to BSON `bytes`.
#[pyfunction]
pub fn encode_model<'py>(
    py: Python<'py>,
    instance: &Bound<'py, PyAny>,
    plan: &Bound<'py, Plan>,
) -> PyResult<Bound<'py, PyBytes>> {
    let mut w = Writer::new(512);
    model(&mut w, plan.get(), instance, 0)?;
    Ok(PyBytes::new(py, &w.buf))
}

/// Dicts to BSON, generically.
#[pyfunction]
#[pyo3(signature = (dicts, *, out = "list"))]
pub fn encode_dicts<'py>(py: Python<'py>, dicts: &Bound<'py, PyList>, out: &str) -> PyResult<Bound<'py, PyAny>> {
    let mut w = Writer::new(dicts.len() * 512);
    let mut ends = Vec::with_capacity(dicts.len());
    locked(dicts, || {
        for dict in dicts.iter() {
            document(&mut w, dict.cast::<PyDict>()?, 0)?;
            ends.push(w.buf.len());
        }
        Ok::<_, PyErr>(())
    })?;
    finish(py, w, ends, out)
}
