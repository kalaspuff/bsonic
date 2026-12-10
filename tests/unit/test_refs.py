"""References between models (bsonic.Ref): the field type, conditions, fetching, and pydantic models."""

from __future__ import annotations

import copy
import gc
import json
import pickle
import re
import warnings
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, Ref, ValidationError, _core, field
from bsonic._schema import schema_of
from bsonic.expressions import _plain, compile_update
from bsonic.testing import memory_client


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str] = field(default="")


class Product(bsonic.Model, collection="products"):
    sku: Attr[str] = bsonic.id_field(min_length=3)
    name: Attr[str] = field(default="")


class Tag(bsonic.Model, collection="tags"):
    id: Attr[int] = bsonic.id_field()


class Line(bsonic.Document):
    product: Attr[Ref[Product]]
    qty: Attr[int] = field(default=1)


class Order(bsonic.Model, collection="orders"):
    customer: Attr[Ref[Customer]]
    product: Attr[Ref[Product] | None] = field(default=None)
    tags: Attr[list[Ref[Tag]]] = field(default_factory=list)
    lines: Attr[list[Line]] = field(default_factory=list)
    labels: Attr[dict[str, Ref[Customer]]] = field(default_factory=dict)


class Member(bsonic.Model, collection="members"):
    name: Attr[str] = field(default="")
    visits: Attr[int] = field(default=0)


class Ticket(bsonic.Model, collection="tickets"):
    member: Attr[Ref[Member]]
    note: Attr[str] = field(default="")


class Category(bsonic.Model, collection="categories"):
    parent: Attr[Ref[Category] | None] = field(default=None)


class Author(bsonic.Model, collection="authors"):
    favorite: Attr[Ref[Book] | None] = field(default=None)


class Book(bsonic.Model, collection="books"):
    author: Attr[Ref[Author]]


class Edge(bsonic.Document):
    to: Attr[Ref[Node]]


class Node(bsonic.Model, collection="nodes"):
    name: Attr[str] = field(default="")
    parent: Attr[Ref[Node] | None] = field(default=None)
    links: Attr[list[Ref[Node]]] = field(default_factory=list)
    edges: Attr[list[Edge]] = field(default_factory=list)


class Payment(bsonic.Model, collection="payments"):
    amount: Attr[int] = field(default=0)


class Card(Payment, entity="card"):
    last4: Attr[str] = field(default="")


class Transfer(Payment, entity="transfer"):
    iban: Attr[str] = field(default="")


class Refund(bsonic.Model, collection="refunds"):
    payment: Attr[Ref[Payment]]
    card: Attr[Ref[Card] | None] = field(default=None)


@pytest.fixture
async def client() -> AsyncIterator[bsonic.Client]:
    async with memory_client() as client:
        yield client


# ---- the field type ---------------------------------------------------------------------------


def test_a_reference_is_built_from_an_instance_or_an_id() -> None:
    ada = Customer(name="Ada")
    order = Order(customer=ada)  # type: ignore[arg-type]
    assert type(order.customer) is Ref
    assert order.customer.model is Customer
    assert order.customer.id == ada.id
    assert order.customer.fetched
    assert order.customer.value is ada
    by_id = Order(customer=ada.id, product="lamp", tags=[1, 2])  # type: ignore[arg-type]
    assert by_id.customer == order.customer
    assert not by_id.customer.fetched
    assert by_id.product == Ref(Product, "lamp")
    assert by_id.tags == [Ref(Tag, 1), Ref(Tag, 2)]
    assert Order(customer=str(ada.id)).customer.id == ada.id  # an ObjectId's digits, as its field takes them  # type: ignore[arg-type]
    assert Order(customer=Ref(ada)).customer.value is ada
    order.customer = Customer(name="Bob")  # type: ignore[assignment]
    assert order.customer.value.name == "Bob"  # type: ignore[union-attr]


def test_values_are_checked_against_the_target_id_when_built() -> None:
    with pytest.raises(
        ValidationError, match=r"customer: expected Ref\[Customer\]: a Customer, or its id \(ObjectId\)"
    ):
        Order(customer="nope")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=r"expected Ref\[Customer\] \(a Customer or its id\), got Product"):
        Order(customer=Product(sku="lamp"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=r"expected Ref\[Customer\], got a reference to Product"):
        Order(customer=Ref(Product, "lamp"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=r"tags\[0\]: expected Ref\[Tag\]: a Tag, or its id \(int\)"):
        Order(customer=ObjectId(), tags=["one"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=r"product: expected Ref\[Product\]"):
        Order(customer=ObjectId(), product=12)  # type: ignore[arg-type]
    order = Order(customer=ObjectId())  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        order.customer = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match="the id of Product is str, got int"):
        Ref(Product, 12)
    with pytest.raises(TypeError, match=r"Ref\(\) takes a model instance"):
        Ref("lamp")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="takes the id"):
        Ref(Customer)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="takes a model class first"):
        Ref(Line, "x")


def test_references_are_stored_as_the_target_id_in_its_exact_type() -> None:
    ada = Customer()
    order = Order(customer=ada, product="lamp", tags=[Ref(Tag, 3)], lines=[Line(product=Product(sku="desk"), qty=2)])  # type: ignore[arg-type]
    stored = order.to_document()
    assert stored["customer"] == ada.id
    assert type(stored["customer"]) is ObjectId
    assert stored["product"] == "lamp"
    assert stored["tags"] == [3]
    assert stored["lines"] == [{"product": "desk", "qty": 2}]
    read = Order.from_document(stored)
    assert read.customer == order.customer
    assert not read.customer.fetched
    assert read.lines[0].product == Ref(Product, "desk")
    assert read.to_document() == stored


def test_a_stored_value_of_another_type_does_not_decode() -> None:
    with pytest.raises(bsonic.DocumentDecodeError, match="customer: expected ObjectId, got BSON string"):
        Order.from_document({"_id": ObjectId(), "customer": "ada"})


def test_writes_refuse_references_put_in_a_list_after_validation() -> None:
    order = Order(customer=Ref(Customer()), tags=[Ref(Tag, 1)])
    order.tags.append(Ref(Customer()))  # type: ignore[arg-type]
    with pytest.raises(bsonic.InvalidDocumentError, match=r"tags\[1\]: expected Ref\[Tag\], got Ref\[Customer\]"):
        order.to_document()
    order.tags[1] = 2  # type: ignore[call-overload]
    with pytest.raises(bsonic.InvalidDocumentError, match=r"tags\[1\]: expected Ref\[Tag\], got int"):
        order.to_document()


