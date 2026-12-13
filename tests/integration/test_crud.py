"""Reads and writes of documents against a real deployment."""

from __future__ import annotations

import re
import struct
from datetime import UTC, datetime
from typing import Any

import pytest

import bsonic
from bsonic import ObjectId


async def test_insert_one_generates_an_id_without_changing_the_document(collection: bsonic.Collection) -> None:
    document = {"name": "Ada"}
    result = await collection.insert_one(document)
    assert isinstance(result.inserted_id, ObjectId)
    assert document == {"name": "Ada"}
    assert await collection.find_one({"_id": result.inserted_id}) == {"_id": result.inserted_id, "name": "Ada"}


async def test_insert_one_keeps_a_given_id(collection: bsonic.Collection) -> None:
    result = await collection.insert_one({"_id": "ada", "name": "Ada"})
    assert result.inserted_id == "ada"
    stored = await collection.find_one({"_id": "ada"})
    assert stored == {"_id": "ada", "name": "Ada"}
    assert list(stored or {}) == ["_id", "name"]


async def test_insert_many_returns_the_ids_in_order(collection: bsonic.Collection) -> None:
    documents: list[dict[str, Any]] = [{"n": n} for n in range(5)]
    documents[2]["_id"] = "given"
    result = await collection.insert_many(documents)
    assert len(result.inserted_ids) == 5
    assert result.inserted_ids[2] == "given"
    assert all(isinstance(inserted, ObjectId) for index, inserted in enumerate(result.inserted_ids) if index != 2)
    assert "_id" not in documents[0]
    stored = await collection.find({}, sort={"n": 1}).to_list()
    assert [document["_id"] for document in stored] == list(result.inserted_ids)


async def test_insert_many_takes_any_iterable_but_not_one_document(collection: bsonic.Collection) -> None:
    result = await collection.insert_many({"n": n} for n in range(3))
    assert len(result.inserted_ids) == 3
    with pytest.raises(TypeError, match="use insert_one"):
        await collection.insert_many({"n": 1})  # type: ignore[arg-type]
    with pytest.raises(bsonic.ValidationError, match="at least one document"):
        await collection.insert_many([])


class _Order(bsonic.Model, collection="orders"):
    customer: bsonic.Attr[str]
    total: bsonic.Attr[int]


async def test_raw_calls_given_typed_conditions_say_what_to_write_instead(collection: bsonic.Collection) -> None:
    # A port moves to typed conditions one call at a time, and hands them to raw calls (#626): the
    # refusal says what they are, and what a raw call takes instead, never bsonic's internal classes.
    await collection.insert_one({"_id": 1, "customer": "ada", "total": 3})
    condition = (_Order.total > 1) & (_Order.customer == "ada")
    # Any: raw calls are typed to take dicts, and an application that type-checks loosely passes these anyway.
    typed: Any = condition
    one: Any = _Order.total > 1
    told = r"got a bsonic condition: a raw collection takes its MongoDB filter, condition\.to_filter\(\); or read and"
    for call in (
        lambda: collection.count_documents(typed),
        lambda: collection.count_documents(one),
        lambda: collection.find_one(typed),
        lambda: collection.find(typed).to_list(),
        lambda: collection.distinct("total", typed),
        lambda: collection.update_one(typed, {"$set": {"total": 1}}),
        lambda: collection.delete_many(typed),
        lambda: collection.find_one_and_update(typed, {"$set": {"total": 1}}),
        lambda: collection.aggregate([typed]).to_list(),
    ):
        with pytest.raises(bsonic.InvalidDocumentError, match=told) as refused:
            await call()
        assert "_And" not in str(refused.value)
        assert "_Field" not in str(refused.value)
    with pytest.raises(bsonic.InvalidDocumentError, match=r"\$match: cannot store a bsonic condition as BSON: a raw"):
        await collection.aggregate([{"$match": typed}]).to_list()
    # What the message says works, and finds the document.
    assert await collection.count_documents(condition.to_filter()) == 1
    action: Any = _Order.total.set(2)
    with pytest.raises(TypeError, match=r"got a bsonic update action: update through the model, Model\.find"):
        await collection.update_one({}, action)
    with pytest.raises(bsonic.InvalidDocumentError, match=r"update\[0\]: .* got a bsonic update action"):
        await collection.update_many({}, [action])
    advice = re.escape(
        ': sort through the model, Model.find(client).sort(key); or give a raw collection a dict ({"field": -1})'
    )
    keys: list[tuple[Any, str]] = [
        (_Order.total.desc(), "a bsonic sort key"),
        (_Order.total, "a bsonic path"),
        ([_Order.total.desc(), _Order.customer.asc()], "a bsonic sort key in a list"),
        ([("customer", 1), _Order.total], "a bsonic path in a list"),
        ((_Order.total,), "a bsonic path in a list"),
    ]
    for key, got in keys:
        with pytest.raises(
            TypeError, match=rf"^sort must be a mapping or a sequence of \(field, value\) pairs, got {got}{advice}$"
        ):
            await collection.find({}, sort=key).to_list()
        with pytest.raises(TypeError, match=rf"^sort\(\) takes .*, got {got}{advice}$"):
            collection.find({}).sort(key)
    assert await collection.count_documents({}) == 1


