"""What type checkers infer for references between models (``bsonic.Ref``, ``bsonic.fetch_refs``)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, assert_type

import bsonic
from bsonic import Attr, ObjectId, field


class Region(bsonic.Model, collection="regions"):
    name: Attr[str] = field(default="")


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str] = field(default="")
    region: Attr[bsonic.Ref[Region] | None] = field(default=None)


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
    assert_type(order.customer.key, Any)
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


async def loaded_with_the_read(client: bsonic.Client, loans: bsonic.Query[Loan]) -> None:
    # fetch() and join() keep the query's type; the loaded reference's value is typed by the field.
    orders = Order.find(client).fetch(Order.customer, Order.product, Order.tags)
    assert_type(orders, bsonic.Query[Order])
    assert_type(await orders.all(), list[Order])
    first = await orders.first()
    assert_type(first, Order | None)
    if first is not None:
        assert_type(first.customer.value, Customer | None)
        assert_type([tag.value for tag in first.tags], list[Tag | None])
    async for order in client.model(Order).find().join(Order.customer, Customer.name == "Ada"):
        assert_type(order, Order)
    page = await Order.find(client).join(Order.tags, Tag.id == 1).fetch(Order.customer).page()
    assert_type(page, bsonic.Page[Order])
    assert_type(loans.fetch(bsonic.attr(Loan.person)).join(bsonic.attr(Loan.person)), bsonic.Query[Loan])
    Order.find(client).fetch(Customer.name)  # type: ignore[arg-type]
    # through= goes on through what the paths load: the values are typed by each field, no cast().
    deep = await Order.find(client).fetch(Order.customer, through=(Customer.region,)).all()
    customer = deep[0].customer.value
    assert_type(customer, Customer | None)
    if customer is not None and customer.region is not None:
        assert_type(customer.region.value, Region | None)
    found = await bsonic.fetch_refs(deep, Order.customer, through=(Customer.region,))
    assert_type(found, dict[bsonic.Ref[Customer], Customer])
    Order.find(client).fetch(Order.customer, through=(Customer.name,))  # type: ignore[arg-type]
    Order.find(client).join(Order.customer, "name")  # type: ignore[call-overload]
    Order.find(client).join(Customer.name, Customer.name == "Ada")  # type: ignore[arg-type]


def not_fetched(error: bsonic.RefNotFetchedError) -> tuple[LookupError, bsonic.BsonicError]:
    return error, error


# ---- delete rules (field(on_delete=...), ADR 0038) ---------------------------------------------


class Invoice(bsonic.Model, collection="invoices"):
    customer: Attr[bsonic.Ref[Customer]] = field(on_delete="cascade", index=True)
    product: Attr[bsonic.Ref[Product] | None] = field(default=None, on_delete="nullify")
    tags: Attr[list[bsonic.Ref[Tag]]] = field(default_factory=list, on_delete="pull")


class Hold(bsonic.Model, collection="holds"):
    customer: Attr[bsonic.Ref[Customer]] = field(on_delete="deny")
    # A rule is one of five literals: type checkers refuse another.
    other: Attr[bsonic.Ref[Customer] | None] = field(default=None, on_delete="restrict")  # type: ignore[arg-type]


class Lending(bsonic.PydanticModel, collection="lendings"):
    person: Annotated[bsonic.Ref[Person], bsonic.OnDelete("cascade")]
    witness: Annotated[bsonic.Ref[Person] | None, bsonic.OnDelete("nullify")] = None


class Receipt(bsonic.Model, collection="receipts"):
    # hooks=True runs the hooks of the documents the rule reaches (ADR 0059): a bool, nothing else.
    customer: Attr[bsonic.Ref[Customer]] = field(on_delete="cascade", hooks=True, index=True)
    product: Attr[bsonic.Ref[Product] | None] = field(default=None, on_delete="nullify", hooks=True)
    others: Attr[list[bsonic.Ref[Customer]]] = field(default_factory=list, on_delete="pull", hooks="yes")  # type: ignore[arg-type]


class Guarantee(bsonic.PydanticModel, collection="guarantees"):
    person: Annotated[bsonic.Ref[Person], bsonic.OnDelete("cascade", hooks=True)]


async def delete_rules(client: bsonic.Client, ada: Customer, session: bsonic.Session) -> None:
    rule: bsonic.OnDeleteRule = "pull"
    assert_type(bsonic.OnDelete(rule).rule, bsonic.OnDeleteRule)
    assert_type(bsonic.OnDelete(rule, hooks=True).hooks, bool)
    assert_type(bsonic.schema_of(Receipt).fields["customer"].on_delete_hooks, bool)
    bsonic.OnDelete("restrict")  # type: ignore[arg-type]
    customers = client.model(Customer)
    assert_type(await ada.delete(rules=False), Customer | None)
    assert_type(await ada.delete(atomic=False), Customer | None)
    assert_type(await customers.delete(ada.id, rules=True, atomic=True), Customer | None)
    assert_type(await customers.delete_many(Customer.name == "ada", rules=False), int)
    assert_type(await customers.find(Customer.name == "ada").delete(atomic=False), int)
    assert_type(await customers.find_one_and_delete(Customer.name == "ada", rules=False), Customer | None)
    await customers.batch_delete([ada], rules=False)
    client.batch_writer().delete(ada, rules=False)
    async with client.transaction() as tx:
        tx.delete(ada, rules=False).delete_many(Customer.name == "bob", rules=False)
    await customers.delete(ada, rules="no")  # type: ignore[call-overload]
    await client.ensure_indexes(*bsonic.import_models("app.models"))  # the models, as declared_models() lists them
    bsonic.import_models(["app.models"])  # type: ignore[arg-type]


def referenced(error: bsonic.ReferencedError) -> bsonic.ConditionalCheckFailedError:
    assert_type(error.model, type | None)
    assert_type(error.field, str | None)
    assert_type(error.target, type | None)
    return error


# ---- a reference to one of several models (Ref[A] | Ref[B], ADR 0056) -----------------------------


class Note(bsonic.Model, collection="notes"):
    about: Attr[bsonic.Ref[Customer] | bsonic.Ref[Product]] = field(on_delete="cascade")
    seen: Attr[list[bsonic.Ref[Customer] | bsonic.Ref[Product]]] = field(default_factory=list, on_delete="pull")
    pinned: Attr[bsonic.Ref[Customer] | bsonic.Ref[Product] | None] = field(default=None)
    filed: Attr[bsonic.Ref[Tag] | bsonic.Ref[Region] | None] = field(default=None)
    kept: Attr[list[bsonic.Ref[Tag] | bsonic.Ref[Region]]] = field(default_factory=list)
    any_of: Attr[bsonic.Ref[Customer] | bsonic.Ref[Product] | bsonic.Ref[Tag] | None] = field(default=None)
    all_of: Attr[list[bsonic.Ref[Customer] | bsonic.Ref[Product] | bsonic.Ref[Tag]]] = field(default_factory=list)


class Mention(bsonic.PydanticModel, collection="mentions"):
    of: bsonic.Ref[Person] | bsonic.Ref[Customer]


async def unions(client: bsonic.Client, notes: list[Note], ada: Customer, product: Product) -> None:
    note = Note(about=bsonic.Ref(ada), seen=[bsonic.Ref(product), bsonic.Ref(ada)])
    assert_type(note.about, bsonic.Ref[Customer] | bsonic.Ref[Product])
    assert_type(note.about.value, Customer | Product | None)
    assert_type(await note.about.fetch(), Customer | Product | None)
    assert_type(note.about.model, type[Customer] | type[Product])
    assert_type(Mention(of=bsonic.Ref(ada)).of, bsonic.Ref[Person] | bsonic.Ref[Customer])
    assert_type(Note.about == bsonic.Ref(ada), bsonic.Condition)
    assert_type(Note.about.is_in([bsonic.Ref(ada), bsonic.Ref(product)]), bsonic.Condition)
    assert_type(Note.about.refers_to(Customer), bsonic.Condition)
    assert_type(Note.seen.refers_to(Customer, Product), bsonic.Condition)
    assert_type(Note.seen.contains(bsonic.Ref(product)), bsonic.Condition)
    assert_type(Note.about.set(bsonic.Ref(product)), bsonic.UpdateAction)
    # Typed by the union (mypy, which cannot match a union against a union, types the documents Any).
    found: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Customer | Product] = await bsonic.fetch_refs(
        notes, Note.about
    )
    assert_type(await Note.find(client).fetch(Note.about, Note.seen).all(), list[Note])
    seen: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Customer | Product] = await bsonic.fetch_refs(
        notes, Note.seen
    )
    assert_type(min(found.keys() | seen.keys(), key=id), bsonic.Ref[Customer] | bsonic.Ref[Product])
    # An optional union, and an instance of a member, as the runtime takes them.
    assert_type(await Note.find(client).fetch(Note.pinned).all(), list[Note])
    assert_type(await Note.find(client).fetch(Note.about, Note.pinned, Note.seen).all(), list[Note])
    # pyright solves one pair of models per call (mypy and pyrefly take several): unions of other
    # models go in a call of their own.
    assert_type(await Note.find(client).fetch(Note.about, Note.pinned).fetch(Note.filed, Note.kept).all(), list[Note])
    assert_type(await Note.find(client).fetch(Note.any_of, Note.all_of).all(), list[Note])
    # join() and lookup() of a union (#387): the joined value is typed by the union.
    joined = await Note.find(client).join(Note.about, Customer.name == "Ada").join(Note.seen).first()
    assert joined is not None
    assert_type(joined.about.value, Customer | Product | None)
    assert_type(Note.find(client).join(Note.pinned).join(Note.kept), bsonic.Query[Note])
    assert_type(Note.find(client).join(Note.any_of).join(Note.all_of, Tag.id == 1), bsonic.Query[Note])
    assert_type(
        Note.aggregate(client).lookup(Note.about, into="about").lookup(Note.all_of, into="all"),
        bsonic.Aggregation[dict[str, Any]],
    )
    Note.find(client).join(Note.about, "name")  # type: ignore[call-overload]
    pinned: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Customer | Product] = await bsonic.fetch_refs(
        notes, Note.pinned
    )
    assert_type(min(pinned.keys(), key=id), bsonic.Ref[Customer] | bsonic.Ref[Product])
    assert_type(Note.about == ada, bsonic.Condition)
    assert_type(Note.about != product, bsonic.Condition)
    assert_type(Note.pinned == ada, bsonic.Condition)
    assert_type(Note.pinned == None, bsonic.Condition)  # noqa: E711


# ---- references in tuples, sets and frozensets, and unions of four models --------------------------


class Shelf(bsonic.Model, collection="shelves"):
    tags: Attr[frozenset[bsonic.Ref[Tag]]] = field(default=frozenset())
    maybe_tags: Attr[set[bsonic.Ref[Tag]] | None] = field(default=None)
    ordered: Attr[tuple[bsonic.Ref[Tag], ...] | None] = field(default=None)
    held: Attr[tuple[bsonic.Ref[Customer] | bsonic.Ref[Product], ...]] = field(default=())
    seen: Attr[set[bsonic.Ref[Customer] | bsonic.Ref[Product]]] = field(default_factory=set)
    kept: Attr[list[bsonic.Ref[Customer] | bsonic.Ref[Product]] | None] = field(default=None)
    about: Attr[bsonic.Ref[Customer] | bsonic.Ref[Product] | bsonic.Ref[Tag] | bsonic.Ref[Region] | None] = field(
        default=None
    )


async def collections(client: bsonic.Client, shelves: list[Shelf]) -> None:
    # fetch_refs() takes every field of references that fetch() takes (one model: typed by it).
    assert_type(await bsonic.fetch_refs(shelves, Shelf.tags), dict[bsonic.Ref[Tag], Tag])
    assert_type(await bsonic.fetch_refs(shelves, Shelf.maybe_tags), dict[bsonic.Ref[Tag], Tag])
    assert_type(await bsonic.fetch_refs(shelves, Shelf.ordered), dict[bsonic.Ref[Tag], Tag])
    held: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Any] = await bsonic.fetch_refs(shelves, Shelf.held)
    seen: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Any] = await bsonic.fetch_refs(shelves, Shelf.seen)
    kept: dict[bsonic.Ref[Customer] | bsonic.Ref[Product], Any] = await bsonic.fetch_refs(shelves, Shelf.kept)
    assert_type(min(held.keys() | seen.keys() | kept.keys(), key=id), bsonic.Ref[Customer] | bsonic.Ref[Product])
    await bsonic.fetch_refs(shelves, Shelf.about)
    # A union of four models, optional: the overloads of two and three models do not hold it.
    assert_type(Shelf.find(client).join(Shelf.about), bsonic.Query[Shelf])
    assert_type(Shelf.find(client).join(Shelf.about, Region.name == "north"), bsonic.Query[Shelf])
    assert_type(Shelf.find(client).fetch(Shelf.about), bsonic.Query[Shelf])
    assert_type(Shelf.find(client).join(Shelf.kept).join(Shelf.held).join(Shelf.seen), bsonic.Query[Shelf])
    assert_type(Shelf.aggregate(client).lookup(Shelf.about, into="about"), bsonic.Aggregation[dict[str, Any]])
    await bsonic.fetch_refs(shelves, Region.name)  # type: ignore[arg-type]
    Shelf.find(client).join(Region.name)  # type: ignore[arg-type]


async def every_reference_path(client: bsonic.Client) -> None:
    # bsonic.ref_paths(): the paths fetch() takes, for a port that loads every reference.
    refs = bsonic.ref_paths(Order)
    assert_type(refs, bsonic.RefPaths)
    assert_type(refs.paths, tuple[bsonic.Path[Any], ...])
    assert_type(await Order.find(client).fetch(*refs.paths, through=refs.through).all(), list[Order])
    assert_type(bsonic.ref_paths(Order, depth=2).through, tuple[bsonic.Path[Any], ...])
    bsonic.ref_paths(Order, depth="all")  # type: ignore[arg-type]


# ---- a reference to an instance of a subclass: Ref is covariant (#510) -----------------------------


class Item(bsonic.Model, collection="items"):
    name: Attr[str]


class Book(Item, entity="book"):
    pages: Attr[int] = field(default=0)


class Remark(bsonic.PydanticModel, collection="remarks"):
    about: bsonic.Ref[Item] | bsonic.Ref[Customer]
    item: bsonic.Ref[Item]


def _first_item(refs: Sequence[bsonic.Ref[Item]]) -> Item | None:
    return refs[0].value


async def subclasses(client: bsonic.Client, book: Book, item: Item, books: list[bsonic.Ref[Book]]) -> None:
    # A Ref[Book] is a Ref[Item], also where a union of references is expected.
    about: bsonic.Ref[Item] | bsonic.Ref[Customer] = bsonic.Ref(book)
    assert_type(about.id, Any)
    remark = await Remark.create(client, about=bsonic.Ref(book), item=bsonic.Ref(book))
    assert_type(remark.about, bsonic.Ref[Item] | bsonic.Ref[Customer])
    assert_type(_first_item(books), Item | None)
    Remark(about=bsonic.Ref(book), item=books[0])
    # Not the other way round: a Ref[Item] may refer to any item.
    narrow: bsonic.Ref[Book] = bsonic.Ref(item)  # type: ignore[arg-type]
    assert_type(narrow, bsonic.Ref[Book])
