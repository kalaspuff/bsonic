"""What type checkers infer for models, embedded documents and their fields (``scripts/check_typing.py``)."""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal, assert_type, override

import bsonic
from bsonic import Attr, ObjectId, field
from bsonic.expressions import Path


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]
    age: Attr[int | None] = field(default=None, ge=0)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    color: Attr[Color] = field(default=Color.RED)
    mode: Attr[Literal["fast", "safe"]] = field(default="safe")
    amount: Attr[Decimal] = field(default=Decimal(0))
    key: Attr[uuid.UUID] = field(default_factory=uuid.uuid4)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


class Country(bsonic.Model, collection="countries", database="geo"):
    id: Attr[str] = bsonic.id_field()
    name: Attr[str]


class Typed(bsonic.Model, collection="typed"):
    id: Attr[ObjectId] = bsonic.id_field(default_factory=ObjectId)


class Base(bsonic.Model, abstract=True):
    title: Attr[str]


class Article(Base, collection="articles", undeclared="forbid"):
    body: Attr[str] = field(default="")


class Nickname(bsonic.Model, collection="nicknames", store_none=False):
    nickname: Attr[str | None] = field(default=None)
    bio: Attr[str | None] = field(default=None, store_none=True)


class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[Decimal]


class Card(Payment, entity="card"):
    last4: Attr[str]


class Blob(bsonic.Model, collection="blobs"):
    digest: Attr[bsonic.Binary] = field(subtype=5, min_length=16, max_length=16)
    extra: Attr[bsonic.Binary | None] = field(default=None, subtype=(0, 128))


def binaries(blob: Blob) -> None:
    Blob(digest=bsonic.Binary(b"\x00" * 16, 5))
    Blob(digest=b"\x00" * 16)  # type: ignore[arg-type]
    assert_type(blob.digest, bsonic.Binary)
    assert_type(blob.extra, bsonic.Binary | None)
    assert_type(Blob.digest, Attr[bsonic.Binary])


class Lease(bsonic.Model, collection="leases"):
    start: Attr[datetime]
    days: Attr[int] = field(default=30)
    end: Attr[datetime] = field(default_factory=lambda values: values["start"] + timedelta(days=values["days"]))
    renewed: Attr[datetime | None] = bsonic.ttl(default_factory=lambda values: values["end"])
    reference: Attr[str] = field(default_factory=lambda: "none")
    token: Attr[uuid.UUID] = field(default_factory=uuid.uuid4)
    names: Attr[list[str]] = field(default_factory=list)
    mapping: Attr[dict[str, int]] = field(default_factory=lambda values: dict.fromkeys(values, 1))


def defaults() -> None:
    Lease(start=datetime.now(UTC))
    assert_type(Lease(start=datetime.now(UTC)).end, datetime)
    field(default_factory=lambda: 1)
    field(default_factory=lambda values: values["a"])
    field(default_factory=lambda values, other: values)  # type: ignore[arg-type]


def construction() -> None:
    user = User(email="ada@example.com", name="Ada")
    assert_type(user, User)
    User(email="ada@example.com", name="Ada", age=36, address=Address(street="Main 1"), tags=["a"])
    User(email="ada@example.com", name="Ada", color=Color.BLUE, mode="fast")
    Country(id="SE", name="Sweden")
    User(id=ObjectId(), email="ada@example.com", name="Ada")
    Typed(id=ObjectId())
    Typed()
    Article(title="t")
    Card(amount=Decimal(1), last4="4242")
    User(name="Ada")  # type: ignore[call-arg]
    User(email="ada@example.com", name="Ada", age="36")  # type: ignore[arg-type]
    User(email="ada@example.com", name="Ada", address={"street": "x"})  # type: ignore[arg-type]
    User(email="ada@example.com", name="Ada", mode="slow")  # type: ignore[arg-type]
    User(email="ada@example.com", name="Ada", nickname="A")  # type: ignore[call-arg]
    User(email="ada@example.com", name="Ada", created_at=datetime.now())  # type: ignore[call-arg]
    User(email="ada@example.com", name="Ada", version="v")  # type: ignore[call-arg]
    User("ada@example.com", "Ada")  # type: ignore[call-arg]
    Typed(id="5f1d7f1b2c3a4b5c6d7e8f90")  # type: ignore[arg-type]
    Country(name="Sweden")  # type: ignore[call-arg]


