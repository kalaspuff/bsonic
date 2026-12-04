//! Where decoding runs, and how often it takes the GIL: on other threads, attaching once per
//! batch or once per document, and in parallel (which only free-threaded Python allows).

use std::sync::mpsc;

use parking_lot::Mutex;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList};

use crate::decode::{self, Ctx};
use crate::plan::Plan;
use crate::reader;

/// A `bytes` object's buffer, readable from other threads while the object is kept alive
/// (`bytes` are immutable).
struct Shared {
    _owner: Py<PyBytes>,
    ptr: usize,
    len: usize,
}

impl Shared {
    fn new(data: &Bound<'_, PyBytes>) -> Self {
        let bytes = data.as_bytes();
        Self { _owner: data.clone().unbind(), ptr: bytes.as_ptr() as usize, len: bytes.len() }
    }

    fn bytes(&self) -> &[u8] {
        // SAFETY: the buffer of an immutable bytes object that `_owner` keeps alive.
        unsafe { std::slice::from_raw_parts(self.ptr as *const u8, self.len) }
    }
}

/// Decodes `docs` (into dicts, or models with `plan`) on this thread: attached once for all
/// of them, or once per document (`per_doc`). With `keep_state`, the thread keeps its Python
/// thread state between documents (it detaches and attaches again: `PyEval_SaveThread` and
/// `PyEval_RestoreThread`) instead of creating and destroying one per document.
fn decode_attached(docs: &[&[u8]], plan: Option<&Plan>, per_doc: bool, keep_state: bool) -> PyResult<Py<PyList>> {
    if per_doc && keep_state {
        return Python::attach(|py| {
            let list = PyList::empty(py);
            for doc in docs {
                py.detach(|| ());
                let mut ctx = Ctx::new(py, false)?;
                let item = match plan {
                    Some(plan) => decode::model(&mut ctx, plan, doc)?,
                    None => decode::any_document(&mut ctx, doc)?.into_any(),
                };
                list.append(item)?;
            }
            Ok(list.unbind())
        });
    }
    if !per_doc {
        return Python::attach(|py| {
            let list = match plan {
                Some(plan) => decode::decode_model_docs(py, docs, plan)?,
                None => decode::decode_dict_docs(py, docs)?,
            };
            Ok(list.unbind())
        });
    }
    let list = Python::attach(|py| PyList::empty(py).unbind());
    for doc in docs {
        Python::attach(|py| {
            let mut ctx = Ctx::new(py, false)?;
            let item = match plan {
                Some(plan) => decode::model(&mut ctx, plan, doc)?,
                None => decode::any_document(&mut ctx, doc)?.into_any(),
            };
            list.bind(py).append(item)
        })?;
    }
    Ok(list)
}

/// Decodes on another thread while this one waits without the GIL (nothing else runs Python).
#[pyfunction]
#[pyo3(signature = (data, *, per_doc = false, keep_state = false, plan = None))]
pub fn decode_on_thread(
    py: Python<'_>,
    data: &Bound<'_, PyBytes>,
    per_doc: bool,
    keep_state: bool,
    plan: Option<Py<Plan>>,
) -> PyResult<Py<PyList>> {
    let shared = Shared::new(data);
    py.detach(move || {
        std::thread::scope(|scope| {
            scope
                .spawn(|| {
                    let docs = reader::documents(shared.bytes(), false)?;
                    decode_attached(&docs, plan.as_ref().map(|plan| plan.get()), per_doc, keep_state)
                })
                .join()
                .map_err(|_| PyRuntimeError::new_err("decoding thread panicked"))?
        })
    })
}

/// Decoding running on another thread, polled from Python (to time it while the event loop's
/// thread keeps running Python code).
#[pyclass(module = "spike_decode._native")]
pub struct DecodeJob {
    receiver: Mutex<Option<mpsc::Receiver<PyResult<Py<PyList>>>>>,
    result: Mutex<Option<PyResult<Py<PyList>>>>,
}

#[pymethods]
impl DecodeJob {
    fn done(&self) -> bool {
        if self.result.lock().is_some() {
            return true;
        }
        let received = self.receiver.lock().as_ref().and_then(|receiver| receiver.try_recv().ok());
        match received {
            Some(result) => {
                *self.result.lock() = Some(result);
                true
            }
            None => false,
        }
    }

    fn result(&self, py: Python<'_>) -> PyResult<Py<PyList>> {
        if !self.done() {
            let receiver = self.receiver.lock().take();
            let result = py.detach(|| receiver.and_then(|receiver| receiver.recv().ok()));
            *self.result.lock() = result;
        }
        match self.result.lock().take() {
            Some(result) => result,
            None => Err(PyRuntimeError::new_err("no result")),
        }
    }
}

#[pyfunction]
#[pyo3(signature = (data, *, per_doc = false, keep_state = false, plan = None))]
pub fn start_decode_thread(
    data: &Bound<'_, PyBytes>,
    per_doc: bool,
    keep_state: bool,
    plan: Option<Py<Plan>>,
) -> DecodeJob {
    let shared = Shared::new(data);
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        let result = reader::documents(shared.bytes(), false)
            .and_then(|docs| decode_attached(&docs, plan.as_ref().map(|plan| plan.get()), per_doc, keep_state));
        let _ = sender.send(result);
        Python::attach(|_py| drop(shared));
    });
    DecodeJob { receiver: Mutex::new(Some(receiver)), result: Mutex::new(None) }
}

/// Decodes the documents in `threads` chunks on as many threads (in parallel only without a
/// GIL), and joins the lists.
#[pyfunction]
#[pyo3(signature = (data, threads, *, plan = None))]
pub fn decode_dicts_parallel<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyBytes>,
    threads: usize,
    plan: Option<Py<Plan>>,
) -> PyResult<Bound<'py, PyList>> {
    let shared = Shared::new(data);
    let plan = plan.as_ref().map(|plan| plan.get());
    let parts = py.detach(|| {
        let docs = reader::documents(shared.bytes(), false)?;
        let chunk = docs.len().div_ceil(threads.max(1)).max(1);
        std::thread::scope(|scope| {
            let handles: Vec<_> =
                docs.chunks(chunk).map(|part| scope.spawn(move || decode_attached(part, plan, false, false))).collect();
            handles
                .into_iter()
                .map(|handle| handle.join().map_err(|_| PyRuntimeError::new_err("decoding thread panicked"))?)
                .collect::<PyResult<Vec<_>>>()
        })
    })?;
    let list = PyList::empty(py);
    for part in parts {
        for item in part.bind(py).iter() {
            list.append(item)?;
        }
    }
    Ok(list)
}
