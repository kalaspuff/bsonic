"""A pytest plugin for applications built on bsonic: a fresh client for each test, in memory or on a server.

It is opt-in: bsonic registers no ``pytest11`` entry point, so nothing loads in a project that
merely installs it. Enable it in a ``conftest.py`` at the root of the tests, or on the command
line::

    pytest_plugins = ["bsonic.testing.pytest"]      # conftest.py
    pytest -p bsonic.testing.pytest                  # or on the command line

pytest itself is not a dependency of bsonic: the plugin imports it, so enable it where pytest is
installed. What it provides:

* ``bsonic_client``: a client of its own for each test, closed after it. It is an in-memory
  MongoDB (:func:`bsonic.testing.memory_client`) by default, or a real server when a connection
  string is given (``--bsonic-uri``, or the ``BSONIC_TEST_URI`` environment variable), with a
  database of its own for each test, dropped after it.
* ``bsonic_use``: that client, inside :func:`bsonic.use`, so that model calls need no client.
  Set ``bsonic_use = true`` in the pytest configuration (or give ``--bsonic-use``) to run every
  test in it.
* ``bsonic_store``: the in-memory MongoDB of the test, to share between clients.
* ``bsonic_client_options``: the options of the client, which a test module or ``conftest.py``
  overrides.
* ``bsonic_index_modules`` (configuration, one module on each line): the modules whose declared
  models get their indexes ensured for each test's client (``*`` for every declared model). The
  fixture imports them, and refuses one that cannot be imported or defines no models. A test of
  the client that fails with ``DID NOT RAISE`` of a unique-constraint error gets a hint of what
  indexes were ensured: no unique index refuses a duplicate until ``ensure_indexes()`` made it.
* ``@pytest.mark.bsonic_server("reason")``: the test needs a real server, and is skipped when the
  tests run in memory.

The fixtures are plain, synchronous ones that run their async work on an event loop of their own,
so they work the same with pytest-asyncio (strict or auto mode), anyio or no async plugin at
all, and with pytest-xdist (each worker has its own tests, clients and databases). See
``docs/guides/testing.md``.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import threading
import uuid
from typing import TYPE_CHECKING, Any

import pytest

import bsonic
from bsonic.testing import MemoryStore, memory_client

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Iterator, Mapping

    from pluggy import Result

__all__ = [
    "bsonic_client",
    "bsonic_client_options",
    "bsonic_store",
    "bsonic_use",
    "pytest_addoption",
    "pytest_configure",
    "pytest_runtest_makereport",
    "pytest_runtest_setup",
]

#: The environment variable of the connection string of a real server.
URI_ENV = "BSONIC_TEST_URI"

#: What ``bsonic_index_modules`` ensured for the test's client, kept on the test by ``bsonic_client``.
_ENSURED = pytest.StashKey[list[str]]()

#: The errors a unique index raises, as ``pytest.raises`` names them when nothing raised.
_UNIQUE_ERRORS = ("UniqueConstraintError", "DuplicateKeyError")

#: (name, ini type, help): each is a configuration option, and has a command line option too.
_SETTINGS = (
    ("bsonic_uri", "string", "connection string of a MongoDB server to run the tests against (default: in memory)"),
    ("bsonic_server_version", "string", "MongoDB release the in-memory MongoDB answers as: 7.0 or 8.0 (default 8.0)"),
    ("bsonic_topology", "string", "the in-memory MongoDB's topology: replica_set (default) or standalone"),
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Adds the plugin's options (``--bsonic-uri``, ``--bsonic-server-version``, ...)."""
    group = parser.getgroup("bsonic", "bsonic")
    for name, kind, help_text in _SETTINGS:
        flag = "--" + name.replace("_", "-")
        if name == "bsonic_uri":  # a connection string may hold credentials: not in a committed file
            group.addoption(flag, dest=name, default=None, help=f"{help_text} (also the {URI_ENV} variable)")
        else:
            group.addoption(flag, dest=name, default=None, help=f"{help_text} (also the {name} option)")
            parser.addini(name, help_text, type=kind)
    group.addoption(
        "--bsonic-use",
        dest="bsonic_use",
        action="store_true",
        default=None,
        help="run every test inside bsonic.use(the test's client) (also the bsonic_use option)",
    )
    parser.addini("bsonic_use", "run every test inside bsonic.use(the test's client)", type="bool", default=False)
    parser.addini(
        "bsonic_index_modules",
        "modules whose declared models get their indexes ensured on each test's client ('*': all of them)",
        type="linelist",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Registers the ``bsonic_server`` marker."""
    config.addinivalue_line(
        "markers", "bsonic_server(reason): needs a real MongoDB server; skipped when the tests run in memory"
    )


def _setting(config: pytest.Config, name: str) -> Any:
    """A setting: its command line option, else its configuration option."""
    value = config.getoption(name, default=None)
    if value is not None:
        return value
    if name == "bsonic_uri":
        return os.environ.get(URI_ENV) or None
    return config.getini(name) or None


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skips tests marked ``bsonic_server`` unless the tests run against a server."""
    marker = item.get_closest_marker("bsonic_server")
    if marker is not None and _setting(item.config, "bsonic_uri") is None:
        reason = marker.args[0] if marker.args else marker.kwargs.get("reason", "needs a real MongoDB server")
        pytest.skip(f"{reason} (give --bsonic-uri or set {URI_ENV})")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Result[Any]]:
    """Adds a hint to a test of the plugin's client that expected a unique-constraint error, and got none.

    A unique index exists once ``ensure_indexes()`` made it, so a test of a unique field fails with
    ``DID NOT RAISE`` when ``bsonic_index_modules`` does not name the model's module (#514).
    """
    outcome = yield
    ensured = item.stash.get(_ENSURED, None)
    if ensured is None or call.when != "call" or call.excinfo is None:
        return
    if not call.excinfo.errisinstance(pytest.fail.Exception):
        return
    message = str(call.excinfo.value)
    if "DID NOT RAISE" not in message or not any(name in message for name in _UNIQUE_ERRORS):
        return
    if not ensured:
        why = (
            "bsonic_index_modules is not set, so this test's client has no indexes, and no unique index refuses a "
            "duplicate"
        )
    elif "*" in ensured:
        why = (
            "bsonic_index_modules = * ensured the indexes of the models declared when the test started: a model "
            "declared inside a function, or imported later, is not among them"
        )
    else:
        why = (
            f"the plugin ensured the indexes of the models of {', '.join(ensured)} only, as bsonic_index_modules "
            "says: does it name the module that declares the model?"
        )
    report = outcome.get_result()
    report.sections.append(
        (
            "bsonic",
            f"{why}. Name the model's module in bsonic_index_modules (pytest configuration, one module on each line; "
            "* for every declared model), or call `await bsonic_client.ensure_indexes(Model)` in the test "
            "(bsonic guide testing#indexes).",
        )
    )


