"""Shared fixtures and the MongoDB deployment of the integration tests.

``BSONIC_TEST_EVENT_LOOP=uvloop`` runs every async test on uvloop's event loop instead of
asyncio's.

``BSONIC_TEST_BACKEND=memory`` runs the integration tests on bsonic's in-memory MongoDB
(``bsonic.testing``) rather than a server: ``BSONIC_TEST_MEMORY_VERSION`` (``7.0`` or ``8.0``, the
default) and ``BSONIC_TEST_MEMORY_TOPOLOGY`` (``replica_set``, the default, or ``standalone``)
choose the deployment it acts as. Tests marked ``server`` (what it does not implement) are skipped.

The integration and end-to-end tests run against ``BSONIC_TEST_URI`` when it is set
(``python scripts/mongodb.py run --topology replset -- uv run pytest`` sets it, with
``BSONIC_TEST_TOPOLOGY`` and ``BSONIC_TEST_SERVER_VERSION``). Otherwise a test run that includes
them starts a standalone mongod with ``scripts/mongodb.py`` (downloaded once into
``~/.cache/bsonic/mongodb``), shared by the xdist workers, and stops it at the end: the newest
pinned MongoDB release, or the series ``BSONIC_MONGODB_VERSION`` names (``7.0``).
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

import pytest

EVENT_LOOPS = ("asyncio", "uvloop")


def _hypothesis_profiles() -> None:
    """Hypothesis's profiles: ``ci`` (the default, bounded), ``long`` (local runs), ``BSONIC_HYPOTHESIS_EXAMPLES``.

    ``BSONIC_HYPOTHESIS_EXAMPLES=5000 uv run pytest tests/unit/test_property_round_trips.py`` runs
    each property with that many examples; ``--hypothesis-profile=long`` with 2,000.
    """
    from hypothesis import HealthCheck, settings

    # Integration properties take the function-scoped client fixtures: each example writes
    # documents of its own, so sharing the fixture between examples is what they mean to do.
    checks = [HealthCheck.function_scoped_fixture, HealthCheck.too_slow, HealthCheck.data_too_large]
    settings.register_profile("ci", max_examples=60, deadline=None, suppress_health_check=checks, print_blob=True)
    settings.register_profile("long", max_examples=2000, deadline=None, suppress_health_check=checks, print_blob=True)
    examples = os.environ.get("BSONIC_HYPOTHESIS_EXAMPLES")
    if examples:
        settings.register_profile(
            "examples", max_examples=int(examples), deadline=None, suppress_health_check=checks, print_blob=True
        )
        settings.load_profile("examples")
    else:
        settings.load_profile("ci")


_hypothesis_profiles()
BACKENDS = ("mongodb", "memory")
ROOT = Path(__file__).resolve().parents[1]
#: Suites that need a MongoDB deployment.
SERVER_SUITES = (ROOT / "tests" / "integration", ROOT / "tests" / "e2e")


class UvloopLoops:
    """Runs async tests on uvloop's event loop (registered for ``BSONIC_TEST_EVENT_LOOP=uvloop``)."""

    def pytest_asyncio_loop_factories(self, config: pytest.Config, item: pytest.Item) -> dict[str, Any]:
        import uvloop

        return {"uvloop": uvloop.new_event_loop}


def _selects_server_suites(config: pytest.Config) -> bool:
    """Whether the paths the run collects include integration or end-to-end tests."""
    for argument in config.args:
        path = (config.invocation_params.dir / argument.split("::", 1)[0]).resolve()
        if any(path == suite or suite in path.parents or path in suite.parents for suite in SERVER_SUITES):
            return True
    return False


def _start_mongodb(config: pytest.Config) -> None:
    """Starts a standalone mongod for the whole run (in the main process, before xdist's workers)."""
    import mongodb  # scripts/mongodb.py, on the pytest pythonpath

    try:
        release = mongodb.release()
    except mongodb.MongoDBError as error:  # BSONIC_MONGODB_VERSION names a version that is not pinned
        raise pytest.UsageError(f"BSONIC_MONGODB_VERSION: {error}") from None
    if not mongodb.supported(release):
        os.environ["BSONIC_TEST_MONGODB_SKIP"] = (
            f"no MongoDB {release} download for {'/'.join(part for part in mongodb.target() if part)}: "
            "set BSONIC_TEST_URI to run the integration tests"
        )
        return
    stack = contextlib.ExitStack()
    try:
        running = stack.enter_context(mongodb.deployment("standalone", release))
    except Exception as error:
        stack.close()
        os.environ["BSONIC_TEST_MONGODB_ERROR"] = f"could not start mongod: {error}"
        return
    config.add_cleanup(stack.close)
    os.environ["BSONIC_TEST_URI"] = running.uri
    os.environ["BSONIC_TEST_TOPOLOGY"] = "standalone"
    os.environ["BSONIC_TEST_SERVER_VERSION"] = running.version


def pytest_configure(config: pytest.Config) -> None:
    event_loop = os.environ.get("BSONIC_TEST_EVENT_LOOP", "asyncio")
    if event_loop not in EVENT_LOOPS:
        raise pytest.UsageError(f"BSONIC_TEST_EVENT_LOOP must be one of {', '.join(EVENT_LOOPS)}, not {event_loop!r}")
    if event_loop == "uvloop":
        try:
            import uvloop  # noqa: F401
        except ImportError as error:
            raise pytest.UsageError("BSONIC_TEST_EVENT_LOOP=uvloop needs uvloop installed (not on Windows)") from error
        config.pluginmanager.register(UvloopLoops(), "bsonic-uvloop")
    backend = os.environ.get("BSONIC_TEST_BACKEND", "mongodb")
    if backend not in BACKENDS:
        raise pytest.UsageError(f"BSONIC_TEST_BACKEND must be one of {', '.join(BACKENDS)}, not {backend!r}")
    is_worker = hasattr(config, "workerinput")
    on_server = backend == "mongodb"
    if on_server and not is_worker and "BSONIC_TEST_URI" not in os.environ and _selects_server_suites(config):
        _start_mongodb(config)
