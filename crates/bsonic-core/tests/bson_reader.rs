//! Property tests of the binding's BSON walker (`crates/bsonic-py/src/reader.rs`) on malformed input.
//!
//! The model decoder reads every document a server, another writer or a cache hands over with
//! `reader.rs`, which walks a document's elements in place, checking each length against the
//! buffer. The binding crate cannot run Rust tests without linking libpython, and `reader.rs` is
//! plain Rust that uses `std` alone, so it is compiled here as it is. The properties:
//!
//! * On any bytes (arbitrary, and valid documents with bits flipped, bytes replaced, inserted and
//!   removed, lengths set to the edges of 32 bits, type tags swapped), walking a document and every
//!   document inside it ends with elements or an error: never a panic, never a value outside its
//!   document.
//! * Where the `bson` crate reads a document and every value in it, the walker reads the same
//!   elements: the same types, keys and value lengths, in the same order.

#![allow(missing_docs)]

#[path = "../../bsonic-py/src/reader.rs"]
#[allow(dead_code)]
mod reader;

use bsonic_core::bson::{self, Bson, Document, RawDocument, spec::ElementType};
use proptest::prelude::*;

/// What the walker reads of a document: each element's type, key and value length, and those of
/// the documents inside it.
#[derive(Debug, PartialEq)]
enum Walked {
    Element { tag: u8, key: Vec<u8>, length: usize, inner: Vec<Walked> },
}

/// Walks `doc` and every document and array in it, checking that each value lies inside it.
fn walk(doc: &[u8], depth: usize) -> Result<Vec<Walked>, reader::Invalid> {
    reader::check_document(doc)?;
    let mut elements = reader::Elements::new(doc);
    let mut walked = Vec::new();
    while let Some(element) = elements.next()? {
        let start = element.value.as_ptr() as usize - doc.as_ptr() as usize;
        assert!(start + element.value.len() < doc.len(), "a value outside its document");
        let inner = match element.tag {
            reader::DOCUMENT | reader::ARRAY if depth < 200 => walk(element.value, depth + 1)?,
            reader::BINARY => {
                reader::binary_value(element.value)?;
                Vec::new()
            }
            reader::STRING | reader::SYMBOL | reader::JAVASCRIPT => {
                let text = reader::string_value(element.value);
                assert_eq!(text.len() + 5, element.value.len());
                Vec::new()
            }
            reader::INT32 => {
                reader::i32_le(element.value);
                Vec::new()
            }
            reader::INT64 | reader::DATETIME | reader::TIMESTAMP => {
                reader::i64_le(element.value);
                Vec::new()
            }
            reader::DOUBLE => {
                reader::f64_le(element.value);
                Vec::new()
            }
            _ => Vec::new(),
        };
        walked.push(Walked::Element {
            tag: element.tag,
            key: element.key.to_vec(),
            length: element.value.len(),
            inner,
        });
    }
    Ok(walked)
}

/// What the `bson` crate reads of a document, as [`walk`] does; `None` where it refuses any of it.
fn walk_bson(doc: &RawDocument) -> Option<Vec<Walked>> {
    let mut walked = Vec::new();
    for element in doc.iter_elements() {
        let element = element.ok()?;
        let value = element.value().ok()?;
        let inner = match value {
            bson::RawBsonRef::Document(inner) => walk_bson(inner)?,
            bson::RawBsonRef::Array(inner) => walk_bson(RawDocument::from_bytes(inner.as_bytes()).ok()?)?,
            bson::RawBsonRef::Binary(binary) if binary.subtype == bson::spec::BinarySubtype::BinaryOld => {
                return None; // the walker checks the inner length of old binary data; the crate may not
            }
            _ => Vec::new(),
        };
        let tag = element.element_type() as u8;
        walked.push(Walked::Element {
            tag,
            key: element.key().as_str().as_bytes().to_vec(),
            length: element.size(),
            inner,
        });
    }
    Some(walked)
}

