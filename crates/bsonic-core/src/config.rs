//! Client configuration, deserialized from the dictionaries that the Python layer builds
//! (`Client.to_core()`): field names are the Python names, durations are float seconds.
//!
//! The connection string (`uri`) carries what MongoDB's connection string format defines
//! (hosts, SRV, TLS, authentication, the replica set, read and write concerns, ...), but for the
//! options of features bsonic is built without (`authMechanism=MONGODB-AWS` and `GSSAPI`,
//! `MONGODB-OIDC` in Azure and GCP environments, SOCKS5 proxies, `tlsCertificateKeyFilePassword`,
//! `zstd` compression, `tlsAllowInvalidHostnames` and `tlsDisableOCSPEndpointCheck`), which fail with a
//! configuration error; the other fields override what it says when they are given.

use std::collections::BTreeMap;
use std::fmt;
use std::time::Duration;

use serde::Deserialize;

use crate::error::{Error, Result};

/// The connection string used when none is given.
pub const DEFAULT_URI: &str = "mongodb://localhost:27017";

/// The read preference modes, as MongoDB names them.
pub const READ_PREFERENCES: [&str; 5] = ["primary", "primaryPreferred", "secondary", "secondaryPreferred", "nearest"];

/// The read concern levels, as MongoDB names them.
pub const READ_CONCERNS: [&str; 5] = ["local", "majority", "linearizable", "available", "snapshot"];

/// The shortest `max_staleness` MongoDB accepts, in seconds.
pub const MIN_MAX_STALENESS: f64 = 90.0;

/// The wire compressors this build supports.
pub const COMPRESSORS: [&str; 2] = ["snappy", "zlib"];

/// The `w` of a write concern: a number of members, or a name (`"majority"`, a tag set).
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(untagged)]
pub enum Acknowledgment {
    /// Acknowledged by this many members (0: unacknowledged, which bsonic refuses).
    Nodes(u32),
    /// `"majority"`, or the name of a custom write concern (a tag set).
    Name(String),
}

/// A write concern.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct WriteConcernConfig {
    /// How many members (or which) acknowledge a write.
    pub w: Option<Acknowledgment>,
    /// Whether writes are acknowledged only once they are in the on-disk journal.
    pub journal: Option<bool>,
    /// How long the server waits for the acknowledgments, in seconds.
    pub timeout: Option<f64>,
}

/// A read preference: which members of a replica set serve reads.
#[derive(Clone, Debug, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct ReadPreferenceConfig {
    /// The mode (one of [`READ_PREFERENCES`]).
    pub mode: String,
    /// Tag sets, in order of preference: a member matches a set when it has each of the set's
    /// tags, and `{}` matches every member. Not with `"primary"`.
    #[serde(default)]
    pub tags: Vec<BTreeMap<String, String>>,
    /// How far behind the primary a secondary may be, in seconds (at least
    /// [`MIN_MAX_STALENESS`]). Not with `"primary"`.
    #[serde(default)]
    pub max_staleness: Option<f64>,
}

impl ReadPreferenceConfig {
    /// A read preference of `mode`, without tags or a staleness limit.
    pub fn mode(mode: impl Into<String>) -> Self {
        Self { mode: mode.into(), tags: Vec::new(), max_staleness: None }
    }

    /// What is wrong with it, if anything.
    fn check(&self) -> std::result::Result<(), String> {
        if !READ_PREFERENCES.contains(&self.mode.as_str()) {
            return Err(format!(
                "the read preference mode must be one of {}, got {:?}",
                READ_PREFERENCES.join(", "),
                self.mode
            ));
        }
        if self.mode == "primary" && (!self.tags.is_empty() || self.max_staleness.is_some()) {
            return Err("read preference \"primary\" takes no tags and no max_staleness: they choose among \
                        secondaries"
                .to_owned());
        }
        match self.max_staleness {
            Some(seconds) if !(seconds.is_finite() && seconds >= MIN_MAX_STALENESS) => Err(format!(
                "max_staleness must be at least {MIN_MAX_STALENESS} seconds (MongoDB's minimum), got {seconds}"
            )),
            _ => Ok(()),
        }
    }
}

