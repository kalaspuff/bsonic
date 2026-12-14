"""Time series collections declared on models: created by ensure_indexes(), written as MongoDB takes them.

They run on the in-memory MongoDB too, which stores a time series collection as a plain collection
with its options, and refuses the writes that MongoDB refuses on one.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

import bsonic
from bsonic import Attr, expr, field

# Within Reading's expire_after (a day) for as long as the tests run: MongoDB's TTL monitor, which
# runs every 60 s, deletes the buckets of older readings, whenever it comes between a write and a read.
START = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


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


async def test_expressions_compare_the_meta_field_with_documents_as_mongodb_stores_them(
    models: bsonic.Client,
) -> None:
    # An expression ($expr) compares documents in their fields' order too: the constants that it
    # compares the meta field with, and that an if_null() or cond() gives in its place, are sorted
    # as the stored documents are (#450).
    await models.ensure_indexes(Sample)
    repository = models.model(Sample)
    roof = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)], labels={"x": Spot(z=3, B=4)})
    cellar = Probe(site="cellar", name="b")
    await repository.batch_create([Sample(at=START, probe=roof, value=1.0), Sample(at=START, probe=cellar)])
    found = [
        Sample.probe.if_null(cellar) == roof,
        Sample.probe.if_null(cellar) != cellar,
        expr.cond(Sample.value > 0.5, then=Sample.probe, otherwise=cellar) == roof,
        expr.cond(Sample.probe == roof, then=1.0, otherwise=0.0) == 1.0,
        expr.cond(Sample.probe.is_in([roof]), then=1.0, otherwise=0.0) == 1.0,
        expr.cond(Sample.probe.labels == {"x": Spot(z=3, B=4)}, then=1.0, otherwise=0.0) == 1.0,
    ]
    for condition in found:
        assert await repository.find(condition).count() == 1, condition
        assert len(await repository.aggregate().match(condition).all()) == 1, condition
    either = expr.cond(Sample.value > 0.5, then=cellar, otherwise=Sample.probe) == cellar
    assert await repository.find(either).count() == 2
    grouped = (
        await repository.aggregate()
        .group(expr.cond(Sample.probe == roof, then="roof", otherwise="other"), count=bsonic.count())
        .all()
    )
    assert sorted((group["_id"], group["count"]) for group in grouped) == [("other", 1), ("roof", 1)]
    assert await repository.delete_many(Sample.probe.if_null(cellar) == roof) == 1


class Probed(
    bsonic.Model, collection="probed_view", view_on=Sample, pipeline=lambda samples: samples.match(Sample.value >= 0)
):
    """A view of a time series collection, which reads its meta field as the collection stores it."""

    at: Attr[datetime]
    probe: Attr[Probe]
    value: Attr[float] = field(default=0.0)


async def test_a_view_of_a_time_series_collection_compares_the_meta_field_as_mongodb_stores_it(
    models: bsonic.Client,
) -> None:
    await models.ensure_indexes(Sample, Probed)
    roof = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)])
    await models.model(Sample).create(Sample(at=START, probe=roof))
    view = models.model(Probed)
    assert await view.find(Probed.probe == roof).count() == 1
    assert await view.find(Probed.probe.spots.contains(Spot(z=1, B=2))).count() == 1
    assert len(await view.aggregate().match(Probed.probe == roof).all()) == 1
    # An expression's constants are sorted as the collection stores the meta field too.
    grouped = await view.aggregate().group(expr.cond(Probed.probe == roof, then="roof", otherwise="other")).all()
    assert [group["_id"] for group in grouped] == ["roof"]


class Flagged(bsonic.Model, collection="flagged"):
    sample: Attr[bsonic.Ref[Sample]]


async def test_an_aggregation_compares_the_meta_field_of_what_it_looked_up_as_mongodb_stores_it(
    models: bsonic.Client,
) -> None:
    await models.ensure_indexes(Sample, Flagged)
    roof = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)])
    sample = await models.model(Sample).create(Sample(at=START, probe=roof))
    await models.model(Flagged).create(Flagged(sample=bsonic.Ref(sample)))
    looked_up = models.model(Flagged).aggregate().lookup(Flagged.sample, into="found")
    assert len(await looked_up.match(Sample.probe == roof).all()) == 1
    assert len(await looked_up.match(Sample.probe.spots.contains(Spot(z=1, B=2))).all()) == 1
    # So do an expression's constants, in group() and project().
    unwound = looked_up.unwind(bsonic.F("found"))
    grouped = await unwound.group(expr.cond(Sample.probe == roof, then="roof", otherwise="other")).all()
    assert [group["_id"] for group in grouped] == ["roof"]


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


# ---- where the in-memory MongoDB answered another rule than the servers (#415-#418) ----------------

NO_META = "Cannot perform an update on a time-series collection that does not have a metaField"
UPSERT = "Cannot perform an upsert on a time-series collection"
NON_MULTI = "Cannot perform a non-multi update on a time-series collection"
EXPR = "Cannot use $expr when performing an update or delete on a time-series collection"
NOT_META_FIELD = (
    "Cannot perform an update or delete on a time-series collection when querying on a field that is not the "
    "metaField 'm'"
)
PIPELINE = "Cannot perform an update on a time-series collection using a pipeline update"
SETS_NOT_META = (
    "Cannot perform an update on a time-series collection which updates a field that is not the metaField 'm'"
)


async def _series(database: bsonic.Database, name: str, **options: Any) -> bsonic.Collection:
    await database.command({"create": name, "timeseries": {"timeField": "t", **options}})
    return database[name]


async def _refusal(write: Any) -> str:
    with pytest.raises(bsonic.WriteError) as refused:
        await write()
    assert refused.value.code == 72
    return str(refused.value).partition(": ")[2]


async def test_an_update_of_a_time_series_collection_is_refused_by_the_rule_a_server_checks_first(
    database: bsonic.Database, client: bsonic.Client, topology: str
) -> None:
    # Probed on 7.0.48, 8.0.38 and 9.0.8. 7.0 checks for a meta field before anything, then a
    # non-multi update, an upsert, $expr, the fields of the filter, a pipeline and the fields of the
    # update; 8.0 and later check the non-multi update and the upsert before the meta field. A
    # retryable non-multi update fails inside an internal transaction on 8.0 and later (on a replica set;
    # a 9.0 mongos reports it plainly).
    version = await client.server_version()
    meta = await _series(database, "with_meta", metaField="m")
    plain = await _series(database, "without_meta")
    set_meta, set_other = {"$set": {"m.z": 1}}, {"$set": {"v": 2}}
    expr = {"$expr": {"$eq": ["$v", 1]}}
    retried = f"Command error committing internal transaction :: caused by :: {NON_MULTI}"
    one = retried if version >= (8, 0) and topology == "replset" else NON_MULTI
    without_meta_one = NO_META if version < (8, 0) else one
    without_meta_upsert = NO_META if version < (8, 0) else UPSERT
    cases: list[tuple[str, Any, str]] = [
        ("upsert, a field outside the meta field", lambda: meta.update_many({"v": 1}, set_meta, upsert=True), UPSERT),
        ("upsert, $expr", lambda: meta.update_many(expr, set_meta, upsert=True), UPSERT),
        ("upsert, a pipeline", lambda: meta.update_many({"m": 1}, [{"$set": {"m": 1}}], upsert=True), UPSERT),
        ("no meta field", lambda: plain.update_many({}, set_other), NO_META),
        ("no meta field, $expr", lambda: plain.update_many(expr, set_other), NO_META),
        ("no meta field, a pipeline", lambda: plain.update_many({}, [{"$set": {"v": 1}}]), NO_META),
        ("no meta field, upsert", lambda: plain.update_many({}, set_other, upsert=True), without_meta_upsert),
        ("no meta field, one", lambda: plain.update_one({}, set_other), without_meta_one),
        ("one", lambda: meta.update_one({"m": 1}, set_meta), one),
        ("one, upsert", lambda: meta.update_one({"m": 1}, set_meta, upsert=True), one),
        ("one, $expr", lambda: meta.update_one(expr, set_meta), one),
        ("a replacement", lambda: meta.replace_one({"m": 1}, {"m": 2}), one),
        ("$expr, a field outside the meta field", lambda: meta.update_many({**expr, "v": 1}, set_meta), EXPR),
        ("$expr, a pipeline", lambda: meta.update_many(expr, [{"$set": {"m": 1}}]), EXPR),
        (
            "a field outside the meta field, a pipeline",
            lambda: meta.update_many({"v": 1}, [{"$set": {"m": 1}}]),
            NOT_META_FIELD,
        ),
        ("a field outside the meta field", lambda: meta.update_many({"v": 1}, set_other), NOT_META_FIELD),
        ("a pipeline", lambda: meta.update_many({"m": 1}, [{"$set": {"v": 1}}]), PIPELINE),
        ("a field of the update outside the meta field", lambda: meta.update_many({"m": 1}, set_other), SETS_NOT_META),
    ]
    if topology == "sharded" and (8, 0) <= version < (9, 0):
        # An 8.0 mongos fails a retryable non-multi update with 6638800, "Transaction API does not
        # currently support use within operations with shard or database versions".
        cases = [case for case in cases if case[2] not in (one, without_meta_one)]
    for rule, write, expected in cases:
        assert await _refusal(write) == expected, rule


async def test_list_collections_lists_what_a_time_series_collection_and_views_bring(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    # 7.0 and 8.0 list the collection of a time series collection's buckets, and system.views, which
    # they keep for the view of each time series collection; 9.0 lists neither until a view exists.
    # system.views stays after the views and time series collections are dropped.
    legacy = await client.server_version() < (9, 0)

    async def names() -> list[str]:
        listed = await database.command({"listCollections": 1, "nameOnly": True})
        return sorted(entry["name"] for entry in listed["cursor"]["firstBatch"])

    await _series(database, "readings", metaField="m")
    assert await names() == (["readings", "system.buckets.readings", "system.views"] if legacy else ["readings"])
    assert sorted(await database.list_collection_names()) == await names()
    await database.command({"create": "plain"})
    await database.command({"create": "vw", "viewOn": "plain", "pipeline": []})
    assert await names() == sorted(
        ["plain", "readings", "system.views", "vw", *(["system.buckets.readings"] if legacy else [])]
    )
    await database.command({"drop": "vw"})
    assert "system.views" in await names()
    await database.command({"drop": "readings"})
    assert await names() == ["plain", "system.views"]
    await database.command({"drop": "plain"})
    assert await names() == ["system.views"]


async def test_the_collection_of_a_time_series_collections_buckets_is_listed_with_its_options(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    if await client.server_version() >= (9, 0):
        pytest.skip("9.0 does not list the collection of the buckets")
    await database.command(
        {
            "create": "readings",
            "timeseries": {
                "timeField": "at",
                "metaField": "m",
                "bucketMaxSpanSeconds": 100,
                "bucketRoundingSeconds": 100,
            },
            "expireAfterSeconds": 50,
        }
    )
    await database.command({"create": "plain"})
    listed = await database.command({"listCollections": 1, "filter": {"name": {"$regex": "^system"}}})
    entries = {entry["name"]: entry for entry in listed["cursor"]["firstBatch"]}
    assert sorted(entries) == ["system.buckets.readings", "system.views"]
    buckets = entries["system.buckets.readings"]
    assert buckets["type"] == "collection"
    assert buckets["info"]["readOnly"] is False
    assert "idIndex" not in buckets
    bound = {"bsonType": "object", "required": ["at"], "properties": {"at": {"bsonType": "date"}}}
    assert buckets["options"] == {
        "validator": {
            "$jsonSchema": {
                "bsonType": "object",
                "required": ["_id", "control", "data"],
                "properties": {
                    "_id": {"bsonType": "objectId"},
                    "control": {
                        "bsonType": "object",
                        "required": ["version", "min", "max"],
                        "properties": {
                            "version": {"bsonType": "number"},
                            "min": bound,
                            "max": bound,
                            "closed": {"bsonType": "bool"},
                            "count": {"bsonType": "number", "minimum": 1},
                        },
                        "additionalProperties": False,
                    },
                    "data": {"bsonType": "object"},
                    "meta": {},
                },
                "additionalProperties": False,
            }
        },
        "clusteredIndex": True,
        "expireAfterSeconds": 50,
        "timeseries": {"timeField": "at", "metaField": "m", "bucketRoundingSeconds": 100, "bucketMaxSpanSeconds": 100},
    }
    views = entries["system.views"]
    assert (views["type"], views["options"], views["idIndex"]["key"]) == ("collection", {}, {"_id": 1})
    assert views["info"]["readOnly"] is False


async def test_a_2dsphere_index_of_a_time_series_collection_lists_its_version_as_the_server_does(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    # 7.0 leaves 2dsphereIndexVersion out of an index with a 2dsphere key of a measurement field (not
    # of the meta field); 8.0 and later list it, as for any collection.
    version = await client.server_version()
    expected = 4 if version >= (9, 0) else 3
    readings = await _series(database, "readings", metaField="m")
    await readings.create_index([("loc", "2dsphere")], name="measured")
    await readings.create_index([("m.loc", "2dsphere")], name="metered")
    await readings.create_index([("m.a", 1), ("m.loc", "2dsphere"), ("t", 1)], name="metered_compound")
    await readings.create_index([("loc", "2dsphere"), ("m.a", 1)], name="measured_compound")
    await readings.create_index([("m.a", 1), ("loc", "2dsphere")], name="measured_after_meta")
    await readings.create_index([("m", "2dsphere")], name="whole_meta")
    plain = database["plain"]
    await plain.create_index([("loc", "2dsphere")], name="loc")
    listed = {index["name"]: index.get("2dsphereIndexVersion") for index in await readings.list_indexes()}
    measured = None if version < (8, 0) else expected
    assert listed == {
        "m_1_t_1": None,
        "measured": measured,
        "metered": expected,
        "metered_compound": expected,
        "measured_compound": measured,
        "measured_after_meta": measured,
        "whole_meta": expected,
    }
    assert {index["name"]: index.get("2dsphereIndexVersion") for index in await plain.list_indexes()}["loc"] == expected


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (1.5, 1),
        (2.7, 2),
        (100.0, 100),
        (3599.99, 3599),
        (31_536_000.5, 31_536_000),
        (Decimal("4.5"), 4),
        (Decimal("5.5"), 6),
        (Decimal("0.6"), 1),
        (Decimal("31536000.4"), 31_536_000),
        (7, 7),
    ],
)
async def test_a_bucket_span_that_is_not_an_integer_is_truncated_or_rounded_as_the_server_does(
    database: bsonic.Database, given: Any, stored: int
) -> None:
    # A double is truncated towards zero, a decimal rounded to the nearest (half to even): 5.5 is
    # stored as 6, 4.5 as 4. The span and the rounding must be equal once converted.
    await _series(database, "readings", bucketMaxSpanSeconds=given, bucketRoundingSeconds=given)
    listed = await database.command({"listCollections": 1, "filter": {"name": "readings"}})
    series = listed["cursor"]["firstBatch"][0]["options"]["timeseries"]
    assert (series["bucketMaxSpanSeconds"], series["bucketRoundingSeconds"]) == (stored, stored)
    assert "granularity" not in series
    await database.command({"drop": "readings"})
    await _series(
        database, "readings", bucketMaxSpanSeconds=given, bucketRoundingSeconds=stored
    )  # equal once converted
    await database.command({"drop": "readings"})
    await _series(database, "readings", granularity="seconds", bucketMaxSpanSeconds=float(3600) + 0.5)


async def test_a_bucket_span_out_of_range_is_refused_as_the_server_refuses_it(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    # The value is converted to 32 bits first (saturating, NaN is 0) and the message says the result.
    code = 51024 if await client.server_version() < (8, 0) else 2
    low, high = "must be >= 1", "must be <= 31536000"
    for given, rule, shown in [
        (0.5, low, "0"),
        (float("nan"), low, "0"),
        (-1.5, low, "-1"),
        (Decimal("0.5"), low, "0"),
        (-1_000_000_000_000, low, "-2147483648"),
        (5_000_000_000.0, high, "2147483647"),
        (float("inf"), high, "2147483647"),
        (31_536_001.0, high, "31536001"),
        (Decimal("31536000.6"), high, "31536001"),
    ]:
        with pytest.raises(bsonic.CommandError) as refused:
            await _series(database, "readings", bucketMaxSpanSeconds=given, bucketRoundingSeconds=given)
        assert refused.value.code == code, given
        assert (refused.value.message or "").endswith(f"value {rule}, actual value '{shown}'"), (given, refused.value)
    for wrong in ("5", True):
        with pytest.raises(
            bsonic.CommandError, match=r"create\.timeseries\.bucketMaxSpanSeconds' is the wrong type"
        ) as bad:
            await _series(database, "readings", bucketMaxSpanSeconds=wrong, bucketRoundingSeconds=5)
        assert bad.value.code == 14


async def test_a_bucket_span_of_a_collmod_is_checked_for_the_version(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    code = 51024 if await client.server_version() < (8, 0) else 2
    await _series(database, "readings", bucketMaxSpanSeconds=100, bucketRoundingSeconds=100)
    for given in (0, 99_999_999, 0.4):
        with pytest.raises(bsonic.CommandError) as refused:
            await database.command(
                {"collMod": "readings", "timeseries": {"bucketMaxSpanSeconds": given, "bucketRoundingSeconds": given}}
            )
        assert refused.value.code == code, given
    await database.command(
        {"collMod": "readings", "timeseries": {"bucketMaxSpanSeconds": 150.5, "bucketRoundingSeconds": 150.5}}
    )
    listed = await database.command({"listCollections": 1, "filter": {"name": "readings"}})
    assert listed["cursor"]["firstBatch"][0]["options"]["timeseries"]["bucketMaxSpanSeconds"] == 150


async def test_an_aborted_transaction_leaves_system_views_where_a_time_series_collection_was_dropped(
    client: bsonic.Client, database: bsonic.Database, topology: str
) -> None:
    # MongoDB 7.0 and 8.0 keep system.views (and so the database) once a time series collection
    # existed in it, whatever is dropped or aborted after.
    if topology != "replset":
        pytest.skip(
            "a transaction that creates a collection needs a replica set (a sharded 7.0 wants it created first)"
        )
    if await client.server_version() >= (9, 0):
        pytest.skip("9.0 keeps no system.views for a time series collection")
    await _series(database, "readings")
    await database.command({"drop": "readings"})
    async with client.start_session() as session:
        await session.start_transaction()
        await database["created"].insert_one({"_id": 1}, session=session)
        await session.abort_transaction()
    assert await database.list_collection_names() == ["system.views"]
    assert database.name in await client.list_database_names()


async def test_an_expiry_longer_than_the_time_since_1970_is_refused_as_the_server_refuses_it(
    database: bsonic.Database, client: bsonic.Client
) -> None:
    # MongoDB refuses expireAfterSeconds above the seconds since 1970, once it has checked the
    # other options of a create and that no other collection has the name, and in a collMod (72).
    version = await client.server_version()

    def refusal(found: int) -> str:
        if version < (8, 0):
            return "TTL index 'expireAfterSeconds' option must be within an acceptable range, try a lower number"
        # 9.0 leaves out "for time-series collections,"
        return rf"TTL index 'expireAfterSeconds' option cannot exceed time since last epoch \(\d+s\) .*found {found}$"

    since = int(time.time())
    for given in (since + 3600, float(since + 3600), 2**31 - 1, 2**40):
        with pytest.raises(bsonic.CommandError) as refused:
            await database.command({"create": "late", "timeseries": {"timeField": "t"}, "expireAfterSeconds": given})
        assert refused.value.code == 72, given
        assert re.search(refusal(int(given)), refused.value.message or ""), (given, refused.value)
    for options, code, message in [
        ({"timeField": "t", "metaField": "t"}, 72, "'metaField' cannot be the same as 'timeField'"),
        ({"timeField": "t", "bucketMaxSpanSeconds": 5, "bucketRoundingSeconds": 6}, 72, "must be equal to"),
    ]:
        for expiry in (since + 3600, -1):  # the options are checked first
            with pytest.raises(bsonic.CommandError, match=re.escape(message)) as refused:
                await database.command({"create": "late", "timeseries": options, "expireAfterSeconds": expiry})
            assert refused.value.code == code
    await _series(database, "late")
    with pytest.raises(bsonic.CommandError) as exists:  # the name is checked first
        await database.command({"create": "late", "timeseries": {"timeField": "t"}, "expireAfterSeconds": 2**40})
    assert exists.value.code == 48
    for given in (since + 3600, 2**31 - 1):
        with pytest.raises(bsonic.CommandError) as refused:
            await database.command({"collMod": "late", "expireAfterSeconds": given})
        assert refused.value.code == 72, given
        assert re.search(refusal(given), refused.value.message or ""), (given, refused.value)
    with pytest.raises(bsonic.CommandError, match="Accepted value is 'off'") as refused:
        await database.command({"collMod": "late", "expireAfterSeconds": "never"})
    assert refused.value.code == 72
    await database.command({"collMod": "late", "expireAfterSeconds": since - 60})
    await database.command({"create": "early", "timeseries": {"timeField": "t"}, "expireAfterSeconds": since - 60})
    listed = await database.command({"listCollections": 1, "filter": {"name": {"$in": ["late", "early"]}}})
    assert [entry["options"]["expireAfterSeconds"] for entry in listed["cursor"]["firstBatch"]] == [since - 60] * 2


async def test_a_bucket_rounding_other_than_the_span_is_refused_on_create_and_on_collmod(
    database: bsonic.Database,
) -> None:
    # No collection lists a bucketRoundingSeconds other than its bucketMaxSpanSeconds, so what
    # ensure_indexes() compares (bucketMaxSpanSeconds) tells both (#450).
    for options in (
        {"bucketMaxSpanSeconds": 3600, "bucketRoundingSeconds": 60},
        {"bucketMaxSpanSeconds": 60, "bucketRoundingSeconds": 3600},
        {"bucketMaxSpanSeconds": 3600},
        {"bucketRoundingSeconds": 3600},
    ):
        with pytest.raises(
            bsonic.CommandError, match=r"Time-series 'bucketRoundingSeconds' must be equal to 'bucketMaxSpanSeconds'"
        ) as refused:
            await _series(database, "spans", **options)
        assert refused.value.code == 72, options
    await _series(database, "spans", bucketMaxSpanSeconds=3600, bucketRoundingSeconds=3600)
    for options, message in [
        (
            {"bucketMaxSpanSeconds": 7200, "bucketRoundingSeconds": 3600},
            "Timeseries 'bucketRoundingSeconds' needs to be equal to 'bucketMaxSpanSeconds'",
        ),
        (
            {"bucketMaxSpanSeconds": 7200, "bucketRoundingSeconds": 10800},
            "Timeseries 'bucketRoundingSeconds' needs to be equal to 'bucketMaxSpanSeconds'",
        ),
        (
            {"bucketMaxSpanSeconds": 7200},
            "Timeseries 'bucketMaxSpanSeconds' and 'bucketRoundingSeconds' need to be set alongside each other",
        ),
    ]:
        with pytest.raises(bsonic.CommandError, match=re.escape(message)) as refused:
            await database.command({"collMod": "spans", "timeseries": options})
        assert refused.value.code == 72, options
    listed = await database.command({"listCollections": 1, "filter": {"name": "spans"}})
    series = listed["cursor"]["firstBatch"][0]["options"]["timeseries"]
    assert (series["bucketMaxSpanSeconds"], series["bucketRoundingSeconds"]) == (3600, 3600)