async def test_find_one_returns_none_when_nothing_matches(collection: bsonic.Collection) -> None:
    assert await collection.find_one({"missing": True}) is None
    assert await collection.find_one() is None


async def test_find_one_with_sort_skip_and_projection(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n, "name": f"user {n}", "secret": n} for n in range(10)])
    found = await collection.find_one({"n": {"$gte": 3}}, sort=[("n", -1)], skip=2, projection={"_id": 0, "n": 1})
    assert found == {"n": 7}
    named = await collection.find_one({"n": 1}, projection=["name"])
    assert named is not None
    assert set(named) == {"_id", "name"}
    # As PyMongo's: the projection is the second positional argument.
    assert await collection.find_one({"n": 7}, {"_id": 0, "n": 1}) == {"n": 7}
    assert [set(document) for document in await collection.find({"n": 7}, ["name"]).to_list()] == [{"_id", "name"}]
    # No fields listed: only `_id` (not the whole documents, as an empty mapping would mean).
    assert [set(document) for document in await collection.find({"n": {"$lt": 2}}, projection=[]).to_list()] == [
        {"_id"},
        {"_id"},
    ]


async def test_update_one_and_update_many(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n, "group": n % 2} for n in range(6)])
    one = await collection.update_one({"group": 0}, {"$set": {"seen": True}})
    assert (one.matched_count, one.modified_count, one.upserted_id) == (1, 1, None)
    many = await collection.update_many({"group": 1}, {"$inc": {"n": 100}})
    assert (many.matched_count, many.modified_count) == (3, 3)
    unchanged = await collection.update_many({"group": 1}, {"$set": {"group": 1}})
    assert (unchanged.matched_count, unchanged.modified_count) == (3, 0)
    assert await collection.count_documents({"n": {"$gte": 100}}) == 3
    assert await collection.count_documents({"seen": True}) == 1


async def test_upserts_return_the_new_id(collection: bsonic.Collection) -> None:
    result = await collection.update_one({"email": "ada@example.com"}, {"$set": {"name": "Ada"}}, upsert=True)
    assert (result.matched_count, result.modified_count) == (0, 0)
    assert isinstance(result.upserted_id, ObjectId)
    stored = await collection.find_one({"_id": result.upserted_id})
    assert stored == {"_id": result.upserted_id, "email": "ada@example.com", "name": "Ada"}
    replaced = await collection.replace_one({"_id": "grace"}, {"name": "Grace"}, upsert=True)
    assert replaced.upserted_id == "grace"


async def test_pipeline_updates(collection: bsonic.Collection) -> None:
    await collection.insert_one({"_id": 1, "first": "Ada", "last": "Lovelace"})
    await collection.update_one({"_id": 1}, [{"$set": {"full": {"$concat": ["$first", " ", "$last"]}}}])
    assert await collection.find_one({"_id": 1}, projection={"full": 1}) == {"_id": 1, "full": "Ada Lovelace"}


async def test_array_filters(collection: bsonic.Collection) -> None:
    await collection.insert_one({"_id": 1, "scores": [50, 90, 70]})
    await collection.update_one({"_id": 1}, {"$set": {"scores.$[low]": 0}}, array_filters=[{"low": {"$lt": 60}}])
    assert await collection.find_one({"_id": 1}) == {"_id": 1, "scores": [0, 90, 70]}


async def test_updates_must_be_operators_and_replacements_must_not(collection: bsonic.Collection) -> None:
    await collection.insert_one({"_id": 1, "role": "user"})
    with pytest.raises(bsonic.ValidationError, match="only update operators"):
        await collection.update_one({"_id": 1}, {"role": "admin"})
    with pytest.raises(bsonic.ValidationError, match="update operators"):
        await collection.update_many({"_id": 1}, {"$set": {"a": 1}, "role": "admin"})
    with pytest.raises(bsonic.ValidationError, match="replace"):
        await collection.replace_one({"_id": 1}, {"$set": {"role": "admin"}})
    with pytest.raises(bsonic.ValidationError, match="at least one"):
        await collection.update_one({"_id": 1}, {})
    assert await collection.find_one({"_id": 1}) == {"_id": 1, "role": "user"}


