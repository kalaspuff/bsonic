//! Plans: how the documents of one model class become instances and back, resolved once per class.
//!
//! Python builds a model's schema from its annotations (`python/bsonic/schema.py`) and compiles it
//! into a [`DocumentPlan`] here. For each field, the plan holds its attribute name (interned), its
//! stored key, its [`Kind`] (what BSON it accepts and what Python value it becomes) and what a
//! missing key reads as. The decoder (`decoder.rs`) walks raw BSON with the plan and builds instances
//! without running Python code per field; the encoder (`encoder.rs`) writes instances back.
//!
//! A plan is created first and defined afterwards ([`DocumentPlan::define`]), so that the plans of
//! recursive documents (a tree whose nodes hold nodes) can refer to themselves.

use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};
use std::sync::OnceLock;

use std::sync::atomic::{AtomicBool, Ordering};

use parking_lot::RwLock;

use pyo3::PyTraverseError;
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::gc::PyVisit;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyString, PyTuple, PyType};

use crate::reader;

/// FxHash (rustc's): fast for the short keys of documents. Keys that collide are easy to make, so
/// it is only for maps whose keys are code (a model's fields, tags and entities), never data.
#[derive(Default, Clone, Copy)]
pub struct Fx(u64);

impl Hasher for Fx {
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        const K: u64 = 0x51_7c_c1_b7_27_22_0a_95;
        let mut hash = self.0;
        for chunk in bytes.chunks(8) {
            let mut word = [0u8; 8];
            word[..chunk.len()].copy_from_slice(chunk);
            hash = (hash.rotate_left(5) ^ u64::from_le_bytes(word)).wrapping_mul(K);
        }
        self.0 = hash;
    }

    #[inline]
    fn write_u8(&mut self, byte: u8) {
        self.0 = (self.0.rotate_left(5) ^ u64::from(byte)).wrapping_mul(0x51_7c_c1_b7_27_22_0a_95);
    }

    #[inline]
    fn finish(&self) -> u64 {
        self.0
    }
}

/// A hash map with [`Fx`] hashing, for keys that the application's code declares (see [`Fx`]).
pub type FxMap<K, V> = HashMap<K, V, BuildHasherDefault<Fx>>;

/// A value an enum member, a literal or a discriminator is stored as.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Tag {
    /// A string.
    Str(Box<str>),
    /// An integer (int32 or int64).
    Int(i64),
    /// A boolean.
    Bool(bool),
}

impl Tag {
    /// The tag of a Python value (`str`, `int` or `bool`), or `None` for another type.
    pub fn of(value: &Bound<'_, PyAny>) -> PyResult<Option<Self>> {
        if let Ok(flag) = value.cast::<PyBool>() {
            return Ok(Some(Self::Bool(flag.is_true())));
        }
        if value.is_instance_of::<PyInt>() {
            return Ok(value.extract::<i64>().ok().map(Self::Int));
        }
        if let Ok(text) = value.cast::<PyString>() {
            return Ok(Some(Self::Str(text.to_str()?.into())));
        }
        Ok(None)
    }

    /// The tag of a stored value, or `None` for a BSON type no tag has.
    pub fn read(tag: u8, value: &[u8]) -> Option<Self> {
        match tag {
            reader::STRING | reader::SYMBOL => {
                std::str::from_utf8(reader::string_value(value)).ok().map(|text| Self::Str(text.into()))
            }
            reader::INT32 => Some(Self::Int(i64::from(reader::i32_le(value)))),
            reader::INT64 => Some(Self::Int(reader::i64_le(value))),
            reader::BOOLEAN => Some(Self::Bool(value[0] != 0)),
            _ => None,
        }
    }

    /// The Python type of the tag, for messages that name a stored value without quoting it.
    pub fn type_name(&self) -> &'static str {
        match self {
            Self::Str(_) => "str",
            Self::Int(_) => "int",
            Self::Bool(_) => "bool",
        }
    }

    /// The tag as a Python value (a `str`, an `int` or a `bool`).
    pub fn to_python(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        Ok(match self {
            Self::Str(text) => PyString::new(py, text).into_any().unbind(),
            Self::Int(number) => number.into_pyobject(py)?.into_any().unbind(),
            Self::Bool(flag) => PyBool::new(py, *flag).to_owned().into_any().unbind(),
        })
    }

    /// The tag as messages show it, as Python would (`'grid'`, `2`, `True`): only for the tags a
    /// model declares (code), never for one read from a document.
    pub fn shown(&self) -> String {
        match self {
            Self::Str(text) => format!("'{text}'"),
            Self::Int(number) => number.to_string(),
            Self::Bool(flag) => if *flag { "True" } else { "False" }.to_owned(),
        }
    }

    /// The BSON types a value of this tag may be stored as.
    fn bson_types(&self) -> &'static [u8] {
        match self {
            Self::Str(_) => &[reader::STRING, reader::SYMBOL],
            Self::Int(_) => &[reader::INT32, reader::INT64],
            Self::Bool(_) => &[reader::BOOLEAN],
        }
    }
}

