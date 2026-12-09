"""Time series collections declared on models: created by ensure_indexes(), written as MongoDB takes them.

They run on the in-memory MongoDB too, which stores a time series collection as a plain collection
with its options, and refuses the writes that MongoDB refuses on one.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field

START = datetime(2026, 1, 1, tzinfo=UTC)


class Sensor(bsonic.Document):
    name: Attr[str]
    site: Attr[str] = field(default="lab")


class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor", granularity="minutes", expire_after=86_400),
):
    taken_at: Attr[datetime]
    sensor: Attr[Sensor]
    celsius: Attr[float] = field(default=0.0)

    by_sensor = bsonic.Index("sensor.name", "taken_at")


class Hourly(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor", granularity="hours"),
):
    """Reading's collection, declared coarser and without an expiry."""

    taken_at: Attr[datetime]
    sensor: Attr[Sensor]


class Finer(bsonic.Model, collection="readings", timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor")):
    """Reading's collection, declared finer (seconds), which MongoDB cannot change to."""

    taken_at: Attr[datetime]
    sensor: Attr[Sensor]


class Spanned(bsonic.Model, collection="spans", timeseries=bsonic.TimeSeries("at", bucket_max_span=timedelta(hours=2))):
    at: Attr[datetime]


class Longer(bsonic.Model, collection="spans", timeseries=bsonic.TimeSeries("at", bucket_max_span=timedelta(hours=3))):
    at: Attr[datetime]


class OtherTime(bsonic.Model, collection="readings", timeseries=bsonic.TimeSeries("at", meta_field="sensor")):
    at: Attr[datetime]
    sensor: Attr[Sensor]


class Plain(bsonic.Model, collection="readings"):
    taken_at: Attr[datetime]


async def listed(models: bsonic.Client, name: str) -> dict[str, Any]:
    database = models.model(Reading).collection.database
    reply = await database.command({"listCollections": 1, "filter": {"name": name}})
    (entry,) = reply["cursor"]["firstBatch"]
    return dict(entry)


def readings(count: int, name: str = "a") -> list[Reading]:
    return [
        Reading(taken_at=START + timedelta(minutes=minute), sensor=Sensor(name=name), celsius=20.0 + minute)
        for minute in range(count)
    ]


async def test_ensure_indexes_creates_the_time_series_collection_before_its_indexes(models: bsonic.Client) -> None:
    database = models.model(Reading).collection.database.name
    plan = await models.plan_indexes(Reading)
    assert plan.created_collections == (bsonic.CollectionEntry(f"{database}.readings", "timeseries"),)
    report = await models.ensure_indexes(Reading)
    assert report.created_collections == plan.created_collections
    assert [entry.name for entry in report.created] == ["sensor.name_1_taken_at_1"]
    entry = await listed(models, "readings")
    assert entry["type"] == "timeseries"
    options = entry["options"]
    assert options["expireAfterSeconds"] == 86_400
    assert {key: options["timeseries"][key] for key in ("timeField", "metaField", "granularity")} == {
        "timeField": "taken_at",
        "metaField": "sensor",
        "granularity": "minutes",
    }
    again = await models.ensure_indexes(Reading)
    assert (again.created_collections, again.modified_collections, again.created) == ((), (), ())
    await models.verify_indexes(Reading)
    # MongoDB indexes the meta and time fields itself: left alone, as undeclared.
    assert [entry.name for entry in again.undeclared] == ["sensor_1_taken_at_1"]


async def test_a_time_series_model_writes_reads_and_deletes_as_mongodb_takes_them(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    repository = models.model(Reading)
    await repository.batch_create(readings(3, "a"))
    first, second = readings(2, "b")
    await repository.batch_create([first, second])
    assert await repository.find(Reading.sensor.name == "a").count() == 3
    assert [r.celsius for r in await repository.find().sort(Reading.taken_at, Reading.celsius).all()][:2] == [
        20.0,
        20.0,
    ]
    moved = await repository.update_many(Reading.sensor.name == "a", Reading.sensor.site.set("roof"))
    assert moved.matched_count == 3
    assert await repository.find(Reading.sensor.site == "roof").count() == 3
    assert await repository.delete(first, returning=False)
    assert await repository.delete_many(Reading.celsius > 20.5) == 3  # a's 21 and 22, b's 21
    assert await repository.find().count() == 1


async def test_a_coarser_granularity_and_another_expiry_are_changed_only_with_modify(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    with pytest.raises(bsonic.CollectionMismatchError, match="another granularity and expireAfterSeconds") as raised:
        await models.ensure_indexes(Hourly)
    assert raised.value.options == ("granularity", "expireAfterSeconds")
    with pytest.raises(bsonic.CollectionMismatchError, match="exists with another granularity"):
        await models.verify_indexes(Hourly)
    report = await models.ensure_indexes(Hourly, modify=True)
    (entry,) = report.modified_collections
    assert (entry.kind, entry.options) == ("timeseries", ("granularity", "expireAfterSeconds"))
    options = (await listed(models, "readings"))["options"]
    assert options["timeseries"]["granularity"] == "hours"
    assert "expireAfterSeconds" not in options
    await models.verify_indexes(Hourly)


async def test_what_mongodb_cannot_change_in_place_is_refused_even_with_modify(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    with pytest.raises(bsonic.CollectionMismatchError, match="which MongoDB cannot change") as finer:
        await models.ensure_indexes(Finer, modify=True)
    assert finer.value.options == ("granularity",)
    with pytest.raises(bsonic.CollectionMismatchError, match="another timeField") as other:
        await models.ensure_indexes(OtherTime, modify=True)
    assert other.value.options[0] == "timeField"
    await models.ensure_indexes(Longer)
    with pytest.raises(bsonic.CollectionMismatchError, match="bucketMaxSpanSeconds"):
        await models.ensure_indexes(Spanned, modify=True)


async def test_a_longer_bucket_span_is_changed_in_place(models: bsonic.Client) -> None:
    await models.ensure_indexes(Spanned)
    report = await models.ensure_indexes(Longer, modify=True)
    assert report.modified_collections[0].options == ("bucketMaxSpanSeconds",)
    assert (await listed(models, "spans"))["options"]["timeseries"]["bucketMaxSpanSeconds"] == 10_800


async def test_a_plain_collection_under_the_name_is_refused(models: bsonic.Client) -> None:
    await models.model(Plain).create(Plain(taken_at=START))  # the insert made a plain collection
    with pytest.raises(bsonic.CollectionMismatchError, match="cannot turn it into one") as raised:
        await models.ensure_indexes(Reading, modify=True)
    assert raised.value.options == ("type",)


async def test_a_missing_time_series_collection_fails_verify_indexes(models: bsonic.Client) -> None:
    with pytest.raises(bsonic.CollectionMismatchError, match=r"the time series collection .*readings does not exist"):
        await models.verify_indexes(Reading)


async def test_the_server_refuses_what_bsonic_refuses_first(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    collection = models.model(Reading).collection
    await collection.insert_one({"taken_at": START, "sensor": {"name": "a"}, "celsius": 1.0})
    with pytest.raises(bsonic.WriteError) as untimed:
        await collection.insert_one({"sensor": {"name": "a"}})
    assert untimed.value.code == 2
    with pytest.raises(bsonic.WriteError, match="non-multi update") as one:
        await collection.update_one({"sensor.name": "a"}, {"$set": {"sensor.name": "b"}})
    assert one.value.code == 72
    with pytest.raises(bsonic.WriteError, match="not the metaField 'sensor'") as other:
        await collection.update_many({"celsius": 1.0}, {"$set": {"sensor.name": "b"}})
    assert other.value.code == 72
    with pytest.raises(bsonic.CommandError, match="Unique indexes are not supported") as unique:
        await collection.create_index("celsius", unique=True)
    assert unique.value.code == 72


@pytest.mark.parametrize(
    ("keys", "options", "code", "message"),
    [
        ("seen", {"expire_after": 60, "partial_filter": {"sensor.site": "roof"}}, 72, "TTL indexes on non-time fields"),
        (
            "taken_at",
            {"expire_after": 60, "partial_filter": {"sensor.site": "roof", "celsius": {"$gt": 1}}},
            72,
            "require a partialFilterExpression on the metaField",
        ),
        (
            "taken_at",
            {"expire_after": 60, "partial_filter": {"$or": [{"sensor.site": "roof"}, {"celsius": 1}]}},
            72,
            "require a partialFilterExpression on the metaField",
        ),
        (
            [("celsius", "hashed")],
            {},
            67,
            "Indexes on measurement fields must be ascending or descending (numbers only), or '2dsphere'",
        ),
        ([("taken_at", "hashed")], {}, 67, "Indexes on the time field must be ascending or descending (numbers only)"),
        ([("sensor.site", 1), ("celsius", 1)], {"sparse": True}, 72, "Sparse indexes are not supported"),
    ],
)
async def test_the_server_refuses_the_indexes_bsonic_refuses_on_a_time_series_collection(
    models: bsonic.Client, keys: Any, options: dict[str, Any], code: int, message: str
) -> None:
    await models.ensure_indexes(Reading)
    collection = models.model(Reading).collection
    with pytest.raises(bsonic.CommandError, match=re.escape(message)) as refused:
        await collection.create_index(keys, **options)
    assert refused.value.code == code


async def test_the_server_takes_the_indexes_bsonic_takes_on_a_time_series_collection(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    collection = models.model(Reading).collection
    partial = {"$and": [{"sensor.site": "roof"}, {"$or": [{"sensor.name": "a"}, {"sensor.name": "b"}]}]}
    await collection.create_index("taken_at", expire_after=60, partial_filter=partial)
    await collection.create_index([("sensor.site", "hashed")])
    await collection.create_index([("celsius", -1), ("sensor.name", "hashed")])
    await collection.create_index([("sensor.site", 1), ("taken_at", 1)], sparse=True)


async def test_find_one_and_delete_is_refused_where_mongodb_refuses_it(models: bsonic.Client, topology: str) -> None:
    await models.ensure_indexes(Reading)
    collection = models.model(Reading).collection
    await collection.insert_one({"taken_at": START, "sensor": {"name": "a"}})
    version = await models.server_version()
    if version < (8, 0):
        with pytest.raises(bsonic.CommandError) as refused:
            await collection.find_one_and_delete({"sensor.name": "a"})
        assert (refused.value.code, refused.value.code_name) == (166, "CommandNotSupportedOnView")
    elif topology == "standalone":
        assert await collection.find_one_and_delete({"sensor.name": "a"}) is not None
    else:
        with pytest.raises(bsonic.CommandError) as retryable:
            await collection.find_one_and_delete({"sensor.name": "a"})
        assert retryable.value.code == 7308305


async def test_a_transaction_deletes_one_document_of_a_time_series_collection(
    models: bsonic.Client, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    await models.ensure_indexes(Reading)
    repository = models.model(Reading)
    first, second = readings(2)
    await repository.batch_create([first, second])
    async with models.transaction() as tx:
        tx.delete(first)
    assert await repository.find().count() == 1
    collection = repository.collection
    async with models.start_session() as session:
        await session.start_transaction()
        # A command error (263) of a replica set; a write error of mongos, which wraps it.
        with pytest.raises((bsonic.CommandError, bsonic.WriteError), match="in a multi-document transaction"):
            await collection.insert_one({"taken_at": START, "sensor": {"name": "a"}}, session=session)


async def test_the_command_line_creates_and_changes_time_series_collections(
    models: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from bsonic import __main__ as cli

    monkeypatch.setattr(bsonic, "import_models", lambda *modules: (Reading,))
    name = models.model(Reading).collection.full_name
    out, err = io.StringIO(), io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], out=out, err=err) == cli.IN_SYNC
    assert out.getvalue().splitlines()[0] == f"created   {name}  (timeseries)"
    monkeypatch.setattr(bsonic, "import_models", lambda *modules: (Hourly,))
    out, err = io.StringIO(), io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], out=out, err=err) == cli.DIFFERS
    assert "(--modify changes it in place)" in err.getvalue()
    out = io.StringIO()
    assert await cli.ensure_indexes(models, ["app"], modify=True, out=out, err=err) == cli.IN_SYNC
    assert f"modified  {name}  (timeseries: granularity, expireAfterSeconds)" in out.getvalue().splitlines()