async def test_replace_one_keeps_the_id(collection: bsonic.Collection) -> None:
    inserted = await collection.insert_one({"name": "Ada", "old": True})
    result = await collection.replace_one({"name": "Ada"}, {"name": "Ada", "new": True})
    assert (result.matched_count, result.modified_count) == (1, 1)
    assert await collection.find_one({}) == {"_id": inserted.inserted_id, "name": "Ada", "new": True}


async def test_find_one_and_update_returns_the_document_before_or_after(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"_id": 1, "state": "queued", "n": 1}, {"_id": 2, "state": "queued", "n": 2}])
    before = await collection.find_one_and_update(
        {"state": {"$eq": "queued"}}, {"$set": {"state": "running"}}, sort={"n": -1}
    )
    assert before == {"_id": 2, "state": "queued", "n": 2}
    after = await collection.find_one_and_update(
        {"state": {"$eq": "queued"}}, {"$inc": {"n": 10}}, return_document="after", projection={"n": 1}
    )
    assert after == {"_id": 1, "n": 11}
    # As PyMongo's: the projection is the third positional argument (the second of find_one_and_delete()).
    positional = await collection.find_one_and_update({"_id": {"$eq": 1}}, {"$inc": {"n": 1}}, {"state": 1})
    assert positional == {"_id": 1, "state": "queued"}
    replaced = await collection.find_one_and_replace({"_id": {"$eq": 1}}, {"state": "done"}, {"n": 1})
    assert replaced == {"_id": 1, "n": 12}
    assert await collection.find_one_and_update({"state": {"$eq": "gone"}}, {"$set": {"n": 0}}) is None
    upserted = await collection.find_one_and_update(
        {"_id": {"$eq": 3}}, {"$set": {"state": "new"}}, upsert=True, return_document="after"
    )
    assert upserted == {"_id": 3, "state": "new"}
    await collection.insert_one({"_id": 4, "lines": [{"sku": "x", "qty": 1}, {"sku": "y", "qty": 1}]})
    lines = await collection.find_one_and_update(
        {"_id": {"$eq": 4}},
        {"$inc": {"lines.$[line].qty": 5}},
        array_filters=[{"line.sku": {"$eq": "y"}}],
        return_document="after",
    )
    assert lines is not None
    assert lines["lines"] == [{"sku": "x", "qty": 1}, {"sku": "y", "qty": 6}]
    with pytest.raises(bsonic.ValidationError, match="update operators"):
        await collection.find_one_and_update({}, {"n": 1})
    with pytest.raises(ValueError, match='return_document must be "before" or "after"'):
        await collection.find_one_and_update({}, {"$set": {"n": 1}}, return_document="later")  # type: ignore[arg-type]


async def test_find_one_and_replace_and_find_one_and_delete(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"_id": 1, "n": 1}, {"_id": 2, "n": 2}])
    replaced = await collection.find_one_and_replace(
        {"n": {"$gte": 1}}, {"n": 5}, sort={"n": 1}, return_document="after"
    )
    assert replaced == {"_id": 1, "n": 5}
    with pytest.raises(bsonic.ValidationError):
        await collection.find_one_and_replace({}, {"$set": {"n": 1}})
    deleted = await collection.find_one_and_delete({}, sort={"n": -1})
    assert deleted == {"_id": 1, "n": 5}
    assert await collection.find_one_and_delete({"_id": {"$eq": 1}}) is None
    assert await collection.count_documents({}) == 1
    assert await collection.find_one_and_delete({"_id": {"$eq": 2}}, {"_id": 1}) == {"_id": 2}  # positional


async def test_delete_one_and_delete_many(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n} for n in range(5)])
    assert (await collection.delete_one({"n": {"$gte": 3}})).deleted_count == 1
    assert (await collection.delete_many({"n": {"$lt": 2}})).deleted_count == 2
    assert (await collection.delete_many({"n": 99})).deleted_count == 0
    assert await collection.count_documents() == 2
    assert (await collection.delete_many({})).deleted_count == 2


