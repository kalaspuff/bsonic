"""Runs the code of the guides on the in-memory MongoDB and type-checks it with pyright, mypy and ty.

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

A marker takes options after a colon, separated by commas:

* ``<!-- check-setup-file: PATH -->`` is a setup comment whose code is the file's, for a setup
  long enough that the page's readers should not get it: ``bsonic guide`` prints the usage guide as
  it is (``scripts/guide_setups/``);
* ``script``: a complete program of its own, run as ``__main__`` (the setup comments right before
  it come first, and must import what it uses);
* ``alone``: a module of its own with a client, for a block whose classes or variables would
  clash with the page's other blocks (the setup comments right before it come along);
* ``raises TypeError``: a statement of the block raises this error (a ``bsonic`` error is found
  by its name, ``ValidationError``): the one before the first comment that names the error
  (``# TypeError: ...``), else the last. A line that type checkers refuse too gets
  ``# type: ignore[code]``;
* ``types``: only type-checked, never run: the block waits for events or loops without end (a
  change stream);
* ``strict``: with ``script`` or ``alone``, the program is type-checked with pyright's strict mode
  (``# pyright: strict``) and ``mypy --strict``, for code that projects in strict mode copy as it is
  (codecs, recipes);
* ``continues``: the block (and the setup comments right before it) joins the program of the last
  block marked ``alone`` before it, for a demonstration of what a block of its own defines;
* ``server``: needs what the in-memory MongoDB refuses (text search, ``near()``).
  It is left out of the run on the in-memory MongoDB, and runs with ``--server`` against
  ``BSONIC_TEST_URI``, in a database named after its page, which it drops.

Connection strings name servers the check does not have: while a program runs, ``bsonic.Client``
makes clients of the in-memory MongoDB instead (the database of the connection string is the
client's default). Each program is then type-checked with pyright, mypy and ty, as the typing suite
checks the examples (scripts/check_typing.py). ty honours only its own codes (``# ty: ignore[rule]``)
and a bare ``# type: ignore``: a line that the guide shows refused carries ty's mark beside mypy's.

Usage::

    uv run python scripts/check_guides.py                   # every page, or the pages named
    uv run python scripts/check_guides.py --keep DIR        # and keep the programs in DIR
    python scripts/mongodb.py run --topology replset -- uv run python scripts/check_guides.py --server
"""

from __future__ import annotations

import argparse
import ast
import builtins
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = (
    ROOT / "README.md",
    ROOT / "docs" / "index.md",
    *sorted((ROOT / "docs" / "guides").glob("*.md")),
    ROOT / "python" / "bsonic" / "AGENT_GUIDE.md",
    ROOT / "skills" / "bsonic" / "SKILL.md",
)
PYTHON_VERSION = "3.12"

MARKER = re.compile(r"^<!-- check(?:: (?P<options>[\w ,]+))? -->\s*$")
OPTION = re.compile(r"^(?:script|alone|continues|server|types|strict|raises [A-Z]\w+)$")
SETUP = re.compile(r"^<!-- check-setup\s*$")
SETUP_FILE = re.compile(r"^<!-- check-setup-file: (?P<path>\S+) -->\s*$")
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

SERVER_RUNNER = '''\
"""Runs a program of scripts/check_guides.py against the server of BSONIC_TEST_URI."""

import os
import runpy
import sys

import bsonic

_client = bsonic.Client


def server_client(uri: str | None = None, /, **options: object) -> bsonic.Client:
    """A client of the server in place of one of the connection string's servers."""
    options.pop("default_database", None)
    return _client(os.environ["BSONIC_TEST_URI"], default_database=os.environ["BSONIC_GUIDE_DATABASE"], **options)


bsonic.Client = server_client  # type: ignore[misc, assignment]
runpy.run_path(sys.argv[1], run_name="__main__")
'''


@dataclass
class Part:
    """A block, or the code of a setup comment, at ``line`` of a page."""

    code: str
    line: int
    server: bool = False  # needs a MongoDB server: left out of the run on the in-memory MongoDB
    raises: str | None = None  # the exception a statement of the block raises
    types: bool = False  # only type-checked: the block waits for events or loops without end


@dataclass
class Program:
    """The code of a page that is checked: one module of its parts, or a complete script."""

    page: Path
    parts: list[Part] = field(default_factory=list)
    script: bool = False
    alone: bool = False  # a module of its own, with the setups right before its block
    server: bool = False  # the variant that holds the blocks that need a server
    strict: bool = False  # type-checked with pyright's strict mode and mypy --strict

    @property
    def name(self) -> str:
        relative = self.page.relative_to(ROOT).with_suffix("")
        name = re.sub(r"\W", "_", str(relative)).strip("_").lower()
        name = f"{name}_line_{self.parts[-1].line}" if self.script or self.alone else name
        return f"{name}_server" if self.server else name


