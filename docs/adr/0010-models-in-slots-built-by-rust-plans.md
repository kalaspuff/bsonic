# 0010: Model values in slots, read and written by a Rust plan per class

Status: Accepted

## Context

Models are what applications touch most: every field read, every instance a query returns.
dynamoxy keeps values in an instance dict behind a Python descriptor per field, which costs a
Python call on every read (72 ns, against 4 ns for a slot) and builds each instance through
Python code. The model layer's design ([docs/design/api.md](../design/api.md) sections 3 and 15)
and its spikes ([docs/design/performance.md](../design/performance.md)) measured the options:
slots read fastest, a metaclass of each concrete class can answer `User.age` with a typed path
without slowing anything else, and building instances from Rust through a plan per class reads
documents 3 to 5 times faster than PyMongo plus Python. Type checkers have to see the same API
as dynamoxy's (`Attr[T]` annotations, `field()` specifiers), and `unsafe` Rust is forbidden.

## Decision

* **Values live in `__slots__`.** The metaclass turns the fields a class body annotates
  `Attr[...]` into slots of the first concrete class that declares them (abstract classes have
  none, so that several combine), plus bsonic's own: the undeclared keys of a stored document,
  and for models the document's bytes as read and the repository. Other annotations are refused:
  type checkers would take them for constructor arguments.
* **Paths come from a metaclass of each concrete class**, whose properties return the fields'
  paths. Their getters are the `get` of a dict that maps the class to the path, so a lookup runs
  no Python code; a subclass's metaclass derives from its base's.
* **Validation is Python's**: the schema resolves each annotation once into a check, which the
  constructor and `__setattr__` run (types, constraints, validators, normalizing values to what
  a read returns: datetimes to UTC milliseconds, `StrEnum` members to `str`). Ambiguous unions
  and unsupported types are refused when the class is created.
* **Reading and writing is Rust's**, through a `DocumentPlan` per class that the schema defines:
  the fields' stored names and *kinds*, their defaults, the embedded documents' plans and the
  entities of polymorphic models. Decoding checks each stored value against its kind as it
  converts it and builds the instance without `__init__`; a document that does not fit raises
  `DocumentDecodeError` naming each field and the stored BSON type, never values. Encoding
  checks the values again (lists change after validation) and refuses keys that start with `$`
  or contain `.` in every value it writes.
* **Instances are built through a narrow interface** (`instance.rs`): `object.__new__`,
  `object.__setattr__` and `object.__delattr__` on slots, and attribute reads. Reads of bsonic's
  own slots go through `object.__getattribute__`: through the class, an empty slot would call
  the class's `__getattr__` (which raises the helpful `FieldNotLoadedError`), at 0.7 µs.
* **Undeclared keys are kept** in their own slot and written back, so a model that declares
  fewer fields than a document has never loses data.
* **Type checkers see a `dataclass_transform`** base (`bsonic.Document`) with `field()` and the
  other specifiers, and `Attr[T]` as a descriptor whose `__get__` gives the value on instances
  and the path on the class. The inherited `id` is typed `Any` for them, since `Any` is the only
  declaration whose override by `id: Attr[str]` pyright, mypy and pyrefly all accept; a model
  that wants its ObjectId typed redeclares it.

## Consequences

* Measured in the development sandbox (`timeit`, best of several runs) on CPython 3.15 and
  3.12, which agree within 10%: reading a field costs what reading a plain attribute does (8 ns
  per `timeit` statement), and `User.age` 23 ns, against 7.6 ns for a plain class attribute.
  With a model of nine fields and an embedded document, an assignment takes 0.27 µs and the
  constructor 1.7 µs; decoding a document into an instance 1.07 µs, against 1.3 to 1.6 µs for
  the same document into a `dict`; encoding 0.6 µs, against 0.4 µs from a `dict`.
* Instances have no `__dict__`: other instance attributes need a slot of their own
  (`__slots__ = ("_cache",)`).
* Decoding never runs model code, so `__init__` overrides and validators do not see read
  documents; `@bsonic.upgrade` classmethods handle documents that do not fit.
* Adding a field type means a kind in `plan.rs`, its decoding and encoding, and its check in
  `_schema.py` (AGENTS.md has the checklist); a codec covers types that need no Rust.
* Models that do not redeclare their id see `user.id` as `Any` in type checkers.
