use std::sync::Arc;
use std::time::Duration;

use bson::{RawBson, RawBsonRef, RawDocumentBuf, rawdoc};

use super::upload::DELETE_BATCH_CHUNKS;
use super::*;
use crate::backend::memory::{Fault, MemoryOptions, MemoryStore};
use crate::backend::{DeleteRequest, FindRequest, Update, UpdateRequest};
use crate::config::ClientConfig;
use crate::events::EventBus;

fn store() -> MemoryStore {
    MemoryStore::new(MemoryOptions::default()).unwrap()
}

fn client_of(store: &MemoryStore) -> Client {
    let config = ClientConfig::default();
    Client::with_backend(&config, Arc::new(store.backend(&config)), Arc::new(EventBus::new(16)))
}

fn bucket(store: &MemoryStore) -> Bucket {
    Bucket::new(client_of(store), "media", "avatars")
}

fn id(n: i32) -> RawBson {
    RawBson::Int32(n)
}

/// `length` bytes that differ from chunk to chunk.
fn data(length: usize) -> Vec<u8> {
    (0..length).map(|position| (position % 251) as u8).collect()
}

async fn upload(bucket: &Bucket, file_id: RawBson, data: &[u8], chunk_size: u32) -> RawDocumentBuf {
    let upload = bucket.upload(file_id, "a.bin".to_owned(), None, chunk_size, None).unwrap();
    upload.write(data).await.unwrap();
    upload.close().await.unwrap()
}

async fn download(bucket: &Bucket, files_document: &RawDocumentBuf, range: Option<(u64, u64)>) -> Vec<u8> {
    let file = File::from_document(files_document).unwrap();
    bucket.download(&file, range, None).await.unwrap().read_to_end().await.unwrap()
}

async fn chunks_of(bucket: &Bucket, file_id: &RawBson) -> Vec<RawDocumentBuf> {
    let request = FindRequest {
        filter: equal_to(cstr!("files_id"), file_id),
        sort: Some(rawdoc! { "n": 1 }),
        batch_size: Some(100_000),
        ..FindRequest::default()
    };
    let page = bucket.client.find(&bucket.chunks, request, None).await.unwrap();
    assert!(page.cursor.is_none());
    page.batch
        .documents()
        .unwrap()
        .into_iter()
        .map(|document| document.unwrap().as_document().unwrap().to_owned())
        .collect()
}

#[tokio::test]
async fn files_of_every_size_go_up_and_come_back() {
    let store = store();
    let bucket = bucket(&store);
    for (number, length) in [0, 1, 6, 7, 8, 13, 14, 15, 1000].into_iter().enumerate() {
        let bytes = data(length);
        let document = upload(&bucket, id(number as i32), &bytes, 7).await;
        assert_eq!(download(&bucket, &document, None).await, bytes, "{length} bytes");
        assert_eq!(chunks_of(&bucket, &id(number as i32)).await.len(), length.div_ceil(7));
    }
}

#[tokio::test]
async fn documents_are_those_the_specification_describes() {
    let store = store();
    let bucket = bucket(&store);
    let metadata = rawdoc! { "owner": "ada", "tags": ["a", "b"] };
    let upload = bucket.upload(id(1), "notes.txt".to_owned(), Some(metadata.clone()), 4, None).unwrap();
    upload.write(b"0123456789").await.unwrap();
    let document = upload.close().await.unwrap();
    let keys: Vec<_> = document.iter().map(|element| element.unwrap().0.as_str().to_owned()).collect();
    assert_eq!(keys, ["_id", "length", "chunkSize", "uploadDate", "filename", "metadata"]);
    assert_eq!(document.get("length").unwrap(), Some(RawBsonRef::Int64(10)));
    assert_eq!(document.get("chunkSize").unwrap(), Some(RawBsonRef::Int32(4)));
    assert!(matches!(document.get("uploadDate").unwrap(), Some(RawBsonRef::DateTime(_))));
    assert_eq!(document.get_str("filename").unwrap(), "notes.txt");
    assert_eq!(document.get_document("metadata").unwrap(), &*metadata);
    assert_eq!(bucket.find_file(&id(1), None).await.unwrap().as_deref(), Some(&*document));

    let chunks = chunks_of(&bucket, &id(1)).await;
    assert_eq!(chunks.len(), 3);
    for (n, chunk) in chunks.iter().enumerate() {
        let keys: Vec<_> = chunk.iter().map(|element| element.unwrap().0.as_str().to_owned()).collect();
        assert_eq!(keys, ["_id", "files_id", "n", "data"]);
        assert!(matches!(chunk.get("_id").unwrap(), Some(RawBsonRef::ObjectId(_))));
        assert_eq!(chunk.get("files_id").unwrap(), Some(RawBsonRef::Int32(1)));
        assert_eq!(chunk.get("n").unwrap(), Some(RawBsonRef::Int32(n as i32)));
        let data = chunk.get_binary("data").unwrap();
        assert_eq!(data.subtype, bson::spec::BinarySubtype::Generic);
        assert_eq!(data.bytes, &b"0123456789"[n * 4..(n * 4 + 4).min(10)]);
    }
}

