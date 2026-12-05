//! The `distinct` command over a collection's documents: the distinct values of a field among
//! the documents a filter matches.
//!
//! The key is a field path (`FieldPath`: no empty parts, none that starts with `$`). The server
//! reads each document's values along it the way its `distinct` does
//! (`dotted_path_support::extractAllElementsAlongPath`), walking through embedded documents and
//! arrays. An array at
//! the end of the path gives its elements (an array inside it stays one value), and an array in
//! the middle continues the path in each element that is a document or an array, unless the next
//! part is a position, which reads the element there. A document without the field gives nothing,
//! and `null` is a value. Values that compare equal count once (the first read is kept), and the
//! server returns them in its order of comparison.

use bson::Bson;

use super::collation::Collator;
use super::compare::compare;
use super::error::{Error, Result};
use super::field_path;
use super::find::{Find, FindSpec};
use super::path::Container;
use super::value::{Doc, Value, type_name};
use super::{Options, Version};

/// The largest the values may get, approximately (`BSONObjMaxUserSize - 4096`).
const MAX_VALUES_SIZE: usize = 16 * 1024 * 1024 - 4096;

/// A parsed `distinct`.
#[derive(Clone, Debug)]
pub struct Distinct {
    key: String,
    find: Find,
    collator: Collator,
}

impl Distinct {
    /// The key and the query of a `distinct` command (`{distinct: "c", key: "a", query: {...}}`),
    /// checked as the server of `version` checks the command's fields (a null field is missing).
    pub fn arguments(command: Doc<'_>, version: Version) -> Result<(&str, Option<Doc<'_>>)> {
        let field = |name: &str| match version {
            Version::V7_0 => format!("distinct.{name}"),
            Version::V8_0 => format!("distinctCommandRequest.{name}"),
        };
        let wrong_type = |name: &str, value: Value<'_>, expected: &str| {
            Error::type_mismatch(format!(
                "BSON field '{}' is the wrong type '{}', expected type '{expected}'",
                field(name),
                type_name(value.element_type())
            ))
        };
        let key = match command.get("key") {
            Some(Value::String(key)) => key,
            None | Some(Value::Null) => {
                return Err(Error::server(
                    40414,
                    format!("BSON field '{}' is missing but a required field", field("key")),
                ));
            }
            Some(other) => return Err(wrong_type("key", other, "string")),
        };
        let query = match command.get("query") {
            None | Some(Value::Null) => None,
            Some(Value::Document(query)) => Some(query),
            Some(other) => return Err(wrong_type("query", other, "object")),
        };
        Ok((key, query))
    }

    /// Parses a distinct of the field `key` among the documents `filter` matches (none: every
    /// document), with the server's errors.
    pub fn parse(key: &str, filter: Option<Doc<'_>>, options: &Options) -> Result<Distinct> {
        // The query is parsed before the key.
        let find = Find::parse(FindSpec { filter, ..FindSpec::default() }, options)?;
        field_path::validate(key, options.version)?;
        Ok(Distinct { key: key.to_owned(), find, collator: options.collator.clone() })
    }

    /// The query that picks the documents (for the order the caller reads them in: see
    /// [`Find::reads_id_index`]).
    pub fn find(&self) -> &Find {
        &self.find
    }

    /// The distinct values among the documents the filter matches, of a collection's documents
    /// given in the order the query reads them, in the order the server returns them. An error of
    /// running the filter (`$expr`) is an "Executor error".
    pub fn values<'a>(&self, documents: &[Doc<'a>]) -> Result<Vec<Value<'a>>> {
        let positions = self.find.select_with(documents, &executor_error)?;
        let selected: Vec<Doc<'a>> = positions.into_iter().map(|position| documents[position]).collect();
        self.collect(&selected)
    }

    /// The distinct values of the documents the filter selected, in the order the server returns
    /// them.
    pub fn collect<'a>(&self, documents: &[Doc<'a>]) -> Result<Vec<Value<'a>>> {
        let mut values: Vec<Value<'a>> = Vec::new();
        let mut size = 0_usize;
        let mut found = Vec::new();
        for document in documents {
            found.clear();
            extract(Container::Document(*document), &self.key, &mut found);
            for (name, value) in found.drain(..) {
                let Err(at) = values.binary_search_by(|known| compare(*known, value, &self.collator)) else {
                    continue;
                };
                // The server's approximate check, of each value as an element under its name.
                size += 2 + name + value_size(value);
                if size >= MAX_VALUES_SIZE {
                    return Err(Error::server(17217, "distinct too big, 16mb cap"));
                }
                values.insert(at, value);
            }
        }
        Ok(values)
    }
}

/// The error the server gives when a distinct fails while it runs, around the cause.
pub fn executor_error(error: Error) -> Error {
    match error {
        Error::Server { code, message } => {
            Error::Server { code, message: format!("Executor error during distinct command :: caused by :: {message}") }
        }
        other => other,
    }
}

