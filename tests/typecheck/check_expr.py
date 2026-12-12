"""What type checkers infer for aggregation expressions, of paths and ``bsonic.expr`` (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, assert_type

import bsonic
from bsonic import Attr, Expression, expr, field


class Line(bsonic.Document):
    qty: Attr[int]
    unit_price: Attr[float]
    cost: Attr[Decimal] = field(default=Decimal(0))
    discount: Attr[float | None] = field(default=None)
    sku: Attr[str] = field(default="")


class Order(bsonic.Model, collection="orders"):
    price: Attr[float]
    qty: Attr[int]
    total: Attr[float] = field(default=0.0)
    discount: Attr[float | None] = field(default=None)
    balance: Attr[Decimal] = field(default=Decimal(0))
    name: Attr[str] = field(default="")
    note: Attr[str | None] = field(default=None)
    paid_at: Attr[datetime]
    shipped_at: Attr[datetime | None] = field(default=None)
    day: Attr[date | None] = field(default=None)
    window: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str]] = field(default_factory=list)
    labels: Attr[set[str] | None] = field(default=None)
    lines: Attr[list[Line]] = field(default_factory=list)
    scores: Attr[list[int]] = field(default_factory=list)
    weights: Attr[list[float | None] | None] = field(default=None)
    amounts: Attr[frozenset[Decimal]] = field(default_factory=frozenset)


def arithmetic() -> None:
    assert_type(Order.price * Order.qty, Expression[float])
    assert_type(Order.qty * Order.qty, Expression[int])
    assert_type(Order.qty * 2, Expression[int])
    assert_type(Order.qty * 1.5, Expression[float])
    assert_type(Order.qty + Order.price, Expression[float])
    assert_type(2 + Order.qty, Expression[int])
    assert_type(1.5 - Order.qty, Expression[float])
    assert_type(10 / Order.price, Expression[float])
    assert_type(Order.balance * 2, Expression[Decimal])
    assert_type(Order.balance + Order.qty, Expression[Decimal])
    assert_type(Order.qty * Order.balance, Expression[Decimal])
    assert_type(Order.price / Order.qty, Expression[float])
    assert_type(Order.balance / 3, Expression[Decimal])
    assert_type(Order.price * Order.qty - Order.discount, Expression[float | None])
    assert_type(Order.price - Order.discount.if_null(0), Expression[float])
    assert_type(Order.discount.if_null(Order.price), Expression[float])
    assert_type(Order.name + "!", Expression[str])
    assert_type("#" + Order.name, Expression[str])
    assert_type(Order.note + "!", Expression[str | None])
    assert_type(Order.paid_at + timedelta(days=1), Expression[datetime])
    assert_type(Order.paid_at + Order.window, Expression[datetime])
    assert_type(Order.window + Order.paid_at, Expression[datetime])
    assert_type(Order.paid_at - Order.paid_at, Expression[timedelta])
    assert_type(Order.shipped_at - Order.paid_at, Expression[timedelta | None])
    assert_type(Order.paid_at - timedelta(hours=1), Expression[datetime])
    assert_type(Order.window - Order.window, Expression[timedelta])
    _ = Order.name + 1  # type: ignore[operator]
    _ = Order.qty + "1"  # type: ignore[operator]
    _ = Order.name * 2  # type: ignore[operator]
    _ = Order.paid_at * 2  # type: ignore[operator]
    _ = Order.paid_at + Order.paid_at  # type: ignore[operator]
    _ = Order.balance + 1.5  # type: ignore[operator]


def functions() -> None:
    # ty keeps the literals: Expression[Literal["bulk", "single"]], which is still an Expression[str].
    assert_type(expr.cond(Order.qty >= 100, then="bulk", otherwise="single"), Expression[str])  # ty: ignore[type-assertion-failure]
    assert_type(expr.cond(Order.qty >= 100, then=Order.price * 0.9, otherwise=Order.price), Expression[float])
    assert_type(expr.cond(Order.qty >= 100, then=0.0, otherwise=Order.price), Expression[float])
    assert_type(expr.cond(Order.qty >= 100, then=Order.note, otherwise=None), Expression[str | None])
    assert_type(expr.year(Order.paid_at), Expression[int])
    assert_type(expr.month(Order.shipped_at, timezone="Europe/Oslo"), Expression[int | None])
    assert_type(expr.day(Order.day), Expression[int | None])
    assert_type(expr.week(Order.paid_at), Expression[int])
    assert_type(expr.date_add(Order.paid_at, 30, "day"), Expression[datetime])
    assert_type(expr.date_add(Order.shipped_at, Order.qty, "hour"), Expression[datetime | None])
    assert_type(expr.date_diff(Order.paid_at, Order.paid_at, "day"), Expression[int])
    assert_type(expr.date_diff(Order.paid_at, Order.shipped_at, "week", start_of_week="monday"), Expression[int | None])
    assert_type(expr.date_trunc(Order.paid_at, "month"), Expression[datetime])
    assert_type(expr.now(), Expression[datetime])
    assert_type(expr.lower(Order.note), Expression[str])
    assert_type(expr.upper(Order.name), Expression[str])
    assert_type(expr.trim(Order.name), Expression[str])
    assert_type(expr.trim(Order.note), Expression[str | None])
    assert_type(expr.concat(Order.name, " ", expr.upper(Order.name)), Expression[str])
    assert_type(expr.concat(Order.name, Order.note), Expression[str | None])
    assert_type(expr.substr(Order.name, 0, 3), Expression[str])
    assert_type(expr.str_len(Order.name), Expression[int])
    assert_type(expr.abs(Order.qty), Expression[int])
    assert_type(expr.round(Order.price, 2), Expression[float])
    assert_type(expr.floor(Order.discount), Expression[float | None])
    assert_type(expr.ceil(Order.balance), Expression[Decimal])
    assert_type(expr.mod(Order.qty, 3), Expression[int])
    assert_type(expr.size(Order.tags), Expression[int])
    assert_type(expr.size(Order.labels), Expression[int])
    assert_type(expr.year(expr.date_add(Order.paid_at, 1, "year")), Expression[int])
    expr.year(Order.name)  # type: ignore[arg-type]
    expr.lower(Order.qty)  # type: ignore[arg-type]
    expr.str_len(Order.note)  # type: ignore[arg-type]
    expr.date_add(Order.paid_at, 1, "days")  # type: ignore[call-overload]
    expr.date_trunc(Order.day, "day")  # type: ignore[call-overload]
    expr.size(Order.name)  # type: ignore[arg-type]
    expr.abs(Order.name)  # type: ignore[arg-type]


def sums_of_elements() -> None:
    # The element's paths are typed by its class; a function's element is the list's element type.
    assert_type(expr.sum_of(Order.lines, Line.qty * Line.unit_price), Expression[float])
    assert_type(expr.sum_of(Order.lines, Line.qty * Line.unit_price) + Order.price, Expression[float])
    assert_type(expr.sum_of(Order.lines, Line.qty), Expression[int])
    assert_type(expr.sum_of(Order.lines, Line.cost * Line.qty), Expression[Decimal])
    assert_type(expr.sum_of(Order.lines, Line.discount), Expression[float])  # null counts nothing
    assert_type(expr.sum_of(Order.scores), Expression[int])
    assert_type(expr.sum_of(Order.weights), Expression[float])
    assert_type(expr.sum_of(Order.amounts), Expression[Decimal])
    # A function's element has fields that type checkers cannot see (line.unit_price is Path[Any]):
    # its sum is Expression[Any], whose type set() and comparisons check only when it is built.
    assert_type(expr.sum_of(Order.lines, lambda line: line.unit_price), Expression[Any])
    assert_type(expr.sum_of(Order.lines, lambda line: line.qty * line.unit_price), Expression[Any])
    assert_type(expr.sum_of(Order.lines, lambda line: line.cost), Expression[Any])
    assert_type(expr.sum_of(Order.scores, lambda score: score * 2), Expression[Any])
    Order.qty.set(expr.sum_of(Order.lines, lambda line: line.unit_price))  # refused when it is built, not here
    assert_type(Order.total.set(expr.sum_of(Order.lines, Line.qty * Line.unit_price) + 1.5), bsonic.UpdateAction)
    assert_type(expr.sum_of(Order.lines, Line.qty) > 10, bsonic.Condition)
    expr.sum_of(Order.tags)  # type: ignore[arg-type]
    expr.sum_of(Order.price)  # type: ignore[arg-type]
    expr.sum_of(Order.lines, Line.sku)  # type: ignore[arg-type]
    Order.qty.set(expr.sum_of(Order.lines, Line.unit_price))  # type: ignore[arg-type]


def comparisons() -> None:
    assert_type(Order.price * Order.qty > 100, bsonic.Condition)
    assert_type(Order.price * Order.qty > 99.5, bsonic.Condition)
    assert_type(Order.shipped_at > Order.paid_at, bsonic.Condition)
    assert_type(Order.paid_at < Order.shipped_at, bsonic.Condition)
    assert_type(Order.price >= Order.qty, bsonic.Condition)
    assert_type(Order.qty <= Order.price, bsonic.Condition)
    assert_type(Order.discount == Order.price, bsonic.Condition)
    assert_type(Order.balance > Order.qty, bsonic.Condition)
    assert_type(Order.shipped_at - Order.paid_at > timedelta(days=2), bsonic.Condition)
    assert_type(expr.lower(Order.name) == "a", bsonic.Condition)
    assert_type(expr.year(Order.paid_at) == 2026, bsonic.Condition)
    assert_type((Order.price - Order.discount) == None, bsonic.Condition)  # noqa: E711
    assert_type(Order.balance * 2 < Decimal(5), bsonic.Condition)
    assert_type((Order.qty > 1) & (Order.price > Order.qty), bsonic.Condition)
    _ = Order.price > Order.name  # type: ignore[operator]
    _ = Order.paid_at > Order.window  # type: ignore[operator]


def updates() -> None:
    assert_type(Order.total.set(Order.price * Order.qty), bsonic.UpdateAction)
    assert_type(Order.total.set(Order.qty * 2), bsonic.UpdateAction)
    assert_type(Order.total.set(Order.price), bsonic.UpdateAction)
    assert_type(Order.discount.set(Order.price - Order.discount), bsonic.UpdateAction)
    assert_type(Order.discount.set(Order.price), bsonic.UpdateAction)
    assert_type(Order.balance.set(Order.balance * Order.qty), bsonic.UpdateAction)
    assert_type(Order.balance.set(Order.qty), bsonic.UpdateAction)
    assert_type(Order.name.set(expr.upper(Order.name)), bsonic.UpdateAction)
    assert_type(Order.note.set(Order.note + "!"), bsonic.UpdateAction)
    assert_type(Order.shipped_at.set(Order.paid_at + timedelta(days=1)), bsonic.UpdateAction)
    assert_type(Order.shipped_at.set(expr.now()), bsonic.UpdateAction)
    assert_type(Order.window.set(Order.paid_at - Order.paid_at), bsonic.UpdateAction)
    Order.qty.set(Order.price)  # type: ignore[arg-type]
    Order.total.set(Order.discount)  # type: ignore[arg-type]
    Order.name.set(Order.qty)  # type: ignore[arg-type]
    Order.paid_at.set(Order.shipped_at)  # type: ignore[arg-type]
    Order.qty.set(Order.balance)  # type: ignore[arg-type]
