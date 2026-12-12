//! Faults injected into the commands of an in-memory deployment: errors, closed connections, lost
//! answers, write concern errors and latency, as MongoDB's `failCommand` fail point makes them
//! (and lost answers, which it cannot).

use std::time::Duration;

use bson::{RawBsonRef, RawDocument};

use crate::backend::Namespace;
use crate::error::{Error, Result};

/// A write concern error a fault reports after the write was applied.
#[derive(Clone, Debug, PartialEq)]
pub struct WriteConcernFault {
    /// The code (64, `WriteConcernFailed`).
    pub code: i32,
    /// The code's name.
    pub code_name: Option<String>,
    /// The message.
    pub message: Option<String>,
}

/// A fault for the next commands that match it ([`MemoryStore::inject_fault`](super::MemoryStore::inject_fault)).
///
/// A command matches when its name is one of [`Fault::commands`] (or that list is empty), it runs
/// on the database and collection given (when given), and its client has the application name
/// given (when given). Every attempt is a command: a read or a write the client retries after
/// the fault meets the fault again, as long as it has times left.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Fault {
    /// The names of the commands (`"insert"`, `"find"`, `"getMore"`, `"update"`, `"delete"`,
    /// `"findAndModify"`, `"aggregate"`, `"commitTransaction"`, ...); every command when empty.
    pub commands: Vec<String>,
    /// Only commands on this database.
    pub database: Option<String>,
    /// Only commands on this collection.
    pub collection: Option<String>,
    /// Only commands of clients with this application name.
    pub app_name: Option<String>,
    /// How many commands it applies to (`None`: every one until it is cleared).
    pub times: Option<u32>,
    /// How many matching commands to let through before it applies.
    pub skip: u32,
    /// Fail the command with this error code, without running it.
    pub error_code: Option<i32>,
    /// The error's message (MongoDB's own for `failCommand` when `None`).
    pub message: Option<String>,
    /// The error's labels; `None`: those MongoDB and the driver add (`RetryableWriteError` on a
    /// retryable write's retryable error, `TransientTransactionError` in a transaction).
    pub error_labels: Option<Vec<String>>,
    /// Close the connection before the command runs: nothing is applied, and the client sees a
    /// network error.
    pub close_connection: bool,
    /// Run the command, then lose its answer as a dropped connection does: the client sees a
    /// network error although the write was applied (and a retried write is not applied twice).
    pub lose_response: bool,
    /// Run the command, then report this write concern error.
    pub write_concern_error: Option<WriteConcernFault>,
    /// Wait this long before the command runs (or fails).
    pub latency: Option<Duration>,
}

