"""Aggregations of models: typed stages and accumulators, lookups, results decoded into models.

Run against a local server: uv run python examples/model_aggregation.py
(``python scripts/mongodb.py run -- uv run python examples/model_aggregation.py`` starts one for it).
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from typing import Any

import bsonic
from bsonic import Attr, F, field


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]
    country: Attr[str]


class Line(bsonic.Document):
    sku: Attr[str]
    quantity: Attr[int] = field(default=1, ge=1)


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[Decimal]
    lines: Attr[list[Line]] = field(default_factory=list)


class CountryRevenue(bsonic.Document):
    """What a group of orders by country makes: its _id is the country."""

    country: Attr[str] = field(stored_name="_id")
    orders: Attr[int]
    revenue: Attr[Decimal]
    largest: Attr[Decimal | None]


class Product(bsonic.Document):
    sku: Attr[str] = field(stored_name="_id")
    sold: Attr[int]


class Card(bsonic.Document):
    name: Attr[str]
    label: Attr[str]


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, Any]:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given."""
    uri = os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")
    async with client or bsonic.Client(uri, default_database=database) as app:
        customers = app.model(Customer)
        ada = await customers.create(Customer(name="Ada", country="SE"))
        grace = await customers.create(Customer(name="Grace", country="NO"))
        await customers.create(Customer(name="Alan", country="SE"))
        orders = app.model(Order)
        await orders.batch_create(
            [
                Order(customer_id=ada.id, total=Decimal("30.00"), lines=[Line(sku="tea", quantity=3)]),
                Order(customer_id=ada.id, total=Decimal("12.50"), lines=[Line(sku="tea"), Line(sku="cup")]),
                Order(customer_id=grace.id, total=Decimal("99.90"), lines=[Line(sku="pot", quantity=2)]),
            ]
        )

        # Revenue by country: the customers' orders, one document per order, grouped, decoded into
        # CountryRevenue by its Rust plan. into() checks the groups fill its fields before sending.
        revenue = await (
            Customer.aggregate(app)
            .lookup(Order, local=Customer.id, foreign=Order.customer_id, into="orders")
            .unwind(F("orders"))  # Order's paths now name the one order of each document
            .group(
                Customer.country,
                orders=bsonic.count(),
                revenue=bsonic.sum(Order.total),
                largest=bsonic.max(Order.total),
            )
            .into(CountryRevenue)
            .sort(CountryRevenue.revenue.desc())
            .all()
        )
        for row in revenue:
            print(f"{row.country}: {row.orders} orders, {row.revenue} in revenue, the largest {row.largest}")

        # The best-selling products: an array's elements, one document each.
        products = await (
            orders.aggregate()
            .unwind(Order.lines)
            .group(Order.lines.sku, sold=bsonic.sum(Order.lines.quantity))
            .into(Product)
            .sort(Product.sold.desc(), Product.sku)
            .limit(2)
            .all()
        )
        print("best sellers:", ", ".join(f"{product.sku} ({product.sold})" for product in products))

        # A value from user input stays a value: conditions are checked by their field, project()
        # sends constants as $literal, and raw stages (sent as given) take let() variables.
        label = "$name"  # imagine this came from a request
        cards = await customers.aggregate().match(Customer.country == "SE").project(Card, label=label).all()
        print("cards:", [(card.name, card.label) for card in cards])
        counted = await (
            customers.aggregate()
            .match(Customer.country == "SE")
            .stage(bsonic.raw_pipeline([{"$count": "customers"}]))  # what the builder lacks
            .one()
        )
        print(f"{counted['customers']} customers in SE")

        # Large results: a cursor reads batch by batch, the next one in flight while this is used.
        async with orders.aggregate().sort(Order.total).batch_size(2).cursor() as cursor:
            sizes = [len(batch) async for batch in cursor.batches()]
        return {
            "revenue": [(row.country, row.orders, row.revenue, row.largest) for row in revenue],
            "products": [(product.sku, product.sold) for product in products],
            "cards": sorted((card.name, card.label) for card in cards),
            "counted": counted,
            "batches": sizes,
        }


if __name__ == "__main__":
    asyncio.run(main())