/// The values of an enum or a literal: each stored value and the Python value it reads as.
pub struct Choices {
    /// How messages name the type (`Status`, `Literal['a', 'b']`).
    pub name: String,
    /// The enum class, whose members are the values (`None` for a literal).
    pub class: Option<Py<PyType>>,
    /// Stored value to Python value.
    pub by_tag: FxMap<Tag, Py<PyAny>>,
}

/// A union of kinds that BSON types tell apart (`int | str`, `float | None`, ...).
pub struct Union {
    /// The members.
    pub members: Vec<Kind>,
    /// For each BSON type, the member that reads it (its position plus one; 0: none).
    pub by_type: [u8; 256],
    /// How messages name the union.
    pub name: String,
}

/// Documents of several classes in one field, told apart by a discriminator field, a function,
/// or a field of the document that holds them.
pub struct Tagged {
    /// The discriminator's stored key (empty when `choose` or `sibling` tells them apart).
    pub key: Box<[u8]>,
    /// A function (pydantic's `Discriminator(function)`) called with the stored document as a
    /// dict, which returns the tag of the class it is.
    pub choose: Option<Py<PyAny>>,
    /// The stored key of a field of the document that holds the union (`field(chosen_by=...)`),
    /// whose value is the tag of the class: the plan's [`Field::chosen_by`] finds it.
    pub sibling: Option<Box<[u8]>>,
    /// Each discriminator value's plan.
    pub plans: FxMap<Tag, Py<DocumentPlan>>,
    /// How messages name the union.
    pub name: String,
}

/// A field whose values a Python codec converts (`field(codec=...)`).
pub struct Codec {
    /// How the stored form is read and written.
    pub inner: Kind,
    /// The codec: `decode(stored) -> value`, `encode(value) -> stored`.
    pub codec: Py<PyAny>,
    /// How messages name the type.
    pub name: String,
    /// The annotation of a type that does not allow `None` (all but `Any` and `object`), which the
    /// encoder refuses `None` for, rather than hand it to the codec's `encode()`.
    pub refuses_none: Option<String>,
}

/// A reference to a document of another model (`bsonic.Ref[Customer]`), stored as its id.
pub struct Reference {
    /// How the target's id is read and written.
    pub inner: Kind,
    /// The target model.
    pub model: Py<PyType>,
    /// How messages name the type (`Ref[Customer]`).
    pub name: String,
}

/// A reference to a document of one of several models (`bsonic.Ref[Post] | bsonic.Ref[Photo]`),
/// stored as `{"model": name, "id": id}`.
pub struct References {
    /// Each member: the name its references store, and the model and its id's kind.
    pub members: Vec<(Box<[u8]>, Reference)>,
    /// How messages name the type (`Ref[Post] | Ref[Photo]`).
    pub name: String,
}

/// What a field accepts, and what Python value it becomes.
pub enum Kind {
    /// Any BSON value, decoded as bsonic decodes documents (dicts, lists, ...).
    Any,
    /// `str`: a string.
    Str,
    /// `int`: int32 or int64, and whole doubles and decimals.
    Int,
    /// `float`: a double, and integers that a double holds exactly.
    Float,
    /// `bool`: a boolean.
    Bool,
    /// `bytes`: binary data of subtype 0.
    Bytes,
    /// `bsonic.Binary`: binary data of any subtype, read with its subtype.
    Binary,
    /// `datetime`: a date, read as an aware datetime in UTC.
    DateTime,
    /// `date`: a date at midnight UTC.
    Date,
    /// `timedelta`: int64 (or int32) milliseconds.
    TimeDelta,
    /// `uuid.UUID`: binary data of subtype 4.
    Uuid,
    /// `bsonic.ObjectId`.
    ObjectId,
    /// `decimal.Decimal`: a decimal128, and integers.
    Decimal,
    /// An enum, stored as its members' values.
    Enum(Box<Choices>),
    /// A `Literal[...]` of strings, integers or booleans.
    Literal(Box<Choices>),
    /// `list[X]`: an array.
    List(Box<Kind>),
    /// `tuple[X, ...]`: an array.
    Tuple(Box<Kind>),
    /// `set[X]`: an array without duplicates.
    Set(Box<Kind>),
    /// `frozenset[X]`: an array without duplicates.
    FrozenSet(Box<Kind>),
    /// `dict[str, X]`: an embedded document.
    Dict(Box<Kind>),
    /// A `bsonic.Document` class: an embedded document.
    Document(Py<DocumentPlan>),
    /// `X | None`: null, or `X`.
    Optional(Box<Kind>),
    /// A union of kinds stored as different BSON types.
    Union(Box<Union>),
    /// Documents of several classes, by a discriminator.
    Tagged(Box<Tagged>),
    /// A Python codec.
    Codec(Box<Codec>),
    /// A reference to a document of another model, stored as its id.
    Ref(Box<Reference>),
    /// A reference to a document of one of several models, stored with the model's name.
    Refs(Box<References>),
}

