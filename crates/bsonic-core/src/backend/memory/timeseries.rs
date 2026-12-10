//! Time series collections (`create` with `timeseries`), as MongoDB 7.0 and 8.0 answer them
//! (probed against 7.0.48, 8.0.38 and 9.0.8, standalone and replica set).
//!
//! The in-memory MongoDB stores a time series collection as a plain collection that keeps its
//! options: it does not bucket documents (their fields keep their order, and a second document
//! with an `_id` is stored, as MongoDB stores it), nor expire them (`expireAfterSeconds` is kept
//! and listed). An insert stores the embedded documents of the meta field with their fields sorted
//! by name, as MongoDB stores a bucket's meta field, so that conditions on it match as they do on a
//! server. What MongoDB checks, it checks:
//!
//! * `create` refuses what MongoDB refuses of the options (40414, 40415, 2, 72, and the range
//!   of `bucketMaxSpanSeconds`, 51024 on 7.0 and 2 on 8.0; a number of any type, converted to 32
//!   bits first), creates the index of the meta and time fields that MongoDB creates, and refuses a
//!   name that exists otherwise (48), then an `expireAfterSeconds` below 0 or above the seconds
//!   since 1970 (72); `listCollections` lists it as `type: "timeseries"` with its
//!   options as MongoDB does, and beside it the collection of its buckets (`system.buckets.*`) and
//!   `system.views`, as 7.0 and 8.0 do;
//! * `collMod` changes `expireAfterSeconds` (or `"off"`; up to the seconds since 1970), makes the
//!   granularity coarser and the bucket span longer, and a bucket span of its own a granularity
//!   whose span and rounding are at least as long, and refuses the rest (72);
//! * writes: a document without a datetime in the time field is refused (2); an update must be a
//!   multi-update whose filter reads the meta field alone (no `$expr`) and whose operators
//!   change it alone, without an upsert or a pipeline (72); `findAndModify` is refused on 7.0
//!   (166), and on 8.0 but as a delete without retryable writes (72, 7308305); in a transaction,
//!   inserts and the updates and deletes of many documents are refused (263);
//! * unique, text and sparse indexes of measurement fields are refused (72), keys of the time
//!   field but ascending and descending ones and of measurement fields but those and `2dsphere`
//!   (67), and TTL indexes but those of the time field filtered on the meta field alone (72).

use bson::{RawBson, RawBsonRef, RawDocument, RawDocumentBuf, rawdoc};

use super::oplog::Change;
use super::state::{Collection, State};
use crate::backend::{IndexSpec, Namespace, Update};
use crate::error::{Error, Result};
use crate::mql;

/// The longest bucket span MongoDB takes (a year), in seconds.
const MAX_SPAN: i64 = 31_536_000;

/// The granularities, finest first, and the bucket span and rounding of each.
const GRANULARITIES: [(&str, i64, i64); 3] =
    [("seconds", 3_600, 60), ("minutes", 86_400, 3_600), ("hours", 2_592_000, 86_400)];

/// The options of a time series collection, as `create` and `collMod` left them.
#[derive(Clone, Debug, PartialEq)]
pub(super) struct TimeSeries {
    /// The field of each document's time (`timeField`).
    pub time_field: String,
    /// The field buckets group documents by (`metaField`).
    pub meta_field: Option<String>,
    /// The granularity (`None`: a bucket span of its own, `bucketMaxSpanSeconds` with an equal
    /// `bucketRoundingSeconds`).
    pub granularity: Option<&'static str>,
    /// The longest time a bucket holds, in seconds.
    pub span: i64,
    /// What a bucket's start is rounded down to, in seconds (`bucketRoundingSeconds`; the
    /// granularity's, which MongoDB lists for a bucket span of its own only).
    pub rounding: i64,
    /// How long documents are kept after their time (`expireAfterSeconds`).
    pub expire_after: Option<i64>,
}

/// The time series collection `namespace` is, if it is one.
pub(super) fn of<'s>(state: &'s State, namespace: &Namespace) -> Option<&'s TimeSeries> {
    state.collection(namespace)?.timeseries.as_ref()
}

