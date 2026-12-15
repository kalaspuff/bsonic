//! The backend on the official MongoDB driver (the `mongodb` crate): connection strings, SRV,
//! TLS, authentication, server selection, connection pools, retryable reads and writes.
//!
//! Requests reach the driver as raw BSON where its API takes it (documents to insert and
//! replacements), and cursors hand over the server's replies without copying
//! (`RawBatchCursor`, `SessionRawBatchCursor`). Filters, updates and pipelines go through the
//! driver's `Document`. Sessions are the driver's `ClientSession`s.

mod change_stream;
mod errors;

use std::any::Any;
use std::str::FromStr;
use std::sync::Arc;
use std::sync::atomic::{AtomicU8, Ordering};

use async_trait::async_trait;
use bson::{Document, RawArray, RawArrayBuf, RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr};
use futures_util::StreamExt;
use mongodb::event::EventHandler;
use mongodb::event::cmap::{CmapEvent, ConnectionCheckoutFailedReason};
use mongodb::event::sdam::{SdamEvent, TopologyDescription, TopologyType};
use mongodb::options::ServerAddress;
use mongodb::options::{
    Acknowledgment as DriverAcknowledgment, AggregateOptions, AuthMechanism, BulkWriteOptions, ClientOptions,
    Collation, CollectionOptions, Compressor, CountOptions, Credential, DatabaseOptions, DeleteManyModel,
    DeleteOneModel, DeleteOptions, DistinctOptions, FindOneAndDeleteOptions, FindOneAndReplaceOptions,
    FindOneAndUpdateOptions, FindOneOptions, FindOptions, Hint as DriverHint, IndexOptions, InsertOneModel,
    ReadConcern, ReadPreference, ReadPreferenceOptions, ReplaceOneModel, ReplaceOptions, ReturnDocument,
    SelectionCriteria, SessionOptions as DriverSessionOptions, Tls, TransactionOptions as DriverTransactionOptions,
    UpdateManyModel, UpdateModifications, UpdateOneModel, UpdateOptions, WriteConcern, WriteModel as DriverWriteModel,
};
use mongodb::raw_batch_cursor::{RawBatch, RawBatchCursor, SessionRawBatchCursor};
use mongodb::results::VerboseBulkWriteResult;
use mongodb::{ClientSession, Collection, IndexModel};
use mongodb::{ServerInfo, ServerType};
use parking_lot::{Mutex, RwLock};

use super::{
    AggregateRequest, Backend, Batch, BatchSource, BulkWriteOutput, ChangeStreamPort, CountRequest, CursorPage,
    CursorPort, DeleteRequest, DistinctRequest, FindAndModifyRequest, FindRequest, Hint, IndexSpec, Modification,
    Namespace, QueryOptions, ReplaceRequest, ServerVersion, SessionOptions, SessionPort, TransactionOptions, Update,
    UpdateOutput, UpdateRequest, WatchRequest, WatchTarget, Write, WriteModel, WriteOutcome, bulk,
};
use crate::config::{Acknowledgment, ClientConfig, Concerns, ReadPreferenceConfig, WriteConcernConfig, duration};
use crate::error::{Error, ErrorKind, Result};
use crate::events::{Event, EventBus, EventKind};
use crate::metrics::{self, PoolCounters, PoolMetrics};
pub use errors::classify;

/// The server's code for a database or collection that does not exist.
const NAMESPACE_NOT_FOUND: i32 = 26;

/// Connections per server when neither the connection string (`maxPoolSize`) nor the
/// configuration says.
pub const DEFAULT_MAX_POOL_SIZE: u32 = 100;

/// What kind of deployment the driver found, as its server monitoring last described it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
enum Deployment {
    /// Not known yet: no server has answered.
    Unknown = 0,
    /// A standalone server: no transactions, no snapshot reads and no change streams.
    Standalone = 1,
    /// A replica set, a sharded cluster or a load balancer in front of one.
    Cluster = 2,
}

/// The [`Deployment`], updated by the driver's server monitoring, and what it saw of each server
/// (for [`Backend::explain_selection`]).
#[derive(Debug, Default)]
struct DeploymentState(AtomicU8, Mutex<Seen>);

/// What server monitoring last saw of the deployment's servers.
#[derive(Debug, Default)]
struct Seen {
    /// The replica set the connection string names (`replicaSet`).
    set_name: Option<String>,
    /// The servers of the topology: address, type, and the error of the last check that failed.
    servers: Vec<(String, ServerType, Option<String>)>,
    /// Servers that answered as members of another replica set than `set_name` (`None`: of
    /// none), which the driver then leaves out of the topology: address and the set they named.
    other_sets: Vec<(String, Option<String>)>,
}

impl DeploymentState {
    fn get(&self) -> Deployment {
        match self.0.load(Ordering::Acquire) {
            1 => Deployment::Standalone,
            2 => Deployment::Cluster,
            _ => Deployment::Unknown,
        }
    }

    fn update(&self, description: &TopologyDescription) {
        let deployment = match description.topology_type() {
            TopologyType::Single => {
                let types: Vec<ServerType> = description.servers().values().map(ServerInfo::server_type).collect();
                if types.contains(&ServerType::Standalone) {
                    Deployment::Standalone
                } else if types.iter().any(|kind| !matches!(kind, ServerType::Unknown)) {
                    Deployment::Cluster
                } else {
                    Deployment::Unknown
                }
            }
            TopologyType::Unknown => Deployment::Unknown,
            _ => Deployment::Cluster,
        };
        self.0.store(deployment as u8, Ordering::Release);
        let mut servers: Vec<(String, ServerType, Option<String>)> = description
            .servers()
            .values()
            .map(|server| {
                let error = server.error().map(|error| classify(error.clone()).into_info().message);
                (server.address().to_string(), server.server_type(), error)
            })
            .collect();
        servers.sort_by(|a, b| a.0.cmp(&b.0));
        self.1.lock().servers = servers;
    }

    /// Notes the replica set a server named (`Ok(None)`: none), when it is not the one the
    /// connection string names; `Err`: a member of a set that is not initialized yet, which the
    /// topology keeps (as `RsGhost`).
    fn named_set(&self, address: &ServerAddress, name: std::result::Result<Option<&str>, ()>) {
        let mut seen = self.1.lock();
        let Some(expected) = seen.set_name.as_deref() else { return };
        let other = match name {
            Ok(name) if name != Some(expected) => Some(name.map(str::to_owned)),
            _ => None,
        };
        let address = address.to_string();
        seen.other_sets.retain(|(known, _)| *known != address);
        if let Some(name) = other {
            seen.other_sets.push((address, name));
        }
    }

    /// Why no server could be selected, from what monitoring saw (`None`: it saw nothing).
    /// `cursor`: for a cursor's next batch, which only the server that opened the cursor answers
    /// (the driver selects it by its address), so every server that answers is another one.
    fn selection_failure(&self, cursor: bool) -> Option<String> {
        let seen = self.1.lock();
        let mut reasons: Vec<String> = Vec::new();
        let expected = seen.set_name.as_deref().unwrap_or_default();
        for (address, name) in &seen.other_sets {
            reasons.push(match name {
                Some(name) => format!(
                    "{address} is a member of the replica set {name:?}, not of {expected:?} that the connection \
                     string names (replicaSet={expected})"
                ),
                None => format!(
                    "{address} is not a member of a replica set (a standalone server or a mongos), and the \
                     connection string names one (replicaSet={expected}): remove replicaSet"
                ),
            });
        }
        let mut available: Vec<String> = Vec::new();
        for (address, kind, error) in &seen.servers {
            if seen.other_sets.iter().any(|(other, _)| other == address) {
                continue;
            }
            match (kind, error) {
                (ServerType::Unknown, Some(error)) => reasons.push(format!("{address} could not be reached ({error})")),
                (ServerType::Unknown, None) => reasons.push(format!("{address} has not answered yet")),
                (ServerType::RsGhost, _) => {
                    reasons.push(format!(
                        "{address} is a replica set member that is not initialized yet (run rs.initiate())"
                    ));
                }
                (kind, _) => available.push(format!("{address} ({kind:?})")),
            }
        }
        if !available.is_empty() && cursor {
            reasons.push(format!(
                "{} answer, but a cursor reads its next batch only from the server that opened it, which is \
                 not among them: read again from the start, which opens a new cursor",
                available.join(", ")
            ));
        } else if !available.is_empty() {
            reasons.push(format!(
                "none of {} suits the operation (a write, or a read of the primary, needs a primary; a read \
                 preference with tags or max_staleness may exclude members)",
                available.join(", ")
            ));
        }
        if seen.servers.iter().any(|(address, kind, _)| {
            *kind == ServerType::Unknown && !seen.other_sets.iter().any(|(other, _)| other == address)
        }) {
            reasons.push(
                "is each server running and reachable from here, and are the connection string's hosts and ports \
                 right?"
                    .to_owned(),
            );
        }
        if reasons.is_empty() {
            return None;
        }
        Some(reasons.join("; "))
    }
}

