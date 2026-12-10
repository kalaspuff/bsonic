"""What type checkers infer for pydantic models (``bsonic.PydanticModel``) (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, assert_type

from pydantic import BaseModel, Field, ValidationInfo, computed_field

import bsonic
from bsonic import Attr, Query, Repository, UpdateAction
from bsonic.expressions import Condition, Path


class Address(BaseModel):
    street: str
    city: str = "Oslo"


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    display_name: str = Field(default="", alias="displayName")
    visits: int = Field(default=0, ge=0)
    tags: list[str] = Field(default_factory=list)
    address: Address | None = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city = bsonic.Index("address.city")


class Country(bsonic.PydanticModel, collection="countries"):
    # pyright wants `= Field()` on a field without a default that overrides one with a default.
    id: Annotated[str, bsonic.Id()] = Field()
    name: str


def construction() -> None:
    customer = Customer(email="ada@example.com", name="Ada")
    assert_type(customer, Customer)
    Customer(email="ada@example.com", name="Ada", displayName="A", visits=1, address=Address(street="Main 1"))
    Country(id="SE", name="Sweden")
    Customer(name="Ada")  # type: ignore[call-arg]
    Customer(email="ada@example.com", name="Ada", address="Main 1")  # type: ignore[arg-type]
    Country(id=1, name="Sweden")  # type: ignore[arg-type]


def instances(customer: Customer, country: Country) -> None:
    assert_type(customer.id, Any)  # see bsonic.PydanticModel.id
    assert_type(country.id, str)
    assert_type(customer.email, str)
    assert_type(customer.address, Address | None)
    assert_type(customer.created_at, datetime | None)
    assert_type(customer.is_loaded, bool)
    customer.visits = 2
    customer.visits = "2"  # type: ignore[assignment]
    assert_type(customer.to_document(), dict[str, Any])
    assert_type(Customer.from_document({}), Customer)
    assert_type(bsonic.undeclared(customer), dict[str, Any])
    assert_type(customer.model_dump(), dict[str, Any])


def paths() -> None:
    # Type checkers see pydantic's class attributes: the fields' values.
    assert_type(Customer.email, str)
    assert_type(bsonic.attr(Customer.email), Attr[str])
    assert_type(bsonic.attr(Customer.visits), Attr[int])
    assert_type(bsonic.attr(Customer.email) == "ada@example.com", Condition)
    assert_type(bsonic.attr(Customer.visits) >= 1, Condition)
    assert_type(bsonic.attr(Customer.tags).contains("vip"), Condition)
    assert_type(bsonic.attr(Customer.address).city, Path[Any])
    assert_type(bsonic.attr(Customer.visits).increment(), UpdateAction)
    assert_type(bsonic.attr(Customer.name).set("Ada"), UpdateAction)
    _ = bsonic.attr(Customer.visits) >= "1"  # type: ignore[operator]
    bsonic.attr(Customer.name).set(1)  # type: ignore[arg-type]
    bsonic.attr(Customer.visits).increment("1")  # type: ignore[call-overload]


async def persistence(client: bsonic.Client, customer: Customer, customer_id: bsonic.ObjectId) -> None:
    customers = client.model(Customer)
    assert_type(customers, Repository[Customer])
    assert_type(await customers.get(customer_id), Customer | None)
    assert_type(await customers.create(Customer(email="a@example.com", name="A")), Customer)
    assert_type(await Customer.create(client, email="a@example.com", name="A"), Customer)
    assert_type(await Customer.get(client, customer_id), Customer | None)
    assert_type(await Customer.get_or_raise(client, customer_id), Customer)
    await Customer.delete(client, customer_id)  # type: ignore[call-overload]
    assert_type(Customer.find(client, bsonic.attr(Customer.visits) >= 1), Query[Customer])
    assert_type(await customer.save(), Customer)
    assert_type(await customer.increment(bsonic.attr(Customer.visits), 2), Customer)
    assert_type(await customer.add(bsonic.attr(Customer.tags), "vip"), Customer)
    assert_type(await customer.refresh(), Customer)
    assert_type(await customer.delete(), Customer | None)
    assert_type(await customer.delete(returning=False), bool)
    assert_type(await client.ensure_indexes(Customer), bsonic.IndexReport)
    await Customer.create(client, email="a@example.com")  # type: ignore[call-overload]
    # Without a client (bsonic.use(), bsonic.set_default_client()): the same results and refusals.
    assert_type(await Customer.create(email="a@example.com", name="A"), Customer)
    assert_type(await Customer(email="a@example.com", name="A").create(), Customer)
    assert_type(await Customer.get(customer_id), Customer | None)
    assert_type(Customer.find(bsonic.attr(Customer.visits) >= 1), Query[Customer])
    await Customer.create(email="a@example.com")  # type: ignore[call-overload]
    await Customer.create(email="a@example.com", name=3)  # type: ignore[call-overload]
    await customer.increment(bsonic.attr(Customer.name))  # type: ignore[arg-type]
    client.model(Address)  # type: ignore[type-var]


class Item(bsonic.PydanticModel, collection="items"):
    sku: Annotated[str, bsonic.Id()]
    name: str


class Member(bsonic.PydanticModel, collection="members"):
    internal_id: Annotated[bsonic.ObjectId, bsonic.StoredName("_id")] = Field(default_factory=bsonic.ObjectId)
    id: Annotated[str, bsonic.Unique()] = Field()  # an ordinary field: the id is internal_id


async def ids_of_other_names(client: bsonic.Client, item: Item, member: Member) -> None:
    assert_type(Item(sku="lamp", name="Lamp"), Item)
    assert_type(item.sku, str)
    assert_type(member.internal_id, bsonic.ObjectId)
    assert_type(member.id, str)
    assert_type(bsonic.attr(Item.sku), Attr[str])
    assert_type(bsonic.attr(Member.id) == "m-1", Condition)
    assert_type(await Item.get(client, "lamp"), Item | None)
    assert_type(await Member.get(client, member.internal_id), Member | None)
    assert_type(await Member.find(client).ids(), list[Any])
    assert_type(await Member.find(client).ids(bsonic.attr(Member.internal_id)), list[bsonic.ObjectId])
    Item(sku=1, name="Lamp")  # type: ignore[arg-type]


# ---- binary data with a subtype -------------------------------------------------------------------


class Attachment(bsonic.PydanticModel, collection="attachments"):
    data: bsonic.Binary
    digest: Annotated[bsonic.Binary | None, bsonic.BinaryOptions(subtype=5, max_length=16)] = None


def binary(attachment: Attachment) -> None:
    assert_type(attachment.data, bsonic.Binary)
    assert_type(attachment.digest, bsonic.Binary | None)
    assert_type(Attachment(data=bsonic.Binary(b"x", 5)), Attachment)
    bsonic.BinaryOptions(subtype="5")  # type: ignore[arg-type]


# ---- None left out of stored documents -----------------------------------------------------------------


class Nickname(bsonic.PydanticModel, collection="nicknames", store_none=False):
    nickname: str | None = None
    bio: Annotated[str | None, bsonic.StoreNone(True)] = None


def nicknames(nickname: Nickname) -> None:
    assert_type(nickname.nickname, str | None)
    assert_type(bsonic.StoreNone(False).store, bool)
    Nickname(nickname=1)  # type: ignore[arg-type]


# ---- datetimes stored as epoch milliseconds ------------------------------------------------------


class Measurement(bsonic.PydanticModel, collection="measurements"):
    at: Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())]
    created: Annotated[datetime | None, bsonic.CreatedAt(), bsonic.UseCodec(bsonic.EpochMillisCodec())] = None
    seen: Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())] = Field(
        default_factory=bsonic.EpochMillisCodec.now
    )


async def epoch_millis(client: bsonic.Client, measurement: Measurement, since: datetime) -> None:
    assert_type(measurement.at, datetime)
    assert_type(measurement.created, datetime | None)
    assert_type(measurement.seen, datetime)
    assert_type(Measurement(at=bsonic.EpochMillisCodec.now()), Measurement)
    assert_type(await Measurement.find(client, bsonic.attr(Measurement.at) >= since).all(), list[Measurement])
    _ = bsonic.attr(Measurement.at) >= 1714559415123  # type: ignore[operator]


# ---- unions of models told apart by their Literal tags (no discriminator) -----------------------


class Card(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class Transfer(BaseModel):
    kind: Literal["transfer"] = "transfer"
    iban: str


class Payment(bsonic.PydanticModel, collection="payments"):
    method: Card | Transfer
    history: list[Card | Transfer] = Field(default_factory=list)


async def inferred_discriminators(client: bsonic.Client, payment: Payment) -> None:
    assert_type(Payment(method=Card(last4="4242")), Payment)
    assert_type(payment.method, Card | Transfer)
    assert_type(bsonic.attr(Payment.history), Attr[list[Card | Transfer]])
    assert_type(await Payment.find(client).all(), list[Payment])
    Payment(method="card")  # type: ignore[arg-type]


class Post(bsonic.PydanticModel, collection="posts"):
    title: str

    @computed_field
    @bsonic.stored(index=True)
    def slug(self) -> str:
        return self.title.lower()


async def stored_properties(client: bsonic.Client, post: Post) -> None:
    assert_type(Post.slug, Attr[str])
    assert_type(post.slug, str)
    assert_type(bsonic.attr(Post.slug), Attr[str])
    assert_type(Post.slug == "hello", Condition)
    assert_type(await Post.find(client, Post.slug == "hello").all(), list[Post])
    assert_type(bsonic.changed(post), frozenset[str])


def stored_validation(info: ValidationInfo) -> None:
    # A validator tells bsonic's reads and revalidations from construction (#318).
    assert_type(bsonic.is_stored_validation(info), bool)
    bsonic.is_stored_validation({})  # type: ignore[arg-type]


async def find_one_of_pydantic_models(client: bsonic.Client) -> None:
    assert_type(await Customer.find_one(client, bsonic.attr(Customer.name) == "Ada"), Customer | None)


# ---- a union of references in a plain pydantic model, marked bsonic.RefUnion() (#387) --------------


class Pin(BaseModel):
    on: Annotated[bsonic.Ref[Customer] | bsonic.Ref[Country], bsonic.RefUnion()]
    also: list[Annotated[bsonic.Ref[Customer] | bsonic.Ref[Country], bsonic.RefUnion()]] = []


class Pinboard(bsonic.PydanticModel, collection="pinboards"):
    pin: Pin


def ref_union_marks(client: bsonic.Client, customer: Customer, country: Country) -> None:
    pin = Pin(on=bsonic.Ref(customer), also=[bsonic.Ref(country)])
    assert_type(pin.on, bsonic.Ref[Customer] | bsonic.Ref[Country])
    assert_type(pin.also, list[bsonic.Ref[Customer] | bsonic.Ref[Country]])
    on = bsonic.attr(Pinboard.pin).on
    assert_type(Pinboard.find(client, on == pin.on).join(on), Query[Pinboard])
