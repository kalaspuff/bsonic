"""The package and its native module."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import bsonic
from bsonic import _core
from bsonic.__main__ import main

ROOT = Path(__file__).resolve().parents[2]


def test_the_version_is_the_workspace_version() -> None:
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    assert bsonic.__version__ == cargo["workspace"]["package"]["version"]
    assert bsonic.__version__ == _core.CORE_VERSION


def test_the_version_command_prints_the_version(capsys) -> None:
    assert main(["version"]) == 0
    assert capsys.readouterr().out.startswith(f"bsonic {bsonic.__version__} (Python ")


def test_the_module_runs_as_a_command() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "bsonic", "version"], capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("bsonic ")
