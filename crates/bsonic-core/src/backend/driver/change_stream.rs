//! Change streams on the driver: an `aggregate` with a `$changeStream` stage, read through the
//! driver's raw batch cursor so that each batch reaches the layers above as the server sent it.
//!
//! The driver's own change stream hands over one event at a time, so this module follows its
//! rules for resuming ([change streams specification]) itself: after a resumable error (one that
//! is not the server's, `CursorNotFound`, one labelled `ResumableChangeStreamError`, or one with
//! a code of the specification's list of resumable codes, labelled or not, on every server
//! version), the stream is opened again once, from the last resume token (`startAfter` while the stream was
//! started with it and has returned no event, else `resumeAfter`), or from the operation time
//! it started at. When opening it again fails with such an error too (no server to select
//! within the timeout), the error is returned and the next call tries again.
//!
//! [change streams specification]: https://specifications.readthedocs.io/en/latest/change-streams/change-streams/

use std::sync::Arc;

use async_trait::async_trait;
use bson::{Document, RawBsonRef, RawDocumentBuf, Timestamp, cstr};
use futures_util::StreamExt;
use mongodb::error::ErrorKind as DriverErrorKind;
use mongodb::options::{AggregateOptions, CollectionOptions};
use mongodb::raw_batch_cursor::{RawBatch, RawBatchCursor};

use super::{Deployment, DeploymentState, DriverBatch, classify, closes_cursor, collation, document};
use crate::backend::{
    Batch, ChangeBatch, ChangeStreamPort, FullDocument, FullDocumentBeforeChange, StartPoint, WatchRequest, WatchTarget,
};
use crate::error::{Error, Result};

/// The label of errors after which a change stream can be opened again where it was.
const RESUMABLE_CHANGE_STREAM_ERROR: &str = "ResumableChangeStreamError";
/// The cursor is gone from the server (it was killed, or the server restarted).
const CURSOR_NOT_FOUND: i32 = 43;
/// The codes after which the change streams specification resumes a stream whose error has no
/// label: the server's state changed under the cursor (a failover, a shutdown, a stale shard
/// version) or the network failed. MongoDB 9.0 answers the `getMore` of a stream on a primary
/// that stepped down with `InterruptedDueToReplStateChange` (11602) and no label (#209).
const RESUMABLE_CODES: [i32; 17] =
    [6, 7, 63, 89, 91, 133, 150, 189, 234, 262, 9001, 10107, 11600, 11602, 13388, 13435, 13436];

/// An open change stream.
#[derive(Debug)]
pub(super) struct DriverChangeStream {
    client: mongodb::Client,
    /// The read preference and read concern of the backend that opened it.
    options: Option<CollectionOptions>,
    target: WatchTarget,
    request: WatchRequest,
    cursor: Option<RawBatchCursor>,
    /// The batch the opening returned, not yet handed over.
    first: Option<RawBatch>,
    resume_token: Option<RawDocumentBuf>,
    /// The cluster time the stream started at, when it started without a token and its first
    /// reply had none.
    initial_operation_time: Option<Timestamp>,
    /// Whether a batch with events was handed over (a resume then uses `resumeAfter`).
    events_returned: bool,
    /// A resumable error was met: the stream is opened again before the next batch.
    resuming: bool,
    resumed_after: Vec<Error>,
    exhausted: bool,
}

impl DriverChangeStream {
    /// Opens a change stream.
    pub(super) async fn open(
        client: mongodb::Client,
        options: Option<CollectionOptions>,
        deployment: &Arc<DeploymentState>,
        target: WatchTarget,
        request: WatchRequest,
    ) -> Result<Self> {
        if deployment.get() == Deployment::Standalone {
            return Err(Error::standalone_change_streams());
        }
        let opened = aggregate(&client, options.as_ref(), &target, &request, request.start.as_ref()).await?;
        let (cursor, first) = opened.map_err(classify)?;
        let initial_operation_time = match &request.start {
            None if first_batch_is_empty(&first) && post_batch_resume_token(&first).is_none() => operation_time(&first),
            _ => None,
        };
        let resume_token = match &request.start {
            Some(StartPoint::ResumeAfter(token) | StartPoint::StartAfter(token)) => Some(token.clone()),
            _ => None,
        };
        Ok(Self {
            client,
            options,
            target,
            request,
            cursor: Some(cursor),
            first: Some(first),
            resume_token,
            initial_operation_time,
            events_returned: false,
            resuming: false,
            resumed_after: Vec::new(),
            exhausted: false,
        })
    }

