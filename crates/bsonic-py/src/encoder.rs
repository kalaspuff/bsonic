//! Model instances to BSON, through [`DocumentPlan`]s, and what `save()` sends.
//!
//! Each field is written by its [`Kind`]: the value must be of the field's type (assignment
//! validated it, but a list can be appended to after), and it is stored as the type says
//! (api.md section 3.4). Fields are written in declaration order, the id first, and the entity of
//! a polymorphic model right after it. The keys of `dict` fields and of values of `Any` fields
//! must not be empty, start with `$` or contain `.`: MongoDB would read them as operators or paths.
//!
//! [`diff`] compares a document as encoded now with the document as it was read, and gives the
//! `$set` and `$unset` that turn one into the other: only what changed is sent.

use std::collections::HashMap;

use crate::once::Cache;
use crate::once::intern;
use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyBytes, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDict, PyFloat, PyFrozenSet, PyInt, PyIterator,
    PyList, PyModule, PySet, PyString, PyTuple,
};

use crate::codec::{At, Encoded, Encoder, MAX_DEPTH, MAX_READ_DEPTH, Segment, millis_of, python, refuse, type_name};
use crate::errors::{InvalidDocumentError, InvalidResponseError};
use crate::instance::{Builder, get_field};
use crate::plan::{DocumentPlan, Kind, Tag};
use crate::reader::{self, Element, Elements};
use crate::types::PyObjectId;

/// Refuses a key that MongoDB would read as an operator or a path, or that it cannot store.
pub(crate) fn check_key(key: &str) -> Encoded {
    if key.is_empty() {
        return Err(refuse("keys must not be empty"));
    }
    if key.starts_with('$') {
        return Err(refuse("keys must not start with '$' (MongoDB reads them as operators)"));
    }
    if key.contains('.') {
        return Err(refuse("keys must not contain '.' (MongoDB reads them as paths)"));
    }
    Ok(())
}

/// The class attribute that holds a model's plan.
static PLAN_ATTRIBUTE: Cache<Py<PyString>> = Cache::new();

/// The plan of a model instance's class, or `None` for a value that is not a model instance.
pub(crate) fn plan_of<'py>(value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, DocumentPlan>>> {
    let py = value.py();
    let name = PLAN_ATTRIBUTE.get_or_init(py, || PyString::intern(py, "__bsonic_plan__").unbind());
    match value.get_type().getattr(name.bind(py)) {
        Ok(plan) => Ok(plan.cast_into::<DocumentPlan>().ok()),
        Err(_) => Ok(None),
    }
}

/// Why an `int` in a `float` field is refused: a double would round it.
const INEXACT_FLOAT: &str = "the integer cannot be stored exactly as a float (a double holds every integer up to 2**53): store it as int or \
     Decimal, or pass a float";

fn expected(kind: &Kind, value: &Bound<'_, PyAny>) -> Box<crate::codec::EncodeError> {
    refuse(format!("expected {}, got {}", kind.describe(), type_name(value)))
}

fn is_int(value: &Bound<'_, PyAny>) -> bool {
    value.is_instance_of::<PyInt>() && !value.is_instance_of::<PyBool>()
}