#[tokio::test]
async fn an_empty_file_has_a_files_document_and_no_chunks() {
    let store = store();
    let bucket = bucket(&store);
    let document = upload(&bucket, id(1), b"", DEFAULT_CHUNK_SIZE).await;
    assert_eq!(document.get("length").unwrap(), Some(RawBsonRef::Int64(0)));
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    let file = File::from_document(&document).unwrap();
    let mut download = bucket.download(&file, None, None).await.unwrap();
    assert!(download.is_exhausted());
    assert!(download.next().await.unwrap().is_none());
}

#[tokio::test]
async fn ranges_read_only_the_chunks_they_need() {
    let store = store();
    let bucket = bucket(&store);
    let bytes = data(100);
    let document = upload(&bucket, id(1), &bytes, 10).await;
    for (start, end) in
        [(0, 100), (0, 0), (100, 100), (5, 5), (0, 10), (10, 20), (3, 97), (95, 100), (99, 100), (9, 11)]
    {
        let read = download(&bucket, &document, Some((start, end))).await;
        assert_eq!(read, &bytes[start as usize..end as usize], "{start}..{end}");
    }
    let file = File::from_document(&document).unwrap();
    for (start, end) in [(5, 4), (0, 101), (101, 101)] {
        let error = bucket.download(&file, Some((start, end)), None).await.unwrap_err();
        let DownloadError::Failed(error) = error else { panic!("{error:?}") };
        assert_eq!(error.kind, ErrorKind::InvalidArgument);
    }
}

#[tokio::test]
async fn large_files_go_in_batches_of_a_bounded_size() {
    let store = store();
    let bucket = bucket(&store);
    let chunk_size = 255 * 1024;
    let upload = bucket.upload(id(1), "big".to_owned(), None, chunk_size, None).unwrap();
    // Each take of a piece says when a batch is ready: never much more than BATCH_BYTES waits.
    let piece = data(1024 * 1024);
    let mut flushes = 0;
    for _ in 0..30 {
        if upload.take(&piece).unwrap() {
            // A batch, and the piece that completed it (with the chunks' other fields).
            assert!(upload.ready_bytes() < BATCH_BYTES + piece.len() + 1024);
            upload.flush().await.unwrap();
            flushes += 1;
        }
    }
    // At 8, 16 and 24 MiB; close() writes the last 6 MiB.
    assert_eq!(flushes, 3);
    let document = upload.close().await.unwrap();
    assert_eq!(document.get("length").unwrap(), Some(RawBsonRef::Int64(30 * 1024 * 1024)));

    let file = File::from_document(&document).unwrap();
    let mut download = bucket.download(&file, None, None).await.unwrap();
    let mut batches = 0;
    let mut read = Vec::new();
    while let Some(pieces) = download.next().await.unwrap() {
        assert!(pieces.bytes() <= BATCH_BYTES);
        batches += 1;
        for piece in pieces.iter() {
            read.extend_from_slice(piece);
        }
    }
    assert_eq!(batches, (30 * 1024 * 1024usize).div_ceil(BATCH_BYTES / chunk_size as usize * chunk_size as usize));
    assert_eq!(read.len(), 30 * 1024 * 1024);
    assert!(read.chunks(piece.len()).all(|part| part == piece));
}

