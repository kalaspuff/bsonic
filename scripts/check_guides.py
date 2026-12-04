"""Runs the code of the guides on the in-memory MongoDB and type-checks it with pyright and mypy.

The guides' examples are documentation that must not rot: a block of a guide, the README or the
usage guide that a ``<!-- check -->`` line comes right before is checked. The checked blocks of a
page make one program, in the order of the page, so that a block can use the models and the
variables of the blocks before it:

* imports and classes go at the top of a module, and the other statements (functions too) into
  the body of ``async def _guide(client: bsonic.Client) -> None``, which runs with a client of the
  in-memory MongoDB (``bsonic.testing.memory_client()``): ``await`` works as in the guides,
  which show the body of an async function;
* a block marked ``<!-- check: script -->`` is a complete program of its own, run as
  ``__main__``;
* code that a reader does not need, but the program does (an ``amount``, a stored ``user``), goes
  in a comment, which GitHub does not show::

      <!-- check-setup
      user = await User.create(client, email="ada@example.com", name="Ada")
      -->

Connection strings name servers the check does not have: while a program runs, ``bsonic.Client``
makes clients of the in-memory MongoDB instead (the database of the connection string is the
client's default). Each program is then type-checked with pyright and mypy, as the typing suite
checks the examples (scripts/check_typing.py).

Usage::

    uv run python scripts/check_guides.py            # every page
    uv run python scripts/check_guides.py --keep DIR # and keep the programs in DIR
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = (
    ROOT / "README.md",
    ROOT / "docs" / "index.md",
    *sorted((ROOT / "docs" / "guides").glob("*.md")),
    ROOT / "python" / "bsonic" / "AGENT_GUIDE.md",
)
PYTHON_VERSION = "3.12"

MARKER = re.compile(r"^<!-- check(?:: (?P<kind>script))? -->\s*$")
SETUP = re.compile(r"^<!-- check-setup\s*$")
FENCE = re.compile(r"^```python\s*$")
# What goes at the top of a module rather than into the body of the async function: classes must
# be there for bsonic to resolve their annotations. Functions stay in the body, where they see the
# page's variables (an ``amount`` a transaction's function reads).
TOP_LEVEL = (ast.Import, ast.ImportFrom, ast.ClassDef, ast.TypeAlias)

RUNNER = '''\
"""Runs a program of scripts/check_guides.py with clients of the in-memory MongoDB."""

import runpy
import sys
from urllib.parse import urlsplit

import bsonic
import bsonic.testing


def memory_client(uri: str | None = None, /, **options: object) -> bsonic.Client:
    """A client of the in-memory MongoDB in place of one of the connection string's servers."""
    database = urlsplit(uri).path.strip("/") if uri else ""
    return bsonic.testing.memory_client(default_database=database or "test", **options)


