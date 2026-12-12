# Development tasks. All Python commands run through uv, which rebuilds the native
# extension when Rust sources change.

.PHONY: help sync check lint fmt typecheck test test-rust test-parity test-memory test-topologies test-versions docs-check wheels sdist check-dist clean

help:  ## List targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-12s %s\n", $$1, $$2}'

sync:  ## Install dependencies and build the extension
	uv sync

check: lint typecheck docs-check test-rust test-parity test test-memory  ## Everything CI runs

lint:  ## Format check and lint (Rust + Python + workflows)
	cargo fmt --all -- --check
	cargo clippy --workspace --all-targets -- -D warnings
	uv run ruff format --check python tests examples scripts
	uv run ruff check python tests examples scripts
	uvx --from actionlint-py actionlint

fmt:  ## Format and auto-fix
	cargo fmt --all
	uv run ruff format python tests examples scripts
	uv run ruff check --fix python tests examples scripts

typecheck:  ## Python type checking (pyrefly; the typing suite and examples with pyright, mypy and ty too)
	uv run pyrefly check
	uv run python scripts/check_typing.py

test:  ## Python tests, one worker per CPU (integration tests on a standalone mongod started for them)
	uv run pytest -n auto --dist worksteal

test-rust:  ## Rust tests (the driver tests on a standalone mongod started for them)
	uv run python scripts/mongodb.py run --topology standalone -- cargo test --workspace

# The MongoDB series to start (SERVER_VERSION=7.0 make test-topologies); the newest when empty.
SERVER_VERSION ?=
# The older series CI tests on standalone servers and replica sets (docs/adr/0007-mongodb-versions.md):
# the ones scripts/mongodb.py pins, the newest left out.
OLDER_SERVER_VERSIONS ?= 8.0 7.0

test-parity:  ## Differential tests of the in-memory query engine against MongoDB 7.0 and 8.0
	@for version in 7.0 8.0; do \
		BSONIC_TEST_MQL_REQUIRED=1 uv run python scripts/mongodb.py run --server-version $$version --topology replset -- cargo test -p bsonic-core --test mql_differential || exit 1; \
	done

test-memory:  ## Integration tests on the in-memory MongoDB, as MongoDB 8.0 and 7.0, a replica set and a standalone server
	@for version in 8.0 7.0; do \
		for topology in replica_set standalone; do \
			echo "==> in-memory MongoDB $$version $$topology"; \
			BSONIC_TEST_BACKEND=memory BSONIC_TEST_MEMORY_VERSION=$$version BSONIC_TEST_MEMORY_TOPOLOGY=$$topology \
				uv run pytest tests/integration -n 4 --dist worksteal -q || exit 1; \
		done; \
	done

test-topologies:  ## Integration and Rust driver tests on a standalone server, a replica set and a sharded cluster
	@for topology in standalone replset sharded; do \
		echo "==> $$topology"; \
		uv run python scripts/mongodb.py run $(if $(SERVER_VERSION),--server-version $(SERVER_VERSION)) --topology $$topology -- uv run pytest tests/integration -n 4 --dist worksteal || exit 1; \
		uv run python scripts/mongodb.py run $(if $(SERVER_VERSION),--server-version $(SERVER_VERSION)) --topology $$topology -- cargo test -p bsonic-core --test driver || exit 1; \
	done

test-versions:  ## Integration and Rust driver tests on a standalone server and a replica set of each older MongoDB
	@for version in $(OLDER_SERVER_VERSIONS); do \
		for topology in standalone replset; do \
			echo "==> MongoDB $$version $$topology"; \
			uv run python scripts/mongodb.py run --server-version $$version --topology $$topology -- uv run pytest tests/integration -n 4 --dist worksteal || exit 1; \
			uv run python scripts/mongodb.py run --server-version $$version --topology $$topology -- cargo test -p bsonic-core --test driver || exit 1; \
		done; \
	done

docs-check:  ## Code/docs consistency checks, and the code of the guides (run on the in-memory MongoDB; pyright, mypy, ty)
	uv run python scripts/check_consistency.py
	uv run python scripts/check_guides.py

WHEEL_TARGETS ?= x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu x86_64-unknown-linux-musl aarch64-unknown-linux-musl
# One wheel per interpreter (docs/adr/0006-version-specific-wheels.md): the list in ci.yml and release.yml.
PYTHONS ?= 3.12 3.13 3.14 3.15 3.14t 3.15t

wheels:  ## Release wheels (dist profile) for x86_64/aarch64 × glibc/musl × PYTHONS, built like release.yml (needs zig)
	python3 scripts/stage_docs.py
	@for target in $(WHEEL_TARGETS); do \
		case $$target in *-musl) compat=musllinux_1_2 ;; *) compat=manylinux2014 ;; esac; \
		echo "==> $$target ($$compat)"; \
		maturin build --locked --profile dist --zig --target $$target --compatibility $$compat --out target/wheels \
			-i $(addprefix python,$(PYTHONS)) || exit 1; \
	done

sdist:  ## Source distribution
	python3 scripts/stage_docs.py
	maturin sdist --out target/wheels

check-dist:  ## What the wheels and the sdist in target/wheels hold, and their metadata (as the release checks them)
	python3 scripts/check_dist.py target/wheels --pythons "$(PYTHONS)"

clean:  ## Remove build artifacts (the native modules that editable installs put in python/bsonic too)
	cargo clean
	rm -rf target/wheels .pytest_cache .ruff_cache python/bsonic/_core.*.so python/bsonic/_core.*.pyd
	@# uv builds the extension again only when one of its cache keys ([tool.uv] in pyproject.toml)
	@# changes: a newer pyproject.toml has the next `uv run` build the modules removed above.
	touch pyproject.toml
