"""Unions of embedded models told apart by a function (pydantic's ``Discriminator(function)`` and ``Tag``)."""

from __future__ import annotations

from typing import Annotated, Any

import pydantic
import pytest
from pydantic import BaseModel, Discriminator, Tag

import bsonic
from bsonic.testing import memory_client


class Grid(BaseModel):
    columns: int = 3


class Rows(BaseModel):
    rows: int = 1


def shape(value: Any) -> str | None:
    """The member: a stored document (a dict of stored names) or an instance."""
    if isinstance(value, dict):
        return "grid" if "columns" in value else "rows" if "rows" in value else None
    return "grid" if isinstance(value, Grid) else "rows" if isinstance(value, Rows) else None


type Content = Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")], Discriminator(shape)]


class Page(bsonic.PydanticModel, collection="fn_pages"):
    title: str = ""
    content: Content
    extra: Content | None = None
    blocks: list[Content] = pydantic.Field(default_factory=list)


async def test_a_union_told_apart_by_a_function_round_trips() -> None:
    async with memory_client() as client:
        page = await Page.create(client, content=Rows(rows=2), extra=Grid(columns=4), blocks=[Grid(), Rows(rows=5)])
        read = await client.model(Page).get_or_raise(page.id)
        assert read == page
        assert isinstance(read.content, Rows)
        assert isinstance(read.extra, Grid)
        assert [type(block) for block in read.blocks] == [Grid, Rows]
        stored = await client.collection("fn_pages").find_one({"_id": page.id})
        assert stored is not None
        assert stored["content"] == {"rows": 2}  # no tag is stored: the function reads the document
        # A stored document the function gives no tag of is refused, saying which field.
        await client.collection("fn_pages").update_one({"_id": page.id}, {"$set": {"content": {"other": 1}}})
        with pytest.raises(bsonic.DocumentDecodeError, match=r"content: .*discriminator function gave None"):
            await client.model(Page).get(page.id)
        # A function that raises (a KeyError of a key the document lacks) refuses the document the same
        # way, which on_decode_error() decides about.
        await Strict.create(client, content=Grid())
        await client.collection("fn_strict").insert_one({"content": {"other": 1}})
        with pytest.raises(bsonic.DocumentDecodeError, match=r"content: .*discriminator function .*KeyError"):
            await Strict.find(client).all()
        assert len(await Strict.find(client).on_decode_error("skip").all()) == 1


def strict_shape(value: Any) -> str:
    if isinstance(value, dict):
        return {"columns": "grid", "rows": "rows"}[next(iter(value))]
    return "grid" if isinstance(value, Grid) else "rows"


class Strict(bsonic.PydanticModel, collection="fn_strict"):
    content: Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")], Discriminator(strict_shape)]


def test_schema_of_shows_the_union_as_tagged() -> None:
    field = bsonic.schema_of(Page).fields["content"]
    assert field.type.kind == "tagged"
    assert field.type.classes == (Grid, Rows)


class Card(BaseModel):
    last4: str = ""


class Invoice(BaseModel):
    number: int = 0


class Bill(bsonic.PydanticModel, collection="fn_bills"):
    # The function given as Field(discriminator=...), as pydantic takes it too.
    payment: Annotated[Card, Tag("card")] | Annotated[Invoice, Tag("invoice")] = pydantic.Field(
        discriminator=Discriminator(
            lambda value: "card" if "last4" in (value if isinstance(value, dict) else vars(value)) else "invoice"
        )
    )


async def test_a_function_given_as_the_fields_discriminator() -> None:
    async with memory_client() as client:
        bill = await Bill.create(client, payment=Invoice(number=7))
        read = await client.model(Bill).get_or_raise(bill.id)
        assert read.payment == Invoice(number=7)


def test_schema_of_a_function_given_as_the_fields_discriminator_names_no_field() -> None:
    field = bsonic.schema_of(Bill).fields["payment"]
    assert field.discriminator is None
    assert field.type.discriminator is None
    assert field.type.classes == (Card, Invoice)