impl<'py> Encoder<'py> {
    /// Reads bsonic's own slots of instances.
    fn slots(&mut self) -> Encoded<&Builder<'py>> {
        if self.builder.is_none() {
            self.builder = Some(Builder::new(self.py).map_err(python)?);
        }
        Ok(self.builder.as_ref().expect("set above"))
    }

    /// Writes `instance` as a document of `plan` (the plan of its class); `overrides` gives values
    /// to write in place of some fields' (by attribute name: the automatic fields of a write).
    pub(crate) fn instance(
        &mut self,
        plan: &Bound<'py, DocumentPlan>,
        instance: &Bound<'py, PyAny>,
        depth: usize,
        overrides: Option<&Bound<'py, PyDict>>,
    ) -> Encoded {
        if depth > MAX_DEPTH {
            return Err(refuse(format!("documents and arrays nest more than {MAX_DEPTH} levels deep")));
        }
        let py = self.py;
        let plan_ref = plan.get();
        let body = plan_ref.body().map_err(python)?;
        let start = self.buffer.len();
        self.buffer.extend_from_slice(&[0; 4]);
        let id_first = body.fields.first().is_some_and(|field| &*field.key == b"_id");
        if !id_first {
            self.entity(body)?;
        }
        for (position, field) in body.fields.iter().enumerate() {
            let name = field.name.bind(py);
            let value = match overrides.map(|overrides| overrides.get_item(name)).transpose().map_err(python)?.flatten()
            {
                Some(value) => Some(value),
                // A stored computed field: only the value the caller computed is written.
                None if matches!(field.missing, crate::plan::Missing::Computed) => None,
                None => get_field(instance, name).map_err(python)?,
            };
            // An empty slot: a field that a partial read left out (and that a write leaves alone).
            // `store_none=False`: a `None` writes no key (an `$unset` of a field that became `None`).
            if let Some(value) = value
                && !(field.omit_none && value.is_none())
            {
                let tracking = matches!(self.check, Some(crate::codec::Check::Paths(_)));
                if tracking {
                    self.path.push(String::from_utf8_lossy(&field.key).into_owned());
                }
                let tag_at = self.buffer.len();
                self.buffer.push(0);
                self.buffer.extend_from_slice(&field.key);
                self.buffer.push(0);
                let tag = self.typed(&field.kind, &value, depth).at(|| Segment::Key(field.label.clone()))?;
                self.buffer[tag_at] = tag;
                if tracking {
                    self.path.pop();
                }
                if let Some(chosen) = &field.chosen_by
                    && !value.is_none()
                    && self.pair_checked(&field.key, &body.fields[chosen.position].key)
                {
                    self.check_sibling(body, field, chosen, instance, overrides, &value)
                        .at(|| Segment::Key(field.label.clone()))?;
                }
            }
            if position == 0 && id_first {
                self.entity(body)?;
            }
        }
        // The extra values of an `extra="allow"` pydantic model.
        let mut allowed = None;
        if body.pydantic.as_ref().is_some_and(|pydantic| pydantic.extra_allow)
            && let Some(extra) = self.slots()?.get_slot(instance, intern!(py, "__pydantic_extra__")).map_err(python)?
            && !extra.is_none()
        {
            allowed = Some(extra.cast_into::<PyDict>().map_err(|_| refuse("__pydantic_extra__ must be a dict"))?);
        }
        if let Some(slot) = &body.extra_slot {
            // Never from the extra values, which a request sets (Body::private_extra).
            let kept = if body.private_extra() {
                self.slots()?.get_private(instance, slot.bind(py)).map_err(python)?
            } else {
                self.slots()?.get_slot(instance, slot.bind(py)).map_err(python)?
            };
            if let Some(kept) = kept
                && !kept.is_none()
            {
                let kept = kept.cast_into::<PyDict>().map_err(|_| refuse("undeclared keys must be a dict"))?;
                // Undeclared keys come from the stored document: they are written back as they
                // were, unless the application has set an extra value of the same key since.
                let strict = std::mem::replace(&mut self.strict, false);
                let result = self.extras(body, &kept, allowed.as_ref(), depth);
                self.strict = strict;
                result?;
            }
        }
        if let Some(allowed) = &allowed {
            // They may come from a request, so their keys are checked (the encoder is strict) as
            // a dict field's are, whatever their names.
            self.extras(body, allowed, None, depth)?;
        }
        self.buffer.push(0);
        self.patch_length(start)
    }

    /// Writes undeclared keys: those of `extra` but the keys that `skip` holds.
    fn extras(
        &mut self,
        body: &crate::plan::Body,
        extra: &Bound<'py, PyDict>,
        skip: Option<&Bound<'py, PyDict>>,
        depth: usize,
    ) -> Encoded {
        crate::codec::for_each_item(extra, self.types, |key, value| {
            let text = key.cast::<PyString>().map_err(|_| refuse("undeclared keys must be str"))?;
            let text = text.to_str().map_err(python)?;
            if let Some(skip) = skip
                && skip.contains(&key).map_err(python)?
            {
                return Ok(());
            }
            if body.by_key.contains_key(text.as_bytes())
                || body.entity.as_ref().is_some_and(|(entity, _)| **entity == *text.as_bytes())
            {
                return Err(refuse(format!("the undeclared key {text:?} is a field's stored name")));
            }
            self.element(&key, &value, depth)
        })
    }

    fn entity(&mut self, body: &crate::plan::Body) -> Encoded {
        if let Some((key, value)) = &body.entity {
            let tag_at = self.buffer.len();
            self.buffer.push(0);
            self.buffer.extend_from_slice(key);
            self.buffer.push(0);
            let tag = self.value(value.bind(self.py), 1)?;
            self.buffer[tag_at] = tag;
        }
        Ok(())
    }

    /// Writes a value stored as `tag`: a string, an integer or a boolean.
    fn tag(&mut self, tag: &Tag) -> u8 {
        match tag {
            Tag::Str(text) => {
                self.cstring_or_string(text);
                reader::STRING
            }
            Tag::Int(number) => match i32::try_from(*number) {
                Ok(small) => {
                    self.buffer.extend_from_slice(&small.to_le_bytes());
                    reader::INT32
                }
                Err(_) => {
                    self.buffer.extend_from_slice(&number.to_le_bytes());
                    reader::INT64
                }
            },
            Tag::Bool(flag) => {
                self.buffer.push(u8::from(*flag));
                reader::BOOLEAN
            }
        }
    }

    /// Writes the elements of an array, each as `kind`.
    fn typed_array(&mut self, items: impl Iterator<Item = Bound<'py, PyAny>>, kind: &Kind, depth: usize) -> Encoded {
        if depth > MAX_DEPTH {
            return Err(refuse(format!("documents and arrays nest more than {MAX_DEPTH} levels deep")));
        }
        let start = self.buffer.len();
        self.buffer.extend_from_slice(&[0; 4]);
        let tracking = matches!(self.check, Some(crate::codec::Check::Paths(_)));
        if tracking {
            self.path.push(crate::codec::ELEMENTS.to_owned());
        }
        for (index, item) in items.enumerate() {
            let tag_at = self.buffer.len();
            self.buffer.push(0);
            write_index(&mut self.buffer, index);
            self.buffer.push(0);
            let tag = self.typed(kind, &item, depth).at(|| Segment::Index(index))?;
            self.buffer[tag_at] = tag;
        }
        if tracking {
            self.path.pop();
        }
        self.buffer.push(0);
        self.patch_length(start)
    }

    /// Writes a set as an array without duplicates, sorted (by value when they compare, else by
    /// their BSON), so that one set is always stored the same way.
    fn typed_set(&mut self, value: &Bound<'py, PyAny>, kind: &Kind, depth: usize) -> Encoded {
        let py = self.py;
        let sorted = py.import(intern!(py, "builtins")).and_then(|builtins| builtins.getattr(intern!(py, "sorted")));
        let sorted = sorted.map_err(python)?;
        match sorted.call1((value,)) {
            Ok(items) => {
                let items = items.cast_into::<PyList>().map_err(|error| python(error.into()))?;
                self.typed_array(items.iter(), kind, depth)
            }
            Err(error) if error.is_instance_of::<PyTypeError>(py) => {
                let mut encoded = Vec::new();
                let tracking = matches!(self.check, Some(crate::codec::Check::Paths(_)));
                if tracking {
                    self.path.push(crate::codec::ELEMENTS.to_owned());
                }
                for item in value.try_iter().map_err(python)? {
                    let item = item.map_err(python)?;
                    let start = self.buffer.len();
                    let tag = self.typed(kind, &item, depth + 1)?;
                    encoded.push((tag, self.buffer.split_off(start)));
                }
                if tracking {
                    self.path.pop();
                }
                encoded.sort_unstable();
                encoded.dedup();
                let start = self.buffer.len();
                self.buffer.extend_from_slice(&[0; 4]);
                for (index, (tag, bytes)) in encoded.into_iter().enumerate() {
                    self.buffer.push(tag);
                    write_index(&mut self.buffer, index);
                    self.buffer.push(0);
                    self.buffer.extend_from_slice(&bytes);
                }
                self.buffer.push(0);
                self.patch_length(start)
            }
            Err(error) => Err(python(error)),
        }
    }

    /// Writes a dict field: a document whose values are `kind`, with strict keys.
    fn typed_dict(&mut self, value: &Bound<'py, PyAny>, kind: &Kind, depth: usize) -> Encoded {
        if depth > MAX_DEPTH {
            return Err(refuse(format!("documents and arrays nest more than {MAX_DEPTH} levels deep")));
        }
        let start = self.buffer.len();
        self.buffer.extend_from_slice(&[0; 4]);
        let write = |encoder: &mut Self, key: &Bound<'py, PyAny>, item: &Bound<'py, PyAny>| -> Encoded {
            let Ok(text) = key.cast::<PyString>() else {
                return Err(refuse(format!("dict keys must be str, got {}", type_name(key))));
            };
            let text = text.to_str().map_err(python)?;
            if text.as_bytes().contains(&0) {
                return Err(refuse("keys must not contain NUL characters"));
            }
            if encoder.strict {
                check_key(text)?;
            }
            let tag_at = encoder.buffer.len();
            encoder.buffer.push(0);
            encoder.buffer.extend_from_slice(text.as_bytes());
            encoder.buffer.push(0);
            let tracking = matches!(encoder.check, Some(crate::codec::Check::Paths(_)));
            if tracking {
                encoder.path.push(text.to_owned());
            }
            let tag = encoder.typed(kind, item, depth).at(|| Segment::Masked);
            if tracking {
                encoder.path.pop();
            }
            encoder.buffer[tag_at] = tag?;
            Ok(())
        };
        if let Ok(dict) = value.cast::<PyDict>() {
            let types = self.types;
            crate::codec::for_each_item(dict, types, |key, item| write(self, &key, &item))?;
        } else {
            let items = value.call_method0(intern!(self.py, "items")).map_err(python)?;
            for pair in items.try_iter().map_err(python)? {
                let (key, item): (Bound<'py, PyAny>, Bound<'py, PyAny>) =
                    pair.and_then(|pair| pair.extract()).map_err(python)?;
                write(self, &key, &item)?;
            }
        }
        self.buffer.push(0);
        self.patch_length(start)
    }

    /// Writes `value` as `kind` says, and returns its BSON type.
    pub(crate) fn typed(&mut self, kind: &Kind, value: &Bound<'py, PyAny>, depth: usize) -> Encoded<u8> {
        let py = self.py;
        let types = self.types;
        match kind {
            Kind::Any => self.value(value, depth),
            Kind::Str => match value.cast::<PyString>() {
                Ok(text) => {
                    self.string(text)?;
                    Ok(reader::STRING)
                }
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Int if is_int(value) => self.int(value),
            Kind::Float => {
                if let Ok(float) = value.cast::<PyFloat>() {
                    self.buffer.extend_from_slice(&float.value().to_le_bytes());
                    Ok(reader::DOUBLE)
                } else if is_int(value) {
                    let number: f64 = value.extract().map_err(python)?;
                    // Python compares an int and a float exactly: beyond 2**53, a double holds only
                    // some integers, and the others are refused rather than rounded.
                    if !value.eq(PyFloat::new(py, number)).map_err(python)? {
                        return Err(refuse(INEXACT_FLOAT));
                    }
                    self.buffer.extend_from_slice(&number.to_le_bytes());
                    Ok(reader::DOUBLE)
                } else {
                    Err(expected(kind, value))
                }
            }
            Kind::Decimal => {
                if value.is_instance(types.decimal.bind(py)).map_err(python)? {
                    self.decimal(value)
                } else if is_int(value) {
                    let decimal = types.decimal.bind(py).call1((value,)).map_err(python)?;
                    self.decimal(&decimal)
                } else {
                    Err(expected(kind, value))
                }
            }
            Kind::Bool => match value.cast::<PyBool>() {
                Ok(flag) => {
                    self.buffer.push(u8::from(flag.is_true()));
                    Ok(reader::BOOLEAN)
                }
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Bytes => match value.cast::<PyBytes>() {
                Ok(bytes) => self.binary(bytes.as_bytes(), 0),
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Binary if value.is_instance(types.binary.bind(py)).map_err(python)? => {
                let data = value.getattr(intern!(py, "data")).map_err(python)?;
                let data = data.cast::<PyBytes>().map_err(|_| refuse("Binary.data must be bytes"))?;
                let subtype = value
                    .getattr(intern!(py, "subtype"))
                    .and_then(|subtype| subtype.extract::<u8>())
                    .map_err(|_| refuse("Binary.subtype must be an int from 0 to 255"))?;
                self.binary(data.as_bytes(), subtype)
            }
            Kind::DateTime if value.is_instance_of::<PyDateTime>() => self.datetime(value),
            Kind::Date if value.is_instance_of::<PyDate>() && !value.is_instance_of::<PyDateTime>() => {
                let date = value.cast::<PyDate>().map_err(|error| python(error.into()))?;
                let days = bsonic_core::datetime::days_from_civil(
                    i64::from(date.get_year()),
                    u32::from(date.get_month()),
                    u32::from(date.get_day()),
                );
                self.buffer.extend_from_slice(&(days * 86_400_000).to_le_bytes());
                Ok(reader::DATETIME)
            }
            Kind::TimeDelta => match value.cast::<PyDelta>() {
                Ok(delta) => {
                    let millis = millis_of(delta);
                    self.buffer.extend_from_slice(&millis.to_le_bytes());
                    Ok(reader::INT64)
                }
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Uuid if value.is_instance(types.uuid.bind(py)).map_err(python)? => {
                let bytes = value.getattr(intern!(py, "bytes")).map_err(python)?;
                let bytes = bytes.cast::<PyBytes>().map_err(|error| python(error.into()))?;
                self.binary(bytes.as_bytes(), 4)
            }
            Kind::ObjectId => match value.cast::<PyObjectId>() {
                Ok(id) => {
                    self.buffer.extend_from_slice(&id.get().bytes);
                    Ok(reader::OBJECT_ID)
                }
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Enum(choices) => {
                let member_of = match &choices.class {
                    Some(class) => value.is_instance(class.bind(py)).map_err(python)?,
                    None => false,
                };
                if !member_of {
                    return Err(expected(kind, value));
                }
                let stored = value.getattr(intern!(py, "value")).map_err(python)?;
                match Tag::of(&stored).map_err(python)? {
                    Some(tag) if choices.by_tag.contains_key(&tag) => Ok(self.tag(&tag)),
                    _ => Err(refuse(format!("{} has a member whose value cannot be stored", choices.name))),
                }
            }
            Kind::Literal(choices) => match literal_tag(py, value).map_err(python)? {
                Some(tag) if choices.by_tag.contains_key(&tag) => Ok(self.tag(&tag)),
                _ => Err(refuse(format!("expected one of {}", choices.name))),
            },
            Kind::List(inner) | Kind::Tuple(inner) => {
                if let Ok(list) = value.cast::<PyList>() {
                    self.typed_array(list.iter(), inner, depth + 1)?;
                } else if let Ok(tuple) = value.cast::<PyTuple>() {
                    self.typed_array(tuple.iter(), inner, depth + 1)?;
                } else {
                    return Err(expected(kind, value));
                }
                Ok(reader::ARRAY)
            }
            Kind::Set(inner) | Kind::FrozenSet(inner) => {
                if !value.is_instance_of::<PySet>() && !value.is_instance_of::<PyFrozenSet>() {
                    return Err(expected(kind, value));
                }
                self.typed_set(value, inner, depth + 1)?;
                Ok(reader::ARRAY)
            }
            Kind::Dict(inner) => {
                if !value.is_instance_of::<PyDict>() && !value.is_instance(types.mapping.bind(py)).map_err(python)? {
                    return Err(expected(kind, value));
                }
                self.typed_dict(value, inner, depth + 1)?;
                Ok(reader::DOCUMENT)
            }
            Kind::Document(plan) => {
                let plan = plan.bind(py);
                let class = plan.get().cls.bind(py);
                if value.get_type().is(class) {
                    self.instance(plan, value, depth + 1, None)?;
                } else if value.is_instance(class).map_err(python)? {
                    let own = plan_of(value).map_err(python)?.ok_or_else(|| expected(kind, value))?;
                    self.instance(&own, value, depth + 1, None)?;
                } else {
                    return Err(expected(kind, value));
                }
                Ok(reader::DOCUMENT)
            }
            Kind::Optional(inner) => {
                if value.is_none() {
                    Ok(reader::NULL)
                } else {
                    self.typed(inner, value, depth)
                }
            }
            Kind::Union(union) => {
                // Each type its own member first (an int is an `int` member's, not a `float`'s).
                for strict in [true, false] {
                    for member in &union.members {
                        if accepts(py, member, value, strict).map_err(python)? {
                            return self.typed(member, value, depth);
                        }
                    }
                }
                if let Some(codec) = union.members.iter().find(|member| matches!(member, Kind::Codec(_))) {
                    return self.typed(codec, value, depth);
                }
                Err(expected(kind, value))
            }
            Kind::Tagged(tagged) => {
                let Some(own) = plan_of(value).map_err(python)? else {
                    return Err(expected(kind, value));
                };
                if !tagged.plans.values().any(|plan| plan.bind(py).is(&own)) {
                    return Err(expected(kind, value));
                }
                let start = self.buffer.len();
                self.instance(&own, value, depth + 1, None)?;
                if let Some(choose) = &tagged.choose
                    && self.check.as_ref().is_some_and(|check| check.covers(&self.path))
                {
                    self.check_chosen(tagged, choose.bind(py), &own, start, depth + 1)?;
                }
                Ok(reader::DOCUMENT)
            }
            Kind::Codec(codec) => {
                if let Some(shown) = &codec.refuses_none
                    && value.is_none()
                {
                    return Err(refuse(format!(
                        "got None, which {shown} does not allow: declare {shown} | None to store None as null"
                    )));
                }
                let stored = codec
                    .codec
                    .bind(py)
                    .call_method1(intern!(py, "encode"), (value,))
                    .map_err(crate::codec::codec_raised)?;
                self.typed(&codec.inner, &stored, depth)
            }
            Kind::Ref(reference) => match value.cast::<crate::reference::PyReference>() {
                Ok(found) if refers_to(found.get(), reference, py).map_err(python)? => {
                    self.reference_id(reference, found.get(), depth)
                }
                Ok(found) => {
                    let model =
                        found.get().model.bind(py).name().map_or_else(|_| "?".to_owned(), |name| name.to_string());
                    Err(refuse(format!("expected {}, got Ref[{model}]", kind.describe())))
                }
                Err(_) => Err(expected(kind, value)),
            },
            Kind::Refs(references) => {
                let Ok(found) = value.cast::<crate::reference::PyReference>() else {
                    return Err(expected(kind, value));
                };
                let mut chosen = None;
                for (name, reference) in &references.members {
                    if refers_to(found.get(), reference, py).map_err(python)? {
                        chosen = Some((name, reference));
                        break;
                    }
                }
                let Some((name, reference)) = chosen else {
                    let model =
                        found.get().model.bind(py).name().map_or_else(|_| "?".to_owned(), |name| name.to_string());
                    return Err(refuse(format!("expected {}, got Ref[{model}]", kind.describe())));
                };
                // `{"model": name, "id": id}`, in that order.
                let start = self.buffer.len();
                self.buffer.extend_from_slice(&[0; 4]);
                self.buffer.push(reader::STRING);
                self.buffer.extend_from_slice(b"model\0");
                self.buffer.extend_from_slice(&(name.len() as i32 + 1).to_le_bytes());
                self.buffer.extend_from_slice(name);
                self.buffer.push(0);
                let tag_at = self.buffer.len();
                self.buffer.push(0);
                self.buffer.extend_from_slice(b"id\0");
                self.buffer[tag_at] = self.reference_id(reference, found.get(), depth)?;
                self.buffer.push(0);
                self.patch_length(start)?;
                Ok(reader::DOCUMENT)
            }
            _ => Err(expected(kind, value)),
        }
    }

    /// Writes the id of `found`, a reference to a document of `reference.model`, and returns its BSON type.
    fn reference_id(
        &mut self,
        reference: &crate::plan::Reference,
        found: &crate::reference::PyReference,
        depth: usize,
    ) -> Encoded<u8> {
        match &found.id {
            crate::reference::Id::ObjectId(bytes) if matches!(reference.inner, Kind::ObjectId) => {
                self.buffer.extend_from_slice(bytes);
                Ok(reader::OBJECT_ID)
            }
            id => self.typed(&reference.inner, &id.object(self.py).map_err(python)?, depth),
        }
    }
}

impl<'py> Encoder<'py> {
    /// Whether a write checks the union stored as `key` against the field stored as `sibling`
    /// that chooses its member (both in the document being encoded): it stores either.
    fn pair_checked(&self, key: &[u8], sibling: &[u8]) -> bool {
        match &self.check {
            None => false,
            Some(crate::codec::Check::All) => true,
            Some(check) => [key, sibling].iter().any(|key| {
                let mut path = self.path.clone();
                path.push(String::from_utf8_lossy(key).into_owned());
                check.covers(&path)
            }),
        }
    }

    /// Refuses a member of a union (`value`, in `field`) other than the one that the field of the
    /// same document which chooses it (`field(chosen_by=...)`) names: the document would read back
    /// as that member.
    fn check_sibling(
        &mut self,
        body: &crate::plan::Body,
        field: &crate::plan::Field,
        chosen: &crate::plan::ChosenBy,
        instance: &Bound<'py, PyAny>,
        overrides: Option<&Bound<'py, PyDict>>,
        value: &Bound<'py, PyAny>,
    ) -> Encoded {
        let py = self.py;
        let Some(tagged) = field.kind.chosen_by_sibling() else {
            return Ok(());
        };
        let sibling = &body.fields[chosen.position];
        let name = sibling.name.bind(py);
        let found = match overrides.map(|overrides| overrides.get_item(name)).transpose().map_err(python)?.flatten() {
            Some(found) => Some(found),
            None => get_field(instance, name).map_err(python)?,
        };
        let Some(found) = found else {
            return Ok(()); // a field that a partial read left out, which the write leaves as stored
        };
        let class = |plan: &Bound<'py, DocumentPlan>| {
            plan.get().cls.bind(py).name().map_or_else(|_| "?".to_owned(), |name| name.to_string())
        };
        // The value of the field that chooses may be data (a free `str` from a request): messages
        // name the field and the value's type, never the value.
        let Some(own) = plan_of(value).map_err(python)? else {
            return Ok(()); // refused already, as a value of another type
        };
        match literal_tag(py, &found).map_err(python)?.and_then(|tag| tagged.plans.get(&tag)) {
            Some(plan) if plan.bind(py).is(&own) => Ok(()),
            Some(plan) => {
                let (chosen, given) = (class(plan.bind(py)), class(&own));
                let mut values: Vec<String> = tagged
                    .plans
                    .iter()
                    .filter(|(_, plan)| plan.bind(py).is(&own))
                    .map(|(tag, _)| tag.shown())
                    .collect();
                values.sort();
                Err(refuse(format!(
                    "a {given}, but {} chooses {chosen}: it would read back as {chosen}; set {} to {}, or {} to a \
                     {chosen}",
                    sibling.label,
                    sibling.label,
                    values.join(" or "),
                    field.label
                )))
            }
            None => Err(refuse(format!(
                "{} is {} that chooses no member of {}",
                sibling.label,
                crate::codec::described(&found),
                tagged.name
            ))),
        }
    }

    /// Refuses a member of a union told apart by a function (`Discriminator(function)`) whose
    /// document, just written at `start`, the function would read back as another member, or as
    /// none: it is called with the document as a read gives it (a dict of the stored names and
    /// values), so what is written reads back as the member written.
    fn check_chosen(
        &mut self,
        tagged: &crate::plan::Tagged,
        choose: &Bound<'py, PyAny>,
        own: &Bound<'py, DocumentPlan>,
        start: usize,
        depth: usize,
    ) -> Encoded {
        let py = self.py;
        let class = |plan: &Bound<'py, DocumentPlan>| {
            plan.get().cls.bind(py).name().map_or_else(|_| "?".to_owned(), |name| name.to_string())
        };
        if self.decoder.is_none() {
            self.decoder = Some(crate::decoder::Decoder::new(py).map_err(python)?);
        }
        let decoder = self.decoder.as_mut().expect("set above");
        let Some(stored) = decoder.stored(&self.buffer[start..], depth).map_err(python)? else {
            return Ok(()); // what has no Python form fails the read anyway, naming the value
        };
        let chosen = match choose.call1((stored,)) {
            Ok(chosen) => chosen,
            // As on reads: any `Exception` but `MemoryError` is a document the function cannot read.
            Err(error)
                if error.is_instance_of::<pyo3::exceptions::PyException>(py)
                    && !error.is_instance_of::<pyo3::exceptions::PyMemoryError>(py) =>
            {
                // Its text may quote the document: the exception is the error's `__cause__`.
                let kind =
                    error.get_type(py).qualname().map_or_else(|_| "an exception".to_owned(), |name| name.to_string());
                return Err(crate::codec::refuse_because(
                    format!(
                        "the discriminator function of {} cannot read the document this {} is stored as: it raised \
                         {kind}",
                        tagged.name,
                        class(own)
                    ),
                    error,
                ));
            }
            Err(error) => return Err(python(error)),
        };
        match Tag::of(&chosen).map_err(python)?.and_then(|found| tagged.plans.get(&found)) {
            Some(plan) if plan.bind(py).is(own) => Ok(()),
            Some(plan) => {
                let other = class(plan.bind(py));
                Err(refuse(format!(
                    "the discriminator function of {} gives the tag of {other} for the document this {} is stored \
                     as: it would read back as {other}; have the function tell apart every document the members store",
                    tagged.name,
                    class(own)
                )))
            }
            None => Err(refuse(format!(
                "the discriminator function of {} gives {}, a tag that {} does not declare, for the document this {} is \
                 stored as: it would not read back; have the function tell apart every document the members store",
                tagged.name,
                crate::codec::described(&chosen),
                tagged.name,
                class(own)
            ))),
        }
    }
}

/// The tag a `Literal` field stores `value` as: a str, int or bool is its own, and an enum member
/// stands for its value (`Literal[Color.RED]` holds the member, and stores `"red"`).
pub(crate) fn literal_tag(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Option<Tag>> {
    if let Some(tag) = Tag::of(value)? {
        return Ok(Some(tag));
    }
    if value.is_instance(crate::codec::types(py)?.enumeration.bind(py))? {
        return Tag::of(&value.getattr(intern!(py, "value"))?);
    }
    Ok(None)
}

/// Whether a union's member takes `value`: `strict` takes only its own type (an int is not a
/// float's), else ints are taken by floats and decimals too.
fn accepts(py: Python<'_>, kind: &Kind, value: &Bound<'_, PyAny>, strict: bool) -> PyResult<bool> {
    let types = crate::codec::types(py)?;
    Ok(match kind {
        Kind::Any => !strict,
        Kind::Str => value.is_instance_of::<PyString>(),
        Kind::Int => is_int(value),
        Kind::TimeDelta => value.is_instance_of::<PyDelta>(),
        Kind::Float => value.is_instance_of::<PyFloat>() || (!strict && is_int(value)),
        Kind::Decimal => value.is_instance(types.decimal.bind(py))? || (!strict && is_int(value)),
        Kind::Bool => value.is_instance_of::<PyBool>(),
        Kind::Bytes => value.is_instance_of::<PyBytes>(),
        Kind::Binary => value.is_instance(types.binary.bind(py))?,
        Kind::DateTime => value.is_instance_of::<PyDateTime>(),
        Kind::Date => value.is_instance_of::<PyDate>() && !value.is_instance_of::<PyDateTime>(),
        Kind::Uuid => value.is_instance(types.uuid.bind(py))?,
        Kind::ObjectId => value.is_instance_of::<PyObjectId>(),
        Kind::Enum(choices) => match &choices.class {
            Some(class) => value.is_instance(class.bind(py))?,
            None => false,
        },
        Kind::Literal(choices) => literal_tag(py, value)?.is_some_and(|tag| choices.by_tag.contains_key(&tag)),
        Kind::List(_) | Kind::Tuple(_) => value.is_instance_of::<PyList>() || value.is_instance_of::<PyTuple>(),
        Kind::Set(_) | Kind::FrozenSet(_) => value.is_instance_of::<PySet>() || value.is_instance_of::<PyFrozenSet>(),
        Kind::Dict(_) => value.is_instance_of::<PyDict>() || value.is_instance(types.mapping.bind(py))?,
        Kind::Document(plan) => value.is_instance(plan.get().cls.bind(py))?,
        Kind::Tagged(tagged) => match plan_of(value)? {
            Some(own) => tagged.plans.values().any(|plan| plan.bind(py).is(&own)),
            None => false,
        },
        Kind::Optional(inner) => value.is_none() || accepts(py, inner, value, strict)?,
        Kind::Union(union) => {
            let mut any = false;
            for member in &union.members {
                if accepts(py, member, value, strict)? {
                    any = true;
                    break;
                }
            }
            any
        }
        Kind::Codec(_) => false,
        Kind::Ref(reference) => match value.cast::<crate::reference::PyReference>() {
            Ok(found) => refers_to(found.get(), reference, py)?,
            Err(_) => false,
        },
        Kind::Refs(references) => match value.cast::<crate::reference::PyReference>() {
            Ok(found) => {
                let mut any = false;
                for (_, reference) in &references.members {
                    if refers_to(found.get(), reference, py)? {
                        any = true;
                        break;
                    }
                }
                any
            }
            Err(_) => false,
        },
    })
}

/// Whether `found` refers to a document of the model `reference` declares (or of a subclass of it).
fn refers_to(
    found: &crate::reference::PyReference,
    reference: &crate::plan::Reference,
    py: Python<'_>,
) -> PyResult<bool> {
    let model = found.model.bind(py);
    let target = reference.model.bind(py);
    Ok(model.is(target) || model.is_subclass(target)?)
}

/// Writes the decimal digits of an array index (the keys of BSON arrays).
fn write_index(buffer: &mut Vec<u8>, index: usize) {
    let mut digits = [0u8; 20];
    let mut position = digits.len();
    let mut rest = index;
    loop {
        position -= 1;
        digits[position] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    buffer.extend_from_slice(&digits[position..]);
}

// ---- RawDocument ----------------------------------------------------------------------------

/// One BSON document, as bytes: encoded once (by a model's plan), and written as it is wherever
/// a document or a value goes (a filter, an update, an insert). It is a read-only mapping too,
/// which decodes one value at a time as it is read (`Query.raw()` returns them).
#[pyclass(name = "RawDocument", module = "bsonic", frozen)]
pub struct PyRawDocument {
    bytes: Vec<u8>,
    /// At most how many levels below its root its documents and arrays nest, where that is known
    /// without walking it (`None`: it is walked where the depth matters, as a value of a write).
    levels: Option<usize>,
}

impl PyRawDocument {
    /// A raw document of bytes that are known to be one valid document, of a depth not known.
    pub(crate) fn of(bytes: Vec<u8>) -> Self {
        Self { bytes, levels: None }
    }

    /// A raw document of bytes that are known to be one valid document, nesting at most `levels`
    /// levels below its root (`None`: not known).
    pub(crate) fn of_depth(bytes: Vec<u8>, levels: Option<usize>) -> Self {
        Self { bytes, levels }
    }

    /// At most how many levels below its root it nests, where that is known (see [`Self::of_depth`]).
    pub(crate) fn levels(&self) -> Option<usize> {
        self.levels
    }

    /// The document's bytes.
    pub(crate) fn as_bytes(&self) -> &[u8] {
        &self.bytes
    }

    /// The document, checked as it is read (a raw document of a read is not checked when built).
    fn document(&self) -> PyResult<&bsonic_core::bson::RawDocument> {
        bsonic_core::bson::RawDocument::from_bytes(&self.bytes).map_err(invalid_response)
    }

    /// The decoded value of `key`, or `None` when the document has no such key (or `key` is no str).
    fn lookup<'py>(&self, py: Python<'py>, key: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let Ok(name) = key.cast::<PyString>() else { return Ok(None) };
        match self.document()?.get(name.to_str()?).map_err(invalid_response)? {
            Some(value) => crate::codec::decode_value(py, value).map(Some),
            None => Ok(None),
        }
    }

    /// The keys, in their stored order, each once: a key that repeats is the mapping's key of
    /// its first value, as `get()` reads it.
    fn key_list<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let list = PyList::empty(py);
        let mut seen = std::collections::HashSet::new();
        for element in self.document()? {
            let (key, _) = element.map_err(invalid_response)?;
            if seen.insert(key.as_str()) {
                list.append(key.as_str())?;
            }
        }
        Ok(list)
    }

    /// The mapping as a dict, in one pass: each key with its first value, as `get()` reads it
    /// (`decode()` keeps the last value of a key that repeats, as the dicts of reads do).
    fn first_values<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let dict = PyDict::new(py);
        for element in self.document()? {
            let (key, value) = element.map_err(invalid_response)?;
            let key = PyString::new(py, key.as_str());
            if !dict.contains(&key)? {
                dict.set_item(key, crate::codec::decode_value(py, value)?)?;
            }
        }
        Ok(dict)
    }

    /// The document's bytes, with a new ObjectId as `_id` first when `add_id` and it has none.
    pub(crate) fn with_id(&self, add_id: bool) -> Vec<u8> {
        if !add_id || matches!(reader::find(&self.bytes, b"_id"), Ok(Some(_))) {
            return self.bytes.clone();
        }
        let mut bytes = Vec::with_capacity(self.bytes.len() + 17);
        bytes.extend_from_slice(&[0; 4]);
        bytes.push(reader::OBJECT_ID);
        bytes.extend_from_slice(b"_id\0");
        bytes.extend_from_slice(&bsonic_core::oid::generate());
        bytes.extend_from_slice(&self.bytes[4..]);
        let length = bytes.len() as i32;
        bytes[..4].copy_from_slice(&length.to_le_bytes());
        bytes
    }
}

#[pymethods]
impl PyRawDocument {
    /// A raw document of `data`, which must be one valid BSON document that nests documents and
    /// arrays no more than a server reads (200 levels below its root).
    #[new]
    fn new(data: &[u8]) -> PyResult<Self> {
        let invalid = |error: reader::Invalid| InvalidDocumentError::new_err(format!("invalid BSON: {error}"));
        reader::check_document(data).map_err(invalid)?;
        // Every embedded document is walked too, without recursion: a document nested deeper
        // than any server reads would only overflow the stack of what reads it later.
        let levels = reader::depth(data, MAX_READ_DEPTH).map_err(invalid)?;
        if levels > MAX_READ_DEPTH {
            return Err(InvalidDocumentError::new_err(format!(
                "documents and arrays nest more than {MAX_READ_DEPTH} levels deep (a server refuses them)"
            )));
        }
        Ok(Self { bytes: data.to_vec(), levels: Some(levels) })
    }

    /// The document's bytes.
    fn __bytes__<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.bytes)
    }

    /// The size of the document, in bytes.
    #[getter]
    fn nbytes(&self) -> usize {
        self.bytes.len()
    }

    /// The document as a dict.
    fn decode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        crate::codec::decode_document(py, self.document()?)
    }

    /// The value of `key`, decoded (`KeyError` when the document has no such key).
    fn __getitem__<'py>(&self, py: Python<'py>, key: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        match self.lookup(py, key)? {
            Some(value) => Ok(value),
            None => Err(PyKeyError::new_err(key.clone().unbind())),
        }
    }

    /// The value of `key`, decoded, or `default`.
    #[pyo3(signature = (key, default = None, /))]
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: &Bound<'py, PyAny>,
        default: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        Ok(match self.lookup(py, key)? {
            Some(value) => value,
            None => default.unwrap_or_else(|| py.None().into_bound(py)),
        })
    }

    fn __contains__(&self, key: &Bound<'_, PyAny>) -> PyResult<bool> {
        let Ok(key) = key.cast::<PyString>() else { return Ok(false) };
        Ok(self.document()?.get(key.to_str()?).map_err(invalid_response)?.is_some())
    }

    /// The number of keys.
    fn __len__(&self) -> PyResult<usize> {
        let mut seen = std::collections::HashSet::new();
        for element in self.document()? {
            let (key, _) = element.map_err(invalid_response)?;
            seen.insert(key.as_str());
        }
        Ok(seen.len())
    }

    /// The keys, in their stored order.
    fn __iter__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyIterator>> {
        self.key_list(py)?.try_iter()
    }

    /// The keys, as a view of the mapping.
    fn keys<'py>(slf: &Bound<'py, Self>) -> PyResult<Bound<'py, PyAny>> {
        view(slf, intern!(slf.py(), "KeysView"))
    }

    /// The decoded values, in one pass over the document (a key that repeats gives its first).
    fn values<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.first_values(py)?.call_method0(intern!(py, "values"))
    }

    /// The keys and decoded values, in one pass over the document (a key that repeats gives its
    /// first value): a view of the mapping would look each key up from the document's start.
    fn items<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.first_values(py)?.call_method0(intern!(py, "items"))
    }

    fn __eq__(&self, other: &Bound<'_, PyAny>) -> bool {
        other.cast::<PyRawDocument>().is_ok_and(|other| other.get().bytes == self.bytes)
    }

    fn __hash__(&self) -> u64 {
        use std::hash::{Hash, Hasher};
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        self.bytes.hash(&mut hasher);
        hasher.finish()
    }

    fn __repr__(&self) -> String {
        format!("<bsonic.RawDocument of {} bytes>", self.bytes.len())
    }
}

