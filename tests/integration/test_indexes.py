"""Indexes, and the duplicate key errors of unique ones."""

from __future__ import annotations

from datetime import timedelta

import pytest

import bsonic
from bsonic import Index


async def test_create_index_returns_its_name_and_is_idempotent(collection: bsonic.Collection) -> None:
    assert await collection.create_index("email", unique=True) == "email_1"
    assert await collection.create_index("email", unique=True) == "email_1"
    assert await collection.create_index([("last", 1), ("first", -1)]) == "last_1_first_-1"
    assert await collection.create_index({"location": "2dsphere"}, name="where") == "where"
    names = [index["name"] for index in await collection.list_indexes()]
    assert names == ["_id_", "email_1", "last_1_first_-1", "where"]


async def test_index_options_reach_the_server(collection: bsonic.Collection) -> None:
    names = await collection.create_indexes(
        [
            Index("created_at", expire_after=timedelta(days=1)),
            Index("code", unique=True, sparse=True),
            Index("status", partial_filter={"status": {"$exists": True}}, hidden=True),
            Index("title", collation={"locale": "en", "strength": 2}),
        ]
    )
    assert names == ["created_at_1", "code_1", "status_1", "title_1"]
    indexes = {index["name"]: index for index in await collection.list_indexes()}
    assert indexes["created_at_1"]["expireAfterSeconds"] == 86400
    assert indexes["code_1"]["unique"] is True
    assert indexes["code_1"]["sparse"] is True
    assert indexes["status_1"]["partialFilterExpression"] == {"status": {"$exists": True}}
    assert indexes["status_1"]["hidden"] is True
    assert indexes["title_1"]["collation"]["locale"] == "en"


async def test_conflicting_indexes_are_refused(collection: bsonic.Collection) -> None:
    await collection.create_index("email")
    with pytest.raises(bsonic.CommandError) as caught:
        await collection.create_index("email", unique=True)
    assert caught.value.code in (85, 86)  # IndexOptionsConflict, IndexKeySpecsConflict


async def test_drop_index(collection: bsonic.Collection) -> None:
    await collection.create_index("email")
    await collection.drop_index("email_1")
    assert [index["name"] for index in await collection.list_indexes()] == ["_id_"]
    with pytest.raises(bsonic.CommandError) as caught:
        await collection.drop_index("_id_")
    assert caught.value.code == 72  # InvalidOptions: the _id index cannot be dropped
    with pytest.raises(bsonic.ValidationError, match=r"\*"):
        await collection.drop_index("*")


async def test_the_indexes_of_a_missing_collection_are_none(database: bsonic.Database) -> None:
    assert await database["missing"].list_indexes() == []


async def test_duplicate_keys_name_the_index_but_not_the_value(collection: bsonic.Collection) -> None:
    await collection.create_index("email", unique=True)
    await collection.insert_one({"email": "ada@example.com"})
    with pytest.raises(bsonic.DuplicateKeyError) as caught:
        await collection.insert_one({"email": "ada@example.com"})
    error = caught.value
    assert error.index_name == "email_1"
    assert error.code == 11000
    assert error.operation == "insert_one"
    assert not error.retryable
    assert "email_1" in str(error)
    assert "ada@example.com" not in str(error)


async def test_duplicate_keys_of_updates_carry_the_key(collection: bsonic.Collection) -> None:
    await collection.create_index("email", unique=True)
    await collection.insert_many([{"_id": 1, "email": "ada@example.com"}, {"_id": 2, "email": "grace@example.com"}])
    with pytest.raises(bsonic.DuplicateKeyError) as caught:
        await collection.update_one({"_id": 2}, {"$set": {"email": "ada@example.com"}})
    assert caught.value.key_pattern == {"email": 1}
    assert caught.value.key_value == {"email": "ada@example.com"}
    assert "ada@example.com" not in str(caught.value)


async def test_insert_many_reports_what_was_inserted(collection: bsonic.Collection) -> None:
    await collection.insert_one({"_id": 2})
    with pytest.raises(bsonic.BulkWriteError) as ordered:
        await collection.insert_many([{"_id": 1}, {"_id": 2}, {"_id": 3}])
    assert ordered.value.inserted == (0,)
    assert [error.index for error in ordered.value.write_errors] == [1]
    assert isinstance(ordered.value.write_errors[0], bsonic.DuplicateKeyError)
    with pytest.raises(bsonic.BulkWriteError) as unordered:
        await collection.insert_many([{"_id": 2}, {"_id": 4}, {"_id": 1}], ordered=False)
    assert unordered.value.inserted == (1,)
    assert sorted(error.index for error in unordered.value.write_errors if error.index is not None) == [0, 2]
    assert await collection.count_documents() == 3
