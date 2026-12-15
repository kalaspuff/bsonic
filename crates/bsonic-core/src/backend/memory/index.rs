//! Indexes of in-memory collections: their specifications as `createIndexes` checks them and
//! `listIndexes` reports them, the keys they hold for a document, and their entries.
//!
//! An index matters for what it refuses (a second document with a key of a unique index, arrays a
//! hashed or compound index cannot hold), for the order of the documents a hint names it for, and
//! for the records a query reads: those whose keys equal the values of an equality or a `$in` on
//! its first field ([`Index::lookup`]), rather than every record of the collection.

use std::collections::{BTreeMap, BTreeSet};

use bson::{Bson, RawBson, RawBsonRef, RawDocument, RawDocumentBuf, cstr, rawdoc};

use super::state::compare_keys;
use crate::backend::IndexSpec;
use crate::error::{Error, Result};
use crate::mql;
use crate::mql::filter::Filter;
use crate::mql::value::Doc;

/// The key of an index entry, ordered as MongoDB compares keys.
#[derive(Clone, Debug)]
pub(super) struct Key(pub Vec<Bson>);

impl PartialEq for Key {
    fn eq(&self, other: &Self) -> bool {
        compare_keys(&self.0, &other.0).is_eq()
    }
}

impl Eq for Key {}

impl PartialOrd for Key {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Key {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        compare_keys(&self.0, &other.0)
    }
}

/// What a text or geospatial index checks of the documents it holds; it keeps no entries, so it
/// finds no records and orders no hint.
#[derive(Debug)]
pub(super) enum Plugin {
    /// A text index: the field of a document (and of the embedded documents on its text fields'
    /// paths) that names its language, and those paths.
    Text { language_override: String, paths: Vec<String> },
    /// A `2dsphere` index: the paths of its geospatial fields.
    Sphere(Vec<String>),
}

/// The languages of text indexes, as MongoDB names them (it takes them in any case).
pub(super) const LANGUAGES: [&str; 31] = [
    "none",
    "danish",
    "da",
    "dutch",
    "nl",
    "english",
    "en",
    "finnish",
    "fi",
    "french",
    "fr",
    "german",
    "de",
    "hungarian",
    "hu",
    "italian",
    "it",
    "norwegian",
    "nb",
    "portuguese",
    "pt",
    "romanian",
    "ro",
    "russian",
    "ru",
    "spanish",
    "es",
    "swedish",
    "sv",
    "turkish",
    "tr",
];

/// Whether MongoDB's text search knows `language` (in any case).
pub(super) fn known_language(language: &str) -> bool {
    LANGUAGES.iter().any(|known| known.eq_ignore_ascii_case(language))
}

/// An index of a collection.
#[derive(Debug)]
pub(super) struct Index {
    /// The name.
    pub name: String,
    /// The key pattern, as given.
    pub keys: RawDocumentBuf,
    /// The paths of the key pattern.
    fields: Vec<String>,
    /// The path of a hashed key.
    hashed: Option<String>,
    /// Whether the index refuses a second document with a key.
    pub unique: bool,
    /// For a sparse index: whether a document has one of the indexed fields.
    sparse: Option<Filter>,
    /// The documents a partial index holds.
    partial: Option<Filter>,
    /// The TTL index's time to live, in seconds.
    pub expire_after: Option<f64>,
    /// A collation other than the simple one, as the driver sent it.
    pub collation: Option<RawDocumentBuf>,
    /// The specification `listIndexes` reports.
    pub spec: RawDocumentBuf,
    /// The specification as the server's catalog keeps it, which the change events of its
    /// creation and its drop carry: `unique` and `hidden` before `key`
    /// (`IndexCatalogImpl::_fixIndexSpec`).
    pub logged: RawDocumentBuf,
    /// What a text or `2dsphere` index checks.
    plugin: Option<Plugin>,
    /// The records whose latest version or pending change has each key.
    entries: BTreeMap<Key, BTreeSet<u64>>,
}

