//! `bsonic.Ref`, in Rust: a reference to a document of another model, which a field stores as that
//! document's id (`Attr[bsonic.Ref[Customer]]`).
//!
//! Reads build one for each stored id ([`crate::plan::Kind::Ref`]). A reference holds an ObjectId
//! (the id of most models) as its 12 bytes, and builds the `bsonic.ObjectId` when `ref.id` is read,
//! so that a read builds one object for it, as for a plain `ObjectId` field; it holds other ids as
//! the Python values their fields hold. What a reference does beyond holding its id (checking the
//! id against the target's type, fetching the target, pydantic's schema) is Python's:
//! `python/bsonic/refs.py`, which the methods here call.

use crate::once::Cache;
use crate::once::intern;
use parking_lot::Mutex;
use pyo3::exceptions::{PyAttributeError, PyTypeError};
use pyo3::prelude::*;
use pyo3::pyclass::CompareOp;
use pyo3::types::{PyDict, PyTuple, PyType};
use pyo3::{PyTraverseError, PyVisit};

use crate::types::PyObjectId;

/// What a reference learns after it is built: what it was read through, and what a fetch found.
#[derive(Default)]
struct State {
    /// The repository that read the document holding the reference (or that the instance it was
    /// built from is bound to): where `fetch()` reads without a client.
    source: Option<Py<PyAny>>,
    /// The target as the last fetch found it (`None` inside: the document does not exist); `None`:
    /// not fetched.
    value: Option<Py<PyAny>>,
}

/// The id a reference holds.
pub enum Id {
    /// An ObjectId, by its bytes (every ObjectId is held so: never as `Value`).
    ObjectId([u8; 12]),
    /// Any other id, as its model's id field holds it.
    Value(Py<PyAny>),
}

impl Id {
    /// The id of a Python value: an ObjectId's bytes, else the value.
    pub fn of(value: Bound<'_, PyAny>) -> Self {
        match value.cast::<PyObjectId>() {
            Ok(id) => Self::ObjectId(id.get().bytes),
            Err(_) => Self::Value(value.unbind()),
        }
    }

    /// The id as a Python value.
    pub fn object<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match self {
            Self::ObjectId(bytes) => Ok(Bound::new(py, PyObjectId { bytes: *bytes })?.into_any()),
            Self::Value(value) => Ok(value.bind(py).clone()),
        }
    }

    fn clone_ref(&self, py: Python<'_>) -> Self {
        match self {
            Self::ObjectId(bytes) => Self::ObjectId(*bytes),
            Self::Value(value) => Self::Value(value.clone_ref(py)),
        }
    }
}

/// A reference to a document of the model `model`, by its id: the value of a field annotated
/// `Attr[bsonic.Ref[Customer]]`.
#[pyclass(name = "Ref", module = "bsonic", frozen)]
pub struct PyReference {
    /// The model the reference points to.
    pub model: Py<PyType>,
    /// The id of the document, as its model's id field holds it.
    pub id: Id,
    state: Mutex<State>,
}

/// `bsonic.refs`, imported on first use.
static REFS: Cache<Py<PyModule>> = Cache::new();