/// The values of a document (or of an array read as one) along `path`, each with the length of
/// the field name it was found under, in the order they are read.
fn extract<'a>(container: Container<'a>, path: &str, found: &mut Vec<(usize, Value<'a>)>) {
    let (part, rest) = match path.split_once('.') {
        Some((part, rest)) => (part, Some(rest)),
        None => (path, None),
    };
    let Some(value) = container.get(part) else { return };
    let Some(next) = rest else {
        match value {
            Value::Array(array) => {
                for (position, element) in array.iter().enumerate() {
                    found.push((digits(position), element));
                }
            }
            other => found.push((part.len(), other)),
        }
        return;
    };
    match value {
        Value::Document(document) => extract(Container::Document(document), next, found),
        Value::Array(array) => {
            // A position next reads that element; anything else, each element's field.
            let leading = next.bytes().take_while(u8::is_ascii_digit).count();
            let position = leading > 0 && next.as_bytes().get(leading).is_none_or(|byte| *byte == b'.');
            if position {
                extract(Container::Array(array), next, found);
            } else {
                for element in array.iter() {
                    match element {
                        Value::Document(document) => extract(Container::Document(document), next, found),
                        Value::Array(inner) => extract(Container::Array(inner), next, found),
                        _ => {}
                    }
                }
            }
        }
        _ => {}
    }
}

/// The length of the decimal form of an array position: the name of its element.
fn digits(position: usize) -> usize {
    position.checked_ilog10().map_or(1, |log| log as usize + 1)
}

/// The size of a value's BSON encoding.
fn value_size(value: Value<'_>) -> usize {
    match value {
        Value::Double(_) | Value::DateTime(_) | Value::Timestamp(_) | Value::Int64(_) => 8,
        Value::Int32(_) => 4,
        Value::Boolean(_) => 1,
        Value::Decimal128(_) => 16,
        Value::ObjectId(_) => 12,
        Value::Null | Value::Undefined | Value::MinKey | Value::MaxKey => 0,
        Value::String(text) | Value::Symbol(text) | Value::JavaScriptCode(text) => 5 + text.len(),
        Value::Binary(_, bytes) => 5 + bytes.len(),
        Value::Regex(pattern, options) => pattern.len() + options.len() + 2,
        Value::Document(Doc::Raw(document)) => document.as_bytes().len(),
        other => encoded_size(&other.to_bson()),
    }
}

/// The size of a value's encoding, encoded (documents and arrays that are not raw, and the rare
/// types).
fn encoded_size(value: &Bson) -> usize {
    let mut document = bson::Document::new();
    document.insert("", value.clone());
    // The document's length, the element's type and empty name, and the terminator.
    document.to_vec().map_or(0, |bytes| bytes.len().saturating_sub(7))
}

#[cfg(test)]
mod tests {
    use bson::{Document, doc};

    use super::*;

    fn distinct(documents: &[Document], key: &str, filter: Document) -> Vec<Bson> {
        let parsed = Distinct::parse(key, Some((&filter).into()), &Options::default()).expect("a distinct");
        let docs: Vec<Doc<'_>> = documents.iter().map(Into::into).collect();
        parsed.values(&docs).expect("values").iter().map(Value::to_bson).collect()
    }

    #[test]
    fn arrays_give_their_elements_and_missing_fields_nothing() {
        let documents =
            [doc! {"_id": 1, "a": [3, 1, [2]]}, doc! {"_id": 2, "a": 1.0}, doc! {"_id": 3}, doc! {"_id": 4, "a": null}];
        assert_eq!(
            distinct(&documents, "a", doc! {}),
            vec![Bson::Null, Bson::Int32(1), Bson::Int32(3), bson::bson!([2])]
        );
    }

    #[test]
    fn paths_go_through_arrays_of_documents_and_positions() {
        let documents = [doc! {"a": [{"b": "x"}, {"b": ["y", "x"]}, 5]}, doc! {"a": [{"b": "z"}]}];
        assert_eq!(distinct(&documents, "a.b", doc! {}), vec![Bson::from("x"), Bson::from("y"), Bson::from("z")]);
        assert_eq!(distinct(&documents, "a.1.b", doc! {}), vec![Bson::from("x"), Bson::from("y")]);
    }

    #[test]
    fn the_filter_picks_the_documents() {
        let documents = [doc! {"k": 1, "a": "x"}, doc! {"k": 2, "a": "y"}];
        assert_eq!(distinct(&documents, "a", doc! {"k": 2}), vec![Bson::from("y")]);
    }

    #[test]
    fn digits_count_positions() {
        assert_eq!((digits(0), digits(9), digits(10), digits(123)), (1, 1, 2, 3));
    }
}