impl Index {
    /// The index of `_id`, which every collection has.
    pub(super) fn id() -> Index {
        Index {
            name: "_id_".to_owned(),
            keys: rawdoc! { "_id": 1 },
            fields: vec!["_id".to_owned()],
            hashed: None,
            unique: true,
            sparse: None,
            partial: None,
            expire_after: None,
            collation: None,
            spec: rawdoc! { "v": 2, "key": { "_id": 1 }, "name": "_id_" },
            logged: rawdoc! { "v": 2, "key": { "_id": 1 }, "name": "_id_" },
            plugin: None,
            entries: BTreeMap::new(),
        }
    }

    /// An index of `spec`, refused as MongoDB refuses it (or, for what the in-memory backend does
    /// not implement, naming it).
    pub(super) fn new(spec: &IndexSpec, options: &mql::Options) -> Result<Index> {
        let name = match &spec.name {
            Some(name) => name.clone(),
            None => default_name(&spec.keys)?,
        };
        let mut fields = Vec::new();
        let mut hashed = None;
        let mut text: Vec<(usize, String)> = Vec::new();
        let mut sphere: Vec<String> = Vec::new();
        for (position, element) in spec.keys.iter().enumerate() {
            let (field, kind) = element.map_err(invalid)?;
            // A wildcard index names its fields by `$**` (`{"$**": 1}`, `{"tags.$**": 1}`), whatever
            // the kind: refused before the kind, which would accept it as an ascending key.
            if field.as_str().contains("$**") {
                return Err(Error::unsupported(
                    "bsonic's in-memory MongoDB does not implement wildcard indexes; run this against a MongoDB server",
                ));
            }
            match kind {
                RawBsonRef::Int32(_) | RawBsonRef::Int64(_) | RawBsonRef::Double(_) | RawBsonRef::Decimal128(_) => {}
                RawBsonRef::String("hashed") => hashed = Some(field.as_str().to_owned()),
                RawBsonRef::String("text") => text.push((position, field.as_str().to_owned())),
                RawBsonRef::String("2dsphere") => sphere.push(field.as_str().to_owned()),
                RawBsonRef::String(kind @ ("2d" | "geoHaystack" | "wildcard")) => {
                    return Err(Error::unsupported(format!(
                        "bsonic's in-memory MongoDB does not implement {kind} indexes; run this against a MongoDB server"
                    )));
                }
                other => {
                    return Err(cannot_create(format!(
                        "Error in specification {{ key: {}, name: \"{name}\" }} :: caused by :: Unknown index plugin \
                         '{}'",
                        display(&spec.keys),
                        match other {
                            RawBsonRef::String(text) => text.to_owned(),
                            _ => format!("{other:?}"),
                        }
                    )));
                }
            }
            fields.push(field.as_str().to_owned());
        }
        let plugins = usize::from(hashed.is_some()) + usize::from(!text.is_empty()) + usize::from(!sphere.is_empty());
        if plugins > 1 {
            return Err(cannot_create(format!(
                "Error in specification {} :: caused by :: Can't use more than one index plugin for a single index.",
                request(spec, &name)
            )));
        }
        let text_options =
            spec.weights.is_some() || spec.default_language.is_some() || spec.language_override.is_some();
        if text.is_empty() && spec.weights.is_some() {
            let shown = request(spec, &name);
            return Err(cannot_create(format!(
                "Error in specification {shown} :: caused by :: Invalid index specification {shown}; the field \
                 'weights' can only be specified with text indexes"
            )));
        }
        let plugin_kind = if !text.is_empty() {
            Some("text")
        } else if !sphere.is_empty() {
            Some("2dsphere")
        } else {
            None
        };
        if let Some(kind) = plugin_kind {
            if spec.unique == Some(true) {
                return Err(super::not_implemented(format!("unique {kind} indexes")));
            }
            if spec.expire_after.is_some() {
                return Err(super::not_implemented(format!("TTL {kind} indexes")));
            }
            if crate::backend::parse_collation(spec.collation.as_ref())?.is_some_and(|found| found.locale != "simple") {
                return Err(super::not_implemented(format!("{kind} indexes with a collation")));
            }
        }
        // A text index: its fields replaced by `_fts` and `_ftsx` in the key pattern, its options listed.
        let mut keys = spec.keys.clone();
        let mut text_listing: Option<RawDocumentBuf> = None;
        let mut plugin = None;
        if !text.is_empty() {
            let refuse = |reason: &str| {
                cannot_create(format!(
                    "Error in specification {} :: caused by :: {reason}",
                    request_with_version(spec, &name)
                ))
            };
            let first = text[0].0;
            if text.iter().enumerate().any(|(offset, (position, _))| *position != first + offset) {
                return Err(refuse("'text' fields in index must all be adjacent"));
            }
            let mut weights: BTreeMap<String, RawBson> =
                text.iter().map(|(_, field)| (field.clone(), RawBson::Int32(1))).collect();
            if let Some(given) = &spec.weights {
                for element in given.iter() {
                    let (field, weight) = element.map_err(invalid)?;
                    let number = match weight {
                        RawBsonRef::Int32(number) => f64::from(number),
                        RawBsonRef::Int64(number) => number as f64,
                        RawBsonRef::Double(number) => number,
                        _ => return Err(refuse("weight for text index needs numeric type")),
                    };
                    if !(number > 0.0 && number < 100_000.0) {
                        return Err(refuse(&format!(
                            "text index weight must be in the exclusive interval (0,100000) but found: {}",
                            mql::display::printf_g(number, 6)
                        )));
                    }
                    if field.as_str().split('.').any(|part| part.starts_with('$')) {
                        return Err(refuse("weight cannot have path component with $ prefix"));
                    }
                    weights.insert(field.as_str().to_owned(), RawBson::from(weight));
                }
            }
            let language = spec.default_language.clone().unwrap_or_else(|| "english".to_owned());
            if !known_language(&language) {
                return Err(refuse("default_language is not valid"));
            }
            let language_override = spec.language_override.clone().unwrap_or_else(|| "language".to_owned());
            if language_override.is_empty() || language_override.contains('.') || language_override.starts_with('$') {
                return Err(refuse("language_override is not valid"));
            }
            let mut normalized = RawDocumentBuf::new();
            for (position, element) in spec.keys.iter().enumerate() {
                let (field, kind) = element.map_err(invalid)?;
                if position == first {
                    normalized.append(cstr!("_fts"), "text");
                    normalized.append(cstr!("_ftsx"), 1);
                } else if !text.iter().any(|(at, _)| *at == position) {
                    normalized.append(field, RawBson::from(kind));
                }
            }
            keys = normalized;
            fields = spec
                .keys
                .iter()
                .enumerate()
                .filter(|(position, _)| !text.iter().any(|(at, _)| at == position))
                .filter_map(|(_, element)| element.ok().map(|(field, _)| field.as_str().to_owned()))
                .collect();
            let mut listing = RawDocumentBuf::new();
            let mut listed_weights = RawDocumentBuf::new();
            for (field, weight) in &weights {
                if let Ok(field) = bson::raw::CString::try_from(field.as_str()) {
                    listed_weights.append(field, weight.clone());
                }
            }
            listing.append(cstr!("weights"), listed_weights);
            listing.append(cstr!("default_language"), language.as_str());
            listing.append(cstr!("language_override"), language_override.as_str());
            listing.append(cstr!("textIndexVersion"), 3);
            text_listing = Some(listing);
            plugin = Some(Plugin::Text { language_override, paths: weights.into_keys().collect() });
        } else if !sphere.is_empty() {
            plugin = Some(Plugin::Sphere(sphere));
        }
        // A collation as the driver sends it (the simple one: none); one that is not simple changes
        // nothing the in-memory backend answers unless the index is unique, or a TTL index with a
        // partial filter (which compare strings by it), and those it refuses.
        let collation = match crate::backend::parse_collation(spec.collation.as_ref())? {
            Some(collation) if collation.locale != "simple" => Some(
                bson::serialize_to_raw_document_buf(&collation)
                    .map_err(|error| Error::invalid_argument(format!("invalid collation: {error}")))?,
            ),
            _ => None,
        };
        let unique = spec.unique == Some(true);
        if collation.is_some() && unique {
            return Err(super::not_implemented("unique indexes with a collation other than the simple one"));
        }
        if collation.is_some() && spec.expire_after.is_some() && spec.partial_filter.is_some() {
            return Err(super::not_implemented(
                "TTL indexes with a partial filter and a collation other than the simple one",
            ));
        }
        if spec.sparse == Some(true) && spec.partial_filter.is_some() {
            return Err(cannot_create(format!(
                "Error in specification {{ key: {}, name: \"{name}\" }} :: caused by :: cannot mix \
                 \"partialFilterExpression\" and \"sparse\" options",
                display(&spec.keys)
            )));
        }
        if spec.expire_after.is_some() && fields.len() > 1 {
            return Err(cannot_create(format!(
                "TTL indexes are single-field indexes, compound indexes do not support TTL. Index spec: {{ key: {}, \
                 name: \"{name}\" }}",
                display(&spec.keys)
            )));
        }
        if unique && hashed.is_some() {
            return Err(Error::server(
                16764,
                Some("Location16764".to_owned()),
                "Index build failed :: caused by :: Currently hashed indexes cannot guarantee uniqueness. Use a \
                 regular index.",
            ));
        }
        let partial = match &spec.partial_filter {
            Some(filter) => Some(Filter::parse_partial(Doc::Raw(filter), options).map_err(|error| {
                super::engine_error(match error {
                    mql::Error::Server { code, message } => mql::Error::Server {
                        code,
                        message: format!("Error in specification {} :: caused by :: {message}", request(spec, &name)),
                    },
                    other => other,
                })
            })?),
            None => None,
        };
        let sparse = if spec.sparse == Some(true) {
            let mut any = bson::Document::new();
            let clauses: Vec<Bson> =
                fields.iter().map(|field| Bson::Document(bson::doc! { field.as_str(): { "$exists": true } })).collect();
            any.insert("$or", clauses);
            Some(Filter::parse(&any, options).map_err(super::engine_error)?)
        } else {
            None
        };
        let expire_after = spec.expire_after.map(|after| after.as_secs_f64());
        let mut listed = rawdoc! { "v": 2, "key": keys.clone(), "name": name.as_str() };
        if let Some(after) = spec.expire_after {
            // MongoDB 8.0 keeps a time to live of 32 bits as one; 7.0 keeps the 64 bits it is
            // given.
            match i32::try_from(after.as_secs()) {
                Ok(seconds) if options.version >= mql::Version::V8_0 => {
                    listed.append(cstr!("expireAfterSeconds"), seconds);
                }
                _ => listed.append(cstr!("expireAfterSeconds"), i64::try_from(after.as_secs()).unwrap_or(i64::MAX)),
            }
        }
        if let Some(sparse) = spec.sparse {
            listed.append(cstr!("sparse"), sparse);
        }
        if unique {
            listed.append(cstr!("unique"), true);
        }
        if let Some(filter) = &spec.partial_filter {
            listed.append(cstr!("partialFilterExpression"), filter.clone());
        }
        if let Some(collation) = &collation {
            listed.append(cstr!("collation"), collation.clone());
        }
        if spec.hidden == Some(true) {
            listed.append(cstr!("hidden"), true);
        }
        match (&text_listing, &plugin) {
            (Some(listing), _) => {
                for (key, value) in listing.iter().flatten() {
                    listed.append(key, RawBson::from(value));
                }
            }
            (None, Some(Plugin::Sphere(_))) => listed.append(cstr!("2dsphereIndexVersion"), 3),
            _ if text_options => {
                // Other indexes keep the text options they are given, which change nothing.
                if let Some(language) = &spec.default_language {
                    listed.append(cstr!("default_language"), language.as_str());
                }
                if let Some(field) = &spec.language_override {
                    listed.append(cstr!("language_override"), field.as_str());
                }
            }
            _ => {}
        }
        Ok(Index {
            name,
            keys,
            fields,
            hashed,
            unique,
            sparse,
            partial,
            expire_after,
            collation,
            logged: catalog_order(&listed),
            spec: listed,
            plugin,
            entries: BTreeMap::new(),
        })
    }

