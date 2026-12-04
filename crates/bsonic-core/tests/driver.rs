//! The core on a real MongoDB deployment (`BSONIC_TEST_URI`, which `scripts/mongodb.py run` sets).
//!
//! ```sh
//! python scripts/mongodb.py run --topology replset -- cargo test -p bsonic-core --test driver
//! ```
//!
//! Without `BSONIC_TEST_URI` every test passes without doing anything.

use std::time::Duration;

use bsonic_core::backend::{
    CountRequest, DeleteRequest, FindRequest, IndexSpec, ReplaceRequest, Update, UpdateOutput, UpdateRequest, Write,
    WriteModel, WriteOutcome,
};
use bsonic_core::bson::{RawBson, RawDocumentBuf, rawdoc};
use bsonic_core::config::{Acknowledgment, WriteConcernConfig};
use bsonic_core::events::EventKind;
use bsonic_core::{
    ChangeStreamPort, Client, ClientConfig, Concerns, ErrorKind, Namespace, ServerVersion, SessionOptions, StartPoint,
    TransactionOptions, WatchRequest, WatchTarget,
};

fn uri() -> Option<String> {
    let uri = std::env::var("BSONIC_TEST_URI").ok().filter(|uri| !uri.is_empty());
    if uri.is_none() {
        eprintln!("BSONIC_TEST_URI is not set: skipped");
    }
    uri
}

/// The topology of the deployment, when `scripts/mongodb.py run` started it.
fn topology() -> Option<String> {
    std::env::var("BSONIC_TEST_TOPOLOGY").ok()
}

fn set(filter: RawDocumentBuf, set: RawDocumentBuf) -> UpdateRequest {
    UpdateRequest {
        filter,
        update: Update::Document(rawdoc! { "$set": set }),
        many: false,
        upsert: false,
        array_filters: None,
        options: Default::default(),
    }
}

fn count_all() -> CountRequest {
    CountRequest { filter: rawdoc! {}, ..Default::default() }
}

async fn client(config: ClientConfig) -> Client {
    Client::connect(config).await.expect("connect")
}

/// A collection in a database of its own, dropped by the caller.
fn namespace(test: &str) -> Namespace {
    let unique = bsonic_core::bson::oid::ObjectId::from_bytes(bsonic_core::oid::generate()).to_hex();
    Namespace::new(format!("bsonic_rs_{test}_{}", &unique[16..]), "items")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn crud_round_trip_with_batches() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    client.ping().await.expect("ping");
    let namespace = namespace("crud");

    let documents: Vec<RawDocumentBuf> = (0..25).map(|n| rawdoc! { "n": n, "even": n % 2 == 0 }).collect();
    let ids = client.insert_many(&namespace, documents, true, None).await.expect("insert_many");
    assert_eq!(ids.len(), 25);
    assert!(ids.iter().all(|id| matches!(id, RawBson::ObjectId(_))));
    let id = client.insert_one(&namespace, rawdoc! { "_id": "named", "n": 100 }, None).await.expect("insert_one");
    assert_eq!(id, RawBson::String("named".into()));

    let request = FindRequest {
        filter: rawdoc! { "n": { "$lt": 25 } },
        sort: Some(rawdoc! { "n": 1 }),
        batch_size: Some(10),
        ..Default::default()
    };
    let page = client.find(&namespace, request, None).await.expect("find");
    let mut seen: Vec<i32> = page
        .batch
        .documents()
        .unwrap()
        .into_iter()
        .map(|document| document.unwrap().as_document().unwrap().get_i32("n").unwrap())
        .collect();
    assert_eq!(seen.len(), 10, "the first batch has batch_size documents");
    let mut cursor = page.cursor.expect("more batches");
    while !cursor.is_exhausted() {
        let batch = client.get_more(cursor.as_mut(), None).await.expect("get_more").expect("a batch");
        for document in batch.documents().unwrap() {
            seen.push(document.unwrap().as_document().unwrap().get_i32("n").unwrap());
        }
    }
    assert_eq!(seen, (0..25).collect::<Vec<_>>());

    let update = UpdateRequest {
        filter: rawdoc! { "even": true },
        update: Update::Document(rawdoc! { "$inc": { "n": 1000 } }),
        many: true,
        upsert: false,
        array_filters: None,
        options: Default::default(),
    };
    let output = client.update(&namespace, update, None).await.expect("update_many");
    assert_eq!((output.matched_count, output.modified_count), (13, 13));

    let count = |filter| CountRequest { filter, ..Default::default() };
    assert_eq!(client.count_documents(&namespace, count(rawdoc! { "n": { "$gte": 1000 } }), None).await.unwrap(), 13);
    let unlimited = CountRequest { skip: Some(0), limit: Some(0), ..count(rawdoc! {}) };
    assert_eq!(client.count_documents(&namespace, unlimited, None).await.unwrap(), 26, "limit 0 is no limit");
    let limited = CountRequest { skip: Some(20), limit: Some(3), ..count(rawdoc! {}) };
    assert_eq!(client.count_documents(&namespace, limited, None).await.unwrap(), 3);

    let replace = ReplaceRequest {
        filter: rawdoc! { "_id": "named" },
        replacement: rawdoc! { "n": 7, "replaced": true },
        upsert: false,
        options: Default::default(),
    };
    assert_eq!(client.replace_one(&namespace, replace, None).await.unwrap().modified_count, 1);
    let found = client
        .find_one(&namespace, FindRequest { filter: rawdoc! { "_id": "named" }, ..Default::default() }, None)
        .await
        .unwrap()
        .expect("found");
    assert_eq!(found, rawdoc! { "_id": "named", "n": 7, "replaced": true });

    client.drop_database(&namespace.database).await.unwrap();
    let metrics = client.metrics().snapshot();
    assert!(metrics.operations.iter().any(|(name, counters)| *name == "get_more" && counters.calls == 2));
    client.shutdown().await;
    assert_eq!(client.ping().await.unwrap_err().kind, ErrorKind::Shutdown);
}