/// The error of a raw document whose bytes are not valid BSON (one a server sent).
fn invalid_response(error: bsonic_core::bson::error::Error) -> PyErr {
    InvalidResponseError::new_err(format!("invalid BSON: {error}"))
}

/// A view of `collections.abc` (`KeysView`, ...) over a raw document.
fn view<'py>(document: &Bound<'py, PyRawDocument>, name: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyAny>> {
    static ABC: Cache<Py<PyModule>> = Cache::new();
    let py = document.py();
    let module = ABC.get_or_try_init(py, || py.import("collections.abc").map(Bound::unbind))?;
    module.bind(py).getattr(name)?.call1((document,))
}

// ---- values of filters and updates ----------------------------------------------------------

/// The kind of a field's values, kept to encode the values that filters and updates compare and
/// write exactly as the field stores them (api.md section 4.2): a filter on a `date` field
/// compares the stored datetime, an update of a `set` field writes the sorted array.
#[pyclass(name = "ValueKind", module = "bsonic._core", frozen)]
pub struct PyValueKind {
    pub(crate) kind: Kind,
}

#[pymethods]
impl PyValueKind {
    /// The kind that `spec` describes (the `kind` of a `TypeSpec` in `python/bsonic/_schema.py`).
    #[new]
    fn new(spec: &Bound<'_, PyAny>) -> PyResult<Self> {
        Ok(Self { kind: Kind::parse(spec)? })
    }