impl Kind {
    /// Parses a kind as `python/bsonic/schema.py` describes it: a name (`"str"`), or a tuple whose
    /// first item says what it is (`("list", kind)`, `("document", plan)`, ...).
    pub fn parse(spec: &Bound<'_, PyAny>) -> PyResult<Self> {
        if let Ok(name) = spec.cast::<PyString>() {
            return Ok(match name.to_str()? {
                "any" => Self::Any,
                "str" => Self::Str,
                "int" => Self::Int,
                "float" => Self::Float,
                "bool" => Self::Bool,
                "bytes" => Self::Bytes,
                "binary" => Self::Binary,
                "datetime" => Self::DateTime,
                "date" => Self::Date,
                "timedelta" => Self::TimeDelta,
                "uuid" => Self::Uuid,
                "objectid" => Self::ObjectId,
                "decimal" => Self::Decimal,
                other => return Err(PyValueError::new_err(format!("unknown kind {other:?}"))),
            });
        }
        let tuple = spec.cast::<PyTuple>().map_err(|_| PyTypeError::new_err("a kind is a name or a tuple"))?;
        let tag: String = tuple.get_item(0)?.extract()?;
        let item = |index: usize| tuple.get_item(index);
        let inner = |index: usize| -> PyResult<Box<Kind>> { Ok(Box::new(Kind::parse(&item(index)?)?)) };
        Ok(match tag.as_str() {
            "list" => Self::List(inner(1)?),
            "tuple" => Self::Tuple(inner(1)?),
            "set" => Self::Set(inner(1)?),
            "frozenset" => Self::FrozenSet(inner(1)?),
            "dict" => Self::Dict(inner(1)?),
            "optional" => {
                let inner = inner(1)?;
                if matches!(*inner, Kind::Optional(_)) {
                    return Err(PyValueError::new_err("an optional kind of an optional kind"));
                }
                Self::Optional(inner)
            }
            "document" => Self::Document(item(1)?.cast::<DocumentPlan>()?.clone().unbind()),
            "enum" | "literal" => {
                let name: String = item(1)?.extract()?;
                let class = item(2)?;
                let values = item(3)?;
                let values = values.cast::<PyDict>()?;
                let mut by_tag = FxMap::default();
                for (stored, value) in values.iter() {
                    let tag = Tag::of(&stored)?
                        .ok_or_else(|| PyTypeError::new_err(format!("{name}: values must be str, int or bool")))?;
                    by_tag.insert(tag, value.unbind());
                }
                let choices = Box::new(Choices {
                    name,
                    class: if class.is_none() { None } else { Some(class.cast_into::<PyType>()?.unbind()) },
                    by_tag,
                });
                if tag == "enum" { Self::Enum(choices) } else { Self::Literal(choices) }
            }
            "union" => {
                let name: String = item(1)?.extract()?;
                let members = item(2)?.try_iter()?.map(|member| Kind::parse(&member?)).collect::<PyResult<Vec<_>>>()?;
                let mut by_type = [0u8; 256];
                for (position, member) in members.iter().enumerate() {
                    for &bson_type in &member.bson_types() {
                        if by_type[bson_type as usize] != 0 {
                            return Err(PyTypeError::new_err(format!(
                                "{name}: two members are stored as BSON {}, so a stored value cannot tell them apart",
                                reader::type_name(bson_type)
                            )));
                        }
                        by_type[bson_type as usize] = position as u8 + 1;
                    }
                }
                Self::Union(Box::new(Union { members, by_type, name }))
            }
            "tagged" => {
                let name: String = item(1)?.extract()?;
                let key: String = item(2)?.extract()?;
                let mut plans = FxMap::default();
                for (value, plan) in item(3)?.cast::<PyDict>()?.iter() {
                    let tag = Tag::of(&value)?.ok_or_else(|| {
                        PyTypeError::new_err(format!("{name}: discriminator values must be str, int or bool"))
                    })?;
                    plans.insert(tag, plan.cast::<DocumentPlan>()?.clone().unbind());
                }
                let choose = if tuple.len() > 4 { Some(item(4)?).filter(|found| !found.is_none()) } else { None };
                let sibling = if tuple.len() > 5 {
                    Some(item(5)?.extract::<String>()?.into_bytes().into_boxed_slice())
                } else {
                    None
                };
                Self::Tagged(Box::new(Tagged {
                    key: key.into_bytes().into_boxed_slice(),
                    choose: choose.map(Bound::unbind),
                    sibling,
                    plans,
                    name,
                }))
            }
            "codec" => {
                let name: String = item(1)?.extract()?;
                let refuses_none = if tuple.len() > 5 { item(5)?.extract::<Option<String>>()? } else { None };
                Self::Codec(Box::new(Codec {
                    inner: Kind::parse(&item(2)?)?,
                    codec: item(3)?.unbind(),
                    name,
                    refuses_none,
                }))
            }
            "ref" => {
                let name: String = item(1)?.extract()?;
                let inner = Kind::parse(&item(2)?)?;
                let model = item(3)?.cast_into::<PyType>()?.unbind();
                Self::Ref(Box::new(Reference { inner, model, name }))
            }
            "refs" => {
                let name: String = item(1)?.extract()?;
                let mut members = Vec::new();
                for member in item(2)?.try_iter()? {
                    let (stored, id, model): (String, Bound<'_, PyAny>, Bound<'_, PyAny>) = member?.extract()?;
                    let model = model.cast_into::<PyType>()?.unbind();
                    let shown = format!("Ref[{}]", model.bind(spec.py()).name()?);
                    let reference = Reference { inner: Kind::parse(&id)?, model, name: shown };
                    members.push((stored.into_bytes().into_boxed_slice(), reference));
                }
                Self::Refs(Box::new(References { members, name }))
            }
            other => return Err(PyValueError::new_err(format!("unknown kind {other:?}"))),
        })
    }

