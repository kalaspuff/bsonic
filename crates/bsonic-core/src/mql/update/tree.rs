//! The tree of an update document's operators, by path (the server's `UpdateObjectNode` and
//! `UpdateArrayNode`), and how it applies to a document.
//!
//! Every operator's path becomes a branch: `{$set: {"a.b": 1}, $inc: {"a.c": 1}}` is the object
//! node `a` with the leaves `b` and `c`. Two operators on the same path, or on paths of which one
//! is a prefix of the other, conflict. The tree applies field by field in the server's order
//! (numeric names by value, then by bytes), so that fields it creates come in the server's
//! order. `$[]` and `$[<identifier>]` make array nodes: their children apply to every element,
//! or to the elements that the identifier's array filter matches.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet};

use bson::{Bson, Document};

use super::diff::{Part, UpdateLog};
use super::modifier::{Env, Modified, Modifier, Op, Target, rename_error};
use super::storage::{self, Name, Place, element_string};
use crate::mql::Options;
use crate::mql::display::{self, Length};
use crate::mql::error::{Error, Result, codes};
use crate::mql::filter::Filter;
use crate::mql::value::Value;

/// The most elements an update pads an array with to reach an index (`kMaxPaddingAllowed`).
const MAX_PADDING: usize = 1_500_000;
/// `CannotBackfillArray`.
const CANNOT_BACKFILL_ARRAY: i32 = 34;

/// The array filters of an update, by identifier.
pub(crate) type ArrayFilters = BTreeMap<String, Filter>;

/// The elements an update padded arrays with to reach an index: the ranges of indexes, by the
/// path of the array (each array index in it as a number). The server makes them as nulls with
/// an empty field name (`maybePadTo`), which they keep for the rest of the update, and its
/// messages print them so (`{: null}`). One range per padding, however many elements it made
/// (up to [`MAX_PADDING`]), kept by its start (start to end): paddings of one array never
/// overlap, so the one that starts at or before an index is the only one that may hold it.
pub(crate) type Padded = BTreeMap<Vec<String>, BTreeMap<usize, usize>>;

/// A node of the tree.
#[derive(Clone, Debug)]
pub(crate) enum Node {
    Internal(Internal),
    Leaf(Modifier),
}

/// A node with children: the fields of a document, or the elements of an array (`$[]`).
#[derive(Clone, Debug, Default)]
pub(crate) struct Internal {
    array: bool,
    /// Sorted: object children by [`field_order`], array children by bytes (`""` is `$[]`).
    children: Vec<(String, Node)>,
}

/// The order of the fields of an object node (`cmpPathsAndArrayIndexes`): names that are
/// numbers without leading zeros compare as numbers, all others by bytes.
fn field_order(a: &str, b: &str) -> Ordering {
    let (x, y) = (a.as_bytes(), b.as_bytes());
    let plain = |s: &[u8]| s.is_empty() || !s[0].is_ascii_digit() || (s[0] == b'0' && s.len() > 1);
    if plain(x) || plain(y) {
        return x.cmp(y);
    }
    if x.len() != y.len() {
        return x.len().cmp(&y.len());
    }
    for (p, q) in x.iter().zip(y) {
        if !p.is_ascii_digit() || !q.is_ascii_digit() {
            break;
        }
        if p != q {
            return p.cmp(q);
        }
    }
    x.cmp(y)
}

impl Internal {
    fn new(array: bool) -> Self {
        Internal { array, children: Vec::new() }
    }

    fn order(&self, a: &str, b: &str) -> Ordering {
        if self.array { a.as_bytes().cmp(b.as_bytes()) } else { field_order(a, b) }
    }

    fn search(&self, name: &str) -> std::result::Result<usize, usize> {
        self.children.binary_search_by(|(child, _)| self.order(child, name))
    }

    fn get(&self, name: &str) -> Option<&Node> {
        self.search(name).ok().map(|index| &self.children[index].1)
    }

    fn insert(&mut self, name: String, node: Node) {
        if let Err(index) = self.search(&name) {
            self.children.insert(index, (name, node));
        }
    }

    pub(crate) fn root() -> Self {
        Internal::new(false)
    }
}

/// The parts of a dotted path (`FieldRef`): the empty path has none.
/// The most parts an update path may have: the server refuses a path of 256 parts, though its
/// message speaks of 255 dots.
const MAX_PATH_PARTS: usize = 255;

fn parts_of(path: &str) -> Vec<String> {
    if path.is_empty() { Vec::new() } else { path.split('.').map(str::to_owned).collect() }
}

