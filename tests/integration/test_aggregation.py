"""Aggregations of models on a real server and the in-memory MongoDB: stages, results, options and cursors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import BaseModel

import bsonic
from bsonic import Attr, F, ObjectId, expr, field
from tests.integration.conftest import cancel_once_answered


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
    active: Attr[bool] = field(default=True)

    by_age = bsonic.Index("age")


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[ObjectId]
    total: Attr[float]
    placed: Attr[datetime]


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]

    shard_key = bsonic.ShardKey(bsonic.hashed("id"))


class Purchase(bsonic.Model, collection="purchases"):
    customer_id: Attr[ObjectId]
    total: Attr[float]

    shard_key = bsonic.ShardKey("customer_id", "id")


class Animal(bsonic.Model, collection="animals"):
    name: Attr[str]
    owner_id: Attr[ObjectId | None] = field(default=None)


class Dog(Animal, entity="dog"):
    pass


class Cat(Animal, entity="cat"):
    pass


class Place(bsonic.Model, collection="places"):
    name: Attr[str]
    location: Attr[list[float]]


class Cafe(Place, entity="cafe"):
    pass


class Shop(Place, entity="shop"):
    pass


class Named(bsonic.Document):
    name: Attr[str] = field(stored_name="_id")
    users: Attr[int]


class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")
    users: Attr[int]
    average_age: Attr[float | None] = field(default=None)
    total_score: Attr[float] = field(default=0.0)
    total_balance: Attr[Decimal] = field(default=Decimal(0))
    online: Attr[timedelta] = field(default=timedelta(0))
    youngest: Attr[int | None] = field(default=None)
    oldest: Attr[int | None] = field(default=None)
    names: Attr[list[str]] = field(default_factory=list)
    ages: Attr[set[int | None]] = field(default_factory=set)


class Card(bsonic.Document):
    name: Attr[str]
    label: Attr[str] = field(default="")


class Spender(bsonic.Document):
    id: Attr[ObjectId] = field(stored_name="_id")
    name: Attr[str]
    spent: Attr[float]
    orders: Attr[int]


class Latest(bsonic.Model, collection="latest_orders"):
    """A model as a result: the id is the group's key."""

    total: Attr[float]


class Scored(bsonic.Document):
    name: Attr[str]
    points: Attr[float]
    label: Attr[str]
    age_next: Attr[int | None]


class AgeGroup(bsonic.Document):
    kind: Attr[str] = field(stored_name="_id")
    points: Attr[float]
    best: Attr[float | None]
    names: Attr[list[str]]
    balance: Attr[Decimal | None]


class Revenue(bsonic.Document):
    year: Attr[int] = field(stored_name="_id")
    doubled: Attr[float]


class Line(BaseModel):
    city: str
    users: int


CITIES = [("Ada", "London", 36), ("Grace", "New York", 85), ("Edsger", "Rotterdam", 72), ("Alan", "London", None)]


async def people(client: bsonic.Client) -> list[User]:
    users = client.model(User)
    created = []
    for position, (name, city, age) in enumerate(CITIES):
        user = User(
            name=name,
            age=age,
            score=position + 0.5,
            balance=Decimal(position),
            online=timedelta(minutes=position),
            tags=["user", name.lower()],
            address=Address(city=city),
        )
        created.append(await users.create(user))
    return created


async def test_groups_decode_into_a_result_model(models: bsonic.Client) -> None:
    await people(models)
    stats = await (
        User.aggregate(models)
        .match(User.active == True)  # noqa: E712 - a condition, not a comparison
        .sort(User.name)
        .group(
            User.address.city,
            users=bsonic.count(),
            average_age=bsonic.avg(User.age),
            total_score=bsonic.sum(User.score),
            total_balance=bsonic.sum(User.balance),
            online=bsonic.sum(User.online),
            youngest=bsonic.min(User.age),
            oldest=bsonic.max(User.age),
            names=bsonic.push(User.name),
            ages=bsonic.add_to_set(User.age),
        )
        .into(CityStats)
        .sort(CityStats.users.desc(), CityStats.city)
        .all()
    )
    assert [type(item) for item in stats] == [CityStats] * 3
    london, new_york, _ = stats
    assert london == CityStats(
        city="London",
        users=2,
        average_age=36.0,
        total_score=4.0,
        total_balance=Decimal(3),
        online=timedelta(minutes=3),
        youngest=36,
        oldest=36,
        names=["Ada", "Alan"],
        ages={36, None},  # null is a value; a missing field adds nothing
    )
    assert new_york.city == "New York"
    assert new_york.users == 1
    assert new_york.average_age == 85.0