/// The time series collection that a `create` command declares (`timeseries`), if any, checked
/// as MongoDB checks it; `images` and `view`: whether it asks for pre- and post-images or a view.
pub(super) fn declared(
    command: &RawDocument,
    namespace: &Namespace,
    version: mql::Version,
    images: bool,
    view: bool,
) -> Result<Option<TimeSeries>> {
    let expire = expire_after(command)?;
    let options = match command.get("timeseries") {
        Ok(None) => {
            if expire.is_some() {
                return Err(invalid_options(
                    "'expireAfterSeconds' is only supported on time-series collections or when the 'clusteredIndex' \
                     option is specified",
                ));
            }
            return Ok(None);
        }
        Ok(Some(RawBsonRef::Document(options))) => options,
        Ok(Some(other)) => return Err(wrong_type("create.timeseries", other, "object")),
        Err(error) => return Err(Error::invalid_argument(format!("invalid create: {error}"))),
    };
    let mut time_field = None;
    let mut meta_field = None;
    let mut granularity = None;
    let mut span = None;
    let mut rounding = None;
    for entry in options {
        let (key, value) = entry.map_err(|error| Error::invalid_argument(format!("invalid create: {error}")))?;
        let field = format!("create.timeseries.{}", key.as_str());
        match key.as_str() {
            "timeField" => time_field = Some(string(value, &field)?),
            "metaField" => meta_field = Some(string(value, &field)?),
            "granularity" => {
                let given = string(value, &field)?;
                granularity = Some(granularity_named(&given).ok_or_else(|| {
                    Error::server(
                        2,
                        Some("BadValue".to_owned()),
                        format!("Enumeration value '{given}' for field '{field}' is not a valid value."),
                    )
                })?);
            }
            "bucketMaxSpanSeconds" => span = Some(seconds(value, &field, "bucketMaxSpanSeconds", version)?),
            "bucketRoundingSeconds" => rounding = Some(seconds(value, &field, "bucketRoundingSeconds", version)?),
            _ => return Err(unknown_field(&field)),
        }
    }
    let Some(time_field) = time_field else {
        return Err(Error::server(
            40414,
            Some("IDLFailedToParse".to_owned()),
            "BSON field 'create.timeseries.timeField' is missing but a required field",
        ));
    };
    if view {
        return Err(invalid_options(format!("{namespace}: 'timeseries' is not allowed with 'viewOn'")));
    }
    if images {
        return Err(invalid_options(format!(
            "{namespace}: 'timeseries' is not allowed with 'changeStreamPreAndPostImages'"
        )));
    }
    if let Some(meta) = &meta_field {
        if meta == "_id" {
            return Err(invalid_options("'metaField' cannot be \"_id\""));
        }
        if *meta == time_field {
            return Err(invalid_options("'metaField' cannot be the same as 'timeField'"));
        }
    }
    for (name, field) in [("timeField", Some(&time_field)), ("metaField", meta_field.as_ref())] {
        if field.is_some_and(|field| field.contains('.')) {
            return Err(invalid_options(format!(
                "{namespace}: '{name}' must be a top-level field and not contain a '.'"
            )));
        }
    }
    let span = match granularity {
        Some(granularity) => {
            let default = span_of(granularity);
            if span.is_some_and(|span| span != default) {
                return Err(invalid_options(format!(
                    "Time-series 'bucketMaxSpanSeconds' cannot be set to a value other than the default of {default} \
                     for the provided granularity"
                )));
            }
            if rounding.is_some() {
                return Err(invalid_options(
                    "Time-series 'bucketRoundingSeconds' cannot be set alongside the granularity parameter",
                ));
            }
            default
        }
        None => match (span, rounding) {
            (None, None) => span_of("seconds"),
            (Some(span), Some(rounding)) if span == rounding => span,
            _ => {
                return Err(invalid_options(
                    "Time-series 'bucketRoundingSeconds' must be equal to 'bucketMaxSpanSeconds'",
                ));
            }
        },
    };
    let granularity = match (granularity, span, rounding) {
        (Some(granularity), _, _) => Some(granularity),
        (None, _, None) => Some("seconds"),
        (None, _, Some(_)) => None,
    };
    let rounding = granularity.map_or(span, rounding_of);
    Ok(Some(TimeSeries { time_field, meta_field, granularity, span, rounding, expire_after: expire }))
}

/// Creates the time series collection `namespace` (with the index of its meta and time fields,
/// as MongoDB creates it), or refuses a name that exists otherwise (48).
pub(super) fn create(
    state: &mut State,
    namespace: &Namespace,
    series: TimeSeries,
    engine: &mql::Options,
) -> Result<()> {
    if let Some(existing) = state.collection(namespace) {
        return match &existing.timeseries {
            Some(existing) if *existing == series => Ok(()),
            Some(_) => Err(namespace_exists(format!("A timeseries collection already exists. NS: {namespace}"))),
            None => Err(namespace_exists(format!("Collection {namespace} already exists."))),
        };
    }
    check_expiry(series.expire_after, engine.version)?;
    let mut collection = Collection::of_timeseries(series.clone());
    if let Some(meta) = &series.meta_field {
        let time = &series.time_field;
        let mut keys = RawDocumentBuf::new();
        keys.append(cstr(meta)?, 1);
        keys.append(cstr(time)?, 1);
        let spec = IndexSpec { keys, name: Some(format!("{meta}_1_{time}_1")), ..IndexSpec::default() };
        collection.indexes.push(super::index::Index::new(&spec, engine)?);
    }
    state.insert_collection(namespace, collection);
    Ok(())
}