/// `isArrayFilterIdentifier`: `$[]` or `$[<identifier>]`.
fn is_identifier(part: &str) -> bool {
    part.len() >= 3 && part.starts_with("$[") && part.ends_with(']')
}

/// What parsing an update tracks across its operators.
pub(crate) struct Parse<'a> {
    pub(crate) filters: &'a ArrayFilters,
    pub(crate) found: BTreeSet<String>,
    pub(crate) options: &'a Options,
    /// Whether a path has the positional `$`.
    pub(crate) positional: bool,
}

impl Parse<'_> {
    /// `UpdateObjectNode::parseAndMerge`: adds one operator's field to the tree.
    pub(crate) fn merge(&mut self, root: &mut Internal, op: Op, field: &str, value: Value<'_>) -> Result<()> {
        if op != Op::Rename {
            return self.merge_path(root, field, |options| Modifier::parse(op, field, value, options));
        }
        // `$rename` keeps its source from other operators with a placeholder, then moves the
        // value at its destination.
        self.merge_path(root, field, |_| Ok(Modifier::Placeholder))?;
        let Value::String(destination) = value else {
            return Err(rename_error(format!(
                "The 'to' field for $rename must be a string: {}",
                display::element(field, value, Length::Short)
            )));
        };
        let shown = display::element(field, value, Length::Short);
        self.merge_path(root, destination, |_| {
            if destination.contains('\0') {
                return Err(rename_error("The 'to' field for $rename cannot contain an embedded null byte".to_owned()));
            }
            let from = parts_of(field);
            let to = parts_of(destination);
            if from == to {
                return Err(rename_error(format!("The source and target field for $rename must differ: {shown}")));
            }
            let is_prefix = |a: &[String], b: &[String]| a.len() < b.len() && b.starts_with(a);
            if is_prefix(&from, &to) || is_prefix(&to, &from) {
                return Err(rename_error(format!(
                    "The source and target field for $rename must not be on the same path: {shown}"
                )));
            }
            let dynamic = |parts: &[String]| parts.iter().any(|part| part == "$" || is_identifier(part));
            if dynamic(&from) {
                return Err(rename_error(format!("The source field for $rename may not be dynamic: {field}")));
            }
            if dynamic(&to) {
                return Err(rename_error(format!(
                    "The destination field for $rename may not be dynamic: {destination}"
                )));
            }
            Ok(Modifier::Rename { from, to: destination.to_owned() })
        })
    }

    fn merge_path(
        &mut self,
        root: &mut Internal,
        path: &str,
        leaf: impl FnOnce(&Options) -> Result<Modifier>,
    ) -> Result<()> {
        // `FieldRef::parse`, before anything else reads the path.
        if path.split('.').count() > MAX_PATH_PARTS {
            return Err(Error::server(10396001, "Field paths cannot contain more than 255 '.'"));
        }
        let parts = parts_of(path);
        if parts.is_empty() {
            return Err(Error::server(codes::EMPTY_FIELD_NAME, "An empty update path is not valid."));
        }
        if parts.iter().any(String::is_empty) {
            return Err(Error::server(
                codes::EMPTY_FIELD_NAME,
                format!("The update path '{path}' contains an empty field name, which is not allowed."),
            ));
        }
        let positional: Vec<usize> =
            parts.iter().enumerate().filter(|(_, part)| *part == "$").map(|(i, _)| i).collect();
        if positional.len() > 1 {
            return Err(Error::bad_value(format!("Too many positional (i.e. '$') elements found in path '{path}'")));
        }
        if positional.first() == Some(&0) {
            return Err(Error::bad_value(format!(
                "Cannot have positional (i.e. '$') element in the first position in path '{path}'"
            )));
        }
        self.positional |= !positional.is_empty();
        let modifier = leaf(self.options)?;
        let last = parts.len() - 1;
        let mut current = root;
        for index in 0..last {
            let name = self.child_name(&parts, index, path)?;
            let array = is_identifier(&parts[index + 1]);
            match current.get(&name) {
                Some(Node::Internal(child)) if child.array == array => {}
                Some(_) => {
                    return Err(Error::server(
                        codes::CONFLICTING_UPDATE_OPERATORS,
                        format!(
                            "Updating the path '{path}' would create a conflict at '{}'",
                            parts[..=index].join(".")
                        ),
                    ));
                }
                None => current.insert(name.clone(), Node::Internal(Internal::new(array))),
            }
            let position = current.search(&name).unwrap_or_default();
            current = match &mut current.children[position].1 {
                Node::Internal(child) => child,
                Node::Leaf(_) => unreachable!("checked above"),
            };
        }
        let name = self.child_name(&parts, last, path)?;
        if current.get(&name).is_some() {
            return Err(Error::server(
                codes::CONFLICTING_UPDATE_OPERATORS,
                format!("Updating the path '{path}' would create a conflict at '{path}'"),
            ));
        }
        current.insert(name, Node::Leaf(modifier));
        Ok(())
    }

    /// The child's name in the tree: the field, or the identifier of `$[<identifier>]`.
    fn child_name(&mut self, parts: &[String], index: usize, path: &str) -> Result<String> {
        let part = &parts[index];
        if !is_identifier(part) {
            return Ok(part.clone());
        }
        if index == 0 {
            return Err(Error::bad_value(format!(
                "Cannot have array filter identifier (i.e. '$[<id>]') element in the first position in path '{path}'"
            )));
        }
        let identifier = &part[2..part.len() - 1];
        if !identifier.is_empty() {
            if !self.filters.contains_key(identifier) {
                return Err(Error::bad_value(format!(
                    "No array filter found for identifier '{identifier}' in path '{path}'"
                )));
            }
            self.found.insert(identifier.to_owned());
        }
        Ok(identifier.to_owned())
    }
}