async def test_results_without_a_model_are_dicts(models: bsonic.Client) -> None:
    await people(models)
    rows = await (
        User.aggregate(models)
        .group({"city": User.address.city}, users=bsonic.count())
        .sort(F("users").desc(), F("_id.city"))
        .all()
    )
    assert rows == [
        {"_id": {"city": "London"}, "users": 2},
        {"_id": {"city": "New York"}, "users": 1},
        {"_id": {"city": "Rotterdam"}, "users": 1},
    ]
    assert await User.aggregate(models).group(None, users=bsonic.count()).one() == {"_id": None, "users": 4}


async def test_first_one_and_all(models: bsonic.Client) -> None:
    await people(models)
    by_age = User.aggregate(models).match(User.age != None).sort(User.age.desc()).project(Card)  # noqa: E711
    assert await by_age.first() == Card(name="Grace")
    assert [card.name for card in await by_age.all()] == ["Grace", "Edsger", "Ada"]
    assert await User.aggregate(models).match(User.name == "Nobody").first() is None
    with pytest.raises(bsonic.DocumentNotFoundError, match="has no result"):
        await User.aggregate(models).match(User.name == "Nobody").one()
    with pytest.raises(ValueError, match="has several: narrow it"):
        await by_age.one()
    assert await by_age.limit(1).one() == Card(name="Grace")


async def test_cursors_read_batches_with_the_next_in_flight(models: bsonic.Client) -> None:
    users = models.model(User)
    await users.collection.insert_many({"name": f"User {number:03}", "age": number} for number in range(250))
    ordered = User.aggregate(models).sort(User.age).project(Card).batch_size(100)
    assert [card.name for card in await ordered.all()] == [f"User {number:03}" for number in range(250)]
    async with ordered.cursor() as cursor:
        sizes = [len(batch) async for batch in cursor.batches()]
    assert sizes == [100, 100, 50]
    async with ordered.prefetch(0).cursor() as cursor:
        first = await anext(cursor)
        assert first.name == "User 000"
        rest = [len(batch) async for batch in cursor.batches()]
    assert rest == [99, 100, 50]
    seen = []
    async for card in ordered:
        seen.append(card.name)
        if len(seen) == 150:
            break
    assert seen[-1] == "User 149"
    async with ordered.cursor() as cursor:
        async for _ in cursor:
            break
    assert [card.name async for card in ordered.limit(3)] == ["User 000", "User 001", "User 002"]


async def test_a_cancelled_read_leaves_the_cursor_open_and_loses_nothing(models: bsonic.Client) -> None:
    users = models.model(User)
    await users.collection.insert_many({"name": f"User {number:03}", "age": number} for number in range(30))
    everyone = [f"User {number:03}" for number in range(30)]
    ordered = User.aggregate(models).sort(User.age).project(Card).batch_size(4)
    for prefetch in (0, 1):
        waiting = ordered.prefetch(prefetch).cursor()
        task = asyncio.create_task(anext(waiting))
        await asyncio.sleep(0)  # the read waits for its first batch
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not waiting._closed
        assert [card.name async for card in waiting] == everyone
        reading = ordered.prefetch(prefetch).cursor()
        first = [await anext(reading) for _ in range(4)]
        await cancel_once_answered(anext(reading))
        assert [card.name for card in first] + [card.name async for card in reading] == everyone


