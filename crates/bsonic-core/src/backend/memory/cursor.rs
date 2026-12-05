//! Cursors of an in-memory deployment: the documents of a query, handed over in batches as the
//! server sizes them.

use std::collections::VecDeque;

use async_trait::async_trait;
use bson::RawArrayBuf;

use super::state::Stored;
use super::{Command, MemoryBackend, Retry, Step};
use crate::backend::{Batch, CursorPage, CursorPort, Namespace, SessionPort};
use crate::error::{Error, Result};

/// The documents of a first batch when the request sets no batch size (the server's default).
const DEFAULT_FIRST_BATCH: usize = 101;

/// The most bytes of documents a batch holds (the server's 16 MiB limit of a reply's documents).
const MAX_BATCH_BYTES: usize = 16 * 1024 * 1024;

/// The documents of a query that the first batch did not hold.
pub(super) struct MemoryCursor {
    backend: MemoryBackend,
    namespace: Namespace,
    documents: VecDeque<Stored>,
    batch_size: Option<usize>,
    /// The error the query met after its last document: the batch that would hold the next
    /// document fails with it, as a server's `getMore` does.
    error: Option<Error>,
}

impl std::fmt::Debug for MemoryCursor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MemoryCursor")
            .field("namespace", &self.namespace)
            .field("remaining", &self.documents.len())
            .field("failed", &self.error.is_some())
            .finish_non_exhaustive()
    }
}

/// How many of `documents` the next batch holds: up to `size` (no limit for `None`), and no
/// more bytes than a reply holds (at least one document); and whether that fills the batch, so
/// that the server would not read the document after them.
fn taken<'a>(documents: impl IntoIterator<Item = &'a Stored>, size: Option<usize>) -> (usize, bool) {
    let mut count = 0;
    let mut bytes = 0;
    for document in documents {
        if size.is_some_and(|size| count >= size) || (count > 0 && bytes + document.as_bytes().len() > MAX_BATCH_BYTES)
        {
            return (count, true);
        }
        bytes += document.as_bytes().len();
        count += 1;
    }
    (count, size.is_some_and(|size| count >= size))
}

/// The documents of the next batch, as [`taken`] counts them.
fn batch(documents: &mut VecDeque<Stored>, size: Option<usize>) -> RawArrayBuf {
    let (count, _) = taken(&*documents, size);
    let mut array = RawArrayBuf::new();
    for document in documents.drain(..count) {
        array.push(document.as_ref());
    }
    array
}

/// The documents of a first batch: `batch_size`, or the server's default.
fn first_size(batch_size: Option<u32>) -> usize {
    match batch_size {
        Some(size) => usize::try_from(size).unwrap_or(usize::MAX),
        None => DEFAULT_FIRST_BATCH,
    }
}

/// Whether a query that met an error after `documents` fails in its first batch: the server
/// reads the documents of a batch one at a time until it is full, and fails the command when it
/// meets the error first. When the first batch fills before the error, it is the error of the
/// `getMore` that would read past them ([`page`] takes it).
pub(super) fn fails_first_batch(documents: &[Stored], batch_size: Option<u32>) -> bool {
    let (count, full) = taken(documents, Some(first_size(batch_size)));
    count == documents.len() && !full
}

/// The first page of a query's documents: the first batch (of `batch_size` documents, or the
/// server's default), and a cursor when more are left. `error` is what the query met after its
/// last document, where [`fails_first_batch`] says the first batch holds it not: the `getMore`
/// that reads past the documents before it fails with it.
pub(super) fn page(
    backend: &MemoryBackend,
    namespace: &Namespace,
    documents: Vec<Stored>,
    batch_size: Option<u32>,
    error: Option<Error>,
) -> CursorPage {
    let mut documents: VecDeque<Stored> = documents.into();
    let first = batch(&mut documents, Some(first_size(batch_size)));
    let cursor: Option<Box<dyn CursorPort>> = if documents.is_empty() && error.is_none() {
        None
    } else {
        Some(Box::new(MemoryCursor {
            backend: backend.clone(),
            namespace: namespace.clone(),
            documents,
            // A batch size of 0 asks for the server's default in a getMore: no limit.
            batch_size: batch_size.filter(|size| *size > 0).map(|size| usize::try_from(size).unwrap_or(usize::MAX)),
            error,
        }))
    };
    CursorPage { batch: Batch::new(first), cursor }
}

#[async_trait]
impl CursorPort for MemoryCursor {
    async fn next_batch(&mut self, session: Option<&mut dyn SessionPort>) -> Result<Option<Batch>> {
        if self.is_exhausted() {
            return Ok(None);
        }
        let backend = self.backend.clone();
        let session = backend.session(session)?;
        let size = self.batch_size;
        let documents = &mut self.documents;
        let error = &mut self.error;
        let command = Command::read("getMore", Some(&self.namespace), Retry::Never);
        let batch = backend
            .run(command, session, |_, _| {
                let (count, full) = taken(&*documents, size);
                // The batch reads past the last document: it fails, and the server closes the
                // cursor with the documents it read.
                if count == documents.len()
                    && !full
                    && let Some(error) = error.take()
                {
                    documents.clear();
                    return Step::Done(Err(error));
                }
                Step::Done(Ok(batch(documents, size)))
            })
            .await?;
        Ok(Some(Batch::new(batch)))
    }

    fn is_exhausted(&self) -> bool {
        self.documents.is_empty() && self.error.is_none()
    }
}