async def test_reads_and_writes_stop_at_the_documents_they_need(collection: bsonic.Collection) -> None:
    # The server stops reading once it has the documents a write of one or a limit needs: a
    # filter that fails on a later document ($size of a string) never runs on it.
    await collection.insert_many([{"_id": 1, "a": [1]}, {"_id": 2, "a": "x"}])
    sized = {"$expr": {"$gt": [{"$size": "$a"}, 0]}}
    assert (await collection.update_one(sized, {"$set": {"b": 1}})).modified_count == 1
    assert await collection.find_one_and_update(sized, {"$inc": {"b": 1}}, return_document="after") == {
        "_id": 1,
        "a": [1],
        "b": 2,
    }
    assert await collection.find(sized, limit=1).to_list() == [{"_id": 1, "a": [1], "b": 2}]
    assert await collection.find_one(sized) == {"_id": 1, "a": [1], "b": 2}
    assert await collection.count_documents(sized, limit=1) == 1
    # Writes of every document, and reads past the limit, run it on the other one.
    for reading in (collection.update_many(sized, {"$set": {"c": 1}}), collection.find(sized, limit=2).to_list()):
        with pytest.raises(bsonic.ServerError) as raised:
            await reading
        assert raised.value.code == 17124
    assert (await collection.delete_one(sized)).deleted_count == 1
    assert await collection.find({}).to_list() == [{"_id": 2, "a": "x"}]


async def test_writes_by_an_id_equality_apply_the_rest_of_the_filter_to_that_document(
    collection: bsonic.Collection,
) -> None:
    # The filter of every model write by id: `$eq` on `_id`, with a version or a condition beside it.
    documents = [{"_id": n, "version": 1, "tag": "a"} for n in range(50)]
    await collection.insert_many(documents)
    other = {"_id": {"$eq": 7}, "version": 2}
    assert (await collection.update_one(other, {"$set": {"tag": "b"}})).matched_count == 0
    assert (await collection.delete_one(other)).deleted_count == 0
    assert (await collection.update_one({"_id": {"$eq": 7}, "version": 1}, {"$set": {"tag": "b"}})).modified_count == 1
    assert (await collection.find_one({"_id": 7}) or {})["tag"] == "b"
    # An equal number of another type is the same id; a missing id matches nothing.
    assert (await collection.update_one({"_id": {"$eq": 8.0}}, {"$set": {"tag": "c"}})).modified_count == 1
    assert (await collection.update_one({"_id": {"$eq": 99}}, {"$set": {"tag": "c"}})).matched_count == 0
    deleted = await collection.find_one_and_delete({"_id": {"$eq": 9}, "tag": "a"})
    assert deleted == {"_id": 9, "version": 1, "tag": "a"}
    assert await collection.find_one_and_delete({"_id": {"$eq": 9}, "tag": "a"}) is None
    assert await collection.count_documents({}) == 49
    assert await collection.count_documents({"tag": "c"}) == 1


async def test_count_documents_with_skip_and_limit(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n} for n in range(10)])
    assert await collection.count_documents() == 10
    assert await collection.count_documents({"n": {"$gte": 5}}) == 5
    assert await collection.count_documents({}, skip=3, limit=4) == 4
    assert await collection.count_documents({}, skip=8) == 2
    assert await collection.count_documents({}, limit=0) == 10


async def test_distinct(client: bsonic.Client, collection: bsonic.Collection) -> None:
    assert await collection.distinct("city") == []  # no collection yet
    await collection.insert_many(
        [
            {"_id": 1, "city": "Oslo", "tags": ["b", "a"], "n": 1},
            {"_id": 2, "city": "Lund", "tags": ["a"], "n": 1.0},
            {"_id": 3, "city": None, "tags": [], "n": 2},
            {"_id": 4, "tags": [["nested"]], "n": 2},
            {"_id": 5, "city": "Oslo", "address": [{"zip": "1"}, {"zip": ["2", "1"]}]},
        ]
    )
    # A missing field gives nothing, null is a value, and values come in MongoDB's order.
    assert await collection.distinct("city") == [None, "Lund", "Oslo"]
    # An array gives its elements, and an array in an array stays one value.
    assert await collection.distinct("tags") == ["a", "b", ["nested"]]
    assert await collection.distinct("address.zip") == ["1", "2"]
    # Equal numbers count once: the first one read.
    assert await collection.distinct("n") == [1, 2]
    assert await collection.distinct("city", {"_id": {"$gte": 2}}, comment="distinct") == [None, "Lund", "Oslo"]
    assert await collection.distinct("city", {"_id": {"$in": [1, 5]}}, max_time=5) == ["Oslo"]
    with pytest.raises(TypeError, match="takes the dotted path of a field"):
        await collection.distinct(1)  # type: ignore[arg-type]
    if await client.server_version() < (9, 0):  # 9.0 reads an empty key as a field named ""
        with pytest.raises(bsonic.CommandError) as refused:
            await collection.distinct("")
        assert refused.value.code == 40352
    with pytest.raises(bsonic.CommandError) as refused:
        await collection.distinct("city", {"city": {"$bogus": 1}})
    assert refused.value.code == 2
    # A hint, from MongoDB 7.1.
    if await client.server_version() >= (7, 1):
        assert await collection.distinct("city", {}, hint="_id_") == [None, "Lund", "Oslo"]
    else:
        with pytest.raises(bsonic.CommandError) as refused:
            await collection.distinct("city", {}, hint="_id_")
        assert refused.value.code == 40415
    # The command, as database.command() sends it.
    reply = await collection.database.command({"distinct": collection.name, "key": "city", "query": {"_id": 2}})
    assert reply["values"] == ["Lund"]


