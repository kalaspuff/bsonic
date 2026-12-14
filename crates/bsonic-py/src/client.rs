//! `CoreClient`, `CoreCursor`, `CoreSession` and `CoreChangeStream`: the native half of
//! `bsonic.Client`, its cursors, sessions and change streams.
//!
//! Arguments are encoded to BSON on the calling thread (they are Python objects); results are
//! decoded on the event loop's thread when the call finishes, batches of documents in steps (see
//! [`crate::runtime`]).

use std::future::Future;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use bsonic_core::backend::{
    AggregateRequest, BulkWriteOutput, ChangeBatch, ChangeStreamPort, CountRequest, CursorPage, CursorPort,
    DeleteRequest, DistinctRequest, FindAndModifyRequest, FindRequest, FullDocument, FullDocumentBeforeChange, Hint,
    IndexSpec, Modification, QueryOptions, ReplaceRequest, SessionOptions, StartPoint, TransactionOptions, Update,
    UpdateRequest, WatchRequest, WatchTarget, Write, WriteModel, WriteOutcome,
};
use bsonic_core::bson::{RawDocumentBuf, Timestamp};
use bsonic_core::config::WriteConcernConfig;
use bsonic_core::events::{EventBus, EventKind};
use bsonic_core::metrics::{CallStats, LATENCY_BUCKETS_MS};
use bsonic_core::{Client, ClientConfig, Concerns, Namespace, Session, Undelivered, delivering};
use futures_util::future::Either;
use pyo3::IntoPyObjectExt;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString, PyTuple};

use crate::once::intern;
use pythonize::depythonize;

use crate::codec::{BatchDecoder, decode_document, decode_value, encode};
use crate::errors::{ConfigurationError, ShutdownError, ValidationError, error_in};
use crate::memory::PyMemoryStore;
use crate::raw::PyRawBatch;
use crate::runtime::{Deferred, drop_elsewhere, future_into_py, future_into_py_in, spawn_detached};

/// What the batches of a cursor become in Python.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Output {
    /// Lists of dicts, decoded in steps on the event loop's thread.
    Documents,
    /// [`PyRawBatch`]es: the server's documents, not decoded.
    Raw,
}

impl Output {
    fn of(raw: bool) -> Self {
        if raw { Self::Raw } else { Self::Documents }
    }
}

/// A duration in seconds (positive, finite).
fn seconds(value: Option<f64>, name: &str) -> PyResult<Option<Duration>> {
    match value {
        None => Ok(None),
        Some(value) if value.is_finite() && value > 0.0 => Ok(Some(bsonic_core::config::duration(value))),
        Some(value) => {
            Err(ValidationError::new_err(format!("{name} must be a positive number of seconds, got {value}")))
        }
    }
}

fn optional(value: Option<&Bound<'_, PyAny>>, what: &str) -> PyResult<Option<RawDocumentBuf>> {
    value.filter(|value| !value.is_none()).map(|value| encode(value, what, false)).transpose()
}

fn hint(value: Option<&Bound<'_, PyAny>>) -> PyResult<Option<Hint>> {
    match value {
        None => Ok(None),
        Some(value) if value.is_none() => Ok(None),
        Some(value) => match value.cast::<PyString>() {
            Ok(name) => Ok(Some(Hint::Name(name.to_str()?.to_owned()))),
            Err(_) => Ok(Some(Hint::Keys(encode(value, "hint", false)?))),
        },
    }
}

fn query_options(
    hint_value: Option<&Bound<'_, PyAny>>,
    collation: Option<&Bound<'_, PyAny>>,
    comment: Option<String>,
) -> PyResult<QueryOptions> {
    Ok(QueryOptions { hint: hint(hint_value)?, collation: optional(collation, "collation")?, comment })
}

fn documents(values: &Bound<'_, PyAny>, what: &str) -> PyResult<Vec<RawDocumentBuf>> {
    if values.is_instance_of::<PyDict>() || values.is_instance_of::<PyString>() {
        return Err(PyTypeError::new_err(format!(
            "{what} must be a list of documents, got a single {}",
            values.get_type().name()?
        )));
    }
    let mut encoded = Vec::new();
    for (position, value) in values.try_iter()?.enumerate() {
        encoded.push(encode(&value?, &format!("{what}[{position}]"), false)?);
    }
    Ok(encoded)
}

/// What one operation did, for the Python layer's operation records and spans: pass one as
/// `stats=` to an operation (or to a cursor's `next_batch`), and read it once the awaitable has
/// resolved. Operations without it record nothing extra.
#[pyclass(name = "CallStats", module = "bsonic._core", frozen)]
#[derive(Default)]
pub struct PyCallStats {
    inner: Arc<CallStats>,
}

#[pymethods]
impl PyCallStats {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    /// Seconds the operation took in the core (the time `client.metrics()` records).
    #[getter]
    fn duration(&self) -> f64 {
        self.inner.duration().as_secs_f64()
    }

    /// Commands sent: one (or one per batch of a large insert), and one for each retry of the
    /// driver (zero when none was sent).
    #[getter]
    fn attempts(&self) -> u32 {
        self.inner.attempts()
    }

    /// Commands the driver sent again after a retryable error.
    #[getter]
    fn retries(&self) -> u32 {
        self.inner.retries()
    }

    /// Documents the server returned.
    #[getter]
    fn documents_read(&self) -> u64 {
        self.inner.documents_read()
    }

    /// The BSON size of the documents the server returned.
    #[getter]
    fn bytes_read(&self) -> u64 {
        self.inner.bytes_read()
    }

    /// Documents the server reported inserted, modified, replaced, upserted or deleted.
    #[getter]
    fn documents_written(&self) -> u64 {
        self.inner.documents_written()
    }

    /// The BSON size of the documents, replacements and updates sent to be written.
    #[getter]
    fn bytes_written(&self) -> u64 {
        self.inner.bytes_written()
    }
}

/// `future`, recording its statistics in `stats` when there are some to record.
///
/// Without stats it is `future` itself: the future of a call is several KiB, and an `async`
/// block that chose between the two would hold it twice (as what it captured, and as what it
/// awaits), which the bridge then copies.
pub(crate) fn observed<F: Future<Output = Deferred> + Send + 'static>(
    stats: Option<PyRef<'_, PyCallStats>>,
    future: F,
) -> impl Future<Output = Deferred> + Send + 'static {
    match stats {
        Some(stats) => Either::Left(Arc::clone(&stats.inner).observe(future)),
        None => Either::Right(future),
    }
}

/// The outcome of a finished call, converted to Python on the event loop's thread.
pub(crate) fn finish<T: Send + 'static>(
    result: bsonic_core::Result<T>,
    convert: impl for<'py> FnOnce(Python<'py>, T) -> PyResult<Py<PyAny>> + Send + 'static,
) -> Deferred {
    match result {
        Ok(output) => Deferred::new(move |py| convert(py, output)),
        Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
    }
}

