//! `CoreGridFSUpload` and `CoreGridFSDownload`: the native halves of `bsonic.GridFSUpload` and
//! `bsonic.GridFSDownload` ([`bsonic_core::gridfs`]).
//!
//! Each method that sends a command sends one, and takes `stats=` (the Python layer calls it
//! through `Client._call`). Bytes are copied once on each side: from the Python object into a
//! chunk's document, and from a batch's chunk into a Python `bytes`.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use bsonic_core::bson::{RawBson, RawDocumentBuf};
use bsonic_core::gridfs::{Bucket, Download, DownloadError, File, Pieces, Stored, Upload};
use parking_lot::Mutex;
use pyo3::IntoPyObjectExt;
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyMemoryView, PySlice};

use crate::client::{PyCallStats, PyCoreClient, PyCoreSession, finish, observed, session_of};
use crate::codec::{decode_document, decode_value, encode, encode_strict};
use crate::errors::{ShutdownError, error_in};
use crate::once::{Cache, intern};
use crate::runtime::{Deferred, drop_elsewhere, future_into_py_in};

/// The BSON value of a file id (any value BSON stores; the Python layer checks its type).
fn file_id(id: &Bound<'_, PyAny>) -> PyResult<RawBson> {
    let py = id.py();
    let document = PyDict::new(py);
    document.set_item(intern!(py, "_id"), id)?;
    let encoded = encode(&document, "file id", false)?;
    match encoded.get("_id") {
        Ok(Some(value)) => Ok(value.into()),
        _ => Err(PyValueError::new_err("a file id must be a value BSON stores")),
    }
}

fn stored(stored: Stored) -> &'static str {
    match stored {
        Stored::No => "no",
        Stored::Maybe => "maybe",
        Stored::Yes => "yes",
    }
}

fn check_process(pid: u32, what: &str) -> PyResult<()> {
    if std::process::id() != pid {
        return Err(ShutdownError::new_err(format!(
            "this GridFS {what} was started before fork(); start it again in the child process"
        )));
    }
    Ok(())
}

/// The upload of one file: `bsonic_core::gridfs::Upload`.
#[pyclass(name = "CoreGridFSUpload", module = "bsonic._core", frozen)]
pub struct PyGridFSUpload {
    upload: Upload,
    pid: u32,
}