fn delete(filter: RawDocumentBuf) -> WriteModel {
    WriteModel::Delete(DeleteRequest { filter, many: false, options: Default::default() })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn bulk_writes_answer_each_write() {
    // MongoDB 8.0 and later run one bulkWrite command; 7.0 a request per collection and kind.
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    let items = namespace("bulk");
    let others = Namespace::new(items.database.clone(), "others");
    let existing = (1..=3).map(|id| rawdoc! { "_id": id, "n": id }).collect();
    client.insert_many(&items, existing, true, None).await.unwrap();

    let replace = ReplaceRequest {
        filter: rawdoc! { "_id": 5 },
        replacement: rawdoc! { "x": 1 },
        upsert: true,
        options: Default::default(),
    };
    let writes = vec![
        Write::new(items.clone(), WriteModel::Insert(rawdoc! { "_id": 4 })),
        Write::new(items.clone(), WriteModel::Insert(rawdoc! { "_id": 1 })),
        Write::new(others.clone(), WriteModel::Insert(rawdoc! { "_id": 1 })),
        Write::new(items.clone(), WriteModel::Update(set(rawdoc! { "_id": 1 }, rawdoc! { "n": 10 }))),
        Write::new(items.clone(), WriteModel::Update(set(rawdoc! { "_id": 99 }, rawdoc! { "n": 10 }))),
        Write::new(others.clone(), WriteModel::Replace(replace)),
        Write::new(items.clone(), delete(rawdoc! { "_id": 3 })),
        Write::new(items.clone(), delete(rawdoc! { "_id": 98 })),
    ];
    let output = client.bulk_write(writes, false, None).await.unwrap();
    assert_eq!(output.error, None);
    assert_eq!(output.write_concern_error, None);
    let outcomes = output.outcomes;
    assert_eq!(outcomes[0], WriteOutcome::Inserted);
    let WriteOutcome::Failed(refused) = &outcomes[1] else { panic!("{:?}", outcomes[1]) };
    let ErrorKind::DuplicateKey { index, index_name, .. } = &refused.kind else { panic!("{refused:?}") };
    assert_eq!((*index, index_name.as_deref()), (Some(1), Some("_id_")));
    assert_eq!(refused.operation, Some("bulk_write"));
    assert_eq!(outcomes[2], WriteOutcome::Inserted);
    let updated = |matched_count, upserted_id| {
        WriteOutcome::Updated(UpdateOutput { matched_count, modified_count: matched_count, upserted_id })
    };
    assert_eq!(outcomes[3], updated(1, None));
    assert_eq!(outcomes[4], updated(0, None));
    assert_eq!(outcomes[5], updated(0, Some(RawBson::Int32(5))));
    assert_eq!(outcomes[6], WriteOutcome::Deleted(1));
    assert_eq!(outcomes[7], WriteOutcome::Deleted(0));
    assert_eq!(client.count_documents(&items, count_all(), None).await.unwrap(), 3);
    assert_eq!(client.count_documents(&others, count_all(), None).await.unwrap(), 2);

    // In order, the writes after a refused one are not sent.
    let writes = vec![
        Write::new(items.clone(), WriteModel::Insert(rawdoc! { "_id": 6 })),
        Write::new(items.clone(), WriteModel::Insert(rawdoc! { "_id": 6 })),
        Write::new(items.clone(), delete(rawdoc! { "_id": 6 })),
    ];
    let outcomes = client.bulk_write(writes, true, None).await.unwrap().outcomes;
    assert_eq!(outcomes[0], WriteOutcome::Inserted);
    assert!(
        matches!(&outcomes[1], WriteOutcome::Failed(error) if matches!(error.kind, ErrorKind::DuplicateKey { index: Some(1), .. }))
    );
    assert_eq!(outcomes[2], WriteOutcome::NotSent);
    assert_eq!(client.count_documents(&items, count_all(), None).await.unwrap(), 4);

    // Invalid writes are refused before anything is sent.
    let mut request = set(rawdoc! {}, rawdoc! {});
    request.update = Update::Document(rawdoc! { "n": 1 });
    let error =
        client.bulk_write(vec![Write::new(items.clone(), WriteModel::Update(request))], false, None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument, "{error:?}");
    assert_eq!(client.bulk_write(Vec::new(), false, None).await.unwrap_err().kind, ErrorKind::InvalidArgument);

    // In a transaction, the writes are the transaction's.
    if topology().as_deref() != Some("standalone") {
        let session = client.start_session(SessionOptions::default()).await.unwrap();
        session.start_transaction(TransactionOptions::default()).await.unwrap();
        let writes = vec![
            Write::new(items.clone(), WriteModel::Insert(rawdoc! { "_id": 7 })),
            Write::new(others.clone(), delete(rawdoc! { "_id": 1 })),
        ];
        let outcomes = client.bulk_write(writes, false, Some(&session)).await.unwrap().outcomes;
        assert_eq!(outcomes, [WriteOutcome::Inserted, WriteOutcome::Deleted(1)]);
        client.abort_transaction(&session).await.unwrap();
        assert_eq!(client.count_documents(&items, count_all(), None).await.unwrap(), 4);
        assert_eq!(client.count_documents(&others, count_all(), None).await.unwrap(), 2);
    }
    // A call each (the transaction's too); the invalid ones were refused before any call.
    let calls = if topology().as_deref() == Some("standalone") { 2 } else { 3 };
    let metrics = client.metrics().snapshot();
    assert!(metrics.operations.iter().any(|(name, counters)| *name == "bulk_write" && counters.calls == calls));
    client.drop_database(&items.database).await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_server_version_is_asked_once() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    let version = client.server_version().await.expect("server_version");
    assert!(version >= ServerVersion::new(7, 0, 0), "bsonic supports MongoDB 7.0 and later, not {version}");
    // scripts/mongodb.py says which version it started (buildInfo's text, `8.0.38`).
    if let Ok(expected) = std::env::var("BSONIC_TEST_SERVER_VERSION") {
        assert_eq!(version.to_string(), expected);
    }
    // Later calls answer without a request.
    assert_eq!(client.server_version().await.expect("server_version"), version);
    let calls = client
        .metrics()
        .snapshot()
        .operations
        .iter()
        .find(|(name, _)| *name == "server_version")
        .map(|(_, metrics)| metrics.calls);
    assert_eq!(calls, Some(1));
    client.shutdown().await;
    let error = client.server_version().await.expect_err("a closed client refuses calls");
    assert_eq!(error.kind, ErrorKind::Shutdown);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn duplicate_keys_name_their_index() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    let namespace = namespace("duplicate");
    let index = IndexSpec { keys: rawdoc! { "email": 1 }, unique: Some(true), ..Default::default() };
    assert_eq!(client.create_indexes(&namespace, vec![index]).await.unwrap(), ["email_1"]);
    client.insert_one(&namespace, rawdoc! { "email": "ada@example.com" }, None).await.unwrap();
    client.insert_one(&namespace, rawdoc! { "_id": 2, "email": "grace@example.com" }, None).await.unwrap();

    let error = client.insert_one(&namespace, rawdoc! { "email": "ada@example.com" }, None).await.unwrap_err();
    assert_eq!(error.operation, Some("insert_one"));
    assert!(!error.message.contains("ada@example.com"), "{}", error.message);
    let ErrorKind::DuplicateKey { index_name, .. } = &error.kind else { panic!("{error:?}") };
    assert_eq!(index_name.as_deref(), Some("email_1"));
    assert_eq!(error.code, Some(11000));
    assert!(!error.is_retryable());

    // An update keeps the server's reply: the key pattern and the key are known.
    let update = UpdateRequest {
        filter: rawdoc! { "_id": 2 },
        update: Update::Document(rawdoc! { "$set": { "email": "ada@example.com" } }),
        many: false,
        upsert: false,
        array_filters: None,
        options: Default::default(),
    };
    let error = client.update(&namespace, update, None).await.unwrap_err();
    let ErrorKind::DuplicateKey { key_pattern, key_value, .. } = &error.kind else { panic!("{error:?}") };
    assert_eq!(key_pattern, &Some(rawdoc! { "email": 1 }));
    assert_eq!(key_value, &Some(rawdoc! { "email": "ada@example.com" }));

    let documents = vec![rawdoc! { "email": "new@example.com" }, rawdoc! { "email": "ada@example.com" }, rawdoc! {}];
    let error = client.insert_many(&namespace, documents, true, None).await.unwrap_err();
    let ErrorKind::BulkWrite { write_errors, inserted, .. } = &error.kind else { panic!("{error:?}") };
    assert_eq!(inserted, &[0]);
    assert_eq!(write_errors.len(), 1);
    assert!(matches!(write_errors[0].kind, ErrorKind::DuplicateKey { index: Some(1), .. }));

    let page = client.list_indexes(&namespace).await.unwrap();
    assert_eq!(page.batch.documents().unwrap().into_iter().count(), 2);
    client.drop_index(&namespace, "email_1").await.unwrap();
    client.drop_database(&namespace.database).await.unwrap();
    let missing = client.list_indexes(&namespace).await.unwrap();
    assert_eq!(missing.batch.documents().unwrap().into_iter().count(), 0, "a missing collection has no indexes");
}

/// `failCommand` is one fail point per server: the tests that configure it take turns.
static FAIL_POINT: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// A client whose `appName` scopes fail points to its own commands (other tests' commands run
/// meanwhile).
async fn fail_point_client(uri: String, test: &str, timeout: Option<f64>) -> (Client, String) {
    let app_name = format!("bsonic-rs-{test}");
    let config = ClientConfig { uri, app_name: Some(app_name.clone()), timeout, ..Default::default() };
    (client(config).await, app_name)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn server_errors_are_classified() {
    let Some(uri) = uri() else { return };
    let _turn = FAIL_POINT.lock().await;
    let (client, app_name) = fail_point_client(uri, "errors", None).await;
    let namespace = namespace("errors");
    client.insert_one(&namespace, rawdoc! { "n": 1 }, None).await.unwrap();

    let request = FindRequest { filter: rawdoc! { "$where": { "$bogus": 1 } }, ..Default::default() };
    let error = client.find(&namespace, request, None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::Command, "{error:?}");
    assert!(error.code.is_some());

    // A time limit on the server.
    let command = rawdoc! {
        "configureFailPoint": "failCommand",
        "mode": { "times": 1 },
        "data": { "failCommands": ["find"], "errorCode": 50, "appName": app_name.as_str() },
    };
    client.command("admin", command, None).await.expect("fail points need enableTestCommands");
    let error = client.find(&namespace, FindRequest::default(), None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::Timeout, "{error:?}");

    // A network error that the driver retried once and failed again.
    let command = rawdoc! {
        "configureFailPoint": "failCommand",
        "mode": { "times": 2 },
        "data": { "failCommands": ["count", "aggregate"], "closeConnection": true, "appName": app_name.as_str() },
    };
    client.command("admin", command, None).await.unwrap();
    let error = client.count_documents(&namespace, CountRequest::default(), None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::Network, "{error:?}");
    assert!(error.is_retryable());
    assert_eq!(client.count_documents(&namespace, CountRequest::default(), None).await.unwrap(), 1);

    let update = UpdateRequest {
        filter: rawdoc! {},
        update: Update::Document(rawdoc! { "$set": { "a": 1 }, "role": "admin" }),
        many: false,
        upsert: false,
        array_filters: None,
        options: Default::default(),
    };
    let error = client.update(&namespace, update, None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument);
    assert_eq!(error.operation, Some("update_one"));
    client.drop_database(&namespace.database).await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_client_timeout_limits_each_operation() {
    let Some(uri) = uri() else { return };
    let _turn = FAIL_POINT.lock().await;
    let (setup, app_name) = fail_point_client(uri.clone(), "timeout", None).await;
    let namespace = namespace("timeout");
    setup.insert_one(&namespace, rawdoc! { "n": 1 }, None).await.unwrap();
    // The next fail point (or turning this one off) waits for the blocked command: block briefly.
    let command = rawdoc! {
        "configureFailPoint": "failCommand",
        "mode": { "times": 1 },
        "data": {
            "failCommands": ["find"],
            "blockConnection": true,
            "blockTimeMS": 2_000,
            "appName": app_name.as_str(),
        },
    };
    setup.command("admin", command, None).await.unwrap();
    let (client, _) = fail_point_client(uri, "timeout", Some(0.25)).await;
    let started = std::time::Instant::now();
    let error = client.find(&namespace, FindRequest::default(), None).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::Timeout, "{error:?}");
    assert!(error.message.contains("timeout (0.25 s)"), "{}", error.message);
    assert!(started.elapsed() < Duration::from_millis(1_800), "before the server answers");
    setup.drop_database(&namespace.database).await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn events_enabled_at_connect_include_the_first_discovery() {
    let Some(uri) = uri() else { return };
    let client = Client::connect_with_events(ClientConfig { uri, ..Default::default() }, &[EventKind::ServerChanged])
        .await
        .expect("connect");
    client.ping().await.expect("ping");
    // A server becomes known (it was `Unknown`) once, while the client starts: the event of
    // the first server to answer is recorded, however soon after connect() it comes.
    let mut discovered = false;
    for _ in 0..50 {
        discovered = client.events().drain(100).iter().any(|event| {
            event.kind == EventKind::ServerChanged
                && event.fields.iter().any(|(name, value)| *name == "previous" && value == "Unknown")
        });
        if discovered {
            break;
        }
        client.events().wait(Duration::from_millis(100)).await;
    }
    assert!(discovered, "no server.changed event from Unknown");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unreachable_servers_fail_server_selection() {
    if uri().is_none() {
        return;
    }
    let config = ClientConfig {
        uri: "mongodb://127.0.0.1:1/".into(),
        server_selection_timeout: Some(0.3),
        ..Default::default()
    };
    let error = client(config).await.ping().await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::ServerSelection, "{error:?}");
    assert!(error.message.starts_with("no suitable server"), "{}", error.message);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn sessions_run_transactions() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri: uri.clone(), ..Default::default() }).await;
    let namespace = namespace("transactions");
    client.insert_one(&namespace, rawdoc! { "_id": 0 }, None).await.unwrap();

    let session = client.start_session(SessionOptions::default()).await.unwrap();
    assert!(!session.in_transaction());
    let started = session.start_transaction(TransactionOptions::default()).await;
    if topology().as_deref() == Some("standalone") {
        // The client knows what it talks to since the insert: refused before anything is sent.
        let error = started.unwrap_err();
        assert_eq!(error.kind, ErrorKind::UnsupportedTopology, "{error:?}");
        assert_eq!(error.code, Some(20));
        assert!(error.message.starts_with("transactions need a replica set"), "{}", error.message);
        assert!(!session.in_transaction());
        // A client that has not found out yet: refused as it starts, or as the server refuses.
        let fresh = self::client(ClientConfig { uri, ..Default::default() }).await;
        let session = fresh.start_session(SessionOptions::default()).await.unwrap();
        let refused = async {
            session.start_transaction(TransactionOptions::default()).await?;
            fresh.insert_one(&namespace, rawdoc! { "_id": 1 }, Some(&session)).await
        };
        let error = refused.await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::UnsupportedTopology, "{error:?}");
        assert_eq!(error.code, Some(20));
        client.drop_database(&namespace.database).await.unwrap();
        return;
    }
    started.unwrap();
    assert!(session.in_transaction());
    client.insert_one(&namespace, rawdoc! { "_id": 1 }, Some(&session)).await.unwrap();

    // The transaction sees its writes; nothing else does until the commit.
    assert_eq!(client.count_documents(&namespace, count_all(), Some(&session)).await.unwrap(), 2);
    assert_eq!(client.count_documents(&namespace, count_all(), None).await.unwrap(), 1);
    let documents = (2..7).map(|n| rawdoc! { "_id": n }).collect();
    client.insert_many(&namespace, documents, true, Some(&session)).await.unwrap();

    // A cursor of the session reads its batches in it.
    let request = FindRequest { sort: Some(rawdoc! { "_id": 1 }), batch_size: Some(2), ..Default::default() };
    let page = client.find(&namespace, request, Some(&session)).await.unwrap();
    let mut seen = page.batch.documents().unwrap().into_iter().count();
    let mut cursor = page.cursor.expect("more batches");
    while let Some(batch) = client.get_more(cursor.as_mut(), Some(&session)).await.unwrap() {
        seen += batch.documents().unwrap().into_iter().count();
    }
    assert_eq!(seen, 7);
    let error = client.get_more(cursor.as_mut(), None).await;
    assert!(matches!(error, Ok(None)), "an exhausted cursor has no more batches: {error:?}");

    client.abort_transaction(&session).await.unwrap();
    assert!(!session.in_transaction());
    assert_eq!(client.count_documents(&namespace, count_all(), None).await.unwrap(), 1, "aborted");

    let majority = WriteConcernConfig { w: Some(Acknowledgment::Name("majority".into())), ..Default::default() };
    let options = TransactionOptions {
        read_concern: Some("snapshot".into()),
        write_concern: Some(majority),
        max_commit_time: Some(Duration::from_secs(5)),
    };
    session.start_transaction(options).await.unwrap();
    client.update(&namespace, set(rawdoc! { "_id": 0 }, rawdoc! { "committed": true }), Some(&session)).await.unwrap();
    client.commit_transaction(&session).await.unwrap();
    assert!(!session.in_transaction());
    let request = FindRequest { filter: rawdoc! { "_id": 0 }, ..Default::default() };
    let found = client.find_one(&namespace, request, None).await.unwrap();
    assert_eq!(found, Some(rawdoc! { "_id": 0, "committed": true }));

    // Two transactions that write the same document: the second fails, and may be retried.
    let other = client.start_session(SessionOptions::default()).await.unwrap();
    session.start_transaction(TransactionOptions::default()).await.unwrap();
    other.start_transaction(TransactionOptions::default()).await.unwrap();
    client.update(&namespace, set(rawdoc! { "_id": 0 }, rawdoc! { "by": "first" }), Some(&session)).await.unwrap();
    let error = client
        .update(&namespace, set(rawdoc! { "_id": 0 }, rawdoc! { "by": "second" }), Some(&other))
        .await
        .unwrap_err();
    assert_eq!(error.code, Some(112), "{error:?}");
    assert!(error.has_label("TransientTransactionError"), "{error:?}");
    assert!(error.is_retryable());
    client.abort_transaction(&other).await.unwrap();

    // A transaction at a time; a session of one client only.
    let error = session.start_transaction(TransactionOptions::default()).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument, "{error:?}");
    let stranger = self::client(ClientConfig { uri, ..Default::default() }).await;
    let error = stranger.find_one(&namespace, FindRequest::default(), Some(&session)).await.unwrap_err();
    assert!(error.message.contains("another client"), "{}", error.message);

    // The writes of a transaction no one commits stay invisible; dropping its session aborts it.
    drop(session);
    let request = FindRequest { filter: rawdoc! { "_id": 0 }, ..Default::default() };
    let found = client.find_one(&namespace, request, None).await.unwrap();
    assert_eq!(found, Some(rawdoc! { "_id": 0, "committed": true }));
    client.drop_database(&namespace.database).await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_session_runs_one_operation_at_a_time_and_ends() {
    let Some(uri) = uri() else { return };
    let _turn = FAIL_POINT.lock().await;
    let (client, app_name) = fail_point_client(uri, "one-at-a-time", None).await;
    let namespace = namespace("one_at_a_time");
    client.insert_one(&namespace, rawdoc! { "_id": 0 }, None).await.unwrap();
    let session = client.start_session(SessionOptions::default()).await.unwrap();

    // Two operations at once in one session: the second is refused at once, the first runs. The
    // server holds the first one's command briefly: a server that answers before the first poll
    // of the operation ends would let it finish, and give its turn back, before the second starts.
    let command = rawdoc! {
        "configureFailPoint": "failCommand",
        "mode": { "times": 1 },
        "data": {
            "failCommands": ["aggregate"],
            "blockConnection": true,
            "blockTimeMS": 200,
            "appName": app_name.as_str(),
        },
    };
    client.command("admin", command, None).await.unwrap();
    let (first, second) = tokio::join!(
        client.count_documents(&namespace, count_all(), Some(&session)),
        client.count_documents(&namespace, count_all(), Some(&session)),
    );
    assert_eq!(first.unwrap(), 1);
    let error = second.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument, "{error:?}");
    assert!(error.message.starts_with("the session is in use by another operation"), "{}", error.message);
    // The turn is given back: the next operation runs.
    assert_eq!(client.count_documents(&namespace, count_all(), Some(&session)).await.unwrap(), 1);

    // A dropped operation gives its turn back too.
    let pending = client.count_documents(&namespace, count_all(), Some(&session));
    drop(pending);
    assert_eq!(client.count_documents(&namespace, count_all(), Some(&session)).await.unwrap(), 1);

    // Ended: later operations are refused; ending again does nothing.
    let clone = session.clone();
    client.end_session(&session).await.unwrap();
    assert!(clone.has_ended());
    let error = client.count_documents(&namespace, count_all(), Some(&clone)).await.unwrap_err();
    assert!(error.message.starts_with("the session has ended"), "{}", error.message);
    let error = clone.start_transaction(TransactionOptions::default()).await.unwrap_err();
    assert!(error.message.contains("the session has ended"), "{}", error.message);
    client.end_session(&clone).await.unwrap();

    // A snapshot session is not causally consistent.
    let options = SessionOptions { snapshot: Some(true), causal_consistency: Some(true), ..Default::default() };
    let error = client.start_session(options).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument);
    assert_eq!(error.operation, Some("start_session"));

    // A snapshot session reads at one point in time and refuses writes; a standalone server has
    // no snapshot reads.
    let options = SessionOptions { snapshot: Some(true), ..Default::default() };
    let snapshot = client.start_session(options).await;
    if topology().as_deref() == Some("standalone") {
        let error = match snapshot {
            Ok(session) => client.count_documents(&namespace, count_all(), Some(&session)).await.unwrap_err(),
            Err(error) => error,
        };
        assert_eq!(error.kind, ErrorKind::UnsupportedTopology, "{error:?}");
        assert!(error.message.starts_with("snapshot reads need a replica set"), "{}", error.message);
        assert_eq!(error.code, Some(123));
    } else {
        let snapshot = snapshot.unwrap();
        assert_eq!(client.count_documents(&namespace, count_all(), Some(&snapshot)).await.unwrap(), 1);
        let error = client.insert_one(&namespace, rawdoc! { "_id": 1 }, Some(&snapshot)).await.unwrap_err();
        assert_eq!(error.kind, ErrorKind::InvalidArgument, "{error:?}");
        assert!(error.message.starts_with("a snapshot session only reads"), "{}", error.message);
        client.end_session(&snapshot).await.unwrap();
    }
    client.drop_database(&namespace.database).await.unwrap();
}