async def test_aggregate(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"country": country, "n": n} for n, country in enumerate("ABABA")])
    pipeline = [{"$group": {"_id": "$country", "users": {"$sum": 1}}}, {"$sort": {"_id": 1}}]
    assert await collection.aggregate(pipeline).to_list() == [{"_id": "A", "users": 3}, {"_id": "B", "users": 2}]
    above = collection.aggregate(
        [{"$match": {"$expr": {"$gte": ["$n", 3]}}}, {"$project": {"_id": 0, "n": 1}}, {"$sort": {"n": 1}}]
    )
    assert await above.to_list() == [{"n": 3}, {"n": 4}]


async def test_aggregate_let(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"n": n} for n in range(5)])
    limited = collection.aggregate(
        [{"$match": {"$expr": {"$gte": ["$n", "$$minimum"]}}}, {"$project": {"_id": 0, "n": 1}}, {"$sort": {"n": 1}}],
        let={"minimum": 3},
    )
    assert await limited.to_list() == [{"n": 3}, {"n": 4}]
    # Each variable is an expression, evaluated once before any document is read, which may read
    # the variables before it; the stages read paths into them.
    grouped = collection.aggregate(
        [{"$group": {"_id": "$$key.name", "total": {"$sum": {"$add": ["$n", "$$step"]}}}}],
        let={"key": {"name": "all"}, "base": 10, "step": {"$multiply": ["$$base", 2]}},
    )
    assert await grouped.to_list() == [{"_id": "all", "total": 110}]


async def test_aggregate_let_errors_are_the_servers(collection: bsonic.Collection) -> None:
    await collection.insert_one({"n": 1})
    with pytest.raises(bsonic.ServerError, match="Use of undefined variable: nope") as undefined:
        await collection.aggregate([{"$project": {"v": "$$nope"}}], let={"other": 1}).to_list()
    assert undefined.value.code == 17276
    with pytest.raises(bsonic.ServerError, match="Command let Expression tried to access a field") as field:
        await collection.aggregate([], let={"v": "$n"}).to_list()
    assert field.value.code == 4890500
    with pytest.raises(bsonic.ServerError, match="'Upper' starts with an invalid character") as name:
        await collection.aggregate([], let={"Upper": 1}).to_list()
    assert name.value.code == 9
    # An error of a variable comes before any document is read, even of an empty collection.
    with pytest.raises(bsonic.ServerError, match=r"can't \$divide by zero"):
        await collection.database["empty"].aggregate([], let={"v": {"$divide": [1, 0]}}).to_list()


async def test_aggregate_let_reads_now(collection: bsonic.Collection, topology: str) -> None:
    await collection.insert_one({"n": 1})
    version = await collection.database.client.server_version()
    pipeline = [{"$project": {"_id": 0, "same": {"$eq": ["$$started", "$$NOW"]}}}]
    if version.major == 7 and topology != "sharded":
        # The command's time, the one its stages read.
        assert await collection.aggregate(pipeline, let={"started": "$$NOW"}).to_list() == [{"same": True}]
    else:
        # MongoDB 8.0 evaluates the variables before it sets the time, and so does a 7.0 mongos.
        with pytest.raises(bsonic.ServerError, match=r"Builtin variable '\$\$NOW' is not available"):
            await collection.aggregate(pipeline, let={"started": "$$NOW"}).to_list()


async def test_pipelines_must_be_stages(collection: bsonic.Collection) -> None:
    with pytest.raises(bsonic.ValidationError, match="stage"):
        await collection.aggregate([{"country": "A"}]).to_list()
    with pytest.raises(bsonic.ValidationError, match="stage"):
        await collection.aggregate([{"$match": {}, "$sort": {"a": 1}}]).to_list()


async def test_untrusted_values_wrapped_in_eq_match_literally(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"name": "Ada", "password": "x"}, {"name": {"$ne": None}}])
    untrusted: Any = {"$ne": None}  # say, from a JSON request body
    matches = await collection.find({"name": {"$eq": untrusted}}, projection={"_id": 0}).to_list()
    assert matches == [{"name": {"$ne": None}}]
    literal = await collection.aggregate(
        [{"$match": {"name": "Ada"}}, {"$project": {"_id": 0, "value": {"$literal": "$password"}}}]
    ).to_list()
    assert literal == [{"value": "$password"}]


