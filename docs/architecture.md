# Architecture

bsonic has three layers, as [dynamoxy](https://github.com/kalaspuff/dynamoxy) has: a Rust core
(`crates/bsonic-core`), a thin PyO3 binding (`crates/bsonic-py`, built into `bsonic._core`) and
the Python API (`python/bsonic`). The core owns protocol, timing and I/O; Python owns
application objects. Read this document before any non-trivial change. Decisions behind it are
recorded in [docs/adr](adr/README.md).

## Layers

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ Python API  python/bsonic                                                    │
│  __init__.py   the public names                                              │
│  __main__.py   the `bsonic` command (`bsonic version`)                       │
├──────────────────────────────────────────────────────────────────────────────┤
│ Binding  crates/bsonic-py → bsonic._core (abi3, CPython ≥ 3.12)              │
│  lib.rs        the module                                                    │
├──────────────────────────────────────────────────────────────────────────────┤
│ Core  crates/bsonic-core (no Python)                                         │
│  lib.rs        the crate                                                     │
└──────────────────────────────────────────────────────────────────────────────┘
```

The core can be used and tested from Rust alone. The binding contains conversions and the
asyncio bridge only: no logic.

## Invariants

1. **No hidden I/O on import or construction.** Importing bsonic does nothing but load the
   native module.
2. **Secrets and payloads are never logged.**
3. **One version.** The workspace version in `Cargo.toml` is the version of both crates and of
   the Python package (`scripts/check_consistency.py`).
