//! `bsonic._core`: the native module behind the `bsonic` Python package.
//!
//! A thin binding layer over `bsonic-core`: conversions, the asyncio bridge and exceptions.
//! Keep logic in the core crate. Every public item must be reflected in
//! `python/bsonic/_core.pyi` (`scripts/check_consistency.py` compares them).

use pyo3::prelude::*;

// The module declares that it needs the GIL: a free-threaded interpreter turns the GIL back on
// when it imports bsonic, with a `RuntimeWarning`, until bsonic is tested without it.
#[pymodule(gil_used = true)]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("CORE_VERSION", bsonic_core::VERSION)?;
    Ok(())
}
