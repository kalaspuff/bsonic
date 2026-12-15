//! Classification of the driver's errors into bsonic's [`Error`].
//!
//! Nothing of the driver's error types leaves this module. Messages are bsonic's own where the
//! driver's would quote document values or the server's whole reply (the driver's `Display` does).

use bson::{RawBsonRef, RawDocument, RawDocumentBuf};
use mongodb::error::{
    Error as DriverError, ErrorKind as DriverErrorKind, IndexedWriteError, InsertManyError, WriteConcernError,
    WriteFailure,
};
use mongodb::options::{AuthMechanism, Credential};

use crate::error::{
    CHANGE_STREAMS_NEED_A_REPLICA_SET, DUPLICATE_KEY_CODES, Error, ErrorKind, ILLEGAL_OPERATION, NOT_A_REPLICA_SET,
};

/// Classifies a driver error.
pub fn classify(error: DriverError) -> Error {
    let mut labels: Vec<String> = error.labels().iter().cloned().collect();
    labels.sort_unstable();
    let response = error.server_response().cloned();
    let mut classified = match *error.kind {
        DriverErrorKind::InvalidArgument { message, .. } => Error::invalid_argument(message),
        DriverErrorKind::Authentication { message, .. } => {
            Error::new(ErrorKind::Authentication, authentication_failed(&message))
        }
        DriverErrorKind::BsonSerialization(error) => {
            Error::invalid_argument(format!("could not encode the request: {error}"))
        }
        DriverErrorKind::Bson(error) => Error::invalid_argument(format!("invalid BSON: {error}")),
        DriverErrorKind::BsonDeserialization(error) => {
            Error::new(ErrorKind::InvalidResponse, format!("could not read the server's reply: {error}"))
        }
        DriverErrorKind::InvalidResponse { message, .. } => {
            Error::new(ErrorKind::InvalidResponse, format!("invalid reply from the server: {message}"))
        }
        DriverErrorKind::Command(command) => {
            from_code(command.code, Some(command.code_name), command.message, None, response.as_deref())
        }
        DriverErrorKind::Write(WriteFailure::WriteError(write)) => {
            let details = write.details.as_ref().and_then(|details| RawDocumentBuf::try_from(details).ok());
            let write_kind = Some(ErrorKind::Write { index: None });
            let mut error = from_code(write.code, write.code_name, write.message, write_kind, response.as_deref());
            error.details = details;
            error
        }
        DriverErrorKind::Write(WriteFailure::WriteConcernError(concern)) => write_concern(concern),
        DriverErrorKind::InsertMany(failure) => insert_many(failure),
        DriverErrorKind::Io(error) => Error::new(ErrorKind::Network, format!("network error: {error}")),
        DriverErrorKind::ConnectionPoolCleared { message, .. } => {
            Error::new(ErrorKind::Network, format!("the connection pool was cleared: {message}"))
        }
        DriverErrorKind::DnsResolve { message, .. } => {
            Error::new(ErrorKind::Network, format!("could not resolve the host: {message}"))
        }
        DriverErrorKind::ServerSelection { message, .. } => Error::new(
            ErrorKind::ServerSelection,
            format!(
                "no suitable server was found within server_selection_timeout (is the server running and \
                 reachable, and the connection string right?): {message}"
            ),
        ),
        DriverErrorKind::InvalidTlsConfig { message, .. } => {
            Error::config(format!("invalid TLS configuration: {message}"))
        }
        DriverErrorKind::Transaction { message, .. } => Error::invalid_argument(message),
        DriverErrorKind::IncompatibleServer { message, .. } => {
            Error::new(ErrorKind::Other, format!("incompatible server: {message}"))
        }
        DriverErrorKind::Shutdown => Error::shutdown(),
        DriverErrorKind::SessionsNotSupported => {
            Error::new(ErrorKind::Other, "the deployment does not support sessions")
        }
        DriverErrorKind::Internal { message, .. } => {
            Error::new(ErrorKind::Other, format!("internal driver error: {message}"))
        }
        _ => Error::new(ErrorKind::Other, "unexpected driver error"),
    };
    if classified.labels.is_empty() {
        classified.labels = labels;
    } else {
        for label in labels {
            if !classified.labels.contains(&label) {
                classified.labels.push(label);
            }
        }
    }
    classified
}