def instances(user: User, country: Country, card: Card) -> None:
    assert_type(user.id, Any)  # see bsonic.Model.id
    assert_type(user.email, str)
    assert_type(user.age, int | None)
    assert_type(user.address, Address | None)
    assert_type(user.tags, list[str])
    assert_type(user.color, Color)
    assert_type(user.mode, Literal["fast", "safe"])
    assert_type(user.created_at, datetime)
    assert_type(user.version, str)
    assert_type(country.id, str)
    assert_type(card.amount, Decimal)
    assert_type(card.last4, str)
    user.age = 37
    user.age = None
    user.tags = ["b"]
    user.age = "37"  # type: ignore[assignment]
    user.email = None  # type: ignore[assignment]
    country.id = 1  # type: ignore[assignment]


def paths() -> None:
    assert_type(User.age, Attr[int | None])
    assert_type(User.id, Attr[Any])
    assert_type(Typed.id, Attr[ObjectId])
    assert_type(Country.id, Attr[str])
    assert_type(User.address, Attr[Address | None])
    assert_type(Card.last4, Attr[str])
    assert_type(Card.amount, Attr[Decimal])
    assert_type(User.address.city, Path[Any])
    path: Path[int | None] = User.age
    wrong: Attr[str] = User.age  # type: ignore[assignment]
    del path, wrong


def methods(user: User, document: dict[str, Any]) -> None:
    assert_type(user.to_document(), dict[str, Any])
    assert_type(user.to_dict(), dict[str, Any])
    assert_type(User.from_document(document), User)
    assert_type(Card.from_document(document), Card)
    assert_type(user.copy(name="Grace"), User)
    assert_type(user.validate(), None)
    assert_type(bsonic.undeclared(user), dict[str, Any])
    assert_type(Address(street="x").to_document(), dict[str, Any])


class Hooks(bsonic.Model, collection="hooks"):
    starts: Attr[datetime]
    ends: Attr[datetime]

    @bsonic.validator
    def ordered(self) -> None:
        if self.ends < self.starts:
            raise ValueError("ends before starts")

    @bsonic.upgrade
    @classmethod
    def from_v1(cls, document: dict[str, Any]) -> dict[str, Any]:
        return document

    @bsonic.before_save
    async def stamp(self) -> None:
        pass


def hooks(instance: Hooks) -> None:
    assert_type(instance.ordered(), None)
    assert_type(Hooks.from_v1({}), dict[str, Any])


class Money:
    cents: int


class MoneyCodec(bsonic.Codec[Money]):
    @override
    def validate(self, value: object) -> Money:
        if not isinstance(value, Money):
            raise ValueError("expected Money")
        return value


class Invoice(bsonic.Model, collection="invoices"):
    total: Attr[Money] = field(codec=MoneyCodec())


def codecs(invoice: Invoice) -> None:
    assert_type(invoice.total, Money)
    assert_type(MoneyCodec().validate(1), Money)
    assert_type(bsonic.UUIDCodec(legacy="java").decode(b""), uuid.UUID)
    bsonic.UUIDCodec(legacy="ruby")  # type: ignore[arg-type]


