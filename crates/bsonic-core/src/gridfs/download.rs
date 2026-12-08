//! A download: the chunks of a file, or of a range of its bytes, read in batches and checked.

use std::fmt;
use std::ops::Range;

use bson::{RawBsonRef, cstr, rawdoc};

use super::{BATCH_BYTES, Bucket, File, equal_to, whole_number};
use crate::backend::{Batch, CursorPort, FindRequest, Namespace};
use crate::error::Error;
use crate::{Client, Session};

/// Why a download failed: its client's operation failed, or a chunk does not fit the files
/// document.
#[derive(Clone, Debug, PartialEq)]
pub enum DownloadError {
    /// A `find` or `getMore` failed (or the arguments were refused before it was sent).
    Failed(Error),
    /// The stored file is corrupt: chunk `n` is missing, out of order, or not the size the files
    /// document's `length` and `chunkSize` give it. The message says which, never what the chunk
    /// holds.
    Corrupt {
        /// The number of the chunk.
        n: u64,
        /// What is wrong with it.
        message: String,
    },
}

impl From<Error> for DownloadError {
    fn from(error: Error) -> Self {
        Self::Failed(error)
    }
}

impl fmt::Display for DownloadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Failed(error) => write!(f, "{}", error.message),
            Self::Corrupt { message, .. } => f.write_str(message),
        }
    }
}

/// The bytes of a batch of chunks: slices of the batch as the server sent it, checked and cut to
/// the range of the download.
pub struct Pieces {
    batch: Batch,
    ranges: Vec<Range<usize>>,
    bytes: usize,
}

impl Pieces {
    /// The number of chunks.
    pub fn len(&self) -> usize {
        self.ranges.len()
    }

    /// Whether there are none.
    pub fn is_empty(&self) -> bool {
        self.ranges.is_empty()
    }

    /// Their bytes, in all.
    pub fn bytes(&self) -> usize {
        self.bytes
    }

    /// The bytes of each chunk, in order.
    pub fn iter(&self) -> impl Iterator<Item = &[u8]> {
        // The batch's array was read when the pieces were made: it reads again.
        let array = self.batch.documents().map(|array| array.as_bytes()).unwrap_or_default();
        self.ranges.iter().map(move |range| &array[range.clone()])
    }
}

impl fmt::Debug for Pieces {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Pieces").field("chunks", &self.ranges.len()).field("bytes", &self.bytes).finish()
    }
}

/// The download of a stored file, or of the bytes `start..end` of it ([`Bucket::download`]).
///
/// Opening it sends a `find` of the chunks it needs (`files_id` with `$eq`, `n` in range, in the
/// order of `n`, one more than it needs, which only a chunk stored twice fills), in batches of
/// about [`BATCH_BYTES`]; [`Download::next`] hands out each batch's chunks (the first without
/// I/O, then a `getMore` each), checking that each is the next one and has the size the file's
/// `length` and `chunkSize` give it, and that no chunk of the range comes after the last one. A
/// file without data, or an empty range, sends nothing.
///
/// Dropping it, after a read that failed or was cancelled too, closes its cursor on the server.
pub struct Download {
    client: Client,
    chunks: Namespace,
    session: Option<Session>,
    file: File,
    /// The bytes of the file to hand out.
    start: u64,
    end: u64,
    /// The next chunk, and the chunk after the last one to read.
    next_n: u64,
    end_n: u64,
    first: Option<Batch>,
    cursor: Option<Box<dyn CursorPort>>,
}

impl fmt::Debug for Download {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Download")
            .field("chunks", &self.chunks)
            .field("file", &self.file)
            .field("next_n", &self.next_n)
            .field("end_n", &self.end_n)
            .finish_non_exhaustive()
    }
}

