//! What a stage or an expression reads of a document (`DepsTracker`): field paths, or the whole
//! document.
//!
//! An aggregation pipeline's query layer fetches only what the pipeline reads, and the optimizer
//! moves a `$match` ahead of a stage whose changes it does not read.

use std::cmp::Ordering;

/// The fields read: dotted paths, or the whole document.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Dependencies {
    /// The paths read, in path order (a path right before the paths it prefixes), each once.
    paths: Vec<String>,
    /// Whether the whole document is read (`$$ROOT`).
    pub whole_document: bool,
}

impl Dependencies {
    /// Nothing read.
    pub fn new() -> Dependencies {
        Dependencies::default()
    }

    /// Records a path read.
    pub fn add(&mut self, path: &str) {
        if let Err(index) = self.paths.binary_search_by(|existing| compare_paths(existing, path)) {
            self.paths.insert(index, path.to_owned());
        }
    }

    /// Records what another reads.
    pub fn extend(&mut self, other: &Dependencies) {
        for path in &other.paths {
            self.add(path);
        }
        self.whole_document |= other.whole_document;
    }

    /// The paths read, in path order.
    pub fn paths(&self) -> &[String] {
        &self.paths
    }

    /// The paths read with those under another path read left out
    /// (`DepsTracker::simplifyDependencies`): `a` and `a.b` are `a`.
    pub fn simplified(&self) -> Vec<String> {
        let mut out: Vec<String> = Vec::new();
        for path in &self.paths {
            if out.last().is_some_and(|last| is_path_prefix_of(last, path) || last == path) {
                continue;
            }
            out.push(path.clone());
        }
        out
    }
}

/// What a stage changes of the documents it passes on (`DocumentSource::GetModPathsReturn`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Modified {
    /// These paths, and what is under them.
    Paths(Vec<String>),
    /// Every path but these and what is under them.
    AllExcept(Vec<String>),
    /// Any path.
    All,
}

/// What a stage changes, and the fields it renames (`{x: "$a"}` puts `a` at `x`): new names
/// first.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Changes {
    /// The paths changed.
    pub modified: Modified,
    /// The fields renamed, as `(new, old)`.
    pub renames: Vec<(String, String)>,
}

impl Changes {
    /// Changes of these paths, without renames.
    pub fn paths<S: Into<String>>(paths: impl IntoIterator<Item = S>) -> Changes {
        Changes { modified: Modified::Paths(paths.into_iter().map(Into::into).collect()), renames: Vec::new() }
    }

    /// Changes of any path.
    pub fn all() -> Changes {
        Changes { modified: Modified::All, renames: Vec::new() }
    }
}

/// Orders paths so that a path sorts right before the paths it prefixes (`PathComparator`).
pub fn compare_paths(a: &str, b: &str) -> Ordering {
    for (x, y) in a.bytes().zip(b.bytes()) {
        if x == y {
            continue;
        }
        if x == b'.' {
            return Ordering::Less;
        }
        if y == b'.' {
            return Ordering::Greater;
        }
        return x.cmp(&y);
    }
    a.len().cmp(&b.len())
}

/// Whether `prefix` is a path above `path` (`a` of `a.b`, not of `ab`).
pub fn is_path_prefix_of(prefix: &str, path: &str) -> bool {
    path.len() > prefix.len() && path.starts_with(prefix) && path.as_bytes()[prefix.len()] == b'.'
}

/// Whether two paths are the same or one is above the other.
pub fn overlap(a: &str, b: &str) -> bool {
    a == b || is_path_prefix_of(a, b) || is_path_prefix_of(b, a)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_paths_in_path_order_once() {
        let mut deps = Dependencies::new();
        for path in ["b", "a.b", "a", "a-b", "a.b", "a.a"] {
            deps.add(path);
        }
        assert_eq!(deps.paths(), ["a", "a.a", "a.b", "a-b", "b"]);
        assert_eq!(deps.simplified(), ["a", "a-b", "b"]);
    }

    #[test]
    fn paths_overlap_when_one_is_above_the_other() {
        assert!(overlap("a", "a.b"));
        assert!(overlap("a.b", "a"));
        assert!(overlap("a", "a"));
        assert!(!overlap("a", "ab"));
        assert!(!overlap("a.b", "a.c"));
    }
}