def collect(page: Path) -> list[Program]:
    """The programs of a page: its checked blocks and setups, and each of its scripts.

    Raises:
        SystemExit: A marker that no Python block follows, or a setup comment that is not closed.
    """
    lines = page.read_text(encoding="utf-8").splitlines()
    module = Program(page)
    scripts: list[Program] = []
    setups: list[Part] = []  # the setup comments since the last block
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
            options = [option.strip() for option in (marker["options"] or "").split(",")]
            for option in options:
                if option and not OPTION.match(option):
                    sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: unknown check option {option!r}")
            raises = next((option.split()[1] for option in options if option.startswith("raises ")), None)
            if "strict" in options and "script" not in options and "alone" not in options:
                sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: the check option 'strict' needs 'script' or 'alone'")
            strict = "strict" in options
            if "continues" in options and not (scripts and scripts[-1].alone):
                sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: 'continues' needs a block marked 'alone' before it")
            part = Part("\n".join(lines[start + 1 : end]), start + 2, "server" in options, raises, "types" in options)
            if "continues" in options:
                # The program of the last block of its own: the setup comments right before it come along.
                module.parts = [kept for kept in module.parts if kept not in setups]
                scripts[-1].parts.extend([*setups, part])
            elif "script" in options:
                # A complete program: the setup comments right before it come first.
                code = "\n".join([*(kept.code for kept in setups), part.code])
                module.parts = [kept for kept in module.parts if kept not in setups]
                scripts.append(Program(page, [Part(code, part.line, raises=part.raises)], script=True, strict=strict))
            elif "alone" in options:
                # Its own module: the setup comments right before it come along, and stay out of the page's.
                module.parts = [kept for kept in module.parts if kept not in setups]
                scripts.append(Program(page, [*setups, part], alone=True, server=part.server, strict=strict))
            else:
                module.parts.append(part)
            setups = []
            index = end + 1
            continue
        setup_file = SETUP_FILE.match(line)
        if setup_file is not None:
            path = ROOT / setup_file["path"]
            if not path.is_file():
                sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: {setup_file['path']} does not exist")
            setups.append(Part(path.read_text(encoding="utf-8"), index + 1))
            module.parts.append(setups[-1])
            index += 1
            continue
        if SETUP.match(line):
            end = next((at for at in range(index + 1, len(lines)) if lines[at].strip() == "-->"), None)
            if end is None:
                sys.exit(f"{page.relative_to(ROOT)}:{index + 1}: the check-setup comment is not closed with -->")
            setups.append(Part("\n".join(lines[index + 1 : end]), index + 2))
            module.parts.append(setups[-1])
            index = end + 1
            continue
        index += 1
    programs = ([module] if module.parts else []) + scripts
    if any(part.server for part in module.parts):
        # The page's program again with its blocks that need a server: it runs only against one.
        programs.append(Program(page, module.parts, server=True))
    return programs


def raising_statement(part: Part, tree: ast.Module) -> int | None:
    """The position of the statement of a block that raises its ``raises`` error.

    It is the last statement that starts before the first comment that names the error (``# TypeError:
    ...``, on its line or the lines after it), or else the last statement.
    """
    if part.raises is None or not tree.body:
        return None
    named = re.compile(rf"#\s*{part.raises}\b")
    comment = next((number for number, text in enumerate(part.code.splitlines(), 1) if named.search(text)), None)
    if comment is None:
        return len(tree.body) - 1
    return max((position for position, node in enumerate(tree.body) if node.lineno <= comment), default=0)


def source(program: Program) -> str:
    """The module of a program, each statement after a comment with its page and line."""
    where = program.page.relative_to(ROOT)
    header = [f"# Generated by scripts/check_guides.py from {where}: edit the page, not this file."]
    if program.strict:
        header.append("# pyright: strict")
    if program.script:
        part = program.parts[0]
        return "\n".join([*header, f"# {where}:{part.line}", part.code, ""])
    top: list[str] = []
    body: list[str] = []
    for part in program.parts:
        if part.server and not program.server:
            continue
        try:
            tree = compile(
                part.code, f"{where}:{part.line}", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
            )
        except SyntaxError as error:
            sys.exit(f"{where}:{part.line + (error.lineno or 1) - 1}: {error.msg}")
        assert isinstance(tree, ast.Module)
        lines = part.code.splitlines()
        raising = raising_statement(part, tree)
        wrapped: list[str] = []
        for position, node in enumerate(tree.body):
            # From the decorators on, to the end of the statement's last line (and its comment).
            first = min([node.lineno, *(decorator.lineno for decorator in getattr(node, "decorator_list", []))])
            assert node.end_lineno is not None
            text = "\n".join(lines[first - 1 : node.end_lineno])
            origin = f"# {where}:{part.line + first - 1}"
            if isinstance(node, TOP_LEVEL):
                top.extend(["", origin, text])
            elif part.types:
                wrapped.extend([origin, *text.splitlines()])
            elif position == raising and part.raises is not None:
                expected = part.raises if hasattr(builtins, part.raises) else f"bsonic.{part.raises}"
                body.extend([origin, "try:", *(f"    {line}" if line else "" for line in text.splitlines())])
                body.extend(
                    [f"except {expected}:", "    pass", "else:", f'    raise AssertionError("expected {part.raises}")']
                )
            else:
                body.extend([origin, *text.splitlines()])
        if wrapped:
            # Checked, never run: a function that is defined and not called.
            body.extend(
                [f"async def _types_{part.line}() -> None:", *(f"    {line}" if line else "" for line in wrapped)]
            )
    indented = [f"    {line}" if line else "" for line in body] or ["    pass"]
    return "\n".join(
        [
            *header,
            *([f'DATABASE = "{program.name[:40]}"'] if program.server else []),
            "import asyncio",
            *(["import os"] if program.server else []),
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
            *(
                [
                    '    async with bsonic.Client(os.environ["BSONIC_TEST_URI"], default_database=DATABASE) as client:',
                    "        try:",
                    "            await _guide(client)",
                    "        finally:",
                    "            await client.drop_database(DATABASE)",
                ]
                if program.server
                else [
                    "    async with bsonic.testing.memory_client() as client:",
                    "        await _guide(client)",
                ]
            ),
            "",
            "",
            'if __name__ == "__main__":',
            "    asyncio.run(_main())",
            "",
        ]
    )


