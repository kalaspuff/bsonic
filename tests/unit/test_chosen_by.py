"""Unions of embedded documents whose member another field of the document chooses (``field(chosen_by=...)``)."""

from __future__ import annotations

import enum
from typing import Annotated, Any, Literal

import pydantic
import pytest

import bsonic
from bsonic import Attr, expr, field
from bsonic.expressions import _plain, compile_update
from bsonic.testing import memory_client

# ---- native models ---------------------------------------------------------------------------------


class Grid(bsonic.Document):
    size: Attr[int] = field(default=1)


class Stack(bsonic.Document):
    size: Attr[int] = field(default=1)  # stored as Grid is: only the layout tells them apart


class Page(bsonic.Model, collection="chosen_pages"):
    layout: Attr[Literal["grid", "stack"]]
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))
    title: Attr[str] = field(default="")


async def test_the_member_is_the_one_the_field_chooses() -> None:
    async with memory_client() as client:
        page = await Page.create(client, layout="stack", content=Stack(size=2))
        stored = await client.collection("chosen_pages").find_one({"_id": page.id})
        assert stored is not None
        assert stored["content"] == {"size": 2}  # nothing is stored to tell the members apart
        read = await client.model(Page).get_or_raise(page.id)
        assert type(read.content) is Stack
        assert read == page
        # Wherever the field is stored: here after the union, as another writer stored it.
        await client.collection("chosen_pages").insert_one({"content": {"size": 5}, "layout": "grid"})
        assert [type(page.content) for page in await Page.find(client).sort(Page.layout.asc()).all()] == [Grid, Stack]


async def test_a_document_whose_field_chooses_no_member_fails_to_read() -> None:
    async with memory_client() as client:
        collection = client.collection("chosen_pages")
        key = bsonic.ObjectId()
        await collection.insert_one({"_id": key, "content": {"size": 1}})
        with pytest.raises(bsonic.DocumentDecodeError, match=r"content: a document without layout, which chooses"):
            await client.model(Page).get(key)
        await collection.replace_one({"_id": key}, {"layout": 1.5, "content": {"size": 1}})
        with pytest.raises(bsonic.DocumentDecodeError, match=r"content: the document's layout is not a value that"):
            await client.model(Page).get(key)
        await collection.replace_one({"_id": key}, {"layout": "list", "content": {"size": 1}})
        with pytest.raises(
            bsonic.DocumentDecodeError, match=r"content: the document's layout is a str that chooses no member of"
        ):
            await client.model(Page).get(key)
        assert await Page.find(client).on_decode_error("skip").all() == []


class Shape(enum.Enum):
    ROUND = 1
    SQUARE = 2


class Circle(bsonic.Document):
    size: Attr[int] = field(default=1)


class Square(bsonic.Document):
    size: Attr[int] = field(default=1)


class Badge(bsonic.Model, collection="chosen_badges"):
    shape: Attr[Shape] = field(default=Shape.ROUND)  # documents stored before it existed read as ROUND
    mark: Attr[Circle | Square | None] = field(
        default=None, chosen_by=("shape", {Shape.ROUND: Circle, Shape.SQUARE: Square})
    )


async def test_an_enum_chooses_and_its_default_chooses_for_documents_without_it() -> None:
    async with memory_client() as client:
        badge = await Badge.create(client, shape=Shape.SQUARE, mark=Square(size=3))
        assert await client.model(Badge).get_or_raise(badge.id) == badge
        stored = await client.collection("chosen_badges").find_one({"_id": badge.id})
        assert stored is not None
        assert stored["shape"] == 2
        key = bsonic.ObjectId()
        await client.collection("chosen_badges").insert_one({"_id": key, "mark": {"size": 4}})
        old = await client.model(Badge).get_or_raise(key)
        assert old.shape is Shape.ROUND
        assert type(old.mark) is Circle
        # None is a value of the union whatever the field holds.
        await Badge.create(client, shape=Shape.SQUARE)


async def test_a_write_refuses_a_member_that_the_field_does_not_choose() -> None:
    async with memory_client() as client:
        with pytest.raises(
            bsonic.ValidationError,
            match=r"content: a Stack, but layout chooses Grid: it would read back as Grid; set "
            r"layout to 'stack', or content to a Grid",
        ):
            await Page.create(client, layout="grid", content=Stack())
        page = await Page.create(client, layout="grid", content=Grid())
        page.layout = "stack"  # the union stays a Grid
        with pytest.raises(bsonic.ValidationError, match=r"content: a Grid, but layout chooses Stack"):
            await page.save()
        with pytest.raises(bsonic.ValidationError, match=r"content: a Grid, but layout chooses Stack"):
            await client.model(Page).put(page)
        batch = client.batch_writer()
        batch.save(page)
        with pytest.raises(bsonic.ValidationError, match=r"content: a Grid, but layout chooses Stack"):
            await batch.flush()
        page.content = Stack(size=4)  # both changed: they agree again
        await page.save()
        assert (await client.model(Page).get_or_raise(page.id)).content == Stack(size=4)
        page.title = "x"  # a save of other fields changes neither
        await page.save()


async def test_update_actions_keep_the_field_and_the_union_in_agreement() -> None:
    async with memory_client() as client:
        repository = client.model(Page)
        page = await Page.create(client, layout="grid", content=Grid())
        # Both at once: checked when the update is compiled.
        with pytest.raises(ValueError, match=r"to a Stack, and Page.layout to a str that chooses Grid"):
            await repository.update(page, Page.layout.set("grid"), Page.content.set(Stack()))
        page = await repository.update(page, Page.layout.set("stack"), Page.content.set(Stack(size=2)))
        assert type(page.content) is Stack
        # One alone: guarded by the stored field, so a document that disagrees is left as it is.
        with pytest.raises(bsonic.ValidationError, match=r"content: the document's layout chooses another member"):
            await repository.update(page, Page.content.set(Grid()))
        page = await repository.update(page, Page.content.set(Stack(size=3)))
        assert page.content == Stack(size=3)
        with pytest.raises(bsonic.ValidationError, match=r"the document.s content is a member that the value set"):
            await repository.update(page, Page.layout.set("grid"))
        page = await repository.update(page, Page.layout.set("stack"))
        result = await repository.update_many(Page.id == page.id, Page.content.set(Grid()))
        assert result.modified_count == 0
        assert (await repository.get_or_raise(page.id)).content == Stack(size=3)
        # What bsonic cannot check is refused before anything is sent.
        for refused in (
            lambda: client.model(Badge).update_many(Badge.id == page.id, Badge.shape.remove()),
            lambda: repository.update(page, Page.content.set_on_insert(Stack())),
            lambda: repository.update(page, Page.content.set(Page.content)),
        ):
            with pytest.raises((ValueError, TypeError), match=r"(layout|shape) chooses the member of (content|mark)"):
                await refused()


async def test_an_upserts_insert_sets_both() -> None:
    async with memory_client() as client:
        repository = client.model(Page)
        await repository.update_many(
            Page.title == "new",
            Page.layout.set_on_insert("stack"),
            Page.content.set_on_insert(Stack()),
            Page.title.set_on_insert("new"),
            upsert=True,
        )
        assert type((await Page.find(client).one()).content) is Stack
        # One alone would be inserted beside the other as the instance has it: refused.
        page = Page(layout="grid", content=Grid())
        with pytest.raises(
            ValueError, match=r"give content an action too \(set_on_insert\(\) for the new document alone\)"
        ):
            await repository.update(page, Page.layout.set("stack"), upsert=True)
        # Neither: the instance's values are inserted, and checked.
        page.layout = "stack"
        with pytest.raises(ValueError, match=r"would hold a Grid as content, and a layout that chooses Stack"):
            await repository.update(page, Page.title.set("x"), upsert=True)
        page.content = Stack()
        await repository.update(page, Page.title.set("x"), upsert=True)
        assert type((await repository.get_or_raise(page.id)).content) is Stack


