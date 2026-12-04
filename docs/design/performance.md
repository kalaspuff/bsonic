# Decoding and encoding performance

Status: accepted (December 2026), from a spike; the `unsafe` module of decision 9 was declined
([ADR 0018](../adr/0018-no-unsafe-code.md)). [api.md](api.md) follows these decisions. Prototype,
benchmarks and raw results: [spikes/decode](../../spikes/decode/README.md), and for typing,
[spikes/typing](../../spikes/typing/README.md). What the package itself measures against PyMongo is
in the [performance guide](../guides/performance.md).

The usual complaint about MongoDB ODMs for Python is that fetching a lot of data and building
models from it is slow. This spike measured how bsonic should fetch documents, turn them into
model instances, and turn instances back into BSON, against a real mongod. The test document has
a realistic shape of 15 fields, 529 bytes of BSON on average:

* strings, an int32 and an int32-or-int64, a float, bools, two datetimes and an ObjectId;
* a nested document, a list of strings and a list of one to four small subdocuments;
* an optional string.

## Decisions

1. **Fetch raw batches with the official Rust driver.** `find(...).batch()` hands over each
   server reply as it arrived, without a copy per document. Runtime threads never touch Python.
2. **Decode raw BSON straight into model instances in Rust, through a plan resolved once per
   model class.** For each field, the plan holds:
   * the attribute name and the BSON key;
   * the BSON types the field accepts, and its nested plan;
   * its default, and where its value goes on the instance.

   No dicts are built in between, and no Python code runs per document. Each value is checked
   against the field's annotation as it is decoded: a string where an `int` is declared raises,
   naming the field.
