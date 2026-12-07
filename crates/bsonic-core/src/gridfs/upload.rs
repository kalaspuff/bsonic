//! An upload: a file's bytes taken in pieces, written as chunks, then its files document.

use std::sync::Arc;

use bson::{RawArrayBuf, RawBson, RawDocumentBuf, cstr, rawdoc};
use parking_lot::Mutex;
use tokio::sync::Notify;

use super::{BATCH_BYTES, Bucket, MAX_CHUNK_SIZE, equal_to, in_task};
use crate::backend::{DeleteRequest, Namespace};
use crate::error::{Error, ErrorKind, Result};
use crate::{Client, Session, oid};

/// The most chunks an upload writes in one `insert_many` (with very small chunks, the batch's
/// bytes are mostly the chunks' other fields).
const MAX_BATCH_CHUNKS: usize = 100_000;

/// The largest `n` a chunk can have (an `Int32`, as the specification stores it).
const MAX_N: u64 = i32::MAX as u64;

/// The most chunks an abort deletes in one `delete` (their `_id`s in an `$in`: about 1.9 MB).
pub const DELETE_BATCH_CHUNKS: usize = 100_000;

/// Whether an upload's chunks, or its files document, are stored.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub enum Stored {
    /// Nothing was written, or every write that was sent was refused.
    #[default]
    No,
    /// A write was sent and got no answer that says what it did: it may have been applied.
    Maybe,
    /// A write was applied.
    Yes,
}

impl Stored {
    /// What a failed write stored: a write concern error comes after the write was applied, an
    /// unknown outcome may have been applied, and an `insert_many` refused partway stored the
    /// chunks before the refused one; any other error stopped it before anything was applied.
    fn by_failed(error: &Error) -> Self {
        match &error.kind {
            ErrorKind::OutcomeUnknown { .. } => Self::Maybe,
            ErrorKind::WriteConcern => Self::Yes,
            ErrorKind::BulkWrite { inserted, write_concern_error, .. }
                if !inserted.is_empty() || write_concern_error.is_some() =>
            {
                Self::Yes
            }
            _ => Self::No,
        }
    }
}

/// Where an upload is.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    /// It takes bytes.
    Open,
    /// It has all its bytes ([`Upload::finish`]): its chunks are written, then its files document.
    Finished,
    /// Its files document is stored: the file is complete.
    Written,
    /// It was discarded ([`Upload::discard`]): it takes and writes nothing more.
    Aborted,
}

#[derive(Debug)]
struct State {
    phase: Phase,
    /// The bytes of the chunk being filled (fewer than a chunk).
    pending: Vec<u8>,
    /// Chunks built and not written yet.
    ready: Vec<RawDocumentBuf>,
    /// Their size, as BSON.
    ready_bytes: usize,
    /// The `n` of the next chunk.
    next_n: u64,
    /// The bytes taken so far.
    length: u64,
    /// A write (of chunks, or of the files document) is running.
    writing: bool,
    /// The write that failed: the upload writes nothing more.
    failure: Option<Error>,
    chunks: Stored,
    file: Stored,
    /// The `_id`s of the chunks handed to a write, in order: what an abort deletes.
    sent: Vec<[u8; 12]>,
    /// How many of them an abort deleted.
    deleted: usize,
    /// The most chunks a delete takes ([`DELETE_BATCH_CHUNKS`]; fewer in tests).
    delete_batch: usize,
    /// The `uploadDate` of the files document, once it is built.
    upload_date: Option<bson::DateTime>,
}

#[derive(Debug)]
struct Inner {
    client: Client,
    files: Namespace,
    chunks: Namespace,
    session: Option<Session>,
    id: RawBson,
    /// The `files_id` element of every chunk, as BSON (its type, key and value).
    files_id: Vec<u8>,
    filename: String,
    metadata: Option<RawDocumentBuf>,
    chunk_size: usize,
    state: Mutex<State>,
    /// Woken when a write ends.
    settled: Notify,
}

