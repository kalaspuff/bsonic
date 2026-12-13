"""Pydantic models stored by bsonic: markers, an existing model, validation, typed paths, JSON for an API.

Needs pydantic (``uv add 'bsonic[pydantic]'``). Run it: uv run python examples/pydantic_models.py
(it needs no server).
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator

import bsonic
from bsonic import testing


class Address(BaseModel):  # a plain pydantic model: stored as an embedded document
    street: str
    city: str


class Card(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class Invoice(BaseModel):
    kind: Literal["invoice"] = "invoice"
    reference: str


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    visits: int = Field(default=0, ge=0, le=1000)
    tags: list[str] = Field(default_factory=list)
    address: Address | None = None
    website: HttpUrl | None = None  # a type bsonic does not know: stored as pydantic dumps it to JSON
    payment: Card | Invoice | None = Field(default=None, discriminator="kind")
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    updated_at: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city: ClassVar[bsonic.Index] = bsonic.Index("address.city")  # ClassVar: pydantic's mypy plugin needs it

    @field_validator("email")
    @classmethod
    def lower(cls, value: str) -> str:  # a validator: reads have pydantic validate documents too
        return value.lower()


class Event(BaseModel):  # an existing model, as an application already has it
    title: str
    starts: datetime


class StoredEvent(Event, bsonic.PydanticModel, collection="events"):
    title: Annotated[str, bsonic.Indexed()]  # redeclare only the fields that take a marker


class CustomerIn(BaseModel):  # a request body: clients choose neither ids nor versions
    email: str
    name: str


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, Any]:
    """Runs on the in-memory MongoDB unless a client is given or ``BSONIC_TEST_URI`` names a server."""
    uri = os.environ.get("BSONIC_TEST_URI")
    async with client or (
        bsonic.Client(uri, default_database=database) if uri else testing.memory_client(default_database=database)
    ) as app:
        report = await app.ensure_indexes(Customer, StoredEvent)

        body = CustomerIn.model_validate_json('{"email": "Ada@Example.com", "name": "Ada"}')
        ada = await Customer.create(app, **body.model_dump(), website=HttpUrl("https://example.com"))
        try:
            await Customer.create(app, email="ada@example.com", name="Another Ada")
        except bsonic.UniqueConstraintError as error:
            print(f"{error.field} is taken")

        # Pydantic validates assignments; save() writes what changed, with a version check.
        ada.address = Address(street="St James's Square", city="London")
        ada.payment = Card(last4="4242")
        await ada.save()
        # Update actions are typed through bsonic.attr(): type checkers see Customer.visits as an int.
        await ada.increment(bsonic.attr(Customer.visits), 2)
        try:
            await ada.update(bsonic.attr(Customer.visits).set(5000))  # checked by the field: le=1000
        except bsonic.ValidationError as error:
            print(f"refused: {error}")

        # Queries take the class's paths: at runtime Customer.address.city is the field's path.
        londoners = await Customer.find(app, bsonic.attr(Customer.address).city == "London").count()
        by_card = await Customer.find(app, bsonic.F("payment.kind") == "card").first()

        await StoredEvent.create(app, title="Launch", starts=datetime(2026, 12, 4, 10, 0, tzinfo=UTC))
        launches = StoredEvent.find(app, bsonic.attr(StoredEvent.title) == "Launch")
        events = [event.title for event in await launches.all()]

        # A response body: the model is a pydantic model, so its JSON is pydantic's.
        loaded = await Customer.get(app, ada.id)
        assert loaded is not None
        response = loaded.model_dump(mode="json", include={"email", "name", "visits", "address"})

        await app.model(Customer).collection.drop()
        await app.model(StoredEvent).collection.drop()
        return {
            "indexes": sorted(entry.name for entry in report.created),
            "response": response,
            "londoners": londoners,
            "paid_by_card": by_card is not None and by_card.id == ada.id,
            "events": events,
        }


if __name__ == "__main__":
    asyncio.run(main())
