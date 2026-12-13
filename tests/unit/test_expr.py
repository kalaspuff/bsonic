"""Aggregation expressions: what arithmetic of paths and ``bsonic.expr`` compile to, and what they refuse."""

from __future__ import annotations

import enum
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest

import bsonic
from bsonic import Attr, Expression, F, UpdateAction, ValidationError, expr, field
from bsonic.expressions import _plain, compile_update


class Status(enum.StrEnum):
    NEW = "new"
    PAID = "paid"


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1)


class Address(bsonic.Document):
    city: Attr[str] = field(default="Oslo")
    zip: Attr[int] = field(default=0)


class Order(bsonic.Model, collection="orders"):
    price: Attr[float]
    qty: Attr[int]
    discount: Attr[float | None] = field(default=None)
    balance: Attr[Decimal] = field(default=Decimal(0))
    name: Attr[str] = field(default="", stored_name="n")
    note: Attr[str | None] = field(default=None)
    status: Attr[Status] = field(default=Status.NEW)
    paid_at: Attr[datetime]
    shipped_at: Attr[datetime | None] = field(default=None)
    day: Attr[date | None] = field(default=None)
    window: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str]] = field(default_factory=list)
    lines: Attr[list[Line]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)
    home: Attr[Address] = field(default_factory=Address)
    counts: Attr[dict[str, int]] = field(default_factory=dict)
    flag: Attr[bool] = field(default=False)
    token: Attr[str] = field(default="", secret=True)
    seen: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())


class User(bsonic.Model, collection="users"):
    age: Attr[int]


def compiled(expression: Expression[Any]) -> Any:
    return expression.to_expression()


# ---- arithmetic ---------------------------------------------------------------------------------


def test_arithmetic_of_paths_and_constants() -> None:
    assert compiled(Order.price * Order.qty) == {"$multiply": ["$price", "$qty"]}
    assert compiled(Order.qty + 1) == {"$add": ["$qty", {"$literal": 1}]}
    assert compiled(2 + Order.qty) == {"$add": [{"$literal": 2}, "$qty"]}
    assert compiled(Order.price - Order.qty) == {"$subtract": ["$price", "$qty"]}
    assert compiled(10 - Order.qty) == {"$subtract": [{"$literal": 10}, "$qty"]}
    assert compiled(Order.price / 2) == {"$divide": ["$price", {"$literal": 2}]}
    assert compiled(1.5 / Order.price) == {"$divide": [{"$literal": 1.5}, "$price"]}
    assert compiled(3 * Order.balance) == {"$multiply": [{"$literal": 3}, "$balance"]}
    assert compiled(Order.balance * Decimal("1.5")) == {"$multiply": ["$balance", {"$literal": Decimal("1.5")}]}


def test_stored_names_and_embedded_documents() -> None:
    assert compiled(Order.name + "!") == {"$concat": ["$n", {"$literal": "!"}]}
    assert compiled(Order.address.zip + 1) == {"$add": ["$address.zip", {"$literal": 1}]}
    assert compiled(F("other") * 2) == {"$multiply": ["$other", {"$literal": 2}]}


def test_chains_of_one_operator_are_flattened() -> None:
    assert compiled(Order.price * Order.qty * 2) == {"$multiply": ["$price", "$qty", {"$literal": 2}]}
    assert compiled(Order.name + " " + Order.name) == {"$concat": ["$n", {"$literal": " "}, "$n"]}
    assert compiled(Order.qty - 1 - 1) == {"$subtract": [{"$subtract": ["$qty", {"$literal": 1}]}, {"$literal": 1}]}
    assert compiled(Order.qty + (Order.qty + 1)) == {"$add": ["$qty", {"$add": ["$qty", {"$literal": 1}]}]}


def test_result_types() -> None:
    assert (Order.price * Order.qty)._type.name == "float"  # type: ignore[union-attr]
    assert (Order.qty * 2)._type.name == "int"  # type: ignore[union-attr]
    assert (Order.qty / 2)._type.name == "float"  # type: ignore[union-attr]
    assert (Order.balance / 2)._type.name == "Decimal"  # type: ignore[union-attr]
    assert (Order.price - Order.discount)._type.name == "float | None"  # type: ignore[union-attr]
    assert (Order.shipped_at - Order.paid_at)._type.name == "timedelta | None"  # type: ignore[union-attr]
    assert (F("x") * 2)._type is None


def test_dates_and_durations() -> None:
    assert compiled(Order.paid_at + timedelta(days=1)) == {"$add": ["$paid_at", {"$literal": 86_400_000}]}
    assert compiled(Order.paid_at - Order.window) == {"$subtract": ["$paid_at", "$window"]}
    assert compiled(Order.shipped_at - Order.paid_at) == {"$subtract": ["$shipped_at", "$paid_at"]}
    when = datetime(2026, 1, 2, tzinfo=UTC)
    assert compiled(when - Order.paid_at) == {"$subtract": [{"$literal": when}, "$paid_at"]}
    assert compiled(Order.window + Order.paid_at) == {"$add": ["$window", "$paid_at"]}


def test_strings_that_look_like_paths_or_operators_stay_values() -> None:
    assert compiled(Order.name + "$where") == {"$concat": ["$n", {"$literal": "$where"}]}
    assert compiled(expr.concat(Order.name, "$$ROOT")) == {"$concat": ["$n", {"$literal": "$$ROOT"}]}
    assert compiled(expr.year(Order.paid_at, timezone="$n")) == {
        "$year": {"date": "$paid_at", "timezone": {"$literal": "$n"}}
    }
    assert compiled(Order.discount.if_null(0)) == {"$ifNull": ["$discount", {"$literal": 0.0}]}


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: Order.name + 1, "no \\+ of str and int"),  # type: ignore[operator]
        (lambda: Order.qty + "1", "no \\+ of int and str"),  # type: ignore[operator]
        (lambda: Order.name * 2, "no \\* of str and int"),  # type: ignore[operator]
        (lambda: Order.paid_at * 2, "no \\* of datetime and int"),  # type: ignore[operator]
        (lambda: Order.paid_at + Order.paid_at, "no \\+ of datetime and datetime"),  # type: ignore[operator]
        (lambda: Order.flag + 1, "not bools"),
        (lambda: Order.qty + True, "not bools"),
        (lambda: Order.qty + None, "None is no operand"),  # type: ignore[operator]
        (lambda: Order.qty + (Order.qty > 1), "a condition is no number"),  # type: ignore[operator]
        (lambda: Order.qty + {"a": 1}, "arithmetic takes numbers"),  # type: ignore[operator]
        (lambda: Order.seen + timedelta(1), "has a codec"),
        (lambda: Order.status + "x", None),
    ],
)
def test_refused_arithmetic(build: Any, message: str | None) -> None:
    if message is None:  # a str enum is a string to MongoDB
        assert compiled(build()) == {"$concat": ["$status", {"$literal": "x"}]}
        return
    with pytest.raises(TypeError, match=message):
        build()


def test_a_division_by_a_constant_zero_is_refused() -> None:
    with pytest.raises(ValueError, match="division by zero"):
        _ = Order.price / 0
    with pytest.raises(ValueError, match="divisor of 0"):
        expr.mod(Order.qty, 0)


