"""bsonic.ref_paths(): every path of references of a model, as fetch() takes them (#488)."""

from __future__ import annotations

import pydantic
import pytest

import bsonic
from bsonic import Attr, Ref, field
from bsonic.testing import memory_client


class Country(bsonic.PydanticModel, collection="ref_paths_countries"):
    name: str


class Region(bsonic.PydanticModel, collection="ref_paths_regions"):
    name: str
    country: Ref[Country] | None = None
    parent: Ref[Region] | None = None  # leads back to its own model


class Customer(bsonic.PydanticModel, collection="ref_paths_customers"):
    name: str
    region: Ref[Region] | None = None
    last_order: Ref[Order] | None = None  # leads back to the model of the first level


class Line(pydantic.BaseModel):
    product: Ref[Country]
    qty: int = 1


class Order(bsonic.PydanticModel, collection="ref_paths_orders"):
    customer: Ref[Customer]
    lines: list[Line] = pydantic.Field(default_factory=list)
    regions: list[Ref[Region]] = pydantic.Field(default_factory=list)
    note: str = ""


class Plain(bsonic.Model, collection="ref_paths_plain"):
    name: Attr[str]


class Holder(bsonic.Model, collection="ref_paths_holders"):
    plain: Attr[Ref[Plain] | None] = field(default=None)
    either: Attr[Ref[Plain] | Ref[Country] | None] = field(default=None)


def names(paths: tuple[bsonic.Path[object], ...]) -> list[str]:
    return [repr(path) for path in paths]


def test_the_paths_of_a_model_and_the_levels_of_the_models_they_refer_to() -> None:
    refs = bsonic.ref_paths(Order)
    assert isinstance(refs, bsonic.RefPaths)
    assert names(refs.paths) == ["Order.customer", "Order.lines.product", "Order.regions"]
    # Level by level: the customers' and regions' paths, then those of what they load. Order.customer
    # leads back to Customer, a model of a level before, and Region.parent to Region: left out.
    assert names(refs.through) == [
        "Customer.region",
        "Customer.last_order",
        "Region.country",
        "Order.lines.product",
        "Order.regions",
    ]
    assert names(bsonic.ref_paths(Order, depth=1).through) == []
    # Region.country is left out of two levels: fetch() would read it in the regions that
    # Customer.region loads too, a third level.
    assert names(bsonic.ref_paths(Order, depth=2).through) == ["Customer.region", "Customer.last_order"]
    # Three: the orders that Customer.last_order loads read their lines' products, and not their
    # regions, whose countries would be a fourth level.
    assert names(bsonic.ref_paths(Order, depth=3).through) == [
        "Customer.region",
        "Customer.last_order",
        "Region.country",
        "Order.lines.product",
    ]
    assert bsonic.ref_paths(Region) == (bsonic.ref_paths(Region).paths, (Region.country,))
    assert bsonic.ref_paths(Country) == ((), ())
    assert names(bsonic.ref_paths(Holder).paths) == ["Holder.plain", "Holder.either"]


class Shelf(bsonic.Document):
    set: Attr[Ref[Plain] | None] = field(default=None)  # named like Path.set()


class Box(bsonic.Document):
    size: Attr[Shelf] = field(default_factory=Shelf)  # named like Path.size()


class Store(bsonic.Model, collection="ref_paths_stores"):
    box: Attr[Box] = field(default_factory=Box)


def test_ref_paths_of_fields_named_like_methods_of_paths() -> None:
    (path,) = bsonic.ref_paths(Store).paths
    assert repr(path) == "Store.box.size.set"


def test_ref_paths_refuses_what_is_not_a_model_and_a_depth_below_one() -> None:
    with pytest.raises(TypeError, match=r"ref_paths\(\) takes a model class, got"):
        bsonic.ref_paths(Line)
    with pytest.raises(TypeError, match=r"ref_paths\(\) takes a model class, got"):
        bsonic.ref_paths(Order(customer=Ref(Customer, bsonic.ObjectId())))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"depth= is 1 .* got 0"):
        bsonic.ref_paths(Order, depth=0)


async def test_fetch_of_the_paths_loads_every_level() -> None:
    async with memory_client() as client:
        sweden = await Country.create(client, name="Sweden")
        north = await Region.create(client, name="North", country=Ref(sweden))
        ada = await Customer.create(client, name="Ada", region=Ref(north))
        first = await Order.create(client, customer=Ref(ada), lines=[Line(product=Ref(sweden))], note="first")
        ada.last_order = Ref(first)
        await ada.save()
        await Order.create(client, customer=Ref(ada), regions=[Ref(north)], note="second")
        refs = bsonic.ref_paths(Order)
        orders = await Order.find(client).fetch(*refs.paths, through=refs.through).sort(bsonic.attr(Order.note)).all()
        customer = orders[0].customer.value
        assert customer is not None
        region = customer.region.value if customer.region is not None else None
        assert region is not None
        assert region.country is not None
        assert region.country.value == sweden
        assert orders[0].lines[0].product.value == sweden
        assert orders[1].regions[0].value == north
        last = customer.last_order.value if customer.last_order is not None else None
        assert last is not None
        assert last.lines[0].product.value == sweden  # its paths loaded too
