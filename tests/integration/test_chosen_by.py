"""Unions of embedded documents whose member another field chooses (``chosen_by=``), on a real server."""

from __future__ import annotations

from typing import Annotated, Literal

import pydantic
import pytest

import bsonic
from bsonic import Attr, field


class Grid(bsonic.Document):
    size: Attr[int] = field(default=1)


class Stack(bsonic.Document):
    size: Attr[int] = field(default=1)


class Panel(bsonic.Document):
    layout: Attr[Literal["grid", "stack"]] = field(default="grid")
    content: Attr[Grid | Stack] = field(default_factory=Grid, chosen_by=("layout", {"grid": Grid, "stack": Stack}))


class Page(bsonic.Model, collection="chosen_pages"):
    layout: Attr[Literal["grid", "stack"]]
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))
    panels: Attr[list[Panel]] = field(default_factory=list)


async def test_reads_writes_and_updates_keep_the_member_the_field_chooses(models: bsonic.Client) -> None:
    repository = models.model(Page)
    page = await Page.create(
        models, layout="stack", content=Stack(size=2), panels=[Panel(), Panel(layout="stack", content=Stack())]
    )
    read = await repository.get_or_raise(page.id)
    assert type(read.content) is Stack
    assert [type(panel.content) for panel in read.panels] == [Grid, Stack]
    stored = await models.collection("chosen_pages").find_one({"_id": page.id})
    assert stored is not None
    assert stored["content"] == {"size": 2}
    # One alone is guarded by the stored field: the server leaves a document that disagrees as it is.
    with pytest.raises(bsonic.ValidationError, match=r"content: the document's layout chooses another member"):
        await repository.update(read, Page.content.set(Grid()))
    read = await repository.update(read, Page.content.set(Stack(size=3)))
    read = await repository.update(read, Page.layout.set("grid"), Page.content.set(Grid(size=4)))
    assert (await repository.get_or_raise(page.id)).content == Grid(size=4)
    result = await repository.update_many(Page.id == page.id, Page.layout.set("stack"))
    assert result.modified_count == 0
    read.layout = "stack"
    with pytest.raises(bsonic.ValidationError, match=r"content: a Grid, but layout is 'stack'"):
        await read.save()


class Columns(pydantic.BaseModel):
    count: int = 1


class Rows(pydantic.BaseModel):
    count: int = 1


class Sheet(bsonic.PydanticModel, collection="chosen_sheets"):
    layout: Literal["columns", "rows"]
    body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


async def test_a_pydantic_union_chosen_by_a_field(models: bsonic.Client) -> None:
    sheet = await models.model(Sheet).create(Sheet.model_validate({"layout": "rows", "body": {"count": 2}}))
    read = await models.model(Sheet).get_or_raise(sheet.id)
    assert type(read.body) is Rows
    assert read == sheet


class Board(bsonic.Model, collection="chosen_boards"):
    layout: Attr[Literal["grid", "stack"]] = field(default="grid")
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))
    views: Attr[int] = field(default=0)


async def test_a_pipeline_update_keeps_the_guard_of_one_set_alone(models: bsonic.Client) -> None:
    repository = models.model(Board)
    board = await Board.create(models, layout="grid", content=Grid(size=2))
    # The sibling set alone, beside a computed value: the stored Grid does not read as a Stack.
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's content is a member that 'stack'"):
        await repository.update(board, Board.layout.set("stack"), Board.views.set(Board.views + 1))
    stored = await models.collection("chosen_boards").find_one({"_id": board.id})
    assert stored is not None
    assert (stored["layout"], stored["views"]) == ("grid", 0)
    result = await repository.update_many(Board.id == board.id, Board.layout.set("stack"), Board.views.set(1))
    assert result.modified_count == 0
    read = await repository.update(board, Board.content.set(Grid(size=3)), Board.views.set(Board.views + 1))
    assert (read.content, read.views) == (Grid(size=3), 1)


async def test_the_union_set_alone_where_the_field_that_chooses_is_missing(models: bsonic.Client) -> None:
    # A document without layout reads as its default, "grid": a Grid may be set alone, a Stack may not.
    oid = bsonic.ObjectId()
    await models.collection("chosen_boards").insert_one({"_id": oid, "content": {"size": 1}, "views": 0})
    repository = models.model(Board)
    board = await repository.get_or_raise(oid)
    assert (board.layout, board.content) == ("grid", Grid(size=1))
    board = await repository.update(board, Board.content.set(Grid(size=5)))
    assert board.content == Grid(size=5)
    with pytest.raises(bsonic.ValidationError, match=r"content: the document's layout chooses another member"):
        await repository.update(board, Board.content.set(Stack()))
    result = await repository.update_many(Board.id == oid, Board.content.set(Grid(size=6)))
    assert result.modified_count == 1


async def test_the_field_that_chooses_set_alone_where_it_is_missing(models: bsonic.Client) -> None:
    # A document without layout reads as its default, "grid", which chooses the stored Grid.
    oid = bsonic.ObjectId()
    await models.collection("chosen_boards").insert_one({"_id": oid, "content": {"size": 1}, "views": 0})
    repository = models.model(Board)
    board = await repository.update(await repository.get_or_raise(oid), Board.layout.set("grid"))
    assert board.layout == "grid"
    stored = await models.collection("chosen_boards").find_one({"_id": oid})
    assert stored is not None
    assert stored["layout"] == "grid"
    await models.collection("chosen_boards").update_one({"_id": oid}, {"$unset": {"layout": ""}})
    result = await repository.update_many(Board.id == oid, Board.layout.set("grid"))
    assert result.modified_count == 1
    await models.collection("chosen_boards").update_one({"_id": oid}, {"$unset": {"layout": ""}})
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's content is a member that 'stack'"):
        await repository.update(board, Board.layout.set("stack"))


async def test_an_upsert_whose_filter_gives_the_field_that_chooses(models: bsonic.Client) -> None:
    # The filter's equality on layout holds the documents it changes, and its insert, to "stack": the
    # union set alone needs no guard, whose second equality on layout MongoDB would refuse (54).
    repository = models.model(Board)
    result = await repository.update_many(Board.layout == "stack", Board.content.set(Stack(size=2)), upsert=True)
    assert result.upserted_id is not None
    assert (await repository.get_or_raise(result.upserted_id)).content == Stack(size=2)
    result = await repository.update_many(Board.layout == "stack", Board.content.set(Stack(size=3)), upsert=True)
    assert (result.upserted_id, result.modified_count) == (None, 1)
    board = await repository.find_one_and_update(
        Board.layout == "stack", Board.content.set(Stack(size=4)), Board.views.set(1), upsert=True
    )
    assert board is not None
    assert (board.content, board.views) == (Stack(size=4), 1)
    # The filter's equality on content: layout chooses its member, and the guard still checks documents that exist.
    await models.collection("chosen_boards").insert_one({"layout": "grid", "content": {"size": 7}})
    result = await repository.update_many(Board.content == Stack(size=7), Board.layout.set("stack"), upsert=True)
    assert (result.modified_count, result.upserted_id is not None) == (0, True)
    assert (await repository.get_or_raise(result.upserted_id)).content == Stack(size=7)
    with pytest.raises(ValueError, match=r"gives Board.content a Stack, and Board.layout is set to 'grid'"):
        await repository.update_many(Board.content == Stack(size=7), Board.layout.set("grid"), upsert=True)