async def test_projections_send_constants_as_literals(models: bsonic.Client) -> None:
    await people(models)
    cards = await User.aggregate(models).sort(User.name).project(Card, label="$name").limit(2).all()
    assert cards == [Card(name="Ada", label="$name"), Card(name="Alan", label="$name")]
    renamed = await User.aggregate(models).sort(User.name).project(Card, label=User.address.city).first()
    assert renamed == Card(name="Ada", label="London")
    # The documents can hold what MongoDB would read as an operator or a path: values stay values.
    await models.model(User).create(User(name="$age"))
    found = await User.aggregate(models).match(User.name == "$age").project(Card, label="{'$gt': 1}").all()
    assert found == [Card(name="$age", label="{'$gt': 1}")]


async def test_projections_compute_expressions(models: bsonic.Client) -> None:
    await people(models)
    scored = await (
        User.aggregate(models)
        .sort(User.name)
        .project(Scored, points=User.score * 2, label=expr.upper(User.name) + "-$x", age_next=User.age + 1)
        .all()
    )
    assert scored == [
        Scored(name="Ada", points=1.0, label="ADA-$x", age_next=37),
        Scored(name="Alan", points=7.0, label="ALAN-$x", age_next=None),
        Scored(name="Edsger", points=5.0, label="EDSGER-$x", age_next=73),
        Scored(name="Grace", points=3.0, label="GRACE-$x", age_next=86),
    ]


async def test_groups_and_accumulators_compute_expressions(models: bsonic.Client) -> None:
    await people(models)
    groups = await (
        User.aggregate(models)
        .sort(User.name)
        .group(
            expr.cond(User.age >= 50, then="senior", otherwise="junior"),  # no age: junior, as a filter has it
            points=bsonic.sum(User.score * 2),
            best=bsonic.max(User.score + 1),
            names=bsonic.push(expr.lower(User.name)),
            balance=bsonic.avg(User.balance * 2),
        )
        .into(AgeGroup)
        .sort(AgeGroup.kind)
        .all()
    )
    assert groups == [
        AgeGroup(kind="junior", points=8.0, best=4.5, names=["ada", "alan"], balance=Decimal(3)),
        AgeGroup(kind="senior", points=8.0, best=3.5, names=["edsger", "grace"], balance=Decimal(3)),
    ]


async def test_what_expressions_give_for_missing_values(models: bsonic.Client) -> None:
    await people(models)
    await models.model(User).create(User(name="Nobody"))  # no address
    # upper() of a missing string is "", and push() of an expression adds its None.
    cards = (
        await User.aggregate(models)
        .match(User.name.is_in(["Ada", "Nobody"]))
        .sort(User.name)
        .project(Card, label=expr.upper(User.address.city))
        .all()
    )
    assert cards == [Card(name="Ada", label="LONDON"), Card(name="Nobody", label="")]
    ages = await User.aggregate(models).sort(User.name).group(None, ages=bsonic.push(User.age + 1)).all()
    assert ages == [{"_id": None, "ages": [37, None, 73, 86, None]}]


async def test_comparisons_after_a_lookup_hold_where_both_sides_have_a_value(models: bsonic.Client) -> None:
    ada, grace, *_ = await people(models)
    orders = models.model(Order)
    placed = datetime(2026, 12, 1, tzinfo=UTC)
    for customer, total in [(ada, 10.0), (ada, 20.0), (grace, 5.0)]:
        await orders.create(Order(customer_id=customer.id, total=total, placed=placed))
    joined = (
        User.aggregate(models)
        .lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
        .unwind(F("orders"), preserve_empty=True)  # Alan and Edsger stay, without an order
    )
    # Order.total is missing for them, which an expression orders before every number: not less than 100.
    cheap = await joined.match(Order.total * 2 < 100).group(None, orders=bsonic.count()).all()
    assert cheap == [{"_id": None, "orders": 3}]
    spent = await joined.group(User.name, doubled=bsonic.sum(Order.total * 2)).sort(F("_id")).all()
    assert [(row["_id"], row["doubled"]) for row in spent] == [
        ("Ada", 60.0),
        ("Alan", 0),
        ("Edsger", 0),
        ("Grace", 10.0),
    ]


