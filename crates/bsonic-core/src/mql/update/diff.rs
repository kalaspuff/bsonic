//! What an update changed, as MongoDB's oplog records it (`$v: 2` delta entries), and what
//! change streams make of that record (an event's `updateDescription`).
//!
//! An update of operators logs each change its operators make ([`UpdateLog`], the server's
//! `V2LogBuilder`): a field updated, created or deleted, at the path the update took, which
//! [`super::tree::Apply`] reports as it applies. A pipeline-style update compares the document
//! before and after ([`compute_oplog_diff`], `doc_diff::computeOplogDiff`), and is recorded as a
//! replacement when the delta would not be smaller than the new document. Both serialize to the
//! delta's document (`{d: {...}, u: {...}, i: {...}, s<field>: {...}}`, arrays as `{a: true, l:
//! <size>, u<index>: ..., s<index>: ...}`), from which [`describe`] builds an `updateDescription`
//! as `change_stream_document_diff_parser` does: updated and inserted fields, removed fields,
//! truncated arrays and, for streams that show expanded events, the disambiguated paths.

use std::collections::{BTreeMap, BTreeSet};

use bson::raw::CStr;
use bson::{RawArrayBuf, RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr};

/// One part of the path an update took: a field name, or the index of an array element.
pub(crate) type Part = (String, bool);

/// A node of a delta (`diff_tree::Node`).
#[derive(Clone, Debug)]
enum Node {
    /// A field (or element) set to a value.
    Update(RawBson),
    /// A field created with a value.
    Insert(RawBson),
    /// A field removed.
    Delete,
    /// Changes inside a document (`DocumentSubDiffNode`).
    Document(DocumentNode),
    /// A document created by the update, field by field (`DocumentInsertionNode`).
    Inserted(InsertedNode),
    /// Changes inside an array (`ArrayNode`).
    Array(ArrayNode),
}

/// The changes inside a document, in the order they were added, by kind.
#[derive(Clone, Debug, Default)]
struct DocumentNode {
    deletes: Vec<String>,
    updates: Vec<(String, RawBson)>,
    /// [`Node::Insert`]s and [`Node::Inserted`]s.
    inserts: Vec<(String, Node)>,
    /// [`Node::Document`]s and [`Node::Array`]s.
    subs: Vec<(String, Node)>,
}

impl DocumentNode {
    /// Adds a child; the child when it is an internal node, which may take children.
    fn add(&mut self, name: &str, node: Node) -> Option<&mut Node> {
        let list = match node {
            Node::Update(value) => {
                self.updates.push((name.to_owned(), value));
                return None;
            }
            Node::Delete => {
                self.deletes.push(name.to_owned());
                return None;
            }
            Node::Insert(_) | Node::Inserted(_) => &mut self.inserts,
            Node::Document(_) | Node::Array(_) => &mut self.subs,
        };
        list.push((name.to_owned(), node));
        list.last_mut().map(|(_, node)| node)
    }

    fn child(&mut self, name: &str) -> Option<&mut Node> {
        self.subs
            .iter_mut()
            .chain(self.inserts.iter_mut())
            .find(|(child, node)| {
                child == name && matches!(node, Node::Document(_) | Node::Array(_) | Node::Inserted(_))
            })
            .map(|(_, node)| node)
    }
}

/// A document created by the update, field by field.
#[derive(Clone, Debug, Default)]
struct InsertedNode {
    /// [`Node::Insert`]s and [`Node::Inserted`]s.
    inserts: Vec<(String, Node)>,
}

/// The changes inside an array: elements by index (in the order of their indexes), and its new
/// length when it was truncated.
#[derive(Clone, Debug, Default)]
struct ArrayNode {
    children: BTreeMap<usize, Node>,
    resize: Option<usize>,
}