/// A deployment reached through the official driver.
#[derive(Debug)]
pub struct DriverBackend {
    client: mongodb::Client,
    deployment: Arc<DeploymentState>,
    /// The read preference, read concern and write concern that replace the client's
    /// ([`Backend::with_concerns`]); `None`: the client's.
    options: Option<CollectionOptions>,
}

impl DriverBackend {
    /// A backend for the deployment `config` names. Parses the connection string (looking up
    /// SRV and TXT records for `mongodb+srv://`) but does not wait for a server: the first
    /// operation does, for up to `server_selection_timeout`.
    ///
    /// Must run on the Tokio runtime that runs the operations (the driver starts its monitors
    /// on it).
    ///
    /// What the driver's connection pools do is counted in `pools`, and each connection an
    /// operation checks out is an attempt of it ([`metrics::attempt_started`]).
    pub async fn connect(config: &ClientConfig, events: Arc<EventBus>, pools: Arc<PoolMetrics>) -> Result<Self> {
        let deployment = Arc::new(DeploymentState::default());
        let options = client_options(config, events, pools, Arc::clone(&deployment)).await?;
        let client =
            mongodb::Client::with_options(options).map_err(|error| errors::configuration(error, &config.uri))?;
        Ok(Self { client, deployment, options: None })
    }

    /// The collection, with this backend's concerns.
    fn collection(&self, namespace: &Namespace) -> Collection<RawDocumentBuf> {
        let database = self.client.database(&namespace.database);
        match &self.options {
            Some(options) => database.collection_with_options(&namespace.collection, options.clone()),
            None => database.collection(&namespace.collection),
        }
    }

    /// The database, with this backend's concerns.
    fn database(&self, name: &str) -> mongodb::Database {
        match &self.options {
            Some(options) => self.client.database_with_options(
                name,
                DatabaseOptions::builder()
                    .selection_criteria(options.selection_criteria.clone())
                    .read_concern(options.read_concern.clone())
                    .write_concern(options.write_concern.clone())
                    .build(),
            ),
            None => self.client.database(name),
        }
    }
}

/// The driver's read preference for `config` (which is valid).
fn read_preference(config: &ReadPreferenceConfig) -> Result<ReadPreference> {
    let options = || {
        if config.tags.is_empty() && config.max_staleness.is_none() {
            return None;
        }
        let tag_sets = (!config.tags.is_empty()).then(|| {
            config.tags.iter().map(|tags| tags.iter().map(|(k, v)| (k.clone(), v.clone())).collect()).collect()
        });
        Some(
            ReadPreferenceOptions::builder()
                .tag_sets(tag_sets)
                .max_staleness(config.max_staleness.map(duration))
                .build(),
        )
    };
    Ok(match config.mode.as_str() {
        "primary" => ReadPreference::Primary,
        "primaryPreferred" => ReadPreference::PrimaryPreferred { options: options() },
        "secondary" => ReadPreference::Secondary { options: options() },
        "secondaryPreferred" => ReadPreference::SecondaryPreferred { options: options() },
        "nearest" => ReadPreference::Nearest { options: options() },
        other => return Err(Error::invalid_argument(format!("unknown read preference mode {other:?}"))),
    })
}

/// The value of the option `name` of a connection string (option names are case-insensitive),
/// percent-decoded; `None` when it is not there, or its value is empty or not UTF-8.
fn uri_option(uri: &str, name: &str) -> Option<String> {
    let query = uri.split_once('?')?.1;
    let value = query.split('&').find_map(|option| {
        let (key, value) = option.split_once('=')?;
        key.eq_ignore_ascii_case(name).then_some(value)
    })?;
    let bytes = value.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        let hex = |at: usize| bytes.get(at).and_then(|digit| char::from(*digit).to_digit(16));
        match (bytes[index], hex(index + 1), hex(index + 2)) {
            (b'%', Some(high), Some(low)) => {
                decoded.push(u8::try_from(high * 16 + low).ok()?);
                index += 3;
            }
            (byte, _, _) => {
                decoded.push(byte);
                index += 1;
            }
        }
    }
    String::from_utf8(decoded).ok().filter(|value| !value.is_empty())
}

/// Refuses a `tlsCertificateKeyFile` or a `tlsCAFile` that cannot be read (missing, a directory,
/// no permission), naming it. The driver reads them as the client is made: its I/O error for a
/// client certificate names no file and would be a retryable network error, and it reads a
/// directory given as `tlsCAFile` as an authority of no certificates, which refuses every server.
fn check_tls_files(tls: Option<&Tls>) -> Result<()> {
    let Some(Tls::Enabled(options)) = tls else {
        return Ok(());
    };
    let files = [
        (
            "tlsCertificateKeyFile",
            &options.cert_key_file_path,
            "the client's certificate and its unencrypted private key",
        ),
        ("tlsCAFile", &options.ca_file_path, "the certificates of the authorities that sign the servers'"),
    ];
    for (option, path, holding) in files {
        // read(), not open(): open() takes a directory.
        if let Some(path) = path
            && let Err(error) = std::fs::read(path)
        {
            return Err(Error::config(format!(
                "invalid TLS configuration: {option} {} cannot be read ({error}): give it the path of a PEM file with \
                 {holding}",
                path.display()
            )));
        }
    }
    Ok(())
}

/// The options of the connection string, with the credential that `username`, `password` and
/// `auth_source` give.
async fn with_credentials(config: &ClientConfig) -> Result<ClientOptions> {
    let (mut options, keywords_take_mechanism) = match ClientOptions::parse(&config.uri).await {
        Ok(options) => (options, false),
        Err(error) => match keyword_mechanism(config).await {
            Some(options) => (options?, true),
            None => return Err(errors::configuration(error, &config.uri)),
        },
    };
    if let Some(username) = &config.username {
        // The driver keeps the string's authSource only for a user of the string: keywords take it too.
        let mut credential = options
            .credential
            .take()
            .unwrap_or_else(|| Credential::builder().source(uri_option(&config.uri, "authSource")).build());
        credential.username = Some(username.clone());
        credential.password.clone_from(&config.password);
        options.credential = Some(credential);
    }
    if let Some(source) = &config.auth_source {
        match options.credential.as_mut() {
            Some(credential) => credential.source = Some(source.clone()),
            None => return Err(Error::config("auth_source requires a username (or a user in the connection string)")),
        }
    }
    // The driver checks a string's credential as it parses it: the one keywords made, here.
    if keywords_take_mechanism
        && let Some(credential) = &options.credential
        && let Some(mechanism) = &credential.mechanism
    {
        mechanism.validate_credential(credential).map_err(|error| errors::configuration(error, &config.uri))?;
    }
    Ok(options)
}

/// For a user given as keywords, the options of a connection string without a user of its own
/// whose `authMechanism` needs one (SCRAM, PLAIN), which the driver refuses as it parses the
/// string, before the keywords' user is there: the string is parsed without its `authMechanism`
/// and `authMechanismProperties`, and the credential takes them. `None` where that does not
/// apply (no keyword user, no `authMechanism`, a user in the string, or a string that fails
/// without them too), and the driver's refusal of the string stands.
async fn keyword_mechanism(config: &ClientConfig) -> Option<Result<ClientOptions>> {
    config.username.as_ref()?;
    let name = uri_option(&config.uri, "authMechanism")?;
    let stripped = without_options(&config.uri, &["authMechanism", "authMechanismProperties"])?;
    let mut options = ClientOptions::parse(&stripped).await.ok()?;
    if options.credential.is_some() {
        return None;
    }
    Some(keyword_credential(&config.uri, &name).map(|credential| {
        options.credential = Some(credential);
        options
    }))
}

/// The credential of a keyword user of the connection string's `authMechanism` (`name`) and
/// `authMechanismProperties`, read as the driver reads them for a user of the string. Its source
/// is the string's `authSource`, else the mechanism's own: `admin` for SCRAM, as for a keyword
/// user without a mechanism, and `$external` for the others.
fn keyword_credential(uri: &str, name: &str) -> Result<Credential> {
    let mechanism = AuthMechanism::from_str(name).map_err(|error| errors::configuration(error, uri))?;
    let properties =
        uri_option(uri, "authMechanismProperties").map(|value| mechanism_properties(&value)).transpose()?;
    let source = uri_option(uri, "authSource").unwrap_or_else(|| {
        match mechanism {
            AuthMechanism::ScramSha1 | AuthMechanism::ScramSha256 | AuthMechanism::MongoDbCr => "admin",
            _ => "$external",
        }
        .to_owned()
    });
    Ok(Credential::builder().mechanism(mechanism).mechanism_properties(properties).source(source).build())
}