    /// Encodes `value` as the kind stores it, with keys checked; `what` names it in errors (a
    /// `str`, or an object whose `repr()` does, taken only when there is an error). `depth` is
    /// the level the value is stored at, as a write of a whole document counts it: `1` for a
    /// field of the document, one more for each document or array that holds it (an update of
    /// `address.city`, `2`), so that an update never stores what a write would refuse.
    ///
    /// Raises `InvalidDocumentError` (a `ValidationError`) for a value that is not of the kind,
    /// that holds a key MongoDB would read as an operator or a path, or that nests too deep.
    #[pyo3(signature = (value, what, depth = 1))]
    fn encode(&self, value: &Bound<'_, PyAny>, what: &Bound<'_, PyAny>, depth: usize) -> PyResult<PyEncodedValue> {
        self.encode_with(value, what, None, depth)
    }

    /// Encodes `value` as [`encode`](Self::encode) does, for an update that stores it (never for a
    /// filter, which compares with it): the discriminator functions of the unions in the value
    /// are checked against what it is stored as, as a write of an instance checks them.
    ///
    /// Raises `InvalidDocumentError` as `encode` does, and for a value that a discriminator
    /// function would read back as another member, or as none.
    #[pyo3(signature = (value, what, depth = 1))]
    fn encode_stored(
        &self,
        value: &Bound<'_, PyAny>,
        what: &Bound<'_, PyAny>,
        depth: usize,
    ) -> PyResult<PyEncodedValue> {
        self.encode_with(value, what, Some(crate::codec::Check::All), depth)
    }
}

