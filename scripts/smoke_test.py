"""Smoke test for an installed wheel: standard library and bsonic only, no network (the loopback only).

    python -I scripts/smoke_test.py [3.14t]

The release workflow runs it against every wheel on every platform. The optional argument is the
interpreter the wheel was built for (``3.12``, ``3.14t``): the test fails on another one, so that
an environment created with the wrong interpreter cannot pass for that wheel's test.

Besides importing the native module, it checks what the wheel ships (``py.typed``, the stubs, the
usage guide and the ``bsonic`` command) and writes, reads, queries and aggregates models on the
in-memory MongoDB, which exercises the native module's encoding, decoding, query engine and
asyncio bridge without a server. A second pass touches each larger feature once: references,
partial and raw reads, ``distinct()`` and ``ids()``, stored properties, epoch-millisecond
datetimes, the default client and the rules across fields that ``update()`` runs (0.2.0); and a
third what 0.3.0 adds: references loaded with the read (``fetch()``) and filtered through
(``join()``), delete rules, a GridFS bucket, a codec registered once per type, the hooks of the
client, ``schema_of()``, ``Binary`` fields, ``store_none=False``, ``Page.has_more`` and
``delete(returning=False)``; a fourth what 0.4.0 adds: the hooks of the client on a mixin,
``get_or_raise()`` on the class and the calls that now name the right one, ``max_cascade=``, and
``bsonic ensure-indexes``; a fifth what 0.5.0 adds: typed expressions (``bsonic.expr``, comparisons of
fields, computed updates and groups), GeoJSON values and the geospatial and text conditions, text and
2dsphere indexes, instance writes in a session, ``find_one()``, ``ref.key`` and
``bsonic.is_stored_validation()``; a sixth what 0.6.0 adds: a reference to one of several models
(``Ref[A] | Ref[B]``, ``bsonic.RefUnion()``), a union of documents that another field chooses
(``chosen_by=``), views and time series collections declared on models and created by
``ensure_indexes()``, files that documents own (``owns_files=``), delete rules that run hooks
(``hooks=True``) and a change stream on the in-memory MongoDB; a seventh what 0.7.0 adds:
``async with session.start_transaction()``, a raw collection's positional projection and cursor
``sort()``, ``skip()`` and ``limit()``, ``bsonic.ref_paths()``, an ``int`` field that chooses a union's member
(``chosen_by=``), a codec field that refuses ``None``, and (where pydantic is installed, which the
release's smoke environments leave out) ``save()`` writing what a validated read's validators
changed; an eighth what 0.7.1 fixes (``typing.get_type_hints()`` of a native model, a raw cursor's
``sort()`` of lists of names, a transaction handle entered twice); a ninth what 0.7.2 fixes (a raw
document nested too deep, a resume token without MongoDB's shape, an error message that quoted the text it refused, a
document nested too deep that an insert gave the in-memory MongoDB); a tenth what 0.7.3 fixes
(``or_()`` of no conditions, the problem of a ``DocumentTooLargeError`` in ``.errors``, the in-memory
MongoDB's refusals of invalid UTF-8 and of an unknown stage after one it does not run); an eleventh
what 0.7.4 fixes (TLS options and files refused by name, keyword credentials that take the connection
string's ``authMechanism``, both against a port of 127.0.0.1 where nothing listens, and the in-memory
MongoDB's refusals of a result over 16 MiB, a sort of 100 MiB without disk use and a ``$push`` of
100 MiB, as servers refuse them); a twelfth what 0.7.5 fixes (MONGODB-X509 with a user named,
refused with what to do, and the in-memory MongoDB's refusals of a find's sort of 100 MiB without
disk use and of a find of a view that would return a document over 16 MiB, as servers refuse
them); that the client's TLS completes a handshake, on the crypto
provider the wheel builds in, with a server of its own on the loopback interface that answers
MongoDB's handshake (``ping`` goes through, and a certificate that another CA signed is refused);
and that ``bsonic guide`` prints a shipped guide.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import io
import os
import platform
import socket
import ssl
import struct
import subprocess
import sys
import sysconfig
import tempfile
import threading
import typing
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from importlib import resources
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import quote

import bsonic
from bsonic import Attr, _core, expr, field, geo


class Address(bsonic.Document):
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(min_length=1)
    visits: Attr[int] = field(default=0, ge=0)
    tags: Attr[set[str]] = field(default_factory=set)
    address: Attr[Address | None] = field(default=None)
    version: Attr[str] = bsonic.version()


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]
    country: Attr[str] = field(default="SE")


class Purchase(bsonic.Model, collection="purchases"):
    customer: Attr[bsonic.Ref[Customer]]
    title: Attr[str]
    seen: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=bsonic.EpochMillisCodec())

    @bsonic.stored
    def slug(self) -> str:
        return self.title.lower().replace(" ", "-")


class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[int]
    ends: Attr[int]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


class Writer(bsonic.Model, collection="writers"):
    name: Attr[str]


class Novel(bsonic.Model, collection="novels"):
    writer: Attr[bsonic.Ref[Writer]] = field(on_delete="cascade", index=True)
    title: Attr[str]


class Edition(bsonic.Model, collection="editions"):
    writer: Attr[bsonic.Ref[Writer]] = field(on_delete="deny", index=True)


class Stamped:
    """A mixin: a hook of the client for it reaches every model that inherits it."""


class Memo(bsonic.Model, Stamped, collection="memos"):
    text: Attr[str]


class Attachment(bsonic.Model, collection="attachments", store_none=False):
    data: Attr[bsonic.Binary] = field(subtype=(0, 128))
    note: Attr[str | None] = field(default=None)


class FractionCodec(bsonic.Codec[Fraction]):
    def validate(self, value: object) -> Fraction:
        if not isinstance(value, Fraction):
            raise ValueError("expected a Fraction")  # noqa: TRY004 (codecs raise ValueError)
        return value

    def encode(self, value: Fraction) -> list[int]:
        return [value.numerator, value.denominator]

    def decode(self, value: object) -> Fraction:
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError("expected [numerator, denominator]")
        return Fraction(value[0], value[1])


bsonic.register_codec(Fraction, FractionCodec())  # once per type, before the models that hold it


class Recipe(bsonic.Model, collection="recipes"):
    portions: Attr[dict[str, Fraction]]


class Basket(bsonic.Model, collection="baskets"):
    name: Attr[str]
    price: Attr[float]
    qty: Attr[int]
    cost: Attr[float] = field(default=0.0)
    bought_at: Attr[datetime]
    sent_at: Attr[datetime | None] = field(default=None)


class Cafe(bsonic.Model, collection="cafes"):
    name: Attr[str]
    about: Attr[str] = field(default="")
    location: Attr[geo.Point]

    search = bsonic.Index(bsonic.text("name"), bsonic.text("about"), weights={"name": 5})
    nearby = bsonic.Index(bsonic.geosphere("location"))


class Account(bsonic.Model, collection="accounts"):
    pk: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)
    id: Attr[str]  # the application's own id, not the stored _id


class Holding(bsonic.Model, collection="holdings"):
    account: Attr[bsonic.Ref[Account]]


class Post(bsonic.Model, collection="posts"):
    title: Attr[str]


class Photo(bsonic.Model, collection="photos"):
    url: Attr[str]


class Comment(bsonic.Model, collection="comments"):
    target: Attr[bsonic.Ref[Post] | bsonic.Ref[Photo]]
    seen: Attr[list[bsonic.Ref[Post] | bsonic.Ref[Photo]]] = field(default_factory=list)


class Grid(bsonic.Document):
    size: Attr[int] = field(default=1)


class Stack(bsonic.Document):
    size: Attr[int] = field(default=1)  # stored as Grid is: only the layout tells them apart


class Layout(bsonic.Model, collection="layouts"):
    kind: Attr[Literal["grid", "stack"]]
    content: Attr[Grid | Stack] = field(chosen_by=("kind", {"grid": Grid, "stack": Stack}))


class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    active: Attr[bool] = field(default=True)


class ActiveProduct(
    bsonic.Model,
    collection="active_products",
    view_on=Product,
    pipeline=lambda products: products.match(Product.active == True),  # noqa: E712
):
    name: Attr[str]


class Reading(
    bsonic.Model,
    collection="readings",
    timeseries=bsonic.TimeSeries("taken_at", meta_field="sensor", granularity="minutes"),
):
    taken_at: Attr[datetime]
    sensor: Attr[str]
    celsius: Attr[float]


class Folder(bsonic.Model, collection="folders"):
    name: Attr[str]
    file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="folder_files")


class Sku:
    def __init__(self, value: str) -> None:
        self.value = value


class SkuCodec(bsonic.Codec[Sku]):  # its validate() takes whatever it is given, None too
    def encode(self, value: Sku) -> str:
        return value.value

    def decode(self, value: object) -> Sku:
        return Sku(str(value))


bsonic.register_codec(Sku, SkuCodec())


class Line(bsonic.Model, collection="lines"):
    sku: Attr[Sku]


class Shipping(bsonic.Model, collection="shippings"):
    schema_version: Attr[int] = field(default=1)
    content: Attr[Grid | Stack] = field(chosen_by=("schema_version", {1: Grid, 2: Stack}))


class Team(bsonic.Model, collection="teams"):
    name: Attr[str]


class Member(bsonic.Model, collection="members"):
    team: Attr[bsonic.Ref[Team]] = field(on_delete="cascade", hooks=True, index=True)
    name: Attr[str]


async def models() -> None:
    """Writes, reads, queries and aggregates models on the in-memory MongoDB."""
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(User)
        users = client.model(User)
        ada = await users.create(User(email="ada@example.com", name="Ada", address=Address(city="London")))
        await ada.increment(User.visits)
        ada.tags = {"admin"}
        await ada.save()
        await User.create(client, email="grace@example.com", name="Grace", address=Address(city="Arlington"))
        refused: bsonic.UniqueConstraintError | None = None
        try:
            await users.create(User(email="ada@example.com", name="Imposter"))
        except bsonic.UniqueConstraintError as error:
            refused = error
        assert refused is not None, "a duplicate email was stored"
        assert refused.field == "email", refused.field
        found = await users.find(User.visits >= 1).sort(User.name).all()
        assert [(user.name, user.visits, user.tags) for user in found] == [("Ada", 1, {"admin"})], found
        assert await users.get(ada.id) == ada
        cities = await User.aggregate(client).group(User.address.city, users=bsonic.count()).all()
        assert sorted((row["_id"], row["users"]) for row in cities) == [("Arlington", 1), ("London", 1)], cities


async def features() -> None:
    """Touches what 0.2.0 adds to 0.1.0: references, partial reads, stored properties and more."""
    async with bsonic.testing.memory_client() as client:
        ada = await Customer.create(client, name="Ada")
        grace = await Customer.create(client, name="Grace", country="US")
        # References, fetched one at a time and many at once.
        first = await Purchase.create(client, customer=bsonic.Ref(ada), title="First Edition")
        await Purchase.create(client, customer=bsonic.Ref(grace), title="Second Edition")
        bought = await client.model(Purchase).get_or_raise(first.id)
        assert await bought.customer.fetch() == ada
        purchases = await Purchase.find(client).sort(Purchase.title).all()
        customers = await bsonic.fetch_refs(purchases, Purchase.customer)
        assert [customers[item.customer].name for item in purchases] == ["Ada", "Grace"], customers
        # A stored property and an epoch-millisecond datetime, with "now" to the millisecond.
        assert first.slug == "first-edition", first.slug
        assert (await Purchase.find(client, Purchase.slug == "first-edition").one()).id == first.id
        assert first.seen.microsecond % 1000 == 0, first.seen
        assert first.seen.tzinfo is not None, first.seen
        stored = await Purchase.find(client).raw().first()
        assert stored is not None
        assert isinstance(stored["seen"], int), stored
        assert await Purchase.find(client, Purchase.seen <= bsonic.EpochMillisCodec.now()).count() == 2
        # distinct(), ids(), partial and raw reads.
        assert sorted(await Customer.find(client).distinct(Customer.country)) == ["SE", "US"]
        assert sorted(await Customer.find(client).ids()) == sorted([ada.id, grace.id])
        (partial,) = await Customer.find(client, Customer.name == "Ada").only(Customer.name).all()
        assert partial.name == "Ada"
        assert partial.id == ada.id
        try:
            _ = partial.country
        except bsonic.FieldNotLoadedError:
            pass
        else:
            raise AssertionError("a field that only() left out was readable")
        # The default client: model calls without passing it.
        with bsonic.use(client):
            assert await Customer.find(Customer.name == "Grace").count() == 1
        # update() of sets runs the rules across fields, and refuses what breaks them.
        stay = await Booking.create(client, starts=1, ends=5)
        bookings = client.model(Booking)
        await bookings.update(stay, Booking.ends.set(9))
        refused: bsonic.ValidationError | None = None
        try:
            await bookings.update(stay, Booking.ends.set(0))
        except bsonic.ValidationError as error:
            refused = error
        assert refused is not None, "an update that broke a rule was sent"
        assert (await bookings.get_or_raise(stay.id)).ends == 9


async def new_features() -> None:
    """Touches what 0.3.0 adds to 0.2.0, each once."""
    async with bsonic.testing.memory_client() as client:
        # References loaded with the read, and filtered through.
        ada = await Customer.create(client, name="Ada")
        grace = await Customer.create(client, name="Grace", country="US")
        await Purchase.create(client, customer=bsonic.Ref(ada), title="First Edition")
        await Purchase.create(client, customer=bsonic.Ref(grace), title="Second Edition")
        loaded = await Purchase.find(client).fetch(Purchase.customer).sort(Purchase.title).all()
        assert [item.customer.value.name for item in loaded if item.customer.value] == ["Ada", "Grace"], loaded
        joined = await Purchase.find(client).join(Purchase.customer, Customer.country == "US").all()
        assert [item.title for item in joined] == ["Second Edition"], joined
        # Delete rules: a cascade deletes what refers to the document, "deny" refuses.
        mann = await Writer.create(client, name="Mann")
        await Novel.create(client, writer=bsonic.Ref(mann), title="Buddenbrooks")
        await Edition.create(client, writer=bsonic.Ref(mann))
        refused: bsonic.ReferencedError | None = None
        try:
            await client.model(Writer).delete(mann)
        except bsonic.ReferencedError as error:
            refused = error
        assert refused is not None, "a delete that a rule denies went through"
        assert await Writer.find(client).count() == 1
        await client.model(Edition).delete(await Edition.find(client).one())
        await client.model(Writer).delete(mann)
        assert await Novel.find(client).count() == 0, "the cascade left a novel behind"
        # delete(returning=False) answers whether it deleted.
        grace_repo = client.model(Customer)
        assert await grace_repo.delete(grace, returning=False) is True
        assert await grace_repo.delete(grace.id, returning=False) is False
        # A codec registered once per type, in a field of any depth.
        recipe = await Recipe.create(client, portions={"flour": Fraction(3, 4)})
        assert (await client.model(Recipe).get_or_raise(recipe.id)).portions == {"flour": Fraction(3, 4)}
        assert await client.collection("recipes").count_documents({"portions.flour": [3, 4]}) == 1
        # The hooks of the client, and the function that removes one.
        seen: list[str] = []

        def audit(item: Customer, context: bsonic.HookContext) -> None:
            seen.append(f"{context.operation} {item.name}")

        remove = client.hook("after_save", Customer, audit)
        await Customer.create(client, name="Hopper")
        remove()
        await Customer.create(client, name="Turing")
        assert seen == ["create Hopper"], seen
        # Binary fields keep their subtype, and store_none=False leaves None out of the document.
        attachment = await Attachment.create(client, data=bsonic.Binary(b"\x01\x02", 128))
        read = await client.model(Attachment).get_or_raise(attachment.id)
        assert (read.data.data, read.data.subtype, read.note) == (b"\x01\x02", 128, None), read
        raw = await Attachment.find(client).raw().first()
        assert raw is not None
        assert "note" not in raw, raw
        # Page.has_more, and the description of a model.
        first_page = await Customer.find(client).sort(Customer.name).page_size(2).page()
        assert (len(first_page), first_page.has_more) == (2, True), first_page
        last_page = await Customer.find(client).sort(Customer.name).page_size(2).after(first_page.cursor).page()
        assert not last_page.has_more, last_page
        schema = bsonic.schema_of(Writer)
        assert (schema.collection, sorted(schema.fields)) == ("writers", ["id", "name"]), schema
        assert bsonic.schema_of(Novel).fields["writer"].on_delete == "cascade"
        # A GridFS bucket streams a file up and down, and reads it back whole.
        bucket = client.gridfs("avatars")
        data = bytes(range(256)) * 1000
        file_id = await bucket.upload("ada.bin", data, metadata={"kind": "avatar"})
        assert await bucket.read(file_id) == data
        assert b"".join([chunk async for chunk in bucket.download(file_id, start=10, end=20)]) == data[10:20]
        record = await bucket.get(file_id)
        assert (record.filename, record.length) == ("ada.bin", len(data)), record
        await bucket.delete(file_id)


async def newer_features() -> None:
    """Touches what 0.4.0 adds to 0.3.0, each once."""
    async with bsonic.testing.memory_client() as client:
        # A hook of the client for a mixin runs for the models that inherit it, and for no other.
        seen: list[str] = []

        def audit(item: Stamped, context: bsonic.HookContext) -> None:
            seen.append(f"{context.operation} {type(item).__name__}")

        remove = client.hook("after_save", Stamped, audit)
        memo = await Memo.create(client, text="remember")
        await Customer.create(client, name="Hopper")
        remove()
        await Memo.create(client, text="forget")
        assert seen == ["create Memo"], seen
        # get_or_raise() on the class, and a delete by id on the class names the call that does it.
        assert await Memo.get_or_raise(client, memo.id) == memo
        refused: Exception | None = None
        try:
            await Memo.get_or_raise(client, bsonic.ObjectId())
        except bsonic.DocumentNotFoundError as error:
            refused = error
        assert refused is not None, "get_or_raise() of an id that is not stored returned"
        wrong: list[TypeError] = []
        try:
            await Memo.delete(client, memo.id)  # type: ignore[call-overload]
        except TypeError as error:
            wrong.append(error)
        try:
            await client.model(Memo).create(text="remember")  # type: ignore[call-overload]
        except TypeError as error:
            wrong.append(error)
        assert len(wrong) == 2, "a call that names the right one was not refused"
        assert "client.model(Memo).delete(id)" in str(wrong[0]), wrong[0]
        assert "Memo.create(client" in str(wrong[1]), wrong[1]
        # max_cascade= bounds what the cascades of a delete may delete, and refuses before deleting.
        atwood = await Writer.create(client, name="Atwood")
        for title in ("Surfacing", "Cat's Eye", "Oryx and Crake"):
            await Novel.create(client, writer=bsonic.Ref(atwood), title=title)
        writers = client.model(Writer)
        bounded: bsonic.ReferencedError | None = None
        try:
            await writers.delete(atwood, max_cascade=2)
        except bsonic.ReferencedError as error:
            bounded = error
        assert bounded is not None, "a cascade past max_cascade= went through"
        assert "max_cascade=2" in str(bounded), bounded
        assert await Writer.find(client).count() == 1
        assert await Novel.find(client).count() == 3
        await writers.delete(atwood, max_cascade=3)
        assert await Novel.find(client).count() == 0, "the cascade left a novel behind"
        assert await writers.delete(await Writer.create(client, name="Lessing"), max_cascade=None) is not None


async def latest_features() -> None:
    """Touches what 0.5.0 adds to 0.4.0, each once."""
    # Typed expressions: arithmetic of paths, bsonic.expr, comparisons of fields and their compiled forms.
    total = Basket.price * Basket.qty
    assert total.to_expression() == {"$multiply": ["$price", "$qty"]}, total.to_expression()
    bulk = expr.cond(Basket.qty >= 100, then="bulk", otherwise="single")
    assert list(bulk.to_expression()) == ["$cond"], bulk.to_expression()
    late = Basket.sent_at > Basket.bought_at + timedelta(days=2)
    assert list(late.to_filter()) == ["$expr"], late.to_filter()
    # GeoJSON values are checked as they are made, and conditions on them compile when built.
    here = geo.Point(10.75, 59.91)
    assert here.to_geojson() == {"type": "Point", "coordinates": [10.75, 59.91]}, here.to_geojson()
    refused: ValueError | None = None
    try:
        geo.Point(181, 0)
    except ValueError as error:
        refused = error
    assert refused is not None, "a longitude out of range was accepted"
    square = geo.Polygon([(10, 59), (11, 59), (11, 60), (10, 60), (10, 59)])
    assert "$geoWithin" in Cafe.location.within(square).to_filter()["location"], "within() did not compile"
    assert "$text" in bsonic.text_search("flat white -decaf").to_filter(), "text_search() did not compile"
    # is_stored_validation() reads the context a validator is given: bsonic's own is one it can tell.
    assert bsonic.is_stored_validation(SimpleNamespace(context=None)) is False  # type: ignore[arg-type]
    async with bsonic.testing.memory_client() as client:
        # Text and 2dsphere indexes are created and checked on the in-memory MongoDB, as declared.
        await client.ensure_indexes(Cafe)
        created = (await client.plan_indexes(Cafe)).created
        assert not created, f"the indexes of Cafe differ after ensure_indexes(): {created}"
        await Cafe.create(client, name="Coffee lab", about="coffee", location=geo.Point(10.76, 59.91))
        await Cafe.create(client, name="Tea house", about="tea", location=geo.Point(30, 40))
        cafe = await Cafe.find_one(client, Cafe.name == "Coffee lab")  # find_one(client, *conditions)
        assert cafe is not None
        assert cafe.location == geo.Point(10.76, 59.91), cafe  # a GeoJSON value read back equal
        assert await Cafe.find_one(client, Cafe.name == "Nowhere") is None
        assert await Cafe.find_one(client, Cafe.name == "Coffee lab") == cafe
        assert await Cafe.find(client, Cafe.location.within(square)).count() == 1
        assert await Cafe.find(client, Cafe.location.within_distance(here, 5000)).count() == 1
        stored = await Cafe.find(client).raw().first()
        assert stored is not None
        assert stored["location"]["type"] == "Point", stored
        # Comparisons of fields, a computed update and a computed projection run on the in-memory MongoDB.
        paid = datetime(2026, 3, 2, tzinfo=UTC)
        await Basket.create(client, name="shipped", price=40.0, qty=3, bought_at=paid, sent_at=paid + timedelta(days=7))
        basket = await Basket.create(client, name="waiting", price=10.0, qty=2, bought_at=paid)
        assert await Basket.find(client, late).count() == 1
        assert await Basket.find(client, Basket.price * Basket.qty > 50).count() == 1
        await client.model(Basket).update(basket, Basket.cost.set(Basket.price * Basket.qty))
        assert (await client.model(Basket).get_or_raise(basket.id)).cost == 20.0
        rows = await Basket.aggregate(client).group(None, spent=bsonic.sum(Basket.price * Basket.qty)).all()
        assert [row["spent"] for row in rows] == [140.0], rows

        # Instance writes take a client or a session first: in a transaction, they go with it.
        async def rename(session: bsonic.Session) -> None:
            basket.name = "renamed"
            await basket.save(session)
            assert (await session.model(Basket).get_or_raise(basket.id)).name == "renamed"

        await client.run_transaction(rename)
        assert (await client.model(Basket).get_or_raise(basket.id)).name == "renamed"  # committed with the transaction
        # ref.key is the stored _id of any target, and ref.id refuses where a field named id hides it.
        account = await Account.create(client, id="acc-7f3k")
        holding = await Holding.create(client, account=bsonic.Ref(account))
        assert holding.account.key == account.pk, holding.account.key
        ambiguous: AttributeError | None = None
        try:
            _ = holding.account.id
        except AttributeError as error:
            ambiguous = error
        assert ambiguous is not None, "ref.id of a target with a field named id was read"
        assert "ref.key" in str(ambiguous), ambiguous


async def newest_features() -> None:
    """Touches what 0.6.0 adds to 0.5.0, each once."""
    # A reference to one of several models: stored with the model's name, read back as the model's Ref.
    marked = Annotated[bsonic.Ref[Post] | bsonic.Ref[Photo], bsonic.RefUnion()]  # for pydantic models
    assert isinstance(marked.__metadata__[0], bsonic.RefUnion), marked.__metadata__
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Comment)
        post = await Post.create(client, title="Hello")
        photo = await Photo.create(client, url="https://example.com/a.png")
        await Comment.create(client, target=bsonic.Ref(post), seen=[bsonic.Ref(photo)])
        await Comment.create(client, target=bsonic.Ref(photo))
        stored = await client.collection("comments").find_one({"target.model": "Post"})
        assert stored is not None
        assert stored["target"] == {"model": "Post", "id": post.id}, stored
        read = await Comment.find(client, Comment.target.refers_to(Photo)).one()
        assert read.target == bsonic.Ref(photo), read
        assert read.target.model is Photo, read.target
        assert await Comment.find(client, Comment.target == bsonic.Ref(post)).count() == 1
        try:
            await Comment.create(client, target=post.id)  # type: ignore[arg-type]
        except bsonic.ValidationError:
            pass
        else:
            raise AssertionError("an id alone was taken as a reference to one of several models")
        joined = await Comment.find(client).join(Comment.target, Photo.url.starts_with("https://")).all()
        assert [comment.target.value for comment in joined] == [photo], joined
        assert bsonic.schema_of(Comment).fields["target"].type.models == {"Post": Post, "Photo": Photo}
        # A union of documents that another field chooses: nothing but the field tells the members apart.
        layout = await Layout.create(client, kind="stack", content=Stack(size=3))
        document = await client.collection("layouts").find_one({"_id": layout.id})
        assert document is not None
        assert document["content"] == {"size": 3}, document
        assert type(await Layout.get_or_raise(client, layout.id)) is Layout
        assert type((await Layout.get_or_raise(client, layout.id)).content) is Stack
        refused: bsonic.ValidationError | None = None
        try:
            await Layout.create(client, kind="grid", content=Stack())
        except bsonic.ValidationError as error:
            refused = error
        assert refused is not None, "a member that the field does not choose was stored"
        # A view and a time series collection, declared on models and created by ensure_indexes().
        report = await client.ensure_indexes(ActiveProduct, Reading)
        assert sorted((entry.kind, entry.collection.rpartition(".")[2]) for entry in report.created_collections) == [
            ("timeseries", "readings"),
            ("view", "active_products"),
        ], report
        await Product.create(client, name="Kept")
        await Product.create(client, name="Dropped", active=False)
        assert [item.name for item in await ActiveProduct.find(client).all()] == ["Kept"]
        try:
            await ActiveProduct.create(client, name="Written")
        except TypeError:
            pass
        else:
            raise AssertionError("a write through a view was sent")
        await Reading.create(client, taken_at=datetime(2026, 1, 1, tzinfo=UTC), sensor="a", celsius=1.5)
        assert [item.celsius for item in await Reading.find(client, Reading.sensor == "a").all()] == [1.5]
        assert (await client.plan_indexes(ActiveProduct, Reading)).created_collections == ()
        # Files that documents own go with them; a delete rule can run the hooks of the documents it reaches.
        bucket = client.gridfs("folder_files")
        file_id = await bucket.upload("note.txt", b"hello")
        folder = await Folder.create(client, name="Notes", file_id=file_id)
        await client.model(Folder).delete(folder)
        assert not [item async for item in bucket.find()], "a file outlived the document that owned it"
        assert bsonic.schema_of(Member).fields["team"].on_delete_hooks is True
        team = await Team.create(client, name="Crew")
        await Member.create(client, team=bsonic.Ref(team), name="Ada")
        seen: list[str] = []
        remove = client.hook("before_delete", Member, lambda item, context: seen.append(item.name))
        await client.model(Team).delete(team)
        remove()
        assert seen == ["Ada"], seen
        assert await Member.find(client).count() == 0, "the cascade left a member behind"
        # A change stream on the in-memory MongoDB, which answers it as a replica set does.
        async with client.collection("watched").watch(max_await_time=0.1) as stream:
            await client.collection("watched").insert_one({"_id": 1, "text": "hi"})
            async with asyncio.timeout(10):
                change = await anext(stream)
        assert (change["operationType"], change["documentKey"], change["fullDocument"]["text"]) == (
            "insert",
            {"_id": 1},
            "hi",
        ), change


async def added_in_0_7_0() -> None:
    """Touches what 0.7.0 adds to 0.6.0, each once."""
    async with bsonic.testing.memory_client() as client:
        # A codec field that its type does not allow None for refuses it where it is built or written.
        refused: bsonic.ValidationError | None = None
        try:
            Line(sku=None)  # type: ignore[arg-type]
        except bsonic.ValidationError as error:
            refused = error
        assert refused is not None, "None was taken for a field of a type that does not allow it"
        assert "declare Sku | None" in str(refused), refused
        line = await Line.create(client, sku=Sku("A-1"))
        assert (await Line.get_or_raise(client, line.id)).sku.value == "A-1"
        # ref_paths() lists the paths of references of a model, as fetch() takes them.
        account = await Account.create(client, id="acc-1")
        await Holding.create(client, account=bsonic.Ref(account))
        refs = bsonic.ref_paths(Holding)
        assert refs.paths == (Holding.account,), refs
        loaded = await Holding.find(client).fetch(*refs.paths, through=refs.through).one()
        assert loaded.account.value == account, loaded
        assert bsonic.ref_paths(Account).paths == (), "a model without references has no paths"
        # An int field chooses the member of a union, and keeps its type: a version outside the keys is refused.
        shipping = await Shipping.create(client, schema_version=2, content=Stack(size=4))
        read = await Shipping.get_or_raise(client, shipping.id)
        assert (read.schema_version, type(read.content)) == (2, Stack), read
        unknown: bsonic.ValidationError | None = None
        try:
            await Shipping.create(client, schema_version=3, content=Stack())
        except bsonic.ValidationError as error:
            unknown = error
        assert unknown is not None, "a version that chooses no member was stored"
        # A raw collection takes PyMongo's positional projection, and its cursors sort(), skip() and limit().
        orders = client.collection("orders")
        await orders.insert_many([{"_id": n, "total": n * 10, "note": "x"} for n in range(1, 6)])
        assert await orders.find_one({"_id": 2}, {"total": 1}) == {"_id": 2, "total": 20}
        found = await orders.find({}, {"total": 1}).sort("total", -1).skip(1).limit(2).to_list()
        assert found == [{"_id": 4, "total": 40}, {"_id": 3, "total": 30}], found
        cursor = orders.find({})
        await cursor.to_list()
        try:
            cursor.limit(1)
        except RuntimeError:
            pass
        else:
            raise AssertionError("a cursor that was read took a limit")
        try:
            orders.find({}).sort("total", {"$meta": "textScore"})  # type: ignore[arg-type]
        except ValueError:
            pass
        else:
            raise AssertionError("a sort direction that is an operator was taken")
        # A transaction as an async context manager: committed when the block ends, aborted when it raises.
        async with client.start_session() as session:
            async with session.start_transaction():
                await orders.insert_one({"_id": 6, "total": 60}, session=session)
            assert not session.in_transaction

            async def fails() -> None:
                async with session.start_transaction():
                    await orders.insert_one({"_id": 7, "total": 70}, session=session)
                    raise LookupError("aborted: the block raised")

            with contextlib.suppress(LookupError):
                await fails()
            async with await session.start_transaction():  # PyMongo's async spelling
                await orders.insert_one({"_id": 8, "total": 80}, session=session)
        assert sorted(item["_id"] for item in await orders.find({}).to_list()) == [1, 2, 3, 4, 5, 6, 8]
    if importlib.util.find_spec("pydantic") is not None:
        await validated_read_is_saved()


async def fixed_in_0_7_1() -> None:
    """Touches what 0.7.1 fixes in 0.7.0, each once."""
    # typing.get_type_hints() of a native model resolves the annotations of its bases.
    hints = typing.get_type_hints(User)
    assert "email" in hints, hints
    async with bsonic.testing.memory_client() as client:
        # A raw cursor's sort() takes PyMongo's lists of names and of (name, direction).
        orders = client.collection("orders")
        await orders.insert_many([{"_id": n, "group": n % 2, "total": n * 10} for n in range(1, 5)])
        by_name = await orders.find({}).sort(["group", "total"]).to_list()
        assert [item["_id"] for item in by_name] == [2, 4, 1, 3], by_name
        by_pairs = await orders.find({}).sort([("group", -1), ("total", -1)]).to_list()
        assert [item["_id"] for item in by_pairs] == [3, 1, 4, 2], by_pairs
        # A transaction handle is entered once: entering it again raises, and the block's exit commits once.
        async with client.start_session() as session:
            handle = session.start_transaction()
            async with handle:
                await orders.insert_one({"_id": 5, "group": 1, "total": 50}, session=session)
                try:
                    async with handle:
                        raise AssertionError("a handle that is entered was entered again")
                except RuntimeError:
                    pass
                assert session.in_transaction, "the transaction ended with the inner block"
            assert not session.in_transaction
        assert await orders.find_one({"_id": 5}) is not None


def nested(levels: int) -> bytes:
    """BSON of a document that holds `levels` documents inside each other (`{"a": {"a": ...}}`)."""
    data = b"\x05\x00\x00\x00\x00"
    for _ in range(levels):
        data = (len(data) + 8).to_bytes(4, "little") + b"\x03a\x00" + data + b"\x00"
    return data


async def fixed_in_0_7_2() -> None:
    """Touches what 0.7.2 fixes in 0.7.1: refusals where there was a crash, a bad token or a quoted value."""
    # A raw document nested thousands of levels deep is refused as it is made, never a crash later.
    assert bsonic.RawDocument(nested(100)) is not None
    try:
        bsonic.RawDocument(nested(2000))
    except bsonic.InvalidDocumentError:
        pass
    else:
        raise AssertionError("a raw document nested 2,000 levels deep was taken")
    # A resume token without MongoDB's shape (no `_data` text) is refused before anything is sent.
    token = bsonic.ResumeToken.from_text(bsonic.ResumeToken({"_data": "826B"}).to_text())
    assert token["_data"] == "826B", token
    odd = base64.urlsafe_b64encode(_core.encode({"x": 1})).rstrip(b"=").decode("ascii")
    try:
        bsonic.ResumeToken.from_text(odd)
    except ValueError:
        pass
    else:
        raise AssertionError("a resume token without _data was taken")
    # bsonic's own error messages no longer quote the text they refuse.
    secret = "ada@example.com-not-an-object-id"
    message = ""
    try:
        bsonic.ObjectId(secret)
    except ValueError as error:
        message = str(error)
    assert message, "an ObjectId was made of text that is not one"
    assert secret not in message, message
    # The in-memory MongoDB refuses a document nested too deep (it crashed on a later sort).
    async with bsonic.testing.memory_client() as client:
        things = client.collection("things")
        await things.insert_one({"_id": 1, "a": 1})
        await things.insert_one({"_id": 2, "deep": bsonic.RawDocument(nested(150))})
        code = None
        try:
            await things.insert_one({"_id": 3, "deep": bsonic.RawDocument(nested(190))})
        except bsonic.WriteError as error:
            code = error.code
        assert code == 15, "a document with elements nested past 180 levels was stored"
        assert [item["_id"] async for item in things.find({}).sort("_id")] == [1, 2], "the collection stopped answering"


class Note(bsonic.Model, collection="notes"):
    body: Attr[str] = field(default="")


async def fixed_in_0_7_3() -> None:
    """Touches what 0.7.3 fixes in 0.7.2: an empty or_(), a problem in .errors, the in-memory MongoDB's refusals."""
    async with bsonic.testing.memory_client() as client:
        await Note(body="kept").create(client)
        # or_() of no conditions matches no document (it raised ValueError), and goes away in a |.
        assert await Note.find(client, bsonic.or_()).count() == 0
        assert await Note.find(client, (Note.body == "kept") | bsonic.or_()).count() == 1
        # A DocumentTooLargeError lists its problem in .errors (it was empty).
        problems: tuple[bsonic.FieldError, ...] = ()
        try:
            await Note(body="x" * (17 * 1024 * 1024)).create(client)
        except bsonic.DocumentTooLargeError as error:
            problems = tuple(error.errors)
        assert [problem.path for problem in problems] == ["__model__"], problems
        # The in-memory MongoDB refuses a string that is not valid UTF-8 (it stored it and then read it as missing).
        element = b"\x02s\x00\x03\x00\x00\x00\xff\xfe\x00"
        invalid = bsonic.RawDocument((len(element) + 5).to_bytes(4, "little") + element + b"\x00")
        things = client.collection("things")
        try:
            await things.insert_one({"_id": 1, "d": invalid})
        except bsonic.UnsupportedFeatureError:
            pass
        else:
            raise AssertionError("the in-memory MongoDB stored a string that is not valid UTF-8")
        # An unknown stage is refused with the server's code even after a stage the in-memory MongoDB does not run.
        code = None
        try:
            await things.aggregate([{"$out": "o"}, {"$nope": {}}]).to_list()
        except bsonic.CommandError as error:
            code = error.code
        assert code == 40324, code