def test_constants_are_checked() -> None:
    with pytest.raises(ValueError, match="aware"):
        _ = Order.paid_at - datetime(2026, 1, 1)


# ---- paths that expressions cannot read ---------------------------------------------------------


def test_paths_through_arrays_and_positions_are_refused() -> None:
    with pytest.raises(TypeError, match="goes through the array 'lines'"):
        compiled(Order.lines.qty + 1)
    with pytest.raises(TypeError, match="by its position"):
        compiled(expr.concat(Order.tags[0], "x"))
    with pytest.raises(TypeError, match="each\\(\\), where\\(\\)"):
        compiled(Order.lines.each().qty + 1)
    with pytest.raises(TypeError, match="relative to Line documents"):
        compiled(Line.qty + 1)


# ---- if_null and cond ---------------------------------------------------------------------------


def test_if_null() -> None:
    assert compiled(Order.note.if_null("")) == {"$ifNull": ["$note", {"$literal": ""}]}
    assert compiled(Order.discount.if_null(Order.price)) == {"$ifNull": ["$discount", "$price"]}
    assert (Order.discount.if_null(0))._type.name == "float"  # type: ignore[union-attr]
    assert compiled(Order.window.if_null(timedelta(seconds=1))) == {"$ifNull": ["$window", {"$literal": 1000}]}
    assert compiled((Order.price - Order.discount).if_null(0.0)) == {
        "$ifNull": [{"$subtract": ["$price", "$discount"]}, {"$literal": 0.0}]
    }
    with pytest.raises(ValidationError, match=r"Order\.discount"):
        Order.discount.if_null("none")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="changes nothing"):
        Order.discount.if_null(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="do not mix"):
        Order.discount.if_null(Order.name)  # type: ignore[arg-type]


def test_cond_translates_conditions_with_the_meaning_they_have_in_filters() -> None:
    assert compiled(expr.cond(Order.qty >= 100, then="bulk", otherwise="single")) == {
        "$cond": {
            "if": {"$gte": ["$qty", {"$literal": 100}]},
            "then": {"$literal": "bulk"},
            "else": {"$literal": "single"},
        }
    }
    # A filter's $lt matches no null or missing value: the expression says so.
    assert compiled(expr.cond(Order.discount < 5, then=1, otherwise=0))["$cond"]["if"] == {
        "$and": [{"$gt": ["$discount", None]}, {"$lt": ["$discount", {"$literal": 5.0}]}]
    }
    assert compiled(expr.cond(Order.qty < 5, then=1, otherwise=0))["$cond"]["if"] == {"$lt": ["$qty", {"$literal": 5}]}
    # or_() of no conditions matches nothing: false (#620); ~ of it, true.
    assert compiled(expr.cond(bsonic.or_(), then=1, otherwise=0))["$cond"]["if"] == {"$literal": False}
    assert compiled(expr.cond(~bsonic.or_(), then=1, otherwise=0))["$cond"]["if"] == {"$not": [{"$literal": False}]}
    # == None matches null and missing.
    assert compiled(expr.cond(Order.note == None, then=1, otherwise=0))["$cond"]["if"] == {  # noqa: E711
        "$eq": [{"$ifNull": ["$note", None]}, None]
    }
    test = (Order.status.is_in([Status.PAID]) & Order.note.exists()) | ~(Order.qty != 1)
    assert compiled(expr.cond(test, then=1, otherwise=0))["$cond"]["if"] == {
        "$or": [
            {
                "$and": [
                    {"$in": [{"$ifNull": ["$status", None]}, {"$literal": ["paid"]}]},
                    {"$ne": [{"$type": "$note"}, "missing"]},
                ]
            },
            {"$not": [{"$ne": ["$qty", {"$literal": 1}]}]},
        ]
    }
    assert compiled(expr.cond(Order.qty.not_in([1, 2]), then=1, otherwise=0))["$cond"]["if"] == {
        "$not": [{"$in": [{"$ifNull": ["$qty", None]}, {"$literal": [1, 2]}]}]
    }


def test_cond_reads_values_below_a_document_or_dict_that_may_be_missing_as_missing() -> None:
    # address may be None or missing, and counts may lack the key: so may the values below them.
    assert compiled(expr.cond(Order.address.zip < 5, then=1, otherwise=0))["$cond"]["if"] == {
        "$and": [{"$gt": ["$address.zip", None]}, {"$lt": ["$address.zip", {"$literal": 5}]}]
    }
    assert compiled(expr.cond(Order.counts["a"] <= 5, then=1, otherwise=0))["$cond"]["if"] == {
        "$and": [{"$gt": ["$counts.a", None]}, {"$lte": ["$counts.a", {"$literal": 5}]}]
    }
    assert compiled(expr.cond(Order.address.zip == None, then=1, otherwise=0))["$cond"]["if"] == {  # noqa: E711
        "$eq": [{"$ifNull": ["$address.zip", None]}, None]
    }
    # home is never None: its fields are there
    assert compiled(expr.cond(Order.home.zip < 5, then=1, otherwise=0))["$cond"]["if"] == {
        "$lt": ["$home.zip", {"$literal": 5}]
    }
    assert (Order.address.zip + 1)._type.name == "int | None"  # type: ignore[union-attr]
    with pytest.raises(TypeError, match="may be None"):
        expr.str_len(Order.address.city)
    assert compiled(expr.str_len(Order.home.city)) == {"$strLenCP": "$home.city"}


def test_cond_types_and_encodes_branches_by_each_other() -> None:
    expression = expr.cond(Order.qty > 1, then=Order.window, otherwise=timedelta(seconds=2))
    assert compiled(expression)["$cond"]["else"] == {"$literal": 2000}
    assert expression._type.name == "timedelta"  # type: ignore[union-attr]
    mixed = expr.cond(Order.qty > 1, then=1, otherwise=2.5)
    assert mixed._type.name == "float"  # type: ignore[union-attr]
    nullable = expr.cond(Order.qty > 1, then=Order.price, otherwise=None)
    assert nullable._type.name == "float | None"  # type: ignore[union-attr]
    # numbers of different types: the result is the widest, each branch keeps its own values
    widened = expr.cond(Order.qty > 1, then=Order.qty, otherwise=Order.qty * 1.5)
    assert widened._type.name == "float"  # type: ignore[union-attr]
    assert expr.cond(Order.qty > 1, then=Order.qty, otherwise=1.5)._type.name == "float"  # type: ignore[union-attr]
    assert compiled(expr.cond(Order.qty > 1, then=Order.balance, otherwise=1))["$cond"]["else"] == {"$literal": 1}
    assert expr.cond(Order.qty > 1, then=Order.balance, otherwise=1)._type.name == "Decimal"  # type: ignore[union-attr]
    # a str enum beside a str: strings
    strings = expr.cond(Order.qty > 1, then=Order.status, otherwise=Order.name)
    assert compiled(strings)["$cond"]["else"] == "$n"
    assert strings._type.name == "str"  # type: ignore[union-attr]
    assert compiled(expr.cond(Order.qty > 1, then=Order.status, otherwise="paid"))["$cond"]["else"] == {
        "$literal": "paid"
    }
    with pytest.raises(TypeError, match="does not take"):
        expr.cond(Order.qty > 1, then=Order.status, otherwise="lost")
    with pytest.raises(TypeError, match="do not mix"):
        expr.cond(Order.qty > 1, then=Order.price, otherwise=Order.name)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="does not take"):
        expr.cond(Order.qty > 1, then=Order.price, otherwise="x")