/// `parseUnsignedBase10Integer`: an array index (digits only, leading zeros allowed).
fn parse_index(field: &str) -> Option<usize> {
    if field.is_empty() || !field.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    field.parse::<u32>().ok().map(|index| index as usize)
}

/// The child of a document or array.
fn child<'a>(value: &'a Bson, field: &str) -> Option<&'a Bson> {
    match value {
        Bson::Document(document) => document.get(field),
        Bson::Array(array) => array.get(parse_index(field)?),
        _ => None,
    }
}

fn child_mut<'a>(value: &'a mut Bson, field: &str) -> Option<&'a mut Bson> {
    match value {
        Bson::Document(document) => document.get_mut(field),
        Bson::Array(array) => array.get_mut(parse_index(field)?),
        _ => None,
    }
}

fn resolve<'a>(root: &'a Bson, path: &[String]) -> Option<&'a Bson> {
    path.iter().try_fold(root, |value, part| child(value, part))
}

fn resolve_mut<'a>(root: &'a mut Bson, path: &[String]) -> Option<&'a mut Bson> {
    path.iter().try_fold(root, |value, part| child_mut(value, part))
}

fn lost() -> Error {
    Error::server(1, "the update lost track of a field it had found")
}

/// The name an element has in its parent: array elements are named by their index, but those
/// the update padded an array with, which have none ([`Padded`]).
fn element_name(root: &Bson, path: &[String], padded: &Padded) -> String {
    let Some((last, parents)) = path.split_last() else { return String::new() };
    if !padded.is_empty()
        && let Some(index) = parse_index(last)
        && let Some(ranges) = padded.get(&canonical(root, parents))
        && ranges.range(..=index).next_back().is_some_and(|(_, end)| index < *end)
    {
        return String::new();
    }
    match resolve(root, parents) {
        Some(Bson::Array(_)) => parse_index(last).map_or_else(|| last.clone(), |index| index.to_string()),
        _ => last.clone(),
    }
}

/// `path` with each part that indexes an array written as its number (`"01"` is `"1"`).
fn canonical(root: &Bson, path: &[String]) -> Vec<String> {
    let mut parts = Vec::with_capacity(path.len());
    let mut element = Some(root);
    for part in path {
        match (element, parse_index(part)) {
            (Some(Bson::Array(_)), Some(index)) => parts.push(index.to_string()),
            _ => parts.push(part.clone()),
        }
        element = element.and_then(|element| child(element, part));
    }
    parts
}

/// Records the elements that [`create_path_at`] padded the array at `path` with.
fn record_padding(root: &Bson, path: &[String], range: std::ops::Range<usize>, padded: &mut Padded) {
    if !range.is_empty() {
        padded.entry(canonical(root, path)).or_default().insert(range.start, range.end);
    }
}

/// Applies a tree to one document.
pub(crate) struct Apply<'a, 'e> {
    /// The document, as a `Bson::Document`.
    pub(crate) root: &'a mut Bson,
    /// Whether an upsert inserts the document (`$setOnInsert` applies).
    pub(crate) insert: bool,
    /// Whether changed values are checked for storage (upserts check the whole document after).
    pub(crate) validate: bool,
    pub(crate) filters: &'a ArrayFilters,
    pub(crate) env: Env<'e>,
    /// The path to the current element, as the update wrote it.
    taken: Vec<String>,
    /// The fields under it that the current node would create.
    to_create: Vec<String>,
    /// Whether the document was written to. A modifier may report a change and write nothing
    /// (`$push` with `$sort` on an empty array): the server then counts the document as not
    /// modified (`UpdateStage::transformAndUpdate`, in-place updates without damages).
    mutated: bool,
    /// Whether `_id` was created by a modifier that builds arrays (see
    /// [`Modifier::builds_array`]).
    pub(crate) id_built: bool,
    /// What the oplog records of the changes, when it is kept.
    pub(crate) log: Option<UpdateLog>,
    /// The elements the update padded arrays with.
    padded: Padded,
}

