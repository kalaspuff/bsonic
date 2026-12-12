"""What type checkers infer for indexes, shard keys and unique errors (``scripts/check_typing.py``)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Literal, assert_type

import bsonic
from bsonic import Attr, IndexEntry, IndexReport, Query, field, geo


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    org_id: Attr[bsonic.ObjectId]
    number: Attr[int]
    handle: Attr[str | None] = field(default=None, unique=True)
    joined: Attr[datetime] = bsonic.created_at()
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)

    # Class attributes, not fields: no annotation, and the constructor does not take them.
    number_per_org = bsonic.Index("org_id", "number", unique=True)
    newest_first = bsonic.Index("org_id", bsonic.desc("joined"))
    numbered = bsonic.Index("number", partial_filter=bsonic.F("number") > 0, name="numbered")
    forget = bsonic.Index("joined", expire_after=timedelta(days=365), collation={"locale": "en"})


class Article(bsonic.Model, collection="articles"):
    title: Attr[str]
    body: Attr[str]
    place: Attr[geo.Point | None] = field(default=None)
    area: Attr[geo.Geometry | None] = field(default=None)

    search = bsonic.Index(bsonic.text("title"), bsonic.text("body"), weights={"title": 10}, default_language="english")
    by_place = bsonic.Index(bsonic.geosphere("place"))


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[int] = field(default=0)

    shard_key = bsonic.ShardKey("customer_id", "id")


class ActiveMember(
    bsonic.Model,
    collection="active_members",
    view_on=Member,
    pipeline=lambda members: members.match(Member.number > 0).sort(Member.number.desc()),
):
    email: Attr[str]
    number: Attr[int]


class NumberedMember(
    bsonic.Model, collection="numbered_members", view_on=Member, pipeline=bsonic.raw_pipeline([{"$match": {}}])
):
    number: Attr[int]


class PlainView(bsonic.Model, collection="plain_members", view_on=Member):
    email: Attr[str]


class Probe(bsonic.Document):
    name: Attr[str]


class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries(
        "taken_at", meta_field="probe", granularity="minutes", expire_after=timedelta(days=30)
    ),
):
    taken_at: Attr[datetime]
    probe: Attr[Probe]
    celsius: Attr[float]


def declarations() -> None:
    assert_type(bsonic.desc("joined"), tuple[str, Literal[-1]])
    assert_type(bsonic.hashed("id"), tuple[str, Literal["hashed"]])
    assert_type(Member.number_per_org, bsonic.Index)
    assert_type(Order.shard_key, bsonic.ShardKey)
    assert_type(Member.number_per_org.keys, tuple[tuple[str, int | str], ...])
    Member(email="a@example.com", org_id=bsonic.ObjectId(), number=1)
    bsonic.Index({"org_id": 1, "number": -1})
    bsonic.Index([("org_id", 1), ("number", -1)])
    bsonic.ShardKey(bsonic.hashed("customer_id"))

    assert_type(bsonic.text("title"), tuple[str, Literal["text"]])
    assert_type(bsonic.geosphere("place"), tuple[str, Literal["2dsphere"]])
    assert_type(Article.search.weights, Mapping[str, int] | None)
    assert_type(Article.search.default_language, str | None)
    assert_type(Article.search.language_override, str | None)
    bsonic.Index(bsonic.text("title"), weights={"title": 1.5})  # type: ignore[dict-item]
    bsonic.Index(bsonic.text("title"), default_language=None, language_override="idiom")

    bsonic.ShardKey(bsonic.desc("customer_id"))  # type: ignore[arg-type]
    bsonic.Index("email", unique="yes")  # type: ignore[arg-type]
    bsonic.Index("email", expire_after="1d")  # type: ignore[arg-type]
    Member(email="a@example.com", org_id=bsonic.ObjectId(), number=1, number_per_org=None)  # type: ignore[call-arg]


async def deployment(client: bsonic.Client) -> None:
    report = await client.ensure_indexes(Member, Order)
    assert_type(report, IndexReport)
    assert_type(report.created, tuple[IndexEntry, ...])
    entry = report.created[0]
    assert_type(entry.name, str)
    assert_type(entry.collection, str)
    assert_type(entry.keys, Mapping[str, int | str])
    assert_type(await client.ensure_indexes(Member, modify=True), IndexReport)
    assert_type(await client.plan_indexes(Member), IndexReport)
    assert_type(await client.verify_indexes(Member), IndexReport)
    assert_type(await client.verify_indexes(module="myapp.models", strict=True), IndexReport)
    assert_type(await client.shard_collection(Order), None)
    lint = report.warnings[0]
    assert_type(report.warnings, tuple[bsonic.IndexLint, ...])
    assert_type(lint.code, Literal["id_prefix", "redundant", "delete_rule"])
    assert_type(lint.message, str)
    assert_type(lint.other, str | None)
    assert_type(lint.index, str)
    assert_type(bsonic.Index("a", allow="redundant").allow, tuple[Literal["id_prefix", "redundant"], ...])
    bsonic.Index("a", allow=["id_prefix", "redundant"])
    assert issubclass(bsonic.IndexWarning, UserWarning)
    assert_type(await client.ensure_indexes(), IndexReport)  # every declared model
    assert_type(await client.ensure_indexes(module="myapp.models"), IndexReport)
    assert_type(await client.plan_indexes(module=["myapp.models", "myapp.billing"]), IndexReport)
    await client.ensure_indexes(*bsonic.declared_models(module="myapp"), modify=True)
    views = await client.ensure_indexes(ActiveMember, NumberedMember, modify=True)
    assert_type(views.created_collections, tuple[bsonic.CollectionEntry, ...])
    assert_type(views.modified_collections, tuple[bsonic.CollectionEntry, ...])
    created = views.created_collections[0]
    assert_type(created.collection, str)
    assert_type(created.kind, Literal["view", "timeseries"])
    assert_type(created.options, tuple[str, ...])
    assert_type(await ActiveMember.find(client).all(), list[ActiveMember])
    assert_type(bsonic.schema_of(ActiveMember).view_on, type | None)
    series = bsonic.TimeSeries("at", meta_field="source", bucket_max_span=3600, expire_after=timedelta(hours=1))
    assert_type(series.time_field, str)
    assert_type(series.meta_field, str | None)
    assert_type(series.granularity, Literal["seconds", "minutes", "hours"] | None)
    assert_type(series.bucket_max_span, int | None)
    assert_type(series.expire_after, int | None)
    assert_type(series.span, int)
    assert_type(bsonic.schema_of(Reading).timeseries, bsonic.TimeSeries | None)
    await client.ensure_indexes(Reading)
    assert_type(
        await client.model(Reading).update_many(Reading.probe.name == "a", Reading.probe.name.set("b")),
        bsonic.UpdateResult,
    )
    assert_type(
        await client.model(Reading).delete(
            Reading(taken_at=datetime.now(), probe=Probe(name="a"), celsius=1.0), returning=False
        ),
        bool,
    )
    try:
        await client.verify_indexes(ActiveMember)
    except bsonic.CollectionMismatchError as error:
        assert_type(error.collection, str | None)
        assert_type(error.options, tuple[str, ...])

    bsonic.Index("a", allow="duplicate")  # type: ignore[arg-type]
    bsonic.TimeSeries("at", granularity="days")  # type: ignore[arg-type]
    bsonic.TimeSeries("at", "source")  # type: ignore[call-arg]
    await client.ensure_indexes(3)  # type: ignore[arg-type]
    await client.verify_indexes(Member, strict="yes")  # type: ignore[arg-type]
    await client.ensure_indexes(module=3)  # type: ignore[arg-type]
    await client.ensure_indexes(Member, modify="yes")  # type: ignore[arg-type]


def view_keywords() -> None:
    # pyright and ty check a model's class keywords (against its metaclass's __new__), and pyright
    # types a pipeline function's parameter: mypy checks no class keywords of a class whose metaclass
    # is not type's, pyrefly none at all, and ty leaves a lambda's parameters untyped there.
    class Embedded(bsonic.Model, collection="a", view_on=Probe):  # pyright: ignore[reportArgumentType]  # pyright, ty only
        email: Attr[str]

    class Named(bsonic.Model, collection="b", view_on="Member"):  # pyright: ignore[reportArgumentType]  # pyright, ty only
        email: Attr[str]

    class Listed(bsonic.Model, collection="c", view_on=Member, pipeline=[{"$match": {}}]):  # pyright: ignore[reportArgumentType]  # pyright, ty only
        email: Attr[str]

    class Stages(bsonic.Model, collection="d", view_on=Member, pipeline=lambda m: m.to_pipeline()):  # pyright: ignore[reportArgumentType]  # pyright only
        email: Attr[str]

    class Missing(bsonic.Model, collection="e", view_on=Member, pipeline=lambda m: m.nonexistent()):  # pyright: ignore[reportAttributeAccessIssue]  # pyright only
        email: Attr[str]

    def numbered(members: bsonic.Aggregation[dict[str, Any]]) -> bsonic.Aggregation[Any]:
        return members.match(Member.number > 0)

    class Function(bsonic.Model, collection="f", view_on=Member, pipeline=numbered):
        email: Attr[str]


async def repositories(client: bsonic.Client, order_id: bsonic.ObjectId, customer: bsonic.ObjectId) -> None:
    members = client.model(Member)
    created = await members.get_or_create(Member.email == "a@example.com", org_id=customer, number=1)
    assert_type(created, tuple[Member, bool])
    assert_type(members.find().hint(Member.number_per_org), Query[Member])
    orders = client.model(Order)
    assert_type(await orders.get(order_id, customer_id=customer), Order | None)
    assert_type(await orders.get_or_raise(order_id, customer_id=customer), Order)
    assert_type(await orders.exists(order_id, customer_id=customer), bool)
    assert_type(await Order.get(client, order_id, customer_id=customer), Order | None)
    assert_type(await orders.update(order_id, Order.total.increment(), customer_id=customer), Order)
    assert_type(await orders.delete(order_id, customer_id=customer), Order | None)

    await members.get_or_create("email")  # type: ignore[arg-type]
    members.find().hint(3)  # type: ignore[arg-type]


def errors(error: bsonic.UniqueConstraintError, conflict: bsonic.IndexConflictError) -> None:
    assert_type(error.fields, tuple[str, ...])
    assert_type(error.field, str | None)
    assert_type(error.index, str | None)
    assert_type(error.value, Any)
    assert_type(error.model, type | None)
    assert_type(conflict.index, str | None)
    assert_type(conflict.collection, str | None)