async def test_an_upsert_checks_what_its_filter_gives_against_its_actions() -> None:
    async with memory_client() as client:
        repository = client.model(Page)
        collection = client.collection("chosen_pages")
        # The filter's equality gives layout: it chooses the member that content is set to, or the
        # upsert is refused; no guard repeats the equality, which MongoDB would refuse (54).
        with pytest.raises(
            ValueError, match=r"set to a Stack, and the filter's equality gives layout a str that chooses Grid"
        ):
            await repository.update_many(Page.layout == "grid", Page.content.set(Stack()), upsert=True)
        for action in (Page.content.set(Stack(size=2)), Page.content.set_on_insert(Stack(size=2))):
            await collection.delete_many({})
            result = await repository.update_many(Page.layout == "stack", action, upsert=True)
            assert result.upserted_id is not None
            assert (await Page.find(client).one()).content == Stack(size=2)
        page = await repository.find_one_and_update(
            Page.layout == "stack", Page.content.set(Stack(size=3)), upsert=True
        )
        assert page is not None
        assert page.content == Stack(size=3)
        # The filter's equality gives content: layout must choose its member.
        await collection.delete_many({})
        with pytest.raises(
            ValueError, match=r"equality gives Page.content a Stack, and Page.layout is set to a str that chooses Grid"
        ):
            await repository.update_many(Page.content == Stack(size=2), Page.layout.set("grid"), upsert=True)
        with pytest.raises(ValueError, match=r"a Stack, and Page.layout is set to a str that chooses Grid"):
            await repository.find_one_and_update(Page.content == Stack(), Page.layout.set("grid"), upsert=True)
        await repository.update_many(Page.content == Stack(size=2), Page.layout.set_on_insert("stack"), upsert=True)
        assert (await Page.find(client).one()).content == Stack(size=2)
        # Both from the filter.
        await collection.delete_many({})
        with pytest.raises(ValueError, match=r"gives Page.content a Stack, and Page.layout a str that chooses Grid"):
            await repository.update_many(
                (Page.layout == "grid") & (Page.content == Stack()), Page.title.set("x"), upsert=True
            )
        await repository.update_many(
            (Page.layout == "stack") & (Page.content == Stack()), Page.title.set("x"), upsert=True
        )
        assert (await Page.find(client).one()).content == Stack()
        # An update of one by id, with the field in its condition.
        key = bsonic.ObjectId()
        page = await repository.update(
            key, Page.content.set(Stack(size=4)), condition=Page.layout == "stack", upsert=True
        )
        assert page is not None
        assert page.content == Stack(size=4)
        # What bsonic cannot tell the member of (a raw filter) is refused.
        with pytest.raises(ValueError, match=r"cannot tell which member of Page.content the filter's equality gives"):
            await repository.update_many(
                bsonic.raw_filter({"content": {"$eq": {"size": 2}}}), Page.layout.set("grid"), upsert=True
            )


class Panel(bsonic.Document):
    layout: Attr[Literal["grid", "stack"]] = field(default="grid")
    content: Attr[Grid | Stack] = field(default_factory=Grid, chosen_by=("layout", {"grid": Grid, "stack": Stack}))


class Board(bsonic.Model, collection="chosen_boards"):
    panels: Attr[list[Panel]] = field(default_factory=list)
    main: Attr[Panel] = field(default_factory=Panel)


async def test_the_field_and_the_union_in_an_embedded_document() -> None:
    async with memory_client() as client:
        board = await Board.create(client, panels=[Panel(), Panel(layout="stack", content=Stack(size=2))])
        read = await client.model(Board).get_or_raise(board.id)
        assert [type(panel.content) for panel in read.panels] == [Grid, Stack]
        with pytest.raises(bsonic.ValidationError, match=r"panels\[1\]\.content: a Grid, but layout chooses Stack"):
            await Board.create(client, panels=[Panel(), Panel(layout="stack")])
        read.main.layout = "stack"
        with pytest.raises(bsonic.ValidationError, match=r"main\.content: a Grid, but layout chooses Stack"):
            await read.save()
        read.main.content = Stack()
        await read.save()
        repository = client.model(Board)
        # A value an update stores whole is checked as a write of an instance is.
        with pytest.raises(bsonic.ValidationError, match=r"main\.content: a Grid, but layout chooses Stack"):
            Board.main.set(Panel(layout="stack"))
        with pytest.raises(bsonic.ValidationError, match=r"panels\[\*\]\.content: a Grid, but layout chooses Stack"):
            Board.panels.push(Panel(layout="stack"))
        board = await repository.update(read, Board.main.content.set(Stack(size=7)))
        assert board.main.content == Stack(size=7)
        with pytest.raises(bsonic.ValidationError, match=r"main\.content: the document's layout chooses another"):
            await repository.update(board, Board.main.content.set(Grid()))
        with pytest.raises(ValueError, match=r"cannot check in several elements at once: set layout with it"):
            await repository.update(board, Board.panels.each().content.set(Grid()))
        board = await repository.update(
            board, Board.panels.each().layout.set("grid"), Board.panels.each().content.set(Grid(size=9))
        )
        assert [panel.content for panel in board.panels] == [Grid(size=9), Grid(size=9)]


def test_the_declaration_is_checked_when_the_class_is_created() -> None:
    members = {"grid": Grid, "stack": Stack}
    with pytest.raises(TypeError, match=r"names 'layout', which is not a field declared before it"):

        class After(bsonic.Model, collection="x"):
            content: Attr[Grid | Stack] = field(chosen_by=("layout", members))
            layout: Attr[Literal["grid", "stack"]]

    with pytest.raises(
        TypeError,
        match=r"layout, which is float: the field whose value chooses the member is a Literal, an enum, an int",
    ):

        class Plain(bsonic.Model, collection="x"):
            layout: Attr[float]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {1.0: Grid, 2.0: Stack}))

    with pytest.raises(TypeError, match=r"layout, which is str \| None: the field .* \(and not optional\)"):

        class Optional(bsonic.Model, collection="x"):
            layout: Attr[str | None] = field(default=None)
            content: Attr[Grid | Stack] = field(chosen_by=("layout", members))

    with pytest.raises(TypeError, match=r"gives no member for 'list', a value of layout"):

        class Short(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack", "list"]]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", members))

    with pytest.raises(TypeError, match=r"gives a member for 'list', which is not a value of layout"):

        class Unknown(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {**members, "list": Grid}))

    with pytest.raises(TypeError, match=r"gives Circle for 'stack', which is not a member of Grid \| Stack"):

        class Outside(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Circle}))

    with pytest.raises(TypeError, match=r"no value of layout chooses Stack"):

        class Unchosen(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Grid}))

    with pytest.raises(TypeError, match=r"chosen_by= is for a field whose value is a union of embedded documents"):

        class Listed(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[list[Grid | Stack]] = field(chosen_by=("layout", members))

    with pytest.raises(TypeError, match=r"chosen_by= chooses the member of the union, and the field has a discrim"):

        class Both(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", members), discriminator=lambda _: Grid)

    with pytest.raises(TypeError, match=r"chosen_by= takes the name of a field and the member of each of its values"):
        field(chosen_by="layout")  # type: ignore[arg-type]

    with pytest.raises(
        TypeError,
        match=r"Marked\.content: bsonic\.ChosenBy\(\.\.\.\) is for the fields of a pydantic model; a native model's "
        r'field takes field\(chosen_by=\("layout", \{\.\.\.\}\)\), on the field that holds the union',
    ):

        class Marked(bsonic.Model, collection="x"):
            layout: Attr[Literal["grid", "stack"]]
            content: Attr[Annotated[Grid | Stack, bsonic.ChosenBy("layout", members)]]


def test_schema_of_names_the_field_that_chooses() -> None:
    schema = bsonic.schema_of(Page).fields["content"]
    assert schema.type.kind == "tagged"
    assert schema.type.classes == (Grid, Stack)
    assert schema.chosen_by == ("layout", {"grid": Grid, "stack": Stack})
    assert schema.discriminator is None
    assert bsonic.schema_of(Badge).fields["mark"].chosen_by == ("shape", {Shape.ROUND: Circle, Shape.SQUARE: Square})
    assert "chosen by layout" in str(bsonic.schema_of(Page))


# ---- pydantic models -------------------------------------------------------------------------------


class Columns(pydantic.BaseModel):
    count: int = 1


class Rows(pydantic.BaseModel):
    count: int = 1


class Sheet(bsonic.PydanticModel, collection="chosen_sheets"):
    layout: Literal["columns", "rows"]
    body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]
    extra: Annotated[Columns | Rows | None, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})] = None


