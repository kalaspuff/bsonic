//! Sorting documents as `find` and `$sort` do.
//!
//! A document sorts by the first key an index over the sort fields would hold for it
//! (`SortKeyGenerator`): `{a: 1}` reads `{a: [3, 1]}` as 1 and `{a: -1}` reads it as 3, a missing
//! field reads as null and an empty array as `undefined`, which sorts before null. Two fields
//! that both go through arrays cannot sort ("parallel arrays"). A sort by `_id` alone reads the
//! whole `_id`, as the index of `_id` does. Documents with equal keys come out where the
//! server's sorter leaves them (see [`sort`](super::sort)).

use std::cmp::Ordering;

use super::collation::Collator;
use super::compare::compare;
use super::display::{self, Length};
use super::error::{Error, Result};
use super::field_path;
use super::path::Container;
use super::value::{Arr, Doc, Value};
use super::{Options, Version, sort};

/// A parsed sort specification: `{a: 1, "b.c": -1}`.
#[derive(Clone, Debug)]
pub struct SortSpec {
    parts: Vec<Part>,
    collator: Collator,
    version: Version,
}

#[derive(Clone, Debug)]
struct Part {
    path: String,
    ascending: bool,
}

/// Where a sort specification comes from: they differ in what they accept.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SortSource {
    /// The `sort` of `find`: may be empty (`{$natural: 1}` is the find's, see
    /// [`find`](super::find)).
    Find,
    /// A `$sort` stage.
    Stage,
}

impl SortSpec {
    /// Parses a sort specification (`SortPattern`).
    pub fn parse(spec: Doc<'_>, source: SortSource, options: &Options) -> Result<SortSpec> {
        let collator = options.collator.clone();
        if source == SortSource::Stage && spec.is_empty() {
            return Err(Error::server(15976, "$sort stage must have at least one sort key"));
        }
        let mut parts: Vec<Part> = Vec::new();
        for (name, direction) in spec.iter() {
            if let Value::Document(meta) = direction {
                if meta.first().is_none_or(|(key, _)| key != "$meta") {
                    return Err(Error::server(17312, "$meta is the only expression supported by $sort right now"));
                }
                return Err(Error::not_implemented("$meta sorts"));
            }
            if !direction.is_number() {
                return Err(Error::server(
                    15974,
                    format!("Illegal key in $sort specification: {}", display::element(name, direction, Length::Short)),
                ));
            }
            let ascending = match direction_of(direction) {
                Some(1) => true,
                Some(-1) => false,
                _ => {
                    return Err(Error::server(
                        15975,
                        "$sort key ordering must be 1 (for ascending) or -1 (for descending)",
                    ));
                }
            };
            field_path::validate(name, options.version)?;
            if parts.iter().any(|part| part.path == name) {
                return Err(Error::server(
                    7472500,
                    format!("$sort key must not contain duplicate keys (duplicate: '{name}')"),
                ));
            }
            parts.push(Part { path: name.to_owned(), ascending });
        }
        Ok(SortSpec { parts, collator, version: options.version })
    }

    /// Whether the specification sorts nothing (`{}` in `find`).
    pub fn is_empty(&self) -> bool {
        self.parts.is_empty()
    }

    /// The paths sorted by, with whether each is ascending (`SortPattern`): two sorts with the
    /// same pattern sort alike.
    pub fn pattern(&self) -> impl Iterator<Item = (&str, bool)> {
        self.parts.iter().map(|part| (part.path.as_str(), part.ascending))
    }

    /// Sorts items in the order they arrive (the collection's order, or the previous stage's).
    /// `limit` is how many sorted items the caller keeps, counting those it skips: a limit
    /// changes which of the items with equal keys come first, as it does in the server. Returns
    /// the items kept, in order.
    pub fn sort<T>(&self, items: Vec<T>, limit: Option<usize>, document: impl Fn(&T) -> Doc<'_>) -> Result<Vec<T>> {
        let order = self.order(&items, limit, document)?;
        let mut slots: Vec<Option<T>> = items.into_iter().map(Some).collect();
        Ok(order.into_iter().filter_map(|index| slots[index].take()).collect())
    }

    /// The indexes of the items, in sorted order, up to `limit`.
    pub fn order<'i, T>(
        &self,
        items: &'i [T],
        limit: Option<usize>,
        document: impl Fn(&'i T) -> Doc<'i>,
    ) -> Result<Vec<usize>> {
        if self.parts.is_empty() {
            let mut order: Vec<usize> = (0..items.len()).collect();
            if let Some(limit) = limit.filter(|limit| *limit > 0) {
                order.truncate(limit);
            }
            return Ok(order);
        }
        let keys = items.iter().map(|item| self.key(document(item))).collect::<Result<Vec<_>>>()?;
        let stable = self.version == Version::V7_0;
        Ok(sort::sorter_order(items.len(), limit, stable, |a, b| {
            self.compare_keys(&keys[a], &keys[b]) == Ordering::Less
        }))
    }

