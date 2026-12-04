//! Cursors of an in-memory deployment: the documents of a query, handed over in batches as the
//! server sizes them.

use std::collections::VecDeque;

use async_trait::async_trait;
use bson::RawArrayBuf;

use super::state::Stored;
use super::{Command, MemoryBackend, Retry, Step};
use crate::backend::{Batch, CursorPage, CursorPort, Namespace, SessionPort};
use crate::error::Result;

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
}

impl std::fmt::Debug for MemoryCursor {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("MemoryCursor")
            .field("namespace", &self.namespace)
            .field("remaining", &self.documents.len())
            .finish_non_exhaustive()
    }
}

/// The documents of the next batch: up to `size` (no limit for `None`), and no more bytes than a
/// reply holds (at least one document).
fn batch(documents: &mut VecDeque<Stored>, size: Option<usize>) -> RawArrayBuf {
    let mut array = RawArrayBuf::new();
    let mut count = 0;
    let mut bytes = 0;
    while let Some(document) = documents.front() {
        if size.is_some_and(|size| count >= size)
            || (count > 0 && bytes + document.as_bytes().len() > MAX_BATCH_BYTES)
        {
            break;
        }
        bytes += document.as_bytes().len();
        count += 1;
        let document = documents.pop_front().expect("a document");
        array.push(document.as_ref());
    }
    array
}

/// The first page of a query's documents: the first batch (of `batch_size` documents, or the
/// server's default), and a cursor when more are left.
pub(super) fn page(
    backend: &MemoryBackend,
    namespace: &Namespace,
    documents: Vec<Stored>,
    batch_size: Option<u32>,
) -> CursorPage {
    let mut documents: VecDeque<Stored> = documents.into();
    let first = match batch_size {
        Some(size) => usize::try_from(size).unwrap_or(usize::MAX),
        None => DEFAULT_FIRST_BATCH,
    };
    let first = batch(&mut documents, Some(first));
    let cursor: Option<Box<dyn CursorPort>> = if documents.is_empty() {
        None
    } else {
        Some(Box::new(MemoryCursor {
            backend: backend.clone(),
            namespace: namespace.clone(),
            documents,
            // A batch size of 0 asks for the server's default in a getMore: no limit.
            batch_size: batch_size.filter(|size| *size > 0).map(|size| usize::try_from(size).unwrap_or(usize::MAX)),
        }))
    };
    CursorPage { batch: Batch::new(first), cursor }
}

#[async_trait]
impl CursorPort for MemoryCursor {
    async fn next_batch(&mut self, session: Option<&mut dyn SessionPort>) -> Result<Option<Batch>> {
        if self.documents.is_empty() {
            return Ok(None);
        }
        let backend = self.backend.clone();
        let session = backend.session(session)?;
        let size = self.batch_size;
        let documents = &mut self.documents;
        let command = Command::read("getMore", Some(&self.namespace), Retry::Never);
        let batch = backend.run(command, session, |_, _| Step::Done(Ok(batch(documents, size)))).await?;
        Ok(Some(Batch::new(batch)))
    }

    fn is_exhausted(&self) -> bool {
        self.documents.is_empty()
    }
}
