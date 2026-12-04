//! An ObjectId as a frozen Rust class: creating one is an allocation, without running Python code.

use std::hash::{DefaultHasher, Hash, Hasher};

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pyclass::CompareOp;
use pyo3::types::PyBytes;

#[pyclass(frozen, module = "spike_decode._native", name = "ObjectId")]
pub struct ObjectId {
    pub bytes: [u8; 12],
}

#[pymethods]
impl ObjectId {
    #[new]
    fn py_new(value: &Bound<'_, PyAny>) -> PyResult<Self> {
        if let Ok(bytes) = value.cast::<PyBytes>() {
            let bytes: [u8; 12] =
                bytes.as_bytes().try_into().map_err(|_| PyValueError::new_err("an ObjectId is 12 bytes"))?;
            return Ok(Self { bytes });
        }
        let text: String = value.extract()?;
        if text.len() != 24 {
            return Err(PyValueError::new_err("an ObjectId is 24 hexadecimal digits"));
        }
        let mut bytes = [0u8; 12];
        for (index, byte) in bytes.iter_mut().enumerate() {
            *byte = u8::from_str_radix(&text[index * 2..index * 2 + 2], 16)
                .map_err(|_| PyValueError::new_err("an ObjectId is 24 hexadecimal digits"))?;
        }
        Ok(Self { bytes })
    }

    #[getter]
    fn binary<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.bytes)
    }

    fn __str__(&self) -> String {
        self.bytes.iter().map(|byte| format!("{byte:02x}")).collect()
    }

    fn __repr__(&self) -> String {
        format!("ObjectId('{}')", self.__str__())
    }

    fn __hash__(&self) -> u64 {
        let mut hasher = DefaultHasher::new();
        self.bytes.hash(&mut hasher);
        hasher.finish()
    }

    fn __richcmp__(&self, other: &Bound<'_, PyAny>, op: CompareOp) -> PyResult<Py<PyAny>> {
        let py = other.py();
        let Ok(other) = other.cast::<ObjectId>() else {
            return Ok(py.NotImplemented());
        };
        Ok(op.matches(self.bytes.cmp(&other.get().bytes)).into_pyobject(py)?.to_owned().into_any().unbind())
    }
}