impl Fault {
    /// The fault of a `configureFailPoint` command for `failCommand`, or `None` for its mode
    /// `"off"`.
    pub(super) fn from_fail_point(command: &RawDocument) -> Result<Option<Fault>> {
        let name = command.get_str("configureFailPoint").map_err(|_| bad_value("configureFailPoint takes a name"))?;
        if name != "failCommand" {
            return Err(Error::unsupported(format!(
                "bsonic's in-memory MongoDB does not implement the fail point {name:?} (only \"failCommand\"); run \
                 this against a MongoDB server"
            )));
        }
        let mut fault = Fault::default();
        match command.get("mode").ok().flatten() {
            Some(RawBsonRef::String("off")) => return Ok(None),
            Some(RawBsonRef::String("alwaysOn")) => {}
            Some(RawBsonRef::Document(mode)) => {
                if let Some(times) = mode.get("times").ok().flatten() {
                    fault.times = Some(count(times, "times")?);
                } else if let Some(skip) = mode.get("skip").ok().flatten() {
                    fault.skip = count(skip, "skip")?;
                } else {
                    return Err(Error::unsupported(
                        "bsonic's in-memory MongoDB implements the fail point modes \"off\", \"alwaysOn\", {times: n} \
                         and {skip: n}; run this against a MongoDB server",
                    ));
                }
            }
            _ => return Err(bad_value("'mode' must be one of 'off', 'alwaysOn', 'times', and 'skip'")),
        }
        let data = match command.get("data").ok().flatten() {
            Some(RawBsonRef::Document(data)) => data,
            _ => return Err(bad_value("failCommand needs data with failCommands")),
        };
        for element in data.iter() {
            let (key, value) = element.map_err(|error| bad_value(format!("invalid fail point data: {error}")))?;
            match key.as_str() {
                "failCommands" => {
                    let RawBsonRef::Array(names) = value else {
                        return Err(bad_value("failCommands must be an array of command names"));
                    };
                    for name in names {
                        match name {
                            Ok(RawBsonRef::String(name)) => fault.commands.push(name.to_owned()),
                            _ => return Err(bad_value("failCommands must be an array of command names")),
                        }
                    }
                }
                "appName" => fault.app_name = value.as_str().map(str::to_owned),
                "errorCode" => fault.error_code = Some(integer(value, "errorCode")?),
                "errorLabels" => {
                    let RawBsonRef::Array(labels) = value else {
                        return Err(bad_value("errorLabels must be an array of strings"));
                    };
                    fault.error_labels =
                        Some(labels.into_iter().filter_map(|label| label.ok()?.as_str().map(str::to_owned)).collect());
                }
                "closeConnection" => fault.close_connection = value.as_bool().unwrap_or(false),
                "blockConnection" => {
                    if value.as_bool() == Some(false) {
                        fault.latency = None;
                    } else if fault.latency.is_none() {
                        fault.latency = Some(Duration::ZERO);
                    }
                }
                "blockTimeMS" => {
                    let millis = integer(value, "blockTimeMS")?;
                    fault.latency = Some(Duration::from_millis(u64::try_from(millis).unwrap_or(0)));
                }
                "writeConcernError" => {
                    let RawBsonRef::Document(error) = value else {
                        return Err(bad_value("writeConcernError must be a document"));
                    };
                    fault.write_concern_error = Some(WriteConcernFault {
                        code: error
                            .get("code")
                            .ok()
                            .flatten()
                            .map(|code| integer(code, "code"))
                            .transpose()?
                            .unwrap_or(64),
                        code_name: error.get_str("codeName").ok().map(str::to_owned),
                        message: error.get_str("errmsg").ok().map(str::to_owned),
                    });
                }
                "namespace" => {
                    if let Some((database, collection)) = value.as_str().and_then(|text| text.split_once('.')) {
                        fault.database = Some(database.to_owned());
                        fault.collection = Some(collection.to_owned());
                    }
                }
                "failInternalCommands" | "errmsg" => {
                    if key.as_str() == "errmsg" {
                        fault.message = value.as_str().map(str::to_owned);
                    }
                }
                other => {
                    return Err(Error::unsupported(format!(
                        "bsonic's in-memory MongoDB does not implement the failCommand option {other:?}; run this \
                         against a MongoDB server"
                    )));
                }
            }
        }
        if fault.latency == Some(Duration::ZERO) {
            fault.latency = None;
        }
        Ok(Some(fault))
    }

    /// Whether the fault applies to `command` on `namespace` of a client named `app_name`.
    fn matches(&self, command: &str, namespace: Option<&Namespace>, app_name: Option<&str>) -> bool {
        (self.commands.is_empty() || self.commands.iter().any(|name| name == command))
            && self
                .database
                .as_deref()
                .is_none_or(|database| namespace.is_some_and(|namespace| namespace.database == database))
            && self
                .collection
                .as_deref()
                .is_none_or(|collection| namespace.is_some_and(|namespace| namespace.collection == collection))
            && self.app_name.as_deref().is_none_or(|name| app_name == Some(name))
    }
}

/// The faults of a deployment: the `failCommand` fail point (one, which each `configureFailPoint`
/// replaces) and those injected.
#[derive(Debug, Default)]
pub(super) struct Faults {
    /// The `failCommand` fail point.
    pub fail_command: Option<Fault>,
    /// The injected faults, in the order they were injected.
    pub injected: Vec<Fault>,
}

