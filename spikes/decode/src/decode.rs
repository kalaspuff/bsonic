//! Raw BSON to Python: generic dicts (with shared key strings), and model instances through a
//! [`Plan`] (typed, checked against the field's declared type, stored straight into the
//! instance).

use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};

use parking_lot::Mutex;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDateTime, PyDict, PyList, PyString, PyTuple, PyType, PyTzInfo};
use pyo3::{ffi, intern};

use crate::objectid::ObjectId;
use crate::plan::{FxMap, Kind, Plan, Storage, member_offset};
use crate::reader::{self, Elements, invalid};

const MAX_FIELDS: usize = 32;

/// How ObjectIds are decoded (a module setting, so that benchmarks can compare them).
#[derive(Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum OidMode {
    /// The Rust `ObjectId` class.
    Native = 0,
    /// `bson.ObjectId`, allocated and its slot written from Rust (no `__init__`).
    BsonSlot = 1,
    /// `bson.ObjectId(bytes)`: a Python call, as PyMongo's decoder does.
    BsonCall = 2,
}

static OID_MODE: AtomicU8 = AtomicU8::new(0);
static TZ_AWARE: AtomicBool = AtomicBool::new(true);
static SAFE: AtomicBool = AtomicBool::new(false);

/// Whether decoding and encoding use safe PyO3 calls only (`configure(safe=True)`).
pub fn safe() -> bool {
    SAFE.load(Ordering::Relaxed)
}
static BSON_OID: Mutex<Option<(Py<PyType>, isize)>> = Mutex::new(None);

/// Benchmark settings: `objectid` is `"native"`, `"bson"` (slot written from Rust) or
/// `"bson_call"`; `tz_aware` makes datetimes aware (UTC) or naive (in UTC, PyMongo's default);
/// `safe` decodes and encodes with safe PyO3 calls only: no raw FFI, instances created by
/// calling `object.__new__` and filled with `setattr` (`object.__setattr__` for pydantic),
/// attributes read with `getattr`.
#[pyfunction]
#[pyo3(signature = (*, objectid = "native", tz_aware = true, safe = false))]
pub fn configure(py: Python<'_>, objectid: &str, tz_aware: bool, safe: bool) -> PyResult<()> {
    let mode = match objectid {
        "native" => OidMode::Native,
        "bson" | "bson_call" => {
            let cls = py.import("bson")?.getattr("ObjectId")?.cast_into::<PyType>()?;
            let offset = member_offset(&cls, "_ObjectId__id")?;
            *BSON_OID.lock() = Some((cls.unbind(), offset.unwrap_or(-1)));
            if objectid == "bson" {
                if offset.is_none() {
                    return Err(PyTypeError::new_err("bson.ObjectId's slot is not reachable"));
                }
                OidMode::BsonSlot
            } else {
                OidMode::BsonCall
            }
        }
        other => return Err(PyValueError::new_err(format!("unknown objectid mode {other:?}"))),
    };
    OID_MODE.store(mode as u8, Ordering::Relaxed);
    TZ_AWARE.store(tz_aware, Ordering::Relaxed);
    SAFE.store(safe, Ordering::Relaxed);
    Ok(())
}

/// State of one decoding call: shared key strings and settings.
pub struct Ctx<'py, 'a> {
    pub py: Python<'py>,
    keys: FxMap<&'a [u8], Bound<'py, PyString>>,
    share_keys: bool,
    utc: Option<Bound<'py, PyTzInfo>>,
    oid: OidMode,
    bson_oid: Option<(Bound<'py, PyType>, isize)>,
    /// Elements of the lists being built (a stack shared by nested lists).
    stack: Vec<Bound<'py, PyAny>>,
    /// Safe PyO3 calls only: `object.__new__` and `object.__setattr__`.
    safe: Option<(Bound<'py, PyAny>, Bound<'py, PyAny>)>,
}

impl<'py, 'a> Ctx<'py, 'a> {
    pub fn new(py: Python<'py>, share_keys: bool) -> PyResult<Self> {
        let oid = match OID_MODE.load(Ordering::Relaxed) {
            0 => OidMode::Native,
            1 => OidMode::BsonSlot,
            _ => OidMode::BsonCall,
        };
        let bson_oid = if oid == OidMode::Native {
            None
        } else {
            BSON_OID.lock().as_ref().map(|(cls, offset)| (cls.bind(py).clone(), *offset))
        };
        let utc = if TZ_AWARE.load(Ordering::Relaxed) { Some(PyTzInfo::utc(py)?.to_owned()) } else { None };
        let safe = if safe() {
            let object = py.get_type::<PyAny>();
            Some((object.getattr(intern!(py, "__new__"))?, object.getattr(intern!(py, "__setattr__"))?))
        } else {
            None
        };
        Ok(Self { py, keys: FxMap::default(), share_keys, utc, oid, bson_oid, stack: Vec::with_capacity(64), safe })
    }