@pytest.mark.parametrize(
    "condition",
    [
        lambda: Order.tags.contains("x"),
        lambda: Order.lines.sku == "x",
        lambda: Order.name.starts_with("a"),
        lambda: Order.tags.size() > 1,
        lambda: bsonic.raw_filter({"a": 1}),
    ],
)
def test_cond_refuses_conditions_without_an_expression_form(condition: Any) -> None:
    with pytest.raises(TypeError, match="expression"):
        expr.cond(condition(), then=1, otherwise=0)


# ---- functions -----------------------------------------------------------------------------------


def test_date_functions() -> None:
    assert compiled(expr.year(Order.paid_at)) == {"$year": "$paid_at"}
    assert compiled(expr.day(Order.day)) == {"$dayOfMonth": "$day"}
    assert compiled(expr.date_add(Order.paid_at, 30, "day")) == {
        "$dateAdd": {"startDate": "$paid_at", "unit": "day", "amount": {"$literal": 30}}
    }
    assert compiled(expr.date_diff(Order.paid_at, Order.shipped_at, "week", start_of_week="monday")) == {
        "$dateDiff": {"startDate": "$paid_at", "endDate": "$shipped_at", "unit": "week", "startOfWeek": "monday"}
    }
    assert compiled(expr.date_trunc(Order.paid_at, "hour", bin_size=6, timezone="Europe/Oslo")) == {
        "$dateTrunc": {"date": "$paid_at", "unit": "hour", "binSize": 6, "timezone": {"$literal": "Europe/Oslo"}}
    }
    assert compiled(expr.now()) == "$$NOW"
    assert compiled(expr.year(expr.now())) == {"$year": "$$NOW"}
    assert expr.month(Order.shipped_at)._type.name == "int | None"  # type: ignore[union-attr]


def test_date_functions_refuse_misuse() -> None:
    with pytest.raises(TypeError, match="datetime"):
        expr.year(Order.name)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unit= takes one of"):
        expr.date_add(Order.paid_at, 1, "days")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="amount= takes an int"):
        expr.date_add(Order.paid_at, 1.5, "day")  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="start_of_week= applies"):
        expr.date_diff(Order.paid_at, Order.paid_at, "day", start_of_week="monday")
    with pytest.raises(ValueError, match="bin_size"):
        expr.date_trunc(Order.paid_at, "day", bin_size=0)
    with pytest.raises(TypeError, match="timezone="):
        expr.year(Order.paid_at, timezone="")
    with pytest.raises(TypeError, match="has a codec"):
        expr.year(Order.seen)


@pytest.mark.parametrize(
    "build",
    [
        lambda: expr.day(Order.day, timezone="America/New_York"),
        lambda: expr.year(Order.day, timezone="+02:00"),
        lambda: expr.week(Order.day.if_null(date(2026, 1, 1)), timezone="Europe/Oslo"),
        lambda: expr.day_of_week(expr.cond(Order.qty > 1, then=Order.day, otherwise=None), timezone="UTC"),
        lambda: expr.date_diff(Order.day, Order.paid_at, "day", timezone="Europe/Oslo"),
        lambda: expr.date_diff(Order.paid_at, Order.day, "month", timezone="-05:00"),
    ],
)
def test_date_functions_refuse_a_timezone_of_dates(build: Any) -> None:
    # bsonic stores a date as midnight UTC: in a time zone west of UTC that is the day before
    with pytest.raises(
        TypeError, match=r"timezone= does not apply to .*, a date: bsonic stores a date as midnight UTC"
    ):
        build()


def test_date_functions_of_dates_without_a_timezone() -> None:
    assert compiled(expr.month(Order.day)) == {"$month": "$day"}
    assert compiled(expr.date_diff(Order.day, Order.day, "day")) == {
        "$dateDiff": {"startDate": "$day", "endDate": "$day", "unit": "day"}
    }
    assert compiled(expr.date_diff(Order.paid_at, Order.shipped_at, "day", timezone="Europe/Oslo")) == {
        "$dateDiff": {
            "startDate": "$paid_at",
            "endDate": "$shipped_at",
            "unit": "day",
            "timezone": {"$literal": "Europe/Oslo"},
        }
    }


def test_string_functions() -> None:
    assert compiled(expr.lower(Order.name)) == {"$toLower": "$n"}
    assert compiled(expr.upper(Order.status)) == {"$toUpper": "$status"}
    assert compiled(expr.trim(Order.note, chars=" -")) == {"$trim": {"input": "$note", "chars": {"$literal": " -"}}}
    assert compiled(expr.substr(Order.name, 1, 3)) == {"$substrCP": ["$n", {"$literal": 1}, {"$literal": 3}]}
    assert compiled(expr.str_len(Order.note.if_null(""))) == {"$strLenCP": {"$ifNull": ["$note", {"$literal": ""}]}}
    assert expr.lower(Order.note)._type.name == "str"  # type: ignore[union-attr]
    assert expr.concat(Order.name, Order.note)._type.name == "str | None"  # type: ignore[union-attr]
    with pytest.raises(TypeError, match="if_null"):
        expr.str_len(Order.note)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="of a str"):
        expr.lower(Order.qty)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="at least one"):
        expr.concat()
    with pytest.raises(ValueError, match="start"):
        expr.substr(Order.name, -1, 2)


def test_number_functions() -> None:
    assert compiled(expr.abs(Order.qty)) == {"$abs": "$qty"}
    assert compiled(expr.floor(Order.price)) == {"$floor": "$price"}
    assert compiled(expr.ceil(Order.balance)) == {"$ceil": "$balance"}
    assert compiled(expr.round(Order.price, 2)) == {"$round": ["$price", 2]}
    assert compiled(expr.mod(Order.qty, 3)) == {"$mod": ["$qty", {"$literal": 3}]}
    assert compiled(expr.mod(Order.price, Order.qty)) == {"$mod": ["$price", "$qty"]}
    assert expr.mod(Order.price, Order.qty)._type.name == "float"  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="places"):
        expr.round(Order.price, 100)
    with pytest.raises(TypeError, match="of a number"):
        expr.abs(Order.name)  # type: ignore[arg-type]


def test_size() -> None:
    assert compiled(expr.size(Order.tags)) == {"$size": "$tags"}
    assert compiled(expr.size(F("maybe"))) == {"$size": {"$ifNull": ["$maybe", {"$literal": []}]}}
    with pytest.raises(TypeError, match="list or a set"):
        expr.size(Order.name)  # type: ignore[arg-type]


# ---- comparisons: conditions ---------------------------------------------------------------------


def filtered(condition: bsonic.Condition) -> Any:
    return condition.to_filter()