/// The `(operationType, documentKey._id)` of the events of a change stream, read until `count`
/// came (or the stream ended).
async fn changes(client: &Client, stream: &mut dyn ChangeStreamPort, count: usize) -> Vec<(String, Option<i32>)> {
    let mut seen = Vec::new();
    for _ in 0..50 {
        let Some(batch) = client.next_changes(stream, None).await.expect("next_changes") else { break };
        for event in batch.batch.documents().unwrap() {
            let event = event.unwrap().as_document().unwrap();
            let kind = event.get_str("operationType").unwrap().to_owned();
            let id = event.get_document("documentKey").ok().and_then(|key| key.get_i32("_id").ok());
            seen.push((kind, id));
        }
        if seen.len() >= count {
            break;
        }
    }
    seen
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn change_streams_report_changes_resume_and_end() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    let namespace = namespace("change_streams");
    client.insert_one(&namespace, rawdoc! { "_id": 0 }, None).await.unwrap();
    let request = WatchRequest { max_await_time: Some(Duration::from_millis(100)), ..Default::default() };
    let opened = client.watch(WatchTarget::Collection(namespace.clone()), request.clone()).await;
    if topology().as_deref() == Some("standalone") {
        let error = opened.unwrap_err();
        assert_eq!(error.kind, ErrorKind::UnsupportedTopology, "{error:?}");
        assert_eq!(error.code, Some(40573));
        assert!(error.message.starts_with("change streams need a replica set"), "{}", error.message);
        client.drop_database(&namespace.database).await.unwrap();
        return;
    }
    let mut stream = opened.unwrap();
    // The first batch is the opening's: no events yet, and a token to resume from.
    let first = client.next_changes(stream.as_mut(), None).await.unwrap().unwrap();
    assert_eq!(first.batch.documents().unwrap().into_iter().count(), 0);
    let start = first.resume_token.clone().expect("a resume token");
    assert_eq!(stream.resume_token(), Some(start.clone()));

    client.insert_one(&namespace, rawdoc! { "_id": 1 }, None).await.unwrap();
    client.update(&namespace, set(rawdoc! { "_id": 1 }, rawdoc! { "x": 1 }), None).await.unwrap();
    let seen = changes(&client, stream.as_mut(), 2).await;
    assert_eq!(seen, [("insert".to_owned(), Some(1)), ("update".to_owned(), Some(1))]);
    assert_ne!(stream.resume_token(), Some(start.clone()));

    // From the token before them, another stream sees them again.
    let again = WatchRequest { start: Some(StartPoint::ResumeAfter(start)), ..request.clone() };
    let mut resumed = client.watch(WatchTarget::Collection(namespace.clone()), again).await.unwrap();
    assert_eq!(changes(&client, resumed.as_mut(), 2).await, seen);

    // A database's stream sees its collections; dropping the collection invalidates the
    // collection's stream, which then ends.
    let mut database = client.watch(WatchTarget::Database(namespace.database.clone()), request).await.unwrap();
    client.drop_collection(&namespace).await.unwrap();
    let ended = changes(&client, stream.as_mut(), 2).await;
    assert_eq!(ended.iter().map(|(kind, _)| kind.as_str()).collect::<Vec<_>>(), ["drop", "invalidate"]);
    assert!(stream.is_exhausted());
    assert!(client.next_changes(stream.as_mut(), None).await.unwrap().is_none());
    let dropped = changes(&client, database.as_mut(), 1).await;
    assert_eq!(dropped.first().map(|(kind, _)| kind.as_str()), Some("drop"));
    client.drop_database(&namespace.database).await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn concerns_replace_the_clients_and_sessions_refuse_read_concerns_they_cannot_read_with() {
    let Some(uri) = uri() else { return };
    let client = client(ClientConfig { uri, ..Default::default() }).await;
    let namespace = namespace("concerns");
    client.insert_one(&namespace, rawdoc! { "_id": 1 }, None).await.unwrap();

    // Checked before anything is sent.
    let invalid = Concerns { read_concern: Some("strong".into()), ..Concerns::default() };
    assert_eq!(client.with_concerns(&invalid).unwrap_err().kind, ErrorKind::InvalidArgument);

    // More members than the deployment has: the server says so, after it wrote (a replica set),
    // or before (a standalone server).
    let unsatisfiable = WriteConcernConfig { w: Some(Acknowledgment::Nodes(5)), journal: None, timeout: Some(1.0) };
    let strict = client.with_concerns(&Concerns { write_concern: Some(unsatisfiable), ..Concerns::default() }).unwrap();
    let error = strict.insert_one(&namespace, rawdoc! { "_id": 2 }, None).await.unwrap_err();
    if topology().as_deref() == Some("standalone") {
        assert_eq!((&error.kind, error.code), (&ErrorKind::Command, Some(2)), "{error:?}");
    } else {
        assert_eq!((&error.kind, error.code), (&ErrorKind::WriteConcern, Some(100)), "{error:?}");
    }
    // The client keeps its own.
    client.insert_one(&namespace, rawdoc! { "_id": 3 }, None).await.unwrap();

    // A snapshot session reads with "snapshot", whatever the level of the view (the driver would
    // keep "majority", and not read a snapshot).
    if topology().as_deref() != Some("standalone") {
        let majority =
            client.with_concerns(&Concerns { read_concern: Some("majority".into()), ..Concerns::default() }).unwrap();
        let options = SessionOptions { snapshot: Some(true), ..Default::default() };
        let snapshot = client.start_session(options).await.unwrap();
        for _ in 0..2 {
            // The second read is at the cluster time of the first.
            let found = majority.find_one(&namespace, FindRequest::default(), Some(&snapshot)).await.unwrap();
            assert!(found.is_some());
        }
        assert_eq!(majority.count_documents(&namespace, count_all(), Some(&snapshot)).await.unwrap(), 3);
        client.end_session(&snapshot).await.unwrap();
    }

    // A causally consistent session reads with "local", "majority" or "snapshot" only.
    let available =
        client.with_concerns(&Concerns { read_concern: Some("available".into()), ..Concerns::default() }).unwrap();
    let session = client.start_session(SessionOptions::default()).await.unwrap();
    let error = available.find_one(&namespace, FindRequest::default(), Some(&session)).await.unwrap_err();
    assert_eq!(error.kind, ErrorKind::InvalidArgument);
    assert!(error.message.contains("causally consistent session"), "{}", error.message);
    assert!(available.find_one(&namespace, FindRequest::default(), None).await.unwrap().is_some());
    client.end_session(&session).await.unwrap();
    client.drop_database(&namespace.database).await.unwrap();
}
