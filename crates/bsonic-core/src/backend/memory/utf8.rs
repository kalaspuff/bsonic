//! Strings and field names that are not valid UTF-8, which the in-memory MongoDB refuses.
//!
//! A server takes them as they are: it stores their bytes, reads such a string as a string and
//! compares it byte by byte. The engine reads documents as UTF-8 text, so it would read such an
//! element as missing: a count, a `$type` or an `$objectToArray` would answer what a server does
//! not. Rather than guess, every document a command brings (what it writes, its filter, its
//! update, its pipeline) is checked before the command runs, and one that holds such a string or
//! field name refuses the command as unsupported.

use bson::{RawBsonRef, RawDocument, RawDocumentBuf};

use crate::backend::{
    AggregateRequest, DeleteRequest, DistinctRequest, FindAndModifyRequest, FindRequest, Hint, IndexSpec, Modification,
    QueryOptions, ReplaceRequest, StartPoint, Update, UpdateRequest, WatchRequest, Write, WriteModel,
};
use crate::error::{Error, Result};

/// Refuses `request` (see the [module](self)) when a document it brings holds a string or a field
/// name that is not valid UTF-8 (at any depth, in arrays, code with scope, regular expressions,
/// symbols and DB pointers alike), naming the first one.
pub(super) fn check(request: &(impl Brought + ?Sized)) -> Result<()> {
    let mut documents = Vec::new();
    request.brought(&mut documents);
    let mut ends = Vec::new();
    documents.into_iter().try_for_each(|document| check_one(document, &mut ends))
}

/// What brings documents to a command: they are added to `documents`.
pub(super) trait Brought {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>);
}

impl Brought for RawDocumentBuf {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(self);
    }
}

impl<T: Brought> Brought for Option<T> {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        if let Some(inner) = self {
            inner.brought(documents);
        }
    }
}

impl<T: Brought> Brought for [T] {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        for inner in self {
            inner.brought(documents);
        }
    }
}

impl<T: Brought> Brought for Vec<T> {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        self.as_slice().brought(documents);
    }
}

impl Brought for QueryOptions {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        self.collation.brought(documents);
        if let Some(Hint::Keys(keys)) = &self.hint {
            documents.push(keys);
        }
    }
}

impl Brought for Update {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        match self {
            Update::Document(document) => documents.push(document),
            Update::Pipeline(stages) => stages.brought(documents),
        }
    }
}

impl Brought for FindRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        self.projection.brought(documents);
        self.sort.brought(documents);
        self.options.brought(documents);
    }
}

impl Brought for UpdateRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        self.update.brought(documents);
        self.array_filters.brought(documents);
        self.options.brought(documents);
    }
}

impl Brought for ReplaceRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        documents.push(&self.replacement);
        self.options.brought(documents);
    }
}

impl Brought for DeleteRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        self.options.brought(documents);
    }
}

impl Brought for FindAndModifyRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        match &self.modification {
            Modification::Update { update, array_filters } => {
                update.brought(documents);
                array_filters.brought(documents);
            }
            Modification::Replace(replacement) => documents.push(replacement),
            Modification::Delete => {}
        }
        self.sort.brought(documents);
        self.projection.brought(documents);
        self.options.brought(documents);
    }
}

impl Brought for DistinctRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.filter);
        self.options.brought(documents);
    }
}

impl Brought for AggregateRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        self.pipeline.brought(documents);
        self.let_vars.brought(documents);
        self.options.brought(documents);
    }
}

impl Brought for WatchRequest {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        self.pipeline.brought(documents);
        self.collation.brought(documents);
        match &self.start {
            Some(StartPoint::ResumeAfter(token) | StartPoint::StartAfter(token)) => documents.push(token),
            Some(StartPoint::OperationTime(_)) | None => {}
        }
    }
}

impl Brought for IndexSpec {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        documents.push(&self.keys);
        self.partial_filter.brought(documents);
        self.collation.brought(documents);
        self.weights.brought(documents);
    }
}

