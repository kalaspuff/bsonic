"""Unions of embedded models told apart by a function (pydantic's ``Discriminator(function)`` and ``Tag``)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import pydantic
import pytest
from pydantic import BaseModel, Discriminator, Tag, computed_field

import bsonic
from bsonic import expr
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


type Tagged = Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")]


class Board(bsonic.PydanticModel, collection="fn_boards"):
    # Inside lists, dicts, tuples and `| None`, the union's discriminator given as
    # Field(discriminator=Discriminator(function)) in an inner Annotated, as pydantic takes it.
    blocks: list[Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))]] = pydantic.Field(
        default_factory=list
    )
    named: dict[str, Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))]] = pydantic.Field(
        default_factory=dict
    )
    pair: tuple[Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))], int] | None = None
    maybe: list[Annotated[Tagged, pydantic.Field(discriminator=Discriminator(shape))] | None] = pydantic.Field(
        default_factory=list
    )


async def test_a_function_given_as_field_discriminator_inside_containers() -> None:
    async with memory_client() as client:
        board = await Board.create(
            client,
            blocks=[Grid(columns=2), Rows(rows=3)],
            named={"a": Rows(rows=4), "b": Grid()},
            pair=(Rows(rows=5), 1),
            maybe=[None, Grid(columns=6)],
        )
        read = await client.model(Board).get_or_raise(board.id)
        assert read == board
        assert [type(block) for block in read.blocks] == [Grid, Rows]
        assert {key: type(value) for key, value in read.named.items()} == {"a": Rows, "b": Grid}
        assert read.pair is not None
        assert type(read.pair[0]) is Rows
        assert read.maybe == [None, Grid(columns=6)]
        stored = await client.collection("fn_boards").find_one({"_id": board.id})
        assert stored is not None
        assert stored["blocks"] == [{"columns": 2}, {"rows": 3}]


class Square(BaseModel):
    kind: Literal["square"] = "square"
    side: int = 1


class Circle(BaseModel):
    kind: Literal["circle"] = "circle"
    radius: int = 1


def figure(value: Any) -> str:
    if isinstance(value, dict):
        return "square" if "side" in value else "circle"
    return "square" if isinstance(value, Square) else "circle"


type Figure = Annotated[Square, Tag("square")] | Annotated[Circle, Tag("circle")]


class Drawing(bsonic.PydanticModel, collection="fn_drawings"):
    # The members share a Literal field, which bsonic would infer as the discriminator: the
    # function given in the inner Annotated is used instead.
    by_function: list[Annotated[Figure, pydantic.Field(discriminator=Discriminator(figure))]] = pydantic.Field(
        default_factory=list
    )
    # A field name inside Discriminator(...), and a bare Discriminator(...), in a container.
    by_name: list[Annotated[Square | Circle, pydantic.Field(discriminator=Discriminator("kind"))]] = pydantic.Field(
        default_factory=list
    )
    bare: dict[str, Annotated[Square | Circle, Discriminator("kind")]] = pydantic.Field(default_factory=dict)


def test_schema_of_a_discriminator_inside_containers() -> None:
    fields = bsonic.schema_of(Drawing).fields
    by_function = fields["by_function"].type.element
    assert by_function is not None
    assert by_function.kind == "tagged"
    assert by_function.discriminator is None  # the function, not the inferred "kind"
    by_name = fields["by_name"].type.element
    assert by_name is not None
    assert by_name.discriminator == "kind"
    bare = fields["bare"].type.element
    assert bare is not None
    assert bare.discriminator == "kind"
    blocks = bsonic.schema_of(Board).fields["blocks"].type.element
    assert blocks is not None
    assert blocks.kind == "tagged"
    assert blocks.classes == (Grid, Rows)


async def test_a_discriminator_inside_containers_round_trips() -> None:
    async with memory_client() as client:
        drawing = await Drawing.create(
            client,
            by_function=[Circle(radius=2), Square(side=3)],
            by_name=[Square(side=4), Circle()],
            bare={"x": Circle(radius=5)},
        )
        read = await client.model(Drawing).get_or_raise(drawing.id)
        assert read == drawing
        assert [type(item) for item in read.by_function] == [Circle, Square]
        assert [type(item) for item in read.by_name] == [Square, Circle]
        assert type(read.bare["x"]) is Circle


class Sparse(BaseModel):
    columns: Annotated[int | None, bsonic.StoreNone(False)] = None  # Sparse() is stored as {}


class Dense(BaseModel):
    rows: int = 1


def lenient(value: Any) -> str:
    """Reads any document without "rows" as a Sparse one, and one without keys as a Dense one: {} is Dense."""
    if isinstance(value, dict):
        return "dense" if not value or "rows" in value else "sparse"
    return "sparse" if isinstance(value, Sparse) else "dense"


def tell(value: Any) -> str | None:
    """As the guide's shape(): a document without the keys of either member is no member's (None)."""
    if isinstance(value, dict):
        return "sparse" if "columns" in value else "dense" if "rows" in value else None
    return "sparse" if isinstance(value, Sparse) else "dense"


def picky(value: Any) -> str:
    if isinstance(value, dict):
        return {"columns": "sparse", "rows": "dense"}[next(iter(value))]  # KeyError or StopIteration on {}
    return "sparse" if isinstance(value, Sparse) else "dense"


type Lenient = Annotated[Annotated[Sparse, Tag("sparse")] | Annotated[Dense, Tag("dense")], Discriminator(lenient)]


class Sheet(bsonic.PydanticModel, collection="fn_sheets"):
    body: Lenient
    pages: list[Lenient] = pydantic.Field(default_factory=list)
    told: Annotated[Annotated[Sparse, Tag("sparse")] | Annotated[Dense, Tag("dense")], Discriminator(tell)] = (
        pydantic.Field(default_factory=Dense)
    )
    picked: Annotated[Annotated[Sparse, Tag("sparse")] | Annotated[Dense, Tag("dense")], Discriminator(picky)] = (
        pydantic.Field(default_factory=Dense)
    )


async def test_a_write_refuses_a_member_that_the_function_reads_back_as_another() -> None:
    # Sparse() is stored as {} (store_none=False), which the function reads as Dense: the document
    # would have read back as another member, silently. The write refuses it, naming the field.
    async with memory_client() as client:
        with pytest.raises(
            bsonic.ValidationError,
            match=r"body: the discriminator function of Sparse \| Dense gives the tag of Dense for the document "
            r"this Sparse is stored as: it would read back as Dense",
        ):
            await Sheet.create(client, body=Sparse())
        with pytest.raises(bsonic.ValidationError, match=r"pages\[1\]: the discriminator .*read back as Dense"):
            await Sheet.create(client, body=Dense(), pages=[Sparse(columns=2), Sparse()])
        sheet = await Sheet.create(client, body=Sparse(columns=2), pages=[Dense(rows=0)])
        sheet.body = Sparse()
        with pytest.raises(bsonic.ValidationError, match=r"body: the discriminator function"):
            await sheet.save()

        async def in_transaction() -> None:
            async with client.transaction() as tx:
                tx.save(sheet)

        with pytest.raises(bsonic.ValidationError, match=r"body: the discriminator function"):
            await in_transaction()
        batch = client.batch_writer()
        batch.save(sheet)
        with pytest.raises(bsonic.ValidationError, match=r"body: the discriminator function"):
            await batch.flush()
        assert (await client.model(Sheet).get_or_raise(sheet.id)).body == Sparse(columns=2)  # nothing was written


async def test_only_what_a_write_stores_is_checked() -> None:
    async with memory_client() as client:
        # Stored by another writer as {"columns": null}: it reads as a Sparse, which bsonic would store
        # as {} (read back as Dense). A save that leaves it as it is stores nothing of it: not refused.
        await client.collection("fn_sheets").insert_one({"_id": bsonic.ObjectId(), "body": {"columns": None}})
        sheet = await Sheet.find(client).one()
        assert sheet.body == Sparse()
        sheet.pages = [Dense(rows=3)]
        await sheet.save()
        # A filter stores nothing: it finds the documents stored as {} (here, none).
        assert await Sheet.find(client, Sheet.body == Sparse()).count() == 0  # type: ignore[arg-type]
        assert sheet.to_document()["body"] == {}  # what a write would store, unchecked
        # What a save changes (and put() and create(), which store it whole) is checked.
        await sheet.refresh()
        sheet.pages = [Sparse()]
        with pytest.raises(bsonic.ValidationError, match=r"pages\[0\]: the discriminator function"):
            await sheet.save()
        sheet.pages = []
        with pytest.raises(bsonic.ValidationError, match=r"body: the discriminator function"):
            await client.model(Sheet).put(sheet)
        sheet.body = Dense()
        await sheet.save()  # the old member is replaced: repaired
        assert (await client.model(Sheet).get_or_raise(sheet.id)).body == Dense()


class Holder(BaseModel):
    a: Lenient = pydantic.Field(default_factory=Dense)
    b: int = 0
    named: dict[str, Lenient] = pydantic.Field(default_factory=dict)


class Shelf(bsonic.PydanticModel, collection="fn_shelves"):
    holder: Holder = pydantic.Field(default_factory=Holder)


async def test_a_save_checks_only_the_unions_where_it_changes_a_path() -> None:
    async with memory_client() as client:
        # holder.a and holder.named.x were stored as {"columns": null}: read as Sparse, written as {}.
        stored = {"a": {"columns": None}, "b": 0, "named": {"x": {"columns": None}, "y": {"rows": 1}}}
        await client.collection("fn_shelves").insert_one({"_id": bsonic.ObjectId(), "holder": stored})
        shelf = await Shelf.find(client).one()
        shelf.holder.b = 1  # sets holder.b only
        await shelf.save()
        await shelf.refresh()
        shelf.holder.named["y"] = Dense(rows=2)  # sets holder.named.y only
        await shelf.save()
        await shelf.refresh()
        shelf.holder.named["y"] = Sparse()  # sets holder.named.y to {}: read back as Dense
        with pytest.raises(bsonic.ValidationError, match=r"holder\.named.*: the discriminator function"):
            await shelf.save()
        await shelf.refresh()
        shelf.holder.a = Sparse()  # as read: nothing changes, nothing is checked
        await shelf.save()
        shelf.holder.a = Dense(rows=5)
        await shelf.save()
        shelf.holder.a = Sparse()  # sets holder.a to {}
        with pytest.raises(bsonic.ValidationError, match=r"holder\.a: the discriminator function"):
            await shelf.save()
        assert (await client.model(Shelf).get_or_raise(shelf.id)).holder.b == 1


async def test_a_write_refuses_a_member_whose_document_the_function_cannot_tell() -> None:
    async with memory_client() as client:
        # A function as the guide's shape() gives None for {}: a tag that no member has.
        with pytest.raises(
            bsonic.ValidationError,
            match=r"told: the discriminator function of Sparse \| Dense gives None, a tag that Sparse \| Dense does "
            r"not declare, for the document this Sparse is stored as",
        ):
            await Sheet.create(client, body=Dense(), told=Sparse())
        # A function that raises on it refuses the write too, with its exception.
        with pytest.raises(
            bsonic.ValidationError,
            match=r"picked: the discriminator function of Sparse \| Dense cannot read the document this Sparse is "
            r"stored as: it raised StopIteration",
        ):
            await Sheet.create(client, body=Dense(), picked=Sparse())
        written = await Sheet.create(client, body=Dense(), told=Sparse(columns=0), picked=Sparse(columns=1))
        assert await client.model(Sheet).get_or_raise(written.id) == written


# ---- native models: field(discriminator=function), whose function returns the class ----------------


class Panel(bsonic.Document):
    columns: bsonic.Attr[int | None] = bsonic.field(default=None, store_none=False)


class Strip(bsonic.Document):
    rows: bsonic.Attr[int] = bsonic.field(default=1)


def panel_or_strip(document: dict[str, Any]) -> type:
    """The class of a stored document: Strip has "rows"; anything else is a Panel."""
    return Strip if "rows" in document else Panel


def known_only(document: dict[str, Any]) -> type | None:
    return Panel if "columns" in document else Strip if "rows" in document else None


class Desk(bsonic.Model, collection="fn_desks"):
    main: bsonic.Attr[Panel | Strip] = bsonic.field(discriminator=panel_or_strip)
    more: bsonic.Attr[list[Panel | Strip]] = bsonic.field(default_factory=list, discriminator=panel_or_strip)
    side: bsonic.Attr[Panel | Strip | None] = bsonic.field(default=None, discriminator=known_only)


async def test_a_native_union_told_apart_by_a_function_that_returns_the_class() -> None:
    async with memory_client() as client:
        board = await Desk.create(client, main=Strip(rows=2), more=[Panel(columns=2), Strip()], side=Panel(columns=1))
        read = await client.model(Desk).get_or_raise(board.id)
        assert read == board
        assert isinstance(read.main, Strip)
        assert [type(item) for item in read.more] == [Panel, Strip]
        stored = await client.collection("fn_desks").find_one({"_id": board.id})
        assert stored is not None
        assert stored["main"] == {"rows": 2}  # nothing is stored to tell them apart
        # A stored document the function gives no class of is refused, naming the field.
        await client.collection("fn_desks").update_one({"_id": board.id}, {"$set": {"side": {"other": 1}}})
        with pytest.raises(bsonic.DocumentDecodeError, match=r"side: .*discriminator function gave None"):
            await client.model(Desk).get(board.id)


async def test_a_native_union_told_apart_by_a_function_refuses_a_write_that_reads_back_as_another() -> None:
    async with memory_client() as client:
        # Panel(columns=None) is stored as {}, which the function reads as a Panel: fine.
        await Desk.create(client, main=Panel(columns=None))
        # known_only() gives None for {}: the write is refused, naming the field.
        with pytest.raises(
            bsonic.ValidationError, match=r"side: the discriminator function of Panel \| Strip gives None"
        ):
            await Desk.create(client, main=Strip(), side=Panel(columns=None))


def test_a_native_function_discriminator_names_classes_of_their_own() -> None:
    class Other(bsonic.Document):  # another class named Panel
        pass

    Other.__name__ = "Panel"
    with pytest.raises(TypeError, match=r"two members of the union are named Panel"):

        class Clash(bsonic.Model, collection="fn_clash"):
            main: bsonic.Attr[Panel | Other] = bsonic.field(discriminator=panel_or_strip)

    schema = bsonic.schema_of(Desk).fields["main"]
    assert schema.type.kind == "tagged"
    assert schema.discriminator is None


# ---- update actions: what they store is checked, what they compare with is not (#364) ------------------

A = bsonic.attr
_READS_AS_DENSE = (
    r"the discriminator function of Sparse \| Dense gives the tag of Dense for the document this Sparse is stored as"
)


@pytest.mark.parametrize(
    ("build", "where"),
    [
        (lambda: A(Sheet.body).set(Sparse()), "body"),
        (lambda: A(Sheet.body).set_on_insert(Sparse()), "body"),
        (lambda: A(Sheet.pages)[0].set(Sparse()), r"pages\[0\]"),
        (lambda: A(Sheet.pages).set([Dense(), Sparse()]), r"pages\[1\]"),
        (lambda: A(Sheet.pages).push(Sparse()), "pages"),
        (lambda: A(Sheet.pages).append([Sparse()]), "pages"),
        (lambda: A(Sheet.pages).prepend([Sparse()]), "pages"),
        (lambda: A(Sheet.pages).add_to_set([Sparse()]), "pages"),
        (lambda: A(Sheet.body).min(Sparse()), "body"),
        (lambda: A(Sheet.body).max(Sparse()), "body"),
        (lambda: A(Shelf.holder).set(Holder(a=Sparse())), r"holder\.a"),
        (lambda: A(Shelf.holder).a.set(Sparse()), r"holder\.a"),
        (lambda: A(Shelf.holder).named.set({"x": Sparse()}), r"holder\.named"),
        # Constants that a pipeline update stores: the branches of cond() and the default of if_null().
        (lambda: A(Sheet.body).set(expr.cond(A(Sheet.told) == Dense(), A(Sheet.body), Sparse())), "body"),
        (lambda: A(Sheet.body).set(A(Sheet.told).if_null(Sparse())), "body"),
    ],
)
def test_update_actions_refuse_a_member_that_the_function_reads_back_as_another(build: Any, where: str) -> None:
    with pytest.raises(bsonic.ValidationError, match=rf"{where}.*{_READS_AS_DENSE}"):
        build()


def test_native_update_actions_refuse_a_member_that_the_function_cannot_tell() -> None:
    with pytest.raises(bsonic.ValidationError, match=r"side: the discriminator function of Panel \| Strip gives None"):
        Desk.side.set(Panel(columns=None))
    with pytest.raises(bsonic.ValidationError, match=r"side: the discriminator function of Panel \| Strip gives None"):
        Desk.side.set(expr.cond(Desk.main == Strip(), Desk.side, Panel(columns=None)))
    Desk.main.set(Panel(columns=None))  # panel_or_strip() reads {} as a Panel
    Desk.more.push(Panel(columns=None), Strip())


def test_conditions_and_removals_are_not_checked() -> None:
    # A filter stores nothing: it finds the documents stored as {}, to repair them.
    for condition in (
        A(Sheet.body) == Sparse(),
        A(Sheet.body) != Sparse(),
        A(Sheet.body).is_in([Sparse()]),
        A(Sheet.pages).contains(Sparse()),
        Desk.side == Panel(columns=None),
    ):
        assert condition is not None
    A(Sheet.pages).pull(Sparse())
    # A constant that a pipeline update compares with, rather than stores.
    A(Sheet.body).set(expr.cond(A(Sheet.body) == Sparse(), Dense(), A(Sheet.body)))
    A(Sheet.body).set(Sparse(columns=2))
    A(Sheet.pages).push(Sparse(columns=2), Dense())


async def test_update_actions_are_checked_on_their_way_to_the_deployment() -> None:
    async with memory_client() as client:
        sheet = await Sheet.create(client, body=Dense(), pages=[Dense(rows=2)])
        with pytest.raises(bsonic.ValidationError, match=_READS_AS_DENSE):
            await client.model(Sheet).update(sheet, A(Sheet.pages).push(Sparse()))
        await client.model(Sheet).update(
            sheet, A(Sheet.pages).push(Sparse(columns=3)), A(Sheet.body).set(Sparse(columns=1))
        )
        read = await client.model(Sheet).get_or_raise(sheet.id)
        assert read.pages == [Dense(rows=2), Sparse(columns=3)]
        assert read.body == Sparse(columns=1)
        # Stored as {} by another writer: a filter finds it, and an update repairs it.
        await client.collection("fn_sheets").update_one({"_id": sheet.id}, {"$set": {"body": {}}})
        found = await client.model(Sheet).update_many(A(Sheet.body) == Sparse(), A(Sheet.body).set(Sparse(columns=0)))
        assert found.matched_count == 1


class Defaulted(bsonic.PydanticModel, collection="fn_defaulted"):
    key: str
    body: Lenient = pydantic.Field(default_factory=Sparse)


async def test_an_upserts_defaults_are_checked() -> None:
    async with memory_client() as client:
        with pytest.raises(bsonic.ValidationError, match=rf"body.*{_READS_AS_DENSE}"):
            await client.model(Defaulted).update_many(
                A(Defaulted.key) == "a", A(Defaulted.key).set_on_insert("a"), upsert=True
            )
        assert await client.collection("fn_defaulted").count_documents({}) == 0


class Summarized(bsonic.PydanticModel, collection="fn_summarized"):
    rows: int | None = None
    label: str = ""

    @computed_field
    @bsonic.stored
    def summary(self) -> Lenient:
        """A Sparse() (stored as {}, which lenient() reads as Dense) while rows is None."""
        return Sparse() if self.rows is None else Dense(rows=self.rows)


async def test_a_stored_propertys_value_is_checked_when_an_update_computes_it() -> None:
    async with memory_client() as client:
        written = await Summarized.create(client, rows=2)
        with pytest.raises(bsonic.ValidationError, match=rf"summary.*{_READS_AS_DENSE}"):
            await client.model(Summarized).update(written, A(Summarized.rows).set(None))
        # An upsert of an instance stores it on insert, though the update leaves what it reads alone.
        with pytest.raises(bsonic.ValidationError, match=rf"summary.*{_READS_AS_DENSE}"):
            await client.model(Summarized).update(Summarized(rows=None), A(Summarized.label).set("x"), upsert=True)
        await client.model(Summarized).update(written, A(Summarized.rows).set(3))
        stored = await client.collection("fn_summarized").find_one({"_id": written.id})
        assert stored is not None
        assert stored["summary"] == {"rows": 3}


# ---- update actions of a part of a member: the function reads the whole document (#367) ----------------

_PART = r"told apart by a discriminator function of the whole stored document"


@pytest.mark.parametrize(
    ("build", "holder"),
    [
        (lambda: Desk.side.columns.set(None), r"Desk\.side"),  # a $unset: the side would be stored as {}
        (lambda: Desk.side.columns.set(2), r"Desk\.side"),
        (lambda: Desk.side.columns.remove(), r"Desk\.side"),
        (lambda: Desk.side.rows.increment(), r"Desk\.side"),
        (lambda: Desk.main.rows.set(5), r"Desk\.main"),  # on a stored Panel: read back as a Strip
        (lambda: Desk.main.rows.set_on_insert(5), r"Desk\.main"),
        (lambda: Desk.main.columns.rename_to("cols"), r"Desk\.main"),
        (lambda: Desk.more[0].columns.set(1), r"Desk\.more\[0\]"),
        (lambda: Desk.more.each().rows.max(3), r"Desk\.more\.each\(\)"),
        (lambda: Desk.side.rows.set(Desk.side.rows + 1), r"Desk\.side"),  # a pipeline update
        (lambda: A(Sheet.body).columns.set(2), r"Sheet\.body"),
        (lambda: A(Shelf.holder).a.rows.set(2), r"Shelf\.holder\.a"),
        (lambda: A(Shelf.holder).named["x"].rows.set(2), r"Shelf\.holder\.named\['x'\]"),
    ],
)
def test_update_actions_of_a_part_of_a_member_are_refused(build: Any, holder: str) -> None:
    with pytest.raises(TypeError, match=rf"{holder} is .*{_PART}.*: set {holder} to a whole member"):
        build()


class Frame(bsonic.Document):
    inner: bsonic.Attr[Panel | Strip] = bsonic.field(discriminator=panel_or_strip)


class Plain(bsonic.Document):
    size: bsonic.Attr[int] = bsonic.field(default=1)


def frame_or_plain(document: dict[str, Any]) -> type:
    return Frame if "inner" in document else Plain


class Wall(bsonic.Model, collection="fn_walls"):
    hung: bsonic.Attr[Frame | Plain] = bsonic.field(discriminator=frame_or_plain)


def test_a_union_in_a_member_of_a_union_is_set_whole_through_the_outermost() -> None:
    # Wall.hung.inner is a part of Wall.hung, so only Wall.hung may be set whole.
    for build in (lambda: Wall.hung.inner.rows.set(2), lambda: Wall.hung.inner.set(Strip(rows=2))):
        with pytest.raises(TypeError, match=rf"{_PART}.*: set Wall\.hung to a whole member"):
            build()
    Wall.hung.set(Frame(inner=Strip(rows=2)))


def test_conditions_on_a_part_of_a_member_and_updates_of_whole_members_are_fine() -> None:
    assert (Desk.side.columns == 2) is not None
    assert (Desk.more[0].rows > 1) is not None
    assert (A(Sheet.body).columns == 2) is not None
    Desk.side.set(Panel(columns=2))
    Desk.more[0].set(Strip(rows=2))
    A(Shelf.holder).b.set(2)  # a field of the holder beside the union


async def test_a_part_of_a_member_changes_through_the_whole_member_or_a_save() -> None:
    async with memory_client() as client:
        desk = await Desk.create(client, main=Panel(columns=2), side=Panel(columns=2))
        with pytest.raises(TypeError, match=_PART):
            await client.model(Desk).update(desk, Desk.main.rows.set(5))
        updated = await client.model(Desk).update(desk, Desk.main.set(Panel(columns=3)))
        assert updated.main == Panel(columns=3)
        desk.side = Panel(columns=None)  # stored as {}, which known_only() gives no class of
        with pytest.raises(bsonic.ValidationError, match=r"side: the discriminator function"):
            await desk.save()
        desk.side = Panel(columns=5)
        await desk.save()
        assert (await client.model(Desk).get_or_raise(desk.id)).side == Panel(columns=5)


# ---- refusals never quote what the function read or gave, nor its exception's text -----------------

SENTINEL = "s3ntinel-572"


class Left(BaseModel):
    kind: str = "left"


class Right(BaseModel):
    kind: str = "right"


def by_kind(value: Any) -> str:
    """The stored kind: "raise..." makes the function raise, quoting it; another unknown kind is its tag."""
    if not isinstance(value, dict):
        return "left" if isinstance(value, Left) else "right"
    kind = value["kind"]
    if kind.startswith("raise"):
        raise ValueError(f"no member for {kind}")
    return kind


class Sided(bsonic.PydanticModel, collection="fn_sided"):
    side: Annotated[Annotated[Left, Tag("left")] | Annotated[Right, Tag("right")], Discriminator(by_kind)]


async def test_refusals_never_quote_what_the_function_reads_or_raises() -> None:
    async with memory_client() as client:
        repository = client.model(Sided)
        # Writes: a tag no member has, another member's tag, and the function's exception (its __cause__).
        with pytest.raises(bsonic.ValidationError) as caught:
            await repository.create(Sided(side=Left(kind=SENTINEL)))
        assert SENTINEL not in str(caught.value)
        assert "side: the discriminator function of Left | Right gives a str, a tag that Left | Right does not " in (
            str(caught.value)
        )
        with pytest.raises(bsonic.ValidationError) as caught:
            await repository.create(Sided(side=Left(kind="right")))
        assert "side: the discriminator function of Left | Right gives the tag of Right for the document this Left" in (
            str(caught.value)
        )
        with pytest.raises(bsonic.ValidationError) as caught:
            await repository.create(Sided(side=Left(kind=f"raise {SENTINEL}")))
        assert SENTINEL not in str(caught.value)
        assert "cannot read the document this Left is stored as: it raised ValueError" in str(caught.value)
        assert isinstance(caught.value.__cause__, ValueError)
        assert SENTINEL in str(caught.value.__cause__)
        # Reads.
        collection = client.collection("fn_sided")
        await collection.insert_one({"_id": (key := bsonic.ObjectId()), "side": {"kind": SENTINEL}})
        with pytest.raises(bsonic.DocumentDecodeError) as decoded:
            await repository.get(key)
        assert SENTINEL not in str(decoded.value)
        assert "side: a document whose discriminator function gave a str, a tag that Left | Right does not" in str(
            decoded.value
        )
        await collection.replace_one({"_id": key}, {"side": {"kind": f"raise {SENTINEL}"}})
        with pytest.raises(bsonic.DocumentDecodeError) as decoded:
            await repository.get(key)
        assert SENTINEL not in str(decoded.value)
        assert "cannot read the stored document: it raised ValueError" in str(decoded.value)
        assert isinstance(decoded.value.__cause__, ValueError)
        assert SENTINEL in str(decoded.value.__cause__)