/// The outcome of a finished write, as [`finish`] builds it, with the write's [`Undelivered`]
/// outcome from [`delivering`]: the event loop hands the outcome over when it builds it, and drops
/// it unbuilt when the call's future was cancelled once the write finished, which reports the
/// write as cancelled.
fn finish_write<T: Send + 'static>(
    (result, undelivered): (bsonic_core::Result<T>, Option<Undelivered>),
    convert: impl for<'py> FnOnce(Python<'py>, T) -> PyResult<Py<PyAny>> + Send + 'static,
) -> Deferred {
    Deferred::new(move |py| {
        if let Some(undelivered) = undelivered {
            undelivered.delivered();
        }
        match result {
            Ok(output) => convert(py, output),
            Err(error) => Err(error_in(py, error)),
        }
    })
}

/// The first page of a cursor: `(documents, cursor or None)`, the documents decoded in steps (or
/// `(raw batch, cursor or None)`).
fn finish_page(
    client: Client,
    pid: u32,
    session: Option<Session>,
    page: bsonic_core::Result<CursorPage>,
    output: Output,
) -> Deferred {
    let page = match page {
        Ok(page) => page,
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    if output == Output::Raw {
        let raw = match PyRawBatch::new(page.batch) {
            Ok(raw) => raw,
            Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
        };
        let port = page.cursor;
        return Deferred::new(move |py| {
            let cursor = match port {
                Some(port) => Py::new(py, PyCoreCursor::new(client, pid, session, port, output))?.into_any(),
                None => py.None(),
            };
            (Py::new(py, raw)?, cursor).into_py_any(py)
        });
    }
    let mut decoder = match BatchDecoder::new(page.batch) {
        Ok(decoder) => decoder,
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    let mut cursor = Some(page.cursor);
    Deferred::in_steps(move |py: Python<'_>, deadline: Instant| {
        let list = match decoder.step(py, deadline) {
            Ok(Some(list)) => list,
            Ok(None) => return None,
            Err(error) => return Some(Err(error)),
        };
        let port = cursor.take().flatten();
        let core_cursor = match port {
            Some(port) => match Py::new(py, PyCoreCursor::new(client.clone(), pid, session.clone(), port, output)) {
                Ok(cursor) => cursor.into_any(),
                Err(error) => return Some(Err(error)),
            },
            None => py.None(),
        };
        Some((list, core_cursor).into_py_any(py))
    })
}

/// The documents of a batch, decoded in steps (the batch is freed off the event loop's thread),
/// or the raw batch.
fn finish_batch(batch: bsonic_core::Result<Option<bsonic_core::Batch>>, output: Output) -> Deferred {
    if output == Output::Raw {
        let raw = match batch {
            Ok(Some(batch)) => PyRawBatch::new(batch),
            Ok(None) => Ok(PyRawBatch::empty()),
            Err(error) => Err(error),
        };
        return match raw {
            Ok(raw) => Deferred::new(move |py| Ok(Py::new(py, raw)?.into_any())),
            Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
        };
    }
    let batch = match batch {
        Ok(Some(batch)) => batch,
        Ok(None) => return Deferred::new(|py| Ok(PyList::empty(py).into_any().unbind())),
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    let mut decoder = match BatchDecoder::new(batch) {
        Ok(decoder) => Some(decoder),
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    Deferred::in_steps(move |py: Python<'_>, deadline: Instant| {
        let step = decoder.as_mut()?.step(py, deadline);
        match step {
            Ok(Some(list)) => {
                if let Some(done) = decoder.take()
                    && done.len() > 100
                {
                    drop_elsewhere(done);
                }
                Some(Ok(list.into_any().unbind()))
            }
            Ok(None) => None,
            Err(error) => Some(Err(error)),
        }
    })
}

/// A batch of a change stream: `(events, resume token or None)`, the events decoded in steps (or a
/// raw batch); `([], None)` (or an empty raw batch) once the stream has ended.
fn finish_changes(batch: bsonic_core::Result<Option<ChangeBatch>>, output: Output) -> Deferred {
    let (batch, token) = match batch {
        Ok(Some(ChangeBatch { batch, resume_token, .. })) => (Some(batch), resume_token),
        Ok(None) => (None, None),
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    let token = move |py: Python<'_>| -> PyResult<Py<PyAny>> {
        match &token {
            Some(token) => Ok(decode_document(py, token)?.into_any().unbind()),
            None => Ok(py.None()),
        }
    };
    if output == Output::Raw {
        let raw = match batch {
            Some(batch) => PyRawBatch::new(batch),
            None => Ok(PyRawBatch::empty()),
        };
        return match raw {
            Ok(raw) => Deferred::new(move |py| (Py::new(py, raw)?, token(py)?).into_py_any(py)),
            Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
        };
    }
    let Some(batch) = batch else {
        return Deferred::new(move |py| (PyList::empty(py), token(py)?).into_py_any(py));
    };
    let mut decoder = match BatchDecoder::new(batch) {
        Ok(decoder) => Some(decoder),
        Err(error) => return Deferred::new(move |py| Err(error_in(py, error))),
    };
    Deferred::in_steps(move |py: Python<'_>, deadline: Instant| {
        let step = decoder.as_mut()?.step(py, deadline);
        match step {
            Ok(Some(list)) => {
                if let Some(done) = decoder.take()
                    && done.len() > 100
                {
                    drop_elsewhere(done);
                }
                Some(token(py).and_then(|token| (list, token).into_py_any(py)))
            }
            Ok(None) => None,
            Err(error) => Some(Err(error)),
        }
    })
}

fn parse_full_document(value: Option<&str>) -> PyResult<FullDocument> {
    Ok(match value {
        None | Some("default") => FullDocument::Default,
        Some("update_lookup") => FullDocument::UpdateLookup,
        Some("when_available") => FullDocument::WhenAvailable,
        Some("required") => FullDocument::Required,
        Some(other) => {
            return Err(PyValueError::new_err(format!(
                "full_document must be \"default\", \"update_lookup\", \"when_available\" or \"required\", got {other:?}"
            )));
        }
    })
}

fn parse_full_document_before_change(value: Option<&str>) -> PyResult<FullDocumentBeforeChange> {
    Ok(match value {
        None | Some("off") => FullDocumentBeforeChange::Off,
        Some("when_available") => FullDocumentBeforeChange::WhenAvailable,
        Some("required") => FullDocumentBeforeChange::Required,
        Some(other) => {
            return Err(PyValueError::new_err(format!(
                "full_document_before_change must be \"off\", \"when_available\" or \"required\", got {other:?}"
            )));
        }
    })
}

/// A document a call returned: decoded, or its bytes (`raw`), or `None`.
fn one_document(py: Python<'_>, document: Option<RawDocumentBuf>, raw: bool) -> PyResult<Py<PyAny>> {
    match document {
        Some(document) if raw => Ok(PyBytes::new(py, document.as_bytes()).into_any().unbind()),
        Some(document) => Ok(decode_document(py, &document)?.into_any().unbind()),
        None => Ok(py.None()),
    }
}

fn update_output(py: Python<'_>, output: bsonic_core::backend::UpdateOutput) -> PyResult<Py<PyAny>> {
    let upserted = match &output.upserted_id {
        Some(id) => decode_value(py, id.as_raw_bson_ref())?.unbind(),
        None => py.None(),
    };
    (output.matched_count, output.modified_count, upserted).into_py_any(py)
}

/// An update document, or a pipeline (a list or tuple of stages).
fn update_of(update: &Bound<'_, PyAny>, what: &str) -> PyResult<Update> {
    if update.is_instance_of::<PyList>() || update.is_instance_of::<PyTuple>() {
        Ok(Update::Pipeline(documents(update, what)?))
    } else {
        Ok(Update::Document(encode(update, what, false)?))
    }
}

/// A write of a bulk write, as `bsonic` passes it: `("insert", database, collection, document)`,
/// `("update", database, collection, filter, update, upsert, array_filters, many)`,
/// `("replace", database, collection, filter, replacement, upsert)` or
/// `("delete", database, collection, filter, many)`.
fn bulk_write_of(item: &Bound<'_, PyAny>, position: usize) -> PyResult<Write> {
    let write = item.cast::<PyTuple>().map_err(|_| {
        PyTypeError::new_err(format!(
            "writes[{position}] must be a tuple such as (\"insert\", database, collection, document)"
        ))
    })?;
    let what = |name: &str| format!("writes[{position}].{name}");
    let kind: String = write.get_item(0)?.extract()?;
    let namespace = Namespace::new(write.get_item(1)?.extract::<String>()?, write.get_item(2)?.extract::<String>()?);
    let model = match (kind.as_str(), write.len()) {
        ("insert", 4) => WriteModel::Insert(encode(&write.get_item(3)?, &what("document"), true)?),
        ("update", 8) => {
            let filters = write.get_item(6)?;
            WriteModel::Update(UpdateRequest {
                filter: encode(&write.get_item(3)?, &what("filter"), false)?,
                update: update_of(&write.get_item(4)?, &what("update"))?,
                upsert: write.get_item(5)?.extract()?,
                array_filters: (!filters.is_none()).then(|| documents(&filters, &what("array_filters"))).transpose()?,
                many: write.get_item(7)?.extract()?,
                options: QueryOptions::default(),
            })
        }
        ("replace", 6) => WriteModel::Replace(ReplaceRequest {
            filter: encode(&write.get_item(3)?, &what("filter"), false)?,
            replacement: encode(&write.get_item(4)?, &what("replacement"), false)?,
            upsert: write.get_item(5)?.extract()?,
            options: QueryOptions::default(),
        }),
        ("delete", 5) => WriteModel::Delete(DeleteRequest {
            filter: encode(&write.get_item(3)?, &what("filter"), false)?,
            many: write.get_item(4)?.extract()?,
            options: QueryOptions::default(),
        }),
        (kind, size) => {
            return Err(PyValueError::new_err(format!(
                "writes[{position}]: no write is ({kind:?}, ...) with {size} items"
            )));
        }
    };
    Ok(Write::new(namespace, model))
}

/// What a bulk write did: `(outcomes, write concern error, error)`, an outcome for each write:
/// `(0, None)` inserted, `(1, (matched, modified, upserted id))` updated or replaced,
/// `(2, count)` deleted, `(3, error)` refused, `(4, None)` not sent, `(5, None)` unknown.
fn bulk_write_output(py: Python<'_>, output: BulkWriteOutput) -> PyResult<Py<PyAny>> {
    let outcomes = PyList::empty(py);
    for outcome in output.outcomes {
        let item = match outcome {
            WriteOutcome::Inserted => (0, py.None()).into_py_any(py)?,
            WriteOutcome::Updated(update) => (1, update_output(py, update)?).into_py_any(py)?,
            WriteOutcome::Deleted(count) => (2, count).into_py_any(py)?,
            WriteOutcome::Failed(error) => (3, error_in(py, error).into_value(py)).into_py_any(py)?,
            WriteOutcome::NotSent => (4, py.None()).into_py_any(py)?,
            WriteOutcome::Unknown => (5, py.None()).into_py_any(py)?,
        };
        outcomes.append(item)?;
    }
    let concern = output.write_concern_error.map(|error| error_in(py, error).into_value(py));
    let error = output.error.map(|error| error_in(py, error).into_value(py));
    (outcomes, concern, error).into_py_any(py)
}

/// An index to create, as `bsonic.Collection.create_index` passes it.
#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct IndexArg<'py> {
    keys: Bound<'py, PyAny>,
    name: Option<String>,
    unique: Option<bool>,
    sparse: Option<bool>,
    expire_after: Option<f64>,
    partial_filter: Option<Bound<'py, PyAny>>,
    hidden: Option<bool>,
    collation: Option<Bound<'py, PyAny>>,
    weights: Option<Bound<'py, PyAny>>,
    default_language: Option<String>,
    language_override: Option<String>,
}