/// The refusal of a `create` of a plain collection where a time series collection is (48).
pub(super) fn refuse_collection(state: &State, namespace: &Namespace, version: mql::Version) -> Result<()> {
    if of(state, namespace).is_none() {
        return Ok(());
    }
    let dot = if version < mql::Version::V8_0 { "." } else { "" };
    let database = &namespace.database;
    Err(namespace_exists(format!(
        "namespace {namespace} already exists, but is a view on {database}.system.buckets.{} rather than {database}{dot}",
        namespace.collection
    )))
}

/// Whether a `collMod` changes options of a time series collection (`expireAfterSeconds`,
/// `timeseries`).
pub(super) fn modifies(command: &RawDocument) -> bool {
    matches!(command.get("expireAfterSeconds"), Ok(Some(_))) || matches!(command.get("timeseries"), Ok(Some(_)))
}

/// Changes the time series collection `namespace` as a `collMod` asks (`expireAfterSeconds`,
/// `timeseries`'s granularity and bucket span), or refuses it as MongoDB does.
pub(super) fn modify(
    state: &mut State,
    namespace: &Namespace,
    command: &RawDocument,
    images: bool,
    version: mql::Version,
) -> Result<()> {
    let Some(collection) = state.existing_mut(namespace) else {
        return Err(Error::server(26, Some("NamespaceNotFound".to_owned()), format!("ns does not exist: {namespace}")));
    };
    let Some(current) = collection.timeseries.clone() else {
        if matches!(command.get("timeseries"), Ok(Some(_))) {
            return Err(invalid_options("option only supported on a time-series collection: timeseries"));
        }
        return Err(invalid_options("'expireAfterSeconds' option is only supported on collections clustered by _id"));
    };
    if images {
        return Err(invalid_options("option not supported on a time-series collection: changeStreamPreAndPostImages"));
    }
    if version >= mql::Version::V8_0
        && matches!(command.get("timeseries"), Ok(Some(_)))
        && matches!(command.get("expireAfterSeconds"), Ok(Some(_)))
    {
        return Err(invalid_options(
            "Cannot combine timeseries option with other modification options in a single collMod command. Send \
             separate collMod commands for timeseries and other options.",
        ));
    }
    let mut changed = current.clone();
    match command.get("expireAfterSeconds") {
        Ok(None) => {}
        Ok(Some(RawBsonRef::String("off"))) => changed.expire_after = None,
        Ok(Some(RawBsonRef::String(other))) => {
            return Err(invalid_options(format!(
                "Invalid string value for the 'clusteredIndex::expireAfterSeconds' option. Got: '{other}'. Accepted \
                 value is 'off'"
            )));
        }
        Ok(Some(_)) => {
            changed.expire_after = expire_after(command)?;
            check_expiry(changed.expire_after, version)?;
        }
        Err(error) => return Err(Error::invalid_argument(format!("invalid collMod: {error}"))),
    }
    if let Ok(Some(value)) = command.get("timeseries") {
        let RawBsonRef::Document(options) = value else {
            return Err(wrong_type("collMod.timeseries", value, "object"));
        };
        let mut granularity = None;
        let mut span = None;
        let mut rounding = None;
        for entry in options {
            let (key, value) = entry.map_err(|error| Error::invalid_argument(format!("invalid collMod: {error}")))?;
            let field = format!("collMod.timeseries.{}", key.as_str());
            match key.as_str() {
                "granularity" => {
                    let given = string(value, &field)?;
                    granularity = Some(granularity_named(&given).ok_or_else(|| {
                        Error::server(
                            2,
                            Some("BadValue".to_owned()),
                            format!("Enumeration value '{given}' for field '{field}' is not a valid value."),
                        )
                    })?);
                }
                "bucketMaxSpanSeconds" => span = Some(seconds(value, &field, "bucketMaxSpanSeconds", version)?),
                "bucketRoundingSeconds" => {
                    rounding = Some(seconds(value, &field, "bucketRoundingSeconds", version)?);
                }
                _ => return Err(unknown_field(&field)),
            }
        }
        if let Some(granularity) = granularity {
            if span.is_some() || rounding.is_some() {
                return Err(invalid_options(
                    "Time-series 'bucketRoundingSeconds' cannot be set alongside the granularity parameter",
                ));
            }
            // From a bucket span of its own, the span is checked before the rounding (60 s for
            // seconds, 3600 for minutes, 86400 for hours), as MongoDB checks them.
            let refusal = match current.granularity {
                Some(existing) => (rank(granularity) < rank(existing)).then_some(
                    "Invalid transition for timeseries.granularity. Can only transition from 'seconds' to 'minutes' \
                     or 'minutes' to 'hours'.",
                ),
                None if span_of(granularity) < current.span => {
                    Some("Timeseries 'bucketMaxSpanSeconds' needs to be equal or greater to transition")
                }
                None if rounding_of(granularity) < current.rounding => {
                    Some("Timeseries 'bucketRoundingSeconds' needs to be equal or greater to transition")
                }
                None => None,
            };
            if let Some(message) = refusal {
                return Err(invalid_options(message));
            }
            changed.granularity = Some(granularity);
            changed.span = span_of(granularity);
            changed.rounding = rounding_of(granularity);
        } else if span.is_some() || rounding.is_some() {
            let (Some(span), Some(rounding)) = (span, rounding) else {
                return Err(invalid_options(
                    "Timeseries 'bucketMaxSpanSeconds' and 'bucketRoundingSeconds' need to be set alongside each other",
                ));
            };
            if span != rounding {
                return Err(invalid_options(
                    "Timeseries 'bucketRoundingSeconds' needs to be equal to 'bucketMaxSpanSeconds'",
                ));
            }
            if span < current.span {
                return Err(invalid_options(
                    "Timeseries 'bucketMaxSpanSeconds' needs to be equal or greater to transition",
                ));
            }
            if rounding < current.rounding {
                return Err(invalid_options(
                    "Timeseries 'bucketRoundingSeconds' needs to be equal or greater to transition",
                ));
            }
            changed.granularity = None;
            changed.span = span;
            changed.rounding = rounding;
        }
    }
    // The server keeps the span in the definition of the view that it reads the buckets
    // through: changing the span changes the view, which expanded change streams report.
    let span_changed = changed.span != current.span;
    collection.timeseries = Some(changed.clone());
    if span_changed && state.oplog.recording() {
        let description = definition(&namespace.collection, &changed);
        state.log_catalog(namespace, None, Change::Modify { description, before: None });
    }
    Ok(())
}

