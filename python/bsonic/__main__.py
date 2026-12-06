"""Command line: ``bsonic guide | version | events`` (or ``python -m bsonic ...``)."""

from __future__ import annotations

import argparse
import io
import platform
import sys
from importlib import resources

import bsonic


def guide() -> str:
    """The usage guide that ships with the package (``AGENT_GUIDE.md``), for developers and agents.

    Returns:
        The guide, in Markdown.
    """
    return resources.files("bsonic").joinpath("AGENT_GUIDE.md").read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """Runs the ``bsonic`` command.

    Args:
        argv: The arguments (default: ``sys.argv[1:]``).

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(prog="bsonic", description="bsonic: a typed, async MongoDB ODM for Python.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("guide", help="print the usage guide of this version (for developers and AI agents)")
    commands.add_parser("version", help="print the versions of bsonic, Python and the platform")
    commands.add_parser("events", help="list the event kinds, with their loggers' default levels")
    arguments = parser.parse_args(argv)
    # UTF-8 whatever the locale says: a pipe on Windows would take the guide's text in cp1252.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    if arguments.command == "guide":
        sys.stdout.write(guide())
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