impl Brought for Write {
    fn brought<'a>(&'a self, documents: &mut Vec<&'a RawDocument>) {
        match &self.model {
            WriteModel::Insert(document) => documents.push(document),
            WriteModel::Update(request) => request.brought(documents),
            WriteModel::Replace(request) => request.brought(documents),
            WriteModel::Delete(request) => request.brought(documents),
        }
    }
}

/// Checks one document (see [`check`]), iteratively: a document may nest as deep as its bytes
/// allow.
fn check_one(document: &RawDocument, ends: &mut Vec<usize>) -> Result<()> {
    // Most documents are valid: a walk of their bytes says so without decoding them. Only a
    // document it doubts is walked again, element by element, for the place to name.
    if valid(document.as_bytes(), ends) == Some(true) {
        return Ok(());
    }
    // The documents still to walk, with the path to them.
    let mut pending: Vec<(&RawDocument, String)> = vec![(document, String::new())];
    while let Some((document, path)) = pending.pop() {
        for element in document.iter_elements() {
            // An element whose name or regular expression is not valid UTF-8 (or a document
            // that is malformed) ends the iteration with an error.
            let element = element.map_err(|_| refused("a field name or regular expression", &path))?;
            let at = if path.is_empty() {
                element.key().as_str().to_owned()
            } else {
                format!("{path}.{}", element.key().as_str())
            };
            match element.value() {
                Ok(RawBsonRef::Document(inner)) => pending.push((inner, at)),
                // An array's bytes are those of a document whose names are its indexes.
                Ok(RawBsonRef::Array(inner)) => match RawDocument::from_bytes(inner.as_bytes()) {
                    Ok(inner) => pending.push((inner, at)),
                    Err(_) => return Err(refused("a field name or regular expression", &at)),
                },
                Ok(RawBsonRef::JavaScriptCodeWithScope(code)) => pending.push((code.scope, at)),
                Ok(_) => {}
                Err(_) => return Err(refused("a string", &at)),
            }
        }
    }
    Ok(())
}

/// Whether every name and string of the BSON document `bytes` is valid UTF-8, read from its bytes
/// without decoding them (a loop over a stack of the ends of the documents it is in, rather than
/// recursion). `None` when the bytes are not a well-formed document, which the caller leaves to
/// a walk that decodes them. `ends` is room for the walk to use (it starts by emptying it), so that
/// a command's documents share one allocation.
fn valid(bytes: &[u8], ends: &mut Vec<usize>) -> Option<bool> {
    fn text(bytes: &[u8]) -> bool {
        bytes.is_ascii() || std::str::from_utf8(bytes).is_ok()
    }
    fn length(bytes: &[u8], at: usize) -> Option<usize> {
        let length = i32::from_le_bytes(bytes.get(at..at + 4)?.try_into().ok()?);
        usize::try_from(length).ok()
    }
    /// The end of the C string that starts at `at` (its 0), when its bytes are valid UTF-8.
    fn cstring(bytes: &[u8], at: usize) -> Option<Result<usize, ()>> {
        // One pass for its end and whether it is ASCII, as names nearly always are.
        let mut ascii = true;
        let mut end = at;
        loop {
            match *bytes.get(end)? {
                0 => break,
                byte => ascii &= byte < 0x80,
            }
            end += 1;
        }
        Some(if ascii || std::str::from_utf8(&bytes[at..end]).is_ok() { Ok(end) } else { Err(()) })
    }
    /// The end of the string (its length, its bytes and a 0) that starts at `at`, when its bytes
    /// are valid UTF-8.
    fn string(bytes: &[u8], at: usize) -> Option<Result<usize, ()>> {
        let size = length(bytes, at)?;
        let end = (at + 4).checked_add(size)?.checked_sub(1)?;
        if end < at + 4 || *bytes.get(end)? != 0 {
            return None;
        }
        Some(if text(&bytes[at + 4..end]) { Ok(end + 1) } else { Err(()) })
    }
    if length(bytes, 0)? != bytes.len() || bytes.last() != Some(&0) {
        return None;
    }
    // The position of each enclosing document's final 0, innermost last.
    ends.clear();
    ends.push(bytes.len() - 1);
    let mut at = 4;
    while let Some(&end) = ends.last() {
        if at == end {
            ends.pop();
            at += 1;
            continue;
        }
        if at > end {
            return None;
        }
        let kind = bytes[at];
        let Ok(name_end) = cstring(bytes, at + 1)? else { return Some(false) };
        at = name_end + 1;
        at = match kind {
            0x01 | 0x09 | 0x11 | 0x12 => at + 8,
            0x10 => at + 4,
            0x07 => at + 12,
            0x13 => at + 16,
            0x08 => at + 1,
            0x06 | 0x0a | 0x7f | 0xff => at,
            0x02 | 0x0d | 0x0e => match string(bytes, at)? {
                Ok(next) => next,
                Err(()) => return Some(false),
            },
            0x0c => match string(bytes, at)? {
                Ok(next) => next + 12,
                Err(()) => return Some(false),
            },
            0x05 => at.checked_add(length(bytes, at)?)? + 5,
            0x0b => {
                let Ok(pattern) = cstring(bytes, at)? else { return Some(false) };
                let Ok(options) = cstring(bytes, pattern + 1)? else { return Some(false) };
                options + 1
            }
            0x03 | 0x04 => {
                let size = length(bytes, at)?;
                let inner_end = at.checked_add(size)?.checked_sub(1)?;
                if size < 5 || inner_end >= end || bytes[inner_end] != 0 {
                    return None;
                }
                ends.push(inner_end);
                at + 4
            }
            0x0f => {
                let next = at.checked_add(length(bytes, at)?)?;
                let Ok(scope) = string(bytes, at + 4)? else { return Some(false) };
                let size = length(bytes, scope)?;
                if scope.checked_add(size)? != next || next > end || bytes[next - 1] != 0 {
                    return None;
                }
                // The scope is a document that ends where the code with scope does.
                ends.push(next - 1);
                at = scope + 4;
                continue;
            }
            _ => return None,
        };
        if at > end {
            return None;
        }
    }
    (at == bytes.len()).then_some(true)
}

