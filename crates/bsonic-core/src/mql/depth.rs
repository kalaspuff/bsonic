//! How deep a command may nest objects and arrays (`BSONDepth::getMaxAllowableDepth`).
//!
//! The server refuses an object or array more than [`MAX_DEPTH`] levels below the root of what
//! it receives before it reads any of it. The roots are the body of the command and each
//! document sent beside the body in a document sequence: drivers send the statements of
//! `update` and `delete` that way, so that the `u` of an update statement is one level below
//! its root, where in the body it would be three (`updates.0.u`). The engine's parsers recurse
//! once per level, so they check first: besides the server's error, that keeps them from
//! running out of stack on input that no server would take.

use bson::Bson;

use super::display::{self, Length};
use super::error::{Error, Result, codes};
use super::value::{Arr, Doc, Value};

/// How many levels below its root a command may nest objects and arrays.
pub const MAX_DEPTH: usize = 200;

/// The fewest bytes a raw document takes per level it nests: the length, the type and the
/// shortest name of the field that holds the next level, and the end.
const LEAST_BYTES_PER_LEVEL: usize = 7;

/// Refuses `document` when it nests an object or array more than [`MAX_DEPTH`] levels below
/// the root it stands in (see the [module](self)), as the server does.
///
/// `field` is where `document` stands, from that root: `"filter"` for the filter of a `find`,
/// `"q"` and `"u"` for the filter and the update of an update statement sent in a document
/// sequence, `"arrayFilters.0"` for its first array filter. Its parts count as levels, and the
/// error names the path of the first object or array that stands too deep, in the order of the
/// document. A code with scope counts as a level, and its scope as one more, named `""`.
pub fn check(document: Doc<'_>, field: &str) -> Result<()> {
    check_value(Value::Document(document), field)
}

/// [`check`] of a document to insert, which stands at the root of its own (the driver sends
/// the documents of an `insert` in a document sequence): the error names the document by its
/// `_id`, as the server's does.
pub fn check_insert(document: Doc<'_>) -> Result<()> {
    check_named(Value::Document(document), "", || {
        match document.get("_id") {
            // An `_id` that nests too deep itself is not written out (the walk would recurse
            // as deep as it goes).
            Some(id) if !nests(id) || check_value(id, "").is_ok() => {
                format!("_id: {}", display::value(id, Length::Short))
            }
            _ => "unknown _id".to_owned(),
        }
    })
}

/// [`check`] of any value: an array (the pipeline of a pipeline-style update), or a value that
/// nests nothing.
pub fn check_value(value: Value<'_>, field: &str) -> Result<()> {
    check_named(value, field, || "unknown _id".to_owned())
}

/// [`check_value`], whose error names the object by `id` (`_id: 1`, or `unknown _id`).
fn check_named(value: Value<'_>, field: &str, id: impl FnOnce() -> String) -> Result<()> {
    if !nests(value) {
        return Ok(());
    }
    let base = if field.is_empty() { 0 } else { field.split('.').count() };
    if base > MAX_DEPTH {
        return Err(too_deep(field, &[], &id()));
    }
    let deep = match value {
        // A raw document too short to nest that deep needs no reading.
        Value::Document(Doc::Raw(document))
            if document.as_bytes().len() < LEAST_BYTES_PER_LEVEL * (MAX_DEPTH + 1 - base) =>
        {
            false
        }
        Value::Document(Doc::Owned(document)) => document.values().any(|child| owned_too_deep(child, base)),
        Value::Array(Arr::Owned(array)) => array.iter().any(|child| owned_too_deep(child, base)),
        _ => true,
    };
    if !deep {
        return Ok(());
    }
    walk(value, base).map_err(|mut keys| {
        keys.reverse();
        too_deep(field, &keys, &id())
    })
}

/// Whether an owned value of a container that stands `depth` levels below the root nests too
/// deep: the quick walk, which leaves finding the path to [`walk`].
fn owned_too_deep(child: &Bson, depth: usize) -> bool {
    let nested = |depth: usize| depth > MAX_DEPTH;
    match child {
        Bson::Document(document) => {
            nested(depth + 1) || document.values().any(|child| owned_too_deep(child, depth + 1))
        }
        Bson::Array(array) => nested(depth + 1) || array.iter().any(|child| owned_too_deep(child, depth + 1)),
        Bson::JavaScriptCodeWithScope(code) => {
            nested(depth + 2) || code.scope.values().any(|child| owned_too_deep(child, depth + 2))
        }
        _ => false,
    }
}

