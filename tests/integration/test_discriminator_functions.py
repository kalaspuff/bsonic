"""Unions of embedded models told apart by a function, written to and read from the deployment."""

from __future__ import annotations

from typing import Annotated, Any

import pydantic
from pydantic import BaseModel, Discriminator, Tag

import bsonic


class Grid(BaseModel):
    columns: int = 3


class Rows(BaseModel):
    rows: int = 1


def shape(value: Any) -> str | None:
    if isinstance(value, dict):
        return "grid" if "columns" in value else "rows" if "rows" in value else None
    return "grid" if isinstance(value, Grid) else "rows" if isinstance(value, Rows) else None


type Content = Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")], Discriminator(shape)]


class Screen(bsonic.PydanticModel, collection="fn_screens"):
    content: Content
    blocks: list[Content] = pydantic.Field(default_factory=list)


async def test_a_union_told_apart_by_a_function_is_written_and_read_back(models: bsonic.Client) -> None:
    screen = await Screen.create(models, content=Grid(columns=2), blocks=[Rows(rows=4), Grid()])
    found = await Screen.find(models).all()
    assert found == [screen]
    assert isinstance(found[0].content, Grid)
    assert [type(block) for block in found[0].blocks] == [Rows, Grid]
    found[0].content = Rows(rows=9)
    await found[0].save()
    again = await models.model(Screen).get_or_raise(screen.id)
    assert again.content == Rows(rows=9)