impl PyValueKind {
    fn encode_with(
        &self,
        value: &Bound<'_, PyAny>,
        what: &Bound<'_, PyAny>,
        check: Option<crate::codec::Check>,
        depth: usize,
    ) -> PyResult<PyEncodedValue> {
        let py = value.py();
        let mut encoder = Encoder::new(py, true)?;
        encoder.check = check;
        match encoder.typed(&self.kind, value, depth.max(1)) {
            Ok(tag) => Ok(PyEncodedValue { tag, bytes: encoder.buffer }),
            Err(error) => {
                let name = match what.cast::<PyString>() {
                    Ok(text) => text.to_str()?.to_owned(),
                    Err(_) => what.repr()?.to_str()?.to_owned(),
                };
                Err(error.into_py(py, &name))
            }
        }
    }
}

/// One BSON value, encoded once by a [`PyValueKind`] and written as it is wherever a value goes
/// (a filter, an update, a pipeline).
#[pyclass(name = "EncodedValue", module = "bsonic._core", frozen)]
pub struct PyEncodedValue {
    tag: u8,
    bytes: Vec<u8>,
}

impl PyEncodedValue {
    /// The value's BSON type.
    pub(crate) fn tag(&self) -> u8 {
        self.tag
    }

    /// The value's bytes, without its type and key.
    pub(crate) fn as_bytes(&self) -> &[u8] {
        &self.bytes
    }

