"""Checks that code, stubs and documentation agree. Run by CI and ``make check``.

    uv run python scripts/check_consistency.py

Each check yields what to fix. Add a check whenever a new "remember to also update X" rule
appears, so that agents and humans cannot forget it.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import re
import sys
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import bsonic
import generate_reference
import mongodb
from bsonic import _core, _docs, errors
from bsonic.events import PYTHON_EVENT_KINDS, EventKind

ROOT = Path(__file__).resolve().parents[1]

#: Sections of docs/reference/configuration.md and the callables they document (or a class and the names of
#: its option methods).
CONFIGURATION: dict[str, Any] = {
    "`Client(...)`": bsonic.Client,
    "`WriteConcern(...)`": bsonic.WriteConcern,
    "`ReadPreference(...)`": bsonic.ReadPreference,
    "`Collection.with_options(...)`": bsonic.Collection.with_options,
    "`LoggingConfig(...)`": bsonic.LoggingConfig,
    "`Telemetry(...)`": bsonic.Telemetry,
    "`Index(...)`": bsonic.Index,
    "`ShardKey(...)`": bsonic.ShardKey,
    "`bsonic.OnDelete(...)`": bsonic.OnDelete,
    "`bsonic.OwnsFiles(...)`": bsonic.OwnsFiles,
    "`Client.ensure_indexes(...)`": bsonic.Client.ensure_indexes,
    "`bsonic.declared_models(...)`": bsonic.declared_models,
    "`bsonic.import_models(...)`": bsonic.import_models,
    "`bsonic.schema_of(model)`": bsonic.schema_of,
    "`Collection.find(...)`": bsonic.Collection.find,
    "`Collection.aggregate(...)`": bsonic.Collection.aggregate,
    "`Aggregation` options": (
        bsonic.Aggregation,
        (
            "allow_disk_use",
            "batch_size",
            "prefetch",
            "hint",
            "collation",
            "timeout",
            "comment",
            "let",
            "read_preference",
            "read_concern",
            "on_decode_error",
        ),
    ),
    "`Client.start_session(...)`": bsonic.Client.start_session,
    "`Client.run_transaction(...)`": bsonic.Client.run_transaction,
    "`Client.transaction(...)`": bsonic.Client.transaction,
    "`Client.hook(...)`": bsonic.Client.hook,
    "`HookContext`": bsonic.HookContext,
    "`Collection.watch(...)`": bsonic.Collection.watch,
    "`Repository.watch(...)`": bsonic.Repository.watch,
    "`bsonic.testing.MemoryStore(...)`": bsonic.testing.MemoryStore,
    "`bsonic.testing.memory_client(...)`": bsonic.testing.memory_client,
    "`bsonic.testing.inject_fault(...)`": bsonic.testing.inject_fault,
}

#: The section of docs/reference/configuration.md that lists the commands and options of the `bsonic` command.
COMMAND_SECTION = "The `bsonic` command"

Check = Callable[[], Iterator[str]]
CHECKS: list[Check] = []


def check(function: Check) -> Check:
    CHECKS.append(function)
    return function


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def parameters(target: Any) -> list[str]:
    """Documented names of a constructor, function or dataclass (``self``/``cls`` excluded).

    A pair of a class and names is a section of the class's option methods: those names.
    """
    if isinstance(target, tuple):
        cls, names = target
        return [name for name in names if callable(getattr(cls, name, None))]
    if dataclasses.is_dataclass(target):
        return [field.name for field in dataclasses.fields(target)]
    return [name for name in inspect.signature(target).parameters if name not in ("self", "cls", "kwargs")]


def sections(markdown: str) -> dict[str, str]:
    """Markdown text by `## ` heading."""
    parts: dict[str, str] = {}
    current = ""
    for line in markdown.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            parts[current] = ""
        else:
            parts[current] = parts.get(current, "") + line + "\n"
    return parts


@check
def generated_references() -> Iterator[str]:
    if read("docs/reference/events.md") != generate_reference.render_events():
        yield "docs/reference/events.md is stale: run `uv run python scripts/generate_reference.py`"


@check
def event_kinds_match() -> Iterator[str]:
    rust = [name for name, _, _ in _core.event_kinds()]
    python = [kind.value for kind in EventKind]
    if python[: len(rust)] != rust:
        yield (
            f"EventKind differs between crates/bsonic-core/src/events.rs {rust} and the first members of "
            f"python/bsonic/events.py {python[: len(rust)]}"
        )
    extra = python[len(rust) :]
    documented = [kind.value for kind in PYTHON_EVENT_KINDS]
    if extra != documented:
        yield f"python/bsonic/events.py: PYTHON_EVENT_KINDS {documented} must list the Python-only kinds {extra}"


@check
def configuration_reference() -> Iterator[str]:
    docs = sections(read("docs/reference/configuration.md"))
    for section, target in CONFIGURATION.items():
        text = docs.get(section)
        if text is None:
            yield f"docs/reference/configuration.md has no section {section}"
            continue
        names = parameters(target)
        documented = set(re.findall(r"^\| `([a-z0-9_]+)` \|", text, re.MULTILINE))
        for name in names:
            if name not in documented:
                yield f"docs/reference/configuration.md section {section} does not document `{name}`"
        for name in sorted(documented - set(names)):
            yield f"docs/reference/configuration.md section {section} documents unknown parameter `{name}`"
    for section in sorted(set(docs) - set(CONFIGURATION) - {COMMAND_SECTION, ""}):
        yield f"docs/reference/configuration.md section {section} is not checked: add it to CONFIGURATION"


@check
def command_reference() -> Iterator[str]:
    """Every command and long option of `bsonic` (python/bsonic/__main__.py) is in the reference, and no other."""
    import argparse

    from bsonic.__main__ import _parser

    text = sections(read("docs/reference/configuration.md")).get(COMMAND_SECTION)
    if text is None:
        yield f"docs/reference/configuration.md has no section {COMMAND_SECTION}"
        return
    where = f"docs/reference/configuration.md section {COMMAND_SECTION}"
    commands = next(action for action in _parser()._actions if isinstance(action, argparse._SubParsersAction))
    options: dict[str, set[str]] = {}
    for name, parser in commands.choices.items():
        if f"| `bsonic {name}" not in text:
            yield f"{where} does not list the command `bsonic {name}`"
        for action in parser._actions:
            for option in action.option_strings:
                if option.startswith("--") and option != "--help":
                    options.setdefault(option, set()).add(name)
    documented = {
        option: set(re.findall(r"`([a-z-]+)`", of))
        for option, of in re.findall(r"^\| `(--[a-z-]+)` \| ([^|]+) \|", text, re.MULTILINE)
    }
    for option, names in sorted(options.items()):
        if documented.get(option) != names:
            yield f"{where} does not document `{option}` of {', '.join(sorted(names))}"
    for option in sorted(set(documented) - set(options)):
        yield f"{where} documents unknown option `{option}`"


@check
def error_reference() -> Iterator[str]:
    text = read("docs/reference/errors.md")
    for name in errors.__all__:
        if f"`{name}`" not in text:
            yield f"docs/reference/errors.md does not document `{name}`"
    exported = set(bsonic.__all__)
    for name in errors.__all__:
        if name not in exported:
            yield f"bsonic.{name} is not exported from python/bsonic/__init__.py"


@check
def operation_names_documented() -> Iterator[str]:
    text = read("docs/guides/observability.md")
    for name in _core.operation_names():
        if f"`{name}`" not in text:
            yield (
                f"docs/guides/observability.md does not list the operation `{name}` (crates/bsonic-core/src/metrics.rs)"
            )


def stub_names(tree: ast.Module) -> set[str]:
    names = {node.name for node in tree.body if isinstance(node, ast.ClassDef | ast.FunctionDef)}
    names |= {
        node.target.id for node in tree.body if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    names |= {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    names |= {node.name.id for node in tree.body if isinstance(node, ast.TypeAlias)}
    return names


def typed_dicts(tree: ast.Module) -> set[str]:
    """Names of the stub's TypedDict classes, including subclasses of other TypedDicts."""
    found = {"TypedDict"}
    changed = True
    while changed:
        changed = False
        for node in tree.body:
            if (
                isinstance(node, ast.ClassDef)
                and node.name not in found
                and any(isinstance(base, ast.Name) and base.id in found for base in node.bases)
            ):
                found.add(node.name)
                changed = True
    return found - {"TypedDict"}