#[tokio::test]
async fn files_documents_of_other_tools_are_read() {
    let document = rawdoc! { "_id": "x", "length": 10.0, "chunkSize": 4_i64, "filename": "f" };
    let file = File::from_document(&document).unwrap();
    assert_eq!((file.length, file.chunk_size, file.chunk_count()), (10, 4, 3));
    assert_eq!(file.id, RawBson::String("x".into()));
    assert_eq!(file.chunk_length(2), 2);
    for document in [
        rawdoc! { "length": 1, "chunkSize": 4 },
        rawdoc! { "_id": 1, "length": -1, "chunkSize": 4 },
        rawdoc! { "_id": 1, "length": 1.5, "chunkSize": 4 },
        rawdoc! { "_id": 1, "length": 10, "chunkSize": 0 },
        rawdoc! { "_id": 1, "length": "10", "chunkSize": 4 },
    ] {
        let error = File::from_document(&document).unwrap_err();
        assert_eq!(error.kind, ErrorKind::InvalidResponse, "{document:?}");
    }
    // A file without data needs no chunk size.
    assert_eq!(File::from_document(&rawdoc! { "_id": 1, "length": 0, "chunkSize": 0 }).unwrap().length, 0);
}

async fn corrupt(change: impl AsyncFnOnce(&Bucket)) -> (u64, String) {
    let store = store();
    let bucket = bucket(&store);
    let document = upload(&bucket, id(1), &data(25), 10).await;
    change(&bucket).await;
    let file = File::from_document(&document).unwrap();
    let mut download = bucket.download(&file, None, None).await.unwrap();
    loop {
        match download.next().await {
            Ok(Some(_)) => {}
            Ok(None) => panic!("the corrupt file was read"),
            Err(DownloadError::Corrupt { n, message }) => return (n, message),
            Err(error) => panic!("{error:?}"),
        }
    }
}

fn chunk_filter(n: i32) -> RawDocumentBuf {
    rawdoc! { "files_id": 1, "n": n }
}

#[tokio::test]
async fn chunks_that_do_not_fit_the_files_document_fail_the_download() {
    let delete = |n: i32| {
        async move |bucket: &Bucket| {
            let request = DeleteRequest { filter: chunk_filter(n), many: false, options: Default::default() };
            bucket.client.delete(&bucket.chunks, request, None).await.unwrap();
        }
    };
    let set = |n: i32, update: RawDocumentBuf| {
        async move |bucket: &Bucket| {
            let request = UpdateRequest {
                filter: chunk_filter(n),
                update: Update::Document(update),
                many: false,
                upsert: false,
                array_filters: None,
                options: Default::default(),
            };
            assert_eq!(bucket.client.update(&bucket.chunks, request, None).await.unwrap().modified_count, 1);
        }
    };
    let message =
        |n: u64, problem: &str| format!("the GridFS file in media.avatars.chunks is corrupt: chunk {n} of 3 {problem}");

    assert_eq!(corrupt(delete(1)).await, (1, message(1, "is missing")));
    assert_eq!(corrupt(delete(2)).await, (2, message(2, "is missing")));
    assert_eq!(corrupt(delete(0)).await, (0, message(0, "is missing")));
    let short =
        rawdoc! { "$set": { "data": bson::Binary { subtype: bson::spec::BinarySubtype::Generic, bytes: vec![1, 2] } } };
    assert_eq!(
        corrupt(set(1, short)).await,
        (1, message(1, "is 2 bytes, and the file's length and chunk size make it 10 bytes"))
    );
    assert_eq!(corrupt(set(2, rawdoc! { "$set": { "data": "text" } })).await, (2, message(2, "has no binary data")));
    assert_eq!(corrupt(set(1, rawdoc! { "$unset": { "n": "" } })).await, (1, message(1, "is missing")));
    // Chunk 1 numbered 0: two chunks 0, and no 1.
    assert_eq!(
        corrupt(set(1, rawdoc! { "$set": { "n": 0 } })).await,
        (1, message(1, "comes after chunk 0, which is stored twice"))
    );
}

#[tokio::test]
async fn a_duplicated_last_chunk_fails_the_download() {
    // In a bucket without the unique index of the chunks, which other tools may leave out.
    let duplicate = |n: i32| {
        async move |bucket: &Bucket| {
            let extra = rawdoc! { "files_id": 1, "n": n, "data": bson::Binary { subtype: bson::spec::BinarySubtype::Generic, bytes: vec![0; 5] } };
            bucket.client.insert_one(&bucket.chunks, extra, None).await.unwrap();
        }
    };
    let message =
        |n: u64| format!("the GridFS file in media.avatars.chunks is corrupt: chunk {n} of 3 is stored twice");
    assert_eq!(corrupt(duplicate(2)).await, (2, message(2)));
}

