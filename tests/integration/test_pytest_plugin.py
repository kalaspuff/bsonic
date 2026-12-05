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
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)  # the option is what this test gives
    pytester.makeconftest('pytest_plugins = ["bsonic.testing.pytest"]\n')
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        "bsonic_index_modules =\n    plugin_server_models\n"
    )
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
                listed = await bsonic_use.list_database_names()
                assert bsonic_use.default_database in listed  # its indexes were ensured there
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