class Stamp:
    """A type of the application's own, with its codec declared once on the class."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Stamp]]

    def __init__(self, ms: int) -> None:
        self.ms = ms


class StampCodec(bsonic.Codec[Stamp]):
    @override
    def encode(self, value: Stamp) -> int:
        return value.ms

    @override
    def decode(self, value: object) -> Stamp:
        assert isinstance(value, int)
        return Stamp(value)


Stamp.__bsonic_codec__ = StampCodec()


class Foreign:
    """A type the application does not own: its codec is registered."""


class ForeignCodec(bsonic.Codec[Foreign]):
    pass


bsonic.register_codec(Foreign, ForeignCodec())


class Visit(bsonic.Model, collection="visits"):
    at: Attr[Stamp]
    seen: Attr[list[Stamp]] = field(default_factory=list)
    origin: Attr[Foreign | None] = field(default=None)


def type_codecs(visit: Visit) -> None:
    assert_type(visit.at, Stamp)
    assert_type(visit.seen, list[Stamp])
    assert_type(Visit.at >= Stamp(5), bsonic.Condition)
    assert_type(Visit.seen.append([Stamp(6)]), bsonic.UpdateAction)
    assert_type(bsonic.register_codec(Stamp, StampCodec()), None)
    bsonic.register_codec(Foreign, StampCodec())  # type: ignore[misc]
    Stamp.__bsonic_codec__ = ForeignCodec()  # type: ignore[assignment]
    Visit(at=5)  # type: ignore[arg-type]


class Product(bsonic.Model, collection="products"):
    sku: Attr[str] = bsonic.id_field()
    name: Attr[str]


class Account(bsonic.Model, collection="accounts"):
    internal_id: Attr[ObjectId] = field(stored_name="_id", default_factory=ObjectId)
    id: Attr[str] = field(unique=True)  # an ordinary field: the id is internal_id


async def ids_of_other_names(client: bsonic.Client, product: Product, account: Account) -> None:
    assert_type(Product(sku="lamp", name="Lamp"), Product)
    assert_type(Account(id="acc-1"), Account)
    assert_type(Product.sku, Attr[str])
    assert_type(product.sku, str)
    assert_type(Account.internal_id, Attr[ObjectId])
    assert_type(account.internal_id, ObjectId)
    assert_type(Account.id, Attr[str])
    assert_type(account.id, str)
    assert_type(await Product.get(client, "lamp"), Product | None)
    assert_type(await Account.get(client, account.internal_id), Account | None)
    assert_type(await client.model(Product).get_or_raise("lamp"), Product)
    assert_type(await client.model(Product).batch_get(["lamp"]), list[Product])
    assert_type(await Product.find(client, Product.sku == "lamp").all(), list[Product])
    assert_type(await Account.find(client, Account.id == "acc-1").one(), Account)
    assert_type(await client.model(Product).find().distinct(Product.sku), list[str])
    assert_type(await client.model(Account).find().distinct(Account.internal_id), list[ObjectId])
    assert_type(await client.model(Account).find().ids(), list[Any])  # not list[str], the field id's type
    assert_type(await client.model(Account).find().ids(Account.internal_id), list[ObjectId])
    assert_type(await Product.find(client).ids(Product.sku), list[str])
    Product(name="Lamp")  # type: ignore[call-arg]
    Product(sku=1, name="Lamp")  # type: ignore[arg-type]
    account.id = 1  # type: ignore[assignment]


# ---- datetimes stored as epoch milliseconds ------------------------------------------------------


class Reading(bsonic.Model, collection="readings"):
    at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
    until: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
    seen: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=bsonic.EpochMillisCodec())
    created: Attr[datetime] = bsonic.created_at(codec=bsonic.EpochMillisCodec())
    updated: Attr[datetime] = bsonic.updated_at(codec=bsonic.EpochMillisCodec())


async def epoch_millis(client: bsonic.Client, reading: Reading, since: datetime) -> None:
    assert_type(Reading(at=since), Reading)
    assert_type(reading.at, datetime)
    assert_type(reading.created, datetime)
    assert_type(bsonic.EpochMillisCodec().encode(since), bsonic.Int64)
    assert_type(bsonic.EpochMillisCodec().decode(1714559415123), datetime)
    assert_type(bsonic.EpochMillisCodec.now(), datetime)
    assert_type(bsonic.EpochMillisCodec().now(), datetime)
    assert_type(reading.seen, datetime)
    assert_type(
        await Reading.find(client, Reading.at >= bsonic.EpochMillisCodec.now() - timedelta(hours=1)).all(),
        list[Reading],
    )
    assert_type(await Reading.find(client, Reading.at >= since).sort(Reading.created).all(), list[Reading])
    assert_type(await Reading.find(client, Reading.until == None).count(), int)  # noqa: E711
    _ = Reading.at >= 1714559415123  # type: ignore[operator]
    Reading(at=1714559415123)  # type: ignore[arg-type]
    bsonic.created_at(codec=bsonic.UUIDCodec(legacy="java"))  # type: ignore[arg-type]


# ---- unions of documents told apart by their Literal tags (no discriminator=) -------------------


class CardMethod(bsonic.Document):
    kind: Attr[Literal["card"]] = field(default="card")
    last4: Attr[str]


class TransferMethod(bsonic.Document):
    kind: Attr[Literal["transfer"]] = field(default="transfer")
    iban: Attr[str]


class Purchase(bsonic.Model, collection="purchases"):
    method: Attr[CardMethod | TransferMethod]
    history: Attr[list[CardMethod | TransferMethod]] = field(default_factory=list)


async def inferred_discriminators(client: bsonic.Client, purchase: Purchase) -> None:
    assert_type(Purchase(method=CardMethod(last4="4242")), Purchase)
    assert_type(purchase.method, CardMethod | TransferMethod)
    assert_type(purchase.history, list[CardMethod | TransferMethod])
    if isinstance(purchase.method, CardMethod):
        assert_type(purchase.method.kind, Literal["card"])
    assert_type(await Purchase.find(client, Purchase.history.contains(CardMethod(last4="4242"))).all(), list[Purchase])
    Purchase(method="card")  # type: ignore[arg-type]


# ---- a union of documents told apart by a function that returns the class ---------------------------


def method_of(document: dict[str, Any]) -> type:
    return CardMethod if "last4" in document else TransferMethod


class Refund(bsonic.Model, collection="refunds"):
    method: Attr[CardMethod | TransferMethod] = field(discriminator=method_of)
    history: Attr[list[CardMethod | TransferMethod]] = field(default_factory=list, discriminator=method_of)


def function_discriminators(refund: Refund) -> None:
    assert_type(refund.method, CardMethod | TransferMethod)
    assert_type(refund.history, list[CardMethod | TransferMethod])
    field(discriminator=lambda document: CardMethod)
    field(discriminator=1)  # type: ignore[arg-type]


# ---- a union of documents whose member another field chooses (chosen_by=) ----------------------------


class Payout(bsonic.Model, collection="payouts"):
    via: Attr[Literal["card", "transfer"]]
    method: Attr[CardMethod | TransferMethod] = field(
        chosen_by=("via", {"card": CardMethod, "transfer": TransferMethod})
    )


def chosen_by_a_field(payout: Payout) -> None:
    assert_type(payout.method, CardMethod | TransferMethod)
    assert_type(Payout(via="card", method=CardMethod(last4="4242")), Payout)
    assert_type(Payout.method.set(TransferMethod(iban="x")), bsonic.UpdateAction)
    field(chosen_by="via")  # type: ignore[arg-type]


class VersionedPayout(bsonic.Model, collection="payouts"):
    version: Attr[int] = field(default=1)  # an int that chooses: the mapping's keys are its values
    method: Attr[CardMethod | TransferMethod] = field(chosen_by=("version", {1: CardMethod, 2: TransferMethod}))


def chosen_by_an_int(payout: VersionedPayout) -> None:
    assert_type(payout.version, int)
    assert_type(payout.method, CardMethod | TransferMethod)
    assert_type(VersionedPayout(version=2, method=TransferMethod(iban="x")), VersionedPayout)
    assert_type(VersionedPayout.version.set(2), bsonic.UpdateAction)


class Essay(bsonic.Model, collection="essays"):
    title: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)

    @bsonic.stored
    def slug(self) -> str:
        return self.title.lower()

    @bsonic.stored(unique=True, stored_name="n")
    def tag_count(self) -> int:
        return len(self.tags)


async def stored_properties(client: bsonic.Client, essay: Essay) -> None:
    assert_type(Essay.slug, Attr[str])
    assert_type(essay.slug, str)
    assert_type(Essay.tag_count, Attr[int])
    assert_type(essay.tag_count, int)
    assert_type(Essay.slug == "hello", bsonic.Condition)
    assert_type(await Essay.find(client, Essay.tag_count > 2).sort(Essay.slug).all(), list[Essay])
    assert_type(bsonic.changed(essay), frozenset[str])
    stored: bsonic.Stored[str] = bsonic.stored(lambda self: "x")
    assert_type(stored, bsonic.Stored[str])
    Essay(title="Hello", slug="hello")  # type: ignore[call-arg]