def test_comparisons_of_paths_and_expressions_are_expr_conditions() -> None:
    assert filtered(Order.price * Order.qty > 100) == {
        "$expr": {"$gt": [{"$multiply": ["$price", "$qty"]}, {"$literal": 100}]}
    }
    assert filtered(Order.paid_at < Order.window + Order.paid_at) == {
        "$expr": {"$lt": ["$paid_at", {"$add": ["$window", "$paid_at"]}]}
    }
    assert filtered(Order.price >= Order.qty) == {"$expr": {"$gte": ["$price", "$qty"]}}
    assert filtered(Order.shipped_at - Order.paid_at > timedelta(days=2)) == {
        "$expr": {"$gt": [{"$subtract": ["$shipped_at", "$paid_at"]}, {"$literal": 172800000}]}
    }
    # a value stays a value, whatever it holds
    assert filtered(expr.lower(Order.name) == "$where") == {
        "$expr": {"$eq": [{"$toLower": "$n"}, {"$literal": "$where"}]}
    }
    # a number of another type compares as it is
    assert filtered(Order.qty * 2 > 2.5) == {
        "$expr": {"$gt": [{"$multiply": ["$qty", {"$literal": 2}]}, {"$literal": 2.5}]}
    }
    # a comparison with a value alone stays a filter, which an index can serve
    assert filtered(Order.qty > 1) == {"qty": {"$gt": 1}}
    assert filtered((Order.qty > 1) & (Order.price > Order.qty)) == {
        "$and": [{"qty": {"$gt": 1}}, {"$expr": {"$gt": ["$price", "$qty"]}}]
    }
    assert filtered(~(Order.price > Order.qty)) == {"$nor": [{"$expr": {"$gt": ["$price", "$qty"]}}]}


def test_comparisons_keep_the_null_rules_of_filters() -> None:
    # < and <=: the smaller side must have a value
    assert filtered(Order.shipped_at < Order.paid_at) == {
        "$expr": {"$and": [{"$gt": ["$shipped_at", None]}, {"$lt": ["$shipped_at", "$paid_at"]}]}
    }
    assert filtered(Order.paid_at < Order.shipped_at) == {"$expr": {"$lt": ["$paid_at", "$shipped_at"]}}
    # > and >=: the right side is the smaller one
    assert filtered(Order.paid_at >= Order.shipped_at) == {
        "$expr": {"$and": [{"$gt": ["$shipped_at", None]}, {"$gte": ["$paid_at", "$shipped_at"]}]}
    }
    assert filtered(Order.shipped_at > Order.paid_at) == {"$expr": {"$gt": ["$shipped_at", "$paid_at"]}}
    assert filtered(Order.price - Order.discount <= 1) == {
        "$expr": {
            "$and": [
                {"$gt": [{"$subtract": ["$price", "$discount"]}, None]},
                {"$lte": [{"$subtract": ["$price", "$discount"]}, {"$literal": 1.0}]},
            ]
        }
    }
    # == and != : null and missing alike when both sides may lack a value
    assert filtered(Order.discount == Order.price) == {"$expr": {"$eq": ["$discount", "$price"]}}
    assert filtered(Order.shipped_at == expr.cond(Order.qty > 1, then=Order.paid_at, otherwise=None)) == {
        "$expr": {
            "$eq": [
                {"$ifNull": ["$shipped_at", None]},
                {
                    "$ifNull": [
                        {
                            "$cond": {
                                "if": {"$gt": ["$qty", {"$literal": 1}]},
                                "then": "$paid_at",
                                "else": {"$literal": None},
                            }
                        },
                        None,
                    ]
                },
            ]
        }
    }
    assert filtered((Order.price - Order.discount) == None) == {  # noqa: E711
        "$expr": {"$eq": [{"$ifNull": [{"$subtract": ["$price", "$discount"]}, None]}, None]}
    }
    # a missing value beside one that has a value compares as a null does
    assert filtered(Order.qty != Order.address.zip) == {"$expr": {"$ne": ["$qty", "$address.zip"]}}


def test_comparisons_refuse_misuse() -> None:
    with pytest.raises(TypeError, match="do not mix"):
        _ = Order.price > Order.name  # type: ignore[operator]
    with pytest.raises(TypeError, match="does not take"):
        _ = Order.qty + 1 == "x"
    with pytest.raises(TypeError, match="== None"):
        _ = Order.qty + 1 < None  # type: ignore[operator]
    with pytest.raises(TypeError, match="codec"):
        _ = Order.seen > Order.paid_at
    with pytest.raises(TypeError, match="cond"):
        _ = Order.qty + 1 == (Order.qty > 1)
    # $expr reads the top-level document: not an element's fields
    with pytest.raises(TypeError, match="top-level document"):
        Order.lines.elem_match(Line.qty > Line.qty + 1)
    with pytest.raises(TypeError, match="top-level document"):
        Order.lines.pull(Line.qty > Line.qty + 1)
    with pytest.raises(TypeError, match="top-level document"):
        Order.lines.where(Line.qty > Line.qty + 1)
    # a partial index's filter
    with pytest.raises(TypeError, match=r"partial filters cannot use \$expr"):

        class Indexed(bsonic.Model, collection="indexed"):  # pyright: ignore[reportUnusedClass]
            a: Attr[int]
            b: Attr[int]

            by_a = bsonic.Index("a", partial_filter=F("a") > F("b"))


def test_comparisons_hide_the_constants_of_secret_fields() -> None:
    assert repr(expr.lower(Order.token) == "abc") == (
        "Condition({'$expr': {'$eq': [{'$toLower': '$token'}, {'$literal': <secret>}]}})"
    )
    assert filtered(expr.lower(Order.token) == "abc")["$expr"]["$eq"][1] == {"$literal": "abc"}


def test_conditions_in_cond_translate_comparisons_of_expressions() -> None:
    assert compiled(expr.cond(Order.shipped_at < Order.paid_at, then=1, otherwise=0))["$cond"]["if"] == {
        "$and": [{"$gt": ["$shipped_at", None]}, {"$lt": ["$shipped_at", "$paid_at"]}]
    }


# ---- set(): pipeline updates ---------------------------------------------------------------------


class Bounded(bsonic.Model, collection="bounded"):
    qty: Attr[int] = field(default=0, ge=0, le=1000)
    price: Attr[float] = field(default=0.0)
    name: Attr[str] = field(default="", max_length=10)
    code: Attr[str] = field(default="", pattern="^[a-z]*$")
    rating: Attr[float | None] = field(default=None, gt=0)
    address: Attr[Address | None] = field(default=None)
    nick: Attr[str | None] = field(default=None, store_none=False)
    memo: Attr[str | None] = field(default="n/a")
    version: Attr[str] = bsonic.version()


def pipeline(*actions: bsonic.UpdateAction, model: type = Order) -> Any:
    return _plain(compile_update(actions, model).update)


def guards(*actions: bsonic.UpdateAction, model: type = Bounded) -> list[Any]:
    return [condition.to_filter() for condition, _ in compile_update(actions, model).guards]