impl Faults {
    /// The fault that applies to the next command, counted against its times.
    pub(super) fn take(
        &mut self,
        command: &str,
        namespace: Option<&Namespace>,
        app_name: Option<&str>,
    ) -> Option<Fault> {
        let slots = self.fail_command.iter_mut().chain(self.injected.iter_mut());
        let mut found = None;
        for fault in slots {
            if !fault.matches(command, namespace, app_name) {
                continue;
            }
            if fault.skip > 0 {
                fault.skip -= 1;
                continue;
            }
            if let Some(times) = &mut fault.times {
                *times = times.saturating_sub(1);
            }
            found = Some(fault.clone());
            break;
        }
        if self.fail_command.as_ref().is_some_and(|fault| fault.times == Some(0)) {
            self.fail_command = None;
        }
        self.injected.retain(|fault| fault.times != Some(0));
        found
    }
}

/// MongoDB's error codes that faults use most, with their names.
const CODES: &[(i32, &str)] = &[
    (1, "InternalError"),
    (2, "BadValue"),
    (6, "HostUnreachable"),
    (7, "HostNotFound"),
    (8, "UnknownError"),
    (9, "FailedToParse"),
    (11, "UserNotFound"),
    (13, "Unauthorized"),
    (18, "AuthenticationFailed"),
    (20, "IllegalOperation"),
    (24, "LockTimeout"),
    (26, "NamespaceNotFound"),
    (43, "CursorNotFound"),
    (47, "NoMatchingDocument"),
    (48, "NamespaceExists"),
    (50, "MaxTimeMSExpired"),
    (59, "CommandNotFound"),
    (64, "WriteConcernFailed"),
    (67, "CannotCreateIndex"),
    (73, "InvalidNamespace"),
    (89, "NetworkTimeout"),
    (91, "ShutdownInProgress"),
    (100, "UnsatisfiableWriteConcern"),
    (112, "WriteConflict"),
    (123, "NotAReplicaSet"),
    (133, "FailedToSatisfyReadPreference"),
    (134, "ReadConcernMajorityNotAvailableYet"),
    (189, "PrimarySteppedDown"),
    (197, "InvalidIndexSpecificationOption"),
    (251, "NoSuchTransaction"),
    (260, "InvalidResumeToken"),
    (262, "ExceededTimeLimit"),
    (263, "OperationNotSupportedInTransaction"),
    (280, "ChangeStreamFatalError"),
    (286, "ChangeStreamHistoryLost"),
    (9001, "SocketException"),
    (10107, "NotWritablePrimary"),
    (11000, "DuplicateKey"),
    (11600, "InterruptedAtShutdown"),
    (11601, "Interrupted"),
    (11602, "InterruptedDueToReplStateChange"),
    (13435, "NotPrimaryNoSecondaryOk"),
    (13436, "NotPrimaryOrSecondary"),
];

/// The name MongoDB gives an error code (`codeName`): its own for the codes faults use most and
/// those of the query engine, else `Location<code>`.
pub fn code_name(code: i32) -> String {
    match CODES.iter().find(|(known, _)| *known == code) {
        Some((_, name)) => (*name).to_owned(),
        None => crate::mql::error::code_name(code).into_owned(),
    }
}

/// The code of a code name (`"NotWritablePrimary"` is 10107), for the codes [`code_name`] names.
pub fn code_of(name: &str) -> Option<i32> {
    CODES.iter().find(|(_, known)| *known == name).map(|(code, _)| *code)
}

fn bad_value(message: impl Into<String>) -> Error {
    Error::server(2, Some("BadValue".to_owned()), message)
}

fn integer(value: RawBsonRef<'_>, field: &str) -> Result<i32> {
    match value {
        RawBsonRef::Int32(number) => Ok(number),
        RawBsonRef::Int64(number) => i32::try_from(number).map_err(|_| bad_value(format!("{field} is out of range"))),
        RawBsonRef::Double(number) if number.fract() == 0.0 => Ok(number as i32),
        _ => Err(bad_value(format!("{field} must be a number"))),
    }
}

fn count(value: RawBsonRef<'_>, field: &str) -> Result<u32> {
    let number = integer(value, field)?;
    u32::try_from(number).map_err(|_| bad_value(format!("{field} must be at least 0")))
}