fn refs(py: Python<'_>) -> PyResult<&Bound<'_, PyModule>> {
    Ok(REFS.get_or_try_init(py, || Ok::<_, PyErr>(py.import("bsonic.refs")?.unbind()))?.bind(py))
}

impl PyReference {
    /// A reference that a read built: its id is decoded already, and `source` read it.
    pub fn read(model: Py<PyType>, id: Id, source: Option<Py<PyAny>>) -> Self {
        Self { model, id, state: Mutex::new(State { source, value: None }) }
    }

    fn with(&self, py: Python<'_>, id: Id, value: bool) -> Self {
        let state = self.state.lock();
        Self {
            model: self.model.clone_ref(py),
            id,
            state: Mutex::new(State {
                source: state.source.as_ref().map(|source| source.clone_ref(py)),
                value: if value { state.value.as_ref().map(|found| found.clone_ref(py)) } else { None },
            }),
        }
    }
}

#[pymethods]
impl PyReference {
    /// A reference to `target` (a model instance, `Ref(ada)`), or to the document of `model` with
    /// the id `id` (`Ref(Customer, ada_id)`). The id is checked against the type of the model's
    /// id; a reference built from an instance knows it as fetched.
    #[new]
    #[pyo3(signature = (target, id = None, /))]
    fn new(py: Python<'_>, target: &Bound<'_, PyAny>, id: Option<&Bound<'_, PyAny>>) -> PyResult<Self> {
        let built = refs(py)?.getattr(intern!(py, "_parts"))?.call1((target, id))?;
        #[allow(clippy::type_complexity)]
        let (model, id, source, value): (
            Bound<'_, PyType>,
            Bound<'_, PyAny>,
            Option<Bound<'_, PyAny>>,
            Option<(Bound<'_, PyAny>,)>,
        ) = built.extract()?;
        // `value`: `(instance,)` when the reference was built from an instance, else `None`.
        let state = State { source: source.map(Bound::unbind), value: value.map(|(found,)| found.unbind()) };
        Ok(Self { model: model.unbind(), id: Id::of(id), state: Mutex::new(state) })
    }

    /// A reference built from parts checked already (bsonic's own: a field's check, a fetch).
    /// `value`: `(instance,)` for one that holds what a fetch found, else `None`.
    #[staticmethod]
    #[pyo3(signature = (model, id, source, value))]
    fn _make(
        model: Bound<'_, PyType>,
        id: Bound<'_, PyAny>,
        source: Option<Bound<'_, PyAny>>,
        value: Option<(Bound<'_, PyAny>,)>,
    ) -> Self {
        let state = State { source: source.map(Bound::unbind), value: value.map(|(found,)| found.unbind()) };
        Self { model: model.unbind(), id: Id::of(id), state: Mutex::new(state) }
    }

    /// The id of the referenced document.
    ///
    /// Raises `AttributeError` when the target keeps its `_id` in a field of another name and
    /// declares a field named `id` (whose value the reference does not hold): `key` is the stored
    /// `_id` of every target, and `value.id` that field once fetched.
    #[getter]
    fn id<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        // The message, set when the model class was created; `None` for the targets of most models.
        let refusal = self.model.bind(py).getattr(intern!(py, "__bsonic_ref_id__"))?;
        if !refusal.is_none() {
            return Err(PyAttributeError::new_err(refusal.unbind()));
        }
        self.id.object(py)
    }

    /// The stored `_id` of the referenced document, whatever the target names its id field.
    #[getter]
    fn key<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.id.object(py)
    }

    /// The model the reference points to.
    #[getter]
    fn model(&self, py: Python<'_>) -> Py<PyType> {
        self.model.clone_ref(py)
    }

    /// Whether the reference holds what a fetch found (`fetch()`, `bsonic.fetch_refs()`, or the
    /// instance it was built from).
    #[getter]
    fn fetched(&self) -> bool {
        self.state.lock().value.is_some()
    }

    /// The referenced instance as the last fetch found it, or `None` when it did not exist.
    ///
    /// Raises `bsonic.RefNotFetchedError` when nothing fetched it: reading the value never reads
    /// the database.
    #[getter]
    fn value(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        if let Some(value) = &self.state.lock().value {
            return Ok(value.clone_ref(py));
        }
        Err(PyErr::from_value(refs(py)?.getattr(intern!(py, "_not_fetched"))?.call1((&self.model,))?))
    }

    /// Reads the referenced document (`None` when it does not exist), and keeps it as `value`.
    ///
    /// Without `client` it reads through the repository that read the document holding the
    /// reference, else the current default client (`bsonic.use()`, `bsonic.set_default_client()`).
    #[pyo3(signature = (client = None, /))]
    fn fetch<'py>(slf: &Bound<'py, Self>, client: Option<&Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyAny>> {
        let py = slf.py();
        refs(py)?.getattr(intern!(py, "_fetch"))?.call1((slf, client))
    }

    /// The repository the reference reads through without a client (`None`: none).
    #[getter]
    fn _source(&self, py: Python<'_>) -> Option<Py<PyAny>> {
        self.state.lock().source.as_ref().map(|source| source.clone_ref(py))
    }

    /// Keeps `value` as what a fetch found.
    fn _set_value(&self, value: Py<PyAny>) {
        self.state.lock().value = Some(value);
    }

    fn __richcmp__(&self, other: &Bound<'_, PyAny>, op: CompareOp) -> PyResult<Py<PyAny>> {
        let py = other.py();
        let Ok(other) = other.cast::<Self>() else {
            return Ok(py.NotImplemented());
        };
        let other = other.get();
        let same = self.model.bind(py).is(other.model.bind(py))
            && match (&self.id, &other.id) {
                (Id::ObjectId(first), Id::ObjectId(second)) => first == second,
                (Id::Value(first), Id::Value(second)) => first.bind(py).eq(second.bind(py))?,
                _ => false,
            };
        Ok(match op {
            CompareOp::Eq => same.into_pyobject(py)?.to_owned().into_any().unbind(),
            CompareOp::Ne => (!same).into_pyobject(py)?.to_owned().into_any().unbind(),
            _ => py.NotImplemented(),
        })
    }

    fn __hash__(&self, py: Python<'_>) -> PyResult<isize> {
        match &self.id {
            Id::ObjectId(bytes) => {
                let mut hasher = std::hash::DefaultHasher::new();
                std::hash::Hash::hash(bytes, &mut hasher);
                Ok(std::hash::Hasher::finish(&hasher) as isize)
            }
            Id::Value(value) => value.bind(py).hash(),
        }
    }

    fn __repr__(&self, py: Python<'_>) -> PyResult<String> {
        Ok(format!("Ref({}, {})", self.model.bind(py).name()?, self.id.object(py)?.repr()?))
    }

    fn __reduce__<'py>(slf: &Bound<'py, Self>) -> PyResult<Bound<'py, PyTuple>> {
        let py = slf.py();
        let this = slf.get();
        let arguments = PyTuple::new(py, [this.model.bind(py).clone().into_any(), this.id.object(py)?])?;
        PyTuple::new(py, [slf.get_type().into_any(), arguments.into_any()])
    }

    /// A copy that holds the same id, and what the reference fetched.
    fn __copy__(&self, py: Python<'_>) -> Self {
        self.with(py, self.id.clone_ref(py), true)
    }

    /// A copy that holds a copy of the id, and not what the reference fetched (fetch it again).
    fn __deepcopy__(&self, py: Python<'_>, memo: &Bound<'_, PyDict>) -> PyResult<Self> {
        let copy = py.import(intern!(py, "copy"))?.getattr(intern!(py, "deepcopy"))?;
        let id = match &self.id {
            Id::ObjectId(bytes) => Id::ObjectId(*bytes),
            Id::Value(value) => Id::of(copy.call1((value.bind(py), memo))?),
        };
        Ok(self.with(py, id, false))
    }

    /// `Ref[Customer]`, for annotations.
    #[classmethod]
    fn __class_getitem__<'py>(cls: &Bound<'py, PyType>, item: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let py = cls.py();
        if let Ok(items) = item.cast::<PyTuple>()
            && items.len() != 1
        {
            return Err(PyTypeError::new_err("Ref takes one model: Ref[Customer]"));
        }
        py.import(intern!(py, "types"))?.getattr(intern!(py, "GenericAlias"))?.call1((cls, item))
    }

    /// The pydantic schema of `Ref[Model]` (`bsonic.refs._pydantic_schema`): the target's id, in
    /// the form the id has in JSON, its JSON schema and dumps.
    #[classmethod]
    fn __get_pydantic_core_schema__<'py>(
        cls: &Bound<'py, PyType>,
        source: &Bound<'py, PyAny>,
        handler: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = cls.py();
        refs(py)?.getattr(intern!(py, "_pydantic_schema"))?.call1((source, handler))
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.model)?;
        if let Id::Value(value) = &self.id {
            visit.call(value)?;
        }
        if let Some(state) = self.state.try_lock() {
            if let Some(source) = &state.source {
                visit.call(source)?;
            }
            if let Some(value) = &state.value {
                visit.call(value)?;
            }
        }
        Ok(())
    }

    fn __clear__(&self) {
        let mut state = self.state.lock();
        state.source = None;
        state.value = None;
    }
}