async def test_a_pydantic_union_chosen_by_a_field() -> None:
    # Validation builds the member the field chooses from a dict of input (pydantic alone takes the first).
    sheet = Sheet.model_validate({"layout": "rows", "body": {"count": 2}, "extra": {"count": 3}})
    assert type(sheet.body) is Rows
    assert type(sheet.extra) is Rows
    assert type(Sheet.model_validate_json('{"layout": "columns", "body": {}}').body) is Columns
    async with memory_client() as client:
        await client.model(Sheet).create(sheet)
        read = await client.model(Sheet).get_or_raise(sheet.id)
        assert read == sheet
        assert type(read.body) is Rows
        with pytest.raises(bsonic.ValidationError, match=r"body: a Columns, but layout chooses Rows"):
            await Sheet.create(client, layout="rows", body=Columns())
        repository = client.model(Sheet)
        with pytest.raises(bsonic.ValidationError, match=r"body: the document's layout chooses another member"):
            await repository.update(read, bsonic.attr(Sheet.body).set(Columns()))


def test_refusals_of_actions_name_them_without_compiling_them_again() -> None:
    # An action's repr compiles it alone: it shows the update, and a refusal names the action's path.
    assert repr(bsonic.attr(Sheet.layout).set_on_insert("rows")) == "UpdateAction({'$setOnInsert': {'layout': 'rows'}})"
    with pytest.raises(ValueError, match=r"^Page.content.set_on_insert\(\): layout chooses the member of content"):
        compile_update([Page.content.set_on_insert(Stack())], Page)
    with pytest.raises(ValueError, match=r"^Badge.shape.remove\(\): shape chooses the member of mark"):
        compile_update([Badge.shape.remove()], Badge)


async def test_get_or_create_leaves_a_union_that_the_field_also_chooses_as_its_default() -> None:
    # layout chooses body and extra: extra, left out, is inserted as its default, None, which any layout takes.
    async with memory_client() as client:
        repository = client.model(Sheet)
        sheet, created = await repository.get_or_create(
            Sheet.id == bsonic.ObjectId(), layout="rows", body=Rows(count=7)
        )
        assert created
        assert (sheet.body, sheet.extra) == (Rows(count=7), None)
        sheet = await repository.update(
            Sheet(layout="columns", body=Columns()),
            bsonic.attr(Sheet.layout).set_on_insert("rows"),
            bsonic.attr(Sheet.body).set_on_insert(Rows()),
            upsert=True,
        )
        assert sheet is not None
        assert (sheet.body, sheet.extra) == (Rows(), None)
        # A member as the default or the instance has it is checked against the field's value.
        with pytest.raises(ValueError, match=r"would hold the layout that the actions.* give beside extra"):
            await repository.update(
                Sheet(layout="columns", body=Columns(), extra=Columns()),
                bsonic.attr(Sheet.layout).set_on_insert("rows"),
                bsonic.attr(Sheet.body).set_on_insert(Rows()),
                upsert=True,
            )
        # set() of layout guards extra with the stored pair, which an upsert cannot take (a document
        # whose extra disagrees would be skipped, and another inserted): extra needs an action too.
        with pytest.raises(ValueError, match=r"give extra an action too"):
            await repository.update(
                Sheet(layout="columns", body=Columns()),
                bsonic.attr(Sheet.layout).set("rows"),
                bsonic.attr(Sheet.body).set(Rows()),
                upsert=True,
            )
        sheet = await repository.update(
            Sheet(layout="columns", body=Columns()),
            bsonic.attr(Sheet.layout).set("rows"),
            bsonic.attr(Sheet.body).set(Rows()),
            bsonic.attr(Sheet.extra).set(None),
            upsert=True,
        )
        assert sheet is not None
        assert (sheet.body, sheet.extra) == (Rows(), None)


class Slide(bsonic.PydanticModel, collection="chosen_slides"):
    layout: Literal["columns", "rows"]
    body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


A = bsonic.attr


def _input(**values: Any) -> Any:
    """A dict of input (a request's JSON), which the union's type leaves out."""
    return values


async def test_an_update_builds_a_dict_as_the_member_the_field_it_sets_chooses() -> None:
    async with memory_client() as client:
        repository = client.model(Slide)
        slide = await Slide.create(client, layout="rows", body=Rows(count=2))
        # As validation of an instance does: the dict is built as the member that layout chooses
        # (pydantic alone takes the first member that validates it: Columns).
        updated = await repository.update(slide, A(Slide.layout).set("columns"), A(Slide.body).set(_input(count=5)))
        assert type(updated.body) is Columns
        assert updated.body == Columns(count=5)
        updated = await repository.update(slide, A(Slide.body).set(_input(count=6)), A(Slide.layout).set("rows"))
        assert type(updated.body) is Rows
        assert updated.body == Rows(count=6)
        read = await repository.get_or_raise(slide.id)
        assert type(read.body) is Rows
        # A dict that the chosen member refuses, naming the path.
        with pytest.raises(bsonic.ValidationError, match=r"Slide\.body.*valid integer"):
            await repository.update(slide, A(Slide.layout).set("rows"), A(Slide.body).set(_input(count="many")))
        # An upsert's insert builds it the same way.
        written, created = await repository.get_or_create(
            Slide.id == bsonic.ObjectId(), layout="rows", body={"count": 7}
        )
        assert created
        assert type(written.body) is Rows
        assert type((await repository.get_or_raise(written.id)).body) is Rows


class Pane(bsonic.PydanticModel, collection="chosen_panes"):
    layout: Literal["columns", "rows"] = "rows"
    body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})] = Rows()


def test_a_dict_set_without_the_field_that_chooses_is_refused() -> None:
    action = A(Sheet.body).set(_input(count=5))
    with pytest.raises(
        ValueError,
        match=r"Sheet\.body\.set\(\) of a dict: layout chooses which member of Columns \| Rows it builds, and the "
        r"update does not set layout: set Sheet\.body to an instance of Columns or Rows, or set layout with it$",
    ):
        compile_update([action], Sheet)
    with pytest.raises(ValueError, match=r"does not set_on_insert\(\) layout: .*or set_on_insert\(\) layout with it$"):
        compile_update([A(Sheet.extra).set_on_insert(_input(count=5))], Sheet)
    assert repr(action) == "UpdateAction({'$set': {'body': {'count': 5}}})"  # alone too
    compile_update([action, A(Sheet.layout).set("rows")], Sheet)
    # layout set to an expression: the update sets it, to a value bsonic does not know.
    with pytest.raises(
        ValueError,
        match=r"^Sheet\.layout\.set\(\): layout chooses the member of body \(Columns \| Rows\), and an update changes "
        r"them with set\(\) of values, which bsonic checks agree$",
    ):
        compile_update([action, A(Sheet.layout).set(A(Sheet.layout))], Sheet)
    # Any other change of it too (a remove() of a layout with a default).
    with pytest.raises(ValueError, match=r"^Pane\.layout\.remove\(\): layout chooses the member of body"):
        compile_update([A(Pane.body).set(_input(count=5)), A(Pane.layout).remove()], Pane)


def test_a_pydantic_declaration_is_checked_when_the_class_is_created() -> None:
    with pytest.raises(TypeError, match=r"bsonic.ChosenBy\(...\) names 'layout', which is not a field declared"):

        class After(bsonic.PydanticModel, collection="x"):
            body: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]
            layout: Literal["columns", "rows"]

    with pytest.raises(TypeError, match=r"bsonic.ChosenBy\(\) gives the member of each value of layout, and gives"):
        bsonic.ChosenBy("layout", {})


_CHOSEN = bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})
type _Body = Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


def test_the_marker_goes_at_the_top_of_the_annotation() -> None:
    # In | None, it marks one arm: None goes inside, in the union that it marks.
    with pytest.raises(
        TypeError,
        match=r'Optional\.body: bsonic\.ChosenBy\("layout", \{\.\.\.\}\) marks a union inside `\| None`: put None in '
        r'that union, Annotated\[Columns \| Rows \| None, bsonic\.ChosenBy\("layout", \{\.\.\.\}\)\]$',
    ):

        class Optional(bsonic.PydanticModel, collection="x"):
            layout: Literal["columns", "rows"]
            body: Annotated[Columns | Rows, _CHOSEN] | None = None

    with pytest.raises(TypeError, match=r"marks a union inside `\| None`"):

        class AliasedOptional(bsonic.PydanticModel, collection="x"):
            layout: Literal["columns", "rows"]
            body: _Body | None = None

    # In a list or a dict, there is no field to choose each element's member. (A list of them
    # failed with "unhashable type: 'dict'" before ChosenBy was hashable.)
    elsewhere = (
        r"goes at the top of the field's annotation, around the whole union \(Annotated\[Columns \| Rows, "
        r'bsonic\.ChosenBy\("layout", \{\.\.\.\}\)\], or a type alias of it\): a union in a list'
    )
    with pytest.raises(TypeError, match=rf"Listed\.body: .*{elsewhere}"):

        class Listed(bsonic.PydanticModel, collection="x"):
            layout: Literal["columns", "rows"]
            body: list[Annotated[Columns | Rows, _CHOSEN]] = pydantic.Field(default_factory=list)

    with pytest.raises(TypeError, match=elsewhere):

        class Named(bsonic.PydanticModel, collection="x"):
            layout: Literal["columns", "rows"]
            body: dict[str, _Body] = pydantic.Field(default_factory=dict)

    assert hash(_CHOSEN) == hash(bsonic.ChosenBy("layout", {"rows": Rows, "columns": Columns}))