/// The definition of the view through which MongoDB reads the time series collection `name`'s
/// buckets, as the change events of its creation and of a change of its span describe it.
pub(super) fn definition(name: &str, series: &TimeSeries) -> RawDocumentBuf {
    let mut unpack = rawdoc! { "timeField": series.time_field.as_str() };
    if let Some(meta) = &series.meta_field {
        unpack.append(bson::cstr!("metaField"), meta.as_str());
    }
    match i32::try_from(series.span) {
        Ok(span) => unpack.append(bson::cstr!("bucketMaxSpanSeconds"), span),
        Err(_) => unpack.append(bson::cstr!("bucketMaxSpanSeconds"), series.span),
    }
    let mut pipeline = bson::RawArrayBuf::new();
    pipeline.push(rawdoc! { "$_internalUnpackBucket": unpack });
    rawdoc! { "viewOn": format!("system.buckets.{name}"), "pipeline": pipeline }
}

/// The options of a time series collection as `listCollections` lists them (`timeseries`).
fn listed_options(series: &TimeSeries) -> RawDocumentBuf {
    let mut timeseries = rawdoc! { "timeField": series.time_field.as_str() };
    if let Some(meta) = &series.meta_field {
        timeseries.append(bson::cstr!("metaField"), meta.as_str());
    }
    match series.granularity {
        Some(granularity) => timeseries.append(bson::cstr!("granularity"), granularity),
        None => timeseries.append(bson::cstr!("bucketRoundingSeconds"), clamp(series.rounding)),
    }
    timeseries.append(bson::cstr!("bucketMaxSpanSeconds"), clamp(series.span));
    timeseries
}

/// A time series collection's entry of `listCollections`, as MongoDB 7.0 and 8.0 list it.
pub(super) fn entry(name: &str, series: &TimeSeries, name_only: bool) -> RawDocumentBuf {
    if name_only {
        return rawdoc! { "name": name, "type": "timeseries" };
    }
    let mut options = RawDocumentBuf::new();
    if let Some(expire) = series.expire_after {
        options.append(bson::cstr!("expireAfterSeconds"), expire);
    }
    options.append(bson::cstr!("timeseries"), listed_options(series));
    rawdoc! { "name": name, "type": "timeseries", "options": options, "info": { "readOnly": false } }
}

/// The entry of `listCollections` for the collection of the buckets of the time series collection
/// `name` (`system.buckets.<name>`), which MongoDB 7.0 and 8.0 list as a collection of its own:
/// clustered by `_id`, with the validator of the buckets it holds.
pub(super) fn buckets_entry(name: &str, series: &TimeSeries, name_only: bool) -> RawDocumentBuf {
    let buckets = format!("system.buckets.{name}");
    if name_only {
        return rawdoc! { "name": buckets, "type": "collection" };
    }
    let time = series.time_field.as_str();
    let bound = || {
        let mut properties = RawDocumentBuf::new();
        if let Ok(key) = cstr(time) {
            properties.append(key, rawdoc! { "bsonType": "date" });
        }
        rawdoc! { "bsonType": "object", "required": [time], "properties": properties }
    };
    let schema = rawdoc! {
        "bsonType": "object",
        "required": ["_id", "control", "data"],
        "properties": {
            "_id": { "bsonType": "objectId" },
            "control": {
                "bsonType": "object",
                "required": ["version", "min", "max"],
                "properties": {
                    "version": { "bsonType": "number" },
                    "min": bound(),
                    "max": bound(),
                    "closed": { "bsonType": "bool" },
                    "count": { "bsonType": "number", "minimum": 1 },
                },
                "additionalProperties": false,
            },
            "data": { "bsonType": "object" },
            "meta": {},
        },
        "additionalProperties": false,
    };
    let mut options = rawdoc! { "validator": { "$jsonSchema": schema }, "clusteredIndex": true };
    if let Some(expire) = series.expire_after {
        options.append(bson::cstr!("expireAfterSeconds"), expire);
    }
    options.append(bson::cstr!("timeseries"), listed_options(series));
    rawdoc! { "name": buckets, "type": "collection", "options": options, "info": { "readOnly": false } }
}

