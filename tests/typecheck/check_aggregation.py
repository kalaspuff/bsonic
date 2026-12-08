"""What type checkers infer for aggregations of models (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any, assert_type

from pydantic import BaseModel

import bsonic
from bsonic import Accumulator, Aggregation, AggregationCursor, Attr, F, expr, field


class Address(bsonic.Document):
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    name: Attr[str]
    age: Attr[int | None] = field(default=None)
    score: Attr[float] = field(default=0.0)
    balance: Attr[Decimal] = field(default=Decimal(0))
    online: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[float]


class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")
    users: Attr[int]


class Line(BaseModel):
    city: str
    users: int


def accumulators() -> None:
    assert_type(bsonic.count(), Accumulator[int])
    assert_type(bsonic.sum(User.age), Accumulator[int])
    assert_type(bsonic.sum(User.score), Accumulator[float])
    assert_type(bsonic.sum(User.balance), Accumulator[Decimal])
    assert_type(bsonic.sum(User.online), Accumulator[timedelta])
    assert_type(bsonic.avg(User.age), Accumulator[float | None])
    assert_type(bsonic.avg(User.balance), Accumulator[Decimal | None])
    assert_type(bsonic.min(User.age), Accumulator[int | None])
    assert_type(bsonic.max(User.name), Accumulator[str | None])
    assert_type(bsonic.first(User.name), Accumulator[str | None])
    assert_type(bsonic.last(User), Accumulator[User])
    assert_type(bsonic.push(User.age), Accumulator[list[int | None]])
    assert_type(bsonic.push(Order), Accumulator[list[Order]])
    assert_type(bsonic.add_to_set(User.tags), Accumulator[list[list[str]]])
    bsonic.sum(User.name)  # type: ignore[arg-type]
    bsonic.avg(User.online)  # type: ignore[arg-type]
    bsonic.min("$age")  # type: ignore[arg-type]
    bsonic.add_to_set(User)  # type: ignore[arg-type]


def accumulators_of_expressions(users: Aggregation[dict[str, Any]]) -> None:
    assert_type(bsonic.sum(User.score * 2), Accumulator[float])
    assert_type(bsonic.sum(User.balance + 1), Accumulator[Decimal])
    assert_type(bsonic.avg(User.score * 2), Accumulator[float | None])
    assert_type(bsonic.max(User.score + 1), Accumulator[float | None])
    assert_type(bsonic.first(expr.upper(User.name)), Accumulator[str | None])
    assert_type(bsonic.push(expr.lower(User.name)), Accumulator[list[str]])
    assert_type(bsonic.push(User.age + 1), Accumulator[list[int | None]])
    assert_type(bsonic.add_to_set(User.age.if_null(0)), Accumulator[list[int]])
    assert_type(users.group(User.age + 1, total=bsonic.sum(User.score * 2)), Aggregation[dict[str, Any]])
    assert_type(users.group({"age": User.age + 1, "name": User.name}), Aggregation[dict[str, Any]])
    assert_type(users.project(CityStats, users=User.age.if_null(0) + 1), Aggregation[CityStats])
    bsonic.sum(expr.lower(User.name))  # type: ignore[arg-type]
    bsonic.avg(User.online + User.online)  # type: ignore[arg-type]
    users.group(User.score > User.age.if_null(0))  # type: ignore[arg-type]


async def aggregations(client: bsonic.Client, session: bsonic.Session, name: str) -> None:
    users = client.model(User).aggregate()
    assert_type(users, Aggregation[dict[str, Any]])
    assert_type(User.aggregate(client), Aggregation[dict[str, Any]])
    assert_type(User.aggregate(session), Aggregation[dict[str, Any]])
    assert_type(session.model(User).aggregate(), Aggregation[dict[str, Any]])
    assert_type(User.aggregate(client, bsonic.raw_pipeline([{"$sample": {"size": 1}}])), Aggregation[dict[str, Any]])
    # Without a client (bsonic.use(), bsonic.set_default_client()): the same results.
    assert_type(User.aggregate(), Aggregation[dict[str, Any]])
    assert_type(User.aggregate(bsonic.raw_pipeline([{"$sample": {"size": 1}}])), Aggregation[dict[str, Any]])
    assert_type(User.aggregate(pipeline=bsonic.raw_pipeline([{"$sample": {"size": 1}}])), Aggregation[dict[str, Any]])
    assert_type(User.aggregate().group(User.address.city, users=bsonic.count()).into(CityStats), Aggregation[CityStats])
    User.aggregate(None)  # type: ignore[call-overload]
    User.aggregate("client")  # type: ignore[call-overload]
    User.aggregate(client, client)  # type: ignore[call-overload]
    matched = users.match(User.age >= 18).sort(User.age.desc(), User.name).skip(1).limit(10)
    assert_type(matched, Aggregation[dict[str, Any]])
    grouped = matched.group(User.address.city, users=bsonic.count(), average=bsonic.avg(User.age))
    assert_type(grouped, Aggregation[dict[str, Any]])
    assert_type(users.group({"city": User.address.city}), Aggregation[dict[str, Any]])
    assert_type(users.group(None, users=bsonic.count()), Aggregation[dict[str, Any]])
    stats = grouped.into(CityStats)
    assert_type(stats, Aggregation[CityStats])
    assert_type(stats.sort(CityStats.users.desc()).limit(3), Aggregation[CityStats])
    assert_type(users.project(CityStats, city=F("_id"), users=1), Aggregation[CityStats])
    assert_type(users.project(Line), Aggregation[Line])
    assert_type(users.unwind(User.tags, preserve_empty=True, include_index="position"), Aggregation[dict[str, Any]])
    joined = stats.lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
    assert_type(joined, Aggregation[dict[str, Any]])
    assert_type(stats.stage(bsonic.raw_pipeline([{"$sample": {"size": 1}}])), Aggregation[dict[str, Any]])
    options = stats.allow_disk_use().batch_size(10).prefetch(0).hint("age_1").collation({"locale": "sv"})
    options = options.timeout(timedelta(seconds=2)).comment("report").let(minimum=3)
    options = options.read_preference("secondaryPreferred").read_concern("majority").on_decode_error("skip")
    assert_type(options, Aggregation[CityStats])
    assert_type(await stats.all(), list[CityStats])
    assert_type(await stats.first(), CityStats | None)
    assert_type(await stats.one(), CityStats)
    assert_type(await users.all(), list[dict[str, Any]])
    assert_type(stats.to_pipeline(), list[dict[str, Any]])
    assert_type(stats.cursor(), AggregationCursor[CityStats])
    async for result in stats:
        assert_type(result, CityStats)
    async with stats.cursor() as cursor:
        async for batch in cursor.batches():
            assert_type(batch, list[CityStats])
    users.group(User.name, users=3)  # type: ignore[arg-type]
    users.group("$name")  # type: ignore[arg-type]
    users.unwind("$tags")  # type: ignore[arg-type]
    users.lookup(Address, local=User.id, foreign=Address.city, into="a")  # type: ignore[arg-type]
    users.stage([{"$limit": 1}])  # type: ignore[arg-type]
    users.read_concern("strong")  # type: ignore[arg-type]
    users.lookup(Order, local=User.id, foreign=Order.customer_id, into=name)  # pyright: ignore[reportArgumentType]
