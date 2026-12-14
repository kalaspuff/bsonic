//! The checks MongoDB makes before it stores an updated document (`storage_validation`): no
//! field at the top level (or anywhere in `_id`) may start with `$` unless it is part of a DBRef,
//! `_id` may not be an array, a regex or undefined, and documents nest at most 180 levels deep.

use bson::{Bson, Document, RawBsonRef, RawDocument};

use crate::mql::display::{self, Length};
use crate::mql::error::{Error, Result, codes};
use crate::mql::value::{Value, type_name};

/// How deep documents may nest (`BSONDepth::getMaxDepthForUserStorage`).
pub(crate) const MAX_DEPTH: u32 = 180;
/// The largest document a user may store (`BSONObjMaxUserSize`).
pub(crate) const MAX_SIZE: usize = 16 * 1024 * 1024;

/// `InvalidDBRef`.
const INVALID_DBREF: i32 = 55;

/// The name of a field or array element, linked to its parent's, so that the dotted path is
/// only built for a message.
#[derive(Clone, Copy)]
pub(crate) struct Name<'a> {
    key: Key<'a>,
    parent: Option<&'a Name<'a>>,
}

#[derive(Clone, Copy)]
enum Key<'a> {
    Field(&'a str),
    Index(usize),
}

impl<'a> Name<'a> {
    /// A field of the document's root.
    pub(crate) fn root(key: &'a str) -> Self {
        Name { key: Key::Field(key), parent: None }
    }

    fn dotted(&self) -> String {
        let mut parts = Vec::new();
        let mut current = Some(self);
        while let Some(name) = current {
            parts.push(match name.key {
                Key::Field(field) => field.to_owned(),
                Key::Index(index) => index.to_string(),
            });
            current = name.parent;
        }
        parts.reverse();
        parts.join(".")
    }
}

/// Where a value sits, for the checks of its name.
#[derive(Clone, Copy)]
pub(crate) struct Place<'a> {
    /// The document holding the field, to read its neighbours (DBRefs); `None` in arrays.
    pub(crate) parent: Option<&'a Document>,
    /// The depth: 1 for top-level fields.
    pub(crate) level: u32,
    /// Whether `$`-prefixed names are checked at all.
    pub(crate) check_dollar: bool,
    /// Whether the value is inside `_id`, where every level is checked as the top level.
    pub(crate) in_id: bool,
}

