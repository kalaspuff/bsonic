//! Documents as an aggregation pipeline passes them from stage to stage.
//!
//! A stage that removes a field from a document it changed (`$set: {a: "$$REMOVE"}`, an object
//! expression whose value is missing) leaves the field's place in the document, and a later stage
//! that sets the field again puts it back there: the server's documents keep removed fields as
//! missing values until they are written out. [`Fields`] keeps them the same way, and [`Val`]
//! holds values whose documents may keep them. Documents a stage did not change stay [`Bson`].

use bson::{Bson, Document};

use super::value::{Doc, Value};

/// A value of a document in a pipeline.
#[derive(Clone, Debug, PartialEq)]
pub enum Val {
    /// A value as stored or computed: its documents keep no removed fields.
    Bson(Bson),
    /// A document a stage changed.
    Doc(Fields),
    /// An array of values, some of them documents a stage changed.
    Array(Vec<Val>),
}

/// The fields of a document a stage changed, with the places of the fields it removed.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Fields {
    entries: Vec<(String, Option<Val>)>,
}

impl Val {
    /// The value written out: removed fields left out.
    pub fn to_bson(&self) -> Bson {
        match self {
            Val::Bson(value) => value.clone(),
            Val::Doc(fields) => Bson::Document(fields.to_document()),
            Val::Array(items) => Bson::Array(items.iter().map(Val::to_bson).collect()),
        }
    }

    /// The value written out, without copying what it owns.
    pub fn into_bson(self) -> Bson {
        match self {
            Val::Bson(value) => value,
            Val::Doc(fields) => Bson::Document(fields.into_document()),
            Val::Array(items) => Bson::Array(items.into_iter().map(Val::into_bson).collect()),
        }
    }

    /// A copy of a value, keeping the removed fields of its documents.
    pub fn from_value(value: Value<'_>) -> Val {
        match value {
            Value::Document(Doc::Fields(fields)) => Val::Doc(fields.clone()),
            Value::Array(super::value::Arr::Vals(items)) => Val::Array(items.to_vec()),
            other => Val::Bson(other.to_bson()),
        }
    }

    /// A view of the value.
    pub fn as_value(&self) -> Value<'_> {
        Value::from(self)
    }

    /// Whether the value is a document.
    pub fn is_document(&self) -> bool {
        matches!(self, Val::Doc(_) | Val::Bson(Bson::Document(_)))
    }
}

impl From<Bson> for Val {
    fn from(value: Bson) -> Self {
        Val::Bson(value)
    }
}

impl Fields {
    /// No fields.
    pub fn new() -> Self {
        Fields::default()
    }

    /// The fields of a document, to change: a changed document keeps its removed fields.
    pub fn from_doc(document: Doc<'_>) -> Fields {
        match document {
            Doc::Fields(fields) => fields.clone(),
            Doc::Owned(document) => Fields::from(document.clone()),
            other => Fields {
                entries: other
                    .iter()
                    .map(|(name, value)| (name.to_owned(), Some(Val::Bson(value.to_bson()))))
                    .collect(),
            },
        }
    }

    /// The value of a field, if it is there and not removed.
    pub fn get(&self, name: &str) -> Option<&Val> {
        self.entries.iter().find(|(key, _)| key == name).and_then(|(_, value)| value.as_ref())
    }

    /// Takes the value of a field out, leaving its place (to put a value back with
    /// [`Fields::set`]).
    pub fn take(&mut self, name: &str) -> Option<Val> {
        self.entries.iter_mut().find(|(key, _)| key == name).and_then(|(_, value)| value.take())
    }

    /// Takes the value at a dotted path through documents out, leaving its place (to put a value
    /// back with [`Fields::set_nested`]).
    pub fn take_nested(&mut self, path: &[String]) -> Option<Val> {
        let (first, rest) = path.split_first()?;
        if rest.is_empty() {
            return self.take(first);
        }
        let slot = self.entries.iter_mut().find(|(key, _)| key == first)?.1.as_mut()?;
        if let Val::Bson(Bson::Document(document)) = slot {
            *slot = Val::Doc(Fields::from(std::mem::take(document)));
        }
        match slot {
            Val::Doc(fields) => fields.take_nested(rest),
            _ => None,
        }
    }

