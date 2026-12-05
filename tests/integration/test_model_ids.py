"""A model whose id is a field of another name (ADR 0030): every read and write finds it by its _id."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import bsonic
from bsonic import Attr, ObjectId, field


class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    sku: Attr[str] = bsonic.id_field(min_length=3)
    price: Attr[int] = field(default=0, ge=0)
    tags: Attr[list[str]] = field(default_factory=list)
    version: Attr[str] = bsonic.version()


class Account(bsonic.Model, collection="accounts"):
    internal_id: Attr[ObjectId] = field(stored_name="_id", default_factory=ObjectId)
    id: Attr[str] = field(unique=True)  # the application's id, with a unique index of its own
    owner: Attr[str] = field(default="")
    balance: Attr[int] = field(default=0)


class Animal(bsonic.Model, collection="animals"):
    key: Attr[str] = bsonic.id_field()
    name: Attr[str]


class Dog(Animal, entity="dog"):
    id: Attr[int] = field(default=0)  # an ordinary field of a subclass: stored as id
    tricks: Attr[int] = field(default=0)


class Booking(bsonic.Model, collection="bookings"):
    ref: Attr[str] = bsonic.id_field()
    owner: Attr[str]
    room: Attr[str] = field(default="")

    shard_key = bsonic.ShardKey("owner", "ref")


async def stored(client: bsonic.Client, model: type[bsonic.Model], id: Any) -> dict[str, Any] | None:
    return await client.model(model).collection.find_one({"_id": id})


async def test_reads_and_writes_find_the_document_by_the_field_declared_the_id(models: bsonic.Client) -> None:
    products = models.model(Product)
    lamp = await products.create(Product(sku="lamp", name="Lamp", price=10))
    assert await stored(models, Product, "lamp") == {
        "_id": "lamp",
        "name": "Lamp",
        "price": 10,
        "tags": [],
        "version": lamp.version,
    }
    assert await Product.get(models, "lamp") == lamp
    assert await products.get_or_raise("lamp") == lamp
    assert await products.exists("lamp")
    assert await products.get("desk") is None
    with pytest.raises(bsonic.DocumentNotFoundError) as caught:
        await products.get_or_raise("desk")
    assert caught.value.id == "desk"
    lamp.price = 12
    await lamp.save()
    assert (await products.get_or_raise("lamp")).price == 12
    await lamp.update(Product.tags.append(["new"]))
    await products.update("lamp", Product.price.increment(1))  # by id
    await lamp.refresh()
    assert (lamp.price, lamp.tags) == (13, ["new"])
    await lamp.increment(Product.price)
    assert lamp.price == 14
    await products.put(Product(sku="desk", name="Desk"))
    assert [product.sku for product in await products.find().sort(Product.sku).all()] == ["desk", "lamp"]
    assert await products.find(Product.sku == "desk").count() == 1
    assert sorted(await products.find().ids()) == ["desk", "lamp"]
    assert sorted(await products.find().distinct(Product.sku)) == ["desk", "lamp"]
    assert [product.sku for product in await products.batch_get(["lamp", "desk", "none"])] == ["lamp", "desk"]
    found = await products.find_one_and_update(Product.sku == "desk", Product.price.set(3))
    assert found is not None
    assert (found.sku, found.price) == ("desk", 3)
    with pytest.raises(bsonic.DocumentAlreadyExistsError, match="a Product document has this id already"):
        await products.create(Product(sku="desk", name="Other"))
    made, created = await products.get_or_create(Product.sku == "shelf", name="Shelf")
    assert created
    assert made.sku == "shelf"
    assert await stored(models, Product, "shelf") is not None
    upserted = await products.update("chair", Product.name.set("Chair"), upsert=True)
    assert (upserted.sku, upserted.name) == ("chair", "Chair")
    deleted = await lamp.delete()
    assert deleted is not None
    assert deleted.sku == "lamp"
    assert await products.find_one_and_delete(Product.sku == "desk") is not None
    assert await products.delete("shelf") is not None
    assert sorted(await products.find().ids()) == ["chair"]


async def test_the_field_named_id_is_an_ordinary_field_with_its_own_unique_index(models: bsonic.Client) -> None:
    await models.ensure_indexes(Account)
    accounts = models.model(Account)
    names = {index["name"]: index for index in await accounts.collection.list_indexes()}
    assert sorted(names) == ["_id_", "id_1"]
    assert names["id_1"]["key"] == {"id": 1}
    assert names["id_1"]["unique"]
    ada = await accounts.create(Account(id="acc-1", owner="Ada"))
    assert await stored(models, Account, ada.internal_id) == {
        "_id": ada.internal_id,
        "id": "acc-1",
        "owner": "Ada",
        "balance": 0,
    }
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Account\.id is taken"):
        await accounts.create(Account(id="acc-1"))
    found = await accounts.find(Account.id == "acc-1").one()
    assert found.internal_id == ada.internal_id
    assert await accounts.get(ada.internal_id) == ada
    with pytest.raises(bsonic.ValidationError, match=r"Account\.internal_id: expected an ObjectId"):
        await accounts.get("acc-1")  # the application's id is not the id
    found.id = "acc-2"  # an ordinary field: it changes
    await found.save()
    assert (await accounts.get_or_raise(ada.internal_id)).id == "acc-2"
    await accounts.update_many(Account.id == "acc-2", Account.balance.increment(5))
    await ada.refresh()
    assert (ada.id, ada.balance) == ("acc-2", 5)
    assert await accounts.find().ids() == [ada.internal_id]
    assert await accounts.find().ids(Account.internal_id) == [ada.internal_id]  # typed list[ObjectId]
    with pytest.raises(TypeError, match=r"ids\(\) takes the path of the id of Account \(Account\.internal_id\)"):
        await accounts.find().ids(Account.id)  # the field id, not the id
    page = await accounts.find().sort(Account.id).page_size(1).page()
    assert [account.id for account in page] == ["acc-2"]


async def test_partial_reads_read_the_id_whatever_its_name(models: bsonic.Client) -> None:
    products = models.model(Product)
    await products.create(Product(sku="lamp", name="Lamp", price=10))
    partial = await products.find().only(Product.price).one()
    assert (partial.sku, partial.price) == ("lamp", 10)
    with pytest.raises(bsonic.FieldNotLoadedError):
        _ = partial.name
    partial.price = 11
    await partial.save()
    assert (await products.get_or_raise("lamp")).price == 11
    excluded = await products.find().exclude(Product.name).one()
    assert excluded.sku == "lamp"  # the id is read, as a partial instance needs it
    with pytest.raises(ValueError, match=r"exclude\(\) cannot leave out Product\.sku"):
        products.find().exclude(Product.sku)
    read_only = await products.find().read_only().one()
    assert read_only.sku == "lamp"
    assert [dict(document) for document in await products.find().raw().all()] == [await stored(models, Product, "lamp")]


async def test_pages_continue_from_the_id_of_another_name(models: bsonic.Client) -> None:
    products = models.model(Product)
    await products.batch_create([Product(sku=f"p{index:02}", name="Same") for index in range(5)])
    query = products.find().sort(Product.name)
    first = await query.page_size(2).page()
    rest = await query.page_size(3).after(first.cursor).page()
    assert [product.sku for product in [*first, *rest]] == ["p00", "p01", "p02", "p03", "p04"]


async def test_batches_write_and_settle_instances_by_the_id_of_another_name(models: bsonic.Client) -> None:
    await models.ensure_indexes(Account)
    products = models.model(Product)
    result = await products.batch_create([Product(sku="lamp", name="Lamp"), Product(sku="desk", name="Desk")])
    assert result.created == 2
    lamp, desk = await products.batch_get(["lamp", "desk"])
    account = Account(id="acc-1")
    async with models.batch_writer() as batch:
        lamp.price = 5
        batch.save(lamp)
        batch.update(desk, Product.price.set(7))
        batch.create(account)
    assert [(product.sku, product.price) for product in await products.find().sort(Product.sku).all()] == [
        ("desk", 7),
        ("lamp", 5),
    ]
    assert (await models.model(Account).get_or_raise(account.internal_id)).id == "acc-1"
    async with models.batch_writer() as batch:
        batch.delete(lamp)
        batch.delete(account)
    assert await products.find().ids() == ["desk"]
    assert await products.batch_delete(["desk"]) is not None
    assert await products.find().ids() == []
    put = await products.batch_put([Product(sku="lamp", name="Lamp"), Product(sku="desk", name="Desk")])
    assert (put.created, put.replaced) == (2, 0)
    put = await products.batch_put([Product(sku="lamp", name="Lamp 2")])
    assert (put.created, put.replaced) == (0, 1)
    assert (await products.get_or_raise("lamp")).name == "Lamp 2"


async def test_polymorphic_models_keep_the_root_s_id(models: bsonic.Client) -> None:
    animals = models.model(Animal)
    rex = await models.model(Dog).create(Dog(key="rex", name="Rex", id=7, tricks=3))
    await animals.create(Animal(key="tom", name="Tom"))
    assert await stored(models, Animal, "rex") == {"_id": "rex", "_type": "dog", "name": "Rex", "id": 7, "tricks": 3}
    read = await animals.get_or_raise("rex")
    assert isinstance(read, Dog)
    assert (read.key, read.id) == ("rex", 7)
    assert await models.model(Dog).get("tom") is None
    assert await models.model(Dog).find(Dog.id == 7).ids() == ["rex"]
    await rex.update(Dog.tricks.increment())
    assert (await animals.get_or_raise("rex")).tricks == 4  # type: ignore[attr-defined]


async def test_a_shard_key_names_the_id_of_another_name(models: bsonic.Client, topology: str) -> None:
    if topology == "sharded":
        await models.shard_collection(Booking)
    bookings = models.model(Booking)
    booking = await bookings.create(Booking(ref="b1", owner="ada", room="a"))
    assert await bookings.get("b1", owner="ada") == booking
    booking.room = "b"
    await booking.save()
    await bookings.update("b1", Booking.room.set("c"), owner="ada")
    assert (await bookings.get_or_raise("b1", owner="ada")).room == "c"
    assert await bookings.delete("b1", owner="ada") is not None
    assert await bookings.find().count() == 0


async def test_aggregations_look_up_by_the_id_of_another_name(models: bsonic.Client) -> None:
    class Line(bsonic.Document):
        sku: Attr[str] = field(stored_name="_id")
        name: Attr[str]

    class Order(bsonic.Model, collection="orders"):
        product: Attr[str]

    class Ordered(bsonic.Document):
        product: Attr[str]
        lines: Attr[list[Line]] = field(default_factory=list)

    await models.model(Product).create(Product(sku="lamp", name="Lamp"))
    await models.model(Order).create(Order(product="lamp"))
    found = (
        await models.model(Order)
        .aggregate()
        .lookup(Product, local=Order.product, foreign=Product.sku, into="lines")
        .project(Ordered)
        .all()
    )
    assert [(row.product, [line.sku for line in row.lines]) for row in found] == [("lamp", ["lamp"])]


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions and change streams need a replica set or a sharded cluster")


async def test_transactions_write_by_the_id_of_another_name(models: bsonic.Client, replicated: None) -> None:
    for model in (Product, Account):
        collection = models.model(model).collection
        await collection.database.command({"create": collection.name})
    await models.ensure_indexes(Account)
    lamp = await models.model(Product).create(Product(sku="lamp", name="Lamp", price=10))
    account = await models.model(Account).create(Account(id="acc-1", balance=20))
    async with models.transaction() as tx:
        tx.update(lamp, Product.price.decrement(1))
        tx.update(account.internal_id, Account.balance.decrement(10), model=Account)
        tx.check("lamp", Product.price >= 0, model=Product)
        tx.create(Product(sku="desk", name="Desk"))
    assert lamp.price == 9
    assert (await models.model(Account).get_or_raise(account.internal_id)).balance == 10
    async with models.transaction() as tx:
        tx.delete("desk", model=Product)
    assert await models.model(Product).find().ids() == ["lamp"]


@pytest.mark.server("change streams")
async def test_change_streams_carry_the_id_of_another_name(models: bsonic.Client, replicated: None) -> None:
    products = models.model(Product)
    await products.collection.database.command({"create": products.collection.name})
    async with products.watch(full_document="update_lookup", max_await_time=0.2) as stream:
        lamp = await products.create(Product(sku="lamp", name="Lamp"))
        await lamp.update(Product.price.set(3))
        await lamp.delete()
        changes = []
        async with asyncio.timeout(10):
            while len(changes) < 3:
                changes.append(await anext(stream))
    assert [(change.operation_type, change.id) for change in changes] == [
        ("insert", "lamp"),
        ("update", "lamp"),
        ("delete", "lamp"),
    ]
    assert changes[0].key == {"_id": "lamp"}
    assert changes[0].new is not None
    assert changes[0].new.sku == "lamp"
    assert changes[1].update is not None
    assert changes[1].update.get(Product.price) == 3
