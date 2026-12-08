# 0040: Codecs declared once per type

Status: Accepted (amends the codecs of the [modeling guide](../guides/modeling.md#codecs) and
AGENTS.md's rule against global mutable state)

## Context

A `bsonic.Codec` attached to one field at a time: `field(codec=...)`, or
`Annotated[T, bsonic.UseCodec(...)]` as a type alias. An application with its own value type (a
millisecond timestamp class, a money type, an id wrapper) in dozens of fields had to remember the
codec on each, and two things went wrong:

* a field of a `PydanticModel` declared with the bare type was not refused: bsonic stored it as
  pydantic dumps it to JSON, which for a timestamp class is RFC 3339 text, so range conditions then
  silently missed the documents that other writers had stored as int64;
* `bsonic.raw_filter(...)`, the writes and filters of `client.collection(...)`, and pipeline stages
  refused instances of the type (`InvalidDocumentError`), so every such call converted by hand.

An application checked against bsonic had about 70 fields of one such type, and about 25 dict
filters and raw calls that passed it. PyMongo declares this once per type (`TypeRegistry`, on the
client's codec options), and ODMs built on it inherit that.

## Decision

* **On the class, for the application's own types: `__bsonic_codec__`.** A class attribute that
  holds a codec (`__bsonic_codec__: ClassVar[bsonic.Codec[Money]]`, assigned in the class body or
  once the codec class exists). It needs no state outside the class, it is there as soon as the
  class is, before any model that holds it, and type checkers check that the codec is one of the
  class. Subclasses inherit it, as Python's attributes are inherited; a subclass declares its own,
  or `__bsonic_codec__ = None` to have none.
* **`bsonic.register_codec(cls, codec)`, for classes the application does not own** (a library's
  money or time type, a class of the standard library). Setting an attribute on someone else's
  class would work for some and fail for others (built-in and extension types refuse it), and
  hides the choice in a side effect. A registration is the one place where a type's codec is
  said for the whole process; subclasses of a registered class take its codec, unless they have
  one of their own. A class that declares `__bsonic_codec__` cannot also be registered.
* **The registry is module state, the third after the default client
  ([ADR 0026](0026-a-default-client-for-model-calls.md)) and the delete rules' cache
  ([ADR 0038](0038-delete-rules-of-references.md)).** `_registered` in `codecs.py`, a single
  reference that each registration replaces with a new mapping (never changed in place, so a
  lookup on another thread without the GIL sees the old one or the new one, whole);
  registrations take turns on a lock, and hold the lock of schema builds too, so that a class
  whose schema another thread is building is waited for and its fields are checked against the
  codec (a registration never lands between resolving a field and keeping the schema). Both locks
  are taken before `fork()` and released after it in the parent and the child
  (`os.register_at_fork` in `_schema.py`), so that a child never inherits one held by a thread it
  does not have. The alternatives were weighed and refused:
  * *A codec registry on the client* (PyMongo's place). Model classes resolve how they store each
    field when they are created, before any client exists, and one class serves every client of
    a process: a field stored by one client's registry and read by another's would disagree. The
    dict-level calls would see the client's registry, and the models would need another one.
  * *A `bsonic.Codecs` object passed to the models' class keyword* (`codecs=APP_CODECS`). That is
    a declaration per model hierarchy rather than once, every dict-level call (`raw_filter()`,
    `client.collection()`, pipelines) would need it again, and a model that forgot the keyword
    would store the type in another way (pydantic) or be refused (native) where the type has no
    other codec.
  The registry holds what an application declares as it starts, as an import declares a class,
  and nothing changes it later: a registration adds a class, a second codec for one class is
  refused (the same codec again is a no-op, for a module imported twice or reloaded: the same
  object, one equal to it, or an instance of the same class, by module and name, with the same
  attributes), and there is no
  unregistration, since documents written already hold the codec's form.
* **Registration comes before the model classes that hold the type.** A native model refuses a
  field of a class with no codec when it is created (`TypeError`, whose message now names
  `__bsonic_codec__` and `register_codec()`), so registering after it cannot change one. A
  pydantic model stores such a field as pydantic dumps it, so `register_codec()` refuses a class
  that a model class created before it stores in another way (as pydantic dumps it, or with the
  codec of a base of the class), naming the fields: `register_codec()` walks every class whose
  schema is built (models, embedded documents, and plain pydantic models that bsonic planned, by a
  model or a projection), whose plans keep the class a field resolved by its type. A parameterized
  generic class (`Box[int]`) takes the codec of its class (`Box`). The fix is to register as the
  application starts, in a module that the models' modules import. A model class whose schema is
  not built yet (an annotation names a class defined later) takes the codec when it is.
* **Fields of the type use it at any depth.** `resolve_type` looks the codec of a class up (its own
  `__bsonic_codec__`, its registration, then its bases', in method resolution order) before it
  gives up on the class: in lists, tuples, sets, dicts, embedded documents, `| None`, and unions
  of documents, for native models and `PydanticModel`s alike (before pydantic's JSON form). The
  field's spec is the one a field's own codec makes, so the Rust plans encode and decode it, and
  conditions and update actions encode their values through it, with no change to either. A
  field's own codec (`field(codec=)`, `bsonic.UseCodec(...)`) wins, for the whole value it
  covers. A union of the type with other values (`Millis | str`) is refused as a field codec's is:
  a codec does not say which BSON types it stores, so a read could not tell the members apart.
* **Documents without a model encode instances through it.** The Rust encoder of plain values
  (`client.collection(...)`'s documents, filters and updates, `bsonic.raw_filter()`,
  `bsonic.raw_update()`, pipeline stages, `bsonic.F(...)` paths and `Any` fields) calls
  `codecs.encoding_codec(type(value))` only for a value it would otherwise refuse, after every type it
  stores itself: values of other types pay nothing, and a value of a class with no codec is refused
  as before, never stringified. It runs the codec's `validate()` then `encode()`, and writes what
  `encode()` returns. Reads of plain documents stay plain BSON: nothing guesses a class from a
  stored value.
* **A codec's value is a value, never an operator.** What a codec returns is encoded with the keys
  of models checked (no key starting with `$`, holding a `.`, or empty), even inside a filter or
  pipeline whose own keys are operators: `{"at": {"$gte": Millis(5)}}` keeps its `$gte`, and a
  codec returning `{"$ne": None}` is refused (`InvalidDocumentError`, naming the codec). Typed
  conditions and model writes checked such keys already. A codec that returns a value of its own
  type is refused after 100 levels rather than recursing without end.
* **Not for what bsonic stores itself.** `str`, `int`, `float`, `bool`, bytes, mappings, lists,
  tuples, sets, dates, datetimes, timedeltas, `Decimal`, `UUID`, enums, the types of
  `bsonic.types`, documents and models (and their subclasses) cannot take a codec of their type:
  documents without a model store them as what they are, so a codec of the type would store one
  value in two ways. `register_codec()` refuses them, and a field of such a class that declares
  `__bsonic_codec__` is refused when its model class is created. A field that needs another form
  of such a type keeps `field(codec=...)`.
* **Pydantic's own types stay as they were.** A class that pydantic knows how to serialize (its
  own `__get_pydantic_core_schema__`, a `str` subclass) and that has no codec is still stored as
  pydantic dumps it to JSON. bsonic cannot tell a type whose text form is what the application
  wants stored (a URL, a colour, an IP address) from one whose text form silently differs from
  what other writers store (a timestamp class as RFC 3339 text), so it neither warns nor refuses;
  the pydantic and moving guides name the trap and its fix (a codec of the type). Pydantic still
  validates a field's values as its type says, so a class pydantic does not know needs
  `arbitrary_types_allowed=True` in the model's configuration (or its own core schema), as with
  `UseCodec`.

## Consequences

* A type's codec is said once: its fields, conditions, updates, raw filters, dict-level calls and
  pipelines all store it the same way, and a field declared with the bare type can no longer drift
  into another form.
* Registration order matters, and is checked: registering after a model class that holds the
  type raises, naming the fields, rather than leaving that class storing another form.
* bsonic keeps a third piece of module state, which applications set (once, as they start), and
  which a process never empties: tests that register a codec register a class of their own.
* Model encoding and decoding, and documents of the types bsonic stores, do not change: the
  lookup runs when a class is created, and in the dict-level encoder only where it would refuse a
  value.