/// The upload of one file to a bucket ([`Bucket::upload`]): cheap to clone (clones are the same
/// upload).
///
/// [`Upload::take`] cuts the bytes it is given into chunks; once about [`BATCH_BYTES`] of them
/// are ready it says so, and [`Upload::flush`] writes them (`insert_many`, ordered). With every
/// byte taken, [`Upload::finish`] makes the last, shorter chunk, a last [`Upload::flush`] writes
/// what is left, and [`Upload::insert_file`] writes the files document, which makes the file
/// visible. [`Upload::write`] and [`Upload::close`] do those steps in order.
///
/// Each write runs in a task of its own ([`in_task`]): when its caller stops waiting, it runs to
/// its end (within the client's `timeout`), and the upload records what it stored, which
/// [`Upload::settle`] waits for. A write that fails ends the upload: what it stored stays, as the
/// GridFS specification has it (orphaned chunks, which no download finds). [`Upload::abort`]
/// deletes what the upload stored: the chunks it sent (by their `_id`s, so that the chunks of
/// another file with that id are never deleted, even in a bucket without the unique index of the
/// chunks), and its files document when one may have been written (by its id and its
/// `uploadDate`, for the same reason).
#[derive(Clone, Debug)]
pub struct Upload {
    inner: Arc<Inner>,
}

impl Upload {
    pub(super) fn new(
        bucket: &Bucket,
        id: RawBson,
        filename: String,
        metadata: Option<RawDocumentBuf>,
        chunk_size: u32,
        session: Option<Session>,
    ) -> Result<Self> {
        if chunk_size == 0 || chunk_size > MAX_CHUNK_SIZE {
            return Err(Error::invalid_argument(format!(
                "a GridFS chunk size is from 1 byte to {MAX_CHUNK_SIZE} bytes (15 MiB), got {chunk_size}"
            )));
        }
        let element = rawdoc! { "files_id": id.clone() };
        let bytes = element.as_bytes();
        // Without the document's length (4 bytes) and its terminating NUL.
        let files_id = bytes[4..bytes.len() - 1].to_vec();
        let state = State {
            phase: Phase::Open,
            pending: Vec::new(),
            ready: Vec::new(),
            ready_bytes: 0,
            next_n: 0,
            length: 0,
            writing: false,
            failure: None,
            chunks: Stored::No,
            file: Stored::No,
            sent: Vec::new(),
            deleted: 0,
            delete_batch: DELETE_BATCH_CHUNKS,
            upload_date: None,
        };
        Ok(Self {
            inner: Arc::new(Inner {
                client: bucket.client.clone(),
                files: bucket.files.clone(),
                chunks: bucket.chunks.clone(),
                session,
                id,
                files_id,
                filename,
                metadata,
                chunk_size: chunk_size as usize,
                state: Mutex::new(state),
                settled: Notify::new(),
            }),
        })
    }

    /// The file's id.
    pub fn id(&self) -> &RawBson {
        &self.inner.id
    }

    /// The file's name.
    pub fn filename(&self) -> &str {
        &self.inner.filename
    }

    /// The size of its chunks.
    pub fn chunk_size(&self) -> u32 {
        self.inner.chunk_size as u32
    }

    /// The bytes taken so far.
    pub fn length(&self) -> u64 {
        self.inner.state.lock().length
    }

    /// Takes the next bytes of the file (no I/O): every whole chunk becomes a document to write.
    /// Returns whether a batch of them is ready, which [`Upload::flush`] writes before more bytes
    /// are taken (the upload holds about one batch).
    ///
    /// Refused once the upload has all its bytes, was aborted, or a write of it failed.
    pub fn take(&self, data: &[u8]) -> Result<bool> {
        let inner = &self.inner;
        let mut state = inner.state.lock();
        state.check_open()?;
        let size = inner.chunk_size;
        // Refused before anything changes: n is an Int32.
        let chunks = (state.pending.len() as u64 + data.len() as u64) / size as u64;
        if state.next_n + chunks > MAX_N + 1 {
            return Err(Error::invalid_argument(format!(
                "a GridFS file has at most 2^31 chunks: with chunks of {size} bytes, this file is too large for one \
                 (upload it with a larger chunk_size)"
            )));
        }
        state.length += data.len() as u64;
        let mut data = data;
        if !state.pending.is_empty() {
            let wanted = (size - state.pending.len()).min(data.len());
            state.pending.extend_from_slice(&data[..wanted]);
            data = &data[wanted..];
            if state.pending.len() == size {
                let chunk = std::mem::take(&mut state.pending);
                inner.add_chunk(&mut state, &chunk)?;
                state.pending = chunk;
                state.pending.clear();
            }
        }
        while data.len() >= size {
            inner.add_chunk(&mut state, &data[..size])?;
            data = &data[size..];
        }
        if !data.is_empty() {
            if state.pending.capacity() == 0 {
                state.pending.reserve_exact(size);
            }
            state.pending.extend_from_slice(data);
        }
        Ok(state.batch_ready())
    }

