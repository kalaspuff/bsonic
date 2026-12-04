//! The core on a real MongoDB deployment (`BSONIC_TEST_URI`, which `scripts/mongodb.py run` sets).
//!
//! ```sh
//! python scripts/mongodb.py run --topology replset -- cargo test -p bsonic-core --test driver
//! ```
//!
//! Without `BSONIC_TEST_URI` every test passes without doing anything.

use std::time::Duration;

use bsonic_core::backend::{CountRequest, FindRequest, IndexSpec, ReplaceRequest, Update, UpdateRequest};
use bsonic_core::bson::{RawBson, RawDocumentBuf, rawdoc};
use bsonic_core::config::{Acknowledgment, WriteConcernConfig};
use bsonic_core::events::EventKind;
use bsonic_core::{Client, ClientConfig, ErrorKind, Namespace, ServerVersion, SessionOptions, TransactionOptions};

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
    session.start_transaction(TransactionOptions::default()).await.unwrap();
    assert!(session.in_transaction());
    let inserted = client.insert_one(&namespace, rawdoc! { "_id": 1 }, Some(&session)).await;
    if topology().as_deref() == Some("standalone") {
        let error = inserted.unwrap_err();
        assert_eq!(error.code, Some(20), "a standalone server has no transactions: {error:?}");
        client.drop_database(&namespace.database).await.unwrap();
        return;
    }
    inserted.unwrap();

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