async def refused_connecting(uri: str, username: str | None = None, password: str | None = None) -> bsonic.BsonicError:
    """The error of a client of `uri` that pings no server: nothing listens on port 1."""
    try:
        async with bsonic.Client(uri, username=username, password=password, server_selection_timeout=0.2) as client:
            await client.ping()
    except bsonic.BsonicError as error:
        return error
    raise AssertionError(f"a client of {uri} answered a ping")


async def fixed_in_0_7_4() -> None:
    """Touches what 0.7.4 fixes in 0.7.3: TLS options and files, keyword credentials, the in-memory MongoDB's bounds."""
    # TLS options bsonic's TLS has no use for are refused by name (the driver's message named another option).
    for option in ("tlsAllowInvalidHostnames", "tlsDisableOCSPEndpointCheck"):
        error = await refused_connecting(f"mongodb://127.0.0.1:1/?tls=true&{option}=true")
        assert isinstance(error, bsonic.ConfigurationError), error
        assert f"{option} is not supported" in str(error), error
    # A TLS file that cannot be read is a ConfigurationError that names it: a missing client certificate was a
    # retryable NetworkError, and a directory as tlsCAFile refused every server.
    with tempfile.TemporaryDirectory() as directory:
        for option, path in (("tlsCertificateKeyFile", Path(directory, "missing.pem")), ("tlsCAFile", Path(directory))):
            error = await refused_connecting(f"mongodb://127.0.0.1:1/?tls=true&{option}={path}")
            assert isinstance(error, bsonic.ConfigurationError), error
            assert not error.retryable, error
            assert str(path) in str(error), error
    # Credentials given as keywords take the string's authMechanism (it was refused: "No username provided").
    error = await refused_connecting(
        "mongodb://127.0.0.1:1/?authMechanism=SCRAM-SHA-1&authSource=app", username="ada", password="s3cret"
    )
    assert isinstance(error, bsonic.ServerSelectionError), error
    assert "s3cret" not in str(error), error
    # The in-memory MongoDB refuses as servers do what it answered, and what would have aborted the process.
    mib = 1024 * 1024
    async with bsonic.testing.memory_client() as client:
        pages = client.collection("pages")
        await pages.insert_many([{"_id": n, "text": "x" * mib} for n in range(110)])
        for pipeline, allow_disk_use, code in (
            ([{"$match": {"_id": 0}}, {"$project": {"copies": ["$text"] * 17}}], None, 10334),  # a result over 16 MiB
            ([{"$sort": {"_id": -1}}, {"$project": {"_id": 1}}], False, 292),  # 110 MiB to sort without disk use
            ([{"$group": {"_id": None, "texts": {"$push": "$text"}}}], None, 146),  # a $push of 110 MiB
        ):
            refused = None
            try:
                await pages.aggregate(pipeline, allow_disk_use=allow_disk_use).to_list()
            except bsonic.CommandError as error:
                refused = error.code
            assert refused == code, (pipeline, refused)
        assert len(await pages.aggregate([{"$sort": {"_id": -1}}, {"$project": {"_id": 1}}]).to_list()) == 110