async def test_the_marker_in_a_type_alias_that_the_field_names() -> None:
    class Aliased(bsonic.PydanticModel, collection="chosen_aliased"):
        layout: Literal["columns", "rows"]
        body: _Body
        extra: Annotated[_Body, pydantic.Field(description="more")] = pydantic.Field(default_factory=Columns)

    assert bsonic.schema_of(Aliased).fields["body"].chosen_by == ("layout", {"columns": Columns, "rows": Rows})
    assert bsonic.schema_of(Aliased).fields["extra"].chosen_by == ("layout", {"columns": Columns, "rows": Rows})
    aliased = Aliased.model_validate({"layout": "rows", "body": {"count": 2}, "extra": {}})
    assert type(aliased.body) is Rows
    async with memory_client() as client:
        await client.model(Aliased).create(aliased)
        read = await client.model(Aliased).get_or_raise(aliased.id)
        assert type(read.body) is Rows
        assert type(read.extra) is Rows
        with pytest.raises(bsonic.ValidationError, match=r"body: a Columns, but layout chooses Rows"):
            await Aliased.create(client, layout="rows", body=Columns(), extra=Rows())


def test_schema_of_a_pydantic_union_chosen_by_a_field() -> None:
    assert bsonic.schema_of(Sheet).fields["body"].chosen_by == ("layout", {"columns": Columns, "rows": Rows})


class SheetMode(enum.StrEnum):
    columns = enum.auto()  # (named as its value: its members hash as their str values do)
    rows = enum.auto()


def test_markers_that_compare_equal_keep_their_own_keys() -> None:
    # typing caches an Annotated[...] by its markers' equality: a marker keyed by a StrEnum's
    # members would hand a later one keyed by their str values its keys (#554).
    by_enum = bsonic.ChosenBy("layout", {SheetMode.columns: Columns, SheetMode.rows: Rows})
    by_str = bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})
    assert by_enum != by_str
    assert by_enum == bsonic.ChosenBy("layout", {SheetMode.columns: Columns, SheetMode.rows: Rows})
    assert bsonic.ChosenBy("n", {1: Columns}) != bsonic.ChosenBy("n", {True: Columns})
    first = Annotated[Columns | Rows, by_enum]
    second = Annotated[Columns | Rows, by_str]
    assert [type(key) for key in first.__metadata__[0].members] == [SheetMode, SheetMode]
    assert [type(key) for key in second.__metadata__[0].members] == [str, str]

    class ByStr(bsonic.PydanticModel, collection="chosen_by_str"):
        layout: Literal["columns", "rows"] = "columns"
        body: second = Columns()  # type: ignore[valid-type]  # pyright: ignore[reportInvalidTypeForm]

    chosen_by = bsonic.schema_of(ByStr).fields["body"].chosen_by
    assert chosen_by is not None
    assert [type(key) for key in chosen_by[1]] == [str, str]


async def test_partial_reads_read_the_field_that_chooses_with_the_union() -> None:
    async with memory_client() as client:
        await Page.create(client, layout="stack", content=Stack(size=2), title="t")
        partial = await Page.find(client).only(Page.content).one()
        assert type(partial.content) is Stack
        assert partial.layout == "stack"  # read with it
        partial = await Page.find(client).exclude(Page.layout, Page.content).one()
        assert partial.title == "t"
        with pytest.raises(ValueError, match=r"cannot leave out Page.layout, which chooses the member of Page.content"):
            Page.find(client).exclude(Page.layout)
        # The field that chooses read alone reads the union too: a save() of it is checked against the union.
        partial = await Page.find(client).only(Page.layout).one()
        assert type(partial.content) is Stack
        partial.layout = "grid"
        with pytest.raises(bsonic.ValidationError, match=r"content: a Stack, but layout chooses Grid"):
            await partial.save()
        with pytest.raises(ValueError, match=r"cannot leave out Page.content, whose member Page.layout chooses"):
            Page.find(client).exclude(Page.content)
        stored = await client.collection("chosen_pages").find_one({})
        assert stored is not None
        assert stored["layout"] == "stack"


async def test_distinct_values_of_the_union_are_refused() -> None:
    async with memory_client() as client:
        with pytest.raises(TypeError, match=r"distinct\(\) of Page.content: its member is chosen by layout"):
            await Page.find(client).distinct(Page.content)
        assert await Page.find(client).distinct(Page.layout) == []


class Spread(bsonic.Model, collection="chosen_spreads"):
    layout: Attr[Literal["grid", "stack"]]
    left: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))
    right: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))
    title: Attr[str] = field(default="")


async def test_partial_reads_of_one_union_read_every_union_the_field_chooses() -> None:
    async with memory_client() as client:
        await Spread.create(client, layout="grid", left=Grid(), right=Grid(size=2))
        partial = await Spread.find(client).only(Spread.left).one()
        assert partial.right == Grid(size=2)  # read with it
        partial.layout = "stack"
        partial.left = Stack()
        with pytest.raises(bsonic.ValidationError, match=r"right: a Grid, but layout chooses Stack"):
            await partial.save()
        stored = await client.collection("chosen_spreads").find_one({})
        assert stored is not None
        assert stored["layout"] == "grid"
        with pytest.raises(ValueError, match=r"cannot leave out Spread.layout, which chooses the member of Spread.r"):
            Spread.find(client).exclude(Spread.layout, Spread.left)


async def test_an_upsert_that_sets_the_field_alone_checks_the_union_it_inserts() -> None:
    async with memory_client() as client:
        pages = client.model(Page)
        # The instance's member is the one the value set chooses: inserted as it is.
        page = await pages.update(
            Page(layout="stack", content=Stack(size=3)), Page.layout.set_on_insert("stack"), upsert=True
        )
        assert page is not None
        assert (await pages.get_or_raise(page.id)).content == Stack(size=3)
        page = await pages.update(
            Page(layout="grid", content=Grid(size=4)), Page.layout.set_on_insert("grid"), upsert=True
        )
        assert page is not None
        assert (await pages.get_or_raise(page.id)).content == Grid(size=4)
        # A value that chooses another member than the instance's is refused before anything is sent.
        with pytest.raises(
            ValueError,
            match=r"would hold the layout that the actions or the filter's equalities give beside content",
        ):
            await pages.update(Page(layout="grid", content=Grid()), Page.layout.set_on_insert("stack"), upsert=True)
        # An enum field, which stores its value.
        badges = client.model(Badge)
        badge = await badges.update(Badge(mark=Square()), Badge.shape.set_on_insert(Shape.SQUARE), upsert=True)
        assert badge is not None
        assert (await badges.get_or_raise(badge.id)).mark == Square()
        with pytest.raises(
            ValueError, match=r"would hold the shape that the actions or the filter's equalities give beside mark"
        ):
            await badges.update(Badge(mark=Circle()), Badge.shape.set_on_insert(Shape.SQUARE), upsert=True)


async def test_an_upsert_that_sets_the_field_alone_with_set_is_refused() -> None:
    # set() of the field alone guards the filter with the stored pair: a document that the filter
    # matches and whose member the value does not choose would be skipped, and another inserted.
    async with memory_client() as client:
        badges = client.model(Badge)
        await badges.create(Badge(mark=Circle()))
        for upsert in (
            lambda: badges.update_many(Badge.mark.exists(), Badge.shape.set(Shape.SQUARE), upsert=True),
            lambda: badges.find_one_and_update(Badge.mark.exists(), Badge.shape.set(Shape.SQUARE), upsert=True),
            lambda: badges.update(Badge(), Badge.shape.set(Shape.SQUARE), upsert=True),
        ):
            with pytest.raises(ValueError, match=r"give mark an action too \(set_on_insert\(\) for the new"):
                await upsert()
        assert await Badge.find(client).count() == 1
        # set_on_insert() adds no guard: the document that matches is left as it is.
        await badges.update_many(Badge.mark.exists(), Badge.shape.set_on_insert(Shape.SQUARE), upsert=True)
        assert [(badge.shape, badge.mark) for badge in await Badge.find(client).all()] == [(Shape.ROUND, Circle())]