    /// Sets a field (`MutableDocument::setField`): in the place of the field, removed or not, or
    /// else at the end. A missing value removes the field and keeps its place.
    pub fn set(&mut self, name: &str, value: Option<Val>) {
        match self.entries.iter_mut().find(|(key, _)| key == name) {
            Some((_, slot)) => *slot = value,
            None => self.entries.push((name.to_owned(), value)),
        }
    }

    /// Adds a field at the end (`MutableDocument::addField`), as a new document is built.
    pub fn add(&mut self, name: &str, value: Option<Val>) {
        self.entries.push((name.to_owned(), value));
    }

    /// Sets a field at a dotted path (`MutableDocument::setNestedField`): a value on the way that
    /// is not a document becomes an empty one.
    pub fn set_nested(&mut self, path: &[String], value: Option<Val>) {
        let Some((first, rest)) = path.split_first() else { return };
        if rest.is_empty() {
            self.set(first, value);
            return;
        }
        let mut nested = match self.take(first) {
            Some(Val::Doc(fields)) => fields,
            Some(Val::Bson(Bson::Document(document))) => Fields::from(document),
            _ => Fields::new(),
        };
        nested.set_nested(rest, value);
        self.set(first, Some(Val::Doc(nested)));
    }

    /// The fields that are there, in order.
    pub fn iter(&self) -> impl Iterator<Item = (&str, &Val)> {
        self.entries.iter().filter_map(|(name, value)| value.as_ref().map(|value| (name.as_str(), value)))
    }

    /// The raw entries: the fields with their values, `None` where a field was removed.
    pub(crate) fn entries(&self) -> &[(String, Option<Val>)] {
        &self.entries
    }

    /// The number of fields that are there.
    pub fn len(&self) -> usize {
        self.entries.iter().filter(|(_, value)| value.is_some()).count()
    }

    /// Whether no field is there.
    pub fn is_empty(&self) -> bool {
        self.entries.iter().all(|(_, value)| value.is_none())
    }

    /// The document written out: removed fields left out.
    pub fn to_document(&self) -> Document {
        self.iter().map(|(name, value)| (name.to_owned(), value.to_bson())).collect()
    }

    /// The document written out, without copying what it owns.
    pub fn into_document(self) -> Document {
        self.entries.into_iter().filter_map(|(name, value)| value.map(|value| (name, value.into_bson()))).collect()
    }
}

impl From<Document> for Fields {
    fn from(document: Document) -> Self {
        Fields { entries: document.into_iter().map(|(name, value)| (name, Some(Val::Bson(value)))).collect() }
    }
}

impl<'a> From<&'a Val> for Value<'a> {
    fn from(value: &'a Val) -> Self {
        match value {
            Val::Bson(value) => Value::from(value),
            Val::Doc(fields) => Value::Document(Doc::Fields(fields)),
            Val::Array(items) => Value::Array(super::value::Arr::Vals(items)),
        }
    }
}

#[cfg(test)]
mod tests {
    use bson::doc;

    use super::*;

    #[test]
    fn a_removed_field_comes_back_in_its_place() {
        let mut fields = Fields::from(doc! {"_id": 1, "a": 1, "b": 2});
        fields.set("a", None);
        assert_eq!(fields.to_document(), doc! {"_id": 1, "b": 2});
        fields.set("c", Some(Val::Bson(Bson::Int32(3))));
        fields.set("a", Some(Val::Bson(Bson::Int32(9))));
        assert_eq!(fields.to_document(), doc! {"_id": 1, "a": 9, "b": 2, "c": 3});
    }

    #[test]
    fn set_nested_replaces_values_that_are_not_documents() {
        let mut fields = Fields::from(doc! {"a": 5, "b": {"c": 1}});
        fields.set_nested(&["a".to_owned(), "x".to_owned()], Some(Val::Bson(Bson::Int32(1))));
        fields.set_nested(&["b".to_owned(), "d".to_owned()], Some(Val::Bson(Bson::Int32(2))));
        assert_eq!(fields.to_document(), doc! {"a": {"x": 1}, "b": {"c": 1, "d": 2}});
    }

    #[test]
    fn views_skip_removed_fields() {
        let mut fields = Fields::from(doc! {"a": 1, "b": 2});
        fields.set("a", None);
        let view = Doc::Fields(&fields);
        assert_eq!(view.len(), 1);
        assert!(view.get("a").is_none());
        assert_eq!(view.iter().map(|(name, _)| name).collect::<Vec<_>>(), vec!["b"]);
    }
}