def _run[T](work: Callable[[], Awaitable[T]]) -> T:
    """Runs async ``work`` to its end on an event loop of its own.

    Not ``asyncio.run``, which makes its loop the current one and clears it after: that would pull
    the loop out from under an async plugin that set one. Clients work from any loop. A thread
    runs it when a loop is running in this one already.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _run_here(work)
    outcome: list[T] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            outcome.append(_run_here(work))
        except BaseException as error:  # noqa: BLE001 - passed on to the caller
            errors.append(error)

    thread = threading.Thread(target=target, name="bsonic-pytest")
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return outcome[0]


def _run_here[T](work: Callable[[], Awaitable[T]]) -> T:
    async def run() -> T:
        return await work()

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(run())
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def _database_name(request: pytest.FixtureRequest) -> str:
    test = re.sub(r"[^A-Za-z0-9_]", "_", request.node.name)[:30].strip("_")
    return f"bsonic_test_{test}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def bsonic_client_options() -> Mapping[str, Any]:
    """The keyword arguments of the test's client (``bsonic.Client``'s), empty by default.

    Override it in a test module or a ``conftest.py``::

        @pytest.fixture
        def bsonic_client_options():
            return {"timeout": 5, "unsaved_refs": "raise"}

    Leave ``default_database`` out: the client's default database is unique to each test, and one
    named here is shared by every test on a server, which then meet each other's data, and is never
    dropped.
    """
    return {}


@pytest.fixture
def bsonic_store(request: pytest.FixtureRequest) -> MemoryStore:
    """The in-memory MongoDB of the test, which its clients share (skips the test against a server)."""
    if _setting(request.config, "bsonic_uri") is not None:
        pytest.skip("this test needs the in-memory MongoDB, and the tests run against a server")
    return MemoryStore(
        server_version=_setting(request.config, "bsonic_server_version") or "8.0",
        topology=_setting(request.config, "bsonic_topology") or "replica_set",
    )


@pytest.fixture
def bsonic_client(request: pytest.FixtureRequest, bsonic_client_options: Mapping[str, Any]) -> Iterator[bsonic.Client]:
    """A client for the test: an in-memory MongoDB of its own, or a database of its own on a server.

    With a connection string (``--bsonic-uri`` or ``BSONIC_TEST_URI``) it is a client of that
    server whose default database is unique to the test and dropped after it (models that name
    another database with ``database=`` are not isolated; a ``default_database`` that
    ``bsonic_client_options`` gives is used and never dropped). Without, it is a
    :func:`~bsonic.testing.memory_client` of ``bsonic_store``. Either way it is closed after the
    test, and the indexes of the models of ``bsonic_index_modules`` are ensured first.
    """
    uri = _setting(request.config, "bsonic_uri")
    generated = _database_name(request)
    options: dict[str, Any] = {"default_database": generated, **bsonic_client_options}
    if uri is None:
        store: MemoryStore = request.getfixturevalue("bsonic_store")
        client = memory_client(store=store, **options)
    else:
        client = bsonic.Client(uri, **options)
    try:
        modules: list[str] = request.config.getini("bsonic_index_modules")
        request.node.stash[_ENSURED] = modules
        if modules:
            everything = "*" in modules
            if not everything:
                _import_index_modules(modules)
            _run(lambda: client.ensure_indexes(module=None if everything else modules))
        yield client
    finally:
        _run(lambda: _close(client, drop=generated if uri is not None else None))


def _import_index_modules(modules: list[str]) -> None:
    """Imports the modules of ``bsonic_index_modules``, so that their models are declared, and checks each defines some.

    A model is registered when its class is created: a module nothing imported yet (the models of
    an application the test file imports in a function, say) would otherwise ensure no indexes,
    and a test of a unique constraint would pass its writes. A name that cannot be imported, or
    a module with no models, fails the test's setup with what to change.
    """
    for name in modules:
        hint = " (one module on each line)" if len(name.split()) > 1 else ""
        try:
            importlib.import_module(name)
        except ImportError as error:
            pytest.fail(f"bsonic_index_modules names {name!r}, which cannot be imported{hint}: {error}", pytrace=False)
        if not bsonic.declared_models(module=name):
            pytest.fail(
                f"bsonic_index_modules names {name!r}, which defines no models: name the modules that define them "
                "(their submodules count; models defined inside functions do not)",
                pytrace=False,
            )


async def _close(client: bsonic.Client, *, drop: str | None) -> None:
    """Closes the client, after dropping the database ``drop`` names (the one the plugin made up: never another)."""
    try:
        if drop is not None and client.default_database == drop:
            await client.database(drop).drop()
    finally:
        await client.close()


@pytest.fixture
def bsonic_use(bsonic_client: bsonic.Client) -> Iterator[bsonic.Client]:
    """The test's client, with model calls that pass none using it (:func:`bsonic.use`)."""
    with bsonic.use(bsonic_client):
        yield bsonic_client


@pytest.fixture(autouse=True)
def _bsonic_use_everywhere(request: pytest.FixtureRequest) -> None:
    """Runs every test in ``bsonic_use`` when the ``bsonic_use`` option is on."""
    if _setting(request.config, "bsonic_use"):
        request.getfixturevalue("bsonic_use")
