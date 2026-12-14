//! The `$lookup` stage in its equality form (`localField` and `foreignField`): each document gets
//! the documents of another collection whose `foreignField` equals one of the values at its
//! `localField`, as the server finds them with a `$match` it builds for each document.
//!
//! The form with a `pipeline` (and `let`) is refused as not implemented.

use bson::{Bson, Document, doc};

use super::stage::Unwind;
use super::{Catalog, Item};
use crate::mql::budget;
use crate::mql::dependencies::Changes;
use crate::mql::display::{self, Length};
use crate::mql::document::Val;
use crate::mql::error::{Error, Result, codes};
use crate::mql::expression::{self, Context, Engine};
use crate::mql::field_path;
use crate::mql::filter::Filter;
use crate::mql::size;
use crate::mql::value::{Doc, Value, type_name};
use crate::mql::{Options, Version};

/// A parsed `$lookup` stage.
#[derive(Clone, Debug)]
pub(crate) struct Lookup {
    /// The collection to look in.
    pub from: String,
    /// The dotted path the results go to.
    pub as_path: String,
    as_parts: Vec<String>,
    /// The parts of the dotted path of the values to look for.
    local_parts: Vec<String>,
    foreign: String,
    /// The `$unwind` of the results that the optimizer moved into the stage: one document for
    /// each document found.
    pub unwind: Option<Unwind>,
    options: Options,
    /// Whether MongoDB 8.0's slot-based engine compiles every expression the pipeline parsed up
    /// to the stage (`DocumentSourceLookUp::determineSbeCompatibility`).
    pub slots: bool,
}

impl Lookup {
    /// The lite parse (`DocumentSourceLookUp::LiteParsed::parse`): the specification is an object,
    /// and `from` names a collection.
    pub fn lite_parse(spec: Value<'_>, database: &str, version: Version) -> Result<()> {
        let Value::Document(spec) = spec else {
            return Err(Error::failed_to_parse(format!(
                "the $lookup stage specification must be an object, but found {}",
                type_name(spec.element_type())
            )));
        };
        match spec.get("from") {
            None => {
                if spec.get("pipeline").is_none() {
                    return Err(Error::failed_to_parse("must specify 'pipeline' when 'from' is empty"));
                }
                return Err(Error::not_implemented("$lookup without 'from'"));
            }
            Some(from) => {
                let name = from_name(from)?;
                if name.is_empty() {
                    let namespace = match version {
                        Version::V7_0 => format!("{database}."),
                        Version::V8_0 => database.to_owned(),
                    };
                    return Err(Error::server(73, format!("invalid $lookup namespace: {namespace}")));
                }
            }
        }
        if spec.get("pipeline").is_some() {
            return Err(Error::not_implemented("$lookup with a 'pipeline'"));
        }
        Ok(())
    }

    /// Parses the stage (`DocumentSourceLookUp::createFromBson`); the lite parse has passed.
    pub fn parse(spec: Value<'_>, _database: &str, options: &Options) -> Result<Lookup> {
        let Value::Document(spec) = spec else {
            return Err(Error::failed_to_parse("the $lookup specification must be an Object"));
        };
        let (mut from, mut as_path, mut local, mut foreign) = ("", "", "", "");
        let mut has_let = false;
        for (name, value) in spec.iter() {
            match name {
                "pipeline" => return Err(Error::not_implemented("$lookup with a 'pipeline'")),
                "let" => {
                    if !matches!(value, Value::Document(_)) {
                        return Err(Error::failed_to_parse(format!(
                            "$lookup argument '{}' must be an object, is type {}",
                            display::element(name, value, Length::Short),
                            type_name(value.element_type())
                        )));
                    }
                    has_let = true;
                    continue;
                }
                "from" => {
                    from = from_name(value)?;
                    continue;
                }
                _ => {}
            }
            let Value::String(text) = value else {
                return Err(Error::failed_to_parse(format!(
                    "$lookup argument '{name}' must be a string, found {}: {}",
                    display::element(name, value, Length::Short),
                    type_name(value.element_type())
                )));
            };
            match name {
                "as" => as_path = text,
                "localField" => local = text,
                "foreignField" => foreign = text,
                _ => return Err(Error::failed_to_parse(format!("unknown argument to $lookup: {name}"))),
            }
        }
        if as_path.is_empty() {
            return Err(Error::failed_to_parse("must specify 'as' field for a $lookup"));
        }
        if local.is_empty() || foreign.is_empty() {
            return Err(Error::failed_to_parse(
                "$lookup requires either 'pipeline' or both 'localField' and 'foreignField' to be specified",
            ));
        }
        if has_let {
            return Err(Error::failed_to_parse("$lookup with a 'let' argument must also specify 'pipeline'"));
        }
        for path in [as_path, local, foreign] {
            field_path::validate(path, options.version)?;
        }
        Ok(Lookup {
            from: from.to_owned(),
            as_path: as_path.to_owned(),
            as_parts: as_path.split('.').map(str::to_owned).collect(),
            local_parts: local.split('.').map(str::to_owned).collect(),
            foreign: foreign.to_owned(),
            unwind: None,
            options: options.clone(),
            slots: false,
        })
    }

