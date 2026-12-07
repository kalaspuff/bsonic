//! `RawBatch`: the documents of one batch of a cursor as the server sent them, not decoded.
//!
//! A raw batch keeps the server's reply (no copy per document) and is built on the event loop's
//! thread at once, whatever its size. Python reads its documents as BSON bytes, or decodes them
//! when it wants dicts; the model layer decodes them straight into model instances.

use std::collections::HashSet;

use bsonic_core::Batch;
use bsonic_core::bson::{RawArrayBuf, RawDocumentBuf};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList};

use crate::codec::{Locations, decode_batch, locate};
use crate::encoder::PyRawDocument;
use crate::errors::InvalidResponseError;
use crate::reader::{self, Elements};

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

    /// The results of a query with joins (`Query.join()`, `Query.fetch()`) taken apart. Each result
    /// is `{key: <a document of the model>, <array>: [<the documents a $lookup added>], ...}`:
    /// returns the batch of the documents at `key`, in order, and for each of `arrays` the batch of
    /// the documents that array holds in every result, each `_id` once (the first document with it),
    /// so that a target that many results refer to is decoded once. A result without an array
    /// adds nothing to its batch.
    ///
    /// Raises `InvalidResponseError` when a result is not of that shape.
    fn split(&self, key: &str, arrays: Vec<String>) -> PyResult<(Self, Vec<Self>)> {
        let invalid = |message: &str| InvalidResponseError::new_err(format!("a result of a join {message}"));
        let mut documents = RawArrayBuf::new();
        let mut joined: Vec<(RawArrayBuf, Seen<'_>)> =
            arrays.iter().map(|_| (RawArrayBuf::new(), HashSet::new())).collect();
        for result in self.each()? {
            reader::check_document(result).map_err(|error| invalid(error.0))?;
            let mut found = false;
            let mut elements = Elements::new(result);
            while let Some(element) = elements.next().map_err(|error| invalid(error.0))? {
                if element.key == key.as_bytes() {
                    if element.tag != reader::DOCUMENT || found {
                        return Err(invalid(&format!("holds no single document at {key:?}")));
                    }
                    documents.push(owned(element.value).map_err(|error| invalid(&error))?);
                    found = true;
                    continue;
                }
                let Some(position) = arrays.iter().position(|name| element.key == name.as_bytes()) else {
                    continue;
                };
                if element.tag != reader::ARRAY {
                    return Err(invalid(&format!("holds no array at {:?}", arrays[position])));
                }
                let (batch, seen) = &mut joined[position];
                let mut items = Elements::new(element.value);
                while let Some(item) = items.next().map_err(|error| invalid(error.0))? {
                    if item.tag != reader::DOCUMENT {
                        return Err(invalid("holds a looked-up value that is not a document"));
                    }
                    let id = reader::find(item.value, b"_id").map_err(|error| invalid(error.0))?;
                    let Some(id) = id else {
                        return Err(invalid("holds a looked-up document without an _id"));
                    };
                    if seen.insert((id.tag, id.value)) {
                        batch.push(owned(item.value).map_err(|error| invalid(&error))?);
                    }
                }
            }
            if !found {
                return Err(invalid(&format!("holds no document at {key:?}")));
            }
        }
        let made = |array: RawArrayBuf| Self::new(Batch::new(array)).map_err(|error| invalid(&error.message));
        let targets = joined.into_iter().map(|(array, _)| made(array)).collect::<PyResult<Vec<_>>>()?;
        Ok((made(documents)?, targets))
    }

    fn __repr__(&self) -> String {
        format!("<bsonic.RawBatch of {} documents, {} bytes>", self.locations.len(), self.nbytes())
    }
}

/// The `_id`s of the documents a join's array added to its batch: their BSON type and value's bytes.
type Seen<'a> = HashSet<(u8, &'a [u8])>;

/// A copy of the embedded document `bytes` (a whole document: the reader checked its length).
fn owned(bytes: &[u8]) -> Result<RawDocumentBuf, String> {
    RawDocumentBuf::from_bytes(bytes.to_vec()).map_err(|error| format!("holds an invalid document: {error}"))
}