class Wide(pydantic.BaseModel):
    width: int = 1


class Tall(pydantic.BaseModel):
    height: int


class Poster(bsonic.PydanticModel, collection="chosen_posters"):
    shape: Literal["wide", "tall"]
    body: Annotated[Wide | Tall, bsonic.ChosenBy("shape", {"wide": Wide, "tall": Tall})]


def test_a_dict_that_the_chosen_member_refuses_names_the_path_and_leaves_the_input_out() -> None:
    # {"width": ...} is a Wide, which the union takes, and no Tall, which shape chooses.
    with pytest.raises(bsonic.ValidationError, match=r"Poster\.body\S*: Field required") as refused:
        compile_update([A(Poster.shape).set("tall"), A(Poster.body).set(_input(width=31337))])
    assert "31337" not in str(refused.value)  # the input is left out (values may be personal data)
    assert "\n" not in str(refused.value)


def test_an_equality_of_a_chosen_union_has_an_expression_form() -> None:
    # An upsert keeps the value of such an equality (pinned_values()); it compiles as any equality does.
    condition = Page.content == Stack(size=2)
    assert expr.cond(condition, then=1, otherwise=0).to_expression() == {
        "$cond": {
            "if": {"$eq": ["$content", {"$literal": {"size": 2}}]},
            "then": {"$literal": 1},
            "else": {"$literal": 0},
        }
    }


class Tiles(bsonic.Document):
    size: Attr[int] = field(default=1)
    columns: Attr[int] = field(default=2, ge=1)
    rows: Attr[list[int]] = field(default_factory=list)


class Flow(bsonic.Document):
    size: Attr[int] = field(default=1)
    gap: Attr[int] = field(default=0)


class Section(bsonic.Document):
    layout: Attr[Literal["tiles", "flow"]] = field(default="tiles")  # documents without it read as tiles
    body: Attr[Tiles | Flow] = field(default_factory=Tiles, chosen_by=("layout", {"tiles": Tiles, "flow": Flow}))


class Layout(bsonic.Model, collection="chosen_layouts"):
    layout: Attr[Literal["tiles", "flow"]]
    body: Attr[Tiles | Flow] = field(chosen_by=("layout", {"tiles": Tiles, "flow": Flow}))
    main: Attr[Section] = field(default_factory=Section)
    sections: Attr[list[Section]] = field(default_factory=list)


def _member_guards(*actions: bsonic.UpdateAction) -> list[tuple[dict[str, Any], str]]:
    return [
        (condition.to_filter(), error.message)
        for condition, error in compile_update(actions, Layout).guards
        if "is a field of" in error.message
    ]


def test_an_action_on_a_part_of_one_member_is_guarded_by_the_field_that_chooses() -> None:
    message = (
        "the document's body is a Flow (layout chooses it), and columns is a field of Tiles: set Layout.body whole, "
        "to a Tiles, and layout to 'tiles' with it"
    )
    # A document without the union passes: the action's own guards say it is missing.
    tiles = {"$or": [{"body": {"$not": {"$type": "object"}}}, {"layout": {"$in": ["tiles"]}}]}
    for action in (
        Layout.body.columns.set(3),
        Layout.body.columns.increment(),
        Layout.body.columns.remove(),
        Layout.body.columns.set(Layout.body.columns.if_null(1) + 1),  # a pipeline
    ):
        assert _member_guards(action) == [(tiles, message)]
    assert _member_guards(Layout.body.rows.append([1]), Layout.body.columns.set(3)) == [
        (tiles, message.replace("columns is", "rows is"))
    ]  # one guard for the union
    assert _member_guards(Layout.body["size"].set(2)) == []  # a field of every member
    assert _member_guards(Layout.body.columns.set_on_insert(3)) == []  # changes no document that exists
    # In an embedded document, read as reads take the field that chooses (its default).
    assert _member_guards(Layout.main.body.gap.set(1)) == [
        (
            {"$or": [{"main.body": {"$not": {"$type": "object"}}}, {"main.layout": {"$in": ["flow"]}}]},
            "the document's main.body is a Tiles (layout chooses it), and gap is a field of Flow: set Layout.main.body "
            "whole, to a Flow, and layout to 'flow' with it",
        )
    ]
    assert _member_guards(Layout.sections[1].body.columns.set(3))[0][0] == {
        "$or": [
            {"sections.1.body": {"$not": {"$type": "object"}}},
            {"sections.1.layout": {"$in": ["tiles"]}},
            {"sections.1.layout": {"$exists": False}},
        ]
    }


def test_each_and_where_change_the_elements_that_hold_the_member() -> None:
    compiled = compile_update([Layout.sections.each().body.gap.set(1)], Layout)
    assert _plain(compiled.update) == {"$set": {"sections.$[l0].body.gap": 1}}
    assert _plain(compiled.array_filters) == [{"l0.layout": {"$in": ["flow"]}}]
    assert compiled.guards == []
    compiled = compile_update([Layout.sections.where(Section.body["size"] > 1).body.columns.set(3)], Layout)
    assert _plain(compiled.update) == {"$set": {"sections.$[l0].body.columns": 3}}
    assert _plain(compiled.array_filters) == [
        {"l0.body.size": {"$gt": 1}, "$or": [{"l0.layout": {"$in": ["tiles"]}}, {"l0.layout": {"$exists": False}}]}
    ]
    # A field of every member: every element.
    assert _plain(compile_update([Layout.sections.each().body["size"].set(1)], Layout).update) == {
        "$set": {"sections.$[].body.size": 1}
    }


async def test_an_update_of_a_part_of_another_member_than_the_document_holds_changes_nothing() -> None:
    async with memory_client() as client:
        repository = client.model(Layout)
        collection = client.collection("chosen_layouts")
        flow = await Layout.create(
            client, layout="flow", body=Flow(), main=Section(layout="flow", body=Flow()), sections=[Section()]
        )
        tiles = await Layout.create(
            client,
            layout="tiles",
            body=Tiles(),
            sections=[Section(), Section(layout="flow", body=Flow()), Section(body=Tiles(size=2))],
        )
        before = await collection.find_one({"_id": flow.id})
        with pytest.raises(
            bsonic.ValidationError,
            match=r"^Layout\.body\.columns: the document's body is a Flow \(layout chooses it\), and columns is a "
            r"field of Tiles: set Layout\.body whole, to a Tiles, and layout to 'tiles' with it",
        ):
            await repository.update(flow, Layout.body.columns.set(3))
        with pytest.raises(bsonic.ValidationError, match=r"main\.body\.columns: the document's main\.body is a Flow"):
            await repository.update(flow, Layout.main.body.columns.increment())
        assert await collection.find_one({"_id": flow.id}) == before
        result = await repository.update_many(Layout.id.is_in([flow.id, tiles.id]), Layout.body.columns.set(4))
        assert result.modified_count == 1
        assert await collection.find_one({"_id": flow.id}) == before
        tiles = await repository.update(tiles, Layout.main.body.rows.append([1]))  # main.layout is tiles by default
        assert tiles.body == Tiles(columns=4)
        assert tiles.main.body == Tiles(rows=[1])
        # each() and where() change the elements that hold the member, and leave the others.
        tiles = await repository.update(tiles, Layout.sections.each().body.columns.set(5))
        assert [section.body for section in tiles.sections] == [Tiles(columns=5), Flow(), Tiles(size=2, columns=5)]
        tiles = await repository.update(tiles, Layout.sections.where(Section.body["size"] == 2).body.columns.set(6))
        assert [section.body for section in tiles.sections] == [Tiles(columns=5), Flow(), Tiles(size=2, columns=6)]
        stored = await collection.find_one({"_id": tiles.id})
        assert stored is not None
        assert stored["sections"][1]["body"] == {"size": 1, "gap": 0}
        with pytest.raises(bsonic.ValidationError, match=r"sections\[1\]\.body\.columns: the document's sections"):
            await repository.update(tiles, Layout.sections[1].body.columns.set(1))