@pytest.mark.server("the in-memory MongoDB has no date parts ($year)")
async def test_groups_by_a_date_part(models: bsonic.Client) -> None:
    ada, *_ = await people(models)
    orders = models.model(Order)
    for placed, total in [(datetime(2025, 12, 31, 23, tzinfo=UTC), 1.0), (datetime(2026, 1, 1, tzinfo=UTC), 2.0)]:
        await orders.create(Order(customer_id=ada.id, total=total, placed=placed))
    revenue = await (
        Order.aggregate(models)
        .group(expr.year(Order.placed), doubled=bsonic.sum(Order.total * 2))
        .into(Revenue)
        .sort(Revenue.year)
        .all()
    )
    assert revenue == [Revenue(year=2025, doubled=2.0), Revenue(year=2026, doubled=4.0)]
    # In Oslo, the last hour of 2025 is in 2026.
    oslo = await Order.aggregate(models).group(expr.year(Order.placed, timezone="Europe/Oslo")).all()
    assert [row["_id"] for row in oslo] == [2026]


async def test_unwind_gives_a_document_per_element(models: bsonic.Client) -> None:
    await people(models)
    await models.model(User).create(User(name="Nobody", tags=[]))
    tags = await (
        User.aggregate(models)
        .unwind(User.tags)
        .group(User.tags, users=bsonic.count())
        .sort(F("users").desc(), F("_id"))
        .limit(2)
        .all()
    )
    assert tags == [{"_id": "user", "users": 4}, {"_id": "ada", "users": 1}]
    kept = await (
        User.aggregate(models)
        .match(User.name.is_in(["Nobody", "Ada"]))
        .unwind(User.tags, preserve_empty=True, include_index="position")
        .sort(User.name, F("position"))
        .project(Card, label=F("tags"))
        .all()
    )
    assert kept == [Card(name="Ada", label="user"), Card(name="Ada", label="ada"), Card(name="Nobody", label="")]


async def test_lookups_add_the_documents_of_another_model(models: bsonic.Client) -> None:
    ada, grace, *_ = await people(models)
    orders = models.model(Order)
    placed = datetime(2026, 12, 1, tzinfo=UTC)
    for number, (customer, total) in enumerate([(ada, 10.0), (ada, 20.0), (grace, 5.0)]):
        await orders.create(Order(customer_id=customer.id, total=total, placed=placed + timedelta(days=number)))
    spenders = await (
        User.aggregate(models)
        .lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
        .unwind(F("orders"))
        .match(Order.total >= 5)  # the paths of Order name the documents the lookup added
        .group(User.id, name=bsonic.first(User.name), spent=bsonic.sum(Order.total), orders=bsonic.count())
        .into(Spender)
        .sort(Spender.spent.desc())
        .all()
    )
    assert spenders == [
        Spender(id=ada.id, name="Ada", spent=30.0, orders=2),
        Spender(id=grace.id, name="Grace", spent=5.0, orders=1),
    ]
    # A model as the result: the latest order of each customer, its id the customer's.
    latest = await (
        Order.aggregate(models)
        .sort(Order.placed.desc())
        .group(Order.customer_id, total=bsonic.first(Order.total))
        .into(Latest)
        .sort(Latest.total)
        .all()
    )
    assert [(item.id, item.total) for item in latest] == [(grace.id, 5.0), (ada.id, 20.0)]
    assert not latest[0].is_loaded  # results, not stored documents: not bound to a repository
    with pytest.raises(RuntimeError, match="not bound"):
        await latest[0].save()
    everyone = await (
        User.aggregate(models)
        .lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
        .sort(User.name)
        .all()
    )
    assert [(row["name"], len(row["orders"])) for row in everyone] == [
        ("Ada", 2),
        ("Alan", 0),
        ("Edsger", 0),
        ("Grace", 1),
    ]