/// Adds `node` as the child `name` of the internal node `parent`.
fn add_child<'a>(parent: &'a mut Node, name: &str, node: Node) -> Option<&'a mut Node> {
    match parent {
        Node::Document(document) => document.add(name, node),
        Node::Inserted(inserted) => {
            inserted.inserts.push((name.to_owned(), node));
            inserted.inserts.last_mut().map(|(_, node)| node)
        }
        Node::Array(array) => {
            let index = name.parse::<usize>().ok()?;
            array.children.insert(index, node);
            array.children.get_mut(&index)
        }
        _ => None,
    }
}

/// The internal child `name` of `parent`, if it has one.
fn child_mut<'a>(parent: &'a mut Node, name: &str) -> Option<&'a mut Node> {
    match parent {
        Node::Document(document) => document.child(name),
        Node::Inserted(inserted) => inserted
            .inserts
            .iter_mut()
            .find(|(child, node)| child == name && matches!(node, Node::Inserted(_)))
            .map(|(_, node)| node),
        Node::Array(array) => {
            let index = name.parse::<usize>().ok()?;
            array
                .children
                .get_mut(&index)
                .filter(|node| matches!(node, Node::Document(_) | Node::Array(_) | Node::Inserted(_)))
        }
        _ => None,
    }
}

/// The changes an update of operators makes, as its operators log them (`V2LogBuilder`).
#[derive(Clone, Debug)]
pub struct UpdateLog {
    root: Node,
}

impl Default for UpdateLog {
    fn default() -> Self {
        UpdateLog { root: Node::Document(DocumentNode::default()) }
    }
}

impl UpdateLog {
    /// A field (or array element) at `path` was set to `value` (`logUpdatedField`).
    pub(crate) fn updated(&mut self, path: &[Part], value: RawBson) {
        self.add(path, Node::Update(value), None);
    }

    /// The field at `path` was created with `value`, the parts of `path` from `first_new` on
    /// being new (`logCreatedField`).
    pub(crate) fn created(&mut self, path: &[Part], first_new: usize, value: RawBson) {
        self.add(path, Node::Insert(value), Some(first_new));
    }

    /// The field at `path` was removed (`logDeletedField`).
    pub(crate) fn deleted(&mut self, path: &[Part]) {
        self.add(path, Node::Delete, None);
    }

    /// `V2LogBuilder::addNodeAtPath`.
    fn add(&mut self, path: &[Part], node: Node, first_new: Option<usize>) {
        if path.is_empty() {
            return;
        }
        let mut current = &mut self.root;
        for index in 0..path.len() {
            let name = path[index].0.as_str();
            if index == path.len() - 1 {
                add_child(current, name, node);
                return;
            }
            let exists = child_mut(current, name).is_some();
            if !exists {
                let new_path = first_new.is_some_and(|first| index >= first);
                let internal = if path[index + 1].1 {
                    Node::Array(ArrayNode::default())
                } else if new_path {
                    Node::Inserted(InsertedNode::default())
                } else {
                    Node::Document(DocumentNode::default())
                };
                if add_child(current, name, internal).is_none() {
                    return;
                }
            }
            match child_mut(current, name) {
                Some(child) => current = child,
                None => return,
            }
        }
    }

    /// Whether nothing was logged.
    pub fn is_empty(&self) -> bool {
        match &self.root {
            Node::Document(document) => {
                document.deletes.is_empty()
                    && document.updates.is_empty()
                    && document.inserts.is_empty()
                    && document.subs.is_empty()
            }
            _ => true,
        }
    }

    /// The delta's document (the `diff` of a `$v: 2` oplog entry).
    pub fn diff(&self) -> RawDocumentBuf {
        serialize(&self.root)
    }
}

fn key(name: &str) -> &CStr {
    // Field names come from BSON documents and update paths, which hold no null byte.
    <&CStr>::try_from(name).unwrap_or(cstr!(""))
}