/// The properties of `authMechanismProperties` (`KEY:value,KEY:value`), as the driver reads them.
fn mechanism_properties(value: &str) -> Result<Document> {
    let mut properties = Document::new();
    for property in value.split(',') {
        let Some((key, value)) = property.split_once(':') else {
            return Err(Error::config(
                "invalid connection string: each entry in authMechanismProperties must be a colon-separated \
                 key-value pair",
            ));
        };
        if matches!(key, "ALLOWED_HOSTS" | "OIDC_CALLBACK" | "OIDC_HUMAN_CALLBACK") {
            return Err(Error::config(format!(
                "invalid connection string: {key} must only be specified through client options"
            )));
        }
        properties.insert(key, value);
    }
    Ok(properties)
}

/// `uri` without its options named `names` (option names are case-insensitive); `None` when it
/// has none of them.
fn without_options(uri: &str, names: &[&str]) -> Option<String> {
    let (base, query) = uri.split_once('?')?;
    let mut removed = false;
    let kept: Vec<&str> = query
        .split('&')
        .filter(|option| {
            let key = option.split_once('=').map_or(*option, |(key, _)| key);
            let named = names.iter().any(|name| key.eq_ignore_ascii_case(name));
            removed |= named;
            !named
        })
        .collect();
    removed.then(|| if kept.is_empty() { base.to_owned() } else { format!("{base}?{}", kept.join("&")) })
}

async fn client_options(
    config: &ClientConfig,
    events: Arc<EventBus>,
    pools: Arc<PoolMetrics>,
    deployment: Arc<DeploymentState>,
) -> Result<ClientOptions> {
    let mut options = with_credentials(config).await?;
    errors::check_credential(options.credential.as_ref())?;
    check_tls_files(options.tls.as_ref())?;
    deployment.1.lock().set_name.clone_from(&options.repl_set_name);
    if let Some(name) = &config.app_name {
        options.app_name = Some(name.clone());
    } else if let Some(name) = &options.app_name {
        crate::config::check_app_name(name, "the connection string's appName")?;
    }
    let seconds = |value: Option<f64>| value.map(duration);
    if config.connect_timeout.is_some() {
        options.connect_timeout = seconds(config.connect_timeout);
    }
    if config.server_selection_timeout.is_some() {
        options.server_selection_timeout = seconds(config.server_selection_timeout);
    }
    if config.max_idle_time.is_some() {
        options.max_idle_time = seconds(config.max_idle_time);
    }
    if config.max_pool_size.is_some() {
        options.max_pool_size = config.max_pool_size;
    }
    // The driver's own default is 10 connections; the connection pool specification, and the
    // other official drivers, use 100, which suits an application of many concurrent tasks.
    if options.max_pool_size.is_none() {
        options.max_pool_size = Some(DEFAULT_MAX_POOL_SIZE);
    }
    if config.min_pool_size.is_some() {
        options.min_pool_size = config.min_pool_size;
    }
    if config.retry_reads.is_some() {
        options.retry_reads = config.retry_reads;
    }
    if config.retry_writes.is_some() {
        options.retry_writes = config.retry_writes;
    }
    if config.direct_connection.is_some() {
        options.direct_connection = config.direct_connection;
    }
    if let Some(preference) = &config.read_preference {
        let preference = read_preference(preference).map_err(|error| Error::config(error.into_info().message))?;
        options.selection_criteria = Some(SelectionCriteria::ReadPreference(preference));
    }
    if let Some(level) = &config.read_concern {
        options.read_concern = Some(read_concern(level).map_err(Error::config)?);
    }
    if let Some(concern) = &config.write_concern {
        options.write_concern = Some(write_concern(options.write_concern.take().unwrap_or_default(), concern));
    }
    if matches!(options.write_concern, Some(WriteConcern { w: Some(DriverAcknowledgment::Nodes(0)), .. })) {
        return Err(Error::config(
            "w=0 (unacknowledged writes) is not supported: bsonic reports the outcome of every write",
        ));
    }
    if let Some(names) = &config.compressors {
        let compressors = names
            .iter()
            .map(|name| match name.as_str() {
                "snappy" => Ok(Compressor::Snappy),
                "zlib" => Ok(Compressor::Zlib { level: None }),
                other => Err(Error::config(format!("unknown compressor {other:?}"))),
            })
            .collect::<Result<Vec<_>>>()?;
        options.compressors = Some(compressors);
    }
    let pool_events = events.clone();
    let pools = Pools { metrics: pools, by_address: RwLock::new(Vec::new()) };
    options.cmap_event_handler = Some(EventHandler::callback(move |event| pool_event(&pool_events, &pools, event)));
    options.sdam_event_handler = Some(EventHandler::callback(move |event| server_event(&events, &deployment, event)));
    Ok(options)
}

fn read_concern(level: &str) -> std::result::Result<ReadConcern, String> {
    Ok(match level {
        "local" => ReadConcern::local(),
        "majority" => ReadConcern::majority(),
        "linearizable" => ReadConcern::linearizable(),
        "available" => ReadConcern::available(),
        "snapshot" => ReadConcern::snapshot(),
        other => return Err(format!("unknown read_concern {other:?}")),
    })
}

/// `write_concern` (of the connection string, or a default) with what `config` sets.
fn write_concern(mut write_concern: WriteConcern, config: &WriteConcernConfig) -> WriteConcern {
    match &config.w {
        Some(Acknowledgment::Nodes(nodes)) => write_concern.w = Some(DriverAcknowledgment::Nodes(*nodes)),
        Some(Acknowledgment::Name(name)) if name == "majority" => {
            write_concern.w = Some(DriverAcknowledgment::Majority);
        }
        Some(Acknowledgment::Name(name)) => write_concern.w = Some(DriverAcknowledgment::Custom(name.clone())),
        None => {}
    }
    if config.journal.is_some() {
        write_concern.journal = config.journal;
    }
    if let Some(timeout) = config.timeout {
        write_concern.w_timeout = Some(duration(timeout));
    }
    write_concern
}

fn transaction_options(options: &TransactionOptions) -> Result<DriverTransactionOptions> {
    let mut driver = DriverTransactionOptions::default();
    if let Some(level) = &options.read_concern {
        driver.read_concern = Some(read_concern(level).map_err(Error::invalid_argument)?);
    }
    if let Some(concern) = &options.write_concern {
        let concern = write_concern(WriteConcern::default(), concern);
        if matches!(concern.w, Some(DriverAcknowledgment::Nodes(0))) {
            return Err(Error::invalid_argument(
                "w=0 (unacknowledged writes) is not supported: bsonic reports the outcome of every write",
            ));
        }
        driver.write_concern = Some(concern);
    }
    driver.max_commit_time = options.max_commit_time;
    // MongoDB reads in a transaction from the primary only, and the driver would otherwise give
    // the transaction the client's read preference.
    driver.selection_criteria = Some(SelectionCriteria::ReadPreference(ReadPreference::Primary));
    Ok(driver)
}

/// A session of the driver.
#[derive(Debug)]
struct DriverSession {
    session: ClientSession,
    in_transaction: bool,
    deployment: Arc<DeploymentState>,
}

#[async_trait]
impl SessionPort for DriverSession {
    fn in_transaction(&self) -> bool {
        self.in_transaction
    }

    async fn start_transaction(&mut self, options: TransactionOptions) -> Result<()> {
        if self.deployment.get() == Deployment::Standalone {
            return Err(Error::standalone("transactions"));
        }
        let options = transaction_options(&options)?;
        // The driver waits for a server when it has none yet, so the deployment is usually known
        // after this; when its monitoring has not said so yet, the server refuses the
        // transaction's first operation instead (code 20, which `classify` recognizes).
        self.session.start_transaction().with_options(options).await.map_err(classify)?;
        if self.deployment.get() == Deployment::Standalone {
            // Nothing was sent: the abort only resets the driver's session.
            let _ = self.session.abort_transaction().await;
            return Err(Error::standalone("transactions"));
        }
        self.in_transaction = true;
        Ok(())
    }

    async fn commit_transaction(&mut self) -> Result<()> {
        // Once sent, the transaction is committed as far as the driver is concerned, whatever
        // the answer: it can be committed again, not aborted.
        self.in_transaction = false;
        self.session.commit_transaction().await.map_err(classify)
    }

    async fn abort_transaction(&mut self) -> Result<()> {
        let result = self.session.abort_transaction().await;
        self.in_transaction = false;
        result.map_err(classify)
    }

    fn as_any_mut(&mut self) -> &mut dyn Any {
        self
    }
}

