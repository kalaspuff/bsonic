"""Command line: ``bsonic guide | version | events | ensure-indexes`` (or ``python -m bsonic ...``)."""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import platform
import sys
import traceback
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, TextIO
from urllib.parse import unquote

import bsonic
from bsonic._docs import Docs

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bsonic.indexes import IndexEntry, IndexReport

#: The environment variable that ``bsonic ensure-indexes`` takes the connection string from when
#: ``--uri`` is not given (a connection string on the command line shows in ``ps`` and shell history).
URI_ENV = "MONGODB_URI"

#: Exit statuses of ``bsonic ensure-indexes``.
IN_SYNC = 0
DIFFERS = 1
FAILED = 2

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


def _parser() -> argparse.ArgumentParser:
    """The parser of the ``bsonic`` command (``scripts/check_consistency.py`` compares it with the reference)."""
    parser = argparse.ArgumentParser(prog="bsonic", description="bsonic: a typed, async MongoDB ODM for Python.")
    commands = parser.add_subparsers(dest="command", required=True)
    guide_command = commands.add_parser(
        "guide",
        help="print the usage guide or another page of this version's documentation (for developers and AI agents)",
        description="Print a page of the documentation that ships with this version of bsonic: `bsonic guide` "
        "(or `bsonic guide usage`) is the usage guide, `bsonic guide patterns#soft-deletes` one section of a guide, "
        "`bsonic guide --list` lists the pages.",
    )
    guide_command.add_argument(
        "page", nargs="?", help="a page (--list lists them) or page#section; without one, the usage guide"
    )
    guide_command.add_argument("--list", action="store_true", help="list the pages, one line each")
    commands.add_parser("version", help="print the versions of bsonic, Python and the platform")
    commands.add_parser("events", help="list the event kinds, with their loggers' default levels")
    indexes = commands.add_parser(
        "ensure-indexes",
        help="create the indexes that the models of MODULE declare (a deployment step), or --plan, or --verify",
        description="Import the modules (packages with every module under them, as bsonic.import_models() does), "
        "then create the indexes their models declare that are missing (client.ensure_indexes()). It drops "
        "nothing. --plan prints what it would do and changes nothing; --verify checks that the unique and TTL "
        "indexes exist (client.verify_indexes()). Exit status: 0 in sync (or done), 1 when something differs "
        "(--plan: something to do; --verify: an index is missing; an index exists with other keys or options), "
        "2 when the command could not run.",
    )
    indexes.add_argument("module", nargs="+", help="a module or package that defines models (myapp.models)")
    indexes.add_argument(
        "--uri",
        help=f"the connection string; its database holds the collections of models that name none "
        f"(default: the {URI_ENV} environment variable)",
    )
    mode = indexes.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="print what would change, and change nothing")
    mode.add_argument(
        "--verify",
        action="store_true",
        help="check that the unique and TTL indexes exist (--strict: every declared index), and change nothing",
    )
    indexes.add_argument("--modify", action="store_true", help="change a TTL or hidden that differs in place (collMod)")
    indexes.add_argument("--strict", action="store_true", help="with --verify: every declared index must exist")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Runs the ``bsonic`` command.

    Args:
        argv: The arguments (default: ``sys.argv[1:]``).

    Returns:
        The exit status.
    """
    parser = _parser()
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
    elif arguments.command == "ensure-indexes":
        if arguments.strict and not arguments.verify:
            parser.error("ensure-indexes: --strict goes with --verify")
        if arguments.modify and arguments.verify:
            parser.error("ensure-indexes: --modify changes indexes, and --verify changes nothing")
        uri = arguments.uri or os.environ.get(URI_ENV)
        if not uri:
            parser.error(f"ensure-indexes: give the connection string: --uri, or the {URI_ENV} environment variable")
        return asyncio.run(_ensure_indexes_main(uri, arguments))
    return 0


async def _ensure_indexes_main(uri: str, arguments: argparse.Namespace) -> int:
    from bsonic.errors import BsonicError

    out, err = sys.stdout, sys.stderr
    # The command runs where the application's code is: its modules import as `python -m` would.
    if os.getcwd() not in sys.path and "" not in sys.path:
        sys.path.insert(0, os.getcwd())
    print(f"bsonic ensure-indexes: {bsonic._core.redact_uri(uri)}", file=err)
    try:
        client = bsonic.Client(uri, app_name="bsonic ensure-indexes")
        async with client:
            return await ensure_indexes(
                client,
                arguments.module,
                plan=arguments.plan,
                verify=arguments.verify,
                strict=arguments.strict,
                modify=arguments.modify,
                out=out,
                err=err,
            )
    except (BsonicError, ValueError, TypeError) as error:  # a connection string the client refused, a server
        print(f"bsonic ensure-indexes: {_scrub(f'{type(error).__name__}: {error}', uri)}", file=err)
        return FAILED


async def ensure_indexes(
    client: bsonic.Client,
    modules: Sequence[str],
    *,
    plan: bool = False,
    verify: bool = False,
    strict: bool = False,
    modify: bool = False,
    out: TextIO,
    err: TextIO,
) -> int:
    """What ``bsonic ensure-indexes`` does on ``client``: imports ``modules`` and ensures, plans or verifies.

    Writes the report to ``out`` (one line per index or collection), and what went wrong, the
    lint's warnings among it, to ``err``.

    Returns:
        The exit status: :data:`IN_SYNC` (0), :data:`DIFFERS` (1: something to do, an index
        missing, or one that exists with other keys or options) or :data:`FAILED` (2: a module
        that cannot be imported or defines no models).
    """
    from bsonic.errors import CollectionMismatchError, ConfigurationError, IndexConflictError, MissingIndexError
    from bsonic.indexes import IndexWarning

    try:
        models = bsonic.import_models(*modules)
    except (ImportError, ConfigurationError) as error:  # a module that is not there, or defines no models
        print(f"bsonic ensure-indexes: {type(error).__name__}: {error}", file=err)
        return FAILED
    except (Exception, SystemExit) as error:  # noqa: BLE001 - a module that raised (or exited) as it imported
        traceback.print_exception(error, file=err)
        print(f"bsonic ensure-indexes: importing the models raised {type(error).__name__}: {error}", file=err)
        return FAILED
    try:
        with warnings.catch_warnings():
            # The report lists them (`report.warnings`): printed once, below.
            warnings.simplefilter("ignore", IndexWarning)
            if plan:
                report = await client.plan_indexes(*models)
            elif verify:
                report = await client.verify_indexes(*models, strict=strict)
            else:
                report = await client.ensure_indexes(*models, modify=modify)
    except MissingIndexError as error:
        for entry in error.missing:
            print(_line("missing", entry), file=out)
        print(f"bsonic ensure-indexes: {len(error.missing)} index(es) missing: run bsonic ensure-indexes", file=err)
        return DIFFERS
    except IndexConflictError as error:
        message = str(error)
        how = " (--modify changes it in place)" if "modify=True" in message else ""
        print(f"bsonic ensure-indexes: IndexConflictError: {message}{how}", file=err)
        return DIFFERS
    except CollectionMismatchError as error:
        message = str(error)
        how = " (--modify changes it in place)" if "modify=True" in message else ""
        print(f"bsonic ensure-indexes: CollectionMismatchError: {message}{how}", file=err)
        return DIFFERS
    for lint in report.warnings:
        print(f"warning: {lint.collection} {lint.index}: {lint.message}", file=err)
    return _print_report(report, out, err, models=len(models), plan=plan, verify=verify)


def _print_report(report: IndexReport, out: TextIO, err: TextIO, *, models: int, plan: bool, verify: bool) -> int:
    planned = plan or verify
    if verify:  # what verify_indexes() does not require: listed, without failing
        note = "  (not required without --strict)"
        changes = [("missing", report.created, note), ("differs", report.modified, note)]
    else:
        changes = [
            ("create" if plan else "created", report.created, ""),
            ("modify" if plan else "modified", report.modified, ""),
        ]
    # Collections first: a time series collection is created before its indexes.
    for entry in report.created_collections:
        action = "create" if plan else "created"
        print(f"{action:<9} {entry.collection}  ({entry.kind})", file=out)
    for entry in report.modified_collections:
        action = "modify" if plan else "modified"
        print(f"{action:<9} {entry.collection}  ({entry.kind}: {', '.join(entry.options)})", file=out)
    for action, entries, suffix in changes:
        for entry in entries:
            print(_line(action, entry) + suffix, file=out)
    for collection in report.change_stream_images:
        action = "images" if planned else "imaged"
        print(f"{action:<9} {collection}  (keeps change stream pre- and post-images)", file=out)
    for entry in report.adopted:
        print(_line("adopted", entry) + "  (declared under another name: kept)", file=out)
    for entry in report.undeclared:
        print(_line("undeclared", entry) + "  (no model declares it: left alone)", file=out)
    pending = (
        len(report.created)
        + len(report.modified)
        + len(report.change_stream_images)
        + len(report.created_collections)
        + len(report.modified_collections)
    )
    if verify:
        counts = f"{len(report.created) + len(report.modified)} not built as declared (not required)"
    elif plan:
        counts = f"{len(report.created)} to create, {len(report.modified)} to modify"
    else:
        counts = f"{len(report.created)} created, {len(report.modified)} modified"
    summary = f"{counts}, {len(report.unchanged)} unchanged, of {models} model(s)"
    if plan and pending:
        print(f"bsonic ensure-indexes: {summary}; nothing changed (--plan)", file=err)
        return DIFFERS
    print(f"bsonic ensure-indexes: {summary}" + ("; verified" if verify else ""), file=err)
    return IN_SYNC


def _line(action: str, entry: IndexEntry) -> str:
    keys = ", ".join(f"{name}: {kind}" for name, kind in entry.keys.items())
    return f"{action:<9} {entry.collection}  {entry.name}  ({keys})"


def _scrub(text: str, uri: str) -> str:
    """``text`` without the connection string's credentials (a message may quote the string)."""
    _, _, rest = uri.partition("://")
    userinfo = rest.split("/", 1)[0].rpartition("@")[0]
    if not userinfo:
        return text
    text = text.replace(uri, bsonic._core.redact_uri(uri))
    _, _, password = userinfo.partition(":")
    for secret in {userinfo, password, unquote(password)} - {""}:
        text = text.replace(secret, "***")
    return text


if __name__ == "__main__":
    sys.exit(main())