    /// Whether MongoDB 8.0's slot-based engine runs a join of these fields: not when a part of
    /// either is a position in an array (`a.0`; `a.01` is a field name), nor with an `$unwind`
    /// taken in.
    pub fn is_sbe_compatible(&self) -> bool {
        let numeric = |part: &str| crate::mql::path::is_strict_position(part);
        self.unwind.is_none()
            && !self.local_parts.iter().any(|part| numeric(part))
            && !self.foreign.split('.').any(numeric)
    }

    /// What the stage changes: its `as` path, and the index path of the `$unwind` it took in.
    pub fn changes(&self) -> Changes {
        let mut paths = vec![self.as_path.clone()];
        if let Some(index) = self.unwind.as_ref().and_then(|unwind| unwind.index.as_ref()) {
            paths.push(index.join("."));
        }
        Changes::paths(paths)
    }

    /// What the stage reads (`getDependencies`): `localField` up to its first part that is
    /// digits, which could be a position in an array (`a.0.b` reads `a`; `0.a` reads the empty
    /// path, which the server refuses when it fetches the fields the stages read).
    pub fn local_dependency(&self) -> String {
        let numeric =
            self.local_parts.iter().position(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit()));
        self.local_parts[..numeric.unwrap_or(self.local_parts.len())].join(".")
    }

    /// The documents of the other collection a document joins with, in the collection's order.
    ///
    /// A server refuses to match more than 100 MiB of documents for one document: the classic
    /// engine as it counts them (`Document::getApproximateSize`, about their BSON: 4568), the
    /// slot-based engine as it adds each to the array (146). With the `$unwind` it took in, a
    /// server streams the documents it makes and refuses none; the engine makes them at once, and
    /// refuses more than [`budget::MAX_BUILT_BYTES`] of copies of `document` and of what it
    /// matched, as `$unwind` does.
    ///
    /// Also returns about what they take, as BSON or more.
    fn matches(&self, document: Doc<'_>, catalog: &dyn Catalog, context: &Context) -> Result<(Vec<Bson>, usize)> {
        let filter = Filter::parse(&self.join_filter(document), &self.options)?;
        let copy = self.unwind.as_ref().map(|_| size::of_fields(document).footprint());
        let mut found = Vec::new();
        let mut bytes = 0usize;
        let mut collect = |documents: &[Doc<'_>]| {
            // Without an index, it reads every document of the other collection for each
            // document, and the speed of this loop varies with what it does with a match: copying
            // each as it is found, then counting it, reads as fast as 0.7.3 did, where finding the
            // positions first and copying them in a loop of their own, counting before the copy is
            // kept, or counting in a function that is not inlined made a $lookup of 2,000 documents
            // 10-30% slower (measured on --profile dist builds). Measure again before changing it.
            for stored in documents {
                if filter.matches(*stored)? {
                    found.push(Bson::Document(stored.to_document()));
                    self.count(*stored, copy, context, &found, &mut bytes)?;
                }
            }
            Ok(())
        };
        // The documents an index finds for the values (the index of `_id`, or one whose first key
        // is `foreignField`), as a server reads them; every document when none does.
        if !catalog.read_indexed(&self.from, &filter, &mut collect)? {
            catalog.read(&self.from, &mut collect)?;
        }
        Ok((found, bytes))
    }

    /// Counts `stored`, the match just copied to the end of `found`, in `bytes`, refusing what
    /// [`Lookup::matches`] says.
    #[inline]
    fn count(
        &self,
        stored: Doc<'_>,
        copy: Option<usize>,
        context: &Context,
        found: &[Bson],
        bytes: &mut usize,
    ) -> Result<()> {
        let matched = found.last().expect("the match");
        match copy {
            Some(copy) => {
                *bytes = bytes.saturating_add(copy).saturating_add(expression::footprint(matched));
                if *bytes > budget::MAX_BUILT_BYTES {
                    return Err(Error::not_implemented(format!(
                        "$lookup with $unwind that makes more than {} bytes of documents for one document \
                         (here {} matches or more; servers stream the documents $unwind makes): match fewer \
                         documents, or $project the fields you need before the $lookup",
                        budget::MAX_BUILT_BYTES,
                        found.len()
                    )));
                }
            }
            None if context.engine == Engine::Slots => {
                let element = size::slots(Value::Document(stored));
                if bytes.saturating_add(element) > budget::SERVER_MEMORY_LIMIT {
                    return Err(Error::server(
                        codes::EXCEEDED_MEMORY_LIMIT,
                        format!(
                            "Used too much memory for a single array. Memory limit: {} bytes. The array contains {} \
                             elements and is of size {} bytes. The element being added has size {element} bytes.",
                            budget::SERVER_MEMORY_LIMIT,
                            found.len() - 1,
                            *bytes
                        ),
                    ));
                }
                *bytes += element;
            }
            None => {
                *bytes = bytes.saturating_add(size::bson_document(stored));
                if *bytes > budget::SERVER_MEMORY_LIMIT {
                    return Err(Error::server(
                        4568,
                        format!(
                            "Total size of documents in {} matching pipeline's $lookup stage exceeds {} bytes",
                            self.from,
                            budget::SERVER_MEMORY_LIMIT
                        ),
                    ));
                }
            }
        }
        Ok(())
    }

    /// The filter the server builds for a document (`createMatchStageJoinObj`): `$eq` of the one
    /// value at `localField`, `$in` of several, or a `$or` of `$eq` when one is a regular
    /// expression. No value is null.
    fn join_filter(&self, document: Doc<'_>) -> Document {
        let mut values = Vec::new();
        visit_all_values_at_path(Value::Document(document), &self.local_parts, self.options.version, &mut |value| {
            values.push(value.to_bson());
        });
        if values.is_empty() {
            values.push(Bson::Null);
        }
        let mut filter = Document::new();
        if values.len() == 1 {
            let value = values.pop().unwrap_or(Bson::Null);
            filter.insert(&self.foreign, doc! {"$eq": value});
        } else if values.iter().any(|value| matches!(value, Bson::RegularExpression(_))) {
            let branches: Vec<Bson> = values
                .into_iter()
                .map(|value| {
                    let mut branch = Document::new();
                    branch.insert(&self.foreign, doc! {"$eq": value});
                    Bson::Document(branch)
                })
                .collect();
            filter.insert("$or", branches);
        } else {
            filter.insert(&self.foreign, doc! {"$in": values});
        }
        filter
    }

    /// Runs the stage over one document: the document with its matches at `as`, or with the
    /// `$unwind` it took in, one document for each match (`unwindResult`).
    pub fn apply<'a>(
        &self,
        item: Item<'a>,
        catalog: &dyn Catalog,
        context: &Context,
        out: &mut Vec<Item<'a>>,
    ) -> Result<()> {
        let (matches, bytes) = self.matches(item.doc(), catalog, context)?;
        let Some(unwind) = &self.unwind else {
            let mut fields = item.into_fields();
            fields.set_nested(&self.as_parts, Some(Val::Bson(Bson::Array(matches))));
            // Stage after stage, what `$lookup` adds to a document adds up.
            if bytes > budget::CHECKED_GROWTH {
                super::within_document_bytes(&fields)?;
            }
            out.push(Item::Fields(fields));
            return Ok(());
        };
        if matches.is_empty() {
            if unwind.preserve {
                let mut fields = item.into_fields();
                // As if it had set an empty array and removed it: the documents on the way are
                // made.
                fields.set_nested(&self.as_parts, None);
                if let Some(index) = &unwind.index {
                    fields.set_nested(index, Some(Val::Bson(Bson::Null)));
                }
                out.push(Item::Fields(fields));
            }
            return Ok(());
        }
        let base = item.into_fields();
        for (position, found) in matches.into_iter().enumerate() {
            let mut fields = base.clone();
            fields.set_nested(&self.as_parts, Some(Val::Bson(found)));
            if let Some(index) = &unwind.index {
                fields.set_nested(index, Some(Val::Bson(Bson::Int64(i64::try_from(position).unwrap_or(i64::MAX)))));
            }
            out.push(Item::Fields(fields));
        }
        Ok(())
    }
}