#[pymethods]
impl PyGridFSUpload {
    /// Starts the upload of a file (no I/O) to the bucket `bucket` of `database`, through `client`
    /// (a view with the bucket's settings). `metadata` is encoded strictly: keys MongoDB would read
    /// as operators or paths are refused.
    #[new]
    #[pyo3(signature = (client, database, bucket, id, filename, *, chunk_size, metadata = None, session = None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        client: PyRef<'_, PyCoreClient>,
        database: String,
        bucket: String,
        id: &Bound<'_, PyAny>,
        filename: String,
        chunk_size: u32,
        metadata: Option<&Bound<'_, PyAny>>,
        session: Option<PyRef<'_, PyCoreSession>>,
    ) -> PyResult<Self> {
        let py = id.py();
        let core = client.client()?;
        let session = session_of(session)?;
        let id = file_id(id)?;
        let metadata = match metadata {
            None => None,
            Some(metadata) => Some(
                RawDocumentBuf::from_bytes(encode_strict(metadata, "metadata")?)
                    .map_err(|error| PyValueError::new_err(format!("invalid metadata: {error}")))?,
            ),
        };
        let bucket = Bucket::new(core, &database, &bucket);
        let upload = bucket.upload(id, filename, metadata, chunk_size, session).map_err(|error| error_in(py, error))?;
        Ok(Self { upload, pid: client.pid })
    }

    /// The file's id.
    #[getter]
    fn id<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        decode_value(py, self.upload.id().as_raw_bson_ref())
    }

    /// The bytes taken so far.
    #[getter]
    fn length(&self) -> u64 {
        self.upload.length()
    }

    /// The size of the file's chunks.
    #[getter]
    fn chunk_size(&self) -> u32 {
        self.upload.chunk_size()
    }

    /// Takes the next bytes of the file, `data[start:end]` (no I/O): `True` when a batch of chunks
    /// is ready for `flush()`. `data` is any buffer: a `bytes` is read in place, others copied.
    #[pyo3(signature = (data, start = 0, end = None))]
    fn take(&self, py: Python<'_>, data: &Bound<'_, PyAny>, start: usize, end: Option<usize>) -> PyResult<bool> {
        check_process(self.pid, "upload")?;
        let taken = if let Ok(bytes) = data.cast::<PyBytes>() {
            let bytes = bytes.as_bytes();
            let end = end.unwrap_or(bytes.len());
            let piece = bytes.get(start..end).ok_or_else(|| {
                PyValueError::new_err(format!("{start}:{end} is not within the {} bytes", bytes.len()))
            })?;
            self.upload.take(piece)
        } else {
            // Only the bytes taken are copied: a slice of a view of the buffer.
            let view = PyMemoryView::from(data)?;
            let length = view.len()?;
            let end = end.unwrap_or(length);
            if start > end || end > length {
                return Err(PyValueError::new_err(format!("{start}:{end} is not within the {length} bytes")));
            }
            let piece = if start == 0 && end == length {
                view.into_any()
            } else {
                view.get_item(PySlice::new(py, start as isize, end as isize, 1))?
            };
            let buffer = PyBuffer::<u8>::get(&piece)?;
            self.upload.take(&buffer.to_vec(py)?)
        };
        taken.map_err(|error| error_in(py, error))
    }

    /// Ends the bytes of the file (no I/O): `True` when chunks are ready for `flush()`.
    fn finish(&self, py: Python<'_>) -> PyResult<bool> {
        self.upload.finish().map_err(|error| error_in(py, error))
    }

    /// Writes the chunks that are ready (awaitable; an `insert_many`).
    #[pyo3(signature = (*, stats = None))]
    fn flush<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "upload")?;
        let upload = self.upload.clone();
        future_into_py_in(
            py,
            self.pid,
            observed(stats, async move { finish(upload.flush().await, |py, ()| Ok(py.None())) }),
        )
    }

    /// Writes the files document (awaitable; an `insert_one`) and returns it as a dict.
    #[pyo3(signature = (*, stats = None))]
    fn insert_file<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "upload")?;
        let upload = self.upload.clone();
        future_into_py_in(
            py,
            self.pid,
            observed(stats, async move {
                finish(upload.insert_file().await, |py, document| {
                    Ok(decode_document(py, &document)?.into_any().unbind())
                })
            }),
        )
    }

    /// Ends the upload where it is (no I/O): it takes and writes nothing more.
    fn discard(&self) {
        self.upload.discard();
    }

    /// Waits for a write whose caller stopped waiting (awaitable; sends nothing) and returns what
    /// the upload stored: `(chunks, file)`, each `"no"`, `"maybe"` or `"yes"`.
    fn settle<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "upload")?;
        let upload = self.upload.clone();
        future_into_py_in(py, self.pid, async move {
            let (chunks, file) = upload.settle().await;
            Deferred::value((stored(chunks), stored(file)))
        })
    }

    /// Deletes the upload's files document, if it wrote one (awaitable; a `delete_one`).
    #[pyo3(signature = (*, stats = None))]
    fn delete_file<'py>(&self, py: Python<'py>, stats: Option<PyRef<'py, PyCallStats>>) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "upload")?;
        let upload = self.upload.clone();
        future_into_py_in(
            py,
            self.pid,
            observed(stats, async move { finish(upload.delete_file().await, |py, ()| Ok(py.None())) }),
        )
    }

    /// Deletes the chunks the upload sent, by their `_id`s, up to 100,000 of them (awaitable; a
    /// `delete_many`), and returns whether some are left for the next call. It never deletes the
    /// chunks of another file with the same id.
    #[pyo3(signature = (*, stats = None))]
    fn delete_chunks<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "upload")?;
        let upload = self.upload.clone();
        future_into_py_in(
            py,
            self.pid,
            observed(stats, async move { finish(upload.delete_chunks().await, |py, left| left.into_py_any(py)) }),
        )
    }
}

/// `bsonic.errors.GridFSCorruptFileError`.
static CORRUPT_FILE_ERROR: Cache<Py<PyAny>> = Cache::new();

/// The Python error of a failed download: the client's error, or `GridFSCorruptFileError` (with
/// the file's `id` and the chunk's `n`).
fn download_error(py: Python<'_>, error: DownloadError, id: &RawBson) -> PyErr {
    match error {
        DownloadError::Failed(error) => error_in(py, error),
        DownloadError::Corrupt { n, message } => {
            let build = || -> PyResult<PyErr> {
                let class = CORRUPT_FILE_ERROR.get_or_try_init(py, || {
                    Ok::<_, PyErr>(py.import("bsonic.errors")?.getattr("GridFSCorruptFileError")?.unbind())
                })?;
                let kwargs = PyDict::new(py);
                kwargs.set_item(intern!(py, "id"), decode_value(py, id.as_raw_bson_ref())?)?;
                kwargs.set_item(intern!(py, "n"), n)?;
                Ok(PyErr::from_value(class.bind(py).call((message,), Some(&kwargs))?))
            };
            build().unwrap_or_else(|error| error)
        }
    }
}