impl IndexArg<'_> {
    fn into_core(self, position: usize) -> PyResult<IndexSpec> {
        let expire_after = match self.expire_after {
            Some(seconds) if seconds.is_finite() && seconds >= 0.0 => Some(Duration::from_secs(seconds as u64)),
            Some(seconds) => {
                return Err(ValidationError::new_err(format!(
                    "expire_after must be a non-negative number of seconds, got {seconds}"
                )));
            }
            None => None,
        };
        Ok(IndexSpec {
            keys: encode(&self.keys, &format!("indexes[{position}].keys"), false)?,
            name: self.name,
            unique: self.unique,
            sparse: self.sparse,
            expire_after,
            partial_filter: optional(self.partial_filter.as_ref(), "partial_filter")?,
            hidden: self.hidden,
            collation: optional(self.collation.as_ref(), "collation")?,
            weights: optional(self.weights.as_ref(), "weights")?,
            default_language: self.default_language,
            language_override: self.language_override,
        })
    }
}

/// The core session of `session` (a `CoreSession` of this process), if one is given.
pub(crate) fn session_of(session: Option<PyRef<'_, PyCoreSession>>) -> PyResult<Option<Session>> {
    match session {
        None => Ok(None),
        Some(session) => {
            if std::process::id() != session.pid {
                return Err(ShutdownError::new_err(
                    "this session was started before fork(); start a new session in the child process",
                ));
            }
            Ok(Some(session.session.clone()))
        }
    }
}

/// A write concern, as `bsonic.WriteConcern.to_core()` gives it.
fn write_concern(value: Option<&Bound<'_, PyAny>>) -> PyResult<Option<WriteConcernConfig>> {
    value
        .filter(|value| !value.is_none())
        .map(|value| {
            depythonize(value).map_err(|error| ValidationError::new_err(format!("invalid write concern: {error}")))
        })
        .transpose()
}

/// A client configuration from the dict `Client._core_config()` builds.
pub fn parse_config(config: &Bound<'_, PyAny>) -> PyResult<ClientConfig> {
    depythonize(config).map_err(|error| ConfigurationError::new_err(format!("invalid client configuration: {error}")))
}

