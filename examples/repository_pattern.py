"""Repositories as the data layer: queries of an aggregate in a class, and a service on top.

A `Repository` subclass collects the queries of one model under domain names, so that the
conditions are written once; the model names it with `repository=`, so that `client.model(...)`
and the model's own calls (`Product.get(client, ...)`) build it. A service takes the client and
makes a business operation (an order that takes stock) one transaction, which needs a replica set or a
sharded cluster; on a standalone server this example stops there. Run it:
uv run python examples/repository_pattern.py (the in-memory MongoDB it uses is a replica set, so
it needs no server).
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from typing import cast

import bsonic
from bsonic import Attr, field, testing


class ProductRepository(bsonic.Repository["Product"]):
    def in_stock(self) -> bsonic.Query[Product]:
        return self.find(Product.stock > 0).sort(Product.name)


class OrderRepository(bsonic.Repository["Order"]):
    def of(self, customer: str) -> bsonic.Query[Order]:
        """The orders of a customer, newest first."""
        return self.find(Order.customer == customer).sort(Order.placed_at.desc())


class Product(bsonic.Model, collection="products", repository=ProductRepository):
    id: Attr[str] = bsonic.id_field()  # the sku
    name: Attr[str]
    price: Attr[int] = field(gt=0)
    stock: Attr[int] = field(default=0, ge=0)


class Order(bsonic.Model, collection="orders", repository=OrderRepository):
    customer: Attr[str]
    product_id: Attr[str]
    quantity: Attr[int] = field(gt=0)
    total: Attr[int]
    status: Attr[str] = field(default="placed")
    placed_at: Attr[datetime] = bsonic.created_at()

    by_customer = bsonic.Index("customer")


class OutOfStockError(Exception):
    """The product has less stock than the order asks for."""


class ShopService:
    """Business operations: each one is atomic, whatever the repositories it uses."""

    def __init__(self, client: bsonic.Client) -> None:
        self.client = client
        # The client builds the repositories the models name (type checkers see Repository[...]).
        self.products = cast("ProductRepository", client.model(Product))
        self.orders = cast("OrderRepository", client.model(Order))

    async def place(self, customer: str, product_id: str, quantity: int) -> Order:
        """Takes the stock and creates the order together, or neither."""
        product = await self.products.get_or_raise(product_id)
        order = Order(customer=customer, product_id=product_id, quantity=quantity, total=product.price * quantity)
        try:
            async with self.client.transaction() as tx:
                tx.update(product, Product.stock.decrement(quantity), condition=Product.stock >= quantity)
                tx.create(order)
        except bsonic.TransactionCanceledError as error:
            raise OutOfStockError(f"{product.name}: {product.stock} left, {quantity} asked for") from error
        return order

    async def cancel(self, order: Order) -> None:
        """Gives the stock back and marks the order, together."""
        async with self.client.transaction() as tx:
            tx.update(order, Order.status.set("cancelled"), condition=Order.status == "placed")
            tx.update(order.product_id, Product.stock.increment(order.quantity), model=Product)


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, object] | None:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server.

    Returns what the service did, or ``None`` on a standalone server.
    """
    uri = os.environ.get("BSONIC_TEST_URI")
    async with client or (
        bsonic.Client(uri, default_database=database) if uri else testing.memory_client(default_database=database)
    ) as app:
        await app.ensure_indexes(Product, Order)  # collections exist before a transaction writes to them
        shop = ShopService(app)
        await shop.products.create(Product(id="tea", name="Tea", price=5, stock=3))
        await shop.products.create(Product(id="pot", name="Teapot", price=20))

        try:
            first = await shop.place("ada", "tea", 2)
        except bsonic.UnsupportedTopologyError as error:
            print(f"no transactions here: {error}")
            await app.model(Product).collection.drop()
            await app.model(Order).collection.drop()
            return None
        print(f"ada ordered {first.quantity} for {first.total}")

        try:
            await shop.place("ada", "tea", 2)  # one is left: nothing is taken, no order is made
        except OutOfStockError as error:
            print(f"refused: {error}")

        await shop.cancel(first)
        print(f"ada's orders: {[(order.quantity, order.status) for order in await shop.orders.of('ada').all()]}")
        in_stock = [product.name for product in await shop.products.in_stock().all()]
        tea = await shop.products.get_or_raise("tea")
        result: dict[str, object] = {
            "in_stock": in_stock,
            "tea": tea.stock,
            "orders": [(order.quantity, order.status) for order in await shop.orders.of("ada").all()],
        }
        await app.model(Product).collection.drop()
        await app.model(Order).collection.drop()
        return result


if __name__ == "__main__":
    asyncio.run(main())