/// `scanDocument` of one element and everything under it.
pub(crate) fn scan(name: &Name<'_>, value: &Bson, place: Place<'_>) -> Result<()> {
    if place.level > MAX_DEPTH {
        return Err(Error::server(codes::OVERFLOW, format!("Document exceeds maximum nesting depth of {MAX_DEPTH}")));
    }
    if let (Key::Field(field), Some(parent)) = (name.key, place.parent)
        && field.starts_with('$')
        && place.check_dollar
        && (place.level == 1 || place.in_id)
    {
        validate_dollar_prefixed(parent, field, name)?;
    }
    match value {
        Bson::Document(document) => {
            for (key, child) in document {
                let child_name = Name { key: Key::Field(key), parent: Some(name) };
                scan(&child_name, child, Place { parent: Some(document), level: place.level + 1, ..place })?;
            }
        }
        Bson::Array(array) => {
            for (index, child) in array.iter().enumerate() {
                let child_name = Name { key: Key::Index(index), parent: Some(name) };
                scan(&child_name, child, Place { parent: None, level: place.level + 1, ..place })?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// `scanDocument` of a whole document: replacements, and the documents of upserts. Upserts may
/// have `$`-prefixed top-level fields, as inserts may; replacements may not. `check_id_type`
/// is false when the server would see no value to check (an `_id` array built element by
/// element).
pub(crate) fn scan_document(document: &Document, allow_top_level_dollar: bool, check_id_type: bool) -> Result<()> {
    for (key, value) in document {
        let name = Name::root(key);
        if key == "_id" {
            match value {
                Bson::Document(_) => {
                    scan(&name, value, Place { parent: Some(document), level: 0, check_dollar: true, in_id: true })?;
                }
                Bson::RegularExpression(_) | Bson::Array(_) | Bson::Undefined if check_id_type => {
                    return Err(Error::server(
                        codes::INVALID_ID_FIELD,
                        format!("The '_id' value cannot be of type {}", type_name(Value::from(value).element_type())),
                    ));
                }
                _ => {}
            }
        } else {
            scan(
                &name,
                value,
                Place { parent: Some(document), level: 1, check_dollar: !allow_top_level_dollar, in_id: false },
            )?;
        }
    }
    Ok(())
}

/// `validateDollarPrefixElement`: a `$` field is allowed only as `$ref`, `$id` and `$db` of a
/// DBRef, in that order.
fn validate_dollar_prefixed(parent: &Document, field: &str, name: &Name<'_>) -> Result<()> {
    let keys: Vec<&String> = parent.keys().collect();
    let Some(mut position) = keys.iter().position(|key| *key == field) else { return Ok(()) };
    let mut current = field;
    let type_of = |key: &str| parent.get(key).map_or("missing", |value| type_name(Value::from(value).element_type()));
    if current == "$db" {
        if !matches!(parent.get(current), Some(Bson::String(_))) {
            return Err(Error::server(
                INVALID_DBREF,
                format!("The DBRef $db field must be a String, not a {}", type_of(current)),
            ));
        }
        if position == 0 || keys[position - 1] != "$id" {
            return Err(Error::server(INVALID_DBREF, "Found $db field without a $id before it, which is invalid."));
        }
        position -= 1;
        current = "$id";
    }
    if current == "$id" {
        if position == 0 || keys[position - 1] != "$ref" {
            return Err(Error::server(INVALID_DBREF, "Found $id field without a $ref before it, which is invalid."));
        }
        position -= 1;
        current = "$ref";
    }
    if current == "$ref" {
        if !matches!(parent.get(current), Some(Bson::String(_))) {
            return Err(Error::server(
                INVALID_DBREF,
                format!("The DBRef $ref field must be a String, not a {}", type_of(current)),
            ));
        }
        if keys.get(position + 1).is_none_or(|key| *key != "$id") {
            return Err(Error::server(INVALID_DBREF, "The DBRef $ref field must be followed by a $id field"));
        }
        return Ok(());
    }
    Err(Error::server(
        codes::DOLLAR_PREFIXED_FIELD_NAME,
        format!(
            "The dollar ($) prefixed field '{field}' in '{}' is not allowed in the context of an update's \
             replacement document. Consider using an aggregation pipeline with $replaceWith.",
            name.dotted()
        ),
    ))
}

/// The fewest bytes of a document with an element more than [`MAX_DEPTH`] levels deep: its own
/// length and end (5), 7 for each of the [`MAX_DEPTH`] documents the element is in (a type, an
/// empty name, a length and an end; an array's elements have names of a digit or more), and 2 for
/// the element (a type and an empty name, of a value of no bytes such as null).
const LEAST_TOO_DEEP: usize = 5 + 7 * MAX_DEPTH as usize + 2;

/// `fixDocumentForInsert`'s check of how deep an inserted document nests: no element more than
/// [`MAX_DEPTH`] levels deep, its top-level fields being at level 1 (as [`scan`] counts them for
/// an updated document). The walk goes no deeper than that, whatever the document, and a document
/// shorter than [`LEAST_TOO_DEEP`] bytes, as nearly every one is, is not walked.
pub(crate) fn check_insert_depth(document: &RawDocument) -> Result<()> {
    if document.as_bytes().len() < LEAST_TOO_DEEP {
        return Ok(());
    }
    fn too_deep(value: RawBsonRef<'_>, level: u32) -> bool {
        if level > MAX_DEPTH {
            return true;
        }
        match value {
            RawBsonRef::Document(document) => document.iter().flatten().any(|(_, child)| too_deep(child, level + 1)),
            RawBsonRef::Array(array) => array.into_iter().flatten().any(|child| too_deep(child, level + 1)),
            _ => false,
        }
    }
    if document.iter().flatten().any(|(_, value)| too_deep(value, 1)) {
        return Err(Error::server(
            codes::OVERFLOW,
            format!("cannot insert document because it exceeds {MAX_DEPTH} levels of nesting"),
        ));
    }
    Ok(())
}

/// `fixDocumentForInsert`'s checks of an inserted document's `_id`: not an array, a regular
/// expression or undefined, and, when it is a document, valid for storage at every depth
/// (`storageValidEmbedded`).
pub(crate) fn check_insert_id(id: &Bson) -> Result<()> {
    match id {
        Bson::Array(_) | Bson::RegularExpression(_) | Bson::Undefined => Err(Error::server(
            codes::INVALID_ID_FIELD,
            format!("The '_id' value cannot be of type {}", type_name(Value::from(id).element_type())),
        )),
        Bson::Document(document) => storage_valid_embedded(document).map_err(|field| {
            Error::server(
                codes::DOLLAR_PREFIXED_FIELD_NAME,
                format!("_id fields may not contain '$'-prefixed fields: {field} is not valid for storage."),
            )
        }),
        _ => Ok(()),
    }
}

/// `BSONObj::storageValidEmbedded`: the first `$`-prefixed field of `document`, or of a document
/// or array in it, but those of a DBRef (`$ref` (a string) and `$id` first, then an optional
/// `$db` string). As the server's, it does not look into the value of `$id`.
fn storage_valid_embedded(document: &Document) -> std::result::Result<(), &str> {
    let mut elements = document.iter();
    let mut first = true;
    while let Some((name, mut value)) = elements.next() {
        if name.starts_with('$') {
            let dbref = first
                && name == "$ref"
                && matches!(value, Bson::String(_))
                && elements.next().is_some_and(|(next, _)| next == "$id");
            if !dbref {
                return Err(name);
            }
            // The element after `$id` (whose value is not looked into): an optional `$db`.
            let Some((after, after_value)) = elements.next() else { break };
            if after == "$db" && matches!(after_value, Bson::String(_)) {
                first = false;
                continue;
            }
            if after.starts_with('$') {
                return Err(after);
            }
            value = after_value;
        }
        storage_valid_value(value)?;
        first = false;
    }
    Ok(())
}

/// [`storage_valid_embedded`] of the documents and arrays in `value`.
fn storage_valid_value(value: &Bson) -> std::result::Result<(), &str> {
    match value {
        Bson::Document(document) => storage_valid_embedded(document),
        Bson::Array(items) => items.iter().try_for_each(storage_valid_value),
        Bson::JavaScriptCodeWithScope(code) => storage_valid_embedded(&code.scope),
        _ => Ok(()),
    }
}

/// `name: value`, as the server writes an element into messages.
pub(crate) fn element_string(name: &str, value: &Bson) -> String {
    display::element(name, Value::from(value), Length::Short)
}

/// The size of a document in BSON.
pub(crate) fn size(document: &Document) -> usize {
    document.to_vec().map_or(usize::MAX, |bytes| bytes.len())
}

#[cfg(test)]
mod tests {
    use bson::RawDocumentBuf;

    use super::*;
    use crate::mql::depth;

    #[test]
    fn an_inserted_document_nests_its_elements_at_most_180_levels_deep() {
        // `nest(levels)` holds `x: 1` in its innermost document, one level below the last.
        assert!(check_insert_depth(&depth::nest(&[("a", 0x03)].repeat(179))).is_ok());
        let error = check_insert_depth(&depth::nest(&[("a", 0x03)].repeat(180))).unwrap_err();
        assert_eq!(error.code(), Some(codes::OVERFLOW));
        assert_eq!(error.message(), "cannot insert document because it exceeds 180 levels of nesting");
        assert!(check_insert_depth(&depth::nest(&[("a", 0x04)].repeat(180))).is_err());
        // However deep, without overflowing.
        assert!(check_insert_depth(&depth::nest(&[("a", 0x03)].repeat(100_000))).is_err());
    }

    /// A document of `levels` documents nested under empty names around a null under an empty name:
    /// the fewest bytes that put an element `levels + 1` levels deep.
    fn shortest(levels: usize) -> RawDocumentBuf {
        let mut bytes = vec![0x0A, 0];
        for _ in 0..=levels {
            let length = u32::try_from(bytes.len() + 5).expect("a short document").to_le_bytes();
            bytes = [&length[..], &bytes, &[0]].concat();
            bytes = [&[0x03, 0][..], &bytes].concat();
        }
        RawDocumentBuf::from_bytes(bytes[2..].to_vec()).expect("a valid document")
    }

    #[test]
    fn the_shortest_document_too_deep_is_walked_and_refused() {
        // The walk is skipped below LEAST_TOO_DEEP bytes: the shortest document with an element
        // 181 levels deep is exactly that long, and refused; one level less is shorter, and taken.
        let deepest = shortest(usize::try_from(MAX_DEPTH).expect("a small number"));
        assert_eq!(deepest.as_bytes().len(), LEAST_TOO_DEEP);
        assert_eq!(check_insert_depth(&deepest).unwrap_err().code(), Some(codes::OVERFLOW));
        let taken = shortest(usize::try_from(MAX_DEPTH - 1).expect("a small number"));
        assert_eq!(taken.as_bytes().len(), LEAST_TOO_DEEP - 7);
        assert!(check_insert_depth(&taken).is_ok());
    }
}
