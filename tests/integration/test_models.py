"""Model documents on a real server: what the encoder writes, MongoDB stores, and the plans read back."""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

import bsonic
from bsonic import Attr, _core, field


class Tier(enum.StrEnum):
    FREE = "free"
    PAID = "paid"


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Account(bsonic.Model, collection="accounts"):
    email: Attr[str]
    tier: Attr[Tier] = field(default=Tier.FREE)
    balance: Attr[Decimal] = field(default=Decimal("0.00"))
    joined: Attr[datetime] = field(default_factory=lambda: datetime.now(UTC))
    birthday: Attr[date | None] = field(default=None)
    session: Attr[timedelta] = field(default=timedelta(minutes=30))
    key: Attr[uuid.UUID] = field(default_factory=uuid.uuid4)
    address: Attr[Address | None] = field(default=None)
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    tags: Attr[set[str]] = field(default_factory=set)


def account(number: int) -> Account:
    return Account(
        email=f"user{number}@example.com",
        tier=Tier.PAID if number % 2 else Tier.FREE,
        balance=Decimal(number) / 100,
        birthday=date(1990, 1, 1 + number % 28),
        address=Address(street=f"Street {number}"),
        shapes=[Circle(radius=number), Square(side=number)],
        labels={"logins": number},
        tags={"a", f"t{number}"},
    )


async def test_model_documents_round_trip_through_the_server(collection: bsonic.Collection) -> None:
    stored = [account(number) for number in range(250)]
    await collection.insert_many([instance.to_document() for instance in stored])
    plan = Account.__bsonic_plan__
    read: list[Account] = []
    async for batch in collection.find_raw_batches({}, sort={"email": 1}, batch_size=100):
        read.extend(_core.decode_models(plan, batch))
    assert sorted(read, key=lambda instance: instance.email) == sorted(stored, key=lambda instance: instance.email)
    one = await collection.find_one({"_id": {"$eq": stored[3].id}})
    assert one is not None
    assert Account.from_document(one) == stored[3]
    assert one["tier"] == "paid"
    assert one["birthday"] == datetime(1990, 1, 4, tzinfo=UTC)


async def test_documents_that_do_not_fit_are_reported_by_position(collection: bsonic.Collection) -> None:
    await collection.insert_many(
        [
            account(1).to_document(),
            {"_id": bsonic.ObjectId(), "email": 5},
            account(2).to_document(),
        ]
    )
    errors: list[tuple[int, BaseException]] = []
    read = []
    async for batch in collection.find_raw_batches({}, sort={"_id": 1}):
        read.extend(_core.decode_models(Account.__bsonic_plan__, batch, errors=errors))
    assert len(read) == 2
    assert [position for position, _ in errors] == [1]
    error = errors[0][1]
    assert isinstance(error, bsonic.DocumentDecodeError)
    assert [problem.path for problem in error.errors] == ["email"]