/// The event kinds `names` names (`["operation.slow", ...]`).
fn parse_event_kinds(names: &[String]) -> PyResult<Vec<EventKind>> {
    names
        .iter()
        .map(|name| {
            EventKind::parse(name).ok_or_else(|| ValidationError::new_err(format!("unknown event kind {name:?}")))
        })
        .collect()
}

/// The native client.
#[pyclass(name = "CoreClient", module = "bsonic._core", frozen)]
pub struct PyCoreClient {
    client: Client,
    /// The process that created the client (a fork() child must create its own).
    pub(crate) pid: u32,
}

impl PyCoreClient {
    pub(crate) fn client(&self) -> PyResult<Client> {
        if std::process::id() != self.pid {
            return Err(ShutdownError::new_err(
                "this bsonic client was used before fork() (it connected in the parent process); create a new Client in the child process",
            ));
        }
        Ok(self.client.clone())
    }

    fn run<'py, F>(&self, py: Python<'py>, fut: F) -> PyResult<Bound<'py, PyAny>>
    where
        F: Future<Output = Deferred> + Send + 'static,
    {
        future_into_py_in(py, self.pid, fut)
    }

    /// [`Self::run`] for an operation, whose statistics go to `stats` when the caller observes them.
    fn observe<'py, F>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
        fut: F,
    ) -> PyResult<Bound<'py, PyAny>>
    where
        F: Future<Output = Deferred> + Send + 'static,
    {
        future_into_py_in(py, self.pid, observed(stats, fut))
    }
}

#[pymethods]
impl PyCoreClient {
    /// Creates a client of the deployment the configuration names (awaitable). Parses the
    /// connection string (SRV lookups for `mongodb+srv://`) without waiting for a server.
    /// Events of the kinds in `events` are recorded from the start, the first ones of server
    /// monitoring and of the pools included.
    #[staticmethod]
    #[pyo3(signature = (config, events = Vec::new()))]
    fn connect<'py>(py: Python<'py>, config: &Bound<'py, PyAny>, events: Vec<String>) -> PyResult<Bound<'py, PyAny>> {
        let config = parse_config(config)?;
        config.validate().map_err(|error| error_in(py, error))?;
        let kinds = parse_event_kinds(&events)?;
        future_into_py(py, async move {
            match Client::connect_with_events(config, &kinds).await {
                Ok(client) => Deferred::value(PyCoreClient { client, pid: std::process::id() }),
                Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
            }
        })
    }

    /// Creates a client of an in-memory deployment (`bsonic.testing`), at once. The connection
    /// string and the options of connections are not used; the application name (which faults
    /// can target), the retries, the concerns, the timeout and the events are.
    #[staticmethod]
    #[pyo3(signature = (config, store, events = Vec::new()))]
    fn memory(
        py: Python<'_>,
        config: &Bound<'_, PyAny>,
        store: PyRef<'_, PyMemoryStore>,
        events: Vec<String>,
    ) -> PyResult<PyCoreClient> {
        let config = parse_config(config)?;
        config.validate().map_err(|error| error_in(py, error))?;
        let kinds = parse_event_kinds(&events)?;
        let bus = Arc::new(EventBus::new(config.event_capacity));
        bus.set_enabled(&kinds);
        let backend = store.store()?.backend(&config);
        let client = Client::with_backend(&config, Arc::new(backend), bus);
        Ok(PyCoreClient { client, pid: std::process::id() })
    }

    /// This client for operations with other concerns: `{"read_preference": ..., "read_concern":
    /// ..., "write_concern": ...}` as `bsonic.client` builds it, each one given replacing the
    /// client's. It shares the connections, sessions, events and metrics; close the client
    /// itself, not this one. Checked before anything is sent (`ValidationError`).
    fn with_concerns(&self, py: Python<'_>, concerns: &Bound<'_, PyAny>) -> PyResult<PyCoreClient> {
        let concerns: Concerns = depythonize(concerns)
            .map_err(|error| ValidationError::new_err(format!("invalid read preference or concerns: {error}")))?;
        let client = self.client()?.with_concerns(&concerns).map_err(|error| error_in(py, error))?;
        Ok(PyCoreClient { client, pid: self.pid })
    }

