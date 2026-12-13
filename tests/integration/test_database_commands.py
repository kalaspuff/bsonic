"""Database commands sent with ``database.command()``, which the in-memory MongoDB answers as a server does."""

from __future__ import annotations

import re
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


async def test_create_indexes_answers_as_a_server(database: bsonic.Database, topology: str) -> None:
    # The in-memory MongoDB refused the createIndexes command as unsupported (#552).
    if topology == "sharded":
        pytest.skip("a mongos answers with the replies of its shards")
    await database["items"].insert_one({"_id": 1})
    by_a = {"key": {"a": 1}, "name": "a_1"}
    quorum = {} if topology == "standalone" else {"commitQuorum": "votingMembers"}
    reply = await database.command({"createIndexes": "items", "indexes": [by_a]})
    assert {key: reply[key] for key in reply if not key.startswith("$") and key != "operationTime"} == {
        "numIndexesBefore": 1,
        "numIndexesAfter": 2,
        "createdCollectionAutomatically": False,
        **quorum,
        "ok": 1.0,
    }
    reply = await database.command({"createIndexes": "items", "indexes": [by_a]})
    assert (reply["numIndexesAfter"], reply["note"]) == (2, "all indexes already exist")
    assert "createdCollectionAutomatically" not in reply
    reply = await database.command({"createIndexes": "items", "indexes": [by_a, {"key": {"b": -1}, "name": "b_-1"}]})
    assert (reply["numIndexesAfter"], reply["note"], reply["createdCollectionAutomatically"]) == (
        3,
        "index already exists",
        False,
    )
    reply = await database.command({"createIndexes": "fresh", "indexes": [by_a]})
    assert (reply["numIndexesBefore"], reply["numIndexesAfter"], reply["createdCollectionAutomatically"]) == (
        1,
        2,
        True,
    )
    names = [index["name"] for index in await database["items"].list_indexes()]
    assert names == ["_id_", "a_1", "b_-1"]

    def spec(shown: str) -> str:
        return f"Error in specification {shown} :: caused by :: "

    refused: list[tuple[dict[str, Any], int, str]] = [
        ({"indexes": [{"key": {"c": 1}}]}, 9, spec("{ key: { c: 1 } }") + "The 'name' field is a required property"),
        ({"indexes": [{"name": "c"}]}, 9, spec('{ name: "c" }') + "The 'key' field is a required property"),
        ({"indexes": [{"key": {"c": 1}, "name": 5}]}, 14, "The field 'name' must be a string, but got int"),
        ({"indexes": [{"key": {}, "name": "e"}]}, 67, spec('{ key: {}, name: "e" }') + "Index keys cannot be empty."),
        (
            {"indexes": [{"key": {"c": 1}, "name": "c_1", "bogus": 1}]},
            197,
            "The field 'bogus' is not valid for an index specification.",
        ),
        (
            {"indexes": [{"key": {"c": 1}, "name": "c_1"}, {"key": {"d": "nope"}, "name": "d"}]},
            67,
            "Unknown index plugin 'nope'",
        ),
        ({"indexes": []}, 2, "Must specify at least one index to create"),
        ({}, 40414, "BSON field 'createIndexes.indexes' is missing but a required field"),
        ({"indexes": 5}, 14, "BSON field 'createIndexes.indexes' is the wrong type 'int', expected type 'array'"),
        ({"indexes": [5]}, 14, "BSON field 'createIndexes.indexes.0' is the wrong type 'int', expected type 'object'"),
        ({"indexes": [by_a], "bogus": 1}, 40415, "BSON field 'createIndexes.bogus' is an unknown field."),
    ]
    for fields, code, message in refused:
        with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
            await database.command({"createIndexes": "items", **fields})
        assert caught.value.code == code, fields
    if topology == "standalone":
        with pytest.raises(bsonic.CommandError, match="Standalones can't specify commitQuorum"):
            await database.command({"createIndexes": "items", "indexes": [by_a], "commitQuorum": "majority"})
    # None of the refused indexes was made (c_1 neither, with the plugin of d refused).
    names = [index["name"] for index in await database["items"].list_indexes()]
    assert names == ["_id_", "a_1", "b_-1"]


async def test_create_refuses_an_option_no_server_knows(database: bsonic.Database) -> None:
    # #583: the in-memory MongoDB refused it as an option it does not implement; servers refuse it
    # as they parse the command, before the name of the collection and the options after it.
    refused: list[tuple[dict[str, Any], str]] = [
        ({"create": "items", "bogus": 1}, "bogus"),
        ({"create": "items", "comment": "made", "Capped": True}, "Capped"),
        ({"create": 1, "bogus": 1}, "bogus"),
        ({"create": "items", "zap": 1, "capped": "no"}, "zap"),
        ({"create": "items", "viewOn": "other", "pipeline": [], "bogus": 1}, "bogus"),
        ({"create": "items", "writeConcern": {"w": 1}, "expireAfterSeconds": 5, "bogus": 1}, "bogus"),
    ]
    for command, key in refused:
        with pytest.raises(
            bsonic.CommandError, match=re.escape(f"BSON field 'create.{key}' is an unknown field.")
        ) as caught:
            await database.command(command)
        assert (caught.value.code, caught.value.code_name) == (40415, "IDLUnknownField"), command
    assert await database.list_collection_names() == []


async def test_an_aggregation_checks_the_names_of_its_stages_before_it_refuses_one(database: bsonic.Database) -> None:
    # #583: the in-memory MongoDB refused the first stage it does not run before it saw the
    # unknown one, which a server refuses first (40324), as it does a stage of the wrong type.
    items = database["items"]
    await items.insert_one({"_id": 1})
    refused: list[tuple[list[dict[str, Any]], int, str]] = [
        ([{"$out": "o"}, {"$nope": {}}], 40324, "Unrecognized pipeline stage name: '$nope'"),
        ([{"$merge": {"into": "o"}}, {"$nope": {}}], 40324, "Unrecognized pipeline stage name: '$nope'"),
        ([{"$sample": {"size": 1}}, {"$nope": {}}], 40324, "Unrecognized pipeline stage name: '$nope'"),
        ([{"$out": 5}, {"$nope": {}}], 16990, "$out only supports a string or object argument, but found int"),
        ([{"$merge": 5}, {"$nope": {}}], 14, "$merge requires a string or object argument, but found int"),
    ]
    for pipeline, code, message in refused:
        with pytest.raises(bsonic.CommandError, match=re.escape(message)) as caught:
            await items.aggregate(pipeline).to_list()
        assert caught.value.code == code, pipeline
    assert await database.list_collection_names() == ["items"]
