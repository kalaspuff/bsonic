# bsonic

**A typed, async MongoDB ORM for Python, with a Rust core.** bsonic is modelled on
[dynamoxy](https://github.com/kalaspuff/dynamoxy), the typed async DynamoDB ORM: the same layers
(a Rust core, a thin PyO3 binding, a typed Python API), the same tooling and the same conventions.

> Status: **pre-alpha**. This repository holds the scaffold so far: the Cargo workspace, the
> Python package with its native module (`bsonic._core`), the tests, the checks and CI. The Rust
> core on the official MongoDB driver, BSON conversion and the low-level client API come next;
> the model layer after them. Nothing here talks to MongoDB yet.

## Development

Requirements: Rust (stable, see `rust-toolchain.toml`) and [uv](https://docs.astral.sh/uv/).

```bash
uv sync        # install the dependencies and build the native extension
make check     # everything CI runs: lint, types, consistency checks, Rust and Python tests
```

[AGENTS.md](AGENTS.md) is the guide to working on bsonic, for humans and agents alike, and
[CONTRIBUTING.md](CONTRIBUTING.md) the short version.

## License

MIT