impl<'a, 'e> Apply<'a, 'e> {
    pub(crate) fn new(
        root: &'a mut Bson,
        insert: bool,
        validate: bool,
        filters: &'a ArrayFilters,
        env: Env<'e>,
    ) -> Self {
        Apply {
            root,
            insert,
            validate,
            filters,
            env,
            taken: Vec::new(),
            to_create: Vec::new(),
            mutated: false,
            id_built: false,
            log: None,
            padded: Padded::new(),
        }
    }

    /// Keeps what the oplog records of the changes ([`Apply::log`]).
    pub(crate) fn logged(mut self) -> Self {
        self.log = Some(UpdateLog::default());
        self
    }

    /// The parts of `path` (which exists), each an array index where its parent is an array.
    fn parts(&self, path: &[String]) -> Vec<Part> {
        let mut parts = Vec::with_capacity(path.len());
        let mut element = Some(&*self.root);
        for name in path {
            let index = matches!(element, Some(Bson::Array(_)));
            element = element.and_then(|element| child(element, name));
            parts.push((name.clone(), index));
        }
        parts
    }

    /// The value at `path` as the oplog records it.
    fn logged_value(&self, path: &[String]) -> bson::RawBson {
        resolve(self.root, path)
            .and_then(|value| bson::RawBson::try_from(value.clone()).ok())
            .unwrap_or(bson::RawBson::Null)
    }

    /// Applies a tree; whether the document changed.
    pub(crate) fn run(&mut self, root: &Internal) -> Result<bool> {
        let changed = self.object(root)?;
        Ok(changed && self.mutated)
    }

    fn node(&mut self, node: &Node) -> Result<bool> {
        match node {
            Node::Internal(internal) if internal.array => self.array(internal),
            Node::Internal(internal) => self.object(internal),
            Node::Leaf(modifier) => self.leaf(modifier),
        }
    }

    /// `UpdateObjectNode::apply` with `applyChild`.
    fn object(&mut self, node: &Internal) -> Result<bool> {
        let mut changed = false;
        for (field, child) in &node.children {
            let taken_before = self.taken.len();
            let exists = self.to_create.is_empty()
                && resolve(self.root, &self.taken).and_then(|element| self::child(element, field)).is_some();
            if exists {
                self.taken.push(field.clone());
            } else {
                self.to_create.push(field.clone());
            }
            changed |= self.node(child)?;
            if self.to_create.is_empty() {
                self.taken.pop();
            } else {
                self.to_create.pop();
            }
            // A child created the path this node was to create: it now exists.
            if self.taken.len() <= taken_before
                && let Some(first) = self.to_create.first()
                && resolve(self.root, &self.taken).and_then(|element| self::child(element, first)).is_some()
            {
                let created = std::mem::take(&mut self.to_create);
                self.taken.extend(created);
            }
        }
        Ok(changed)
    }

