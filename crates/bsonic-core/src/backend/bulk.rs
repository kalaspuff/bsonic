//! Bulk writes without MongoDB 8.0's `bulkWrite` command: the inserts into each collection as one
//! `insert_many`, and every other write as a request of its own.
//!
//! Before 8.0, the `update` and `delete` commands report totals for all their statements, which
//! cannot say which write matched nothing; a request per write gives each its own answer, and
//! keeps it a retryable write. Unordered writes outside a session are sent concurrently, up to
//! [`CONCURRENT_REQUESTS`] at a time; ordered ones, and those of a session (which runs one
//! operation at a time), one after another, consecutive inserts into one collection together.

use std::collections::HashMap;

use futures_util::StreamExt;
use futures_util::stream;

use super::{Backend, BulkWriteOutput, Namespace, SessionPort, Write, WriteModel, WriteOutcome};
use crate::error::{Error, ErrorInfo, ErrorKind, Result};

/// The requests of an unordered bulk write in flight at once: enough to hide round trips,
/// few enough to leave connections of the pool to other operations.
pub const CONCURRENT_REQUESTS: usize = 16;

/// What one request carries: inserts into one collection, or one other write.
enum Request {
    Inserts { namespace: Namespace, positions: Vec<usize>, documents: Vec<bson::RawDocumentBuf> },
    One { position: usize, write: Write },
}

impl Request {
    fn positions(&self) -> Vec<usize> {
        match self {
            Self::Inserts { positions, .. } => positions.clone(),
            Self::One { position, .. } => vec![*position],
        }
    }
}

/// Whether a request that failed with `error` was never sent, so that its writes were not
/// applied: refused by the client, refused by a backend that does not implement it (which it
/// refuses before applying any of its writes), or no server to send it to. Every other failure
/// (the connection, a time limit, the server) may come after the server applied writes.
pub fn never_sent(error: &Error) -> bool {
    matches!(
        error.kind,
        ErrorKind::InvalidArgument
            | ErrorKind::Configuration
            | ErrorKind::ServerSelection
            | ErrorKind::Authentication
            | ErrorKind::UnsupportedTopology
            | ErrorKind::Unsupported
    )
}

/// The outcome of the writes of a request that failed with `error` before they had answers.
pub fn unanswered(error: &Error) -> WriteOutcome {
    if never_sent(error) { WriteOutcome::NotSent } else { WriteOutcome::Unknown }
}

/// Runs a bulk write as the inserts into each collection in one `insert_many` and every other
/// write as a request of its own ([`Backend::bulk_write`]'s default).
///
/// # Errors
///
/// The failure of a request when no write has an outcome and none was sent; otherwise the
/// failure is [`BulkWriteOutput::error`].
pub async fn write_each<B: Backend + ?Sized>(
    backend: &B,
    writes: Vec<Write>,
    ordered: bool,
    mut session: Option<&mut dyn SessionPort>,
) -> Result<BulkWriteOutput> {
    let count = writes.len();
    let mut output =
        BulkWriteOutput { outcomes: vec![WriteOutcome::NotSent; count], write_concern_error: None, error: None };
    if ordered || session.is_some() {
        for request in requests(writes, ordered) {
            let positions = request.positions();
            let answered = run(backend, request, ordered, session.as_deref_mut()).await;
            let stop = record(&mut output, &positions, answered, ordered);
            if stop {
                break;
            }
        }
    } else {
        let mut answers = stream::iter(requests(writes, false))
            .map(|request| {
                let positions = request.positions();
                async move { (positions, run(backend, request, false, None).await) }
            })
            .buffer_unordered(CONCURRENT_REQUESTS);
        while let Some((positions, answered)) = answers.next().await {
            record(&mut output, &positions, answered, false);
        }
    }
    match output.error.take() {
        Some(error)
            if never_sent(&error) && output.outcomes.iter().all(|outcome| *outcome == WriteOutcome::NotSent) =>
        {
            Err(error)
        }
        error => {
            output.error = error;
            Ok(output)
        }
    }
}