    /// `"mongodb"`, or `"memory"`.
    #[getter]
    fn backend(&self) -> &'static str {
        self.client.backend_name()
    }

    /// Whether the client is closed.
    #[getter]
    fn closed(&self) -> bool {
        self.client.is_closed()
    }

    /// Closes the client (awaitable): later calls are refused, connections closed; calls in
    /// progress are not interrupted.
    ///
    /// In a child forked after the client was created, it only resolves: the connections and
    /// the tasks that serve them belong to the parent, whose runtime has no threads in the child,
    /// so waiting for those tasks would never end.
    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if std::process::id() != self.pid {
            return future_into_py(py, async { Deferred::new(|py| Ok(py.None())) });
        }
        let client = self.client.clone();
        future_into_py(py, async move {
            client.shutdown().await;
            Deferred::new(|py| Ok(py.None()))
        })
    }

    #[pyo3(signature = (*, stats = None))]
    fn ping<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        self.observe(py, stats, async move { finish(client.ping().await, |py, ()| Ok(py.None())) })
    }

    /// The deployment's version, `(major, minor, patch)` (awaitable; the core asks once per client).
    #[pyo3(signature = (*, stats = None))]
    fn server_version<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        self.observe(py, stats, async move {
            finish(client.server_version().await, |py, version| {
                (version.major, version.minor, version.patch).into_py_any(py)
            })
        })
    }

    #[pyo3(signature = (database, command, *, session = None, stats = None))]
    fn command<'py>(
        &self,
        py: Python<'py>,
        database: String,
        command: &Bound<'py, PyAny>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let command = encode(command, "command", false)?;
        self.observe(py, stats, async move {
            finish(client.command(&database, command, session.as_ref()).await, |py, reply| {
                Ok(decode_document(py, &reply)?.into_any().unbind())
            })
        })
    }

    #[pyo3(signature = (*, stats = None))]
    fn list_database_names<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        self.observe(
            py,
            stats,
            async move { finish(client.list_database_names().await, |py, names| names.into_py_any(py)) },
        )
    }

    #[pyo3(signature = (database, *, stats = None))]
    fn drop_database<'py>(
        &self,
        py: Python<'py>,
        database: String,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        self.observe(py, stats, async move { finish(client.drop_database(&database).await, |py, ()| Ok(py.None())) })
    }

    #[pyo3(signature = (database, *, stats = None))]
    fn list_collection_names<'py>(
        &self,
        py: Python<'py>,
        database: String,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        self.observe(py, stats, async move {
            finish(client.list_collection_names(&database).await, |py, names| names.into_py_any(py))
        })
    }

    #[pyo3(signature = (database, collection, document, *, session = None, stats = None))]
    fn insert_one<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        document: &Bound<'py, PyAny>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let document = encode(document, "document", true)?;
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(delivering(client.insert_one(&namespace, document, session.as_ref())).await, |py, id| {
                Ok(decode_value(py, id.as_raw_bson_ref())?.unbind())
            })
        })
    }

    #[pyo3(signature = (database, collection, documents, *, ordered = true, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn insert_many<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        documents: &Bound<'py, PyAny>,
        ordered: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        if documents.is_instance_of::<PyDict>() {
            return Err(PyTypeError::new_err("insert_many() takes a list of documents; use insert_one() for one"));
        }
        let mut encoded = Vec::new();
        for (position, document) in documents.try_iter()?.enumerate() {
            encoded.push(encode(&document?, &format!("documents[{position}]"), true)?);
        }
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(
                delivering(client.insert_many(&namespace, encoded, ordered, session.as_ref())).await,
                |py, ids| {
                    let list = PyList::empty(py);
                    for id in &ids {
                        list.append(decode_value(py, id.as_raw_bson_ref())?)?;
                    }
                    Ok(list.into_any().unbind())
                },
            )
        })
    }

    /// Runs writes on any collections, each with an outcome of its own (awaitable): see
    /// `bulk_write_of` for the writes and `bulk_write_output` for what it returns.
    #[pyo3(signature = (writes, *, ordered = false, session = None, stats = None))]
    fn bulk_write<'py>(
        &self,
        py: Python<'py>,
        writes: &Bound<'py, PyAny>,
        ordered: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let mut parsed = Vec::new();
        for (position, write) in writes.try_iter()?.enumerate() {
            parsed.push(bulk_write_of(&write?, position)?);
        }
        self.observe(py, stats, async move {
            finish_write(delivering(client.bulk_write(parsed, ordered, session.as_ref())).await, bulk_write_output)
        })
    }

    #[pyo3(signature = (database, collection, filter, *, projection = None, sort = None, skip = None, limit = None, batch_size = None, hint = None, max_time = None, allow_disk_use = None, collation = None, comment = None, raw = false, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn find<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        projection: Option<&Bound<'py, PyAny>>,
        sort: Option<&Bound<'py, PyAny>>,
        skip: Option<u64>,
        limit: Option<i64>,
        batch_size: Option<u32>,
        hint: Option<&Bound<'py, PyAny>>,
        max_time: Option<f64>,
        allow_disk_use: Option<bool>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        if limit.is_some_and(|limit| limit < 0) {
            return Err(PyValueError::new_err("limit must not be negative"));
        }
        let request = FindRequest {
            filter: encode(filter, "filter", false)?,
            projection: optional(projection, "projection")?,
            sort: optional(sort, "sort")?,
            skip,
            limit,
            batch_size,
            max_time: seconds(max_time, "max_time")?,
            allow_disk_use,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        let pid = self.pid;
        self.observe(py, stats, async move {
            let page = client.find(&namespace, request, session.as_ref()).await;
            finish_page(client, pid, session, page, Output::of(raw))
        })
    }

    #[pyo3(signature = (database, collection, filter, *, projection = None, sort = None, skip = None, hint = None, max_time = None, collation = None, comment = None, raw = false, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn find_one<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        projection: Option<&Bound<'py, PyAny>>,
        sort: Option<&Bound<'py, PyAny>>,
        skip: Option<u64>,
        hint: Option<&Bound<'py, PyAny>>,
        max_time: Option<f64>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = FindRequest {
            filter: encode(filter, "filter", false)?,
            projection: optional(projection, "projection")?,
            sort: optional(sort, "sort")?,
            skip,
            max_time: seconds(max_time, "max_time")?,
            options: query_options(hint, collation, comment)?,
            ..Default::default()
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish(client.find_one(&namespace, request, session.as_ref()).await, move |py, document| {
                one_document(py, document, raw)
            })
        })
    }

    #[pyo3(signature = (database, collection, filter, *, update = None, replacement = None, sort = None, projection = None, upsert = false, return_after = false, array_filters = None, max_time = None, hint = None, collation = None, comment = None, raw = false, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn find_and_modify<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        update: Option<&Bound<'py, PyAny>>,
        replacement: Option<&Bound<'py, PyAny>>,
        sort: Option<&Bound<'py, PyAny>>,
        projection: Option<&Bound<'py, PyAny>>,
        upsert: bool,
        return_after: bool,
        array_filters: Option<&Bound<'py, PyAny>>,
        max_time: Option<f64>,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let modification = match (update.filter(|value| !value.is_none()), replacement.filter(|value| !value.is_none()))
        {
            (Some(update), None) => Modification::Update {
                update: if update.is_instance_of::<PyList>() || update.is_instance_of::<PyTuple>() {
                    Update::Pipeline(documents(update, "update")?)
                } else {
                    Update::Document(encode(update, "update", false)?)
                },
                array_filters: array_filters
                    .filter(|filters| !filters.is_none())
                    .map(|filters| documents(filters, "array_filters"))
                    .transpose()?,
            },
            (None, Some(replacement)) => Modification::Replace(encode(replacement, "replacement", false)?),
            (None, None) => Modification::Delete,
            (Some(_), Some(_)) => {
                return Err(PyValueError::new_err("find_and_modify takes an update or a replacement, not both"));
            }
        };
        let request = FindAndModifyRequest {
            filter: encode(filter, "filter", false)?,
            modification,
            sort: optional(sort, "sort")?,
            projection: optional(projection, "projection")?,
            upsert,
            return_after,
            max_time: seconds(max_time, "max_time")?,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(
                delivering(client.find_and_modify(&namespace, request, session.as_ref())).await,
                move |py, document| one_document(py, document, raw),
            )
        })
    }

    #[pyo3(signature = (database, collection, filter, update, *, many = false, upsert = false, array_filters = None, hint = None, collation = None, comment = None, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn update<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        update: &Bound<'py, PyAny>,
        many: bool,
        upsert: bool,
        array_filters: Option<&Bound<'py, PyAny>>,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let update = if update.is_instance_of::<PyList>() || update.is_instance_of::<PyTuple>() {
            Update::Pipeline(documents(update, "update")?)
        } else {
            Update::Document(encode(update, "update", false)?)
        };
        let request = UpdateRequest {
            filter: encode(filter, "filter", false)?,
            update,
            many,
            upsert,
            array_filters: array_filters
                .filter(|filters| !filters.is_none())
                .map(|filters| documents(filters, "array_filters"))
                .transpose()?,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(delivering(client.update(&namespace, request, session.as_ref())).await, update_output)
        })
    }

    #[pyo3(signature = (database, collection, filter, replacement, *, upsert = false, hint = None, collation = None, comment = None, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn replace_one<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        replacement: &Bound<'py, PyAny>,
        upsert: bool,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = ReplaceRequest {
            filter: encode(filter, "filter", false)?,
            replacement: encode(replacement, "replacement", false)?,
            upsert,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(delivering(client.replace_one(&namespace, request, session.as_ref())).await, update_output)
        })
    }

    #[pyo3(signature = (database, collection, filter, *, many = false, hint = None, collation = None, comment = None, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn delete<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        many: bool,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = DeleteRequest {
            filter: encode(filter, "filter", false)?,
            many,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish_write(delivering(client.delete(&namespace, request, session.as_ref())).await, |py, count| {
                count.into_py_any(py)
            })
        })
    }

    #[pyo3(signature = (database, collection, filter, *, skip = None, limit = None, max_time = None, hint = None, collation = None, comment = None, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn count_documents<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        filter: &Bound<'py, PyAny>,
        skip: Option<u64>,
        limit: Option<u64>,
        max_time: Option<f64>,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = CountRequest {
            filter: encode(filter, "filter", false)?,
            skip,
            limit,
            max_time: seconds(max_time, "max_time")?,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish(client.count_documents(&namespace, request, session.as_ref()).await, |py, count| {
                count.into_py_any(py)
            })
        })
    }

    /// The distinct values of `key` among the documents `filter` matches: a list of values, or
    /// with `raw` the BSON array's bytes (a document whose keys are the positions).
    #[pyo3(signature = (database, collection, key, filter, *, max_time = None, hint = None, collation = None, comment = None, raw = false, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn distinct<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        key: String,
        filter: &Bound<'py, PyAny>,
        max_time: Option<f64>,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = DistinctRequest {
            key,
            filter: encode(filter, "filter", false)?,
            max_time: seconds(max_time, "max_time")?,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish(client.distinct(&namespace, request, session.as_ref()).await, move |py, values| {
                if raw {
                    return Ok(PyBytes::new(py, values.as_bytes()).into_any().unbind());
                }
                let list = PyList::empty(py);
                for value in &values {
                    let value = value.map_err(|error| {
                        crate::errors::InvalidResponseError::new_err(format!("invalid BSON: {error}"))
                    })?;
                    list.append(decode_value(py, value)?)?;
                }
                Ok(list.into_any().unbind())
            })
        })
    }

    #[pyo3(signature = (database, collection, pipeline, *, batch_size = None, max_time = None, allow_disk_use = None, let_vars = None, hint = None, collation = None, comment = None, raw = false, session = None, stats = None))]
    #[allow(clippy::too_many_arguments)]
    fn aggregate<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        pipeline: &Bound<'py, PyAny>,
        batch_size: Option<u32>,
        max_time: Option<f64>,
        allow_disk_use: Option<bool>,
        let_vars: Option<&Bound<'py, PyAny>>,
        hint: Option<&Bound<'py, PyAny>>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let session = session_of(session)?;
        let request = AggregateRequest {
            pipeline: documents(pipeline, "pipeline")?,
            batch_size,
            max_time: seconds(max_time, "max_time")?,
            allow_disk_use,
            let_vars: optional(let_vars, "let")?,
            options: query_options(hint, collation, comment)?,
        };
        let namespace = Namespace::new(database, collection);
        let pid = self.pid;
        self.observe(py, stats, async move {
            let page = client.aggregate(&namespace, request, session.as_ref()).await;
            finish_page(client, pid, session, page, Output::of(raw))
        })
    }

    /// Opens a change stream (awaitable `CoreChangeStream`): on a collection (`database` and
    /// `collection`), a database (`collection` is `None`) or the deployment (both `None`). At
    /// most one of `resume_after`, `start_after` and `start_at_operation_time` (a `(time,
    /// increment)` pair).
    #[pyo3(signature = (
        database, collection, pipeline, *, full_document = None, full_document_before_change = None,
        resume_after = None, start_after = None, start_at_operation_time = None, batch_size = None,
        max_await_time = None, show_expanded_events = None, collation = None, comment = None, raw = false,
        stats = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn watch<'py>(
        &self,
        py: Python<'py>,
        database: Option<String>,
        collection: Option<String>,
        pipeline: &Bound<'py, PyAny>,
        full_document: Option<&str>,
        full_document_before_change: Option<&str>,
        resume_after: Option<&Bound<'py, PyAny>>,
        start_after: Option<&Bound<'py, PyAny>>,
        start_at_operation_time: Option<(u32, u32)>,
        batch_size: Option<u32>,
        max_await_time: Option<f64>,
        show_expanded_events: Option<bool>,
        collation: Option<&Bound<'py, PyAny>>,
        comment: Option<String>,
        raw: bool,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let target = match (database, collection) {
            (Some(database), Some(collection)) => WatchTarget::Collection(Namespace::new(database, collection)),
            (Some(database), None) => WatchTarget::Database(database),
            (None, None) => WatchTarget::Deployment,
            (None, Some(_)) => return Err(PyValueError::new_err("a collection needs its database")),
        };
        let resume_after = optional(resume_after, "resume_after")?;
        let start_after = optional(start_after, "start_after")?;
        let start = match (resume_after, start_after, start_at_operation_time) {
            (None, None, None) => None,
            (Some(token), None, None) => Some(StartPoint::ResumeAfter(token)),
            (None, Some(token), None) => Some(StartPoint::StartAfter(token)),
            (None, None, Some((time, increment))) => Some(StartPoint::OperationTime(Timestamp { time, increment })),
            _ => {
                return Err(PyValueError::new_err(
                    "give at most one of resume_after, start_after and start_at_operation_time",
                ));
            }
        };
        let request = WatchRequest {
            pipeline: documents(pipeline, "pipeline")?,
            full_document: parse_full_document(full_document)?,
            full_document_before_change: parse_full_document_before_change(full_document_before_change)?,
            start,
            batch_size,
            max_await_time: seconds(max_await_time, "max_await_time")?,
            show_expanded_events,
            collation: optional(collation, "collation")?,
            comment,
        };
        let pid = self.pid;
        let output = Output::of(raw);
        let max_await_time = request.max_await_time;
        self.observe(py, stats, async move {
            match client.watch(target, request).await {
                Ok(port) => Deferred::new(move |py| {
                    Ok(Py::new(py, PyCoreChangeStream::new(client, pid, port, max_await_time, output))?.into_any())
                }),
                Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
            }
        })
    }

    #[pyo3(signature = (database, collection, indexes, *, stats = None))]
    fn create_indexes<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        indexes: Vec<IndexArg<'py>>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let indexes = indexes
            .into_iter()
            .enumerate()
            .map(|(position, index)| index.into_core(position))
            .collect::<PyResult<_>>()?;
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move {
            finish(client.create_indexes(&namespace, indexes).await, |py, names| names.into_py_any(py))
        })
    }

    #[pyo3(signature = (database, collection, *, stats = None))]
    fn list_indexes<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let namespace = Namespace::new(database, collection);
        let pid = self.pid;
        self.observe(py, stats, async move {
            let page = client.list_indexes(&namespace).await;
            finish_page(client, pid, None, page, Output::Documents)
        })
    }

    #[pyo3(signature = (database, collection, name, *, stats = None))]
    fn drop_index<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        name: String,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let namespace = Namespace::new(database, collection);
        self.observe(
            py,
            stats,
            async move { finish(client.drop_index(&namespace, &name).await, |py, ()| Ok(py.None())) },
        )
    }

    #[pyo3(signature = (database, collection, *, stats = None))]
    fn drop_collection<'py>(
        &self,
        py: Python<'py>,
        database: String,
        collection: String,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let namespace = Namespace::new(database, collection);
        self.observe(py, stats, async move { finish(client.drop_collection(&namespace).await, |py, ()| Ok(py.None())) })
    }

    /// Starts a session (awaitable `CoreSession`).
    #[pyo3(signature = (*, causal_consistency = None, snapshot = None))]
    fn start_session<'py>(
        &self,
        py: Python<'py>,
        causal_consistency: Option<bool>,
        snapshot: Option<bool>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let client = self.client()?;
        let options = SessionOptions { causal_consistency, snapshot, ..Default::default() };
        let pid = self.pid;
        self.run(py, async move {
            match client.start_session(options).await {
                Ok(session) => Deferred::value(PyCoreSession { client, session, pid }),
                Err(error) => Deferred::new(move |py| Err(error_in(py, error))),
            }
        })
    }

    /// The metrics: `{"operations": {name: {calls, errors, attempts, retries, duration,
    /// latency_buckets}}, "in_flight": n, "latency_buckets_ms": [...], "pools": [{address,
    /// max_size, connections, in_use, pending, checkouts, checkout_failures, timeouts, wait_time,
    /// cleared}]}`.
    fn metrics<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let snapshot = self.client.metrics().snapshot();
        let operations = PyDict::new(py);
        for (name, counters) in snapshot.operations {
            let entry = PyDict::new(py);
            entry.set_item(intern!(py, "calls"), counters.calls)?;
            entry.set_item(intern!(py, "errors"), counters.errors)?;
            entry.set_item(intern!(py, "attempts"), counters.attempts)?;
            entry.set_item(intern!(py, "retries"), counters.retries)?;
            entry.set_item(intern!(py, "duration"), counters.duration)?;
            entry.set_item(intern!(py, "latency_buckets"), counters.latency_buckets)?;
            operations.set_item(name, entry)?;
        }
        let metrics = PyDict::new(py);
        metrics.set_item(intern!(py, "operations"), operations)?;
        metrics.set_item(intern!(py, "in_flight"), snapshot.in_flight)?;
        metrics.set_item(intern!(py, "latency_buckets_ms"), LATENCY_BUCKETS_MS.to_vec())?;
        let pools = PyList::empty(py);
        for pool in snapshot.pools {
            let entry = PyDict::new(py);
            entry.set_item(intern!(py, "address"), pool.address)?;
            entry.set_item(intern!(py, "max_size"), pool.max_size)?;
            entry.set_item(intern!(py, "connections"), pool.connections)?;
            entry.set_item(intern!(py, "in_use"), pool.in_use)?;
            entry.set_item(intern!(py, "pending"), pool.pending)?;
            entry.set_item(intern!(py, "checkouts"), pool.checkouts)?;
            entry.set_item(intern!(py, "checkout_failures"), pool.checkout_failures)?;
            entry.set_item(intern!(py, "timeouts"), pool.timeouts)?;
            entry.set_item(intern!(py, "wait_time"), pool.wait_time)?;
            entry.set_item(intern!(py, "cleared"), pool.cleared)?;
            pools.append(entry)?;
        }
        metrics.set_item(intern!(py, "pools"), pools)?;
        Ok(metrics)
    }

    fn reset_metrics(&self) {
        self.client.metrics().reset();
    }

    /// Records events of exactly these kinds from now on (`["operation.slow", ...]`).
    fn enable_events(&self, kinds: Vec<String>) -> PyResult<()> {
        let parsed = parse_event_kinds(&kinds)?;
        // A closed client records nothing (its driver reports its own shutdown as failures).
        if !self.client.is_closed() {
            self.client.events().set_enabled(&parsed);
        }
        Ok(())
    }

    /// Takes up to `max` buffered events: `[(kind, message, {field: value})]`.
    fn drain_events<'py>(&self, py: Python<'py>, max: usize) -> PyResult<Bound<'py, PyList>> {
        let list = PyList::empty(py);
        for event in self.client.events().drain(max) {
            let fields = PyDict::new(py);
            for (name, value) in &event.fields {
                fields.set_item(*name, value)?;
            }
            list.append((event.kind.as_str(), event.message, fields))?;
        }
        Ok(list)
    }

    /// Waits up to `timeout` seconds until events are buffered (awaitable; returns whether they are).
    fn wait_events<'py>(&self, py: Python<'py>, timeout: f64) -> PyResult<Bound<'py, PyAny>> {
        let events = self.client.events().clone();
        let timeout = bsonic_core::config::duration(timeout);
        self.run(py, async move {
            let buffered = events.wait(timeout).await;
            Deferred::value(buffered)
        })
    }

    /// Returns and resets the number of events dropped because the buffer was full.
    fn take_dropped_events(&self) -> u64 {
        self.client.events().take_dropped()
    }
}

