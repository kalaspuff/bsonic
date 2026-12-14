# AGENTS.md - working on bsonic

This file is for AI agents (and humans) changing bsonic itself.

bsonic is a typed, async MongoDB ODM for Python with a Rust core, modelled on
[dynamoxy](https://github.com/kalaspuff/dynamoxy): a Rust core (`crates/bsonic-core`), a thin
PyO3 binding (`crates/bsonic-py` → `bsonic._core`) and the Python API (`python/bsonic`). Read
[docs/architecture.md](docs/architecture.md) before any non-trivial change. It defines the
layers and the invariants you must preserve.

## Repository map

```text
crates/bsonic-core/src/          Rust core (no Python)
crates/bsonic-py/src/            PyO3 binding: the native module bsonic._core
python/bsonic/                   Python API
python/bsonic/_docs.py, _docs/  `bsonic guide <page>`: the guides, reference, skill and llms.txt ship in the package;
                                 _docs/ is staged at build time by scripts/stage_docs.py (git ignores it; ADR 0044)
python/bsonic/_core.pyi          Type stubs of the native module - keep in sync with crates/bsonic-py
tests/unit|integration|e2e       pytest suites
tests/typecheck/                 Typing suite: what pyright, mypy, pyrefly and ty infer and refuse (scripts/check_typing.py)
examples/                        Runnable examples
docs/                            Architecture, ADRs, guides, reference
.claude/skills/                  Skills for agents developing bsonic (this repository)
scripts/                         benchmark.py (against PyMongo), benchmark_gridfs.py (GridFS against PyMongo),
                                 benchmark_memory.py (the in-memory MongoDB on large collections),
                                 benchmark_references.py (fetch() and join()), benchmark_telemetry.py, check_consistency.py,
                                 check_dist.py (what wheels and the sdist hold), stage_docs.py (the pages `bsonic guide` prints), check_guides.py (the
                                 guides' code), check_typing.py,
                                 generate_reference.py, mongodb.py (test deployments), release.py,
                                 release_notes.py, smoke_test.py, soak.py (a million mixed operations,
                                 then a steady state)
.github/workflows/               ci.yml, audit.yml (dependencies; deny.toml), pr-title.yml, prepare-release.yml,
                                 tag-release.yml, release.yml
```

`docs/design/` and `spikes/` belong to design work of their own: `spikes/` holds prototypes that
stay out of the build, the linters and CI.

## Setup and commands

Requirements: Rust (stable, see `rust-toolchain.toml`) and [uv](https://docs.astral.sh/uv/). No Docker.

| Task | Command |
| --- | --- |
| Install/refresh everything (builds the extension) | `uv sync` |
| All checks (what CI runs) | `make check` |
| Python tests | `uv run pytest -n auto --dist worksteal` (`make test`; without `-n` they run one at a time, easier for debugging one test) |
| Python tests without the GIL (free-threaded 3.15t, in an environment of its own) | `UV_PROJECT_ENVIRONMENT=.venv-3.15t uv run -p 3.15t pytest -n auto --dist worksteal` |
| Rust tests | `cargo test --workspace` (the driver tests in `crates/bsonic-core/tests/driver.rs` skip without `BSONIC_TEST_URI`; `make test-rust` runs them on a standalone mongod) |
| Integration tests on the in-memory MongoDB | `BSONIC_TEST_BACKEND=memory uv run pytest tests/integration -n 4` (`BSONIC_TEST_MEMORY_VERSION=7.0`, `BSONIC_TEST_MEMORY_TOPOLOGY=standalone`; `make test-memory` runs both releases and both topologies, as CI does) |
| Tests against a replica set or a sharded cluster | `python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration -n 4` (`standalone`, `replset`, `sharded`; also `-- cargo test -p bsonic-core --test driver`; `make test-topologies` runs both on all three) |
| Tests against an older MongoDB (7.0 and later are supported) | `python scripts/mongodb.py run --server-version 7.0 --topology replset -- uv run pytest tests/integration -n 4` (`make test-versions` runs standalone and replica set on every older series, as CI does; `make test-topologies SERVER_VERSION=7.0` every topology on one) |
| Query engine against MongoDB 7.0 and 8.0 | `make test-parity` (or `python scripts/mongodb.py run --server-version 8.0 --topology replset -- cargo test -p bsonic-core --test mql_differential`: the cases of change streams need a replica set; [docs/parity](docs/parity/README.md)) |
| Tests against a replica set with users and TLS (what production deployments have; CI's job of the same name) | `python scripts/mongodb.py run --topology replset --auth --tls -- uv run pytest tests/integration -n 4` (`tests/integration/test_security.py` checks authentication, TLS and compression there, and skips by name without them) |
| A deployment to try things on | `python scripts/mongodb.py serve --topology replset` (prints its URI; Ctrl-C stops it; `--auth --tls` for one with users and TLS, its certificates made per run with `openssl`) |
| Regenerate the reference docs derived from code | `uv run python scripts/generate_reference.py` |
| Lint/format Python | `uv run ruff check --fix python tests examples scripts && uv run ruff format python tests examples scripts` |
| Type check Python | `uv run pyrefly check` |
| Typing suite and examples with pyright, mypy, pyrefly and ty | `uv run python scripts/check_typing.py` |
| Lint/format Rust | `cargo fmt --all && cargo clippy --workspace --all-targets -- -D warnings` |
| Docs drift checks | `uv run python scripts/check_consistency.py` |
| The guides' code: run on the in-memory MongoDB, and type-checked with pyright, mypy and ty | `uv run python scripts/check_guides.py` (pages as arguments check only them; `--keep DIR` keeps the programs it builds; `python scripts/mongodb.py run --topology replset -- uv run python scripts/check_guides.py --server` runs the blocks that need a server) |
| Stage the documentation that wheels and the sdist ship (`python/bsonic/_docs/`; the release workflows and `make wheels`/`make sdist` do it before `maturin build`/`sdist`) | `python3 scripts/stage_docs.py` |
| Release wheels for all Linux targets | `make wheels` (`make sdist check-dist` adds the sdist and checks what they hold, as the release does) |
| Soak test: about a million mixed operations, then RSS, objects, fds and the client's gauges hold steady | `uv run python scripts/soak.py` (the in-memory MongoDB, ~2 minutes; `python scripts/mongodb.py run --topology replset -- uv run python scripts/soak.py` on a replica set; CI runs `--operations 50000 --checkpoints 10` in memory and `--operations 20000 --checkpoints 8` on a replica set) |
| Smoke-test an installed wheel | `python -I scripts/smoke_test.py` |
| Dry run of the release workflow (every wheel and the sdist, nothing released) | `gh workflow run release.yml --ref <branch> -f dry_run=true` |
| Benchmark against PyMongo (the numbers of the README and [docs/guides/performance.md](docs/guides/performance.md)) | `python scripts/mongodb.py run -- uv run --with pymongo --with pydantic python scripts/benchmark.py` (the published numbers come from the wheel built with `--profile dist`; see the script's docstring) |
| Lint GitHub workflows | `uvx --from actionlint-py actionlint` (part of `make lint`) |
| Audit the dependencies (advisories; licenses of the Rust ones, `deny.toml`) | `cargo deny --locked check advisories licenses bans sources` (`cargo install --locked cargo-deny`) and `uv export --format requirements-txt --all-extras --all-groups --no-emit-project -q > /tmp/requirements.txt && uvx pip-audit -r /tmp/requirements.txt --disable-pip` |

`uv run ...` rebuilds the native extension automatically when Rust sources change (`[tool.uv]
cache-keys`). Set `CARGO_TARGET_DIR` outside the repository if the workspace is a slow mounted
volume.

## Golden rules

1. **Respect the layer split.** Protocol, timing and I/O → Rust core. Models, validation,
   hooks, logging and OpenTelemetry → Python. The binding crate contains conversions and the
   asyncio bridge only.
2. **Never break the invariants** in docs/architecture.md.
3. **Every behaviour change ships with tests, docs and a changelog-worthy commit message.** CI
   enforces formatting, lint, types (pyrefly; `tests/typecheck` with pyright, mypy and ty too),
   clippy `-D warnings`, tests on Python 3.12-3.15, and `scripts/check_consistency.py`.
4. **Errors are actionable.** Messages say what to change; server errors keep their code.
5. **The public API is typed and documented.** Google-style docstrings, PEP 695 generics,
   `from __future__ import annotations`, no `Any` where a real type exists, `@override` on
   overrides. Rust public items need docs (`missing_docs`); `unsafe` is forbidden.
6. **No required runtime dependencies** in the Python package. pydantic and OpenTelemetry are
   extras, imported lazily.
7. **Values never become operators.** A value from user input must never be read by MongoDB as
   an operator or a field path.
8. **Measure before you claim a speed-up.** Performance is a feature: numbers in docs and pull
   requests come from measurements, with how they were taken.

## Change checklists

**New native API**: Rust binding in `crates/bsonic-py`, `python/bsonic/_core.pyi` (CI compares
names and methods), Python wrapper, tests, and the operation in the in-memory MongoDB
(`crates/bsonic-core/src/backend/memory`), or its refusal there. An operation that sends a command
takes `stats=None`, its core method reports what it moves (`metrics::read`, `sent`, `written`),
and its wrapper calls it through `Client._call` with its command in `telemetry.COMMANDS`, so that
middleware, spans, metrics and `collect()` see it ([ADR 0016](docs/adr/0016-observability.md)).

**New public name**: `python/bsonic/__init__.py` `__all__` (sorted), docs, tests.

**Renamed or retired API**: until bsonic's first production user (the port of Carl Oscar's
backend), a rename or removal may break outright, without a deprecation period: mark the commit and
the pull request title with `!` (`feat!:`, `refactor!:`) and a `BREAKING CHANGE:` paragraph, move
the docs, examples and tests to the new API, and give the upgrade in the changelog's upgrade note
(`**Upgrading from 0.N.** ...` at the top of `[Unreleased]`). After that: keep the old one working
for one minor version, decorated with `@deprecated("... will be removed in bsonic 0.N: use ...")`
from `bsonic._utils` (a `DeprecationWarning` at runtime, flagged by type checkers), add it to
`DEPRECATED` in `scripts/check_consistency.py` (the check fails from the removal version on), test
that it warns, and note it under `### Deprecated` in `CHANGELOG.md`. Either way, a change to a
stored format keeps reading the old one.

**Bug fix**: reproduce with a failing test first, fix, keep the test.

**New field option** (`field(...)`): the parameter in `python/bsonic/attributes.py` (`FieldInfo`,
`field()`, and the specifiers that take it), its check in `python/bsonic/_schema.py` (refuse
combinations that make no sense when the class is created), the plan if Rust needs it
(`DocumentPlan.define` in `crates/bsonic-py/src/plan.rs` and `_core.pyi`), tests in
`tests/unit/test_models.py`, the typing suite (`tests/typecheck/check_models.py`), the table
in `docs/guides/modeling.md`, and what `bsonic.schema_of()` shows of it (`FieldSchema` and its text in
`python/bsonic/schema.py`, `tests/unit/test_schema_of.py`).

**New index option** (of `bsonic.Index`, or a field option that declares an index): the parameter
in `python/bsonic/collection.py` (`Index`), its resolution and the refusals of what MongoDB would
refuse in `python/bsonic/indexes.py` (`_resolve`, `_check_index`, and `differences()`, which
`ensure_indexes()` compares with), tests in `tests/unit/test_indexes.py` and
`tests/integration/test_indexes.py` (on every topology), the typing suite
(`tests/typecheck/check_indexes.py`), and the Indexes section of `docs/guides/modeling.md` and
`docs/reference/configuration.md`.

**New condition or update action** (a method of `Path`): the method in
`python/bsonic/expressions.py` (check values with the path's field, and refuse misuse when the
condition or action is built, never when it is sent; an update action's method goes in `_ACTIONS`, so
that updates can build it again through the path of a model that narrows the field), its compiled form and refusals in
`tests/unit/test_expressions.py`, what it matches or changes on a real server in
`tests/integration/test_expressions.py`, the typing suite (`tests/typecheck/check_expressions.py`)
and the tables in `docs/guides/queries.md` and `docs/design/api.md`.

**New repository operation** (a method of `Repository`, or a builder or read of `Query`): the
method in `python/bsonic/repository.py` or `python/bsonic/query.py`, doing its I/O through the
`Collection`'s methods (so that concerns, events and sessions apply), scoped to the entities of a
polymorphic subclass (`_scoped`) and refusing misuse before any I/O; the instance method in
`python/bsonic/models.py` if instances get one (it raises `RuntimeError` when unbound); refusals in
`tests/unit/test_repositories.py`, what it does on a real server in
`tests/integration/test_repositories.py`, the typing suite (`tests/typecheck/check_repositories.py`),
and `docs/guides/repositories.md`. An operation that sends several commands runs them in
`with self.client._model_span(Model, "name"):`, their parent span. A write of one document builds
its request in a `_prepare_*` method (a `_Prepared`: hooks, validators, the filter) and explains a
failure through it (`refusal()`, `duplicate()`), so that batches (`python/bsonic/batch.py`,
`BatchWriter`) send and explain it the same way; a write that batches take gets a method of
`BatchWriter` and tests in `tests/unit/test_batches.py` and `tests/integration/test_batches.py`.

**New field type**: a `Kind` in `crates/bsonic-py/src/plan.rs` (`Kind::parse`, `describe`,
`bson_types`), its decoding in `decoder.rs` (exact: refuse what does not convert losslessly)
and encoding in `encoder.rs` (`expected`, `typed`), its `TypeSpec` and check in
`python/bsonic/_schema.py` (`resolve_type`; the check normalizes values to what a read returns),
round trips and refusals in `tests/unit/test_model_types.py`, its `TypeKind` in `python/bsonic/schema.py`
(what `bsonic.schema_of()` calls it), and the tables in `docs/guides/modeling.md`. A type that needs no Rust is a codec (`bsonic.Codec`), not a kind.

**A change that may move the numbers** (decoding, encoding, the bridge, the hot paths of
repositories and batches): run `scripts/benchmark.py` on the wheel built with `--profile dist`
before and after (the script's docstring says how), and update the tables in `README.md` and
`docs/guides/performance.md` when they move; give the numbers and how they were taken in the pull
request.

## Testing guidance

* Rust unit tests live next to the code (`#[tokio::test(start_paused = true)]` for timing).
* Property tests (Hypothesis) generate the values of every field kind (`tests/properties.py`: the
  kinds, their strategies and an exact comparison) and check that each value round-trips exactly
  or is refused with a `ValidationError`: through encoding and decoding
  (`tests/unit/test_property_round_trips.py`), and through a write, a read, a `save()` and `==` on
  the deployment (`tests/integration/test_property_round_trips.py`). A new field type or kind gets a
  `Kind` there. CI runs 60 examples of each; `BSONIC_HYPOTHESIS_EXAMPLES=5000` (or
  `--hypothesis-profile=long`) runs more locally. A failure prints the value and a
  `@reproduce_failure(...)` line: turn what it finds into an example-based test next to the code.
* Malformed input: `tests/unit/test_malformed_bson.py` feeds every decoder of the native module
  arbitrary bytes and valid documents with mutations (Hypothesis), and
  `crates/bsonic-core/tests/bson_reader.rs` does the same for the binding's BSON walker
  (`crates/bsonic-py/src/reader.rs`, compiled there since the binding crate cannot run Rust tests
  without libpython) and checks it against the `bson` crate (proptest; `BSONIC_PROPTEST_CASES`
  for long runs). A decoder raises a typed error, never panics: a new decoder entry point gets a
  call there.
* Failover: `tests/integration/test_failover.py` starts a replica set of its own for each test
  (`scripts/mongodb.py`'s `deployment()`, elections after one second), steps its primary down or
  kills it while writes, transactions, change streams and cursors run, and checks bsonic's promises
  (each write once or `WriteOutcomeUnknownError`, transactions all or nothing, streams resume,
  nothing past its timeout). The tests run where `BSONIC_TEST_TOPOLOGY=replset` (CI's replica set
  jobs: `python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration/test_failover.py`).
* CI runs pytest in parallel (`-n auto --dist worksteal`, pytest-xdist): a test must not depend
  on another having run before it or in the same process, and wall-clock bounds must leave room
  for a loaded machine.
* `BSONIC_TEST_EVENT_LOOP=uvloop uv run pytest ...` runs every async test on uvloop's event loop.
* The native module is built for each interpreter (`python/bsonic/_core.cpython-315-*.so`, `...-315t-*.so`;
  [ADR 0006](docs/adr/0006-version-specific-wheels.md)), and editable installs put it in
  `python/bsonic/`. Python loads a version-specific module before `_core.abi3.so`, even an older
  one: after checking out a commit from before ADR 0006, run `make clean`, which deletes them and
  has the next `uv run` build what you test. (Deleting them by hand is not enough: uv builds again
  only when one of its cache keys changes, `touch pyproject.toml` or `uv sync --reinstall-package
  bsonic`.) Free-threaded runs turn the GIL warning into an error, so a dependency that needs the
  GIL fails them.
* Tests that need a server run against a real one ([ADR 0003](docs/adr/0003-real-mongod-without-docker.md)):
  `scripts/mongodb.py run` starts a standalone server, a replica set or a sharded cluster on free
  ports and sets `BSONIC_TEST_URI`, `BSONIC_TEST_TOPOLOGY` and `BSONIC_TEST_SERVER_VERSION` for the
  command it runs (the first run of a version downloads it into `~/.cache/bsonic/mongodb`).
* bsonic supports MongoDB 7.0 and later ([ADR 0007](docs/adr/0007-mongodb-versions.md)): the
  harness pins the latest release of each series (`--server-version 7.0`; the newest by default),
  and CI runs the integration tests on every topology of the newest and on standalone servers and
  replica sets of the others. A behaviour that differs between versions is decided by
  `server_version()` in the code and checked on each version in the tests.
* The Python integration tests use `BSONIC_TEST_URI` when it is set, else a standalone mongod
  that `tests/conftest.py` starts once per run (`BSONIC_MONGODB_VERSION=7.0` picks its version).
  Use the `client`, `database` (unique per test, dropped after it) and `collection` fixtures, and
  `models` for repositories (a client whose connection string names that database), check
  what differs between topologies with the `topology` fixture, and between versions with `await
  client.server_version()` (the `deployment_version` fixture is what the harness started).
* A `failCommand` fail point is a setting of the whole server (a later one replaces an earlier
  one): tests that set one take turns and limit it to their client's `appName` (in Python, the
  `fail_points` fixture does both, across xdist workers). Turning one off (or setting the next)
  waits for the commands it blocks (`blockConnection`): keep `blockTimeMS` short.
* Errors such as `ShutdownInProgress` (91) make the driver mark the server unknown, and the next
  operation waits for a heartbeat (seconds): prefer codes that are not state changes in fail
  points.
* The integration tests run on the in-memory MongoDB too (`BSONIC_TEST_BACKEND=memory`,
  [ADR 0019](docs/adr/0019-in-memory-mongodb.md)): what bsonic sends works there, or is refused
  there by name (`ErrorKind::Unsupported`). A test that needs what it refuses is marked
  `@pytest.mark.server("reason")`, and one that needs a server's connection string takes the
  `mongodb_uri` fixture; check what differs between the two with the `backend` fixture.
* The query engine (`crates/bsonic-core/src/mql`) changes with differential cases
  (`tests/mql_differential`), each named for the rule it shows, that pass against 7.0 and 8.0;
  write the logs in `docs/parity` again when the cases change.
* Examples are tests: if you change the API, update `examples/`.
* Never pipe test output through `head`/`tail` without `set -o pipefail`.

## Documentation duties

Update in the same change: the guide in `docs/guides/`, `docs/reference/*`, `docs/architecture.md`
for structural changes, a new ADR for decisions, docstrings everywhere, and `CHANGELOG.md` notes
under `[Unreleased]` when the commit message is not enough. A guide's example that a reader may
run gets a `<!-- check -->` line right before its block, and what it needs that the reader does
not (data, variables) a `<!-- check-setup ... -->` comment: `scripts/check_guides.py` runs the
marked blocks of each page, in order, on the in-memory MongoDB and type-checks them. Options go
after a colon: `<!-- check: alone -->` (a module of its own, where names would clash with the
page's other blocks), `script` (a complete program), `raises TypeError` (the statement the
`# TypeError: ...` comment names raises it; add `# type: ignore[code]` where type checkers refuse it
too), `types` (type-checked, never run: a change stream loop), `server` (needs what the in-memory
MongoDB refuses: run by CI's replica set jobs with `check_guides.py --server`), `strict` (with
`script` or `alone`: pyright's strict mode and `mypy --strict`, for code that strict projects copy,
such as codecs and recipes) and `continues` (the block joins the program of the last `alone` block
before it: a demonstration of a recipe checked on its own). A setup too long for a page that is printed as it is (`bsonic guide usage`) goes in
`scripts/guide_setups/` as `<!-- check-setup-file: PATH -->`. Leave a block
unmarked only when it needs what the checks cannot have (FastAPI, an OpenTelemetry exporter, the
application's own modules), and say so in the pull request. The README stays short, honest about
what exists, and links to the docs.

## Commits, PRs and releases

* Conventional commits (`feat:`, `fix:`, `perf:`, `refactor:`, `docs:`, `test:`, `ci:`, `build:`,
  `chore:`; `feat!:` or `BREAKING CHANGE:` for breaking changes). PR titles are checked, squash
  merges use them, and git-cliff builds the changelog from them.
* Agents that can push to GitHub work in their own checkout like any contributor: commit on a
  branch, push it, open the pull request with `gh pr create`, and follow its checks
  (`gh pr checks`) and reviews. Merging, pushes to main and releases stay with the maintainer
  unless they ask.
* Agents never force-push a published branch or rewrite its commits: fixes, review changes and
  updates from main are new commits or merges.
* Pull requests are squash-merged: the title becomes the subject of the commit on main and its
  changelog line, the description its body. Write descriptions for that history: what changes
  and why, how it was verified, the migration of a breaking change, and no instructions for
  whoever merges. Write each paragraph and list item on one line. Split large changes into
  stacked pull requests that each pass CI. `.claude/skills/bsonic-pull-requests` covers pull
  requests, stacks, and fixing failed checks.
* One version for the workspace (`Cargo.toml` `[workspace.package]`); the Python package takes it
  from the binding crate. While 0.x, breaking changes bump the minor version.
* Release: run a dry run of `release.yml` on main, then the "Prepare release" workflow, polish
  the generated CHANGELOG.md section in the PR and squash-merge it. The tag is created and
  `release.yml` builds, tests and publishes (to PyPI through trusted publishing only). See
  `.claude/skills/bsonic-release` (its RELEASING section) and CONTRIBUTING.md.

## Things to avoid

* Threads or Tokio runtimes outside the binding's runtime module; calling into Python (or taking
  the GIL) from Rust threads.
* Holding a `parking_lot` lock across `.await`.
* PyO3's `PyOnceLock` and `intern!` in the binding: use `crate::once::{Cache, intern}`, which a
  `fork()` cannot leave half made (`scripts/check_consistency.py` refuses them). More generally,
  nothing a forked child does may wait for a lock or a value that another thread of the parent
  may have been holding or making at the moment of fork() (docs/architecture.md, invariant 9).
* Long timeouts in tests; `time.sleep` in async code; global mutable state in Python modules. The
  exceptions are the process-wide default client of `bsonic.set_default_client()` (`_default` in
  `client.py`, [ADR 0026](docs/adr/0026-a-default-client-for-model-calls.md)) and the cache of the
  delete rules that model classes declare (`_generation` and `_found` in `_delete_rules.py`,
  [ADR 0038](docs/adr/0038-delete-rules-of-references.md)), which holds what the classes that exist
  declare and which no application sets, and the codecs of types that `bsonic.register_codec()`
  registers (`_registered` in `codecs.py`, [ADR 0040](docs/adr/0040-codecs-declared-once-per-type.md)),
  which an application sets once as it starts; add no other, and keep each a single reference that
  an assignment replaces.
* Logging document contents or key values (they may contain personal data).
* Weakening validation to make a test pass.
* Committing MongoDB binaries, or anything under `spikes/` into the build, lint or CI.