def type_aliases(tree: ast.Module) -> set[str]:
    """Names the stub declares with ``type X = ...`` (typing-only)."""
    return {node.name.id for node in tree.body if isinstance(node, ast.TypeAlias)}


@check
def stub_matches_native_module() -> Iterator[str]:
    tree = ast.parse(read("python/bsonic/_core.pyi"))
    names = stub_names(tree) - typed_dicts(tree) - type_aliases(tree)
    runtime = {name for name in dir(_core) if not name.startswith("__") or name == "__version__"}
    for name in sorted(runtime - names):
        yield f"python/bsonic/_core.pyi is missing `{name}` (exported by crates/bsonic-py)"
    for name in sorted(names - runtime):
        yield f"python/bsonic/_core.pyi declares `{name}`, which the native module does not export"
    for class_name in sorted(names & runtime):
        runtime_object = getattr(_core, class_name)
        if not isinstance(runtime_object, type) or issubclass(runtime_object, BaseException):
            continue
        stub_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
        stub_members = {
            node.name for node in stub_class.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        stub_members |= {
            node.target.id
            for node in stub_class.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        }
        runtime_members = {member for member in vars(runtime_object) if not member.startswith("_")}
        for member in sorted(runtime_members - stub_members):
            yield f"python/bsonic/_core.pyi: `{class_name}.{member}` is missing"
        for member in sorted(stub_members - runtime_members - {"__init__", "__new__", "__eq__", "__hash__"}):
            if not member.startswith("_") and not hasattr(runtime_object, member):
                yield f"python/bsonic/_core.pyi: `{class_name}.{member}` does not exist at runtime"


@check
def public_api_defined() -> Iterator[str]:
    for name in bsonic.__all__:  # ruff (RUF022) keeps the list sorted
        if not hasattr(bsonic, name):
            yield f"bsonic.__all__ lists `{name}`, which the package does not define"


@check
def public_api_type_checked() -> Iterator[str]:
    # The typing suite pins what type checkers infer for the public API: every public name in it.
    suite = "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / "tests" / "typecheck").glob("*.py")))
    for name in [*bsonic.__all__, "PydanticModel"]:
        if name != "__version__" and not re.search(rf"\b{re.escape(name)}\b", suite):
            yield f"the typing suite (tests/typecheck) never uses `bsonic.{name}`: add it to check_public.py"


@check
def submodules_typed() -> Iterator[str]:
    # Runtime binds every imported submodule on the package; type checkers only see the ones
    # `__init__.py` imports as `from bsonic import m as m` or lists in `__all__`.
    tree = ast.parse(read("python/bsonic/__init__.py"))
    bound = {
        alias.name
        for node in ast.walk(tree)  # also `if TYPE_CHECKING:` (bsonic.strawberry needs Strawberry: loaded when used)
        if isinstance(node, ast.ImportFrom) and node.module == "bsonic"
        for alias in node.names
        if alias.asname == alias.name or alias.name in bsonic.__all__
    }
    for path in sorted((ROOT / "python" / "bsonic").glob("*.py")):
        if not path.stem.startswith("_") and path.stem not in bound:
            yield f"python/bsonic/__init__.py must import `from bsonic import {path.stem} as {path.stem}`"


@check
def examples_listed() -> Iterator[str]:
    readme = read("examples/README.md")
    for path in sorted((ROOT / "examples").glob("*.py")):
        if not path.stem.startswith("_") and f"]({path.name})" not in readme:
            yield f"examples/README.md does not list {path.name}"


@check
def docs_linked() -> Iterator[str]:
    index = read("docs/index.md")
    for folder in ("guides", "reference"):
        for path in sorted((ROOT / "docs" / folder).glob("*.md")):
            if f"{folder}/{path.name}" not in index:
                yield f"docs/index.md does not link docs/{folder}/{path.name}"


@check
def adrs_indexed() -> Iterator[str]:
    index = read("docs/adr/README.md")
    for path in sorted((ROOT / "docs" / "adr").glob("[0-9][0-9][0-9][0-9]-*.md")):
        if f"({path.name})" not in index:
            yield f"docs/adr/README.md does not list {path.name}"
        if not re.search(r"^Status: \*{0,2}\w", path.read_text(encoding="utf-8"), re.MULTILINE):
            yield f"docs/adr/{path.name} needs a 'Status: ...' line"


@check
def versions_agree() -> Iterator[str]:
    cargo = tomllib.loads(read("Cargo.toml"))
    version = cargo["workspace"]["package"]["version"]
    if bsonic.__version__ != version:
        yield f"installed bsonic {bsonic.__version__} != Cargo.toml {version} (rebuild: `uv sync`)"
    core_dependency = cargo["workspace"]["dependencies"]["bsonic-core"]["version"]
    if core_dependency != version:
        yield f"Cargo.toml workspace dependency bsonic-core = {core_dependency}, expected {version}"
    changelog = read("CHANGELOG.md")
    if "## [Unreleased]" not in changelog:
        yield "CHANGELOG.md must keep a '## [Unreleased]' section"
    if f"## [{version}]" not in changelog:
        yield f"CHANGELOG.md has no section for the current version {version}"


#: Deprecated APIs: (owner, attribute) and the version that removes them. From that version on,
#: this check fails until the API (and its entry) is gone, so that a promised removal is not forgotten.
DEPRECATED: dict[str, tuple[Any, str, str]] = {}


def version_tuple(version: str) -> tuple[int, ...]:
    """``"0.5.0"`` as ``(0, 5, 0)`` (pre-release and build suffixes are ignored)."""
    return tuple(int(part) for part in re.findall(r"\d+", version.split("-")[0].split("+")[0])[:3])


@check
def deprecations_removed_on_schedule() -> Iterator[str]:
    version = tomllib.loads(read("Cargo.toml"))["workspace"]["package"]["version"]
    for name, (owner, attribute, removal) in DEPRECATED.items():
        if version_tuple(version) >= version_tuple(removal) and hasattr(owner, attribute):
            yield (
                f"{name} is deprecated and due for removal in {removal}, but version {version} still has it: "
                "remove it, its tests and docs, and its entry in DEPRECATED (scripts/check_consistency.py)"
            )


def listed_pythons(path: str, pattern: str) -> list[str] | None:
    """The interpreters a ``PYTHONS`` list names (``None`` without one)."""
    match = re.search(pattern, read(path), re.MULTILINE)
    return match.group(1).split() if match else None


@check
def wheel_interpreters_agree() -> Iterator[str]:
    """One wheel per interpreter (ADR 0006): the same list everywhere, tested and classified."""
    lists = {
        ".github/workflows/release.yml": listed_pythons(".github/workflows/release.yml", r'^  PYTHONS: "([^"]+)"$'),
        ".github/workflows/ci.yml": listed_pythons(".github/workflows/ci.yml", r'^  PYTHONS: "([^"]+)"$'),
        "Makefile": listed_pythons("Makefile", r"^PYTHONS \?= (.+)$"),
    }
    pythons = lists[".github/workflows/release.yml"] or []
    for path, found in lists.items():
        if found is None:
            yield f"{path} has no PYTHONS list (the interpreters wheels are built for)"
        elif found != pythons:
            yield f"{path} builds wheels for {' '.join(found)}, release.yml for {' '.join(pythons)}"
    tested = re.search(r"^ +python: \[([^\]]+)\]$", read(".github/workflows/ci.yml"), re.MULTILINE)
    tested_pythons = re.findall(r'"([^"]+)"', tested.group(1)) if tested else []
    for python in pythons:
        if python not in tested_pythons:
            yield f".github/workflows/ci.yml: the python job does not test {python}, which has wheels"
    project = tomllib.loads(read("pyproject.toml"))["project"]
    classifiers = project["classifiers"]
    gil_pythons = [python for python in pythons if not python.endswith("t")]
    for python in gil_pythons:
        if f"Programming Language :: Python :: {python}" not in classifiers:
            yield f"pyproject.toml lacks the classifier 'Programming Language :: Python :: {python}'"
    free_threading = any(name.startswith("Programming Language :: Python :: Free Threading") for name in classifiers)
    if free_threading != any(python.endswith("t") for python in pythons):
        yield "pyproject.toml: a Free Threading classifier goes with free-threaded wheels (3.14t, ...), only with them"
    if gil_pythons and project["requires-python"] != f">={gil_pythons[0]}":
        yield f"pyproject.toml: requires-python must be '>={gil_pythons[0]}', the oldest interpreter with wheels"


@check
def server_versions_agree() -> Iterator[str]:
    """The MongoDB series bsonic supports are pinned, tested and documented (ADR 0007)."""
    pinned = list(mongodb.RELEASES)
    newest, oldest = pinned[0], pinned[-1]
    tested: dict[str, set[str]] = {}
    for version, topology in re.findall(
        r'^ +- \{ mongodb: "([^"]+)", topology: (\w+)', read(".github/workflows/ci.yml"), re.MULTILINE
    ):
        tested.setdefault(version, set()).add(topology)
    for version in tested.keys() - set(pinned):
        yield f".github/workflows/ci.yml tests MongoDB {version}, which scripts/mongodb.py does not pin (RELEASES)"
    for version in pinned:
        needed = set(mongodb.TOPOLOGIES) if version == newest else {"standalone", "replset"}
        if missing := needed - tested.get(version, set()):
            topologies = ", ".join(sorted(missing))
            yield f".github/workflows/ci.yml: the integration job does not test MongoDB {version} on {topologies}"
    older = re.search(r"^OLDER_SERVER_VERSIONS \?= (.+)$", read("Makefile"), re.MULTILINE)
    if older is None or older.group(1).split() != pinned[1:]:
        yield f"Makefile: OLDER_SERVER_VERSIONS must be {' '.join(pinned[1:])} (the pinned series but the newest)"
    for path in ("README.md", "docs/guides/getting-started.md"):
        if f"MongoDB {oldest} and later" not in read(path):
            yield f"{path} must say that bsonic supports MongoDB {oldest} and later (the oldest pinned series)"


@check
def pinned_tools_agree() -> Iterator[str]:
    """CI builds and smoke-tests wheels with the tools the release uses."""
    workflows = (".github/workflows/ci.yml", ".github/workflows/release.yml")
    for name in ("MATURIN_VERSION", "ZIG_VERSION", "UV_ALPINE_IMAGE", "TWINE_VERSION"):
        values = {path: re.findall(rf"^  {name}: (.+)$", read(path), re.MULTILINE) for path in workflows}
        if any(len(found) != 1 for found in values.values()) or len({found[0] for found in values.values()}) != 1:
            pinned = "; ".join(f"{path}: {', '.join(found) or 'none'}" for path, found in values.items())
            yield f"{name} must be pinned once in each workflow, to the same value ({pinned})"


@check
def usage_guide_ships() -> Iterator[str]:
    """The usage guide is in the package (`bsonic guide`), and llms.txt and the README lead to it."""
    guide = ROOT / "python" / "bsonic" / "AGENT_GUIDE.md"
    if not guide.is_file() or len(guide.read_text(encoding="utf-8")) < 2000:
        yield "python/bsonic/AGENT_GUIDE.md is missing or looks empty; `bsonic guide` prints it"
    for path, target in (("llms.txt", "python/bsonic/AGENT_GUIDE.md"), ("llms.txt", "skills/bsonic/SKILL.md")):
        if target not in read(path):
            yield f"{path} must link {target}"
    if "AGENT_GUIDE.md" not in read("README.md") or "bsonic guide" not in read("README.md"):
        yield "README.md must point agents at the usage guide (`bsonic guide`, AGENT_GUIDE.md)"


@check
def shipped_pages_resolve() -> Iterator[str]:
    """The pages that ship (`bsonic guide`): each link to a file or a heading exists, and each page named does.

    The links of the sources are relative, as GitHub follows them, and scripts/stage_docs.py renders
    those between shipped pages as `bsonic guide <page>`; one that leads nowhere would ship dead.
    """
    yield from _docs.problems(ROOT)


@check
def messages_cite_shipped_sections() -> Iterator[str]:
    """Each `bsonic guide <page>#<section>` that the package's messages cite exists in an installed bsonic."""
    pages = _docs.source_pages(ROOT)
    cited = re.compile(r"bsonic guide ([a-z][a-z0-9-]*)(?:#([A-Za-z0-9_-]+))?")
    split = re.compile(r"bsonic guide ?[\"']\s*$", re.MULTILINE)  # a literal that ends before the page
    for path in sorted((ROOT / "python" / "bsonic").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for found in split.finditer(text):
            where = f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, found.start()) + 1}"
            yield f"{where}: write a `bsonic guide page#section` citation in one string literal, which this check reads"
        for found in cited.finditer(text):
            page, anchor = found.group(1), found.group(2)
            where = f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, found.start()) + 1}"
            if page not in pages:
                if anchor is not None:  # (a page named alone may be a word of a sentence: `bsonic guide usage`)
                    yield f"{where}: cites `bsonic guide {page}#{anchor}`, but no page is named {page!r}"
                continue
            if anchor is not None and _docs.section(read(pages[page]), anchor) is None:
                yield f"{where}: cites `bsonic guide {page}#{anchor}`, but {pages[page]} has no such section"