def test_set_of_an_expression_is_a_pipeline() -> None:
    assert pipeline(Order.price.set(Order.price * Order.qty)) == [
        {"$set": {"price": {"$multiply": ["$price", "$qty"]}}}
    ]
    # values beside an expression are literals, removals an $unset stage after the $set stage
    assert pipeline(Order.price.set(Order.price * 2), Order.name.set("$where"), Order.discount.remove()) == [
        {"$set": {"price": {"$multiply": ["$price", {"$literal": 2}]}, "n": {"$literal": "$where"}}},
        {"$unset": ["discount"]},
    ]
    assert pipeline(Order.balance.set(Order.qty)) == [{"$set": {"balance": "$qty"}}]  # a Decimal field reads ints
    assert pipeline(Order.shipped_at.set(Order.paid_at + timedelta(days=1))) == [
        {"$set": {"shipped_at": {"$add": ["$paid_at", {"$literal": 86400000}]}}}
    ]
    assert pipeline(Order.name.set(Order.status)) == [{"$set": {"n": "$status"}}]
    assert pipeline(Order.status.set(expr.cond(Order.qty > 1, then=Order.status, otherwise=Status.PAID))) == [
        {
            "$set": {
                "status": {
                    "$cond": {"if": {"$gt": ["$qty", {"$literal": 1}]}, "then": "$status", "else": {"$literal": "paid"}}
                }
            }
        }
    ]
    assert pipeline(Order.home.zip.set(Order.home.zip + 1)) == [
        {"$set": {"home.zip": {"$add": ["$home.zip", {"$literal": 1}]}}}
    ]
    # an update without an expression stays a document of operators
    assert pipeline(Order.price.set(2.0)) == {"$set": {"price": 2.0}}
    assert repr(Order.token.set(Order.token + "x")) == (
        "UpdateAction([{'$set': {'token': {'$concat': ['$token', {'$literal': <secret>}]}}}])"
    )


def test_set_of_an_expression_checks_the_field_holds_its_values() -> None:
    with pytest.raises(TypeError, match=r"Order.qty is int, and the values are float"):
        Order.qty.set(Order.price)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is float, and the values are str"):
        Order.price.set(Order.name)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is Status, and the values are str"):
        Order.status.set(Order.name)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"may be None.*if_null"):
        Order.price.set(Order.discount)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="may be None"):
        Order.home.zip.set(Order.address.zip + 1)
    with pytest.raises(TypeError, match="any type"):
        Order.qty.set(F("other") + 1)
    with pytest.raises(TypeError, match="codec"):
        Order.seen.set(Order.paid_at)
    with pytest.raises(TypeError, match="by its position"):
        Order.tags[0].set(Order.name)
    with pytest.raises(TypeError, match="names elements for updates"):
        Order.lines.each().qty.set(Order.qty)
    with pytest.raises(TypeError, match=r"sets updated_at|id cannot change"):
        Order.id.set(Order.id)
    assert pipeline(Order.discount.set(Order.discount * 2)) == [
        {"$set": {"discount": {"$ifNull": [{"$multiply": ["$discount", {"$literal": 2}]}, None]}}}
    ]


def test_set_of_an_expression_refuses_paths_of_its_value_that_a_pipeline_misreads_when_it_is_built() -> None:
    # An update is never compiled in an aggregation, so set() checks the paths it reads at once,
    # as it does its target, rather than when the update is sent.
    with pytest.raises(TypeError, match="goes through the array 'lines'"):
        Order.qty.set(Order.lines.qty * 2)
    with pytest.raises(TypeError, match="by its position"):
        Order.name.set(Order.tags[0])
    with pytest.raises(TypeError, match="by its position"):
        Order.name.set(expr.concat(Order.tags[0], "!"))
    with pytest.raises(TypeError, match="names elements for updates"):
        Order.qty.set(Order.lines.each().qty)


def test_set_of_an_expression_guards_the_bounds() -> None:
    # (first: a document without qty reads 0, which the expression reads as null; the bounds then)
    assert guards(Bounded.qty.set(Bounded.qty + 1)) == [
        {"qty": {"$exists": True}},
        {
            "$and": [
                {"$expr": {"$gte": [{"$add": ["$qty", {"$literal": 1}]}, {"$literal": 0}]}},
                {"$expr": {"$lte": [{"$add": ["$qty", {"$literal": 1}]}, {"$literal": 1000}]}},
            ]
        },
    ]
    assert guards(Bounded.name.set(expr.upper(Bounded.name))) == [
        {"name": {"$exists": True}},
        {"$expr": {"$lte": [{"$strLenCP": {"$toUpper": "$name"}}, {"$literal": 10}]}},
    ]
    # None passes the bounds, as when it is set as a value
    assert guards(Bounded.rating.set(Bounded.rating * 2)) == [
        {
            "$or": [
                {"$expr": {"$eq": [{"$ifNull": [{"$multiply": ["$rating", {"$literal": 2}]}, None]}, None]}},
                {"$expr": {"$gt": [{"$multiply": ["$rating", {"$literal": 2}]}, {"$literal": 0.0}]}},
            ]
        }
    ]
    # a field of an embedded document: its document must exist
    assert guards(Bounded.address.city.set(Bounded.address.city.if_null("") + "!")) == [
        {"address": {"$type": "object"}}
    ]
    with pytest.raises(TypeError, match="validators or a pattern"):
        Bounded.code.set(expr.lower(Bounded.code))


class Spot(bsonic.Document):
    code: Attr[int]


class Late(bsonic.Model, collection="late"):
    qty: Attr[int]
    bonus: Attr[int] = field(default=2)
    total: Attr[int] = field(default=0)
    note: Attr[str | None] = field(default=None)
    old: Attr[int | None] = field(default=None, read_names=("legacy",))
    renamed: Attr[int] = field(default=1, read_names=("was",))
    home: Attr[Address] = field(default_factory=Address)
    away: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    spot: Attr[Spot] = field(default_factory=lambda: Spot(code=0))


def test_set_of_an_expression_leaves_out_documents_without_a_field_it_reads() -> None:
    # A document stored before a field was declared reads its default, and an expression reads its
    # stored key, as null: the sum would be null, which total (an int) does not take.
    ((condition, error),) = compile_update([Late.total.set(Late.qty + Late.bonus)], Late).guards
    assert condition.to_filter() == {"bonus": {"$exists": True}}
    assert error.message.startswith("a document without it reads its default, and Late.total.set() would compute")
    assert guards(Late.total.set(Late.qty * 2), model=Late) == []  # a required field: every document has it
    assert guards(Late.note.set(Late.note + "!"), model=Late) == []  # None: what reads give, and the expression
    assert guards(Late.total.set(Late.home.zip), model=Late) == [{"home.zip": {"$exists": True}}]
    assert guards(Late.total.set(Late.away.zip.if_null(0)), model=Late) == []  # (away may be None: if_null()'s)
    assert guards(Late.total.set(Late.renamed), model=Late) == [{"renamed": {"$exists": True}}]
    assert guards(Late.old.set(Late.old), model=Late) == [
        {"$or": [{"old": {"$exists": True}}, {"legacy": {"$exists": False}}]}
    ]
    assert guards(Late.total.set(expr.size(Late.tags)), model=Late) == []  # size() counts 0 of a missing array
    # if_null() gives a field its default: nothing to guard, but an old key's value, which it would hide
    assert guards(Late.total.set(Late.qty + Late.bonus.if_null(2)), model=Late) == []
    assert guards(Late.total.set(Late.qty + Late.bonus.if_null(Late.qty)), model=Late) == []
    assert guards(Late.total.set(Late.bonus.if_null(Late.renamed + 1)), model=Late) == [{"renamed": {"$exists": True}}]
    assert guards(Late.total.set(Late.renamed.if_null(1)), model=Late) == [{"renamed": {"$exists": True}}]
    # a required field of a document with a default: a document without spot reads spot.code 0
    assert guards(Late.total.set(Late.spot.code), model=Late) == [{"spot": {"$exists": True}}]
    assert guards(Late.total.set(expr.cond(Late.bonus > 1, then=Late.qty, otherwise=Late.total)), model=Late) == [
        {"total": {"$exists": True}},
        {"bonus": {"$exists": True}},
    ]