    #[inline(always)]
    fn text(&self, bytes: &[u8]) -> PyResult<Bound<'py, PyAny>> {
        if self.safe.is_some() {
            return Ok(PyString::from_bytes(self.py, bytes)?.into_any());
        }
        text(self.py, bytes)
    }

    #[inline(always)]
    fn int(&self, value: i64) -> Bound<'py, PyAny> {
        if self.safe.is_some() {
            return value.into_pyobject(self.py).unwrap().into_any();
        }
        int(self.py, value)
    }

    #[inline(always)]
    fn float(&self, value: f64) -> Bound<'py, PyAny> {
        if self.safe.is_some() {
            return pyo3::types::PyFloat::new(self.py, value).into_any();
        }
        float(self.py, value)
    }

    #[inline(always)]
    fn key(&mut self, key: &'a [u8]) -> PyResult<Bound<'py, PyString>> {
        if self.safe.is_some() {
            if let Some(cached) = self.keys.get(key).filter(|_| self.share_keys) {
                return Ok(cached.clone());
            }
            let string = PyString::from_bytes(self.py, key)?;
            if self.share_keys {
                self.keys.insert(key, string.clone());
            }
            return Ok(string);
        }
        if !self.share_keys {
            // SAFETY: `text` returns a str.
            return Ok(unsafe { text(self.py, key)?.cast_into_unchecked() });
        }
        if let Some(cached) = self.keys.get(key) {
            return Ok(cached.clone());
        }
        // SAFETY: `text` returns a str.
        let string: Bound<'py, PyString> = unsafe { text(self.py, key)?.cast_into_unchecked() };
        self.keys.insert(key, string.clone());
        Ok(string)
    }
}

#[inline(always)]
fn text<'py>(py: Python<'py>, bytes: &[u8]) -> PyResult<Bound<'py, PyAny>> {
    // SAFETY: a valid pointer and length; the result is checked.
    unsafe {
        Bound::from_owned_ptr_or_err(
            py,
            ffi::PyUnicode_DecodeUTF8(bytes.as_ptr().cast(), bytes.len() as ffi::Py_ssize_t, std::ptr::null()),
        )
    }
}

#[inline(always)]
fn int<'py>(py: Python<'py>, value: i64) -> Bound<'py, PyAny> {
    // SAFETY: PyLong_FromLongLong only fails on memory exhaustion.
    unsafe { Bound::from_owned_ptr(py, ffi::PyLong_FromLongLong(value)) }
}

#[inline(always)]
fn float<'py>(py: Python<'py>, value: f64) -> Bound<'py, PyAny> {
    // SAFETY: as above.
    unsafe { Bound::from_owned_ptr(py, ffi::PyFloat_FromDouble(value)) }
}

/// Days since 1970-01-01 to (year, month, day) (Howard Hinnant's `civil_from_days`).
#[inline(always)]
fn civil_from_days(days: i64) -> (i64, u8, u8) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u8;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u8;
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

#[inline(always)]
fn datetime<'py>(ctx: &Ctx<'py, '_>, millis: i64) -> PyResult<Bound<'py, PyAny>> {
    let days = millis.div_euclid(86_400_000);
    let rest = millis.rem_euclid(86_400_000);
    let (year, month, day) = civil_from_days(days);
    if !(1..=9999).contains(&year) {
        return Err(PyValueError::new_err(format!("datetime out of range: {millis} ms since the epoch")));
    }
    Ok(PyDateTime::new(
        ctx.py,
        year as i32,
        month,
        day,
        (rest / 3_600_000) as u8,
        (rest / 60_000 % 60) as u8,
        (rest / 1000 % 60) as u8,
        (rest % 1000 * 1000) as u32,
        ctx.utc.as_ref(),
    )?
    .into_any())
}

