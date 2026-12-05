//! `RawBatch`: the documents of one batch of a cursor as the server sent them, not decoded.
//!
//! A raw batch keeps the server's reply (no copy per document) and is built on the event loop's
//! thread at once, whatever its size. Python reads its documents as BSON bytes, or decodes them
//! when it wants dicts; the model layer decodes them straight into model instances.

use bsonic_core::Batch;
use bsonic_core::bson::{RawArrayBuf, RawDocumentBuf};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList};

use crate::codec::{Locations, decode_batch, locate};
use crate::encoder::PyRawDocument;
use crate::errors::InvalidResponseError;

/// The documents of one batch of a cursor, as BSON: `len(batch)` documents, `bytes(batch)` the
/// documents one after another, `batch.documents()` each one's bytes, `batch.decode()` dicts.
#[pyclass(name = "RawBatch", module = "bsonic", frozen)]
pub struct PyRawBatch {
    batch: Batch,
    locations: Locations,
}

impl PyRawBatch {
    /// The raw batch of `batch` (off the event loop's thread: it reads the documents' lengths).
    pub fn new(batch: Batch) -> bsonic_core::Result<Self> {
        let locations = locate(&batch)?;
        Ok(Self { batch, locations })
    }

    /// A batch without documents.
    pub fn empty() -> Self {
        Self { batch: Batch::new(RawArrayBuf::new()), locations: Locations::new() }
    }

    /// The bytes of each document, in order.
    pub(crate) fn each(&self) -> PyResult<impl Iterator<Item = &[u8]>> {
        let bytes = self.bytes()?;
        Ok(self.locations.iter().map(move |&(start, end)| &bytes[start..end]))
    }

    fn bytes(&self) -> PyResult<&[u8]> {
        let array = self.batch.documents().map_err(|error| InvalidResponseError::new_err(error.message.clone()))?;
        Ok(array.as_bytes())
    }
}

#[pymethods]
impl PyRawBatch {
    /// A batch of `documents` (each one complete BSON document), as a cursor returns them: for
    /// tests, and documents kept elsewhere.
    #[staticmethod]
    fn from_documents(documents: Vec<Vec<u8>>) -> PyResult<Self> {
        let mut array = RawArrayBuf::new();
        for data in documents {
            let document = RawDocumentBuf::from_bytes(data)
                .map_err(|error| PyValueError::new_err(format!("not a BSON document: {error}")))?;
            array.push(document);
        }
        Self::new(Batch::new(array)).map_err(|error| PyValueError::new_err(error.message.clone()))
    }

    /// The number of documents.
    fn __len__(&self) -> usize {
        self.locations.len()
    }

    /// The size of the documents, in bytes.
    #[getter]
    fn nbytes(&self) -> usize {
        self.locations.iter().map(|(start, end)| end - start).sum()
    }

    /// The documents one after another, each a complete BSON document.
    fn __bytes__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let bytes = self.bytes()?;
        PyBytes::new_with(py, self.nbytes(), |buffer| {
            let mut position = 0;
            for &(start, end) in &self.locations {
                buffer[position..position + end - start].copy_from_slice(&bytes[start..end]);
                position += end - start;
            }
            Ok(())
        })
    }

    /// Each document's BSON bytes, in order.
    fn documents<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let bytes = self.bytes()?;
        PyList::new(py, self.locations.iter().map(|&(start, end)| PyBytes::new(py, &bytes[start..end])))
    }

    /// Each document as a `RawDocument`: a read-only mapping that decodes a value as it is read.
    fn raw_documents<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let bytes = self.bytes()?;
        let documents = self.locations.iter().map(|&(start, end)| PyRawDocument::of(bytes[start..end].to_vec()));
        PyList::new(py, documents.map(|document| Bound::new(py, document)).collect::<PyResult<Vec<_>>>()?)
    }

    /// The documents decoded into dicts, as a query returns them (at once: a cursor of dicts
    /// decodes large batches in steps that leave the event loop free).
    fn decode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        decode_batch(py, &self.batch, &self.locations)
    }

    fn __repr__(&self) -> String {
        format!("<bsonic.RawBatch of {} documents, {} bytes>", self.locations.len(), self.nbytes())
    }
}
