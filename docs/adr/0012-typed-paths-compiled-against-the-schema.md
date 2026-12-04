# 0012: Typed paths build conditions and updates, compiled against the model's schema

Status: Accepted

## Context

Applications filter, sort and update models through their fields' paths (`User.age >= 18`,
`User.tags.append(["a"])`), as [docs/design/api.md](../design/api.md) sections 4 and 6.2 describe.
Those paths sit between user input and MongoDB, which reads a dict whose keys start with `$` as
an operator: a filter built from a request body is the classic injection. A value must also be
compared or written as the field stores it (a `date` as a datetime at midnight UTC, a `timedelta`
in milliseconds, a set in sorted order), or a filter misses the documents it means and an update
leaves a value that the field cannot read. And some constraints of a field (`le=150`,
`max_length=20`) depend on the value stored when an update runs, which the client cannot see.

## Decision

* **Values are checked and encoded when a condition or an action is built.** A comparison checks
  the value with the field's type, an action with its type, constraints and validators, so a
  wrong value raises `ValidationError` at the line that built it, before any I/O. The value is
  then encoded by the field's Rust kind (`ValueKind`, the kind of the class's plan) into an
  `EncodedValue`, one BSON value exactly as a document of the model stores it, which the generic
  encoder writes as it is wherever it lands. Keys that MongoDB would read as operators or paths
  are refused at any depth, as in documents.
* **Filters use explicit operators only.** Equality is `{path: {"$eq": value}}`; a set compares
  as `{"$size": n, "$all": [...]}`, in any order; `pull()` of a value removes the elements equal
  to it (`$eq`), also for a document, which `$pull` would otherwise read as a query of its fields;
  a constant in an expression is a `$literal`. Regular expressions are never values: only the
  pattern methods match patterns, and `regex()` takes a `LiteralString`.
* **Conditions are trees, compiled when a filter is needed**, in a context that knows whether a
  path is absolute, relative to the elements of an array (`elem_match()`, `pull()`, `where()`), or
  part of an update, so that a document class's paths (`Line.sku`) work inside those and are
  refused elsewhere, and paths of another model are refused.
* **An array's size is compared exactly.** MongoDB compares lengths only for equality (`$size`);
  the other comparisons test an index (`{"tags.2": {"$exists": true}}`), which MongoDB also reads
  as a key `"2"` of document elements. That form is used where the elements are never documents.
  Elsewhere, `size() > 0` and `size() < 1` have forms that hold for any element, and other bounds
  count with `$expr` at the top of a filter; where neither holds (inside `elem_match()`, through
  an array, after an index), the comparison is refused with what to write instead.
* **Bounds that depend on the stored value are guards.** An action whose result depends on the
  stored value comes with a condition, which the update adds to its filter: `increment(10)` of a
  field with `le=150` needs `{"$lte": 140}`, `append()` to an array with `max_length=` needs room,
  `pop_first()` of one with `min_length=` an element more, and setting a field of an embedded
  document needs the document, so that an update never creates a document or an element the
  model would not. An update whose guard fails changes nothing and raises `ValidationError`.
  Actions that no guard can bound (`mul()` of a bounded number, `pull()` and `discard()` of a
  field with `min_length=`, bounds of `each()` and `where()` paths) are refused.
* **Methods of paths come before field names.** A field named like one (`size`, `set`) is reached
  by `path["size"]`, and paths have no public attributes besides their methods.
* **Typing:** methods that apply to some types only take a protocol as `self`
  (`contains(self: _Elements[E], value: E)`), so type checkers refuse `User.email.contains(1)`;
  indexing takes concrete self types (`Path[list[E]]`, `Path[dict[str, V]]`), since pyright does
  not match a protocol `self` in a subscript.

## Consequences

* Injection through values is refused by types first and by key checks second, and filters match
  what the documents store, also for dates, durations, enums and sets.
* Building a condition costs about 0.45 µs and compiling a filter of three 1.9 µs; an update of
  three actions, built and compiled, 10 µs (CPython 3.15, `timeit`, in the development sandbox).
* Size comparisons of arrays of documents other than with 0 and 1 cannot use an index (`$expr`),
  and some are refused; `raw_filter()` remains for those.
* Guards make an update's outcome depend on the document as stored, which repositories report as
  `ValidationError` for the field rather than storing a value the model cannot read.