    /// The BSON types this kind reads as its own (in a union, each must belong to one member).
    pub fn bson_types(&self) -> Vec<u8> {
        use reader::*;
        match self {
            Self::Any => (0u8..=255).collect(),
            Self::Str => vec![STRING, SYMBOL],
            Self::Int | Self::TimeDelta => vec![INT32, INT64],
            Self::Float => vec![DOUBLE],
            Self::Decimal => vec![DECIMAL128],
            Self::Bool => vec![BOOLEAN],
            Self::Bytes | Self::Binary | Self::Uuid => vec![BINARY],
            Self::DateTime | Self::Date => vec![DATETIME],
            Self::ObjectId => vec![OBJECT_ID],
            Self::Enum(choices) | Self::Literal(choices) => {
                let mut types: Vec<u8> =
                    choices.by_tag.keys().flat_map(|tag| tag.bson_types().iter().copied()).collect();
                types.sort_unstable();
                types.dedup();
                types
            }
            Self::List(_) | Self::Tuple(_) | Self::Set(_) | Self::FrozenSet(_) => vec![ARRAY],
            Self::Dict(_) | Self::Document(_) | Self::Tagged(_) => vec![DOCUMENT],
            Self::Optional(inner) => {
                let mut types = inner.bson_types();
                types.push(NULL);
                types
            }
            Self::Union(union) => union.members.iter().flat_map(Kind::bson_types).collect(),
            Self::Codec(codec) => codec.inner.bson_types(),
            Self::Ref(reference) => reference.inner.bson_types(),
            Self::Refs(_) => vec![DOCUMENT],
        }
    }

    /// How messages name the kind (`int`, `list[str]`, `Address | None`).
    pub fn describe(&self) -> String {
        match self {
            Self::Any => "any value".to_owned(),
            Self::Str => "str".to_owned(),
            Self::Int => "int".to_owned(),
            Self::Float => "float".to_owned(),
            Self::Bool => "bool".to_owned(),
            Self::Bytes => "bytes".to_owned(),
            Self::Binary => "Binary".to_owned(),
            Self::DateTime => "datetime".to_owned(),
            Self::Date => "date".to_owned(),
            Self::TimeDelta => "timedelta".to_owned(),
            Self::Uuid => "UUID".to_owned(),
            Self::ObjectId => "ObjectId".to_owned(),
            Self::Decimal => "Decimal".to_owned(),
            Self::Enum(choices) | Self::Literal(choices) => choices.name.clone(),
            Self::List(inner) => format!("list[{}]", inner.describe()),
            Self::Tuple(inner) => format!("tuple[{}, ...]", inner.describe()),
            Self::Set(inner) => format!("set[{}]", inner.describe()),
            Self::FrozenSet(inner) => format!("frozenset[{}]", inner.describe()),
            Self::Dict(inner) => format!("dict[str, {}]", inner.describe()),
            Self::Document(plan) => plan.get().name.clone(),
            Self::Optional(inner) => format!("{} | None", inner.describe()),
            Self::Union(union) => union.name.clone(),
            Self::Tagged(tagged) => tagged.name.clone(),
            Self::Codec(codec) => codec.name.clone(),
            Self::Ref(reference) => reference.name.clone(),
            Self::Refs(references) => references.name.clone(),
        }
    }
}