def test_references_compare_and_hash_by_model_and_id() -> None:
    first, second = ObjectId(), ObjectId()
    assert Ref(Customer, first) == Ref(Customer, first)
    assert Ref(Customer, first) != Ref(Customer, second)
    assert Ref(Payment, first) != Ref(Card, first)
    assert Ref(Customer, first) != first  # a reference is not its id
    assert len({Ref(Customer, first), Ref(Customer, first), Ref(Customer, second)}) == 2
    assert repr(Ref(Product, "lamp")) == "Ref(Product, 'lamp')"


def test_copies_keep_the_id_and_pickles_drop_what_was_fetched() -> None:
    ada = Customer(name="Ada")
    ref = Ref(ada)
    assert copy.copy(ref).value is ada
    deep = copy.deepcopy(ref)
    assert deep == ref
    assert not deep.fetched
    unpickled = pickle.loads(pickle.dumps(ref))
    assert unpickled == ref
    assert not unpickled.fetched
    order = Order(customer=ada)  # type: ignore[arg-type]
    assert order.copy().customer == order.customer


def test_assignment_stores_a_reference_of_its_own() -> None:
    ada = Customer(name="Ada")
    first = Order(customer=Ref(ada))
    assert first.customer.value is ada  # built from the instance: it holds it
    second = Order(customer=first.customer)
    assert second.customer is not first.customer
    assert second.customer == first.customer
    assert second.customer.value is ada
    first.customer._set_value(None)  # what a later fetch through the first order does
    assert second.customer.value is ada
    third = Order(customer=Ref(Customer, ada.id))
    second.customer = third.customer
    assert second.customer is not third.customer
    assert not second.customer.fetched


def test_the_value_of_a_reference_nothing_fetched_is_refused_without_io() -> None:
    ref = Ref(Customer, ObjectId())
    assert not ref.fetched
    with pytest.raises(bsonic.RefNotFetchedError, match="was not fetched") as caught:
        _ = ref.value
    assert isinstance(caught.value, LookupError)
    assert not isinstance(caught.value, AttributeError)  # not read as a missing attribute by getattr()


def test_a_field_of_the_target_read_through_a_reference_says_to_read_it_through_its_value() -> None:
    ref = Ref(Customer, ObjectId())
    guide = r"\(bsonic guide moving-from-another-odm#references-that-loaded-themselves\)"
    with pytest.raises(AttributeError) as caught:
        _ = ref.name  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    assert re.fullmatch(
        r"Ref\[Customer\] has no attribute 'name': name is a field of Customer, and a reference holds only its id "
        r"\(ref\.id\): read ref\.value\.name once the reference is fetched \(fetch\(\) on the query that reads it, "
        rf"or await ref\.fetch\(\)\) {guide}",
        str(caught.value),
    )
    assert caught.value.name == "name"
    assert caught.value.obj is ref
    with pytest.raises(AttributeError, match=r"save is an attribute of Customer, .*: read ref\.value\.save once"):
        _ = ref.save  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(AttributeError, match=r"name is a field of Customer, .*: set ref\.value\.name once"):
        ref.name = "Ada"  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(AttributeError, match=r"name is a field of Customer, .*: delete ref\.value\.name once"):
        del ref.name  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    # Names the target does not have keep the plain message, and a reference stays immutable.
    with pytest.raises(AttributeError, match=r"^'bsonic\.Ref' object has no attribute 'nmae'$"):
        _ = ref.nmae  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(AttributeError, match=r"^'bsonic\.Ref' object has no attribute '_name'$"):
        _ = ref._name  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    assert not hasattr(ref, "__dataclass_fields__")
    with pytest.raises(
        AttributeError, match=r"^'bsonic\.Ref' object has no attribute 'nmae', and a reference is immutable$"
    ):
        ref.nmae = 1  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(AttributeError, match=r"^attribute 'id' of 'bsonic\.Ref' objects is not writable$"):
        ref.id = ObjectId()  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue]
    # Fetched: the value holds it; a fetch that found nothing says so.
    customer = Customer(name="Ada")
    with pytest.raises(AttributeError, match=r"its id and what its fetch found: read ref\.value\.name$"):
        _ = Ref(customer).name  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    missing = Ref(Customer, ObjectId())
    missing._set_value(None)
    with pytest.raises(
        AttributeError, match=r"its fetch found no document of Customer with that id \(ref\.value is None\)$"
    ):
        _ = missing.name  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    # A field that the subclass a fetch found declares, of a reference to its polymorphic base.
    with pytest.raises(AttributeError, match=r"^Ref\[Payment\] has no attribute .last4.: last4 is a field of Card, "):
        _ = Refund(payment=Card(amount=3, last4="4242")).payment.last4  # type: ignore[arg-type,attr-defined]  # pyright: ignore[reportAttributeAccessIssue]


def test_a_reference_to_a_subclass_of_a_polymorphic_model_becomes_one_to_the_field_model() -> None:
    card = Card(amount=3, last4="4242")
    refund = Refund(payment=card)  # type: ignore[arg-type]
    assert refund.payment.model is Payment
    assert refund.payment.value is card
    refund = Refund(payment=Ref(card), card=card)  # type: ignore[arg-type]
    assert refund.payment.model is Payment
    assert refund.card is not None
    assert refund.card.model is Card
    with pytest.raises(ValidationError, match=r"card: expected Ref\[Card\] \(a Card or its id\), got Transfer"):
        Refund(payment=card, card=Transfer())  # type: ignore[arg-type]


def test_references_in_cycles_and_to_their_own_model() -> None:
    root = Category()
    child = Category(parent=root)  # type: ignore[arg-type]
    assert child.parent == Ref(root)
    author = Author()
    book = Book(author=author)  # type: ignore[arg-type]
    author.favorite = book  # type: ignore[assignment]
    assert author.favorite is not None
    assert author.favorite.value is book
    assert schema_of(Author).fields["favorite"].type.name == "Ref[Book] | None"


class Base(bsonic.Model, abstract=True):
    name: Attr[str] = field(default="")


def test_the_class_refuses_what_cannot_be_referenced() -> None:
    with pytest.raises(TypeError, match=r"Bad\.line: Ref\[Line\]: a reference points to a model with a collection"):

        class Bad(bsonic.Model, collection="bad"):
            line: Attr[Ref[Line]]

    with pytest.raises(TypeError, match="Base has no collection"):

        class Holder(bsonic.Model, collection="holders"):
            base: Attr[Ref[Base]]

    with pytest.raises(TypeError, match="the id cannot be a reference"):

        class Profile(bsonic.Model, collection="profiles"):
            id: Attr[Ref[Customer]] = bsonic.id_field()

    with pytest.raises(TypeError, match="Ref takes the model"):

        class Untyped(bsonic.Model, collection="untyped"):
            target: Attr[Ref]  # type: ignore[type-arg]


# ---- conditions --------------------------------------------------------------------------------


def where(condition: bsonic.Condition) -> dict[str, Any]:
    return condition.to_filter()