/// The name of the collection in `from`, which must be a string (an object names a collection of
/// another database, which only some system collections may be).
fn from_name<'a>(value: Value<'a>) -> Result<&'a str> {
    match value {
        Value::String(name) => Ok(name),
        Value::Document(_) => Err(Error::not_implemented("$lookup from another database")),
        _ => Err(Error::failed_to_parse(format!(
            "$lookup 'from' field must be a string, but found {}",
            type_name(value.element_type())
        ))),
    }
}

/// The values at a path (`document_path_support::visitAllValuesAtPath`): arrays on the way are
/// read element by element (but not arrays in arrays), a numeric part after an array selects an
/// element, and an array at the end gives its elements.
fn visit_all_values_at_path<'a>(root: Value<'a>, path: &[String], version: Version, visit: &mut dyn FnMut(Value<'a>)) {
    let Value::Document(document) = root else { return };
    let Some(first) = path.first() else { return };
    let mut next = document.get(first);
    let mut index = 1;
    if index == path.len() {
        trailing(next, visit);
        return;
    }
    // Numeric parts select elements of arrays.
    while index < path.len() {
        let Some(Value::Array(items)) = next else { break };
        let Some(position) = array_position(&path[index], version) else { break };
        next = items.get(position);
        index += 1;
    }
    if index == path.len() {
        trailing(next, visit);
        return;
    }
    match next {
        Some(Value::Array(items)) => {
            for item in items.iter() {
                if let Value::Document(_) = item {
                    visit_all_values_at_path(item, &path[index..], version, visit);
                }
            }
        }
        Some(value @ Value::Document(_)) => visit_all_values_at_path(value, &path[index..], version, visit),
        _ => {}
    }
}

/// The value at the end of a path: an array gives its elements.
fn trailing<'a>(value: Option<Value<'a>>, visit: &mut dyn FnMut(Value<'a>)) {
    match value {
        Some(Value::Array(items)) => {
            for item in items.iter() {
                visit(item);
            }
        }
        Some(value) => visit(value),
        None => {}
    }
}

/// A path part read as a position in an array (`str::parseUnsignedBase10Integer`, which takes an
/// unsigned 32-bit number); MongoDB 8.0 also refuses leading zeros
/// (`FieldRef::isNumericPathComponentStrict`).
fn array_position(part: &str, version: Version) -> Option<usize> {
    if part.is_empty() || !part.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    if version >= Version::V8_0 && part.len() > 1 && part.starts_with('0') {
        return None;
    }
    part.parse::<u32>().ok().map(|position| position as usize)
}