    /// Where a resumed stream starts.
    fn resume_point(&self) -> Option<StartPoint> {
        match &self.resume_token {
            Some(token) if matches!(self.request.start, Some(StartPoint::StartAfter(_))) && !self.events_returned => {
                Some(StartPoint::StartAfter(token.clone()))
            }
            Some(token) => Some(StartPoint::ResumeAfter(token.clone())),
            None => match &self.request.start {
                Some(StartPoint::OperationTime(time)) => Some(StartPoint::OperationTime(*time)),
                _ => self.initial_operation_time.map(StartPoint::OperationTime),
            },
        }
    }

    /// Hands a batch over: records its resume token, and whether it ended the stream.
    fn deliver(&mut self, batch: RawBatch) -> Result<ChangeBatch> {
        let events = batch.doc_slices().map_err(classify)?;
        let last = events.into_iter().last().and_then(|event| event.ok()?.as_document());
        let last_id = last.and_then(|event| event.get_document("_id").ok().map(ToOwned::to_owned));
        // An invalidation is the last event of a stream. A router may hand it over before it
        // closes the cursor (on the next getMore): the stream ends with it all the same.
        let invalidated =
            last.is_some_and(|event| event.get_str("operationType").is_ok_and(|kind| kind == "invalidate"));
        if last_id.is_some() {
            self.events_returned = true;
        }
        if let Some(token) = post_batch_resume_token(&batch).or(last_id) {
            self.resume_token = Some(token);
        }
        if invalidated || closes_cursor(&batch) {
            // The cursor is closed on the server (or, still open, closed in the background).
            self.exhausted = true;
            self.cursor = None;
        }
        Ok(ChangeBatch {
            batch: Batch::new(DriverBatch(batch)),
            resume_token: self.resume_token.clone(),
            resumed_after: std::mem::take(&mut self.resumed_after),
        })
    }

    /// Ends the stream after an error that it cannot go on after.
    fn fail(&mut self, error: Error) -> Result<Option<ChangeBatch>> {
        self.exhausted = true;
        self.cursor = None;
        Err(error)
    }
}

#[async_trait]
impl ChangeStreamPort for DriverChangeStream {
    async fn next_batch(&mut self) -> Result<Option<ChangeBatch>> {
        if let Some(first) = self.first.take() {
            return self.deliver(first).map(Some);
        }
        if self.exhausted {
            return Ok(None);
        }
        if self.resuming {
            // The old cursor is closed (in the background) before the new one opens. A call
            // cancelled meanwhile leaves `resuming` set, and the next one opens it.
            self.cursor = None;
            let point = self.resume_point();
            return match aggregate(&self.client, self.options.as_ref(), &self.target, &self.request, point.as_ref())
                .await
            {
                Ok(Ok((cursor, first))) => {
                    self.resuming = false;
                    self.cursor = Some(cursor);
                    self.deliver(first).map(Some)
                }
                // No server to open it on yet (a failover that outlasts server selection): the
                // error is returned, and the next call tries again from the same point.
                Ok(Err(error)) if resumable(&error) => Err(classify(error)),
                Ok(Err(error)) => self.fail(classify(error)),
                Err(error) => self.fail(error),
            };
        }
        let Some(cursor) = self.cursor.as_mut() else { return Ok(None) };
        match cursor.next().await {
            None => {
                self.exhausted = true;
                self.cursor = None;
                Ok(None)
            }
            Some(Ok(batch)) => self.deliver(batch).map(Some),
            Some(Err(error)) if resumable(&error) => {
                self.resuming = true;
                self.resumed_after.push(classify(error));
                self.next_batch().await
            }
            Some(Err(error)) => self.fail(classify(error)),
        }
    }

    fn resume_token(&self) -> Option<RawDocumentBuf> {
        self.resume_token.clone()
    }

    fn is_exhausted(&self) -> bool {
        self.exhausted && self.first.is_none()
    }
}

