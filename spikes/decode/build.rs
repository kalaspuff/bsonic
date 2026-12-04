fn main() {
    // `Py_LIMITED_API`, `Py_GIL_DISABLED`, `Py_3_13`, ... as cfgs, for the fast paths that need
    // CPython's non-limited API (and their stable-ABI fallbacks).
    pyo3_build_config::use_pyo3_cfgs();
}