    /// Whether the index may give documents in the order of a sort (`pattern`: paths, and
    /// whether each is ascending), so that a server reading through it sorts nothing: its keys
    /// hold the sort's paths one after the other, all in the sort's directions or all reversed
    /// (keys before them may be bound by equalities of the filter, which the planner may use).
    /// Errs towards yes: a key that is not a direction (hashed, text, a wildcard) may give any
    /// order, and partial, sparse or collated indexes count too.
    pub(super) fn may_give_order(&self, pattern: &[(&str, bool)]) -> bool {
        let keys: Vec<(String, Option<bool>)> = self
            .keys
            .iter()
            .filter_map(Result::ok)
            .map(|(field, value)| {
                let ascending = match value {
                    RawBsonRef::Int32(value) => Some(value >= 0),
                    RawBsonRef::Int64(value) => Some(value >= 0),
                    RawBsonRef::Double(value) => Some(value >= 0.0),
                    _ => None,
                };
                (field.as_str().to_owned(), ascending)
            })
            .collect();
        if pattern.is_empty() || keys.iter().any(|(field, ascending)| ascending.is_none() || field.contains("$**")) {
            return true;
        }
        keys.windows(pattern.len()).any(|window| {
            let same = window.iter().zip(pattern).all(|((field, _), (path, _))| field == path);
            let directions = |reversed: bool| {
                window.iter().zip(pattern).all(|((_, key), (_, ascending))| *key == Some(*ascending != reversed))
            };
            same && (directions(false) || directions(true))
        })
    }

