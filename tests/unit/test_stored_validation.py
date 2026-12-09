"""Validators that tell bsonic's own validations from construction: ``bsonic.is_stored_validation(info)`` (#318)."""

from __future__ import annotations

import hashlib
from typing import Any, Self

import pytest

import bsonic
from bsonic.testing import memory_client

pydantic = pytest.importorskip("pydantic")


class Customer(bsonic.PydanticModel, collection="sv_customers"):
    name: str


class Article(bsonic.PydanticModel, collection="sv_articles"):
    title: str


SEEN: list[tuple[str, bool]] = []


class Order(bsonic.PydanticModel, collection="sv_orders"):
    customer: bsonic.Ref[Customer]
    article: bsonic.Ref[Article]
    label: str = ""  # derived from the referenced documents, when the order is built
    qty: int = 1

    @pydantic.field_validator("qty")
    @classmethod
    def positive(cls, value: int, info: pydantic.ValidationInfo) -> int:
        SEEN.append(("qty", bsonic.is_stored_validation(info)))
        if value < 1:
            raise ValueError("must be positive")
        return value

    @pydantic.model_validator(mode="after")
    def derive_label(self, info: pydantic.ValidationInfo) -> Self:
        SEEN.append(("label", bsonic.is_stored_validation(info)))
        # Construction: the referenced documents are at hand. (Assigning runs the validator again, as
        # validate_assignment does: the label is set by then.)
        if not bsonic.is_stored_validation(info) and not self.label and self.customer.fetched and self.article.fetched:
            self.label = f"{self.customer.value.name}/{self.article.value.title}"  # type: ignore[union-attr]
        return self


def calls(name: str) -> list[bool]:
    return [stored for seen, stored in SEEN if seen == name]


async def test_validators_tell_bsonics_reads_and_revalidations_from_construction() -> None:
    async with memory_client() as client:
        ada = await Customer.create(client, name="Ada")
        lamp = await Article.create(client, title="Lamp")
        SEEN.clear()
        order = Order(customer=ada, article=lamp)  # pyright: ignore[reportArgumentType]
        assert order.label == "Ada/Lamp"
        assert calls("label") == [False, False]  # construction, and the assignment of the label
        SEEN.clear()
        await order.create(client)
        assert calls("label") == [True]  # the revalidation before the write
        SEEN.clear()
        read = await Order.get_or_raise(client, order.id)  # validated: no reference was fetched
        assert read.label == "Ada/Lamp"
        assert calls("label") == [True]
        assert calls("qty") == [True]
        SEEN.clear()
        read.qty = 2  # assignment (validate_assignment) and the save's revalidation
        await read.save()
        assert calls("label")[-1] is True
        SEEN.clear()
        found = await Order.find(client).fetch(bsonic.attr(Order.customer)).all()
        assert [row.label for row in found] == ["Ada/Lamp"]
        assert calls("label") == [True]
        SEEN.clear()
        Order.model_validate({"customer": ada, "article": lamp})
        Order.model_validate({"customer": ada, "article": lamp}, context={"request": 1})
        assert calls("label") == [False, False, False, False]  # input (and its label), with any other context


async def test_an_assignment_to_an_instance_read_without_its_references_needs_the_fetched_guard() -> None:
    # Assignments run the validators with the predicate False (validate_assignment=True).
    async with memory_client() as client:
        ada = await Customer.create(client, name="Ada")
        lamp = await Article.create(client, title="Lamp")
        order = await Order(customer=ada, article=lamp).create(client)  # pyright: ignore[reportArgumentType]
        await client.model(Order).collection.update_one({"_id": order.id}, {"$set": {"label": ""}})  # stored before
        read = await Order.get_or_raise(client, order.id)
        SEEN.clear()
        read.qty = 3  # no RefNotFetchedError: nothing fetched, so the label stays as stored
        assert calls("label") == [False]
        assert read.label == ""
        await read.save()


def test_the_predicate_is_false_without_a_context_or_with_another() -> None:
    class Info:
        context: Any = None

    info = Info()
    assert bsonic.is_stored_validation(info) is False  # type: ignore[arg-type]
    info.context = {}
    assert bsonic.is_stored_validation(info) is False  # type: ignore[arg-type]


class Keyed(bsonic.PydanticModel, collection="sv_keyed"):
    """The guard of a reference instead: compute only once the referenced documents are fetched."""

    customer: bsonic.Ref[Customer]
    digest: str = ""

    @pydantic.model_validator(mode="after")
    def derive_digest(self) -> Self:
        if not self.digest and self.customer.fetched and self.customer.value is not None:
            self.digest = hashlib.sha256(self.customer.value.name.encode()).hexdigest()[:8]
        return self


async def test_the_fetched_guard_keeps_reads_and_writes_working() -> None:
    async with memory_client() as client:
        ada = await Customer.create(client, name="Ada")
        keyed = await Keyed.create(client, customer=ada)  # pyright: ignore[reportArgumentType]
        assert keyed.digest
        read = await Keyed.get_or_raise(client, keyed.id)
        assert read.digest == keyed.digest  # read as stored
        await read.save()
        assert (await Keyed.get_or_raise(client, keyed.id)).digest == keyed.digest
