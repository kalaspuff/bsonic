"""`bsonic ensure-indexes` on the in-memory MongoDB (on a server: tests/integration/test_cli_indexes.py)."""

from __future__ import annotations

import importlib
import io
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

import bsonic
import bsonic.testing
from bsonic.__main__ import DIFFERS, FAILED, IN_SYNC, URI_ENV, ensure_indexes, main

MODELS = """
from datetime import datetime

import bsonic
from bsonic import Attr, field


class Account(bsonic.Model, collection="{prefix}_accounts"):
    email: Attr[str] = field(unique=True)
    team: Attr[str] = field(index=True)
    by_id_and_team = bsonic.Index("id", "team")  # starts with the id: a warning


class Session(bsonic.Model, collection="{prefix}_sessions"):
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)
"""


@pytest.fixture
def module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A package of models that the command imports: its name."""
    name = f"cli_app_{uuid.uuid4().hex[:8]}"
    package = tmp_path / name
    (package / "models").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "models" / "__init__.py").write_text("")  # imports none of its modules
    (package / "models" / "accounts.py").write_text(MODELS.format(prefix=name))
    (package / "empty.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield name
    for loaded in [loaded for loaded in sys.modules if loaded == name or loaded.startswith(f"{name}.")]:
        del sys.modules[loaded]


async def run(client: bsonic.Client, *modules: str, **options: bool) -> tuple[int, list[str], str]:
    out, err = io.StringIO(), io.StringIO()
    status = await ensure_indexes(client, modules, out=out, err=err, **options)
    return status, out.getvalue().splitlines(), err.getvalue()


async def test_plan_then_ensure_then_verify(module: str, recwarn: pytest.WarningsRecorder) -> None:
    async with bsonic.testing.memory_client() as client:
        status, lines, err = await run(client, f"{module}.models", plan=True)
        assert status == DIFFERS  # something to do
        assert lines == [
            f"create    test.{module}_accounts  email_1  (email: 1)",
            f"create    test.{module}_accounts  team_1  (team: 1)",
            f"create    test.{module}_accounts  _id_1_team_1  (_id: 1, team: 1)",
            f"create    test.{module}_sessions  expires_at_1  (expires_at: 1)",
        ]
        assert err.count("warning: ") == 1  # the lint's, printed once
        assert f"warning: test.{module}_accounts _id_1_team_1: " in err
        assert err.endswith("4 to create, 0 to modify, 0 unchanged, of 2 model(s); nothing changed (--plan)\n")
        assert await client.database("test").collection(f"{module}_accounts").list_indexes() == []

        status, lines, err = await run(client, f"{module}.models")
        assert status == IN_SYNC
        assert [line.split()[0] for line in lines] == ["created"] * 4
        assert err.endswith("4 created, 0 modified, 0 unchanged, of 2 model(s)\n")

        status, lines, err = await run(client, f"{module}.models", plan=True)
        assert (status, lines) == (IN_SYNC, [])
        assert err.endswith("0 to create, 0 to modify, 4 unchanged, of 2 model(s)\n")

        status, lines, err = await run(client, f"{module}.models", verify=True)
        assert (status, lines) == (IN_SYNC, [])
        assert err.endswith("; verified\n")
    assert not [warning for warning in recwarn if issubclass(warning.category, bsonic.IndexWarning)]


async def test_verify_says_what_is_missing(module: str) -> None:
    async with bsonic.testing.memory_client() as client:
        assert (await run(client, f"{module}.models"))[0] == IN_SYNC
        accounts = client.database("test").collection(f"{module}_accounts")
        await accounts.drop_index("team_1")
        status, lines, err = await run(client, f"{module}.models", verify=True)  # not required without --strict
        assert status == IN_SYNC
        assert lines == [f"missing   test.{module}_accounts  team_1  (team: 1)  (not required without --strict)"]
        assert "1 not built as declared (not required)" in err
        status, lines, err = await run(client, f"{module}.models", verify=True, strict=True)
        assert status == DIFFERS
        assert lines == [f"missing   test.{module}_accounts  team_1  (team: 1)"]
        assert err.endswith("1 index(es) missing: run bsonic ensure-indexes\n")
        await accounts.drop_index("email_1")  # unique: required always
        assert (await run(client, f"{module}.models", verify=True))[0] == DIFFERS


async def test_an_index_that_differs_is_a_conflict_and_a_ttl_changes_with_modify(module: str) -> None:
    async with bsonic.testing.memory_client() as client:
        sessions = client.database("test").collection(f"{module}_sessions")
        await sessions.create_index("expires_at", name="expires_at_1", expire_after=3600)
        status, lines, err = await run(client, f"{module}.models", plan=True)
        assert status == DIFFERS
        assert f"modify    test.{module}_sessions  expires_at_1  (expires_at: 1)" in lines
        status, lines, err = await run(client, f"{module}.models")
        assert (status, lines) == (DIFFERS, [])
        assert "IndexConflictError: " in err
        assert err.endswith("(--modify changes it in place)\n")
        status, lines, err = await run(client, f"{module}.models", modify=True)
        assert status == IN_SYNC
        assert f"modified  test.{module}_sessions  expires_at_1  (expires_at: 1)" in lines

        accounts = client.database("test").collection(f"{module}_accounts")
        await accounts.drop_index("email_1")
        await accounts.create_index("email", name="email_1")  # not unique: only a new index can change that
        status, lines, err = await run(client, f"{module}.models")
        assert status == DIFFERS
        assert "the index email_1 (Account.email) exists with other unique" in err
        assert "--modify" not in err


async def test_a_module_that_cannot_be_imported_or_defines_no_models_fails(module: str) -> None:
    async with bsonic.testing.memory_client() as client:
        status, lines, err = await run(client, f"{module}.missing")
        assert (status, lines) == (FAILED, [])
        assert err.startswith("bsonic ensure-indexes: ModuleNotFoundError: ")
        status, _, err = await run(client, f"{module}.empty")
        assert status == FAILED
        assert "defines no models" in err
        # A module that raises as it imports: the command could not run, which is no difference.
        for broken, line in (
            ("raising", "raise RuntimeError('set MYAPP_SETTINGS first')"),
            ("misspelt", "undefined_name"),
            ("invalid", "def ("),
            ("exiting", "import sys; sys.exit('MYAPP_SETTINGS is not set')"),  # would exit 1, as "differs"
            ("done", "import sys; sys.exit(0)"),  # would exit 0, as "in sync"
        ):
            Path(sys.modules[module].__file__ or "").with_name(f"{broken}.py").write_text(line + "\n")
            importlib.invalidate_caches()  # the directory's listing, cached as the package imported (Windows)
            status, lines, err = await run(client, f"{module}.{broken}")
            assert (status, lines) == (FAILED, [])
            assert "Traceback (most recent call last)" in err or "SyntaxError" in err
        assert err.endswith("importing the models raised SystemExit: 0\n")
        status, _, err = await run(client, f"{module}.exiting")
        assert err.endswith("importing the models raised SystemExit: MYAPP_SETTINGS is not set\n")
        status, _, err = await run(client, f"{module}.invalid")
        assert err.endswith("importing the models raised SyntaxError: invalid syntax (invalid.py, line 1)\n")
        status, _, err = await run(client, f"{module}.raising")
        assert err.endswith("importing the models raised RuntimeError: set MYAPP_SETTINGS first\n")


def test_the_command_needs_a_connection_string_and_options_that_go_together(
    module: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(URI_ENV, raising=False)
    for argv, message in (
        ([], f"--uri, or the {URI_ENV} environment variable"),
        (["--uri", "mongodb://localhost", "--strict"], "--strict goes with --verify"),
        (["--uri", "mongodb://localhost", "--verify", "--modify"], "--verify changes nothing"),
        (["--uri", "mongodb://localhost", "--verify", "--plan"], "not allowed with argument"),
    ):
        with pytest.raises(SystemExit) as exited:
            main(["ensure-indexes", module, *argv])
        assert exited.value.code == 2
        assert message in capsys.readouterr().err


@pytest.mark.parametrize("given", ["argument", "environment"])
def test_the_command_never_prints_the_credentials_of_the_connection_string(
    module: str, given: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing listens on port 1: the plan fails once it needs the server.
    uri = "mongodb://ada:s3cr%40t-pw@127.0.0.1:1/app?serverSelectionTimeoutMS=200&connectTimeoutMS=200"
    if given == "environment":
        monkeypatch.setenv(URI_ENV, uri)
        argv = ["ensure-indexes", f"{module}.models", "--plan"]
    else:
        argv = ["ensure-indexes", f"{module}.models", "--plan", "--uri", uri]
    assert main(argv) == FAILED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("bsonic ensure-indexes: mongodb://ada:***@127.0.0.1:1/app?")
    assert "ServerSelectionError" in captured.err
    for secret in ("s3cr", "%40t-pw", "@t-pw"):
        assert secret not in captured.err
