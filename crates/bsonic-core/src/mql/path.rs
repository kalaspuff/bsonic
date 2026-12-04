//! Dotted paths, and the values a filter reads through them with MongoDB's array semantics.
//!
//! A path walks through embedded documents. At an array it reads every element: each embedded
//! document continues the path, and a numeric part also selects the element at that position.
//! At the end of the path, an array yields its elements and then itself, unless the operator
//! reads arrays whole (`$size`, `$elemMatch`). A path that ends at a missing field yields a
//! missing value. This follows the server's `BSONElementIterator`.

use super::value::{Arr, Doc, Value};

/// What a path yields at its end when the value there is an array.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Leaf {
    /// The elements, then the array itself (comparisons, `$in`, `$type`, `$exists`, ...).
    Traverse,
    /// The array only (`$size`, `$elemMatch`).
    Whole,
}

/// A dotted path, split into its parts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Path {
    parts: Vec<String>,
}

impl Path {
    /// Splits a dotted path (`"a.b.0"`).
    pub fn parse(dotted: &str) -> Path {
        Path { parts: dotted.split('.').map(str::to_owned).collect() }
    }

    /// The empty path: the value itself.
    pub fn empty() -> Path {
        Path { parts: Vec::new() }
    }

    /// The parts.
    pub fn parts(&self) -> &[String] {
        &self.parts
    }

    /// Whether this is the empty path.
    pub fn is_empty(&self) -> bool {
        self.parts.is_empty()
    }

    /// The dotted form.
    pub fn dotted(&self) -> String {
        self.parts.join(".")
    }
}

/// Whether a path part is all digits (an array offset candidate). The empty part counts, as it
/// does in the server.
pub fn is_all_digits(part: &str) -> bool {
    part.bytes().all(|byte| byte.is_ascii_digit())
}

/// Whether a path part is a position in an array as the server's planners read one
/// (`FieldRef::isNumericPathComponentStrict`): digits, without a leading zero but in `0`.
pub fn is_strict_position(part: &str) -> bool {
    !part.is_empty() && is_all_digits(part) && (part == "0" || !part.starts_with('0'))
}

/// Calls `visit` with each value MongoDB's matcher reads through `path` from `root` (a document,
/// or an array element that `$elemMatch` reads as one), `None` standing for a missing value.
/// Stops and returns `true` as soon as `visit` does.
pub fn any_value<'a>(
    root: Value<'a>,
    path: &[String],
    leaf: Leaf,
    visit: &mut dyn FnMut(Option<Value<'a>>) -> bool,
) -> bool {
    if path.is_empty() {
        return visit(Some(root));
    }
    match root {
        Value::Document(document) => from_document(document, path, 0, leaf, visit),
        Value::Array(array) => {
            // An array element read as a document: its fields are its offsets.
            from_container(Container::Array(array), path, 0, leaf, visit)
        }
        _ => visit(None),
    }
}

#[derive(Clone, Copy)]
pub(crate) enum Container<'a> {
    Document(Doc<'a>),
    Array(Arr<'a>),
}

impl<'a> Container<'a> {
    pub(crate) fn get(self, key: &str) -> Option<Value<'a>> {
        match self {
            Container::Document(document) => document.get(key),
            Container::Array(array) => array_offset(key).and_then(|index| array.get(index)),
        }
    }
}

/// The array position a field name stands for in an array read as a document: its canonical
/// decimal form only ("1", not "01").
pub(crate) fn array_offset(key: &str) -> Option<usize> {
    if key.is_empty() || !is_all_digits(key) || (key.len() > 1 && key.starts_with('0')) {
        return None;
    }
    key.parse().ok()
}

fn from_document<'a>(
    document: Doc<'a>,
    path: &[String],
    start: usize,
    leaf: Leaf,
    visit: &mut dyn FnMut(Option<Value<'a>>) -> bool,
) -> bool {
    from_container(Container::Document(document), path, start, leaf, visit)
}

/// `getFieldDottedOrArray`, then the iteration.
fn from_container<'a>(
    container: Container<'a>,
    path: &[String],
    start: usize,
    leaf: Leaf,
    visit: &mut dyn FnMut(Option<Value<'a>>) -> bool,
) -> bool {
    let mut current = container;
    let mut index = start;
    loop {
        let found = current.get(&path[index]);
        match found {
            None => return visit(None),
            Some(Value::Document(document)) if index + 1 < path.len() => {
                current = Container::Document(document);
                index += 1;
            }
            Some(Value::Array(array)) => {
                let rest = index + 1;
                if ends(path, rest) && leaf == Leaf::Whole {
                    return visit(Some(Value::Array(array)));
                }
                return in_array(array, path, rest, leaf, visit);
            }
            Some(value) => {
                // A value in the middle of the path that is not a document: missing.
                return visit(if index + 1 < path.len() { None } else { Some(value) });
            }
        }
    }
}