bsonic.Client = memory_client  # type: ignore[misc, assignment]
runpy.run_path(sys.argv[1], run_name="__main__")
'''


@dataclass
class Part:
    """A block, or the code of a setup comment, at ``line`` of a page."""

    code: str
    line: int


@dataclass
class Program:
    """The code of a page that is checked: one module of its parts, or a complete script."""

    page: Path
    parts: list[Part] = field(default_factory=list)
    script: bool = False

    @property
    def name(self) -> str:
        relative = self.page.relative_to(ROOT).with_suffix("")
        name = re.sub(r"\W", "_", str(relative)).strip("_").lower()
        return f"{name}_line_{self.parts[0].line}" if self.script else name


def collect(page: Path) -> list[Program]:
    """The programs of a page: its checked blocks and setups, and each of its scripts.

    Raises:
        SystemExit: A marker that no Python block follows, or a setup comment that is not closed.
    """
    lines = page.read_text(encoding="utf-8").splitlines()
    module = Program(page)
    scripts: list[Program] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        marker = MARKER.match(line)
        if marker is not None:
            start = index + 1
            if start >= len(lines) or not FENCE.match(lines[start]):
                sys.exit(
                    f"{page.relative_to(ROOT)}:{index + 1}: a check marker must come right before a ```python block"
                )
            end = next((at for at in range(start + 1, len(lines)) if lines[at].startswith("```")), None)
            if end is None:
                sys.exit(f"{page.relative_to(ROOT)}:{start + 1}: the block is not closed")
            part = Part("\n".join(lines[start + 1 : end]), start + 2)
            if marker["kind"] == "script":
                scripts.append(Program(page, [part], script=True))
            else:
                module.parts.append(part)
            index = end + 1
            continue
        if SETUP.match(line):
            end = next((at for at in range(index + 1, len(lines)) if lines[at].strip() == "-->"), None)
            if end is None:
                sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: the check-setup comment is not closed with -->")
            module.parts.append(Part("\n".join(lines[index + 1 : end]), index + 2))
            index = end + 1
            continue
        index += 1
    return ([module] if module.parts else []) + scripts


def source(program: Program) -> str:
    """The module of a program, each statement after a comment with its page and line."""
    where = program.page.relative_to(ROOT)
    header = [f"# Generated by scripts/check_guides.py from {where}: edit the page, not this file."]
    if program.script:
        part = program.parts[0]
        return "\n".join([*header, f"# {where}:{part.line}", part.code, ""])
    top: list[str] = []
    body: list[str] = []
    for part in program.parts:
        try:
            tree = compile(
                part.code, f"{where}:{part.line}", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
            )
        except SyntaxError as error:
            sys.exit(f"{where}:{part.line + (error.lineno or 1) - 1}: {error.msg}")
        assert isinstance(tree, ast.Module)
        lines = part.code.splitlines()
        for node in tree.body:
            # From the decorators on, to the end of the statement's last line (and its comment).
            first = min([node.lineno, *(decorator.lineno for decorator in getattr(node, "decorator_list", []))])
            assert node.end_lineno is not None
            text = "\n".join(lines[first - 1 : node.end_lineno])
            origin = f"# {where}:{part.line + first - 1}"
            if isinstance(node, TOP_LEVEL):
                top.extend(["", origin, text])
            else:
                body.extend([origin, *text.splitlines()])
    indented = [f"    {line}" if line else "" for line in body] or ["    pass"]
    return "\n".join(
        [
            *header,
            "import asyncio",
            "",
            "import bsonic",
            "import bsonic.testing",
            *top,
            "",
            "",
            "async def _guide(client: bsonic.Client) -> None:",
            *indented,
            "",
            "",
            "async def _main() -> None:",
            "    async with bsonic.testing.memory_client() as client:",
            "        await _guide(client)",
            "",
            "",
            'if __name__ == "__main__":',
            "    asyncio.run(_main())",
            "",
        ]
    )


def run(command: list[str], what: str) -> tuple[bool, str]:
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    return done.returncode == 0, f"==> {what}\n{done.stdout}{done.stderr}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="write the programs to this directory and keep them")
    arguments = parser.parse_args()
    programs = [program for page in PAGES for program in collect(page)]
    with tempfile.TemporaryDirectory(prefix="bsonic-guides-") as temporary:
        directory = arguments.keep.resolve() if arguments.keep else Path(temporary)
        directory.mkdir(parents=True, exist_ok=True)
        files: list[Path] = []
        for program in programs:
            path = directory / f"{program.name}.py"
            path.write_text(source(program), encoding="utf-8")
            files.append(path)
        runner = directory / "_run_on_memory.py"
        runner.write_text(RUNNER, encoding="utf-8")
        (directory / "pyrightconfig.json").write_text(json.dumps({"pythonVersion": PYTHON_VERSION}), encoding="utf-8")
        results = [run([sys.executable, str(runner), str(path)], f"run {path.name}") for path in files]
        names = [str(path) for path in files]
        results.append(
            run(
                [sys.executable, "-m", "pyright", "--pythonpath", sys.executable, "--project", str(directory), *names],
                "pyright",
            )
        )
        results.append(
            run(
                [
                    sys.executable,
                    "-m",
                    "mypy",
                    "--python-version",
                    PYTHON_VERSION,
                    "--strict-equality",
                    "--no-incremental",
                    "--cache-dir",
                    str(directory / ".mypy_cache"),
                    *names,
                ],
                "mypy",
            )
        )
        failed = [output for ok, output in results if not ok]
        for output in failed:
            print(output, file=sys.stderr)
        pages = len({program.page for program in programs})
        if failed:
            print(f"✗ the code of the guides: {len(failed)} check(s) failed", file=sys.stderr)
            return 1
        print(f"✓ the code of {pages} page(s) runs on the in-memory MongoDB and passes pyright and mypy")
        return 0


if __name__ == "__main__":
    sys.exit(main())