    /// Whether the index is a text or a geospatial one, which keeps no entries.
    pub(super) fn is_plugin(&self) -> bool {
        self.plugin.is_some()
    }

    /// Whether this is a text index, of which a collection has one.
    pub(super) fn is_text(&self) -> bool {
        matches!(self.plugin, Some(Plugin::Text { .. }))
    }

    /// Whether `other` asks for this index: the same specification.
    pub(super) fn same_spec(&self, other: &Index) -> bool {
        self.spec == other.spec
    }

    /// Whether `other` has the key pattern of this index and would hold the same documents in
    /// the same order: MongoDB allows only one of such indexes.
    pub(super) fn same_keys(&self, other: &Index) -> bool {
        self.keys == other.keys
            && self.spec.get("partialFilterExpression").ok().flatten()
                == other.spec.get("partialFilterExpression").ok().flatten()
            && self.unique == other.unique
            && self.collation == other.collation
    }

    /// Whether the index is hidden from the query planner.
    pub(super) fn hidden(&self) -> bool {
        self.spec.get_bool("hidden").unwrap_or(false)
    }

    /// Leaves `2dsphereIndexVersion` out of what the index lists, as MongoDB 7.0 lists the
    /// `2dsphere` index of a time series collection's measurement field.
    pub(super) fn forget_sphere_version(&mut self) {
        self.spec = rebuilt(&self.spec, "2dsphereIndexVersion", None);
        self.logged = rebuilt(&self.logged, "2dsphereIndexVersion", None);
    }