/// The document of a delta node (`DocumentSubDiffFrame`, `ArrayFrame`).
fn serialize(node: &Node) -> RawDocumentBuf {
    let mut out = RawDocumentBuf::new();
    match node {
        Node::Document(document) => {
            if !document.deletes.is_empty() {
                let mut deletes = RawDocumentBuf::new();
                for name in &document.deletes {
                    deletes.append(key(name), false);
                }
                out.append(cstr!("d"), deletes);
            }
            if !document.updates.is_empty() {
                let mut updates = RawDocumentBuf::new();
                for (name, value) in &document.updates {
                    updates.append(key(name), value.clone());
                }
                out.append(cstr!("u"), updates);
            }
            if !document.inserts.is_empty() {
                out.append(cstr!("i"), inserted(&document.inserts));
            }
            for (name, sub) in &document.subs {
                out.append(key(&format!("s{name}")), serialize(sub));
            }
        }
        Node::Array(array) => {
            out.append(cstr!("a"), true);
            if let Some(size) = array.resize {
                out.append(cstr!("l"), i32::try_from(size).unwrap_or(i32::MAX));
            }
            for (index, child) in &array.children {
                match child {
                    Node::Update(value) | Node::Insert(value) => {
                        out.append(key(&format!("u{index}")), value.clone());
                    }
                    Node::Inserted(node) => out.append(key(&format!("u{index}")), inserted(&node.inserts)),
                    Node::Document(_) | Node::Array(_) => out.append(key(&format!("s{index}")), serialize(child)),
                    Node::Delete => {}
                }
            }
        }
        _ => {}
    }
    out
}

/// The document of created fields: values, and documents created field by field.
fn inserted(inserts: &[(String, Node)]) -> RawDocumentBuf {
    let mut out = RawDocumentBuf::new();
    for (name, node) in inserts {
        match node {
            Node::Insert(value) | Node::Update(value) => out.append(key(name), value.clone()),
            Node::Inserted(inner) => out.append(key(name), inserted(&inner.inserts)),
            _ => {}
        }
    }
    out
}

/// The size of a BSON value, without its type and name (`BSONElement::valuesize`).
fn value_size(value: RawBsonRef<'_>) -> usize {
    match value {
        RawBsonRef::Double(_) | RawBsonRef::DateTime(_) | RawBsonRef::Timestamp(_) | RawBsonRef::Int64(_) => 8,
        RawBsonRef::String(text) | RawBsonRef::Symbol(text) | RawBsonRef::JavaScriptCode(text) => 4 + text.len() + 1,
        RawBsonRef::Document(document) => document.as_bytes().len(),
        RawBsonRef::Array(array) => array.as_bytes().len(),
        RawBsonRef::Binary(binary) => 4 + 1 + binary.bytes.len(),
        RawBsonRef::Undefined | RawBsonRef::Null | RawBsonRef::MinKey | RawBsonRef::MaxKey => 0,
        RawBsonRef::ObjectId(_) => 12,
        RawBsonRef::Boolean(_) => 1,
        RawBsonRef::RegularExpression(regex) => regex.pattern.as_str().len() + 1 + regex.options.as_str().len() + 1,
        RawBsonRef::JavaScriptCodeWithScope(code) => 4 + 4 + code.code.len() + 1 + code.scope.as_bytes().len(),
        RawBsonRef::Int32(_) => 4,
        RawBsonRef::Decimal128(_) => 16,
        RawBsonRef::DbPointer(_) => {
            // Its namespace is not reachable here; DBPointers are deprecated and never compared
            // by size in practice. Count it as an ObjectId with an empty namespace.
            4 + 1 + 12
        }
    }
}

/// Whether two values have the same type and bytes (`BSONElement::binaryEqualValues`).
fn same_bytes(a: RawBsonRef<'_>, b: RawBsonRef<'_>) -> bool {
    match (a, b) {
        (RawBsonRef::Double(a), RawBsonRef::Double(b)) => a.to_bits() == b.to_bits(),
        (RawBsonRef::Document(a), RawBsonRef::Document(b)) => a.as_bytes() == b.as_bytes(),
        (RawBsonRef::Array(a), RawBsonRef::Array(b)) => a.as_bytes() == b.as_bytes(),
        (RawBsonRef::Decimal128(a), RawBsonRef::Decimal128(b)) => a.bytes() == b.bytes(),
        (RawBsonRef::JavaScriptCodeWithScope(a), RawBsonRef::JavaScriptCodeWithScope(b)) => {
            a.code == b.code && a.scope.as_bytes() == b.scope.as_bytes()
        }
        (a, b) => a.element_type() == b.element_type() && a == b,
    }
}