async def fixed_in_0_7_5() -> None:
    """Touches what 0.7.5 fixes in 0.7.4: MONGODB-X509 with a user named, finds servers refuse."""
    # MONGODB-X509 with a user named is refused with what to do (each connection failed to authenticate).
    error = await refused_connecting("mongodb://127.0.0.1:1/?authMechanism=MONGODB-X509&tls=true", username="CN=a")
    assert isinstance(error, bsonic.ConfigurationError), error
    assert "leave the user out" in str(error), error
    mib = 1024 * 1024
    async with bsonic.testing.memory_client() as client:
        database = client.database("smoke")
        pages = database.collection("pages")
        await pages.insert_many([{"_id": n, "n": -n, "text": "x" * mib} for n in range(110)])
        # A find whose sort holds more than 100 MiB without disk use is refused (it sorted them all).
        refused = None
        try:
            await pages.find({}, allow_disk_use=False).sort("text").to_list()
        except bsonic.CommandError as error:
            refused = error.code
        assert refused == 292, refused
        # ... unless what it keeps is under 100 MiB, or an index gives the order, as on a server.
        assert len(await pages.find({}, allow_disk_use=False).sort("text").limit(5).to_list()) == 5
        await pages.create_index("n")
        assert len(await pages.find({}, allow_disk_use=False).sort("n").to_list()) == 110
        # A find of a view that would return a document over 16 MiB is refused (it returned it).
        view = [{"$match": {"_id": 0}}, {"$set": {"copies": ["$text"] * 17}}]
        await database.command({"create": "copies", "viewOn": "pages", "pipeline": view})
        refused = None
        try:
            await database.collection("copies").find({}).to_list()
        except bsonic.CommandError as error:
            refused = error.code
        assert refused == 10334, refused