    /// `UpdateArrayNode::apply`: the children apply to the elements they match.
    fn array(&mut self, node: &Internal) -> Result<bool> {
        if !self.to_create.is_empty() {
            let path: Vec<&str> = self.taken.iter().chain(&self.to_create).map(String::as_str).collect();
            return Err(Error::bad_value(format!(
                "The path '{}' must exist in the document in order to apply array updates.",
                path.join(".")
            )));
        }
        let name = element_name(self.root, &self.taken, &self.padded);
        let element = resolve_mut(self.root, &self.taken).ok_or_else(lost)?;
        let Bson::Array(array) = element else {
            return Err(Error::bad_value(format!(
                "Cannot apply array updates to non-array element {}",
                element_string(&name, element)
            )));
        };
        let mut matching: Vec<Vec<usize>> = vec![Vec::new(); array.len()];
        for (index, item) in array.iter_mut().enumerate() {
            for (position, (identifier, _)) in node.children.iter().enumerate() {
                let matched = match self.filters.get(identifier) {
                    _ if identifier.is_empty() => true,
                    Some(filter) => matches_element(filter, identifier, item)?,
                    None => false,
                };
                if matched {
                    matching[index].push(position);
                }
            }
        }
        // The children log their own changes when at most one element matches; else the array
        // logs the elements they changed (`UpdateArrayNode::apply`).
        let matched = matching.iter().filter(|children| !children.is_empty()).count();
        let log = if matched > 1 { self.log.take() } else { None };
        let mut changed = false;
        let mut modified: Vec<usize> = Vec::new();
        for (index, children) in matching.into_iter().enumerate() {
            let Some((&first, rest)) = children.split_first() else { continue };
            self.taken.push(index.to_string());
            let mut merged = std::borrow::Cow::Borrowed(&node.children[first].1);
            for &next in rest {
                let mut path = self.taken.clone();
                merged = std::borrow::Cow::Owned(merge(&merged, &node.children[next].1, &mut path)?);
            }
            // A failure fails the whole update, and its log with it.
            let result = self.node(&merged);
            self.taken.pop();
            if result? {
                changed = true;
                modified.push(index);
            }
        }
        if let Some(mut log) = log {
            match modified.as_slice() {
                [] => {}
                [index] => {
                    let mut path = self.taken.clone();
                    path.push(index.to_string());
                    log.updated(&self.parts(&path), self.logged_value(&path));
                }
                _ => log.updated(&self.parts(&self.taken), self.logged_value(&self.taken)),
            }
            self.log = Some(log);
        }
        Ok(changed)
    }

    /// `ModifierNode::apply`.
    fn leaf(&mut self, modifier: &Modifier) -> Result<bool> {
        if modifier.insert_only() && !self.insert {
            return Ok(false);
        }
        match modifier {
            Modifier::Placeholder => Ok(false),
            Modifier::Rename { from, to } => self.rename(from, to),
            _ if !self.to_create.is_empty() => self.create(modifier, None),
            _ => self.change(modifier, None),
        }
    }

    /// `applyToExistingElement`.
    fn change(&mut self, modifier: &Modifier, moved: Option<Bson>) -> Result<bool> {
        let path = self.taken.join(".");
        let name = element_name(self.root, &self.taken, &self.padded);
        let mut how = Modified::Value;
        if let Some(value) = moved {
            // `$rename` sets the destination even to an identical value.
            *resolve_mut(self.root, &self.taken).ok_or_else(lost)? = value;
            self.mutated = true;
        } else if matches!(modifier, Modifier::Unset) {
            if self.log.is_some() {
                // `$unset` of an array element sets it to null; of a field, removes it.
                let parts = self.parts(&self.taken);
                remove(self.root, &self.taken)?;
                if let Some(log) = self.log.as_mut() {
                    if parts.last().is_some_and(|(_, index)| *index) {
                        log.updated(&parts, bson::RawBson::Null);
                    } else {
                        log.deleted(&parts);
                    }
                }
            } else {
                remove(self.root, &self.taken)?;
            }
            self.mutated = true;
            how = Modified::Nothing;
        } else {
            let element = resolve_mut(self.root, &self.taken).ok_or_else(lost)?;
            // `$push` with `$sort` reports a change even when the array stays empty: the server
            // writes nothing then, unless it inserted elements (that `$slice` took off again).
            let was_empty = matches!(element, Bson::Array(array) if array.is_empty()) && !modifier.inserts();
            let target = Target { path: &path, name: &name };
            match modifier.update_existing(element, &target, &mut self.env) {
                Ok(Modified::Nothing) => return Ok(false),
                Ok(modified) => how = modified,
                Err(fault) => return Err(fault.resolve(self.root)),
            }
            let still_empty = matches!(element, Bson::Array(array) if array.is_empty());
            self.mutated |= !(was_empty && still_empty);
        }
        if self.taken.first().is_some_and(|first| first == "_id") {
            return Err(Error::server(
                codes::IMMUTABLE_FIELD,
                format!("Performing an update on the path '{path}' would modify the immutable field '_id'"),
            ));
        }
        if self.validate && modifier.validates() {
            self.validate_at(&self.taken.clone())?;
        }
        if self.log.is_some() {
            self.log_change(how);
        }
        Ok(true)
    }

