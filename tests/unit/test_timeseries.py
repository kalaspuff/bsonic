"""Time series collections declared on models (``timeseries=``): declarations and writes refused before any request."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, expr, field
from bsonic._core import EncodedValue
from bsonic._joins import compile_join
from bsonic.expressions import compile_filter, compile_update

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


START = datetime(2026, 1, 1, tzinfo=UTC)


class Sensor(bsonic.Document):
    name: Attr[str]
    site: Attr[str] = field(default="lab")


class Station(bsonic.Model, collection="stations"):
    name: Attr[str]


class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor", granularity="minutes", expire_after=86_400),
):
    taken_at: Attr[datetime]
    sensor: Attr[Sensor]
    celsius: Attr[float] = field(default=0.0)


class Sample(bsonic.Model, collection="samples", timeseries=bsonic.TimeSeries("at", meta_field="source")):
    at: Attr[datetime]
    source: Attr[str]


class Flag(bsonic.Model, collection="flags"):
    """A reference to a time series model with a delete rule."""

    sample: Attr[bsonic.Ref[Sample] | None] = field(default=None, on_delete="nullify")


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def declare(timeseries: Any, body: dict[str, Any] | None = None, **keywords: Any) -> type[bsonic.Model]:
    """A model class with a time field and a meta field, declared with ``timeseries`` and ``keywords``."""
    annotations: dict[str, Any] = {"taken_at": Attr[datetime], "sensor": Attr[str], "value": Attr[float]}
    namespace: dict[str, Any] = {"__annotations__": annotations, "__module__": __name__, **(body or {})}
    keywords.setdefault("collection", "declared")
    return cast(
        "type[bsonic.Model]",
        type(bsonic.Model)("Declared", (bsonic.Model,), namespace, timeseries=timeseries, **keywords),
    )


# ---- TimeSeries ----------------------------------------------------------------------------------


def test_time_series_options_are_kept_in_whole_seconds() -> None:
    series = bsonic.TimeSeries("taken_at", meta_field="sensor", expire_after=timedelta(days=1))
    assert (series.time_field, series.meta_field, series.granularity) == ("taken_at", "sensor", None)
    assert (series.bucket_max_span, series.expire_after, series.span) == (None, 86_400, 3_600)
    custom = bsonic.TimeSeries("taken_at", bucket_max_span=timedelta(hours=6))
    assert (custom.bucket_max_span, custom.span) == (21_600, 21_600)
    assert bsonic.TimeSeries("t", granularity="hours").span == 2_592_000
    assert bsonic.TimeSeries("t", expire_after=0).expire_after == 0


@pytest.mark.parametrize(
    ("keywords", "error", "message"),
    [
        ({"time_field": ""}, TypeError, "time_field must be a field name"),
        ({"time_field": "a.b"}, ValueError, "is a path"),
        ({"meta_field": "m.x"}, ValueError, "meta_field 'm.x' is a path"),
        ({"meta_field": "t"}, ValueError, "meta_field and time_field are both 't'"),
        ({"granularity": "days"}, ValueError, 'granularity must be "seconds", "minutes" or "hours"'),
        ({"bucket_max_span": 0}, ValueError, "bucket_max_span must be a positive number of seconds"),
        ({"bucket_max_span": 1.5}, ValueError, "bucket_max_span must be whole seconds"),
        ({"bucket_max_span": 31_536_001}, ValueError, "at most 31536000 seconds"),
        ({"bucket_max_span": 3600, "granularity": "seconds"}, ValueError, "not both"),
        ({"expire_after": -1}, ValueError, "expire_after must be a non-negative number"),
        ({"expire_after": "1d"}, TypeError, "expire_after must be a number of seconds or a timedelta"),
        ({"expire_after": 2**31}, ValueError, "expire_after is at most 2147483647 seconds"),
        # MongoDB refuses an expiry of a time series collection longer than the time since 1970 (72).
        ({"expire_after": 2**31 - 1}, ValueError, r"expire_after is at most the time since 1970 \(\d+ seconds now"),
    ],
)
def test_time_series_options_that_mongodb_refuses_are_refused(
    keywords: dict[str, Any], error: type[Exception], message: str
) -> None:
    given: dict[str, Any] = {"time_field": "t", **keywords}
    with pytest.raises(error, match=message):
        bsonic.TimeSeries(**given)


# ---- declarations --------------------------------------------------------------------------------


def test_a_time_series_model_keeps_its_options_and_subclasses_inherit_them() -> None:
    options = type.__getattribute__(Reading, "__bsonic_options__")
    assert options.timeseries == bsonic.TimeSeries(
        "taken_at", meta_field="sensor", granularity="minutes", expire_after=86_400
    )

    class Outdoor(Reading, entity="outdoor"):
        wind: Attr[float] = field(default=0.0)

    assert type.__getattribute__(Outdoor, "__bsonic_options__").timeseries is options.timeseries
    schema = bsonic.schema_of(Reading)
    assert schema.timeseries is options.timeseries
    assert "time series of 'taken_at' by 'sensor'" in str(schema)
    assert bsonic.schema_of(Station).timeseries is None


@pytest.mark.parametrize(
    ("timeseries", "body", "keywords", "message"),
    [
        ("taken_at", {}, {}, "timeseries takes a bsonic.TimeSeries"),
        (bsonic.TimeSeries("taken"), {}, {}, r"time_field 'taken' names no field of Declared \(did you mean 'taken_at"),
        (bsonic.TimeSeries("taken_at", meta_field="id"), {}, {}, "meta_field 'id' is the id"),
        (bsonic.TimeSeries("value"), {}, {}, r"Declared\.value: the time field .* value is float"),
        (
            bsonic.TimeSeries("taken_at"),
            {"value": field(unique=True)},
            {},
            r"Declared\.value: .* time series collection, and MongoDB refuses unique indexes on one",
        ),
        (
            bsonic.TimeSeries("taken_at"),
            {"by_value": bsonic.Index(bsonic.text("sensor"))},
            {},
            "refuses text indexes on one",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {"expiry": bsonic.Index("taken_at", expire_after=60)},
            {},
            r"TTL indexes unless their partial filter reads the meta field alone on one \(72\): declare it on "
            r"taken_at with a partial filter on sensor alone, or expire documents with TimeSeries\(",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {"expiry": bsonic.Index("taken_at", expire_after=60, partial_filter={"sensor": "a", "value": 1.0})},
            {},
            "TTL indexes unless their partial filter reads the meta field alone",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {
                "expiry": bsonic.Index(
                    "taken_at", expire_after=60, partial_filter={"$and": [{"sensor": "a"}, {"value": {"$gt": 1}}]}
                )
            },
            {},
            "TTL indexes unless their partial filter reads the meta field alone",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {"expiry": bsonic.Index("seen", expire_after=60, partial_filter={"sensor": "a"})},
            {},
            r"refuses TTL indexes of fields other than the time field \(taken_at\) on one \(72\)",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {"by_value": bsonic.Index(bsonic.hashed("value"))},
            {},
            r"refuses hashed keys of its measurement fields .* \(67\): index value ascending",
        ),
        (
            bsonic.TimeSeries("taken_at", meta_field="sensor"),
            {"by_time": bsonic.Index(bsonic.hashed("taken_at"))},
            {},
            r"refuses keys of its time field but ascending and descending ones \(67\)",
        ),
        (
            bsonic.TimeSeries("taken_at"),
            {"shard_key": bsonic.ShardKey("sensor")},
            {},
            "bsonic leaves sharded time series collections out",
        ),
        (
            bsonic.TimeSeries("taken_at"),
            {"version": bsonic.version()},
            {},
            r"bsonic\.version\(\) changes on each update",
        ),
        (
            bsonic.TimeSeries("taken_at"),
            {"changed": bsonic.updated_at()},
            {},
            r"bsonic\.updated_at\(\) changes on each update",
        ),
        (
            bsonic.TimeSeries("taken_at"),
            {},
            {"change_stream_images": True},
            "no change streams of time series collections",
        ),
    ],
)
def test_time_series_declarations_that_mongodb_refuses_are_refused(
    timeseries: Any, body: dict[str, Any], keywords: dict[str, Any], message: str
) -> None:
    annotations: dict[str, Any] = {}
    if "version" in body:
        annotations["version"] = Attr[str]
    if "changed" in body:
        annotations["changed"] = Attr[datetime]
    if "expiry" in body:
        annotations["seen"] = Attr[datetime]
    namespace = dict(body)
    if annotations:
        namespace["__annotations__"] = {
            "taken_at": Attr[datetime],
            "sensor": Attr[str],
            "value": Attr[float],
            **annotations,
        }
    with pytest.raises(TypeError, match=message):
        declare(timeseries, namespace, **keywords)


def test_a_ttl_index_filtered_on_the_meta_field_is_taken() -> None:
    model = declare(
        bsonic.TimeSeries("taken_at", meta_field="sensor"),
        {"expiry": bsonic.Index("taken_at", expire_after=60, partial_filter={"sensor": {"$exists": True}})},
    )
    assert [index.expire_after for index in bsonic.schema_of(model).indexes] == [60]


@pytest.mark.parametrize(
    "partial_filter",
    [
        {"$and": [{"sensor": {"$gt": "a"}}, {"sensor": {"$lt": "m"}}]},
        {"$or": [{"sensor": "a"}, {"sensor": "b"}]},
        {"$and": [{"$or": [{"sensor": "a"}, {"sensor": "b"}]}, {"sensor": {"$exists": True}}]},
    ],
)
def test_a_ttl_index_whose_filter_reads_the_meta_field_alone_through_and_and_or_is_taken(
    partial_filter: dict[str, Any],
) -> None:
    # MongoDB 7.0 and 9.0 take each: every field the filter reads is the meta field.
    model = declare(
        bsonic.TimeSeries("taken_at", meta_field="sensor"),
        {"expiry": bsonic.Index("taken_at", expire_after=60, partial_filter=partial_filter)},
    )
    assert [index.expire_after for index in bsonic.schema_of(model).indexes] == [60]


def test_a_ttl_index_of_a_subclass_is_refused_for_its_entity_scope() -> None:
    # A subclass's indexes cover its entities alone, through a partial filter on the type attribute,
    # a measurement field: the refusal says so, rather than blame the filter as declared.
    message = (
        "Indoor.expiry: Reading's collection is a time series collection, and MongoDB refuses TTL indexes unless "
        "their partial filter reads the meta field alone on one (72), and Indoor's indexes cover its documents "
        "alone through a partial filter on _type, a measurement field: declare it on Reading, or expire documents "
        "with TimeSeries(expire_after=...)"
    )
    with pytest.raises(TypeError, match=re.escape(message)):

        class Indoor(Reading, entity="indoor"):
            expiry = bsonic.Index("taken_at", expire_after=60, partial_filter={"sensor": "a"})

    # Where its own filter is refused on the root too (empty, or reading a measurement field), the
    # general message says what the filter needs.
    general = r"Outdoor\.expiry: .* reads the meta field alone on one \(72\): declare it on taken_at with a partial"
    for partial in ({}, {"celsius": 1.0}, {"sensor": "a", "celsius": 1.0}):
        with pytest.raises(TypeError, match=general):

            class Outdoor(Reading, entity="outdoor"):
                expiry = bsonic.Index("taken_at", expire_after=60, partial_filter=partial or None)


def test_hashed_keys_of_the_meta_field_and_2dsphere_keys_of_measurement_fields_are_taken() -> None:
    model = declare(
        bsonic.TimeSeries("taken_at", meta_field="sensor"),
        {"by_sensor": bsonic.Index(bsonic.hashed("sensor")), "by_time": bsonic.Index(bsonic.desc("taken_at"))},
    )
    assert [index.keys for index in bsonic.schema_of(model).indexes] == [(("sensor", "hashed"),), (("taken_at", -1),)]


def test_timeseries_is_declared_where_the_collection_is_and_on_models_only() -> None:
    with pytest.raises(TypeError, match=r"timeseries= is declared where the collection is"):

        class Sub(Station, timeseries=bsonic.TimeSeries("taken_at")):  # type: ignore[call-arg]
            taken_at: Attr[datetime]

    with pytest.raises(TypeError, match="timeseries= is for models"):

        class Embedded(bsonic.Document, timeseries=bsonic.TimeSeries("taken_at")):  # type: ignore[call-arg]
            taken_at: Attr[datetime]

    with pytest.raises(TypeError, match=r"a view \(view_on=\) or a time series collection \(timeseries=\), not both"):
        declare(bsonic.TimeSeries("taken_at"), view_on=Station)


def test_delete_rules_other_than_deny_are_refused_on_a_time_series_model() -> None:
    for rule in ("cascade", "nullify"):
        with pytest.raises(TypeError, match=rf"on_delete='{rule}' writes Logged's documents .* \(263\)"):

            class Logged(  # type: ignore[call-arg]
                bsonic.Model, collection="logged", timeseries=bsonic.TimeSeries("taken_at")
            ):
                taken_at: Attr[datetime]
                station: Attr[bsonic.Ref[Station] | None] = field(default=None, on_delete=rule)

    class Denied(bsonic.Model, collection="denied", timeseries=bsonic.TimeSeries("taken_at")):
        taken_at: Attr[datetime]
        station: Attr[bsonic.Ref[Station]] = field(on_delete="deny")

    assert bsonic.schema_of(Denied).fields["station"].on_delete == "deny"


class Post(bsonic.Model, collection="posts"):
    title: Attr[str] = field(default="")


class Photo(bsonic.Model, collection="photos"):
    url: Attr[str] = field(default="")


class Source(bsonic.Document):
    name: Attr[str]
    of: Attr[list[bsonic.Ref[Post] | bsonic.Ref[Photo]]] = field(default_factory=list)


def test_a_meta_field_that_holds_a_union_of_references_is_refused() -> None:
    # MongoDB stores the meta field's documents with their fields sorted ({"id", "model"}), and a
    # union of references is read and joined as {"model", "id"}, in that order: its documents
    # could never be read back (#412).
    message = r"meta field .* sorted by name.* \{\"model\": name, \"id\": id\}, in that order"
    with pytest.raises(TypeError, match=rf"Viewed\.on: .*{message}"):

        class Viewed(bsonic.Model, collection="viewed", timeseries=bsonic.TimeSeries("at", meta_field="on")):
            at: Attr[datetime]
            on: Attr[bsonic.Ref[Post] | bsonic.Ref[Photo] | None] = field(default=None)

    with pytest.raises(TypeError, match=rf"Tagged\.source: .*{message}"):

        class Tagged(bsonic.Model, collection="tagged", timeseries=bsonic.TimeSeries("at", meta_field="source")):
            at: Attr[datetime]
            source: Attr[Source]

    # Also as a member of a plain union, and in a plain union's embedded document.
    with pytest.raises(TypeError, match=rf"Mixed\.on: .*{message}"):

        class Mixed(bsonic.Model, collection="mixed", timeseries=bsonic.TimeSeries("at", meta_field="on")):
            at: Attr[datetime]
            on: Attr[list[bsonic.Ref[Post] | bsonic.Ref[Photo]] | str] = field(default="")

    with pytest.raises(TypeError, match=rf"Either\.source: .*{message}"):

        class Either(bsonic.Model, collection="either", timeseries=bsonic.TimeSeries("at", meta_field="source")):
            at: Attr[datetime]
            source: Attr[Source | str] = field(default="")

    # A reference to one model is stored as its id, and a union beside the meta field is stored as given.
    class Seen(bsonic.Model, collection="seen", timeseries=bsonic.TimeSeries("at", meta_field="post")):
        at: Attr[datetime]
        post: Attr[bsonic.Ref[Post]]
        on: Attr[bsonic.Ref[Post] | bsonic.Ref[Photo] | None] = field(default=None)

    assert bsonic.schema_of(Seen).fields["on"].type is not None


def test_pydantic_models_declare_time_series_collections_too() -> None:
    pydantic = pytest.importorskip("pydantic")
    assert pydantic

    class Sample(bsonic.PydanticModel, collection="samples", timeseries=bsonic.TimeSeries("at", meta_field="source")):
        at: datetime
        source: str
        value: float

    assert bsonic.schema_of(Sample).timeseries == bsonic.TimeSeries("at", meta_field="source")
    with pytest.raises(TypeError, match=r"Sample\.put\(\): Sample's collection is a time series collection"):
        bsonic.Client(URI).model(Sample)._refuse_timeseries("put", "and so on")


# ---- writes --------------------------------------------------------------------------------------


def reading() -> Reading:
    return Reading.from_document({"_id": bsonic.ObjectId(), "taken_at": START, "sensor": {"name": "a"}})


async def test_writes_that_mongodb_refuses_on_a_time_series_collection_are_refused_before_any_request(
    client: bsonic.Client,
) -> None:
    readings = client.model(Reading)
    stored = reading()
    calls = [
        ("put", "replaces no document", lambda: readings.put(stored)),
        ("save", "updates no single document", lambda: readings.save(stored)),
        ("update", "updates no single document", lambda: readings.update(stored.id, Reading.celsius.set(2.0))),
        ("update", "updates no single document", lambda: readings.update(stored, Reading.celsius.set(2.0))),
        (
            "find_one_and_update",
            "updates no single document",
            lambda: readings.find_one_and_update(Reading.celsius > 0, Reading.sensor.name.set("b")),
        ),
        ("find_one_and_delete", "refuses findAndModify", lambda: readings.find_one_and_delete(Reading.celsius > 0)),
        (
            "get_or_create",
            "refuses findAndModify",
            lambda: readings.get_or_create(Reading.sensor.name == "a", taken_at=START, sensor=Sensor(name="a")),
        ),
        ("delete", r"delete\(returning=False\) sends deleteOne", lambda: readings.delete(stored)),
        (
            "update_many",
            "upserts no document",
            lambda: readings.update_many(Reading.sensor.name == "a", Reading.sensor.name.set("b"), upsert=True),
        ),
        (
            "update_many",
            "by a filter on its meta field 'sensor' alone, and this one reads 'celsius'",
            lambda: readings.update_many(Reading.celsius > 0, Reading.sensor.name.set("b")),
        ),
        (
            "update_many",
            r"reads \$expr",
            lambda: readings.update_many(
                bsonic.raw_filter({"$expr": {"$eq": ["$sensor.name", "a"]}}), Reading.sensor.name.set("b")
            ),
        ),
        (
            "update_many",
            "updates its meta field 'sensor' alone of its documents, and this update changes 'celsius'",
            lambda: readings.update_many(Reading.sensor.name == "a", Reading.celsius.set(1.0)),
        ),
        (
            "update_many",
            "no pipeline update",
            lambda: readings.update_many(
                Reading.sensor.name == "a", cast("Any", bsonic.raw_pipeline([{"$set": {"sensor.name": "b"}}]))
            ),
        ),
    ]
    for method, why, call in calls:
        with pytest.raises(TypeError, match=rf"Reading\.{method}\(\): Reading's collection is a time series .*{why}"):
            await call()
    with bsonic.use(client), pytest.raises(TypeError, match=r"Reading\.delete\(\): .* sends deleteOne"):
        await stored.delete()
    with pytest.raises(TypeError, match=r"watch\(\) of Reading: .* no change streams"):
        readings.watch()


async def test_a_transaction_takes_only_deletes_of_one_document_of_a_time_series_collection() -> None:
    async with bsonic.testing.memory_client() as client:
        stored = reading()
        steps = [
            ("create", lambda tx: tx.create(reading())),
            ("put", lambda tx: tx.put(stored)),
            ("update_many", lambda tx: tx.update_many(Reading.sensor.name == "a", Reading.sensor.name.set("b"))),
            ("delete_many", lambda tx: tx.delete_many(Reading.sensor.name == "a")),
        ]
        for method, step in steps:
            with pytest.raises(TypeError, match=rf"tx\.{method}\(\) of Reading: .* but the delete of one document"):
                async with client.transaction() as tx:
                    step(tx)
        async with client.transaction() as tx:
            tx.delete(stored)  # registered: MongoDB takes the delete of one document in a transaction
        async with client.start_session() as session:
            await session.start_transaction()
            with pytest.raises(TypeError, match=r"Reading\.create\(\): .* in a transaction"):
                await session.model(Reading).create(reading())
            with pytest.raises(TypeError, match=r"Reading\.delete_many\(\): .* in a transaction"):
                await session.model(Reading).delete_many(Reading.sensor.name == "a")
            await session.abort_transaction()


async def test_a_delete_of_many_time_series_documents_with_rules_is_refused_in_their_transaction(
    client: bsonic.Client,
) -> None:
    samples = client.model(Sample)
    calls = [
        ("delete_many", lambda: samples.delete_many(Sample.source == "a")),
        (r"find\(\.\.\.\)\.delete", lambda: samples.find(Sample.source == "a").delete()),
    ]
    for method, call in calls:
        with pytest.raises(
            TypeError,
            match=rf"Sample\.{method}\(\): Sample's collection is a time series collection, and Flag\.sample "
            r"\(on_delete='nullify'\) refers to it, .* \(263\): say atomic=False .* or rules=False",
        ):
            await call()
    async with bsonic.testing.memory_client() as memory, memory.start_session() as session:
        await session.start_transaction()
        # In the application's transaction, refused before the ids are read, whatever atomic= says.
        for method, call in [
            ("delete_many", lambda: session.model(Sample).delete_many(Sample.source == "a", atomic=False)),
            (r"find\(\.\.\.\)\.delete", lambda: session.model(Sample).find(Sample.source == "a").delete()),
        ]:
            with pytest.raises(TypeError, match=rf"Sample\.{method}\(\): .* in a transaction"):
                await call()
        await session.abort_transaction()


async def test_a_batch_writer_refuses_a_replacement_of_a_time_series_document() -> None:
    async with bsonic.testing.memory_client() as client:
        with pytest.raises(TypeError, match=r"Reading\.put\(\): .* replaces no document"):
            async with client.batch_writer() as batch:
                batch.put(reading())


async def test_plan_indexes_reports_the_time_series_collection_to_create() -> None:
    async with bsonic.testing.memory_client(default_database="lab") as client:
        report = await client.plan_indexes(Reading)
        assert report.created_collections == (bsonic.CollectionEntry("lab.readings", "timeseries"),)


class Pinged(bsonic.Model, collection="pinged", timeseries=bsonic.TimeSeries("at", meta_field="station")):
    at: Attr[datetime]
    station: Attr[bsonic.Ref[Station]] = field(on_delete="deny")
    origin: Attr[bsonic.Ref[Station] | None] = field(default=None, on_delete="deny")


async def test_a_delete_rule_on_the_meta_field_is_served_by_the_index_mongodb_creates() -> None:
    # MongoDB creates an index of the meta and time fields with the collection, which a rule's
    # reads of the meta field use: no lint asks for another (field(index=True) would duplicate it).
    async with bsonic.testing.memory_client(default_database="lab") as client:
        with pytest.warns(bsonic.IndexWarning) as warned:
            report = await client.plan_indexes(Pinged)
    assert [(lint.index, lint.code) for lint in report.warnings] == [("origin_1", "delete_rule")]
    assert len(warned) == 1


async def test_models_of_one_collection_must_declare_the_same_time_series_options() -> None:
    class Minutely(bsonic.Model, collection="samples", timeseries=bsonic.TimeSeries("at", granularity="minutes")):
        at: Attr[datetime]

    class Hourly(bsonic.Model, collection="samples", timeseries=bsonic.TimeSeries("at", granularity="hours")):
        at: Attr[datetime]

    class Expiring(
        bsonic.Model, collection="samples", timeseries=bsonic.TimeSeries("at", granularity="minutes", expire_after=60)
    ):
        at: Attr[datetime]

    class Same(bsonic.Model, collection="samples", timeseries=bsonic.TimeSeries("at", granularity="minutes")):
        at: Attr[datetime]

    async with bsonic.testing.memory_client(default_database="lab") as client:
        for models in ((Minutely, Hourly), (Hourly, Minutely), (Minutely, Expiring), (Expiring, Minutely)):
            with pytest.raises(TypeError, match="declares the same collection otherwise: declare the same timeseries="):
                await client.plan_indexes(*models)
        report = await client.plan_indexes(Minutely, Same)
        assert report.created_collections == (bsonic.CollectionEntry("lab.samples", "timeseries"),)


# ---- the meta field's documents, sorted as MongoDB stores them (#412) ------------------------------


class Spot(bsonic.Document):
    z: Attr[int]
    B: Attr[int]


class Probe(bsonic.Document):
    site: Attr[str]
    name: Attr[str]
    spots: Attr[list[Spot]] = field(default_factory=list)
    labels: Attr[dict[str, Spot]] = field(default_factory=dict)


class Measured(bsonic.Model, collection="measured", timeseries=bsonic.TimeSeries("at", meta_field="probe")):
    at: Attr[datetime]
    probe: Attr[Probe] = field(stored_name="p")
    spot: Attr[Spot | None] = field(default=None)


class Located(bsonic.Model, collection="located"):
    """A model of a plain collection, whose documents keep the order their class declares."""

    probe: Attr[Probe]
    measured: Attr[bsonic.Ref[Measured] | None] = field(default=None)


def keys(value: Any) -> Any:
    """The keys of every document in a decoded value, in order (the values of other types as they are)."""
    if isinstance(value, EncodedValue):
        value = value.decode()
    if isinstance(value, dict):
        return [(key, keys(part)) for key, part in value.items()]
    if isinstance(value, list):
        return [keys(part) for part in value]
    return value


PROBE = Probe(site="roof", name="a", spots=[Spot(z=1, B=2)], labels={"y": Spot(z=3, B=4)})
SORTED = [
    ("labels", [("y", [("B", 4), ("z", 3)])]),
    ("name", "a"),
    ("site", "roof"),
    ("spots", [[("B", 2), ("z", 1)]]),
]


def test_conditions_on_the_meta_field_compare_its_documents_with_their_fields_sorted() -> None:
    filters = [
        (compile_filter(Measured.probe == PROBE, Measured), "p", "$eq"),
        (compile_filter(Measured.probe != PROBE, Measured), "p", "$ne"),
        (compile_filter((Measured.probe == PROBE) | (Measured.at > START), Measured)["$or"][0], "p", "$eq"),
        (compile_filter(~(Measured.probe == PROBE), Measured)["p"], "$not", "$eq"),
        (
            compile_filter(~((Measured.probe == PROBE) & (Measured.at > START)), Measured)["$nor"][0]["$and"][0],
            "p",
            "$eq",
        ),
    ]
    for compiled, key, operator in filters:
        assert keys(compiled[key][operator]) == SORTED
    (listed,) = compile_filter(Measured.probe.is_in([PROBE]), Measured)["p"]["$in"]
    assert keys(listed) == SORTED
    compiled = compile_filter(Measured.probe.labels["y"] == Spot(z=3, B=4), Measured)
    assert keys(compiled["p.labels.y"]["$eq"]) == [("B", 4), ("z", 3)]
    compiled = compile_filter(Measured.probe.spots.contains(Spot(z=1, B=2)), Measured)
    assert keys(compiled["p.spots"]["$eq"]) == [("B", 2), ("z", 1)]
    # Another field of the model (a measurement), and the meta field of a plain model, keep their order.
    assert keys(compile_filter(Measured.spot == Spot(z=1, B=2), Measured)["spot"]["$eq"]) == [("z", 1), ("B", 2)]
    assert keys(compile_filter(Located.probe == PROBE, Located)["probe"]["$eq"])[0] == ("site", "roof")


def update(compiled: Any) -> dict[str, dict[str, Any]]:
    assert isinstance(compiled.update, dict)
    return compiled.update


def test_updates_of_the_meta_field_set_its_documents_with_their_fields_sorted() -> None:
    compiled = compile_update([Measured.probe.set(PROBE)], Measured)
    assert keys(update(compiled)["$set"]["p"]) == SORTED
    compiled = compile_update([Measured.probe.spots.push(Spot(z=1, B=2))], Measured)
    assert keys(update(compiled)["$push"]["p.spots"]) == [("$each", [[("B", 2), ("z", 1)]])]
    compiled = compile_update(
        [Measured.probe.spots.where(lambda spot: spot == Spot(z=1, B=2)).set(Spot(z=5, B=6))], Measured
    )
    (value,) = update(compiled)["$set"].values()
    assert keys(value) == [("B", 6), ("z", 5)]
    assert [keys(part) for array_filter in compiled.array_filters for part in array_filter.values()] == [
        [("$eq", [("B", 2), ("z", 1)])]
    ]
    compiled = compile_update([Located.probe.set(PROBE)], Located)
    assert keys(update(compiled)["$set"]["probe"])[0] == ("site", "roof")


def test_an_aggregation_and_a_join_compare_the_meta_field_with_its_documents_sorted(client: bsonic.Client) -> None:
    pipeline = client.model(Measured).aggregate().match(Measured.probe == PROBE).to_pipeline()
    assert keys(pipeline[0]["$match"]["p"]["$eq"]) == SORTED
    query = client.model(Located).find().join(Located.measured, Measured.probe == PROBE)
    (join,) = query._joins
    compiled = compile_join(join)
    assert compiled is not None
    assert keys(compiled["p"]["$eq"]) == SORTED


class Card(bsonic.Document):
    kind: Attr[str] = field(stored_name="_id")
    count: Attr[int]


def test_expressions_compare_the_meta_field_with_its_documents_sorted(client: bsonic.Client) -> None:
    # The constants that an expression compares the meta field with, or that an if_null() or a
    # cond() gives in its place, are sorted as its stored documents are (#450).
    spot = Spot(z=1, B=2)
    (left, right) = compile_filter(Measured.probe.if_null(PROBE) == PROBE, Measured)["$expr"]["$eq"]
    assert keys(left["$ifNull"][1]["$literal"]) == SORTED
    assert keys(right["$literal"]) == SORTED
    (left, _) = compile_filter(expr.cond(Measured.probe == PROBE, then=1, otherwise=0) == 1, Measured)["$expr"]["$eq"]
    assert keys(left["$cond"]["if"]["$eq"][1]["$literal"]) == SORTED
    (left, _) = compile_filter(expr.cond(Measured.probe.is_in([PROBE]), then=1, otherwise=0) == 1, Measured)["$expr"][
        "$eq"
    ]
    assert [keys(value) for value in left["$cond"]["if"]["$in"][1]["$literal"]] == [SORTED]
    (left, right) = compile_filter(
        expr.cond(Measured.at > START, then=Measured.probe, otherwise=PROBE) != PROBE, Measured
    )["$expr"]["$ne"]
    assert keys(left["$cond"]["else"]["$literal"]) == SORTED
    assert keys(right["$literal"]) == SORTED
    (_, right) = compile_filter(Measured.probe.labels["y"].if_null(spot) == spot, Measured)["$expr"]["$eq"]
    assert keys(right["$literal"]) == [("B", 2), ("z", 1)]
    # Under & and |, and in an aggregation's match(), group() and project().
    condition = (Measured.probe.if_null(PROBE) == PROBE) | (Measured.at > START)
    (compared, _) = compile_filter(condition, Measured)["$or"]
    assert keys(compared["$expr"]["$eq"][1]["$literal"]) == SORTED
    pipeline = (
        client.model(Measured)
        .aggregate()
        .match(Measured.probe.if_null(PROBE) == PROBE)
        .group(expr.cond(Measured.probe == PROBE, then="a", otherwise="b"), count=bsonic.count())
        .to_pipeline()
    )
    assert keys(pipeline[0]["$match"]["$expr"]["$eq"][1]["$literal"]) == SORTED
    assert keys(pipeline[1]["$group"]["_id"]["$cond"]["if"]["$eq"][1]["$literal"]) == SORTED
    pipeline = (
        client.model(Measured)
        .aggregate()
        .project(Card, kind=expr.cond(Measured.probe == PROBE, then="a", otherwise="b"), count=bsonic.F("x"))
        .to_pipeline()
    )
    assert keys(pipeline[0]["$project"]["_id"]["$cond"]["if"]["$eq"][1]["$literal"]) == SORTED
    # Another field of the model (a measurement), and the meta field of a plain model, keep their order.
    (_, right) = compile_filter(Measured.spot.if_null(spot) == spot, Measured)["$expr"]["$eq"]
    assert keys(right["$literal"]) == [("z", 1), ("B", 2)]
    (_, right) = compile_filter(Located.probe.if_null(PROBE) == PROBE, Located)["$expr"]["$eq"]
    assert keys(right["$literal"])[0] == ("site", "roof")
    # After a group(), the documents are no longer the collection's.
    pipeline = (
        client.model(Measured)
        .aggregate()
        .group(Measured.probe, count=bsonic.count())
        .match(bsonic.F("_id").if_null(PROBE) == PROBE)
        .to_pipeline()
    )
    assert keys(pipeline[1]["$match"]["$expr"]["$eq"][1]["$literal"])[0] == ("site", "roof")


class Recent(
    bsonic.Model,
    collection="recent",
    view_on=Measured,
    pipeline=lambda measured: measured.match(Measured.at > START),
):
    """A view of a time series collection: it reads the meta field as the collection stores it."""

    at: Attr[datetime]
    probe: Attr[Probe] = field(stored_name="p")
    spot: Attr[Spot | None] = field(default=None)


class Latest(bsonic.Model, collection="latest", view_on=Recent):
    """A view of that view."""

    probe: Attr[Probe] = field(stored_name="p")


class Renamed(bsonic.Model, collection="renamed", view_on=Measured):
    """A view whose model names no field as the meta field is stored: none of its fields is sorted."""

    probe: Attr[Probe]


class Watched(bsonic.Model, collection="watched"):
    recent: Attr[bsonic.Ref[Recent] | None] = field(default=None)


def test_an_aggregation_compares_the_meta_field_of_the_documents_it_looked_up_with_its_documents_sorted(
    client: bsonic.Client,
) -> None:
    looked_up = client.model(Located).aggregate().lookup(Located.measured, into="m").unwind(bsonic.F("m"))
    pipeline = looked_up.match(Measured.probe == PROBE).match(Located.probe == PROBE).to_pipeline()
    assert keys(pipeline[-2]["$match"]["m.p"]["$eq"]) == SORTED
    assert keys(pipeline[-1]["$match"]["probe"]["$eq"])[0] == ("site", "roof")  # Located's own: as declared
    by_paths = client.model(Located).aggregate().lookup(Measured, local=Located.id, foreign=Measured.spot, into="n")
    pipeline = by_paths.match(Measured.probe.spots.contains(Spot(z=1, B=2))).to_pipeline()
    assert keys(pipeline[-1]["$match"]["n.p.spots"]["$eq"]) == [("B", 2), ("z", 1)]
    pipeline = (
        client.model(Located)
        .aggregate()
        .lookup(Located.measured, into="probe")
        .match(Measured.probe == PROBE)
        .to_pipeline()
    )
    assert keys(pipeline[-1]["$match"]["probe.p"]["$eq"]) == SORTED


class Hit(bsonic.Model, collection="hits"):
    hit: Attr[int] = field(default=0)


def test_group_and_project_compare_the_meta_field_of_looked_up_documents_with_its_documents_sorted(
    client: bsonic.Client,
) -> None:
    looked_up = client.model(Located).aggregate().lookup(Located.measured, into="m").unwind(bsonic.F("m"))
    hit = expr.cond(Measured.probe == PROBE, then=1, otherwise=0)
    grouped = looked_up.group(hit, count=bsonic.count()).to_pipeline()
    assert keys(grouped[-1]["$group"]["_id"]["$cond"]["if"]["$eq"][1]["$literal"]) == SORTED
    projected = looked_up.project(Hit, hit=hit).to_pipeline()
    assert keys(projected[-1]["$project"]["hit"]["$cond"]["if"]["$eq"][1]["$literal"]) == SORTED


def test_a_view_of_a_time_series_collection_compares_the_meta_field_with_its_documents_sorted(
    client: bsonic.Client,
) -> None:
    assert keys(compile_filter(Recent.probe == PROBE, Recent)["p"]["$eq"]) == SORTED
    assert keys(compile_filter(Recent.probe.spots.contains(Spot(z=1, B=2)), Recent)["p.spots"]["$eq"]) == [
        ("B", 2),
        ("z", 1),
    ]
    assert keys(compile_filter(Latest.probe == PROBE, Latest)["p"]["$eq"]) == SORTED
    assert keys(compile_filter(Recent.spot == Spot(z=1, B=2), Recent)["spot"]["$eq"]) == [("z", 1), ("B", 2)]
    assert keys(compile_filter(Renamed.probe == PROBE, Renamed)["probe"]["$eq"])[0] == ("site", "roof")
    pipeline = client.model(Recent).aggregate().match(Recent.probe == PROBE).to_pipeline()
    assert keys(pipeline[0]["$match"]["p"]["$eq"]) == SORTED
    (join,) = client.model(Watched).find().join(Watched.recent, Recent.probe == PROBE)._joins
    compiled = compile_join(join)
    assert compiled is not None
    assert keys(compiled["p"]["$eq"]) == SORTED


def test_a_comparison_of_the_meta_field_s_documents_with_another_field_is_refused() -> None:
    # The meta field's documents are stored with their fields sorted, another field's as declared:
    # no constant to sort, so such a comparison could never find what it means (#466).
    refused = r"the meta field .* stores its embedded documents with their fields sorted .* compare their fields one"
    for build in (
        lambda: Measured.probe.spots[0] == Measured.spot,
        lambda: Measured.spot != Measured.probe.spots[0],
        lambda: Measured.probe.labels["x"] == Measured.spot,
        lambda: Measured.spot.if_null(Spot(z=0, B=0)) == Measured.probe.labels["x"],
        lambda: Measured.probe.labels["x"].if_null(Spot(z=0, B=0)) == Measured.spot,
        lambda: Recent.probe.spots[0] == Recent.spot,  # a view reads them as the collection stores them
        lambda: expr.cond(Measured.probe.spots[0] == Measured.spot, then=1, otherwise=0),
        # an if_null() or a cond() that gives the meta field's documents or another field's
        lambda: Measured.probe.labels["x"].if_null(Measured.spot) == Spot(z=0, B=0),
        lambda: expr.cond(Measured.at > START, then=Measured.probe.spots[0], otherwise=Measured.spot) != Spot(z=0, B=0),
    ):
        with pytest.raises(TypeError, match=refused):
            build()
    # Fields of the documents, documents of the meta field alone, and constants compare as before.
    assert isinstance(Measured.probe.spots[0].z == Measured.spot.z, bsonic.Condition)
    assert isinstance(Measured.probe.spots[0] == Measured.probe.labels["x"], bsonic.Condition)
    assert isinstance(Measured.probe == PROBE, bsonic.Condition)
    assert isinstance(Located.probe.spots[0] == Measured.spot, bsonic.Condition)  # not a meta field
    assert isinstance(Measured.probe.labels["x"].if_null(Spot(z=0, B=0)) == Spot(z=1, B=1), bsonic.Condition)
    assert isinstance(Measured.probe.labels["x"].if_null(Measured.probe.spots[0]) == Spot(z=1, B=1), bsonic.Condition)
    assert isinstance(Measured.probe.site.if_null(Measured.probe.name) == Measured.probe.name, bsonic.Condition)
    assert isinstance(Measured.probe.site == Located.probe.site, bsonic.Condition)  # no documents
    # An element's path (where(), elem_match()) is refused as before: $expr reads the document's fields.
    for build in (
        lambda: Measured.probe.spots.where(lambda spot: spot == Measured.spot),
        lambda: Measured.probe.spots.elem_match(lambda spot: spot == Measured.probe.spots[0]),
    ):
        with pytest.raises(TypeError, match="element"):
            build()


async def test_an_update_whose_filter_compares_the_meta_field_with_documents_in_a_list_is_refused(
    client: bsonic.Client,
) -> None:
    measured = client.model(Measured)
    for condition, key in (
        (Measured.probe == PROBE, "p"),
        (Measured.probe.is_in([Probe(site="roof", name="a")]), "p"),
        (Measured.probe.spots.contains_all([Spot(z=1, B=2)]), "p.spots"),
        (Measured.probe.spots.elem_match((Spot.z == 1) | (Spot.B == 2)), "p.spots"),
        ((Measured.probe.name == "b") | (Measured.probe.spots == [Spot(z=1, B=2)]), "p.spots"),
    ):
        with pytest.raises(
            TypeError, match=rf"update_many\(\): .* compares '{re.escape(key)}' with documents in a list"
        ):
            await measured.update_many(condition, Measured.probe.name.set("b"))
