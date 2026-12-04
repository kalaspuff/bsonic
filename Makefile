# Development tasks. All Python commands run through uv, which rebuilds the native
# extension when Rust sources change.

.PHONY: help sync check lint fmt typecheck test test-rust test-parity test-topologies docs-check wheels sdist clean

help:  ## List targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-12s %s\n", $$1, $$2}'

sync:  ## Install dependencies and build the extension
	uv sync

check: lint typecheck docs-check test-rust test-parity test  ## Everything CI runs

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

typecheck:  ## Python type checking (pyrefly; the typing suite and examples with pyright and mypy too)
	uv run pyrefly check
	uv run python scripts/check_typing.py

test:  ## Python tests, one worker per CPU (integration tests on a standalone mongod started for them)
	uv run pytest -n auto --dist worksteal

test-rust:  ## Rust tests (the driver tests on a standalone mongod started for them)
	uv run python scripts/mongodb.py run --topology standalone -- cargo test --workspace

test-parity:  ## Differential tests of the in-memory query engine against MongoDB 7.0 and 8.0
	@for version in 7.0 8.0; do \
		BSONIC_TEST_MQL_REQUIRED=1 uv run python scripts/mongodb.py run --version $$version -- cargo test -p bsonic-core --test mql_differential || exit 1; \
	done

test-topologies:  ## Integration and Rust driver tests on a standalone server, a replica set and a sharded cluster
	@for topology in standalone replset sharded; do \
		echo "==> $$topology"; \
		uv run python scripts/mongodb.py run --topology $$topology -- uv run pytest tests/integration -n 4 --dist worksteal || exit 1; \
		uv run python scripts/mongodb.py run --topology $$topology -- cargo test -p bsonic-core --test driver || exit 1; \
	done

docs-check:  ## Code/docs consistency checks
	uv run python scripts/check_consistency.py

WHEEL_TARGETS ?= x86_64-unknown-linux-gnu aarch64-unknown-linux-gnu x86_64-unknown-linux-musl aarch64-unknown-linux-musl

wheels:  ## Release wheels (dist profile) for x86_64/aarch64 × glibc/musl, built like release.yml (needs zig)
	@for target in $(WHEEL_TARGETS); do \
		case $$target in *-musl) compat=musllinux_1_2 ;; *) compat=manylinux2014 ;; esac; \
		echo "==> $$target ($$compat)"; \
		maturin build --locked --profile dist --zig --target $$target --compatibility $$compat --out target/wheels || exit 1; \
	done

sdist:  ## Source distribution
	maturin sdist --out target/wheels

clean:  ## Remove build artifacts
	cargo clean
	rm -rf target/wheels .pytest_cache .ruff_cache