/// What is wrong with a read concern level, if anything.
fn check_read_concern(level: &str) -> std::result::Result<(), String> {
    if READ_CONCERNS.contains(&level) {
        return Ok(());
    }
    Err(format!("read_concern must be one of {}, got {level:?}", READ_CONCERNS.join(", ")))
}

impl WriteConcernConfig {
    /// What is wrong with it, if anything.
    fn check(&self) -> std::result::Result<(), String> {
        if self.w == Some(Acknowledgment::Nodes(0)) {
            return Err("write_concern w=0 (unacknowledged writes) is not supported: bsonic reports the outcome of \
                        every write"
                .to_owned());
        }
        if matches!(&self.w, Some(Acknowledgment::Name(name)) if name.is_empty()) {
            return Err("write_concern w must be a number of members, \"majority\" or a tag set name".to_owned());
        }
        match self.timeout {
            Some(value) if !(value.is_finite() && value > 0.0) => {
                Err(format!("write_concern timeout must be a positive number of seconds, got {value}"))
            }
            _ => Ok(()),
        }
    }
}

/// The read preference, read concern and write concern of a database, a collection or a call:
/// each one given replaces the client's.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct Concerns {
    /// Which members serve reads.
    pub read_preference: Option<ReadPreferenceConfig>,
    /// The read concern level (one of [`READ_CONCERNS`]).
    pub read_concern: Option<String>,
    /// How writes are acknowledged.
    pub write_concern: Option<WriteConcernConfig>,
}

impl Concerns {
    /// Whether none is given.
    pub fn is_empty(&self) -> bool {
        self.read_preference.is_none() && self.read_concern.is_none() && self.write_concern.is_none()
    }

    /// Checks each one given ([`ErrorKind::InvalidArgument`](crate::error::ErrorKind)).
    pub fn validate(&self) -> Result<()> {
        if let Some(preference) = &self.read_preference {
            preference.check().map_err(Error::invalid_argument)?;
        }
        if let Some(level) = &self.read_concern {
            check_read_concern(level).map_err(Error::invalid_argument)?;
        }
        if let Some(concern) = &self.write_concern {
            concern.check().map_err(Error::invalid_argument)?;
        }
        Ok(())
    }
}

/// Client settings.
#[derive(Clone, Deserialize, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub struct ClientConfig {
    /// The connection string (`mongodb://...` or `mongodb+srv://...`).
    pub uri: String,
    /// The application name sent to the server (it shows up in its logs and `currentOp`).
    pub app_name: Option<String>,
    /// The user to authenticate as (instead of the one in the connection string).
    pub username: Option<String>,
    /// The user's password (never printed: `Debug` hides it).
    pub password: Option<String>,
    /// The database that holds the user's credentials.
    pub auth_source: Option<String>,
    /// Time limit for establishing a connection, in seconds.
    pub connect_timeout: Option<f64>,
    /// How long an operation waits for a suitable server, in seconds.
    pub server_selection_timeout: Option<f64>,
    /// Time limit of each operation on the client, in seconds (`None`: no limit).
    pub timeout: Option<f64>,
    /// The largest number of connections per server.
    pub max_pool_size: Option<u32>,
    /// The number of connections per server kept open.
    pub min_pool_size: Option<u32>,
    /// How long a connection may stay idle in the pool, in seconds.
    pub max_idle_time: Option<f64>,
    /// Whether reads are retried once after a network error or a failover.
    pub retry_reads: Option<bool>,
    /// Whether writes are retried once after a network error or a failover.
    pub retry_writes: Option<bool>,
    /// Connect to the one host given, whatever the topology.
    pub direct_connection: Option<bool>,
    /// Which members serve reads.
    pub read_preference: Option<ReadPreferenceConfig>,
    /// The read concern level (one of [`READ_CONCERNS`]).
    pub read_concern: Option<String>,
    /// The write concern.
    pub write_concern: Option<WriteConcernConfig>,
    /// Wire compressors to offer the server, in order of preference.
    pub compressors: Option<Vec<String>>,
    /// Operations slower than this (seconds) emit `operation.slow`; 0 disables it.
    pub slow_operation_threshold: f64,
    /// Events buffered for the Python layer before new ones are dropped.
    pub event_capacity: usize,
}