def updated(*actions: bsonic.UpdateAction) -> dict[str, Any]:
    compiled = compile_update(actions, Order)
    assert isinstance(compiled.update, dict)
    return {key: {path: _plain(value) for path, value in fields.items()} for key, fields in compiled.update.items()}


def test_conditions_take_an_instance_a_reference_or_an_id() -> None:
    ada = Customer()
    expected = {"customer": {"$eq": ada.id}}
    assert where(Order.customer == ada) == expected
    assert where(Order.customer == ada.id) == expected
    assert where(Order.customer == Ref(ada)) == expected
    assert where(Order.customer.is_in([ada, ada.id])) == {"customer": {"$in": [ada.id, ada.id]}}
    assert where(Order.product == "lamp") == {"product": {"$eq": "lamp"}}
    assert where(Order.product == None) == {"product": {"$eq": None}}  # noqa: E711
    assert where(Order.tags.contains(Ref(Tag, 1))) == {"tags": {"$eq": 1}}
    assert where(Order.tags.contains(1)) == {"tags": {"$eq": 1}}  # type: ignore[arg-type]
    assert where(Order.lines.elem_match(lambda line: line.product == "lamp")) == {
        "lines": {"$elemMatch": {"product": {"$eq": "lamp"}}}
    }
    card = Card()
    assert where(Refund.payment == card) == {"payment": {"$eq": card.id}}


def test_conditions_refuse_another_model_or_another_id_type_when_built() -> None:
    with pytest.raises(ValidationError, match=r"Order\.customer: expected Ref\[Customer\] \(a Customer or its id\)"):
        Order.customer == Product(sku="lamp")  # type: ignore[operator]  # noqa: B015
    with pytest.raises(ValidationError, match=r"expected Ref\[Customer\]: a Customer, or its id \(ObjectId\), got int"):
        Order.customer == 12  # noqa: B015
    with pytest.raises(ValidationError, match="got a reference to Tag"):
        Order.product.is_in([Ref(Tag, 1)])  # type: ignore[list-item]
    with pytest.raises(ValidationError, match=r"expected Ref\[Tag\]: a Tag, or its id \(int\)"):
        Order.tags.contains("one")  # type: ignore[arg-type]


def test_updates_set_references_as_ids() -> None:
    ada = Customer()
    assert updated(Order.customer.set(ada)) == {"$set": {"customer": ada.id}}  # type: ignore[call-overload]
    assert updated(Order.tags.append([Ref(Tag, 4), 5])) == {"$push": {"tags": {"$each": [4, 5]}}}  # type: ignore[list-item]


def test_the_dict_level_api_stores_a_reference_as_its_id() -> None:
    oid = ObjectId()
    assert _core.decode(_core.encode({"customer": Ref(Customer, oid)})) == {"customer": oid}


# ---- fetching ----------------------------------------------------------------------------------


async def test_fetch_reads_through_the_repository_that_read_the_instance(client: bsonic.Client) -> None:
    ada = await Customer.create(client, name="Ada")
    order = await Order.create(client, customer=ada.id)
    assert not order.customer.fetched
    read = await Order.get(client, order.id)
    assert read is not None
    assert read.customer._source is client.model(Order)
    found = await read.customer.fetch()
    assert found == ada
    assert read.customer.value == ada
    await ada.delete()
    assert await read.customer.fetch() is None  # a dangling reference reads as None
    assert read.customer.fetched
    assert read.customer.value is None


async def test_fetch_takes_a_client_else_the_current_one(client: bsonic.Client) -> None:
    ada = await Customer.create(client, name="Ada")
    ref = Ref(Customer, ada.id)
    with pytest.raises(TypeError, match=r"Ref.fetch\(\) needs a client: pass one"):
        await ref.fetch()
    assert await ref.fetch(client) == ada
    with bsonic.use(client):
        assert await Ref(Customer, ada.id).fetch() == ada
    with pytest.raises(TypeError, match=r"Ref.fetch\(\) takes a bsonic.Client"):
        await ref.fetch("client")  # type: ignore[arg-type]
    async with memory_client() as other:
        with bsonic.use(other):
            assert await Ref(ada).fetch() == ada  # built from a bound instance: its repository
            assert await Ref(Customer, ada.id).fetch() is None  # the current client's deployment


async def test_fetch_of_a_polymorphic_target_reads_the_subclass(client: bsonic.Client) -> None:
    card = await client.model(Card).create(Card(amount=3, last4="4242"))
    transfer = await client.model(Transfer).create(Transfer(amount=4))
    refund = await client.model(Refund).create(Refund(payment=card.id, card=transfer.id))
    read = await client.model(Refund).get(refund.id)
    assert read is not None
    assert await read.payment.fetch() == card
    assert read.card is not None
    assert await read.card.fetch() is None  # a Card reference to a transfer: no card has the id


async def test_fetch_refs_reads_once_per_model(client: bsonic.Client) -> None:
    customers = [await Customer.create(client, name=name) for name in ("Ada", "Bob")]
    for number in range(3):
        await Tag.create(client, id=number)
    await Product.create(client, sku="lamp")
    for index in range(6):
        await Order.create(  # type: ignore[call-overload]
            client, customer=customers[index % 2].id, product="lamp" if index else "gone", tags=[index % 3, 9]
        )
    orders = await Order.find(client).sort(Order.id).all()
    with bsonic.collect() as calls:
        found = await bsonic.fetch_refs(orders, Order.customer)
    assert [record.command for record in calls.records] == ["find"]
    assert found == {Ref(customer): customer for customer in customers}
    assert [order.customer.value for order in orders] == [customers[index % 2] for index in range(6)]
    with bsonic.collect() as calls:
        tags = await bsonic.fetch_refs(orders, Order.tags)
    assert len(calls.records) == 1
    assert sorted(ref.id for ref in tags) == [0, 1, 2]
    assert [[tag.value.id if tag.value else None for tag in order.tags] for order in orders[:2]] == [
        [0, None],
        [1, None],
    ]
    products = await bsonic.fetch_refs(orders, Order.product)
    assert list(products) == [Ref(Product, "lamp")]
    assert orders[0].product is not None
    assert orders[0].product.value is None  # dangling
    mixed = await bsonic.fetch_refs([orders[0].customer, None, Ref(Tag, 1), Ref(Tag, 1)])
    assert mixed == {orders[0].customer: customers[0], Ref(Tag, 1): Tag(id=1)}
    with bsonic.collect() as calls:
        assert await bsonic.fetch_refs([]) == {}
    assert not calls.records


