//! A per-model decoding (and encoding) plan, resolved once when the class is created: the
//! attribute and BSON key of each field, the type it accepts, nested plans, and how values are
//! stored on instances.

use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};

use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyFrozenSet, PyString, PyTuple, PyType};
use pyo3::{ffi, intern};

/// FxHash (rustc's): fast for the short keys of documents.
#[derive(Default, Clone, Copy)]
pub struct Fx(u64);

impl Hasher for Fx {
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        const K: u64 = 0x51_7c_c1_b7_27_22_0a_95;
        let mut hash = self.0;
        let (chunks, remainder) = bytes.as_chunks::<8>();
        for chunk in chunks {
            hash = (hash.rotate_left(5) ^ u64::from_le_bytes(*chunk)).wrapping_mul(K);
        }
        for &byte in remainder {
            hash = (hash.rotate_left(5) ^ u64::from(byte)).wrapping_mul(K);
        }
        self.0 = hash;
    }

    #[inline]
    fn finish(&self) -> u64 {
        self.0
    }
}

pub type FxMap<K, V> = HashMap<K, V, BuildHasherDefault<Fx>>;

/// What a field accepts (and how its BSON value becomes a Python value).
pub enum Kind {
    /// Any BSON value, decoded generically (dicts for documents).
    Any,
    Str,
    Int,
    /// A float; BSON integers are accepted and converted.
    Float,
    Bool,
    DateTime,
    ObjectId,
    Model(Py<Plan>),
    List(Box<Kind>),
    Optional(Box<Kind>),
}

impl Kind {
    pub fn name(&self) -> &'static str {
        match self {
            Kind::Any => "any",
            Kind::Str => "str",
            Kind::Int => "int",
            Kind::Float => "float",
            Kind::Bool => "bool",
            Kind::DateTime => "datetime",
            Kind::ObjectId => "ObjectId",
            Kind::Model(_) => "document",
            Kind::List(_) => "list",
            Kind::Optional(_) => "optional",
        }
    }

    fn parse(spec: &Bound<'_, PyAny>) -> PyResult<Self> {
        if let Ok(name) = spec.cast::<PyString>() {
            return Ok(match name.to_str()? {
                "any" => Kind::Any,
                "str" => Kind::Str,
                "int" => Kind::Int,
                "float" => Kind::Float,
                "bool" => Kind::Bool,
                "datetime" => Kind::DateTime,
                "objectid" => Kind::ObjectId,
                other => return Err(PyValueError::new_err(format!("unknown kind {other:?}"))),
            });
        }
        if let Ok(plan) = spec.cast::<Plan>() {
            return Ok(Kind::Model(plan.clone().unbind()));
        }
        let tuple = spec.cast::<PyTuple>()?;
        let tag: String = tuple.get_item(0)?.extract()?;
        let inner = Kind::parse(&tuple.get_item(1)?)?;
        match tag.as_str() {
            "list" => Ok(Kind::List(Box::new(inner))),
            "optional" => Ok(Kind::Optional(Box::new(inner))),
            other => Err(PyValueError::new_err(format!("unknown kind {other:?}"))),
        }
    }
}