3. **Native models keep their values in `__slots__`, not in an instance dict behind Python
   descriptors.**
   * A slot read costs 7 ns. A Python descriptor per field, as dynamoxy's `Attr` is, costs
     72 ns.
   * Installing a `__dict__` from Rust was the slowest way to build an instance, and it slows
     the class's later instances.
   * Typed class paths come from the metaclass, and validation on assignment from the model's
     `__setattr__`, which decoding bypasses.
   * Type checkers still see dynamoxy's API: `Attr[T]`, `field()`, `dataclass_transform`
     ([Typing: slots behind `Attr[T]`](#typing-slots-behind-attrt)).
   * [api.md](api.md) sections 3.1 and 15 describe this design.
4. **Pydantic models are built from Rust the way `model_construct()` builds them, when that is
   exact.** Exact means no validators, `model_post_init`, private attributes, kept extras,
   constraints, or annotations the plan cannot check. Other pydantic models get Rust-decoded
   dicts and one `TypeAdapter(list[Model]).validate_python()` call per batch.
5. **Results reach asyncio through a per-loop port**, a socket pair the loop watches, as in
   dynamoxy's ADR 0010 and fanferro's ADR 0009. A reply's documents are built on the loop's
   thread, in steps of about 5 ms rather than dynamoxy's 1 ms.
6. **Encoding goes through the same plan, in Rust**, straight into the buffers the driver sends.
   Keys of dict values that start with `$` are refused, so that no value is read as an operator.
7. **bsonic has its own ObjectId**, a frozen Rust class: creating one runs no Python code, and
   bsonic does not need the `bson` package.
8. **Wheels are version-specific, not abi3**: cp312 to cp315, plus cp314t and cp315t. The stable
   ABI made the recommended decoding paths 24 to 34% slower, and free-threaded Python has no abi3
   before 3.15's abi3t.
9. **No `unsafe` for building instances.** Both crates keep `forbid(unsafe_code)`, and the
   contained `unsafe` module this spike measured is declined: a bug there would crash the
   process rather than raise ([ADR 0018](../adr/0018-no-unsafe-code.md)). Instance building sits
   behind one narrow interface in `bsonic-py`, of safe PyO3 calls
   ([`unsafe` in the binding](#unsafe-in-the-binding)).
   * With safe PyO3 calls only, decoding into slots models took 25% longer, and pydantic models
     21% longer.
   * Models with their own `__setattr__` took 61% longer: safe code can bypass a model's
     `__setattr__` only through a Python call per field.
   * Even then, safe code was 2 to 4.4 times faster than PyMongo plus Python.

With this design, fetching 100,000 documents took:

* into slots dataclasses: **242 ms**, holding the GIL only while the objects were built;
* through PyMongo's AsyncMongoClient, with dataclasses built in Python: **1.12 s**, holding the
  GIL throughout;
* Motor, plain dicts only: 843 ms;
* into pydantic models: **544 ms**, against **1.97 s** with `model_validate()`.

## Numbers

All numbers come from Linux aarch64 (a VM on Apple silicon, 4 CPUs), CPython 3.15.0 and
MongoDB 9.0.8 on localhost. The machine and the steps are in
[Machine and how to reproduce](#machine-and-how-to-reproduce).

### Fetching and building, end to end

Each cell gives the wall time of `await`ing the whole result (as `to_list()`), then in
parentheses the CPU time spent holding the GIL. That is the CPU of the threads that ran Python
(the event loop's thread, Motor's executor threads). For the runtime-thread rows, it adds the
CPU that runtime threads spent attached.

| | 1 | 100 | 10,000 | 100,000 |
| --- | ---: | ---: | ---: | ---: |
| PyMongo async: dicts | 191 µs (144 µs) | 538 µs (523 µs) | 47.3 ms (55.7 ms) | 624 ms (668 ms) |
| PyMongo async: dicts, then dataclasses in Python | 195 µs (145 µs) | 726 µs (702 µs) | 72.7 ms (79.1 ms) | 1.12 s (1.18 s) |
| PyMongo async: dicts, then pydantic `model_validate()` | 198 µs (149 µs) | 944 µs (933 µs) | 120 ms (127 ms) | 1.97 s (2.05 s) |
| PyMongo async: `RawBSONDocument` (nothing decoded) | 193 µs (144 µs) | 260 µs (207 µs) | 7.6 ms (6.8 ms) | 108 ms (109 ms) |
| Motor: dicts | 225 µs (165 µs) | 635 µs (562 µs) | 49.2 ms (50.8 ms) | 843 ms (836 ms) |
| Rust driver: raw batches, nothing built | 126 µs (27 µs) | 162 µs (28 µs) | 2.8 ms (322 µs) | 42.7 ms (11.7 ms) |
| Rust driver: `Cursor<RawDocumentBuf>`, nothing built | 142 µs (23 µs) | 188 µs (28 µs) | 4.9 ms (343 µs) | 51.7 ms (6.4 ms) |
| Rust driver: dicts | 149 µs (33 µs) | 333 µs (209 µs) | 23.1 ms (23.3 ms) | 286 ms (286 ms) |
| Rust driver: dataclasses, `__dict__` set from Rust | 144 µs (32 µs) | 347 µs (231 µs) | 28.3 ms (28.3 ms) | 382 ms (381 ms) |
| **Rust driver: slots dataclasses** | 140 µs (30 µs) | 300 µs (173 µs) | 19.6 ms (19.3 ms) | 242 ms (242 ms) |
| **Rust driver: pydantic, built as `model_construct()` does** | 146 µs (33 µs) | 366 µs (255 µs) | 41.9 ms (41.8 ms) | 544 ms (544 ms) |
| Rust driver: dicts, built on a runtime thread | 191 µs (50 µs) | 383 µs (235 µs) | 22.8 ms (22.4 ms) | 285 ms (287 ms) |
| Rust driver: dataclasses, built on a runtime thread | 193 µs (50 µs) | 406 µs (267 µs) | 28.3 ms (28.2 ms) | 375 ms (376 ms) |

* **The Rust driver keeps its own work off the GIL.** I/O and the wire protocol run on two Tokio
  threads. Receiving 100,000 documents took them 43 ms, against 108 ms of GIL time for PyMongo
  to receive the same documents as raw documents.
* **PyMongo and Motor hold the GIL throughout.** PyMongo's AsyncMongoClient does all of its work
  on the event loop's thread. Motor runs PyMongo's synchronous client in a thread pool, also with
  the GIL.
* **Raw batches beat `Cursor<RawDocumentBuf>`**, which copies every document.
* **Building on a runtime thread cost the same here**, with `call_soon_threadsafe` as
  `pyo3-async-runtimes` does it, but only because nothing else wanted the GIL. [Awaits](#awaits)
  shows the cost when something does.
* **The fetch rows use the fast paths of decision 9**, which bsonic does not use yet. With safe
  PyO3 calls only, building costs what the decoding table shows.

### Decoding

Nanoseconds per document, decoded from the documents' BSON one after another (what a reply
holds), with the cyclic GC on. The last two columns are at 10,000 documents: on free-threaded
3.15t, and on the stable-ABI (abi3) build. Rows marked "safe PyO3 calls only" use no raw C API:
they create the instance by calling `object.__new__`, fill it with `setattr` (`object.__setattr__`
for pydantic), and build dicts and lists with PyO3's own methods.

| | 1 | 100 | 10,000 | 100,000 | 3.15t | abi3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| dicts: PyMongo `bson.decode_all` (`tz_aware=True`) | 3,594 | 3,415 | 4,316 | 6,178 | 4,594 | |
| dicts: PyMongo `bson.decode_all` (default, naive datetimes) | 3,244 | 3,143 | 4,158 | 6,072 | 4,519 | |
| dicts: Rust | 2,824 | 1,831 | 2,197 | 2,808 | 2,957 | 2,952 |
| dicts: Rust, safe PyO3 calls only | 2,746 | 1,791 | 2,099 | 2,723 | 3,148 | 2,767 |
| dicts: Rust, a new key string per key | 2,647 | 2,523 | 3,592 | 4,114 | 3,546 | 3,869 |
| dicts: Rust, through the `bson` crate's raw iterator | 3,507 | 2,632 | 3,059 | 3,468 | 3,758 | 3,617 |
| dataclass: PyMongo dicts, then `User(...)` in Python | 5,629 | 5,189 | 6,989 | 11,174 | 8,890 | |
| dataclass: Rust plan, `__dict__` built and set from Rust | 2,220 | 2,175 | 2,804 | 3,667 | 3,091 | 3,072 |
| dataclass: Rust plan, `PyObject_GenericSetAttr` per field | 1,696 | 1,621 | 1,919 | 2,511 | 2,557 | 2,229 |
| dataclass: Rust plan, safe PyO3 calls only | 1,927 | 1,788 | 2,064 | 2,566 | 2,530 | 2,336 |
| slots dataclass: PyMongo dicts, then `SlotsUser(...)` | 5,580 | 5,299 | 6,889 | 11,360 | 8,905 | |
| **slots dataclass: Rust plan, slot offsets** | 1,543 | 1,427 | 1,696 | 2,283 | 2,105 | 2,211 ¹ |
| slots dataclass: Rust plan, `PyObject_GenericSetAttr` per field | 1,768 | 1,678 | 1,945 | 2,476 | 2,495 | 2,208 |
| slots dataclass: Rust plan, safe PyO3 calls only | 1,974 | 1,906 | 2,121 | 2,648 | 2,412 | 2,377 |
| pydantic: PyMongo dicts, then `model_validate()` per document | 7,398 | 7,206 | 11,315 | 20,598 | 13,596 | |
| pydantic: PyMongo dicts, then `TypeAdapter(list[...])` | 7,272 | 6,989 | 9,842 | 12,421 | 12,259 | |
| pydantic: PyMongo dicts, then `model_construct()` (nested by hand) | 11,364 | 11,470 | 15,153 | 24,513 | 18,125 | |
| pydantic: Rust dicts, then `model_validate()` per document | 6,362 | 5,652 | 9,593 | 19,836 | 12,299 | 9,833 |
| pydantic: Rust dicts, then `TypeAdapter(list[...])` | 6,236 | 5,235 | 7,165 | 8,922 | 10,069 | 7,952 |
| **pydantic: Rust plan, built as `model_construct()` does** | 2,572 | 2,616 | 3,792 | 5,166 | 3,908 | 4,687 |
| pydantic: Rust plan, safe PyO3 calls only | 3,632 | 3,404 | 4,577 | 6,031 | 4,901 | 5,460 |

¹ The stable ABI hides slot offsets, so this build writes the slots with
`PyObject_GenericSetAttr` instead.

Notes on the table:

* PyMongo's rows decode with `tz_aware=True`, because bsonic returns aware UTC datetimes.
  PyMongo's default, naive datetimes, saves 0.1 to 0.4 µs.
* `model_construct()` alone leaves nested documents as dicts, so that row builds the nested
  models too.
* Rust's ObjectId and `bson.ObjectId` (its slot written from Rust) cost the same to create.

The dataclass rows bypass the class's `__setattr__`. A slots dataclass with a `__setattr__` of
its own (validation on assignment) measured, in a separate run:

| | 1 | 100 | 10,000 | 100,000 |
| --- | ---: | ---: | ---: | ---: |
| PyMongo dicts, then `GuardedUser(...)` in Python (its `__setattr__` runs) | 7,294 | 6,810 | 8,847 | 13,099 |
| **Rust plan, slot offsets** | 1,380 | 1,423 | 1,632 | 2,178 |
| Rust plan, safe PyO3 calls only (a call of `object.__setattr__` per field) | 2,404 | 2,409 | 2,635 | 3,206 |

### Reading fields

Nanoseconds per attribute read on decoded instances: 15 fields of 10,000 instances, each read
once.

| How the instance holds its values | 3.15 | 3.15t |
| --- | ---: | ---: |
| slots, written from Rust | 7.3 | 9.9 |
| instance dict, filled by `PyObject_GenericSetAttr` from Rust | 7.8 | 10.3 |
| instance dict, filled by `__init__` | 10.4 | 12.8 |
| instance dict set as `__dict__` from Rust | 9.9 | 12.6 |
| instance dict set as `__dict__` from Rust on the class's first instances | 17.9 | 21.6 |
| pydantic model (`model_validate()` or built from Rust) | 26.5 | 37.4 |
| a Python data descriptor per field that reads the instance dict (dynamoxy's `Attr`) | 71.7 | 78.0 |

* **CPython optimizes instance attributes for classes whose instances share their keys.**
  Replacing an instance's `__dict__` gives that up for the class.
* **Replacing the dicts of a class's first instances is the worst case.** Later instances of the
  class then took 43% longer to build with `PyObject_GenericSetAttr` (2.9 against 2.0 µs per
  document), and their reads were the slowest of the dict rows. Rust should never set
  `__dict__` wholesale.

### Encoding

| | 1 document | ns per document of 10,000 | 3.15t |
| --- | ---: | ---: | ---: |
| PyMongo `bson.encode`: dicts | 4.2 µs | 4,001 | 4,215 |
| PyMongo: dataclass to dict by hand, then `bson.encode` | 4.8 µs | 4,945 | 5,111 |
| PyMongo: `dataclasses.asdict()`, then `bson.encode` | 20 µs | 18,287 | 20,816 |
| PyMongo: pydantic `model_dump(by_alias=True)`, then `bson.encode` | 6.8 µs | 6,696 | 9,647 |
| Rust: dicts | 1.0 µs | 873 | 2,781 |
| Rust: dataclass plan (attributes read with `PyObject_GenericGetAttr`) | 0.9 µs | 779 | 1,478 |
| Rust: dataclass plan, kept in Rust (no `bytes` objects) | 0.9 µs | 722 | 1,465 |
| **Rust: slots dataclass plan (slots read at offsets)** | 0.7 µs | 592 | 1,350 |
| Rust: pydantic plan | 1.0 µs | 846 | 1,590 |
| Rust, safe PyO3 calls only (`getattr`): dicts | 1.0 µs | 871 | 2,797 |
| Rust, safe PyO3 calls only (`getattr`): dataclass plan | 1.0 µs | 803 | 1,431 |
| **Rust, safe PyO3 calls only (`getattr`): slots dataclass plan** | 1.0 µs | 824 | 1,473 |
| Rust, safe PyO3 calls only (`getattr`): pydantic plan | 1.2 µs | 1,075 | 1,829 |

PyMongo needs a dict per document, so its rows include turning the model into one. Every
encoder's output was checked byte for byte against `bson.encode`. Every Rust row that encodes a
model first checks the object's type: with slots read at offsets, that its real type is the
plan's class or a subtype of it.

### Awaits

Each row is the cost per await. "100 at a time" gathers 100 awaitables. Ping is a round trip to
the server.

| | wall | CPU, all threads | CPU holding the GIL |
| --- | ---: | ---: | ---: |
| `asyncio.sleep(0)` | 1.5 µs | 1.5 µs | 1.5 µs |
| asyncio's `run_in_executor` (a thread and back) | 54 µs | 44 µs | 44 µs |
| Rust no-op through the port, one after another | 46 µs | 35 µs | 19 µs |
| Rust no-op through the port, 100 at a time | 1.5 µs | 1.8 µs | 1.5 µs |
| Rust no-op through `call_soon_threadsafe` from a runtime thread, one after another | 75 µs | 68 µs | 34 µs |
| Rust no-op through `call_soon_threadsafe` from a runtime thread, 100 at a time | 41 µs | 74 µs | 25 µs |
| ping: Rust driver, port | 121 µs | 73 µs | 21 µs |
| ping: PyMongo async | 154 µs | 119 µs | 119 µs |
| ping: Motor | 179 µs | 132 µs | 132 µs |
| ping: Rust driver, port, 100 at a time | 13 µs | 25 µs | 5.0 µs |
| ping: PyMongo async, 100 at a time | 72 µs | 72 µs | 72 µs |
| ping: Motor, 100 at a time | 186 µs | 250 µs | 250 µs |

* **A single await of a Rust future costs a thread round trip.** On this VM, that is as much as
  asyncio's own `run_in_executor`. fanferro measured 14 µs on its machine.
* **Awaits that complete together share the cost**: one wake-up and one drain of the port,
  1.5 µs each.
* **Concurrent pings through the Rust driver hold the GIL for 5 µs each.** PyMongo's
  AsyncMongoClient is bound by the GIL, at 72 µs.

### The GIL, threads and free-threaded Python

Decoding 10,000 documents into dataclasses, in ns per document, with the cyclic GC off so that
its collections don't land on whichever thread runs Python next:

| | 3.15 | 3.15t |
| --- | ---: | ---: |
| on the calling thread, one call | 1,818 | 1,914 |
| on another thread, attached to Python once | 1,845 | 2,211 |
| on another thread, attached once per document | 2,566 | 517,778 |
| on another thread, keeping its thread state, detached between documents | 1,970 | 2,378 |

Decoding on another thread while the event loop's thread runs Python (a busy loop standing in
for other tasks). "Loop's progress" is the busy loop's speed, compared to its speed alone:

| | 3.15: decode time | 3.15: loop's progress | 3.15t: decode time | 3.15t: loop's progress |
| --- | ---: | ---: | ---: | ---: |
| 10,000 documents, attached once | 25.3 ms | 27% | 22.8 ms | 105% |
| 200 documents, attached once per document | 82.0 ms | 101% | 53.0 ms | 103% |
| 200 documents, thread state kept, detached between documents | 18.6 ms | 98% | 0.73 ms | 97% |

100,000 documents split over threads, with the GC on:

| | 3.15 | 3.15t |
| --- | ---: | ---: |
| 1 thread | 409 ms | 221 ms |
| 2 threads | 417 ms | 134 ms |
| 4 threads | 412 ms | 84 ms |

### Building in steps, and the garbage collector

100,000 documents were built into dataclasses while a ticker task slept 1 ms at a time. The gaps
between its ticks show how long the event loop ran nothing else. GC collections were counted with
`gc.callbacks`. Each row is the median of three runs.

| | wall | median gap | longest gap | GC collections | GC time |
| --- | ---: | ---: | ---: | ---: | ---: |
| PyMongo async: dicts | 568 ms | 1.6 ms | 205 ms | 384 | 166 ms |
| Rust: built in one go | 353 ms | 1.6 ms | 326 ms | 1 | 126 ms |
| Rust: built in 1 ms steps | 446 ms | 3.8 ms | 119 ms | 179 | 230 ms |
| Rust: built in 2 ms steps | 355 ms | 7.4 ms | 24 ms | 92 | 136 ms |
| Rust: built in 5 ms steps | 412 ms | 1.6 ms | 74 ms | 38 | 193 ms |
| Rust: built in 10 ms steps | 399 ms | 1.6 ms | 153 ms | 20 | 174 ms |
| Rust: built in 20 ms steps | 293 ms | 1.6 ms | 85 ms | 10 | 76 ms |
| Rust: built in 50 ms steps | 324 ms | 1.6 ms | 241 ms | 4 | 108 ms |

## What each approach costs

| Approach | Speed | Complexity | Correctness |
| --- | --- | --- | --- |
| PyMongo or Motor, models built in Python | The baseline, all of it holding the GIL: dicts 3.4 to 6.2 µs per document; dataclasses 5.2 to 11.4 µs; pydantic validation 7.2 to 20.6 µs | None in bsonic | PyMongo's. Models are as right as the Python that builds them |
| Rust driver, raw batches, dicts built in Rust | Dicts 1.3 to 2.2x faster. The GIL is held only while building | A BSON reader and a dict builder, a few hundred lines | Must match PyMongo's types for every BSON type. The prototype covers the common ones |
| Rust, straight to instances through a plan | 3.2 to 5x faster than PyMongo plus Python | The plan: made in Python from annotations, resolved in Rust. Type checks per kind, nested plans, defaults, undeclared keys | Values are checked against annotations, so instances hold what they declare. `__init__` and `__post_init__` don't run on reads |
| Values in `__slots__` | The fastest to build and to read (7 ns). Fewer GC-tracked objects than instances with a `__dict__` set | The metaclass makes the slots, and a metaclass per concrete model gives the typed paths. The persistence state and raw bytes go in slots too | Instances take no attributes beyond their slots. Two concrete models cannot be combined |
| Values in an instance dict, filled by `setattr` | 10 to 14% slower to build than slots at offsets; reads about the same | None | Fast only while the class keeps CPython's shared keys: never replace `__dict__` |
| A Python data descriptor per field (`Attr` as in dynamoxy) | Reads 10x a slot read (72 ns) | Typed paths on the class for free | Validation on assignment for free |
| Fast paths with `unsafe` (`tp_alloc`, slot offsets, `PyObject_GenericSetAttr`) | Safe PyO3 calls took 21 to 61% longer to build instances, and up to 39% longer to encode | An exception to `forbid(unsafe_code)`: one module, each call with its invariant | Slots are written only into new, unshared instances, at offsets the class's member descriptors give when the plan is made. Slot reads at offsets are sound only when the object's real type is the plan's class or a subtype (checked first, not with `isinstance()`), and only with the GIL |
| Safe PyO3 calls only | 2 to 4.4x faster than PyMongo plus Python | None | A model's own `__setattr__` costs a Python call per field on every read |
| Pydantic, built as `model_construct()` does, from Rust | 2.8 to 4x faster than `model_validate()` on PyMongo dicts | Detecting when it is exact | For exact models only, equal to `model_validate()`: fields, `model_dump()`, `model_fields_set` |
| Pydantic, Rust dicts, `TypeAdapter(list[Model])` | 1.2 to 2.3x faster than `model_validate()` per document on PyMongo dicts | None | Full pydantic validation |
| Results built on runtime threads (`call_soon_threadsafe`) | Awaits 27x slower under concurrency. Attaching per document waits for a busy loop | Simpler than a port | Contends with the event loop for the GIL |
| Results built on the loop's thread, through a port | 1.5 µs per await when awaits complete together | A port per loop (dynamoxy and fanferro have one) | No thread waits for the GIL |
| The stable ABI (abi3) | Decoding 24 to 34% slower on the recommended paths | One wheel per platform instead of six | No slot offsets. Datetimes and reference counts go through function calls |

## The design

### Decoding

* **The plan.** `bsonic.Model`, and the pydantic integration, make a plan when the class is
  created, from the resolved annotations. For each field, the plan holds:
  * its interned attribute name, and its BSON key (aliases such as `_id`);
  * the BSON types it accepts and how they convert:
    * `int` takes int32 and int64;
    * `float` also takes integers;
    * `datetime` takes a BSON datetime and becomes an aware UTC `datetime`;
    * `X | None` takes null;
    * nested models and `list[...]` get nested plans;
  * its default, and where its value goes on the instance.

  Some annotations the plan cannot check: enums, `Literal`, `Decimal`, user types. Those fields,
  and only those, are decoded generically and validated in Python.
* **The walk.** A bounds-checked reader walks each document once.
  * Field lookup tries the field after the previous one first, since documents keep the order
    they were written in. Then it tries a hash map of keys.
  * Strings go through CPython's UTF-8 decoder, which validates them. Datetimes go through the
    datetime C API, with a shared `timezone.utc`.
  * Undeclared keys go into a dict of their own, as dynamoxy's ADR 0020 keeps them, so that
    writes keep them.
* **Instances.** The class's `tp_alloc` creates the instance: what `object.__new__` does,
  without re-checking arguments. The values go into its slots. Neither `__init__` nor
  `__post_init__` runs on reads.
* **Dicts** are built for raw reads and for undeclared keys.
  * They share key strings across a batch. From 100 documents up, a new string per key costs 38
    to 63% more.
  * The `bson` crate's raw iterator was 24 to 44% slower than the hand-written reader: it
    validates UTF-8, and then CPython validates it again. So the hot path walks the bytes itself,
    and the driver's types stay at the edges.

### Where a model keeps its values

dynamoxy makes each field an `Attr` data descriptor: the value on instances, a typed path on the
class, and validation on assignment (dynamoxy's ADR 0006). Decoding there builds each instance's
`__dict__` and installs it. The spike measured both choices, and both cost more than they need
to:

* **Reads through a Python descriptor cost 72 ns**, against 7 to 8 ns for a slot or a plain
  instance attribute. That is ten times more for every field an application reads, on every
  instance.
* **Installing `__dict__` from Rust was the slowest way to build an instance** that the spike
  measured: 2,804 ns per document, against 1,919 for setting the attributes and 1,696 for slots.
  It also makes CPython stop sharing the class's keys, which slows the class's later instances
  by 43% and its reads.

So bsonic keeps the values in `__slots__`, and gives `Attr`'s other two jobs other homes
([api.md section 3.1](api.md#31-fields)):

* **Values.** Slots are C member descriptors: reads run no Python code, and decoding fills them
  directly.
* **Typed paths.** Each concrete model gets a metaclass of its own, whose properties return the
  paths. A metaclass's data descriptors come before the class's own attributes in class attribute
  lookups, and instance attribute lookups never see them.
* **Validation on assignment.** The model's `__setattr__` validates assignments. Writes pay for a
  Python call, but reads, decoding and encoding don't. Stored values were validated when they
  were written, and they are checked against their annotations as they are decoded, so decoding
  bypasses `__setattr__`.
* **Abstract models** declare fields without slots, and the first concrete subclass makes them.
  So a model can combine several abstract bases, which slots alone would refuse (CPython refuses
  a class whose bases both have slots). Two concrete models still cannot be combined.

### Typing: slots behind `Attr[T]`

A prototype ([spikes/typing](../../spikes/typing/README.md)) checked that this keeps dynamoxy's
API for type checkers. To them, `Attr[T]` is a descriptor, with overloaded `__get__` and a
`__set__` declared under `TYPE_CHECKING`, and `Model` carries `dataclass_transform` with
`field()` as its field specifier.

pyright 1.1.414, mypy 2.4.1 and pyrefly 1.5.2, targeting Python 3.12, agreed on everything the
prototype checks:

* `User.age` is `Attr[int]`, `ada.age` is `int`, and `User.age > 3` is a `Condition`;
* fields inherited from abstract bases, and optional fields, are typed the same way;
* refused: `User(name="Ada", age="3")`, `User.age > "3"`, `ada.age = "3"`, a missing required
  field, a misspelt keyword, a positional argument, and a misspelt attribute on the class or an
  instance.

All three accept `User.age == "3"` and `User.age != "3"`. Comparing with `==` falls back to
`object.__eq__`, which takes any object, so type checkers cannot refuse it. The prototype refuses
it at runtime, when the condition is built, as it refuses every value of the wrong type. That
matches what api.md promises, which is `>` and its siblings.

At runtime (CPython 3.15, ns per operation, without the loop's own cost):

| | slots dataclass | prototype model |
| --- | ---: | ---: |
| read a field (`ada.age`) | 2.7 | 2.7 |
| look up a method on an instance (`ada.greeting`) | 18.1 | 22.8 |
| the path (`User.age`) | | 94 |

* **Field reads cost the same as in a slots dataclass.**
* **Method lookups on instances cost 5 ns more**, because of the model's `__getattr__`. It runs
  only for an empty slot, to name a field that a partial read left out.
* **A metaclass `__getattribute__` was tried first.** It made every class attribute lookup cost
  171 ns, `User.find` included, and the per-class metaclass removed that cost.

Other class attribute lookups (`User.greeting`, `User.find`) cost what they cost on any class from
Python 3.14 on, but about 9 ns more on 3.12 and 3.13. Those versions don't specialize an attribute
load on a class whose metaclass is not `type`: `dis` shows a generic `LOAD_ATTR` where a plain
class gets `LOAD_ATTR_CLASS`. 3.14 added `LOAD_ATTR_CLASS_WITH_METACLASS_CHECK`. Any metaclass
costs this, a bare `class M(type): pass` too, so it is not the price of one per model. One run on
each version, in ns per lookup:

| `User.greeting` | 3.12 | 3.13 | 3.14 | 3.15 |
| --- | ---: | ---: | ---: | ---: |
| slots dataclass | 3.9 | 2.8 | 4.4 | 2.3 |
| prototype model | 12.4 | 12.1 | 4.5 | 2.5 |

The prototype ran on CPython 3.12 to 3.15, with annotations evaluated eagerly (`from __future__
import annotations`, and 3.12 and 3.13) and deferred (3.14 and later).

### `unsafe` in the binding

Both crates have `unsafe_code = "forbid"`, as dynamoxy and fanferro do. PyO3's safe API has no
way to:

* allocate an instance without calling `object.__new__`;
* write a slot of a new instance;
* bypass a class's `__setattr__` (`PyObject_GenericSetAttr`).

The decoding table measures what that costs:

| | slot offsets | safe PyO3 calls only |
| --- | ---: | ---: |
| slots dataclass | 1,696 ns | 2,121 ns (+25%) |
| slots dataclass with its own `__setattr__` (separate run) | 1,632 ns | 2,635 ns (+61%) |
| pydantic, built as `model_construct()` does | 3,792 ns | 4,577 ns (+21%) |
| dicts | 2,197 ns | 2,099 ns (the same) |

**Decided: `forbid(unsafe_code)` stays** ([ADR 0018](../adr/0018-no-unsafe-code.md)). Instance
building sits behind one narrow interface in `bsonic-py`, which the decode and encode plans call
and nothing else does:

* **`new_instance(plan)`** returns an empty instance of the plan's class, without `__init__`. It
  calls `object.__new__(cls)`.
* **`set_field(instance, field, value)`** writes a field of an instance that `new_instance`
  returned, bypassing the class's `__setattr__`. It calls `object.__setattr__`.
* **`set_pydantic(instance, values, fields_set)`** sets `__dict__` and the three slots that
  `model_construct()` sets, calling `object.__setattr__` four times.
* **`get_field(instance, field)`** reads a field for encoding. It uses `getattr`.

These are the "safe PyO3 calls only" rows. Models with validation on assignment decoded in
2.6 µs per document, against 8.8 µs for PyMongo plus Python.

The contained `unsafe` module that was proposed would have replaced these four functions and
nothing else. It was declined, since a mistake in it would corrupt memory rather than raise, and it
is recorded here with the invariants it would have needed:

* the class's `tp_alloc`;
* slot writes at offsets, which come from the class's member descriptors when the plan is made.
  The plan refuses a field whose member descriptor is not an object slot.
* `PyObject_GenericSetAttr`;
* slot reads at offsets.

Each would carry the invariant that makes it sound. Writes go only into an instance that is new,
and no other thread has seen it, even on free-threaded Python. Reads at offsets need two
conditions:

* **The object's real type is the plan's class or a subtype of it**, checked with
  `PyType_IsSubtype` before the first read. Subtypes keep their bases' slots at the same
  offsets. An object of another type has other memory there: `encode_model(5, plan)` would read
  past a small int. `isinstance()` is not enough, since it also believes an object's
  `__class__`, which `Mock(spec=User)` fakes.
* **The GIL is enabled.** On free-threaded Python, another thread may replace and free a slot's
  value between a raw read and its reference count increment. There, `get_field` keeps reading
  through the member descriptors (`getattr`): 9% slower than offsets on 3.15t (1,473 against
  1,350 ns), where it is needed, and 39% slower on 3.15.

Dicts and lists cost nothing extra in safe code, so they stay safe either way.

### Pydantic

**Exact models are built from Rust**, recursively, the way `model_construct()` builds them. A
model is exact when it has:

* no `field_validator`, `model_validator`, `model_post_init` or private attributes;
* no `extra="allow"`, `Field` constraints or default factories;
* only annotations the plan checks.

Rust sets `__dict__`, then the `__pydantic_fields_set__` slot (the fields the document had), and
the `__pydantic_extra__` and `__pydantic_private__` slots.

The prototype checked the result against `model_validate()`: the fields, `model_dump()` and
`model_fields_set` are equal.

**Every other model is validated by pydantic**, fed Rust-decoded dicts in one
`TypeAdapter(list[Model]).validate_python()` call per batch.

Pydantic's attribute reads cost about 3.5 times a slot read, however the instance was built.

### The asyncio bridge, and where conversion runs

Rust futures run on the Tokio runtime, and their results come back through a port per event
loop. The first result after a drain writes a byte to a socket pair that the loop watches. The
loop's thread then builds every queued result.

Runtime threads never attach to Python:

* With the GIL, attaching from a runtime thread for every result made concurrent awaits 27x
  slower.
* Attaching per document while the loop's thread runs Python makes each attach wait for the loop
  to give up the GIL: 82 ms for 200 documents.
* Building a batch on another thread, attached once, saves the loop nothing with the GIL. The
  loop's thread stops while the other thread holds the GIL.

A reply's documents are built on the loop's thread in steps, with the port scheduling the next
step through `loop.call_soon`. Built in one go, 100,000 documents stalled other tasks for 326 ms.

The step budget should be a few milliseconds, not dynamoxy's 1 ms:

* Collections run between steps and walk the new objects again. 1 ms steps took 26% longer
  (179 collections against one).
* Between 2 and 20 ms, the totals (293 to 412 ms) and the longest gaps (24 to 153 ms) depend more
  on when CPython's older-generation collections fall than on the budget.

5 ms is a reasonable start, to measure again in bsonic's own bridge.

### The garbage collector

Every instance, nested model and list is a GC-tracked container. Building 100,000 documents
creates 750,000 of them (slots models) to 1.7 million (pydantic). CPython 3.15 has a generational
collector, with a young collection every 2,000 net new containers.

* **A collection cannot interrupt a Rust call.** Decoding a batch in one call makes one young
  collection due, which runs at the next bytecode.
* **Python code that builds models collects every 2,000 containers.** Those collections promote
  everything into older generations, which are walked again and again. Per document, PyMongo
  plus Python cost twice as much at 100,000 documents as at 100.
* **Fewer containers are cheaper.** Slots models made 7.5 tracked objects per document here,
  models whose `__dict__` was set 12.1, and pydantic 16.6. bsonic's ObjectId holds no
  references, so it can be untracked when it is created (PyO3 makes every class a GC type).
* **The older generations' pauses stay**, whichever library builds the objects: 205 ms for
  PyMongo above.
  * Applications that keep large results alive can `gc.freeze()` them. bsonic shouldn't change
    the collector's settings.
  * Disabling the collector around a conversion only moves its work. It only seems to save that
    work when the objects are freed before the next allocation.

### Encoding

The plan drives encoding too:

* Values are read from the instance, checked against the field's kind, and written in the plan's
  order into one buffer. The driver sends that buffer as an OP_MSG document sequence.
* int32 is written when the value fits, as PyMongo does.
* Datetimes become milliseconds. Naive datetimes are taken as UTC.
* Dict values are encoded generically, refusing `$`-prefixed keys and NUL characters in keys.

Building by hand the dict that `bson.encode` needs already cost 0.5 to 0.9 µs across runs. That
is about as much as Rust's whole encoding of the model (0.6 to 0.8 µs). Through `asdict()` or
`model_dump()` it costs several times more. So PyMongo's encoder has nothing to offer here.

### Free-threaded Python

The prototype runs on 3.15t (`gil_used = false`), and every check passes there.

**Single-threaded, 3.15t costs more.**

* Decoding cost 3 to 35% more than on 3.15: slots models 2,105 against 1,696 ns, pydantic 3,908
  against 3,792, dicts 2,957 against 2,197.
* Encoding cost 1.7 to 3.2 times more: slots models 1,350 against 592 ns, dicts 2,781 against
  873. It stayed faster than PyMongo's on 3.15t.
* PyO3 does reference counting through function calls on free-threaded builds. Holding one
  critical section per container did not change the encoding numbers, since PyO3's iterators
  otherwise take one per item. The rest of the cost is an [open item](#open-items).

**Without a GIL, conversion on other threads costs the loop nothing.**

* A busy loop kept 97 to 105% of its speed while another thread decoded.
* 100,000 documents decoded in 84 ms on 4 threads, against 221 ms on one. With the GIL, 3.15
  took 409 to 417 ms however many threads it used.

Two rules follow:

* **Runtime threads that call into Python must keep a thread state.** Attaching from a thread
  without one creates and destroys a thread state each time, which cost 0.5 ms per attach on
  3.15t.
* **Building results off the loop's thread pays only without a GIL.**

bsonic should support 3.14t and 3.15t from the start, with the same port design. It can build
large replies on runtime threads there later.

### The stable ABI

The scaffold builds `bsonic._core` for the stable ABI (abi3, CPython 3.12 and later). The fast
paths need CPython's non-limited API:

* the datetime C API (abi3 calls `datetime(...)`);
* slot offsets, from the member descriptors' layout;
* inline reference counting (PyO3 calls functions for it under abi3).

Built for abi3, the prototype decoded the recommended paths 24 to 34% slower than the
version-specific build:

| | version-specific | abi3 |
| --- | ---: | ---: |
| dicts | 2,197 ns | 2,952 ns |
| slots models | 1,696 ns | 2,211 ns |
| pydantic models | 3,792 ns | 4,687 ns |

Free-threaded builds cannot use abi3 at all before 3.15's abi3t. Calling the datetime type with
vectorcall would win some of the cost back under abi3, but not the slots.

Version-specific wheels, six per platform (cp312, cp313, cp314, cp314t, cp315, cp315t), are the
price of the fast path, and are what this proposal recommends.

## Open items

* **Encoding on free-threaded Python** took 1.7 to 3.2 times longer than on 3.15. PyO3's
  out-of-line reference counting explains part of it, and the rest is to profile in bsonic's own
  encoder.
* **The step budget** of about 5 ms is to measure again in bsonic's own bridge.

## Machine and how to reproduce

The machine and software:

* Linux 6.18 aarch64, a VM on Apple silicon with 4 CPUs and 8 GiB available to the sandbox.
* CPython 3.15.0 and 3.15.0 free-threaded, uv's builds.
* MongoDB Community Server 9.0.8: the Ubuntu 24.04 aarch64 build, standalone, WiredTiger with a
  1 GB cache, on localhost.
* PyMongo 4.20.2 with its C extensions, Motor 3.7.1, pydantic 2.14.4 (pydantic-core 2.50.5).
* The Rust driver `mongodb` 3.10.2 with `bson` 3.1.0, Tokio 1, PyO3 0.30.1, Rust 1.99 and 1.100,
  fat LTO.

How the numbers were taken:

* Each number is the median of repeated runs, with results freed outside the timed region.
* Two full runs of the decoding table agreed within 10%. The GC-heavy measurements (100,000
  documents, steps) vary more.
* A thread round trip costs about 55 µs on this VM, more than on bare hardware.

To reproduce:

```bash
cd spikes/decode
uv venv -p 3.15 .venv && source .venv/bin/activate
uv pip install maturin pymongo motor pydantic
mongod --dbpath /tmp/mongo-data --bind_ip 127.0.0.1 --fork --logpath /tmp/mongod.log
python bench/seed.py           # 100,000 documents in bsonic_spike.users
bench/run_all.sh               # check.py, then every benchmark: results/*.json
python bench/report.py         # the tables above, from results/*.json
```

Other variants:

* `bench/run_all.sh --abi3` measures the stable-ABI build.
* The same steps in a `uv venv -p 3.15t` environment measure the free-threaded build;
  `--no-fetch` skips the server.

[spikes/decode/README.md](../../spikes/decode/README.md) describes the files.