# The TLS check's certificates (ECDSA P-256, valid 2025-2125; made with openssl for this test only,
# never used anywhere else): a CA, the server's certificate for 127.0.0.1 and localhost that it
# signed, the server's key, and another CA that signed nothing here.
CA_PEM = """\
-----BEGIN CERTIFICATE-----
MIIBiTCCATCgAwIBAgIUWDyairin5V71WE2RYx3mAsop/i4wCgYIKoZIzj0EAwIw
IjEgMB4GA1UEAwwXYnNvbmljIHNtb2tlIHRlc3QgY2EgQ0EwIBcNMjUwMTAxMDAw
MDAwWhgPMjEyNTAxMDEwMDAwMDBaMCIxIDAeBgNVBAMMF2Jzb25pYyBzbW9rZSB0
ZXN0IGNhIENBMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAERhRab7TwRzg8Vui2
chUYVYdX9C42FM756R5v0me1zslBu4ozgYiq11PJhTt4/gT5NTyjPYeVk8tI7Yd1
14bVj6NCMEAwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAgQwHQYDVR0O
BBYEFOPSPdQXtxD+e04+XIuAZlDJgtwpMAoGCCqGSM49BAMCA0cAMEQCIE4u/sHj
t0zs39pxCKhjS1H7dv/iwMwq38gxkvzrzz6yAiBeHJXqCDk3jY2qnDcLSDePY6Va
OtOG6YXfYxNUBKxQcw==
-----END CERTIFICATE-----
"""
OTHER_CA_PEM = """\
-----BEGIN CERTIFICATE-----
MIIBkTCCATagAwIBAgIUH/QSRDsIpf+jBvf5tp+fP+xOlFEwCgYIKoZIzj0EAwIw
JTEjMCEGA1UEAwwaYnNvbmljIHNtb2tlIHRlc3Qgb3RoZXIgQ0EwIBcNMjUwMTAx
MDAwMDAwWhgPMjEyNTAxMDEwMDAwMDBaMCUxIzAhBgNVBAMMGmJzb25pYyBzbW9r
ZSB0ZXN0IG90aGVyIENBMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEHj2qohce
EqpRm5zyFGyrUCU2O06cEdQBWsIWWRax07T76dJsqEk5Xo7CHjMHy/Yf1Iusmka1
9bqmXdJnAfH/9KNCMEAwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAgQw
HQYDVR0OBBYEFLbhBGmoZ0p24BDIksk+qeOA0c75MAoGCCqGSM49BAMCA0kAMEYC
IQDtZiFOH+UlP/dWPLIV+4tZTz2AoqSPyv8h+p1+jznGkwIhAJ3UWISVB8g+kBQy
eFDlvVF6Z6y/rofPmuVhVFBBv5+D
-----END CERTIFICATE-----
"""
SERVER_PEM = """\
-----BEGIN CERTIFICATE-----
MIIBuTCCAWCgAwIBAgIBAjAKBggqhkjOPQQDAjAiMSAwHgYDVQQDDBdic29uaWMg
c21va2UgdGVzdCBjYSBDQTAgFw0yNTAxMDEwMDAwMDBaGA8yMTI1MDEwMTAwMDAw
MFowFDESMBAGA1UEAwwJbG9jYWxob3N0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcD
QgAE3uFy3l/1Ges8O4ROjZQpGDWcInHx58oVTPkVDZPDj9BpLWLN4MWOm1PgxaXB
6yGNSoNLCLQlJTC/khpUCnpS36OBkjCBjzAMBgNVHRMBAf8EAjAAMA4GA1UdDwEB
/wQEAwIHgDATBgNVHSUEDDAKBggrBgEFBQcDATAaBgNVHREEEzARgglsb2NhbGhv
c3SHBH8AAAEwHQYDVR0OBBYEFPOuYdrK2Y58nXgQ4sIgxrWSdq6zMB8GA1UdIwQY
MBaAFOPSPdQXtxD+e04+XIuAZlDJgtwpMAoGCCqGSM49BAMCA0cAMEQCIFqs4Hy5
xLEQcetXE0XMjc8GBnjYnO1tW7aabLzlbiU6AiB+NBhle6kmWbC123hOt3cqHDLm
nibDkfIoMRVpFCT5TA==
-----END CERTIFICATE-----
"""
SERVER_KEY_PEM = """\
-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgMybaadbX2PWw2P6V
SuLjajnRWT3HuN562qk56uPCmOihRANCAATe4XLeX/UZ6zw7hE6NlCkYNZwicfHn
yhVM+RUNk8OP0GktYs3gxY6bU+DFpcHrIY1Kg0sItCUlML+SGlQKelLf
-----END PRIVATE KEY-----
"""