/// The size of a delta as MongoDB counts it while it builds one (`ApproxBSONSizeTracker`).
struct Sized<T> {
    node: T,
    size: usize,
}

impl Sized<DocumentNode> {
    /// An empty delta of a document, with `padding` bytes counted (`DocumentSubDiffNode`).
    fn document(padding: usize) -> Self {
        Sized { node: DocumentNode::default(), size: padding + 5 }
    }

    /// `DocumentSubDiffNode::addChild` with `ApproxBSONSizeTracker::addEntry`.
    fn add(&mut self, name: &str, node: Node, node_size: usize) {
        self.size += name.len() + 2 + node_size;
        let first = match &node {
            Node::Document(_) | Node::Array(_) => {
                self.size += 1;
                false
            }
            Node::Insert(_) | Node::Inserted(_) => self.node.inserts.is_empty(),
            Node::Delete => self.node.deletes.is_empty(),
            Node::Update(_) => self.node.updates.is_empty(),
        };
        if first {
            self.size += 8;
        }
        self.node.add(name, node);
    }
}

impl Sized<ArrayNode> {
    fn array() -> Self {
        Sized { node: ArrayNode::default(), size: 9 }
    }

    /// `ArrayNode::addChild`.
    fn add(&mut self, index: usize, node: Node, node_size: usize) {
        self.size += 1 + index.to_string().len() + 2 + node_size;
        self.node.children.insert(index, node);
    }

    fn resize(&mut self, size: usize) {
        self.node.resize = Some(size);
        self.size += 1 + 4 + 2;
    }
}

/// The bytes of a delta oplog entry's other fields (`$v: 2` and the `diff` field's name), which a
/// pipeline-style update's delta counts (`update_oplog_entry::kSizeOfDeltaOplogEntryMetadata`).
pub const DELTA_METADATA: usize = 15;

/// The delta of a pipeline-style update from `pre` to `post`, or `None` when it would not be
/// smaller than `post`: the update is then recorded as a replacement (`computeOplogDiff`, whose
/// `padding` counts the oplog entry's other fields while the delta is built).
pub fn compute_oplog_diff(pre: &RawDocument, post: &RawDocument, padding: usize) -> Option<RawDocumentBuf> {
    let node = document_diff(pre, post, padding)?;
    let diff = serialize(&Node::Document(node.node));
    (diff.as_bytes().len() < post.as_bytes().len()).then_some(diff)
}

/// `computeDocDiff`.
fn document_diff(pre: &RawDocument, post: &RawDocument, padding: usize) -> Option<Sized<DocumentNode>> {
    let mut diff = Sized::document(padding);
    let post_size = post.as_bytes().len();
    let mut pre_items = pre.iter().filter_map(Result::ok).peekable();
    let mut post_items = post.iter().filter_map(Result::ok).peekable();
    let mut deletes: BTreeSet<String> = BTreeSet::new();
    while let (Some((pre_name, pre_value)), Some((post_name, post_value))) = (pre_items.peek(), post_items.peek()) {
        if post_size < diff.size {
            return None;
        }
        let (pre_name, pre_value, post_name, post_value) = (*pre_name, *pre_value, *post_name, *post_value);
        if pre_name.as_str() == post_name.as_str() {
            if !same_bytes(pre_value, post_value) {
                sub_diff(pre_name.as_str(), pre_value, post_value, |name, node, size| diff.add(name, node, size));
            }
            pre_items.next();
            post_items.next();
        } else {
            deletes.insert(pre_name.as_str().to_owned());
            pre_items.next();
        }
    }
    for (name, _) in pre_items {
        diff.add(name.as_str(), Node::Delete, 1);
    }
    for (name, value) in post_items {
        diff.add(name.as_str(), Node::Insert(RawBson::from(value)), value_size(value));
        deletes.remove(name.as_str());
    }
    for name in deletes {
        diff.add(&name, Node::Delete, 1);
    }
    (post_size > diff.size).then_some(diff)
}

