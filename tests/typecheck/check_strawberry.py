"""What type checkers take of ``bsonic.strawberry`` (Strawberry's types of pydantic models)."""

from __future__ import annotations

import strawberry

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


bsonic_strawberry.type(model=Order, refs=["customer"])  # type: ignore[arg-type]
bsonic_strawberry.type(model=Order, refs={"customer": "CustomerType"})  # type: ignore[dict-item]
bsonic_strawberry.type(model=Order, refs={"venue": (VenueType, "venue_type")})  # type: ignore[dict-item]