@pytest.mark.server("collations other than the simple one")
async def test_collations(collection: bsonic.Collection) -> None:
    await collection.insert_many([{"name": "ada"}, {"name": "Ada"}, {"name": "grace"}])
    collation = {"locale": "en", "strength": 2}
    assert await collection.count_documents({"name": "ADA"}, collation=collation) == 2


@pytest.mark.server("the in-memory MongoDB has no query planner to explain")
async def test_explain_shows_the_plan_of_a_find(collection: bsonic.Collection) -> None:
    await collection.create_index("name")
    await collection.insert_many([{"name": "ada"}, {"name": "Ada"}, {"name": "grace"}])
    plan = await collection.explain({"name": "ada"}, hint="name_1", sort={"name": 1}, limit=5, comment="tests")
    assert plan["queryPlanner"]["winningPlan"]  # the plan, without running the query
    assert "executionStats" not in plan
    stats = await collection.explain({"name": "ada"}, hint="name_1", verbosity="executionStats")
    assert stats["executionStats"]["nReturned"] == 1
    assert stats["executionStats"]["totalKeysExamined"] == 1
    with pytest.raises(bsonic.CommandError):
        await collection.explain({}, hint="missing_1")
    with pytest.raises(ValueError, match="verbosity"):
        await collection.explain({}, verbosity="nothing")  # type: ignore[arg-type]


async def test_hints_and_comments(collection: bsonic.Collection) -> None:
    await collection.create_index("name")
    await collection.insert_many([{"name": "ada"}, {"name": "Ada"}, {"name": "grace"}])
    assert await collection.count_documents({"name": "ada"}, collation={"locale": "simple"}) == 1
    found = await collection.find({"name": {"$gte": ""}}, hint="name_1", comment="tests", sort={"name": 1}).to_list()
    assert [document["name"] for document in found] == ["Ada", "ada", "grace"]
    assert await collection.find_one({"name": "ada"}, hint=[("name", 1)]) is not None
    with pytest.raises(bsonic.CommandError) as caught:
        await collection.find({}, hint="missing_1").to_list()
    assert caught.value.code is not None


async def test_commands_and_database_listings(client: bsonic.Client, database: bsonic.Database) -> None:
    await database["first"].insert_one({})
    await database["second"].insert_one({})
    assert sorted(await database.list_collection_names()) == ["first", "second"]
    assert database.name in await client.list_database_names()
    reply = await database.command({"count": "first"})
    assert (reply["n"], reply["ok"]) == (1, 1.0)
    build = await client["admin"].command({"buildInfo": 1})
    assert build["version"].count(".") == 2
    with pytest.raises(bsonic.CommandError) as caught:
        await database.command({"noSuchCommand": 1})
    assert caught.value.code == 59
    assert caught.value.code_name == "CommandNotFound"
    with pytest.raises(bsonic.ValidationError, match="empty"):
        await database.command({})
    await database["first"].drop()
    assert await database.list_collection_names() == ["second"]
    await client.drop_database(database.name)
    assert database.name not in await client.list_database_names()


async def test_datetimes_round_trip_through_the_server(collection: bsonic.Collection) -> None:
    moment = datetime(2026, 12, 3, 10, 30, 0, 123_000, tzinfo=UTC)
    await collection.insert_one({"_id": 1, "at": moment})
    assert await collection.find_one({"at": {"$gte": moment}}) == {"_id": 1, "at": moment}


def _nested(levels: int, id_value: int) -> bsonic.RawDocument:
    """``{_id: id_value, x: {a: ... {z: 1}}}`` with ``levels`` documents below ``x``, built as BSON
    (bsonic's encoder refuses documents nested past 100 levels)."""
    inner = struct.pack("<i", 12) + b"\x10z\x00" + struct.pack("<i", 1) + b"\x00"
    for _ in range(levels):
        inner = struct.pack("<i", len(inner) + 8) + b"\x03a\x00" + inner + b"\x00"
    body = b"\x10_id\x00" + struct.pack("<i", id_value) + b"\x03x\x00" + inner
    return bsonic.RawDocument(struct.pack("<i", len(body) + 5) + body + b"\x00")


