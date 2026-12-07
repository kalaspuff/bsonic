"""Checks the distributions of a release: what every wheel and the sdist hold, and their metadata.

    python3 scripts/check_dist.py dist --pythons "3.12 3.13 3.14 3.15 3.14t 3.15t"

Standard library only: the release workflow runs it on the wheels and the sdist it built, before
anything is released, and CI on the sdist and the wheels it cross-builds.

A wheel holds the Python package as ``python/bsonic`` has it (every module, ``py.typed``,
``_core.pyi`` and ``AGENT_GUIDE.md``) and the pages of the documentation that ``bsonic guide`` prints
(``_docs/``: the guides, the reference, the skill, ``llms.txt`` and the map of the docs, as
``scripts/stage_docs.py`` renders them from their sources), one native module built for the wheel's interpreter (not
the stable ABI), and its ``.dist-info``: the metadata, the license, the ``bsonic`` command, the
bills of materials of the Rust crates (``sboms/``) and a ``RECORD`` whose hashes match. The sdist
holds what builds the package (``pyproject.toml``, the workspace's Cargo files, the crates'
sources, ``python/bsonic``, ``README.md`` and ``LICENSE``) and the same pages, and none of the repository's tests,
docs, examples, caches or builds. Every distribution has the same metadata: the version of
``Cargo.toml``, the project table of ``pyproject.toml``, no required dependencies, and
``README.md`` as its description, whose links are absolute (it is PyPI's page).

Every wheel's platform tag is one PyPI takes (manylinux, musllinux, macOS, Windows; never a bare
``linux_x86_64``). With ``--platform`` (once for each), the wheels are for those platforms and
each has wheels; with ``--pythons``, every platform needs a wheel for each interpreter. Platforms
named with ``--best-effort`` (``win_arm64``: the release goes on without its wheels) may lack
them. ``--summary`` appends
a table of the distributions, in Markdown, to a file (``$GITHUB_STEP_SUMMARY``).
"""

from __future__ import annotations

import argparse
import base64
import csv
import email.message
import email.parser
import hashlib
import io
import re
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

from stage_docs import load_docs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "python" / "bsonic"

#: What the sdist holds besides python/bsonic: files, and directories by their prefix.
SDIST_FILES = {"PKG-INFO", "pyproject.toml", "Cargo.toml", "Cargo.lock", "LICENSE", "README.md"}
SDIST_PREFIXES = ("crates/bsonic-core/", "crates/bsonic-py/")
#: Inside the crates: the manifests, the core's README (Cargo's `readme`) and the sources.
CRATE_FILES = re.compile(r"crates/bsonic-(core|py)/(Cargo\.toml|README\.md|src/.+\.rs)")
#: What no distribution may hold, wherever it is.
FORBIDDEN = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.ruff_cache|\.mypy_cache|\.venv[^/]*|target)/|\.pyc$")
WHEEL_NAME = re.compile(
    r"bsonic-(?P<version>[^-]+)-(?P<python>cp\d+)-(?P<abi>cp\d+t?)-(?P<platform>[A-Za-z0-9_.]+)\.whl"
)
#: Platform tags PyPI takes: manylinux and musllinux, not a bare `linux_x86_64`, which PyPI refuses.
PLATFORM_TAG = re.compile(
    r"(manylinux_\d+_\d+|manylinux2014|musllinux_\d+_\d+)_(x86_64|aarch64)"
    r"|macosx_\d+_\d+_(arm64|x86_64|universal2)|win_(amd64|arm64)"
)


def docs_files() -> dict[str, str]:
    """The pages every distribution holds, as ``python/bsonic`` has them: ``_docs/<page>.md`` -> its text."""
    docs = load_docs()
    pages = docs.source_pages(ROOT)
    return {
        f"{docs.STAGED}/{name}.md": docs.render((ROOT / source).read_text(encoding="utf-8"), source, ROOT, pages)
        for name, source in pages.items()
        if name != "usage"  # AGENT_GUIDE.md is the page itself
    }


