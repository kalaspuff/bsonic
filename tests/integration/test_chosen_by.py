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
    with pytest.raises(bsonic.ValidationError, match=r"content: a Grid, but layout chooses Stack"):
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
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's content is a member that the value set"):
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
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's content is a member that the value set"):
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
    # The filter's equality on content: layout chooses its member, and the guard still checks documents that exist,
    # so a document that the filter finds and the guard skips would be inserted again beside it: refused.
    await models.collection("chosen_boards").insert_one({"layout": "grid", "content": {"size": 7}})
    with pytest.raises(ValueError, match=r"update_many\(upsert=True\) of Board: layout: .* would insert another"):
        await repository.update_many(Board.content == Stack(size=7), Board.layout.set("stack"), upsert=True)
    assert await repository.find(Board.content == Stack(size=7)).count() == 1  # the grid board alone
    with pytest.raises(ValueError, match=r"Board.content a Stack, and Board.layout is set to a str that chooses Grid"):
        await repository.update_many(Board.content == Stack(size=7), Board.layout.set("grid"), upsert=True)


class Renamed(bsonic.Model, collection="chosen_renamed"):
    layout: Attr[Literal["grid", "stack"]] = field(default="grid", read_names=["kind"])
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))


async def test_the_union_set_alone_where_the_field_that_chooses_has_an_old_name(models: bsonic.Client) -> None:
    # Reads take layout from its old name "kind" where the document lacks "layout": so does the guard.
    collection = models.collection("chosen_renamed")
    repository = models.model(Renamed)
    oid = bsonic.ObjectId()
    await collection.insert_one({"_id": oid, "kind": "stack", "content": {"size": 2}})
    page = await repository.get_or_raise(oid)
    assert (page.layout, page.content) == ("stack", Stack(size=2))
    with pytest.raises(bsonic.ValidationError, match=r"content: the document's layout chooses another member"):
        await repository.update(page, Renamed.content.set(Grid(size=5)))
    assert (await repository.get_or_raise(oid)).content == Stack(size=2)
    page = await repository.update(page, Renamed.content.set(Stack(size=5)))
    assert page.content == Stack(size=5)
    # The key itself is read before the old name; a document with neither reads as the default, "grid".
    for stored in ({"layout": "grid", "kind": "stack"}, {}):
        await collection.replace_one({"_id": oid}, {**stored, "content": {"size": 1}})
        page = await repository.update(await repository.get_or_raise(oid), Renamed.content.set(Grid(size=3)))
        assert (page.layout, page.content) == ("grid", Grid(size=3))
    await collection.replace_one({"_id": oid}, {"layout": "stack", "kind": "grid", "content": {"size": 1}})
    with pytest.raises(bsonic.ValidationError, match=r"content: the document's layout chooses another member"):
        await repository.update(await repository.get_or_raise(oid), Renamed.content.set(Grid(size=3)))


class Card(bsonic.Model, collection="chosen_cards"):
    layout: Attr[Literal["grid", "stack"]]
    body: Attr[Grid | Stack | None] = field(
        default=None, read_names=["old_body"], chosen_by=("layout", {"grid": Grid, "stack": Stack})
    )
    back: Attr[Grid | Stack | None] = field(default_factory=Stack, chosen_by=("layout", {"grid": Grid, "stack": Stack}))


async def test_the_field_that_chooses_set_alone_where_the_union_has_an_old_name(models: bsonic.Client) -> None:
    # Reads take body from its old name "old_body" where the document lacks "body": it is no None then.
    collection = models.collection("chosen_cards")
    repository = models.model(Card)
    oid = bsonic.ObjectId()
    await collection.insert_one({"_id": oid, "layout": "stack", "old_body": {"size": 2}, "back": None})
    card = await repository.get_or_raise(oid)
    assert (card.body, card.back) == (Stack(size=2), None)
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's body is a member that the value set"):
        await repository.update(card, Card.layout.set("grid"))
    assert (await repository.get_or_raise(oid)).body == Stack(size=2)
    # None under the key itself, or under the old name, or no body at all: any layout takes it.
    for stored in ({"body": None, "old_body": {"size": 2}}, {"old_body": None}, {}):
        await collection.replace_one({"_id": oid}, {**stored, "layout": "stack", "back": None})
        card = await repository.update(await repository.get_or_raise(oid), Card.layout.set("grid"))
        assert (card.layout, card.body) == ("grid", None)
    # A document without back reads as its default, a Stack, which "grid" does not choose.
    await collection.replace_one({"_id": oid}, {"layout": "stack"})
    card = await repository.get_or_raise(oid)
    assert card.back == Stack()
    with pytest.raises(bsonic.ValidationError, match=r"layout: the document's back is a member that the value set"):
        await repository.update(card, Card.layout.set("grid"))


class Tiles(bsonic.Document):
    size: Attr[int] = field(default=1)
    columns: Attr[int] = field(default=2, ge=1)


class Flow(bsonic.Document):
    size: Attr[int] = field(default=1)
    gap: Attr[int] = field(default=0)


class Section(bsonic.Document):
    layout: Attr[Literal["tiles", "flow"]] = field(default="tiles")
    body: Attr[Tiles | Flow] = field(default_factory=Tiles, chosen_by=("layout", {"tiles": Tiles, "flow": Flow}))


class Layout(bsonic.Model, collection="chosen_layouts"):
    layout: Attr[Literal["tiles", "flow"]]
    body: Attr[Tiles | Flow] = field(chosen_by=("layout", {"tiles": Tiles, "flow": Flow}))
    sections: Attr[list[Section]] = field(default_factory=list)


async def test_a_part_of_one_member_changes_where_the_field_chooses_it(models: bsonic.Client) -> None:
    repository = models.model(Layout)
    collection = models.collection("chosen_layouts")
    flow = await Layout.create(models, layout="flow", body=Flow())
    tiles = await Layout.create(
        models, layout="tiles", body=Tiles(), sections=[Section(), Section(layout="flow", body=Flow())]
    )
    # A section stored without layout reads as tiles, its default.
    await collection.update_one({"_id": tiles.id}, {"$unset": {"sections.0.layout": ""}})
    before = await collection.find_one({"_id": flow.id})
    with pytest.raises(
        bsonic.ValidationError, match=r"^Layout\.body\.columns: the document's body is a Flow \(layout chooses it\)"
    ):
        await repository.update(flow, Layout.body.columns.increment())
    result = await repository.update_many(Layout.id.is_in([flow.id, tiles.id]), Layout.body.columns.set(3))
    assert result.modified_count == 1
    assert await collection.find_one({"_id": flow.id}) == before
    tiles = await repository.update(tiles, Layout.sections.each().body.columns.set(4))
    assert [section.body for section in tiles.sections] == [Tiles(columns=4), Flow()]
    tiles = await repository.update(tiles, Layout.sections.where(Section.body["size"] == 1).body.gap.set(5))
    assert [section.body for section in tiles.sections] == [Tiles(columns=4), Flow(gap=5)]
    assert tiles.body == Tiles(columns=3)