/// The driver's session of `session`, which must be one this backend started.
fn driver_session(session: Option<&mut dyn SessionPort>) -> Result<Option<&mut ClientSession>> {
    match session {
        None => Ok(None),
        Some(session) => match session.as_any_mut().downcast_mut::<DriverSession>() {
            Some(session) => Ok(Some(&mut session.session)),
            None => Err(Error::invalid_argument("the session was started by another backend")),
        },
    }
}

/// Runs a driver action, in `session` when there is one (the action is written once and built in
/// the arm that runs).
macro_rules! run {
    ($action:expr, $session:expr) => {
        match $session {
            Some(session) => $action.session(session).await,
            None => $action.await,
        }
    };
}

/// The counters of the driver's pools, found by their server's address without allocating.
struct Pools {
    metrics: Arc<PoolMetrics>,
    by_address: RwLock<Vec<(ServerAddress, Arc<PoolCounters>)>>,
}

impl Pools {
    /// The counters of the pool to `address` (`None` before it was created, or once it closed).
    fn of(&self, address: &ServerAddress) -> Option<Arc<PoolCounters>> {
        self.by_address.read().iter().find(|(known, _)| known == address).map(|(_, counters)| Arc::clone(counters))
    }
}

fn pool_event(events: &EventBus, pools: &Pools, event: CmapEvent) {
    match event {
        // Called in the task of the operation that checks the connection out.
        CmapEvent::ConnectionCheckoutStarted(started) => {
            metrics::attempt_started();
            if let Some(pool) = pools.of(&started.address) {
                pool.checkout_started();
            }
        }
        // Called in the task of the operation, which sends its command on the connection next.
        CmapEvent::ConnectionCheckedOut(checked_out) => {
            metrics::sending();
            if let Some(pool) = pools.of(&checked_out.address) {
                pool.checked_out(checked_out.duration);
            }
        }
        CmapEvent::ConnectionCheckedIn(checked_in) => {
            if let Some(pool) = pools.of(&checked_in.address) {
                pool.checked_in();
            }
        }
        CmapEvent::ConnectionCreated(created) => {
            if let Some(pool) = pools.of(&created.address) {
                pool.connection_created();
            }
        }
        CmapEvent::ConnectionClosed(closed) => {
            if let Some(pool) = pools.of(&closed.address) {
                pool.connection_closed();
            }
        }
        CmapEvent::PoolCreated(created) => {
            let max_size = created.options.as_ref().and_then(|options| options.max_pool_size).unwrap_or(0);
            let counters = pools.metrics.created(created.address.to_string(), u64::from(max_size));
            let mut by_address = pools.by_address.write();
            by_address.retain(|(known, _)| known != &created.address);
            by_address.push((created.address, counters));
        }
        CmapEvent::PoolClosed(closed) => {
            pools.metrics.closed(&closed.address.to_string());
            pools.by_address.write().retain(|(known, _)| known != &closed.address);
        }
        CmapEvent::PoolCleared(cleared) => {
            if let Some(pool) = pools.of(&cleared.address) {
                pool.cleared();
            }
            events.emit(EventKind::PoolCleared, || {
                Event::new(EventKind::PoolCleared, format!("the connection pool of {} was cleared", cleared.address))
                    .field("address", &cleared.address)
            });
        }
        CmapEvent::ConnectionCheckoutFailed(failed) => {
            if let Some(pool) = pools.of(&failed.address) {
                pool.checkout_failed(failed.duration, matches!(failed.reason, ConnectionCheckoutFailedReason::Timeout));
            }
            events.emit(EventKind::PoolCheckoutFailed, || {
                let reason = match failed.reason {
                    ConnectionCheckoutFailedReason::Timeout => "timeout",
                    ConnectionCheckoutFailedReason::ConnectionError => "connection_error",
                    _ => "other",
                };
                Event::new(
                    EventKind::PoolCheckoutFailed,
                    format!("no connection to {} could be checked out", failed.address),
                )
                .field("address", &failed.address)
                .field("reason", reason)
            });
        }
        _ => {}
    }
}

fn server_event(events: &EventBus, deployment: &DeploymentState, event: SdamEvent) {
    match event {
        SdamEvent::TopologyDescriptionChanged(changed) => {
            deployment.update(&changed.new_description);
            let previous = changed.previous_description.topology_type();
            let new = changed.new_description.topology_type();
            if previous != new {
                events.emit(EventKind::TopologyChanged, || {
                    Event::new(EventKind::TopologyChanged, format!("the topology is now {new:?} (was {previous:?})"))
                        .field("previous", format!("{previous:?}"))
                        .field("new", format!("{new:?}"))
                });
            }
        }
        // A member of another replica set is left out of the topology without a change of its
        // description: its answer is where its set's name shows.
        SdamEvent::ServerHeartbeatSucceeded(succeeded) => {
            let reply = &succeeded.reply;
            // A member whose set is not initialized yet names none, and says it is one.
            let member = reply.get_bool("isreplicaset").unwrap_or(false);
            let name = reply.get_str("setName").ok();
            deployment.named_set(&succeeded.server_address, if member { Err(()) } else { Ok(name) });
        }
        SdamEvent::ServerDescriptionChanged(changed) => {
            let previous = changed.previous_description.server_type();
            let new = changed.new_description.server_type();
            if previous != new {
                events.emit(EventKind::ServerChanged, || {
                    Event::new(
                        EventKind::ServerChanged,
                        format!("{} is now {new:?} (was {previous:?})", changed.address),
                    )
                    .field("address", &changed.address)
                    .field("previous", format!("{previous:?}"))
                    .field("new", format!("{new:?}"))
                });
            }
        }
        SdamEvent::ServerHeartbeatFailed(failed) => events.emit(EventKind::ServerHeartbeatFailed, || {
            let error = classify(failed.failure.clone());
            Event::new(
                EventKind::ServerHeartbeatFailed,
                format!("{} did not answer its heartbeat", failed.server_address),
            )
            .field("address", &failed.server_address)
            .field("error", error.kind.name())
            .field("duration", failed.duration.as_secs_f64())
        }),
        _ => {}
    }
}

/// The driver's `Document` of raw BSON (filters, updates and pipelines; the driver's API takes
/// no raw BSON for them).
///
/// The conversion recurses once per level, so a document nested deeper than any server reads is
/// refused first, by a walk that goes no deeper than that: thousands of levels in a few kilobytes
/// would overflow the stack of the thread that converts them.
fn document(raw: &RawDocument) -> Result<Document> {
    if crate::mql::depth::check(raw.into(), "").is_err() {
        return Err(Error::invalid_argument(format!(
            "a document nests documents and arrays more than {} levels deep, which a server refuses",
            crate::mql::depth::MAX_DEPTH
        )));
    }
    Document::try_from(raw).map_err(|error| Error::invalid_argument(format!("invalid BSON document: {error}")))
}

fn optional_document(raw: Option<&RawDocumentBuf>) -> Result<Option<Document>> {
    raw.map(|raw| document(raw)).transpose()
}

fn hint(hint: Option<&Hint>) -> Result<Option<DriverHint>> {
    Ok(match hint {
        None => None,
        Some(Hint::Name(name)) => Some(DriverHint::Name(name.clone())),
        Some(Hint::Keys(keys)) => Some(DriverHint::Keys(document(keys)?)),
    })
}

fn collation(raw: Option<&RawDocumentBuf>) -> Result<Option<Collation>> {
    super::parse_collation(raw)
}

fn comment(options: &QueryOptions) -> Option<bson::Bson> {
    options.comment.clone().map(bson::Bson::String)
}

fn find_options(request: &FindRequest) -> Result<FindOptions> {
    let mut options = FindOptions::default();
    options.projection = optional_document(request.projection.as_ref())?;
    options.sort = optional_document(request.sort.as_ref())?;
    options.skip = request.skip;
    options.limit = request.limit;
    options.batch_size = request.batch_size;
    options.max_time = request.max_time;
    options.allow_disk_use = request.allow_disk_use;
    options.hint = hint(request.options.hint.as_ref())?;
    options.collation = collation(request.options.collation.as_ref())?;
    options.comment = comment(&request.options);
    Ok(options)
}

fn update_options(
    upsert: bool,
    array_filters: Option<&[RawDocumentBuf]>,
    query: &QueryOptions,
) -> Result<UpdateOptions> {
    let mut options = UpdateOptions::default();
    options.upsert = Some(upsert);
    options.array_filters =
        array_filters.map(|filters| filters.iter().map(|filter| document(filter)).collect()).transpose()?;
    options.hint = hint(query.hint.as_ref())?;
    options.collation = collation(query.collation.as_ref())?;
    options.comment = comment(query);
    Ok(options)
}