    /// Sets whether the index is hidden.
    pub(super) fn set_hidden(&mut self, hidden: bool) {
        self.spec = rebuilt(&self.spec, "hidden", hidden.then_some(Bson::Boolean(true)));
        self.logged = rebuilt(&self.logged, "hidden", hidden.then_some(Bson::Boolean(true)));
    }

    /// Sets the time to live of a TTL index.
    pub(super) fn set_expire_after(&mut self, seconds: Bson) {
        self.expire_after = match &seconds {
            Bson::Int32(number) => Some(f64::from(*number)),
            Bson::Int64(number) => Some(*number as f64),
            Bson::Double(number) => Some(*number),
            _ => self.expire_after,
        };
        self.logged = rebuilt(&self.logged, "expireAfterSeconds", Some(seconds.clone()));
        self.spec = rebuilt(&self.spec, "expireAfterSeconds", Some(seconds));
    }

    /// Whether the index holds `document` (a sparse index: if it has an indexed field; a partial
    /// index: if it matches the filter).
    pub(super) fn holds(&self, document: &RawDocument) -> bool {
        let matches = |filter: &Filter| filter.matches(Doc::Raw(document)).unwrap_or(false);
        self.sparse.as_ref().is_none_or(matches) && self.partial.as_ref().is_none_or(matches)
    }