/// Whether nothing of the path is left at `index`. The server reads what is left of a path
/// after an array as a dotted string, so a last empty part (`"a."`) leaves nothing.
fn ends(path: &[String], index: usize) -> bool {
    index >= path.len() || (index + 1 == path.len() && path[index].is_empty())
}

/// The `IN_ARRAY` state: the elements of `array`, with the path continuing at `rest`.
fn in_array<'a>(
    array: Arr<'a>,
    path: &[String],
    rest: usize,
    leaf: Leaf,
    visit: &mut dyn FnMut(Option<Value<'a>>) -> bool,
) -> bool {
    let has_more = !ends(path, rest);
    let next = path.get(rest).map(String::as_str);
    let next_is_number = next.is_some_and(is_all_digits);
    for (position, element) in array.iter().enumerate() {
        if !has_more {
            if visit(Some(element)) {
                return true;
            }
            continue;
        }
        let offset_match = next_is_number && next == Some(position.to_string().as_str());
        match element {
            Value::Document(document) => {
                if from_document(document, path, rest, leaf, visit) {
                    return true;
                }
                if offset_match {
                    if rest + 1 == path.len() {
                        if visit(Some(element)) {
                            return true;
                        }
                    } else if from_document(document, path, rest + 1, leaf, visit) {
                        return true;
                    }
                }
            }
            _ if offset_match => {
                if rest + 1 == path.len() {
                    if visit(Some(element)) {
                        return true;
                    }
                } else if let Value::Array(inner) = element
                    && in_array(inner, path, rest + 1, leaf, visit)
                {
                    return true;
                }
            }
            _ => {}
        }
    }
    if has_more {
        return false;
    }
    // The path ends at this array: after its elements, the array itself.
    visit(Some(Value::Array(array)))
}

#[cfg(test)]
mod tests {
    use bson::{Bson, doc};

    use super::*;

    fn values(document: &bson::Document, path: &str, leaf: Leaf) -> Vec<Option<Bson>> {
        let mut out = Vec::new();
        let path = Path::parse(path);
        any_value(Value::Document(Doc::Owned(document)), path.parts(), leaf, &mut |value| {
            out.push(value.map(|value| value.to_bson()));
            false
        });
        out
    }

    #[test]
    fn walks_documents_and_arrays() {
        let document = doc! {"a": [{"b": 1}, {"c": 2}, 3, {"b": [4, 5]}]};
        assert_eq!(
            values(&document, "a.b", Leaf::Traverse),
            vec![
                Some(Bson::Int32(1)),
                None,
                Some(Bson::Int32(4)),
                Some(Bson::Int32(5)),
                Some(Bson::Array(vec![Bson::Int32(4), Bson::Int32(5)]))
            ]
        );
        assert_eq!(values(&document, "a.b", Leaf::Whole), vec![Some(Bson::Int32(1)), None, Some(bson::bson!([4, 5]))]);
        assert_eq!(values(&doc! {"a": 1}, "a.b", Leaf::Traverse), vec![None]);
        assert_eq!(values(&doc! {"a": [1, 2]}, "a.b", Leaf::Traverse), Vec::<Option<Bson>>::new());
    }

    #[test]
    fn numeric_parts_are_offsets_and_field_names() {
        let document = doc! {"a": [{"b": 1}, {"0": {"b": 2}}]};
        assert_eq!(values(&document, "a.0.b", Leaf::Traverse), vec![None, Some(Bson::Int32(1)), Some(Bson::Int32(2))]);
        assert_eq!(values(&doc! {"a": [[1, 2], 3]}, "a.0", Leaf::Traverse), vec![Some(bson::bson!([1, 2]))]);
        assert_eq!(values(&doc! {"a": [[{"b": 1}]]}, "a.0.b", Leaf::Traverse), vec![Some(Bson::Int32(1))]);
    }

    #[test]
    fn an_empty_last_part_after_an_array_ends_the_path() {
        let traversed = vec![Some(Bson::Int32(1)), Some(Bson::Int32(2)), Some(bson::bson!([1, 2]))];
        assert_eq!(values(&doc! {"a": [1, 2]}, "a.", Leaf::Traverse), traversed);
        assert_eq!(values(&doc! {"a": {"": 3}}, "a.", Leaf::Traverse), vec![Some(Bson::Int32(3))]);
    }
}