    /// The value as the document `{"v": value}`.
    fn wrapped(&self) -> Vec<u8> {
        let mut document = Vec::with_capacity(self.bytes.len() + 8);
        document.extend_from_slice(&[0; 4]);
        document.push(self.tag);
        document.extend_from_slice(b"v\0");
        document.extend_from_slice(&self.bytes);
        document.push(0);
        let length = document.len() as i32;
        document[..4].copy_from_slice(&length.to_le_bytes());
        document
    }
}

#[pymethods]
impl PyEncodedValue {
    /// The value, decoded as bsonic decodes documents (an `int` for an int64, a `datetime` for a
    /// date).
    fn decode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let document = self.wrapped();
        let invalid =
            |error: bsonic_core::bson::error::Error| InvalidResponseError::new_err(format!("invalid BSON: {error}"));
        let document = bsonic_core::bson::RawDocument::from_bytes(&document).map_err(invalid)?;
        let value = document.get("v").map_err(invalid)?;
        let value =
            value.ok_or_else(|| InvalidResponseError::new_err("invalid BSON: an encoded value without its value"))?;
        crate::codec::decode_value(py, value)
    }

    /// The value with the fields of each document in it sorted by name, byte by byte, at every
    /// level, as a time series collection stores its meta field; itself when it holds no document.
    fn sorted(slf: &Bound<'_, Self>) -> PyResult<Py<Self>> {
        let this = slf.get();
        if this.tag != 0x03 && this.tag != 0x04 {
            return Ok(slf.clone().unbind());
        }
        let wrapped = this.wrapped();
        let invalid =
            |error: bsonic_core::bson::error::Error| InvalidResponseError::new_err(format!("invalid BSON: {error}"));
        let document = bsonic_core::bson::RawDocument::from_bytes(&wrapped).map_err(invalid)?;
        let value = document
            .get("v")
            .map_err(invalid)?
            .ok_or_else(|| InvalidResponseError::new_err("invalid BSON: an encoded value without its value"))?;
        let mut sorted = bsonic_core::bson::RawDocumentBuf::new();
        sorted.append(bsonic_core::bson::cstr!("v"), bsonic_core::timeseries::sorted_fields(value));
        let bytes = sorted.as_bytes();
        // 4 bytes of length, the type, "v\0", the value, and the document's closing 0.
        let value = PyEncodedValue { tag: bytes[4], bytes: bytes[7..bytes.len() - 1].to_vec() };
        Py::new(slf.py(), value)
    }

    fn __eq__(&self, other: &Bound<'_, PyAny>) -> bool {
        other.cast::<PyEncodedValue>().is_ok_and(|other| other.get().tag == self.tag && other.get().bytes == self.bytes)
    }

    fn __hash__(&self) -> u64 {
        use std::hash::{Hash, Hasher};
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        self.tag.hash(&mut hasher);
        self.bytes.hash(&mut hasher);
        hasher.finish()
    }

    fn __repr__(&self, py: Python<'_>) -> PyResult<String> {
        Ok(format!("EncodedValue({})", self.decode(py)?.repr()?))
    }
}

