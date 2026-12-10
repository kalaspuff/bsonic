"""Aggregation expressions evaluated by a real server and the in-memory MongoDB (``bsonic.expr``).

Each test computes expressions in a raw ``$project`` of the model's documents (their compiled
form, ``Expression.to_expression()``) and checks what MongoDB answers: the meaning bsonic gives
them (null rules, ``$literal`` values, the types of results) holds where they run.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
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


class Delivery(bsonic.Model, collection="deliveries"):
    day: Attr[date]
    due: Attr[date]


@pytest.mark.server("the in-memory MongoDB does not implement $year, $dayOfMonth, $dayOfWeek and $dateDiff")
async def test_date_functions_of_dates(models: bsonic.Client) -> None:
    # a Sunday, and the first of the month: the day before is in another week and another month
    await models.model(Delivery).create(Delivery(day=date(2026, 3, 1), due=date(2026, 4, 1)))
    parts = {
        "year": expr.year(Delivery.day),
        "month": expr.month(Delivery.day),
        "day": expr.day(Delivery.day),
        "weekday": expr.day_of_week(Delivery.day),
        "months": expr.date_diff(Delivery.day, Delivery.due, "month"),
    }
    zoned = {"$dayOfMonth": {"date": "$day", "timezone": "America/New_York"}}
    stage = {name: expression.to_expression() for name, expression in parts.items()}
    pipeline = bsonic.raw_pipeline([{"$project": {"_id": 0, **stage, "zoned": zoned}}])
    (result,) = await Delivery.aggregate(models, pipeline).all()
    # a date is stored as midnight UTC: its parts in UTC are its own, and New York's day is the day before,
    # which is why bsonic refuses timezone= of a date
    assert result == {"year": 2026, "month": 3, "day": 1, "weekday": 1, "months": 1, "zoned": 28}
    with pytest.raises(TypeError, match="a date: bsonic stores a date as midnight UTC"):
        expr.day(Delivery.day, timezone="America/New_York")
    with pytest.raises(TypeError, match="a date: bsonic stores a date as midnight UTC"):
        expr.date_diff(Delivery.day, Delivery.due, "month", timezone="America/New_York")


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


# ---- set(): pipeline updates --------------------------------------------------------------------


class Stock(bsonic.Model, collection="stocks"):
    sku: Attr[str]
    price: Attr[float]
    qty: Attr[int] = field(default=0, ge=0, le=100)
    total: Attr[float] = field(default=0.0)
    label: Attr[str] = field(default="")
    note: Attr[str | None] = field(default=None)
    nick: Attr[str | None] = field(default=None, store_none=False)
    memo: Attr[str | None] = field(default="n/a")
    checked_at: Attr[datetime | None] = field(default=None)
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


@pytest.fixture
async def stocks(models: bsonic.Client) -> bsonic.Client:
    await models.model(Stock).batch_create(
        [Stock(sku="a", price=2.5, qty=4, note="x"), Stock(sku="b", price=10.0, qty=1)]
    )
    return models


async def stock(client: bsonic.Client, sku: str) -> Stock:
    return await Stock.find(client, Stock.sku == sku).one()


async def test_set_computes_values_from_the_document(stocks: bsonic.Client) -> None:
    repository = stocks.model(Stock)
    a = await stock(stocks, "a")
    version, updated_at = a.version, a.updated_at
    result = await repository.update(
        a,
        Stock.total.set(Stock.price * Stock.qty),
        Stock.label.set(expr.upper(Stock.sku) + "-$where"),
        Stock.note.remove(),
    )
    assert (result.total, result.label, result.note) == (10.0, "A-$where", None)
    assert (a.total, a.label) == (10.0, "A-$where")  # the instance holds the stored result
    assert a.version != version
    assert a.updated_at >= updated_at
    assert (await repository.get_or_raise(a.id)).total == 10.0
    b = await stock(stocks, "b")
    # each expression reads the document as it was before the update
    by_id = await repository.update(b.id, Stock.qty.set(Stock.qty + 1), Stock.total.set(Stock.price * Stock.qty))
    assert (by_id.qty, by_id.total) == (2, 10.0)


async def test_set_stores_none_as_set_of_none_does(stocks: bsonic.Client) -> None:
    repository = stocks.model(Stock)
    # b has no note: nick (store_none=False) gets no key, and memo (another default) a null, as set(None) does
    await repository.update_many(Stock.price > 0, Stock.nick.set(Stock.note), Stock.memo.set(Stock.note))
    raw = {document["sku"]: document async for document in stocks.model(Stock).collection.find({})}
    assert (raw["a"]["nick"], raw["a"]["memo"]) == ("x", "x")
    assert "nick" not in raw["b"]
    assert raw["b"]["memo"] is None
    b = await stock(stocks, "b")
    assert (b.nick, b.memo) == (None, None)
    await repository.update(b, Stock.nick.set(Stock.note + "!"))  # null, not only missing
    document = await stocks.model(Stock).collection.find_one({"sku": "b"})
    assert document is not None
    assert "nick" not in document
    # note keeps its nulls (default None): a missing operand stores null, as set(None) does, never no key
    await repository.update_many(Stock.price > 0, Stock.note.set(Stock.nick))
    raw = {document["sku"]: document async for document in stocks.model(Stock).collection.find({})}
    assert raw["a"]["note"] == "x"
    assert "note" in raw["b"]
    assert raw["b"]["note"] is None
    assert await Stock.find(stocks, Stock.note.exists()).count() == 2


async def test_set_guards_the_bounds_of_the_field(stocks: bsonic.Client) -> None:
    repository = stocks.model(Stock)
    a = await stock(stocks, "a")
    with pytest.raises(bsonic.ValidationError, match="bounds"):
        await repository.update(a, Stock.qty.set(Stock.qty * 100))
    assert (await repository.get_or_raise(a.id)).qty == 4
    # update_many changes the documents whose result is within the bounds: b (1 * 30), not a (4 * 30)
    result = await repository.update_many(Stock.price > 0, Stock.qty.set(Stock.qty * 30))
    assert result.modified_count == 1
    assert {item.sku: item.qty for item in await Stock.find(stocks).all()} == {"a": 4, "b": 30}


class Late(bsonic.Model, collection="late_stocks"):
    price: Attr[float]
    bonus: Attr[float] = field(default=2.0)  # declared after documents were stored
    total: Attr[float] = field(default=0.0)
    points: Attr[int | None] = field(default=None, read_names=("pts",))


async def test_set_leaves_out_documents_without_a_field_it_reads(models: bsonic.Client) -> None:
    # A document without bonus reads 2.0, and the expression would read null and store a null
    # total, which every read would then refuse: the guard leaves it alone.
    repository = models.model(Late)
    old, renamed = bsonic.ObjectId(), bsonic.ObjectId()
    await repository.collection.insert_many(
        [{"_id": old, "price": 3.0}, {"_id": renamed, "price": 1.0, "bonus": 1.0, "pts": 7}]
    )
    with pytest.raises(bsonic.ValidationError, match=r"bonus: a document without it reads its default"):
        await repository.update(old, Late.total.set(Late.price + Late.bonus))
    result = await repository.update_many(Late.price > 0, Late.total.set(Late.price + Late.bonus))
    assert result.modified_count == 1  # the document that has bonus
    with pytest.raises(bsonic.ValidationError, match=r"points: a document without it \(or holds it under an old"):
        await repository.update(renamed, Late.points.set(Late.points.if_null(0) + 1))
    assert {late.id: (late.total, late.points) for late in await Late.find(models).all()} == {
        old: (0.0, None),
        renamed: (2.0, 7),
    }
    updated = await repository.update(old, Late.bonus.set(1.0))
    assert updated is not None
    updated = await repository.update(old, Late.total.set(Late.price + Late.bonus))
    assert updated is not None
    assert updated.total == 4.0


async def test_writes_by_filter_set_computed_values(stocks: bsonic.Client) -> None:
    repository = stocks.model(Stock)
    result = await repository.update_many(Stock.qty >= 1, Stock.total.set(Stock.price * Stock.qty))
    assert result.modified_count == 2
    assert {item.sku: item.total for item in await Stock.find(stocks).all()} == {"a": 10.0, "b": 10.0}
    before = datetime.now(UTC) - timedelta(seconds=5)
    found = await repository.find_one_and_update(Stock.sku == "b", Stock.checked_at.set(expr.now()))
    assert found is not None
    assert found.checked_at is not None
    assert before <= found.checked_at <= datetime.now(UTC) + timedelta(seconds=5)
    await Stock.find(stocks, Stock.sku == "a").update(Stock.label.set(Stock.sku + Stock.sku))
    assert (await stock(stocks, "a")).label == "aa"


async def test_batches_and_transactions_send_pipeline_updates(stocks: bsonic.Client, topology: str) -> None:
    a, b = await stock(stocks, "a"), await stock(stocks, "b")
    async with stocks.batch_writer() as batch:
        batch.update(a, Stock.total.set(Stock.price * Stock.qty))
        batch.update(b, Stock.label.set(Stock.sku + "!"))
    assert batch.result == bsonic.BatchWriteResult(updated=2)
    assert (await stock(stocks, "a")).total == 10.0
    assert (await stock(stocks, "b")).label == "b!"
    if topology == "standalone":
        return  # transactions need a replica set or a sharded cluster
    a = await stock(stocks, "a")
    async with stocks.transaction() as transaction:
        transaction.update(a, Stock.qty.set(Stock.qty + 1), Stock.total.set(Stock.price * (Stock.qty + 1)))
    assert (a.qty, a.total) == (5, 12.5)


# ---- sums of the elements of arrays (#369) --------------------------------------------------------


class Part(bsonic.Document):
    qty: Attr[int] = field(default=1)


class CartLine(bsonic.Document):
    qty: Attr[int]
    price: Attr[float]
    cost: Attr[Decimal] = field(default=Decimal(0))
    discount: Attr[float | None] = field(default=None)
    parts: Attr[list[Part]] = field(default_factory=list)


class Cart(bsonic.Model, collection="carts"):
    name: Attr[str]
    lines: Attr[list[CartLine] | None] = field(default=None)
    scores: Attr[list[int]] = field(default_factory=list)
    fee: Attr[float] = field(default=0.0)
    total: Attr[float] = field(default=0.0, le=100)
    cost: Attr[Decimal] = field(default=Decimal(0))
    items: Attr[int] = field(default=0)


class CartTotals(bsonic.Document):
    name: Attr[str]
    total: Attr[float]
    items: Attr[int]
    discounts: Attr[float]


class AllCarts(bsonic.Document):
    total: Attr[float]
    parts: Attr[int]


@pytest.fixture
async def carts(models: bsonic.Client) -> bsonic.Client:
    await models.model(Cart).batch_create(
        [
            Cart(
                name="two",
                lines=[
                    CartLine(qty=2, price=2.5, cost=Decimal("1.10"), discount=0.5, parts=[Part(qty=2), Part(qty=3)]),
                    CartLine(qty=1, price=4.0, cost=Decimal("2.20")),
                ],
                scores=[1, 2, 3],
                fee=1.5,
            ),
            Cart(name="empty", lines=[], fee=1.0),
            Cart(name="none", fee=2.0),  # lines is null
        ]
    )
    return models


async def test_sum_of_sets_a_total_of_the_lines(carts: bsonic.Client) -> None:
    repository = carts.model(Cart)
    total = expr.sum_of(Cart.lines, CartLine.qty * CartLine.price) + Cart.fee
    result = await repository.update_many(
        Cart.fee > 0,
        Cart.total.set(total),
        Cart.cost.set(expr.sum_of(Cart.lines, lambda line: line.cost * line.qty)),
        Cart.items.set(expr.sum_of(Cart.lines, CartLine.qty) + expr.sum_of(Cart.scores)),
    )
    assert result.modified_count == 3
    stored = {cart.name: (cart.total, cart.cost, cart.items) for cart in await Cart.find(carts).all()}
    # A null, missing or empty array sums to 0; Decimal values stay exact.
    assert stored == {"two": (10.5, Decimal("4.40"), 9), "empty": (1.0, Decimal(0), 0), "none": (2.0, Decimal(0), 0)}
    # The field's bounds are guards on the computed value.
    two = await Cart.find(carts, Cart.name == "two").first()
    assert two is not None
    with pytest.raises(bsonic.ValidationError, match="would be outside its bounds"):
        await two.update(Cart.total.set(expr.sum_of(Cart.lines, CartLine.price * 100)))
    assert (await repository.get_or_raise(two.id)).total == 10.5


async def test_sum_of_selects_and_computes_in_aggregations(carts: bsonic.Client) -> None:
    big = await Cart.find(carts, expr.sum_of(Cart.lines, CartLine.qty * CartLine.price) > 5).all()
    assert [cart.name for cart in big] == ["two"]
    projected = (
        await Cart.aggregate(carts)
        .sort(Cart.name)
        .project(
            CartTotals,
            name=Cart.name,
            total=expr.sum_of(Cart.lines, CartLine.qty * CartLine.price) + Cart.fee,
            items=expr.sum_of(Cart.lines, CartLine.qty),
            discounts=expr.sum_of(Cart.lines, CartLine.discount),  # null counts nothing
        )
        .all()
    )
    assert [(row.name, row.total, row.items, row.discounts) for row in projected] == [
        ("empty", 1.0, 0, 0.0),
        ("none", 2.0, 0, 0.0),
        ("two", 10.5, 3, 0.5),
    ]
    (grouped,) = (
        await Cart.aggregate(carts)
        .group(
            None,
            total=bsonic.sum(expr.sum_of(Cart.lines, CartLine.qty * CartLine.price)),
            parts=bsonic.sum(expr.sum_of(Cart.lines, expr.sum_of(CartLine.parts, Part.qty))),
        )
        .into(AllCarts)
        .all()
    )
    assert (grouped.total, grouped.parts) == (9.0, 5)


class Bundle(bsonic.Model, collection="bundles"):
    lines: Attr[list[CartLine | None]] = field(default_factory=list)
    pets: Attr[list[Cat | Dog]] = field(default_factory=list)
    parts: Attr[int] = field(default=0)


class BundleCounts(bsonic.Document):
    cheap: Attr[int]
    young: Attr[int]


async def test_sum_of_counts_nothing_of_what_an_element_lacks(models: bsonic.Client) -> None:
    lines = [CartLine(qty=1, price=1.0, parts=[Part()]), None, CartLine(qty=1, price=9.0)]
    await models.model(Bundle).batch_create([Bundle(lines=lines, pets=[Cat(lives=1), Dog(), Dog()])])
    # A None element, and a Dog, have no price or lives: < and <= count neither (missing orders first).
    cheap = expr.sum_of(Bundle.lines, expr.cond(CartLine.price < 5, then=1, otherwise=0))
    young = expr.sum_of(Bundle.pets, lambda pet: expr.cond(pet.lives <= 5, then=1, otherwise=0))
    (counts,) = await Bundle.aggregate(models).project(BundleCounts, cheap=cheap, young=young).all()
    assert (counts.cheap, counts.young) == (1, 1)
    assert await Bundle.find(models, cheap == 1).count() == 1
    # size() of an element's array is 0 where the element is None, which $size alone fails on.
    await models.model(Bundle).update_many(
        Bundle.parts >= 0, Bundle.parts.set(expr.sum_of(Bundle.lines, expr.size(CartLine.parts)))
    )
    (bundle,) = await Bundle.find(models).all()
    assert bundle.parts == 1