#[tokio::test]
async fn extra_chunks_beyond_the_length_are_left_alone() {
    let store = store();
    let bucket = bucket(&store);
    let document = upload(&bucket, id(1), &data(25), 10).await;
    let extra = rawdoc! { "files_id": 1, "n": 3, "data": bson::Binary { subtype: bson::spec::BinarySubtype::Generic, bytes: vec![0; 10] } };
    bucket.client.insert_one(&bucket.chunks, extra, None).await.unwrap();
    assert_eq!(download(&bucket, &document, None).await, data(25));
}

#[tokio::test]
async fn an_aborted_upload_deletes_its_chunks_and_nothing_else() {
    let store = store();
    let bucket = bucket(&store);
    let other = upload(&bucket, id(2), &data(30), 10).await;
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.write(&data(35)).await.unwrap();
    assert!(upload.finish().unwrap());
    upload.flush().await.unwrap();
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 4);
    upload.abort().await.unwrap();
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    assert!(bucket.find_file(&id(1), None).await.unwrap().is_none());
    assert_eq!(download(&bucket, &other, None).await, data(30));
    // It takes and writes nothing more.
    assert_eq!(upload.take(b"x").unwrap_err().kind, ErrorKind::InvalidArgument);
    assert_eq!(upload.insert_file().await.unwrap_err().kind, ErrorKind::InvalidArgument);
}

#[tokio::test]
async fn an_upload_aborted_after_its_file_was_written_deletes_the_file() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.write(&data(15)).await.unwrap();
    upload.close().await.unwrap();
    assert_eq!(upload.settle().await, (Stored::Yes, Stored::Yes));
    upload.abort().await.unwrap();
    assert!(bucket.find_file(&id(1), None).await.unwrap().is_none());
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
}

#[tokio::test]
async fn an_id_taken_by_a_file_with_chunks_fails_at_the_first_chunk_and_deletes_nothing() {
    let store = store();
    let bucket = bucket(&store);
    let (files, chunks) = Bucket::indexes();
    bucket.client.create_indexes(&bucket.chunks, vec![chunks]).await.unwrap();
    bucket.client.create_indexes(&bucket.files, vec![files]).await.unwrap();
    let existing = upload(&bucket, id(1), &data(30), 10).await;
    let upload = bucket.upload(id(1), "again".to_owned(), None, 10, None).unwrap();
    upload.write(&data(20)).await.unwrap();
    let error = upload.close().await.unwrap_err();
    let ErrorKind::BulkWrite { write_errors, inserted, .. } = &error.kind else { panic!("{error:?}") };
    assert!(inserted.is_empty());
    assert!(
        matches!(&write_errors[0].kind, ErrorKind::DuplicateKey { index_name: Some(name), .. } if name == CHUNKS_INDEX)
    );
    assert_eq!(upload.settle().await, (Stored::No, Stored::No));
    // An abort after the failure deletes nothing of the other file.
    upload.abort().await.unwrap();
    assert_eq!(download(&bucket, &existing, None).await, data(30));
}

#[tokio::test]
async fn an_id_taken_by_an_empty_file_fails_at_the_files_document_whose_abort_spares_the_other() {
    let store = store();
    let bucket = bucket(&store);
    let existing = upload(&bucket, id(1), b"", 10).await;
    let upload = bucket.upload(id(1), "again".to_owned(), None, 10, None).unwrap();
    upload.write(&data(20)).await.unwrap();
    let error = upload.close().await.unwrap_err();
    assert!(matches!(error.kind, ErrorKind::DuplicateKey { .. }), "{error:?}");
    assert_eq!(upload.settle().await, (Stored::Yes, Stored::No));
    upload.abort().await.unwrap();
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    assert_eq!(bucket.find_file(&id(1), None).await.unwrap().as_deref(), Some(&*existing));
}

#[tokio::test]
async fn a_failed_write_ends_the_upload_and_leaves_its_chunks() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.write(&data(20)).await.unwrap();
    assert!(upload.finish().unwrap());
    upload.flush().await.unwrap();
    // Not a retryable error: the client does not send it again.
    store.inject_fault(Fault {
        commands: vec!["insert".into()],
        times: Some(1),
        error_code: Some(2),
        ..Fault::default()
    });
    let error = upload.insert_file().await.unwrap_err();
    assert_eq!(error.code, Some(2));
    let refused = upload.insert_file().await.unwrap_err();
    assert_eq!(refused.kind, ErrorKind::InvalidArgument);
    assert!(
        refused.message.contains("a write of this GridFS upload failed (insert_one: command)"),
        "{}",
        refused.message
    );
    // Its chunks stay, orphaned: nothing finds them without a files document.
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 2);
    assert!(bucket.find_file(&id(1), None).await.unwrap().is_none());
}

