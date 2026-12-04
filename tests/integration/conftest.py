"""Fixtures of the integration tests: a client of the test deployment and a database per test."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sys
import tempfile
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import bsonic


@pytest.fixture(scope="session")
def mongodb_uri() -> Iterator[str]:
    """The connection string of the test deployment (see tests/conftest.py)."""
    uri = os.environ.get("BSONIC_TEST_URI")
    if uri:
        yield uri
        return
    if reason := os.environ.get("BSONIC_TEST_MONGODB_SKIP"):
        pytest.skip(reason)
    if error := os.environ.get("BSONIC_TEST_MONGODB_ERROR"):
        pytest.fail(error)
    import mongodb

    if not mongodb.supported():
        pytest.skip("no MongoDB download for this platform: set BSONIC_TEST_URI")
    with mongodb.deployment("standalone") as running:  # a run the main process did not start one for
        os.environ["BSONIC_TEST_SERVER_VERSION"] = running.version
        yield running.uri


@pytest.fixture(scope="session")
def deployment_version(mongodb_uri: str) -> str | None:
    """The version ``scripts/mongodb.py`` says the test deployment runs (``"8.0.38"``), or ``None``
    for a deployment it did not start."""
    return os.environ.get("BSONIC_TEST_SERVER_VERSION") or None


@pytest.fixture(scope="session")
def topology(mongodb_uri: str) -> str:
    """``standalone``, ``replset`` or ``sharded``."""
    return os.environ.get("BSONIC_TEST_TOPOLOGY", "standalone")


def _name(request: pytest.FixtureRequest) -> str:
    test = re.sub(r"[^A-Za-z0-9_]", "_", request.node.name.removeprefix("test_"))[:30]
    return f"bsonic_{test}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def app_name() -> str:
    """The ``app_name`` of the ``client`` fixture: unique, so that fail points target it alone."""
    return f"bsonic-tests-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def client(mongodb_uri: str, app_name: str) -> AsyncIterator[bsonic.Client]:
    """A client of the test deployment, closed after the test."""
    async with bsonic.Client(mongodb_uri, app_name=app_name) as client:
        yield client


@pytest.fixture
async def database(client: bsonic.Client, request: pytest.FixtureRequest) -> AsyncIterator[bsonic.Database]:
    """A database of the test's own, dropped after it."""
    database = client[_name(request)]
    yield database
    if not client.closed:
        await database.drop()


@pytest.fixture
def collection(database: bsonic.Database) -> bsonic.Collection:
    """A collection of the test's database."""
    return database["items"]


def with_database(uri: str, name: str) -> str:
    """``uri`` with the database ``name`` in its path (its options kept)."""
    base, question, options = uri.partition("?")
    scheme, _, rest = base.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0]}/{name}{question}{options}"


@pytest.fixture
async def models(mongodb_uri: str, app_name: str, database: bsonic.Database) -> AsyncIterator[bsonic.Client]:
    """A client whose default database is the test's ``database``: the models' collections are there."""
    async with bsonic.Client(mongodb_uri, app_name=app_name, default_database=database.name) as client:
        yield client


class FailPoints:
    """Makes the server fail commands of one client (``failCommand``, a test command).

    A fail point is a setting of the whole server, and a later one replaces an earlier one: tests
    that set one hold a lock across processes (xdist workers) for as long as it is set, and limit
    it to their client's ``appName``.
    """

    def __init__(self, admin: bsonic.Client, app_name: str, lock_path: Path) -> None:
        self._admin = admin
        self._app_name = app_name
        self._lock_path = lock_path

    @contextlib.asynccontextmanager
    async def fail(self, commands: Sequence[str], *, times: int = 1, **data: Any) -> AsyncGenerator[None]:
        """Fails ``commands`` (``"insert"``, ``"find"``, ...) ``times`` times while the block runs.

        ``data`` is the rest of ``failCommand``'s data: ``errorCode``, ``errorLabels``,
        ``closeConnection``, ``blockConnection`` with ``blockTimeMS``, ``writeConcernError``.
        """
        import fcntl

        with self._lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                await self._configure(
                    {"times": times}, {"failCommands": list(commands), "appName": self._app_name, **data}
                )
                yield
            finally:
                await self._configure("off", {})
                fcntl.flock(lock, fcntl.LOCK_UN)

    async def _configure(self, mode: str | Mapping[str, Any], data: Mapping[str, Any]) -> None:
        await self._admin["admin"].command({"configureFailPoint": "failCommand", "mode": mode, "data": data})


@pytest.fixture
async def fail_points(mongodb_uri: str, app_name: str) -> AsyncIterator[FailPoints]:
    """Fail points for the ``client`` fixture's commands (see :class:`FailPoints`)."""
    if sys.platform == "win32":
        pytest.skip("the fail point lock needs fcntl")
    digest = hashlib.sha256(mongodb_uri.encode()).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"bsonic-fail-point-{digest}.lock"
    async with bsonic.Client(mongodb_uri, app_name="bsonic-tests-admin") as admin:
        yield FailPoints(admin, app_name, lock_path)