async def test_fetch_refs_takes_paths_through_embedded_documents(client: bsonic.Client) -> None:
    lamp = await Product.create(client, sku="lamp")
    order = await Order.create(  # type: ignore[call-overload]
        client, customer=ObjectId(), lines=[Line(product=Ref(lamp)), Line(product=Ref(Product, "gone"))]
    )
    with bsonic.collect() as calls:
        found = await bsonic.fetch_refs([order], Order.lines.product)
    assert len(calls.records) == 1
    assert found == {Ref(lamp): lamp}
    assert [line.product.value for line in order.lines] == [lamp, None]


async def test_fetch_refs_refuses_misuse_before_any_io(client: bsonic.Client) -> None:
    orders = [Order(customer=ObjectId())]  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="holds int, not references"):
        await bsonic.fetch_refs([Tag(id=1)], Tag.id)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="takes instances of Order, got Tag"):
        await bsonic.fetch_refs([Tag(id=1)], Order.customer)
    with pytest.raises(TypeError, match=r"takes a path of references of Order.*names elements"):
        await bsonic.fetch_refs(orders, Order.lines.each().product)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="takes references"):
        await bsonic.fetch_refs([ObjectId()])  # type: ignore[list-item]
    with pytest.raises(TypeError, match=r"fetch_refs\(\) needs a client"):
        await bsonic.fetch_refs(orders, Order.customer)
    assert await bsonic.fetch_refs(orders, Order.customer, client=client) == {}


def test_the_garbage_collector_frees_cycles_through_references() -> None:
    assert gc.is_tracked(Ref(Customer, ObjectId()))
    gc.collect()
    author = Author()
    book = Book(author=author)  # type: ignore[arg-type]
    author.favorite = book  # type: ignore[assignment]  # a cycle through what two references fetched
    del author, book
    assert gc.collect() > 0


# ---- lookups -----------------------------------------------------------------------------------


def test_lookup_of_a_reference_path_joins_its_target_by_id(client: bsonic.Client) -> None:
    orders = client.model(Order).aggregate()

    def lookup(path: Any) -> dict[str, Any]:
        (stage,) = orders.lookup(path, into="found").to_pipeline()
        return stage["$lookup"]

    assert lookup(Order.customer) == {
        "from": "customers",
        "localField": "customer",
        "foreignField": "_id",
        "as": "found",
    }
    assert lookup(Order.product)["from"] == "products"  # an optional reference; the id is Product.sku
    assert lookup(Order.tags)["localField"] == "tags"  # a list: each reference's document, once
    assert lookup(Order.lines.product)["localField"] == "lines.product"
    joined = orders.lookup(Order.customer, into="customer")
    assert (
        joined.to_pipeline()
        == orders.lookup(Customer, local=Order.customer, foreign=Customer.id, into="customer").to_pipeline()
    )
    # The target's paths name the documents it added.
    assert joined.match(Customer.name == "Ada").to_pipeline()[-1] == {"$match": {"customer.name": {"$eq": "Ada"}}}
    assert orders.lookup(Order.product, into="p").unwind(F("p")).group(Product.name).to_pipeline()[-1] == {
        "$group": {"_id": "$p.name"}
    }
    # A reference to a subclass of a polymorphic model finds its own entities only.
    assert client.model(Refund).aggregate().lookup(Refund.card, into="card").to_pipeline()[1] == {
        "$set": {
            "card": {
                "$filter": {"input": "$card", "as": "found", "cond": {"$in": ["$$found._type", {"$literal": ["card"]}]}}
            }
        }
    }


def test_lookup_of_a_reference_path_refuses_misuse(client: bsonic.Client) -> None:
    orders = client.model(Order).aggregate()
    with pytest.raises(TypeError, match=re.escape("lookup(): Order.id holds ObjectId, not references")):
        orders.lookup(Order.id, into="x")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="leave out local= and foreign="):
        orders.lookup(Order.customer, local=Order.customer, foreign=Customer.id, into="x")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=re.escape("or a path of references (lookup(Order.customer, into=...))")):
        orders.lookup(Customer, into="x")  # type: ignore[call-overload]

    class Remote(bsonic.Model, collection="remote", database="elsewhere"):
        pass

    class Link(bsonic.Model, collection="links"):
        remote: Attr[Ref[Remote]]

    with pytest.raises(TypeError, match="stored in the database 'elsewhere'"):
        client.model(Link).aggregate().lookup(Link.remote, into="remote")


# ---- pydantic models ---------------------------------------------------------------------------


pydantic = pytest.importorskip("pydantic")


class Person(bsonic.PydanticModel, collection="people"):
    name: str = ""


class Shelf(bsonic.PydanticModel, collection="shelves"):
    code: Annotated[str, bsonic.Id(), pydantic.Field(min_length=2)]


class Loan(bsonic.PydanticModel, collection="loans"):
    person: Ref[Person]
    shelf: Ref[Shelf] | None = None
    tags: list[Ref[Tag]] = pydantic.Field(default_factory=list)
    parent: Ref[Loan] | None = None


def test_pydantic_models_build_references_and_dump_the_id() -> None:
    ada = Person(name="Ada")
    loan = Loan(person=ada, shelf="A1", tags=[1])
    assert loan.person.value is ada
    assert loan.shelf == Ref(Shelf, "A1")
    assert loan.model_dump(exclude={"id"}) == {"person": ada.id, "shelf": "A1", "tags": [1], "parent": None}
    dumped = json.loads(loan.model_dump_json())
    assert dumped["person"] == str(ada.id)
    again = Loan.model_validate_json(loan.model_dump_json())
    assert again.person == loan.person
    assert again.tags == [Ref(Tag, 1)]
    assert Loan.model_validate(loan.model_dump()).person == loan.person
    with pytest.raises(pydantic.ValidationError, match=r"expected Ref\[Person\] \(a Person or its id\), got Tag"):
        Loan(person=Tag(id=1))
    stored = loan.to_document()
    assert stored["person"] == ada.id
    assert Loan.from_document(stored).person == loan.person


def test_a_document_in_place_of_an_id_is_refused_and_says_to_take_its_id() -> None:
    ada = Person(name="Ada")
    nested = {"_id": ada.id, "name": "Ada"}  # as an old export embedded the referenced document
    with pytest.raises(pydantic.ValidationError, match=r"never read .*take its id first \(document\['_id'\]\)"):
        Loan(person=nested)
    with pytest.raises(pydantic.ValidationError, match="take its id first"):
        Loan.model_validate({"person": nested})
    with pytest.raises(pydantic.ValidationError, match="Input should be a valid string"):
        Loan.model_validate_json(f'{{"person": {{"id": "{ada.id}", "name": "Ada"}}}}')
    assert Loan.model_validate({"person": nested["_id"]}).person == Ref(ada)