/// The message of an authentication the server refused, with what to check.
fn authentication_failed(message: &str) -> String {
    let hint = if message.contains("without any SCRAM-SHA-256 credentials") {
        // The driver asks the server for the mechanisms of the user of that name in admin,
        // whatever database holds the user: MongoDB 9.0 answers both SCRAM mechanisms for a name
        // it does not know (7.0 and 8.0 none, and the driver then takes SCRAM-SHA-1), and the
        // driver picks SCRAM-SHA-256.
        ": the user has SCRAM-SHA-1 credentials only; set authMechanism=SCRAM-SHA-1 in the connection string, or \
         give the user SCRAM-SHA-256 credentials (without authMechanism, the driver asks admin for the \
         mechanisms of a user of another database, which MongoDB 9.0 answers with SCRAM-SHA-256 too)"
    } else if message.starts_with("SCRAM failure") && message.contains("Authentication failed") {
        ": check the user name, its password and the database that holds the user (authSource in the connection \
         string or auth_source=; admin for a username= without either)"
    } else if message.starts_with("MONGODB-X509 failure") && message.contains("Authentication failed") {
        ": check that a user of $external is named as the subject of the client certificate (tlsCertificateKeyFile)"
    } else {
        ""
    };
    format!("authentication failed: {}{hint}", message.trim_end_matches('.'))
}

/// A configuration error from parsing a connection string, without the password in it.
pub fn configuration(error: DriverError, uri: &str) -> Error {
    let message = match *error.kind {
        DriverErrorKind::InvalidArgument { message, .. } => message,
        _ => return classify(error),
    };
    if let Some(unsupported) = unsupported(&message) {
        return Error::config(format!("invalid connection string: {unsupported}"));
    }
    if has_option(uri, "tlsAllowInvalidHostnames") {
        // The driver's TLS (rustls) has no such option, and its message suggests
        // tlsAllowInvalidCertificates, which turns off every check of the certificate.
        return Error::config(
            "invalid connection string: tlsAllowInvalidHostnames is not supported (bsonic checks that the server's \
             certificate names the host it connects to): give the server a certificate that names the host of the \
             connection string, or, for a test deployment only, tlsInsecure=true",
        );
    }
    if has_option(uri, "tlsDisableOCSPEndpointCheck") {
        return Error::config(
            "invalid connection string: tlsDisableOCSPEndpointCheck is not supported (bsonic's TLS contacts no OCSP \
             endpoint): leave it out",
        );
    }
    let message = match password(uri) {
        Some(password) if !password.is_empty() => message.replace(password, "***"),
        _ => message,
    };
    Error::config(format!("invalid connection string: {message}"))
}

/// What the connection string asks for that bsonic is built without, and what to do instead, for
/// a message of the driver's that names the Cargo feature it would need (which an application
/// cannot act on).
fn unsupported(message: &str) -> Option<&'static str> {
    const UNSUPPORTED: [(&str, &str); 5] = [
        (
            "MONGODB-AWS",
            "authMechanism=MONGODB-AWS is not supported (bsonic is built without AWS authentication): use \
             SCRAM-SHA-256 or MONGODB-X509",
        ),
        (
            "GSSAPI",
            "authMechanism=GSSAPI (Kerberos) is not supported (bsonic is built without it): use SCRAM-SHA-256 or \
             MONGODB-X509",
        ),
        (
            "socks5-proxy",
            "proxyHost, proxyPort, proxyUsername and proxyPassword are not supported (bsonic is built without \
             SOCKS5 proxies): connect to the servers directly, or through a tunnel the hosts point to",
        ),
        (
            "cert-key-password",
            "tlsCertificateKeyFilePassword is not supported (bsonic is built without encrypted client keys): give \
             tlsCertificateKeyFile a file whose private key is not encrypted",
        ),
        ("compression feature flag", "bsonic supports the compressors snappy and zlib (compressors=snappy,zlib)"),
    ];
    let (_, text) = UNSUPPORTED.into_iter().find(|(needle, _)| message.contains(needle))?;
    message.contains("feature").then_some(text)
}