fn refused(what: &str, path: &str) -> Error {
    let place = if path.is_empty() { "at the top level".to_owned() } else { format!("in `{path}`") };
    Error::unsupported(format!(
        "{what} that is not valid UTF-8 ({place}) is not supported by the in-memory MongoDB: a server stores \
         its bytes as they are and compares them byte by byte, where the in-memory MongoDB reads strings and \
         field names as UTF-8; use valid UTF-8, or a server, for such documents"
    ))
}

#[cfg(test)]
mod tests {
    use bson::{RawDocumentBuf, rawdoc};

    use super::*;
    use crate::error::ErrorKind;

    /// A document of one element of `kind` named `name` whose bytes are `body`.
    fn element(kind: u8, name: &[u8], body: &[u8]) -> RawDocumentBuf {
        let mut bytes = Vec::new();
        bytes.push(kind);
        bytes.extend_from_slice(name);
        bytes.push(0);
        bytes.extend_from_slice(body);
        bytes.push(0);
        let mut document = ((bytes.len() + 4) as i32).to_le_bytes().to_vec();
        document.extend_from_slice(&bytes);
        RawDocumentBuf::from_bytes(document).expect("a document")
    }

    fn string(bytes: &[u8]) -> Vec<u8> {
        let mut body = ((bytes.len() + 1) as i32).to_le_bytes().to_vec();
        body.extend_from_slice(bytes);
        body.push(0);
        body
    }

    fn message(document: &RawDocument) -> String {
        let error = check(&document.to_owned()).expect_err("refused");
        assert_eq!(error.kind, ErrorKind::Unsupported);
        error.message.clone()
    }