#[tokio::test]
async fn an_unknown_outcome_whose_chunks_were_stored_is_deleted_by_the_abort() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.take(&data(30)).unwrap();
    // Applied, and its answer lost (the retry too).
    store.inject_fault(Fault {
        commands: vec!["insert".into()],
        times: Some(2),
        lose_response: true,
        ..Fault::default()
    });
    let error = upload.flush().await.unwrap_err();
    assert!(matches!(error.kind, ErrorKind::OutcomeUnknown { .. }), "{error:?}");
    assert_eq!(upload.settle().await, (Stored::Maybe, Stored::No));
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 3);
    upload.abort().await.unwrap();
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
}

#[tokio::test]
async fn an_unknown_outcome_never_deletes_the_chunks_of_another_file_with_the_id() {
    let store = store();
    let bucket = bucket(&store);
    let existing = upload(&bucket, id(1), &data(30), 10).await;
    let upload = bucket.upload(id(1), "again".to_owned(), None, 10, None).unwrap();
    upload.take(&data(30)).unwrap();
    // Not applied (the connection closed before it ran), and nothing says so.
    store.inject_fault(Fault {
        commands: vec!["insert".into()],
        times: Some(2),
        close_connection: true,
        ..Fault::default()
    });
    let error = upload.flush().await.unwrap_err();
    assert!(matches!(error.kind, ErrorKind::OutcomeUnknown { .. }), "{error:?}");
    assert_eq!(upload.settle().await.0, Stored::Maybe);
    // The abort deletes the chunks the upload sent, by their _ids: none of them is stored.
    upload.abort().await.unwrap();
    assert_eq!(download(&bucket, &existing, None).await, data(30));
}

#[tokio::test]
async fn an_abort_in_a_bucket_without_the_unique_index_spares_another_file_with_the_id() {
    let store = store();
    let bucket = bucket(&store);
    let existing = upload(&bucket, id(1), &data(30), 10).await;
    let upload = bucket.upload(id(1), "again".to_owned(), None, 10, None).unwrap();
    // Without the unique index of the chunks, its chunks are stored beside the other file's.
    upload.write(&data(25)).await.unwrap();
    assert!(upload.finish().unwrap());
    upload.flush().await.unwrap();
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 6);
    assert_eq!(upload.settle().await, (Stored::Yes, Stored::No));
    upload.abort().await.unwrap();
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 3);
    assert_eq!(download(&bucket, &existing, None).await, data(30));
}

#[tokio::test]
async fn an_abort_deletes_many_chunks_in_batches() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    assert_eq!(DELETE_BATCH_CHUNKS, 100_000);
    upload.set_delete_batch(5);
    upload.write(&data(120)).await.unwrap();
    assert!(upload.finish().unwrap());
    upload.flush().await.unwrap();
    assert_eq!(upload.settle().await, (Stored::Yes, Stored::No));
    upload.discard();
    assert!(upload.delete_chunks().await.unwrap());
    assert!(upload.delete_chunks().await.unwrap());
    assert_eq!(chunks_of(&bucket, &id(1)).await.len(), 2);
    assert!(!upload.delete_chunks().await.unwrap());
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    assert_eq!(upload.settle().await, (Stored::No, Stored::No));
}

#[tokio::test]
async fn a_write_whose_task_ends_unexpectedly_leaves_an_unknown_outcome_and_wakes_the_waiters() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.take(&data(30)).unwrap();
    let error = upload.panicking_write().await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::Other);
    let settled = tokio::time::timeout(Duration::from_secs(5), upload.settle()).await;
    assert_eq!(settled.unwrap(), (Stored::Maybe, Stored::No));
    assert_eq!(upload.flush().await.unwrap_err().kind, ErrorKind::InvalidArgument);
    // The abort runs, and deletes the chunks the upload sent.
    tokio::time::timeout(Duration::from_secs(5), upload.abort()).await.unwrap().unwrap();
}