    /// Ends the bytes of the file (no I/O): what is left becomes the last, shorter chunk. Returns
    /// whether chunks are ready, which [`Upload::flush`] writes before [`Upload::insert_file`].
    /// Finishing again does nothing.
    pub fn finish(&self) -> Result<bool> {
        let inner = &self.inner;
        let mut state = inner.state.lock();
        if state.phase == Phase::Open {
            state.check_open()?;
            let rest = std::mem::take(&mut state.pending);
            if !rest.is_empty() {
                inner.add_chunk(&mut state, &rest)?;
            }
            state.phase = Phase::Finished;
        }
        state.check_writable()?;
        Ok(!state.ready.is_empty())
    }

    /// Writes the chunks that are ready (`insert_many`, ordered), after any write still running.
    /// Does nothing when none are ready.
    pub async fn flush(&self) -> Result<()> {
        self.settle().await;
        let documents = {
            let mut state = self.inner.state.lock();
            state.check_writable()?;
            if state.ready.is_empty() {
                return Ok(());
            }
            state.writing = true;
            state.ready_bytes = 0;
            let documents = std::mem::take(&mut state.ready);
            state.sent.extend(documents.iter().map(chunk_id));
            documents
        };
        let inner = Arc::clone(&self.inner);
        in_task(async move {
            let writing = Writing::new(&inner, false);
            let result = inner.client.insert_many(&inner.chunks, documents, true, inner.session.as_ref()).await;
            writing.ended(|state| match &result {
                Ok(_) => state.chunks = Stored::Yes,
                Err(error) => {
                    state.chunks = state.chunks.max(Stored::by_failed(error));
                    state.failure = Some(error.clone());
                }
            });
            result.map(drop)
        })
        .await
    }

    /// Writes the files document (`insert_one`), which makes the file visible, and returns it.
    /// Refused before [`Upload::finish`], and while chunks are ready ([`Upload::flush`] them
    /// first). Its `uploadDate` is now: when the upload completes.
    pub async fn insert_file(&self) -> Result<RawDocumentBuf> {
        self.settle().await;
        let document = {
            let mut state = self.inner.state.lock();
            state.check_writable()?;
            match state.phase {
                Phase::Finished if state.ready.is_empty() => {}
                Phase::Finished => {
                    return Err(Error::invalid_argument("write the upload's last chunks (flush) before its file"));
                }
                Phase::Open => return Err(Error::invalid_argument("finish the upload before writing its file")),
                Phase::Written => return Err(Error::invalid_argument("the upload's file is written already")),
                Phase::Aborted => return Err(aborted()),
            }
            let date = bson::DateTime::now();
            state.upload_date = Some(date);
            state.writing = true;
            self.inner.files_document(state.length, date)
        };
        let inner = Arc::clone(&self.inner);
        let written = document.clone();
        in_task(async move {
            let writing = Writing::new(&inner, true);
            let result = inner.client.insert_one(&inner.files, written, inner.session.as_ref()).await;
            writing.ended(|state| match &result {
                Ok(_) => {
                    state.file = Stored::Yes;
                    state.phase = Phase::Written;
                }
                Err(error) => {
                    state.file = state.file.max(Stored::by_failed(error));
                    state.failure = Some(error.clone());
                }
            });
            result.map(drop)
        })
        .await?;
        Ok(document)
    }

    /// Ends the upload where it is (no I/O): it takes and writes nothing more, and frees what it
    /// holds. A write still running runs to its end; [`Upload::settle`] waits for it.
    pub fn discard(&self) {
        let mut state = self.inner.state.lock();
        state.phase = Phase::Aborted;
        state.pending = Vec::new();
        state.ready = Vec::new();
        state.ready_bytes = 0;
    }

    /// Waits for a write still running (one whose caller stopped waiting) and returns what the
    /// upload stored: its chunks, and its files document.
    pub async fn settle(&self) -> (Stored, Stored) {
        loop {
            let notified = self.inner.settled.notified();
            let mut notified = std::pin::pin!(notified);
            // Registered before the check: a write that ends between the two still wakes it.
            notified.as_mut().enable();
            {
                let state = self.inner.state.lock();
                if !state.writing {
                    return (state.chunks, state.file);
                }
            }
            notified.await;
        }
    }

    /// Deletes the upload's files document, if it wrote one (`delete_one` by its id and its
    /// `uploadDate`: never the document of another file with the same id). Call it once the
    /// upload is settled.
    pub async fn delete_file(&self) -> Result<()> {
        let Some(date) = self.inner.state.lock().upload_date else { return Ok(()) };
        let mut filter = equal_to(cstr!("_id"), &self.inner.id);
        let mut date_equal = RawDocumentBuf::new();
        date_equal.append(cstr!("$eq"), date);
        filter.append(cstr!("uploadDate"), date_equal);
        let request = DeleteRequest { filter, many: false, options: Default::default() };
        self.inner.client.delete(&self.inner.files, request, self.inner.session.as_ref()).await?;
        self.inner.state.lock().file = Stored::No;
        Ok(())
    }

