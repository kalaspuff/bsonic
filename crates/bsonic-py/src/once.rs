//! Python objects made once per process and kept ([`Cache`]), and interned strings ([`intern!`]),
//! in a way that a `fork()` cannot leave half made.
//!
//! PyO3's `PyOnceLock` (and its `intern!`, built on it) marks a cell as being filled, then
//! releases the GIL and waits for it again before it runs the code that fills it, so that two
//! threads filling one cannot deadlock. Meanwhile another thread holding the GIL may call
//! `fork()`: the child inherits a cell marked as being filled by a thread it does not have, and its
//! first use of the cell waits forever. That happened to a child forked while another thread made
//! bsonic's first call (the registry of event loops was being made). A [`Cache`] never waits for
//! another thread: a thread makes the value (with the GIL) and stores it if no other thread stored
//! one first, so two threads may both make it and the later one drops its own. Storing is a few
//! instructions that never release the GIL, so a fork cannot come in between (on free-threaded
//! Python, fork() stops other threads only where they run Python code).

use std::sync::OnceLock;

use pyo3::prelude::*;
use pyo3::types::PyString;

/// A value made with the GIL on first use and kept for the life of the process, safe across
/// `fork()` (see the module's documentation): two threads may both make it, and one value is kept.
pub struct Cache<T>(OnceLock<T>);

impl<T> Default for Cache<T> {
    fn default() -> Self {
        Self::new()
    }
}

impl<T> Cache<T> {
    /// An empty cache.
    pub const fn new() -> Self {
        Self(OnceLock::new())
    }

    /// The value, made by `make` if no thread stored one yet.
    pub fn get_or_try_init<E>(&self, _py: Python<'_>, make: impl FnOnce() -> Result<T, E>) -> Result<&T, E> {
        if let Some(value) = self.0.get() {
            return Ok(value);
        }
        // Made with the GIL held (`_py`), and stored without releasing it: a value another thread
        // stored meanwhile is kept, and this one is dropped, with the GIL.
        let made = make()?;
        let lost = self.0.set(made).err();
        drop(lost);
        Ok(self.0.get().expect("a value is stored"))
    }

    /// [`Cache::get_or_try_init`] for a value that is always made.
    pub fn get_or_init(&self, py: Python<'_>, make: impl FnOnce() -> T) -> &T {
        match self.get_or_try_init(py, || Ok::<_, std::convert::Infallible>(make())) {
            Ok(value) => value,
            Err(never) => match never {},
        }
    }
}

impl Cache<Py<PyAny>> {
    /// `attribute` of the module `module`, imported on first use.
    pub fn import<'py>(&self, py: Python<'py>, module: &str, attribute: &str) -> PyResult<&Bound<'py, PyAny>> {
        self.get_or_try_init(py, || Ok::<_, PyErr>(py.import(module)?.getattr(attribute)?.unbind()))
            .map(|value| value.bind(py))
    }
}

impl Cache<Py<PyString>> {
    /// `text` as an interned Python string (see [`intern!`]).
    pub fn interned<'py>(&self, py: Python<'py>, text: &'static str) -> &Bound<'py, PyString> {
        self.get_or_init(py, || PyString::intern(py, text).unbind()).bind(py)
    }
}

/// `intern!(py, "text")`: the interned Python string `"text"`, made once per call site, as PyO3's
/// `intern!` but safe across `fork()` ([`Cache`]).
macro_rules! intern {
    ($py:expr, $text:expr) => {{
        static INTERNED: $crate::once::Cache<::pyo3::Py<::pyo3::types::PyString>> = $crate::once::Cache::new();
        INTERNED.interned($py, $text)
    }};
}
pub(crate) use intern;