@check
def skills_have_frontmatter() -> Iterator[str]:
    """The skills of this repository (.claude/skills) and the one for applications (skills/)."""
    paths = [*(ROOT / ".claude" / "skills").glob("*/SKILL.md"), *(ROOT / "skills").glob("*/SKILL.md")]
    for path in sorted(paths):
        text = path.read_text(encoding="utf-8")
        match = re.match(r"---\nname: ([a-z0-9-]+)\ndescription: (.+?)\n---\n", text, re.DOTALL)
        relative = path.relative_to(ROOT)
        if match is None:
            yield f"{relative} needs frontmatter with `name` and `description`"
        elif match.group(1) != path.parent.name:
            yield f"{relative}: name {match.group(1)!r} must match its directory {path.parent.name!r}"
        elif "Use when" not in match.group(2):
            yield f"{relative}: the description must say when to use the skill ('Use when ...')"


@check
def no_mongodb_binaries_in_the_repository() -> Iterator[str]:
    # The test harness caches MongoDB releases outside the repository (scripts/mongodb.py).
    for name in ("mongod", "mongos", "mongod.exe", "mongos.exe"):
        for path in ROOT.rglob(name):
            parts = path.relative_to(ROOT).parts
            if not any(part in {"target", ".mongodb", ".git"} or part.startswith(".venv") for part in parts):
                yield f"{path.relative_to(ROOT)}: MongoDB binaries must not be in the repository"