// ---- writes ------------------------------------------------------------------------------------

/// The refusal of a document that a time series collection cannot store: one without a datetime
/// in its time field (2, a write error).
pub(super) fn check_insert(series: &TimeSeries, document: &RawDocument) -> Option<Error> {
    match document.get(series.time_field.as_str()) {
        Ok(Some(RawBsonRef::DateTime(_))) => None,
        _ => Some(Error::server(
            2,
            None,
            format!("'{}' must be present and contain a valid BSON UTC datetime value", series.time_field),
        )),
    }
}

/// `document` as a time series collection stores it, when that differs: the embedded documents of
/// its meta field (in arrays too, at any depth) with their fields sorted by name, byte by byte, as
/// MongoDB stores the meta field of a bucket (7.0-9.0). Updates store what they set as it is.
pub(super) fn stored(series: &TimeSeries, document: &RawDocument) -> Option<RawDocumentBuf> {
    let meta = series.meta_field.as_deref()?;
    let value = document.get(meta).ok().flatten()?;
    if !matches!(value, RawBsonRef::Document(_) | RawBsonRef::Array(_)) {
        return None;
    }
    let mut stored = RawDocumentBuf::new();
    for (key, value) in document.iter().flatten() {
        if key.as_str() == meta {
            stored.append(key, crate::timeseries::sorted_fields(value));
        } else {
            stored.append(key, RawBson::from(value));
        }
    }
    Some(stored)
}

/// The refusals of writes in a transaction (263, a command error): inserts, and the updates and
/// deletes of many documents. `kind` is `"insert"`, `"update"` or `"delete"`.
pub(super) fn in_transaction(namespace: &Namespace, kind: &str, version: mql::Version) -> Error {
    let buckets = format!("{}.system.buckets.{}", namespace.database, namespace.collection);
    let message = match kind {
        "insert" => format!(
            "time-series insert failed: {namespace} :: caused by :: Cannot insert into a time-series collection in a \
             multi-document transaction: {namespace}"
        ),
        "update" if version < mql::Version::V8_0 => {
            format!("Cannot perform a multi-document transaction on a time-series collection: {namespace}")
        }
        "update" => format!(
            "Cannot perform a multi update inside of a multi-document transaction on a time-series collection: \
             {buckets}"
        ),
        _ => format!(
            "Cannot perform a multi delete inside of a multi-document transaction on a time-series collection: \
             {buckets}"
        ),
    };
    Error::server(263, Some("OperationNotSupportedInTransaction".to_owned()), message)
}

/// The refusal of an update of a time series collection (72, unwrapped: the caller makes it a
/// write error): `update` is `None` for a replacement. When several rules are broken at once it
/// names the one a server checks first: 7.0 checks for a meta field, then a non-multi update, an
/// upsert, `$expr`, the fields of the filter, a pipeline or a replacement, and the fields of the
/// update; 8.0 and later check the non-multi update and the upsert before the meta field. A
/// retryable non-multi update (`retryable`) fails inside an internal transaction on 8.0 and later.
pub(super) fn check_update(
    series: &TimeSeries,
    filter: &RawDocument,
    update: Option<&Update>,
    many: bool,
    upsert: bool,
    retryable: bool,
    version: mql::Version,
) -> Option<Error> {
    let refused = |message: String| Some(Error::server(72, None, message));
    let meta = series.meta_field.as_deref();
    let named = meta.map(|meta| format!(" '{meta}'")).unwrap_or_default();
    let no_meta =
        || refused("Cannot perform an update on a time-series collection that does not have a metaField".to_owned());
    let legacy = version < mql::Version::V8_0;
    if legacy && meta.is_none() {
        return no_meta();
    }
    if !many {
        let message = "Cannot perform a non-multi update on a time-series collection";
        return refused(if retryable && !legacy {
            format!("Command error committing internal transaction :: caused by :: {message}")
        } else {
            message.to_owned()
        });
    }
    if upsert {
        return refused("Cannot perform an upsert on a time-series collection".to_owned());
    }
    if meta.is_none() {
        return no_meta();
    }
    let mut read = Vec::new();
    filter_fields(filter, &mut read);
    if read.iter().any(|field| field == "$expr") {
        return refused("Cannot use $expr when performing an update or delete on a time-series collection".to_owned());
    }
    if read.iter().any(|field| !under(field, meta)) || compares_documents_in_arrays(filter) {
        return refused(format!(
            "Cannot perform an update or delete on a time-series collection when querying on a field that is not \
             the metaField{named}"
        ));
    }
    let update = match update {
        Some(Update::Document(update)) => update,
        Some(_) => {
            return refused("Cannot perform an update on a time-series collection using a pipeline update".to_owned());
        }
        None => {
            return refused(
                "Cannot perform an update on a time-series collection using a replacement document".to_owned(),
            );
        }
    };
    for (operator, changes) in update.into_iter().flatten() {
        let RawBsonRef::Document(changes) = changes else { continue };
        for (path, value) in changes.into_iter().flatten() {
            let target = match (operator.as_str(), value) {
                ("$rename", RawBsonRef::String(target)) => Some(target),
                _ => None,
            };
            if !under(path.as_str(), meta) || target.is_some_and(|target| !under(target, meta)) {
                return refused(format!(
                    "Cannot perform an update on a time-series collection which updates a field that is not the \
                     metaField{named}"
                ));
            }
        }
    }
    None
}

