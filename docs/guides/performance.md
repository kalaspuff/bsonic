# Performance

bsonic reads documents into models in Rust: the driver hands over each batch as raw BSON, and a
plan made once per model class builds the instances from it, with no dict in between. Writes run
the other way, from the instance's fields straight to BSON. This page says what that costs the
client, measured against PyMongo and against the other Python ODMs, and how to measure it again.

## What a call costs the client

The CPU time that the client's process spends per call, in bsonic (native models,
`bsonic.PydanticModel`s that bsonic builds, the same pydantic models validated by pydantic on
reads, and dicts) and in PyMongo's `AsyncMongoClient` with the same documents as dicts, as slots
dataclasses an application builds from them, and as pydantic models (`model_validate()` of each
dict, and `model_dump()` to write):

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | bsonic dicts | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 81 µs | 81 µs | 85 µs | 76 µs | 137 µs | 139 µs | 143 µs |
| find 100 | 265 µs | 297 µs | 421 µs | 242 µs | 338 µs | 459 µs | 522 µs |
| find 10,000 | 20.7 ms | 29.8 ms | 43.2 ms | 19.6 ms | 26.1 ms | 41.8 ms | 61.2 ms |
| find 100,000 | 245 ms | 389 ms | 523 ms | 237 ms | 358 ms | 524 ms | 1,069 ms |
| update one by id | 91 µs |  |  | 73 µs | 121 µs |  |  |
| update one by id, computed | 120 µs |  |  | 75 µs | 122 µs |  |  |
| insert one | 83 µs | 89 µs |  | 72 µs | 126 µs | 144 µs | 136 µs |
| insert 1,000 in one call | 6.2 ms | 8.3 ms |  | 1.3 ms | 3.8 ms | 12.0 ms | 7.6 ms |

**Reads.** bsonic builds 100,000 models with 245 ms of the client's CPU: 32% less than
PyMongo spends on dicts of the same documents (358 ms), less than half of what dataclasses built from them
take (524 ms), and under a quarter of what pydantic's `model_validate()` takes (1,069 ms). A model
costs bsonic about what a dict does (237 ms): what is left per document is allocating the objects
Python needs anyway. A read decodes exactly, refusing what does not fit the model, rather than
validating the values again: they were checked when they were written.