/// The rest of a cursor's batches.
#[pyclass(name = "CoreCursor", module = "bsonic._core", frozen)]
pub struct PyCoreCursor {
    client: Client,
    pid: u32,
    /// The session the cursor was opened in: it reads its batches in it.
    session: Option<Session>,
    port: Arc<tokio::sync::Mutex<Option<Box<dyn CursorPort>>>>,
    exhausted: Arc<AtomicBool>,
    closed: Arc<AtomicBool>,
    output: Output,
}

impl PyCoreCursor {
    fn new(client: Client, pid: u32, session: Option<Session>, port: Box<dyn CursorPort>, output: Output) -> Self {
        Self {
            client,
            pid,
            session,
            port: Arc::new(tokio::sync::Mutex::new(Some(port))),
            exhausted: Arc::new(AtomicBool::new(false)),
            closed: Arc::new(AtomicBool::new(false)),
            output,
        }
    }
}

#[pymethods]
impl PyCoreCursor {
    /// Whether the server has no more batches.
    #[getter]
    fn exhausted(&self) -> bool {
        self.exhausted.load(Ordering::Acquire)
    }

    /// The next batch (awaitable): a list of documents, or a `RawBatch` for a raw cursor; empty
    /// once the cursor is exhausted or closed.
    #[pyo3(signature = (*, stats = None))]
    fn next_batch<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        if std::process::id() != self.pid {
            return Err(ShutdownError::new_err(
                "this cursor was created before fork(); run the query again in the child process",
            ));
        }
        let client = self.client.clone();
        let session = self.session.clone();
        let port = Arc::clone(&self.port);
        let exhausted = Arc::clone(&self.exhausted);
        let closed = Arc::clone(&self.closed);
        let output = self.output;
        let fetching = async move {
            let mut guard = port.lock().await;
            let Some(cursor) = guard.as_mut() else { return finish_batch(Ok(None), output) };
            let batch = client.get_more(cursor.as_mut(), session.as_ref()).await;
            if cursor.is_exhausted() || closed.load(Ordering::Acquire) {
                exhausted.store(true, Ordering::Release);
                // Closes the cursor on the server if it has more (in the background).
                guard.take();
            }
            finish_batch(batch, output)
        };
        future_into_py_in(py, self.pid, observed(stats, fetching))
    }

    /// Closes the cursor: the server forgets it (in the background), and later batches are empty.
    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        self.exhausted.store(true, Ordering::Release);
        close_port(&self.port, self.pid);
    }
}