async def test_sharded_collections_group_and_look_up_across_shards(models: bsonic.Client, topology: str) -> None:
    if topology == "sharded":
        await models.shard_collection(Customer)
        await models.shard_collection(Purchase)
    customers = [await models.model(Customer).create(Customer(name=f"c{number}")) for number in range(20)]
    for number, customer in enumerate(customers):
        for total in range(number % 3):
            await models.model(Purchase).create(Purchase(customer_id=customer.id, total=float(total + 1)))
    totals = await (
        Customer.aggregate(models)
        .lookup(Purchase, local=Customer.id, foreign=Purchase.customer_id, into="purchases")
        .unwind(F("purchases"), preserve_empty=True)
        .group(Customer.name, spent=bsonic.sum(Purchase.total))
        .sort(F("spent").desc(), F("_id"))
        .all()
    )
    assert len(totals) == 20
    assert totals[0] == {"_id": "c11", "spent": 3.0}
    assert totals[-1] == {"_id": "c9", "spent": 0}
    assert await Purchase.aggregate(models).group(None, spent=bsonic.sum(Purchase.total)).one() == {
        "_id": None,
        "spent": 7 * 1.0 + 6 * 3.0,
    }


async def test_polymorphic_models_aggregate_and_look_up_their_own_entities(models: bsonic.Client) -> None:
    ada, *_ = await people(models)
    await models.model(Dog).create(Dog(name="Rex", owner_id=ada.id))
    await models.model(Cat).create(Cat(name="Tom", owner_id=ada.id))
    await models.model(Animal).create(Animal(name="Plain", owner_id=ada.id))
    assert await Dog.aggregate(models).group(None, n=bsonic.count()).one() == {"_id": None, "n": 1}
    assert await Animal.aggregate(models).group(None, n=bsonic.count()).one() == {"_id": None, "n": 3}
    row = await (
        User.aggregate(models)
        .match(User.id == ada.id)
        .lookup(Dog, local=User.id, foreign=Dog.owner_id, into="dogs")
        .lookup(Animal, local=User.id, foreign=Animal.owner_id, into="animals")
        .one()
    )
    assert [dog["name"] for dog in row["dogs"]] == ["Rex"]
    assert sorted(animal["name"] for animal in row["animals"]) == ["Plain", "Rex", "Tom"]
    # The type attribute picks the class each result decodes into.
    animals = await Animal.aggregate(models).sort(Animal.name).project(Animal).all()
    assert [type(animal) for animal in animals] == [Animal, Dog, Cat]


