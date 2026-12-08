"""`bsonic ensure-indexes` against a server, as a deployment runs it (`python -m bsonic ... --uri ...`)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import bsonic
from tests.integration.conftest import with_database

MODELS = """
import bsonic
from bsonic import Attr, field


class Member(bsonic.Model, collection="cli_members"):
    email: Attr[str] = field(unique=True)
    org: Attr[str] = field(index=True)
"""


def command(tmp_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key != "MONGODB_URI"}
    return subprocess.run(
        [sys.executable, "-m", "bsonic", "ensure-indexes", *arguments],
        cwd=tmp_path,  # the application's directory: its modules import from there
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


async def test_the_command_plans_creates_and_verifies_the_indexes_of_the_models(
    tmp_path: Path, mongodb_uri: str, database: bsonic.Database
) -> None:
    (tmp_path / "cli_app_models.py").write_text(MODELS)
    uri = with_database(mongodb_uri, database.name)
    members = f"{database.name}.cli_members"

    planned = command(tmp_path, "cli_app_models", "--uri", uri, "--plan")
    assert planned.returncode == 1, planned.stderr
    assert planned.stdout.splitlines() == [
        f"create    {members}  email_1  (email: 1)",
        f"create    {members}  org_1  (org: 1)",
    ]
    assert "nothing changed (--plan)" in planned.stderr
    assert await database.collection("cli_members").list_indexes() == []

    verified = command(tmp_path, "cli_app_models", "--uri", uri, "--verify")
    assert verified.returncode == 1, verified.stderr
    assert verified.stdout.splitlines() == [f"missing   {members}  email_1  (email: 1)"]

    ensured = command(tmp_path, "cli_app_models", "--uri", uri)
    assert ensured.returncode == 0, ensured.stderr
    assert [line.split()[0] for line in ensured.stdout.splitlines()] == ["created", "created"]
    names = {index["name"] for index in await database.collection("cli_members").list_indexes()}
    assert names == {"_id_", "email_1", "org_1"}

    for check in ("--plan", "--verify"):
        again = command(tmp_path, "cli_app_models", "--uri", uri, check)
        assert (again.returncode, again.stdout) == (0, ""), again.stderr
