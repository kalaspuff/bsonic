"""Fixtures of the integration tests: a client of the test deployment and a database per test.

The deployment is a MongoDB server, or bsonic's in-memory MongoDB with ``BSONIC_TEST_BACKEND=memory``
(a store of its own for each test). Tests make clients of it with the ``connect`` fixture; those that
need a server's connection string take ``mongodb_uri``, which skips them on the in-memory MongoDB,
and those that need what it does not implement are marked ``server``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import bsonic
from bsonic import _core
from bsonic.testing import MemoryStore

#: ``mongodb`` (a server) or ``memory`` (bsonic's in-memory MongoDB), from ``BSONIC_TEST_BACKEND``.
BACKEND = os.environ.get("BSONIC_TEST_BACKEND", "mongodb")
#: The release and the topology of the in-memory MongoDB.
MEMORY_VERSION = os.environ.get("BSONIC_TEST_MEMORY_VERSION", "8.0")
MEMORY_TOPOLOGY = os.environ.get("BSONIC_TEST_MEMORY_TOPOLOGY", "replica_set")

#: Makes a client of the test deployment: ``bsonic.Client``'s keyword arguments.
type Connect = Callable[..., bsonic.Client]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skips the tests marked ``server`` on the in-memory MongoDB."""
    if BACKEND != "memory":
        return
    for item in items:
        marker = item.get_closest_marker("server")
        if marker is not None:
            reason = marker.args[0] if marker.args else "needs a MongoDB server"
            item.add_marker(pytest.mark.skip(reason=f"in-memory MongoDB: {reason}"))


@pytest.fixture(scope="session")
def backend() -> str:
    """``mongodb`` or ``memory``: what the tests run on."""
    return BACKEND


@pytest.fixture(scope="session")
def mongodb_uri() -> Iterator[str]:
    """The connection string of the test deployment (see tests/conftest.py). Skips the test on the
    in-memory MongoDB."""
    if BACKEND == "memory":
        pytest.skip("needs a MongoDB server's connection string (the tests run on the in-memory MongoDB)")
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
def deployment_version(request: pytest.FixtureRequest) -> str | None:
    """The version ``scripts/mongodb.py`` says the test deployment runs (``"8.0.38"``; the in-memory
    MongoDB's release, ``"8.0.0"``), or ``None`` for a deployment it did not start."""
    if BACKEND == "memory":
        return f"{MEMORY_VERSION}.0"
    request.getfixturevalue("mongodb_uri")
    return os.environ.get("BSONIC_TEST_SERVER_VERSION") or None


@pytest.fixture(scope="session")
def topology(request: pytest.FixtureRequest) -> str:
    """``standalone``, ``replset`` or ``sharded``."""
    if BACKEND == "memory":
        return "standalone" if MEMORY_TOPOLOGY == "standalone" else "replset"
    request.getfixturevalue("mongodb_uri")
    return os.environ.get("BSONIC_TEST_TOPOLOGY", "standalone")


@pytest.fixture
def memory_store() -> MemoryStore:
    """The in-memory MongoDB of the test (``BSONIC_TEST_BACKEND=memory``)."""
    return MemoryStore(server_version=MEMORY_VERSION, topology=MEMORY_TOPOLOGY)


@pytest.fixture
def connect(request: pytest.FixtureRequest) -> Connect:
    """Makes a client of the test deployment with ``bsonic.Client``'s keyword arguments (the
    caller closes it)."""
    if BACKEND == "memory":
        store: MemoryStore = request.getfixturevalue("memory_store")
        return lambda **options: bsonic.Client(store=store, **options)
    uri: str = request.getfixturevalue("mongodb_uri")
    return lambda **options: bsonic.Client(uri, **options)


def _name(request: pytest.FixtureRequest) -> str:
    test = re.sub(r"[^A-Za-z0-9_]", "_", request.node.name.removeprefix("test_"))[:30]
    return f"bsonic_{test}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def app_name() -> str:
    """The ``app_name`` of the ``client`` fixture: unique, so that fail points target it alone."""
    return f"bsonic-tests-{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def client(connect: Connect, app_name: str) -> AsyncIterator[bsonic.Client]:
    """A client of the test deployment, closed after the test."""
    async with connect(app_name=app_name) as client:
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


#: Whether the test deployment needs users (``scripts/mongodb.py run --auth``): its URI holds the
#: credentials of a root user.
AUTH = os.environ.get("BSONIC_TEST_AUTH") == "1"


