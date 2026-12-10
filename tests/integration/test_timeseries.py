"""Time series collections declared on models: created by ensure_indexes(), written as MongoDB takes them.

They run on the in-memory MongoDB too, which stores a time series collection as a plain collection
with its options, and refuses the writes that MongoDB refuses on one.
"""

from __future__ import annotations

import re
import time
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


class HourSpan(bsonic.Model, collection="spans", timeseries=bsonic.TimeSeries("at", bucket_max_span=3_600)):
    at: Attr[datetime]


class Seconds(bsonic.Model, collection="spans", timeseries=bsonic.TimeSeries("at")):
    """A collection of the default granularity, seconds: a bucket span of 3600 s, rounded to 60 s."""

    at: Attr[datetime]


class Minutes(bsonic.Model, collection="spans", timeseries=bsonic.TimeSeries("at", granularity="minutes")):
    """A collection of granularity minutes: a bucket span of 86400 s, rounded to 3600 s."""

    at: Attr[datetime]


class OtherTime(bsonic.Model, collection="readings", timeseries=bsonic.TimeSeries("at", meta_field="sensor")):
    at: Attr[datetime]
    sensor: Attr[Sensor]


class Plain(bsonic.Model, collection="readings"):
    taken_at: Attr[datetime]

    by_time = bsonic.Index("taken_at")


class Event(bsonic.Model, collection="events", timeseries=bsonic.TimeSeries("at", meta_field="source")):
    at: Attr[datetime]
    source: Attr[str]
    value: Attr[float] = field(default=0.0)


class Alert(bsonic.Model, collection="alerts"):
    """A reference to a time series document, deleted with it."""

    event: Attr[bsonic.Ref[Event]] = field(on_delete="cascade", index=True)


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


class Sourced(bsonic.Model, collection="sourced", timeseries=bsonic.TimeSeries("at", meta_field="source")):
    """An index of the meta and time fields under a name of its own: MongoDB creates one with the collection."""

    at: Attr[datetime]
    source: Attr[str]

    by_source = bsonic.Index("source", "at", name="by_source")


class SourcedAsMongoDBNamesIt(
    bsonic.Model, collection="sourced_too", timeseries=bsonic.TimeSeries("at", meta_field="source")
):
    at: Attr[datetime]
    source: Attr[str]

    by_source = bsonic.Index("source", "at")


async def test_the_index_mongodb_creates_with_the_collection_is_planned_as_it_will_exist(
    models: bsonic.Client,
) -> None:
    # MongoDB creates {source: 1, at: 1} (source_1_at_1) with the collection: a declared index of
    # those keys under another name is that index (createIndexes would refuse it, 85), and one of
    # that name is there already.
    planned = await models.plan_indexes(Sourced)
    assert ([entry.name for entry in planned.adopted], planned.created) == (["source_1_at_1"], ())
    report = await models.ensure_indexes(Sourced)
    assert ([entry.name for entry in report.adopted], report.created) == (["source_1_at_1"], ())
    await models.verify_indexes(Sourced)
    report = await models.ensure_indexes(SourcedAsMongoDBNamesIt)
    assert ([entry.name for entry in report.unchanged], report.created) == (["source_1_at_1"], ())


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


async def test_an_insert_stores_the_meta_fields_documents_with_their_fields_sorted(models: bsonic.Client) -> None:
    # MongoDB stores a bucket's meta field with the fields of its documents sorted by name, at any
    # depth (Sensor declares name before site; "B" before "a", byte by byte); an update stores what
    # it sets as it is.
    await models.ensure_indexes(Reading)
    collection = models.model(Reading).collection
    meta = {"site": "roof", "name": "a", "deep": [{"z": 1, "B": 2, "a": 3}]}
    await collection.insert_one({"taken_at": START, "sensor": meta, "celsius": 20.0})
    stored = await collection.find_one({})
    assert stored is not None
    assert list(stored["sensor"]) == ["deep", "name", "site"]
    assert list(stored["sensor"]["deep"][0]) == ["B", "a", "z"]
    assert await collection.count_documents({"sensor": meta}) == 0
    assert await collection.count_documents({"sensor.deep": [{"B": 2, "a": 3, "z": 1}]}) == 1
    await collection.update_many({"sensor.name": "a"}, {"$set": {"sensor": {"site": "s", "name": "n"}}})
    stored = await collection.find_one({})
    assert stored is not None
    assert list(stored["sensor"]) == ["site", "name"]