pub struct Field {
    /// The attribute name, interned (keys of instance dicts are interned attribute names).
    pub attr: Py<PyString>,
    /// The BSON key, as bytes (`_id` for `id`).
    pub key: Box<[u8]>,
    pub key_str: Py<PyString>,
    pub kind: Kind,
    /// The value of a field missing from a document (`None`: the field is required).
    pub default: Option<Py<PyAny>>,
    /// Where a `__slots__` member keeps the value in the instance (slots storage).
    pub offset: Option<isize>,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Storage {
    /// A dict built in Rust, set as the instance's `__dict__` (`PyObject_GenericSetDict`).
    Dict,
    /// `PyObject_GenericSetAttr` per field (instance dict or slots, bypassing `__setattr__`).
    SetAttr,
    /// Writes into the `__slots__` members at their offsets, resolved once.
    Slots,
    /// A pydantic v2 model built as `model_construct()` builds one: `__dict__` plus the
    /// `__pydantic_fields_set__`, `__pydantic_extra__` and `__pydantic_private__` slots.
    Pydantic,
}

/// `PyType_GenericAlloc`-compatible allocator of the class (`object.__new__` without its checks).
pub type AllocFn = unsafe extern "C" fn(*mut ffi::PyTypeObject, ffi::Py_ssize_t) -> *mut ffi::PyObject;

#[pyclass(frozen, module = "spike_decode._native")]
pub struct Plan {
    pub cls: Py<PyType>,
    pub alloc: AllocFn,
    pub storage: Storage,
    pub fields: Vec<Field>,
    pub by_key: FxMap<Box<[u8]>, usize>,
    /// Pydantic: every field name (copied into `__pydantic_fields_set__` when all are present),
    /// and the offsets of the three slots.
    pub all_fields: Option<Py<PyFrozenSet>>,
    pub pydantic_offsets: Option<[isize; 3]>,
    /// The class has its own `__setattr__` (validation on assignment, say), which decoding must
    /// bypass.
    pub own_setattr: bool,
}

/// The offset of the `__slots__` member `name` of `cls`, or `None` (not a member, or the
/// stable ABI hides the layout).
#[allow(unused_variables)]
pub fn member_offset(cls: &Bound<'_, PyType>, name: &str) -> PyResult<Option<isize>> {
    #[cfg(not(Py_LIMITED_API))]
    {
        let py = cls.py();
        let Ok(descriptor) = cls.getattr(name) else { return Ok(None) };
        let type_name = descriptor.get_type().name()?;
        if type_name.to_str()? != "member_descriptor" {
            return Ok(None);
        }
        // SAFETY: a `member_descriptor` is a `PyMemberDescrObject`.
        unsafe {
            let member = (*(descriptor.as_ptr() as *mut ffi::PyMemberDescrObject)).d_member;
            if (*member).type_code != ffi::Py_T_OBJECT_EX {
                return Ok(None);
            }
            let _ = py;
            Ok(Some((*member).offset))
        }
    }
    #[cfg(Py_LIMITED_API)]
    Ok(None)
}

#[pymethods]
impl Plan {
    /// `fields`: `(attribute, bson_key, kind, default)` tuples; `default` is `MISSING` (any
    /// object passed as `missing`) for required fields. `kind`: `"str"`, `"int"`, `"float"`,
    /// `"bool"`, `"datetime"`, `"objectid"`, `"any"`, a nested `Plan`, `("list", kind)` or
    /// `("optional", kind)`. `storage`: `"dict"`, `"setattr"`, `"slots"` or `"pydantic"`.
    #[new]
    fn py_new(
        cls: &Bound<'_, PyType>,
        fields: Vec<Bound<'_, PyTuple>>,
        storage: &str,
        missing: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let py = cls.py();
        let storage = match storage {
            "dict" => Storage::Dict,
            "setattr" => Storage::SetAttr,
            "slots" => Storage::Slots,
            "pydantic" => Storage::Pydantic,
            other => return Err(PyValueError::new_err(format!("unknown storage {other:?}"))),
        };
        let object = py.get_type::<pyo3::types::PyAny>();
        let own_setattr = !cls.getattr(intern!(py, "__setattr__"))?.is(&object.getattr(intern!(py, "__setattr__"))?);
        let object_new = object.getattr(intern!(py, "__new__"))?;
        if !cls.getattr(intern!(py, "__new__"))?.is(&object_new) {
            return Err(PyTypeError::new_err("the spike only builds classes that use object.__new__"));
        }
        // SAFETY: reading a slot of a type object.
        let alloc = unsafe { ffi::PyType_GetSlot(cls.as_type_ptr(), ffi::Py_tp_alloc) };
        if alloc.is_null() {
            return Err(PyTypeError::new_err("the class has no tp_alloc"));
        }
        let alloc: AllocFn = unsafe { std::mem::transmute(alloc) };
        let mut parsed = Vec::with_capacity(fields.len());
        let mut by_key = FxMap::default();
        for (index, field) in fields.iter().enumerate() {
            let attr: Bound<'_, PyString> = field.get_item(0)?.cast_into()?;
            let key: String = field.get_item(1)?.extract()?;
            let kind = Kind::parse(&field.get_item(2)?)?;
            let default = field.get_item(3)?;
            let default = if default.is(missing) { None } else { Some(default.unbind()) };
            let offset = if storage == Storage::Slots {
                let offset = member_offset(cls, attr.to_str()?)?;
                if offset.is_none() {
                    return Err(PyTypeError::new_err(format!(
                        "{} is not a __slots__ member (or the stable ABI hides its offset)",
                        attr.to_str()?
                    )));
                }
                offset
            } else {
                None
            };
            by_key.insert(key.as_bytes().into(), index);
            parsed.push(Field {
                attr: PyString::intern(py, attr.to_str()?).unbind(),
                key: key.as_bytes().into(),
                key_str: PyString::intern(py, &key).unbind(),
                kind,
                default,
                offset,
            });
        }
        let (all_fields, pydantic_offsets) = if storage == Storage::Pydantic {
            let names = PyFrozenSet::new(py, parsed.iter().map(|field| field.attr.bind(py)))?;
            let offsets = [
                member_offset(cls, "__pydantic_fields_set__")?,
                member_offset(cls, "__pydantic_extra__")?,
                member_offset(cls, "__pydantic_private__")?,
            ];
            let offsets = match offsets {
                [Some(a), Some(b), Some(c)] => Some([a, b, c]),
                _ => None,
            };
            (Some(names.unbind()), offsets)
        } else {
            (None, None)
        };
        Ok(Self {
            cls: cls.clone().unbind(),
            alloc,
            storage,
            fields: parsed,
            by_key,
            all_fields,
            pydantic_offsets,
            own_setattr,
        })
    }

    #[getter]
    fn storage(&self) -> String {
        format!("{:?}", self.storage).to_lowercase()
    }

    fn __repr__(&self, py: Python<'_>) -> PyResult<String> {
        Ok(format!("<Plan {} ({} fields, {:?})>", self.cls.bind(py).name()?, self.fields.len(), self.storage))
    }
}

impl Plan {
    /// The index of the field with BSON key `key`, trying `hint` (the field after the previous
    /// one: documents usually keep the declared order) before the map.
    #[inline(always)]
    pub fn field_index(&self, key: &[u8], hint: usize) -> Option<usize> {
        if let Some(field) = self.fields.get(hint)
            && *field.key == *key
        {
            return Some(hint);
        }
        self.by_key.get(key).copied()
    }
}
