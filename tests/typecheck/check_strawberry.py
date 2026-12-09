"""What type checkers take of ``bsonic.strawberry`` (Strawberry's types of pydantic models)."""

from __future__ import annotations

import strawberry

import bsonic
import bsonic.strawberry as bsonic_strawberry


class Customer(bsonic.PydanticModel, collection="customers"):
    name: str


class Order(bsonic.PydanticModel, collection="orders"):
    number: int
    customer: bsonic.Ref[Customer]


@bsonic_strawberry.type(model=Customer)
class CustomerType:
    name: strawberry.auto


# refs= maps fields of references to the Strawberry types of their targets.
@bsonic_strawberry.type(model=Order, refs={"customer": CustomerType})
class OrderType:
    number: strawberry.auto
    customer: strawberry.auto


bsonic_strawberry.type(model=Order, refs=["customer"])  # type: ignore[arg-type]
bsonic_strawberry.type(model=Order, refs={"customer": "CustomerType"})  # type: ignore[dict-item]