fn scalar() -> impl Strategy<Value = Bson> {
    prop_oneof![
        any::<f64>().prop_map(Bson::Double),
        ".{0,12}".prop_map(Bson::String),
        any::<bool>().prop_map(Bson::Boolean),
        Just(Bson::Null),
        any::<i32>().prop_map(Bson::Int32),
        any::<i64>().prop_map(Bson::Int64),
        any::<[u8; 12]>().prop_map(|bytes| Bson::ObjectId(bson::oid::ObjectId::from_bytes(bytes))),
        any::<i64>().prop_map(|millis| Bson::DateTime(bson::DateTime::from_millis(millis))),
        (prop::collection::vec(any::<u8>(), 0..12), prop::sample::select(vec![0u8, 1, 3, 4, 5, 6, 7, 8, 0x80]))
            .prop_map(|(bytes, subtype)| Bson::Binary(bson::Binary { subtype: subtype.into(), bytes })),
        (any::<u32>(), any::<u32>()).prop_map(|(time, increment)| Bson::Timestamp(bson::Timestamp { time, increment })),
        any::<[u8; 16]>().prop_map(|bytes| Bson::Decimal128(bson::Decimal128::from_bytes(bytes))),
        Just(Bson::MinKey),
        Just(Bson::MaxKey),
        Just(Bson::Undefined),
        "[a-z]{0,4}".prop_map(Bson::JavaScriptCode),
        ("[a-z]{0,4}", "[imsx]{0,3}").prop_map(|(pattern, options)| Bson::RegularExpression(bson::Regex {
            pattern: pattern.try_into().expect("a pattern without NUL"),
            options: options.try_into().expect("options without NUL"),
        })),
    ]
}

fn value() -> impl Strategy<Value = Bson> {
    scalar().prop_recursive(4, 48, 6, |inner| {
        prop_oneof![
            prop::collection::vec(inner.clone(), 0..6).prop_map(Bson::Array),
            prop::collection::vec(("[a-z_$.]{0,6}", inner), 0..6).prop_map(|pairs| {
                let mut document = Document::new();
                for (key, value) in pairs {
                    document.insert(key, value);
                }
                Bson::Document(document)
            }),
        ]
    })
}

/// The bytes of valid documents.
fn document() -> impl Strategy<Value = Vec<u8>> {
    prop::collection::vec(("[a-z_]{1,6}", value()), 0..6).prop_map(|pairs| {
        let mut document = Document::new();
        for (key, value) in pairs {
            document.insert(key, value);
        }
        document.to_vec().expect("keys without NUL")
    })
}

#[derive(Clone, Debug)]
enum Mutation {
    Flip(usize, u8),
    Byte(usize, u8),
    Length(usize, i32),
    Tag(usize, u8),
    Truncate(usize),
    Insert(usize, Vec<u8>),
    Delete(usize, usize),
}

fn mutation() -> impl Strategy<Value = Mutation> {
    let lengths = prop::sample::select(vec![0, 1, 4, 5, -1, -5, i32::MAX, i32::MIN, 1 << 24, 255, 256]);
    let tags = prop::sample::select((0x00..=0x14).chain([0x7F, 0xFF, 0x80, 0xEE]).collect::<Vec<u8>>());
    prop_oneof![
        (any::<usize>(), 0u8..8).prop_map(|(at, bit)| Mutation::Flip(at, bit)),
        (any::<usize>(), any::<u8>()).prop_map(|(at, byte)| Mutation::Byte(at, byte)),
        (any::<usize>(), lengths).prop_map(|(at, length)| Mutation::Length(at, length)),
        (any::<usize>(), tags).prop_map(|(at, tag)| Mutation::Tag(at, tag)),
        any::<usize>().prop_map(Mutation::Truncate),
        (any::<usize>(), prop::collection::vec(any::<u8>(), 1..8)).prop_map(|(at, bytes)| Mutation::Insert(at, bytes)),
        (any::<usize>(), 1usize..8).prop_map(|(at, count)| Mutation::Delete(at, count)),
    ]
}

