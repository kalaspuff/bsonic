"""What type checkers take of ``bsonic.strawberry`` (Strawberry's types of pydantic models)."""

from __future__ import annotations

import functools
from typing import Any, assert_type

import strawberry
from strawberry.dataloader import DataLoader

import bsonic
import bsonic.strawberry as bsonic_strawberry


class Customer(bsonic.PydanticModel, collection="customers"):
    name: str


class Venue(bsonic.Model, collection="venues"):
    name: bsonic.Attr[str]


class Order(bsonic.PydanticModel, collection="orders"):
    number: int
    customer: bsonic.Ref[Customer]
    venue: bsonic.Ref[Venue]


@strawberry.type
class VenueType:
    name: str


def venue_type(venue: Venue) -> VenueType:
    return VenueType(name=venue.name)


@bsonic_strawberry.type(model=Customer)
class CustomerType:
    name: strawberry.auto


# refs= maps fields of references to the Strawberry types of their targets.
@bsonic_strawberry.type(model=Order, refs={"customer": CustomerType, "venue": (VenueType, venue_type)})
class OrderType:
    number: strawberry.auto
    customer: strawberry.auto
    venue: strawberry.auto  # a native model's: a type written by hand, and the function that builds it


# A union of references takes one of those for each model, in its order: a GraphQL union of them.
class Board(bsonic.PydanticModel, collection="boards"):
    pinned: bsonic.Ref[Customer] | bsonic.Ref[Venue]


@bsonic_strawberry.type(model=Board, refs={"pinned": (CustomerType, (VenueType, venue_type))})
class BoardType:
    pinned: strawberry.auto


bsonic_strawberry.type(model=Board, refs={"pinned": (CustomerType, "VenueType")})  # type: ignore[dict-item]
bsonic_strawberry.type(model=Order, refs=["customer"])  # type: ignore[arg-type]
bsonic_strawberry.type(model=Order, refs={"customer": "CustomerType"})  # type: ignore[dict-item]
bsonic_strawberry.type(model=Order, refs={"venue": (VenueType, "venue_type")})  # type: ignore[dict-item]


@bsonic_strawberry.input(model=Customer)
class CustomerInput:
    name: strawberry.auto


# A decorated class stays the class it was (the from_pydantic() and to_pydantic() methods, which the
# decorator adds, are seen by no type checker; the module's functions of those names are typed,
# below), so its name is a type: in a resolver's signature too.
@strawberry.type
class Query:
    @strawberry.field
    def customer(self, given: CustomerInput) -> CustomerType | None:
        assert_type(given, CustomerInput)
        return None

    @strawberry.field
    def orders(self) -> list[OrderType]:
        return []


def shown(customer: CustomerType, order: OrderType, board: BoardType) -> None:
    assert_type(customer, CustomerType)
    assert_type(order, OrderType)
    assert_type(board, BoardType)
    assert_type(customer.name, Any)


def made() -> None:
    # Strawberry gives the class a keyword-only __init__ of its fields (dataclass_transform, as strawberry.type).
    assert_type(CustomerType(name="Ada"), CustomerType)
    assert_type(CustomerInput(name="Ada"), CustomerInput)
    CustomerType(nam="Ada")  # type: ignore[call-arg]
    CustomerType("Ada")  # type: ignore[call-arg]


def converted(customer: Customer, order: Order, given: CustomerInput, shown: CustomerType) -> None:
    # bsonic_strawberry.from_pydantic()/to_pydantic() call the methods and are typed by the class
    # and the model they are given, for every checker (#637).
    assert_type(bsonic_strawberry.from_pydantic(CustomerType, customer), CustomerType)
    assert_type(bsonic_strawberry.from_pydantic(OrderType, order, extra={"number": 1}), OrderType)
    assert_type(bsonic_strawberry.from_pydantic(CustomerInput, customer), CustomerInput)
    assert_type(bsonic_strawberry.to_pydantic(given, Customer), Customer)
    assert_type(bsonic_strawberry.to_pydantic(shown, Customer, name="Ada"), Customer)
    loader = bsonic_strawberry.ref_loader(functools.partial(bsonic_strawberry.from_pydantic, CustomerType))
    assert_type(loader, DataLoader[bsonic.Ref[Any], CustomerType | None])

    def customer_type(found: Customer) -> CustomerType:
        return bsonic_strawberry.from_pydantic(CustomerType, found)

    assert_type(bsonic_strawberry.ref_loader(customer_type), DataLoader[bsonic.Ref[Any], CustomerType | None])
    bsonic_strawberry.from_pydantic(CustomerType, venue_type)  # type: ignore[arg-type]
    bsonic_strawberry.to_pydantic(given, Venue)  # type: ignore[type-var]
