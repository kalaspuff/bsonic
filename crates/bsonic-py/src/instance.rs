//! The one narrow interface through which plans build and read model instances.
//!
//! docs/design/performance.md ("`unsafe` in the binding") keeps instance building behind these
//! functions, and nothing else creates or fills instances:
//!
//! * [`Builder::new_instance`]: an empty instance of a class, without `__init__`;
//! * [`Builder::set_field`]: writes a field (or another slot) of an instance, bypassing the class's
//!   `__setattr__` (which validates assignments: the decoder has checked the value already);
//! * [`get_field`]: reads a field for encoding, and [`Builder::get_slot`] one of bsonic's own
//!   slots (without the class's `__getattr__`, which runs for empty slots).
//!
//! The crate forbids `unsafe` code, so they are safe PyO3 calls: `object.__new__`,
//! `object.__setattr__` and `getattr`. A contained `unsafe` module that would replace them (the
//! class's `tp_alloc`, slot writes and reads at offsets) was declined: a bug there would crash the
//! process rather than raise (docs/adr/0018-no-unsafe-code.md).

use pyo3::exceptions::PyAttributeError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyString, PyType};

/// `object.__new__`, `__setattr__`, `__delattr__` and `__getattribute__`, looked up once.
static OBJECT: PyOnceLock<[Py<PyAny>; 4]> = PyOnceLock::new();

fn object_methods(py: Python<'_>) -> PyResult<&'static [Py<PyAny>; 4]> {
    OBJECT.get_or_try_init(py, || {
        let object = py.get_type::<pyo3::types::PyAny>();
        Ok::<_, PyErr>([
            object.getattr(intern!(py, "__new__"))?.unbind(),
            object.getattr(intern!(py, "__setattr__"))?.unbind(),
            object.getattr(intern!(py, "__delattr__"))?.unbind(),
            object.getattr(intern!(py, "__getattribute__"))?.unbind(),
        ])
    })
}

/// Creates instances and writes their fields, for one call (it holds the methods it calls).
pub struct Builder<'py> {
    new: Bound<'py, PyAny>,
    setattr: Bound<'py, PyAny>,
    delattr: Bound<'py, PyAny>,
    getattribute: Bound<'py, PyAny>,
}

impl<'py> Builder<'py> {
    /// A builder for the current call.
    pub fn new(py: Python<'py>) -> PyResult<Self> {
        let [new, setattr, delattr, getattribute] = object_methods(py)?;
        Ok(Self {
            new: new.bind(py).clone(),
            setattr: setattr.bind(py).clone(),
            delattr: delattr.bind(py).clone(),
            getattribute: getattribute.bind(py).clone(),
        })
    }

    /// An empty instance of `cls` (`object.__new__(cls)`): no `__init__` runs, and its slots are
    /// empty.
    #[inline]
    pub fn new_instance(&self, cls: &Bound<'py, PyType>) -> PyResult<Bound<'py, PyAny>> {
        self.new.call1((cls,))
    }

    /// Writes the slot `name` of `instance`, bypassing the class's `__setattr__`.
    #[inline]
    pub fn set_field(
        &self,
        instance: &Bound<'py, PyAny>,
        name: &Bound<'py, PyString>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<()> {
        self.setattr.call1((instance, name, value)).map(drop)
    }

    /// Reads the slot `name` of `instance` without the class's `__getattr__`: `None` when it is
    /// empty.
    pub fn get_slot(
        &self,
        instance: &Bound<'py, PyAny>,
        name: &Bound<'py, PyString>,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        match self.getattribute.call1((instance, name)) {
            Ok(value) => Ok(Some(value)),
            Err(error) if error.is_instance_of::<PyAttributeError>(instance.py()) => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Empties the slot `name` of `instance` (no error when it is empty already).
    pub fn clear_field(&self, instance: &Bound<'py, PyAny>, name: &Bound<'py, PyString>) -> PyResult<()> {
        match self.delattr.call1((instance, name)) {
            Ok(_) => Ok(()),
            Err(error) if error.is_instance_of::<PyAttributeError>(instance.py()) => Ok(()),
            Err(error) => Err(error),
        }
    }
}

/// Reads the field `name` of `instance` for encoding: `None` when its slot is empty (a field a
/// partial read left out, or one that is set when the document is first written).
#[inline]
pub fn get_field<'py>(
    instance: &Bound<'py, PyAny>,
    name: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    match instance.getattr(name) {
        Ok(value) => Ok(Some(value)),
        Err(error) if error.is_instance_of::<PyAttributeError>(instance.py()) => Ok(None),
        Err(error) => Err(error),
    }
}