/// Whether a change stream can be opened again after `error`: one that is not the server's (a
/// network error, no server to select), the cursor gone from the server, or a server error
/// labelled as resumable or of a code the specification resumes after (a failover, a shutdown).
fn resumable(error: &mongodb::error::Error) -> bool {
    if error.contains_label(RESUMABLE_CHANGE_STREAM_ERROR) {
        return true;
    }
    match error.kind.as_ref() {
        DriverErrorKind::Command(command) => {
            command.code == CURSOR_NOT_FOUND || RESUMABLE_CODES.contains(&command.code)
        }
        DriverErrorKind::Io(_)
        | DriverErrorKind::ConnectionPoolCleared { .. }
        | DriverErrorKind::ServerSelection { .. } => true,
        _ => false,
    }
}

/// Runs the `aggregate` that opens a change stream (from `start`), and returns its cursor with the
/// first batch: the outer error is refused before I/O, the inner one is the driver's (which
/// [`resumable`] tells about).
async fn aggregate(
    client: &mongodb::Client,
    concerns: Option<&CollectionOptions>,
    target: &WatchTarget,
    request: &WatchRequest,
    start: Option<&StartPoint>,
) -> Result<std::result::Result<(RawBatchCursor, RawBatch), mongodb::error::Error>> {
    let mut pipeline = Vec::with_capacity(request.pipeline.len() + 1);
    pipeline.push(change_stream_stage(target, request, start)?);
    for stage in &request.pipeline {
        pipeline.push(document(stage)?);
    }
    let mut options = AggregateOptions::default();
    options.batch_size = request.batch_size;
    options.max_await_time = request.max_await_time;
    options.collation = collation(request.collation.as_ref())?;
    options.comment = request.comment.clone().map(bson::Bson::String);
    if let Some(concerns) = concerns {
        options.selection_criteria.clone_from(&concerns.selection_criteria);
        options.read_concern.clone_from(&concerns.read_concern);
    }
    let opened = match target {
        WatchTarget::Collection(namespace) => {
            let collection = client.database(&namespace.database).collection::<Document>(&namespace.collection);
            collection.aggregate(pipeline).with_options(options).batch().await
        }
        WatchTarget::Database(name) => client.database(name).aggregate(pipeline).with_options(options).batch().await,
        WatchTarget::Deployment => client.database("admin").aggregate(pipeline).with_options(options).batch().await,
    };
    let mut cursor = match opened {
        Ok(cursor) => cursor,
        Err(error) => return Ok(Err(error)),
    };
    match cursor.next().await {
        Some(Ok(first)) => Ok(Ok((cursor, first))),
        Some(Err(error)) => Ok(Err(error)),
        None => Err(Error::new(crate::error::ErrorKind::InvalidResponse, "the server's reply had no first batch")),
    }
}

/// The `$changeStream` stage.
fn change_stream_stage(target: &WatchTarget, request: &WatchRequest, start: Option<&StartPoint>) -> Result<Document> {
    let mut spec = RawDocumentBuf::new();
    if request.full_document != FullDocument::Default {
        spec.append(cstr!("fullDocument"), request.full_document.as_str());
    }
    if request.full_document_before_change != FullDocumentBeforeChange::Off {
        spec.append(cstr!("fullDocumentBeforeChange"), request.full_document_before_change.as_str());
    }
    match start {
        Some(StartPoint::ResumeAfter(token)) => spec.append(cstr!("resumeAfter"), token.clone()),
        Some(StartPoint::StartAfter(token)) => spec.append(cstr!("startAfter"), token.clone()),
        Some(StartPoint::OperationTime(time)) => spec.append(cstr!("startAtOperationTime"), *time),
        None => {}
    }
    if *target == WatchTarget::Deployment {
        spec.append(cstr!("allChangesForCluster"), true);
    }
    if let Some(show) = request.show_expanded_events {
        spec.append(cstr!("showExpandedEvents"), show);
    }
    let mut stage = RawDocumentBuf::new();
    stage.append(cstr!("$changeStream"), spec);
    document(&stage)
}

fn cursor_field<'a>(batch: &'a RawBatch, key: &str) -> Option<RawBsonRef<'a>> {
    batch.as_raw_document().get_document("cursor").ok()?.get(key).ok().flatten()
}