/// `computeArrayDiff`.
fn array_diff(pre: &bson::RawArray, post: &bson::RawArray) -> Option<Sized<ArrayNode>> {
    let mut diff = Sized::array();
    let post_size = post.as_bytes().len();
    let mut pre_items = pre.into_iter().filter_map(Result::ok);
    let mut post_items = post.into_iter().filter_map(Result::ok).peekable();
    let mut index = 0;
    let mut pre_left = false;
    loop {
        let Some(&post_value) = post_items.peek() else {
            pre_left = pre_items.next().is_some();
            break;
        };
        let Some(pre_value) = pre_items.next() else { break };
        if post_size < diff.size {
            return None;
        }
        post_items.next();
        if !same_bytes(pre_value, post_value) {
            let name = index.to_string();
            sub_diff(&name, pre_value, post_value, |_, node, size| diff.add(index, node, size));
        }
        index += 1;
    }
    for value in post_items {
        diff.add(index, Node::Update(RawBson::from(value)), value_size(value));
        index += 1;
    }
    if pre_left {
        diff.resize(index);
    }
    (post_size > diff.size).then_some(diff)
}

/// `calculateSubDiffHelper` for two different values at the same place: the delta of two
/// documents or two arrays when it is smaller than the new value, else the new value.
fn sub_diff(name: &str, pre: RawBsonRef<'_>, post: RawBsonRef<'_>, mut add: impl FnMut(&str, Node, usize)) {
    match (pre, post) {
        (RawBsonRef::Document(pre), RawBsonRef::Document(post)) => match document_diff(pre, post, 0) {
            Some(sub) => add(name, Node::Document(sub.node), sub.size),
            None => add(name, Node::Update(RawBson::from(RawBsonRef::Document(post))), post.as_bytes().len()),
        },
        (RawBsonRef::Array(pre), RawBsonRef::Array(post)) => match array_diff(pre, post) {
            Some(sub) => add(name, Node::Array(sub.node), sub.size),
            None => add(name, Node::Update(RawBson::from(RawBsonRef::Array(post))), post.as_bytes().len()),
        },
        (_, post) => add(name, Node::Update(RawBson::from(post)), value_size(post)),
    }
}

/// A change stream's description of an update from its delta (`parseDiff`):
/// `{updatedFields, removedFields, truncatedArrays}`, and `disambiguatedPaths` when the stream
/// shows expanded events.
pub fn describe(diff: &RawDocument, expanded: bool) -> RawDocumentBuf {
    let mut builder = Description::default();
    builder.document(diff);
    let mut out = RawDocumentBuf::new();
    out.append(cstr!("updatedFields"), builder.updated);
    out.append(cstr!("removedFields"), builder.removed);
    out.append(cstr!("truncatedArrays"), builder.truncated);
    if expanded {
        out.append(cstr!("disambiguatedPaths"), builder.disambiguated);
    }
    out
}

/// `DeltaUpdateDescriptionBuilder`: the path walked so far, whether it is ambiguous, and what
/// was found.
#[derive(Default)]
struct Description {
    /// The parts of the path, each an array index or a field name, and whether the path is
    /// ambiguous up to it.
    path: Vec<(String, bool, bool)>,
    updated: RawDocumentBuf,
    removed: RawArrayBuf,
    truncated: RawArrayBuf,
    disambiguated: RawDocumentBuf,
}

impl Description {
    fn push(&mut self, name: &str, index: bool) {
        let ambiguous = match self.path.last() {
            Some((_, _, true)) => true,
            _ if index => false,
            _ => {
                let numeric = !self.path.is_empty()
                    && !name.is_empty()
                    && !(name.len() > 1 && name.starts_with('0'))
                    && name.bytes().all(|byte| byte.is_ascii_digit());
                numeric || name.contains('.')
            }
        };
        self.path.push((name.to_owned(), index, ambiguous));
    }

