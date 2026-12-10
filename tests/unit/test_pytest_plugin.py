"""bsonic.testing.pytest: the opt-in plugin, run on small test projects with pytester."""

from __future__ import annotations

import sys
import textwrap

import pytest

CONFTEST = 'pytest_plugins = ["bsonic.testing.pytest"]\n'


@pytest.fixture(autouse=True)
def no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plugin runs in memory unless a test gives it a server (the suite may set the variable)."""
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)


def project(
    pytester: pytest.Pytester,
    tests: str,
    *,
    ini: str = "",
    models: str = "",
    modules: bool = True,
    import_models: bool = True,
) -> None:
    """A test project: the plugin enabled, models in ``app_models``, ``tests`` as its test module.

    The names of the modules and collections are this test's own: the classes of one project may
    still be alive (garbage not yet collected) when the next one defines its own.
    """
    name = "".join(character if character.isalnum() else "_" for character in pytester.path.name)
    pytester.makeconftest(CONFTEST)
    header = "import pytest\nimport bsonic\nfrom bsonic import Attr\n"
    if models:
        pytester.makepyfile(**{f"app_models_{name}": header + textwrap.dedent(models).replace("NAME", name)})
    imports = f"from app_models_{name} import *\n" if models and import_models else ""
    pytester.makepyfile(test_app=header + imports + textwrap.dedent(tests).replace("NAME", name))
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
        + (f"bsonic_index_modules =\n    app_models_{name}\n" if models and modules else "")
        + textwrap.dedent(ini)
    )


USER = """
class User(bsonic.Model, collection="users_NAME"):
    email: Attr[str] = bsonic.field(unique=True)
"""


def test_every_test_gets_a_client_of_its_own(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_first(bsonic_client):
            assert isinstance(bsonic_client, bsonic.Client)
            assert await bsonic_client.model(User).find().count() == 0
            await bsonic_client.model(User).create(User(email="ada@example.com"))
            assert not bsonic_client.closed
            test_first.client = bsonic_client

        async def test_second(bsonic_client):
            assert test_first.client.closed  # closed after its test
            assert bsonic_client is not test_first.client
            assert await bsonic_client.model(User).find().count() == 0  # a deployment of its own
        """,
        models=USER,
    )
    pytester.runpytest().assert_outcomes(passed=2)


def test_models_need_no_client_in_bsonic_use(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_calls_without_a_client(bsonic_use):
            ada = await User.create(email="ada@example.com")
            assert (await User.get(ada.id)).email == "ada@example.com"
            assert bsonic.current_client() is bsonic_use

        def test_a_sync_test(bsonic_use):
            assert bsonic.current_client() is bsonic_use

        def test_without_it_there_is_no_default():
            with pytest.raises(RuntimeError, match="no client is set"):
                bsonic.current_client()
        """,
        models=USER,
    )
    pytester.runpytest().assert_outcomes(passed=3)


def test_the_option_runs_every_test_in_bsonic_use(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_one():
            await User.create(email="ada@example.com")
            assert await User.find().count() == 1

        async def test_two():
            assert await User.find().count() == 0  # not the first test's client
        """,
        models=USER,
        ini="bsonic_use = true\n",
    )
    pytester.runpytest().assert_outcomes(passed=2)
    pytester.runpytest("-o", "bsonic_use=false").assert_outcomes(errors=0, failed=2)
    result = pytester.runpytest("--bsonic-use", "-o", "bsonic_use=false")
    result.assert_outcomes(passed=2)


def test_indexes_of_the_configured_modules_are_ensured(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_unique_index(bsonic_client):
            users = bsonic_client.model(User)
            await users.create(User(email="ada@example.com"))
            with pytest.raises(bsonic.UniqueConstraintError):
                await users.create(User(email="ada@example.com"))
            names = [index["name"] for index in await users.collection.list_indexes()]
            assert "email_1" in names
        """,
        models=USER,
    )
    pytester.runpytest().assert_outcomes(passed=1)


def test_the_configured_modules_are_imported_before_their_indexes_are_ensured(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_unique_index(bsonic_client):
            from app_models_NAME import User  # first imported here, after the fixture ran

            await User.create(bsonic_client, email="ada@example.com")
            with pytest.raises(bsonic.UniqueConstraintError):
                await User.create(bsonic_client, email="ada@example.com")
        """,
        models=USER,
        import_models=False,
    )
    pytester.runpytest().assert_outcomes(passed=1)


def test_a_configured_module_that_cannot_be_imported_is_refused(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_never_runs(bsonic_client): ...
        """,
        models=USER,
        modules=False,
        ini="bsonic_index_modules =\n    app_models_typo\n",
    )
    result = pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*bsonic_index_modules names 'app_models_typo', which cannot be imported*"])


def test_a_configured_module_that_defines_no_models_is_refused(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(empty_module="VALUE = 1\n")
    project(
        pytester,
        """
        async def test_never_runs(bsonic_client): ...
        """,
        models=USER,
        modules=False,
        ini="bsonic_index_modules =\n    empty_module\n",
    )
    result = pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*bsonic_index_modules names 'empty_module', which defines no models*"])


def test_modules_on_one_line_are_refused_with_the_name_that_was_read(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_never_runs(bsonic_client): ...
        """,
        models=USER,
        modules=False,
        ini="bsonic_index_modules = app_models_a app_models_b\n",
    )
    result = pytester.runpytest()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*bsonic_index_modules names 'app_models_a app_models_b'*one module on each line*"])


