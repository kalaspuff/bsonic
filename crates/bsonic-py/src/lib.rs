//! `bsonic._core`: the native module behind the `bsonic` Python package.
//!
//! A thin binding layer over `bsonic-core`: conversions (BSON to Python and back), the asyncio
//! bridge and exceptions. Keep logic in the core crate. Every public item must be reflected in
//! `python/bsonic/_core.pyi` (`scripts/check_consistency.py` compares them).

mod change;
mod client;
mod codec;
mod decoder;
mod encoder;
mod errors;
mod gridfs;
mod instance;
mod memory;
mod once;
mod plan;
mod raw;
mod reader;
mod reference;
mod runtime;
mod types;

use pyo3::prelude::*;
use pyo3::types::{IntoPyDict, PyBytes, PyDict};

/// All event kinds as `(name, default level, description)` tuples.
#[pyfunction]
fn event_kinds() -> Vec<(&'static str, &'static str, &'static str)> {
    bsonic_core::events::EventKind::ALL
        .iter()
        .map(|kind| (kind.as_str(), kind.default_level().as_str(), kind.description()))
        .collect()
}

/// Every operation name the metrics report.
#[pyfunction]
fn operation_names() -> Vec<&'static str> {
    bsonic_core::metrics::Operation::ALL.iter().map(|operation| operation.as_str()).collect()
}

/// Checks a client configuration (`Client._core_config()`) without connecting: raises
/// `ConfigurationError` with what to change.
#[pyfunction]
fn validate_config(py: Python<'_>, config: &Bound<'_, PyAny>) -> PyResult<()> {
    let config = client::parse_config(config)?;
    config.validate().map_err(|error| errors::error_in(py, error))
}

/// The connection string with its password replaced by `***`.
#[pyfunction]
fn redact_uri(uri: &str) -> String {
    bsonic_core::config::redact_uri(uri)
}

/// Encodes a mapping as BSON (the bytes of one document). `strict` refuses keys that MongoDB
/// would read as operators or paths (empty, `$...`, with a `.`) at every level, as for a document
/// that comes from the application rather than from a read.
#[pyfunction]
#[pyo3(signature = (document, *, strict = false))]
fn encode<'py>(py: Python<'py>, document: &Bound<'py, PyAny>, strict: bool) -> PyResult<Bound<'py, PyBytes>> {
    if strict {
        return Ok(PyBytes::new(py, &codec::encode_strict(document, "document")?));
    }
    let encoded = codec::encode(document, "document", false)?;
    Ok(PyBytes::new(py, encoded.as_bytes()))
}

/// Decodes the bytes of one BSON document.
#[pyfunction]
fn decode<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyDict>> {
    let document = bsonic_core::bson::RawDocument::from_bytes(data)
        .map_err(|error| errors::InvalidDocumentError::new_err(format!("invalid BSON: {error}")))?;
    codec::decode_document(py, document)
}

/// Gives a child process forked with `fork()` state of its own: trackers of cancelled calls and
/// detached writes, and new ObjectId values (registered with `os.register_at_fork` where there is
/// `fork()`). It locks nothing a thread of the parent may have held at the moment of fork()
/// (`bsonic_core::fork`): the child would wait for it forever.
#[pyfunction]
fn _reset_after_fork() {
    runtime::reset_after_fork();
    bsonic_core::oid::reset_after_fork();
}

/// Waits (awaitable) until the calls cancelled before it have stopped, and the writes among them
/// that were sent, which finish on their own, have ended: a read made after it shows what those
/// writes did (settling an instance's cancelled write reads only then).
#[pyfunction]
fn cancelled_writes_ended(py: Python<'_>) -> PyResult<Bound<'_, PyAny>> {
    runtime::writes_ended(py)
}

/// Stops the Tokio runtime before the interpreter finalizes (registered with `atexit`).
///
/// Afterwards every awaitable raises `ShutdownError`. Only for interpreter exit: the runtime
/// cannot be restarted in the same process.
#[pyfunction]
fn _shutdown(py: Python<'_>) {
    runtime::shutdown(py);
}

// The module runs without the GIL on free-threaded Python (3.14t, 3.15t): its classes are frozen,
// and what threads share is behind locks and atomics (docs/adr/0006-version-specific-wheels.md).
#[pymodule(gil_used = false)]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("CORE_VERSION", bsonic_core::VERSION)?;
    errors::register(m)?;
    m.add_class::<types::PyObjectId>()?;
    m.add_class::<reference::PyReference>()?;
    m.add_class::<client::PyCoreClient>()?;
    m.add_class::<client::PyCallStats>()?;
    m.add_class::<client::PyCoreCursor>()?;
    m.add_class::<client::PyCoreSession>()?;
    m.add_class::<client::PyCoreChangeStream>()?;
    m.add_class::<gridfs::PyGridFSUpload>()?;
    m.add_class::<gridfs::PyGridFSDownload>()?;
    m.add_class::<gridfs::PyGridFSChunks>()?;
    m.add_class::<memory::PyMemoryStore>()?;
    m.add_class::<raw::PyRawBatch>()?;
    m.add_class::<plan::DocumentPlan>()?;
    m.add_class::<encoder::PyRawDocument>()?;
    m.add_class::<encoder::PyValueKind>()?;
    m.add_class::<encoder::PyEncodedValue>()?;
    m.add_function(wrap_pyfunction!(cancelled_writes_ended, m)?)?;
    m.add_function(wrap_pyfunction!(decoder::decode_model, m)?)?;
    m.add_function(wrap_pyfunction!(decoder::decode_models, m)?)?;
    m.add_function(wrap_pyfunction!(decoder::decode_fields, m)?)?;
    m.add_function(wrap_pyfunction!(change::decode_change, m)?)?;
    m.add_function(wrap_pyfunction!(change::entity_of, m)?)?;
    m.add_function(wrap_pyfunction!(encoder::encode_model, m)?)?;
    m.add_function(wrap_pyfunction!(encoder::diff_documents, m)?)?;
    m.add_function(wrap_pyfunction!(event_kinds, m)?)?;
    m.add_function(wrap_pyfunction!(operation_names, m)?)?;
    m.add_function(wrap_pyfunction!(validate_config, m)?)?;
    m.add_function(wrap_pyfunction!(redact_uri, m)?)?;
    m.add_function(wrap_pyfunction!(encode, m)?)?;
    m.add_function(wrap_pyfunction!(decode, m)?)?;
    m.add_function(wrap_pyfunction!(_reset_after_fork, m)?)?;
    let shutdown = wrap_pyfunction!(_shutdown, m)?;
    m.add_function(shutdown.clone())?;
    // atexit runs hooks in reverse order of registration, so hooks that applications register
    // after importing bsonic run first and can still use it. See runtime.rs.
    m.py().import("atexit")?.call_method1("register", (shutdown,))?;
    // Windows has no fork() (and no `os.register_at_fork`).
    let os = m.py().import("os")?;
    if os.hasattr("register_at_fork")? {
        os.call_method(
            "register_at_fork",
            (),
            Some(&[("after_in_child", m.getattr("_reset_after_fork")?)].into_py_dict(m.py())?),
        )?;
    }
    Ok(())
}
