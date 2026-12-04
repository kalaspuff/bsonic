# 0006: Version-specific wheels, free-threaded Python included

Status: Accepted

## Context

The scaffold built `bsonic._core` for the stable ABI (abi3, CPython 3.12 and later): one wheel
per platform, for every Python version to come. The decoding and encoding spike
([docs/design/performance.md](../design/performance.md), pull request #3) measured what that
costs. Under abi3, PyO3 calls functions for reference counting, constructs datetimes by calling
the `datetime` type, and cannot read slot offsets, so the recommended decoding paths took 24 to
34% longer than in a version-specific build (dicts 2,952 against 2,197 ns per document, slots
models 2,211 against 1,696 ns, pydantic models 4,687 against 3,792 ns).

bsonic's own codec showed the same. Release builds of the same sources for CPython 3.15, with
abi3 and without, on a 4-CPU aarch64 Linux machine with a local MongoDB 9.0.8, best of seven
(an ad hoc script; documents of 8 fields, an int, two strings, a bool, a float, a list,
a subdocument and a datetime), the range over three alternating runs:

| | version-specific | abi3 |
| --- | ---: | ---: |
| encoding 10,000 documents | 5.3 to 5.6 ms | 12.3 to 13.7 ms |
| decoding 100,000 documents from raw batches | 136 to 153 ms | 172 to 188 ms |
| decoding 10,000 documents one by one | 13.9 to 15.8 ms | 16.2 to 18.0 ms |
| `find({}).to_list()`, 100,000 documents | 182 to 211 ms | 217 to 233 ms |

Free-threaded Python (3.14t, 3.15t) has no stable ABI before 3.15's abi3t, so abi3 wheels cannot
serve it at all. Without a GIL, results built on other threads cost the event loop nothing (the
spike decoded 100,000 documents in 84 ms on four threads, against 221 ms on one), which is where
bsonic's bridge can go later.

## Decision

* `bsonic._core` is built for each interpreter: CPython 3.12, 3.13, 3.14 and 3.15, and the
  free-threaded 3.14t and 3.15t. A release has six wheels per platform. The list is `PYTHONS` in
  `ci.yml`, `release.yml` and the Makefile, and `scripts/check_consistency.py` keeps it, the test
  matrices and the classifiers in `pyproject.toml` together.
* The module declares that it runs without the GIL (`#[pymodule(gil_used = false)]`). Its
  classes are frozen (no borrow flags), what threads share is behind locks and atomics, and the
  Python layer orders what threads change together (the first native client stored wins when the
  loops of several threads connect a client at once; event routes and filters update under a
  lock).
* CI runs the whole test suite on 3.14t and 3.15t (and under uvloop on 3.15t) with warnings as
  errors, so a module that turns the GIL back on fails the run; the smoke test checks the same.
  The release installs every wheel it built on the interpreter it is for and runs the smoke test
  (`scripts/smoke_test.py 3.14t` refuses another interpreter): musllinux wheels in Alpine, with
  the interpreters uv installs there. CI does so on every pull request for the aarch64 musllinux
  wheels and for two of the macOS and Windows ones.
* Linux wheels are cross-built with zig, with maturin's bundled sysconfig for interpreters that
  are not installed. macOS and Windows wheels are built natively with interpreters that uv
  installs (Windows links against each interpreter's import library); CI's `release-wheels` job
  runs those commands on every pull request.

## Consequences

* Conversion keeps the fast paths of the non-limited API: encoding takes less than half as long
  as under abi3, and decoding batches about a fifth less.
* Six builds per platform: a release takes longer. Each interpreter's build compiles the crates
  that depend on PyO3 again and links the extension again (with the dist profile's fat LTO); the
  other crates build once per target.
* A new CPython version needs a release with its wheels, and its own line in `PYTHONS`, the test
  matrices and the classifiers. Until then, installing on it builds from the sdist (Rust needed).
* Free-threaded support is declared as beta (`Programming Language :: Python :: Free Threading ::
  2 - Beta`): the suite passes without the GIL, and conversion still runs on the event loop's
  thread. On 3.15t the spike measured decoding 3 to 35% slower and encoding 1.7 to 3.2 times
  slower than on 3.15, single-threaded; that is to profile in bsonic's own codec.
* Editable installs put the native module in `python/bsonic/`. A checkout that switches between
  commits before and after this change keeps both `_core.abi3.so` and a version-specific module
  there, and Python loads the version-specific one first, even when it is the older:
  `make clean` removes them (and has the next `uv run` build the current one).