/// The positions of the writes of each request that [`write_each`] sends, in order: with
/// `in_order`, consecutive inserts into one collection go together, otherwise all the inserts
/// into each collection (in the request of the first); every other write is a request of its own.
pub fn grouped(writes: &[Write], in_order: bool) -> Vec<Vec<usize>> {
    let mut groups: Vec<Vec<usize>> = Vec::new();
    // The group of the inserts into each collection (unordered), or of the last ones (in order).
    let mut inserts: HashMap<&Namespace, usize> = HashMap::new();
    for (position, write) in writes.iter().enumerate() {
        if !matches!(write.model, WriteModel::Insert(_)) {
            if in_order {
                inserts.clear();
            }
            groups.push(vec![position]);
            continue;
        }
        if in_order && inserts.keys().any(|namespace| **namespace != write.namespace) {
            inserts.clear();
        }
        match inserts.get(&write.namespace) {
            Some(&group) => groups[group].push(position),
            None => {
                inserts.insert(&write.namespace, groups.len());
                groups.push(vec![position]);
            }
        }
    }
    groups
}

/// The requests of `writes`, as [`grouped`] groups them.
fn requests(writes: Vec<Write>, in_order: bool) -> Vec<Request> {
    let groups = grouped(&writes, in_order);
    let mut writes: Vec<Option<Write>> = writes.into_iter().map(Some).collect();
    let mut take = |position: usize| writes[position].take().expect("every write is in one group");
    groups
        .into_iter()
        .map(|positions| {
            let Write { namespace, model } = take(positions[0]);
            let WriteModel::Insert(first) = model else {
                return Request::One { position: positions[0], write: Write { namespace, model } };
            };
            let mut documents = Vec::with_capacity(positions.len());
            documents.push(first);
            for &position in &positions[1..] {
                if let WriteModel::Insert(document) = take(position).model {
                    documents.push(document);
                }
            }
            Request::Inserts { namespace, positions, documents }
        })
        .collect()
}

/// What a request's writes did, in its order: an outcome each, and the write concern error of
/// writes that were applied but not acknowledged as asked; or the failure that left them all
/// without an answer.
type Answered = std::result::Result<(Vec<WriteOutcome>, Option<Error>), Error>;

async fn run<B: Backend + ?Sized>(
    backend: &B,
    request: Request,
    ordered: bool,
    session: Option<&mut dyn SessionPort>,
) -> Answered {
    match request {
        Request::Inserts { namespace, documents, .. } => {
            let count = documents.len();
            match backend.insert_many(&namespace, documents, ordered, session).await {
                Ok(()) => Ok((vec![WriteOutcome::Inserted; count], None)),
                Err(error) => inserts_refused(error, count, ordered),
            }
        }
        Request::One { write, .. } => {
            let Write { namespace, model } = write;
            let answer = match model {
                WriteModel::Insert(document) => {
                    backend.insert_one(&namespace, document, session).await.map(|()| WriteOutcome::Inserted)
                }
                WriteModel::Update(request) => {
                    backend.update(&namespace, request, session).await.map(WriteOutcome::Updated)
                }
                WriteModel::Replace(request) => {
                    backend.replace_one(&namespace, request, session).await.map(WriteOutcome::Updated)
                }
                WriteModel::Delete(request) => {
                    backend.delete(&namespace, request, session).await.map(WriteOutcome::Deleted)
                }
            };
            match answer {
                Ok(outcome) => Ok((vec![outcome], None)),
                // A write concern error of a single write: it was applied (if it matched), and the
                // driver does not report what it did, so it fails with the error.
                Err(error) if refuses_the_write(&error) => Ok((vec![WriteOutcome::Failed(error)], None)),
                Err(error) => Err(error),
            }
        }
    }
}