/// A hint as the driver's write models take it.
fn hint_value(hint: Option<&Hint>) -> Result<Option<bson::Bson>> {
    Ok(match hint {
        None => None,
        Some(Hint::Name(name)) => Some(bson::Bson::String(name.clone())),
        Some(Hint::Keys(keys)) => Some(bson::Bson::Document(document(keys)?)),
    })
}

fn modifications(update: &Update) -> Result<UpdateModifications> {
    Ok(match update {
        Update::Document(update) => UpdateModifications::Document(document(update)?),
        Update::Pipeline(stages) => {
            UpdateModifications::Pipeline(stages.iter().map(|stage| document(stage)).collect::<Result<_>>()?)
        }
    })
}

/// A write of a bulk write as the driver's model of it.
fn write_model(write: &Write) -> Result<DriverWriteModel> {
    let namespace = mongodb::Namespace::new(&write.namespace.database, &write.namespace.collection);
    Ok(match &write.model {
        WriteModel::Insert(inserted) => {
            InsertOneModel::builder().namespace(namespace).document(document(inserted)?).build().into()
        }
        WriteModel::Update(request) => {
            let array_filters = request
                .array_filters
                .as_ref()
                .map(|filters| filters.iter().map(|filter| document(filter).map(bson::Bson::Document)).collect())
                .transpose()?;
            let filter = document(&request.filter)?;
            let update = modifications(&request.update)?;
            let collation = optional_document(request.options.collation.as_ref())?;
            let hint = hint_value(request.options.hint.as_ref())?;
            if request.many {
                UpdateManyModel::builder()
                    .namespace(namespace)
                    .filter(filter)
                    .update(update)
                    .array_filters(array_filters)
                    .collation(collation)
                    .hint(hint)
                    .upsert(Some(request.upsert))
                    .build()
                    .into()
            } else {
                UpdateOneModel::builder()
                    .namespace(namespace)
                    .filter(filter)
                    .update(update)
                    .array_filters(array_filters)
                    .collation(collation)
                    .hint(hint)
                    .upsert(Some(request.upsert))
                    .build()
                    .into()
            }
        }
        WriteModel::Replace(request) => ReplaceOneModel::builder()
            .namespace(namespace)
            .filter(document(&request.filter)?)
            .replacement(document(&request.replacement)?)
            .collation(optional_document(request.options.collation.as_ref())?)
            .hint(hint_value(request.options.hint.as_ref())?)
            .upsert(Some(request.upsert))
            .build()
            .into(),
        WriteModel::Delete(request) => {
            let filter = document(&request.filter)?;
            let collation = optional_document(request.options.collation.as_ref())?;
            let hint = hint_value(request.options.hint.as_ref())?;
            if request.many {
                DeleteManyModel::builder()
                    .namespace(namespace)
                    .filter(filter)
                    .collation(collation)
                    .hint(hint)
                    .build()
                    .into()
            } else {
                DeleteOneModel::builder()
                    .namespace(namespace)
                    .filter(filter)
                    .collation(collation)
                    .hint(hint)
                    .build()
                    .into()
            }
        }
    })
}

/// What each write did, from the verbose results of a bulk write; the writes without a result are
/// [`WriteOutcome::NotSent`] (the caller decides otherwise when a failure left them without one).
fn bulk_outcomes(count: usize, results: Option<&VerboseBulkWriteResult>) -> Result<Vec<WriteOutcome>> {
    let mut outcomes = vec![WriteOutcome::NotSent; count];
    let Some(results) = results else {
        return Ok(outcomes);
    };
    for &index in results.insert_results.keys() {
        if let Some(outcome) = outcomes.get_mut(index) {
            *outcome = WriteOutcome::Inserted;
        }
    }
    for (&index, result) in &results.update_results {
        if let Some(outcome) = outcomes.get_mut(index) {
            let mut output = update_output(result.clone())?;
            if output.upserted_id.is_some() {
                // bulkWrite counts the inserted document in `n`, which the driver reports as
                // matched; the update command, as update_one() reports it, does not.
                output.matched_count = output.matched_count.saturating_sub(1);
            }
            *outcome = WriteOutcome::Updated(output);
        }
    }
    for (&index, result) in &results.delete_results {
        if let Some(outcome) = outcomes.get_mut(index) {
            *outcome = WriteOutcome::Deleted(result.deleted_count);
        }
    }
    Ok(outcomes)
}

/// The output of a bulk write that failed: the outcomes of the writes it reports, each refused
/// write's error, and the failure that left the others without an answer, if one did.
fn bulk_failure(error: mongodb::error::Error, count: usize) -> Result<BulkWriteOutput> {
    let source = std::error::Error::source(&error)
        .and_then(|source| source.downcast_ref::<mongodb::error::Error>())
        .cloned()
        .map(classify);
    let mongodb::error::ErrorKind::BulkWrite(failure) = *error.kind else {
        let error = classify(error);
        if bulk::never_sent(&error) {
            return Err(error);
        }
        return Ok(BulkWriteOutput {
            outcomes: vec![WriteOutcome::Unknown; count],
            write_concern_error: None,
            error: Some(error),
        });
    };
    let verbose = match failure.partial_result {
        Some(mongodb::error::PartialBulkWriteResult::Verbose(results)) => Some(results),
        _ => None,
    };
    let mut outcomes = bulk_outcomes(count, verbose.as_ref())?;
    let answered: Vec<bool> = (0..count).map(|index| outcomes[index] != WriteOutcome::NotSent).collect();
    let mut refused = vec![false; count];
    for (index, write) in failure.write_errors {
        if index < count {
            outcomes[index] = WriteOutcome::Failed(errors::bulk_write_error(index, write));
            refused[index] = true;
        }
    }
    if let Some(source) = &source {
        let outcome = bulk::unanswered(source);
        for index in 0..count {
            if !answered[index] && !refused[index] {
                outcomes[index] = outcome.clone();
            }
        }
    }
    let write_concern_error = failure.write_concern_errors.into_iter().next().map(errors::bulk_write_concern_error);
    Ok(BulkWriteOutput { outcomes, write_concern_error, error: source })
}

fn update_output(result: mongodb::results::UpdateResult) -> Result<UpdateOutput> {
    let upserted_id = result
        .upserted_id
        .map(|id| RawBson::try_from(id).map_err(|error| Error::new(ErrorKind::InvalidResponse, error.to_string())))
        .transpose()?;
    Ok(UpdateOutput { matched_count: result.matched_count, modified_count: result.modified_count, upserted_id })
}

/// A batch of the driver: the server's reply, decoded in place.
struct DriverBatch(RawBatch);

impl BatchSource for DriverBatch {
    fn documents(&self) -> Result<&RawArray> {
        self.0.doc_slices().map_err(classify)
    }
}

/// Whether the reply of a batch closed the cursor (its id is 0).
fn closes_cursor(batch: &RawBatch) -> bool {
    let id = batch.as_raw_document().get_document("cursor").ok().and_then(|cursor| cursor.get("id").ok().flatten());
    !matches!(id, Some(RawBsonRef::Int64(id)) if id != 0)
}

#[derive(Debug)]
struct DriverCursor {
    cursor: RawBatchCursor,
    exhausted: bool,
}

/// The batch the driver read, or `None` (the cursor is exhausted then).
fn next(exhausted: &mut bool, next: Option<mongodb::error::Result<RawBatch>>) -> Result<Option<Batch>> {
    match next {
        None => {
            *exhausted = true;
            Ok(None)
        }
        Some(Ok(batch)) => {
            *exhausted = closes_cursor(&batch);
            Ok(Some(Batch::new(DriverBatch(batch))))
        }
        Some(Err(error)) => Err(classify(error)),
    }
}

#[async_trait]
impl CursorPort for DriverCursor {
    async fn next_batch(&mut self, _session: Option<&mut dyn SessionPort>) -> Result<Option<Batch>> {
        if self.exhausted {
            return Ok(None);
        }
        let batch = self.cursor.next().await;
        next(&mut self.exhausted, batch)
    }

    fn is_exhausted(&self) -> bool {
        self.exhausted
    }
}

/// A cursor opened in a session: it reads its batches in that session.
#[derive(Debug)]
struct DriverSessionCursor {
    cursor: SessionRawBatchCursor,
    exhausted: bool,
}

#[async_trait]
impl CursorPort for DriverSessionCursor {
    async fn next_batch(&mut self, session: Option<&mut dyn SessionPort>) -> Result<Option<Batch>> {
        if self.exhausted {
            return Ok(None);
        }
        let Some(session) = driver_session(session)? else {
            return Err(Error::invalid_argument("a cursor of a session reads its batches in that session"));
        };
        let batch = self.cursor.stream(session).next().await;
        next(&mut self.exhausted, batch)
    }