def test_set_of_an_expression_guards_a_field_it_reads_the_same_way_each_time() -> None:
    # The guard of a field that expressions read is worked out once (kept on its path): each update
    # still gets it, and its error names the field that update sets.
    def lacking(action: UpdateAction) -> list[tuple[dict[str, Any], str]]:
        return [(condition.to_filter(), error.message) for condition, error in compile_update([action], Late).guards]

    first = lacking(Late.total.set(Late.qty + Late.bonus))
    assert first == lacking(Late.total.set(Late.qty + Late.bonus))
    other = lacking(Late.qty.set(Late.bonus * 2))
    assert [condition for condition, _ in first] == [condition for condition, _ in other]
    assert [condition for condition, _ in first] == [{"bonus": {"$exists": True}}]
    assert "and Late.total.set() would compute with null" in first[0][1]
    assert "and Late.qty.set() would compute with null" in other[0][1]
    assert lacking(Late.total.set(Late.qty + Late.bonus)) == first  # (after the other field's)
    # if_null() still leaves out the guard of a field it gives a default, though the path has one kept.
    assert lacking(Late.total.set(Late.qty + Late.bonus.if_null(2))) == []
    assert lacking(Late.total.set(Late.bonus + Late.bonus.if_null(2))) == first  # (read without it too)


def test_set_of_an_expression_stores_none_as_set_of_none_does() -> None:
    # A key left out where the field leaves None out; a null where a missing key reads as another default.
    assert pipeline(Bounded.nick.set(Bounded.memo), model=Bounded)[0] == {
        "$set": {"nick": {"$ifNull": ["$memo", "$$REMOVE"]}}
    }
    assert pipeline(Bounded.memo.set(Bounded.nick), model=Bounded)[0] == {
        "$set": {"memo": {"$ifNull": ["$nick", None]}}
    }
    assert pipeline(Bounded.rating.set(Bounded.price), model=Bounded)[0] == {"$set": {"rating": "$price"}}
    assert pipeline(Bounded.memo.set(Bounded.name), model=Bounded)[0] == {"$set": {"memo": "$name"}}


def test_pipeline_updates_take_set_and_remove_only() -> None:
    computed = Order.price.set(Order.price * 2)
    with pytest.raises(TypeError, match=r"set\(\) and remove\(\) only \(Order.qty.set\(Order.qty \+ \.\.\.\)"):
        compile_update([computed, Order.qty.increment()], Order)
    with pytest.raises(TypeError, match="set\\(\\) and remove\\(\\) only"):
        compile_update([computed, Order.tags.append(["x"])], Order)
    with pytest.raises(TypeError, match="raw_update"):
        compile_update([computed, bsonic.raw_update({"$currentDate": {"seen": True}})], Order)
    with pytest.raises(TypeError, match="by its position"):
        compile_update([computed, Order.tags[0].set("x")], Order)
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([computed, Order.price.set(1.0)], Order)
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([Order.home.zip.set(Order.qty), Order.home.set(Address())], Order)


# ---- repr ----------------------------------------------------------------------------------------


def test_repr_and_secrets() -> None:
    assert repr(Order.qty + 1) == "Expression({'$add': ['$qty', {'$literal': 1}]})"
    assert repr(Order.token + "abc") == "Expression({'$concat': ['$token', {'$literal': <secret>}]})"
    assert compiled(Order.token + "abc") == {"$concat": ["$token", {"$literal": "abc"}]}
    assert "Expression" in repr(Order.lines.qty + 1)  # a repr never raises


def test_paths_of_two_models_compile_until_a_query_checks_them() -> None:
    assert compiled(Order.qty + User.age) == {"$add": ["$qty", "$age"]}


class Cat(bsonic.Document):
    kind: Attr[Literal["cat"]] = field(default="cat")
    name: Attr[str] = field(default="")
    lives: Attr[int] = field(default=9)


class Dog(bsonic.Document):
    kind: Attr[Literal["dog"]] = field(default="dog")
    name: Attr[str] = field(default="")
    breed: Attr[str] = field(default="")
    toy: Attr[str | None] = field(default=None)


class Owner(bsonic.Model, collection="owners"):
    pet: Attr[Cat | Dog]
    balance: Attr[Decimal] = field(default=Decimal(0))
    saved: Attr[Decimal | None] = field(default=None)
    ratio: Attr[float] = field(default=0.0)


def test_paths_that_only_some_types_of_a_union_have_may_be_missing() -> None:
    # Owner.pet.lives is missing where the pet is a Dog: an expression reads it as null.
    assert expr.cond(Owner.pet.lives < 5, then="few", otherwise="many").to_expression()["$cond"]["if"] == {
        "$and": [{"$gt": ["$pet.lives", None]}, {"$lt": ["$pet.lives", {"$literal": 5}]}]
    }
    with pytest.raises(TypeError, match=r"Owner\.pet\.breed may be None"):
        expr.str_len(Owner.pet.breed)  # a Cat has no breed
    expr.str_len(Owner.pet.name)  # every pet has a name
    named = (Owner.pet.name + "!")._type
    assert named is not None
    assert not named.nullable


def test_cond_refuses_decimal_beside_float() -> None:
    # The float branch would give doubles, which a Decimal field refuses when it reads them.
    with pytest.raises(TypeError, match="one value is Decimal and the other float"):
        expr.cond(Owner.balance > 0, then=Owner.balance, otherwise=1.5)
    expr.cond(Owner.balance > 0, then=Owner.balance, otherwise=Decimal("1.5"))
    expr.cond(Owner.balance > 0, then=Owner.balance, otherwise=1)  # Decimal fields read ints
    with pytest.raises(TypeError, match="one value is Decimal and the other float"):
        Owner.saved.if_null(Owner.ratio)  # type: ignore[arg-type]
    Owner.saved.if_null(Owner.balance)
    # A float default of an int gives doubles where the int is missing: the result is a float.
    widened = Owner.pet.lives.if_null(Owner.ratio)._type
    assert widened is not None
    assert (widened.form, widened.nullable) == ("float", False)


# ---- sums of the elements of arrays (#369) --------------------------------------------------------


class Part(bsonic.Document):
    qty: Attr[int] = field(default=1)