    fn pop(&mut self) {
        self.path.pop();
    }

    fn dotted(&self) -> String {
        let parts: Vec<&str> = self.path.iter().map(|(name, _, _)| name.as_str()).collect();
        parts.join(".")
    }

    fn note_ambiguity(&mut self) {
        if !self.path.last().is_some_and(|(_, _, ambiguous)| *ambiguous) {
            return;
        }
        let mut parts = RawArrayBuf::new();
        for (name, index, _) in &self.path {
            if *index {
                parts.push(name.parse::<i32>().unwrap_or(0));
            } else {
                parts.push(name.as_str());
            }
        }
        let dotted = self.dotted();
        self.disambiguated.append(key(&dotted), parts);
    }

    fn update(&mut self, name: &str, index: bool, value: RawBsonRef<'_>) {
        self.push(name, index);
        let dotted = self.dotted();
        self.updated.append(key(&dotted), RawBson::from(value));
        self.note_ambiguity();
        self.pop();
    }

    fn remove(&mut self, name: &str) {
        self.push(name, false);
        self.removed.push(self.dotted().as_str());
        self.note_ambiguity();
        self.pop();
    }

    /// A document's delta (`DocumentDiffReader`): updates, inserts, then deletes, then the deltas
    /// inside its fields.
    fn document(&mut self, diff: &RawDocument) {
        let section = |name: &str| diff.get_document(name).ok();
        for name in ["u", "i", "b"] {
            if let Some(entries) = section(name) {
                for (field, value) in entries.iter().filter_map(Result::ok) {
                    self.update(field.as_str(), false, value);
                }
            }
        }
        if let Some(entries) = section("d") {
            for (field, _) in entries.iter().filter_map(Result::ok) {
                self.remove(field.as_str());
            }
        }
        for (name, value) in diff.iter().filter_map(Result::ok) {
            let Some(field) = name.as_str().strip_prefix('s') else { continue };
            let RawBsonRef::Document(sub) = value else { continue };
            self.push(field, false);
            self.sub(sub);
            self.pop();
        }
    }

    /// A delta inside a field: of an array, or of a document.
    fn sub(&mut self, diff: &RawDocument) {
        if diff.get_bool("a").unwrap_or(false) {
            self.array(diff);
        } else {
            self.document(diff);
        }
    }

