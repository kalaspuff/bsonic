"""Indexes of pydantic models under pydantic's mypy plugin (``scripts/check_typing.py``).

Applications on pydantic often run mypy with ``plugins = pydantic.mypy``, which refuses every class
attribute of a pydantic model without an annotation (``Untyped fields disallowed``): a
``bsonic.PydanticModel`` declares its indexes as ``ClassVar[bsonic.Index]`` (#624). The script runs
mypy with the plugin on this module too, and the other checkers check it with the rest of the suite.
"""

from __future__ import annotations

from typing import Annotated, ClassVar, assert_type

from pydantic import BaseModel, Field

import bsonic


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