#[inline(always)]
fn object_id<'py>(ctx: &Ctx<'py, '_>, value: &[u8]) -> PyResult<Bound<'py, PyAny>> {
    let bytes: [u8; 12] = value.try_into().unwrap();
    match (ctx.oid, &ctx.bson_oid) {
        (OidMode::Native, _) | (_, None) => Ok(Bound::new(ctx.py, ObjectId { bytes })?.into_any()),
        (OidMode::BsonSlot, Some((cls, offset))) => {
            let data = pyo3::types::PyBytes::new(ctx.py, &bytes);
            // SAFETY: allocating an instance of a class that uses object.__new__, then setting
            // its `__id` slot (NULL after allocation) at the offset its member descriptor has.
            unsafe {
                let tp = cls.as_type_ptr();
                let alloc = ffi::PyType_GetSlot(tp, ffi::Py_tp_alloc);
                let alloc: crate::plan::AllocFn = std::mem::transmute(alloc);
                let instance = Bound::from_owned_ptr_or_err(ctx.py, alloc(tp, 0))?;
                *instance.as_ptr().cast::<u8>().offset(*offset).cast::<*mut ffi::PyObject>() = data.into_ptr();
                Ok(instance)
            }
        }
        (OidMode::BsonCall, Some((cls, _))) => cls.call1((pyo3::types::PyBytes::new(ctx.py, &bytes),)),
    }
}

