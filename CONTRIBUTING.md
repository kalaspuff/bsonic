# Contributing

Thank you for helping! In short:

1. Install Rust (stable) and [uv](https://docs.astral.sh/uv/), then run `uv sync` (it builds the
   native extension).
2. Make your change with tests and docs, following [AGENTS.md](AGENTS.md) (it is written for
   humans too): where code belongs, checklists for common changes, and the invariants in
   [docs/architecture.md](docs/architecture.md).
3. Run `make check` (what CI runs) and open a pull request with a conventional-commit title
   (`feat: ...`, `fix: ...`, `docs: ...`).

The tests need no Docker and no server of your own: the first run downloads a pinned MongoDB
into `~/.cache/bsonic/mongodb` and the tests start a standalone server on a free port. `make
test-topologies` runs the integration tests on a replica set and a sharded cluster too, `make
test-versions` on MongoDB 7.0 and 8.0 (the tests run on the newest, 9.0, by default), `make
test-memory` on bsonic's in-memory MongoDB, and `python scripts/mongodb.py serve --topology
replset` starts a deployment to try things on.

Bug reports are most useful with a failing test or a small script that reproduces the problem.