async def test_aggregations_read_in_sessions_and_their_transactions(models: bsonic.Client, topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    created = await people(models)
    users = models.model(User)

    async def count(session: bsonic.Session) -> list[int]:
        await User.create(session, name="Barbara", address=Address(city="Oslo"))
        counts = [
            (await User.aggregate(session).group(None, n=bsonic.count()).one())["n"],  # sees the transaction's write
            (await users.aggregate().group(None, n=bsonic.count()).one())["n"],  # outside: not yet
        ]
        # Batch by batch, with reads in the session between them: no batch is read ahead, which
        # would hold the session meanwhile.
        async for row in session.model(User).aggregate().sort(User.name).batch_size(2):
            found = await User.get(session, row["_id"])
            assert found is not None
            counts.append(len(found.name))
        return counts

    assert await models.run_transaction(count) == [len(created) + 1, len(created), 3, 4, 7, 6, 5]
    async with models.start_session() as session:
        barbara = User.aggregate(session).match(User.name == "Barbara")
        stats = await barbara.project(CityStats, city=User.address.city, users=1).all()
        assert stats == [CityStats(city="Oslo", users=1)]


async def test_results_decode_into_pydantic_models(models: bsonic.Client) -> None:
    await people(models)
    lines = await (
        User.aggregate(models)
        .group(User.address.city, users=bsonic.count())
        .project(Line, city=F("_id"), users=F("users"))
        .all()
    )
    assert sorted(lines, key=lambda line: line.city) == [
        Line(city="London", users=2),
        Line(city="New York", users=1),
        Line(city="Rotterdam", users=1),
    ]


async def test_results_that_do_not_fit_follow_the_decode_error_policy(models: bsonic.Client) -> None:
    await people(models)
    skipped: list[bsonic.Event] = []
    models.on(bsonic.EventKind.DOCUMENT_SKIPPED, skipped.append)
    # Raw stages are not checked: a group whose users are text does not fit CityStats.
    raw = bsonic.raw_pipeline([{"$group": {"_id": "$address.city", "users": {"$first": "$name"}}}])
    mixed = User.aggregate(models).stage(raw).into(CityStats)
    with pytest.raises(bsonic.DocumentDecodeError, match="users") as caught:
        await mixed.all()
    assert "CityStats: a result of the aggregation does not fit the model: users: expected int" in str(caught.value)
    assert await mixed.on_decode_error("skip").all() == []
    assert len(skipped) == 3
    assert skipped[0].fields["fields"] == ["users"]
    replaced = await mixed.on_decode_error(lambda error: CityStats(city="?", users=0)).all()
    assert replaced == [CityStats(city="?", users=0)] * 3
    # first() and one() too: the first result the policy keeps, and the only one.
    with pytest.raises(bsonic.DocumentDecodeError):
        await mixed.first()
    some = (
        User.aggregate(models)
        .stage(raw)
        .stage(bsonic.raw_pipeline([{"$set": {"users": {"$cond": [{"$eq": ["$_id", "Rotterdam"]}, 1, "$users"]}}}]))
    )
    kept = some.into(CityStats).on_decode_error("skip")
    assert await kept.first() == CityStats(city="Rotterdam", users=1)
    assert await kept.one() == CityStats(city="Rotterdam", users=1)
    assert await mixed.on_decode_error("skip").first() is None
    # When the results fit, the policy costs nothing: the pipeline keeps its $limit.
    fitting = User.aggregate(models).group(User.name, users=bsonic.count()).into(Named).on_decode_error("skip")
    with bsonic.collect() as usage:
        assert await fitting.sort(Named.name).first() == Named(name="Ada", users=1)
    assert usage.documents_read == 1
    with bsonic.collect() as usage, pytest.raises(ValueError, match="has several"):
        await fitting.one()
    assert usage.documents_read == 2
    with pytest.raises(ValueError, match=r"one\(\) expects a single result, and the aggregation of User has several"):
        await mixed.on_decode_error(lambda error: CityStats(city="?", users=0)).one()


async def test_raw_stages_and_options_reach_the_server(models: bsonic.Client) -> None:
    await models.ensure_indexes(User)
    await people(models)
    sample = (
        User.aggregate(models, bsonic.raw_pipeline([{"$match": {"age": {"$gte": 50}}}]))
        .sort(User.age)
        .hint(User.by_age)
        .allow_disk_use()
        .timeout(timedelta(seconds=10))
        .comment("a report")
        .read_concern("majority")
        .read_preference("primaryPreferred")
        .project(Card)
    )
    assert [card.name for card in await sample.all()] == ["Edsger", "Grace"]
    with pytest.raises(bsonic.ServerError):
        await User.aggregate(models).hint("no_such_index").all()


async def test_let_variables_pass_values_to_raw_stages(models: bsonic.Client) -> None:
    await people(models)
    minimum = 70
    label = "$name"  # imagine this came from a request
    stage = bsonic.raw_pipeline(
        [{"$match": {"$expr": {"$gte": ["$age", "$$minimum"]}}}, {"$set": {"label": "$$label"}}]
    )
    found = await User.aggregate(models).let(minimum=minimum, label=label).stage(stage).sort(User.age).into(Card).all()
    assert found == [Card(name="Edsger", label="$name"), Card(name="Grace", label="$name")]


@pytest.mark.server("the in-memory MongoDB has no geospatial stages")
async def test_subclasses_keep_their_entities_after_stages_that_must_come_first(models: bsonic.Client) -> None:
    await models.model(Place).collection.create_indexes([bsonic.Index({"location": "2d"})])
    await models.model(Cafe).create(Cafe(name="far cafe", location=[3.0, 3.0]))
    await models.model(Shop).create(Shop(name="shop", location=[0.0, 0.0]))
    await models.model(Cafe).create(Cafe(name="cafe", location=[1.0, 1.0]))
    near = bsonic.raw_pipeline([{"$geoNear": {"near": [0, 0], "distanceField": "distance"}}])
    # $geoNear must be the first stage: the $match of the subclass's entities follows it.
    cafes = await Cafe.aggregate(models, near).all()
    assert [cafe["name"] for cafe in cafes] == ["cafe", "far cafe"]
    assert [place["name"] for place in await Place.aggregate(models, near).all()] == ["shop", "cafe", "far cafe"]


@pytest.mark.server("the in-memory MongoDB refuses collations other than the simple one (ADR 0025)")
async def test_collations_order_and_group_by_language(models: bsonic.Client) -> None:
    users = models.model(User)
    for name in ("b", "A", "a", "B"):
        await users.create(User(name=name))
    rows = await (
        User.aggregate(models)
        .collation({"locale": "en", "strength": 2})
        .group(User.name, users=bsonic.count())
        .sort(F("_id"))
        .all()
    )
    assert [(row["_id"].lower(), row["users"]) for row in rows] == [("a", 2), ("b", 2)]


async def test_aggregations_are_spans_of_the_model(
    connect: Callable[..., bsonic.Client], app_name: str, database: bsonic.Database
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry = bsonic.Telemetry(tracer_provider=provider, metrics=False)
    async with connect(app_name=app_name, default_database=database.name, telemetry=telemetry) as client:
        await client.model(User).collection.insert_many({"name": f"u{number}"} for number in range(5))
        with bsonic.collect() as usage:
            assert len(await User.aggregate(client).project(Card).batch_size(2).all()) == 5
    provider.shutdown()
    spans = exporter.get_finished_spans()
    (parent,) = [span for span in spans if span.name == "User.aggregate"]
    assert parent.kind is SpanKind.INTERNAL
    parent_id = parent.context.span_id if parent.context is not None else None
    first, *more = [span.name for span in spans if span.parent is not None and span.parent.span_id == parent_id]
    assert (first, set(more)) == ("aggregate users", {"getMore users"})
    operations = {record.operation for record in usage.records}
    assert operations == {"aggregate", "get_more"}
    assert {record.model for record in usage.records} == {"User"}


#: Stages that nest the document with `_id` 120 in 200 more documents, past the 200 levels of
#: nesting a server's reply may have; the others pass as they are.
TOO_DEEP: list[dict[str, Any]] = [
    {"$set": {"deep": {"$eq": ["$_id", 120]}}},
    *[{"$replaceWith": {"$cond": ["$deep", {"deep": True, "a": "$$ROOT"}, "$$ROOT"]}}] * 200,
]


@pytest.mark.parametrize(
    ("batch_size", "batches_read", "operation"),
    [(None, 1, "get_more"), (1, 120, "get_more"), (120, 1, "get_more"), (121, 0, "aggregate")],
)
async def test_results_nested_too_deep_fail_the_batch_that_would_hold_them(
    client: bsonic.Client,
    collection: bsonic.Collection,
    topology: str,
    batch_size: int | None,
    batches_read: int,
    operation: str,
) -> None:
    if topology == "sharded":
        pytest.skip("mongos refuses the batches it forwards with an error of its own")
    await collection.insert_many([{"_id": n} for n in range(150)])
    batches: list[object] = []

    async def read() -> None:
        async for batch in collection.aggregate_raw_batches(TOO_DEEP, batch_size=batch_size):
            batches.append(batch)

    with pytest.raises(bsonic.CommandError, match=r"exceeds the limit of 200 levels of nesting$") as caught:
        await read()
    assert caught.value.code == 15
    assert caught.value.operation == operation
    assert len(batches) == batches_read
    if await client.server_version() < (9, 0):
        context = (
            "PlanExecutor error during aggregation" if operation == "aggregate" else "Executor error during getMore"
        )
        assert f"{context} :: caused by :: cannot convert document to BSON" in str(caught.value)
    # 199 documents around it make 200 levels, the most a reply holds.
    assert len(await collection.aggregate(TOO_DEEP[:200]).to_list()) == 150