/// What a missing key reads as.
pub enum Missing {
    /// Nothing: the document cannot be read.
    Required,
    /// Nothing, and the slot stays empty (automatic fields of documents that bsonic did not
    /// write: reading one raises `FieldNotLoadedError`).
    Empty,
    /// This value, shared by every instance (an immutable default, or `None`).
    Value(Py<PyAny>),
    /// The result of calling this (`default_factory=`, or a copy of a mutable default).
    Factory(Py<PyAny>),
    /// The result of calling this with a dict of the values of the fields declared before this one
    /// (`default_factory=` of one parameter, as pydantic's).
    FactoryValues(Py<PyAny>),
    /// A stored computed field: written from the value the caller computes (the encoder's
    /// overrides), never read. Its key is a field's, not an undeclared one, and a read skips it:
    /// the instance's property computes the value again.
    Computed,
}

/// One field of a plan.
pub struct Field {
    /// The attribute name, interned.
    pub name: Py<PyString>,
    /// The attribute name, for messages.
    pub label: String,
    /// The stored key.
    pub key: Box<[u8]>,
    /// The stored key, as a Python string.
    pub key_str: Py<PyString>,
    /// What the field accepts.
    pub kind: Kind,
    /// What a missing key reads as.
    pub missing: Missing,
    /// Stored keys the field had before a rename, read when its key is missing.
    pub read_names: Vec<Box<[u8]>>,
    /// A `None` value writes no key (`store_none=False`).
    pub omit_none: bool,
    /// For a union whose member another field of the document chooses (`field(chosen_by=...)`):
    /// that field.
    pub chosen_by: Option<ChosenBy>,
}

/// The field of a document that chooses the member of a union in another of its fields.
pub struct ChosenBy {
    /// The field's position in the plan.
    pub position: usize,
    /// The tag of the field's default (an immutable one), which chooses the member of a document
    /// without the field.
    pub default: Option<Tag>,
}

impl Kind {
    /// The union of documents whose member a field of the holder chooses: the kind itself, or
    /// what an optional kind holds.
    pub fn chosen_by_sibling(&self) -> Option<&Tagged> {
        match self {
            Self::Tagged(tagged) if tagged.sibling.is_some() => Some(tagged),
            Self::Optional(inner) => inner.chosen_by_sibling(),
            _ => None,
        }
    }
}

/// Whether documents may hold keys that no field declares.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Undeclared {
    /// Kept: read into the plan's extra slot, and written back.
    Keep,
    /// Refused: such a document cannot be read.
    Forbid,
}

/// The entity of a polymorphic model: the stored type attribute and the class of each value.
pub struct Entities {
    /// The type attribute's stored key.
    pub key: Box<[u8]>,
    /// The plan of each entity name, the subclasses' included (subclasses defined later join it,
    /// [`DocumentPlan::register_entity`]).
    pub plans: RwLock<FxMap<Tag, Py<DocumentPlan>>>,
    /// Whether an entity is registered: until one is, documents are not searched for the key.
    pub active: AtomicBool,
    /// Whether a document whose entity no class declares (or that has none) is read with this plan
    /// (`false` when the class is abstract: such documents cannot be read).
    pub fallback: bool,
}

/// The defined part of a plan.
pub struct Body {
    /// The fields, in declaration order (the id first).
    pub fields: Vec<Field>,
    /// Stored key to field position, and whether the key is one of the field's `read_names`.
    pub by_key: FxMap<Box<[u8]>, (usize, bool)>,
    /// Whether undeclared keys are kept or refused.
    pub undeclared: Undeclared,
    /// The slot that holds undeclared keys (a dict, set only when there are any); see
    /// [`Body::private_extra`] for the pydantic models that keep them elsewhere.
    pub extra_slot: Option<Py<PyString>>,
    /// The slot that holds a top-level document's bytes as read (models only).
    pub raw_slot: Option<Py<PyString>>,
    /// The entities of a polymorphic model, to read documents as their classes.
    pub entities: Option<Entities>,
    /// The type attribute and the entity this class writes (`("kind", "card")`).
    pub entity: Option<(Box<[u8]>, Py<PyAny>)>,
    /// How instances of a pydantic model are built (`None`: a native model or document).
    pub pydantic: Option<Pydantic>,
    /// Checks a top-level instance once it is built (a native model's `validate_reads=True`):
    /// it returns `None`, or the problems as `(path, message)` pairs, the path a list of field
    /// names and positions.
    pub check: Option<Py<PyAny>>,
    /// The model's `validate_reads=True`: a read of one of its documents validates what it
    /// builds, the exact pydantic models it embeds too.
    pub validate_reads: bool,
}