/// Any BSON value, generically (PyMongo's default types, but aware datetimes by default).
pub fn any_value<'py, 'a>(ctx: &mut Ctx<'py, 'a>, kind: u8, value: &'a [u8]) -> PyResult<Bound<'py, PyAny>> {
    let py = ctx.py;
    Ok(match kind {
        reader::DOUBLE => ctx.float(reader::f64_le(value)),
        reader::STRING => ctx.text(reader::string_value(value))?,
        reader::DOCUMENT => any_document(ctx, value)?.into_any(),
        reader::ARRAY => list(ctx, value, |ctx, kind, value| any_value(ctx, kind, value))?,
        reader::BINARY => {
            let len = reader::i32_at(value, 0)? as usize;
            pyo3::types::PyBytes::new(py, &value[5..5 + len]).into_any()
        }
        reader::OBJECT_ID => object_id(ctx, value)?,
        reader::BOOLEAN => match value[0] {
            0 => PyBool::new(py, false).to_owned().into_any(),
            1 => PyBool::new(py, true).to_owned().into_any(),
            _ => return Err(invalid("bad boolean")),
        },
        reader::DATETIME => datetime(ctx, reader::i64_le(value))?,
        reader::NULL => py.None().into_bound(py),
        reader::INT32 => ctx.int(i64::from(i32::from_le_bytes(value[..4].try_into().unwrap()))),
        reader::INT64 => ctx.int(reader::i64_le(value)),
        reader::TIMESTAMP => {
            let increment = u32::from_le_bytes(value[..4].try_into().unwrap());
            let time = u32::from_le_bytes(value[4..8].try_into().unwrap());
            PyTuple::new(py, [time, increment])?.into_any()
        }
        other => {
            return Err(PyValueError::new_err(format!("the spike does not decode BSON type 0x{other:02x}")));
        }
    })
}

/// A document as a `dict`.
pub fn any_document<'py, 'a>(ctx: &mut Ctx<'py, 'a>, doc: &'a [u8]) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(ctx.py);
    let mut elements = Elements::new(doc);
    while let Some((kind, key, value)) = elements.next()? {
        let key = ctx.key(key)?;
        let value = any_value(ctx, kind, value)?;
        if ctx.safe.is_some() {
            dict.set_item(key, value)?;
            continue;
        }
        // SAFETY: valid objects; PyDict_SetItem does not steal references.
        if unsafe { ffi::PyDict_SetItem(dict.as_ptr(), key.as_ptr(), value.as_ptr()) } < 0 {
            return Err(PyErr::fetch(ctx.py));
        }
    }
    Ok(dict)
}

/// A BSON array as a `list`, its elements decoded by `element`.
#[inline(always)]
fn list<'py, 'a>(
    ctx: &mut Ctx<'py, 'a>,
    array: &'a [u8],
    element: impl Fn(&mut Ctx<'py, 'a>, u8, &'a [u8]) -> PyResult<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let base = ctx.stack.len();
    let mut elements = Elements::new(array);
    let filled = (|| {
        while let Some((kind, _, value)) = elements.next()? {
            let item = element(ctx, kind, value)?;
            ctx.stack.push(item);
        }
        Ok::<_, PyErr>(())
    })();
    if let Err(error) = filled {
        ctx.stack.truncate(base);
        return Err(error);
    }
    let count = ctx.stack.len() - base;
    if ctx.safe.is_some() {
        return Ok(PyList::new(ctx.py, ctx.stack.drain(base..))?.into_any());
    }
    // SAFETY: a new list of `count` slots, each filled once (SET_ITEM steals the reference).
    unsafe {
        let list = ffi::PyList_New(count as ffi::Py_ssize_t);
        if list.is_null() {
            ctx.stack.truncate(base);
            return Err(PyErr::fetch(ctx.py));
        }
        for (index, item) in ctx.stack.drain(base..).enumerate() {
            #[cfg(not(Py_LIMITED_API))]
            ffi::PyList_SET_ITEM(list, index as ffi::Py_ssize_t, item.into_ptr());
            #[cfg(Py_LIMITED_API)]
            ffi::PyList_SetItem(list, index as ffi::Py_ssize_t, item.into_ptr());
        }
        Ok(Bound::from_owned_ptr(ctx.py, list))
    }
}

fn mismatch(plan: &Plan, index: usize, kind: &Kind, got: u8) -> PyErr {
    let field = &plan.fields[index];
    PyTypeError::new_err(format!(
        "{}: expected {}, got BSON type 0x{got:02x}",
        String::from_utf8_lossy(&field.key),
        kind.name()
    ))
}

/// The value of a field: checked against the field's declared type and converted to it.
#[inline(always)]
fn typed<'py, 'a>(
    ctx: &mut Ctx<'py, 'a>,
    plan: &Plan,
    index: usize,
    kind: &Kind,
    tag: u8,
    value: &'a [u8],
) -> PyResult<Bound<'py, PyAny>> {
    let py = ctx.py;
    match (kind, tag) {
        (Kind::Str, reader::STRING) => ctx.text(reader::string_value(value)),
        (Kind::Int, reader::INT32) => Ok(ctx.int(i64::from(i32::from_le_bytes(value[..4].try_into().unwrap())))),
        (Kind::Int, reader::INT64) => Ok(ctx.int(reader::i64_le(value))),
        (Kind::Float, reader::DOUBLE) => Ok(ctx.float(reader::f64_le(value))),
        (Kind::Float, reader::INT32) => Ok(ctx.float(f64::from(i32::from_le_bytes(value[..4].try_into().unwrap())))),
        (Kind::Float, reader::INT64) => Ok(ctx.float(reader::i64_le(value) as f64)),
        (Kind::Bool, reader::BOOLEAN) => match value[0] {
            0 => Ok(PyBool::new(py, false).to_owned().into_any()),
            1 => Ok(PyBool::new(py, true).to_owned().into_any()),
            _ => Err(invalid("bad boolean")),
        },
        (Kind::DateTime, reader::DATETIME) => datetime(ctx, reader::i64_le(value)),
        (Kind::ObjectId, reader::OBJECT_ID) => object_id(ctx, value),
        (Kind::Model(nested), reader::DOCUMENT) => model(ctx, nested.get(), value),
        (Kind::List(inner), reader::ARRAY) => {
            list(ctx, value, |ctx, tag, value| typed(ctx, plan, index, inner, tag, value))
        }
        (Kind::Optional(_), reader::NULL) => Ok(py.None().into_bound(py)),
        (Kind::Optional(inner), _) => typed(ctx, plan, index, inner, tag, value),
        (Kind::Any, _) => any_value(ctx, tag, value),
        _ => Err(mismatch(plan, index, kind, tag)),
    }
}

/// A document as an instance of the plan's class.
pub fn model<'py, 'a>(ctx: &mut Ctx<'py, 'a>, plan: &Plan, doc: &'a [u8]) -> PyResult<Bound<'py, PyAny>> {
    let py = ctx.py;
    let count = plan.fields.len();
    if count > MAX_FIELDS {
        return Err(PyValueError::new_err("the spike decodes models of up to 32 fields"));
    }
    let mut values: [Option<Bound<'py, PyAny>>; MAX_FIELDS] = [const { None }; MAX_FIELDS];
    let mut extra: Option<Bound<'py, PyDict>> = None;
    let mut present: u32 = 0;
    let mut hint = 0;
    let mut elements = Elements::new(doc);
    while let Some((tag, key, value)) = elements.next()? {
        match plan.field_index(key, hint) {
            Some(index) => {
                values[index] = Some(typed(ctx, plan, index, &plan.fields[index].kind, tag, value)?);
                present |= 1 << index;
                hint = index + 1;
            }
            None => {
                let key = ctx.key(key)?;
                let value = any_value(ctx, tag, value)?;
                extra.get_or_insert_with(|| PyDict::new(py)).set_item(key, value)?;
            }
        }
    }
    for (index, field) in plan.fields.iter().enumerate() {
        if values[index].is_none() {
            match &field.default {
                Some(default) => values[index] = Some(default.bind(py).clone()),
                None => {
                    return Err(PyValueError::new_err(format!(
                        "{}: missing from the document",
                        String::from_utf8_lossy(&field.key)
                    )));
                }
            }
        }
    }
    if let Some((object_new, object_setattr)) = &ctx.safe {
        return safe_instance(py, plan, values, extra, present, object_new, object_setattr);
    }
    // SAFETY: the class uses object.__new__ (checked when the plan was made): its tp_alloc
    // returns a new, empty instance (slots NULL, no instance dict yet).
    let instance = unsafe { Bound::from_owned_ptr_or_err(py, (plan.alloc)(plan.cls.as_ptr().cast(), 0))? };
    match plan.storage {
        Storage::Dict | Storage::Pydantic => {
            let dict = PyDict::new(py);
            for (index, field) in plan.fields.iter().enumerate() {
                let value = values[index].take().unwrap();
                // SAFETY: valid objects; PyDict_SetItem does not steal.
                if unsafe { ffi::PyDict_SetItem(dict.as_ptr(), field.attr.as_ptr(), value.as_ptr()) } < 0 {
                    return Err(PyErr::fetch(py));
                }
            }
            if let Some(extra) = extra {
                dict.set_item(intern!(py, "__bsonic_extra__"), extra)?;
            }
            // SAFETY: valid objects; sets the instance dict (a new reference is taken).
            if unsafe { ffi::PyObject_GenericSetDict(instance.as_ptr(), dict.as_ptr(), std::ptr::null_mut()) } < 0 {
                return Err(PyErr::fetch(py));
            }
            if plan.storage == Storage::Pydantic {
                pydantic_slots(py, plan, &instance, present)?;
            }
        }
        Storage::SetAttr => {
            for (index, field) in plan.fields.iter().enumerate() {
                let value = values[index].take().unwrap();
                // SAFETY: valid objects (object.__setattr__, bypassing the class's own).
                if unsafe { ffi::PyObject_GenericSetAttr(instance.as_ptr(), field.attr.as_ptr(), value.as_ptr()) } < 0 {
                    return Err(PyErr::fetch(py));
                }
            }
        }
        Storage::Slots => {
            for (index, field) in plan.fields.iter().enumerate() {
                let value = values[index].take().unwrap();
                // SAFETY: the offset of an object slot of this class, NULL in a new instance; the
                // instance takes the reference.
                unsafe {
                    *instance.as_ptr().cast::<u8>().offset(field.offset.unwrap()).cast::<*mut ffi::PyObject>() =
                        value.into_ptr();
                }
            }
        }
    }
    Ok(instance)
}

/// The instance, with safe PyO3 calls only: `object.__new__(cls)`, then `setattr` per field
/// (dataclasses: through slots' member descriptors, or into the instance dict), or, for
/// pydantic, `object.__setattr__` of `__dict__` and of the three slots `model_construct()` sets.
fn safe_instance<'py>(
    py: Python<'py>,
    plan: &Plan,
    mut values: [Option<Bound<'py, PyAny>>; MAX_FIELDS],
    extra: Option<Bound<'py, PyDict>>,
    present: u32,
    object_new: &Bound<'py, PyAny>,
    object_setattr: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let instance = object_new.call1((plan.cls.bind(py),))?;
    if plan.storage == Storage::Pydantic {
        let dict = PyDict::new(py);
        for (index, field) in plan.fields.iter().enumerate() {
            dict.set_item(field.attr.bind(py), values[index].take().unwrap())?;
        }
        object_setattr.call1((&instance, intern!(py, "__dict__"), dict))?;
        let fields_set = pyo3::types::PySet::empty(py)?;
        for (index, field) in plan.fields.iter().enumerate() {
            if present & (1 << index) != 0 {
                fields_set.add(field.attr.bind(py))?;
            }
        }
        object_setattr.call1((&instance, intern!(py, "__pydantic_fields_set__"), fields_set))?;
        object_setattr.call1((&instance, intern!(py, "__pydantic_extra__"), py.None()))?;
        object_setattr.call1((&instance, intern!(py, "__pydantic_private__"), py.None()))?;
        return Ok(instance);
    }
    for (index, field) in plan.fields.iter().enumerate() {
        let value = values[index].take().unwrap();
        if plan.own_setattr {
            // Safe code cannot call PyObject_GenericSetAttr: a Python call of object.__setattr__.
            object_setattr.call1((&instance, field.attr.bind(py), value))?;
        } else {
            instance.setattr(field.attr.bind(py), value)?;
        }
    }
    if let Some(extra) = extra.filter(|_| plan.storage == Storage::Dict) {
        instance.setattr(intern!(py, "__bsonic_extra__"), extra)?;
    }
    Ok(instance)
}

/// The three slots `model_construct()` sets besides `__dict__`.
fn pydantic_slots<'py>(py: Python<'py>, plan: &Plan, instance: &Bound<'py, PyAny>, present: u32) -> PyResult<()> {
    let all = plan.all_fields.as_ref().unwrap().bind(py);
    let fields_set = if present.count_ones() as usize == plan.fields.len() {
        // SAFETY: copying a frozenset into a new set.
        unsafe { Bound::from_owned_ptr_or_err(py, ffi::PySet_New(all.as_ptr()))? }
    } else {
        // The fields the document had (defaults are not "set", as in model_construct()).
        let set = pyo3::types::PySet::empty(py)?;
        for (index, field) in plan.fields.iter().enumerate() {
            if present & (1 << index) != 0 {
                set.add(field.attr.bind(py))?;
            }
        }
        set.into_any()
    };
    match plan.pydantic_offsets {
        Some([fields_set_at, extra_at, private_at]) => unsafe {
            // SAFETY: slots of pydantic's BaseModel, NULL in a new instance.
            let base = instance.as_ptr().cast::<u8>();
            *base.offset(fields_set_at).cast::<*mut ffi::PyObject>() = fields_set.into_ptr();
            *base.offset(extra_at).cast::<*mut ffi::PyObject>() = py.None().into_ptr();
            *base.offset(private_at).cast::<*mut ffi::PyObject>() = py.None().into_ptr();
        },
        None => {
            let set = |name: &Bound<'py, PyString>, value: &Bound<'py, PyAny>| {
                // SAFETY: valid objects.
                if unsafe { ffi::PyObject_GenericSetAttr(instance.as_ptr(), name.as_ptr(), value.as_ptr()) } < 0 {
                    return Err(PyErr::fetch(py));
                }
                Ok(())
            };
            set(intern!(py, "__pydantic_fields_set__"), &fields_set)?;
            set(intern!(py, "__pydantic_extra__"), &py.None().into_bound(py))?;
            set(intern!(py, "__pydantic_private__"), &py.None().into_bound(py))?;
        }
    }
    Ok(())
}

/// Documents (one after another, or the elements of a BSON array with `array`) as dicts.
#[pyfunction]
#[pyo3(signature = (data, *, array = false, share_keys = true))]
pub fn decode_dicts<'py>(py: Python<'py>, data: &[u8], array: bool, share_keys: bool) -> PyResult<Bound<'py, PyList>> {
    let docs = reader::documents(data, array)?;
    let mut ctx = Ctx::new(py, share_keys)?;
    let list = PyList::empty(py);
    for doc in docs {
        list.append(any_document(&mut ctx, doc)?)?;
    }
    Ok(list)
}