**Pydantic models.** bsonic builds 100,000 `bsonic.PydanticModel`s with 389 ms, a little more than
PyMongo's dicts take and 36% of what `model_validate()` of them takes: the model's plan decodes
each value exactly and sets the instance's state as `model_construct()` does, so pydantic
validates nothing again. They cost 1.4 µs per document more than native models, for the
`__dict__` and the set of fields that each pydantic instance has. A model that pydantic validates
on reads (one with validators, or `validate_reads=True`: [pydantic models](pydantic.md#reads-exact-or-validated))
takes 523 ms: Rust decodes the values as for the others, and pydantic's validation of them adds
1.3 µs per document, at 10,000 as at 100,000. The check that refuses `_id` and the fields
bsonic sets as input, in the constructor, `model_validate()` and request bodies, costs reads nothing:
they validate with a validator of their own that leaves it out (with pydantic 2.13 and later). Run
for every document, as in 0.3.0, it took reads of 10,000 to 49.3 ms and of 100,000 to 764 ms, the
garbage collector walking the objects of each call ([#244](https://github.com/kalaspuff/bsonic/issues/244)).
The writes column for those is empty: they write as the others do.

**Writes** build their objects first, as an application does: bsonic's models and pydantic's
check every value as they are made, and a dataclass becomes a dict with `asdict()`. Of the
6.2 ms that 1,000 bsonic models took, building and checking the instances took about 2.4 ms and
`batch_create()` 3.8 ms (measured apart, with the same documents): it runs each instance's hooks
and model validators, sets its automatic fields, encodes it, and binds it to the document it
stored, which an `insert_many()` of dicts (1.3 ms) does not. A model's constructor is written out
for its fields as its first instance is built, and sets a value that its check would keep as it is
(a `str` for a `str` field, say) without running the check. A batch prepares the creates of a
model without `before_save` hooks in one pass, with no coroutine per instance
([#139](https://github.com/kalaspuff/bsonic/issues/139)). Pydantic models write in 8.3 ms,
pydantic validating them as they are built.

**Updates** change one field of a document by its id: by an operator
(`users.update(user_id, User.balance.increment(1), returning=False)`), bsonic models take 91 µs
against PyMongo's 121 µs for the same `$inc`. By a value MongoDB computes from the document
(`User.balance.set(User.balance + 1)`, an update pipeline), they take 120 µs against 122 µs.
That costs more than the operator: bsonic checks the expression against the field's type, and
adds a condition to the filter that the document holds each field the expression reads. A
document stored before such a field was declared reads its default, but the expression would
compute with null and store it, so the update leaves that document alone. The extra condition also
takes MongoDB off its fast path for a filter of the `_id` alone, which the time per call below
shows (219 µs against PyMongo's 186 µs, which sends no such condition).

The documents have 10 fields, one of them an embedded document of four (about 310 bytes of BSON
each), and the reads come from a collection of 100,000 of them; `find 10,000` reads 10,000 in one
query. The figure is the client's CPU time per call (`time.process_time()`, every thread of the
process, bsonic's Rust threads included; the server runs in another process): the median over 7
rounds of the mean of each round, with the garbage collector on and the results freed. The time
per call, round trips to a server on the same machine included, follows the same order but for
the computed update (see above):

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | bsonic dicts | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 140 µs | 140 µs | 143 µs | 135 µs | 185 µs | 187 µs | 190 µs |
| find 100 | 345 µs | 378 µs | 503 µs | 322 µs | 405 µs | 525 µs | 588 µs |
| find 10,000 | 22.6 ms | 31.8 ms | 45.2 ms | 21.5 ms | 28.0 ms | 43.7 ms | 63.1 ms |
| find 100,000 | 264 ms | 408 ms | 542 ms | 256 ms | 376 ms | 543 ms | 1,088 ms |
| update one by id | 161 µs |  |  | 140 µs | 177 µs |  |  |
| update one by id, computed | 219 µs |  |  | 150 µs | 186 µs |  |  |
| insert one | 146 µs | 152 µs |  | 134 µs | 175 µs | 194 µs | 185 µs |
| insert 1,000 in one call | 8.0 ms | 10.0 ms |  | 3.0 ms | 5.4 ms | 13.5 ms | 9.2 ms |

Measured on 14 December 2026 with bsonic's main after the 0.7.3 release (after [#650](https://github.com/kalaspuff/bsonic/pull/650), [#652](https://github.com/kalaspuff/bsonic/pull/652) and [#656](https://github.com/kalaspuff/bsonic/pull/656)), PyMongo 4.20.3 and pydantic 2.14.4 on Python 3.15.0, against a
standalone MongoDB 9.0.8 on the same machine, a VM on Apple silicon with 4 CPUs (the process pinned
to two of them with `taskset -c 2,3`, the server to the other two), with bsonic built as it is published (`--profile dist`).
Each cell is the median of three full runs, which agreed within 4.6% (CPU) and 6.6% (time per
call). Since they were measured before 0.6.0 the cells moved by 3% at most in CPU and 3.4% in
time per call, PyMongo's as much as bsonic's; the published wheels of 0.6.0, 0.7.0 and 0.7.3, measured side by side, cost the same
for every read, and an update by id about 2% more, for the checks of update values that 0.7.2 added. Numbers
on other machines differ; the ratios are what to compare.

## Against other ODMs

The same workload against the Python MongoDB ODMs that applications use today: MongoEngine
(synchronous), Beanie (async, on PyMongo's async client) and odmantic (async, on Motor), with
PyMongo's dicts as the floor that has no model at all. Each ODM is used the way its documentation
recommends, with no PyMongo behind its back: `Document.get()`, `find().to_list()`,
`insert_many()` and `save_changes()` (state management on) in Beanie; `AIOEngine.find()`,
`save_all()` and `remove()` in odmantic; `objects.with_id()`, `objects.no_cache()`,
`objects.insert(load_bulk=False)` and `save()` of a changed document in MongoEngine; `get()`,
`find()`, `batch_create()`, `save()` and `delete(id, returning=False)` in bsonic.
MongoEngine is synchronous: its calls block
the event loop while they run, and are timed as they are. Beanie and odmantic validate every
document they read with pydantic, so "bsonic + pydantic, validated" is the column to compare them
with.

Client CPU per call (`time.process_time()`, every thread):

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | MongoEngine | Beanie | odmantic | PyMongo dicts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 81 µs | 82 µs | 85 µs | 181 µs | 226 µs | 209 µs | 140 µs |
| find one by an indexed field | 88 µs | 88 µs | 93 µs | 172 µs | 178 µs | 207 µs | 140 µs |
| find 100 | 267 µs | 300 µs | 426 µs | 2.8 ms | 1.0 ms | 1.5 ms | 339 µs |
| find 10,000 | 20.6 ms | 29.1 ms | 41.9 ms | 282 ms | 117 ms | 151 ms | 26.7 ms |
| find 100,000 | 239 ms | 382 ms | 510 ms | 3,351 ms | 1,715 ms | 2,103 ms | 353 ms |
| insert one | 83 µs | 89 µs | 89 µs | 154 µs | 231 µs | 236 µs | 127 µs |
| insert 1,000 in one call | 6.3 ms | 8.3 ms | 8.1 ms | 36.3 ms | 26.7 ms | 171 ms | 3.8 ms |
| change a field, save | 100 µs | 106 µs | 115 µs | 148 µs | 316 µs | 229 µs | 126 µs |
| count with a filter | 266 µs | 262 µs | 261 µs | 312 µs | 413 µs | 421 µs | 351 µs |
| delete one by id | 79 µs | 79 µs | 79 µs | 97 µs | 141 µs | 154 µs | 124 µs |

And the time per call, round trips and the server's work included:

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | MongoEngine | Beanie | odmantic | PyMongo dicts |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 140 µs | 141 µs | 143 µs | 229 µs | 278 µs | 284 µs | 187 µs |
| find one by an indexed field | 152 µs | 153 µs | 158 µs | 226 µs | 238 µs | 285 µs | 192 µs |
| find 100 | 349 µs | 381 µs | 508 µs | 2.9 ms | 1.1 ms | 1.6 ms | 406 µs |
| find 10,000 | 22.6 ms | 31.2 ms | 43.9 ms | 284 ms | 121 ms | 153 ms | 28.7 ms |
| find 100,000 | 258 ms | 401 ms | 527 ms | 3,370 ms | 1,751 ms | 2,121 ms | 371 ms |
| insert one | 146 µs | 152 µs | 153 µs | 207 µs | 280 µs | 327 µs | 177 µs |
| insert 1,000 in one call | 8.1 ms | 10.0 ms | 9.8 ms | 37.9 ms | 28.3 ms | 258 ms | 5.5 ms |
| change a field, save | 173 µs | 180 µs | 188 µs | 210 µs | 371 µs | 319 µs | 183 µs |
| count with a filter | 14.7 ms | 14.7 ms | 14.7 ms | 14.7 ms | 14.8 ms | 14.9 ms | 14.8 ms |
| delete one by id | 145 µs | 146 µs | 148 µs | 154 µs | 197 µs | 227 µs | 178 µs |

**Where bsonic is not the fastest.** Against the ODMs, bsonic uses the least client CPU in every
row. Against PyMongo's dicts, which are not an ODM, it is slower where it does work that dicts do
not: inserting 1,000 documents (6.3 ms against 3.8 ms: building and checking the instances, and
binding each to its stored document, [#139](https://github.com/kalaspuff/bsonic/issues/139)), and reading 10,000 and more `bsonic.PydanticModel`s (29.1 ms
and 382 ms against 26.7 ms and 353 ms: the instances pydantic needs, [#140](https://github.com/kalaspuff/bsonic/issues/140)). Time per call follows CPU,
except in `count`, which is the server's scan of 100,000 documents (14.7 ms) for every library: what
differs there is the client's overhead of 261 to 421 µs.

**Why the others cost more** (profiled with `cProfile`, 5,000 documents). MongoEngine builds each
document in Python, field by field: 34 `__setattr__` calls through its field descriptors per
document read. Beanie and odmantic validate each document with pydantic and build it through
their own Python as well (odmantic's `_parse_doc_to_obj` makes dozens of `isinstance()` calls
per document), and Beanie writes through an encoder in Python. odmantic's `save_all()` sends one
`update_one(..., upsert=True)` per document, each through Motor's thread pool, where the others send one
`insert_many`; that is its 171 ms for 1,000 documents. bsonic decodes and encodes in Rust, and
validates a value once, when it is set.

**Where it wins by less.** `delete` by id is 79 µs of CPU in bsonic and 97 µs in MongoEngine, and
a changed field takes 100 µs against MongoEngine's 148 µs, since both are one command and every command costs the client about 70 µs of CPU
whatever it does ([#138](https://github.com/kalaspuff/bsonic/issues/138)). The delete row sends
`deleteOne` (`returning=False`), as the others do; `delete()` by default asks the server for the
deleted document and decodes it, which costs more: timed side by side in one process (documents of
10 fields, the same server), `delete(id)` took 88 µs of CPU and `delete(id, returning=False)` 84 µs ([#141](https://github.com/kalaspuff/bsonic/issues/141)). The gaps are largest where the other ODMs build or
check many objects: 100,000 documents take bsonic 239 ms, Beanie 1,715 ms and MongoEngine 3,351 ms.

Measured on 14 December 2026 with bsonic's main after the 0.7.3 release (after [#650](https://github.com/kalaspuff/bsonic/pull/650), [#652](https://github.com/kalaspuff/bsonic/pull/652) and [#656](https://github.com/kalaspuff/bsonic/pull/656), built with `--profile dist`), PyMongo 4.20.3,
MongoEngine 0.29.3, Beanie 2.2.0, odmantic 1.1.0 (on Motor 3.7.1) and pydantic 2.14.4 on
Python 3.15.0, against a standalone MongoDB 9.0.8 on the same machine (a VM with 4 CPUs on Apple
silicon, aarch64; the process pinned to two of them with `taskset -c 2,3`, the server to the other
two). The figure of each cell is the median over three full runs of the median over 7 rounds, which
take turns between the libraries; the three runs agreed within 7%, but for `insert one`, which the first run measured 15 to 20% higher for bsonic and odmantic. The documents and the method are those of the tables above. The update row changes the age of an instance that was
read, and saves it (reading is not timed; Beanie's `set()` takes 257 µs of CPU against 316 µs of
`save_changes()`). Since 0.7.0 a model that pydantic validates on reads compares its save with the
stored document decoded again without validation, so that what its validators changed is written
([ADR 0062](../adr/0062-what-a-validated-read-changes-is-saved.md)): about 5 µs more per save than
in 0.6.0, measured side by side; the delete row deletes documents that were
inserted before the round, with `delete(id, returning=False)` in bsonic. Your machine will differ: the ratios are what to compare.

```sh
python scripts/mongodb.py run -- uv run --with pymongo --with pydantic --with mongoengine \
    --with beanie --with odmantic python scripts/benchmark_odms.py
```

## Files in GridFS

Uploads and downloads of [GridFS files](gridfs.md) in bsonic and in PyMongo's
`AsyncGridFSBucket`, with chunks of 255 KiB: the throughput (megabytes per second, round trips to
the server included) and the client's CPU time per megabyte, the median of 100 rounds of a 1 MB
file and of 10 rounds of a 100 MB file, the two libraries taking turns. An upload is
`upload(name, data)` and `upload_from_stream(name, data)` from bytes in memory; a download is read
whole with `read()` (PyMongo's `GridOut.read()`), or chunk by chunk with `async for` (PyMongo's
`readchunk()`):

| | bsonic, MB/s | PyMongo, MB/s | bsonic, CPU per MB | PyMongo, CPU per MB |
| --- | ---: | ---: | ---: | ---: |
| upload, 1 MB | 534 | 391 | 0.98 ms | 1.60 ms |
| download whole, 1 MB | 1,276 | 1,379 | 0.50 ms | 0.55 ms |
| download chunk by chunk, 1 MB | 1,647 | 1,382 | 0.37 ms | 0.58 ms |
| upload, 100 MB | 952 | 708 | 0.33 ms | 0.77 ms |
| download whole, 100 MB | 1,384 | 922 | 0.45 ms | 0.68 ms |
| download chunk by chunk, 100 MB | 2,524 | 2,126 | 0.29 ms | 0.36 ms |

How far the process's peak memory rises over an upload and a download (chunk by chunk) of a 200 MB
file, each in a process of its own, from a source that hands out the same 1 MiB block:

| | bsonic | PyMongo |
| --- | ---: | ---: |
| upload | 33 MiB | 135 MiB |
| download | 14 MiB | 28 MiB |

Neither moves with the size of the file (the same for files of 1,000 MB, and uploads of 50 MB): bsonic's upload holds a
batch of about 8 MiB of chunks and the driver's copy of it as it is sent, and its download two
batches, the one handed out and the one read ahead; PyMongo's upload sends up to 48 MB of chunks per
`insert_many`. bsonic builds each chunk's document straight into its BSON bytes, and hands out the
chunks of a download copied once from the batch the server sent, into `bytes`; `read()` copies them
once, into the bytes it returns, most of whose cost is then making a `bytes` of the file's size. A
1 MB file read whole takes bsonic a little longer than PyMongo, for less CPU: each of its two
commands crosses to the runtime's thread and back.

Measured in December 2026 with bsonic 0.2.0 (built with `--profile dist`) and PyMongo 4.20.2 (with
its C extensions) on Python 3.15.0, against a standalone MongoDB 9.0.8 on the same machine as the
tables above, the client pinned to two CPUs with `taskset -c 2,3`. Each cell is the median of three
runs, which agreed within 8% (PyMongo's 1 MB download chunk by chunk within 16%), and within 1 MiB for
the peaks. The CPU time of a large upload depends on the state of the C library's allocator in the
process (each chunk is a buffer of 255 KiB): in one run of nine, bsonic's 100 MB upload took 0.63 ms
per MB (PyMongo's 0.65 ms), and with `MALLOC_MMAP_THRESHOLD_` set it takes about 0.7 ms.

## Why

- **Instances are built in Rust.** A cursor's batch arrives as raw BSON, and the model's plan
  turns each document into an instance, without a dict in between or Python code run per field
  ([architecture](../architecture.md)). PyMongo builds dicts in C, and an application then builds
  its objects from them in Python.
- **No second validation.** A model checks a value when it is set, so a read decodes exactly
  (each BSON type to the field's type) instead of validating the document again, and a write
  encodes the values as the instance holds them, once its model validators have run.
- **The event loop stays free.** Large batches are converted in steps of about 5 ms, between which
  other tasks run, and the next batch of a query is read ahead while the application handles this
  one.
- **Safe code only.** Both crates forbid `unsafe` code: a bug in bsonic raises an exception rather
  than corrupting memory, for a cost that the numbers above include
  ([ADR 0018](../adr/0018-no-unsafe-code.md)).

[docs/design/performance.md](../design/performance.md) has the measurements behind these
choices: the decoders, the encoders, the GIL and free-threaded Python, and the garbage collector.

## Where a command's CPU goes

A command made alone, such as the get by id of the first table, spends about 40% of its client
CPU on the event loop's thread and 60% on the runtime's thread
([concurrency model](../architecture.md#concurrency-model)):

- **The event loop's thread**: bsonic's Python around the call (about 1.5 µs), the native call,
  which encodes the filter and queues the call's task (about 3 µs), asyncio's own loop (its polls
  and callbacks), and building the result from the reply.
- **The runtime's thread**: the driver's work for the command (selecting the server, checking a
  connection out and back in, the implicit session, writing the command and reading the reply,
  about 16 µs), Tokio's scheduler and I/O driver, bsonic's core (about 3 µs), and the kernel's side
  of the socket.
- **Waking threads**: the loop wakes the runtime's thread to send the command, the reply wakes it
  again, and it wakes the loop with the result. Each wakes a thread that sleeps on another CPU,
  which costs the most in a VM. Confined to one CPU (`taskset -c 2`), the same command costs about
  a fifth less: that fifth is these wake-ups, and the cold caches after them.

When many calls are in flight, no thread sleeps between them: 200 `find_one` calls at once cost
about 30 µs each, under half of one made alone. A thread that spins instead of sleeping, or
another Tokio scheduler, does not make a command made alone cheaper; running the driver's I/O on
the event loop's thread, as PyMongo's async client does, would save about a quarter of its CPU,
at costs that [#241](https://github.com/kalaspuff/bsonic/issues/241) weighs (with the
measurements, from `spikes/wakeups`).

## Reading less

When a read needs no model, a collection reads dicts (`client["app"]["users"].find(...)`), and
`find_raw_batches()` hands over the server's batches as BSON, not decoded
([reading and writing documents](reading-and-writing.md)). A query's `batch_size()` sets how many
documents each round trip brings.

A query of a model reads less with `only()`, `exclude()`, `project()`, `read_only()` and `raw()`
([partial and shaped reads](repositories.md#partial-and-shaped-reads)). Client CPU per `all()` of
10,000 documents of the benchmark's model (ten fields, one an embedded document), against a local
MongoDB 9.0 standalone, measured with the `--profile dist` wheel on Python 3.15 (aarch64, 4 CPUs):
the median of 15 calls, over three runs:

| Read | ms per call | Of a whole read |
| --- | --- | --- |
| whole instances | 16.6-17.1 | 1 |
| `read_only()` | 15.9-16.2 | 0.96 |
| `exclude(User.address, User.tags)` | 10.8-10.9 | 0.65 |
| `only(User.name, User.email)` | 6.6 | 0.40 |
| `project(Card)` (two fields) | 3.8 | 0.23 |
| `raw()` (not decoded) | 3.0-3.1 | 0.18 |

`read_only()` saves the copy of each document's bytes and little else; reading fewer fields
saves decoding them, and the server sends less too.

## Measuring again

`scripts/benchmark.py` measures the tables of the first section, and `scripts/benchmark_odms.py` the
second (it takes the same options and installs the same way, with `mongoengine`, `beanie` and
`odmantic` added to the packages; it takes about six minutes). They need a deployment (`scripts/mongodb.py`
starts one), and measure what is installed:

```sh
python scripts/mongodb.py run -- uv run --with pymongo --with pydantic python scripts/benchmark.py
```

`uv run` builds a quicker, less optimized extension than the published one. For numbers to
compare with these, build the wheel as it is published, for the interpreter of the environment it
goes into (wheels are made for one Python version each), and measure on an otherwise idle machine:

```sh
rm -rf target/benchmark
uv venv -p 3.15 target/benchmark/venv
uv run maturin build --locked --profile dist --out target/benchmark -i target/benchmark/venv/bin/python
uv pip install --python target/benchmark/venv target/benchmark/bsonic-*.whl pymongo pydantic \
    mongoengine beanie odmantic
python scripts/mongodb.py run -- target/benchmark/venv/bin/python scripts/benchmark.py
taskset -c 2,3 python scripts/mongodb.py run -- target/benchmark/venv/bin/python scripts/benchmark_odms.py
```

It prints each measurement as it goes, then the tables above. `--documents`, `--sizes`,
`--rounds` and `--seconds` change what it measures, and `--uri` points it at another deployment.

`scripts/benchmark_gridfs.py` measures the GridFS tables, with the same wheel and PyMongo, in about
two minutes; `--small-rounds`, `--large-rounds` and `--peak-size` change what it measures:

```sh
python scripts/mongodb.py run -- taskset -c 2,3 target/benchmark/venv/bin/python scripts/benchmark_gridfs.py
```