/// An open change stream: the native half of `bsonic.ChangeStream`.
#[pyclass(name = "CoreChangeStream", module = "bsonic._core", frozen)]
pub struct PyCoreChangeStream {
    client: Client,
    pid: u32,
    port: Arc<tokio::sync::Mutex<Option<Box<dyn ChangeStreamPort>>>>,
    /// The server's wait for changes, which the client's timeout does not count.
    max_await_time: Option<Duration>,
    exhausted: Arc<AtomicBool>,
    closed: Arc<AtomicBool>,
    output: Output,
}

impl PyCoreChangeStream {
    fn new(
        client: Client,
        pid: u32,
        port: Box<dyn ChangeStreamPort>,
        max_await_time: Option<Duration>,
        output: Output,
    ) -> Self {
        Self {
            client,
            pid,
            port: Arc::new(tokio::sync::Mutex::new(Some(port))),
            max_await_time,
            exhausted: Arc::new(AtomicBool::new(false)),
            closed: Arc::new(AtomicBool::new(false)),
            output,
        }
    }
}

#[pymethods]
impl PyCoreChangeStream {
    /// Whether the stream has ended (an invalidation, an error it cannot go on after, or
    /// `close()`).
    #[getter]
    fn exhausted(&self) -> bool {
        self.exhausted.load(Ordering::Acquire)
    }