impl Default for ClientConfig {
    fn default() -> Self {
        Self {
            uri: DEFAULT_URI.to_owned(),
            app_name: None,
            username: None,
            password: None,
            auth_source: None,
            connect_timeout: None,
            server_selection_timeout: None,
            timeout: None,
            max_pool_size: None,
            min_pool_size: None,
            max_idle_time: None,
            retry_reads: None,
            retry_writes: None,
            direct_connection: None,
            read_preference: None,
            read_concern: None,
            write_concern: None,
            compressors: None,
            slow_operation_threshold: 0.0,
            event_capacity: 10_000,
        }
    }
}

impl fmt::Debug for ClientConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ClientConfig")
            .field("uri", &redact_uri(&self.uri))
            .field("app_name", &self.app_name)
            .field("username", &self.username)
            .field("password", &self.password.as_ref().map(|_| "<redacted>"))
            .field("auth_source", &self.auth_source)
            .field("connect_timeout", &self.connect_timeout)
            .field("server_selection_timeout", &self.server_selection_timeout)
            .field("timeout", &self.timeout)
            .field("max_pool_size", &self.max_pool_size)
            .field("min_pool_size", &self.min_pool_size)
            .field("max_idle_time", &self.max_idle_time)
            .field("retry_reads", &self.retry_reads)
            .field("retry_writes", &self.retry_writes)
            .field("direct_connection", &self.direct_connection)
            .field("read_preference", &self.read_preference)
            .field("read_concern", &self.read_concern)
            .field("write_concern", &self.write_concern)
            .field("compressors", &self.compressors)
            .field("slow_operation_threshold", &self.slow_operation_threshold)
            .field("event_capacity", &self.event_capacity)
            .finish()
    }
}

/// `uri` with the password of its user information and the values of secret options replaced
/// by `***` (`mongodb://ada:***@db.example.com/?tlsCertificateKeyFilePassword=***`), for
/// messages, events and `repr()`.
///
/// A connection string whose user information is not percent-encoded as it must be (a password
/// with `/` or `?` in it) cannot be told apart from one with an `@` in its path or query: then
/// everything before the last `@` is hidden, which hides too much rather than a password. A
/// string without a scheme (`ada:secret@localhost`, a mistake the configuration error names) is
/// redacted the same way.
pub fn redact_uri(uri: &str) -> String {
    redact_options(&redact_userinfo(uri))
}

/// Options of a connection string whose values are secrets, in lower case (names are
/// case-insensitive): a TLS key's password, a SOCKS5 proxy's password, and the properties of an
/// authentication mechanism (`AWS_SESSION_TOKEN:...`).
const SECRET_OPTIONS: [&str; 4] =
    ["authmechanismproperties", "proxypassword", "sslclientcertificatekeypassword", "tlscertificatekeyfilepassword"];

/// `uri` with the values of [`SECRET_OPTIONS`] replaced by `***`.
fn redact_options(uri: &str) -> String {
    let Some(start) = uri.find('?') else {
        return uri.to_owned();
    };
    let mut redacted = String::with_capacity(uri.len());
    redacted.push_str(&uri[..=start]);
    let mut rest = &uri[start + 1..];
    loop {
        // `&` separates options, and `;` too in older connection strings.
        let end = rest.find(['&', ';']).unwrap_or(rest.len());
        match rest[..end].split_once('=') {
            Some((name, _)) if SECRET_OPTIONS.contains(&name.to_ascii_lowercase().as_str()) => {
                redacted.push_str(name);
                redacted.push_str("=***");
            }
            _ => redacted.push_str(&rest[..end]),
        }
        let Some(separator) = rest[end..].chars().next() else {
            return redacted;
        };
        redacted.push(separator);
        rest = &rest[end + 1..];
    }
}

/// `uri` with the password of its user info replaced by `***`.
fn redact_userinfo(uri: &str) -> String {
    let (scheme, rest) = match uri.split_once("://") {
        Some((scheme, rest)) => (&uri[..scheme.len() + 3], rest),
        None => ("", uri),
    };
    let authority_end = rest.find(['/', '?']).unwrap_or(rest.len());
    if let Some(at) = rest[..authority_end].rfind('@') {
        return match rest[..at].split_once(':') {
            Some((user, _)) => format!("{scheme}{user}:***{}", &rest[at..]),
            None => uri.to_owned(),
        };
    }
    match rest.rfind('@') {
        Some(at) => format!("{scheme}***{}", &rest[at..]),
        None => uri.to_owned(),
    }
}