    /// Deletes the chunks the upload sent (`delete` of their `_id`s and `files_id`), at most
    /// [`DELETE_BATCH_CHUNKS`] of them, and returns whether some are left for the next call. Call
    /// it once the upload is settled, when its chunks may be stored ([`Stored::Maybe`] or
    /// [`Stored::Yes`]). It never deletes the chunks of another file with the same id: a write
    /// refused because the id is taken, or chunks written beside another file's in a bucket
    /// without the unique index of the chunks, leave that file's chunks as they are.
    pub async fn delete_chunks(&self) -> Result<bool> {
        let (ids, end) = {
            let state = self.inner.state.lock();
            let end = state.sent.len().min(state.deleted + state.delete_batch);
            let mut ids = RawArrayBuf::new();
            for id in &state.sent[state.deleted..end] {
                ids.push(bson::oid::ObjectId::from_bytes(*id));
            }
            (ids, end)
        };
        if !ids.is_empty() {
            let mut filter = equal_to(cstr!("files_id"), &self.inner.id);
            filter.append(cstr!("_id"), rawdoc! { "$in": ids });
            let request = DeleteRequest { filter, many: true, options: Default::default() };
            self.inner.client.delete(&self.inner.chunks, request, self.inner.session.as_ref()).await?;
        }
        let mut state = self.inner.state.lock();
        state.deleted = state.deleted.max(end);
        let left = state.deleted < state.sent.len();
        if !left {
            state.chunks = Stored::No;
        }
        Ok(left)
    }

    /// Takes `data` and writes the chunks it completes, a batch at a time.
    pub async fn write(&self, data: &[u8]) -> Result<()> {
        for piece in data.chunks(BATCH_BYTES) {
            if self.take(piece)? {
                self.flush().await?;
            }
        }
        Ok(())
    }

    /// Writes the last chunks and the files document, and returns the document.
    pub async fn close(&self) -> Result<RawDocumentBuf> {
        if self.finish()? {
            self.flush().await?;
        }
        self.insert_file().await
    }

    /// Discards the upload and deletes what it stored ([`Upload::delete_file`],
    /// [`Upload::delete_chunks`]) once its write still running, if any, has ended.
    pub async fn abort(&self) -> Result<()> {
        self.discard();
        let (chunks, file) = self.settle().await;
        if file != Stored::No {
            self.delete_file().await?;
        }
        if chunks != Stored::No {
            while self.delete_chunks().await? {}
        }
        Ok(())
    }
}

#[cfg(test)]
impl Upload {
    pub(super) fn ready_bytes(&self) -> usize {
        self.inner.state.lock().ready_bytes
    }

    pub(super) fn writing(&self) -> bool {
        self.inner.state.lock().writing
    }

    pub(super) fn set_delete_batch(&self, chunks: usize) {
        self.inner.state.lock().delete_batch = chunks;
    }

    /// A write of the chunks that are ready whose task panics before it ends.
    pub(super) async fn panicking_write(&self) -> Result<()> {
        {
            let mut state = self.inner.state.lock();
            state.writing = true;
            let ready = std::mem::take(&mut state.ready);
            state.sent.extend(ready.iter().map(chunk_id));
        }
        let inner = Arc::clone(&self.inner);
        in_task(async move {
            let _writing = Writing::new(&inner, false);
            std::hint::black_box(None::<()>).expect("a GridFS write task that panics, as a test asks");
            Ok(())
        })
        .await
    }
}

impl Inner {
    /// Builds the document of chunk `state.next_n` of `data` (its `_id`, `files_id`, `n` and
    /// `data`, as the drivers write them) straight into its bytes.
    fn add_chunk(&self, state: &mut State, data: &[u8]) -> Result<()> {
        if state.next_n > MAX_N {
            return Err(Error::invalid_argument(
                "a GridFS file has at most 2^31 chunks: upload this file with a larger chunk_size",
            ));
        }
        let size = 4 + (1 + 4 + 12) + self.files_id.len() + (1 + 2 + 4) + (1 + 5 + 4 + 1 + data.len()) + 1;
        let mut bytes = Vec::with_capacity(size);
        bytes.extend_from_slice(&(size as i32).to_le_bytes());
        let id = oid::generate();
        bytes.push(0x07);
        bytes.extend_from_slice(b"_id\0");
        bytes.extend_from_slice(&id);
        bytes.extend_from_slice(&self.files_id);
        bytes.push(0x10);
        bytes.extend_from_slice(b"n\0");
        bytes.extend_from_slice(&(state.next_n as i32).to_le_bytes());
        bytes.push(0x05);
        bytes.extend_from_slice(b"data\0");
        bytes.extend_from_slice(&(data.len() as i32).to_le_bytes());
        bytes.push(0x00); // the generic binary subtype
        bytes.extend_from_slice(data);
        bytes.push(0x00);
        let document = RawDocumentBuf::from_bytes(bytes)
            .map_err(|error| Error::new(ErrorKind::Other, format!("a GridFS chunk could not be built: {error}")))?;
        state.ready_bytes += size;
        state.ready.push(document);
        state.next_n += 1;
        Ok(())
    }