fn mutate(mut data: Vec<u8>, mutations: &[Mutation], fix_length: bool) -> Vec<u8> {
    for mutation in mutations {
        if data.is_empty() {
            break;
        }
        let place = |at: usize| at % data.len();
        match mutation {
            Mutation::Flip(at, bit) => {
                let at = place(*at);
                data[at] ^= 1 << bit;
            }
            Mutation::Byte(at, byte) => {
                let at = place(*at);
                data[at] = *byte;
            }
            Mutation::Length(at, length) => {
                let at = place(*at);
                for (offset, byte) in length.to_le_bytes().into_iter().enumerate() {
                    if let Some(slot) = data.get_mut(at + offset) {
                        *slot = byte;
                    }
                }
            }
            Mutation::Tag(at, tag) => {
                let at = place(*at);
                data[at] = *tag;
            }
            Mutation::Truncate(at) => {
                let at = place(*at);
                data.truncate(at);
            }
            Mutation::Insert(at, bytes) => {
                let at = place(*at);
                data.splice(at..at, bytes.iter().copied());
            }
            Mutation::Delete(at, count) => {
                let at = place(*at);
                let end = (at + count).min(data.len());
                data.drain(at..end);
            }
        }
    }
    if fix_length && data.len() >= 4 {
        let length = (data.len() as i32).to_le_bytes();
        data[..4].copy_from_slice(&length); // a length that matches: the walk goes deeper
    }
    data
}

fn cases() -> u32 {
    std::env::var("BSONIC_PROPTEST_CASES").ok().and_then(|cases| cases.parse().ok()).unwrap_or(2_000)
}

proptest! {
    #![proptest_config(ProptestConfig { cases: cases(), failure_persistence: None, ..ProptestConfig::default() })]

    #[test]
    fn arbitrary_bytes_walk_or_are_refused(data in prop::collection::vec(any::<u8>(), 0..96)) {
        let _ = walk(&data, 0);
    }

    #[test]
    fn mutated_documents_walk_or_are_refused(
        data in document(),
        mutations in prop::collection::vec(mutation(), 1..5),
        fix_length in any::<bool>(),
    ) {
        let data = mutate(data, &mutations, fix_length);
        let walked = walk(&data, 0);
        // What the bson crate reads in full, the walker reads the same.
        if let Some(expected) = RawDocument::from_bytes(&data).ok().and_then(walk_bson) {
            prop_assert_eq!(walked.ok(), Some(expected));
        }
    }

    #[test]
    fn the_depth_of_any_bytes_is_read_or_refused(
        data in document(),
        mutations in prop::collection::vec(mutation(), 1..5),
        fix_length in any::<bool>(),
    ) {
        let data = mutate(data, &mutations, fix_length);
        if reader::check_document(&data).is_ok() {
            let _ = reader::depth(&data, 200);
        }
    }

    #[test]
    fn valid_documents_walk_as_the_bson_crate_reads_them(data in document()) {
        let document = RawDocument::from_bytes(&data).expect("a valid document");
        let expected = walk_bson(document).expect("the bson crate reads what it wrote");
        let walked = walk(&data, 0).expect("a valid document walks");
        prop_assert_eq!(walked, expected);
        prop_assert!(reader::find(&data, b"\0").expect("a valid document").is_none());
    }
}