async def test_inserts_of_documents_nested_too_deep_are_refused(collection: bsonic.Collection) -> None:
    # Elements at most 180 levels deep are stored; deeper, the insert is a write error.
    await collection.insert_one(_nested(178, 1))
    with pytest.raises(bsonic.WriteError, match="exceeds 180 levels of nesting") as refused:
        await collection.insert_one(_nested(179, 2))
    assert refused.value.code == 15
    with pytest.raises(bsonic.BulkWriteError) as partly:
        await collection.insert_many([_nested(1, 3), _nested(179, 4), _nested(1, 5)], ordered=False)
    assert [error.index for error in partly.value.write_errors] == [1]
    # Past 200 levels below the document (what a server refuses as a whole command), a raw
    # document is refused as it is made, before anything is sent.
    for levels in (200, 5_000):
        with pytest.raises(bsonic.InvalidDocumentError, match="nest more than 200 levels"):
            _nested(levels, 6)
    assert await collection.distinct("_id") == [1, 3, 5]
    assert len(await collection.find({}, sort={"x": 1}).to_list()) == 3


def _raw(*elements: bytes) -> bsonic.RawDocument:
    """A raw document of ``elements``, each its type, its name, a 0 and its value, as bytes."""
    body = b"".join(elements)
    return bsonic.RawDocument(struct.pack("<i", len(body) + 5) + body + b"\x00")


def _string(name: bytes, value: bytes) -> bytes:
    return b"\x02" + name + b"\x00" + struct.pack("<i", len(value) + 1) + value + b"\x00"


def _int(name: bytes, value: int) -> bytes:
    return b"\x10" + name + b"\x00" + struct.pack("<i", value)


def _embedded(name: bytes, document: bsonic.RawDocument) -> bytes:
    return b"\x03" + name + b"\x00" + bytes(document)


async def test_strings_and_field_names_that_are_not_valid_utf8_read_as_servers_read_them_or_are_refused(
    collection: bsonic.Collection, backend: str
) -> None:
    # A server stores them as they are and reads such a string as a string of its bytes; the
    # in-memory MongoDB, which reads strings and names as UTF-8, refuses them rather than read
    # them as missing (#582).
    invalid = b"\xff\xfe"
    documents = [
        _raw(_int(b"_id", 1), _string(b"s", invalid)),
        _raw(_int(b"_id", 2), _embedded(b"e", _raw(_string(b"s", invalid)))),
        _raw(_int(b"_id", 3), _int(invalid, 1)),
    ]
    if backend == "memory":
        for document in documents:
            with pytest.raises(bsonic.UnsupportedFeatureError, match="not valid UTF-8"):
                await collection.insert_one(document)
        with pytest.raises(bsonic.UnsupportedFeatureError, match=r"a string that is not valid UTF-8 \(in `e\.s`\)"):
            await collection.insert_many([{"_id": 4}, documents[1]])
        await collection.insert_one({"_id": 1, "s": "x"})
        # Nor as a value of an update, a replacement or a filter, which would compare as missing.
        with pytest.raises(bsonic.UnsupportedFeatureError, match="not valid UTF-8"):
            await collection.update_one({"_id": 1}, {"$set": {"e": _raw(_string(b"s", invalid))}})
        with pytest.raises(bsonic.UnsupportedFeatureError, match="not valid UTF-8"):
            await collection.replace_one({"_id": 1}, documents[0])
        with pytest.raises(bsonic.UnsupportedFeatureError, match="not valid UTF-8"):
            await collection.count_documents({"e": _raw(_string(b"s", invalid))})
        with pytest.raises(bsonic.UnsupportedFeatureError, match="not valid UTF-8"):
            await collection.aggregate([{"$set": {"e": {"$literal": _raw(_string(b"s", invalid))}}}]).to_list()
        assert await collection.find({}).to_list() == [{"_id": 1, "s": "x"}]
        return
    await collection.insert_many(documents)
    assert await collection.count_documents({"s": {"$exists": True}}) == 1
    assert await collection.count_documents({"s": {"$type": "string"}}) == 1
    assert await collection.count_documents({"e.s": {"$exists": True}}) == 1
    sizes = collection.aggregate([{"$sort": {"_id": 1}}, {"$project": {"n": {"$size": {"$objectToArray": "$$ROOT"}}}}])
    assert [document["n"] for document in await sizes.to_list()] == [2, 2, 2]


async def test_a_pipeline_update_that_nests_too_deep_is_refused(collection: bsonic.Collection, backend: str) -> None:
    await collection.insert_one({"_id": 1, "x": 1})

    def stages(count: int) -> list[dict[str, Any]]:
        wrapped: Any = "$y"
        for _ in range(40):
            wrapped = {"a": wrapped}
        return [{"$set": {"y": wrapped}} for _ in range(count)]

    await collection.update_one({"_id": 1}, stages(4))
    for count in (6, 300) if backend == "memory" else (6,):  # servers fail on far deeper pipelines
        with pytest.raises(bsonic.WriteError, match="exceeds the limit of 200 levels of nesting"):
            await collection.update_one({"_id": 1}, stages(count))
    if backend == "memory":
        with pytest.raises(bsonic.CommandError, match="exceeds the limit of 200 levels of nesting"):
            await collection.aggregate(stages(300)).to_list()
        # A `$group` nests what it groups by as deep; the in-memory MongoDB runs 1,000 stages,
        # the most a pipeline has, without exhausting its stack.
        groups = [{"$group": {"_id": {"a": {"b": "$$ROOT"}}}} for _ in range(1000)]
        with pytest.raises(bsonic.CommandError, match="exceeds the limit of 200 levels of nesting"):
            await collection.aggregate(groups).to_list()
        groups = [{"$group": {"_id": "$_id", "x": {"$first": "$x"}}} for _ in range(1000)]
        assert await collection.aggregate(groups).to_list() == [{"_id": 1, "x": 1}]