/// The refusal of a `findAndModify` of a time series collection (a command error): every one on
/// 7.0 (166); on 8.0, an update (72) and a delete as a retryable write (7308305).
pub(super) fn check_find_and_modify(
    namespace: &Namespace,
    delete: bool,
    retryable: bool,
    version: mql::Version,
) -> Option<Error> {
    if version < mql::Version::V8_0 {
        return Some(Error::server(
            166,
            Some("CommandNotSupportedOnView".to_owned()),
            format!("Taking {namespace} lock for timeseries is not allowed"),
        ));
    }
    if !delete {
        return Some(invalid_options("Cannot perform a non-multi update on a time-series collection"));
    }
    retryable.then(|| {
        Error::server(
            7_308_305,
            Some("Location7308305".to_owned()),
            "Retryable findAndModify on a timeseries is not supported",
        )
    })
}

/// Whether the index `spec` has a `2dsphere` key of a measurement field (neither the time field
/// nor under the meta field): MongoDB 7.0 lists no `2dsphereIndexVersion` for such an index.
pub(super) fn sphere_of_measurements(series: &TimeSeries, spec: &IndexSpec) -> bool {
    let meta = series.meta_field.as_deref();
    spec.keys
        .into_iter()
        .flatten()
        .any(|(path, kind)| matches!(kind, RawBsonRef::String("2dsphere")) && !under(path.as_str(), meta))
}

/// The refusal of an index that a time series collection cannot have, as MongoDB checks them:
/// text (72); keys of the time field but ascending or descending ones, and of measurement fields
/// (neither the time nor the meta field) but those and `2dsphere` (67); unique (72); sparse on a
/// measurement field (72); TTL unless filtered on the meta field alone, and on the time field (72).
pub(super) fn check_index(series: &TimeSeries, spec: &IndexSpec) -> Option<Error> {
    let keys = || spec.keys.into_iter().flatten();
    if keys().any(|(_, kind)| matches!(kind, RawBsonRef::String("text"))) {
        return Some(invalid_options("Text indexes are not supported on time-series collections"));
    }
    let meta = series.meta_field.as_deref();
    let time = series.time_field.as_str();
    for (path, kind) in keys() {
        let number = matches!(
            kind,
            RawBsonRef::Int32(_) | RawBsonRef::Int64(_) | RawBsonRef::Double(_) | RawBsonRef::Decimal128(_)
        );
        let refused = if path.as_str() == time {
            (!number).then_some("the time field must be ascending or descending (numbers only)")
        } else if under(path.as_str(), meta) {
            None
        } else {
            (!number && !matches!(kind, RawBsonRef::String("2dsphere")))
                .then_some("measurement fields must be ascending or descending (numbers only), or '2dsphere'")
        };
        if let Some(rule) = refused {
            return Some(Error::server(
                67,
                Some("CannotCreateIndex".to_owned()),
                format!(
                    "BadValue: Invalid index spec for time-series collection: {}. Indexes on {rule}: {}",
                    mql::display::document(mql::value::Doc::Raw(&spec.keys), mql::display::Length::Short),
                    mql::display::element(path.as_str(), kind.into(), mql::display::Length::Short)
                ),
            ));
        }
    }
    if spec.unique == Some(true) {
        return Some(invalid_options("Unique indexes are not supported on time-series collections"));
    }
    if spec.sparse == Some(true) && keys().any(|(path, _)| path.as_str() != time && !under(path.as_str(), meta)) {
        return Some(invalid_options("Sparse indexes are not supported on time-series measurements"));
    }
    if spec.expire_after.is_some() {
        let filtered = spec.partial_filter.as_ref().is_some_and(|filter| {
            let mut read = Vec::new();
            filter_fields(filter, &mut read);
            !read.is_empty() && read.iter().all(|field| under(field, meta))
        });
        if !filtered {
            return Some(invalid_options(
                "TTL indexes on time-series collections require a partialFilterExpression on the metaField",
            ));
        }
        if keys().any(|(path, _)| path.as_str() != time) {
            return Some(invalid_options(
                "TTL indexes on non-time fields are not supported on time-series collections",
            ));
        }
    }
    None
}

