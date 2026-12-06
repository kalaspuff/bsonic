"""Every example runs against the test deployment (examples are documentation that cannot rot)."""

from __future__ import annotations

import contextlib
import importlib
import os
import re
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import bsonic

EXAMPLES = sorted(
    path.stem for path in (Path(__file__).parents[2] / "examples").glob("*.py") if path.stem != "__init__"
)

EXPECTED: dict[str, Callable[[Any], bool]] = {
    "quickstart": lambda names: names == ["Edsger", "Grace", "Ada Lovelace"],
    "aggregation": lambda totals: (
        [row["_id"] for row in totals] == ["DK", "FI", "NO", "SE"]
        and sum(row["orders"] for row in totals) == 980
        and {row["label"] for row in totals} == {"$total"}
    ),
    "observability": lambda result: (
        result["calls"]["insert_many"] == 1
        and result["calls"]["find"] == 1
        and result["calls"]["get_more"] == 2
        and result["collected"] == {"insert_many": 1, "find": 1, "get_more": 2}
        and result["spans"]
        == ["insert notes", "find notes", "getMore notes", "getMore notes", "import notes", "drop notes"]
        and "db.client.operation.duration" in result["metrics"]
    ),
    "transactions": lambda balances: balances == {"ada": 80, "bank": 0, "grace": 40},
    "repository_pattern": lambda result: result == {"in_stock": ["Tea"], "tea": 3, "orders": [(2, "cancelled")]},
    "model_aggregation": lambda result: (
        result
        == {
            "revenue": [("NO", 1, Decimal("99.90"), Decimal("99.90")), ("SE", 2, Decimal("42.50"), Decimal("30.00"))],
            "products": [("tea", 4), ("pot", 2)],
            "cards": [("Ada", "$name"), ("Alan", "$name")],
            "counted": {"customers": 2},
            "batches": [2, 1],
        }
    ),
    "models": lambda result: (
        result
        == {
            "oldest": "Grace",
            "londoners": 1,
            "pages": [["Ada Lovelace", "Grace", "User 0", "User 1"], ["User 2", "User 3"]],
            "removed": 2,
            "ada": ("Ada Lovelace", 37, 1, []),
            "indexes": ["age_1_created_at_-1", "email_1"],
            "batched": (4, 1, ["create: UniqueConstraintError"]),
        }
    ),
    "change_streams": lambda reported: (
        reported == ["insert new 30", "update new -> shipped", "insert 12 resumed", "insert login"]
    ),
    "pydantic_models": lambda result: (
        result
        == {
            "indexes": ["address.city_1", "email_1", "title_1"],
            "response": {
                "email": "ada@example.com",
                "name": "Ada",
                "visits": 2,
                "address": {"street": "St James's Square", "city": "London"},
            },
            "londoners": 1,
            "paid_by_card": True,
            "events": ["Launch"],
        }
    ),
    "testing": lambda result: (
        result == {"taken": "email", "balance": 25, "unknown": True, "expired": 1, "calls": 1, "accounts": 1}
    ),
    "read_preference_and_concerns": lambda result: (
        result
        == {
            "total": 35,
            "count": 1,
            "read_preference": "secondaryPreferred",
            "read_concern": "majority",
            "write_concern": "majority",
        }
    ),
}
#: Examples that make a client of their own (with settings the test's client does not have): they
#: connect to ``BSONIC_TEST_URI`` when it is set, else use an in-memory MongoDB.
OWN_CLIENT = {"observability"}
#: Examples that make an in-memory MongoDB of their own, whatever the tests run on.
OWN_MEMORY = {"testing"}
#: Examples that need what the in-memory MongoDB does not implement (they name a server in their docstring).
SERVER_ONLY = {"change_streams": "change streams"}
#: What an example returns on a standalone server, where it differs (no transactions).
STANDALONE: dict[str, Callable[[Any], bool]] = {
    "transactions": lambda balances: balances is None,
    "repository_pattern": lambda result: result is None,
    "change_streams": lambda reported: reported is None,
}


def test_every_example_is_checked() -> None:
    assert set(EXAMPLES) == set(EXPECTED)


