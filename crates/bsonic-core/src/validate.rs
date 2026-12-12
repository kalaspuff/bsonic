//! Checks that keep values from becoming operators.
//!
//! MongoDB reads the top-level keys of an update as operators (`$set`, `$inc`, ...) and those of a
//! replacement as fields. A replacement whose keys start with `$` would be read as an update, and
//! an update without operators as a replacement; the server and the driver only look at the first
//! key. bsonic checks every key before a request leaves the process, whatever the backend.

use bson::{RawBsonRef, RawDocument};

use crate::error::{Error, Result};

/// The largest document a server stores (`maxBsonObjectSize`): 16 MiB, which MongoDB has kept
/// since 1.8 and every server of the supported series reports.
pub const MAX_BSON_OBJECT_SIZE: usize = 16 * 1024 * 1024;

/// Checks that `document` (as it is stored: with its `_id`) is no larger than a server stores, so
/// that a document of more than 16 MiB is refused before it is sent (or even connected to), as
/// [`Error::document_too_large`] (`what` is `"insert"` or `"replacement"`).
pub fn document_size(document: &RawDocument, what: &str) -> Result<()> {
    let size = document.as_bytes().len();
    if size > MAX_BSON_OBJECT_SIZE { Err(Error::document_too_large(what, size)) } else { Ok(()) }
}

/// Checks that an update of `size` bytes (its operators, or its pipeline's stages) is no larger
/// than a server stores: one over 16 MiB is refused before it is sent, as
/// [`Error::document_too_large`].
pub fn update_size(size: usize) -> Result<()> {
    if size > MAX_BSON_OBJECT_SIZE { Err(Error::document_too_large("update", size)) } else { Ok(()) }
}

/// The longest key quoted in a message (keys are field names, never values, but may be long).
const QUOTED_KEY_LENGTH: usize = 64;

fn quoted(key: &str) -> String {
    match key.char_indices().nth(QUOTED_KEY_LENGTH) {
        Some((end, _)) => format!("{:?}...", &key[..end]),
        None => format!("{key:?}"),
    }
}

fn keys(document: &RawDocument) -> impl Iterator<Item = Result<&str>> {
    document.iter_elements().map(|element| {
        element
            .map(|element| element.key().as_str())
            .map_err(|error| Error::invalid_argument(format!("invalid BSON document: {error}")))
    })
}

/// Checks an update document: every top-level key is an update operator (`{"$set": {...}}`).
pub fn update(update: &RawDocument) -> Result<()> {
    let mut empty = true;
    for key in keys(update) {
        let key = key?;
        empty = false;
        if !key.starts_with('$') {
            return Err(Error::invalid_argument(format!(
                "an update must contain only update operators such as {{\"$set\": {{...}}}}, got the field {}; \
                 to replace the whole document use replace_one()",
                quoted(key)
            )));
        }
    }
    if empty {
        return Err(Error::invalid_argument(
            "an update must contain at least one update operator such as {\"$set\": {...}}",
        ));
    }
    Ok(())
}

/// Checks a pipeline (`aggregate`, or an update with a pipeline): every stage is a document with
/// exactly one key, the stage's name (`{"$match": {...}}`).
pub fn pipeline<'a>(stages: impl IntoIterator<Item = &'a RawDocument>) -> Result<()> {
    for (position, stage) in stages.into_iter().enumerate() {
        let mut stage_keys = keys(stage);
        match (stage_keys.next().transpose()?, stage_keys.next().transpose()?) {
            (Some(name), None) if name.starts_with('$') => {}
            (Some(_), Some(_)) => {
                return Err(Error::invalid_argument(format!(
                    "pipeline stage {position} must have exactly one key, the stage name (\"$match\", ...)"
                )));
            }
            (Some(name), None) => {
                return Err(Error::invalid_argument(format!(
                    "pipeline stage {position} must be a stage such as {{\"$match\": {{...}}}}, got the key {}",
                    quoted(name)
                )));
            }
            (None, _) => return Err(Error::invalid_argument(format!("pipeline stage {position} is empty"))),
        }
    }
    Ok(())
}

/// Checks a replacement document: no top-level key starts with `$`.
pub fn replacement(document: &RawDocument) -> Result<()> {
    for key in keys(document) {
        let key = key?;
        if key.starts_with('$') {
            return Err(Error::invalid_argument(format!(
                "a replacement document must not contain update operators or other keys starting with \"$\", \
                 got {}; to update fields use update_one()",
                quoted(key)
            )));
        }
    }
    Ok(())
}

/// The `_id` of a document, if it has one.
pub fn document_id(document: &RawDocument) -> Result<Option<RawBsonRef<'_>>> {
    document.get("_id").map_err(|error| Error::invalid_argument(format!("invalid BSON document: {error}")))
}

#[cfg(test)]
mod tests {
    use bson::rawdoc;

    use super::*;

    #[test]
    fn updates_contain_only_operators() {
        assert!(update(&rawdoc! { "$set": { "a": 1 }, "$inc": { "b": 1 } }).is_ok());
        let error = update(&rawdoc! { "$set": { "a": 1 }, "role": "admin" }).unwrap_err();
        assert!(error.message.contains("got the field \"role\""), "{}", error.message);
        assert!(update(&rawdoc! {}).unwrap_err().message.contains("at least one"));
    }

    #[test]
    fn replacements_contain_no_operators() {
        assert!(replacement(&rawdoc! { "name": "Ada", "nested": { "$set": 1 } }).is_ok());
        let error = replacement(&rawdoc! { "name": "Ada", "$set": { "role": "admin" } }).unwrap_err();
        assert!(error.message.contains("\"$set\""), "{}", error.message);
        assert!(replacement(&rawdoc! {}).is_ok());
    }

    #[test]
    fn pipeline_stages_have_one_stage_name() {
        let good = [rawdoc! { "$match": { "a": 1 } }, rawdoc! { "$limit": 1 }];
        assert!(pipeline(good.iter().map(|stage| stage.as_ref())).is_ok());
        for (stage, message) in [
            (rawdoc! { "match": {} }, "got the key \"match\""),
            (rawdoc! { "$match": {}, "$limit": 1 }, "exactly one key"),
            (rawdoc! {}, "is empty"),
        ] {
            let error = pipeline([stage.as_ref()]).unwrap_err();
            assert!(error.message.contains(message), "{}", error.message);
        }
    }

    #[test]
    fn long_keys_are_shortened() {
        let key = "x".repeat(100);
        let mut document = bson::RawDocumentBuf::new();
        document.append(bson::raw::CString::try_from(key.clone()).unwrap(), 1);
        let message = update(&document).unwrap_err().into_info().message;
        assert!(message.contains(&format!("\"{}\"...", "x".repeat(QUOTED_KEY_LENGTH))), "{message}");
        assert!(!message.contains(&key));
    }
}
