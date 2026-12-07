"""Command line: ``bsonic guide | version | events`` (or ``python -m bsonic ...``)."""

from __future__ import annotations

import argparse
import io
import platform
import sys
from pathlib import Path

import bsonic
from bsonic._docs import Docs

#: What a bare `bsonic guide` prints before the usage guide (as 0.2.0 did): the other pages exist.
_NOTE = (
    "<!-- This is the usage guide (`bsonic guide usage`). The guides, the reference and the skill ship with the\n"
    "     package too: `bsonic guide --list` lists the pages, `bsonic guide <page>` prints one and\n"
    "     `bsonic guide <page>#<section>` one section of it. -->\n\n"
)


def _docs() -> Docs:
    return Docs(Path(__file__).resolve().parent)


def guide(page: str = "usage") -> str:
    """A page of the documentation that ships with the package, for developers and agents.

    Args:
        page: The page (``usage``, ``skill``, ``llms``, ``index``, a guide such as ``patterns`` or a
            reference such as ``errors``), or ``page#section`` for one section of it.

    Returns:
        The page, in Markdown.

    Raises:
        KeyError: There is no such page or section; the argument is a message that says what there is.
    """
    return _docs().read(page)


def pages() -> str:
    """The pages that ship with the package, one line each (what ``bsonic guide --list`` prints)."""
    return _docs().listing(bsonic.__version__)


def main(argv: list[str] | None = None) -> int:
    """Runs the ``bsonic`` command.

    Args:
        argv: The arguments (default: ``sys.argv[1:]``).

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(prog="bsonic", description="bsonic: a typed, async MongoDB ODM for Python.")
    commands = parser.add_subparsers(dest="command", required=True)
    guide_command = commands.add_parser(
        "guide",
        help="print the usage guide or another page of this version's documentation (for developers and AI agents)",
        description="Print a page of the documentation that ships with this version of bsonic: `bsonic guide` "
        "(or `bsonic guide usage`) is the usage guide, `bsonic guide patterns#job-queue` one section of a guide, "
        "`bsonic guide --list` lists the pages.",
    )
    guide_command.add_argument(
        "page", nargs="?", help="a page (--list lists them) or page#section; without one, the usage guide"
    )
    guide_command.add_argument("--list", action="store_true", help="list the pages, one line each")
    commands.add_parser("version", help="print the versions of bsonic, Python and the platform")
    commands.add_parser("events", help="list the event kinds, with their loggers' default levels")
    arguments = parser.parse_args(argv)
    # UTF-8 whatever the locale says: a pipe on Windows would take the guide's text in cp1252.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    if arguments.command == "guide":
        if arguments.list:
            sys.stdout.write(pages())
        elif arguments.page is None:
            sys.stdout.write(_NOTE + guide())
        else:
            try:
                sys.stdout.write(guide(arguments.page))
            except KeyError as error:
                print(f"bsonic guide: {error.args[0]}", file=sys.stderr)
                return 2
    elif arguments.command == "version":
        python = sys.version.split()[0]
        print(f"bsonic {bsonic.__version__} (Python {python}, {platform.system()} {platform.machine()})")
    elif arguments.command == "events":
        from bsonic._core import event_kinds
        from bsonic.events import PYTHON_EVENT_KINDS

        rows = [(name, level, description) for name, level, description in event_kinds()]
        rows += [(kind.value, level, description) for kind, (level, description) in PYTHON_EVENT_KINDS.items()]
        for name, level, description in rows:
            print(f"{name:<24} {level:<8} {description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
