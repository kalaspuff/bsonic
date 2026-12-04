//! A throwaway prototype for bsonic's decoding and encoding paths (see
//! docs/design/performance.md). Not production code: it skips most BSON types, error paths are
//! coarse, and it reaches into CPython's layout where that is faster.

use pyo3::prelude::*;

mod decode;
mod encode;
mod fetch;
mod gil;
mod objectid;
mod plan;
mod reader;
mod runtime;

#[pymodule(gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<objectid::ObjectId>()?;
    m.add_class::<plan::Plan>()?;
    m.add_function(wrap_pyfunction!(decode::configure, m)?)?;
    m.add_function(wrap_pyfunction!(decode::decode_dicts, m)?)?;
    m.add_function(wrap_pyfunction!(decode::decode_models, m)?)?;
    m.add_function(wrap_pyfunction!(decode::decode_dicts_bson_crate, m)?)?;
    m.add_function(wrap_pyfunction!(encode::encode_models, m)?)?;
    m.add_function(wrap_pyfunction!(encode::encode_model, m)?)?;
    m.add_function(wrap_pyfunction!(encode::encode_dicts, m)?)?;
    m.add_class::<fetch::Client>()?;
    m.add_class::<gil::DecodeJob>()?;
    m.add_function(wrap_pyfunction!(runtime::noop, m)?)?;
    m.add_function(wrap_pyfunction!(runtime::attached_ns, m)?)?;
    m.add_function(wrap_pyfunction!(runtime::set_step_budget, m)?)?;
    m.add_function(wrap_pyfunction!(gil::decode_on_thread, m)?)?;
    m.add_function(wrap_pyfunction!(gil::start_decode_thread, m)?)?;
    m.add_function(wrap_pyfunction!(gil::decode_dicts_parallel, m)?)?;
    m.add("LIMITED_API", cfg!(Py_LIMITED_API))?;
    Ok(())
}
