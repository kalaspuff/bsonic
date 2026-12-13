"""bsonic.testing.pytest against a server: a database of its own for each test, dropped after it."""

from __future__ import annotations

import asyncio
import textwrap
import uuid

import pytest

import bsonic

pytestmark = pytest.mark.server("the plugin runs on a server when it is given a connection string")


def test_tests_run_on_a_server_with_a_database_each(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without bsonic_index_modules: a database made for each test, dropped after it.
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)  # the option is what this test gives
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini("[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makepyfile(
        plugin_server_models=textwrap.dedent(
            """
            import bsonic
            from bsonic import Attr

            class Account(bsonic.Model, collection="plugin_server_accounts"):
                email: Attr[str] = bsonic.field(unique=True)
            """
        ),
        test_server=textwrap.dedent(
            """
            import pytest
            import bsonic
            from plugin_server_models import Account

            names = []

            @pytest.mark.bsonic_server("needs a server")
            @pytest.mark.parametrize("n", range(2))
            async def test_each_has_a_database(bsonic_use, n):
                names.append(bsonic_use.default_database)
                assert len(set(names)) == len(names)
                await bsonic_use.ensure_indexes(Account)
                listed = await bsonic_use.list_database_names()
                assert bsonic_use.default_database in listed
                assert not set(names[:-1]) & set(listed)  # the earlier test's database is dropped
                await Account.create(email="ada@example.com")
                with pytest.raises(bsonic.UniqueConstraintError):
                    await Account.create(email="ada@example.com")
                assert await Account.find().count() == 1
                assert bsonic_use.store is None  # a server, not memory

            def test_the_store_needs_memory(bsonic_store):
                raise AssertionError("runs")

            def test_names_are_written_down():
                with open("names.txt", "w") as file:
                    file.write("\\n".join(names))
            """
        ),
    )
    result = pytester.runpytest("--bsonic-uri", mongodb_uri, "-rs")
    result.assert_outcomes(passed=3, skipped=1)
    names = (pytester.path / "names.txt").read_text().split()
    assert len(names) == 2

    # Dropped after each test.
    async def remaining() -> list[str]:
        async with bsonic.Client(mongodb_uri) as client:
            return [name for name in await client.list_database_names() if name in names]

    assert asyncio.run(remaining()) == []


def test_a_database_the_options_name_is_never_dropped(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    name = f"bsonic_plugin_keep_{uuid.uuid4().hex[:8]}"
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini("[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makepyfile(
        test_keep=textwrap.dedent(
            f"""
            import pytest

            @pytest.fixture
            def bsonic_client_options():
                return {{"default_database": "{name}"}}

            async def test_writes(bsonic_client):
                await bsonic_client["{name}"]["things"].insert_one({{"n": 1}})
            """
        )
    )

    async def exists(drop: bool = False) -> bool:
        async with bsonic.Client(mongodb_uri) as client:
            found = name in await client.list_database_names()
            if drop:
                await client.database(name).drop()
            return found

    pytester.runpytest("--bsonic-uri", mongodb_uri).assert_outcomes(passed=1)
    assert asyncio.run(exists(drop=True))  # still there: the plugin did not make it, so it did not drop it


SHARED_MODELS = """
import datetime

import bsonic
from bsonic import Attr


class Account(bsonic.Model, collection="plugin_shared_accounts"):
    email: Attr[str] = bsonic.field(unique=True)
    city: Attr[str] = ""

    by_city = bsonic.Index("city")


class Reading(bsonic.Model, collection="plugin_shared_readings", timeseries=bsonic.TimeSeries("taken_at")):
    taken_at: Attr[datetime.datetime]


class Active(
    bsonic.Model,
    collection="plugin_shared_active",
    view_on=Account,
    pipeline=lambda accounts: accounts.match(Account.city == "Paris"),
):
    email: Attr[str]
"""

#: Tests that run in order, each changing what the next must not see (#635).
SHARED_TESTS = """
import datetime

import pytest

import bsonic
from plugin_shared_models import Account, Active, Reading

seen = []
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


async def fresh(client):
    # Every test starts here: the declared collections, empty, with their indexes, and nothing else.
    seen.append(client.default_database)
    database = client.database(client.default_database)
    names = await database.list_collection_names()
    assert sorted(name for name in names if not name.startswith("system.")) == [
        "plugin_shared_accounts", "plugin_shared_active", "plugin_shared_readings"
    ]
    assert await Account.find(client).count() == 0
    assert await Reading.find(client).count() == 0
    assert await Active.find(client).count() == 0
    names = sorted(index["name"] for index in await database["plugin_shared_accounts"].list_indexes())
    assert names == ["_id_", "city_1", "email_1"], names
    await Account.create(client, email="ada@example.com", city="Paris")
    with pytest.raises(bsonic.UniqueConstraintError):
        await Account.create(client, email="ada@example.com")
    return database


async def test_writes_and_makes_a_collection_and_an_index(bsonic_client):
    database = await fresh(bsonic_client)
    await Reading.create(bsonic_client, taken_at=NOW)
    await database["scratch"].insert_one({"n": 1})
    await database["plugin_shared_accounts"].create_index({"email": 1, "city": 1})
    await bsonic_client.database(bsonic_client.default_database).gridfs().upload("a.txt", b"a")


async def test_drops_a_collection_and_an_index(bsonic_client):
    database = await fresh(bsonic_client)
    await database["plugin_shared_readings"].drop()
    await database["plugin_shared_accounts"].drop_index("city_1")


async def test_drops_and_makes_again_a_collection_with_another_validator(bsonic_client):
    database = await fresh(bsonic_client)
    await database["plugin_shared_accounts"].drop()
    await database.command({"create": "plugin_shared_accounts", "validator": {"email": {"$type": "string"}}})


async def test_changes_a_collection_in_place(bsonic_client):
    database = await fresh(bsonic_client)
    await database.command({"collMod": "plugin_shared_accounts", "validator": {"city": {"$type": "string"}}})


async def test_drops_the_database(bsonic_client):
    await fresh(bsonic_client)
    await bsonic_client.drop_database(bsonic_client.default_database)


async def test_leaves_a_transaction_open(bsonic_client, topology):
    database = await fresh(bsonic_client)
    if topology == "standalone":
        return
    session = bsonic_client.start_session()
    await session.start_transaction()
    await database["plugin_shared_accounts"].insert_one({"email": "grace@example.com"}, session=session)


async def test_starts_as_new(bsonic_client):
    await fresh(bsonic_client)


def test_one_database_for_the_tests_of_a_worker():
    assert len(set(seen)) == 1, seen
    with open(f"names-{len(seen)}.txt", "w") as file:
        file.write(seen[0])
"""


def test_with_index_modules_each_test_finds_the_worker_database_as_new(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch, topology: str
) -> None:
    # The indexes of bsonic_index_modules are made once in a database of the worker's own, which is
    # put back as it was after each test, rather than a database made and dropped for each (#635).
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # this run's own: not a worker of xdist
    pytester.makeconftest(
        'pytest_plugins = ["bsonic.testing.pytest"]\n'
        "import pytest\n"
        f"@pytest.fixture\ndef topology():\n    return {topology!r}\n"
    )
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        "bsonic_index_modules =\n    plugin_shared_models\n"
    )
    pytester.makepyfile(plugin_shared_models=SHARED_MODELS, test_shared=SHARED_TESTS)
    pytester.runpytest("--bsonic-uri", mongodb_uri).assert_outcomes(passed=8)
    (written,) = pytester.path.glob("names-*.txt")
    name = written.read_text()
    assert name.startswith("bsonic_test_main_")

    async def remaining() -> list[str]:
        async with bsonic.Client(mongodb_uri) as client:
            return [found for found in await client.list_database_names() if found == name]

    assert asyncio.run(remaining()) == []  # dropped as the session ended


