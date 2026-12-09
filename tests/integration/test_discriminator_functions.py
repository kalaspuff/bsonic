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


type Tagged = Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")]


class Layout(bsonic.PydanticModel, collection="fn_layouts"):
    # The function given as Field(discriminator=Discriminator(...)) inside a list and a dict.
    blocks: list[Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))]] = pydantic.Field(
        default_factory=list
    )
    named: dict[str, Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))]] = pydantic.Field(
        default_factory=dict
    )


async def test_a_function_given_as_field_discriminator_in_a_container_is_written_and_read_back(
    models: bsonic.Client,
) -> None:
    layout = await Layout.create(models, blocks=[Rows(rows=2), Grid()], named={"side": Grid(columns=5)})
    found = await Layout.find(models).all()
    assert found == [layout]
    assert [type(block) for block in found[0].blocks] == [Rows, Grid]
    assert found[0].named == {"side": Grid(columns=5)}


class Line(bsonic.Document):
    length: bsonic.Attr[float]


class Dot(bsonic.Document):
    x: bsonic.Attr[float]
    y: bsonic.Attr[float]


def mark_of(document: dict[str, Any]) -> type:
    return Line if "length" in document else Dot


class Sketch(bsonic.Model, collection="fn_sketches"):
    main: bsonic.Attr[Line | Dot] = bsonic.field(discriminator=mark_of)
    marks: bsonic.Attr[list[Line | Dot]] = bsonic.field(default_factory=list, discriminator=mark_of)


async def test_a_native_union_told_apart_by_a_function_is_written_and_read_back(models: bsonic.Client) -> None:
    sketch = await Sketch.create(models, main=Dot(x=1, y=2), marks=[Line(length=2), Dot(x=0, y=0)])
    found = await Sketch.find(models).all()
    assert found == [sketch]
    assert [type(mark) for mark in found[0].marks] == [Line, Dot]
    stored = await models.model(Sketch).collection.find_one({"_id": sketch.id})
    assert stored is not None
    assert stored["main"] == {"x": 1.0, "y": 2.0}
    await sketch.update(Sketch.marks.push(Line(length=5)))
    read = await models.model(Sketch).get_or_raise(sketch.id)
    assert isinstance(read.marks[-1], Line)
