//! The in-memory MongoDB of `bsonic.testing`: `MemoryStore`, which `bsonic.Client(store=...)`
//! connects to (`CoreClient.memory`).

use bsonic_core::ServerVersion;
use bsonic_core::backend::memory::{Fault, MemoryOptions, MemoryStore, Topology, WriteConcernFault, code_name};
use bsonic_core::bson::DateTime;
use bsonic_core::config::duration;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::errors::{ConfigurationError, ShutdownError, ValidationError, error_in};

/// An in-memory MongoDB deployment, which clients share.
#[pyclass(name = "MemoryStore", module = "bsonic._core", frozen)]
pub struct PyMemoryStore {
    store: MemoryStore,
    /// The process that created the store: a fork() child must create its own, since a thread of
    /// the parent may have been running a command (holding the store's locks) at that moment.
    pid: u32,
}

impl PyMemoryStore {
    /// The deployment, refused in a child process forked after the store was created.
    pub fn store(&self) -> PyResult<&MemoryStore> {
        if std::process::id() != self.pid {
            return Err(ShutdownError::new_err(
                "this MemoryStore was created before fork(); create a new MemoryStore in the child process",
            ));
        }
        Ok(&self.store)
    }
}

/// The name of a topology, as `MemoryStore` takes it.
fn topology_name(topology: Topology) -> &'static str {
    match topology {
        Topology::Standalone => "standalone",
        Topology::ReplicaSet => "replica_set",
    }
}

#[pymethods]
impl PyMemoryStore {
    /// An empty deployment that acts as a MongoDB `server_version` (`"7.0"` or `"8.0"`)
    /// `topology` (`"replica_set"` or `"standalone"`), whose transactions are aborted after
    /// `transaction_lifetime` seconds.
    #[new]
    #[pyo3(signature = (*, server_version = "8.0", topology = "replica_set", transaction_lifetime = 60.0))]
    fn new(py: Python<'_>, server_version: &str, topology: &str, transaction_lifetime: f64) -> PyResult<Self> {
        let version = ServerVersion::parse(server_version).ok_or_else(|| {
            ConfigurationError::new_err(format!(
                "server_version must be a MongoDB release such as \"8.0\", got {server_version:?}"
            ))
        })?;
        let topology = Topology::parse(topology).ok_or_else(|| {
            ConfigurationError::new_err(format!("topology must be \"replica_set\" or \"standalone\", got {topology:?}"))
        })?;
        if !(transaction_lifetime.is_finite() && transaction_lifetime > 0.0) {
            return Err(ConfigurationError::new_err("transaction_lifetime must be a positive number of seconds"));
        }
        let options = MemoryOptions {
            server_version: ServerVersion::new(version.major, version.minor, 0),
            topology,
            transaction_lifetime: duration(transaction_lifetime),
        };
        let store = MemoryStore::new(options).map_err(|error| error_in(py, error))?;
        Ok(PyMemoryStore { store, pid: std::process::id() })
    }

    /// The release the deployment follows (`"8.0.0"`).
    #[getter]
    fn server_version(&self) -> String {
        self.store.options().server_version.to_string()
    }

    /// `"replica_set"` or `"standalone"`.
    #[getter]
    fn topology(&self) -> &'static str {
        topology_name(self.store.options().topology)
    }

    /// Seconds a transaction may run before the deployment aborts it.
    #[getter]
    fn transaction_lifetime(&self) -> f64 {
        self.store.options().transaction_lifetime.as_secs_f64()
    }

    /// Adds a fault for the next commands that match it (see `bsonic.testing.inject_fault`).
    #[pyo3(signature = (
        *,
        commands = Vec::new(),
        database = None,
        collection = None,
        app_name = None,
        times = Some(1),
        skip = 0,
        error_code = None,
        message = None,
        error_labels = None,
        close_connection = false,
        lose_response = false,
        write_concern_error = None,
        latency = None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn inject_fault(
        &self,
        commands: Vec<String>,
        database: Option<String>,
        collection: Option<String>,
        app_name: Option<String>,
        times: Option<u32>,
        skip: u32,
        error_code: Option<i32>,
        message: Option<String>,
        error_labels: Option<Vec<String>>,
        close_connection: bool,
        lose_response: bool,
        write_concern_error: Option<&Bound<'_, PyDict>>,
        latency: Option<f64>,
    ) -> PyResult<()> {
        if times == Some(0) {
            return Err(ValidationError::new_err("times must be at least 1 (or None: until the faults are cleared)"));
        }
        let latency = latency
            .map(|seconds| {
                if seconds.is_finite() && seconds >= 0.0 {
                    Ok(duration(seconds))
                } else {
                    Err(ValidationError::new_err("latency must be a non-negative number of seconds"))
                }
            })
            .transpose()?;
        let write_concern_error = write_concern_error
            .map(|error| -> PyResult<WriteConcernFault> {
                let code: i32 = match error.get_item("code")? {
                    Some(code) => code.extract()?,
                    None => 64,
                };
                let code_name: Option<String> = match error.get_item("codeName")? {
                    Some(name) => Some(name.extract()?),
                    None => Some(code_name(code)),
                };
                let message: Option<String> = match error.get_item("errmsg")? {
                    Some(message) => Some(message.extract()?),
                    None => None,
                };
                Ok(WriteConcernFault { code, code_name, message })
            })
            .transpose()?;
        if error_code.is_none()
            && !close_connection
            && !lose_response
            && write_concern_error.is_none()
            && latency.is_none()
        {
            return Err(ValidationError::new_err(
                "a fault needs an error, close_connection, lose_response, a write_concern_error or a latency",
            ));
        }
        self.store()?.inject_fault(Fault {
            commands,
            database,
            collection,
            app_name,
            times,
            skip,
            error_code,
            message,
            error_labels,
            close_connection,
            lose_response,
            write_concern_error,
            latency,
        });
        Ok(())
    }

    /// Removes the injected faults and the `failCommand` fail point.
    fn clear_faults(&self) -> PyResult<()> {
        self.store()?.clear_faults();
        Ok(())
    }

    /// How many injected faults (and fail points) are left.
    #[getter]
    fn pending_faults(&self) -> PyResult<usize> {
        Ok(self.store()?.faults().len())
    }

    /// Deletes the documents TTL indexes say expired at `at` (seconds since the epoch; now when
    /// `None`), and returns how many it deleted.
    #[pyo3(signature = (at = None))]
    fn purge_expired(&self, at: Option<f64>) -> PyResult<u64> {
        let now = match at {
            None => DateTime::now(),
            Some(seconds) if seconds.is_finite() => DateTime::from_millis((seconds * 1000.0).round() as i64),
            Some(_) => return Err(ValidationError::new_err("at must be a finite number of seconds since the epoch")),
        };
        Ok(self.store()?.purge_expired(now))
    }

    /// Drops every database (the faults stay).
    fn reset(&self) -> PyResult<()> {
        self.store()?.reset();
        Ok(())
    }

    /// The code of a MongoDB code name (`"NotWritablePrimary"` is 10107), for the codes faults
    /// use most.
    #[staticmethod]
    fn code_of(name: &str) -> Option<i32> {
        bsonic_core::backend::memory::code_of(name)
    }

    fn __repr__(&self) -> String {
        let options = self.store.options();
        format!(
            "<bsonic.testing.MemoryStore MongoDB {}.{} {}>",
            options.server_version.major,
            options.server_version.minor,
            topology_name(options.topology)
        )
    }
}