def direct_uri(uri: str, host: str) -> str:
    """A connection string of ``host`` alone (``directConnection``), a member of the deployment of
    ``uri``, with the credentials and options of ``uri`` (TLS included) but its replica set."""
    base, _, query = uri.partition("?")
    scheme, _, rest = base.partition("://")
    authority = rest.split("/", 1)[0]
    credentials = authority.rpartition("@")[0]
    options = [option for option in query.split("&") if option and not option.startswith("replicaSet=")]
    userinfo = f"{credentials}@" if credentials else ""
    return f"{scheme}://{userinfo}{host}/?{'&'.join([*options, 'directConnection=true'])}"


def with_database(uri: str, name: str) -> str:
    """``uri`` with the database ``name`` in its path (its options kept)."""
    base, question, options = uri.partition("?")
    scheme, _, rest = base.partition("://")
    return f"{scheme}://{rest.split('/', 1)[0]}/{name}{question}{options}"


@pytest.fixture
async def models(connect: Connect, app_name: str, database: bsonic.Database) -> AsyncIterator[bsonic.Client]:
    """A client whose default database is the test's ``database``: the models' collections are there."""
    async with connect(app_name=app_name, default_database=database.name) as client:
        yield client


async def cancel_once_answered(read: Awaitable[Any], client: bsonic.Client | None = None) -> None:
    """Cancels ``read`` after its answer came, before the event loop handed it over.

    The loop is blocked while the server answers, so the cancellation, not the answer, reaches the
    read first: what a timeout around a read does when the answer is on its way. Given the
    ``client`` that makes the call, the loop stays blocked until the call ended on the core (see
    :func:`_answered`); without one, for 0.3 s, and a write the server has not answered by then (a
    loaded machine) finishes on its own, and is waited for.
    """
    task = asyncio.ensure_future(read)
    await _answered(task, client)
    task.cancel()
    await _cancelled(task)


async def cancel_once_handed_over(call: Awaitable[Any], client: bsonic.Client | None = None) -> None:
    """Cancels ``call`` after the event loop handed its answer over, before its task resumed.

    The loop is blocked while the server answers (until the call ended on the core, given the
    ``client`` that makes it: see :func:`_answered`); then, in one iteration of asyncio's loop, the
    native call's future is resolved first and the cancellation comes next (a timer that expires
    as the answer comes does that). uvloop runs its timers first, which cancels the call before its
    answer is handed over, as :func:`cancel_once_answered` does.
    """
    task = asyncio.ensure_future(call)
    await _answered(task, client)
    asyncio.get_running_loop().call_later(0, task.cancel)
    await _cancelled(task)


async def _answered(task: asyncio.Future[Any], client: bsonic.Client | None, timeout: float = 10) -> None:
    """Lets ``task`` make its native call, then blocks the event loop while the call runs on the core.

    Given ``client``, it blocks until the client's core counts one more call ended (``metrics()``,
    read without the loop), for up to ``timeout``: a write cancelled before it checked out a
    connection is dropped unsent, and reports nothing, which a fixed sleep allowed on a loaded
    machine (#332). Without one, it blocks for 0.3 s.
    """
    ended = _calls_ended(client)
    await asyncio.sleep(0)  # the task makes its native call
    if client is None:
        time.sleep(0.3)  # noqa: ASYNC251 - blocks the loop on purpose while the answer comes
        return
    deadline = time.monotonic() + timeout
    while _calls_ended(client) == ended:
        if task.done() or time.monotonic() > deadline:
            raise AssertionError(f"the call did not end on the core within {timeout:g} s (task: {task!r})")
        time.sleep(0.005)  # noqa: ASYNC251 - blocks the loop on purpose while the answer comes
    # And while the core hands the outcome to the bridge (microseconds, with nothing left to await):
    # should a loaded machine take longer, the cancellation reaches the call before the loop hands
    # the outcome over, which the core reports too (as cancel_once_answered does).
    time.sleep(0.05)  # noqa: ASYNC251


def _calls_ended(client: bsonic.Client | None) -> int:
    """How many calls the client's core has ended (successful or not)."""
    if client is None:
        return 0
    return client.metrics().calls


async def cancel_once_held(call: Awaitable[Any], fail_points: FailPoints, *, commands: int = 1) -> None:
    """Cancels ``call`` while the server holds its command (a ``blockConnection`` fail point it ran into).

    The write was sent: the core finishes it on its own, after the call raised ``CancelledError``.
    ``commands`` is how many commands of the call (sent concurrently) the server holds first.
    """
    task = asyncio.ensure_future(call)
    await fail_points.entered(commands=commands)
    task.cancel()
    async with asyncio.timeout(30):
        with pytest.raises(asyncio.CancelledError):
            await task