async def test_strings_and_arrays_that_double_with_each_stage_are_refused(
    collection: bsonic.Collection, backend: str
) -> None:
    await collection.insert_one({"_id": 1, "s": "ab", "a": [1]})
    doubled = [{"$set": {"s": {"$concat": ["$s", "$s"]}}} for _ in range(40)]
    with pytest.raises(bsonic.CommandError) as refused:
        await collection.aggregate([*doubled, {"$project": {"n": {"$strLenBytes": "$s"}}}]).to_list()
    assert refused.value.code in (16493, 10334)  # a string of 16 MiB (MongoDB 9.0: BSONObjectTooLarge)
    if backend == "memory":  # servers take arrays of up to 2 GiB, which the in-memory MongoDB refuses
        # An array of small values reaches what a document may keep (256 MiB as the engine holds
        # values) before what $concatArrays makes (64 MiB as a server counts them).
        refused = r"keep more than 268435456 bytes of values to build one document"
        doubled = [{"$set": {"a": {"$concatArrays": ["$a", "$a"]}}} for _ in range(40)]
        with pytest.raises(bsonic.UnsupportedFeatureError, match=refused):
            await collection.aggregate([*doubled, {"$project": {"n": {"$size": "$a"}}}]).to_list()
        with pytest.raises(bsonic.UnsupportedFeatureError, match=refused):
            await collection.update_one({"_id": 1}, doubled)
        # Large values reach what $concatArrays makes first.
        await collection.insert_one({"_id": 2, "a": ["x" * (1024 * 1024)] * 15})
        concat = {"$project": {"n": {"$size": {"$concatArrays": ["$a"] * 5}}}}
        with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\$concatArrays of arrays that take more than"):
            await collection.aggregate([{"$match": {"_id": 2}}, concat]).to_list()


async def test_documents_that_multiply_with_each_stage_are_refused_by_the_in_memory_mongodb(
    collection: bsonic.Collection, backend: str
) -> None:
    # #581: these made the in-memory MongoDB copy a document past the process's memory, and it
    # aborted on a failed allocation. Servers stream what stages make and take intermediate
    # documents of any size; the in-memory MongoDB refuses past 256 MiB of copies for a document
    # (counted as it holds them).
    if backend != "memory":
        pytest.skip("servers take intermediate documents of any size")
    await collection.insert_many([{"_id": 1, "s": "x" * 100}, {"_id": 2, "s": "x" * 300_000, "u": list(range(1000))}])
    first = {"$match": {"_id": 1}}
    refused = r"keep more than 268435456 bytes of values to build one document"
    for stage in (
        {"$set": {"a": {"$map": {"input": [1, 2, 3, 4], "in": "$$ROOT"}}}},
        {"$set": {"a": ["$$ROOT", "$$ROOT", "$$ROOT", "$$ROOT"]}},
    ):
        size = {"$project": {"n": {"$size": "$a"}}}
        assert await collection.aggregate([first, *[stage] * 9, size]).to_list() == [{"_id": 1, "n": 4}]
        with pytest.raises(bsonic.UnsupportedFeatureError, match=refused):
            await collection.aggregate([first, *[stage] * 11, size]).to_list()
        with pytest.raises(bsonic.UnsupportedFeatureError, match=refused):
            await collection.update_one({"_id": 1}, [stage] * 11)
    inner: object = "$$ROOT"
    for _ in range(12):
        inner = {"$let": {"vars": {"v": [inner, inner]}, "in": ["$$v", "$$v"]}}
    with pytest.raises(bsonic.UnsupportedFeatureError, match=refused):
        await collection.aggregate([first, {"$project": {"a": {"$size": [inner]}}}]).to_list()
    # $unwind makes a copy of the rest of the document for each element at once.
    with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\$unwind of an array of 1000 elements"):
        await collection.aggregate([{"$unwind": "$u"}]).to_list()
    assert len(await collection.aggregate([{"$unset": "s"}, {"$unwind": "$u"}]).to_list()) == 1000
