# Decoding and encoding spike

A throwaway prototype that measured how bsonic should turn MongoDB results into Python model
instances, and model instances into BSON, fastest. The write-up, the numbers and the
recommendation are in [docs/design/performance.md](../../docs/design/performance.md).

It is its own Cargo workspace (the empty `[workspace]` table in `Cargo.toml`) with its own
`pyproject.toml`, so the repository's build, linters and CI leave it alone. It is not production
code: it decodes the common BSON types only, its errors are coarse, it has no cancellation or
fork handling, and it reaches into CPython's object layout where that is faster.

## What is in it

| Path | What |
| --- | --- |
| `src/reader.rs` | A bounds-checked BSON element walker (no allocation). |
| `src/decode.rs` | Raw BSON to dicts (shared key strings) and to model instances through a plan. |
| `src/plan.rs` | The per-class plan: attribute, BSON key, accepted type and storage of each field. |
| `src/encode.rs` | Instances (through their plan) and dicts to BSON; refuses `$` keys. |
| `src/objectid.rs` | An ObjectId as a frozen Rust class. |
| `src/runtime.rs` | A Tokio runtime and the asyncio bridge: a socket-pair port (results built on the loop's thread, at once or in steps) or `call_soon_threadsafe` from runtime threads. |
| `src/fetch.rs` | The official Rust driver (`mongodb` 3.10): raw batches (`find().batch()`) decoded on the loop's thread. |
| `src/gil.rs` | Decoding on other threads, attached once, per document, or in parallel. |
| `python/spike_decode/` | `plan_for(cls)`: plans from dataclasses and pydantic models. |
| `bench/` | The benchmarks, the correctness checks (`check.py`) and the document generator. |
| `results/` | The JSON the benchmarks wrote for the write-up. |

## Run it

It needs Rust, [uv](https://docs.astral.sh/uv/) and a MongoDB Community server (no Docker):
download the archive for your platform from mongodb.com, unpack it outside the repository, and
start a throwaway server:

```bash
mkdir -p /tmp/mongo-data
/path/to/mongodb/bin/mongod --dbpath /tmp/mongo-data --port 27017 --bind_ip 127.0.0.1 --fork --logpath /tmp/mongod.log
```

Then, from this directory:

```bash
uv venv -p 3.15 .venv && source .venv/bin/activate
uv pip install maturin pymongo motor pydantic
maturin develop --release
python bench/seed.py              # 100,000 documents in bsonic_spike.users
bench/run_all.sh                  # check.py, then every benchmark (about 15 minutes)
```

`python bench/report.py` prints the write-up's tables from `results/`.

`spike_decode.configure(safe=True)` switches decoding and encoding to safe PyO3 calls only (no
raw FFI: instances created by calling `object.__new__`, filled with `setattr`, read with
`getattr`), to measure what bsonic's `forbid(unsafe_code)` costs; the benchmarks have rows for
it. `results/decode-guarded-3.15.json` comes from `python bench/bench_decode.py --only "slots dataclass"`
(renamed from `decode-only-3.15.json`): slots dataclasses with their own `__setattr__`.

Free-threaded Python: the same with `uv venv -p 3.15t`. The stable-ABI build:
`bench/run_all.sh --abi3` (decoding only). Single benchmarks: `python bench/bench_decode.py
--quick --only pydantic`, `python bench/bench_fetch.py --stall-only`, and so on.