class Priced(bsonic.Document):
    qty: Attr[int]
    unit_price: Attr[float]
    cost: Attr[Decimal] = field(default=Decimal(0))
    discount: Attr[float | None] = field(default=None)
    sku: Attr[str] = field(default="")
    home: Attr[Address | None] = field(default=None)
    parts: Attr[list[Part]] = field(default_factory=list)
    secret: Attr[float] = field(default=0.0, secret=True)
    counts: Attr[dict[str, int]] = field(default_factory=dict)


class Coupon(bsonic.Document):
    kind: Attr[Literal["coupon"]] = field(default="coupon")
    qty: Attr[str] = field(default="")
    unit_price: Attr[float] = field(default=0.0)


class Ticket(bsonic.Document):
    kind: Attr[Literal["ticket"]] = field(default="ticket")
    unit_price: Attr[float] = field(default=0.0)
    seats: Attr[int] = field(default=1)
    qty: Attr[int] = field(default=1)


class Animal(bsonic.Document):
    name: Attr[str] = field(default="")


class Kitten(Animal):
    lives: Attr[int] = field(default=9)


class Basket(bsonic.Model, collection="baskets"):
    lines: Attr[list[Priced]] = field(default_factory=list)
    maybe: Attr[list[Priced] | None] = field(default=None)
    mixed: Attr[list[Coupon | Ticket]] = field(default_factory=list)
    gaps: Attr[list[Priced | None]] = field(default_factory=list)
    animals: Attr[list[Animal]] = field(default_factory=list)
    scores: Attr[list[int]] = field(default_factory=list)
    weights: Attr[list[float | None]] = field(default_factory=list)
    amounts: Attr[frozenset[Decimal]] = field(default_factory=frozenset)
    tags: Attr[list[str]] = field(default_factory=list)
    grid: Attr[list[list[int]]] = field(default_factory=list)
    home: Attr[Address | None] = field(default=None)
    fee: Attr[float] = field(default=0.0)
    total: Attr[float] = field(default=0.0, ge=0)
    count: Attr[int] = field(default=0)


def test_sum_of_maps_each_element_and_sums_the_values() -> None:
    line_total = Priced.qty * Priced.unit_price
    assert compiled(expr.sum_of(Basket.lines, line_total) + Basket.fee) == {
        "$add": [
            {"$sum": {"$map": {"input": "$lines", "in": {"$multiply": ["$$this.qty", "$$this.unit_price"]}}}},
            "$fee",
        ]
    }
    # A function of the element reads the same fields.
    assert compiled(expr.sum_of(Basket.lines, lambda line: line.qty * line.unit_price)) == compiled(
        expr.sum_of(Basket.lines, line_total)
    )
    # Without a value: the array's numbers.
    assert compiled(expr.sum_of(Basket.scores)) == {"$sum": "$scores"}
    assert compiled(expr.sum_of(Basket.scores, lambda score: score * 2)) == {
        "$sum": {"$map": {"input": "$scores", "in": {"$multiply": ["$$this", {"$literal": 2}]}}}
    }
    # Values stay values; an embedded document's field and a dict's key are read below $$this.
    assert compiled(expr.sum_of(Basket.lines, Priced.qty * 2 + Priced.home.zip + Priced.counts["x"])) == {
        "$sum": {
            "$map": {
                "input": "$lines",
                "in": {"$add": [{"$multiply": ["$$this.qty", {"$literal": 2}]}, "$$this.home.zip", "$$this.counts.x"]},
            }
        }
    }
    # cond() takes the element's conditions.
    assert compiled(expr.sum_of(Basket.lines, expr.cond(Priced.sku == "x", then=Priced.qty, otherwise=0))) == {
        "$sum": {
            "$map": {
                "input": "$lines",
                "in": {
                    "$cond": {
                        "if": {"$eq": ["$$this.sku", {"$literal": "x"}]},
                        "then": "$$this.qty",
                        "else": {"$literal": 0},
                    }
                },
            }
        }
    }


def test_sum_of_nests_over_the_arrays_of_elements() -> None:
    nested = {
        "$sum": {"$map": {"input": "$lines", "in": {"$sum": {"$map": {"input": "$$this.parts", "in": "$$this.qty"}}}}}
    }
    assert compiled(expr.sum_of(Basket.lines, expr.sum_of(Priced.parts, Part.qty))) == nested
    assert compiled(expr.sum_of(Basket.lines, lambda line: expr.sum_of(line.parts, lambda part: part.qty))) == nested
    with pytest.raises(TypeError, match=r"Basket.lines\[\*\].qty is an element of another array"):
        expr.sum_of(Basket.lines, lambda line: expr.sum_of(line.parts, lambda part: part.qty * line.qty))


def test_the_type_of_a_sum_is_the_values_never_none() -> None:
    assert expr.sum_of(Basket.lines, Priced.qty)._type.name == "int"  # type: ignore[union-attr]
    assert expr.sum_of(Basket.lines, Priced.qty * Priced.unit_price)._type.name == "float"  # type: ignore[union-attr]
    assert expr.sum_of(Basket.lines, Priced.cost * Priced.qty)._type.name == "Decimal"  # type: ignore[union-attr]
    # Null and missing values count nothing, and a null or missing array sums to 0.
    assert expr.sum_of(Basket.lines, Priced.discount)._type.name == "float"  # type: ignore[union-attr]
    assert expr.sum_of(Basket.maybe, Priced.qty)._type.name == "int"  # type: ignore[union-attr]
    assert expr.sum_of(Basket.weights)._type.name == "float"  # type: ignore[union-attr]
    assert expr.sum_of(Basket.amounts)._type.name == "Decimal"  # type: ignore[union-attr]


def test_sum_of_refuses_what_it_cannot_read_when_it_is_built() -> None:
    with pytest.raises(
        TypeError, match=r"expr.sum_of\(\) takes the path of a list or a set \(Order.lines\); Basket.fee is float"
    ):
        expr.sum_of(Basket.fee)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"takes the path of a list or a set \(Order.lines\), got an int"):
        expr.sum_of(3)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"sums numbers \(int, float, Decimal\); the elements of Basket.tags are str"):
        expr.sum_of(Basket.tags)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"sums numbers \(int, float, Decimal\); Priced.sku is str"):
        expr.sum_of(Basket.lines, Priced.sku)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"the elements of Basket.grid are list"):
        expr.sum_of(Basket.grid)  # type: ignore[arg-type]
    # The value reads the element: not the document that holds the array, another class, an array inside it.
    with pytest.raises(
        TypeError,
        match=re.escape(
            "expr.sum_of(): Basket.fee is not a field of the elements of Basket.lines: the value of each element reads "
            "only the element's fields; compute with other fields outside it (expr.sum_of(...) * Basket.fee)"
        ),
    ):
        expr.sum_of(Basket.lines, Priced.qty * Basket.fee)
    with pytest.raises(TypeError, match=r"Line.qty is not a field of the elements of Basket.lines \(Priced\)"):
        expr.sum_of(Basket.lines, Line.qty)
    with pytest.raises(TypeError, match=r"Priced.parts.qty goes through an array of the element.*expr.sum_of\(\)"):
        expr.sum_of(Basket.lines, Priced.parts.qty)
    with pytest.raises(TypeError, match=r"Line.qty is not a field of the elements of Basket.scores \(int\)"):
        expr.sum_of(Basket.scores, Line.qty)
    with pytest.raises(TypeError, match="goes through the array 'lines'"):
        compiled(expr.sum_of(Basket.lines.parts, Part.qty))  # where it is compiled, as other paths
    with pytest.raises(TypeError, match="each\\(\\), where\\(\\)"):
        expr.sum_of(Basket.lines, lambda line: line.parts.each().qty)
    with pytest.raises(TypeError, match=r"expr.sum_of\(\): Basket.lines.each\(\).parts names elements for updates"):
        expr.sum_of(Basket.lines.each().parts, Part.qty)  # the array itself, when it is built
    # A field that one member of a union declares with another type than another member.
    with pytest.raises(TypeError, match=r"Ticket.qty is int in Ticket and str in Coupon, and the value reads it"):
        expr.sum_of(Basket.mixed, Ticket.qty)
    assert compiled(expr.sum_of(Basket.mixed, Ticket.unit_price * Ticket.seats))["$sum"]["$map"]["input"] == "$mixed"
    # A path of an element anywhere else is refused where it is compiled.
    with pytest.raises(TypeError, match=r"relative to Priced documents: .*or in the value of expr.sum_of\(\) of it"):
        compiled(Priced.qty + 1)
    with pytest.raises(TypeError, match=r"relative to Priced documents"):
        compiled(expr.cond(Priced.qty > 1, then=1, otherwise=0))


