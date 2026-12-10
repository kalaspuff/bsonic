//! What time series collections do to the values they store.
//!
//! MongoDB 7.0 and later store the embedded documents of a time series collection's meta field
//! with their fields sorted by name, byte by byte, at every level (in arrays too), when a document
//! is inserted; an update stores what it sets as it is given. The in-memory MongoDB stores inserts
//! the same way, and bsonic sorts the documents that its conditions compare the meta field with,
//! and that its updates set it to, so that what it writes and what it finds agree.

use bson::{RawArrayBuf, RawBson, RawBsonRef, RawDocumentBuf};

/// `value` with the fields of each document in it sorted by name, byte by byte, at every level
/// (the documents of arrays too); other values as they are.
pub fn sorted_fields(value: RawBsonRef<'_>) -> RawBson {
    match value {
        RawBsonRef::Document(document) => {
            let mut fields: Vec<_> = document.iter().flatten().collect();
            fields.sort_by(|(a, _), (b, _)| a.as_str().as_bytes().cmp(b.as_str().as_bytes()));
            let mut sorted = RawDocumentBuf::new();
            for (key, value) in fields {
                sorted.append(key, sorted_fields(value));
            }
            RawBson::Document(sorted)
        }
        RawBsonRef::Array(array) => {
            let mut sorted = RawArrayBuf::new();
            for value in array.into_iter().flatten() {
                sorted.push(sorted_fields(value));
            }
            RawBson::Array(sorted)
        }
        other => RawBson::from(other),
    }
}

#[cfg(test)]
mod tests {
    use bson::{RawBsonRef, rawdoc};

    use super::sorted_fields;

    #[test]
    fn documents_are_sorted_at_every_level_byte_by_byte() {
        let document = rawdoc! {"site": "roof", "name": "a", "deep": [{"z": 1, "B": 2, "a": {"y": 1, "x": 2}}]};
        let sorted = sorted_fields(RawBsonRef::Document(&document));
        let sorted = sorted.as_document().expect("a document");
        let keys: Vec<_> = sorted.iter().flatten().map(|(key, _)| key.as_str().to_owned()).collect();
        assert_eq!(keys, ["deep", "name", "site"]);
        let expected = rawdoc! {"deep": [{"B": 2, "a": {"x": 2, "y": 1}, "z": 1}], "name": "a", "site": "roof"};
        assert_eq!(sorted.as_bytes(), expected.as_bytes());
        let inner = sorted.get_array("deep").expect("an array").into_iter().next().expect("an element");
        let inner = inner.expect("valid").as_document().expect("a document").to_owned();
        let keys: Vec<_> = inner.iter().flatten().map(|(key, _)| key.as_str().to_owned()).collect();
        assert_eq!(keys, ["B", "a", "z"]);
    }

    #[test]
    fn other_values_are_kept() {
        assert_eq!(sorted_fields(RawBsonRef::Int32(3)), bson::RawBson::Int32(3));
    }
}
