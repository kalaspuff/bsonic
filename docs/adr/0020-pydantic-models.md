# 0020: Pydantic models built in Rust when exact, validated by pydantic otherwise

Status: Accepted

## Context

Applications that serve APIs keep their data in pydantic models, and dynamoxy's
`PydanticModel` lets such a model be stored as it is. bsonic's model layer
([ADR 0010](0010-models-in-slots-built-by-rust-plans.md)) keeps values in slots and builds
instances in Rust; pydantic keeps them in each instance's `__dict__`, and builds instances by
validating input in its own Rust core. The design ([api.md section 3.14](../design/api.md#314-pydantic-models))
asked for a `bsonic.PydanticModel` that is a real pydantic model and a bsonic model, with reads
that build exact models without validating them again, and found a model built as
`model_construct()` builds one at 3.8 µs per document in a spike, against 11.3 µs for PyMongo's
dicts validated with `model_validate()`. pydantic stays an optional dependency, and `unsafe`
code stays forbidden ([ADR 0018](0018-no-unsafe-code.md)).

## Decision

* **`PydanticModel` is a `BaseModel` with bsonic's persistence methods** (those of
  `bsonic.Model`, from a shared base) and a metaclass derived from pydantic's. Field options are
  `Annotated` markers (`bsonic.Unique()`, `bsonic.StoredName(...)`, ...); class keywords, indexes
  and shard keys are the native models'. pydantic is imported when `bsonic.PydanticModel` is
  first used, by the package's `__getattr__`.
* **Class attributes are paths.** Each field's class attribute is a descriptor without `__set__`
  that returns the field's path on the class; an instance's `__dict__` wins over it, so values
  read as pydantic reads them. While pydantic builds a class, which reads `getattr(cls, name)`
  for every field to find defaults, the paths raise `AttributeError` as pydantic's deleted
  class attributes do. Type checkers see the fields' values on the class, so `bsonic.attr()`
  types a path for them and returns it at runtime.
* **Values are pydantic's, bsonic's state is in slots.** The instance's `__dict__` holds the
  field values, and slots of `PydanticModel` hold what bsonic keeps (the undeclared keys, the
  stored document's bytes and the repository): pydantic's validated assignment of an
  `extra="allow"` model moves every other key of `__dict__` into its extra values. A plain
  pydantic model that a document embeds keeps its undeclared keys in `__dict__`, which
  comparisons and `model_dump()` leave out; an `extra="allow"` one keeps them among its private
  attributes instead, since its validated assignments move the rest of `__dict__` to its extra
  values. bsonic never reads its own state from the extra values, which a request sets.
* **Exact models are built in Rust**, by the class's `DocumentPlan`: each value is decoded
  exactly, and the instance's `__dict__`, fields set, extra values and private attributes are
  set as `model_construct()` sets them. A model is exact when validating a document that bsonic
  wrote gives what building it does. Validators, `model_post_init()`, private attributes,
  `extra="allow"`, configuration and metadata that change values (`str_strip_whitespace`,
  `use_enum_values`, `AfterValidator`, ...), `validate_default`, default factories that take the
  validated data and the class keyword `validate_reads=True` make a model *validated*. Unlike
  the design's first rule, constraints do not: they are checked when values are set, and not on
  reads, as for native models. Neither do default factories without arguments, nor types that
  bsonic does not decode itself (below).
* **Validated models are validated by pydantic, one document at a time, in lax mode.** Rust
  decodes each value exactly, as for an exact model, and hands pydantic a dict of them under the
  keys its validator reads (aliases where the configuration says so). Lax rather than strict, as
  the design had it: the stored forms of types that bsonic does not know are JSON values
  (`"10.0.0.1"` for an `IPv4Address`), which strict mode refuses, while the types that Rust
  decodes are exact already. One `validate_python()` per document rather than a
  `TypeAdapter(list[Model])` per batch: a batch call fails as a whole, where each document must
  fail alone (`on_decode_error="skip"`), and called from Rust it saves nothing (see
  Consequences). With `validate_reads=True`, the exact pydantic models that a document embeds are
  validated too, each from its fields' names (`by_alias=False, by_name=True`).
* **Types bsonic does not know are stored as pydantic dumps them to JSON**
  (`TypeAdapter(T).dump_python(value, mode="json")`), and read back through the same adapter's
  validation: `HttpUrl`, `EmailStr`, IP addresses, fixed tuples, dicts with keys other than
  strings, dataclasses and `RootModel`s. Exact models validate only these values on reads.
  `SecretStr` and `SecretBytes` are stored as their values, which their JSON form masks. Unions
  that a stored value cannot tell apart are refused when the class is created, as for native
  models, and so are discriminators that are functions and `NaiveDatetime`.
* **Writes go through the native path.** The plan encodes the fields (and the extra values of an
  `extra="allow"` model, whose keys it checks as it checks a dict's); model validators run again
  before each write, on the values it stores; update actions check their values with the field's
  schema, taken from the model's core schema without the validators that need a
  `ValidationInfo`; and after a write the instance holds its datetimes as stored.

## Consequences

* Measured with `scripts/benchmark.py` on the published build (Python 3.15, MongoDB 9.0, the
  benchmark's model of 10 fields and an embedded document): reading 100,000 documents costs the
  client 388 ms of CPU for an exact model and 470 ms for a validated one, against 1,066 ms for
  PyMongo with `model_validate()`, 373 ms for PyMongo's dicts and 251 ms for a native model.
  Building and inserting 1,000 instances costs 8.0 ms, against 7.6 ms for native models.
* Validating each document in a call of its own costs what one call for a whole batch does:
  1.5 µs per document of the benchmark's model when Rust (or `map()`) makes the calls, against
  1.7 µs in one `TypeAdapter(list[Model]).validate_python()` call (100,000 documents, without
  I/O). The same calls from a Python loop cost 2.6 µs, because the cyclic garbage collector runs
  between them; Rust runs no bytecode between documents, so the collector waits until the batch
  is built.
* Validated models cost about a fifth more to read than exact ones (0.8 µs per document), less
  than the design expected; the exactness rule stays, since it skips work that cannot change the
  result.
* Models with validators run them on every read, including validators that normalize values;
  `validate_reads=True` makes a model check its constraints on reads (native models take the
  keyword too).
* A field without a default that overrides one with a default (a model's own `id`) needs
  `= Field()` for pyright: `id: Annotated[str, bsonic.Id()] = Field()`.
* The extra requires pydantic 2.11 or later, the oldest release tested (on Python 3.12): its
  `validate_by_name` and `validate_by_alias` settings say which keys validated reads hand over,
  and releases before 2.10 lack the classes' `__pydantic_fields__`, which bsonic reads.