    /// Logs the change of the element at the path taken (`ModifierNode::logUpdate`, and
    /// `PushNode`'s and `AddToSetNode`'s for appended elements).
    fn log_change(&mut self, how: Modified) {
        let parts = self.parts(&self.taken);
        let entries: Vec<(Vec<Part>, bson::RawBson, Option<usize>)> = match how {
            Modified::Nothing => Vec::new(),
            Modified::Value => vec![(parts, self.logged_value(&self.taken), None)],
            Modified::Appended(count) => {
                let length = match resolve(self.root, &self.taken) {
                    Some(Bson::Array(array)) => array.len(),
                    _ => 0,
                };
                (length.saturating_sub(count)..length)
                    .map(|index| {
                        let mut path = self.taken.clone();
                        path.push(index.to_string());
                        let mut element = parts.clone();
                        element.push((index.to_string(), true));
                        let first_new = element.len() - 1;
                        (element, self.logged_value(&path), Some(first_new))
                    })
                    .collect()
            }
        };
        if let Some(log) = self.log.as_mut() {
            for (path, value, first_new) in entries {
                match first_new {
                    Some(first_new) => log.created(&path, first_new, value),
                    None => log.updated(&path, value),
                }
            }
        }
    }

    /// `applyToNonexistentElement`.
    fn create(&mut self, modifier: &Modifier, moved: Option<Bson>) -> Result<bool> {
        if !modifier.allows_creation() {
            if !modifier.allows_non_viable_path() {
                self.check_viability()?;
            }
            return Ok(false);
        }
        let builds_array = moved.is_none() && modifier.builds_array();
        let value = match moved {
            Some(value) => value,
            None => modifier.new_value(&mut self.env),
        };
        let name = element_name(self.root, &self.taken, &self.padded);
        let element = resolve_mut(self.root, &self.taken).ok_or_else(lost)?;
        let in_array = matches!(element, Bson::Array(_));
        let logged = self.log.is_some().then(|| bson::RawBson::try_from(value.clone()).unwrap_or(bson::RawBson::Null));
        let padding = create_path_at(element, &name, &self.to_create, value)?;
        record_padding(self.root, &self.taken, padding, &mut self.padded);
        self.mutated = true;
        if let Some(value) = logged {
            // The new parts are field names, but the first of them in an array, which is an index.
            let mut parts = self.parts(&self.taken);
            let first_new = parts.len();
            for (position, part) in self.to_create.iter().enumerate() {
                parts.push((part.clone(), position == 0 && in_array));
            }
            if let Some(log) = self.log.as_mut() {
                log.created(&parts, first_new, value);
            }
        }
        if self.taken.is_empty() && self.to_create.len() == 1 && self.to_create[0] == "_id" {
            self.id_built = builds_array;
        }
        if self.validate {
            let mut first = self.taken.clone();
            first.push(self.to_create[0].clone());
            self.validate_at(&first)?;
        }
        if self.taken.first().is_some_and(|first| first == "_id") {
            let element = resolve(self.root, &self.taken).ok_or_else(lost)?;
            return Err(Error::server(
                codes::IMMUTABLE_FIELD,
                format!(
                    "Updating the path '{}' to {} would modify the immutable field '_id'",
                    self.taken.join("."),
                    element_string(&name, element)
                ),
            ));
        }
        Ok(true)
    }

    /// `UpdateLeafNode::checkViability`: `$pull` and `$pop` of a missing field are no-ops only
    /// where the field could exist.
    fn check_viability(&self) -> Result<()> {
        let element = resolve(self.root, &self.taken).ok_or_else(lost)?;
        let first = &self.to_create[0];
        let viable = match element {
            Bson::Document(_) => true,
            Bson::Array(_) => parse_index(first).is_some(),
            _ => false,
        };
        if viable {
            return Ok(());
        }
        Err(Error::server(
            codes::PATH_NOT_VIABLE,
            format!(
                "Cannot use the part ({first}) of ({}.{}) to traverse the element ({{{}}})",
                self.taken.join("."),
                self.to_create.join("."),
                element_string(&element_name(self.root, &self.taken, &self.padded), element)
            ),
        ))
    }

    /// `ModifierNode::validateUpdate`: the changed or created element, at its depth.
    fn validate_at(&self, path: &[String]) -> Result<()> {
        let Some((last, parents)) = path.split_last() else { return Ok(()) };
        let parent = resolve(self.root, parents).ok_or_else(lost)?;
        let element = child(parent, last).ok_or_else(lost)?;
        let name = element_name(self.root, path, &self.padded);
        storage::scan(
            &Name::root(&name),
            element,
            Place {
                parent: match parent {
                    Bson::Document(document) => Some(document),
                    _ => None,
                },
                level: path.len() as u32,
                check_dollar: true,
                in_id: false,
            },
        )
    }