/// The chunks of a batch for Python: a list of `bytes`, or a `CoreGridFSChunks` that
/// `CoreGridFSChunks.join` copies once into the file's bytes (`joined`).
fn batch_for(py: Python<'_>, pieces: Pieces, joined: bool) -> PyResult<Py<PyAny>> {
    if joined {
        return Ok(Py::new(py, PyGridFSChunks { pieces: Mutex::new(Some(pieces)) })?.into_any());
    }
    pieces_list(py, pieces)
}

/// The chunks of a batch as a list of `bytes` (the batch is freed off the event loop's thread).
fn pieces_list(py: Python<'_>, pieces: Pieces) -> PyResult<Py<PyAny>> {
    let list = PyList::empty(py);
    for piece in pieces.iter() {
        list.append(PyBytes::new(py, piece))?;
    }
    if pieces.bytes() > 1024 * 1024 {
        drop_elsewhere(pieces);
    }
    Ok(list.into_any().unbind())
}

/// The download of a file: `bsonic_core::gridfs::Download`.
#[pyclass(name = "CoreGridFSDownload", module = "bsonic._core", frozen)]
pub struct PyGridFSDownload {
    /// `None` once it is closed, or a read of it was cancelled or failed (which closes it).
    download: Arc<tokio::sync::Mutex<Option<Download>>>,
    /// Set by `close()`: a read still running when it came closes the download as it ends.
    closed: Arc<AtomicBool>,
    id: RawBson,
    pid: u32,
}

#[pymethods]
impl PyGridFSDownload {
    /// Opens the download of the file `id` of `length` bytes in chunks of `chunk_size` bytes, or of
    /// its bytes `start..end` (awaitable; a `find` of the chunks of the bucket `bucket` of
    /// `database`, through `client`). Returns `(chunks of the first batch, CoreGridFSDownload or
    /// None)`: `None` when the first batch has every chunk.
    #[staticmethod]
    #[pyo3(signature = (client, database, bucket, id, length, chunk_size, *, start = None, end = None, session = None, stats = None, joined = false))]
    #[allow(clippy::too_many_arguments)]
    fn open<'py>(
        py: Python<'py>,
        client: PyRef<'py, PyCoreClient>,
        database: String,
        bucket: String,
        id: &Bound<'py, PyAny>,
        length: i64,
        chunk_size: i64,
        start: Option<u64>,
        end: Option<u64>,
        session: Option<PyRef<'py, PyCoreSession>>,
        stats: Option<PyRef<'py, PyCallStats>>,
        joined: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let core = client.client()?;
        let pid = client.pid;
        let session = session_of(session)?;
        let file = File::new(file_id(id)?, length, chunk_size).map_err(|error| error_in(py, error))?;
        let range = match (start, end) {
            (None, None) => None,
            (start, end) => Some((start.unwrap_or(0), end.unwrap_or(file.length))),
        };
        let bucket = Bucket::new(core, &database, &bucket);
        let opening = async move {
            let id = file.id.clone();
            let mut download = match bucket.download(&file, range, session).await {
                Ok(download) => download,
                Err(error) => return Deferred::new(move |py| Err(download_error(py, error, &id))),
            };
            let first = download.next().await;
            let more = !download.is_exhausted();
            Deferred::new(move |py| {
                let first = match first {
                    Ok(Some(pieces)) => batch_for(py, pieces, joined)?,
                    Ok(None) => PyList::empty(py).into_any().unbind(),
                    Err(error) => return Err(download_error(py, error, &id)),
                };
                let rest = if more {
                    let download = Arc::new(tokio::sync::Mutex::new(Some(download)));
                    Py::new(py, PyGridFSDownload { download, closed: Arc::new(AtomicBool::new(false)), id, pid })?
                        .into_any()
                } else {
                    drop_elsewhere(download);
                    py.None()
                };
                (first, rest).into_py_any(py)
            })
        };
        future_into_py_in(py, pid, observed(stats, opening))
    }

    /// The chunks of the next batch (awaitable; a `getMore`), as a list of `bytes`, or `None` once
    /// every chunk was read. A read that fails or is cancelled closes the download.
    #[pyo3(signature = (*, stats = None, joined = false))]
    fn next_chunks<'py>(
        &self,
        py: Python<'py>,
        stats: Option<PyRef<'py, PyCallStats>>,
        joined: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        check_process(self.pid, "download")?;
        let download = Arc::clone(&self.download);
        let closed = Arc::clone(&self.closed);
        let id = self.id.clone();
        let reading = async move {
            let mut guard = download.lock().await;
            // Taken out while it reads: a read that is cancelled drops it, which closes it.
            let Some(mut current) = guard.take() else { return Deferred::new(|py| Ok(py.None())) };
            if closed.load(Ordering::Acquire) {
                drop_elsewhere(current);
                return Deferred::new(|py| Ok(py.None()));
            }
            let next = current.next().await;
            // A close() that came while it read: it closes the download now, and reads nothing more.
            if closed.load(Ordering::Acquire) {
                drop_elsewhere(current);
                return Deferred::new(|py| Ok(py.None()));
            }
            if next.is_ok() && !current.is_exhausted() {
                *guard = Some(current);
            } else {
                drop_elsewhere(current);
            }
            Deferred::new(move |py| match next {
                Ok(Some(pieces)) => batch_for(py, pieces, joined),
                Ok(None) => Ok(py.None()),
                Err(error) => Err(download_error(py, error, &id)),
            })
        };
        future_into_py_in(py, self.pid, observed(stats, reading))
    }

    /// Whether every chunk was handed out (a read in flight: not yet).
    #[getter]
    fn exhausted(&self) -> bool {
        match self.download.try_lock() {
            Ok(guard) => guard.as_ref().is_none_or(Download::is_exhausted),
            Err(_) => false,
        }
    }

    /// Closes the download: its cursor is closed on the server (in the background), and later
    /// reads return `None`. A read still running closes it when it ends, and returns `None`.
    fn close(&self) {
        self.closed.store(true, Ordering::Release);
        if let Ok(mut guard) = self.download.try_lock()
            && let Some(download) = guard.take()
        {
            drop_elsewhere(download);
        }
    }
}