    #[test]
    fn documents_of_valid_utf8_are_taken_whatever_their_other_bytes() {
        let valid = rawdoc! { "_id": 1, "s": "ÿþ é 日本", "n": { "d": 1.5e300, "a": [ "x", -1i64 ] }, "b": bson::Binary { subtype: bson::spec::BinarySubtype::Generic, bytes: vec![0xff, 0xfe] } };
        assert!(std::str::from_utf8(valid.as_bytes()).is_err()); // bytes that are not text
        assert_eq!(super::valid(valid.as_bytes(), &mut Vec::new()), Some(true));
        assert!(check(&valid).is_ok());
        assert!(check(&rawdoc! { "a": "b" }).is_ok());
        let every_kind = RawDocumentBuf::try_from(&bson::doc! {
            "code": bson::Bson::JavaScriptCodeWithScope(bson::JavaScriptCodeWithScope {
                code: "f()".to_owned(),
                scope: bson::doc! { "v": "日本", "a": [1, "x"] },
            }),
            "js": bson::Bson::JavaScriptCode("g()".to_owned()),
            "re": bson::Regex { pattern: "^ÿ".to_owned().try_into().expect("a pattern"), options: "i".to_owned().try_into().expect("options") },
            "sym": bson::Bson::Symbol("s".to_owned()),
            "min": bson::Bson::MinKey, "max": bson::Bson::MaxKey, "null": bson::Bson::Null,
            "undefined": bson::Bson::Undefined, "ts": bson::Timestamp { time: 1, increment: 2 },
            "dt": bson::DateTime::from_millis(-1), "dec": bson::Decimal128::from_bytes([0xff; 16]),
            "t": true, "empty": {}, "nothing": [],
        })
        .expect("a document");
        assert_eq!(super::valid(every_kind.as_bytes(), &mut Vec::new()), Some(true));
        assert!(check(&every_kind).is_ok());
        let pointer = element(0x0c, b"p", &[string(b"db.c"), vec![7; 12]].concat());
        assert_eq!(super::valid(pointer.as_bytes(), &mut Vec::new()), Some(true));
        let pointer = element(0x0c, b"p", &[string(b"db.\xff"), vec![7; 12]].concat());
        assert_eq!(super::valid(pointer.as_bytes(), &mut Vec::new()), Some(false));
    }

    #[test]
    fn strings_and_names_that_are_not_valid_utf8_are_refused_where_they_are() {
        let top = element(0x02, b"s", &string(b"\xff\xfe"));
        assert!(message(&top).starts_with("a string that is not valid UTF-8 (in `s`)"), "{}", message(&top));
        let name = element(0x10, b"\xff", &1i32.to_le_bytes());
        assert!(
            message(&name).starts_with("a field name or regular expression that is not valid UTF-8 (at the top level)")
        );
        let embedded = element(0x03, b"e", top.as_bytes());
        assert!(message(&embedded).starts_with("a string that is not valid UTF-8 (in `e.s`)"));
        let in_array = element(0x04, b"a", element(0x02, b"0", &string(b"ok\xc3")).as_bytes());
        assert!(message(&in_array).contains("(in `a.0`)"));
        let named_inside = element(0x03, b"e", name.as_bytes());
        assert!(
            message(&named_inside).starts_with("a field name or regular expression that is not valid UTF-8 (in `e`)")
        );
        let symbol = element(0x0e, b"y", &string(b"\x80"));
        assert!(message(&symbol).contains("(in `y`)"));
        let regex = element(0x0b, b"r", b"\xff\x00i");
        assert!(message(&regex).contains("not valid UTF-8"));
        let scope = element(0x0f, b"c", &{
            let code = string(b"f()");
            let scope = element(0x02, b"v", &string(b"\xe6\x97"));
            let mut body = ((4 + code.len() + scope.as_bytes().len()) as i32).to_le_bytes().to_vec();
            body.extend_from_slice(&code);
            body.extend_from_slice(scope.as_bytes());
            body
        });
        assert!(message(&scope).contains("(in `c.v`)"), "{}", message(&scope));
        // The first document of several that holds one.
        let valid = rawdoc! { "s": "x" };
        assert!(check(&vec![valid, embedded.clone()]).is_err());
    }

    #[test]
    fn a_deep_document_is_walked_without_recursion() {
        let mut document = element(0x02, b"s", &string(b"\xff"));
        for _ in 0..10_000 {
            document = element(0x03, b"a", document.as_bytes());
        }
        assert!(message(&document).contains("not valid UTF-8"));
    }
}