    /// The next batch (awaitable): `(events, resume token or None)`, the events a list of dicts or a
    /// `RawBatch`, possibly empty (nothing changed within the server's wait); `([], None)` once the
    /// stream has ended. The first batch is the opening's, without I/O.
    #[pyo3(signature = (*, stats = None))]
    fn next_batch<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        if std::process::id() != self.pid {
            return Err(ShutdownError::new_err(
                "this change stream was opened before fork(); open it again in the child process",
            ));
        }
        let client = self.client.clone();
        let port = Arc::clone(&self.port);
        let exhausted = Arc::clone(&self.exhausted);
        let closed = Arc::clone(&self.closed);
        let output = self.output;
        let max_await_time = self.max_await_time;
        let fetching = async move {
            let mut guard = port.lock().await;
            let Some(stream) = guard.as_mut() else { return finish_changes(Ok(None), output) };
            let batch = client.next_changes(stream.as_mut(), max_await_time).await;
            if stream.is_exhausted() || closed.load(Ordering::Acquire) {
                exhausted.store(true, Ordering::Release);
                // Closes the stream on the server (in the background).
                guard.take();
            }
            finish_changes(batch, output)
        };
        future_into_py_in(py, self.pid, observed(stats, fetching))
    }

    /// Closes the stream: the server forgets it (in the background), and later batches are empty.
    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        self.exhausted.store(true, Ordering::Release);
        close_port(&self.port, self.pid);
    }
}

/// Drops the port of a cursor or a change stream that `close()` closed, which closes it on the
/// server (in the background): at once, or when a batch in flight holds it, as soon as that batch
/// has ended, answered or cancelled. A cancelled batch is dropped where it waits, before it could
/// take the port: the port left behind would hold the driver's unfinished `getMore`, and with it a
/// connection checked out, for as long as the Python object lives, and the client's `close()`
/// would wait for that connection.
fn close_port<P: ?Sized + Send + 'static>(port: &Arc<tokio::sync::Mutex<Option<Box<P>>>>, pid: u32) {
    if let Ok(mut guard) = port.try_lock() {
        guard.take();
        return;
    }
    // In a child forked while a batch was in flight, the lock is the parent's batch's for good.
    if std::process::id() != pid {
        return;
    }
    let port = Arc::clone(port);
    spawn_detached(async move {
        drop(port.lock().await.take());
    });
}

/// A session: the native half of `bsonic.Session`.
#[pyclass(name = "CoreSession", module = "bsonic._core", frozen)]
pub struct PyCoreSession {
    client: Client,
    session: Session,
    pid: u32,
}

impl PyCoreSession {
    fn check_process(&self) -> PyResult<()> {
        if std::process::id() != self.pid {
            return Err(ShutdownError::new_err(
                "this session was started before fork(); start a new session in the child process",
            ));
        }
        Ok(())
    }
}

#[pymethods]
impl PyCoreSession {
    /// Whether a transaction is in progress (started, and neither committed nor aborted; a
    /// transaction whose commit was sent is not, whatever the outcome).
    #[getter]
    fn in_transaction(&self) -> bool {
        self.session.in_transaction()
    }

    /// Whether the session has ended.
    #[getter]
    fn ended(&self) -> bool {
        self.session.has_ended()
    }

    /// Starts a transaction (awaitable).
    #[pyo3(signature = (*, read_concern = None, write_concern = None, max_commit_time = None))]
    fn start_transaction<'py>(
        &self,
        py: Python<'py>,
        read_concern: Option<String>,
        write_concern: Option<&Bound<'py, PyAny>>,
        max_commit_time: Option<f64>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.check_process()?;
        let options = TransactionOptions {
            read_concern,
            write_concern: self::write_concern(write_concern)?,
            max_commit_time: seconds(max_commit_time, "max_commit_time")?,
        };
        let session = self.session.clone();
        future_into_py_in(py, self.pid, async move {
            finish(session.start_transaction(options).await, |py, ()| Ok(py.None()))
        })
    }

    /// Commits the transaction (awaitable). The commit runs to its end even when the awaitable
    /// is cancelled.
    #[pyo3(signature = (*, stats = None))]
    fn commit_transaction<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.check_process()?;
        let client = self.client.clone();
        let session = self.session.clone();
        let finishing = async move { finish(client.commit_transaction(&session).await, |py, ()| Ok(py.None())) };
        future_into_py_in(py, self.pid, observed(stats, finishing))
    }

    /// Aborts the transaction (awaitable). The abort runs to its end even when the awaitable is
    /// cancelled.
    #[pyo3(signature = (*, stats = None))]
    fn abort_transaction<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.check_process()?;
        let client = self.client.clone();
        let session = self.session.clone();
        let finishing = async move { finish(client.abort_transaction(&session).await, |py, ()| Ok(py.None())) };
        future_into_py_in(py, self.pid, observed(stats, finishing))
    }

    /// Ends the session (awaitable): aborts its transaction, if one is in progress. In a child
    /// forked after the session started, it only resolves (the session is the parent's).
    fn end<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if std::process::id() != self.pid {
            return future_into_py(py, async { Deferred::new(|py| Ok(py.None())) });
        }
        let client = self.client.clone();
        let session = self.session.clone();
        future_into_py_in(
            py,
            self.pid,
            async move { finish(client.end_session(&session).await, |py, ()| Ok(py.None())) },
        )
    }
}