/// Whether the server refused the write itself (rather than the request failing): a write error,
/// a duplicate key, or a write concern error, which comes after the write was applied.
fn refuses_the_write(error: &Error) -> bool {
    matches!(error.kind, ErrorKind::Write { .. } | ErrorKind::DuplicateKey { .. } | ErrorKind::WriteConcern)
}

/// The outcomes of an `insert_many` that failed: each refused document's error, and for the
/// others, inserted (or, in order, not sent after the first refused one), with the write concern
/// error of the documents inserted. A failure of the whole request leaves them without an answer.
fn inserts_refused(error: Error, count: usize, ordered: bool) -> Answered {
    let (write_errors, write_concern_error) = match error.into_info() {
        ErrorInfo { kind: ErrorKind::BulkWrite { write_errors, write_concern_error, .. }, .. } => {
            (write_errors, write_concern_error)
        }
        info => return Err(Error::from(info)),
    };
    let first_refused = write_errors.iter().filter_map(position).min();
    let mut outcomes: Vec<WriteOutcome> = (0..count)
        .map(|position| match (ordered, first_refused) {
            (true, Some(first)) if position > first => WriteOutcome::NotSent,
            _ => WriteOutcome::Inserted,
        })
        .collect();
    for refused in write_errors {
        if let Some(position) = position(&refused).filter(|position| *position < count) {
            outcomes[position] = WriteOutcome::Failed(refused);
        }
    }
    // Inserted documents with a write concern error were applied, but not acknowledged as asked.
    Ok((outcomes, write_concern_error.map(|concern| *concern)))
}

/// The position of a refused document in its `insert_many`.
fn position(error: &Error) -> Option<usize> {
    match &error.kind {
        ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => *index,
        _ => None,
    }
}