def bson(document: dict[str, bool | int | float | str]) -> bytes:
    """The BSON of a flat document of booleans, int32s, doubles and strings, for the TLS check's server."""
    body = b""
    for name, value in document.items():
        key = name.encode() + b"\x00"
        if isinstance(value, bool):
            body += b"\x08" + key + (b"\x01" if value else b"\x00")
        elif isinstance(value, int):
            body += b"\x10" + key + struct.pack("<i", value)
        elif isinstance(value, float):
            body += b"\x01" + key + struct.pack("<d", value)
        else:
            text = value.encode() + b"\x00"
            body += b"\x02" + key + struct.pack("<i", len(text)) + text
    return struct.pack("<i", len(body) + 5) + body + b"\x00"


class TlsServer:
    """A server on the loopback interface that speaks MongoDB's wire protocol over TLS, just enough.

    It answers ``hello`` (and the legacy ``isMaster``) as a MongoDB 7.0 standalone server and every
    other command with ``{ok: 1}``, and records the commands it got and the handshakes that failed.
    """

    HELLO = bson(
        {
            "isWritablePrimary": True,
            "maxBsonObjectSize": 16 * 1024 * 1024,
            "maxMessageSizeBytes": 48_000_000,
            "maxWriteBatchSize": 100_000,
            "logicalSessionTimeoutMinutes": 30,
            "connectionId": 1,
            "minWireVersion": 0,
            "maxWireVersion": 21,
            "ok": 1.0,
        }
    )
    OK = bson({"ok": 1.0})

    def __init__(self, directory: Path) -> None:
        certificate, key = directory / "server.pem", directory / "server.key"
        certificate.write_text(SERVER_PEM)
        key.write_text(SERVER_KEY_PEM)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certificate, key)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self.commands: list[str] = []
        self.refused: list[str] = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:  # closed
                return
            threading.Thread(target=self.serve, args=(connection,), daemon=True).start()

    def serve(self, connection: socket.socket) -> None:
        def read(size: int) -> bytes:
            data = b""
            while len(data) < size and (chunk := tls.recv(size - len(data))):
                data += chunk
            return data

        try:
            with self.context.wrap_socket(connection, server_side=True) as tls:
                while len(header := read(16)) == 16:
                    length, request_id, _, opcode = struct.unpack("<iiii", header)
                    body = read(length - 16)
                    assert opcode == 2013, f"OP_MSG only, got opcode {opcode}"
                    # Flags (4 bytes), the section's kind (1), the command's length (4) and its
                    # first element's type (1), then the command's name.
                    name = body[10 : body.index(b"\x00", 10)].decode()
                    self.commands.append(name)
                    reply = struct.pack("<I", 0) + b"\x00" + (self.HELLO if name in ("hello", "isMaster") else self.OK)
                    tls.sendall(struct.pack("<iiii", 16 + len(reply), 0, request_id, 2013) + reply)
        except ssl.SSLError as error:
            self.refused.append(str(error))
        except OSError:  # the client went away
            pass

    def close(self) -> None:
        self.listener.close()


