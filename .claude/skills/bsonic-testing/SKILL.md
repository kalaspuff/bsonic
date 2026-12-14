---
name: bsonic-testing
description: Run and debug bsonic's tests against real MongoDB deployments (standalone, replica set, sharded cluster, 7.0 to 9.0), the in-memory MongoDB, uvloop and free-threaded Python, and settle differences between the in-memory MongoDB and a server. Use when integration or driver tests fail on one deployment, when adding tests that depend on the topology or the server version, or when checking protocol behaviour.
---

# Testing against servers

1. **Deployments** come from `scripts/mongodb.py` (standard library only, binaries cached in
   `~/.cache/bsonic/mongodb`, never in the repository):
   `python scripts/mongodb.py run --topology replset --server-version 8.0 -- uv run pytest
   tests/integration -n 4` exports `BSONIC_TEST_URI`, `BSONIC_TEST_TOPOLOGY` and
   `BSONIC_TEST_SERVER_VERSION`; `serve` prints a URI to try things on. Without `BSONIC_TEST_URI`,
   `tests/conftest.py` starts a standalone itself. `--auth` starts servers that need users (a
   root user whose credentials the URI carries; `BSONIC_TEST_AUTH=1`) and `--tls` servers that
   take only TLS, with certificates made per run by the `openssl` command
   (`BSONIC_TEST_TLS_DIR`: `ca.pem`, `client.pem`, `other-ca.pem`; the URI names `tlsCAFile`), on
   every topology. A test that builds its own connection string from the hosts of
   `BSONIC_TEST_URI` drops the credentials and the TLS options.
2. **The in-memory MongoDB**: `BSONIC_TEST_BACKEND=memory uv run pytest tests/integration -n 4`
   (`BSONIC_TEST_MEMORY_VERSION`, `BSONIC_TEST_MEMORY_TOPOLOGY`; `make test-memory` runs both
   releases and topologies). A test that needs what it refuses is marked
   `@pytest.mark.server("reason")`; one that needs a connection string takes `mongodb_uri`.
3. **When a test fails on one deployment only**, read the server's documentation and the
   measured answers in `docs/parity/README.md` first: usually the server is right. Differences
   between topologies are checked with the `topology` fixture and between versions with
   `await client.server_version()` (CI's newest version is 9.0, which words some errors
   differently from 7.0 and 8.0; mongos reports write refusals as `WriteError`). A fix for the
   in-memory MongoDB goes with a case in `crates/bsonic-core/tests/mql_differential` (named for
   the rule, passing against 7.0 and 8.0: `make test-parity`) and a refreshed log in `docs/parity`.
4. **Fail points** (`failCommand`) are a setting of the whole server: use the `fail_points`
   fixture (it limits one to the client's `appName` and takes turns across xdist workers), keep
   `blockTimeMS` short, and prefer codes that are not state changes (`ShutdownInProgress` makes
   the driver wait for a heartbeat). To test a race with a write in flight, hold it with a
   `blockConnection` fail point and cancel once `fail_points.entered()`, not with a sleep.
5. **Event loops and interpreters**: `BSONIC_TEST_EVENT_LOOP=uvloop uv run pytest ...`; free
   threaded Python in its own environment
   (`UV_PROJECT_ENVIRONMENT=.venv-3.15t uv run -p 3.15t pytest ...`).
6. **Rust driver tests**: `python scripts/mongodb.py run -- cargo test -p bsonic-core --test
   driver` (they skip without `BSONIC_TEST_URI`).
7. After switching branches that change Rust sources, run plain `uv run` (it rebuilds); with
   `--no-sync` it reuses the last built extension.
8. Kill a stray deployment by its PID, never with `pkill -f`.
