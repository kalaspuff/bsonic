//! GridFS: files stored in a bucket's two collections as MongoDB's drivers store them (the
//! drivers' GridFS specification), streamed through the [`Client`]'s own operations.
//!
//! A bucket `avatars` keeps a document per file in `avatars.files` (its id, `length`,
//! `chunkSize`, `uploadDate`, `filename` and `metadata`) and the file's bytes in `avatars.chunks`,
//! one document per chunk (`files_id`, `n` from 0, `data`), every chunk but the last
//! `chunkSize` bytes long. Files written here are read by every driver's GridFS, and the other
//! way round.
//!
//! * An [`Upload`] takes the file's bytes in pieces and writes whole chunks in batches of about
//!   [`BATCH_BYTES`] (`insert_many`), then the files document (`insert_one`): a file is visible
//!   only once every chunk was acknowledged. Its writes run in tasks of their own, so that a
//!   caller that stops waiting leaves it knowing what was stored, which [`Upload::abort`] deletes.
//! * A [`Download`] reads the chunks of a file, or of a range of its bytes, in batches of about
//!   [`BATCH_BYTES`] (`find`, then `getMore`), and checks each chunk against the files document:
//!   its number and its size.
//!
//! Neither holds more than about two batches of a file, whatever its size. Ids of files are
//! matched with `$eq`, so that an id is never read as an operator. Everything goes through the
//! [`Client`]'s operations, so the in-memory backend has GridFS too, and metrics, events and the
//! client's `timeout` apply to each command.

mod download;
mod upload;

use std::future::Future;
use std::sync::Arc;

use bson::raw::CStr;
use bson::{RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr, rawdoc};

use crate::backend::{FindRequest, IndexSpec, Namespace};
use crate::error::{Error, ErrorKind, Result};
use crate::metrics::{self, CallStats};
use crate::{Client, Session};

pub use download::{Download, DownloadError, Pieces};
pub use upload::{Stored, Upload};

/// The chunk size of a bucket's new files unless it sets another: 255 KiB, the drivers' default.
pub const DEFAULT_CHUNK_SIZE: u32 = 255 * 1024;

/// The largest chunk size: a chunk's document, with its id and the file's, must stay within the
/// 16 MiB a server stores.
pub const MAX_CHUNK_SIZE: u32 = 15 * 1024 * 1024;

/// About how many bytes of chunks an upload writes in one `insert_many`, and a download reads in
/// one batch (at least one chunk).
pub const BATCH_BYTES: usize = 8 * 1024 * 1024;

/// The name of the index of the files collection (`{"filename": 1, "uploadDate": 1}`).
pub const FILES_INDEX: &str = "filename_1_uploadDate_1";

/// The name of the unique index of the chunks collection (`{"files_id": 1, "n": 1}`).
pub const CHUNKS_INDEX: &str = "files_id_1_n_1";

/// A bucket: its files and chunks collections, on a client (whose read preference, read concern
/// and write concern the bucket's operations take).
#[derive(Clone, Debug)]
pub struct Bucket {
    client: Client,
    files: Namespace,
    chunks: Namespace,
}

impl Bucket {
    /// The bucket `name` (`"fs"` by default in the drivers) of `database`: collections
    /// `<name>.files` and `<name>.chunks`.
    pub fn new(client: Client, database: &str, name: &str) -> Self {
        Self {
            client,
            files: Namespace::new(database, format!("{name}.files")),
            chunks: Namespace::new(database, format!("{name}.chunks")),
        }
    }

    /// The client of the bucket's operations.
    pub fn client(&self) -> &Client {
        &self.client
    }

    /// The files collection.
    pub fn files(&self) -> &Namespace {
        &self.files
    }

    /// The chunks collection.
    pub fn chunks(&self) -> &Namespace {
        &self.chunks
    }

    /// The indexes GridFS needs: `{"filename": 1, "uploadDate": 1}` on the files collection, and
    /// the unique `{"files_id": 1, "n": 1}` on the chunks collection.
    pub fn indexes() -> (IndexSpec, IndexSpec) {
        let files = IndexSpec {
            keys: rawdoc! { "filename": 1, "uploadDate": 1 },
            name: Some(FILES_INDEX.to_owned()),
            ..IndexSpec::default()
        };
        let chunks = IndexSpec {
            keys: rawdoc! { "files_id": 1, "n": 1 },
            name: Some(CHUNKS_INDEX.to_owned()),
            unique: Some(true),
            ..IndexSpec::default()
        };
        (files, chunks)
    }

    /// Starts the upload of a file with the id `id` (no I/O): see [`Upload`]. Refuses a chunk size
    /// out of range (1 byte to [`MAX_CHUNK_SIZE`]).
    pub fn upload(
        &self,
        id: RawBson,
        filename: String,
        metadata: Option<RawDocumentBuf>,
        chunk_size: u32,
        session: Option<Session>,
    ) -> Result<Upload> {
        Upload::new(self, id, filename, metadata, chunk_size, session)
    }

    /// The files document of the file `id` (`find_one` with `_id` matched by `$eq`), or `None`.
    pub async fn find_file(&self, id: &RawBson, session: Option<&Session>) -> Result<Option<RawDocumentBuf>> {
        let request = FindRequest { filter: equal_to(cstr!("_id"), id), ..FindRequest::default() };
        self.client.find_one(&self.files, request, session).await
    }