async def tls_on_the_bundled_crypto_provider() -> None:
    """The client's TLS (rustls, on the crypto provider the wheel builds in) on a server of this test.

    A handshake that completes needs the provider's key exchange and its signatures (the server's
    ECDSA proof of its key, the CA's signature of the server's certificate): a ping goes through.
    A server whose certificate another CA signed is refused.
    """
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name)
        (directory / "ca.pem").write_text(CA_PEM)
        (directory / "other-ca.pem").write_text(OTHER_CA_PEM)
        server = TlsServer(directory)
        try:

            def uri(ca: str) -> str:
                path = quote(str(directory / ca), safe="")
                return f"mongodb://127.0.0.1:{server.port}/?tls=true&directConnection=true&tlsCAFile={path}"

            async with bsonic.Client(uri("ca.pem"), server_selection_timeout=10) as client:
                await client.ping()
            assert "ping" in server.commands, server.commands
            assert not server.refused, server.refused
            error: BaseException | None = None
            async with bsonic.Client(uri("other-ca.pem"), server_selection_timeout=1) as client:
                try:
                    await client.ping()
                except bsonic.ServerSelectionError as raised:
                    error = raised
            assert error is not None, "a server whose certificate an unknown CA signed was trusted"
            assert "invalid peer certificate" in str(error), error
        finally:
            server.close()