def package_files() -> set[str]:
    """The files of python/bsonic that every distribution holds (not the editable builds' modules)."""
    return {
        path.relative_to(PACKAGE).as_posix()
        for path in PACKAGE.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.relative_to(PACKAGE).parts[0] != "_docs"  # what stage_docs.py wrote: docs_files() is expected
        and path.suffix not in {".so", ".pyd", ".pyc"}
        and not path.name.startswith(".")
    }


def project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def cargo_version() -> str:
    return tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]["package"]["version"]


def parse_metadata(text: str) -> email.message.Message:
    return email.parser.Parser().parsestr(text)


def metadata_problems(name: str, metadata: email.message.Message, version: str) -> Iterator[str]:
    """What differs from pyproject.toml's project table and Cargo.toml's version."""
    expected = project()
    single = {
        "Name": expected["name"],
        "Version": version,
        "Summary": expected["description"],
        "Requires-Python": expected["requires-python"],
        "License-Expression": expected["license"],
    }
    for key, value in single.items():
        if metadata.get(key) != value:
            yield f"{name}: {key} is {metadata.get(key)!r}, expected {value!r}"
    if sorted(metadata.get_all("License-File") or []) != sorted(expected["license-files"]):
        yield f"{name}: License-File is {metadata.get_all('License-File')}, expected {expected['license-files']}"
    classifiers = metadata.get_all("Classifier") or []
    if sorted(classifiers) != sorted(expected["classifiers"]):
        yield f"{name}: the classifiers differ from pyproject.toml's"
    if not any(classifier.startswith("Development Status :: ") for classifier in classifiers):
        yield f"{name}: no 'Development Status' classifier"
    urls = {url.partition(", ")[0]: url.partition(", ")[2] for url in metadata.get_all("Project-URL") or []}
    if urls != expected["urls"]:
        yield f"{name}: Project-URL is {urls}, expected {expected['urls']}"
    extras = sorted(metadata.get_all("Provides-Extra") or [])
    if extras != sorted(expected["optional-dependencies"]):
        yield f"{name}: Provides-Extra is {extras}, expected {sorted(expected['optional-dependencies'])}"
    for requirement in metadata.get_all("Requires-Dist") or []:
        if "extra ==" not in requirement:
            yield f"{name}: requires {requirement!r}: bsonic has no required dependencies (AGENTS.md)"
    if not (metadata.get("Description-Content-Type") or "").startswith("text/markdown"):
        yield f"{name}: Description-Content-Type is {metadata.get('Description-Content-Type')!r}, not Markdown"
    description = metadata.get_payload()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if not isinstance(description, str) or description.strip() != readme.strip():
        yield f"{name}: the description is not README.md"