def test_with_index_modules_each_xdist_worker_has_a_database(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        "bsonic_index_modules =\n    plugin_shared_models\n"
    )
    pytester.makepyfile(
        plugin_shared_models=SHARED_MODELS,
        test_workers=textwrap.dedent(
            """
            import os
            import pytest
            import bsonic
            from plugin_shared_models import Account

            @pytest.mark.parametrize("n", range(20))
            async def test_writes(bsonic_client, n):
                worker = os.environ["PYTEST_XDIST_WORKER"]
                assert bsonic_client.default_database.startswith(f"bsonic_test_{worker}_")
                assert await Account.find(bsonic_client).count() == 0
                await Account.create(bsonic_client, email=f"{n}@example.com")
                with pytest.raises(bsonic.UniqueConstraintError):
                    await Account.create(bsonic_client, email=f"{n}@example.com")
            """
        ),
    )
    pytester.runpytest("--bsonic-uri", mongodb_uri, "-n", "2").assert_outcomes(passed=20)


def test_with_index_modules_models_declared_later_get_their_indexes_and_a_failed_reset_a_new_database(
    pytester: pytest.Pytester, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        "bsonic_index_modules =\n    plugin_package_models\n"
    )
    # A package whose submodule a test imports after the first test (`*` would take the models of
    # every module this process imported, bsonic's own tests' among them).
    package = pytester.mkpydir("plugin_package_models")
    (package / "__init__.py").write_text(SHARED_MODELS)
    (package / "later.py").write_text(
        textwrap.dedent(
            """
            import bsonic
            from bsonic import Attr

            class Badge(bsonic.Model, collection="plugin_later_badges"):
                code: Attr[str] = bsonic.field(unique=True)
            """
        )
    )
    pytester.makepyfile(
        test_later=textwrap.dedent(
            """
            import importlib
            import pytest
            import bsonic
            from bsonic.testing import pytest as plugin
            from plugin_package_models import Account

            async def test_first(bsonic_client):
                await Account.create(bsonic_client, email="ada@example.com")

            async def test_imports_more_models(bsonic_client):
                # Declared after the first test: the next test's client has their indexes too.
                importlib.import_module("plugin_package_models.later")

            async def test_later_models_have_their_indexes(bsonic_client):
                from plugin_package_models.later import Badge
                await Badge.create(bsonic_client, code="a")
                with pytest.raises(bsonic.UniqueConstraintError):
                    await Badge.create(bsonic_client, code="a")

            async def test_a_reset_that_fails(bsonic_client):
                await Account.create(bsonic_client, email="ada@example.com")
                original = plugin._collections

                async def failing(database):  # the reset after this test lists the collections: once
                    plugin._collections = original
                    raise bsonic.BsonicError("the server went away")

                plugin._collections = failing

            async def test_after_a_failed_reset(bsonic_client):
                assert await Account.find(bsonic_client).count() == 0
                await Account.create(bsonic_client, email="ada@example.com")
                with pytest.raises(bsonic.UniqueConstraintError):
                    await Account.create(bsonic_client, email="ada@example.com")
            """
        ),
    )
    result = pytester.runpytest("--bsonic-uri", mongodb_uri)
    # The failed reset is an error in the teardown of the test before it, and nothing more.
    result.assert_outcomes(passed=5, errors=1)
    result.stdout.fnmatch_lines(["*ERROR at teardown of test_a_reset_that_fails*", "*the server went away*"])