impl Body {
    /// Whether instances keep their undeclared keys among their private attributes
    /// (`__pydantic_private__`), under the name of [`Body::extra_slot`], rather than in it: those
    /// of a plain pydantic model with `extra="allow"`. Such a model has the slot in its
    /// `__dict__`, whose other keys pydantic's validated assignments move to its extra values,
    /// which a request sets: bsonic's own state must never be read from there.
    pub fn private_extra(&self) -> bool {
        self.raw_slot.is_none() && self.pydantic.as_ref().is_some_and(|pydantic| pydantic.extra_allow)
    }
}

/// How the instances of a pydantic model are built (`python/bsonic/_pydantic.py`).
///
/// An exact model's instances are built as `model_construct()` builds them: Rust sets their
/// `__dict__` and pydantic's three slots. The others are validated by pydantic, from a dict of the
/// decoded values under the keys pydantic reads them from (api.md section 3.14).
pub struct Pydantic {
    /// Build instances without validation (the model is exact).
    pub exact: bool,
    /// `validate_python` of the class's validator: a dict of input keys to an instance.
    pub validate: Py<PyAny>,
    /// For each field, in the plan's order, the key its value goes to `validate` under (its
    /// alias, or its name).
    pub inputs: Vec<Py<PyString>>,
    /// Undeclared keys go to pydantic, which keeps them in `__pydantic_extra__` (the model's
    /// `extra="allow"`), rather than to bsonic's extra slot.
    pub extra_allow: bool,
    /// `pydantic_core.ValidationError`.
    pub error: Py<PyType>,
    /// Turns a `ValidationError` into `(path, message)` pairs, as [`Body::check`] returns them.
    pub problems: Py<PyAny>,
}

// ---- the garbage collector ------------------------------------------------------------------

// A plan refers to its class, and the class to its plan (through its schema): the collector frees
// a class nothing else refers to only if it sees that cycle, through `DocumentPlan::__traverse__`,
// which visits every Python object a plan holds. It needs no `__clear__`: its class is in every
// such cycle, and the collector breaks it by clearing the class's dictionary. (A polymorphic
// base's plan gains its subclasses' plans after it is defined, so its entities are read with
// `try_read()`.)

impl Kind {
    fn traverse(&self, visit: &PyVisit<'_>) -> Result<(), PyTraverseError> {
        match self {
            Self::Any
            | Self::Str
            | Self::Int
            | Self::Float
            | Self::Bool
            | Self::Bytes
            | Self::Binary
            | Self::DateTime
            | Self::Date
            | Self::TimeDelta
            | Self::Uuid
            | Self::ObjectId
            | Self::Decimal => Ok(()),
            Self::Enum(choices) | Self::Literal(choices) => {
                visit.call(&choices.class)?;
                choices.by_tag.values().try_for_each(|value| visit.call(value))
            }
            Self::List(inner)
            | Self::Tuple(inner)
            | Self::Set(inner)
            | Self::FrozenSet(inner)
            | Self::Dict(inner)
            | Self::Optional(inner) => inner.traverse(visit),
            Self::Document(plan) => visit.call(plan),
            Self::Union(union) => union.members.iter().try_for_each(|member| member.traverse(visit)),
            Self::Tagged(tagged) => {
                if let Some(choose) = &tagged.choose {
                    visit.call(choose)?;
                }
                tagged.plans.values().try_for_each(|plan| visit.call(plan))
            }
            Self::Codec(codec) => {
                visit.call(&codec.codec)?;
                codec.inner.traverse(visit)
            }
            Self::Ref(reference) => {
                visit.call(&reference.model)?;
                reference.inner.traverse(visit)
            }
            Self::Refs(references) => references.members.iter().try_for_each(|(_, reference)| {
                visit.call(&reference.model)?;
                reference.inner.traverse(visit)
            }),
        }
    }
}

impl Body {
    fn traverse(&self, visit: &PyVisit<'_>) -> Result<(), PyTraverseError> {
        for field in &self.fields {
            visit.call(&field.name)?;
            visit.call(&field.key_str)?;
            field.kind.traverse(visit)?;
            if let Missing::Value(value) | Missing::Factory(value) | Missing::FactoryValues(value) = &field.missing {
                visit.call(value)?;
            }
        }
        visit.call(&self.extra_slot)?;
        visit.call(&self.raw_slot)?;
        if let Some(entities) = &self.entities {
            // Never waits: a thread that registers an entity may hold the lock (and what it
            // replaces may be freed there). The plans it holds then go unvisited this time, and
            // the collector frees their cycle on a later pass.
            if let Some(plans) = entities.plans.try_read() {
                plans.values().try_for_each(|plan| visit.call(plan))?;
            }
        }
        if let Some((_, value)) = &self.entity {
            visit.call(value)?;
        }
        if let Some(pydantic) = &self.pydantic {
            visit.call(&pydantic.validate)?;
            pydantic.inputs.iter().try_for_each(|input| visit.call(input))?;
            visit.call(&pydantic.error)?;
            visit.call(&pydantic.problems)?;
        }
        visit.call(&self.check)
    }
}