    /// Opens the download of `file`, or of the bytes `start..end` of it: see [`Download`]. Sends a
    /// `find` unless there is nothing to read.
    pub async fn download(
        &self,
        file: &File,
        range: Option<(u64, u64)>,
        session: Option<Session>,
    ) -> std::result::Result<Download, DownloadError> {
        Download::open(self, file, range, session).await
    }
}

/// What a download needs to know of a stored file: its id, length and chunk size (the files
/// document's `_id`, `length` and `chunkSize`).
#[derive(Clone, Debug, PartialEq)]
pub struct File {
    /// The file's id.
    pub id: RawBson,
    /// Its length in bytes.
    pub length: u64,
    /// The size of its chunks (every one but the last).
    pub chunk_size: u32,
}

impl File {
    /// The file a files document describes. `length` and `chunkSize` may be stored as any number
    /// type (drivers store 64- and 32-bit integers; other tools doubles).
    pub fn from_document(document: &RawDocument) -> Result<Self> {
        let id: RawBson = document
            .get("_id")
            .ok()
            .flatten()
            .ok_or_else(|| corrupt_document("it has no _id"))?
            .into();
        let length = document.get("length").ok().flatten().and_then(whole_number);
        let chunk_size = document.get("chunkSize").ok().flatten().and_then(whole_number);
        let (Some(length), Some(chunk_size)) = (length, chunk_size) else {
            return Err(corrupt_document("its length or chunkSize is not a whole number"));
        };
        Self::new(id, length, chunk_size)
    }

    /// The file `id` of `length` bytes in chunks of `chunk_size` bytes. Refuses a negative length,
    /// and a chunk size out of range for a file that has chunks.
    pub fn new(id: RawBson, length: i64, chunk_size: i64) -> Result<Self> {
        let length = u64::try_from(length).map_err(|_| corrupt_document("its length is negative"))?;
        let chunk_size = match u32::try_from(chunk_size) {
            Ok(size) if size > 0 => size,
            // A file without data needs no chunk size.
            _ if length == 0 => DEFAULT_CHUNK_SIZE,
            _ => return Err(corrupt_document("its chunkSize is not a positive 32-bit integer")),
        };
        let file = Self { id, length, chunk_size };
        if file.chunk_count() > u64::from(i32::MAX as u32) + 1 {
            return Err(corrupt_document("it has more chunks than a 32-bit n can number"));
        }
        Ok(file)
    }

    /// How many chunks the file has.
    pub fn chunk_count(&self) -> u64 {
        self.length.div_ceil(u64::from(self.chunk_size))
    }

    /// The size of chunk `n` (0-based) of the file.
    pub fn chunk_length(&self, n: u64) -> u64 {
        let size = u64::from(self.chunk_size);
        size.min(self.length.saturating_sub(n * size))
    }
}

/// An integer, or a double without a fraction, as an `i64`.
fn whole_number(value: RawBsonRef<'_>) -> Option<i64> {
    match value {
        RawBsonRef::Int32(number) => Some(i64::from(number)),
        RawBsonRef::Int64(number) => Some(number),
        RawBsonRef::Double(number) if number.fract() == 0.0 && number.abs() < 9.0e15 => Some(number as i64),
        _ => None,
    }
}

fn corrupt_document(why: &str) -> Error {
    Error::new(ErrorKind::InvalidResponse, format!("the files document of the GridFS file cannot be read: {why}"))
}

/// A filter that matches `field` equal to `value`, with `$eq`, so that a value that is a document
/// is never read as operators (`{"files_id": {"$eq": id}}`), as the GridFS specification asks.
fn equal_to(field: &CStr, value: &RawBson) -> RawDocumentBuf {
    let mut condition = RawDocumentBuf::new();
    condition.append(cstr!("$eq"), value.clone());
    let mut filter = RawDocumentBuf::new();
    filter.append(field, condition);
    filter
}

/// Runs `future` (a write of an upload) in a task of its own, so that it runs to its
/// end when the caller stops waiting, and adds what it did to the caller's observed call.
///
/// The task's statistics are its own (task-locals do not cross into a spawned task): they are
/// added to the caller's once the task ends, if the caller is still waiting.
async fn in_task<T: Send + 'static>(future: impl Future<Output = Result<T>> + Send + 'static) -> Result<T> {
    let stats = metrics::observed().then(|| Arc::new(CallStats::default()));
    let task = match &stats {
        Some(stats) => tokio::spawn(Arc::clone(stats).observe(future)),
        None => tokio::spawn(future),
    };
    let result = match task.await {
        Ok(result) => result,
        Err(error) if error.is_cancelled() => Err(Error::shutdown()),
        Err(error) => Err(Error::new(ErrorKind::Other, format!("a GridFS write failed unexpectedly: {error}"))),
    };
    if let Some(stats) = stats {
        metrics::read(stats.documents_read(), usize::try_from(stats.bytes_read()).unwrap_or(usize::MAX));
        metrics::sent(usize::try_from(stats.bytes_written()).unwrap_or(usize::MAX));
        metrics::written(stats.documents_written());
        metrics::finished(stats.duration(), stats.attempts(), stats.retries());
    }
    result
}

#[cfg(test)]
mod tests;
