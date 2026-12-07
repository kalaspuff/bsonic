# 0043: `bsonic.schema_of()` describes what a model class declares

Status: Accepted

## Context

Tools that work on any model (admin pages, serializers, documentation generators, migration scripts,
API layers that decide what a client may sort by) need to ask a model class what it declares. bsonic
had `plan_indexes()` for indexes, `declared_models()` for the classes and `bsonic.path()` for a path
by name, but the fields (stored name, type, default, constraints, options) lived in private
structures (`__bsonic_infos__`, the internal `Schema` with its checks, native plans) that no
application could rely on ([issue 126](https://github.com/kalaspuff/bsonic/issues/126)). dynamoxy has
`schema_of(Model)`; Beanie and MongoEngine offer `get_settings()`, `link_fields` and `_fields`.

## Decision

`bsonic.schema_of(model)` returns a `ModelSchema`: frozen dataclasses of plain data, the same for
`Model`, `Document`, `PydanticModel` and the plain pydantic models that models embed. The names are
what the project commits to:

* **`ModelSchema`**: `model`, `kind` (`"model"` or `"document"`), `pydantic`, `abstract`, `collection`,
  `database`, `id` (the id field's name), `fields` and `properties` (read-only mappings by Python
  name, in declaration order; `properties` are the `@bsonic.stored` ones), `indexes`, `shard_key`,
  `entity`, `type_attribute`, `entities` (name to class), and the class options `undeclared`,
  `validate_reads`, `on_decode_error`, `change_stream_images` and `repository`;
  `by_stored_name(key)`.
* **`FieldSchema`**: `name`, `stored_name`, `type`, `declared_in`, `required`, `init`, `has_default`,
  `default`, `default_factory`, `factory_takes_values`, `role`, the constraints (`min_length`, `max_length`, `pattern`, `ge`,
  `gt`, `le`, `lt`, `subtype`, `validators`), the options (`unique`, `index`, `immutable`, `secret`,
  `repr`, `read_names`, `discriminator`, `on_delete`, `description`) and `reference` (the model a
  field of references points to).
* **`TypeSchema`**: `kind` (a closed set of names: `"str"`, `"int"`, ..., `"list"`, `"dict"`,
  `"document"`, `"union"`, `"tagged"`, `"enum"`, `"literal"`, `"ref"`, `"codec"`, `"any"`), `name`,
  `nullable` (`X | None` is the kind of `X` with `nullable=True`), `bson` (the BSON types it is
  stored as), and what the kind needs: `element`, `members`, `classes`, `discriminator`, `model`,
  `enum`, `values`, `codec`.
* **`IndexSchema`** and **`ShardKeySchema`**: the indexes as `client.ensure_indexes()` creates them
  (the data `plan_indexes()` compares with), and the shard key with stored paths.

Properties of the view:

* **Read-only and without I/O.** The dataclasses are frozen, the mappings are `MappingProxyType`s and
  index filters are copied read-only; the internal schema, plans, check functions and hooks are not
  in it. The only callables are the ones the application declared (`default_factory`, `validators`).
* **Built on each call**, from the cached internal schema; indexes and entities are looked up again,
  since subclasses can be created at any time. The result is therefore a snapshot, never stale
  in a way the caller cannot see, and no cache needs invalidating when a class is created. Equality
  is identity (`eq=False`): the dataclasses hold callables and arbitrary defaults.
* **The value of `kind` is the contract, not the native plan's `Kind`**: a new field type adds a
  name to `TypeKind`; consumers should treat unknown kinds as opaque.
* **Readable text**: `repr()` of a `ModelSchema` is a table of its fields, indexes, shard key and
  entities (a secret field's default is not shown), so an agent can print it.
* The existing internal `bsonic._schema.schema_of` keeps its name and stays private.

## Consequences

* New field options add a field to `FieldSchema` (and its text); AGENTS.md's checklists mention it.
* Not in the first version: hooks and validators of the model, delete rules that other models declare
  against it (`ModelSchema` shows the rules a model's own fields declare), and encoding/decoding of
  instances (`to_document()`/`from_document()` do that). Each can be added without renaming.