/// The longest duration bsonic waits for anything (about 31 years): longer ones mean no limit in
/// practice and are capped, since `Duration` and `Instant` arithmetic panics past their range.
pub const MAX_DURATION: Duration = Duration::from_secs(1_000_000_000);

/// `seconds` as a duration: capped at [`MAX_DURATION`], and zero for negative or NaN values.
pub fn duration(seconds: f64) -> Duration {
    if seconds.is_nan() || seconds <= 0.0 {
        return Duration::ZERO;
    }
    Duration::try_from_secs_f64(seconds).map_or(MAX_DURATION, |duration| duration.min(MAX_DURATION))
}

fn positive(name: &str, value: Option<f64>) -> Result<()> {
    match value {
        Some(value) if !(value.is_finite() && value > 0.0) => {
            Err(Error::config(format!("{name} must be a positive number of seconds, got {value}")))
        }
        _ => Ok(()),
    }
}

/// The longest application name MongoDB takes in a handshake, in bytes of UTF-8.
pub(crate) const MAX_APP_NAME: usize = 128;

/// Refuses an application name the server would refuse in every handshake: a client with one
/// connects to no server, and only says so once server selection gives up.
pub(crate) fn check_app_name(name: &str, what: &str) -> Result<()> {
    if name.len() > MAX_APP_NAME {
        return Err(Error::config(format!(
            "{what} is {} bytes long (in UTF-8), and MongoDB refuses to connect with one longer than {MAX_APP_NAME}: \
             shorten it",
            name.len()
        )));
    }
    Ok(())
}

impl ClientConfig {
    /// Checks every field (the connection string itself is parsed when connecting). Messages
    /// name the field and what is allowed.
    pub fn validate(&self) -> Result<()> {
        if !(self.uri.starts_with("mongodb://") || self.uri.starts_with("mongodb+srv://")) {
            return Err(Error::config(format!(
                "the connection string must start with mongodb:// or mongodb+srv://, got {:?}",
                redact_uri(&self.uri)
            )));
        }
        positive("connect_timeout", self.connect_timeout)?;
        positive("server_selection_timeout", self.server_selection_timeout)?;
        positive("timeout", self.timeout)?;
        positive("max_idle_time", self.max_idle_time)?;
        if self.max_pool_size == Some(0) {
            return Err(Error::config("max_pool_size must be at least 1"));
        }
        if let (Some(min), Some(max)) = (self.min_pool_size, self.max_pool_size)
            && min > max
        {
            return Err(Error::config(format!("min_pool_size ({min}) must not be larger than max_pool_size ({max})")));
        }
        if let Some(preference) = &self.read_preference {
            preference.check().map_err(Error::config)?;
        }
        if let Some(level) = &self.read_concern {
            check_read_concern(level).map_err(Error::config)?;
        }
        if let Some(concern) = &self.write_concern {
            concern.check().map_err(Error::config)?;
        }
        for compressor in self.compressors.iter().flatten() {
            if !COMPRESSORS.contains(&compressor.as_str()) {
                return Err(Error::config(format!(
                    "compressors may contain {}, got {compressor:?}",
                    COMPRESSORS.join(" and ")
                )));
            }
        }
        if self.password.is_some() && self.username.is_none() {
            return Err(Error::config("password requires username"));
        }
        if let Some(name) = &self.app_name {
            check_app_name(name, "app_name")?;
        }
        if !(self.slow_operation_threshold.is_finite() && self.slow_operation_threshold >= 0.0) {
            return Err(Error::config(format!(
                "slow_operation_threshold must be a non-negative number of seconds, got {}",
                self.slow_operation_threshold
            )));
        }
        if self.event_capacity == 0 {
            return Err(Error::config("event_capacity must be at least 1"));
        }
        Ok(())
    }

    /// [`Self::timeout`] as a duration (capped at [`MAX_DURATION`]).
    pub fn timeout(&self) -> Option<Duration> {
        self.timeout.map(duration)
    }