class Spot(bsonic.Document):
    """Declared in another order than MongoDB stores it (``z`` after ``B``: names compare byte by byte)."""

    z: Attr[int]
    B: Attr[int]


class Probe(bsonic.Document):
    site: Attr[str]
    name: Attr[str]
    spots: Attr[list[Spot]] = field(default_factory=list)
    labels: Attr[dict[str, Spot]] = field(default_factory=dict)


class Sample(bsonic.Model, collection="probed", timeseries=bsonic.TimeSeries("at", meta_field="probe")):
    at: Attr[datetime]
    probe: Attr[Probe]
    value: Attr[float] = field(default=0.0)


async def test_conditions_and_updates_of_the_meta_field_compare_documents_as_mongodb_stores_them(
    models: bsonic.Client,
) -> None:
    # MongoDB sorts the fields of the meta field's documents as it inserts them (#412): bsonic sorts
    # those of the documents it compares the meta field with, and of those it sets, the same way.
    await models.ensure_indexes(Sample)
    repository = models.model(Sample)
    roof = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)], labels={"x": Spot(z=3, B=4)})
    cellar = Probe(site="cellar", name="b")
    await repository.batch_create([Sample(at=START, probe=roof), Sample(at=START, probe=cellar, value=1.0)])
    stored = await repository.collection.find_one({"probe.name": "a"})
    assert stored is not None
    assert list(stored["probe"]) == ["labels", "name", "site", "spots"]
    assert await repository.find(Sample.probe == roof).count() == 1
    assert await repository.find(Sample.probe != roof).count() == 1
    assert await repository.find(Sample.probe.is_in([roof, cellar])).count() == 2
    assert await repository.find(Sample.probe.not_in([roof])).count() == 1
    assert await repository.find(Sample.probe.spots == [Spot(z=1, B=2)]).count() == 1
    assert await repository.find(Sample.probe.spots.contains(Spot(z=1, B=2))).count() == 1
    assert await repository.find(Sample.probe.labels == {"x": Spot(z=3, B=4)}).count() == 1
    assert await repository.find(Sample.probe.labels["x"] == Spot(z=3, B=4)).count() == 1
    assert await repository.find(Sample.probe == roof).distinct(Sample.value) == [0.0]
    # An update's filter compares the meta field with a document that holds no list of documents
    # (MongoDB refuses that in an update: the test below).
    deep = Probe(site="cellar", name="b", labels={"x": Spot(z=3, B=4)})
    await repository.update_many(Sample.probe == cellar, Sample.probe.set(deep))
    stored = await repository.collection.find_one({"probe.name": "b"})
    assert stored is not None
    assert list(stored["probe"]["labels"]["x"]) == ["B", "z"]
    assert await repository.find(Sample.probe == deep).count() == 1
    moved = Probe(site="attic", name="b", spots=[Spot(z=5, B=6)])
    result = await repository.update_many(Sample.probe == deep, Sample.probe.set(moved))
    assert result.matched_count == 1
    stored = await repository.collection.find_one({"probe.name": "b"})
    assert stored is not None
    assert list(stored["probe"]) == ["labels", "name", "site", "spots"]
    assert list(stored["probe"]["spots"][0]) == ["B", "z"]
    assert await repository.find(Sample.probe == moved).count() == 1
    await repository.update_many(Sample.probe.site == "attic", Sample.probe.spots.push(Spot(z=7, B=8)))
    assert await repository.find(Sample.probe.spots.contains(Spot(z=7, B=8))).count() == 1
    assert await repository.delete_many(Sample.probe.is_in([roof, moved])) == 1  # the push changed moved
    assert await repository.delete_many(Sample.probe.name == "b") == 1
    assert await repository.find().count() == 0