def test_the_json_schema_of_a_reference_is_the_target_id() -> None:
    properties = Loan.model_json_schema()["properties"]
    assert properties["person"]["type"] == "string"
    assert properties["person"]["pattern"] == "^[0-9a-fA-F]{24}$"
    assert properties["tags"]["items"] == {"type": "integer"}
    assert properties["shelf"]["anyOf"][0] == {"minLength": 2, "type": "string"}
    serialization = Loan.model_json_schema(mode="serialization")["properties"]
    assert serialization["person"] == {"title": "Person", "type": "string"}


class Folder(bsonic.PydanticModel, collection="folders"):
    name: str = ""
    parent: Ref[Folder] | None = None
    children: list[Ref[Folder]] = pydantic.Field(default_factory=list)


def test_a_pydantic_model_that_refers_to_its_own_model_dumps_the_ids_as_json() -> None:
    # Its references' schemas name the class while pydantic builds it, which must not build it again.
    root = Folder(name="root")
    child = Folder(name="child", parent=root, children=[root])
    dumped = json.loads(child.model_dump_json())
    assert dumped["parent"] == str(root.id)
    assert dumped["children"] == [str(root.id)]
    assert Folder.model_validate_json(child.model_dump_json()).parent == Ref(root)
    properties = Folder.model_json_schema()["properties"]
    assert properties["parent"]["anyOf"][0] == {"pattern": "^[0-9a-fA-F]{24}$", "type": "string"}


async def test_pydantic_references_read_and_fetch(client: bsonic.Client) -> None:
    ada = await Person.create(client, name="Ada")
    loan = await Loan.create(client, person=ada)
    read = await Loan.get(client, loan.id)
    assert read is not None
    assert type(read.person) is Ref
    assert await read.person.fetch() == ada
    assert await client.model(Loan).find(Loan.person == ada).count() == 1


# ---- a write refuses a reference to an instance that was never written ------------------------------

NEVER = r"refers to an instance of Customer that was never written: create\(\) it first"


class Wrapped(bsonic.Document):
    owner: Attr[Ref[Customer]]


class House(bsonic.Model, collection="houses"):
    owner: Attr[Ref[Customer]]
    previous: Attr[Ref[Customer] | None] = field(default=None)
    guests: Attr[list[Ref[Customer]]] = field(default_factory=list)
    wrapped: Attr[Wrapped | None] = field(default=None)
    note: Attr[str] = field(default="")


class PHouse(bsonic.PydanticModel, collection="phouses"):
    owner: Ref[Customer]


async def test_create_refuses_a_reference_to_an_instance_that_was_never_written(client: bsonic.Client) -> None:
    repository = client.model(House)
    with pytest.raises(ValidationError, match=NEVER) as caught:
        await repository.create(House(owner=Customer(name="new")))  # type: ignore[arg-type]
    assert [error.path for error in caught.value.errors] == ["owner"]
    assert await House.find(client).count() == 0
    # Nested in an optional, a list, an embedded document: the message says where.
    with pytest.raises(ValidationError, match=NEVER) as caught:
        await House.create(client, owner=Ref(Customer, ObjectId()), previous=Customer(name="x"))  # type: ignore[arg-type]
    assert [error.path for error in caught.value.errors] == ["previous"]
    with pytest.raises(ValidationError, match=NEVER) as caught:
        await House.create(client, owner=Ref(Customer, ObjectId()), guests=[Customer(name="x")])  # type: ignore[list-item]
    assert [error.path for error in caught.value.errors] == ["guests[0]"]
    with pytest.raises(ValidationError, match=NEVER) as caught:
        await House.create(client, owner=Ref(Customer, ObjectId()), wrapped=Wrapped(owner=Customer(name="x")))  # type: ignore[arg-type]
    assert [error.path for error in caught.value.errors] == ["wrapped.owner"]
    assert await House.find(client).count() == 0


async def test_put_save_and_update_refuse_it_too(client: bsonic.Client) -> None:
    repository = client.model(House)
    fresh = Customer(name="new")
    with pytest.raises(ValidationError, match=NEVER):
        await repository.put(House(owner=fresh))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=NEVER):
        await repository.save(House(owner=fresh))  # type: ignore[arg-type]
    house = await House.create(client, owner=Ref(await Customer.create(client, name="Ada")))
    house.owner = Ref(fresh)  # type: ignore[assignment]
    with pytest.raises(ValidationError, match=NEVER):
        await house.save()
    with pytest.raises(ValidationError, match=NEVER):
        await repository.update(house.id, House.owner.set(Ref(fresh)))
    with pytest.raises(ValidationError, match=NEVER):
        await repository.update(house.id, House.guests.append([Ref(fresh)]))
    with pytest.raises(ValidationError, match=NEVER):
        await repository.update(house.id, House.guests.push(fresh))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=NEVER):
        await repository.update_many(House.note == "", House.owner.set(Ref(fresh)))
    assert await House.find(client).count() == 1
    assert (await House.get(client, house.id)).owner.model is Customer  # type: ignore[union-attr]


async def test_references_that_were_written_or_are_ids_are_not_refused(client: bsonic.Client) -> None:
    ada = await Customer.create(client, name="Ada")
    house = await House.create(client, owner=Ref(ada), guests=[Ref(Customer, ObjectId())])
    read = await House.get(client, house.id)
    assert read is not None
    assert read.owner == Ref(ada)
    read.note = "changed"
    await read.save()
    read_customer = await Customer.get(client, ada.id)
    assert read_customer is not None
    await House.create(client, owner=Ref(read_customer))
    # Fetched through an id, and a reference that points at an instance that a read built.
    ref = Ref(Customer, ada.id)
    assert await ref.fetch(client) is not None
    await House.create(client, owner=ref)
    await client.model(House).put(House(owner=Ref(ada)))  # type: ignore[arg-type]


async def test_a_reference_to_an_instance_written_in_a_batch_or_a_transaction_is_not_refused(
    client: bsonic.Client,
) -> None:
    for first in (True, False):  # the referenced instance queued before or after the one that refers to it
        ada = Customer(name="Ada")
        house = House(owner=Ref(ada))  # type: ignore[arg-type]
        async with client.batch_writer() as batch:
            if first:
                batch.create(ada)
            batch.create(house)
            if not first:
                batch.create(ada)
        assert await Customer.get(client, ada.id) is not None
        assert (await House.get(client, house.id)) is not None
    # Not when it is not in the batch.
    batch = client.batch_writer()
    batch.create(House(owner=Ref(Customer(name="never"))))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=NEVER):
        await batch.flush()
    assert len(batch) == 0  # the write that could not be prepared is dropped, as for any
    async with client.transaction() as tx:
        grace = Customer(name="Grace")
        tx.create(grace).create(House(owner=Ref(grace)))  # type: ignore[arg-type]
    assert await House.find(client, House.owner == grace.id).count() == 1  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=NEVER):
        async with client.transaction() as tx:
            tx.create(House(owner=Ref(Customer(name="never"))))  # type: ignore[arg-type]


