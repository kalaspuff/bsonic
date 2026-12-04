//! Change events, split for the model layer: the documents that model plans decode are handed
//! over as bytes, and the rest of the event as bsonic decodes documents without a model.

use bsonic_core::bson::{RawBsonRef, RawDocument};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyString};

use crate::codec;
use crate::errors::InvalidResponseError;
use crate::reader;

fn invalid(error: impl std::fmt::Display) -> PyErr {
    InvalidResponseError::new_err(format!("invalid BSON from the server: {error}"))
}

/// The bytes of a document value, `None` for a null; other values are not documents.
fn document_bytes<'py>(py: Python<'py>, value: RawBsonRef<'_>) -> Option<Option<Bound<'py, PyBytes>>> {
    match value {
        RawBsonRef::Document(document) => Some(Some(PyBytes::new(py, document.as_bytes()))),
        RawBsonRef::Null | RawBsonRef::Undefined => Some(None),
        _ => None,
    }
}

/// The parts of a change event: the event, decoded, without the documents below; and the bytes
/// of its `fullDocument`, `fullDocumentBeforeChange`, `documentKey` and of its update's
/// `updatedFields` (`None` where the event has none, or a null).
type ChangeParts<'py> = (
    Bound<'py, PyDict>,
    Option<Bound<'py, PyBytes>>,
    Option<Bound<'py, PyBytes>>,
    Option<Bound<'py, PyBytes>>,
    Option<Bound<'py, PyBytes>>,
);

/// Decodes a change event for the model layer (see [`ChangeParts`]).
///
/// The documents a model decodes, and the fields its paths type, are left as bytes, so that its
/// plan reads them exactly as it reads a stored document. A value under one of those keys that is
/// not a document (a pipeline reshaped it) stays in the event, decoded.
#[pyfunction]
pub fn decode_change<'py>(py: Python<'py>, data: &[u8]) -> PyResult<ChangeParts<'py>> {
    let document = RawDocument::from_bytes(data).map_err(invalid)?;
    let event = PyDict::new(py);
    let (mut full, mut before, mut key, mut updated) = (None, None, None, None);
    for element in document {
        let (name, value) = element.map_err(invalid)?;
        let slot = match name.as_str() {
            "fullDocument" => Some(&mut full),
            "fullDocumentBeforeChange" => Some(&mut before),
            "documentKey" => Some(&mut key),
            _ => None,
        };
        if let Some(slot) = slot
            && let Some(bytes) = document_bytes(py, value)
        {
            *slot = bytes;
            continue;
        }
        if name.as_str() == "updateDescription"
            && let RawBsonRef::Document(description) = value
        {
            let decoded = PyDict::new(py);
            for item in description {
                let (field, value) = item.map_err(invalid)?;
                if field.as_str() == "updatedFields"
                    && let Some(bytes) = document_bytes(py, value)
                {
                    updated = bytes;
                    continue;
                }
                decoded.set_item(PyString::new(py, field.as_str()), codec::decode_value(py, value)?)?;
            }
            event.set_item(PyString::new(py, name.as_str()), decoded)?;
            continue;
        }
        event.set_item(PyString::new(py, name.as_str()), codec::decode_value(py, value)?)?;
    }
    Ok((event, full, before, key, updated))
}

/// The string value of `key` in the document `data` (the entity of a polymorphic model's
/// document, in its type attribute), `None` when the document has none or another type.
#[pyfunction]
pub fn entity_of(data: &[u8], key: &str) -> PyResult<Option<String>> {
    reader::check_document(data).map_err(invalid)?;
    let found = reader::find(data, key.as_bytes()).map_err(invalid)?;
    Ok(match found {
        Some(element) if element.tag == reader::STRING => {
            Some(String::from_utf8_lossy(reader::string_value(element.value)).into_owned())
        }
        _ => None,
    })
}