async def test_an_update_whose_filter_compares_the_meta_field_with_documents_in_a_list_is_refused(
    models: bsonic.Client,
) -> None:
    # MongoDB 7.0-9.0 refuse such an update of a time series collection as if its filter read
    # another field than the meta field (72); deletes and reads take it.
    await models.ensure_indexes(Sample)
    repository = models.model(Sample)
    roof = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)])
    await repository.create(Sample(at=START, probe=roof))
    for condition in (
        Sample.probe == roof,
        Sample.probe.is_in([Probe(site="roof", name="a")]),
        Sample.probe.spots == [Spot(z=1, B=2)],
        Sample.probe.spots.elem_match((Spot.z == 1) | (Spot.B == 2)),
    ):
        with pytest.raises(TypeError, match=r"compares '.+' with documents in a list .*\(72\)"):
            await repository.update_many(condition, Sample.probe.name.set("b"))
    collection = repository.collection
    for query in (
        {"probe": {"$in": [{"labels": {}, "name": "a", "site": "roof", "spots": [{"B": 2, "z": 1}]}]}},
        {"probe.spots": {"$eq": [{"B": 2, "z": 1}]}},
        {"probe.spots": {"$elemMatch": {"$or": [{"z": 1}, {"B": 2}]}}},
        {"$or": [{"probe.spots": [{"B": 2, "z": 1}]}, {"probe.name": "b"}]},
    ):
        with pytest.raises(bsonic.WriteError, match="not the metaField 'probe'") as refused:
            await collection.update_many(query, {"$set": {"probe.name": "b"}})
        assert refused.value.code == 72
        assert await collection.count_documents(query) == 1
    # What the server takes: an equality with a list of lists, $elemMatch of a document, $all of $elemMatch.
    for query in (
        {"probe.spots": {"$elemMatch": {"$eq": {"B": 2, "z": 1}}}},
        {"probe.spots": {"$all": [{"$elemMatch": {"z": 1}}]}},
        {"probe.labels": {"$ne": {"x": [[1]]}}},
    ):
        assert (await collection.update_many(query, {"$set": {"probe.site": "roof"}})).matched_count == 1
    assert await repository.delete_many(Sample.probe == roof) == 1


@pytest.mark.server("the in-memory MongoDB takes any expiry up to 2147483647 seconds")
async def test_the_server_refuses_an_expiry_longer_than_the_time_since_1970(models: bsonic.Client) -> None:
    # 7.0: "must be within an acceptable range"; 8.0 and later: "cannot exceed time since last epoch".
    database = models.model(Reading).collection.database
    since = int(time.time())
    with pytest.raises(bsonic.CommandError, match="TTL index 'expireAfterSeconds' option"):
        await database.command(
            {"create": "late", "timeseries": {"timeField": "at"}, "expireAfterSeconds": since + 3600}
        )
    await database.command({"create": "late", "timeseries": {"timeField": "at"}, "expireAfterSeconds": since - 3600})
    with pytest.raises(ValueError, match="expire_after is at most the time since 1970"):
        bsonic.TimeSeries("at", expire_after=since + 3600)
    assert bsonic.TimeSeries("at", expire_after=since - 3600).expire_after == since - 3600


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


async def test_a_bucket_span_becomes_a_granularity_only_if_its_rounding_is_as_long(models: bsonic.Client) -> None:
    # MongoDB takes a granularity in place of a bucket span of its own only if the granularity's
    # span and rounding are at least the collection's: minutes (86400 s, rounded to 3600 s) is
    # refused for a span of two hours, rounded to two hours.
    await models.ensure_indexes(Spanned)
    with pytest.raises(bsonic.CollectionMismatchError, match="which MongoDB cannot change") as raised:
        await models.plan_indexes(Minutes)
    assert raised.value.options == ("granularity",)
    assert "bucketRoundingSeconds 7200" in str(raised.value)
    with pytest.raises(bsonic.CollectionMismatchError, match="which MongoDB cannot change"):
        await models.ensure_indexes(Minutes, modify=True)
    database = models.model(Spanned).collection.database
    with pytest.raises(bsonic.CommandError, match="'bucketRoundingSeconds' needs to be equal or greater") as refused:
        await database.command({"collMod": "spans", "timeseries": {"granularity": "minutes"}})
    assert refused.value.code == 72
    assert (await listed(models, "spans"))["options"]["timeseries"]["bucketRoundingSeconds"] == 7_200