async def test_pydantic_models_refuse_it_too(client: bsonic.Client) -> None:
    with pytest.raises(ValidationError, match=NEVER):
        await PHouse.create(client, owner=Customer(name="new"))
    ada = await Customer.create(client, name="Ada")
    assert (await PHouse.create(client, owner=ada)).owner.id == ada.id


async def test_updates_of_a_batch_or_a_transaction_see_the_instances_it_writes(client: bsonic.Client) -> None:
    house = await House.create(client, owner=Ref(await Customer.create(client, name="Ada")))
    ada = Customer(name="new")
    async with client.batch_writer() as batch:
        batch.update(house, House.owner.set(Ref(ada)))  # type: ignore[arg-type]
        batch.create(ada)
    assert (await House.get(client, house.id)).owner.id == ada.id  # type: ignore[union-attr]
    batch = client.batch_writer()
    batch.update(house, House.owner.set(Ref(Customer(name="never"))))  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match=NEVER):
        await batch.flush()
    grace = Customer(name="Grace")
    async with client.transaction() as tx:
        tx.create(grace).update(house, House.guests.append([Ref(grace)]))
    with pytest.raises(ValidationError, match=NEVER):
        await client.transaction().update(house, House.guests.append([Ref(Customer(name="x"))])).commit()


async def test_a_document_read_or_built_from_a_stored_document_is_written(client: bsonic.Client) -> None:
    ada = await Customer.create(client, name="Ada")
    stored = Customer.from_document({"_id": ada.id, "name": "Ada"})
    await House.create(client, owner=Ref(stored))


class Party(bsonic.Model, collection="parties"):
    guests: Attr[set[Ref[Customer]]] = field(default_factory=set)


async def test_add_to_a_set_of_references_and_instances_written_since_the_action_was_built(
    client: bsonic.Client,
) -> None:
    party = await Party.create(client)
    fresh = Customer(name="x")
    with pytest.raises(ValidationError, match=NEVER):
        await client.model(Party).update(party.id, Party.guests.add([Ref(fresh)]))
    # An instance written after the action was built, but before it is sent, is written.
    house = await House.create(client, owner=Ref(await Customer.create(client, name="Ada")))
    later = Customer(name="later")
    action = House.owner.set(Ref(later))  # type: ignore[arg-type]
    await Customer.create(client, name="later")  # another instance: later is still unwritten
    with pytest.raises(ValidationError, match=NEVER):
        await client.model(House).update_many(House.note == "", action)
    await client.model(Customer).create(later)
    assert (await client.model(House).update_many(House.note == "", action)).matched_count == 1
    assert (await House.get(client, house.id)).owner.id == later.id  # type: ignore[union-attr]
    await client.model(House).find_one_and_update(House.note == "", House.owner.set(Ref(later)))  # type: ignore[arg-type]
    other = Customer(name="other")
    action = House.owner.set(Ref(other))  # type: ignore[arg-type]
    await client.model(Customer).create(other)
    await client.model(House).find_one_and_update(House.note == "", action)


class Crowd(bsonic.Model, collection="crowds"):
    members: Attr[list[Ref[Customer]]] = field(default_factory=list)


async def test_add_to_set_of_references_refuses_instances_never_written(client: bsonic.Client) -> None:
    crowd = await Crowd.create(client)
    ada = await Customer.create(client, name="Ada")
    await client.model(Crowd).update(crowd.id, Crowd.members.add_to_set([Ref(ada), Ref(ada)]))
    assert (await Crowd.get(client, crowd.id)).members == [Ref(ada)]  # type: ignore[union-attr]
    with pytest.raises(ValidationError, match=NEVER):
        await client.model(Crowd).update(crowd.id, Crowd.members.add_to_set([Ref(Customer(name="x"))]))


def test_a_reference_takes_the_model_of_its_collection_not_another_that_shares_its_shape() -> None:
    class Shape(bsonic.Model, abstract=True):
        label: Attr[str]

    class Current(Shape, collection="ref_shape_current"):
        pass

    class Archive(Shape, collection="ref_shape_archive"):
        pass

    class Holder(bsonic.Model, collection="ref_shape_holders"):
        target: Attr[Ref[Current]]

    current = Current(label="a")
    assert Holder(target=current).target == Ref(current)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]
    with pytest.raises(bsonic.ValidationError, match=r"expected Ref\[Current\] \(a Current or its id\), got Archive"):
        Holder(target=Archive(label="a"))  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]


# ---- ref.id and ref.key (#317) ------------------------------------------------------------------


class Account(bsonic.Model, collection="ref_accounts"):
    pk: Attr[ObjectId] = bsonic.id_field(default_factory=ObjectId)
    id: Attr[str]  # the application's own id, not the _id


class Holding(bsonic.Model, collection="ref_holdings"):
    account: Attr[Ref[Account]]
    accounts: Attr[list[Ref[Account]]] = field(default_factory=list)


class PAccount(bsonic.PydanticModel, collection="ref_paccounts"):
    pk: Annotated[ObjectId, bsonic.Id()] = pydantic.Field(default_factory=ObjectId)
    id: str


class PHolding(bsonic.PydanticModel, collection="ref_pholdings"):
    account: Ref[PAccount]


AMBIGUOUS = (
    r"Ref\[{name}\]\.id: {name} keeps its _id in the field pk and has a field named id, which a reference does not "
    r"hold: read ref\.key for the stored _id \({name}\.pk\), or ref\.value\.id for the field id"
)


async def test_ref_id_refuses_a_target_whose_id_has_another_name_and_that_has_a_field_named_id(
    client: bsonic.Client,
) -> None:
    account = await Account.create(client, id="acc-7f3k")
    holding = await Holding.create(client, account=Ref(account), accounts=[Ref(account)])
    with pytest.raises(AttributeError, match=AMBIGUOUS.format(name="Account")):
        _ = holding.account.id
    assert holding.account.key == account.pk  # the stored _id
    read = await Holding.get_or_raise(client, holding.id)
    with pytest.raises(AttributeError, match=AMBIGUOUS.format(name="Account")):
        _ = read.account.id
    assert read.account.key == account.pk
    # bsonic's own reads of the _id never meet the refusal.
    assert repr(read.account) == f"Ref(Account, {account.pk!r})"
    assert read.account == Ref(Account, account.pk)
    fetched = await read.account.fetch()
    assert fetched is not None
    assert fetched.id == "acc-7f3k"
    assert read.account.value is not None
    assert read.account.value.id == "acc-7f3k"
    again = await Holding.get_or_raise(client, holding.id)
    assert await bsonic.fetch_refs([again], Holding.accounts) == {Ref(account): account}
    joined = await Holding.find(client).join(Holding.account).all()
    assert joined[0].account.value == account
    assert await Holding.find(client, Holding.account == account).count() == 1
    assert copy.deepcopy(read.account).key == account.pk
    assert pickle.loads(pickle.dumps(read.account)) == read.account
    assert read.to_document()["account"] == account.pk


