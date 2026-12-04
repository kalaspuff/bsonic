//! Collations: how strings compare. The simple collation compares UTF-8 bytes.

use std::cmp::Ordering;

/// Compares strings for a collation.
#[derive(Clone, Debug, Default)]
pub struct Collator {
    kind: Kind,
}

#[derive(Clone, Debug, Default)]
enum Kind {
    /// Binary comparison of the UTF-8 bytes.
    #[default]
    Simple,
}

impl Collator {
    /// The simple collation: binary comparison.
    pub fn simple() -> Self {
        Collator { kind: Kind::Simple }
    }

    /// Whether this is the simple collation.
    pub fn is_simple(&self) -> bool {
        matches!(self.kind, Kind::Simple)
    }

    /// Compares two strings.
    pub fn compare(&self, a: &str, b: &str) -> Ordering {
        match self.kind {
            Kind::Simple => a.as_bytes().cmp(b.as_bytes()),
        }
    }
}