/// Whether a value holds others.
fn nests(value: Value<'_>) -> bool {
    matches!(value, Value::Document(_) | Value::Array(_) | Value::JavaScriptCodeWithScope(..))
}

/// Reads what nests in `value`, which stands `depth` levels below the root. On the first value
/// that stands too deep, the keys of its path, innermost first. The recursion goes no deeper
/// than [`MAX_DEPTH`] levels, whatever the value, and allocates nothing until it fails.
fn walk(value: Value<'_>, depth: usize) -> std::result::Result<(), Vec<Key<'_>>> {
    match value {
        Value::Document(document) => document.iter().try_for_each(|(name, child)| visit(Key::Name(name), child, depth)),
        Value::Array(array) => {
            array.iter().enumerate().try_for_each(|(index, child)| visit(Key::Index(index), child, depth))
        }
        Value::JavaScriptCodeWithScope(_, scope) => visit(Key::Name(""), Value::Document(scope), depth),
        _ => Ok(()),
    }
}

/// Reads `child`, the value of `key` in a value that stands `depth` levels below the root.
fn visit<'a>(key: Key<'a>, child: Value<'a>, depth: usize) -> std::result::Result<(), Vec<Key<'a>>> {
    if !nests(child) {
        return Ok(());
    }
    if depth + 1 > MAX_DEPTH {
        return Err(vec![key]);
    }
    walk(child, depth + 1).map_err(|mut keys| {
        keys.push(key);
        keys
    })
}

/// The name of a field, or the index of an array element.
#[derive(Clone, Copy)]
enum Key<'a> {
    Name(&'a str),
    Index(usize),
}

fn too_deep(field: &str, keys: &[Key<'_>], id: &str) -> Error {
    let mut path = field.to_owned();
    for (position, key) in keys.iter().enumerate() {
        if position > 0 || !field.is_empty() {
            path.push('.');
        }
        match key {
            Key::Name(name) => path.push_str(name),
            Key::Index(index) => path.push_str(&index.to_string()),
        }
    }
    Error::server(
        codes::OVERFLOW,
        format!("BSONObj exceeds maximum nested object depth in element with field name '{path}' in object with {id}"),
    )
}

/// A raw document that nests a container in each of `levels`, outermost first: each holds the
/// next under one field, named and typed as given (`0x03` a document, `0x04` an array, whose
/// field is `"0"`), and the innermost holds `x: 1` (`0: 1` in an array). Built without
/// recursion, for tests of documents too deep to drop as owned ones.
#[cfg(test)]
pub(crate) fn nest(levels: &[(&str, u8)]) -> bson::RawDocumentBuf {
    let mut bytes = Vec::new();
    let mut starts = Vec::with_capacity(levels.len() + 1);
    for (name, kind) in levels {
        starts.push(bytes.len());
        bytes.extend_from_slice(&[0, 0, 0, 0]);
        bytes.push(*kind);
        bytes.extend_from_slice(name.as_bytes());
        bytes.push(0);
    }
    starts.push(bytes.len());
    bytes.extend_from_slice(&[0, 0, 0, 0, 0x10]);
    bytes.extend_from_slice(if levels.last().is_some_and(|(_, kind)| *kind == 0x04) { b"0" } else { b"x" });
    bytes.extend_from_slice(&[0, 1, 0, 0, 0]);
    for start in starts.into_iter().rev() {
        bytes.push(0);
        let length = u32::try_from(bytes.len() - start).expect("a document under 4 GiB").to_le_bytes();
        bytes[start..start + 4].copy_from_slice(&length);
    }
    bson::RawDocumentBuf::from_bytes(bytes).expect("a valid document")
}

#[cfg(test)]
mod tests {
    use bson::{RawDocumentBuf, doc};

    use super::*;

    /// `{x: {a: ... {a: {x: 1}}}}` with `depth` documents.
    fn filter(depth: usize) -> RawDocumentBuf {
        let mut levels = vec![("a", 0x03); depth - 1];
        if let Some(first) = levels.first_mut() {
            first.0 = "x";
        }
        nest(&levels)
    }

    /// A field `parts` levels below the root.
    fn field(parts: usize) -> String {
        vec!["a"; parts].join(".")
    }

    #[test]
    fn nest_builds_what_it_says() {
        let owned = |raw: RawDocumentBuf| bson::Document::try_from(raw.as_ref()).expect("a document");
        assert_eq!(owned(filter(3)), doc! {"x": {"a": {"x": 1}}});
        assert_eq!(owned(nest(&[("$and", 0x04), ("0", 0x03)])), doc! {"$and": [{"x": 1}]});
        assert_eq!(owned(nest(&[("a", 0x04)])), doc! {"a": [1]});
        assert_eq!(owned(nest(&[])), doc! {"x": 1});
    }

    #[test]
    fn two_hundred_levels_below_the_root() {
        // The filter of a find is one level below the command.
        assert!(check(filter(200).as_ref().into(), "filter").is_ok());
        let error = check(filter(201).as_ref().into(), "filter").unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        let path = format!("filter.x{}", ".a".repeat(199));
        assert_eq!(
            error.message(),
            format!(
                "BSONObj exceeds maximum nested object depth in element with field name '{path}' in object with \
                 unknown _id"
            )
        );
        // An array filter is two levels below its statement.
        assert!(check(filter(199).as_ref().into(), "arrayFilters.0").is_ok());
        assert!(check(filter(200).as_ref().into(), "arrayFilters.0").is_err());
    }

    #[test]
    fn arrays_and_scopes_are_levels() {
        let arrays = doc! {"x": [[[1]]]};
        assert!(check((&arrays).into(), &field(MAX_DEPTH - 3)).is_ok());
        let error = check((&arrays).into(), &field(MAX_DEPTH - 2)).unwrap_err();
        assert!(error.message().ends_with(".a.x.0.0' in object with unknown _id"), "{}", error.message());
        let scope = bson::JavaScriptCodeWithScope { code: "f".to_owned(), scope: doc! {"a": {"b": 1}} };
        let with_scope = doc! {"x": scope};
        assert!(check((&with_scope).into(), &field(MAX_DEPTH - 3)).is_ok());
        let error = check((&with_scope).into(), &field(MAX_DEPTH - 2)).unwrap_err();
        assert!(error.message().ends_with(".a.x..a' in object with unknown _id"), "{}", error.message());
        // A value that nests nothing.
        assert!(check_value(Value::Int32(1), &field(MAX_DEPTH + 1)).is_ok());
    }

    #[test]
    fn a_document_to_insert_is_a_root_of_its_own_and_named_by_its_id() {
        // `filter(n)` nests n - 1 documents below its root.
        assert!(check_insert(filter(201).as_ref().into()).is_ok());
        let error = check_insert(filter(202).as_ref().into()).unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        let path = format!("x{}", ".a".repeat(200));
        assert_eq!(
            error.message(),
            format!(
                "BSONObj exceeds maximum nested object depth in element with field name '{path}' in object with \
                 unknown _id"
            )
        );
        let with_id = |id: bson::RawBson| {
            let mut document = RawDocumentBuf::new();
            document.append(bson::cstr!("_id"), id);
            for (key, value) in filter(202).iter().flatten() {
                document.append(key, bson::RawBson::from(value));
            }
            document
        };
        let named = check_insert(with_id(bson::RawBson::Int32(7)).as_ref().into()).unwrap_err();
        assert!(named.message().ends_with("' in object with _id: 7"), "{}", named.message());
        let id = bson::RawBson::Document(bson::rawdoc! {"k": "v"});
        let named = check_insert(with_id(id).as_ref().into()).unwrap_err();
        assert!(named.message().ends_with("' in object with _id: { k: \"v\" }"), "{}", named.message());
        // An `_id` that nests too deep itself is not written out.
        let deep_id = bson::RawBson::Document(filter(10_000));
        let unnamed = check_insert(with_id(deep_id).as_ref().into()).unwrap_err();
        assert!(
            unnamed
                .message()
                .starts_with("BSONObj exceeds maximum nested object depth in element with field name '_id.x.a")
        );
        assert!(unnamed.message().ends_with("' in object with unknown _id"), "{}", unnamed.message());
    }

    #[test]
    fn ten_thousand_levels_are_refused_without_overflowing() {
        let error = check(filter(10_000).as_ref().into(), "filter").unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
    }
}
