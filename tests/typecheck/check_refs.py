"""What type checkers infer for references between models (``bsonic.Ref``, ``bsonic.fetch_refs``)."""

from __future__ import annotations

from typing import Any, assert_type

import bsonic
from bsonic import Attr, ObjectId, field


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str] = field(default="")


class Product(bsonic.Model, collection="products"):
    sku: Attr[str] = bsonic.id_field()


class Tag(bsonic.Model, collection="tags"):
    id: Attr[int] = bsonic.id_field()


class Order(bsonic.Model, collection="orders"):
    customer: Attr[bsonic.Ref[Customer]]
    product: Attr[bsonic.Ref[Product] | None] = field(default=None)
    tags: Attr[list[bsonic.Ref[Tag]]] = field(default_factory=list)


class Person(bsonic.PydanticModel, collection="people"):
    name: str = ""


class Loan(bsonic.PydanticModel, collection="loans"):
    person: bsonic.Ref[Person]


async def references(client: bsonic.Client, ada: Customer, ada_id: ObjectId, product: Product) -> None:
    ref = bsonic.Ref(ada)
    assert_type(ref, bsonic.Ref[Customer])
    assert_type(bsonic.Ref(Customer, ada_id), bsonic.Ref[Customer])
    order = Order(customer=ref, tags=[bsonic.Ref(Tag, 1)])
    assert_type(order.customer, bsonic.Ref[Customer])
    assert_type(order.product, bsonic.Ref[Product] | None)
    assert_type(order.tags, list[bsonic.Ref[Tag]])
    # The id: type checkers know a model's id only by the name `id`, as `Any` (ADR 0030).
    assert_type(order.customer.id, Any)
    assert_type(order.customer.model, type[Customer])
    assert_type(order.customer.fetched, bool)
    assert_type(order.customer.value, Customer | None)
    assert_type(await order.customer.fetch(), Customer | None)
    assert_type(await order.customer.fetch(client), Customer | None)
    # Type checkers take a reference; at run time a field also takes the instance or its id.
    Order(customer=ada)  # type: ignore[arg-type]
    Order(customer=ada_id)  # type: ignore[arg-type]
    order.customer = bsonic.Ref(product)  # type: ignore[arg-type]
    await order.customer.fetch("client")  # type: ignore[arg-type]
    loan = Loan(person=bsonic.Ref(Person()))
    assert_type(loan.person, bsonic.Ref[Person])
    assert_type(await loan.person.fetch(), Person | None)


def conditions(ada: Customer, ada_id: ObjectId, product: Product) -> None:
    assert_type(Order.customer == bsonic.Ref(ada), bsonic.Condition)
    assert_type(Order.customer == ada, bsonic.Condition)
    _ = Order.customer == ada.id  # (an `Any` id: the overloads cannot tell, so the result is `Any`)
    _ = Order.customer == ada.id  # (an `Any` id: the overloads cannot tell, so the result is `Any`)
    assert_type(Order.customer != ada, bsonic.Condition)
    assert_type(Order.product == "lamp", bsonic.Condition)
    assert_type(Order.product == None, bsonic.Condition)  # noqa: E711
    assert_type(Order.customer.is_in([ada, ada_id, bsonic.Ref(ada)]), bsonic.Condition)
    assert_type(Order.product.not_in([product, "desk", None]), bsonic.Condition)
    assert_type(Order.customer.is_in([bsonic.Ref(ada)]), bsonic.Condition)
    assert_type(Order.tags.contains(bsonic.Ref(Tag, 1)), bsonic.Condition)
    # (`==` with another type falls back to `object.__eq__` for type checkers, as on every path.)
    Order.customer.set(bsonic.Ref(product))  # type: ignore[arg-type]
    Order.customer.is_in([bsonic.Ref(product)])  # type: ignore[arg-type]
    Order.customer.is_in([product])  # type: ignore[list-item]


async def many(orders: list[Order], loans: list[Loan], refs: list[bsonic.Ref[Customer] | None]) -> None:
    assert_type(await bsonic.fetch_refs(orders, Order.customer), dict[bsonic.Ref[Customer], Customer])
    assert_type(await bsonic.fetch_refs(orders, Order.product), dict[bsonic.Ref[Product], Product])
    assert_type(await bsonic.fetch_refs(orders, Order.tags), dict[bsonic.Ref[Tag], Tag])
    assert_type(await bsonic.fetch_refs(refs), dict[bsonic.Ref[Customer], Customer])
    assert_type(await bsonic.fetch_refs(loans, bsonic.attr(Loan.person)), dict[bsonic.Ref[Person], Person])
    await bsonic.fetch_refs(orders, Customer.name)  # type: ignore[arg-type]


def lookups(client: bsonic.Client, loans: bsonic.Aggregation[dict[str, Any]]) -> None:
    orders = client.model(Order).aggregate()
    assert_type(orders.lookup(Order.customer, into="customer"), bsonic.Aggregation[dict[str, Any]])
    assert_type(orders.lookup(Order.product, into="product"), bsonic.Aggregation[dict[str, Any]])
    assert_type(orders.lookup(Order.tags, into="tags"), bsonic.Aggregation[dict[str, Any]])
    assert_type(loans.lookup(bsonic.attr(Loan.person), into="person"), bsonic.Aggregation[dict[str, Any]])
    orders.lookup(Customer.name, into="name")  # type: ignore[arg-type]
    orders.lookup(Customer, into="customer")  # type: ignore[call-overload]


def not_fetched(error: bsonic.RefNotFetchedError) -> tuple[LookupError, bsonic.BsonicError]:
    return error, error
