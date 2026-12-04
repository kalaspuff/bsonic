# 0018: No `unsafe` code in either crate

Status: Accepted

## Context

Building model instances from Rust is where bsonic spends most of a read. PyO3's safe API cannot
allocate an instance without calling `object.__new__`, write a slot of a new instance, or bypass a
class's `__setattr__`. With safe calls only, building instances took 21 to 61% longer in the spike
than with a contained `unsafe` module using the class's `tp_alloc`, slot writes at offsets into
new instances and `PyObject_GenericSetAttr`
([docs/design/performance.md](../design/performance.md#unsafe-in-the-binding), decision 9). The
design left that module to the maintainer. dynamoxy and fanferro forbid `unsafe` code in their
crates.

## Decision

Both crates keep `unsafe_code = "forbid"`, and the contained `unsafe` module is declined. Instance
building stays behind the narrow interface of the binding (`crates/bsonic-py/src/instance.rs`:
create an instance, set a field, read a field) as safe PyO3 calls, and bsonic's own code
dereferences no raw pointer, writes at no offset and calls no C API around PyO3.

* **A bug must raise, not crash.** A mistake in `unsafe` code (an offset computed for another
  class, a slot written into an instance that another thread has seen on free-threaded Python, a
  missed reference count) corrupts memory: it takes the process down, or worse, lets it go on
  with corrupted objects. In safe code the same mistake raises an exception, which an application
  can report and survive. A library that reads data from a database into an application's objects
  is a poor place for that risk.
* **The safe path is fast enough.** With safe calls only, the spike built models 2 to 4.4 times
  faster than PyMongo plus Python, and bsonic's benchmark measures the package itself against
  PyMongo with dicts, dataclasses and pydantic ([Performance](../guides/performance.md)).

## Consequences

* `unsafe_code = "forbid"` stays in the `[lints.rust]` table of both crates, and reviews refuse
  `unsafe` blocks; the `unsafe` code of dependencies (PyO3, the driver, `bson`) is theirs to keep
  sound.
* Reads keep paying a call of `object.__setattr__` per field, to set it past the model's own
  `__setattr__` (which validates assignments): the largest of the measured costs (61% in the
  spike).
* A later proposal to allow `unsafe` code needs a new ADR that supersedes this one, with
  measurements of bsonic's own build rather than the spike's.
