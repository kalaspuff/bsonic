# Performance

bsonic reads documents into models in Rust: the driver hands over each batch as raw BSON, and a
plan made once per model class builds the instances from it, with no dict in between. Writes run
the other way, from the instance's fields straight to BSON. This page says what that costs the
client, measured against PyMongo, and how to measure it again.

## What a call costs the client

The CPU time that the client's process spends per call, in bsonic (native models,
`bsonic.PydanticModel`s that bsonic builds, the same pydantic models validated by pydantic on
reads, and dicts) and in PyMongo's `AsyncMongoClient` with the same documents as dicts, as slots
dataclasses an application builds from them, and as pydantic models (`model_validate()` of each
dict, and `model_dump()` to write):

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | bsonic dicts | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 101 µs | 102 µs | 104 µs | 97 µs | 138 µs | 140 µs | 143 µs |
| find 100 | 287 µs | 316 µs | 418 µs | 264 µs | 335 µs | 458 µs | 519 µs |
| find 10,000 | 20.6 ms | 29.3 ms | 38.9 ms | 20.2 ms | 25.7 ms | 41.1 ms | 60.5 ms |
| find 100,000 | 238 ms | 361 ms | 462 ms | 239 ms | 335 ms | 499 ms | 1,004 ms |
| insert one | 107 µs | 112 µs | | 95 µs | 126 µs | 144 µs | 137 µs |
| insert 1,000 in one call | 6.5 ms | 8.6 ms | | 1.4 ms | 3.8 ms | 11.9 ms | 7.5 ms |

**Reads.** bsonic builds 100,000 models with 238 ms of the client's CPU: almost a third less than
PyMongo spends on dicts of the same documents (335 ms), less than half of what dataclasses built from them
take (499 ms), and under a quarter of what pydantic's `model_validate()` takes (1,004 ms). A model
costs bsonic about what a dict does (239 ms): what is left per document is allocating the objects
Python needs anyway. A read decodes exactly, refusing what does not fit the model, rather than
validating the values again: they were checked when they were written.

**Pydantic models.** bsonic builds 100,000 `bsonic.PydanticModel`s with 361 ms, a little more than
PyMongo's dicts take and 36% of what `model_validate()` of them takes: the model's plan decodes
each value exactly and sets the instance's state as `model_construct()` does, so pydantic
validates nothing again. They cost 1.2 µs per document more than native models, for the
`__dict__` and the set of fields that each pydantic instance has. A model that pydantic validates
on reads (one with validators, or `validate_reads=True`: [pydantic models](pydantic.md#reads-exact-or-validated))
takes 462 ms: Rust decodes the values as for the others, and pydantic's validation of them adds
1.0 µs per document. The writes column for those is empty: they write as the others do.

**Writes** build their objects first, as an application does: bsonic's models and pydantic's
check every value as they are made, and a dataclass becomes a dict with `asdict()`. Of the
6.5 ms that 1,000 bsonic models took, building and checking the instances took about 2.2 ms and
`batch_create()` 3.8 ms (measured apart, with the same documents): it runs each instance's hooks
and model validators, sets its automatic fields, encodes it, and binds it to the document it
stored, which an `insert_many()` of dicts (1.4 ms) does not. A model's constructor is written out
for its fields as its first instance is built, and sets a value that its check would keep as it is
(a `str` for a `str` field, say) without running the check. Pydantic models write in 8.6 ms,
pydantic validating them as they are built.

The documents have 10 fields, one of them an embedded document of four (about 310 bytes of BSON
each), and the reads come from a collection of 100,000 of them; `find 10,000` reads 10,000 in one
query. The figure is the client's CPU time per call (`time.process_time()`, every thread of the
process, bsonic's Rust threads included; the server runs in another process): the median over 7
rounds of the mean of each round, with the garbage collector on and the results freed. The time
per call, round trips to a server on the same machine included, follows the same order:

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | bsonic dicts | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 153 µs | 153 µs | 155 µs | 149 µs | 186 µs | 187 µs | 190 µs |
| find 100 | 366 µs | 396 µs | 498 µs | 356 µs | 403 µs | 525 µs | 587 µs |
| find 10,000 | 22.5 ms | 31.2 ms | 40.9 ms | 22.0 ms | 27.6 ms | 43.0 ms | 62.4 ms |
| find 100,000 | 257 ms | 379 ms | 481 ms | 258 ms | 354 ms | 518 ms | 1,022 ms |
| insert one | 165 µs | 170 µs | | 155 µs | 175 µs | 194 µs | 186 µs |
| insert 1,000 in one call | 8.3 ms | 10.4 ms | | 3.0 ms | 5.4 ms | 13.4 ms | 9.1 ms |

Measured in December 2026 with bsonic 0.2.0, PyMongo 4.20.2 and pydantic 2.14.4 on Python 3.15.0, against a
standalone MongoDB 9.0.8 on the same machine, a VM on Apple silicon with 4 CPUs, with bsonic built
as it is published (`--profile dist`). Numbers on other machines differ; the ratios are what to
compare.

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

`scripts/benchmark.py` measures all of the above. It needs a deployment (`scripts/mongodb.py`
starts one), and measures PyMongo and pydantic when they are installed:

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
uv pip install --python target/benchmark/venv target/benchmark/bsonic-*.whl pymongo pydantic
python scripts/mongodb.py run -- target/benchmark/venv/bin/python scripts/benchmark.py
```

It prints each measurement as it goes, then the tables above. `--documents`, `--sizes`,
`--rounds` and `--seconds` change what it measures, and `--uri` points it at another deployment.