    /// The keys the index holds for `document` (none when it does not hold it), each once;
    /// refuses what MongoDB cannot index: parallel arrays, an array at a hashed path.
    pub(super) fn keys_of(&self, document: &RawDocument) -> Result<Vec<Vec<Bson>>> {
        if !self.holds(document) {
            return Ok(Vec::new());
        }
        match &self.plugin {
            Some(Plugin::Text { language_override, paths }) => {
                check_languages(Doc::Raw(document), language_override, paths)?;
                return Ok(Vec::new());
            }
            Some(Plugin::Sphere(paths)) => {
                for path in paths {
                    let mut values = Vec::new();
                    mql::geo::values_at(Doc::Raw(document), path, &mut values);
                    let name = path.rsplit('.').next().unwrap_or(path);
                    for value in values {
                        if let Err(reason) = mql::geo::stored(name, value) {
                            let shown = mql::display::document(Doc::Raw(document), mql::display::Length::Short);
                            return Err(Error::server(
                                16755,
                                Some("Location16755".to_owned()),
                                format!("Can't extract geo keys: {shown}  {reason}"),
                            ));
                        }
                    }
                }
                return Ok(Vec::new());
            }
            None => {}
        }
        let fields: Vec<&str> = self.fields.iter().map(String::as_str).collect();
        if let Some(path) = &self.hashed
            && let Some(found) = array_at(document, path)
        {
            return Err(Error::server(
                16766,
                None,
                format!("Error: hashed indexes do not currently support array values. Found array at path: {found}"),
            ));
        }
        let keys = mql::order::index_keys(Doc::Raw(document), &fields).map_err(super::engine_error)?;
        let mut unique: Vec<Vec<Bson>> = Vec::with_capacity(keys.len());
        for key in keys {
            let key: Vec<Bson> = key.iter().map(mql::value::Value::to_bson).collect();
            if !unique.iter().any(|known| compare_keys(known, &key).is_eq()) {
                unique.push(key);
            }
        }
        Ok(unique)
    }

    /// The records an entry of `key` has.
    pub(super) fn find(&self, key: &[Bson]) -> Vec<u64> {
        self.entries.get(&Key(key.to_vec())).map(|records| records.iter().copied().collect()).unwrap_or_default()
    }

    /// Whether [`Index::lookup`] finds every record whose document has a value equal to a given
    /// one at `path`, as a query's equality reads it (a value that is not null, nor an array, see
    /// [`mql::filter::Filter`]'s lookups): `path` is the index's first field, the index holds every
    /// document that may have a value there (not partial; a sparse index leaves out only documents
    /// with none of its fields), its keys compare strings as bytes (no collation), and the query
    /// planner may use it (not hidden: the server would read the collection otherwise).
    pub(super) fn looks_up(&self, path: &str) -> bool {
        self.plugin.is_none()
            && self.fields.first().is_some_and(|first| first == path)
            && self.partial.is_none()
            && self.collation.is_none()
            && !self.hidden()
    }

    /// Adds to `records` the records with a key whose first part equals `value`, as
    /// [`mql::compare::compare`] compares them (numbers across types).
    pub(super) fn lookup(&self, value: &Bson, records: &mut Vec<u64>) {
        // Every key of the index has as many parts as its fields: a shorter key orders before
        // those it starts, and MaxKey after any value.
        let low = Key(vec![value.clone()]);
        let mut high = vec![value.clone()];
        high.resize(self.fields.len().max(1), Bson::MaxKey);
        for (_, found) in self.entries.range(low..=Key(high)) {
            records.extend(found.iter().copied());
        }
    }