/// Records what a request's writes did; returns whether an ordered bulk write stops there.
fn record(output: &mut BulkWriteOutput, positions: &[usize], answered: Answered, ordered: bool) -> bool {
    match answered {
        Ok((outcomes, concern)) => {
            if let Some(concern) = concern {
                output.write_concern_error.get_or_insert(concern);
            }
            let mut failed = false;
            for (&position, mut outcome) in positions.iter().zip(outcomes) {
                if let WriteOutcome::Failed(error) = &mut outcome {
                    match &mut error.kind {
                        // The position in the bulk write, not in the request that carried it.
                        ErrorKind::Write { index } | ErrorKind::DuplicateKey { index, .. } => {
                            *index = Some(position);
                            failed = true;
                        }
                        ErrorKind::WriteConcern => {
                            output.write_concern_error.get_or_insert_with(|| error.clone());
                        }
                        _ => failed = true,
                    }
                }
                output.outcomes[position] = outcome;
            }
            ordered && failed
        }
        Err(error) => {
            let outcome = unanswered(&error);
            for &position in positions {
                output.outcomes[position] = outcome.clone();
            }
            output.error.get_or_insert(error);
            true
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Mutex;

    use async_trait::async_trait;
    use bson::{RawBsonRef, RawDocumentBuf, rawdoc};

    use super::*;
    use crate::backend::{
        AggregateRequest, CountRequest, CursorPage, DeleteRequest, FindRequest, IndexSpec, ReplaceRequest,
        ServerVersion, SessionOptions, Update, UpdateOutput, UpdateRequest,
    };

    /// A backend that records its requests and answers by the `_id`s they name: ids from 100 are
    /// duplicate keys, from 200 lose their answer, from 300 find no server, and from 400 are
    /// applied with a write concern error.
    #[derive(Debug, Default)]
    struct Scripted {
        requests: Mutex<Vec<String>>,
    }

    fn id_of(document: &RawDocumentBuf) -> i32 {
        match document.get("_id").unwrap() {
            Some(RawBsonRef::Int32(id)) => id,
            _ => panic!("the scripted backend takes int32 ids"),
        }
    }

    fn answer(id: i32) -> Result<()> {
        match id {
            100..200 => Err(Error::duplicate_key(None, Some("_id_".to_owned()), None, None)),
            200..300 => Err(Error::new(ErrorKind::Network, "the connection broke")),
            300..400 => Err(Error::new(ErrorKind::ServerSelection, "no server")),
            400..500 => Err(Error::new(ErrorKind::WriteConcern, "waiting for replication timed out")),
            _ => Ok(()),
        }
    }

    impl Scripted {
        fn record(&self, request: String) {
            self.requests.lock().unwrap().push(request);
        }

        fn requests(&self) -> Vec<String> {
            let mut requests = self.requests.lock().unwrap().clone();
            requests.sort();
            requests
        }
    }

    #[async_trait]
    impl Backend for Scripted {
        fn name(&self) -> &'static str {
            "scripted"
        }

        async fn server_version(&self) -> Result<ServerVersion> {
            Ok(ServerVersion::new(7, 0, 0))
        }

        async fn start_session(&self, _: SessionOptions) -> Result<Box<dyn SessionPort>> {
            unreachable!()
        }

        async fn command(&self, _: &str, _: RawDocumentBuf, _: Option<&mut dyn SessionPort>) -> Result<RawDocumentBuf> {
            unreachable!()
        }

        async fn list_database_names(&self) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn drop_database(&self, _: &str) -> Result<()> {
            unreachable!()
        }

        async fn list_collection_names(&self, _: &str) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn insert_one(&self, _: &Namespace, _: RawDocumentBuf, _: Option<&mut dyn SessionPort>) -> Result<()> {
            unreachable!()
        }

        async fn insert_many(
            &self,
            namespace: &Namespace,
            documents: Vec<RawDocumentBuf>,
            ordered: bool,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<()> {
            let ids: Vec<i32> = documents.iter().map(id_of).collect();
            self.record(format!("insert_many {} {ids:?}", namespace.collection));
            let mut write_errors = Vec::new();
            let mut write_concern_error = None;
            for (position, id) in ids.into_iter().enumerate() {
                match answer(id) {
                    Ok(()) => {}
                    Err(error) if matches!(error.kind, ErrorKind::DuplicateKey { .. }) => {
                        write_errors.push(Error::duplicate_key(Some(position), Some("_id_".to_owned()), None, None));
                        if ordered {
                            break;
                        }
                    }
                    Err(error) if error.kind == ErrorKind::WriteConcern => write_concern_error = Some(Box::new(error)),
                    Err(error) => return Err(error),
                }
            }
            if write_errors.is_empty() && write_concern_error.is_none() {
                return Ok(());
            }
            let kind = ErrorKind::BulkWrite { write_errors, write_concern_error, inserted: Vec::new() };
            Err(Error::new(kind, "refused"))
        }

        async fn find(&self, _: &Namespace, _: FindRequest, _: Option<&mut dyn SessionPort>) -> Result<CursorPage> {
            unreachable!()
        }

        async fn find_one(
            &self,
            _: &Namespace,
            _: FindRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<Option<RawDocumentBuf>> {
            unreachable!()
        }

        async fn update(
            &self,
            namespace: &Namespace,
            request: UpdateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            let id = id_of(&request.filter);
            self.record(format!("update {} {id}", namespace.collection));
            answer(id)?;
            Ok(UpdateOutput {
                matched_count: u64::from(id % 2 == 0),
                modified_count: u64::from(id % 2 == 0),
                upserted_id: None,
            })
        }

        async fn replace_one(
            &self,
            namespace: &Namespace,
            request: ReplaceRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<UpdateOutput> {
            let id = id_of(&request.filter);
            self.record(format!("replace {} {id}", namespace.collection));
            answer(id)?;
            Ok(UpdateOutput { matched_count: 1, modified_count: 1, upserted_id: None })
        }

        async fn delete(
            &self,
            namespace: &Namespace,
            request: DeleteRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<u64> {
            let id = id_of(&request.filter);
            self.record(format!("delete {} {id}", namespace.collection));
            answer(id)?;
            Ok(1)
        }

        async fn count_documents(
            &self,
            _: &Namespace,
            _: CountRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<u64> {
            unreachable!()
        }

        async fn aggregate(
            &self,
            _: &Namespace,
            _: AggregateRequest,
            _: Option<&mut dyn SessionPort>,
        ) -> Result<CursorPage> {
            unreachable!()
        }

        async fn create_indexes(&self, _: &Namespace, _: Vec<IndexSpec>) -> Result<Vec<String>> {
            unreachable!()
        }

        async fn list_indexes(&self, _: &Namespace) -> Result<CursorPage> {
            unreachable!()
        }

        async fn drop_index(&self, _: &Namespace, _: &str) -> Result<()> {
            unreachable!()
        }

        async fn drop_collection(&self, _: &Namespace) -> Result<()> {
            unreachable!()
        }

        async fn shutdown(&self) {}
    }

    fn ns(collection: &str) -> Namespace {
        Namespace::new("db", collection)
    }

    fn insert(collection: &str, id: i32) -> Write {
        Write::new(ns(collection), WriteModel::Insert(rawdoc! { "_id": id }))
    }

    fn update(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Update(UpdateRequest {
                filter: rawdoc! { "_id": id },
                update: Update::Document(rawdoc! { "$set": { "x": 1 } }),
                many: false,
                upsert: false,
                array_filters: None,
                options: Default::default(),
            }),
        )
    }

    fn replace(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Replace(ReplaceRequest {
                filter: rawdoc! { "_id": id },
                replacement: rawdoc! { "x": 1 },
                upsert: true,
                options: Default::default(),
            }),
        )
    }

    fn delete(collection: &str, id: i32) -> Write {
        Write::new(
            ns(collection),
            WriteModel::Delete(DeleteRequest {
                filter: rawdoc! { "_id": id },
                many: false,
                options: Default::default(),
            }),
        )
    }

    fn kinds(output: &BulkWriteOutput) -> Vec<String> {
        output
            .outcomes
            .iter()
            .map(|outcome| match outcome {
                WriteOutcome::Inserted => "inserted".to_owned(),
                WriteOutcome::Updated(update) => format!("updated {}", update.matched_count),
                WriteOutcome::Deleted(count) => format!("deleted {count}"),
                WriteOutcome::Failed(error) => match &error.kind {
                    ErrorKind::DuplicateKey { index, .. } | ErrorKind::Write { index } => {
                        format!("failed at {}", index.unwrap())
                    }
                    kind => format!("failed {}", kind.name()),
                },
                WriteOutcome::NotSent => "not sent".to_owned(),
                WriteOutcome::Unknown => "unknown".to_owned(),
            })
            .collect()
    }

    #[test]
    fn inserts_into_a_collection_go_together_and_every_other_write_alone() {
        let writes = vec![
            insert("a", 1),
            update("a", 2),
            insert("b", 3),
            insert("a", 4),
            insert("a", 5),
            delete("b", 6),
            insert("b", 7),
            Write::new(Namespace::new("other", "a"), WriteModel::Insert(rawdoc! { "_id": 8 })),
        ];
        // Unordered, all the inserts into each collection, in the request of the first.
        assert_eq!(grouped(&writes, false), [vec![0, 3, 4], vec![1], vec![2, 6], vec![5], vec![7]]);
        // In order, consecutive inserts into one collection.
        assert_eq!(grouped(&writes, true), [vec![0], vec![1], vec![2], vec![3, 4], vec![5], vec![6], vec![7]]);
        assert!(grouped(&[], false).is_empty());
    }

    #[tokio::test]
    async fn unordered_writes_send_the_inserts_into_each_collection_together_and_answer_each_write() {
        let backend = Scripted::default();
        let writes = vec![
            insert("a", 1),
            update("a", 2),
            insert("b", 3),
            insert("a", 101),
            delete("b", 4),
            insert("a", 5),
            update("a", 3),
            replace("b", 6),
        ];
        let output = write_each(&backend, writes, false, None).await.unwrap();
        assert_eq!(
            kinds(&output),
            ["inserted", "updated 1", "inserted", "failed at 3", "deleted 1", "inserted", "updated 0", "updated 1"]
        );
        assert_eq!(
            backend.requests(),
            ["delete b 4", "insert_many a [1, 101, 5]", "insert_many b [3]", "replace b 6", "update a 2", "update a 3"]
        );
        assert_eq!(output.error, None);
    }

    #[tokio::test]
    async fn ordered_writes_stop_at_the_first_refused_one() {
        let backend = Scripted::default();
        let writes =
            vec![insert("a", 1), insert("a", 2), update("a", 2), insert("a", 102), insert("a", 3), delete("a", 1)];
        let output = write_each(&backend, writes, true, None).await.unwrap();
        assert_eq!(kinds(&output), ["inserted", "inserted", "updated 1", "failed at 3", "not sent", "not sent"]);
        // Consecutive inserts into one collection go together, in order.
        assert_eq!(backend.requests(), ["insert_many a [1, 2]", "insert_many a [102, 3]", "update a 2"]);
    }

    #[tokio::test]
    async fn a_lost_answer_leaves_its_writes_unknown_and_the_others_go_on() {
        let backend = Scripted::default();
        let writes = vec![update("a", 2), update("a", 202), insert("b", 7), delete("a", 8)];
        let output = write_each(&backend, writes, false, None).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "unknown", "inserted", "deleted 1"]);
        assert_eq!(output.error.as_ref().map(|error| &error.kind), Some(&ErrorKind::Network));

        // In order, the writes after it are not sent.
        let writes = vec![update("a", 2), update("a", 202), delete("a", 8)];
        let output = write_each(&backend, writes, true, None).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "unknown", "not sent"]);
    }

    #[tokio::test]
    async fn writes_that_were_never_sent_fail_the_bulk_write() {
        let backend = Scripted::default();
        let error = write_each(&backend, vec![update("a", 302), delete("a", 304)], false, None).await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::ServerSelection);

        // Once a write has an answer, the others' failure is the output's.
        let output = write_each(&backend, vec![update("a", 2), delete("a", 304)], false, None).await.unwrap();
        assert_eq!(kinds(&output), ["updated 1", "not sent"]);
        assert_eq!(output.error.as_ref().map(|error| &error.kind), Some(&ErrorKind::ServerSelection));
    }

    #[tokio::test]
    async fn writes_applied_with_a_write_concern_error_report_it() {
        let backend = Scripted::default();
        // Inserted documents were applied: they stay inserted, and the error is the output's.
        let writes = vec![insert("a", 1), insert("a", 401), update("a", 2)];
        let output = write_each(&backend, writes, true, None).await.unwrap();
        assert_eq!(kinds(&output), ["inserted", "inserted", "updated 1"]);
        let concern = output.write_concern_error.as_ref().map(|error| &error.kind);
        assert_eq!(concern, Some(&ErrorKind::WriteConcern));

        // The driver does not report what an update with a write concern error did: it fails with
        // the error, and an ordered bulk write goes on, as MongoDB does.
        let writes = vec![update("a", 402), delete("a", 1)];
        let output = write_each(&backend, writes, true, None).await.unwrap();
        assert_eq!(kinds(&output), ["failed write_concern", "deleted 1"]);
        let concern = output.write_concern_error.as_ref().map(|error| &error.kind);
        assert_eq!(concern, Some(&ErrorKind::WriteConcern));
        assert_eq!(output.error, None);
    }
}