    fn is_exhausted(&self) -> bool {
        self.exhausted
    }
}

/// The first batch of a new cursor, and the cursor if the server has more.
async fn first_page(mut cursor: RawBatchCursor) -> Result<CursorPage> {
    let batch = cursor.next().await;
    page(batch, |exhausted| Box::new(DriverCursor { cursor, exhausted }))
}

/// The first batch of a new cursor of `session`, and the cursor if the server has more.
async fn first_session_page(mut cursor: SessionRawBatchCursor, session: &mut ClientSession) -> Result<CursorPage> {
    let batch = cursor.stream(session).next().await;
    page(batch, |exhausted| Box::new(DriverSessionCursor { cursor, exhausted }))
}

fn page(
    first: Option<mongodb::error::Result<RawBatch>>,
    cursor: impl FnOnce(bool) -> Box<dyn CursorPort>,
) -> Result<CursorPage> {
    let batch = match first {
        Some(Ok(batch)) => batch,
        Some(Err(error)) => return Err(classify(error)),
        None => return Err(Error::new(ErrorKind::InvalidResponse, "the server's reply had no first batch")),
    };
    let more = !closes_cursor(&batch);
    Ok(CursorPage { batch: Batch::new(DriverBatch(batch)), cursor: more.then(|| cursor(false)) })
}