#[tokio::test(start_paused = true)]
async fn a_write_whose_caller_stopped_waiting_runs_to_its_end_and_abort_deletes_it() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.take(&data(95)).unwrap();
    store.inject_fault(Fault {
        commands: vec!["insert".into()],
        times: Some(1),
        latency: Some(Duration::from_secs(5)),
        ..Fault::default()
    });
    // The caller stops waiting while the insert waits.
    assert!(tokio::time::timeout(Duration::from_secs(1), upload.flush()).await.is_err());
    assert!(upload.writing());
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    let aborting = tokio::spawn({
        let upload = upload.clone();
        async move { upload.abort().await }
    });
    tokio::time::sleep(Duration::from_secs(10)).await;
    aborting.await.unwrap().unwrap();
    // The insert landed after the caller left, and the abort, which waited for it, deleted it.
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
    assert_eq!(upload.settle().await, (Stored::No, Stored::No));
}

#[tokio::test(start_paused = true)]
async fn a_files_document_whose_caller_stopped_waiting_is_deleted_by_the_abort() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.write(&data(15)).await.unwrap();
    assert!(upload.finish().unwrap());
    upload.flush().await.unwrap();
    store.inject_fault(Fault {
        commands: vec!["insert".into()],
        times: Some(1),
        latency: Some(Duration::from_secs(5)),
        ..Fault::default()
    });
    assert!(tokio::time::timeout(Duration::from_secs(1), upload.insert_file()).await.is_err());
    let aborting = tokio::spawn({
        let upload = upload.clone();
        async move { upload.abort().await }
    });
    tokio::time::sleep(Duration::from_secs(10)).await;
    aborting.await.unwrap().unwrap();
    assert!(bucket.find_file(&id(1), None).await.unwrap().is_none());
    assert!(chunks_of(&bucket, &id(1)).await.is_empty());
}

#[tokio::test]
async fn an_observed_call_counts_what_the_write_moved() {
    let store = store();
    let bucket = bucket(&store);
    let upload = bucket.upload(id(1), "a".to_owned(), None, 10, None).unwrap();
    upload.take(&data(30)).unwrap();
    let stats = Arc::new(CallStats::default());
    Arc::clone(&stats).observe(upload.flush()).await.unwrap();
    assert_eq!((stats.documents_written(), stats.attempts()), (3, 1));
    assert!(stats.bytes_written() > 30);

    let document = upload.close().await.unwrap();
    let file = File::from_document(&document).unwrap();
    let stats = Arc::new(CallStats::default());
    let mut download = Arc::clone(&stats).observe(bucket.download(&file, None, None)).await.unwrap();
    assert_eq!(stats.documents_read(), 3);
    assert!(download.next().await.unwrap().is_some());
}

#[tokio::test]
async fn chunk_sizes_out_of_range_are_refused() {
    let store = store();
    let bucket = bucket(&store);
    for size in [0, MAX_CHUNK_SIZE + 1] {
        let error = bucket.upload(id(1), "a".to_owned(), None, size, None).unwrap_err();
        assert_eq!(error.kind, ErrorKind::InvalidArgument);
    }
    assert!(bucket.upload(id(1), "a".to_owned(), None, MAX_CHUNK_SIZE, None).is_ok());
}

#[tokio::test]
async fn ids_are_matched_as_values_never_as_operators() {
    let store = store();
    let bucket = bucket(&store);
    upload(&bucket, id(7), &data(12), 5).await;
    let operator = RawBson::Document(rawdoc! { "$gt": 0 });
    let upload = bucket.upload(operator.clone(), "a".to_owned(), None, 5, None).unwrap();
    upload.write(&data(12)).await.unwrap();
    upload.finish().unwrap();
    upload.flush().await.unwrap();
    assert_eq!(chunks_of(&bucket, &operator).await.len(), 3);
    // Its abort deletes its own chunks, not those whose files_id is greater than 0.
    upload.abort().await.unwrap();
    assert!(chunks_of(&bucket, &operator).await.is_empty());
    assert_eq!(chunks_of(&bucket, &id(7)).await.len(), 3);

    // A file whose id is that document has no chunks: none of file 7's are read for it.
    assert!(bucket.find_file(&operator, None).await.unwrap().is_none());
    let file = File::new(operator, 12, 5).unwrap();
    let mut download = bucket.download(&file, None, None).await.unwrap();
    assert!(matches!(download.next().await, Err(DownloadError::Corrupt { n: 0, .. })));
}