    /// An array's delta (`ArrayDiffReader`): its new length, then its elements by index.
    fn array(&mut self, diff: &RawDocument) {
        if let Ok(size) = diff.get_i32("l") {
            let mut entry = RawDocumentBuf::new();
            entry.append(cstr!("field"), self.dotted());
            entry.append(cstr!("newSize"), size);
            self.truncated.push(entry);
            self.note_ambiguity();
        }
        for (name, value) in diff.iter().filter_map(Result::ok) {
            let name = name.as_str();
            if name == "a" || name == "l" {
                continue;
            }
            let (kind, index) = name.split_at(1);
            match (kind, value) {
                ("u", value) => self.update(index, true, value),
                ("s", RawBsonRef::Document(sub)) => {
                    self.push(index, true);
                    self.sub(sub);
                    self.pop();
                }
                _ => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use bson::{doc, rawdoc};

    use super::*;

    fn raw(document: bson::Document) -> RawDocumentBuf {
        RawDocumentBuf::try_from(&document).unwrap()
    }

    fn described(diff: &RawDocumentBuf, expanded: bool) -> bson::Document {
        bson::Document::try_from(describe(diff, expanded).as_ref()).unwrap()
    }

    fn path(parts: &[(&str, bool)]) -> Vec<Part> {
        parts.iter().map(|(name, index)| ((*name).to_owned(), *index)).collect()
    }

    #[test]
    fn a_pipeline_update_of_a_small_document_is_a_replacement() {
        // {_id: 1, a: 1} -> {_id: 1, a: 2}: the delta and the entry's other fields outweigh it.
        let pre = raw(doc! {"_id": 1, "a": 1});
        let post = raw(doc! {"_id": 1, "a": 2});
        assert_eq!(compute_oplog_diff(&pre, &post, 15), None);
        let long = "x".repeat(200);
        let pre =
            raw(doc! {"_id": 2, "a": 1, "long": &long, "o": {"p": 1, "q": 2}, "arr": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]});
        let post = raw(doc! {"_id": 2, "a": 2, "long": &long, "o": {"p": 1, "q": 3}, "arr": [0, 1, 2, 3, 4]});
        let diff = compute_oplog_diff(&pre, &post, 15).unwrap();
        // The document `o` is smaller than its delta: it is set whole.
        assert_eq!(
            bson::Document::try_from(diff.as_ref()).unwrap(),
            doc! {"u": {"a": 2, "o": {"p": 1, "q": 3}}, "sarr": {"a": true, "l": 5}}
        );
        assert_eq!(
            described(&diff, false),
            doc! {
                "updatedFields": {"a": 2, "o": {"p": 1, "q": 3}},
                "removedFields": [],
                "truncatedArrays": [{"field": "arr", "newSize": 5}],
            }
        );
    }

    #[test]
    fn moved_fields_are_deleted_and_inserted() {
        let long = "x".repeat(100);
        let pre = raw(doc! {"_id": 1, "a": 1, "b": 2, "c": &long});
        let post = raw(doc! {"_id": 1, "b": 2, "c": &long, "a": 1, "d": 4});
        let diff = compute_oplog_diff(&pre, &post, 15).unwrap();
        assert_eq!(bson::Document::try_from(diff.as_ref()).unwrap(), doc! {"i": {"a": 1, "d": 4}});
        let pre = raw(doc! {"_id": 1, "z": 1, "y": 2, "c": &long});
        let post = raw(doc! {"_id": 1, "c": &long});
        let diff = compute_oplog_diff(&pre, &post, 15).unwrap();
        // Deletes found before the end come sorted.
        assert_eq!(bson::Document::try_from(diff.as_ref()).unwrap(), doc! {"d": {"y": false, "z": false}});
    }

    #[test]
    fn the_log_of_operators_nests_created_paths_and_array_elements() {
        let mut log = UpdateLog::default();
        log.updated(&path(&[("b", false), ("x", false)]), RawBson::Int32(2));
        log.created(&path(&[("n", false), ("m", false), ("o", false)]), 0, RawBson::Int32(1));
        log.created(&path(&[("arr", false), ("3", true)]), 1, RawBson::Int32(4));
        log.updated(&path(&[("z", false)]), RawBson::Int32(1));
        log.deleted(&path(&[("objs", false), ("1", true), ("k", false)]));
        let diff = log.diff();
        assert_eq!(
            bson::Document::try_from(diff.as_ref()).unwrap(),
            doc! {
                "u": {"z": 1},
                "i": {"n": {"m": {"o": 1}}},
                "sb": {"u": {"x": 2}},
                "sarr": {"a": true, "u3": 4},
                "sobjs": {"a": true, "s1": {"d": {"k": false}}},
            }
        );
        assert_eq!(
            described(&diff, true),
            doc! {
                "updatedFields": {"z": 1, "n": {"m": {"o": 1}}, "b.x": 2, "arr.3": 4},
                "removedFields": ["objs.1.k"],
                "truncatedArrays": [],
                "disambiguatedPaths": {},
            }
        );
    }

    #[test]
    fn numeric_and_dotted_field_names_are_disambiguated() {
        let diff =
            rawdoc! {"u": {"1": 3}, "sb": {"u": {"1": "x"}}, "sarr": {"a": true, "u0": 5, "s1": {"u": {"a.b": 1}}}};
        assert_eq!(
            described(&diff, true),
            doc! {
                "updatedFields": {"1": 3, "b.1": "x", "arr.0": 5, "arr.1.a.b": 1},
                "removedFields": [],
                "truncatedArrays": [],
                "disambiguatedPaths": {"b.1": ["b", "1"], "arr.1.a.b": ["arr", 1, "a.b"]},
            }
        );
    }
}
