"""The documentation that ships with the package (``bsonic guide <page>``).

The guides, the reference, the skill for applications, ``llms.txt`` and the map of the docs live
in the repository (``docs/``, ``skills/``, ``llms.txt``), where they are the one source. A wheel
and the sdist hold a copy of each, made when they are built (``scripts/stage_docs.py`` writes
``python/bsonic/_docs/``, which git ignores), with the links between the pages rewritten to
``bsonic guide <page>`` and the links to files that do not ship made absolute. In a checkout of
the repository (an editable install) the pages are read from their sources and rendered the same
way, so a change to a guide shows at once and nothing needs to be staged.

Standard library only: ``scripts/`` loads this file by path, without importing ``bsonic``.
"""

from __future__ import annotations

import difflib
import re
import textwrap
from pathlib import Path

__all__ = ["Docs", "Page", "problems", "render", "slug", "source_pages"]

#: Where the pages that do not ship are read online.
REPOSITORY = "https://github.com/kalaspuff/bsonic"
#: The directory of the staged pages, next to this file.
STAGED = "_docs"

#: Pages that are not found by listing a directory: id -> (source, what it is).
_FIXED = {
    "usage": (
        "python/bsonic/AGENT_GUIDE.md",
        "The usage guide: rules, a complete program and every area of the API. Read it first",
    ),
    "skill": (
        "skills/bsonic/SKILL.md",
        "The skill for repositories that use bsonic: the rules to follow and a skeleton",
    ),
    "llms": ("llms.txt", "The map of the documentation in the llms.txt format"),
    "index": ("docs/index.md", "The map of the guides and the reference, and what bsonic does not do yet"),
}
#: Directories of pages named by their file: source directory -> what the pages are.
_DIRECTORIES = ("docs/guides", "docs/reference")

_LINK_END = re.compile(r"\]\(([^()\s]*)(?:\s+\"[^\"]*\")?\)")
_ROW = re.compile(r"^\| (?P<title>.+?) \(`bsonic guide (?P<page>[a-z0-9-]+)`\) \| (?P<covers>.+) \|$", re.MULTILINE)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_MENTION = re.compile(r"`bsonic guide ([a-z][a-z0-9-]*)(#[A-Za-z0-9_-]+)?`")


class Page:
    """A page of the documentation: its id (what ``bsonic guide`` takes), its source and its text."""

    __slots__ = ("covers", "id", "source", "title")

    def __init__(self, id: str, source: str, title: str = "", covers: str = "") -> None:
        self.id = id
        self.source = source
        self.title = title
        self.covers = covers


def source_pages(root: Path) -> dict[str, str]:
    """The pages of a checkout of the repository: id -> the path of its source, relative to ``root``."""
    pages = {name: source for name, (source, _) in _FIXED.items()}
    for directory in _DIRECTORIES:
        for path in sorted((root / directory).glob("*.md")):
            name = path.stem
            if name in pages:
                raise ValueError(f"{directory}/{path.name}: the page id {name!r} is taken by {pages[name]}")
            pages[name] = path.relative_to(root).as_posix()
    return pages


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading: lower case, without punctuation, spaces as hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link: its text
    text = text.replace("`", "").replace("*", "")
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def headings(markdown: str) -> list[tuple[int, str, str]]:
    """The headings of a page, outside code blocks: (level, text, anchor), anchors made unique as GitHub does."""
    return [(level, text, anchor) for _, level, text, anchor in _heading_lines(markdown)]


def section(markdown: str, anchor: str) -> str | None:
    """The text of the section whose heading has the anchor, down to the next heading of its level or above."""
    start_level = 0
    start = 0
    lines = markdown.splitlines(keepends=True)
    heading_lines = _heading_lines(markdown)
    for line_number, level, _text, found in heading_lines:
        if found == anchor:
            start_level, start = level, line_number
            break
    else:
        return None
    end = len(lines)
    for line_number, level, _text, _found in heading_lines:
        if line_number > start and level <= start_level:
            end = line_number
            break
    return "".join(lines[start:end])