/// Refuses a credential that would fail each handshake with a message that does not say why:
/// `MONGODB-OIDC` in Azure and GCP environments, which bsonic is built without (the driver's
/// message names a Cargo feature), and `MONGODB-X509` with a user named, in the connection string
/// or as `username=`.
///
/// The driver (mongodb 3.10 and 3.11, `client/auth/x509.rs`) sends that user to the server's
/// `authenticate` as `username`, a field the server refuses (40415, "BSON field
/// 'authenticate.username' is an unknown field"; it takes `user`), and reports that as
/// "Authentication failed". Leaving the user out instead would authenticate a client that names
/// one user as the certificate's subject, without the server's check that the two match: it is
/// refused, with what to change.
pub fn check_credential(credential: Option<&Credential>) -> Result<(), Error> {
    let Some(credential) = credential else {
        return Ok(());
    };
    if credential.mechanism == Some(AuthMechanism::MongoDbX509) && credential.username.is_some() {
        return Err(Error::config(
            "invalid connection string: authMechanism=MONGODB-X509 with a user named (in the connection string or \
             as username=) is not supported (bsonic's driver sends the user in a field the server refuses): leave \
             the user out, and the server authenticates the client as the subject of its certificate \
             (tlsCertificateKeyFile)",
        ));
    }
    if credential.mechanism != Some(AuthMechanism::MongoDbOidc) {
        return Ok(());
    }
    let environment =
        credential.mechanism_properties.as_ref().and_then(|properties| properties.get_str("ENVIRONMENT").ok());
    match environment {
        Some(environment @ ("azure" | "gcp")) => Err(Error::config(format!(
            "invalid connection string: authMechanism=MONGODB-OIDC with ENVIRONMENT:{environment} is not supported \
             (bsonic is built without Azure and GCP OIDC): use SCRAM-SHA-256 or MONGODB-X509, or ENVIRONMENT:k8s on \
             Kubernetes"
        ))),
        _ => Ok(()),
    }
}

/// Whether the options of a connection string include `name` (MongoDB's option names are
/// case-insensitive).
fn has_option(uri: &str, name: &str) -> bool {
    let query = uri.split_once('?').map_or("", |(_, query)| query);
    let query = query.split_once('#').map_or(query, |(query, _)| query);
    query.split('&').any(|option| option.split_once('=').map_or(option, |(key, _)| key).eq_ignore_ascii_case(name))
}

/// The password in the user information of a connection string.
fn password(uri: &str) -> Option<&str> {
    let (_, rest) = uri.split_once("://")?;
    let at = rest.rfind('@')?;
    rest[..at].split_once(':').map(|(_, password)| password)
}

/// An error with a server code: a duplicate key, a time limit, an authentication failure, or
/// else `write` (a [`ErrorKind::Write`] with the position of the document in a batch of writes)
/// or a command error.
fn from_code(
    code: i32,
    code_name: Option<String>,
    message: String,
    write: Option<ErrorKind>,
    response: Option<&RawDocument>,
) -> Error {
    let index = match write {
        Some(ErrorKind::Write { index }) => index,
        _ => None,
    };
    if code == ILLEGAL_OPERATION && refuses_transaction_numbers(&message) {
        return Error::standalone("transactions");
    }
    if code == CHANGE_STREAMS_NEED_A_REPLICA_SET {
        return Error::standalone_change_streams();
    }
    if code == NOT_A_REPLICA_SET && message.contains("readConcern: snapshot") {
        return Error::standalone_snapshot();
    }
    if DUPLICATE_KEY_CODES.contains(&code) {
        let (key_pattern, key_value) = response.map(|response| duplicate_details(response, index)).unwrap_or_default();
        return Error::duplicate_key(index, index_name(&message), key_pattern, key_value).with_code(code, code_name);
    }
    let mut error = Error::server(code, code_name, message);
    if let (ErrorKind::Command, Some(write)) = (&error.kind, write) {
        error.kind = write;
    }
    error
}

/// Whether a code 20 (`IllegalOperation`) message is a standalone server's refusal of a
/// transaction number: "Transaction numbers are only allowed on a replica set member or mongos",
/// which the driver rewrites to a hint about retryable writes once the operation has run on a
/// connection (bsonic sends transaction numbers to a standalone server only in a transaction).
fn refuses_transaction_numbers(message: &str) -> bool {
    message.starts_with("Transaction numbers are only allowed on a replica set member")
        || message.starts_with("This MongoDB deployment does not support retryable writes")
}

/// The index name in the server's message of a duplicate key error
/// (`E11000 duplicate key error collection: app.users index: email_1 dup key: { ... }`).
fn index_name(message: &str) -> Option<String> {
    let start = message.find(" index: ")? + " index: ".len();
    let end = message[start..].find(" dup key:").map_or(message.len(), |end| start + end);
    let name = message[start..end].trim();
    (!name.is_empty()).then(|| name.to_owned())
}