    /// [`Self::slow_operation_threshold`] as a duration, `None` when disabled.
    pub fn slow_operation_threshold(&self) -> Option<Duration> {
        (self.slow_operation_threshold > 0.0).then(|| duration(self.slow_operation_threshold))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn application_names_longer_than_the_server_takes_are_refused() {
        let named = |name: String| ClientConfig { app_name: Some(name), ..Default::default() }.validate();
        assert_eq!(named("x".repeat(MAX_APP_NAME)), Ok(()));
        let message = named("x".repeat(MAX_APP_NAME + 1)).unwrap_err().into_info().message;
        assert!(message.starts_with("app_name is 129 bytes long"), "{message}");
        // Bytes of UTF-8, not characters: 65 of these are 130 bytes.
        assert!(named("é".repeat(65)).is_err());
    }

    #[test]
    fn defaults_validate_and_bad_values_are_refused() {
        assert_eq!(ClientConfig::default().validate(), Ok(()));
        let refused = |config: ClientConfig| config.validate().unwrap_err().into_info().message;
        assert!(refused(ClientConfig { uri: "localhost:27017".into(), ..Default::default() }).contains("mongodb://"));
        assert!(
            refused(ClientConfig { timeout: Some(-1.0), ..Default::default() }).contains("timeout must be a positive")
        );
        assert!(
            refused(ClientConfig { min_pool_size: Some(5), max_pool_size: Some(2), ..Default::default() })
                .contains("min_pool_size (5)")
        );
        assert!(
            refused(ClientConfig {
                read_preference: Some(ReadPreferenceConfig::mode("secondaries")),
                ..Default::default()
            })
            .contains("primaryPreferred")
        );
        assert!(
            refused(ClientConfig { read_concern: Some("strong".into()), ..Default::default() }).contains("majority")
        );
        assert!(
            refused(ClientConfig { compressors: Some(vec!["zstd".into()]), ..Default::default() }).contains("zlib")
        );
        let unacknowledged = WriteConcernConfig { w: Some(Acknowledgment::Nodes(0)), ..Default::default() };
        assert!(refused(ClientConfig { write_concern: Some(unacknowledged), ..Default::default() }).contains("w=0"));
        assert!(refused(ClientConfig { password: Some("x".into()), ..Default::default() }).contains("username"));
        assert!(refused(ClientConfig { event_capacity: 0, ..Default::default() }).contains("event_capacity"));
        assert!(refused(ClientConfig { max_pool_size: Some(0), ..Default::default() }).contains("at least 1"));
    }

    #[test]
    fn read_preferences_and_concerns_are_checked() {
        let refused = |concerns: Concerns| {
            let error = concerns.validate().unwrap_err();
            assert_eq!(error.kind, crate::error::ErrorKind::InvalidArgument);
            error.into_info().message
        };
        let preference = |mode: &str, tags: Vec<BTreeMap<String, String>>, max_staleness: Option<f64>| Concerns {
            read_preference: Some(ReadPreferenceConfig { mode: mode.into(), tags, max_staleness }),
            ..Concerns::default()
        };
        let east = BTreeMap::from([("region".to_owned(), "east".to_owned())]);
        assert_eq!(preference("secondary", vec![east.clone(), BTreeMap::new()], Some(90.0)).validate(), Ok(()));
        assert_eq!(preference("nearest", Vec::new(), None).validate(), Ok(()));
        assert!(refused(preference("primary", vec![east], None)).contains("takes no tags"));
        assert!(refused(preference("primary", Vec::new(), Some(120.0))).contains("takes no tags and no max_staleness"));
        assert!(refused(preference("secondary", Vec::new(), Some(89.0))).contains("at least 90"));
        assert!(refused(preference("secondary", Vec::new(), Some(f64::NAN))).contains("at least 90"));
        assert!(refused(preference("Secondary", Vec::new(), None)).contains("secondaryPreferred"));
        assert!(refused(Concerns { read_concern: Some("strong".into()), ..Concerns::default() }).contains("majority"));
        let unacknowledged = WriteConcernConfig { w: Some(Acknowledgment::Nodes(0)), ..Default::default() };
        assert!(refused(Concerns { write_concern: Some(unacknowledged), ..Concerns::default() }).contains("w=0"));
        let no_time = WriteConcernConfig { timeout: Some(0.0), ..Default::default() };
        assert!(refused(Concerns { write_concern: Some(no_time), ..Concerns::default() }).contains("timeout"));
        assert!(Concerns::default().is_empty());
        assert_eq!(Concerns::default().validate(), Ok(()));
    }

    #[test]
    fn durations_are_capped() {
        assert_eq!(duration(1.5), Duration::from_millis(1500));
        assert_eq!(duration(-1.0), Duration::ZERO);
        assert_eq!(duration(f64::NAN), Duration::ZERO);
        for huge in [2e9, 1e300, f64::INFINITY] {
            assert_eq!(duration(huge), MAX_DURATION, "{huge}");
        }
    }

    #[test]
    fn passwords_are_not_printed() {
        let config = ClientConfig {
            uri: "mongodb://ada:very-secret@db.example.com:27017/app?authSource=admin".into(),
            username: Some("ada".into()),
            password: Some("also-secret".into()),
            ..Default::default()
        };
        let printed = format!("{config:?}");
        assert!(!printed.contains("secret"), "{printed}");
        assert!(printed.contains("mongodb://ada:***@db.example.com:27017/app?authSource=admin"), "{printed}");
    }

    #[test]
    fn uris_are_redacted() {
        assert_eq!(redact_uri("mongodb://localhost"), "mongodb://localhost");
        assert_eq!(redact_uri("mongodb://ada@localhost/"), "mongodb://ada@localhost/");
        assert_eq!(
            redact_uri("mongodb+srv://ada:p%40ss@cluster.example.com"),
            "mongodb+srv://ada:***@cluster.example.com"
        );
        assert_eq!(redact_uri("mongodb://ada:p@ss@localhost/db"), "mongodb://ada:***@localhost/db");
        // Not percent-encoded as it must be: everything before the last `@` is hidden.
        assert_eq!(redact_uri("mongodb://ada:pa/ss@localhost"), "mongodb://***@localhost");
        assert_eq!(redact_uri("mongodb://h1,h2/?appName=a@b"), "mongodb://***@b");
        assert_eq!(redact_uri("not a uri"), "not a uri");
        // Without a scheme, as the configuration error quotes it.
        assert_eq!(redact_uri("ada:secret@localhost:27017"), "ada:***@localhost:27017");
        assert_eq!(redact_uri("ada:se/cret@localhost"), "***@localhost");
        assert_eq!(redact_uri("localhost:27017"), "localhost:27017");
    }

    #[test]
    fn redacting_hides_secret_options() {
        assert_eq!(
            redact_uri("mongodb://localhost/?tls=true&tlsCertificateKeyFilePassword=s3cret&appName=app"),
            "mongodb://localhost/?tls=true&tlsCertificateKeyFilePassword=***&appName=app"
        );
        assert_eq!(
            redact_uri(
                "mongodb://ada:pw@localhost/db?authMechanism=MONGODB-AWS&authMechanismProperties=AWS_SESSION_TOKEN:t0ken"
            ),
            "mongodb://ada:***@localhost/db?authMechanism=MONGODB-AWS&authMechanismProperties=***"
        );
        assert_eq!(
            redact_uri("mongodb://h/?PROXYPASSWORD=x;proxyUsername=u"),
            "mongodb://h/?PROXYPASSWORD=***;proxyUsername=u"
        );
        assert_eq!(
            redact_uri("mongodb://h/?sslClientCertificateKeyPassword=x&"),
            "mongodb://h/?sslClientCertificateKeyPassword=***&"
        );
        assert_eq!(
            redact_uri("mongodb://h/?appName=a&tlsCertificateKeyFilePassword"),
            "mongodb://h/?appName=a&tlsCertificateKeyFilePassword"
        );
        assert_eq!(redact_uri("mongodb://h/?"), "mongodb://h/?");
        let config = ClientConfig { uri: "ada:secret@localhost:27017".into(), ..Default::default() };
        let error = config.validate().unwrap_err();
        assert!(error.message.contains("mongodb://") && !error.message.contains("secret"), "{}", error.message);
        assert!(!format!("{config:?}").contains("secret"));
    }
}
