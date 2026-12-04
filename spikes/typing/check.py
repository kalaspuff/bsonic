"""Type-checks ``cases.py`` (and ``slotmodel.py``) with pyright, mypy and pyrefly.

    uv run python check.py      # from this directory, with the repository's dev environment

As the repository's ``scripts/check_typing.py`` does for ``tests/typecheck``: every
``assert_type`` must hold, and every line marked ``# type: ignore[<mypy's code>]`` must be
refused. mypy (``--warn-unused-ignores``) and pyright (``reportUnnecessaryTypeIgnoreComment``)
check the marks themselves; pyrefly runs with ``# type: ignore`` disabled, and its errors must
fall on exactly the marked lines of ``cases.py`` (in ``slotmodel.py``, on marked lines only).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ["slotmodel.py", "cases.py"]
IGNORE = re.compile(r"#\s*type:\s*ignore\b")


def run(name: str, command: list[str]) -> bool:
    print(f"==> {name}: {' '.join(command[2:])}", flush=True)
    return subprocess.run(command, cwd=HERE, check=False).returncode == 0


def marked_lines(file: str) -> set[int]:
    with (HERE / file).open("rb") as source:
        return {
            token.start[0]
            for token in tokenize.tokenize(source.readline)
            if token.type == tokenize.COMMENT and IGNORE.match(token.string)
        }


def pyrefly() -> bool:
    command = [sys.executable, "-m", "pyrefly", "check", "--enabled-ignores=pyrefly", "--output-format=json"]
    print(f"==> pyrefly: {' '.join(command[2:])}", flush=True)
    result = subprocess.run(command, cwd=HERE, check=False, capture_output=True, text=True)
    try:
        errors = json.loads(result.stdout)["errors"]
    except (json.JSONDecodeError, KeyError):
        print(result.stdout, result.stderr, sep="\n")
        return False
    found: dict[tuple[str, int], list[str]] = {}
    for error in errors:
        file = Path(error["path"]).name
        found.setdefault((file, error["line"]), []).append(f"{error['description']} [{error['name']}]")
    problems = []
    for (file, line), messages in sorted(found.items()):
        if line not in marked_lines(file):
            problems += [f"{file}:{line}: unexpected error: {message}" for message in messages]
    problems += [
        f"cases.py:{line}: pyrefly accepts a line marked as refused"
        for line in sorted(marked_lines("cases.py"))
        if ("cases.py", line) not in found
    ]
    for problem in problems:
        print(problem)
    print(f"pyrefly: {len(problems)} problems, {len(marked_lines('cases.py'))} refused lines checked")
    return not problems


def main() -> int:
    results = [
        run(
            "pyright",
            [sys.executable, "-m", "pyright", "--pythonpath", sys.executable, "--project", "pyrightconfig.json"],
        ),
        run(
            "mypy",
            [
                sys.executable,
                "-m",
                "mypy",
                "--config-file",
                "mypy.ini",
                "--python-version",
                "3.12",
                "--warn-unused-ignores",
                "--strict-equality",
                "--no-incremental",
                *FILES,
            ],
        ),
        pyrefly(),
    ]
    print("check: ok" if all(results) else "check: FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