async def cancelled_event(reported: asyncio.Queue[bsonic.Event]) -> bsonic.Event:
    """The next ``operation.cancelled`` event of ``reported``, once the writes cancelled before have ended.

    A write cancelled after it was sent finishes on the server's time, which a loaded machine
    stretches past any fixed bound (a CI runner whose mongod stalled for ten seconds, #470): this
    waits for the writes to end, as the core tracks them (pytest-timeout bounds the test), and
    then for the event, which the client delivers within a second of their end.
    """
    await _core.cancelled_writes_ended()
    return await asyncio.wait_for(reported.get(), 10)


async def _cancelled(task: asyncio.Future[Any]) -> None:
    """Waits for a cancelled call, and for a write it had sent to end.

    On a loaded machine the server may not have answered within the sleep: the core then finishes the
    write on its own, and a test that reads next must not read before it ended.
    """
    async with asyncio.timeout(30):
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await _core.cancelled_writes_ended()


class FailPoints:
    """Makes the server fail commands of one client (``failCommand``, a test command).

    A fail point is a setting of the whole server, and a later one replaces an earlier one: tests
    that set one hold a lock across processes (xdist workers) for as long as it is set, and limit
    it to their client's ``appName``. The in-memory MongoDB of a test is its own: no lock.
    """

    def __init__(
        self, admin: bsonic.Client, app_name: str, lock_path: Path | None, store: MemoryStore | None = None
    ) -> None:
        self._admin = admin
        self._app_name = app_name
        self._lock_path = lock_path
        self._store = store
        self._entered = 0  # how often the server had entered the fail point when it was set

    @contextlib.asynccontextmanager
    async def fail(self, commands: Sequence[str], *, times: int = 1, **data: Any) -> AsyncGenerator[None]:
        """Fails ``commands`` (``"insert"``, ``"find"``, ...) ``times`` times while the block runs.

        ``data`` is the rest of ``failCommand``'s data: ``errorCode``, ``errorLabels``,
        ``closeConnection``, ``blockConnection`` with ``blockTimeMS``, ``writeConcernError``.
        """
        async with self._locked():
            try:
                reply = await self._configure(
                    {"times": times}, {"failCommands": list(commands), "appName": self._app_name, **data}
                )
                self._entered = int(reply.get("count", 0))
                yield
            finally:
                await self._configure("off", {})

    async def entered(self, timeout: float = 30, *, commands: int = 1) -> None:
        """Waits until ``commands`` commands have run into the fail point (a ``blockConnection`` one holds them now).

        A test that cancels a write while the server holds it needs the write to have been sent:
        how long that takes (encoding documents, a connection checked out) depends on the machine,
        which a sleep cannot know.
        """
        if self._store is not None:
            # The fault is spent as its first command starts, and the command waits after that.
            async with asyncio.timeout(timeout):
                while self._store.pending_faults:  # noqa: ASYNC110 - the store has nothing to wait on
                    await asyncio.sleep(0.005)
            return
        await self._admin["admin"].command(
            {
                "waitForFailPoint": "failCommand",
                "timesEntered": self._entered + commands,
                "maxTimeMS": int(timeout * 1000),
            }
        )

    @contextlib.asynccontextmanager
    async def _locked(self) -> AsyncGenerator[None]:
        if self._lock_path is None:
            yield
            return
        import fcntl

        with self._lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    async def _configure(self, mode: str | Mapping[str, Any], data: Mapping[str, Any]) -> Mapping[str, Any]:
        return await self._admin["admin"].command({"configureFailPoint": "failCommand", "mode": mode, "data": data})


@pytest.fixture
async def fail_points(connect: Connect, app_name: str, request: pytest.FixtureRequest) -> AsyncIterator[FailPoints]:
    """Fail points for the ``client`` fixture's commands (see :class:`FailPoints`)."""
    if BACKEND == "memory":
        store: MemoryStore = request.getfixturevalue("memory_store")
        async with connect(app_name="bsonic-tests-admin") as admin:
            yield FailPoints(admin, app_name, None, store)
        return
    if sys.platform == "win32":
        pytest.skip("the fail point lock needs fcntl")
    mongodb_uri: str = request.getfixturevalue("mongodb_uri")
    digest = hashlib.sha256(mongodb_uri.encode()).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"bsonic-fail-point-{digest}.lock"
    async with connect(app_name="bsonic-tests-admin") as admin:
        yield FailPoints(admin, app_name, lock_path)
