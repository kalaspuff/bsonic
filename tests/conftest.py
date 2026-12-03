"""Shared fixtures.

``BSONIC_TEST_EVENT_LOOP=uvloop`` runs every async test on uvloop's event loop instead of
asyncio's.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

EVENT_LOOPS = ("asyncio", "uvloop")


class UvloopLoops:
    """Runs async tests on uvloop's event loop (registered for ``BSONIC_TEST_EVENT_LOOP=uvloop``)."""

    def pytest_asyncio_loop_factories(self, config: pytest.Config, item: pytest.Item) -> dict[str, Any]:
        import uvloop

        return {"uvloop": uvloop.new_event_loop}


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