    /// `RenameNode::apply`, at the destination.
    fn rename(&mut self, from: &[String], to: &str) -> Result<bool> {
        let from_path = from.join(".");
        if !find_source(self.root, from, &from_path, &self.padded)? {
            return Ok(false);
        }
        let id = || match &*self.root {
            Bson::Document(document) => document.get("_id").map(|id| element_string("_id", id)),
            _ => None,
        };
        for end in (1..from.len()).rev() {
            if let Some(Bson::Array(_)) = resolve(self.root, &from[..end]) {
                return Err(Error::bad_value(format!(
                    "The source field cannot be an array element, '{from_path}' in doc with {} has an array field called \
                     '{}'",
                    id().as_deref().unwrap_or("no id"),
                    element_name(self.root, &from[..end], &self.padded)
                )));
            }
        }
        let above = if self.to_create.is_empty() { self.taken.len().saturating_sub(1) } else { self.taken.len() };
        for end in (1..=above).rev() {
            if let Some(Bson::Array(_)) = resolve(self.root, &self.taken[..end]) {
                return Err(Error::bad_value(format!(
                    "The destination field cannot be an array element, '{to}' in doc with {} has an array field called \
                     '{}'",
                    id().as_deref().unwrap_or("no id"),
                    element_name(self.root, &self.taken[..end], &self.padded)
                )));
            }
        }
        let value = resolve(self.root, from).ok_or_else(lost)?.clone();
        let set = Modifier::Set(Bson::Null);
        if self.to_create.is_empty() {
            self.change(&set, Some(value))?;
        } else {
            self.create(&set, Some(value))?;
        }
        remove(self.root, from)?;
        if let Some(log) = self.log.as_mut() {
            let parts: Vec<Part> = from.iter().map(|part| (part.clone(), false)).collect();
            log.deleted(&parts);
        }
        if from.first().is_some_and(|first| first == "_id") {
            return Err(Error::server(
                codes::IMMUTABLE_FIELD,
                format!("Performing an update on the path '{from_path}' would modify the immutable field '_id'"),
            ));
        }
        Ok(true)
    }
}

/// Whether an array element matches an array filter: the element is read as the value of the
/// filter's identifier.
fn matches_element(filter: &Filter, identifier: &str, item: &mut Bson) -> Result<bool> {
    let mut wrapper = Document::new();
    wrapper.insert(identifier, std::mem::take(item));
    let matched = filter.matches(&wrapper);
    *item = wrapper.remove(identifier).unwrap_or(Bson::Null);
    matched
}

/// `UpdateNode::createUpdateNodeByMerging`: the children of `$[]` and of array filters that
/// match the same element apply together, unless they touch the same path.
fn merge(left: &Node, right: &Node, path: &mut Vec<String>) -> Result<Node> {
    match (left, right) {
        (Node::Internal(left), Node::Internal(right)) if left.array == right.array => {
            let mut merged = Internal::new(left.array);
            let names: BTreeSet<&String> = left.children.iter().chain(&right.children).map(|(name, _)| name).collect();
            for name in names {
                let node = match (left.get(name), right.get(name)) {
                    (Some(a), Some(b)) => {
                        path.push(if left.array { format!("$[{name}]") } else { name.clone() });
                        let node = merge(a, b, path);
                        path.pop();
                        node?
                    }
                    (Some(node), None) | (None, Some(node)) => node.clone(),
                    (None, None) => continue,
                };
                merged.insert(name.clone(), node);
            }
            Ok(Node::Internal(merged))
        }
        _ => Err(Error::server(
            codes::CONFLICTING_UPDATE_OPERATORS,
            format!("Update created a conflict at '{}'", path.join(".")),
        )),
    }
}

/// `pathsupport::createPathAt`: creates `parts` under `element`, padding arrays with nulls.
/// Returns the indexes of the elements it padded an array with.
fn create_path_at(element: &mut Bson, name: &str, parts: &[String], value: Bson) -> Result<std::ops::Range<usize>> {
    let nested = |rest: &[String], value: Bson| {
        rest.iter().rev().fold(value, |value, part| {
            let mut document = Document::new();
            document.insert(part.clone(), value);
            Bson::Document(document)
        })
    };
    if let Bson::Document(document) = element {
        document.insert(parts[0].clone(), nested(&parts[1..], value));
        return Ok(0..0);
    }
    let index = match element {
        Bson::Array(_) => parse_index(&parts[0]),
        _ => None,
    };
    let Some(index) = index else {
        return Err(Error::server(
            codes::PATH_NOT_VIABLE,
            format!("Cannot create field '{}' in element {{{}}}", parts[0], element_string(name, element)),
        ));
    };
    let Bson::Array(array) = element else { return Err(lost()) };
    let length = array.len();
    if index > length {
        if index - length > MAX_PADDING {
            return Err(Error::server(
                CANNOT_BACKFILL_ARRAY,
                format!("can't backfill more than {MAX_PADDING} elements"),
            ));
        }
        array.resize(index, Bson::Null);
    }
    array.push(nested(&parts[1..], value));
    Ok(length..index.max(length))
}