/// The fields a filter reads (`"$expr"` for an expression), through `$and`, `$or` and `$nor`.
fn filter_fields(filter: &RawDocument, into: &mut Vec<String>) {
    for (key, value) in filter.into_iter().flatten() {
        match (key.as_str(), value) {
            ("$and" | "$or" | "$nor", RawBsonRef::Array(parts)) => {
                for part in parts.into_iter().flatten() {
                    if let RawBsonRef::Document(part) = part {
                        filter_fields(part, into);
                    }
                }
            }
            ("$comment", _) => {}
            (key, _) => into.push(key.to_owned()),
        }
    }
}

/// Whether a condition of an update's `filter` compares with a value that holds a document inside
/// an array: `$in` or `$nin` of documents, an equality with a list of documents (or a document that
/// holds one), an `$elemMatch` of `$or`. MongoDB 7.0-9.0 refuse such an update of a time series
/// collection as if it read another field than the meta field (72); a `$all` of `$elemMatch`
/// conditions is taken, and deletes and reads take all of them.
fn compares_documents_in_arrays(filter: &RawDocument) -> bool {
    filter.into_iter().flatten().any(|(key, value)| match (key.as_str(), value) {
        ("$and" | "$or" | "$nor", RawBsonRef::Array(parts)) => parts
            .into_iter()
            .flatten()
            .any(|part| matches!(part, RawBsonRef::Document(part) if compares_documents_in_arrays(part))),
        ("$comment", _) => false,
        (_, value) => nests_documents(value),
    })
}

/// Whether `value` holds a document as an element of an array, at any depth (the documents of a
/// `$all` of `$elemMatch` conditions aside: their conditions are looked into).
fn nests_documents(value: RawBsonRef<'_>) -> bool {
    match value {
        RawBsonRef::Document(document) => {
            document.into_iter().flatten().any(|(key, value)| match (key.as_str(), value) {
                ("$all", RawBsonRef::Array(elements))
                    if elements.into_iter().flatten().all(|element| element_match(element).is_some()) =>
                {
                    elements.into_iter().flatten().filter_map(element_match).any(nests_documents)
                }
                (_, value) => nests_documents(value),
            })
        }
        RawBsonRef::Array(elements) => elements
            .into_iter()
            .flatten()
            .any(|element| matches!(element, RawBsonRef::Document(_)) || nests_documents(element)),
        _ => false,
    }
}

/// The condition of `{"$elemMatch": condition}`, an element of a `$all`.
fn element_match(element: RawBsonRef<'_>) -> Option<RawBsonRef<'_>> {
    let RawBsonRef::Document(document) = element else { return None };
    let mut fields = document.into_iter().flatten();
    match (fields.next(), fields.next()) {
        (Some((key, condition)), None) if key.as_str() == "$elemMatch" => Some(condition),
        _ => None,
    }
}

/// Whether `path` is the meta field or inside it.
fn under(path: &str, meta: Option<&str>) -> bool {
    meta.is_some_and(|meta| path == meta || path.strip_prefix(meta).is_some_and(|rest| rest.starts_with('.')))
}

// ---- options -----------------------------------------------------------------------------------

fn granularity_named(name: &str) -> Option<&'static str> {
    GRANULARITIES.iter().map(|(granularity, _, _)| *granularity).find(|granularity| *granularity == name)
}

fn span_of(granularity: &str) -> i64 {
    GRANULARITIES.iter().find(|(name, _, _)| *name == granularity).map_or(3_600, |(_, span, _)| *span)
}

fn rounding_of(granularity: &str) -> i64 {
    GRANULARITIES.iter().find(|(name, _, _)| *name == granularity).map_or(60, |(_, _, rounding)| *rounding)
}

fn rank(granularity: &str) -> usize {
    GRANULARITIES.iter().position(|(name, _, _)| *name == granularity).unwrap_or(0)
}

fn clamp(span: i64) -> i32 {
    i32::try_from(span).unwrap_or(i32::MAX)
}

/// `expireAfterSeconds` of a `create` or a `collMod`, a number (its range is checked by
/// [`check_expiry`]).
fn expire_after(command: &RawDocument) -> Result<Option<i64>> {
    let seconds = match command.get("expireAfterSeconds") {
        Ok(None) => return Ok(None),
        Ok(Some(RawBsonRef::Int32(value))) => i64::from(value),
        Ok(Some(RawBsonRef::Int64(value))) => value,
        #[allow(clippy::cast_possible_truncation)]
        Ok(Some(RawBsonRef::Double(value))) if value.is_finite() => value as i64,
        Ok(Some(other)) => return Err(wrong_type("expireAfterSeconds", other, "long")),
        Err(error) => return Err(Error::invalid_argument(error.to_string())),
    };
    Ok(Some(seconds))
}