# ---- an int or a str that chooses (#485) -----------------------------------------------------------


class Versioned(bsonic.Model, collection="chosen_versioned"):
    """A schema version stored as an integer chooses the shape of the content."""

    version: Attr[int] = field(default=2, ge=1)
    content: Attr[Grid | Stack] = field(chosen_by=("version", {1: Grid, 2: Stack}))


class ShippingV1(pydantic.BaseModel):
    street: str


class ShippingV2(pydantic.BaseModel):
    street: str
    country: str = "SE"


class Shipment(bsonic.PydanticModel, collection="chosen_shipments"):
    schema_version: int = pydantic.Field(default=1, ge=1)
    address: Annotated[ShippingV1 | ShippingV2, bsonic.ChosenBy("schema_version", {1: ShippingV1, 2: ShippingV2})]
    kind: str = "parcel"
    box: Annotated[Columns | Rows, bsonic.ChosenBy("kind", {"parcel": Columns, "pallet": Rows})] = Columns()


async def test_an_int_chooses_the_member_by_the_mappings_keys() -> None:
    async with memory_client() as client:
        old = await Versioned.create(client, version=1, content=Grid(size=3))
        new = await Versioned.create(client, content=Stack(size=4))
        stored = await client.collection("chosen_versioned").find_one({"_id": old.id})
        assert stored == {"_id": old.id, "version": 1, "content": {"size": 3}}
        read = {item.id: item for item in await Versioned.find(client).all()}
        assert (type(read[old.id].content), type(read[new.id].content)) == (Grid, Stack)
        # A stored int64 reads as the int it holds.
        await client.collection("chosen_versioned").insert_one(
            {"_id": (key := bsonic.ObjectId()), "version": bsonic.Int64(1), "content": {"size": 1}}
        )
        assert type((await client.model(Versioned).get_or_raise(key)).content) is Grid
        # Another value chooses no member: the document does not fit, as an unknown tag.
        await client.collection("chosen_versioned").replace_one({"_id": key}, {"version": 3, "content": {"size": 1}})
        with pytest.raises(
            bsonic.DocumentDecodeError, match=r"content: the document's version is an int that chooses no member of"
        ):
            await client.model(Versioned).get(key)
        await client.collection("chosen_versioned").delete_one({"_id": key})
        # A write of an instance whose version chooses no member, or another one, is refused.
        read[old.id].version = 3
        with pytest.raises(bsonic.ValidationError, match=r"version is an int that chooses no member of Grid \| Stack"):
            await read[old.id].save()
        read[old.id].version = 2
        with pytest.raises(bsonic.ValidationError, match=r"a Grid, but version chooses Stack"):
            await read[old.id].save()


async def test_update_actions_on_an_int_that_chooses() -> None:
    async with memory_client() as client:
        versioned = client.model(Versioned)
        item = await Versioned.create(client, version=1, content=Grid())
        with pytest.raises(
            ValueError, match=r"is set to an int that chooses no member of content \(Grid \| Stack\): set it to 1 or 2"
        ):
            await versioned.update(item.id, Versioned.version.set(3))
        with pytest.raises(ValueError, match=r"set to a Grid, and .* to an int that chooses Stack: set version to 1"):
            await versioned.update(item.id, Versioned.version.set(2), Versioned.content.set(Grid()))
        await versioned.update(item.id, Versioned.version.set(2), Versioned.content.set(Stack(size=5)))
        assert type((await versioned.get_or_raise(item.id)).content) is Stack
        # Alone, guarded by the stored version: a document whose version chooses Grid is not changed.
        await versioned.update(item.id, Versioned.content.set(Stack(size=6)))
        with pytest.raises(bsonic.ValidationError, match=r"chooses another member than Grid"):
            await versioned.update(item.id, Versioned.content.set(Grid()))


def test_the_keys_of_an_int_or_a_str_that_chooses_are_of_its_type() -> None:
    with pytest.raises(TypeError, match=r"gives a member for True, which is not a value of version \(int\)"):

        class Flags(bsonic.Model, collection="x"):
            version: Attr[int]
            content: Attr[Grid | Stack] = field(chosen_by=("version", {True: Grid, 2: Stack}))

    with pytest.raises(TypeError, match=r"gives a member for 1, which is not a value of layout \(str\)"):

        class Numbers(bsonic.Model, collection="x"):
            layout: Attr[str]
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {1: Grid, "stack": Stack}))

    with pytest.raises(TypeError, match=r"no value of version chooses Stack"):

        class Missing(bsonic.Model, collection="x"):
            version: Attr[int]
            content: Attr[Grid | Stack] = field(chosen_by=("version", {1: Grid}))


async def test_a_pydantic_int_or_str_that_chooses() -> None:
    async with memory_client() as client:
        shipment = await Shipment.create(client, address=ShippingV1(street="Old Rd"))
        upgraded = await Shipment.create(
            client, schema_version=2, address={"street": "Main St"}, kind="pallet", box={"count": 2}
        )
        assert isinstance(upgraded.address, ShippingV2)  # validation builds the member the version chooses
        assert isinstance(upgraded.box, Rows)
        read = {item.id: item for item in await Shipment.find(client).all()}
        assert isinstance(read[shipment.id].address, ShippingV1)
        assert isinstance(read[upgraded.id].address, ShippingV2)
        assert (read[upgraded.id].box, read[shipment.id].box) == (Rows(count=2), Columns())
        read[shipment.id].schema_version = 3
        with pytest.raises(bsonic.ValidationError, match=r"schema_version is an int that chooses no member"):
            await read[shipment.id].save()
        await client.collection("chosen_shipments").insert_one(
            {
                "_id": (key := bsonic.ObjectId()),
                "schema_version": 1,
                "address": {"street": "x"},
                "kind": "crate",
                "box": {},
            }
        )
        with pytest.raises(bsonic.DocumentDecodeError, match=r"box: the document's kind is a str that chooses no"):
            await client.model(Shipment).get(key)


def test_schema_of_an_int_that_chooses() -> None:
    field_schema = bsonic.schema_of(Versioned).fields["version"]
    assert field_schema.type.kind == "int"
    assert bsonic.schema_of(Versioned).fields["content"].chosen_by == ("version", {1: Grid, 2: Stack})
    assert bsonic.schema_of(Shipment).fields["address"].chosen_by == (
        "schema_version",
        {1: ShippingV1, 2: ShippingV2},
    )
    assert bsonic.schema_of(Shipment).fields["box"].chosen_by == ("kind", {"parcel": Columns, "pallet": Rows})


async def test_an_upserts_filter_on_an_int_that_chooses_gives_the_insert_its_value() -> None:
    async with memory_client() as client:
        versioned = client.model(Versioned)
        key = bsonic.ObjectId()
        await versioned.update_many(
            (Versioned.id == key) & (Versioned.version == 1), Versioned.content.set_on_insert(Grid(size=2)), upsert=True
        )
        stored = await client.collection("chosen_versioned").find_one({"_id": key})
        assert stored == {"_id": key, "version": 1, "content": {"size": 2}}
        with pytest.raises(
            ValueError, match=r"gives version an int that chooses Grid: set content to a Grid, or put version == 2"
        ):
            await versioned.update_many(
                (Versioned.id == bsonic.ObjectId()) & (Versioned.version == 1),
                Versioned.content.set_on_insert(Stack()),
                upsert=True,
            )


async def test_a_stored_whole_double_chooses_as_the_int_it_holds() -> None:
    async with memory_client() as client:
        await client.collection("chosen_versioned").insert_one(
            {"_id": (key := bsonic.ObjectId()), "version": 2.0, "content": {"size": 3}}
        )
        read = await client.model(Versioned).get_or_raise(key)
        assert (read.version, type(read.content)) == (2, Stack)
        await client.collection("chosen_versioned").replace_one({"_id": key}, {"version": 1.5, "content": {"size": 3}})
        with pytest.raises(bsonic.DocumentDecodeError):
            await client.model(Versioned).get(key)


async def test_a_dict_set_with_an_int_that_chooses_no_member_is_refused() -> None:
    async with memory_client() as client:
        shipment = await Shipment.create(client, address=ShippingV1(street="Old Rd"))
        with pytest.raises(
            ValueError, match=r"schema_version is set to an int that chooses no member of .*: set schema_version to 1"
        ):
            await client.model(Shipment).update(
                shipment, A(Shipment.schema_version).set(3), A(Shipment.address).set(_input(street="x"))
            )


