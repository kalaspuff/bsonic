"""Database commands sent with ``database.command()``, which the in-memory MongoDB answers as a server does."""

from __future__ import annotations

from typing import Any

import pytest

import bsonic

CONCERNS: list[dict[str, Any]] = [{"w": "majority"}, {"w": 1}, {}]


@pytest.mark.parametrize("concern", CONCERNS, ids=["majority", "w1", "empty"])
async def test_a_write_concern_is_refused_on_a_command_that_does_not_write(
    database: bsonic.Database, client: bsonic.Client, concern: dict[str, Any]
) -> None:
    # MongoDB 7.0-9.0 refuse it (72) on every command that does not write, before they read its other
    # arguments: a missing collection, a bad filter, an unknown field.
    await database.command({"create": "items"})
    admin = client["admin"]
    commands: list[tuple[bsonic.Database, dict[str, Any]]] = [
        (database, {"ping": 1}),
        (database, {"buildInfo": 1}),
        (database, {"hello": 1}),
        (database, {"isMaster": 1}),
        (database, {"count": "items"}),
        (database, {"count": "missing"}),
        (database, {"count": "items", "query": {"$bad": 1}}),
        (database, {"distinct": "items", "key": "a"}),
        (database, {"listCollections": 1}),
        (database, {"listCollections": 1, "nameOnly": True}),
        (database, {"listIndexes": "items"}),
        (database, {"listIndexes": "missing"}),
        (database, {"dbStats": 1}),
        (admin, {"listDatabases": 1}),
        (database, {"buildinfo": 1}),
        (database, {"ismaster": 1}),
        (database, {"killCursors": "items", "cursors": [2**40]}),
        (database, {"getMore": 2**40, "collection": "items"}),
        (admin, {"endSessions": []}),
        (admin, {"killSessions": []}),
        (admin, {"killAllSessions": []}),
        (admin, {"configureFailPoint": "failCommand", "mode": "off"}),
    ]
    for target, command in commands:
        with pytest.raises(bsonic.CommandError) as refused:
            await target.command({**command, "writeConcern": concern})
        name = next(iter(command))
        assert (refused.value.code, refused.value.message) == (72, "Command does not support writeConcern"), name
        assert refused.value.code_name == "InvalidOptions", name


async def test_what_a_command_checks_before_its_write_concern_is_reported_first(
    database: bsonic.Database, topology: str
) -> None:
    if topology == "sharded":
        pytest.skip("a mongos refuses the write concern before anything else")
    with pytest.raises(bsonic.CommandError, match="may only be run against the admin database") as not_admin:
        await database.command({"listDatabases": 1, "writeConcern": {"w": 1}})
    assert not_admin.value.code == 13
    with pytest.raises(bsonic.CommandError, match="filter") as bad_filter:
        await database.command({"listCollections": 1, "filter": 5, "writeConcern": {"w": 1}})
    assert bad_filter.value.code == 14


async def test_a_write_concern_is_taken_by_the_commands_that_write(database: bsonic.Database) -> None:
    concern = {"writeConcern": {"w": "majority"}}
    await database.command({"create": "items", **concern})
    await database.command({"collMod": "items", **concern})
    assert (await database.command({"drop": "items", **concern}))["ok"] == 1
    await database.command({"create": "again", **concern})
    assert (await database.command({"count": "again"}))["n"] == 0
    await database.command({"dropDatabase": 1, **concern})