/// The key pattern and key of a duplicate key error, from the server's reply: the write error at
/// `index` (or the only one), or the reply itself (commands such as `findAndModify`).
fn duplicate_details(response: &RawDocument, index: Option<usize>) -> (Option<RawDocumentBuf>, Option<RawDocumentBuf>) {
    let write_error = response.get_array("writeErrors").ok().and_then(|errors| {
        errors.into_iter().filter_map(|error| error.ok()?.as_document()).find(|error| {
            index.is_none()
                || error.get("index").ok().flatten().and_then(|position| match position {
                    RawBsonRef::Int32(position) => usize::try_from(position).ok(),
                    RawBsonRef::Int64(position) => usize::try_from(position).ok(),
                    _ => None,
                }) == index
        })
    });
    let source = write_error.unwrap_or(response);
    let document = |key: &str| source.get_document(key).ok().map(ToOwned::to_owned);
    (document("keyPattern"), document("keyValue"))
}

fn write_concern(concern: WriteConcernError) -> Error {
    let details = concern.details.as_ref().and_then(|details| RawDocumentBuf::try_from(details).ok());
    let message = if concern.message.is_empty() {
        "the write was not acknowledged as the write concern asks".to_owned()
    } else {
        format!("the write was not acknowledged as the write concern asks: {}", concern.message)
    };
    let mut error = Error::new(ErrorKind::WriteConcern, message).with_code(concern.code, Some(concern.code_name));
    error.details = details;
    error
}

/// A write of a bulk write that the server refused, with its position in the bulk write. The
/// driver keeps no key pattern or key of a duplicate key, only the index's name in the message.
pub fn bulk_write_error(index: usize, write: mongodb::error::WriteError) -> Error {
    let details = write.details.as_ref().and_then(|details| RawDocumentBuf::try_from(details).ok());
    let write_kind = Some(ErrorKind::Write { index: Some(index) });
    let mut error = from_code(write.code, write.code_name, write.message, write_kind, None);
    error.details = details;
    error
}

/// A write concern error of a bulk write.
pub fn bulk_write_concern_error(concern: WriteConcernError) -> Error {
    write_concern(concern)
}

fn indexed_write_error(write: IndexedWriteError) -> Error {
    let details = write.details.as_ref().and_then(|details| RawDocumentBuf::try_from(details).ok());
    let write_kind = Some(ErrorKind::Write { index: Some(write.index) });
    let mut error = from_code(write.code, write.code_name, write.message, write_kind, None);
    error.details = details;
    error
}