    /// Adds the entries of `document` of record `id`.
    pub(super) fn insert(&mut self, id: u64, document: &RawDocument) -> Result<()> {
        for key in self.keys_of(document)? {
            self.entries.entry(Key(key)).or_default().insert(id);
        }
        Ok(())
    }

    /// Removes the entries of `document` of record `id`.
    pub(super) fn remove(&mut self, id: u64, document: &RawDocument) {
        for key in self.keys_of(document).unwrap_or_default() {
            let key = Key(key);
            if let Some(records) = self.entries.get_mut(&key) {
                records.remove(&id);
                if records.is_empty() {
                    self.entries.remove(&key);
                }
            }
        }
    }

    /// A key that more than one record has (what a unique index refuses).
    pub(super) fn repeated(&self) -> Option<(Vec<Bson>, usize)> {
        self.entries.iter().find(|(_, records)| records.len() > 1).map(|(key, records)| (key.0.clone(), records.len()))
    }

    /// The duplicate key error of `key`: the index's name, its key pattern and the key.
    pub(super) fn duplicate_key(&self, key: &[Bson]) -> Error {
        let mut value = RawDocumentBuf::new();
        for (field, part) in self.fields.iter().zip(key) {
            let part = bson::RawBson::try_from(part.clone()).unwrap_or(bson::RawBson::Null);
            if let Ok(field) = bson::raw::CString::try_from(field.as_str()) {
                value.append(field, part);
            }
        }
        Error::duplicate_key(None, Some(self.name.clone()), Some(self.keys.clone()), Some(value))
    }
}

/// The name MongoDB's drivers give an index without one: each field and its kind, joined by
/// underscores (`email_1`, `number_1_name_-1`, `location_2dsphere`).
pub(super) fn default_name(keys: &RawDocument) -> Result<String> {
    let mut parts = Vec::new();
    for element in keys.iter() {
        let (field, kind) = element.map_err(invalid)?;
        let kind = match kind {
            RawBsonRef::String(text) => text.to_owned(),
            other => Bson::try_from(other).map(|value| value.to_string()).unwrap_or_default(),
        };
        parts.push(format!("{}_{kind}", field.as_str()));
    }
    Ok(parts.join("_"))
}

/// Refuses a document whose language a text index cannot read: the value of `field` in it, and in
/// the embedded documents on the way to its text fields, must be a language MongoDB knows.
fn check_languages(document: Doc<'_>, field: &str, paths: &[String]) -> Result<()> {
    fn check(document: Doc<'_>, field: &str) -> Result<()> {
        match document.get(field) {
            None => Ok(()),
            Some(mql::value::Value::String(language)) if known_language(language) => Ok(()),
            Some(mql::value::Value::String(language)) => {
                Err(Error::server(17262, None, format!("language override unsupported: {language}")))
            }
            Some(_) => {
                Err(Error::server(17261, None, "found language override field in document with non-string type"))
            }
        }
    }
    fn walk(value: mql::value::Value<'_>, field: &str, parts: &[&str]) -> Result<()> {
        match value {
            mql::value::Value::Document(document) => {
                check(document, field)?;
                if let Some((first, rest)) = parts.split_first()
                    && !rest.is_empty()
                    && let Some(next) = document.get(first)
                {
                    walk(next, field, rest)?;
                }
                Ok(())
            }
            mql::value::Value::Array(array) => {
                for element in array.iter() {
                    walk(element, field, parts)?;
                }
                Ok(())
            }
            _ => Ok(()),
        }
    }
    check(document, field)?;
    for path in paths {
        let parts: Vec<&str> = path.split('.').collect();
        if let Some((first, rest)) = parts.split_first()
            && !rest.is_empty()
            && let Some(next) = document.get(first)
        {
            walk(next, field, rest)?;
        }
    }
    Ok(())
}

/// The path of the first array on `path` in `document`, as far as it goes (the server's
/// `getFieldDottedOrArray`).
fn array_at(document: &RawDocument, path: &str) -> Option<String> {
    let mut current = document;
    let mut walked = Vec::new();
    for part in path.split('.') {
        walked.push(part);
        match current.get(part).ok().flatten()? {
            RawBsonRef::Array(_) => return Some(walked.join(".")),
            RawBsonRef::Document(next) => current = next,
            _ => return None,
        }
    }
    None
}

