"""Aggregation expressions evaluated by a real server and the in-memory MongoDB (``bsonic.expr``).

Each test computes expressions in a raw ``$project`` of the model's documents (their compiled
form, ``Expression.to_expression()``) and checks what MongoDB answers: the meaning bsonic gives
them (null rules, ``$literal`` values, the types of results) holds where they run.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest

import bsonic
from bsonic import Attr, Expression, expr, field

PAID = datetime(2026, 3, 30, 22, 30, tzinfo=UTC)


class Address(bsonic.Document):
    zip: Attr[int] = field(default=0)


class Order(bsonic.Model, collection="orders"):
    price: Attr[float]
    qty: Attr[int]
    discount: Attr[float | None] = field(default=None)
    balance: Attr[Decimal] = field(default=Decimal(0))
    name: Attr[str] = field(default="")
    note: Attr[str | None] = field(default=None)
    paid_at: Attr[datetime] = field(default=PAID)
    shipped_at: Attr[datetime | None] = field(default=None)
    window: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str] | None] = field(default=None)
    address: Attr[Address | None] = field(default=None)
    counts: Attr[dict[str, int]] = field(default_factory=dict)


async def evaluate(client: bsonic.Client, **expressions: Expression[Any]) -> list[dict[str, Any]]:
    """The values of ``expressions`` for each order, in the order of their ``qty``."""
    stage = {name: expression.to_expression() for name, expression in expressions.items()}
    pipeline = bsonic.raw_pipeline([{"$sort": {"qty": 1}}, {"$project": {"_id": 0, **stage}}])
    return await Order.aggregate(client, pipeline).all()


@pytest.fixture
async def orders(models: bsonic.Client) -> bsonic.Client:
    await models.model(Order).batch_create(
        [
            Order(
                price=2.5,
                qty=1,
                discount=0.5,
                name="Ada",
                note=" hi ",
                balance=Decimal("10.10"),
                tags=["a"],
                address=Address(zip=3),
                counts={"a": 3},
            ),
            Order(price=4.0, qty=2, name="$where", shipped_at=PAID + timedelta(hours=3), window=timedelta(hours=1)),
        ],
    )
    return models


async def test_arithmetic(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        total=Order.price * Order.qty,
        net=Order.price * Order.qty - Order.discount,
        safe=Order.price - Order.discount.if_null(0),
        half=Order.qty / 2,
        money=Order.balance * 2 + Order.qty,
        flipped=10 - Order.qty,
    )
    assert results == [
        {"total": 2.5, "net": 2.0, "safe": 2.0, "half": 0.5, "money": Decimal("21.20"), "flipped": 9},
        {"total": 8.0, "net": None, "safe": 4.0, "half": 1.0, "money": Decimal(2), "flipped": 8},
    ]


async def test_dates_durations_and_now(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        later=Order.paid_at + timedelta(days=1),
        until=Order.paid_at + Order.window,
        took=Order.shipped_at - Order.paid_at,
        before=expr.now() - Order.paid_at,
    )
    assert results[0]["later"] == PAID + timedelta(days=1)
    assert results[1]["until"] == PAID + timedelta(hours=1)
    assert results[0]["took"] is None
    assert results[1]["took"] == 3 * 3_600_000  # milliseconds, as a timedelta field stores them
    assert results[0]["before"] > 0


async def test_strings_stay_values(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        shown=Order.name + " $qty",
        lower=expr.lower(Order.note),
        joined=expr.concat("$", Order.name, Order.note),
        upper=expr.upper(Order.name),
        length=expr.str_len(Order.name),
    )
    assert results == [
        {"shown": "Ada $qty", "lower": " hi ", "joined": "$Ada hi ", "upper": "ADA", "length": 3},
        {"shown": "$where $qty", "lower": "", "joined": None, "upper": "$WHERE", "length": 6},
    ]


async def test_cond_keeps_the_meaning_of_filters(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        tier=expr.cond(Order.qty >= 2, then="bulk", otherwise="single"),
        cheap=expr.cond(Order.discount < 1, then=True, otherwise=False),
        unpaid=expr.cond(Order.shipped_at == None, then=1, otherwise=0),  # noqa: E711
        listed=expr.cond(Order.name.is_in(["Ada"]) | Order.note.not_exists(), then=1, otherwise=0),
        divided=expr.cond(Order.discount != None, then=Order.price / Order.discount, otherwise=0.0),  # noqa: E711
    )
    assert results == [
        {"tier": "single", "cheap": True, "unpaid": 1, "listed": 1, "divided": 5.0},
        # discount is null: a filter's discount < 1 matches no null value, and neither does this; note is
        # stored as null, so it exists
        {"tier": "bulk", "cheap": False, "unpaid": 0, "listed": 0, "divided": 0.0},
    ]


@pytest.mark.parametrize(
    "condition",
    [
        lambda: Order.discount < 1,
        lambda: Order.discount <= 0.5,
        lambda: Order.discount > 0,
        lambda: Order.discount >= 0.5,
        lambda: Order.discount == None,  # noqa: E711
        lambda: Order.discount != None,  # noqa: E711
        lambda: Order.discount != 0.5,
        lambda: Order.shipped_at < PAID + timedelta(days=1),
        lambda: Order.note.is_in([None, " hi "]),
        lambda: Order.note.not_in([" hi "]),
        lambda: Order.tags.exists(),
        lambda: Order.tags.not_exists(),
        lambda: ~((Order.qty > 1) & (Order.discount < 1)),
        lambda: (Order.name == "Ada") | (Order.price >= 4),
        # a value below a document or dict that may be missing is missing too
        lambda: Order.address.zip < 5,
        lambda: Order.address.zip <= 3,
        lambda: Order.address.zip != 3,
        lambda: Order.address.zip.is_in([None, 3]),
        lambda: Order.counts["a"] < 5,
        lambda: Order.counts["a"] == None,  # noqa: E711
    ],
)
async def test_cond_matches_what_the_filter_matches(orders: bsonic.Client, condition: Any) -> None:
    await orders.model(Order).create(Order(price=1.0, qty=3, discount=None, note=None))
    missing = {"$unset": {"discount": "", "note": ""}}  # missing rather than null
    await orders.model(Order).collection.update_one({"qty": 3}, missing)
    matched = {order.qty for order in await Order.find(orders, condition()).all()}
    results = await evaluate(orders, qty=Order.qty + 0, test=expr.cond(condition(), then=True, otherwise=False))
    assert {result["qty"] for result in results if result["test"]} == matched


class Cat(bsonic.Document):
    kind: Attr[Literal["cat"]] = field(default="cat")
    lives: Attr[int] = field(default=9)


class Dog(bsonic.Document):
    kind: Attr[Literal["dog"]] = field(default="dog")


class Owner(bsonic.Model, collection="owners"):
    name: Attr[str]
    pet: Attr[Cat | Dog]


async def test_cond_reads_a_field_that_only_some_types_of_a_union_have_as_missing(models: bsonic.Client) -> None:
    owners = models.model(Owner)
    await owners.create(Owner(name="cat", pet=Cat(lives=3)))
    await owners.create(Owner(name="dog", pet=Dog()))
    condition = Owner.pet.lives < 5
    matched = {owner.name for owner in await Owner.find(models, condition).all()}
    test = expr.cond(condition, then=True, otherwise=False).to_expression()
    stage = {"$project": {"_id": 0, "name": 1, "test": test}}
    results = await owners.collection.aggregate([stage]).to_list()
    assert matched == {"cat"}
    assert {result["name"] for result in results if result["test"]} == matched


async def test_numbers_and_sizes(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        absolute=expr.abs(Order.qty - 5),
        floor=expr.floor(Order.price),
        ceil=expr.ceil(Order.price),
        remainder=expr.mod(Order.qty - 5, 3),
        tags=expr.size(Order.tags),
    )
    assert results == [
        {"absolute": 4, "floor": 2.0, "ceil": 3.0, "remainder": -1, "tags": 1},
        {"absolute": 3, "floor": 4.0, "ceil": 4.0, "remainder": 0, "tags": 0},
    ]


@pytest.mark.server("the in-memory MongoDB does not implement $year, $dateAdd, $dateDiff and $dateTrunc")
async def test_date_functions(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        year=expr.year(Order.paid_at),
        day=expr.day(Order.paid_at, timezone="Europe/Oslo"),
        hour=expr.hour(Order.paid_at, timezone="+02:00"),
        weekday=expr.day_of_week(Order.paid_at),
        shipped=expr.month(Order.shipped_at),
        added=expr.date_add(Order.paid_at, 1, "month"),
        days=expr.date_diff(Order.paid_at, Order.shipped_at, "day"),
        week=expr.date_trunc(Order.paid_at, "week", start_of_week="monday"),
    )
    assert results[0] == {
        "year": 2026,
        "day": 31,
        "hour": 0,
        "weekday": 2,
        "shipped": None,
        "added": datetime(2026, 4, 30, 22, 30, tzinfo=UTC),
        "days": None,
        "week": datetime(2026, 3, 30, tzinfo=UTC),
    }
    assert results[1]["days"] == 1
    assert results[1]["shipped"] == 3


@pytest.mark.server("the in-memory MongoDB does not implement $trim, $substrCP and $round")
async def test_trim_substr_and_round(orders: bsonic.Client) -> None:
    results = await evaluate(
        orders,
        trimmed=expr.trim(Order.note),
        part=expr.substr(Order.name, 1, 2),
        rounded=expr.round(Order.price * 1.111, 2),
        tens=expr.round(Order.qty * 15, -1),
    )
    assert results == [
        {"trimmed": "hi", "part": "da", "rounded": 2.78, "tens": 20},
        {"trimmed": None, "part": "wh", "rounded": 4.44, "tens": 30},
    ]


# ---- comparisons: $expr conditions --------------------------------------------------------------


@pytest.fixture
async def shipped(models: bsonic.Client) -> bsonic.Client:
    """Orders 1-4: shipped after paying, shipped at null, without shipped_at and discount, shipped before."""
    orders = models.model(Order)
    await orders.batch_create(
        [
            Order(price=2.5, qty=1, discount=0.5, shipped_at=PAID + timedelta(hours=1)),
            Order(price=3.0, qty=2),
            Order(price=1.0, qty=3),
            Order(price=4.0, qty=4, discount=4.0, shipped_at=PAID - timedelta(hours=1)),
        ]
    )
    await orders.collection.update_one({"qty": 3}, {"$unset": {"discount": "", "shipped_at": ""}})
    return models


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (lambda: Order.shipped_at > Order.paid_at, {1}),
        # a null or missing side matches nothing, as in a filter
        (lambda: Order.shipped_at < Order.paid_at, {4}),
        (lambda: Order.paid_at > Order.shipped_at, {4}),
        (lambda: Order.paid_at <= Order.shipped_at, {1}),
        (lambda: Order.shipped_at - Order.paid_at > timedelta(minutes=30), {1}),
        (lambda: Order.price * Order.qty > 5, {2, 4}),
        (lambda: Order.price - Order.discount >= 2, {1}),
        (lambda: Order.price - Order.discount.if_null(0) >= 2, {1, 2}),
        (lambda: Order.discount == Order.price, {4}),
        (lambda: Order.discount != Order.price, {1, 2, 3}),
        # null and missing are alike, as == None in a filter
        (lambda: (Order.price - Order.discount) == None, {2, 3}),  # noqa: E711
        (lambda: (Order.price - Order.discount) != None, {1, 4}),  # noqa: E711
        (lambda: Order.discount == expr.cond(Order.qty > 100, then=1.0, otherwise=None), {2, 3}),
        (lambda: expr.lower(Order.name) == "$where", set()),
        (lambda: (Order.qty > 1) & (Order.price > Order.qty), {2}),
        (lambda: (Order.qty > 3) | (Order.price < Order.qty), {3, 4}),
        (lambda: ~(Order.shipped_at < Order.paid_at), {1, 2, 3}),
    ],
)
async def test_comparisons_match_as_filters_do(shipped: bsonic.Client, condition: Any, expected: set[int]) -> None:
    assert {order.qty for order in await Order.find(shipped, condition()).all()} == expected
    assert await Order.find(shipped, condition()).count() == len(expected)
    matched = await Order.aggregate(shipped).match(condition()).all()
    assert {row["qty"] for row in matched} == expected


async def test_comparisons_select_what_writes_change(shipped: bsonic.Client) -> None:
    orders = shipped.model(Order)
    late = Order.shipped_at > Order.paid_at
    result = await orders.update_many(late, Order.note.set("late"))
    assert result.modified_count == 1
    first = await Order.find(shipped, Order.qty == 1).one()
    assert first.note == "late"
    # update() of one document checks the condition with its id
    fourth = await Order.find(shipped, Order.qty == 4).one()
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await orders.update(fourth, Order.note.set("x"), condition=late)
    await orders.update(first, Order.note.set("checked"), condition=late)
    assert (await Order.find(shipped, Order.note == "checked").one()).qty == 1
    assert await orders.delete_many(Order.price * Order.qty > 5) == 2
    assert {order.qty for order in await Order.find(shipped).all()} == {1, 3}