    /// The key a document sorts by: the first key an index over the sort fields holds for it.
    /// A sort by `_id` alone takes the whole value, arrays too, as the server's index of `_id`
    /// does (`BtreeKeyGenerator`, which reads `_id` alone without unwinding arrays: stored
    /// documents never hold one there, but the documents of a pipeline may).
    pub fn key<'a>(&self, document: Doc<'a>) -> Result<Vec<Value<'a>>> {
        if let [part] = self.parts.as_slice()
            && part.path == "_id"
        {
            return Ok(vec![document.get("_id").unwrap_or(Value::Null)]);
        }
        let names: Vec<&str> = self.parts.iter().map(|part| part.path.as_str()).collect();
        let fixed = vec![Value::Null; names.len()];
        let positional = vec![Positional::default(); names.len()];
        let mut best: Option<Vec<Value<'a>>> = None;
        let mut emit = |key: &[Value<'a>]| {
            if best.as_deref().is_none_or(|best| self.compare_keys(key, best) == Ordering::Less) {
                best = Some(key.to_vec());
            }
        };
        let parallel = |_: &str, _: &str| Error::bad_value("cannot sort with keys that are parallel arrays");
        keys(&names, &fixed, Some(Container::Document(document)), &positional, &parallel, &mut emit)?;
        Ok(best.unwrap_or_else(|| vec![Value::Null; self.parts.len()]))
    }

    /// Compares two sort keys in the order of the specification.
    pub fn compare_keys(&self, a: &[Value<'_>], b: &[Value<'_>]) -> Ordering {
        for ((x, y), part) in a.iter().zip(b).zip(&self.parts) {
            let ordering = compare(*x, *y, &self.collator);
            let ordering = if part.ascending { ordering } else { ordering.reverse() };
            if ordering != Ordering::Equal {
                return ordering;
            }
        }
        Ordering::Equal
    }
}

/// A sort direction: numbers truncate toward zero, as `safeNumberLong` does.
fn direction_of(value: Value<'_>) -> Option<i64> {
    match value {
        Value::Int32(number) => Some(i64::from(number)),
        Value::Int64(number) => Some(number),
        Value::Double(number) if number.is_finite() => Some(number.trunc() as i64),
        Value::Decimal128(_) => {
            let number = super::filter::number_as_f64(value);
            number.is_finite().then(|| number.trunc() as i64)
        }
        _ => None,
    }
}

/// What a path at an array element's position reads (`PositionalPathInfo`): `{"a.0.b": 1}` reads
/// `b` of the first element of `a` for every element of `a`.
#[derive(Clone, Copy, Default)]
struct Positional<'a, 's> {
    /// The element at the position.
    indexed: Option<Value<'a>>,
    /// The array.
    array: Option<Arr<'a>>,
    /// The path after what `dotted` read.
    remaining: &'s str,
    /// What the path reads from the array.
    dotted: Option<Value<'a>>,
}

/// The keys an index over the dotted paths `fields` holds for a document
/// (`BtreeKeyGenerator::getKeys`): one for each element of the array a path goes through, a
/// missing field as null and an empty array as `undefined`. Two paths that go through different
/// arrays are refused (`CannotIndexParallelArrays`). The keys may repeat.
pub fn index_keys<'a>(document: Doc<'a>, fields: &[&str]) -> Result<Vec<Vec<Value<'a>>>> {
    let fixed = vec![Value::Null; fields.len()];
    let positional = vec![Positional::default(); fields.len()];
    let mut found = Vec::new();
    let parallel =
        |current: &str, first: &str| Error::server(171, format!("cannot index parallel arrays [{current}] [{first}]"));
    keys(fields, &fixed, Some(Container::Document(document)), &positional, &parallel, &mut |key| {
        found.push(key.to_vec());
    })?;
    Ok(found)
}