async def test_a_bucket_span_becomes_a_granularity_whose_span_and_rounding_are_as_long(models: bsonic.Client) -> None:
    await models.ensure_indexes(HourSpan)
    # seconds: a span of 3600 s as long as the collection's, and a rounding of 60 s shorter.
    with pytest.raises(bsonic.CollectionMismatchError, match="which MongoDB cannot change") as raised:
        await models.ensure_indexes(Seconds, modify=True)
    assert raised.value.options == ("granularity",)
    report = await models.ensure_indexes(Minutes, modify=True)
    assert report.modified_collections[0].options == ("granularity",)
    assert (await listed(models, "spans"))["options"]["timeseries"]["granularity"] == "minutes"
    await models.verify_indexes(Minutes)


async def test_a_plain_collection_under_the_name_is_refused(models: bsonic.Client) -> None:
    await models.model(Plain).create(Plain(taken_at=START))  # the insert made a plain collection
    with pytest.raises(bsonic.CollectionMismatchError, match="cannot turn it into one") as raised:
        await models.ensure_indexes(Reading, modify=True)
    assert raised.value.options == ("type",)


async def test_a_view_under_the_name_is_refused(models: bsonic.Client) -> None:
    database = models.model(Reading).collection.database
    await database.command({"create": "sources"})
    await database.command({"create": "readings", "viewOn": "sources", "pipeline": []})
    for check in (models.ensure_indexes, models.verify_indexes, models.plan_indexes):
        with pytest.raises(bsonic.CollectionMismatchError, match="and a view of that name exists") as raised:
            await check(Reading)
        assert raised.value.options == ("type",)
    assert (await listed(models, "readings"))["type"] == "view"


async def test_a_plain_model_of_a_time_series_collection_is_refused(models: bsonic.Client) -> None:
    await models.ensure_indexes(Reading)
    indexes = await models.model(Reading).collection.list_indexes()
    for check in (models.ensure_indexes, models.verify_indexes, models.plan_indexes):
        with pytest.raises(
            bsonic.CollectionMismatchError,
            match=r"readings is a time series collection, and Plain declares a plain collection: .*declare "
            r"timeseries=bsonic.TimeSeries\(...\) on the model \(its time field stored as 'taken_at' and its meta "
            r"field as 'sensor'\)",
        ) as raised:
            await check(Plain)
        assert raised.value.options == ("type",)
    assert await models.model(Reading).collection.list_indexes() == indexes  # nothing was created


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


async def test_a_delete_of_many_documents_applies_their_rules_without_a_transaction(
    models: bsonic.Client, topology: str
) -> None:
    await models.ensure_indexes(Event, Alert)
    events, alerts = models.model(Event), models.model(Alert)
    first, second, third = (Event(at=START, source="a", value=value) for value in (1.0, 2.0, 3.0))
    await events.batch_create([first, second, third])
    await alerts.batch_create([Alert(event=bsonic.Ref(first)), Alert(event=bsonic.Ref(second))])
    # MongoDB deletes many documents of a time series collection in no transaction (263), where the rules run.
    for call in (
        lambda: events.delete_many(Event.value < 2.5),
        lambda: events.find(Event.value < 2.5).delete(),
        lambda: events.delete_many(Event.value > 100),  # nothing to delete: refused all the same
    ):
        with pytest.raises(TypeError, match=r"Alert\.event \(on_delete='cascade'\) .* say atomic=False"):
            await call()
    assert (await events.find().count(), await alerts.find().count()) == (3, 2)
    assert await events.delete_many(Event.value < 1.5, atomic=False) == 1
    assert [alert.event.key for alert in await alerts.find().all()] == [second.id]
    assert await events.find(Event.value < 2.5).delete(rules=False) == 1
    assert await alerts.find().count() == 1  # left dangling, as rules=False says
    if topology != "standalone":
        await alerts.create(Alert(event=bsonic.Ref(third)))
        assert await events.delete(third, returning=False)  # one document: its rules in its transaction
        assert await alerts.find(Alert.event == third.id).count() == 0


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
