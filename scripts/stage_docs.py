"""Copies the documentation that ships with the package into ``python/bsonic/_docs/``.

    python3 scripts/stage_docs.py

Run it before ``maturin build`` and ``maturin sdist``: the wheels and the sdist hold what it wrote
(``include`` in ``pyproject.toml``), and ``scripts/check_dist.py`` refuses a distribution without
the pages. The guides, the reference, the skill, ``llms.txt`` and the map of the docs stay where
they are in the repository, the one source; the copies are rendered as ``bsonic guide`` shows them
(links between pages become ``bsonic guide <page>``, links to files that do not ship are absolute)
and git ignores them. An editable install needs no copy: ``bsonic guide`` reads a checkout's
sources. Standard library only; the rendering is ``python/bsonic/_docs.py``'s.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "python" / "bsonic"


def load_docs():
    """The module ``python/bsonic/_docs.py``."""
    spec = importlib.util.spec_from_file_location("bsonic_docs_for_scripts", PACKAGE / "_docs.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def stage() -> list[str]:
    """Writes the pages (replacing what an earlier run wrote) and returns their ids."""
    docs = load_docs()
    pages = docs.source_pages(ROOT)
    target = PACKAGE / docs.STAGED
    target.mkdir(exist_ok=True)
    for old in target.glob("*.md"):
        old.unlink()
    staged = []
    for name, source in pages.items():
        if name == "usage":
            continue  # python/bsonic/AGENT_GUIDE.md is in the package as it is
        text = (ROOT / source).read_text(encoding="utf-8")
        (target / f"{name}.md").write_text(docs.render(text, source, ROOT, pages), encoding="utf-8", newline="\n")
        staged.append(name)
    return staged


def main() -> int:
    """Stages the pages after checking their links."""
    docs = load_docs()
    problems = docs.problems(ROOT)
    for problem in problems:
        print(f"✗ {problem}", file=sys.stderr)
    if problems:
        return 1
    staged = stage()
    print(f"staged {len(staged)} pages in {PACKAGE / docs.STAGED}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