/// `BtreeKeyGenerator::_getKeysWithArray`: calls `emit` with each key of the document.
/// `parallel` makes the error of two paths through different arrays, from the names of the
/// array fields (the one found second first).
fn keys<'a, 's>(
    names: &[&'s str],
    fixed: &[Value<'a>],
    container: Option<Container<'a>>,
    positional: &[Positional<'a, 's>],
    parallel: &dyn Fn(&str, &str) -> Error,
    emit: &mut dyn FnMut(&[Value<'a>]),
) -> Result<()> {
    let mut names = names.to_vec();
    let mut fixed = fixed.to_vec();
    let mut array: Option<(Arr<'a>, &'s str)> = None;
    let mut through_array: Vec<usize> = Vec::new();
    let mut expand = true;
    for index in 0..names.len() {
        if names[index].is_empty() {
            continue;
        }
        let before = names[index];
        let (element, nested) = extract_next(container, &positional[index], &mut names[index])?;
        match element {
            None => {
                fixed[index] = Value::Null;
                names[index] = "";
            }
            Some(Value::Array(found)) => {
                through_array.push(index);
                let field = array_field(before, names[index]);
                match array {
                    None => array = Some((found, field)),
                    Some((existing, first)) if !same_array(existing, found) => return Err(parallel(field, first)),
                    Some(_) => {}
                }
                if nested {
                    expand = false;
                }
            }
            Some(value) => fixed[index] = value,
        }
    }
    let Some((array, _)) = array else {
        emit(&fixed);
        return Ok(());
    };
    if array.is_empty() {
        // An empty array is `undefined`, and the paths through it read nothing.
        for &index in &through_array {
            if names[index].is_empty() {
                fixed[index] = Value::Undefined;
            }
        }
        let none = vec![Positional::default(); names.len()];
        return keys(&names, &fixed, None, &none, parallel, emit);
    }
    let mut below = vec![Positional::default(); names.len()];
    for index in 0..names.len() {
        if names[index].is_empty() {
            continue;
        }
        let part = names[index].split('.').next().unwrap_or_default();
        if let Some(indexed) = Container::Array(array).get(part) {
            let mut remaining = names[index];
            let dotted = extract_at_path_or_array(Container::Array(array), &mut remaining);
            below[index] = Positional { indexed: Some(indexed), array: Some(array), remaining, dotted };
        }
    }
    for element in array.iter() {
        let mut element_fixed = fixed.clone();
        for &index in &through_array {
            if names[index].is_empty() {
                element_fixed[index] = if expand { element } else { Value::Array(array) };
            }
        }
        let inner = match element {
            Value::Document(document) => Some(Container::Document(document)),
            _ => None,
        };
        keys(&names, &element_fixed, inner, &below, parallel, emit)?;
    }
    Ok(())
}

/// The name of the array field a path read up to (the server's `BSONElement::fieldName`): the
/// last part of `before` that `after` (what is left of the path) does not hold.
fn array_field<'s>(before: &'s str, after: &str) -> &'s str {
    let read = before.strip_suffix(after).map_or(before, |read| read.trim_end_matches('.'));
    read.rsplit('.').next().unwrap_or(read)
}

/// `_extractNextElement`: what the next part of a path reads, and whether it read an array at
/// an array's position.
fn extract_next<'a, 's>(
    container: Option<Container<'a>>,
    positional: &Positional<'a, 's>,
    path: &mut &'s str,
) -> Result<(Option<Value<'a>>, bool)> {
    let first = path.split('.').next().unwrap_or_default();
    let has_field = container.and_then(|container| container.get(first)).is_some();
    if has_field && let (Some(_), Some(array)) = (positional.indexed, positional.array) {
        return Err(Error::server(
            16746,
            format!(
                "Ambiguous field name found in array (do not use numeric field names in embedded elements in an \
                 array), field: '{first}' for array: {}",
                array_as_object(array)
            ),
        ));
    }
    if has_field && let Some(container) = container {
        return Ok((extract_at_path_or_array(container, path), false));
    }
    if let Some(indexed) = positional.indexed {
        *path = positional.remaining;
        return Ok((positional.dotted, matches!(indexed, Value::Array(_))));
    }
    Ok((None, false))
}

/// `extractElementAtPathOrArrayAlongPath`: follows a path through documents and stops at the
/// first array, leaving in `path` what is left of it.
fn extract_at_path_or_array<'a>(mut container: Container<'a>, path: &mut &str) -> Option<Value<'a>> {
    loop {
        let (first, rest) = match path.find('.') {
            Some(dot) => (&path[..dot], &path[dot + 1..]),
            None => (*path, ""),
        };
        *path = rest;
        let found = container.get(first)?;
        match found {
            Value::Array(_) => return Some(found),
            _ if path.is_empty() => return Some(found),
            Value::Document(document) => container = Container::Document(document),
            _ => return None,
        }
    }
}