/// How the documents of one class are read and written.
#[pyclass(frozen, module = "bsonic._core", name = "DocumentPlan")]
pub struct DocumentPlan {
    /// The class whose instances the plan builds.
    pub cls: Py<PyType>,
    /// The class's name, for messages.
    pub name: String,
    body: OnceLock<Body>,
}

impl DocumentPlan {
    /// The fields and options, once [`DocumentPlan::define`] gave them.
    pub fn body(&self) -> PyResult<&Body> {
        self.body.get().ok_or_else(|| {
            PyRuntimeError::new_err(format!("internal error: the plan of {} is used before it is defined", self.name))
        })
    }
}

fn interned<'py>(py: Python<'py>, text: &str) -> Py<PyString> {
    PyString::intern(py, text).unbind()
}

fn parse_missing(spec: &Bound<'_, PyAny>) -> PyResult<Missing> {
    let tuple = spec.cast::<PyTuple>()?;
    let tag: String = tuple.get_item(0)?.extract()?;
    Ok(match tag.as_str() {
        "required" => Missing::Required,
        "empty" => Missing::Empty,
        "value" => Missing::Value(tuple.get_item(1)?.unbind()),
        "factory" => Missing::Factory(tuple.get_item(1)?.unbind()),
        "factory_values" => Missing::FactoryValues(tuple.get_item(1)?.unbind()),
        "computed" => Missing::Computed,
        other => return Err(PyValueError::new_err(format!("unknown default {other:?}"))),
    })
}

#[pymethods]
impl DocumentPlan {
    /// A plan of the class `model`, defined later with [`DocumentPlan::define`].
    #[new]
    fn new(model: Bound<'_, PyType>, name: String) -> Self {
        Self { cls: model.unbind(), name, body: OnceLock::new() }
    }

