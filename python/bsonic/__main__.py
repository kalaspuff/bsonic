"""Command line: ``bsonic version`` (or ``python -m bsonic version``)."""

from __future__ import annotations

import argparse
import platform
import sys

import bsonic


def main(argv: list[str] | None = None) -> int:
    """Runs the ``bsonic`` command.

    Args:
        argv: The arguments (default: ``sys.argv[1:]``).

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(prog="bsonic", description="bsonic: a typed, async MongoDB ORM for Python.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the versions of bsonic, Python and the platform")
    arguments = parser.parse_args(argv)
    if arguments.command == "version":
        python = sys.version.split()[0]
        print(f"bsonic {bsonic.__version__} (Python {python}, {platform.system()} {platform.machine()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