// ---- the functions plans offer Python -------------------------------------------------------

/// Encodes `instance` as a document of `plan` (its class's): fields in declaration order, the id
/// first; `overrides` gives values written in place of some fields' (by attribute name).
///
/// With `strict=False` the keys of dicts and of `Any` values are not checked for the characters
/// MongoDB reads as operators or paths: for the document as another writer stored it, which a
/// write compares with and whose keys it does not send again.
///
/// `checked` (what a write stores) has the discriminator functions of the unions in the document
/// checked against what it holds: `True` everywhere, a list of dotted paths only where they lead to
/// a union or into one (what a save sets and unsets); `None` nowhere (a document to compare with).
///
/// Raises `InvalidDocumentError` (a `ValidationError`) naming the field whose value is not of its
/// type or cannot be stored, or that a discriminator function would read back as another member.
#[pyfunction]
#[pyo3(signature = (plan, instance, overrides = None, strict = true, checked = None))]
pub fn encode_model<'py>(
    plan: &Bound<'py, DocumentPlan>,
    instance: &Bound<'py, PyAny>,
    overrides: Option<&Bound<'py, PyDict>>,
    strict: bool,
    checked: Option<&Bound<'py, PyAny>>,
) -> PyResult<PyRawDocument> {
    let py = plan.py();
    let mut encoder = Encoder::new(py, strict)?;
    encoder.check = match checked {
        None => None,
        Some(paths) => match paths.cast::<PyList>() {
            Ok(paths) => Some(crate::codec::Check::paths(
                paths
                    .iter()
                    .map(|path| Ok(path.extract::<String>()?.split('.').map(str::to_owned).collect()))
                    .collect::<PyResult<_>>()?,
            )),
            Err(_) if paths.is_truthy()? => Some(crate::codec::Check::All),
            Err(_) => None,
        },
    };
    encoder.instance(plan, instance, 1, overrides).map_err(|error| error.into_py(py, &plan.get().name))?;
    // The encoder refuses documents and arrays past MAX_DEPTH levels, the root's being the first,
    // so that the depth is known unless it wrote what that does not bound (`Encoder::opaque`: bytes
    // it did not walk, or a code with scope, which a server counts as two levels).
    let levels = (!encoder.opaque).then_some(MAX_DEPTH);
    Ok(PyRawDocument::of_depth(encoder.buffer, levels))
}