def readme_problems() -> Iterator[str]:
    """README.md is the description on PyPI, where relative links lead nowhere."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for match in re.finditer(r"\]\((?!https://|http://|#|mailto:)([^)]+)\)|src=\"(?!https://)([^\"]+)\"", readme):
        yield f"README.md links to {match.group(1) or match.group(2)!r}: PyPI shows it, so links are absolute URLs"


def record_problems(name: str, wheel: zipfile.ZipFile, record_name: str) -> Iterator[str]:
    rows = list(csv.reader(io.StringIO(wheel.read(record_name).decode("utf-8"))))
    recorded = {row[0]: row[1] for row in rows if row}
    for member in wheel.namelist():
        if member.endswith("/"):
            continue
        if member not in recorded:
            yield f"{name}: {member} is not in RECORD"
        elif member != record_name:
            digest = base64.urlsafe_b64encode(hashlib.sha256(wheel.read(member)).digest()).rstrip(b"=").decode()
            if recorded[member] != f"sha256={digest}":
                yield f"{name}: the hash of {member} differs from RECORD's"
    for member in recorded.keys() - set(wheel.namelist()):
        yield f"{name}: RECORD lists {member}, which the wheel lacks"


def page_problems(name: str, prefix: str, read: Callable[[str], bytes | None], pages: dict[str, str]) -> Iterator[str]:
    """The pages a distribution lacks, and those whose text is not what stage_docs.py renders (stale or unstaged)."""
    for page, text in sorted(pages.items()):
        held = read(f"{prefix}{page}")
        if held is None:
            continue  # reported with the missing files
        if held.decode("utf-8") != text:
            yield f"{name}: {prefix}{page} is not what stage_docs.py renders from its source (run it before building)"


def check_wheel(
    path: Path, version: str, files: set[str], pages: dict[str, str]
) -> tuple[list[str], str | None, str | None]:
    """The problems of a wheel, its platform and its interpreter (``3.14t``)."""
    problems: list[str] = []
    match = WHEEL_NAME.fullmatch(path.name)
    if match is None:
        return [f"{path.name}: not the name of a version-specific bsonic wheel (ADR 0006)"], None, None
    if match["version"] != version:
        problems.append(f"{path.name}: version {match['version']}, expected {version}")
    python, abi = match["python"], match["abi"]
    if refused := [tag for tag in match["platform"].split(".") if not PLATFORM_TAG.fullmatch(tag)]:
        problems.append(f"{path.name}: PyPI refuses the platform tag {', '.join(refused)}")
    if abi.rstrip("t") != python:
        problems.append(f"{path.name}: the ABI tag {abi} is not the interpreter's ({python})")
    interpreter = f"{python[2]}.{python[3:]}{'t' if abi.endswith('t') else ''}"
    dist_info = f"bsonic-{version}.dist-info"
    with zipfile.ZipFile(path) as wheel:
        names = [name for name in wheel.namelist() if not name.endswith("/")]
        problems.extend(f"{path.name}: holds {name}" for name in names if FORBIDDEN.search(name))
        native = [name for name in names if re.fullmatch(r"bsonic/_core\.[^/]+\.(so|pyd)", name)]
        tag = abi[2:]  # 312, 314t
        if len(native) != 1:
            problems.append(f"{path.name}: {len(native)} native modules ({', '.join(native)}), expected one")
        elif not re.fullmatch(rf"bsonic/_core\.(cpython-{tag}-[^/]+\.so|cp{tag}-[^/]+\.pyd)", native[0]):
            problems.append(f"{path.name}: the native module {native[0]} is not built for {interpreter}")
        package = {name.removeprefix("bsonic/") for name in names if name.startswith("bsonic/") and name not in native}
        problems.extend(
            page_problems(path.name, "bsonic/", lambda name: wheel.read(name) if name in names else None, pages)
        )
        if missing := (files | pages.keys()) - package:
            problems.append(f"{path.name}: lacks {', '.join(f'bsonic/{name}' for name in sorted(missing))}")
        if extra := package - files - pages.keys():
            problems.append(f"{path.name}: holds {', '.join(f'bsonic/{name}' for name in sorted(extra))}")
        expected_info = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE"}
        info = {name.removeprefix(f"{dist_info}/") for name in names if name.startswith(f"{dist_info}/")}
        # Software bills of materials (PEP 770), which maturin writes for the Rust crates.
        info -= {name for name in info if re.fullmatch(r"sboms/[^/]+\.cyclonedx\.json", name)}
        if info != expected_info:
            problems.append(f"{path.name}: {dist_info} holds {sorted(info)}, expected {sorted(expected_info)}")
        others = [name for name in names if not name.startswith(("bsonic/", f"{dist_info}/"))]
        if others:
            problems.append(f"{path.name}: holds {', '.join(others)} outside the package")
        if expected_info <= info:
            metadata = parse_metadata(wheel.read(f"{dist_info}/METADATA").decode("utf-8"))
            problems.extend(metadata_problems(path.name, metadata, version))
            fields = parse_metadata(wheel.read(f"{dist_info}/WHEEL").decode("utf-8"))
            if fields.get("Root-Is-Purelib") != "false":
                problems.append(f"{path.name}: Root-Is-Purelib is not false")
            if f"{python}-{abi}-{match['platform'].split('.')[0]}" not in (fields.get_all("Tag") or []):
                problems.append(f"{path.name}: WHEEL's tags {fields.get_all('Tag')} do not name the wheel's")
            entry_points = wheel.read(f"{dist_info}/entry_points.txt").decode("utf-8")
            if not re.search(r"^bsonic\s*=\s*bsonic\.__main__:main$", entry_points, re.MULTILINE):
                problems.append(f"{path.name}: no `bsonic` command (bsonic.__main__:main) in entry_points.txt")
            if wheel.read(f"{dist_info}/licenses/LICENSE") != (ROOT / "LICENSE").read_bytes():
                problems.append(f"{path.name}: its LICENSE is not the repository's")
            problems.extend(record_problems(path.name, wheel, f"{dist_info}/RECORD"))
    return problems, match["platform"], interpreter


def check_sdist(path: Path, version: str, files: set[str], pages: dict[str, str]) -> list[str]:
    problems: list[str] = []
    if path.name != f"bsonic-{version}.tar.gz":
        return [f"{path.name}: expected bsonic-{version}.tar.gz"]
    top = f"bsonic-{version}/"
    with tarfile.open(path) as sdist:
        members = {member.name: member for member in sdist.getmembers() if member.isfile()}
        outside = [name for name in members if not name.startswith(top)]
        if outside:
            problems.append(f"{path.name}: holds {', '.join(outside)} outside {top}")
        names = {name.removeprefix(top) for name in members if name.startswith(top)}
        for name in sorted(names):
            if FORBIDDEN.search(name):
                problems.append(f"{path.name}: holds {name}")
            elif not (
                name in SDIST_FILES
                or name.startswith("python/bsonic/")
                or (name.startswith(SDIST_PREFIXES) and CRATE_FILES.fullmatch(name))
            ):
                problems.append(f"{path.name}: holds {name}, which building bsonic does not need")
        package = {name.removeprefix("python/bsonic/") for name in names if name.startswith("python/bsonic/")}
        problems.extend(
            page_problems(path.name, "python/bsonic/", lambda name: read_member(sdist, members, top, name), pages)
        )
        if missing := (files | pages.keys()) - package:
            problems.append(f"{path.name}: lacks {', '.join(f'python/bsonic/{name}' for name in sorted(missing))}")
        if extra := package - files - pages.keys():
            problems.append(f"{path.name}: holds {', '.join(f'python/bsonic/{name}' for name in sorted(extra))}")
        needed = SDIST_FILES | {"crates/bsonic-core/src/lib.rs", "crates/bsonic-py/src/lib.rs"}
        needed |= {"crates/bsonic-core/Cargo.toml", "crates/bsonic-py/Cargo.toml"}
        if missing := needed - names:
            problems.append(f"{path.name}: lacks {', '.join(sorted(missing))}")
        if "PKG-INFO" in names:
            extracted = sdist.extractfile(members[f"{top}PKG-INFO"])
            assert extracted is not None
            metadata = parse_metadata(extracted.read().decode("utf-8"))
            problems.extend(metadata_problems(path.name, metadata, version))
        if "LICENSE" in names:
            extracted = sdist.extractfile(members[f"{top}LICENSE"])
            if extracted is None or extracted.read() != (ROOT / "LICENSE").read_bytes():
                problems.append(f"{path.name}: its LICENSE is not the repository's")
    return problems


def read_member(sdist: tarfile.TarFile, members: dict[str, tarfile.TarInfo], top: str, name: str) -> bytes | None:
    """A file of the sdist, or None."""
    member = members.get(f"{top}{name}")
    extracted = sdist.extractfile(member) if member is not None else None
    return extracted.read() if extracted is not None else None


def size(path: Path) -> str:
    return f"{path.stat().st_size / 1_000_000:.1f} MB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, help="where the wheels and the sdist are")
    parser.add_argument("--version", default=None, help="the version (default: Cargo.toml's)")
    parser.add_argument("--pythons", default=None, help="the interpreters every platform has a wheel for")
    parser.add_argument(
        "--platform", action="append", default=[], help="a platform the wheels are for (each one given has wheels)"
    )
    parser.add_argument("--best-effort", action="append", default=[], help="a platform whose wheels may be missing")
    parser.add_argument("--no-sdist", action="store_true", help="check wheels only")
    parser.add_argument("--summary", type=Path, default=None, help="append a Markdown table of what was checked")
    args = parser.parse_args(argv)
    version = args.version or cargo_version()
    files = package_files()
    pages = docs_files()
    problems = [*readme_problems(), *load_docs().problems(ROOT)]
    if version != cargo_version():
        problems.append(f"the version is {version}, Cargo.toml's {cargo_version()}")
    wheels = sorted(args.directory.glob("*.whl"))
    sdists = sorted(args.directory.glob("*.tar.gz"))
    others = sorted(set(args.directory.iterdir()) - set(wheels) - set(sdists))
    problems += [f"{path.name}: neither a wheel nor an sdist" for path in others]
    if not wheels:
        problems.append(f"{args.directory} holds no wheels")
    if not args.no_sdist and len(sdists) != 1:
        problems.append(f"{args.directory} holds {len(sdists)} sdists, expected one")
    built: dict[str, set[str]] = {}
    for wheel in wheels:
        found, platform, interpreter = check_wheel(wheel, version, files, pages)
        problems += found
        if platform is not None and interpreter is not None:
            if interpreter in built.setdefault(platform, set()):
                problems.append(f"two wheels of Python {interpreter} for {platform}")
            built[platform].add(interpreter)
    for sdist in sdists:
        problems += check_sdist(sdist, version, files, pages)
    if args.platform:
        # A platform is named by any of its wheels' tags (manylinux2014_x86_64 for
        # manylinux_2_17_x86_64.manylinux2014_x86_64).
        def named(tags: str) -> str | None:
            return next((name for name in args.platform if name in tags.split(".")), None)

        problems += [f"{tags}: wheels for a platform --platform does not name" for tags in built if not named(tags)]
        found = {named(tags) for tags in built}
        missing_platforms = [name for name in args.platform if name not in found and name not in args.best_effort]
        problems += [f"no wheels for {name}" for name in missing_platforms]
    if args.pythons is not None:
        pythons = args.pythons.split()
        for platform, interpreters in sorted(built.items()):
            if unexpected := interpreters - set(pythons):
                problems.append(f"{platform}: wheels for {', '.join(sorted(unexpected))}, which --pythons leaves out")
            missing = [python for python in pythons if python not in interpreters]
            if missing and not set(platform.split(".")) & set(args.best_effort):
                problems.append(f"{platform}: no wheel for Python {', '.join(missing)}")
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as summary:
            summary.write(f"\n### bsonic {version}: {len(wheels)} wheels and {len(sdists)} sdist\n\n")
            summary.write("| Distribution | Size |\n| --- | ---: |\n")
            for path in [*sdists, *wheels]:
                summary.write(f"| `{path.name}` | {size(path)} |\n")
            listed = "".join(f"- {problem}\n" for problem in problems)
            summary.write(f"\nProblems:\n\n{listed}" if problems else "\nEvery distribution checked.\n")
    for problem in problems:
        print(f"✗ {problem}")
    if problems:
        print(f"\n{len(problems)} problem(s) in the distributions of bsonic {version}.")
        return 1
    platforms = ", ".join(sorted(built))
    print(f"✓ bsonic {version}: {len(wheels)} wheels ({platforms}) and {len(sdists)} sdist checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