def run(command: list[str], what: str, environment: dict[str, str] | None = None) -> tuple[bool, str]:
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False, env=environment)
    return done.returncode == 0, f"==> {what}\n{done.stdout}{done.stderr}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--server",
        action="store_true",
        help="run only the programs that need a server, against BSONIC_TEST_URI (no type checks)",
    )
    parser.add_argument("pages", nargs="*", type=Path, help="check only these pages (all by default)")
    parser.add_argument("--keep", type=Path, help="write the programs to this directory and keep them")
    arguments = parser.parse_args()
    if arguments.server and not os.environ.get("BSONIC_TEST_URI"):
        sys.exit(
            "--server needs a server: python scripts/mongodb.py run -- uv run python scripts/check_guides.py --server"
        )
    chosen = {page.resolve() for page in arguments.pages}
    programs = [program for page in PAGES if not chosen or page in chosen for program in collect(page)]
    if arguments.server:
        programs = [program for program in programs if program.server]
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
        server_runner = directory / "_run_on_server.py"
        server_runner.write_text(SERVER_RUNNER, encoding="utf-8")
        jobs: list[tuple[list[str], str, dict[str, str] | None]] = []
        for program, path in zip(programs, files, strict=True):
            if program.server:
                if arguments.server:
                    environment = {**os.environ, "BSONIC_GUIDE_DATABASE": program.name[:40]}
                    jobs.append(([sys.executable, str(server_runner), str(path)], f"run {path.name}", environment))
            elif not arguments.server:
                jobs.append(([sys.executable, str(runner), str(path)], f"run {path.name}", None))
        what = "runs against the server"
        if not arguments.server:
            names = [str(path) for path in files]
            pyright = [sys.executable, "-m", "pyright", "--pythonpath", sys.executable, "--project", str(directory)]
            mypy = [sys.executable, "-m", "mypy", "--python-version", PYTHON_VERSION, "--strict-equality"]
            mypy += ["--no-incremental", "--cache-dir", str(directory / ".mypy_cache")]
            ty = [sys.executable, "-m", "ty", "check", "--python", sys.executable, "--python-version", PYTHON_VERSION]
            ty += ["--error-on-warning", "--error=unused-ignore-comment", "--no-progress"]
            jobs = [
                ([*pyright, *names], "pyright", None),
                ([*mypy, *names], "mypy", None),
                ([*ty, *names], "ty", None),
                *jobs,
            ]
            strict = [str(path) for program, path in zip(programs, files, strict=True) if program.strict]
            if strict:
                # The programs that projects in strict mode copy: mypy's strict mode too (pyright's is in their header).
                mypy_strict = [*mypy[:-2], "--strict", "--cache-dir", str(directory / ".mypy_cache_strict")]
                jobs.insert(2, ([*mypy_strict, *strict], "mypy --strict", None))
            what = "runs on the in-memory MongoDB and passes pyright, mypy and ty"
        # The programs and the type checkers are independent processes: run them side by side.
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            results = list(pool.map(lambda job: run(*job), jobs))
        return report(results, programs, what)


def report(results: list[tuple[bool, str]], programs: list[Program], what: str) -> int:
    """Print the output of the failed checks, and say how the code of the guides did."""
    failed = [output for ok, output in results if not ok]
    for output in failed:
        print(output, file=sys.stderr)
    pages = len({program.page for program in programs})
    if failed:
        print(f"✗ the code of the guides: {len(failed)} check(s) failed", file=sys.stderr)
        return 1
    print(f"✓ the code of {pages} page(s) {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