/// The errors of an `insert_many`. The driver does not keep the server's replies of the batches,
/// so duplicate keys name their index (from the server's message) but not the key pattern.
fn insert_many(failure: InsertManyError) -> Error {
    let write_errors: Vec<Error> =
        failure.write_errors.unwrap_or_default().into_iter().map(indexed_write_error).collect();
    Error::inserts_refused(write_errors, failure.write_concern_error.map(write_concern))
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    #[test]
    fn features_bsonic_is_built_without_are_named_as_options() {
        for (driver, expected) in [
            ("MONGODB-AWS auth is only supported with the aws-auth feature flag and the tokio runtime", "MONGODB-AWS"),
            ("GSSAPI auth is only supported with the gssapi-auth feature flag", "GSSAPI"),
            ("cannot specify proxyhost if socks5-proxy feature is not enabled", "proxyHost"),
            (
                "the cert-key-password feature must be enabled to specify tlsCertificateKeyFilePassword in the URI",
                "tlsCertificateKeyFilePassword",
            ),
            ("Enable the zstd-compression feature flag to use zstd compression", "snappy and zlib"),
        ] {
            let text = unsupported(driver).expect(driver);
            assert!(text.contains(expected) && !text.contains("feature"), "{text}");
        }
        // Other messages that name a mechanism keep the driver's words.
        assert_eq!(unsupported("GSSAPI requires a username"), None);
    }

    #[tokio::test]
    async fn oidc_in_environments_bsonic_is_built_without_is_refused() {
        let parse = |uri: &'static str| async move { mongodb::options::ClientOptions::parse(uri).await.unwrap() };
        for environment in ["azure", "gcp"] {
            let uri = if environment == "azure" {
                "mongodb://127.0.0.1/?authMechanism=MONGODB-OIDC&authMechanismProperties=ENVIRONMENT:azure,TOKEN_RESOURCE:x"
            } else {
                "mongodb://127.0.0.1/?authMechanism=MONGODB-OIDC&authMechanismProperties=ENVIRONMENT:gcp,TOKEN_RESOURCE:x"
            };
            let options = parse(uri).await;
            let error = check_credential(options.credential.as_ref()).unwrap_err();
            assert_eq!(error.kind, ErrorKind::Configuration);
            let message = error.to_string();
            assert!(message.contains(&format!("ENVIRONMENT:{environment} is not supported")), "{message}");
            assert!(!message.contains("feature"), "{message}");
        }
        for uri in [
            "mongodb://127.0.0.1/?authMechanism=MONGODB-OIDC&authMechanismProperties=ENVIRONMENT:k8s",
            "mongodb://user:pass@127.0.0.1/?authMechanism=SCRAM-SHA-256",
            "mongodb://127.0.0.1/",
        ] {
            check_credential(parse(uri).await.credential.as_ref()).unwrap();
        }
    }

    #[tokio::test]
    async fn x509_with_a_user_named_is_refused() {
        // The driver would send the user as `username`, which every server refuses as an unknown
        // field of `authenticate`, and report "Authentication failed".
        let parse = |uri: &'static str| async move { mongodb::options::ClientOptions::parse(uri).await.unwrap() };
        let subject = "CN%3Dclient%2COU%3Dclients%2CO%3Dexample";
        let named = format!("mongodb://{subject}@127.0.0.1/?authMechanism=MONGODB-X509&tls=true");
        let options = mongodb::options::ClientOptions::parse(&named).await.unwrap();
        let mut keyword = parse("mongodb://127.0.0.1/?authMechanism=MONGODB-X509&tls=true").await.credential.unwrap();
        keyword.username = Some("CN=client,OU=clients,O=example".to_owned());
        for credential in [options.credential.as_ref().unwrap(), &keyword] {
            let error = check_credential(Some(credential)).unwrap_err();
            assert_eq!(error.kind, ErrorKind::Configuration);
            let message = error.to_string();
            assert!(message.contains("MONGODB-X509 with a user named"), "{message}");
            assert!(message.contains("leave the user out"), "{message}");
            assert!(!message.contains("CN=client"), "{message}");
        }
        // Without a user, the server takes it from the certificate.
        check_credential(parse("mongodb://127.0.0.1/?authMechanism=MONGODB-X509&tls=true").await.credential.as_ref())
            .unwrap();
    }

    #[test]
    fn standalone_refusals_of_transactions_say_why() {
        for message in [
            "Transaction numbers are only allowed on a replica set member or mongos",
            "This MongoDB deployment does not support retryable writes. Please add retryWrites=false to your connection string.",
        ] {
            let error = from_code(20, Some("IllegalOperation".into()), message.into(), None, None);
            assert_eq!(error.kind, ErrorKind::UnsupportedTopology);
            assert_eq!(error.code, Some(20));
            assert!(
                error.message.starts_with("transactions need a replica set or a sharded cluster"),
                "{}",
                error.message
            );
        }
        let other = from_code(20, Some("IllegalOperation".into()), "something else".into(), None, None);
        assert_eq!(other.kind, ErrorKind::Command);
        let message = "node needs to be a replica set member to use readConcern: snapshot";
        let snapshot = from_code(123, Some("NotAReplicaSet".into()), message.into(), None, None);
        assert_eq!(snapshot.kind, ErrorKind::UnsupportedTopology);
        assert_eq!((snapshot.code, snapshot.code_name.as_deref()), (Some(123), Some("NotAReplicaSet")));
        assert!(snapshot.message.starts_with("snapshot reads need a replica set"), "{}", snapshot.message);
        let message = "The $changeStream stage is only supported on replica sets";
        let streams = from_code(40573, Some("Location40573".into()), message.into(), None, None);
        assert_eq!(streams.kind, ErrorKind::UnsupportedTopology);
        assert_eq!(streams.code, Some(40573));
        assert!(streams.message.starts_with("change streams need a replica set"), "{}", streams.message);
    }

    #[test]
    fn index_names_are_read_from_duplicate_key_messages() {
        let message = r#"E11000 duplicate key error collection: app.users index: email_1 dup key: { email: "a@b.c" }"#;
        assert_eq!(index_name(message).as_deref(), Some("email_1"));
        assert_eq!(index_name("E11000 duplicate key error").as_deref(), None);
    }

    #[test]
    fn duplicate_key_messages_name_the_index_and_fields_but_not_the_key() {
        let response = rawdoc! {
            "ok": 1,
            "writeErrors": [{
                "index": 0,
                "code": 11000,
                "errmsg": r#"E11000 duplicate key error collection: app.users index: email_1 dup key: { email: "a@b.c" }"#,
                "keyPattern": { "email": 1 },
                "keyValue": { "email": "a@b.c" },
            }],
        };
        let message = r#"E11000 duplicate key error collection: app.users index: email_1 dup key: { email: "a@b.c" }"#;
        let error = from_code(11000, Some("DuplicateKey".into()), message.into(), None, Some(&response));
        assert_eq!(
            error.message,
            "duplicate key in unique index \"email_1\" on email: a document with the same key exists already"
        );
        assert!(!error.message.contains("a@b.c"));
        let ErrorKind::DuplicateKey { index_name, key_pattern, key_value, .. } = &error.kind else {
            panic!("{error:?}")
        };
        assert_eq!(index_name.as_deref(), Some("email_1"));
        assert_eq!(key_pattern, &Some(rawdoc! { "email": 1 }));
        assert_eq!(key_value, &Some(rawdoc! { "email": "a@b.c" }));
        assert_eq!(error.code_name.as_deref(), Some("DuplicateKey"));
    }

    #[test]
    fn codes_choose_the_kind() {
        let kind = |code| from_code(code, None, "refused".into(), None, None).into_info().kind;
        assert_eq!(kind(50), ErrorKind::Timeout);
        assert_eq!(kind(18), ErrorKind::Authentication);
        assert_eq!(kind(2), ErrorKind::Command);
        let write = Some(ErrorKind::Write { index: Some(3) });
        assert_eq!(from_code(121, None, "invalid".into(), write, None).kind, ErrorKind::Write { index: Some(3) });
    }

    #[tokio::test]
    async fn tls_options_rustls_lacks_are_refused_by_name() {
        for uri in [
            "mongodb://127.0.0.1/?tls=true&tlsAllowInvalidHostnames=true",
            "mongodb://127.0.0.1/?TLSALLOWINVALIDHOSTNAMES=false&tls=true",
        ] {
            let error = mongodb::options::ClientOptions::parse(uri).await.unwrap_err();
            let message = configuration(error, uri).to_string();
            assert!(message.contains("tlsAllowInvalidHostnames is not supported"), "{message}");
            assert!(!message.contains("tlsallowinvalidcertificates"), "{message}");
        }
        let uri = "mongodb://127.0.0.1/?tls=true&tlsDisableOCSPEndpointCheck=true";
        let error = mongodb::options::ClientOptions::parse(uri).await.unwrap_err();
        assert!(configuration(error, uri).to_string().contains("tlsDisableOCSPEndpointCheck is not supported"));
        assert!(!has_option("mongodb://h/?tlsAllowInvalidHostnamesX=1", "tlsAllowInvalidHostnames"));
        assert!(!has_option("mongodb://h/#tlsAllowInvalidHostnames", "tlsAllowInvalidHostnames"));
    }

    #[test]
    fn refused_authentications_say_what_to_check() {
        let sha1 = "SCRAM failure: Unable to use SCRAM-SHA-256 based authentication for user without any SCRAM-SHA-256 \
             credentials registered";
        assert!(authentication_failed(sha1).contains("set authMechanism=SCRAM-SHA-1 in the connection string"));
        let scram = authentication_failed("SCRAM failure: Authentication failed.");
        assert!(scram.starts_with("authentication failed: SCRAM failure: Authentication failed: check the user name"));
        assert!(authentication_failed("MONGODB-X509 failure: Authentication failed").contains("subject of the client"));
        assert_eq!(authentication_failed("no credential"), "authentication failed: no credential");
    }

    #[test]
    fn passwords_are_left_out_of_connection_string_errors() {
        assert_eq!(password("mongodb://ada:secret@localhost/"), Some("secret"));
        assert_eq!(password("mongodb://localhost/"), None);
        let message = "bad port in ada:secret@x:y";
        let redacted = message.replace(password("mongodb://ada:secret@x:y").unwrap(), "***");
        assert_eq!(redacted, "bad port in ada:***@x:y");
    }
}