#[async_trait]
impl Backend for DriverBackend {
    fn name(&self) -> &'static str {
        "mongodb"
    }

    fn retries_writes(&self) -> bool {
        // With `retryWrites=false` the driver does not check a connection out for a retry.
        self.deployment.get() != Deployment::Standalone
    }

    fn explain_selection(&self, cursor: bool) -> Option<String> {
        self.deployment.selection_failure(cursor)
    }

    fn with_concerns(&self, concerns: &Concerns) -> Result<Option<Arc<dyn Backend>>> {
        if concerns.is_empty() {
            return Ok(None);
        }
        let mut options = CollectionOptions::default();
        if let Some(preference) = &concerns.read_preference {
            options.selection_criteria = Some(SelectionCriteria::ReadPreference(read_preference(preference)?));
        }
        if let Some(level) = &concerns.read_concern {
            options.read_concern = Some(read_concern(level).map_err(Error::invalid_argument)?);
        }
        if let Some(concern) = &concerns.write_concern {
            options.write_concern = Some(write_concern(WriteConcern::default(), concern));
        }
        Ok(Some(Arc::new(Self {
            client: self.client.clone(),
            deployment: Arc::clone(&self.deployment),
            options: Some(options),
        })))
    }

    async fn server_version(&self) -> Result<ServerVersion> {
        let mut command = RawDocumentBuf::new();
        command.append(cstr!("buildInfo"), 1);
        // Any member answers (buildInfo reads no data); the primary when there is one.
        let preference = ReadPreference::PrimaryPreferred { options: None };
        let reply = self
            .client
            .database("admin")
            .run_raw_command(command)
            .selection_criteria(SelectionCriteria::ReadPreference(preference))
            .await
            .map_err(classify)?;
        let reply = RawDocumentBuf::try_from(&reply)
            .map_err(|error| Error::new(ErrorKind::InvalidResponse, error.to_string()))?;
        ServerVersion::from_build_info(&reply)
    }

    async fn start_session(&self, options: SessionOptions) -> Result<Box<dyn SessionPort>> {
        let mut driver = DriverSessionOptions::default();
        driver.causal_consistency = options.causal_consistency;
        driver.default_transaction_options =
            options.default_transaction.as_ref().map(transaction_options).transpose()?;
        driver.snapshot = options.snapshot;
        if options.snapshot == Some(true) && self.deployment.get() == Deployment::Standalone {
            return Err(Error::standalone_snapshot());
        }
        let session = self.client.start_session().with_options(driver).await.map_err(classify)?;
        Ok(Box::new(DriverSession { session, in_transaction: false, deployment: Arc::clone(&self.deployment) }))
    }

    async fn command(
        &self,
        database: &str,
        command: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawDocumentBuf> {
        let session = driver_session(session)?;
        let reply = run!(self.client.database(database).run_raw_command(command), session).map_err(classify)?;
        RawDocumentBuf::try_from(&reply).map_err(|error| Error::new(ErrorKind::InvalidResponse, error.to_string()))
    }

    async fn list_database_names(&self) -> Result<Vec<String>> {
        self.client.list_database_names().await.map_err(classify)
    }

    async fn drop_database(&self, database: &str) -> Result<()> {
        self.database(database).drop().await.map_err(classify)
    }

    async fn list_collection_names(&self, database: &str) -> Result<Vec<String>> {
        self.client.database(database).list_collection_names().await.map_err(classify)
    }

    async fn insert_one(
        &self,
        namespace: &Namespace,
        document: RawDocumentBuf,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()> {
        let session = driver_session(session)?;
        run!(self.collection(namespace).insert_one(document), session).map(drop).map_err(classify)
    }

    async fn insert_many(
        &self,
        namespace: &Namespace,
        documents: Vec<RawDocumentBuf>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<()> {
        let session = driver_session(session)?;
        run!(self.collection(namespace).insert_many(documents).ordered(ordered), session).map(drop).map_err(classify)
    }

    async fn find(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage> {
        let options = find_options(&request)?;
        let filter = document(&request.filter)?;
        let collection = self.collection(namespace);
        let find = collection.find(filter).with_options(options);
        match driver_session(session)? {
            Some(session) => {
                let cursor = find.session(&mut *session).batch().await.map_err(classify)?;
                first_session_page(cursor, session).await
            }
            None => first_page(find.batch().await.map_err(classify)?).await,
        }
    }

    async fn find_one(
        &self,
        namespace: &Namespace,
        request: FindRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>> {
        let mut options = FindOneOptions::default();
        options.projection = optional_document(request.projection.as_ref())?;
        options.sort = optional_document(request.sort.as_ref())?;
        options.skip = request.skip;
        options.max_time = request.max_time;
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let filter = document(&request.filter)?;
        let session = driver_session(session)?;
        run!(self.collection(namespace).find_one(filter).with_options(options), session).map_err(classify)
    }

    async fn update(
        &self,
        namespace: &Namespace,
        request: UpdateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput> {
        let options = update_options(request.upsert, request.array_filters.as_deref(), &request.options)?;
        let filter = document(&request.filter)?;
        let update = match &request.update {
            Update::Document(update) => UpdateModifications::Document(document(update)?),
            Update::Pipeline(stages) => {
                UpdateModifications::Pipeline(stages.iter().map(|stage| document(stage)).collect::<Result<_>>()?)
            }
        };
        let collection = self.collection(namespace);
        let session = driver_session(session)?;
        let result = if request.many {
            run!(collection.update_many(filter, update).with_options(options), session)
        } else {
            run!(collection.update_one(filter, update).with_options(options), session)
        };
        update_output(result.map_err(classify)?)
    }

    async fn replace_one(
        &self,
        namespace: &Namespace,
        request: ReplaceRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<UpdateOutput> {
        let mut options = ReplaceOptions::default();
        options.upsert = Some(request.upsert);
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let filter = document(&request.filter)?;
        let session = driver_session(session)?;
        let collection = self.collection(namespace);
        update_output(
            run!(collection.replace_one(filter, request.replacement).with_options(options), session)
                .map_err(classify)?,
        )
    }

    async fn delete(
        &self,
        namespace: &Namespace,
        request: DeleteRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64> {
        let mut options = DeleteOptions::default();
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let filter = document(&request.filter)?;
        let collection = self.collection(namespace);
        let session = driver_session(session)?;
        let result = if request.many {
            run!(collection.delete_many(filter).with_options(options), session)
        } else {
            run!(collection.delete_one(filter).with_options(options), session)
        };
        Ok(result.map_err(classify)?.deleted_count)
    }

    async fn bulk_write(
        &self,
        writes: Vec<Write>,
        ordered: bool,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<BulkWriteOutput> {
        let count = writes.len();
        let models = writes.iter().map(write_model).collect::<Result<Vec<_>>>()?;
        let in_transaction = session.as_ref().is_some_and(|session| session.in_transaction());
        let session = driver_session(session)?;
        let mut options = BulkWriteOptions::default();
        options.ordered = Some(ordered);
        // In a transaction, the transaction's write concern applies (the driver refuses another).
        if !in_transaction {
            options.write_concern = self.options.as_ref().and_then(|options| options.write_concern.clone());
        }
        let action = self.client.bulk_write(models).with_options(options).verbose_results();
        match run!(action, session) {
            Ok(results) => Ok(BulkWriteOutput {
                outcomes: bulk_outcomes(count, Some(&results))?,
                write_concern_error: None,
                error: None,
            }),
            Err(error) => bulk_failure(error, count),
        }
    }

    async fn find_and_modify(
        &self,
        namespace: &Namespace,
        request: FindAndModifyRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<Option<RawDocumentBuf>> {
        let filter = document(&request.filter)?;
        let sort = optional_document(request.sort.as_ref())?;
        let projection = optional_document(request.projection.as_ref())?;
        let returned = if request.return_after { ReturnDocument::After } else { ReturnDocument::Before };
        let collection = self.collection(namespace);
        let session = driver_session(session)?;
        let result = match request.modification {
            Modification::Update { update, array_filters } => {
                let mut options = FindOneAndUpdateOptions::default();
                options.array_filters =
                    array_filters.map(|filters| filters.iter().map(|filter| document(filter)).collect()).transpose()?;
                options.max_time = request.max_time;
                options.projection = projection;
                options.return_document = Some(returned);
                options.sort = sort;
                options.upsert = Some(request.upsert);
                options.collation = collation(request.options.collation.as_ref())?;
                options.hint = hint(request.options.hint.as_ref())?;
                options.comment = comment(&request.options);
                let update = match update {
                    Update::Document(update) => UpdateModifications::Document(document(&update)?),
                    Update::Pipeline(stages) => UpdateModifications::Pipeline(
                        stages.iter().map(|stage| document(stage)).collect::<Result<_>>()?,
                    ),
                };
                run!(collection.find_one_and_update(filter, update).with_options(options), session)
            }
            Modification::Replace(replacement) => {
                let mut options = FindOneAndReplaceOptions::default();
                options.max_time = request.max_time;
                options.projection = projection;
                options.return_document = Some(returned);
                options.sort = sort;
                options.upsert = Some(request.upsert);
                options.collation = collation(request.options.collation.as_ref())?;
                options.hint = hint(request.options.hint.as_ref())?;
                options.comment = comment(&request.options);
                run!(collection.find_one_and_replace(filter, replacement).with_options(options), session)
            }
            Modification::Delete => {
                let mut options = FindOneAndDeleteOptions::default();
                options.max_time = request.max_time;
                options.projection = projection;
                options.sort = sort;
                options.collation = collation(request.options.collation.as_ref())?;
                options.hint = hint(request.options.hint.as_ref())?;
                options.comment = comment(&request.options);
                run!(collection.find_one_and_delete(filter).with_options(options), session)
            }
        };
        result.map_err(classify)
    }

    async fn count_documents(
        &self,
        namespace: &Namespace,
        request: CountRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<u64> {
        let mut options = CountOptions::default();
        options.skip = request.skip;
        options.limit = request.limit;
        options.max_time = request.max_time;
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let filter = document(&request.filter)?;
        let session = driver_session(session)?;
        run!(self.collection(namespace).count_documents(filter).with_options(options), session).map_err(classify)
    }

    async fn distinct(
        &self,
        namespace: &Namespace,
        request: DistinctRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<RawArrayBuf> {
        let mut options = DistinctOptions::default();
        options.max_time = request.max_time;
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let filter = document(&request.filter)?;
        let session = driver_session(session)?;
        let values = run!(self.collection(namespace).distinct(&request.key, filter).with_options(options), session)
            .map_err(classify)?;
        let mut array = RawArrayBuf::new();
        for value in values {
            let value = RawBson::try_from(value).map_err(|error| {
                Error::new(ErrorKind::InvalidResponse, format!("a distinct value is not BSON: {error}"))
            })?;
            array.push(value);
        }
        Ok(array)
    }

    async fn aggregate(
        &self,
        namespace: &Namespace,
        request: AggregateRequest,
        session: Option<&mut dyn SessionPort>,
    ) -> Result<CursorPage> {
        let mut options = AggregateOptions::default();
        options.batch_size = request.batch_size;
        options.max_time = request.max_time;
        options.allow_disk_use = request.allow_disk_use;
        options.let_vars = optional_document(request.let_vars.as_ref())?;
        options.hint = hint(request.options.hint.as_ref())?;
        options.collation = collation(request.options.collation.as_ref())?;
        options.comment = comment(&request.options);
        let pipeline: Vec<Document> = request.pipeline.iter().map(|stage| document(stage)).collect::<Result<_>>()?;
        let collection = self.collection(namespace);
        let aggregate = collection.aggregate(pipeline).with_options(options);
        match driver_session(session)? {
            Some(session) => {
                let cursor = aggregate.session(&mut *session).batch().await.map_err(classify)?;
                first_session_page(cursor, session).await
            }
            None => first_page(aggregate.batch().await.map_err(classify)?).await,
        }
    }

    async fn create_indexes(&self, namespace: &Namespace, indexes: Vec<IndexSpec>) -> Result<Vec<String>> {
        let models = indexes
            .into_iter()
            .map(|index| {
                let mut options = IndexOptions::default();
                options.name = index.name;
                options.unique = index.unique;
                options.sparse = index.sparse;
                options.expire_after = index.expire_after;
                options.partial_filter_expression = optional_document(index.partial_filter.as_ref())?;
                options.hidden = index.hidden;
                options.collation = collation(index.collation.as_ref())?;
                options.weights = optional_document(index.weights.as_ref())?;
                options.default_language = index.default_language;
                options.language_override = index.language_override;
                let mut model = IndexModel::default();
                model.keys = document(&index.keys)?;
                model.options = Some(options);
                Ok(model)
            })
            .collect::<Result<Vec<_>>>()?;
        let result = self.collection(namespace).create_indexes(models).await.map_err(classify)?;
        Ok(result.index_names)
    }

    async fn list_indexes(&self, namespace: &Namespace) -> Result<CursorPage> {
        // On the primary, whatever the read preference: what the indexes are now.
        let collection = self.client.database(&namespace.database).collection::<RawDocumentBuf>(&namespace.collection);
        match collection.list_indexes().batch().await.map_err(classify) {
            Ok(cursor) => first_page(cursor).await,
            // A collection that does not exist has no indexes.
            Err(error) if error.code == Some(NAMESPACE_NOT_FOUND) => {
                Ok(CursorPage { batch: Batch::new(RawArrayBuf::new()), cursor: None })
            }
            Err(error) => Err(error),
        }
    }

    async fn drop_index(&self, namespace: &Namespace, name: &str) -> Result<()> {
        self.collection(namespace).drop_index(name).await.map_err(classify)
    }

    async fn drop_collection(&self, namespace: &Namespace) -> Result<()> {
        self.collection(namespace).drop().await.map_err(classify)
    }

    async fn watch(&self, target: WatchTarget, request: WatchRequest) -> Result<Box<dyn ChangeStreamPort>> {
        let stream = change_stream::DriverChangeStream::open(
            self.client.clone(),
            self.options.clone(),
            &self.deployment,
            target,
            request,
        );
        Ok(Box::new(stream.await?))
    }

    /// Stops the driver's monitors and pools, and closes their connections.
    ///
    /// This can wait for good, which is why the core's `Client::shutdown` waits for it only so
    /// long: the driver's topology waits for each server's monitor to stop, after it dropped the
    /// channel of the monitors' updates so that they stop waiting for it to take them. An update
    /// sent while that channel is being dropped (the monitor sends one after each heartbeat, and
    /// its first heartbeat comes as the client is created) is left in it, never taken, and the
    /// monitor waits for it to be (mongodb 3.10.2, and 3.11.0, whose topology and monitors are the
    /// same).
    async fn shutdown(&self) {
        self.client.clone().shutdown().immediate(true).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn documents_too_deep_for_a_server_are_refused_before_they_are_converted() {
        // The conversion recurses once per level: a deep document must be refused by the walk
        // that stops at the server's limit, whatever its depth, never overflow the stack.
        let levels = |count: usize| vec![("a", 0x03); count];
        assert!(document(&crate::mql::depth::nest(&levels(200))).is_ok());
        for deep in [201, 100_000] {
            let error = document(&crate::mql::depth::nest(&levels(deep))).unwrap_err();
            assert_eq!(error.kind, ErrorKind::InvalidArgument);
            assert!(error.message.contains("more than 200 levels deep"), "{}", error.message);
        }
        let arrays = crate::mql::depth::nest(&[("a", 0x04); 100_000]);
        assert_eq!(document(&arrays).unwrap_err().kind, ErrorKind::InvalidArgument);
    }

    async fn credential_of(uri: &str, username: Option<&str>, auth_source: Option<&str>) -> Result<Credential> {
        let config = ClientConfig {
            uri: uri.to_owned(),
            username: username.map(str::to_owned),
            password: Some("s3cr3t-pw".to_owned()),
            auth_source: auth_source.map(str::to_owned),
            ..ClientConfig::default()
        };
        Ok(with_credentials(&config).await?.credential.expect("a credential"))
    }

    #[tokio::test]
    async fn keyword_users_take_the_connection_strings_auth_mechanism() {
        // The driver refuses a mechanism that needs a user in a string without one: keywords take it.
        for (uri, mechanism, source) in [
            ("mongodb://h/?authMechanism=SCRAM-SHA-1&authSource=app", AuthMechanism::ScramSha1, "app"),
            ("mongodb://h/db?AUTHMECHANISM=SCRAM-SHA-256&replicaSet=rs0", AuthMechanism::ScramSha256, "admin"),
            (
                "mongodb://h/?authsource=app&authmechanism=SCRAM-SHA-1&authmechanismproperties=K:v",
                AuthMechanism::ScramSha1,
                "app",
            ),
            ("mongodb://h/db?authMechanism=PLAIN", AuthMechanism::Plain, "$external"),
            ("mongodb://h/?authMechanism=MONGODB-X509", AuthMechanism::MongoDbX509, "$external"),
        ] {
            let credential = credential_of(uri, Some("ada"), None).await.unwrap();
            assert_eq!(credential.mechanism, Some(mechanism), "{uri}");
            assert_eq!(credential.source.as_deref(), Some(source), "{uri}");
            assert_eq!(credential.username.as_deref(), Some("ada"));
            assert_eq!(credential.password.as_deref(), Some("s3cr3t-pw"));
        }
        let uri = "mongodb://h/?authMechanism=SCRAM-SHA-1&authMechanismProperties=A:1,B:x%3Ay";
        let credential = credential_of(uri, Some("ada"), Some("other")).await.unwrap();
        assert_eq!(credential.source.as_deref(), Some("other")); // auth_source= overrides
        assert_eq!(credential.mechanism_properties, Some(bson::doc! {"A": "1", "B": "x:y"}));
        // A user of the string keeps what the driver makes of it (its database is the source).
        let credential =
            credential_of("mongodb://u:p@h/db?authMechanism=SCRAM-SHA-1", Some("ada"), None).await.unwrap();
        assert_eq!((credential.mechanism, credential.source.as_deref()), (Some(AuthMechanism::ScramSha1), Some("db")));
        // Without a keyword user, or with a mechanism the keywords cannot satisfy, the refusals are
        // the driver's, without the password.
        for (uri, username, refused) in [
            ("mongodb://h/?authMechanism=SCRAM-SHA-1", None, "No username provided for SCRAM authentication"),
            ("mongodb://h/?authMechanism=scram-sha-1", Some("ada"), "invalid authentication mechanism"),
            ("mongodb://h/?authMechanism=SCRAM-SHA-1&authMechanismProperties=A", Some("ada"), "colon-separated"),
            ("mongodb://h/?authMechanism=SCRAM-SHA-1&nosuchoption=1", Some("ada"), "Unsupported option"),
            ("mongodb://h/?authMechanism=MONGODB-X509&authSource=admin", Some("ada"), "MONGODB-X509"),
        ] {
            let message = credential_of(uri, username, None).await.unwrap_err().to_string();
            assert!(message.contains(refused), "{uri}: {message}");
            assert!(!message.contains("s3cr3t"), "{message}");
        }
        let config = ClientConfig {
            uri: "mongodb://h/?authMechanism=PLAIN".to_owned(),
            username: Some("ada".to_owned()),
            ..ClientConfig::default()
        };
        let message = with_credentials(&config).await.unwrap_err().to_string();
        assert!(message.contains("No password provided for PLAIN authentication"), "{message}");
    }

    #[test]
    fn options_are_taken_out_of_a_connection_string_by_name() {
        let names = ["authMechanism", "authMechanismProperties"];
        assert_eq!(
            without_options("mongodb://h/db?a=1&AUTHMECHANISM=X&b=2&authMechanismProperties=K:v", &names).as_deref(),
            Some("mongodb://h/db?a=1&b=2")
        );
        assert_eq!(without_options("mongodb://h/?authMechanism=X", &names).as_deref(), Some("mongodb://h/"));
        assert_eq!(without_options("mongodb://h/?authMechanismX=1", &names), None);
        assert_eq!(without_options("mongodb://h/", &names), None);
        assert!(mechanism_properties("ALLOWED_HOSTS:x").unwrap_err().to_string().contains("client options"));
    }

    #[test]
    fn options_of_a_connection_string_are_read_by_name() {
        let uri = "mongodb://h/app?replicaSet=rs0&authsource=my%20db%2Fx&tls=true";
        assert_eq!(uri_option(uri, "authSource").as_deref(), Some("my db/x"));
        assert_eq!(uri_option(uri, "replicaSet").as_deref(), Some("rs0"));
        assert_eq!(uri_option("mongodb://h/?authSource=a%", "authSource").as_deref(), Some("a%"));
        assert_eq!(uri_option("mongodb://h/?authSource=%ff", "authSource"), None); // not UTF-8
        assert_eq!(uri_option("mongodb://h/?authSource=", "authSource"), None);
        assert_eq!(uri_option("mongodb://h/?authSourceX=a", "authSource"), None);
        assert_eq!(uri_option("mongodb://h/authSource=a", "authSource"), None);
    }

    fn state(set_name: Option<&str>, servers: Vec<(&str, ServerType, Option<&str>)>) -> DeploymentState {
        let state = DeploymentState::default();
        let mut seen = state.1.lock();
        seen.set_name = set_name.map(str::to_owned);
        seen.servers = servers
            .into_iter()
            .map(|(address, kind, error)| (address.to_owned(), kind, error.map(str::to_owned)))
            .collect();
        drop(seen);
        state
    }

    #[test]
    fn selection_failures_say_why_each_server_was_left_out() {
        assert_eq!(DeploymentState::default().selection_failure(false), None);
        let refused = state(None, vec![("a:1", ServerType::Unknown, Some("network error: Connection refused"))]);
        assert_eq!(
            refused.selection_failure(false).unwrap(),
            "a:1 could not be reached (network error: Connection refused); is each server running and reachable from \
             here, and are the connection string's hosts and ports right?"
        );
        let secondaries =
            state(Some("rs0"), vec![("a:1", ServerType::RsSecondary, None), ("b:2", ServerType::Unknown, None)]);
        assert_eq!(
            secondaries.selection_failure(false).unwrap(),
            "b:2 has not answered yet; none of a:1 (RsSecondary) suits the operation (a write, or a read of the \
             primary, needs a primary; a read preference with tags or max_staleness may exclude members); is each \
             server running and reachable from here, and are the connection string's hosts and ports right?"
        );
        let other = state(Some("wrong"), vec![]);
        let address = ServerAddress::Tcp { host: "a".into(), port: Some(1) };
        other.named_set(&address, Ok(Some("rs0")));
        let other_address = ServerAddress::Tcp { host: "b".into(), port: Some(2) };
        other.named_set(&other_address, Ok(None));
        assert_eq!(
            other.selection_failure(false).unwrap(),
            "a:1 is a member of the replica set \"rs0\", not of \"wrong\" that the connection string names \
             (replicaSet=wrong); b:2 is not a member of a replica set (a standalone server or a mongos), and the \
             connection string names one (replicaSet=wrong): remove replicaSet"
        );
        // A server that names the right set again is no longer reported.
        other.named_set(&address, Ok(Some("wrong")));
        assert!(!other.selection_failure(false).unwrap().contains("a:1"));
        // A member of a set that is not initialized yet names none: the topology keeps it as a ghost.
        let ghost = state(Some("rs0"), vec![("c:3", ServerType::RsGhost, None)]);
        ghost.named_set(&ServerAddress::Tcp { host: "c".into(), port: Some(3) }, Err(()));
        assert_eq!(
            ghost.selection_failure(false).unwrap(),
            "c:3 is a replica set member that is not initialized yet (run rs.initiate())"
        );
    }

    #[test]
    fn a_cursor_whose_server_is_gone_is_not_said_to_need_a_primary() {
        // A cursor's next batch goes to the server that opened it: when that one is down, the
        // primary and the secondaries that answer are no use to it, whatever their kind.
        let killed = state(
            Some("rs0"),
            vec![
                ("a:1", ServerType::Unknown, Some("network error: Connection refused")),
                ("b:2", ServerType::RsSecondary, None),
                ("c:3", ServerType::RsPrimary, None),
            ],
        );
        assert_eq!(
            killed.selection_failure(true).unwrap(),
            "a:1 could not be reached (network error: Connection refused); b:2 (RsSecondary), c:3 (RsPrimary) \
             answer, but a cursor reads its next batch only from the server that opened it, which is not among \
             them: read again from the start, which opens a new cursor; is each server running and reachable \
             from here, and are the connection string's hosts and ports right?"
        );
        assert!(!killed.selection_failure(true).unwrap().contains("needs a primary"));
    }
}