async def test_ref_id_refuses_it_for_pydantic_targets_too(client: bsonic.Client) -> None:
    account = await PAccount.create(client, id="acc-1")
    holding = await PHolding.create(client, account=account)
    with pytest.raises(AttributeError, match=AMBIGUOUS.format(name="PAccount")):
        _ = holding.account.id
    assert holding.account.key == account.pk
    assert json.loads(holding.model_dump_json())["account"] == str(account.pk)
    assert holding.model_dump()["account"] == account.pk
    read = await PHolding.get_or_raise(client, holding.id)
    assert await read.account.fetch() == account


def test_ref_id_and_key_are_the_id_of_every_other_target() -> None:
    ada = Customer(name="Ada")
    assert Ref(ada).id == Ref(ada).key == ada.id
    product = Product(sku="abc")
    assert Ref(product).id == Ref(product).key == "abc"  # an id of another name, and no field named id
    assert Ref(Tag, 3).id == Ref(Tag, 3).key == 3


# ---- unsaved_refs: changes of fetched references left unsaved ------------------------------------


async def test_unsaved_refs_refuses_a_write_that_leaves_a_fetched_reference_changed() -> None:
    async with memory_client(unsaved_refs="raise") as strict:
        ada = await Customer.create(strict, name="Ada")
        pen = await Product.create(strict, sku="pen", name="Pen")
        order = await Order.create(strict, customer=Ref(ada), lines=[Line(product=Ref(pen))])
        found = await Order.find(strict).fetch(Order.customer, Order.lines.product).one()
        customer = found.customer.value
        assert customer is not None
        customer.name = "Ada L."
        found.tags = [Ref(Tag, 1)]
        with pytest.raises(ValidationError, match=r"customer: .*Customer.*unsaved changes \(name\): save it first"):
            await found.save()
        product = found.lines[0].product.value
        assert product is not None
        await customer.save()
        product.name = "Ink pen"
        with pytest.raises(ValidationError, match=r"lines\[0\]\.product: "):
            await strict.model(Order).put(found)
        async with strict.transaction() as tx:  # saved in the same transaction: no refusal
            tx.save(product)
            tx.save(found)
        assert (await strict.model(Product).get_or_raise("pen")).name == "Ink pen"
        await found.save()  # nothing changed: nothing refused
        # A referenced instance deleted since: nothing to save, nothing refused.
        await product.delete()
        found.tags = [Ref(Tag, 7)]
        await found.save()
        assert order.id == found.id
    async with memory_client(unsaved_refs="warn") as lenient:
        ada = await Customer.create(lenient, name="Ada")
        found_order = await Order.create(lenient, customer=Ref(ada))
        await found_order.customer.fetch()
        assert found_order.customer.value is not None
        found_order.customer.value.name = "Ada L."
        found_order.tags = [Ref(Tag, 2)]
        with pytest.warns(bsonic.UnsavedRefWarning, match=r"Order\.customer .*unsaved changes \(name\)") as warned:
            await found_order.save()
        assert warned[0].filename == __file__  # where the application saved, not inside bsonic
        found_order.labels = {"ada@example": found_order.customer}  # a key that may be personal data
        found_order.customer.value.name = "Ada M."
        with pytest.warns(bsonic.UnsavedRefWarning) as warned:
            await found_order.save()
        assert "Order.labels[…] refers to" in str(warned[-1].message)
        assert "ada@example" not in str(warned[-1].message)
        assert (await lenient.model(Order).get_or_raise(found_order.id)).tags == [Ref(Tag, 2)]
    async with memory_client() as default:  # off: as before
        ada = await Customer.create(default, name="Ada")
        plain = await Order.create(default, customer=Ref(ada))
        await plain.customer.fetch()
        assert plain.customer.value is not None
        plain.customer.value.name = "changed"
        plain.tags = [Ref(Tag, 3)]
        await plain.save()


async def test_unsaved_refs_in_a_session_transaction_counts_what_was_saved_before() -> None:
    # A session's transaction sends each write as it is made: when the order is saved, bsonic cannot know
    # that the customer will be saved after it. The refusal says what works: the customer first, or both
    # in client.transaction() (or a batch), which counts the writes it holds whatever their order.
    async with memory_client(unsaved_refs="raise") as strict:
        ada = await Customer.create(strict, name="Ada")
        order = await Order.create(strict, customer=Ref(ada))
        await order.customer.fetch()
        held = order.customer.value
        assert held is not None
        customer: Customer = held  # (narrowed in the functions below too)
        customer.name = "Ada L."
        order.tags = [Ref(Tag, 1)]
        advice = (
            r"customer: refers to an instance of Customer with unsaved changes \(name\): save it first \(in the same "
            r"transaction when they must change together\), or both in client\.transaction\(\) or a batch; saving "
            r"this document writes it alone"
        )
        async with strict.start_session() as session:
            await session.start_transaction()
            with pytest.raises(ValidationError, match=advice):
                await order.save(session)
            await customer.save(session)  # first: then the order's save is not refused
            await order.save(session)
            await session.commit_transaction()
        assert (await strict.model(Customer).get_or_raise(ada.id)).name == "Ada L."

        customer.name = "Ada M."
        order.tags = [Ref(Tag, 2)]

        async def wrong_order(session: bsonic.Session) -> None:
            await order.save(session)
            await customer.save(session)

        with pytest.raises(ValidationError, match=advice):
            await strict.run_transaction(wrong_order)

        async def right_order(session: bsonic.Session) -> None:
            await customer.save(session)
            await order.save(session)

        await strict.run_transaction(right_order)
        assert (await strict.model(Customer).get_or_raise(ada.id)).name == "Ada M."
        assert (await strict.model(Order).get_or_raise(order.id)).tags == [Ref(Tag, 2)]

        customer.name = "Ada N."
        order.tags = [Ref(Tag, 3)]
        async with strict.transaction() as tx:  # any order: the transaction counts what it holds
            tx.save(order)
            tx.save(customer)
        assert (await strict.model(Customer).get_or_raise(ada.id)).name == "Ada N."


async def _changed_member(client: bsonic.Client) -> tuple[Ticket, Member]:
    """A ticket whose fetched member has an unsaved change of its name."""
    member = await Member.create(client, name="Ada")
    ticket = await Ticket.create(client, member=Ref(member))
    await ticket.member.fetch()
    held = ticket.member.value
    assert held is not None
    held.name = "Ada L."
    return ticket, held


