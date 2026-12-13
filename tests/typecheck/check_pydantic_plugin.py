"""Indexes of pydantic models under pydantic's mypy plugin (``scripts/check_typing.py``).

Applications on pydantic often run mypy with ``plugins = pydantic.mypy``, which refuses every class
attribute of a pydantic model without an annotation (``Untyped fields disallowed``): a
``bsonic.PydanticModel`` declares its indexes as ``ClassVar[bsonic.Index]`` (#624). The script runs
mypy with the plugin on this module too, and the other checkers check it with the rest of the suite.

The typed conversions of ``bsonic.strawberry`` (#637) are checked here under the plugin as well.

The plugin types a ``PydanticModel``'s constructor and ``create()`` from every field, those it inherits
from a plain pydantic base included (#638).
"""

from __future__ import annotations

import datetime
from typing import Annotated, ClassVar, assert_type

import strawberry
from pydantic import BaseModel, Field

import bsonic
import bsonic.strawberry as bsonic_strawberry


class Line(BaseModel):
    sku: str
    quantity: int = 1


class Order(bsonic.PydanticModel, collection="orders", type_attribute="kind"):
    customer: Annotated[str, bsonic.Indexed()]
    total: int = 0
    lines: list[Line] = Field(default_factory=list)

    by_customer: ClassVar[bsonic.Index] = bsonic.Index("customer", bsonic.desc("total"))
    by_sku: ClassVar[bsonic.Index] = bsonic.Index("lines.sku", name="by_sku")


class Refund(Order, entity="refund"):  # a subclass's indexes are its own, as fields' are
    reason: str = ""

    by_reason: ClassVar[bsonic.Index] = bsonic.Index("reason")


def indexes() -> None:
    order = Order(customer="ada", lines=[Line(sku="A")])
    assert_type(order.total, int)
    assert_type(Order.by_customer, bsonic.Index)
    assert_type(Refund.by_reason, bsonic.Index)
    Refund(customer="ada", reason="late")


@bsonic_strawberry.type(model=Order)
class OrderType:
    customer: strawberry.auto
    total: strawberry.auto


@bsonic_strawberry.input(model=Order)
class OrderInput:
    customer: strawberry.auto


def converted(order: Order, given: OrderInput) -> None:
    assert_type(bsonic_strawberry.from_pydantic(OrderType, order), OrderType)
    assert_type(bsonic_strawberry.to_pydantic(given, Order), Order)
    assert_type(bsonic_strawberry.to_pydantic(bsonic_strawberry.from_pydantic(OrderType, order), Order), Order)


class Event(BaseModel):  # a plain pydantic model, which a stored model extends
    title: str
    starts: datetime.datetime


class StoredEvent(Event, bsonic.PydanticModel, collection="events"):
    room: str = ""


async def inherited_fields(client: bsonic.Client) -> None:
    starts = datetime.datetime.now(datetime.UTC)
    event = StoredEvent(title="launch", starts=starts, room="a")
    assert_type(event.starts, datetime.datetime)
    assert_type(await StoredEvent.create(client, title="launch", starts=starts), StoredEvent)