/// An index specification in the order of the server's catalog: `v`, then `unique` and `hidden`
/// when they are true, `key`, `name`, and the rest as they are.
fn catalog_order(spec: &RawDocument) -> RawDocumentBuf {
    let first = [cstr!("v"), cstr!("unique"), cstr!("hidden"), cstr!("key"), cstr!("name")];
    let mut ordered = RawDocumentBuf::new();
    for field in first {
        if let Ok(Some(value)) = spec.get(field.as_str()) {
            ordered.append(field, RawBson::from(value));
        }
    }
    for (key, value) in spec.iter().flatten() {
        if !first.iter().any(|field| field.as_str() == key.as_str()) {
            ordered.append(key, RawBson::from(value));
        }
    }
    ordered
}

/// `spec` with `field` set to `value` (or removed), the others kept in order.
fn rebuilt(spec: &RawDocument, field: &str, value: Option<Bson>) -> RawDocumentBuf {
    let mut rebuilt = RawDocumentBuf::new();
    let mut placed = false;
    for element in spec.iter().flatten() {
        let (key, existing) = element;
        if key.as_str() == field {
            if let Some(value) = &value
                && let Ok(value) = bson::RawBson::try_from(value.clone())
            {
                rebuilt.append(key, value);
            }
            placed = true;
        } else {
            rebuilt.append(key, RawBson::from(existing));
        }
    }
    if !placed
        && let Some(value) = value
        && let (Ok(key), Ok(value)) = (bson::raw::CString::try_from(field), bson::RawBson::try_from(value))
    {
        rebuilt.append(key, value);
    }
    rebuilt
}

/// A key pattern as MongoDB prints it (`{ a: 1, b: -1 }`).
fn display(keys: &RawDocument) -> String {
    mql::display::document(Doc::Raw(keys), mql::display::Length::Short)
}

/// MongoDB's `CannotCreateIndex` (67).
/// An index's specification as the server shows the request's in its errors: the fields the
/// driver sends, in its order.
fn request(spec: &IndexSpec, name: &str) -> String {
    let document = |raw: &RawDocumentBuf| Bson::Document(bson::Document::try_from(raw.as_ref()).unwrap_or_default());
    let mut request = bson::Document::new();
    request.insert("key", document(&spec.keys));
    if let Some(after) = spec.expire_after {
        request.insert("expireAfterSeconds", i64::try_from(after.as_secs()).unwrap_or(i64::MAX));
    }
    request.insert("name", name);
    if let Some(sparse) = spec.sparse {
        request.insert("sparse", sparse);
    }
    if let Some(unique) = spec.unique {
        request.insert("unique", unique);
    }
    if let Some(language) = &spec.default_language {
        request.insert("default_language", language.as_str());
    }
    if let Some(field) = &spec.language_override {
        request.insert("language_override", field.as_str());
    }
    if let Some(weights) = &spec.weights {
        request.insert("weights", document(weights));
    }
    if let Some(filter) = &spec.partial_filter {
        request.insert("partialFilterExpression", document(filter));
    }
    if let Some(collation) = &spec.collation {
        request.insert("collation", document(collation));
    }
    if let Some(hidden) = spec.hidden {
        request.insert("hidden", hidden);
    }
    mql::display::document(Doc::Owned(&request), mql::display::Length::Short)
}

/// [`request`] as the server shows it once it added the index version (the errors of text indexes).
fn request_with_version(spec: &IndexSpec, name: &str) -> String {
    let shown = request(spec, name);
    format!("{}, v: 2 }}", shown.strip_suffix(" }").unwrap_or(&shown))
}

fn cannot_create(message: String) -> Error {
    Error::server(67, Some("CannotCreateIndex".to_owned()), message)
}

fn invalid(error: bson::error::Error) -> Error {
    Error::invalid_argument(format!("invalid index specification: {error}"))
}