def _heading_lines(markdown: str) -> list[tuple[int, int, str, str]]:
    """(line index, level, text, anchor) of each heading, outside code blocks."""
    result = []
    seen: dict[str, int] = {}
    fence = ""
    for number, line in enumerate(markdown.splitlines()):
        marker = re.match(r"\s*(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker.group(1)[0] * 3
            elif marker.group(1).startswith(fence):
                fence = ""
            continue
        if fence:
            continue
        match = _HEADING.match(line)
        if match:
            base = slug(match.group(2))
            count = seen.get(base, 0)
            seen[base] = count + 1
            result.append((number, len(match.group(1)), match.group(2), base if count == 0 else f"{base}-{count}"))
    return result


def _mask(text: str) -> str:
    """``text`` with its code (fenced blocks, inline spans) blanked out, as long: no links are read in code."""
    out: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = re.match(r"\s*(`{3,}|~{3,})", line)
        if marker and not fence:
            fence = marker.group(1)[0] * 3
            out.append(re.sub(r"[^\n]", " ", line))
        elif fence:
            if marker and marker.group(1).startswith(fence):
                fence = ""
            out.append(re.sub(r"[^\n]", " ", line))
        else:
            out.append(re.sub(r"(`+)(?:(?!\1).)+?\1", lambda found: " " * len(found.group(0)), line))
    return "".join(out)


def _links(text: str) -> list[tuple[int, int, str, str]]:
    """The inline links of ``text`` outside code: (start, end, label, target), found from their ``](target)``."""
    found = []
    masked = _mask(text)
    for end_match in _LINK_END.finditer(masked):
        depth = 0
        index = end_match.start()
        # Walk back over the label to its opening bracket, through brackets inside it.
        while index >= 0:
            if masked[index] == "]":
                depth += 1
            elif masked[index] == "[":
                depth -= 1
                if depth == 0:
                    break
            if masked[index] == "\n" and masked[index - 1] == "\n":
                index = -1  # a paragraph ends: there is no label
                break
            index -= 1
        if index < 0 or (index > 0 and masked[index - 1] == "!"):
            continue
        target = text[end_match.start(1) : end_match.end(1)]
        found.append((index, end_match.end(), text[index + 1 : end_match.start()], target))
    return found


def _resolve(source: str, target: str, root: Path, pages: dict[str, str]) -> tuple[str | None, str, str]:
    """Where a link of the page ``source`` leads: (page id or None, anchor, repository path)."""
    path, _, anchor = target.partition("#")
    if not path:
        return None, anchor, ""
    parts: list[str] = []
    for part in [*Path(source).parent.parts, *path.split("/")]:
        if part == "..":
            if parts:
                parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    relative = "/".join(parts)
    for name, page_source in pages.items():
        if page_source == relative:
            return name, anchor, relative
    return None, anchor, relative


def render(text: str, source: str, root: Path, pages: dict[str, str]) -> str:
    """The text of a page as it ships: links to pages that ship name ``bsonic guide <page>``, others are absolute.

    Args:
        text: The page's source.
        source: Its path in the repository, which relative links start from.
        root: The root of the repository (to tell files from directories).
        pages: The pages that ship, from :func:`source_pages`.
    """
    pieces: list[str] = []
    position = 0
    for start, end, label, target in _links(text):
        if start < position or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target) or target.startswith("#") or not target:
            continue
        name, anchor, relative = _resolve(source, target, root, pages)
        pieces.append(text[position:start])
        if name is not None:
            pieces.append(f"{label} (`bsonic guide {name}{'#' + anchor if anchor else ''}`)")
        else:
            kind = "tree" if (root / relative).is_dir() else "blob"
            pieces.append(f"[{label}]({REPOSITORY}/{kind}/main/{relative}{'#' + anchor if anchor else ''})")
        position = end
    pieces.append(text[position:])
    return "".join(pieces)


def problems(root: Path) -> list[str]:
    """What is wrong with the links of the pages that ship, and with the mentions of ``bsonic guide <page>``."""
    pages = source_pages(root)
    texts = {name: (root / source).read_text(encoding="utf-8") for name, source in pages.items()}
    found: list[str] = []
    anchors = {name: {anchor for _, _, anchor in headings(text)} for name, text in texts.items()}
    for name, source in pages.items():
        text = texts[name]
        for _start, _end, _label, target in _links(text):
            if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", target) or not target:
                continue
            path, _, anchor = target.partition("#")
            if not path:
                if anchor and anchor not in anchors[name]:
                    found.append(f"{source}: the link #{anchor} has no such heading")
                continue
            target_id, anchor, relative = _resolve(source, target, root, pages)
            if not (root / relative).exists():
                found.append(f"{source}: the link {target!r} leads to {relative}, which does not exist")
            elif target_id is not None and anchor and anchor not in anchors[target_id]:
                found.append(f"{source}: the link {target!r}: {target_id} has no heading #{anchor}")
        for match in _MENTION.finditer(text):
            mentioned, fragment = match.group(1), match.group(2)
            if mentioned not in pages:
                found.append(f"{source}: `bsonic guide {mentioned}` names no page (pages: {', '.join(pages)})")
            elif fragment and fragment[1:] not in anchors[mentioned]:
                found.append(f"{source}: `bsonic guide {mentioned}{fragment}`: {mentioned} has no heading {fragment}")
    return found