async def validated_read_is_saved() -> None:
    """A validator that changes a value on a read: save() writes it, and bsonic.changed() lists it."""
    from pydantic import field_validator

    class Coupon(bsonic.PydanticModel, collection="coupons"):
        code: str

        @field_validator("code")
        @classmethod
        def upper(cls, value: str) -> str:
            return value.upper()

    async with bsonic.testing.memory_client() as client:
        key = bsonic.ObjectId()
        await client.collection("coupons").insert_one({"_id": key, "code": "a1"})
        coupon = await Coupon.get_or_raise(client, key)
        assert coupon.code == "A1"
        assert bsonic.changed(coupon) == {"code"}, bsonic.changed(coupon)
        await coupon.save()
        assert (await client.collection("coupons").find_one({"_id": key}) or {}).get("code") == "A1"
        assert bsonic.changed(coupon) == frozenset()


async def ensure_indexes_command() -> None:
    """`bsonic ensure-indexes` plans, creates and verifies the indexes of the models of a module."""
    from bsonic import __main__ as command

    with tempfile.TemporaryDirectory() as directory:
        write_module(directory)
        sys.path.insert(0, directory)
        try:
            async with bsonic.testing.memory_client() as client:
                for options, status, text in (
                    ({"plan": True}, command.DIFFERS, "create"),
                    ({}, command.IN_SYNC, "created"),
                    ({"verify": True, "strict": True}, command.IN_SYNC, ""),
                    ({"plan": True}, command.IN_SYNC, ""),
                ):
                    out, err = io.StringIO(), io.StringIO()
                    code = await command.ensure_indexes(client, ["smoke_indexed_models"], out=out, err=err, **options)
                    assert code == status, (options, code, out.getvalue(), err.getvalue())
                    assert text in out.getvalue(), (options, out.getvalue())
                    assert "smoke_handles" in out.getvalue() or not text, out.getvalue()
        finally:
            sys.path.remove(directory)
            sys.modules.pop("smoke_indexed_models", None)