def test_a_default_that_chooses_no_member_is_refused_when_the_class_is_created() -> None:
    with pytest.raises(TypeError, match=r"gives no member for 3, the default of version: .* among 1, 2"):

        class Unchosen(bsonic.Model, collection="x"):
            version: Attr[int] = field(default=3)
            content: Attr[Grid | Stack] = field(chosen_by=("version", {1: Grid, 2: Stack}))

    with pytest.raises(TypeError, match=r"gives no member for 'crate', the default of kind"):

        class Crated(bsonic.PydanticModel, collection="x"):
            kind: str = "crate"
            box: Annotated[Columns | Rows, bsonic.ChosenBy("kind", {"parcel": Columns, "pallet": Rows})] = Columns()


def test_input_of_a_dict_with_an_int_that_chooses_no_member_is_refused() -> None:
    with pytest.raises(
        pydantic.ValidationError,
        match=r"address\n  Value error, schema_version is an int that chooses no member: set "
        r"schema_version to 1 or 2",
    ):
        Shipment(schema_version=3, address={"street": "x"})  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError, match=r"kind is a str that chooses no member"):
        Shipment.model_validate_json('{"address": {"street": "x"}, "kind": "crate", "box": {"count": 2}}')
    # An instance is the write's to check, as for a Literal.
    assert Shipment(schema_version=2, address={"street": "x"}).address == ShippingV2(street="x")  # type: ignore[arg-type]


class Packing(enum.Enum):
    PARCEL = "parcel"
    PALLET = "pallet"


class Crate(bsonic.PydanticModel, collection="chosen_crates"):
    """An enum stored by its values (use_enum_values=True), the mapping keyed by its members."""

    model_config = pydantic.ConfigDict(use_enum_values=True)
    packing: Packing = Packing.PARCEL
    box: Annotated[Columns | Rows, bsonic.ChosenBy("packing", {Packing.PARCEL: Columns, Packing.PALLET: Rows})] = (
        Columns()
    )


def test_input_of_a_dict_beside_an_enum_taken_by_its_values_builds_its_member() -> None:
    crate = Crate.model_validate({"packing": "pallet", "box": {"count": 2}})
    assert (crate.packing, crate.box) == ("pallet", Rows(count=2))
    assert type(Crate(packing=Packing.PARCEL, box={"count": 3}).box) is Columns  # type: ignore[arg-type]


def test_a_key_the_chooser_refuses_or_changes_is_refused_when_the_class_is_created() -> None:
    # A key that the chooser's bounds, constraints or validators refuse would never choose its member (#520).
    with pytest.raises(TypeError, match=r"chosen_by= gives a member for 0, which version refuses: must be >= 1"):

        class Bounded(bsonic.Model, collection="x"):
            version: Attr[int] = field(default=1, ge=1)
            content: Attr[Grid | Stack] = field(chosen_by=("version", {1: Grid, 0: Stack}))

    with pytest.raises(TypeError, match=r"for 'stack-wide', which layout refuses: must have a length of at most 5"):

        class Short(bsonic.Model, collection="x"):
            layout: Attr[str] = field(default="grid", max_length=5)
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack-wide": Stack}))

    with pytest.raises(TypeError, match=r"for 'Stack', which layout changes to 'stack': give the member"):

        class Lowered(bsonic.Model, collection="x"):
            layout: Attr[str] = field(default="grid", validators=(str.lower,))
            content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "Stack": Stack}))

    class Kept(bsonic.Model, collection="x"):  # keys that the chooser takes as they are
        version: Attr[int] = field(default=1, ge=1, le=2)
        content: Attr[Grid | Stack] = field(chosen_by=("version", {1: Grid, 2: Stack}))

    assert type(Kept(version=2, content=Stack()).content) is Stack


def test_a_key_a_pydantic_chooser_refuses_or_changes_is_refused_when_the_class_is_created() -> None:
    with pytest.raises(TypeError, match=r"ChosenBy\(\.\.\.\) gives a member for 'A', which kind changes to 'a'"):

        class Lowered(bsonic.PydanticModel, collection="x"):
            kind: Annotated[str, pydantic.StringConstraints(to_lower=True)] = "b"
            body: Annotated[Columns | Rows, bsonic.ChosenBy("kind", {"A": Columns, "b": Rows})]

    with pytest.raises(TypeError, match=r"gives a member for 0, which version refuses: Input should be greater than"):

        class Bounded(bsonic.PydanticModel, collection="x"):
            version: Annotated[int, pydantic.Field(ge=1)] = 1
            body: Annotated[Columns | Rows, bsonic.ChosenBy("version", {1: Columns, 0: Rows})]

    class Kept(bsonic.PydanticModel, collection="x"):
        kind: Annotated[str, pydantic.StringConstraints(to_lower=True)] = "b"
        body: Annotated[Columns | Rows, bsonic.ChosenBy("kind", {"a": Columns, "b": Rows})]

    assert type(Kept(kind="A", body={}).body) is Columns  # type: ignore[arg-type]


class SheetLayout(enum.Enum):
    COLUMNS = "columns"
    ROWS = "rows"


class StrictSheet(bsonic.PydanticModel, collection="chosen_strict_sheets"):
    """A strict enum field chooses: the keys are its values, as 0.7.0 took them."""

    model_config = pydantic.ConfigDict(strict=True)
    layout: SheetLayout
    content: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


class MembersSheet(bsonic.PydanticModel, collection="chosen_members_sheets"):
    """A Literal of enum members chooses, keyed by their values."""

    layout: Literal[SheetLayout.COLUMNS, SheetLayout.ROWS]
    content: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


class SheetVersion(enum.IntEnum):
    ONE = 1
    TWO = 2


class StrictVersionedSheet(bsonic.PydanticModel, collection="chosen_strict_versioned_sheets"):
    """A strict IntEnum field chooses, keyed by ints."""

    model_config = pydantic.ConfigDict(strict=True)
    version: SheetVersion
    content: Annotated[Columns | Rows, bsonic.ChosenBy("version", {1: Columns, 2: Rows})]


def test_a_strict_or_member_literal_field_chooses_by_its_values() -> None:
    for model in (StrictSheet, MembersSheet, StrictVersionedSheet):
        assert bsonic.schema_of(model).fields["content"].chosen_by is not None
    sheet = StrictSheet(layout=SheetLayout.ROWS, content=Rows())
    assert StrictSheet.from_document(sheet.to_document()).content == Rows()
    members = MembersSheet(layout=SheetLayout.ROWS, content=Rows())
    assert members.to_document()["layout"] == "rows"
    assert MembersSheet.from_document(members.to_document()).content == Rows()
    versioned = StrictVersionedSheet(version=SheetVersion.ONE, content=Columns())
    assert versioned.to_document()["version"] == 1
    assert StrictVersionedSheet.from_document(versioned.to_document()).content == Columns()


def _only_columns(value: SheetLayout) -> SheetLayout:
    if value is not SheetLayout.COLUMNS:
        raise ValueError("only columns")
    return value


def test_an_enum_field_that_refuses_a_member_refuses_its_key() -> None:
    # The member a key stands for goes through the field's whole validation, its validators too.
    with pytest.raises(TypeError, match=r"gives a member for 'rows', which layout refuses: .*only columns"):

        class Refusing(bsonic.PydanticModel, collection="chosen_refusing_sheets"):
            layout: Annotated[SheetLayout, pydantic.AfterValidator(_only_columns)]
            content: Annotated[Columns | Rows, bsonic.ChosenBy("layout", {"columns": Columns, "rows": Rows})]


# ---- refusals never quote the value that chooses (it may come from a request) ----------------------

SENTINEL = "s3ntinel-572"


class Parcel(bsonic.Model, collection="chosen_parcels"):
    kind: Attr[str] = field(default="box")
    content: Attr[Grid | Stack] = field(chosen_by=("kind", {"box": Grid, "bag": Stack}))
    note: Attr[str] = field(default="")


def _refused[E: BaseException](kind: type[E], run: Any) -> E:
    with pytest.raises(kind) as caught:
        run()
    assert SENTINEL not in str(caught.value), str(caught.value)
    return caught.value


async def _refused_async[E: BaseException](kind: type[E], run: Any) -> E:
    with pytest.raises(kind) as caught:
        await run()
    assert SENTINEL not in str(caught.value), str(caught.value)
    return caught.value


