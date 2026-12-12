//! `bsonic.ObjectId`, in Rust: documents hold many of them, and they are created, hashed and
//! compared often. The other BSON types bsonic owns are plain Python classes (`bsonic.types`).

use crate::once::Cache;
use crate::once::intern;
use bsonic_core::bson::oid::ObjectId;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString, PyTuple, PyType};

/// A MongoDB ObjectId: 12 bytes made of the creation time (seconds), a value random per process and
/// a counter, unique without coordination.
#[pyclass(name = "ObjectId", module = "bsonic", frozen, eq, ord, hash)]
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct PyObjectId {
    /// The 12 bytes.
    pub bytes: [u8; 12],
}

static DATETIME: Cache<(Py<PyType>, Py<PyAny>)> = Cache::new();

/// `datetime.datetime` and `datetime.timezone.utc`.
fn datetime_and_utc(py: Python<'_>) -> PyResult<&'static (Py<PyType>, Py<PyAny>)> {
    DATETIME.get_or_try_init(py, || {
        let module = py.import("datetime")?;
        let datetime = module.getattr("datetime")?.cast_into::<PyType>()?.unbind();
        let utc = module.getattr("timezone")?.getattr("utc")?.unbind();
        Ok::<_, PyErr>((datetime, utc))
    })
}

fn parse_hex(text: &str) -> Option<[u8; 12]> {
    ObjectId::parse_str(text).ok().map(|id| id.bytes())
}

#[pymethods]
impl PyObjectId {
    /// A new ObjectId, or the one `oid` gives: its 24 hexadecimal digits, its 12 bytes, or
    /// another ObjectId.
    #[new]
    #[pyo3(signature = (oid = None))]
    fn new(oid: Option<&Bound<'_, PyAny>>) -> PyResult<Self> {
        let Some(value) = oid else {
            return Ok(Self { bytes: bsonic_core::oid::generate() });
        };
        if let Ok(other) = value.cast::<Self>() {
            return Ok(*other.get());
        }
        if let Ok(text) = value.cast::<PyString>() {
            let text = text.to_str()?;
            return parse_hex(text)
                .map(|bytes| Self { bytes })
                // Never the text, which is often a request's (a path parameter).
                .ok_or_else(|| {
                    PyValueError::new_err(format!(
                        "an ObjectId is 24 hexadecimal digits, got a str of {} characters that is not one",
                        text.chars().count()
                    ))
                });
        }
        if let Ok(bytes) = value.cast::<PyBytes>() {
            let bytes: [u8; 12] = bytes.as_bytes().try_into().map_err(|_| {
                PyValueError::new_err(format!("an ObjectId is 12 bytes, got {}", bytes.as_bytes().len()))
            })?;
            return Ok(Self { bytes });
        }
        Err(PyTypeError::new_err(format!(
            "ObjectId() takes a str of 24 hexadecimal digits, 12 bytes or an ObjectId, got {}",
            value.get_type().name()?
        )))
    }

    /// Whether `oid` is a valid ObjectId (24 hexadecimal digits, 12 bytes or an ObjectId).
    #[staticmethod]
    fn is_valid(oid: &Bound<'_, PyAny>) -> bool {
        if oid.is_none() {
            return false;
        }
        Self::new(Some(oid)).is_ok()
    }

    /// The smallest ObjectId created at `generation_time` (an aware datetime), for range queries
    /// on `_id` by creation time. Not unique: never store one.
    #[staticmethod]
    fn from_datetime(generation_time: &Bound<'_, PyAny>) -> PyResult<Self> {
        let py = generation_time.py();
        let seconds: f64 = match generation_time.call_method0(intern!(py, "utcoffset"))?.is_none() {
            true => {
                return Err(PyValueError::new_err(
                    "from_datetime() needs an aware datetime (with a time zone), such as datetime.now(UTC)",
                ));
            }
            false => generation_time.call_method0(intern!(py, "timestamp"))?.extract()?,
        };
        let seconds = seconds.floor();
        if !(0.0..=f64::from(u32::MAX)).contains(&seconds) {
            return Err(PyValueError::new_err("ObjectIds hold times from 1970 to 2106"));
        }
        Ok(Self { bytes: bsonic_core::oid::from_timestamp(seconds as u32) })
    }

    /// The 12 bytes.
    #[getter]
    fn binary<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.bytes)
    }

    /// When the ObjectId was created (seconds precision), an aware datetime in UTC.
    #[getter]
    fn generation_time<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let seconds = u32::from_be_bytes([self.bytes[0], self.bytes[1], self.bytes[2], self.bytes[3]]);
        let civil = bsonic_core::datetime::civil_from_millis(i64::from(seconds) * 1000);
        let (datetime, utc) = datetime_and_utc(py)?;
        datetime.bind(py).call1((civil.year, civil.month, civil.day, civil.hour, civil.minute, civil.second, 0, utc))
    }

    fn __str__(&self) -> String {
        ObjectId::from_bytes(self.bytes).to_hex()
    }

    fn __repr__(&self) -> String {
        format!("ObjectId('{}')", ObjectId::from_bytes(self.bytes).to_hex())
    }

    fn __reduce__<'py>(slf: &Bound<'py, Self>) -> PyResult<Bound<'py, PyTuple>> {
        let py = slf.py();
        let hex = ObjectId::from_bytes(slf.get().bytes).to_hex();
        PyTuple::new(py, [slf.get_type().into_any(), PyTuple::new(py, [hex])?.into_any()])
    }

    fn __copy__(slf: Bound<'_, Self>) -> Bound<'_, Self> {
        slf
    }

    fn __deepcopy__<'py>(slf: Bound<'py, Self>, _memo: &Bound<'py, PyAny>) -> Bound<'py, Self> {
        slf
    }

    /// The pydantic schema of the type (`bsonic.types._object_id_schema`): an ObjectId, or its 24
    /// hexadecimal digits; text in JSON and in JSON schemas.
    #[classmethod]
    fn __get_pydantic_core_schema__<'py>(
        cls: &Bound<'py, PyType>,
        source: &Bound<'py, PyAny>,
        handler: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = cls.py();
        py.import(intern!(py, "bsonic.types"))?.getattr(intern!(py, "_object_id_schema"))?.call1((source, handler))
    }
}