@check
def the_binding_caches_survive_fork() -> Iterator[str]:
    # PyO3's PyOnceLock (and its intern!) mark a cell as being filled while they wait for the GIL: a
    # fork() in between leaves the child waiting for it forever (crates/bsonic-py/src/once.rs).
    for path in sorted((ROOT / "crates" / "bsonic-py" / "src").glob("*.rs")):
        if path.name == "once.rs":
            continue
        text = path.read_text(encoding="utf-8")
        # Whole `use pyo3::...;` statements, which rustfmt wraps over lines and may nest groups in.
        imports = [found for found in re.finditer(r"\buse\s+pyo3::[^;]*;", text) if re.search(r"\bintern\b", found[0])]
        for found in [*imports, *re.finditer(r"\bPyOnceLock\b|\bpyo3::intern\b", text)]:
            where = f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, found.start()) + 1}"
            yield f"{where}: use crate::once::{{Cache, intern}}, not PyO3's PyOnceLock or intern! (fork safety)"


def main() -> int:
    problems = [problem for function in CHECKS for problem in function()]
    for problem in problems:
        print(f"✗ {problem}")
    if problems:
        print(f"\n{len(problems)} consistency problem(s). See AGENTS.md for the rules.")
        return 1
    print(f"✓ {len(CHECKS)} consistency checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
