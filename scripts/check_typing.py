"""Type-checks the typing suite (``tests/typecheck``) and the examples with pyright, mypy, pyrefly and ty.

    uv run python scripts/check_typing.py

Applications use any of the four checkers (VS Code's Pylance is pyright), and they disagree on
details such as which metaclasses apply ``dataclass_transform``. The suite pins what the public API
promises: ``assert_type`` lines must hold, and each line marked ``# type: ignore[<mypy's code>]``
must be refused. mypy (``--warn-unused-ignores``) and pyright (``reportUnnecessaryTypeIgnoreComment``
in ``tests/typecheck/pyrightconfig.json``) check the marks themselves; pyrefly runs with ``# type:
ignore`` disabled, and ty with it not respected (ty honours only a bare ``# type: ignore`` anyway):
the lines of their diagnostics must be exactly the marked lines. A line marked ``# pyright:
ignore[<rule>]`` must be refused by pyright, pyrefly and ty, for what mypy does not check (it reads
``LiteralString`` as ``str``).

A comment after the mark that ends in ``only`` names the checkers that refuse the line, where
fewer do: ``# pyright: ignore[<rule>]  # pyright only`` for what no other checks (a model's class
keywords), ``# pyright, ty only``, and ``# type: ignore[<code>]  # mypy, pyright, pyrefly only``
for a refusal that ty misses. A line marked ``# ty: ignore[<rule>]`` is refused by ty alone, which
checks the mark itself (``unused-ignore-comment`` is an error): ty's own reading where it differs
from the others, such as the literal types it keeps in an inferred type variable.

mypy runs a second time with pydantic's plugin (``tests/typecheck/mypy-pydantic.ini``, as
applications on pydantic run it) on ``check_pydantic_plugin.py`` and ``examples/pydantic_models.py``:
the forms the guides give for a ``PydanticModel``, such as its indexes as ``ClassVar[bsonic.Index]``
and a stored model that extends a plain pydantic one, must stay clean under it.

What ty alone does differently, as of ty 1.4 (each line says why):

* it keeps literal types when it solves a type variable from arguments (``expr.cond(..., then="bulk",
  otherwise="single")`` is an ``Expression[Literal["bulk", "single"]]``, still assignable to an
  ``Expression[str]``), and narrows ``x or ""`` to an intersection that ``assert_type`` cannot spell;
* it does not refuse a keyword that a ``**kwargs: Unpack[TypedDict]`` does not declare
  (``client.watch(Order, pipeline=[])``);
* it checks a class's keywords against its metaclass, as pyright does, but leaves a lambda's
  parameters untyped there.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "tests" / "typecheck"
#: The oldest Python bsonic supports, so that newer syntax in the suite or the examples fails.
PYTHON_VERSION = "3.12"
IGNORE = re.compile(r"#\s*(?P<kind>type|pyright):\s*ignore\b")
CHECKERS = ("mypy", "pyright", "pyrefly", "ty")
#: A comment after a mark that names the checkers refusing the line, where fewer than all do.
ONLY = re.compile(r"#\s*(?:type|pyright):\s*ignore\[[^\]]*\]\s*#\s*(?P<checkers>\w+(?:,\s*\w+)*) only\b")


def refusers(comment: str) -> frozenset[str]:
    """The checkers that must refuse the line of a comment token (none when it is no mark)."""
    mark = IGNORE.match(comment)
    if mark is None:
        return frozenset()
    only = ONLY.match(comment)
    if only is None:
        # mypy reads no ``# pyright: ignore``: it must accept such a line.
        return frozenset(CHECKERS) - ({"mypy"} if mark["kind"] == "pyright" else set())
    named = frozenset(name.strip() for name in only["checkers"].split(","))
    if not named <= set(CHECKERS):
        raise SystemExit(f"unknown checker in {comment!r}: name some of {', '.join(CHECKERS)}")
    return named


def marked(checker: str) -> set[tuple[str, int]]:
    """The lines of the suite that ``checker`` must refuse."""
    expected: set[tuple[str, int]] = set()
    for file in sorted(SUITE.glob("*.py")):
        path = file.relative_to(ROOT).as_posix()
        with file.open("rb") as source:
            for token in tokenize.tokenize(source.readline):
                if token.type == tokenize.COMMENT and checker in refusers(token.string):
                    expected.add((path, token.start[0]))
    return expected


def compare(checker: str, found: dict[tuple[str, int], list[str]]) -> bool:
    """Prints the diagnostics off the marked lines and the marked lines without one; whether there are none."""
    expected = marked(checker)
    problems = [
        f"{path}:{line}: unexpected error: {message}"
        for (path, line), messages in sorted(found.items())
        if (path, line) not in expected
        for message in messages
    ]
    problems += [
        f"{path}:{line}: {checker} accepts a line marked as refused" for path, line in sorted(expected - found.keys())
    ]
    for problem in problems:
        print(problem)
    print(f"{checker}: {len(problems)} problems, {len(expected)} refused lines checked")
    return not problems


def run(name: str, command: list[str]) -> bool:
    print(f"==> {name}: {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=ROOT, check=False)
    return result.returncode == 0


def pyrefly() -> bool:
    """Runs pyrefly on the suite and compares the lines of its errors with the marked lines."""
    command = [
        sys.executable,
        "-m",
        "pyrefly",
        "check",
        str(SUITE.relative_to(ROOT)),
        "--enabled-ignores=pyrefly",
        "--output-format=json",
    ]
    print(f"==> pyrefly: {' '.join(command[2:])}", flush=True)
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    try:
        errors = json.loads(result.stdout)["errors"]
    except (json.JSONDecodeError, KeyError):
        print(result.stdout, result.stderr, sep="\n")
        return False
    found: dict[tuple[str, int], list[str]] = {}
    for error in errors:
        path = (ROOT / error["path"]).resolve().relative_to(ROOT).as_posix()
        found.setdefault((path, error["line"]), []).append(f"{error['description']} [{error['name']}]")
    return compare("pyrefly", found)


def ty(targets: list[str]) -> bool:
    """Runs ty on the suite and the examples and compares the lines of its diagnostics with the marked lines."""
    command = [
        sys.executable,
        "-m",
        "ty",
        "check",
        "--python",
        sys.executable,
        "--python-version",
        PYTHON_VERSION,
        "--output-format=gitlab",
        "--config=analysis.respect-type-ignore-comments=false",
        "--error=unused-ignore-comment",
        *targets,
    ]
    print(f"==> ty: {' '.join(command[2:])}", flush=True)
    result = subprocess.run(command, cwd=ROOT, check=False, capture_output=True, text=True)
    try:
        diagnostics = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(result.stdout, result.stderr, sep="\n")
        return False
    found: dict[tuple[str, int], list[str]] = {}
    for diagnostic in diagnostics:
        location = diagnostic["location"]
        path = (ROOT / location["path"]).resolve().relative_to(ROOT).as_posix()
        line = location["positions"]["begin"]["line"]
        found.setdefault((path, line), []).append(f"{diagnostic['description']}")
    return compare("ty", found)


def main() -> int:
    targets = [str(SUITE.relative_to(ROOT)), "examples"]
    results = [
        run(
            "pyright",
            [
                sys.executable,
                "-m",
                "pyright",
                "--pythonpath",
                sys.executable,
                "--project",
                str((SUITE / "pyrightconfig.json").relative_to(ROOT)),
            ],
        ),
        run(
            "mypy",
            [
                sys.executable,
                "-m",
                "mypy",
                "--python-version",
                PYTHON_VERSION,
                "--warn-unused-ignores",
                "--strict-equality",
                "--no-incremental",
                *targets,
            ],
        ),
        run(
            "mypy with pydantic's plugin",
            [
                sys.executable,
                "-m",
                "mypy",
                "--config-file",
                str((SUITE / "mypy-pydantic.ini").relative_to(ROOT)),
                "--python-version",
                PYTHON_VERSION,
                "--warn-unused-ignores",
                "--strict-equality",
                "--no-incremental",
                str((SUITE / "check_pydantic_plugin.py").relative_to(ROOT)),
                "examples/pydantic_models.py",
            ],
        ),
        pyrefly(),
        ty(targets),
    ]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
