"""References between models (bsonic.Ref) on a server: stored ids, conditions, fetch() and fetch_refs()."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, Ref, field


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str] = field(default="")


class Product(bsonic.Model, collection="products"):
    sku: Attr[str] = bsonic.id_field()
    price: Attr[int] = field(default=0)


class Tag(bsonic.Model, collection="tags"):
    id: Attr[int] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Order(bsonic.Model, collection="orders"):
    customer: Attr[Ref[Customer]] = field(index=True)
    product: Attr[Ref[Product] | None] = field(default=None)
    tags: Attr[list[Ref[Tag]]] = field(default_factory=list)
    status: Attr[str] = field(default="open")


class Payment(bsonic.Model, collection="payments"):
    amount: Attr[int] = field(default=0)


class Card(Payment, entity="card"):
    last4: Attr[str] = field(default="")


class Transfer(Payment, entity="transfer"):
    iban: Attr[str] = field(default="")


class Refund(bsonic.Model, collection="refunds"):
    payment: Attr[Ref[Payment]]
    card: Attr[Ref[Card] | None] = field(default=None)


async def stored(client: bsonic.Client, model: type[bsonic.Model], id: Any) -> dict[str, Any] | None:
    return await client.model(model).collection.find_one({"_id": id})


async def test_references_store_the_target_id_and_read_back(models: bsonic.Client) -> None:
    ada = await Customer.create(models, name="Ada")
    lamp = await Product.create(models, sku="lamp", price=10)
    tags = [await Tag.create(models, id=number, label=f"t{number}") for number in range(3)]
    order = await Order.create(
        models, customer=bsonic.Ref(ada), product=bsonic.Ref(lamp), tags=[Ref(tags[0]), Ref(tags[2])]
    )
    assert await stored(models, Order, order.id) == {
        "_id": order.id,
        "customer": ada.id,
        "product": "lamp",
        "tags": [0, 2],
        "status": "open",
    }
    read = await Order.get(models, order.id)
    assert read is not None
    assert read.customer == Ref(Customer, ada.id)
    assert read.product == Ref(Product, "lamp")
    assert read.tags == [Ref(Tag, 0), Ref(Tag, 2)]
    assert not read.customer.fetched
    read.product = None
    read.tags.append(Ref(Tag, 1))
    await read.save()
    again = await Order.get(models, order.id)
    assert again is not None
    assert (again.product, again.tags) == (None, [Ref(Tag, 0), Ref(Tag, 2), Ref(Tag, 1)])


async def test_conditions_match_the_stored_id(models: bsonic.Client) -> None:
    ada, bob = Customer(name="Ada"), Customer(name="Bob")
    for customer in (ada, bob):
        await models.model(Customer).create(customer)
    await Order.create(models, customer=Ref(ada), tags=[Ref(Tag, 1)])
    await Order.create(models, customer=Ref(ada), product=Ref(Product, "lamp"))
    await Order.create(models, customer=Ref(bob))
    orders = models.model(Order)
    assert await orders.find(Order.customer == ada).count() == 2
    assert await orders.find(Order.customer == ada.id).count() == 2
    assert await orders.find(Order.customer == Ref(bob)).count() == 1
    assert await orders.find(Order.customer.is_in([ada, bob.id])).count() == 3
    assert await orders.find(Order.customer != ada).count() == 1
    assert await orders.find(Order.product == "lamp").count() == 1
    assert await orders.find(Order.product == None).count() == 2  # noqa: E711
    assert await orders.find(Order.tags.contains(Ref(Tag, 1))).count() == 1
    assert sorted(await orders.find().distinct(Order.customer), key=str) == sorted(
        [Ref(Customer, ada.id), Ref(Customer, bob.id)], key=str
    )
    await orders.update_many(Order.customer == bob, Order.customer.set(Ref(ada)))
    assert await orders.find(Order.customer == ada).count() == 3


async def test_fetch_reads_through_the_client_that_read_the_order(models: bsonic.Client) -> None:
    ada = await Customer.create(models, name="Ada")
    order = await Order.create(models, customer=Ref(Customer, ada.id))
    read = await Order.get(models, order.id)
    assert read is not None
    assert await read.customer.fetch() == ada
    assert read.customer.value == ada
    await ada.delete()
    assert await read.customer.fetch() is None
    assert read.customer.value is None
    assert await Ref(Customer, ada.id).fetch(models) is None


async def test_fetch_refs_reads_once_per_model(models: bsonic.Client) -> None:
    customers = [await Customer.create(models, name=name) for name in ("Ada", "Bob", "Cy")]
    for number in range(4):
        await Tag.create(models, id=number)
    for index in range(30):
        await Order.create(
            models,
            customer=Ref(customers[index % 3]),
            product=Ref(Product, "gone") if index % 2 else None,
            tags=[Ref(Tag, index % 4), Ref(Tag, 99)],
        )
    orders = await Order.find(models).all()
    with bsonic.collect() as calls:
        found = await bsonic.fetch_refs(orders, Order.customer)
        tags = await bsonic.fetch_refs(orders, Order.tags)
        products = await bsonic.fetch_refs(orders, Order.product)
    assert [record.operation for record in calls.records] == ["find", "find", "find"]
    assert found == {Ref(customer): customer for customer in customers}
    assert all(order.customer.value == found[order.customer] for order in orders)
    assert sorted(ref.id for ref in tags) == [0, 1, 2, 3]
    assert all(order.tags[1].fetched and order.tags[1].value is None for order in orders)
    assert products == {}
    with bsonic.collect() as calls:
        for order in orders[:5]:
            await order.customer.fetch()
    assert len(calls.records) == 5  # one read each: what fetch_refs() saves


async def test_references_to_a_polymorphic_model_fetch_the_subclass(models: bsonic.Client) -> None:
    card = await models.model(Card).create(Card(amount=3, last4="4242"))
    transfer = await models.model(Transfer).create(Transfer(amount=4, iban="SE00"))
    refunds = models.model(Refund)
    first = await refunds.create(Refund(payment=Ref(card), card=Ref(card)))
    second = await refunds.create(Refund(payment=Ref(transfer), card=Ref(Card, transfer.id)))
    read = await refunds.find().sort(Refund.id).all()
    assert [await refund.payment.fetch() for refund in read] == [card, transfer]
    found = await bsonic.fetch_refs(read, Refund.card)
    assert found == {Ref(Card, card.id): card}  # the transfer is no Card
    assert read[1].card is not None
    assert read[1].card.value is None
    assert await refunds.find(Refund.payment == transfer).ids() == [second.id]
    assert await refunds.find(Refund.card == card).ids() == [first.id]


async def test_a_reference_to_a_model_of_another_database(models: bsonic.Client, client: bsonic.Client) -> None:
    name = f"refs_{uuid.uuid4().hex[:12]}"

    class Country(bsonic.Model, collection="countries", database=name):
        id: Attr[str] = bsonic.id_field()

    class Address(bsonic.Model, collection="addresses"):
        country: Attr[Ref[Country]]

    try:
        sweden = await Country.create(models, id="se")
        address = await Address.create(models, country=Ref(Country, "se"))
        read = await Address.get(models, address.id)
        assert read is not None
        assert await read.country.fetch() == sweden
        assert await bsonic.fetch_refs([read.country]) == {Ref(sweden): sweden}
    finally:
        await client[name].drop()


async def test_fetch_in_a_session_reads_in_its_transaction(models: bsonic.Client, topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    for model in (Customer, Order):
        collection = models.model(model).collection
        await collection.database.command({"create": collection.name})
    ada = await Customer.create(models, name="Ada")
    order = await Order.create(models, customer=Ref(ada))
    async with models.start_session() as session:
        await session.start_transaction()
        read = await session.model(Order).get(order.id)
        assert read is not None
        await session.model(Customer).update(ada.id, Customer.name.set("Ada L."))
        fetched = await read.customer.fetch()  # through the session: sees its own write
        assert fetched is not None
        assert fetched.name == "Ada L."
        outside = await Ref(Customer, ada.id).fetch(models)
        assert outside is not None
        assert outside.name == "Ada"
        await session.abort_transaction()
    assert (await read.customer.fetch()).name == "Ada"  # type: ignore[union-attr]  # the session ended


async def test_unsaved_refs_in_a_session_transaction_needs_the_referenced_instance_saved_first(
    connect: Any, app_name: str, database: bsonic.Database, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    async with connect(app_name=app_name, default_database=database.name, unsaved_refs="raise") as strict:
        for model in (Customer, Order):
            collection = strict.model(model).collection
            await collection.database.command({"create": collection.name})
        ada = await Customer.create(strict, name="Ada")
        order = await Order.create(strict, customer=Ref(ada))
        await order.customer.fetch()
        customer = order.customer.value
        assert customer is not None
        customer.name = "Ada L."
        order.status = "paid"
        async with strict.start_session() as session:
            await session.start_transaction()
            with pytest.raises(bsonic.ValidationError, match=r"save it first .*or both in client\.transaction\(\)"):
                await order.save(session)
            await customer.save(session)
            await order.save(session)
            await session.commit_transaction()
        assert (await stored(strict, Customer, ada.id) or {})["name"] == "Ada L."
        assert (await stored(strict, Order, order.id) or {})["status"] == "paid"


async def test_unsaved_refs_counts_only_a_write_that_stores_the_referenced_instance(
    connect: Any, app_name: str, database: bsonic.Database, topology: str
) -> None:
    async with connect(app_name=app_name, default_database=database.name, unsaved_refs="raise") as strict:
        for model in (Customer, Order):
            collection = strict.model(model).collection
            await collection.database.command({"create": collection.name})
        ada = await Customer.create(strict, name="Ada")
        order = await Order.create(strict, customer=Ref(ada))
        await order.customer.fetch()
        assert order.customer.value is not None
        order.customer.value.name = "Ada L."
        await order.update(Order.status.set("sent"))  # update() writes its actions only: not checked
        assert (await stored(strict, Order, order.id) or {})["status"] == "sent"
        await order.customer.fetch()  # the update read the order again: its reference is not fetched
        customer = order.customer.value
        assert customer is not None
        customer.name = "Ada L."
        order.status = "paid"
        batch = strict.batch_writer()
        batch.save(order)
        batch.delete(customer)  # deletes it, but does not store its changes
        with pytest.raises(bsonic.ValidationError, match=r"customer: .*unsaved changes \(name\)"):
            await batch.flush()
        assert await stored(strict, Customer, ada.id) is not None  # nothing was sent
        if topology != "standalone":

            async def in_transaction() -> None:
                async with strict.transaction() as tx:
                    tx.save(order)
                    tx.delete(customer)

            with pytest.raises(bsonic.ValidationError, match=r"customer: .*unsaved changes \(name\)"):
                await in_transaction()
            assert await stored(strict, Customer, ada.id) is not None
        batch = strict.batch_writer()
        batch.save(order)
        batch.save(customer)  # stores it: counted, whatever the order
        await batch.flush()
        assert (await stored(strict, Customer, ada.id) or {})["name"] == "Ada L."


async def test_a_dangling_reference_is_none_never_an_error(models: bsonic.Client) -> None:
    order = await Order.create(models, customer=Ref(Customer, ObjectId()), tags=[Ref(Tag, 5)])
    assert await order.customer.fetch(models) is None
    assert await bsonic.fetch_refs([order.customer, *order.tags], client=models) == {}
    assert order.tags[0].value is None


async def test_lookup_of_a_reference_path_joins_the_documents_it_refers_to(models: bsonic.Client) -> None:
    ada, bob = await Customer.create(models, name="Ada"), await Customer.create(models, name="Bob")
    for number in range(3):
        await Tag.create(models, id=number, label=f"t{number}")
    await Order.create(models, customer=Ref(ada), tags=[Ref(Tag, 2), Ref(Tag, 0), Ref(Tag, 9)], status="paid")
    await Order.create(models, customer=Ref(bob), status="paid")
    await Order.create(models, customer=Ref(Customer, ObjectId()))
    rows = await (
        Order.aggregate(models)
        .sort(Order.id)
        .lookup(Order.customer, into="customer")
        .lookup(Order.tags, into="tags")
        .all()
    )
    assert [[customer["name"] for customer in row["customer"]] for row in rows] == [["Ada"], ["Bob"], []]
    assert sorted(tag["label"] for tag in rows[0]["tags"]) == ["t0", "t2"]  # the dangling 9 adds nothing
    spent = await (
        Order.aggregate(models)
        .match(Order.status == "paid")
        .lookup(Order.customer, into="customer")
        .unwind(F("customer"))
        .group(Customer.name, orders=bsonic.count())
        .sort(F("_id"))
        .all()
    )
    assert spent == [{"_id": "Ada", "orders": 1}, {"_id": "Bob", "orders": 1}]


async def test_lookup_of_a_reference_to_a_subclass_finds_its_entities(models: bsonic.Client) -> None:
    card = await models.model(Card).create(Card(amount=3, last4="4242"))
    transfer = await models.model(Transfer).create(Transfer(amount=4, iban="SE00"))
    refunds = models.model(Refund)
    await refunds.create(Refund(payment=Ref(card), card=Ref(card)))
    await refunds.create(Refund(payment=Ref(transfer), card=Ref(Card, transfer.id)))
    rows = await refunds.aggregate().sort(Refund.id).lookup(Refund.card, into="card").all()
    assert [[found["last4"] for found in row["card"]] for row in rows] == [["4242"], []]


class Account(bsonic.Model, collection="accounts"):
    pk: Attr[ObjectId] = bsonic.id_field(default_factory=ObjectId)
    id: Attr[str]  # the application's id, a field of its own


class Holding(bsonic.Model, collection="holdings"):
    account: Attr[Ref[Account]]
    accounts: Attr[list[Ref[Account]]] = field(default_factory=list)


async def test_references_to_a_target_with_a_field_named_id_read_fetch_and_join_by_key(
    models: bsonic.Client,
) -> None:
    # ref.id refuses on such a target (ref.key is the _id): nothing bsonic does with the references reads it.
    first = await Account.create(models, id="acc-1")
    second = await Account.create(models, id="acc-2")
    holding = await Holding.create(models, account=Ref(first), accounts=[Ref(first), Ref(second)])
    assert (await stored(models, Holding, holding.id) or {})["account"] == first.pk
    read = await Holding.get_or_raise(models, holding.id)
    with pytest.raises(AttributeError, match=r"ref\.key for the stored _id \(Account\.pk\)"):
        _ = read.account.id
    assert read.account.key == first.pk
    assert await read.account.fetch() == first
    assert await bsonic.fetch_refs([read], Holding.accounts) == {Ref(first): first, Ref(second): second}
    assert [account.value.id for account in read.accounts if account.value] == ["acc-1", "acc-2"]
    joined = await Holding.find(models).join(Holding.account, Account.id == "acc-1").fetch(Holding.accounts).all()
    assert [row.account.key for row in joined] == [first.pk]
    assert joined[0].account.value == first
    assert await Holding.find(models, Holding.accounts.contains(Ref(second))).count() == 1