async def test_refusals_never_quote_the_value_that_chooses() -> None:
    async with memory_client() as client:
        collection = client.collection("chosen_parcels")
        repository = client.model(Parcel)
        # A read of a stored value that chooses no member: its type, the value in .errors.
        await collection.insert_one({"_id": (key := bsonic.ObjectId()), "kind": SENTINEL, "content": {"size": 1}})
        error = await _refused_async(bsonic.DocumentDecodeError, lambda: repository.get(key))
        assert "content: the document's kind is a str that chooses no member of Grid | Stack" in str(error)
        assert [item.value for item in error.errors] == [SENTINEL]
        # A write of an instance.
        parcel = Parcel(kind=SENTINEL, content=Grid())
        error = await _refused_async(bsonic.ValidationError, lambda: repository.create(parcel))
        assert "kind is a str that chooses no member of Grid | Stack" in str(error)
        parcel = Parcel(kind="bag", content=Grid())
        error = await _refused_async(bsonic.ValidationError, lambda: repository.create(parcel))
        assert "content: a Grid, but kind chooses Stack: it would read back as Stack; set kind to 'box'" in str(error)
        # Update actions, and an upsert's filter.
        item = await Parcel.create(client, content=Grid())
        error = await _refused_async(ValueError, lambda: repository.update(item.id, Parcel.kind.set(SENTINEL)))
        assert "is set to a str that chooses no member of content (Grid | Stack): set it to 'box' or 'bag'" in str(
            error
        )
        await _refused_async(
            ValueError, lambda: repository.update(item.id, Parcel.kind.set(SENTINEL), Parcel.content.set(Grid()))
        )
        await _refused_async(
            ValueError,
            lambda: repository.update_many(
                (Parcel.id == bsonic.ObjectId()) & (Parcel.kind == SENTINEL),
                Parcel.content.set_on_insert(Stack()),
                upsert=True,
            ),
        )
        await _refused_async(
            ValueError,
            lambda: repository.update_many(
                (Parcel.id == bsonic.ObjectId()) & (Parcel.content == Grid()),
                Parcel.kind.set(SENTINEL),
                upsert=True,
            ),
        )
        # An upsert whose insert takes the instance's values.
        parcel = Parcel(kind="box", content=Grid())
        parcel.kind = SENTINEL
        await _refused_async(ValueError, lambda: repository.update(parcel, Parcel.content.set(Stack()), upsert=True))
        await _refused_async(ValueError, lambda: repository.update(parcel, Parcel.note.set("x"), upsert=True))


async def test_pydantic_refusals_never_quote_the_value_that_chooses() -> None:
    async with memory_client() as client:
        shipment = await Shipment.create(client, address=ShippingV1(street="Old Rd"))
        repository = client.model(Shipment)
        await _refused_async(
            ValueError,
            lambda: repository.update(shipment, A(Shipment.kind).set(SENTINEL), A(Shipment.box).set(_input(count=1))),
        )
        shipment.kind = SENTINEL
        await _refused_async(bsonic.ValidationError, shipment.save)
    # bsonic's own text of pydantic's error (pydantic adds the input to it, as it always does).
    with pytest.raises(pydantic.ValidationError) as caught:
        Shipment.model_validate({"address": {"street": "x"}, "kind": SENTINEL, "box": {"count": 2}})
    assert SENTINEL not in caught.value.errors()[0]["msg"]


class _PayloadV1(pydantic.BaseModel):
    a: int


class _PayloadV2(pydantic.BaseModel):
    a: int
    b: int


class _Card(bsonic.Document):
    a: Attr[int]


class _Tile(bsonic.Document):
    a: Attr[int]


def test_a_union_whose_documents_look_alike_names_a_field_that_could_choose_its_member() -> None:
    # A port whose member was picked by a sibling field (a schema version) is pointed at ChosenBy,
    # with the fields declared before the union that could choose it (#627).
    with pytest.raises(TypeError) as refused:

        class Event(bsonic.PydanticModel, collection="chosen_events"):
            schema_version: int
            payload: _PayloadV1 | _PayloadV2 | None = None

    message = str(refused.value)
    assert message.startswith("Event.payload: _PayloadV1 | _PayloadV2: _PayloadV1 and _PayloadV2 are both stored")
    assert (
        "with each member Annotated[_PayloadV1, Tag(...)]; or, when another field of the model says which member it "
        'is (a version number), let it choose: Annotated[_PayloadV1 | _PayloadV2 | None, bsonic.ChosenBy("schema_'
        'version", {1: _PayloadV1, 2: _PayloadV2})] (the field declared before it that can: schema_version; bsonic '
        "guide modeling, Unions); or store one of them differently (bsonic.UseCodec(...))"
    ) in message

    # What it says works, as it is written there.
    class Chosen(bsonic.PydanticModel, collection="chosen_events"):
        schema_version: int
        payload: Annotated[
            _PayloadV1 | _PayloadV2 | None, bsonic.ChosenBy("schema_version", {1: _PayloadV1, 2: _PayloadV2})
        ] = None

    assert type(Chosen.model_validate({"schema_version": 2, "payload": {"a": 1, "b": 2}}).payload) is _PayloadV2

    # Without such a field, it says what kind of field could; the model's id and timestamps never could.
    told = r'ChosenBy\("version", \{1: _PayloadV1, 2: _PayloadV2\}\)\] \(an int, a str, a Literal or an enum declared'
    with pytest.raises(TypeError, match=told):

        class Untold(bsonic.PydanticModel, collection="chosen_events"):
            id: str = pydantic.Field(default="x")
            payload: _PayloadV1 | _PayloadV2

    # A union inside a list is not one that a field chooses: the advice is as before.
    with pytest.raises(TypeError) as refused:

        class Listed(bsonic.PydanticModel, collection="chosen_events"):
            schema_version: int
            payloads: list[_PayloadV1 | _PayloadV2]

    assert "ChosenBy" not in str(refused.value)


def test_a_native_union_whose_documents_look_alike_names_a_field_that_could_choose_its_member() -> None:
    with pytest.raises(TypeError) as refused:

        class Board(bsonic.Model, collection="chosen_boards"):
            kind: Attr[Literal["card", "tile"]]
            size: Attr[str]
            item: Attr[_Card | _Tile]

    assert (
        'let it choose: field(chosen_by=("kind", {"card": _Card, "tile": _Tile})) (the fields declared before it '
        "that can: kind, size; bsonic guide modeling, Unions); or store one of them differently (codec=)"
    ) in str(refused.value)

    class Chosen(bsonic.Model, collection="chosen_boards"):
        kind: Attr[Literal["card", "tile"]]
        size: Attr[str]
        item: Attr[_Card | _Tile] = field(chosen_by=("kind", {"card": _Card, "tile": _Tile}))

    assert type(Chosen(kind="tile", size="s", item=_Tile(a=1)).item) is _Tile


class _Variant(enum.Enum):
    one = "one"
    two = "two"
    three = "three"


def test_the_field_a_look_alike_union_is_told_of_is_one_whose_example_works() -> None:
    # A version number before a str (a title), and every value of an enum, each giving a member: the
    # example builds as it is written. A Literal of fewer values than members cannot choose them all.
    with pytest.raises(TypeError) as refused:

        class Titled(bsonic.PydanticModel, collection="chosen_events"):
            title: str
            only: Literal["only"]
            schema_version: int
            payload: _PayloadV1 | _PayloadV2

    assert 'ChosenBy("schema_version", {1: _PayloadV1, 2: _PayloadV2})' in str(refused.value)
    assert "(the fields declared before it that can: title, schema_version;" in str(refused.value)
    with pytest.raises(TypeError) as refused:

        class Varied(bsonic.PydanticModel, collection="chosen_events"):
            variant: _Variant
            payload: _PayloadV1 | _PayloadV2

    told = 'ChosenBy("variant", {_Variant.one: _PayloadV1, _Variant.two: _PayloadV2, _Variant.three: _PayloadV2})'
    assert told in str(refused.value)

    class Chosen(bsonic.PydanticModel, collection="chosen_events"):
        variant: _Variant
        payload: Annotated[
            _PayloadV1 | _PayloadV2,
            bsonic.ChosenBy(
                "variant", {_Variant.one: _PayloadV1, _Variant.two: _PayloadV2, _Variant.three: _PayloadV2}
            ),
        ]

    chosen = Chosen.model_validate({"variant": "three", "payload": {"a": 1, "b": 2}})
    assert type(chosen.payload) is _PayloadV2
