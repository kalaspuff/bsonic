---
name: bsonic-dev-workflow
description: Default workflow for any change to the bsonic library (Rust core, PyO3 binding, Python API) - where code belongs, test-first steps, docs to update, and the checks to run before finishing. Use when making any feature, fix or refactor in this repository.
---

# Changing bsonic

1. **Orient.** Read `AGENTS.md` and the parts of `docs/architecture.md` you touch. Decide the layer:
   - protocol, timing, I/O, the MongoDB driver → `crates/bsonic-core`
   - conversions between Python objects and BSON, the asyncio bridge → `crates/bsonic-py`
   - models, validation, hooks, logging, OpenTelemetry → `python/bsonic`
2. **Write the failing test first.**
   - Core logic: unit test next to the code; timing with `#[tokio::test(start_paused = true)]`.
   - Python behaviour: `tests/unit/` for pure logic, `tests/integration/` for behaviour against
     a MongoDB server and the in-memory MongoDB (`BSONIC_TEST_BACKEND=memory`; mark a test
     `@pytest.mark.server("reason")` only when it needs what the in-memory MongoDB refuses).
3. **Implement** following the surrounding style: small functions, docstrings with examples,
   precise types, actionable error messages.
4. **Wire through every layer** the change crosses:
   - native API → `crates/bsonic-py` + `python/bsonic/_core.pyi`
   - public names → `python/bsonic/__init__.py` `__all__` (sorted)
5. **Document**: guide in `docs/guides/`, `docs/architecture.md` for structure, an ADR in
   `docs/adr/` for decisions, examples if the API changed, `CHANGELOG.md` `[Unreleased]` notes for
   anything a commit title cannot say.
6. **Verify** (all must pass): `make check`, which runs
   ```bash
   cargo fmt --all -- --check && cargo clippy --workspace --all-targets -- -D warnings
   uv run ruff format --check python tests examples scripts && uv run ruff check python tests examples scripts
   uvx --from actionlint-py actionlint && uv run pyrefly check && uv run python scripts/check_typing.py
   uv run python scripts/check_consistency.py && uv run python scripts/check_guides.py
   cargo test --workspace && uv run pytest -n auto --dist worksteal
   make test-memory    # the integration tests on the in-memory MongoDB
   ```
7. **Commit** with a conventional commit message (`feat(collection): ...`, `fix(core): ...`);
   breaking changes use `feat!:` and explain the migration - they feed the changelog. Push the
   branch and open the pull request (or a stack of them) yourself, following
   `bsonic-pull-requests`.