#[test]
fn element_types_agree_with_the_bson_crate() {
    for (tag, kind) in [
        (reader::DOUBLE, ElementType::Double),
        (reader::STRING, ElementType::String),
        (reader::DOCUMENT, ElementType::EmbeddedDocument),
        (reader::ARRAY, ElementType::Array),
        (reader::BINARY, ElementType::Binary),
        (reader::UNDEFINED, ElementType::Undefined),
        (reader::OBJECT_ID, ElementType::ObjectId),
        (reader::BOOLEAN, ElementType::Boolean),
        (reader::DATETIME, ElementType::DateTime),
        (reader::NULL, ElementType::Null),
        (reader::REGEX, ElementType::RegularExpression),
        (reader::DB_POINTER, ElementType::DbPointer),
        (reader::JAVASCRIPT, ElementType::JavaScriptCode),
        (reader::SYMBOL, ElementType::Symbol),
        (reader::CODE_WITH_SCOPE, ElementType::JavaScriptCodeWithScope),
        (reader::INT32, ElementType::Int32),
        (reader::TIMESTAMP, ElementType::Timestamp),
        (reader::INT64, ElementType::Int64),
        (reader::DECIMAL128, ElementType::Decimal128),
        (reader::MIN_KEY, ElementType::MinKey),
        (reader::MAX_KEY, ElementType::MaxKey),
    ] {
        assert_eq!(tag, kind as u8);
    }
}

/// `{"a": {"a": ... {"z": 1}}}` (or arrays, `kind` `0x04`) with `levels` levels below the root,
/// built without recursion.
fn nested(levels: usize, kind: u8) -> Vec<u8> {
    let mut bytes = Vec::new();
    let mut starts = Vec::with_capacity(levels + 1);
    for level in 0..levels {
        starts.push(bytes.len());
        bytes.extend_from_slice(&[0, 0, 0, 0, if level == 0 { 0x03 } else { kind }]);
        bytes.extend_from_slice(if level > 0 && kind == 0x04 { b"0\0" } else { b"a\0" });
    }
    starts.push(bytes.len());
    bytes.extend_from_slice(&[0, 0, 0, 0, 0x10, b'z', 0, 1, 0, 0, 0]);
    for start in starts.into_iter().rev() {
        bytes.push(0);
        let length = u32::try_from(bytes.len() - start).expect("under 4 GiB").to_le_bytes();
        bytes[start..start + 4].copy_from_slice(&length);
    }
    bytes
}

#[test]
fn depth_counts_the_levels_below_the_root_without_recursion() {
    for kind in [0x03, 0x04] {
        for levels in [0, 1, 2, 199, 200] {
            let data = nested(levels, kind);
            assert!(RawDocument::from_bytes(&data).is_ok());
            assert_eq!(reader::depth(&data, 200).expect("a valid document"), levels);
            assert!(data.len() >= reader::least_bytes(levels));
        }
        // Past the limit, reading stops: a document far deeper than any stack could recurse.
        assert_eq!(reader::depth(&nested(201, kind), 200).expect("a valid document"), 201);
        assert_eq!(reader::depth(&nested(1_000_000, kind), 200).expect("a valid document"), 201);
    }
    let scoped = bson::rawdoc! {
        "f": bson::RawJavaScriptCodeWithScope { code: "x".into(), scope: bson::rawdoc! {"s": {"t": 1}} },
    };
    // The code with scope is a level, and its scope one more, as the server counts them.
    assert_eq!(reader::depth(scoped.as_bytes(), 200).expect("a valid document"), 3);
    let mut chained = bson::rawdoc! {"z": 1};
    for _ in 0..100 {
        chained = bson::rawdoc! {"f": bson::RawJavaScriptCodeWithScope { code: "x".into(), scope: chained }};
    }
    assert_eq!(reader::depth(chained.as_bytes(), 200).expect("a valid document"), 200);
    let chained = bson::rawdoc! {"f": bson::RawJavaScriptCodeWithScope { code: "x".into(), scope: chained }};
    assert_eq!(reader::depth(chained.as_bytes(), 200).expect("a valid document"), 201);
    let engine = bsonic_core::mql::depth::check(chained.as_ref().into(), "");
    assert!(engine.is_err(), "the engine's walk counts the same levels");
    let mut broken = nested(3, 0x03);
    let inner = broken.len() - 20;
    broken[inner] = 0x7E; // an unknown type deep inside
    assert!(reader::depth(&broken, 200).is_err());
}
