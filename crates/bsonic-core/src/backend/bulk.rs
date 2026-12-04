//! Bulk writes without MongoDB 8.0's `bulkWrite` command: the inserts into each collection as one
//! `insert_many`, and every other write as a request of its own.
//!
//! Before 8.0, the `update` and `delete` commands report totals for all their statements, which
//! cannot say which write matched nothing; a request per write gives each its own answer, and
//! keeps it a retryable write. Unordered writes outside a session are sent concurrently, up to
//! [`CONCURRENT_REQUESTS`] at a time; ordered ones, and those of a session (which runs one
//! operation at a time), one after another, consecutive inserts into one collection together.

use futures_util::StreamExt;
use futures_util::stream;

use super::{Backend, BulkWriteOutput, Namespace, SessionPort, Write, WriteModel, WriteOutcome};
use crate::error::{Error, ErrorKind, Result};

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
/// applied: refused by the client, or no server to send it to. Every other failure (the
/// connection, a time limit, the server) may come after the server applied writes.
pub fn never_sent(error: &Error) -> bool {
    matches!(
        error.kind,
        ErrorKind::InvalidArgument
            | ErrorKind::Configuration
            | ErrorKind::ServerSelection
            | ErrorKind::Authentication
            | ErrorKind::UnsupportedTopology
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
        for request in requests(writes, true) {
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
        Some(error) if never_sent(&error) && output.outcomes.iter().all(|outcome| *outcome == WriteOutcome::NotSent) => {
            Err(error)
        }
        error => {
            output.error = error;
            Ok(output)
        }
    }
}

/// The requests of `writes`: with `in_order`, consecutive inserts into one collection go
/// together; otherwise all the inserts into each collection.
fn requests(writes: Vec<Write>, in_order: bool) -> Vec<Request> {
    let mut requests: Vec<Request> = Vec::new();
    for (position, write) in writes.into_iter().enumerate() {
        let Write { namespace, model } = write;
        match model {
            WriteModel::Insert(document) => {
                let found = if in_order {
                    requests.last_mut().filter(|last| matches!(last, Request::Inserts { namespace: ns, .. } if *ns == namespace))
                } else {
                    requests.iter_mut().find(|request| matches!(request, Request::Inserts { namespace: ns, .. } if *ns == namespace))
                };
                match found {
                    Some(Request::Inserts { positions, documents, .. }) => {
                        positions.push(position);
                        documents.push(document);
                    }
                    _ => requests.push(Request::Inserts { namespace, positions: vec![position], documents: vec![document] }),
                }
            }
            model => requests.push(Request::One { position, write: Write { namespace, model } }),
        }
    }
    requests
}

/// What a request's writes did, in its order: an outcome each, or the failure that left them
/// all without an answer.
type Answered = std::result::Result<Vec<WriteOutcome>, Error>;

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
                Ok(()) => Ok(vec![WriteOutcome::Inserted; count]),
                Err(error) => inserts_refused(error, count, ordered),
            }
        }
        Request::One { write, .. } => {
            let Write { namespace, model } = write;
            let answer = match model {
                WriteModel::Insert(document) => backend.insert_one(&namespace, document, session).await.map(|()| WriteOutcome::Inserted),
                WriteModel::Update(request) => backend.update(&namespace, request, session).await.map(WriteOutcome::Updated),
                WriteModel::Replace(request) => {
                    backend.replace_one(&namespace, request, session).await.map(WriteOutcome::Updated)
                }
                WriteModel::Delete(request) => backend.delete(&namespace, request, session).await.map(WriteOutcome::Deleted),
            };
            match answer {
                Ok(outcome) => Ok(vec![outcome]),
                Err(error) if refuses_the_write(&error) => Ok(vec![WriteOutcome::Failed(error)]),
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
/// others, inserted (or, in order, not sent after the first refused one). A failure of the
/// whole request leaves them without an answer.
fn inserts_refused(error: Error, count: usize, ordered: bool) -> Answered {
    let info = error.into_info();
    let ErrorKind::BulkWrite { write_errors, write_concern_error, .. } = info.kind else {
        let mut error = Error::new(info.kind, info.message);
        let ErrorInfoParts { code, code_name, labels, details } = ErrorInfoParts { code: info.code, code_name: info.code_name, labels: info.labels, details: info.details };
        error.code = code;
        error.code_name = code_name;
        error.labels = labels;
        error.details = details;
        return Err(error);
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
    if let Some(concern) = write_concern_error {
        // Applied, not acknowledged as asked: the inserted documents carry the error.
        for outcome in &mut outcomes {
            if *outcome == WriteOutcome::Inserted {
                *outcome = WriteOutcome::Failed((*concern).clone());
            }
        }
    }
    Ok(outcomes)
}

struct ErrorInfoParts {
    code: Option<i32>,
    code_name: Option<String>,
    labels: Vec<String>,
    details: Option<bson::RawDocumentBuf>,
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
        Ok(outcomes) => {
            let mut failed = false;
            for (&position, outcome) in positions.iter().zip(outcomes) {
                if let WriteOutcome::Failed(error) = &outcome {
                    if matches!(error.kind, ErrorKind::WriteConcern) {
                        output.write_concern_error.get_or_insert_with(|| error.clone());
                    } else {
                        failed = true;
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