/// Whether two arrays are the same array of the document.
fn same_array(a: Arr<'_>, b: Arr<'_>) -> bool {
    match (a, b) {
        (Arr::Owned(a), Arr::Owned(b)) => std::ptr::eq(a, b),
        (Arr::Raw(a), Arr::Raw(b)) => std::ptr::eq(a, b),
        (Arr::Vals(a), Arr::Vals(b)) => std::ptr::eq(a, b),
        _ => false,
    }
}

/// An array written as the server writes its object (`{ 0: 1, 1: 2 }`).
fn array_as_object(array: Arr<'_>) -> String {
    let document: bson::Document =
        array.iter().enumerate().map(|(index, value)| (index.to_string(), value.to_bson())).collect();
    let text = display::document((&document).into(), Length::Short);
    const MAX: usize = 1024;
    if text.len() < MAX {
        return text;
    }
    let head: String = text.chars().take(MAX / 3).collect();
    let tail: String = text.chars().rev().take(MAX / 3).collect::<Vec<_>>().into_iter().rev().collect();
    format!("{head} .......... {tail}")
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    fn key_of(spec: bson::Document, document: &bson::Document) -> Vec<Bson> {
        let spec = SortSpec::parse((&spec).into(), SortSource::Find, &Options::default()).expect("a valid sort");
        spec.key(document.into()).expect("a key").iter().map(Value::to_bson).collect()
    }

    #[test]
    fn arrays_sort_by_their_least_or_greatest_element() {
        let document = doc! {"a": [3, 1, 2]};
        assert_eq!(key_of(doc! {"a": 1}, &document), vec![Bson::Int32(1)]);
        assert_eq!(key_of(doc! {"a": -1}, &document), vec![Bson::Int32(3)]);
    }

    #[test]
    fn missing_fields_are_null_and_empty_arrays_undefined() {
        assert_eq!(key_of(doc! {"a": 1}, &doc! {}), vec![Bson::Null]);
        assert_eq!(key_of(doc! {"a": 1}, &doc! {"a": []}), vec![Bson::Undefined]);
        assert_eq!(key_of(doc! {"a.b": 1}, &doc! {"a": []}), vec![Bson::Null]);
    }

    #[test]
    fn parallel_arrays_do_not_sort() {
        let spec =
            SortSpec::parse((&doc! {"a": 1, "b": 1}).into(), SortSource::Find, &Options::default()).expect("a sort");
        let document = doc! {"a": [1], "b": [2]};
        assert!(spec.key((&document).into()).is_err());
        // Empty arrays too, owned or raw: they are different arrays.
        let document = doc! {"a": [], "b": []};
        assert!(spec.key((&document).into()).is_err());
        let raw = bson::RawDocumentBuf::try_from(&document).expect("raw");
        assert!(spec.key((&*raw).into()).is_err());
        // One array read by both fields is no parallel array.
        let spec = SortSpec::parse((&doc! {"a.b": 1, "a.c": 1}).into(), SortSource::Find, &Options::default())
            .expect("a sort");
        assert!(spec.key((&doc! {"a": [{"b": 1, "c": 2}]}).into()).is_ok());
    }

    fn index_keys_of(fields: &[&str], document: &bson::Document) -> Result<Vec<Vec<Bson>>> {
        let keys = index_keys(document.into(), fields)?;
        Ok(keys.iter().map(|key| key.iter().map(Value::to_bson).collect()).collect())
    }

    #[test]
    fn an_index_holds_a_key_for_each_element() {
        let keys = index_keys_of(&["a", "b"], &doc! {"a": [1, 2, 1], "b": "x"}).expect("keys");
        let x = || Bson::String("x".to_owned());
        assert_eq!(keys, vec![vec![Bson::Int32(1), x()], vec![Bson::Int32(2), x()], vec![Bson::Int32(1), x()]]);
        assert_eq!(
            index_keys_of(&["a.b"], &doc! {"a": [{"b": 1}, {"c": 2}]}).expect("keys"),
            vec![vec![Bson::Int32(1)], vec![Bson::Null]]
        );
        assert_eq!(index_keys_of(&["a"], &doc! {}).expect("keys"), vec![vec![Bson::Null]]);
        assert_eq!(index_keys_of(&["a"], &doc! {"a": []}).expect("keys"), vec![vec![Bson::Undefined]]);
    }

    #[test]
    fn an_index_refuses_parallel_arrays_by_their_names() {
        let error = index_keys_of(&["a.b", "c"], &doc! {"a": {"b": [1]}, "c": [2]}).expect_err("parallel arrays");
        assert_eq!(error, Error::server(171, "cannot index parallel arrays [c] [b]"));
    }
}
