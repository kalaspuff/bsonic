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
| get one by id | 99 µs | 98 µs | 100 µs | 95 µs | 139 µs | 139 µs | 142 µs |
| find 100 | 296 µs | 321 µs | 400 µs | 262 µs | 335 µs | 456 µs | 520 µs |
| find 10,000 | 21.1 ms | 30.7 ms | 37.7 ms | 19.5 ms | 26.1 ms | 41.3 ms | 60.4 ms |
| find 100,000 | 251 ms | 388 ms | 470 ms | 230 ms | 373 ms | 518 ms | 1,066 ms |
| insert one | 102 µs | 107 µs | | 90 µs | 129 µs | 146 µs | 139 µs |
| insert 1,000 in one call | 6.0 ms | 7.6 ms | | 1.4 ms | 3.8 ms | 11.9 ms | 7.6 ms |

**Reads.** bsonic builds 100,000 models with 251 ms of the client's CPU: a third less than PyMongo
spends on dicts of the same documents (373 ms), less than half of what dataclasses built from them
take (518 ms), and under a quarter of what pydantic's `model_validate()` takes (1,066 ms). A model
costs bsonic about what a dict does (230 ms): what is left per document is allocating the objects
Python needs anyway. A read decodes exactly, refusing what does not fit the model, rather than
validating the values again: they were checked when they were written.

**Pydantic models.** bsonic builds 100,000 `bsonic.PydanticModel`s with 388 ms, about as much as
PyMongo's dicts take and 36% of what `model_validate()` of them takes: the model's plan decodes
each value exactly and sets the instance's state as `model_construct()` does, so pydantic
validates nothing again. They cost 1.4 µs per document more than native models, for the
`__dict__` and the set of fields that each pydantic instance has. A model that pydantic validates
on reads (one with validators, or `validate_reads=True`: [pydantic models](pydantic.md#reads-exact-or-validated))
takes 470 ms: Rust decodes the values as for the others, and pydantic's validation of them adds
0.8 µs per document. The writes column for those is empty: they write as the others do.

**Writes** build their objects first, as an application does: bsonic's models and pydantic's
check every value as they are made, and a dataclass becomes a dict with `asdict()`. Of the
6.0 ms that 1,000 bsonic models took, building and checking the instances took about 2.1 ms and
`batch_create()` 3.5 ms (measured apart, with the same documents): it runs each instance's hooks
and model validators, sets its automatic fields, encodes it, and binds it to the document it
stored, which an `insert_many()` of dicts (1.4 ms) does not. A model's constructor is written out
for its fields as its first instance is built, and sets a value that its check would keep as it is
(a `str` for a `str` field, say) without running the check. Pydantic models write in 7.6 ms,
pydantic validating them as they are built.

The documents have 10 fields, one of them an embedded document of four (about 310 bytes of BSON
each), and the reads come from a collection of 100,000 of them; `find 10,000` reads 10,000 in one
query. The figure is the client's CPU time per call (`time.process_time()`, every thread of the
process, bsonic's Rust threads included; the server runs in another process): the median over 7
rounds of the mean of each round, with the garbage collector on and the results freed. The time
per call, round trips to a server on the same machine included, follows the same order:

| | bsonic models | bsonic + pydantic | bsonic + pydantic, validated | bsonic dicts | PyMongo dicts | PyMongo + dataclasses | PyMongo + pydantic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| get one by id | 155 µs | 155 µs | 155 µs | 154 µs | 188 µs | 188 µs | 192 µs |
| find 100 | 375 µs | 401 µs | 481 µs | 355 µs | 404 µs | 525 µs | 590 µs |
| find 10,000 | 23.0 ms | 32.6 ms | 39.7 ms | 21.0 ms | 28.0 ms | 43.2 ms | 62.3 ms |
| find 100,000 | 270 ms | 409 ms | 488 ms | 249 ms | 391 ms | 537 ms | 1,085 ms |
| insert one | 161 µs | 164 µs | | 152 µs | 179 µs | 197 µs | 190 µs |
| insert 1,000 in one call | 7.7 ms | 9.3 ms | | 3.0 ms | 5.4 ms | 13.4 ms | 9.1 ms |

Measured with bsonic 0.1.0, PyMongo 4.20.2 and pydantic 2.14.4 on Python 3.15.0, against a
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