/// `pathsupport::setElementAtPath`: sets a value at a path, creating what is missing (the
/// equalities an upsert copies from its filter). They start from an empty document, so they
/// create documents and never pad an array.
pub(crate) fn set_element_at_path(root: &mut Bson, parts: &[String], value: Bson) -> Result<()> {
    let padded = &Padded::new();
    let dotted = parts.join(".");
    let mut depth = 0;
    let mut current: &Bson = root;
    for (index, part) in parts.iter().enumerate() {
        let next = match current {
            Bson::Document(document) => document.get(part),
            Bson::Array(array) => match parse_index(part) {
                Some(position) => array.get(position),
                None => return Err(not_viable(root, parts, index, &dotted, current, padded)),
            },
            _ => return Err(not_viable(root, parts, index, &dotted, current, padded)),
        };
        let Some(next) = next else { break };
        current = next;
        depth = index + 1;
    }
    if depth == parts.len() {
        *resolve_mut(root, parts).ok_or_else(lost)? = value;
        return Ok(());
    }
    let name = element_name(root, &parts[..depth], padded);
    let element = resolve_mut(root, &parts[..depth]).ok_or_else(lost)?;
    create_path_at(element, &name, &parts[depth..], value).map(drop)
}

/// Removes a field, or sets an array element to null (`$unset`).
fn remove(root: &mut Bson, path: &[String]) -> Result<()> {
    let Some((last, parents)) = path.split_last() else { return Ok(()) };
    match resolve_mut(root, parents).ok_or_else(lost)? {
        Bson::Document(document) => {
            document.remove(last);
        }
        Bson::Array(array) => {
            if let Some(item) = parse_index(last).and_then(|index| array.get_mut(index)) {
                *item = Bson::Null;
            }
        }
        _ => {}
    }
    Ok(())
}

/// `pathsupport::findLongestPrefix` for the source of `$rename`: whether the whole path exists;
/// a path through a value that cannot hold fields is an error.
fn find_source(root: &Bson, parts: &[String], path: &str, padded: &Padded) -> Result<bool> {
    let mut current = root;
    for (index, part) in parts.iter().enumerate() {
        let next = match current {
            Bson::Document(document) => document.get(part),
            Bson::Array(array) => match parse_index(part) {
                Some(position) => array.get(position),
                None => return Err(not_viable(root, parts, index, path, current, padded)),
            },
            _ => return Err(not_viable(root, parts, index, path, current, padded)),
        };
        match next {
            Some(value) => current = value,
            None => return Ok(false),
        }
    }
    Ok(true)
}

fn not_viable(root: &Bson, parts: &[String], index: usize, path: &str, element: &Bson, padded: &Padded) -> Error {
    Error::server(
        codes::PATH_NOT_VIABLE,
        format!(
            "cannot use the part ({} of {path}) to traverse the element ({{{}}})",
            parts[index - 1],
            element_string(&element_name(root, &parts[..index], padded), element)
        ),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numeric_field_names_order_by_value() {
        let mut names = vec!["b", "10", "9", "a", "09", "", "1a", "100"];
        names.sort_by(|a, b| field_order(a, b));
        assert_eq!(names, vec!["", "09", "9", "10", "1a", "100", "a", "b"]);
    }

    #[test]
    fn padding_records_one_range_per_array() {
        let mut root = Bson::Document(bson::doc! {"a": []});
        let mut padded = Padded::new();
        let parts = vec!["1500000".to_owned()];
        let element = resolve_mut(&mut root, &["a".to_owned()]).unwrap();
        let range = create_path_at(element, "a", &parts, Bson::Int32(1)).unwrap();
        record_padding(&root, &["a".to_owned()], range, &mut padded);
        assert_eq!(padded.len(), 1);
        assert_eq!(padded[&vec!["a".to_owned()]], BTreeMap::from([(0, 1_500_000)]));
        let name = |index: &str| element_name(&root, &["a".to_owned(), index.to_owned()], &padded);
        assert_eq!(name("0"), "");
        assert_eq!(name("01"), "");
        assert_eq!(name("1499999"), "");
        assert_eq!(name("1500000"), "1500000");
    }

    #[test]
    fn array_indexes_are_digits() {
        assert_eq!(parse_index("01"), Some(1));
        assert_eq!(parse_index("+1"), None);
        assert_eq!(parse_index(""), None);
        assert_eq!(parse_index("4294967296"), None);
    }
}