impl Download {
    pub(super) async fn open(
        bucket: &Bucket,
        file: &File,
        range: Option<(u64, u64)>,
        session: Option<Session>,
    ) -> std::result::Result<Self, DownloadError> {
        let (start, end) = range.unwrap_or((0, file.length));
        if start > end || end > file.length {
            return Err(Error::invalid_argument(format!(
                "a range of a GridFS file is within its length ({} bytes) and starts before it ends, got {start}..{end}",
                file.length
            ))
            .into());
        }
        let size = u64::from(file.chunk_size);
        let first_n = start / size;
        let end_n = if start == end { first_n } else { end.div_ceil(size) };
        let mut download = Self {
            client: bucket.client.clone(),
            chunks: bucket.chunks.clone(),
            session,
            file: file.clone(),
            start,
            end,
            next_n: first_n,
            end_n,
            first: None,
            cursor: None,
        };
        if first_n == end_n {
            return Ok(download);
        }
        let count = end_n - first_n;
        // One chunk more than it needs: in a bucket without the unique index of the chunks (other
        // tools may leave it out), the last chunk may be stored twice, which only a chunk after the
        // last one shows. The last batch has room for it (a chunk or two more per batch, where the
        // chunks would fill whole batches), so that the server closes the cursor with it rather
        // than leaving a getMore to tell that there is none: as many round trips as without it.
        let mut per_batch = (BATCH_BYTES as u64 / size).clamp(1, count + 1);
        while count.is_multiple_of(per_batch) {
            per_batch += 1; // ends by count + 1 at the latest
        }
        let mut filter = equal_to(cstr!("files_id"), &file.id);
        filter.append(cstr!("n"), rawdoc! { "$gte": first_n as i64, "$lt": end_n as i64 });
        let request = FindRequest {
            filter,
            sort: Some(rawdoc! { "n": 1 }),
            limit: Some(count as i64 + 1),
            batch_size: Some(per_batch as u32),
            ..FindRequest::default()
        };
        let page = download.client.find(&download.chunks, request, download.session.as_ref()).await?;
        download.first = Some(page.batch);
        download.cursor = page.cursor;
        Ok(download)
    }

    /// The file.
    pub fn file(&self) -> &File {
        &self.file
    }

    /// Whether every chunk was handed out ([`Download::next`] returns `None`).
    pub fn is_exhausted(&self) -> bool {
        self.next_n >= self.end_n
    }

    /// The chunks of the next batch, or `None` once every chunk was handed out (which closes the
    /// cursor). A chunk that is missing, out of order or of the wrong size fails it with
    /// [`DownloadError::Corrupt`].
    pub async fn next(&mut self) -> std::result::Result<Option<Pieces>, DownloadError> {
        loop {
            if self.is_exhausted() {
                self.first = None;
                self.cursor = None;
                return Ok(None);
            }
            let batch = match self.first.take() {
                Some(batch) => batch,
                None => {
                    let Some(cursor) = self.cursor.as_mut() else { return Err(self.missing()) };
                    match self.client.get_more(cursor.as_mut(), self.session.as_ref()).await? {
                        Some(batch) => batch,
                        None => {
                            self.cursor = None;
                            return Err(self.missing());
                        }
                    }
                }
            };
            let pieces = self.check(batch)?;
            if self.is_exhausted() {
                // The chunk after the last one, if the cursor still has one: a duplicate of the last.
                self.first = None;
                if let Some(mut cursor) = self.cursor.take()
                    && !cursor.is_exhausted()
                    && let Some(batch) = self.client.get_more(cursor.as_mut(), self.session.as_ref()).await?
                {
                    self.check_after_last(&batch)?;
                }
            }
            if !pieces.is_empty() {
                return Ok(Some(pieces));
            }
            if self.cursor.as_ref().is_none_or(|cursor| cursor.is_exhausted()) {
                self.cursor = None;
                return Err(self.missing());
            }
        }
    }