fn post_batch_resume_token(batch: &RawBatch) -> Option<RawDocumentBuf> {
    cursor_field(batch, "postBatchResumeToken")?.as_document().map(ToOwned::to_owned)
}

fn first_batch_is_empty(batch: &RawBatch) -> bool {
    batch.doc_slices().is_ok_and(|events| events.into_iter().next().is_none())
}

fn operation_time(batch: &RawBatch) -> Option<Timestamp> {
    batch.as_raw_document().get_timestamp("operationTime").ok()
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    async fn stream(start: Option<StartPoint>) -> DriverChangeStream {
        DriverChangeStream {
            client: mongodb::Client::with_uri_str("mongodb://127.0.0.1:1/").await.expect("a valid URI"),
            options: None,
            target: WatchTarget::Database("app".into()),
            request: WatchRequest { start, ..Default::default() },
            cursor: None,
            first: None,
            resume_token: None,
            initial_operation_time: None,
            events_returned: false,
            resuming: false,
            resumed_after: Vec::new(),
            exhausted: false,
        }
    }

    #[tokio::test]
    async fn resumes_after_the_last_token_or_from_the_start() {
        let token = rawdoc! { "_data": "8263" };
        let time = Timestamp { time: 1_700_000_000, increment: 3 };

        // Started now: from the operation time of the opening, else from now.
        let mut now = stream(None).await;
        assert_eq!(now.resume_point(), None);
        now.initial_operation_time = Some(time);
        assert_eq!(now.resume_point(), Some(StartPoint::OperationTime(time)));
        now.resume_token = Some(token.clone());
        assert_eq!(now.resume_point(), Some(StartPoint::ResumeAfter(token.clone())));

        // startAfter is kept until an event was returned (it also works after an invalidation).
        let mut after = stream(Some(StartPoint::StartAfter(token.clone()))).await;
        after.resume_token = Some(token.clone());
        assert_eq!(after.resume_point(), Some(StartPoint::StartAfter(token.clone())));
        after.events_returned = true;
        assert_eq!(after.resume_point(), Some(StartPoint::ResumeAfter(token.clone())));

        // An operation time given is the start until there is a token.
        let at = stream(Some(StartPoint::OperationTime(time))).await;
        assert_eq!(at.resume_point(), Some(StartPoint::OperationTime(time)));
    }

    #[test]
    fn the_stage_says_what_was_asked() {
        let request = WatchRequest {
            full_document: FullDocument::UpdateLookup,
            full_document_before_change: FullDocumentBeforeChange::WhenAvailable,
            show_expanded_events: Some(true),
            ..Default::default()
        };
        let token = rawdoc! { "_data": "8263" };
        let stage =
            change_stream_stage(&WatchTarget::Deployment, &request, Some(&StartPoint::ResumeAfter(token))).unwrap();
        assert_eq!(
            stage,
            bson::doc! { "$changeStream": {
                "fullDocument": "updateLookup",
                "fullDocumentBeforeChange": "whenAvailable",
                "resumeAfter": { "_data": "8263" },
                "allChangesForCluster": true,
                "showExpandedEvents": true,
            } }
        );
        let plain = change_stream_stage(&WatchTarget::Database("app".into()), &WatchRequest::default(), None).unwrap();
        assert_eq!(plain, bson::doc! { "$changeStream": {} });
    }

    fn server_error(code: i32) -> mongodb::error::Error {
        let command: mongodb::error::CommandError = bson::deserialize_from_document(bson::doc! {
            "code": code, "codeName": "Code", "errmsg": "the server's message",
        })
        .expect("a command error");
        mongodb::error::Error::from(DriverErrorKind::Command(command))
    }

    #[test]
    fn streams_resume_after_the_errors_of_a_failover_with_or_without_a_label() {
        // A primary that stepped down answers getMore with 11602 and no label (MongoDB 9.0, #209).
        assert!(resumable(&server_error(11602)));
        for code in [10107, 13435, 189, 91, 133, CURSOR_NOT_FOUND] {
            assert!(resumable(&server_error(code)), "{code}");
        }
        // Errors of the request, and of a stream that cannot go on, end it.
        for code in [2, 9, 13, 280, 286] {
            assert!(!resumable(&server_error(code)), "{code}");
        }
    }
}