/// The `$set` and `$unset` documents that turn `old` (a document as read) into `new` (as encoded
/// now), each `None` when empty: changed values of embedded documents whose keys did not change
/// are set by path (`address.city`), anything else whole.
///
/// Raises `ValueError` for a change of `_id`, or of a key that a path cannot name (one with a
/// `.` or a leading `$`, which other writers may store).
#[pyfunction]
pub fn diff_documents(new: &PyRawDocument, old: &[u8]) -> PyResult<(Option<PyRawDocument>, Option<PyRawDocument>)> {
    reader::check_document(old).map_err(|error| InvalidResponseError::new_err(format!("invalid BSON: {error}")))?;
    let mut set = DocWriter::new();
    let mut unset = DocWriter::new();
    let mut prefix = Vec::new();
    diff(&mut prefix, new.as_bytes(), old, &mut set, &mut unset, true)
        .map_err(|error| PyValueError::new_err(error.to_string()))?;
    // `$set` holds values of `new`, each at the root's first level or above where it was in
    // `new`; `$unset` holds no documents.
    Ok((set.finish(new.levels()), unset.finish(Some(0))))
}

/// A document written element by element.
struct DocWriter {
    buffer: Vec<u8>,
}

impl DocWriter {
    fn new() -> Self {
        Self { buffer: vec![0; 4] }
    }

    fn element(&mut self, key: &[u8], tag: u8, value: &[u8]) {
        self.buffer.push(tag);
        self.buffer.extend_from_slice(key);
        self.buffer.push(0);
        self.buffer.extend_from_slice(value);
    }

    /// The document, nesting at most `levels` levels below its root (`None`: not known).
    fn finish(mut self, levels: Option<usize>) -> Option<PyRawDocument> {
        if self.buffer.len() == 4 {
            return None;
        }
        self.buffer.push(0);
        let length = self.buffer.len() as i32;
        self.buffer[..4].copy_from_slice(&length.to_le_bytes());
        Some(PyRawDocument::of_depth(self.buffer, levels))
    }
}

/// Why two documents cannot be told apart by `$set` and `$unset`.
#[derive(Debug)]
enum DiffError {
    Invalid(reader::Invalid),
    Id,
    Key(String),
}

impl std::fmt::Display for DiffError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(error) => write!(f, "invalid BSON: {error}"),
            Self::Id => f.write_str("the id cannot change once stored"),
            Self::Key(key) => write!(
                f,
                "the key {key:?} changed, and an update cannot name it (it has a '.' or starts with '$'): use put()"
            ),
        }
    }
}

impl From<reader::Invalid> for DiffError {
    fn from(error: reader::Invalid) -> Self {
        Self::Invalid(error)
    }
}

/// Whether a key can be part of an update's path.
fn pathable(key: &[u8]) -> bool {
    !key.is_empty() && key[0] != b'$' && !key.contains(&b'.')
}

/// Whether two documents have the same keys, in the same order.
fn same_keys(first: &[u8], second: &[u8]) -> Result<bool, DiffError> {
    let mut left = Elements::new(first);
    let mut right = Elements::new(second);
    loop {
        match (left.next()?, right.next()?) {
            (None, None) => return Ok(true),
            (Some(a), Some(b)) if a.key == b.key => {}
            _ => return Ok(false),
        }
    }
}

fn path(prefix: &[u8], key: &[u8]) -> Vec<u8> {
    let mut path = Vec::with_capacity(prefix.len() + key.len());
    path.extend_from_slice(prefix);
    path.extend_from_slice(key);
    path
}

/// The elements of the old document of a [`diff`] that no element of the new one took yet.
struct OldElements<'a> {
    elements: Vec<Option<Element<'a>>>,
    /// Where the element after the last one taken is: documents keep their order mostly.
    next: usize,
    /// Where the elements of each key are, the first one last: made when a key is not at `next` in
    /// a document of more than [`SCANNED`] elements.
    places: Option<HashMap<&'a [u8], Vec<usize>>>,
}

/// The most elements looked through one by one for a key, which is quicker than hashing so few.
/// Documents may have any number (the extra values of a pydantic model are data), and a look
/// through all of them for each key would take time in proportion to their square.
const SCANNED: usize = 32;

impl<'a> OldElements<'a> {
    fn read(document: &'a [u8]) -> Result<Self, DiffError> {
        let mut found = Vec::new();
        let mut elements = Elements::new(document);
        while let Some(element) = elements.next()? {
            found.push(Some(element));
        }
        Ok(Self { elements: found, next: 0, places: None })
    }

    /// Takes the first element of `key` that is left.
    fn take(&mut self, key: &[u8]) -> Option<Element<'a>> {
        let is_key = |element: &Option<Element<'_>>| element.as_ref().is_some_and(|element| element.key == key);
        let place = if self.elements.get(self.next).is_some_and(is_key) {
            self.next
        } else if self.elements.len() <= SCANNED {
            self.elements.iter().position(is_key)?
        } else {
            let elements = &self.elements;
            let places = self.places.get_or_insert_with(|| {
                let mut places: HashMap<_, Vec<_>> = HashMap::with_capacity(elements.len());
                for (place, element) in elements.iter().enumerate().rev() {
                    if let Some(element) = element {
                        places.entry(element.key).or_default().push(place);
                    }
                }
                places
            });
            // Those taken since at `next` are passed over, each once.
            let places = places.get_mut(key)?;
            loop {
                let place = places.pop()?;
                if elements[place].is_some() {
                    break place;
                }
            }
        };
        self.next = place + 1;
        self.elements[place].take()
    }

    /// The elements left, in their order.
    fn left(self) -> impl Iterator<Item = Element<'a>> {
        self.elements.into_iter().flatten()
    }
}

fn diff(
    prefix: &mut Vec<u8>,
    new: &[u8],
    old: &[u8],
    set: &mut DocWriter,
    unset: &mut DocWriter,
    top: bool,
) -> Result<(), DiffError> {
    let mut old_elements = OldElements::read(old)?;
    let mut elements = Elements::new(new);
    while let Some(element) = elements.next()? {
        let old = old_elements.take(element.key);
        if let Some(old) = &old
            && old.tag == element.tag
            && old.value == element.value
        {
            continue;
        }
        if top && element.key == b"_id" {
            return Err(DiffError::Id);
        }
        if !pathable(element.key) {
            return Err(DiffError::Key(String::from_utf8_lossy(element.key).into_owned()));
        }
        if let Some(old) = &old
            && old.tag == reader::DOCUMENT
            && element.tag == reader::DOCUMENT
            && same_keys(element.value, old.value)?
        {
            let length = prefix.len();
            prefix.extend_from_slice(element.key);
            prefix.push(b'.');
            let result = diff(prefix, element.value, old.value, set, unset, false);
            prefix.truncate(length);
            result?;
            continue;
        }
        set.element(&path(prefix, element.key), element.tag, element.value);
    }
    for old in old_elements.left() {
        if top && old.key == b"_id" {
            return Err(DiffError::Id);
        }
        if !pathable(old.key) {
            return Err(DiffError::Key(String::from_utf8_lossy(old.key).into_owned()));
        }
        // `{$unset: {key: ""}}`: the value is ignored.
        unset.element(&path(prefix, old.key), reader::STRING, b"\x01\x00\x00\x00\x00");
    }
    Ok(())
}