def write_module(directory: str) -> None:
    Path(directory, "smoke_indexed_models.py").write_text(
        "from __future__ import annotations\n"
        "import bsonic\n"
        "from bsonic import Attr, field\n\n\n"
        'class Handle(bsonic.Model, collection="smoke_handles"):\n'
        "    name: Attr[str] = field(unique=True)\n",
        encoding="utf-8",
    )


def ensure_indexes_line() -> None:
    """The command line of `bsonic ensure-indexes`: its help, and the exit status 2 of a run that cannot start."""
    from bsonic import __main__ as command

    environment = {name: value for name, value in os.environ.items() if name != command.URI_ENV}
    helped = subprocess.run(
        [sys.executable, "-I", "-m", "bsonic", "ensure-indexes", "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "--plan" in helped, helped
    assert "--verify" in helped, helped
    started = subprocess.run(
        [sys.executable, "-I", "-m", "bsonic", "ensure-indexes", "smoke_indexed_models"],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert started.returncode == 2, (started.returncode, started.stderr)
    assert command.URI_ENV in started.stderr, started.stderr


def main(argv: list[str]) -> None:
    assert bsonic.__version__ == _core.CORE_VERSION, (_core.CORE_VERSION, bsonic.__version__)
    # The wheel is the one built for this interpreter (version-specific, not abi3).
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    assert (_core.__file__ or "").endswith(f"_core{suffix}"), (_core.__file__, suffix)
    # Free-threaded interpreters keep running without the GIL: an extension that needs it would
    # turn it back on when imported.
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    if free_threaded and sys.version_info >= (3, 13):  # free-threaded builds start at 3.13
        assert not sys._is_gil_enabled(), "importing bsonic turned the GIL on"
    running = f"{sys.version_info.major}.{sys.version_info.minor}{'t' if free_threaded else ''}"
    if argv:
        assert running == argv[0], f"the smoke test of the Python {argv[0]} wheel runs on Python {running}"
    # What type checkers and agents read ships with the package.
    package = resources.files("bsonic")
    for name in ("py.typed", "_core.pyi", "AGENT_GUIDE.md"):
        assert package.joinpath(name).is_file(), f"the wheel lacks bsonic/{name}"
    # The `bsonic` command is installed, and prints the version and the usage guide.
    command = Path(sysconfig.get_path("scripts"), "bsonic.exe" if sys.platform == "win32" else "bsonic")
    assert command.is_file(), f"the wheel did not install the bsonic command ({command})"
    version = subprocess.run([command, "version"], capture_output=True, text=True, check=True).stdout
    assert version.startswith(f"bsonic {bsonic.__version__} "), version

    def guide_page(*arguments: str) -> str:
        return subprocess.run(
            [sys.executable, "-I", "-m", "bsonic", "guide", *arguments],
            capture_output=True,
            encoding="utf-8",
            check=True,
        ).stdout

    usage = package.joinpath("AGENT_GUIDE.md").read_text(encoding="utf-8")
    assert guide_page("usage") == usage
    assert guide_page().endswith(usage), "a bare `bsonic guide` prints the usage guide, as 0.2.0 did"
    # The guides, the reference, the skill and the maps ship too, and `bsonic guide` lists and prints them.
    pages = guide_page("--list")
    for name, heading in (
        ("patterns", "# Application patterns"),
        ("errors", "# Errors"),
        ("skill", "---\nname: bsonic"),
        ("llms", "# bsonic"),
        ("index", "# bsonic documentation"),
    ):
        assert f"\n  {name} " in pages, pages
        assert guide_page(name).startswith(heading), (name, guide_page(name)[:100])
    assert guide_page("patterns#soft-deletes").startswith("## Soft deletes"), guide_page("patterns#soft-deletes")[:100]
    assert guide_page("gridfs").startswith("# "), guide_page("gridfs")[:100]
    assert "](../" not in guide_page("modeling"), "a link of a shipped page still leads to the repository's files"
    asyncio.run(models())
    asyncio.run(features())
    asyncio.run(new_features())
    asyncio.run(newer_features())
    asyncio.run(latest_features())
    asyncio.run(newest_features())
    asyncio.run(added_in_0_7_0())
    asyncio.run(fixed_in_0_7_1())
    asyncio.run(fixed_in_0_7_2())
    asyncio.run(fixed_in_0_7_3())
    asyncio.run(fixed_in_0_7_4())
    asyncio.run(fixed_in_0_7_5())
    asyncio.run(tls_on_the_bundled_crypto_provider())
    asyncio.run(ensure_indexes_command())
    ensure_indexes_line()
    if free_threaded and sys.version_info >= (3, 13):
        assert not sys._is_gil_enabled(), "using bsonic turned the GIL on"
    python = sys.version.split()[0] + ("t, without the GIL" if free_threaded else "")
    print(f"bsonic {bsonic.__version__} OK on {platform.system()} {platform.machine()} Python {python}")


if __name__ == "__main__":
    main(sys.argv[1:])