class Docs:
    """The pages the installed package (or the checkout it runs from) has."""

    def __init__(self, package: Path) -> None:
        """Finds the pages, in a checkout of the repository when the package is one, else in the staged copy.

        Args:
            package: The directory of the ``bsonic`` package.
        """
        self.package = package
        root = package.parent.parent
        self.root: Path | None = (
            root if (root / "crates" / "bsonic-py").is_dir() and (root / "docs" / "guides").is_dir() else None
        )
        self._sources = source_pages(self.root) if self.root is not None else {}
        self._staged = package / STAGED
        self._names: list[str] | None = None

    @property
    def names(self) -> list[str]:
        """The ids of the pages, the usage guide first."""
        if self._names is None:
            if self.root is not None:
                found = list(self._sources)
            else:
                found = ["usage", *sorted(path.stem for path in self._staged.glob("*.md"))]
            self._names = sorted(
                found, key=lambda name: (name not in _FIXED, list(_FIXED).index(name) if name in _FIXED else 0, name)
            )
        return self._names

    def text(self, name: str) -> str:
        """The text of a page as it ships.

        Raises:
            KeyError: There is no such page.
        """
        if name not in self.names:
            raise KeyError(name)
        if name == "usage":
            return (self.package / "AGENT_GUIDE.md").read_text(encoding="utf-8")
        if self.root is not None:
            source = self._sources[name]
            return render((self.root / source).read_text(encoding="utf-8"), source, self.root, self._sources)
        return (self._staged / f"{name}.md").read_text(encoding="utf-8")

    def find(self, request: str) -> tuple[str, str]:
        """The page and the anchor a request names (``patterns``, ``patterns#job-queue``, ``guides/patterns.md``).

        Raises:
            KeyError: There is no such page; its argument is the message to show.
        """
        name, _, anchor = request.strip().partition("#")
        name = name.removesuffix(".md").removesuffix(".txt").rsplit("/", 1)[-1].lower()
        if name == "agent_guide":
            name = "usage"
        if name not in self.names:
            close = difflib.get_close_matches(name, self.names, n=3)
            hint = f" Did you mean {', '.join(close)}?" if close else ""
            raise KeyError(f"no page {name!r}.{hint} `bsonic guide` lists the pages.")
        return name, anchor

    def read(self, request: str) -> str:
        """A page, or the section of it that ``page#anchor`` names.

        Raises:
            KeyError: There is no such page or section; its argument is the message to show.
        """
        name, anchor = self.find(request)
        text = self.text(name)
        if not anchor:
            return text
        found = section(text, anchor)
        if found is None:
            available = ", ".join(anchor_ for _, _, anchor_ in headings(text))
            raise KeyError(f"{name} has no section #{anchor}. Its sections: {available}")
        return found

    def listing(self, version: str) -> str:
        """The pages with a line on each, for ``bsonic guide`` without a page."""
        covers: dict[str, tuple[str, str]] = {}
        if "index" in self.names:
            for row in _ROW.finditer(self.text("index")):
                covers[row.group("page")] = (row.group("title"), row.group("covers"))
        order = dict.fromkeys(covers)
        rest = [name for name in self.names if name not in _FIXED and name not in order]
        names = [
            *(name for name in self.names if name in _FIXED),
            *(name for name in order if name in self.names),
            *rest,
        ]
        width = max(len(name) for name in names)
        lines = [
            f"The documentation that ships with bsonic {version}. Print a page with `bsonic guide <page>`,",
            "or one section of it with `bsonic guide <page>#<section>` (the anchor of its heading).",
            "",
        ]
        for name in names:
            if name in _FIXED:
                description = _FIXED[name][1]
            elif name in covers:
                title, text = covers[name]
                description = f"{re.sub(r'[\[\]]', '', title)}: {text}"
            else:
                description = ""
            wrapped = textwrap.wrap(description, 110 - width - 4, subsequent_indent="") or [""]
            lines.append(f"  {name:<{width}}  {wrapped[0]}")
            lines.extend(f"  {'':<{width}}  {rest}" for rest in wrapped[1:])
        return "\n".join(lines) + "\n"