    /// Defines the plan, once.
    ///
    /// `fields`: `(attribute, stored key, kind, missing, read_names[, omit_none])` tuples, in declaration
    /// order; `missing` is `("required",)`, `("empty",)`, `("value", value)`, `("factory",
    /// callable)`, `("factory_values", callable)` or `("computed",)` ([`Missing::Computed`]).
    /// `entities`: `(type attribute, {entity: plan}, fallback)` for a polymorphic model;
    /// `entity`: `(type attribute, value)` that the class writes. `pydantic`: `(exact, validate,
    /// inputs, extra_allow, error, problems)` for a pydantic model ([`Pydantic`]); `check`: a
    /// check of each top-level instance read ([`Body::check`]); `validate_reads`: the model's
    /// keyword ([`Body::validate_reads`]).
    #[pyo3(signature = (
        fields, *, undeclared = "keep", extra_slot = None, raw_slot = None, entities = None, entity = None,
        pydantic = None, check = None, validate_reads = false
    ))]
    #[allow(clippy::too_many_arguments)]
    fn define(
        &self,
        py: Python<'_>,
        fields: Vec<Bound<'_, PyTuple>>,
        undeclared: &str,
        extra_slot: Option<&str>,
        raw_slot: Option<&str>,
        entities: Option<Bound<'_, PyTuple>>,
        entity: Option<(String, Bound<'_, PyAny>)>,
        pydantic: Option<Bound<'_, PyTuple>>,
        check: Option<Bound<'_, PyAny>>,
        validate_reads: bool,
    ) -> PyResult<()> {
        let undeclared = match undeclared {
            "keep" => Undeclared::Keep,
            "forbid" => Undeclared::Forbid,
            other => {
                return Err(PyValueError::new_err(format!("undeclared must be \"keep\" or \"forbid\", got {other:?}")));
            }
        };
        let mut parsed = Vec::with_capacity(fields.len());
        let mut by_key = FxMap::default();
        for (position, spec) in fields.iter().enumerate() {
            let name: String = spec.get_item(0)?.extract()?;
            let key: String = spec.get_item(1)?.extract()?;
            let kind = Kind::parse(&spec.get_item(2)?)?;
            let missing = parse_missing(&spec.get_item(3)?)?;
            let read_names: Vec<String> = spec.get_item(4)?.extract()?;
            let omit_none = spec.len() > 5 && spec.get_item(5)?.extract::<bool>()?;
            if by_key.insert(key.clone().into_bytes().into_boxed_slice(), (position, false)).is_some() {
                return Err(PyValueError::new_err(format!("{}: two fields are stored as {key:?}", self.name)));
            }
            parsed.push(Field {
                name: interned(py, &name),
                label: name,
                key_str: interned(py, &key),
                key: key.into_bytes().into_boxed_slice(),
                kind,
                missing,
                read_names: read_names.iter().map(|old| old.as_bytes().into()).collect(),
                omit_none,
                chosen_by: None,
            });
        }
        let mut chosen = Vec::new();
        for (position, field) in parsed.iter().enumerate() {
            if let Some(sibling) = field.kind.chosen_by_sibling().and_then(|tagged| tagged.sibling.as_ref()) {
                let found = parsed.iter().position(|other| other.key == *sibling).ok_or_else(|| {
                    PyValueError::new_err(format!(
                        "{}.{}: no field is stored as {:?}, which chooses its member",
                        self.name,
                        field.label,
                        String::from_utf8_lossy(sibling)
                    ))
                })?;
                let default = match &parsed[found].missing {
                    Missing::Value(value) => crate::encoder::literal_tag(py, value.bind(py))?,
                    _ => None,
                };
                chosen.push((position, ChosenBy { position: found, default }));
            }
        }
        for (position, chosen_by) in chosen {
            parsed[position].chosen_by = Some(chosen_by);
        }
        for (position, field) in parsed.iter().enumerate() {
            for old in &field.read_names {
                by_key.entry(old.clone()).or_insert((position, true));
            }
        }
        let entities = match entities {
            None => None,
            Some(spec) => {
                let key: String = spec.get_item(0)?.extract()?;
                let mut plans = FxMap::default();
                for (value, plan) in spec.get_item(1)?.cast::<PyDict>()?.iter() {
                    let tag = Tag::of(&value)?
                        .ok_or_else(|| PyTypeError::new_err(format!("{}: entity names must be str", self.name)))?;
                    plans.insert(tag, plan.cast::<DocumentPlan>()?.clone().unbind());
                }
                Some(Entities {
                    key: key.into_bytes().into_boxed_slice(),
                    active: AtomicBool::new(!plans.is_empty()),
                    plans: RwLock::new(plans),
                    fallback: spec.get_item(2)?.extract()?,
                })
            }
        };
        let pydantic = match pydantic {
            None => None,
            Some(spec) => {
                let inputs: Vec<String> = spec.get_item(2)?.extract()?;
                if inputs.len() != parsed.len() {
                    return Err(PyValueError::new_err(format!("{}: an input key for each field", self.name)));
                }
                Some(Pydantic {
                    exact: spec.get_item(0)?.extract()?,
                    validate: spec.get_item(1)?.unbind(),
                    inputs: inputs.iter().map(|key| interned(py, key)).collect(),
                    extra_allow: spec.get_item(3)?.extract()?,
                    error: spec.get_item(4)?.cast_into::<PyType>()?.unbind(),
                    problems: spec.get_item(5)?.unbind(),
                })
            }
        };
        let body = Body {
            fields: parsed,
            by_key,
            undeclared,
            extra_slot: extra_slot.map(|slot| interned(py, slot)),
            raw_slot: raw_slot.map(|slot| interned(py, slot)),
            entities,
            entity: entity.map(|(key, value)| (key.into_bytes().into_boxed_slice(), value.unbind())),
            pydantic,
            check: check.map(Bound::unbind),
            validate_reads,
        };
        self.body
            .set(body)
            .map_err(|_| PyRuntimeError::new_err(format!("the plan of {} is defined already", self.name)))
    }

    /// Reads documents whose entity is `name` with `plan` (a subclass's, defined after this plan).
    fn register_entity(&self, name: &str, plan: Bound<'_, DocumentPlan>) -> PyResult<()> {
        let Some(entities) = &self.body()?.entities else {
            return Err(PyRuntimeError::new_err(format!("{} is not polymorphic", self.name)));
        };
        entities.plans.write().insert(Tag::Str(name.into()), plan.unbind());
        entities.active.store(true, Ordering::Release);
        Ok(())
    }

    /// Whether [`DocumentPlan::define`] has run.
    #[getter]
    fn defined(&self) -> bool {
        self.body.get().is_some()
    }

    /// Whether the plan builds instances without validation (`False` for a pydantic model that
    /// pydantic validates, and for a model with `validate_reads=True`).
    #[getter]
    fn exact(&self) -> PyResult<bool> {
        let body = self.body()?;
        Ok(body.check.is_none() && body.pydantic.as_ref().is_none_or(|pydantic| pydantic.exact))
    }

    /// The class whose instances the plan builds.
    #[getter(cls)]
    fn class<'py>(&self, py: Python<'py>) -> Bound<'py, PyType> {
        self.cls.bind(py).clone()
    }

    fn __repr__(&self) -> String {
        format!("<bsonic.DocumentPlan of {}>", self.name)
    }

    /// The Python objects the plan holds, for the garbage collector (see [`Body::traverse`]).
    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        visit.call(&self.cls)?;
        match self.body.get() {
            Some(body) => body.traverse(&visit),
            None => Ok(()),
        }
    }
}