async def test_unsaved_refs_counts_only_a_write_that_stores_the_referenced_instance() -> None:
    # A transaction or a batch counted any write of the referenced instance as saving it: a delete did
    # not store the changes, and let the holder's write through. (An update of an instance with unsaved
    # changes is refused on its own; now the holder's write ahead of it is refused first.)
    unsaved = r"member: refers to an instance of Member with unsaved changes \(name\)"
    async with memory_client(unsaved_refs="raise") as strict:
        ticket, member = await _changed_member(strict)
        ticket.note = "changed"

        async def in_transaction(also: Callable[[bsonic.Transaction], object]) -> None:
            async with strict.transaction() as tx:
                tx.save(ticket)
                also(tx)

        with pytest.raises(ValidationError, match=unsaved):
            await in_transaction(lambda tx: tx.update(member, Member.visits.increment()))
        with pytest.raises(ValidationError, match=unsaved):
            await in_transaction(lambda tx: tx.delete(member))
        batch = strict.batch_writer()
        batch.put(ticket)
        batch.update(member, Member.visits.increment())
        with pytest.raises(ValidationError, match=unsaved):
            await batch.flush()
        batch = strict.batch_writer()
        batch.save(ticket)
        batch.delete(member)
        with pytest.raises(ValidationError, match=unsaved):
            await batch.flush()
        assert (await strict.model(Member).get_or_raise(member.id)).visits == 0  # nothing was sent
        # A write that stores the instance counts, in either order.
        batch = strict.batch_writer()
        batch.save(ticket)
        batch.save(member)
        await batch.flush()
        assert (await strict.model(Member).get_or_raise(member.id)).name == "Ada L."


async def test_unsaved_refs_checks_the_writes_that_store_an_instance_not_updates() -> None:
    # update() writes its actions' values, not the instance: as a cascading ODM's update never saved
    # what the document refers to, it is not checked (create(), put() and save() are).
    async with memory_client(unsaved_refs="raise") as strict:
        ticket, member = await _changed_member(strict)
        await ticket.update(Ticket.note.set("updated"))
        await strict.model(Ticket).update(ticket.id, Ticket.member.set(Ref(member)))
        async with strict.transaction() as tx:
            tx.update(ticket, Ticket.note.set("in a transaction"))
        assert (await strict.model(Member).get_or_raise(member.id)).name == "Ada"
        await ticket.refresh()  # read again after the update by id: its reference is not fetched
        await ticket.member.fetch()
        assert ticket.member.value is not None
        ticket.member.value.name = "Ada M."
        ticket.note = "saved"
        with pytest.raises(ValidationError, match=r"member: .*unsaved changes \(name\)"):
            await ticket.save()


@pytest.mark.parametrize("how", ["raise", "warn"])
async def test_unsaved_refs_does_not_refuse_a_write_of_an_instance_that_refers_to_itself(how: str) -> None:
    async with memory_client(unsaved_refs=how) as checked:  # type: ignore[arg-type]
        with warnings.catch_warnings():
            warnings.simplefilter("error", bsonic.UnsavedRefWarning)
            # Never written: the create that stores it writes what it refers to.
            node = Node(name="a")
            node.parent = Ref(node)
            node.links = [Ref(node)]
            node.edges = [Edge(to=Ref(node))]
            await checked.model(Node).create(node)
            stored = await checked.model(Node).get_or_raise(node.id)
            assert stored.parent == Ref(node)
            assert stored.links == [Ref(node)]
            assert stored.edges[0].to == Ref(node)
            fresh = Node(name="b")
            fresh.parent = Ref(fresh)
            await checked.model(Node).put(fresh)
            # Changed since it was written: its own save() stores those changes.
            node.name = "a2"
            await node.save()
            node.name = "a3"
            await checked.model(Node).put(node)
            found = await Node.find(checked, Node.id == node.id).fetch(Node.parent, Node.links, Node.edges.to).one()
            assert found.parent is not None
            fetched = found.parent.value
            assert fetched is not None
            assert fetched is not found
            found.name = "a4"
            fetched.name = "a5"
            async with checked.transaction() as tx:
                tx.save(fetched)
                tx.save(found)
            node.name = "a6"
            async with checked.transaction() as tx:
                tx.save(node)
            node.name = "a7"
            async with checked.batch_writer() as batch:
                batch.save(node)
            assert (await checked.model(Node).get_or_raise(node.id)).name == "a7"
        # A reference to another instance of the same document with unsaved changes is still reported.
        found = await Node.find(checked, Node.id == node.id).fetch(Node.parent).one()
        assert found.parent is not None
        assert found.parent.value is not None
        found.parent.value.name = "other"
        found.name = "a8"
        if how == "raise":
            with pytest.raises(ValidationError, match=r"parent: .*Node.*unsaved changes \(name\)"):
                await found.save()
        else:
            with pytest.warns(bsonic.UnsavedRefWarning, match=r"Node\.parent .*unsaved changes \(name\)"):
                await found.save()


class _Asked:
    """The ids of what a batch writes, counting the questions (a batch builds its set on the first)."""

    def __init__(self, *instances: object) -> None:
        self.ids = {id(instance) for instance in instances}
        self.asked = 0

    def __contains__(self, key: object) -> bool:
        self.asked += 1
        return key in self.ids


async def test_written_references_never_ask_what_the_batch_writes() -> None:
    # A reference to a stored instance is written whatever the batch holds: asking built the batch's set
    # of ids, and cost each document of a batch_create() a lookup.
    from bsonic.refs import check_written

    async with memory_client() as client:
        stored = await client.model(Customer).create(Customer(name="ada"))
        schema = schema_of(Order)
        queued = _Asked()
        check_written(Order(customer=Ref(stored), lines=[]), schema, queued)
        assert queued.asked == 0
        # A reference to an instance never written still counts the batch's, and is refused without it.
        fresh = Customer(name="new")
        queued = _Asked(fresh)
        check_written(Order(customer=Ref(fresh)), schema, queued)
        assert queued.asked == 1
        with pytest.raises(ValidationError, match="never written"):
            check_written(Order(customer=Ref(fresh)), schema, _Asked())
        # With unsaved_refs, a stored instance with changes asks whether the batch saves it.
        stored.name = "changed"
        queued = _Asked(stored)
        check_written(Order(customer=Ref(stored)), schema, queued, "raise")
        assert queued.asked == 1
        with pytest.raises(ValidationError, match="unsaved changes"):
            check_written(Order(customer=Ref(stored)), schema, _Asked(), "raise")


def test_unsaved_refs_takes_raise_warn_or_none() -> None:
    with pytest.raises(ValueError, match=r"unsaved_refs must be 'raise', 'warn' or None, got 'yes'"):
        bsonic.Client(unsaved_refs="yes")  # type: ignore[arg-type]
    assert bsonic.Client().unsaved_refs is None
    assert bsonic.Client(unsaved_refs="warn").unsaved_refs == "warn"