@pytest.mark.parametrize("name", EXAMPLES)
async def test_example_runs(
    name: str,
    models: bsonic.Client,
    database: bsonic.Database,
    topology: str,
    backend: str,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if backend == "memory" and name in SERVER_ONLY:
        pytest.skip(f"in-memory MongoDB: {SERVER_ONLY[name]}")
    module = importlib.import_module(f"examples.{name}")
    if name in OWN_CLIENT:
        if backend == "memory":
            monkeypatch.delenv("BSONIC_TEST_URI", raising=False)  # as on a machine without a server
        else:
            monkeypatch.setenv("BSONIC_TEST_URI", request.getfixturevalue("mongodb_uri"))
        result = await module.main(None, database.name)
    elif name in OWN_MEMORY:
        result = await module.main(None, database.name)
    else:
        result = await module.main(models, database.name)  # a client whose default database is the test's
    if name == "observability" and backend != "memory":
        assert "db.client.connection.count" in result["metrics"]  # the in-memory MongoDB has no pools
    expected = STANDALONE.get(name, EXPECTED[name]) if topology == "standalone" else EXPECTED[name]
    assert expected(result), result


@pytest.mark.parametrize("name", [name for name in EXAMPLES if name not in SERVER_ONLY])
def test_example_runs_as_a_script_without_a_server(name: str, tmp_path: Path) -> None:
    """``python examples/<name>.py`` works on a machine without MongoDB: it uses the in-memory one."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("BSONIC_TEST_")}
    environment["PYTHONPATH"] = str(tmp_path)  # nothing of the repository's tests is importable
    script = Path(__file__).parents[2] / "examples" / f"{name}.py"
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=environment, cwd=tmp_path, timeout=120
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("name", sorted(SERVER_ONLY))
async def test_a_server_example_without_a_server_says_so(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An example that needs a server stops at once, with the way to run it, instead of waiting 30 s."""
    monkeypatch.delenv("BSONIC_TEST_URI", raising=False)
    module = importlib.import_module(f"examples.{name}")
    with pytest.raises(RuntimeError, match=r"needs a server.*BSONIC_TEST_URI.*scripts/mongodb\.py"):
        await module.main()


def _guide_program() -> str:
    """The complete program of the usage guide (``bsonic guide``, section 2), but the line that runs it."""
    guide = (Path(bsonic.__file__).parent / "AGENT_GUIDE.md").read_text(encoding="utf-8")
    section = guide.split("## 2. A complete program", 1)[1].split("\n## 3.", 1)[0]
    match = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert match is not None
    program, run = match.group(1).rsplit("\nasyncio.run(", 1)
    assert run.startswith("run())")
    return program


async def test_the_usage_guide_program_runs(models: bsonic.Client, capsys: pytest.CaptureFixture[str]) -> None:
    namespace: dict[str, Any] = {"__name__": "bsonic_usage_guide"}
    exec(compile(_guide_program(), "AGENT_GUIDE.md", "exec"), namespace)
    await namespace["main"](models)  # a client whose default database is the test's
    assert capsys.readouterr().out == "email is taken\n"


def _readme_snippets() -> list[str]:
    readme = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    return re.findall(r"```python\n(.*?)```", readme, re.DOTALL)


@contextlib.asynccontextmanager
async def _same(client: bsonic.Client) -> AsyncIterator[bsonic.Client]:
    """``async with`` a client the test owns, which leaves it open."""
    yield client


async def test_the_readme_example_runs(models: bsonic.Client, capsys: pytest.CaptureFixture[str]) -> None:
    program, run = _readme_snippets()[0].rsplit("\nasyncio.run(", 1)
    assert run.startswith("main())")
    connect = 'bsonic.Client("mongodb://localhost:27017/app")'
    assert connect in program
    namespace: dict[str, Any] = {"__name__": "bsonic_readme", "_client": lambda: _same(models)}
    exec(compile(program.replace(connect, "_client()"), "README.md", "exec"), namespace)
    await namespace["main"]()
    assert capsys.readouterr().out == "email is taken\nAda Lovelace 1\n"


async def test_the_readme_pydantic_example_runs(models: bsonic.Client) -> None:
    pytest.importorskip("pydantic")
    declarations, statements = _readme_snippets()[2].split("\n\nada = ", 1)
    namespace: dict[str, Any] = {"__name__": "bsonic_readme", "client": models}
    exec(compile(declarations, "README.md", "exec", dont_inherit=True), namespace)  # no __future__ annotations
    body = "async def _main():\n" + textwrap.indent("ada = " + statements, "    ") + "    return ada\n"
    exec(compile(body, "README.md", "exec"), namespace)
    ada = await namespace["_main"]()
    assert ada.model_dump(exclude={"id"}) == {"email": "ada@example.com", "name": "Ada", "visits": 1, "address": None}