def test_sum_of_guards_the_values_that_an_element_may_lack() -> None:
    def tested(array: Any, value: Any) -> Any:
        return compiled(expr.sum_of(array, expr.cond(value, then=1, otherwise=0)))["$sum"]["$map"]["in"]["$cond"]["if"]

    # An element that is None, or of a member of a union without the field, has no value there,
    # which < and <= would count (missing orders before every value), as at the top level.
    guarded = {"$and": [{"$gt": ["$$this.qty", None]}, {"$lt": ["$$this.qty", {"$literal": 2}]}]}
    assert tested(Basket.gaps, Priced.qty < 2) == guarded
    assert tested(Basket.gaps, Priced.qty * 1 < 2)["$and"][0] == {
        "$gt": [{"$multiply": ["$$this.qty", {"$literal": 1}]}, None]
    }
    assert tested(Basket.mixed, Ticket.seats <= 2)["$and"][0] == {"$gt": ["$$this.seats", None]}
    assert compiled(expr.sum_of(Basket.gaps, lambda line: expr.cond(line.qty < 2, then=1, otherwise=0))) == compiled(
        expr.sum_of(Basket.gaps, expr.cond(Priced.qty < 2, then=1, otherwise=0))
    )
    assert tested(Basket.gaps, Priced.qty == None) == {"$eq": [{"$ifNull": ["$$this.qty", None]}, None]}  # noqa: E711
    # A default of if_null() covers it; elements that always hold the field need no guard.
    assert tested(Basket.gaps, Priced.qty.if_null(0) < 2) == {
        "$lt": [{"$ifNull": ["$$this.qty", {"$literal": 0}]}, {"$literal": 2}]
    }
    assert tested(Basket.lines, Priced.qty < 2) == {"$lt": ["$$this.qty", {"$literal": 2}]}
    assert tested(Basket.mixed, Ticket.unit_price < 2) == {"$lt": ["$$this.unit_price", {"$literal": 2.0}]}
    # size() counts 0 for a missing array, which $size alone refuses; str_len() asks for a default.
    assert compiled(expr.sum_of(Basket.gaps, expr.size(Priced.parts)))["$sum"]["$map"]["in"] == {
        "$size": {"$ifNull": ["$$this.parts", {"$literal": []}]}
    }
    assert compiled(expr.sum_of(Basket.lines, expr.size(Priced.parts)))["$sum"]["$map"]["in"] == {
        "$size": "$$this.parts"
    }
    with pytest.raises(
        TypeError,
        match=re.escape(
            "expr.sum_of(): expr.str_len(): Priced.sku may be missing here, which $strLenCP refuses: give it a "
            'default with Priced.sku.if_null("")'
        ),
    ):
        expr.sum_of(Basket.gaps, expr.str_len(Priced.sku))
    assert compiled(expr.sum_of(Basket.gaps, expr.str_len(Priced.sku.if_null(""))))["$sum"]["$map"]["in"] == {
        "$strLenCP": {"$ifNull": ["$$this.sku", {"$literal": ""}]}
    }
    assert compiled(expr.sum_of(Basket.lines, expr.str_len(Priced.sku)))["$sum"]["$map"]["in"] == {
        "$strLenCP": "$$this.sku"
    }
    # A field of a subclass of the elements' class: an element of another subclass may store it with
    # another type, which no guard tells apart.
    with pytest.raises(
        TypeError,
        match=re.escape(
            "expr.sum_of(): Kitten.lives is a field of Kitten, not of Animal, which the elements of Basket.animals "
            "are, and an element of another subclass may store 'lives' with another type: declare the field on "
            "Animal, or make the elements a union of the classes they are (Kitten | ...)"
        ),
    ):
        expr.sum_of(Basket.animals, Kitten.lives * 2)
    expr.sum_of(Basket.animals, expr.str_len(Kitten.name))  # a field of the elements' class


def test_sum_of_in_set_takes_the_fields_type_and_bounds() -> None:
    total = expr.sum_of(Basket.lines, Priced.qty * Priced.unit_price) + Basket.fee
    compiled_update = compile_update([Basket.total.set(total)], Basket)
    assert compiled_update.update == [{"$set": {"total": compiled(total)}}]
    (lacks, _), (guard, error) = compiled_update.guards
    assert guard.to_filter() == {"$expr": {"$gte": [compiled(total), {"$literal": 0}]}}
    assert error.message == "would be outside its bounds (ge=0)"
    assert lacks.to_filter() == {"fee": {"$exists": True}}  # (a missing fee reads 0.0, the sum null)
    with pytest.raises(TypeError, match=r"Basket.count is int, and the values are float"):
        Basket.count.set(expr.sum_of(Basket.lines, Priced.unit_price))  # type: ignore[arg-type]
    Basket.count.set(expr.sum_of(Basket.lines, Priced.qty))  # never None: no if_null()


def test_a_sum_of_secret_fields_hides_its_constants() -> None:
    assert "<secret>" in repr(expr.sum_of(Basket.lines, Priced.secret * 2))
    assert "<secret>" in repr(expr.sum_of(Basket.lines, lambda line: line.secret * 2))


def test_refusals_never_quote_a_constant() -> None:
    # A constant may come from a request: messages name its type (they end up in logs).
    for refused in (
        lambda: Order.qty + "s3ntinel-572",  # type: ignore[operator]
        lambda: (Order.qty + 1) > "s3ntinel-572",
        lambda: expr.concat(Order.name, "s3ntinel-572", 5),  # type: ignore[call-overload]
    ):
        with pytest.raises(TypeError) as caught:
            refused()
        assert "s3ntinel-572" not in str(caught.value), str(caught.value)
    with pytest.raises(TypeError, match=r"Order.qty \+ a str: "):
        Order.qty + "s3ntinel-572"  # type: ignore[operator]