    /// The chunks of `batch`, checked: each is the next one, with the size the file gives it.
    fn check(&mut self, batch: Batch) -> std::result::Result<Pieces, DownloadError> {
        let size = u64::from(self.file.chunk_size);
        let mut ranges = Vec::new();
        let mut bytes = 0;
        {
            let array = batch.documents()?;
            let base = array.as_bytes().as_ptr() as usize;
            for element in array {
                if self.is_exhausted() {
                    self.after_last(element.ok())?;
                    continue;
                }
                let n = self.next_n;
                let document = element
                    .ok()
                    .and_then(|element| element.as_document())
                    .ok_or_else(|| self.corrupt(n, "is not a document"))?;
                let stored_n = document
                    .get("n")
                    .ok()
                    .flatten()
                    .and_then(whole_number)
                    .ok_or_else(|| self.corrupt(n, "has no number (n)"))?;
                if stored_n != n as i64 {
                    // In the order of n: a larger one means that this one is missing.
                    return Err(if stored_n > n as i64 {
                        self.missing()
                    } else {
                        self.corrupt(n, &format!("comes after chunk {stored_n}, which is stored twice"))
                    });
                }
                let data = match document.get("data") {
                    Ok(Some(RawBsonRef::Binary(binary))) => binary.bytes,
                    _ => return Err(self.corrupt(n, "has no binary data")),
                };
                let expected = self.file.chunk_length(n);
                if data.len() as u64 != expected {
                    return Err(self.corrupt(
                        n,
                        &format!(
                            "is {} bytes, and the file's length and chunk size make it {expected} bytes",
                            data.len()
                        ),
                    ));
                }
                // Cut to the range: the first chunk may start later, the last end sooner.
                let chunk_start = n * size;
                let from = self.start.saturating_sub(chunk_start) as usize;
                let to = (self.end - chunk_start).min(expected) as usize;
                let offset = data.as_ptr() as usize - base;
                ranges.push(offset + from..offset + to);
                bytes += to - from;
                self.next_n += 1;
            }
        }
        Ok(Pieces { batch, ranges, bytes })
    }

    /// Checks the chunks of `batch` after the last one the download needs: one of them is a chunk
    /// of the range stored twice (the find reads no chunk past it), unless its number is not a
    /// whole number in the range (chunks beyond the file's length: the specification lets them be).
    fn check_after_last(&self, batch: &Batch) -> std::result::Result<(), DownloadError> {
        for element in batch.documents()? {
            self.after_last(element.ok())?;
        }
        Ok(())
    }

    /// Checks a chunk after the last one the download needs (see [`Download::check_after_last`]).
    fn after_last(&self, element: Option<RawBsonRef<'_>>) -> std::result::Result<(), DownloadError> {
        let first_n = self.start / u64::from(self.file.chunk_size);
        let stored_n = element
            .and_then(|element| element.as_document())
            .and_then(|document| document.get("n").ok().flatten())
            .and_then(whole_number)
            .and_then(|n| u64::try_from(n).ok());
        match stored_n {
            Some(n) if (first_n..self.end_n).contains(&n) => Err(self.corrupt(n, "is stored twice")),
            _ => Ok(()),
        }
    }

    fn missing(&self) -> DownloadError {
        self.corrupt(self.next_n, "is missing")
    }

    fn corrupt(&self, n: u64, problem: &str) -> DownloadError {
        DownloadError::Corrupt {
            n,
            message: format!(
                "the GridFS file in {} is corrupt: chunk {n} of {} {problem}",
                self.chunks,
                self.file.chunk_count()
            ),
        }
    }

    /// Reads every remaining chunk into one buffer (for small files: it holds them all).
    pub async fn read_to_end(&mut self) -> std::result::Result<Vec<u8>, DownloadError> {
        let mut data = Vec::with_capacity(usize::try_from(self.end - self.start).unwrap_or(0).min(BATCH_BYTES * 4));
        while let Some(pieces) = self.next().await? {
            for piece in pieces.iter() {
                data.extend_from_slice(piece);
            }
        }
        Ok(data)
    }
}