/// The chunks of a batch of a download, held as the server sent them (`joined=True`), for
/// `CoreGridFSChunks.join`.
#[pyclass(name = "CoreGridFSChunks", module = "bsonic._core", frozen)]
pub struct PyGridFSChunks {
    /// `None` once `join` copied them.
    pieces: Mutex<Option<Pieces>>,
}

#[pymethods]
impl PyGridFSChunks {
    /// The bytes of the chunks.
    #[getter]
    fn nbytes(&self) -> usize {
        self.pieces.lock().as_ref().map_or(0, Pieces::bytes)
    }

    /// The chunks as a list of `bytes` (empty once `join` took them).
    fn to_list(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        match self.pieces.lock().take() {
            Some(pieces) => pieces_list(py, pieces),
            None => Ok(PyList::empty(py).into_any().unbind()),
        }
    }

    /// The bytes of `parts` (`bytes` and `CoreGridFSChunks`, in order) as one `bytes`: each chunk
    /// is copied once, and the batches are freed off the event loop's thread.
    #[staticmethod]
    fn join<'py>(py: Python<'py>, parts: &Bound<'py, PyList>) -> PyResult<Bound<'py, PyBytes>> {
        enum Part<'a, 'py> {
            Bytes(Bound<'py, PyBytes>),
            Chunks(&'a Pieces),
        }
        let batches: Vec<Option<Pieces>> = parts
            .iter()
            .map(|part| match part.cast::<PyGridFSChunks>() {
                Ok(chunks) => chunks.get().pieces.lock().take(),
                Err(_) => None,
            })
            .collect();
        let mut ordered = Vec::with_capacity(batches.len());
        let mut total = 0usize;
        for (part, batch) in parts.iter().zip(&batches) {
            if let Some(pieces) = batch {
                total += pieces.bytes();
                ordered.push(Part::Chunks(pieces));
            } else if part.is_instance_of::<PyGridFSChunks>() {
                // Joined before: its chunks are gone.
                return Err(PyValueError::new_err("these GridFS chunks were joined already"));
            } else {
                let bytes = part.cast_into::<PyBytes>()?;
                total += bytes.as_bytes().len();
                ordered.push(Part::Bytes(bytes));
            }
        }
        let joined = PyBytes::new_with(py, total, |buffer| {
            let mut at = 0;
            for part in &ordered {
                match part {
                    Part::Bytes(bytes) => {
                        let bytes = bytes.as_bytes();
                        buffer[at..at + bytes.len()].copy_from_slice(bytes);
                        at += bytes.len();
                    }
                    Part::Chunks(pieces) => {
                        for piece in pieces.iter() {
                            buffer[at..at + piece.len()].copy_from_slice(piece);
                            at += piece.len();
                        }
                    }
                }
            }
            Ok(())
        })?;
        drop(ordered);
        for batch in batches.into_iter().flatten() {
            drop_elsewhere(batch);
        }
        Ok(joined)
    }
}
