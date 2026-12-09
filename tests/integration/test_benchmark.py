"""scripts/benchmark.py measures every call it reports, briefly, on the test deployment."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

import bsonic

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "benchmark.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("scripts_benchmark", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered as an import would: before Python 3.15, @dataclass looks the module up there.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def test_the_benchmark_measures_each_call_and_prints_the_readme_table(
    mongodb_uri: str, database: bsonic.Database, capsys: pytest.CaptureFixture[str]
) -> None:
    benchmark = load()
    arguments = ["--uri", mongodb_uri, "--database", database.name, "--documents", "30", "--sizes", "10", "30"]
    # The script runs its own event loop, as it does from the command line.
    assert await asyncio.to_thread(benchmark.main, [*arguments, "--rounds", "1", "--seconds", "0.01"]) == 0
    output = capsys.readouterr().out
    assert "Client CPU per call, in the README's format:" in output
    readme = output.split("Client CPU per call, in the README's format:")[1].split("Every variant")[0]
    rows = [line.split("|")[1].strip() for line in readme.splitlines() if line.startswith("| ") and "---" not in line]
    assert rows == [
        "",
        "get one by id",
        "find 10",
        "find 30",
        "update one by id",
        "update one by id, computed",
        "insert one",
        "insert 1,000 in one call",
    ]
    assert "bsonic models" in readme
    assert "| bsonic + pydantic |" in readme  # pydantic is installed
    assert "bsonic + pydantic, validated" in output
    # The reads' collection stays for the next run; the inserts' does not.
    assert await database["users"].count_documents({}) == 30
    assert "writes" not in await database.list_collection_names()


async def test_the_references_benchmark_reads_each_way_and_prints_a_table(
    mongodb_uri: str, database: bsonic.Database, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = importlib.util.spec_from_file_location(
        "scripts_benchmark_references", SCRIPT.with_name("benchmark_references.py")
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    arguments = ["--uri", mongodb_uri, "--database", database.name, "--houses", "30", "--owners", "7"]
    assert (
        await asyncio.to_thread(module.main, [*arguments, "--sizes", "1", "20", "--rounds", "1", "--seconds", "0.01"])
        == 0
    )
    output = capsys.readouterr().out
    rows = [line.split("|")[1].strip() for line in output.splitlines() if line.startswith("| ") and "---" not in line]
    assert rows == [
        "",
        "find + fetch_refs()",
        "fetch()",
        "join()",
        "join() + condition",
        "lookup() dicts",
        "fetch() + fetch_refs() regions",
        "fetch(through=) regions",
    ]