def test_no_indexes_are_ensured_unless_asked_for(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_no_unique_index(bsonic_client):
            users = bsonic_client.model(User)
            await users.create(User(email="ada@example.com"))
            await users.create(User(email="ada@example.com"))  # no index refuses it
        """,
        models=USER,
        modules=False,
    )
    pytester.runpytest().assert_outcomes(passed=1)


UNIQUE_TEST = """
async def test_email_is_unique(bsonic_client):
    users = bsonic_client.model(User)
    await users.create(User(email="ada@example.com"))
    with pytest.raises(bsonic.UniqueConstraintError):
        await users.create(User(email="ada@example.com"))

async def test_other_failures_get_no_hint(bsonic_client):
    with pytest.raises(KeyError):
        pass
"""


def test_a_unique_constraint_that_did_not_raise_says_the_indexes_were_not_ensured(pytester: pytest.Pytester) -> None:
    # #514: without bsonic_index_modules, a test of a unique field failed with "DID NOT RAISE" and no hint.
    project(pytester, UNIQUE_TEST, models=USER, modules=False)
    result = pytester.runpytest()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(
        [
            "*DID NOT RAISE*UniqueConstraintError*",
            "*bsonic_index_modules is not set, so this test's client has no indexes*ensure_indexes(Model)*",
        ]
    )
    assert result.stdout.str().count("bsonic_index_modules is not set") == 1  # not on the KeyError


def test_the_hint_names_the_modules_whose_indexes_were_ensured(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        other_models="import bsonic\n\nclass Other(bsonic.Model, collection='others'):\n    name: bsonic.Attr[str]\n"
    )
    project(pytester, UNIQUE_TEST, models=USER, modules=False, ini="bsonic_index_modules =\n    other_models\n")
    result = pytester.runpytest()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(["*ensured the indexes of the models of other_models only*"])


def test_a_star_ensures_every_declared_model(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_unique_index(bsonic_client):
            users = bsonic_client.model(User)
            await users.create(User(email="ada@example.com"))
            with pytest.raises(bsonic.UniqueConstraintError):
                await users.create(User(email="ada@example.com"))
        """,
        models=USER,
        modules=False,
        ini="bsonic_index_modules = *\n",
    )
    # In a process of its own: every model this suite defined is registered in this one.
    pytester.runpytest_subprocess().assert_outcomes(passed=1)


def test_the_client_options_are_a_fixture(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        @pytest.fixture
        def bsonic_client_options():
            return {"default_database": "shop", "collection_prefix": "t_"}

        async def test_options(bsonic_client):
            assert bsonic_client.default_database == "shop"
            assert bsonic_client.model(User).collection.full_name == "shop.t_users_NAME"

        async def test_default_database(request):
            client = request.getfixturevalue("bsonic_client")
            assert client.default_database == "shop"
        """,
        models=USER,
        modules=False,
    )
    pytester.runpytest().assert_outcomes(passed=2)


def test_the_default_database_is_unique_to_the_test(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        names = []

        @pytest.mark.parametrize("n", range(3))
        def test_names(bsonic_client, n):
            names.append(bsonic_client.default_database)
            assert bsonic_client.default_database.startswith("bsonic_test_test_names_")
            assert len(set(names)) == len(names)
        """,
    )
    pytester.runpytest().assert_outcomes(passed=3)


def test_version_and_topology_are_options(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        async def test_server(bsonic_client, bsonic_store):
            assert (bsonic_store.server_version, bsonic_store.topology) == ("8.0.0", "replica_set")
            assert bsonic_client.store is bsonic_store
            assert (await bsonic_client.server_version()).major == 8
        """,
    )
    pytester.runpytest().assert_outcomes(passed=1)
    project(
        pytester,
        """
        async def test_server(bsonic_client, bsonic_store):
            assert (bsonic_store.server_version, bsonic_store.topology) == ("7.0.0", "standalone")
            assert (await bsonic_client.server_version()).major == 7
        """,
        ini="bsonic_server_version = 7.0\nbsonic_topology = standalone\n",
    )
    pytester.runpytest().assert_outcomes(passed=1)
    # The command line wins over the configuration.
    pytester.runpytest("--bsonic-server-version", "8.0", "--bsonic-topology", "replica_set").assert_outcomes(failed=1)


def test_a_store_can_be_shared_between_clients(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        from bsonic import testing

        async def test_shared(bsonic_client, bsonic_store):
            database = bsonic_client.default_database
            async with testing.memory_client(store=bsonic_store, default_database=database) as other:
                await bsonic_client.model(User).create(User(email="ada@example.com"))
                assert await other.model(User).find().count() == 1
        """,
        models=USER,
    )
    pytester.runpytest().assert_outcomes(passed=1)