    /// The files document of the file: `_id`, `length` (`Int64`), `chunkSize` (`Int32`),
    /// `uploadDate`, `filename` and `metadata` (when there is some), as the specification lists
    /// them.
    fn files_document(&self, length: u64, date: bson::DateTime) -> RawDocumentBuf {
        let mut document = RawDocumentBuf::new();
        document.append(cstr!("_id"), self.id.clone());
        document.append(cstr!("length"), length as i64);
        document.append(cstr!("chunkSize"), self.chunk_size as i32);
        document.append(cstr!("uploadDate"), date);
        document.append(cstr!("filename"), self.filename.as_str());
        if let Some(metadata) = &self.metadata {
            document.append(cstr!("metadata"), metadata);
        }
        document
    }

    /// Records the end of a write in the state, and wakes those waiting for it.
    fn ended(&self, record: impl FnOnce(&mut State)) {
        {
            let mut state = self.state.lock();
            state.writing = false;
            record(&mut state);
        }
        self.settled.notify_waiters();
    }
}

/// A write of an upload that is running: it records how the write ended, or, if the write's task
/// is dropped before it ends (it panicked, or the runtime shut down), that its outcome is unknown,
/// so that [`Upload::settle`] and those waiting for it never wait for good.
struct Writing {
    /// `None` once the write ended.
    inner: Option<Arc<Inner>>,
    /// A write of the files document, not of chunks.
    of_file: bool,
}

impl Writing {
    fn new(inner: &Arc<Inner>, of_file: bool) -> Self {
        Self { inner: Some(Arc::clone(inner)), of_file }
    }

    fn ended(mut self, record: impl FnOnce(&mut State)) {
        if let Some(inner) = self.inner.take() {
            inner.ended(record);
        }
    }
}

impl Drop for Writing {
    fn drop(&mut self) {
        let Some(inner) = self.inner.take() else { return };
        let of_file = self.of_file;
        inner.ended(|state| {
            if of_file {
                state.file = state.file.max(Stored::Maybe);
            } else {
                state.chunks = state.chunks.max(Stored::Maybe);
            }
            if state.failure.is_none() {
                state.failure = Some(Error::new(ErrorKind::Other, "a write of the GridFS upload ended unexpectedly"));
            }
        });
    }
}

/// The `_id` of a chunk's document, which [`Inner::add_chunk`] writes first (after the length,
/// the type and the key: bytes 9 to 21).
fn chunk_id(document: &RawDocumentBuf) -> [u8; 12] {
    let mut id = [0; 12];
    id.copy_from_slice(&document.as_bytes()[9..21]);
    id
}

impl State {
    fn batch_ready(&self) -> bool {
        self.ready_bytes >= BATCH_BYTES || self.ready.len() >= MAX_BATCH_CHUNKS
    }

    /// Refuses unless the upload takes bytes.
    fn check_open(&self) -> Result<()> {
        self.check_writable()?;
        match self.phase {
            Phase::Open => Ok(()),
            Phase::Aborted => Err(aborted()),
            Phase::Finished | Phase::Written => {
                Err(Error::invalid_argument("the upload has all its bytes (it was finished or closed)"))
            }
        }
    }

    /// Refuses once a write failed, or the upload was aborted.
    fn check_writable(&self) -> Result<()> {
        if let Some(error) = &self.failure {
            let operation = error.operation.unwrap_or("a write");
            return Err(Error::invalid_argument(format!(
                "a write of this GridFS upload failed ({operation}: {}); it writes nothing more: upload the file again",
                error.kind.name()
            )));
        }
        if self.phase == Phase::Aborted {
            return Err(aborted());
        }
        Ok(())
    }
}

fn aborted() -> Error {
    Error::invalid_argument("the GridFS upload was aborted; it takes and writes nothing more")
}