/// Documents as instances of the plan's class.
#[pyfunction]
#[pyo3(signature = (data, plan, *, array = false))]
pub fn decode_models<'py>(
    py: Python<'py>,
    data: &[u8],
    plan: &Bound<'py, Plan>,
    array: bool,
) -> PyResult<Bound<'py, PyList>> {
    let docs = reader::documents(data, array)?;
    decode_model_docs(py, &docs, plan.get())
}

pub fn decode_model_docs<'py>(py: Python<'py>, docs: &[&[u8]], plan: &Plan) -> PyResult<Bound<'py, PyList>> {
    let mut ctx = Ctx::new(py, true)?;
    let list = PyList::empty(py);
    for doc in docs {
        list.append(model(&mut ctx, plan, doc)?)?;
    }
    Ok(list)
}

pub fn decode_dict_docs<'py>(py: Python<'py>, docs: &[&[u8]]) -> PyResult<Bound<'py, PyList>> {
    let mut ctx = Ctx::new(py, true)?;
    let list = PyList::empty(py);
    for doc in docs {
        list.append(any_document(&mut ctx, doc)?)?;
    }
    Ok(list)
}

/// The same as [`decode_dicts`], walking documents with the `bson` crate's raw iterator
/// instead of the hand-written reader (to compare them).
#[pyfunction]
pub fn decode_dicts_bson_crate<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyList>> {
    use mongodb::bson::{RawBsonRef, RawDocument};

    fn value<'py, 'a>(ctx: &mut Ctx<'py, 'a>, raw: RawBsonRef<'a>) -> PyResult<Bound<'py, PyAny>> {
        let py = ctx.py;
        Ok(match raw {
            RawBsonRef::Double(v) => float(py, v),
            RawBsonRef::String(v) => PyString::new(py, v).into_any(),
            RawBsonRef::Document(doc) => document(ctx, doc)?.into_any(),
            RawBsonRef::Array(array) => {
                let list = PyList::empty(py);
                for item in array {
                    list.append(value(ctx, item.map_err(|e| invalid(&e.to_string()))?)?)?;
                }
                list.into_any()
            }
            RawBsonRef::Boolean(v) => PyBool::new(py, v).to_owned().into_any(),
            RawBsonRef::Null => py.None().into_bound(py),
            RawBsonRef::Int32(v) => int(py, i64::from(v)),
            RawBsonRef::Int64(v) => int(py, v),
            RawBsonRef::ObjectId(oid) => object_id(ctx, &oid.bytes())?,
            RawBsonRef::DateTime(dt) => datetime(ctx, dt.timestamp_millis())?,
            RawBsonRef::Binary(binary) => pyo3::types::PyBytes::new(py, binary.bytes).into_any(),
            other => {
                return Err(PyValueError::new_err(format!("the spike does not decode {:?}", other.element_type())));
            }
        })
    }

    fn document<'py, 'a>(ctx: &mut Ctx<'py, 'a>, doc: &'a RawDocument) -> PyResult<Bound<'py, PyDict>> {
        let dict = PyDict::new(ctx.py);
        for element in doc {
            let (key, item) = element.map_err(|e| invalid(&e.to_string()))?;
            let key = ctx.key(key.as_str().as_bytes())?;
            dict.set_item(key, value(ctx, item)?)?;
        }
        Ok(dict)
    }

    let docs = reader::documents(data, false)?;
    let mut ctx = Ctx::new(py, true)?;
    let list = PyList::empty(py);
    for doc in docs {
        let raw = RawDocument::from_bytes(doc).map_err(|e| invalid(&e.to_string()))?;
        list.append(document(&mut ctx, raw)?)?;
    }
    Ok(list)
}
