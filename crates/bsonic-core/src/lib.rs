//! # bsonic-core
//!
//! The Rust core of bsonic: everything that is protocol, timing, I/O or CPU heavy. It has no
//! Python dependency, so it can be used and tested from Rust alone.

pub mod mql;

/// Version of the core crate.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    #[test]
    fn version_is_the_workspace_version() {
        assert_eq!(super::VERSION, env!("CARGO_PKG_VERSION"));
        assert!(!super::VERSION.is_empty());
    }
}