def test_tests_that_need_a_server_are_skipped_in_memory(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        @pytest.mark.bsonic_server("needs $currentOp")
        def test_needs_a_server(bsonic_client):
            raise AssertionError("runs")

        def test_does_not(bsonic_client):
            pass
        """,
    )
    result = pytester.runpytest("-rs")
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(["*needs $currentOp (give --bsonic-uri or set BSONIC_TEST_URI)*"])


def test_the_plugin_loads_only_when_asked_for(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        test_plain="""
        def test_no_fixture(request):
            assert "bsonic_client" not in request.fixturenames
            try:
                request.getfixturevalue("bsonic_client")
            except LookupError:
                pass
            else:
                raise AssertionError("the plugin is enabled")
        """
    )
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    pytester.runpytest().assert_outcomes(passed=1)
    pytester.runpytest("-p", "bsonic.testing.pytest", "--fixtures").stdout.fnmatch_lines(["*bsonic_client*"])


def test_pytest_is_no_dependency_of_the_package() -> None:
    import importlib.metadata

    requirements = importlib.metadata.requires("bsonic") or []
    assert not [requirement for requirement in requirements if "extra ==" not in requirement]
    entry_points = importlib.metadata.entry_points(group="pytest11")
    assert not [entry_point for entry_point in entry_points if "bsonic" in entry_point.value]


def test_the_plugin_works_with_pytest_asyncio_in_strict_mode(pytester: pytest.Pytester) -> None:
    project(
        pytester,
        """
        import pytest_asyncio

        @pytest.mark.asyncio
        async def test_strict(bsonic_use):
            await User.create(email="ada@example.com")
            assert await User.find().count() == 1

        @pytest_asyncio.fixture
        async def seeded(bsonic_use):
            await User.create(email="bo@example.com")

        @pytest.mark.asyncio
        async def test_an_async_fixture_uses_it(seeded):
            assert await User.find().count() == 1
        """,
        models=USER,
        ini="",
    )
    pytester.makeini(
        "[pytest]\nasyncio_mode = strict\nasyncio_default_fixture_loop_scope = function\n"
        f"bsonic_index_modules =\n    app_models_{''.join(c if c.isalnum() else '_' for c in pytester.path.name)}\n"
    )
    pytester.runpytest().assert_outcomes(passed=2)


def test_the_plugin_works_with_anyio(pytester: pytest.Pytester) -> None:
    pytest.importorskip("anyio")
    project(
        pytester,
        """
        pytestmark = pytest.mark.anyio

        @pytest.fixture
        def anyio_backend():
            return "asyncio"

        async def test_calls_without_a_client(bsonic_use):
            await User.create(email="ada@example.com")
            assert await User.find().count() == 1

        async def test_a_fresh_client(bsonic_client):
            assert await bsonic_client.model(User).find().count() == 0
        """,
        models=USER,
    )
    result = pytester.runpytest("-p", "anyio", "-p", "no:asyncio")
    result.assert_outcomes(passed=2)


@pytest.mark.skipif(sys.platform == "win32", reason="xdist workers are slow to start on Windows")
def test_the_plugin_works_with_xdist(pytester: pytest.Pytester) -> None:
    pytest.importorskip("xdist")
    project(
        pytester,
        """
        @pytest.mark.parametrize("n", range(6))
        async def test_each_has_its_own(bsonic_use, n):
            assert await User.find().count() == 0
            await User.create(email=f"user{n}@example.com")
            assert await User.find().count() == 1
        """,
        models=USER,
    )
    pytester.runpytest_subprocess("-n", "2").assert_outcomes(passed=6)


async def test_async_work_runs_on_a_thread_when_a_loop_is_running() -> None:
    import asyncio
    import threading

    from bsonic.testing.pytest import _run

    async def where() -> tuple[int, asyncio.AbstractEventLoop]:
        return threading.get_ident(), asyncio.get_running_loop()

    thread, loop = _run(where)
    assert thread != threading.get_ident()
    assert loop is not asyncio.get_running_loop()
    assert loop.is_closed()

    async def fails() -> None:
        raise KeyError("refused")

    with pytest.raises(KeyError, match="refused"):
        _run(fails)


def test_async_work_runs_on_a_loop_of_its_own() -> None:
    import asyncio

    from bsonic.testing.pytest import _run

    async def current() -> asyncio.AbstractEventLoop:
        return asyncio.get_running_loop()

    assert _run(current).is_closed()
    with pytest.raises(RuntimeError):  # the loop it ran on is not left as the current one
        asyncio.get_running_loop()


def test_the_help_names_the_options_that_exist(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(CONFTEST)
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    text = " ".join(pytester.runpytest("--help").stdout.str().split())  # the help wraps lines
    assert "--bsonic-uri" in text
    assert "(also the BSONIC_TEST_URI variable)" in text
    assert "(also the bsonic_uri option)" not in text
    assert "(also the bsonic_topology option)" in text