/// Refuses an `expireAfterSeconds` below 0, or above the seconds since 1970 (72), as MongoDB
/// does once it has checked the other options of a `create` (and that no other collection has
/// the name), and in a `collMod`; each release words the second otherwise.
fn check_expiry(expire: Option<i64>, version: mql::Version) -> Result<()> {
    let Some(seconds) = expire else {
        return Ok(());
    };
    if seconds < 0 {
        return Err(invalid_options("TTL index 'expireAfterSeconds' option cannot be less than 0"));
    }
    let now = bson::DateTime::now().timestamp_millis() / 1000;
    if seconds <= now {
        return Ok(());
    }
    Err(invalid_options(if version < mql::Version::V8_0 {
        "TTL index 'expireAfterSeconds' option must be within an acceptable range, try a lower number".to_owned()
    } else {
        format!(
            "TTL index 'expireAfterSeconds' option cannot exceed time since last epoch ({now}s) for time-series \
             collections, found {seconds}"
        )
    }))
}

/// A bucket span or rounding, in range (51024 on 7.0, 2 on 8.0). MongoDB takes any number (an
/// integer, a double or a decimal) and converts it to 32 bits first: a double is truncated toward
/// zero, a decimal rounded to the nearest integer (half to even), a value out of range saturates
/// and NaN is 0; the range check and its message use the result.
fn seconds(value: RawBsonRef<'_>, field: &str, name: &str, version: mql::Version) -> Result<i64> {
    let seconds = match value {
        RawBsonRef::Int32(value) => i64::from(value),
        RawBsonRef::Int64(value) => value.clamp(i64::from(i32::MIN), i64::from(i32::MAX)),
        // A cast to i32 truncates, saturates and makes NaN 0.
        #[allow(clippy::cast_possible_truncation)]
        RawBsonRef::Double(value) => i64::from(value as i32),
        RawBsonRef::Decimal128(value) => decimal_seconds(value),
        other => return Err(wrong_number(field, other, version)),
    };
    let bound = if seconds < 1 {
        Some(format!("BSON field '{name}' value must be >= 1, actual value '{seconds}'"))
    } else if seconds > MAX_SPAN {
        Some(format!("BSON field '{name}' value must be <= {MAX_SPAN}, actual value '{seconds}'"))
    } else {
        None
    };
    match bound {
        Some(message) if version < mql::Version::V8_0 => {
            Err(Error::server(51024, Some("Location51024".to_owned()), message))
        }
        Some(message) => Err(Error::server(2, Some("BadValue".to_owned()), message)),
        None => Ok(seconds),
    }
}

/// A decimal as 32 bits: rounded to the nearest integer (half to even), saturating, NaN as 0.
fn decimal_seconds(value: bson::Decimal128) -> i64 {
    use crate::mql::decimal::Dec;
    let value = Dec::from(value);
    let saturated = |negative: bool| if negative { i64::from(i32::MIN) } else { i64::from(i32::MAX) };
    match value {
        Dec::NaN => 0,
        Dec::Infinity { negative } => saturated(negative),
        Dec::Finite { negative, .. } => match value.to_i64_rounded() {
            Some(rounded) => rounded.clamp(i64::from(i32::MIN), i64::from(i32::MAX)),
            None => saturated(negative),
        },
    }
}

fn string(value: RawBsonRef<'_>, field: &str) -> Result<String> {
    match value {
        RawBsonRef::String(value) => Ok(value.to_owned()),
        other => Err(wrong_type(field, other, "string")),
    }
}

fn cstr(name: &str) -> Result<&bson::raw::CStr> {
    <&bson::raw::CStr>::try_from(name).map_err(|error| Error::invalid_argument(error.to_string()))
}

fn wrong_type(field: &str, value: RawBsonRef<'_>, expected: &str) -> Error {
    Error::server(
        14,
        Some("TypeMismatch".to_owned()),
        format!(
            "BSON field '{field}' is the wrong type '{}', expected type '{expected}'",
            super::views::type_name(value)
        ),
    )
}

/// The refusal of a value that is not a number where a bucket span or rounding is (the list of
/// types is in the order a server prints it: 7.0's, then 8.0's).
fn wrong_number(field: &str, value: RawBsonRef<'_>, version: mql::Version) -> Error {
    let types = if version < mql::Version::V8_0 { "long, int, decimal, double" } else { "decimal, int, double, long" };
    Error::server(
        14,
        Some("TypeMismatch".to_owned()),
        format!(
            "BSON field '{field}' is the wrong type '{}', expected types '[{types}']",
            super::views::type_name(value)
        ),
    )
}

fn unknown_field(field: &str) -> Error {
    Error::server(40415, Some("IDLUnknownField".to_owned()), format!("BSON field '{field}' is an unknown field."))
}

fn namespace_exists(message: String) -> Error {
    Error::server(48, Some("NamespaceExists".to_owned()), message)
}

fn invalid_options(message: impl Into<String>) -> Error {
    Error::server(72, Some("InvalidOptions".to_owned()), message)
}
