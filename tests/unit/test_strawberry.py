# pyrefly: ignore-errors
"""``bsonic.strawberry``: GraphQL types of models with ids and references, and the loader of referenced documents.

Without ``from __future__ import annotations``: Strawberry reads ``Private`` and ``auto`` from real annotations.
"""

import collections.abc
import dataclasses
import datetime
import functools
import inspect
import itertools
import typing
from typing import Any, Literal

import pytest

strawberry = pytest.importorskip("strawberry")
pydantic = pytest.importorskip("pydantic")

import bsonic  # noqa: E402
import bsonic.strawberry as bsonic_strawberry  # noqa: E402
from bsonic.testing import memory_client  # noqa: E402


class Writer(bsonic.PydanticModel, collection="gql_writers"):
    name: str


class Note(bsonic.PydanticModel, collection="gql_notes"):
    text: str
    writer: bsonic.Ref[Writer]
    editors: list[bsonic.Ref[Writer]] = pydantic.Field(default_factory=list)
    reviewer: bsonic.Ref[Writer] | None = None
    tags: list[bsonic.ObjectId] = pydantic.Field(default_factory=list)


@bsonic_strawberry.type(model=Writer)
class WriterType:
    id: strawberry.auto
    name: strawberry.auto


@bsonic_strawberry.type(model=Note)
class NoteType:
    id: strawberry.auto
    text: strawberry.auto
    editors: strawberry.auto
    reviewer: strawberry.auto
    tags: strawberry.auto
    writer: strawberry.Private[bsonic.Ref[Writer]]

    @strawberry.field(name="writer")
    async def writer_object(self, info: strawberry.Info) -> WriterType | None:
        return await info.context["writers"].load(self.writer)


@bsonic_strawberry.type(model=Note, name="NoteIds")
class NoteIdsType:
    writer: strawberry.auto  # the id: the field is not a resolver here


@bsonic_strawberry.input(model=Note)
class NoteIn:
    text: strawberry.auto
    writer: strawberry.auto
    editors: strawberry.auto


@strawberry.type
class Query:
    @strawberry.field
    async def notes(self) -> list[NoteType]:
        return [NoteType.from_pydantic(note) for note in await Note.find().all()]

    @strawberry.field
    async def note_ids(self) -> list[NoteIdsType]:
        return [NoteIdsType.from_pydantic(note) for note in await Note.find().all()]


@strawberry.type
class Mutation:
    @strawberry.mutation
    async def add_note(self, data: NoteIn) -> NoteType:
        note = data.to_pydantic()
        await note.save()
        return NoteType.from_pydantic(note)


schema = strawberry.Schema(Query, mutation=Mutation)


def in_memory_client(test: Any) -> Any:
    """Runs an async test with a client of the in-memory MongoDB as its scope (no default client is left set)."""

    @functools.wraps(test)
    async def run() -> None:
        client = memory_client()
        with bsonic.use(client):
            await test(client)

    run.__signature__ = inspect.Signature()  # type: ignore[attr-defined]  # no fixtures: the client is made here
    return run


def test_a_reference_or_an_object_id_is_an_id_in_the_schema() -> None:
    printed = str(schema)
    assert "type NoteIds {\n  writer: ID!\n}" in printed
    assert "  editors: [ID!]!\n  reviewer: ID\n  tags: [ID!]!" in printed
    assert "input NoteIn {\n  text: String!\n  writer: ID!\n  editors: [ID!]! = []\n}" in printed
    assert "type WriterType {\n  id: ID!\n  name: String!\n}" in printed


@in_memory_client
async def test_ids_and_references_are_the_ids_of_documents_and_loaded_documents_share_a_query(
    client: bsonic.Client,
) -> None:
    ada = await Writer.create(name="Ada")
    grace = await Writer.create(name="Grace")
    tag = bsonic.ObjectId()
    for number, writer in enumerate([ada, grace, ada, ada]):
        await Note.create(
            text=f"n{number}",
            writer=bsonic.Ref(writer),
            editors=[bsonic.Ref(grace)],
            reviewer=bsonic.Ref(ada),
            tags=[tag],
        )
    loader = bsonic_strawberry.ref_loader(WriterType.from_pydantic, client=client)

    query = "{ notes { id text writer { id name } editors reviewer tags } noteIds { writer } }"
    with bsonic.collect() as usage:
        result = await schema.execute(query, context_value={"writers": loader})
    assert result.errors is None
    assert result.data is not None
    notes = result.data["notes"]
    assert [note["writer"]["name"] for note in notes] == ["Ada", "Grace", "Ada", "Ada"]
    assert {note["writer"]["id"] for note in notes} == {str(ada.id), str(grace.id)}
    assert all(note["editors"] == [str(grace.id)] and note["reviewer"] == str(ada.id) for note in notes)
    assert all(note["tags"] == [str(tag)] for note in notes)
    assert [item["writer"] for item in result.data["noteIds"]] == [str(ada.id), str(grace.id), str(ada.id), str(ada.id)]
    # Two finds of notes, and the writers of the four notes in one query, not four.
    assert [record.collection for record in usage.records].count("gql_writers") == 1
    assert usage.calls == 3


@in_memory_client
async def test_a_reference_to_a_deleted_document_loads_none_and_input_ids_become_references(
    client: bsonic.Client,
) -> None:
    gone = bsonic.ObjectId()
    loader = bsonic_strawberry.ref_loader(WriterType.from_pydantic, client=client)
    kept = await Writer.create(name="Kept")
    mutation = (
        "mutation($writer: ID!, $editors: [ID!]!) "
        '{ addNote(data: {text: "t", writer: $writer, editors: $editors}) { id writer { name } editors } }'
    )
    variables = {"writer": str(gone), "editors": [str(kept.id)]}
    result = await schema.execute(mutation, variable_values=variables, context_value={"writers": loader})
    assert result.errors is None
    assert result.data is not None
    assert result.data["addNote"]["writer"] is None  # a Writer by that id does not exist
    assert result.data["addNote"]["editors"] == [str(kept.id)]
    stored = await Note.get(bsonic.ObjectId(result.data["addNote"]["id"]))
    assert stored is not None
    assert stored.writer == bsonic.Ref(Writer, gone)
    assert stored.editors == [bsonic.Ref(Writer, kept.id)]


@in_memory_client
async def test_an_id_that_is_not_the_targets_is_refused_before_anything_is_stored(client: bsonic.Client) -> None:
    loader = bsonic_strawberry.ref_loader(WriterType.from_pydantic, client=client)
    mutation = 'mutation { addNote(data: {text: "t", writer: "not an id", editors: []}) { id } }'
    result = await schema.execute(mutation, context_value={"writers": loader})
    assert result.errors
    assert await Note.find().count() == 0


def test_a_field_you_annotate_yourself_is_left_as_declared() -> None:
    @bsonic_strawberry.type(model=Note, name="NoteKept")
    class Kept:
        text: strawberry.auto
        tags: list[str]  # declared: the application renders them itself

    fields = {field.name: field for field in Kept.__strawberry_definition__.fields}
    assert fields["tags"].type == list[str]


def test_all_fields_gives_the_ids_of_every_reference() -> None:
    @bsonic_strawberry.type(model=Note, all_fields=True, name="NoteAll")
    class All:
        pass

    printed = str(strawberry.Schema(query=_query_of(All)))
    assert "type NoteAll {" in printed
    assert "  writer: ID!\n" in printed


def _query_of(kind: type) -> type:
    @strawberry.type
    class Root:
        @strawberry.field
        def one(self) -> kind:  # type: ignore[valid-type]
            raise NotImplementedError

    return Root


def test_the_decorators_refuse_what_is_not_a_pydantic_model() -> None:
    class Plain(bsonic.Model, collection="gql_plain"):
        name: bsonic.Attr[str]

    with pytest.raises(TypeError, match=r"takes a bsonic\.PydanticModel"):

        @bsonic_strawberry.type(model=Plain)
        class PlainType:
            name: strawberry.auto


def test_the_module_loads_when_it_is_used() -> None:
    assert bsonic.strawberry is bsonic_strawberry


class Label(bsonic.PydanticModel, collection="gql_labels"):
    id: typing.Annotated[int, bsonic.Id()]
    name: str


class Sticker(bsonic.PydanticModel, collection="gql_stickers"):
    label: bsonic.Ref[Label]
    more: list[bsonic.Ref[Label]] = pydantic.Field(default_factory=list)
    maybe: bsonic.Ref[Label] | None = None
    abstract: collections.abc.Sequence[bsonic.Ref[Label]] | None = None


@bsonic_strawberry.input(model=Sticker)
class StickerIn:
    label: strawberry.auto
    more: strawberry.auto
    maybe: strawberry.auto
    abstract: strawberry.auto


def test_the_id_of_a_reference_to_a_model_with_an_int_id_is_the_number() -> None:
    sticker = StickerIn(
        label=strawberry.ID("5"), more=[strawberry.ID("6")], maybe=strawberry.ID("7"), abstract=[strawberry.ID("8")]
    ).to_pydantic()
    assert sticker.label == bsonic.Ref(Label, 5)
    assert sticker.more == [bsonic.Ref(Label, 6)]
    assert sticker.maybe == bsonic.Ref(Label, 7)
    assert sticker.abstract == [bsonic.Ref(Label, 8)]
    assert StickerIn(label=strawberry.ID("5"), more=[], maybe=None, abstract=None).to_pydantic().maybe is None
    with pytest.raises(pydantic.ValidationError, match="Label"):
        StickerIn(label=strawberry.ID("five"), more=[], maybe=None, abstract=None).to_pydantic()


type Status = Literal["todo", "doing", "done"]
type Statuses = list[Status]


class Task(bsonic.PydanticModel, collection="gql_tasks"):
    title: str
    status: Status
    plain: Literal["a", "b"] = "a"
    maybe: Status | None = None
    several: Statuses = pydantic.Field(default_factory=list)
    annotated: typing.Annotated[Status, "doc"] = "todo"
    options: list[Literal["x", "y"]] = pydantic.Field(default_factory=list)
    level: Literal[1, 2] = 1
    flag: Literal[True] = True
    mixed: Literal["a", 1] = "a"


@pytest.mark.parametrize("name", ["status", "plain", "maybe", "several", "annotated", "options"])
@pytest.mark.parametrize("decorator", [bsonic_strawberry.type, bsonic_strawberry.input])
def test_a_literal_field_as_auto_is_refused_with_what_to_write_instead(name: str, decorator: Any) -> None:
    # GraphQL has no Literal, and Strawberry's own message names the alias ("Unexpected type 'Status'") when the schema
    # is built: the decorator says it when the type is declared (#224), for a Literal written in the model or behind
    # a PEP 695 alias, alone or in an optional, a list or an Annotated.
    class Declared:
        __annotations__ = {"title": strawberry.auto, name: strawberry.auto}

    with pytest.raises(TypeError, match=rf"Task\.{name} is a Literal.*declare it `{name}: str`") as caught:
        decorator(model=Task)(Declared)
    assert "enum" in str(caught.value)
    shown = {"status": "Status", "several": "Statuses", "options": "list[typing.Literal['x', 'y']]"}.get(name)
    if shown:  # the annotation as written (an alias by its name), not the name of the type that holds it
        assert f"is a Literal ({shown})" in str(caught.value)


class Deadline(bsonic.PydanticModel, collection="gql_deadlines"):
    title: str = ""
    due: datetime.datetime | Literal["never"] = "never"
    dues: list[datetime.datetime | Literal["never"]] = pydantic.Field(default_factory=list)
    maybe: Status | datetime.datetime | None = None


@pytest.mark.parametrize("name", ["due", "dues", "maybe"])
@pytest.mark.parametrize("decorator", [bsonic_strawberry.type, bsonic_strawberry.input])
def test_a_literal_beside_a_datetime_as_auto_is_refused(name: str, decorator: Any) -> None:
    # A datetime field's pydantic type is made a plain datetime (#524); a Literal beside it is still
    # refused when the type is declared, not when the schema is built.
    class Declared:
        __annotations__ = {"title": strawberry.auto, name: strawberry.auto}

    with pytest.raises(TypeError, match=rf"Deadline\.{name} is a Literal") as caught:
        decorator(model=Deadline)(Declared)
    # Not `str` or an enum: a GraphQL union holds object types only, and Strawberry refuses a datetime beside them.
    assert "a resolver of its own" in str(caught.value)
    assert "split the model's field in two" in str(caught.value)
    assert "`str`" not in str(caught.value)
    assert "enum.Enum" not in str(caught.value)


@pytest.mark.parametrize(
    ("name", "advice"),
    [
        ("level", "declare it `level: int`"),
        ("flag", "declare it `flag: bool`"),
        ("mixed", "declare it with the type of its values"),
    ],
)
def test_the_advice_for_a_literal_of_other_values_is_not_str(name: str, advice: str) -> None:
    class Declared:
        __annotations__ = {name: strawberry.auto}

    with pytest.raises(TypeError, match=rf"Task\.{name} is a Literal") as caught:
        bsonic_strawberry.type(model=Task)(Declared)
    assert advice in str(caught.value)
    assert "`str`" not in str(caught.value)


def test_all_fields_refuses_a_literal_field_too_and_a_field_declared_by_hand_is_left_alone() -> None:
    with pytest.raises(TypeError, match=r"Task\.status is a Literal"):

        @bsonic_strawberry.type(model=Task, all_fields=True, name="TaskAll")
        class All:
            pass

    @bsonic_strawberry.type(model=Task, name="TaskByHand")
    class ByHand:
        title: strawberry.auto
        status: str  # as the guide says
        plain: str
        maybe: str | None
        several: list[str]
        annotated: str
        options: list[str]
        level: int
        flag: bool
        mixed: str

    printed = str(strawberry.Schema(query=_query_of(ByHand)))
    assert "  status: String!\n" in printed
    task = Task(title="t", status="doing", options=["x"])
    assert ByHand.from_pydantic(task).status == "doing"


@bsonic_strawberry.type(
    model=Note, name="NoteObjects", refs={"writer": WriterType, "editors": WriterType, "reviewer": WriterType}
)
class NoteObjectsType:
    text: strawberry.auto
    writer: strawberry.auto  # WriterType, read by the request's loader
    editors: strawberry.auto
    reviewer: strawberry.auto


@strawberry.type
class ObjectsQuery:
    @strawberry.field
    async def notes(self) -> list[NoteObjectsType]:
        return [NoteObjectsType.from_pydantic(note) for note in await Note.find().sort(bsonic.attr(Note.text)).all()]

    @strawberry.field
    async def fetched(self) -> list[NoteObjectsType]:
        found = await Note.find().sort(bsonic.attr(Note.text)).fetch(bsonic.attr(Note.writer)).all()
        return [NoteObjectsType.from_pydantic(note) for note in found]


objects_schema = strawberry.Schema(ObjectsQuery)


@bsonic_strawberry.type(model=Note, name="NoteEverything", all_fields=True, refs={"writer": WriterType})
class NoteEverythingType:
    pass


def test_refs_makes_a_reference_field_the_object_type_of_its_target() -> None:
    @strawberry.type
    class Everything:
        note: NoteEverythingType | None = None

    assert "  writer: WriterType!\n  editors: [ID!]!\n" in str(strawberry.Schema(Everything))
    assert "  editors: [ID!]!\n" in str(strawberry.Schema(Everything))  # the others stay ids
    printed = str(objects_schema)
    # As nullable as the model's field (#615): a required reference is non-null, an optional one nullable.
    assert "  writer: WriterType!\n" in printed
    assert "  editors: [WriterType!]!\n" in printed
    assert "  reviewer: WriterType\n" in printed
    assert "type NoteIds {\n  writer: ID!\n}" in str(schema)  # without refs=, the id as before


class Order(bsonic.PydanticModel, collection="gql_orders"):
    order_no: str = pydantic.Field(alias="orderNo")
    buyer: bsonic.Ref[Writer] = pydantic.Field(alias="customer", description="Who placed the order.")
    helpers: list[bsonic.Ref[Writer]] = pydantic.Field(default_factory=list, alias="assistants")


@bsonic_strawberry.type(model=Order, name="OrderIds")
class OrderIdsType:
    order_no: strawberry.auto
    buyer: strawberry.auto
    helpers: strawberry.auto


@bsonic_strawberry.type(model=Order, name="OrderObjects", refs={"buyer": WriterType, "helpers": WriterType})
class OrderObjectsType:
    order_no: strawberry.auto
    buyer: strawberry.auto
    helpers: strawberry.auto


@bsonic_strawberry.type(model=Order, name="OrderEverything", all_fields=True, refs={"buyer": WriterType})
class OrderEverythingType:
    pass


@bsonic_strawberry.type(model=Order, name="OrderNames", use_pydantic_alias=False, refs={"buyer": WriterType})
class OrderNamesType:
    order_no: strawberry.auto
    buyer: strawberry.auto


@strawberry.type
class OrdersQuery:
    ids: OrderIdsType | None = None
    everything: OrderEverythingType | None = None
    names: OrderNamesType | None = None

    @strawberry.field
    async def orders(self) -> list[OrderObjectsType]:
        return [OrderObjectsType.from_pydantic(order) for order in await Order.find().all()]


def test_refs_keeps_the_graphql_name_and_description_strawberry_gives_the_field() -> None:
    printed = str(strawberry.Schema(OrdersQuery))
    # Without refs=, the field is named by its pydantic alias, as Strawberry names every field.
    assert 'type OrderIds {\n  orderNo: String!\n\n  """Who placed the order."""\n  customer: ID!\n' in printed
    assert "  assistants: [ID!]!\n}" in printed
    # refs= makes it the target's type under the same name, with the same description.
    described = '  """Who placed the order."""\n'
    assert f"type OrderObjects {{\n  orderNo: String!\n\n{described}  customer: WriterType!\n" in printed
    assert "  assistants: [WriterType!]!\n}" in printed
    assert '  """Who placed the order."""\n  customer: WriterType!\n  assistants: [ID!]!\n}' in printed  # all_fields
    # use_pydantic_alias=False names it by its Python name (in camel case), like the other fields.
    assert 'type OrderNames {\n  orderNo: String!\n\n  """Who placed the order."""\n  buyer: WriterType!\n}' in printed


@in_memory_client
async def test_a_reference_field_named_by_its_alias_resolves_its_documents(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    grace = await Writer.create(name="Grace")
    await Order.model_validate({"orderNo": "o1", "customer": bsonic.Ref(ada), "assistants": [bsonic.Ref(grace)]}).save()
    result = await strawberry.Schema(OrdersQuery).execute(
        "{ orders { orderNo customer { name } assistants { name } } }", context_value={}
    )
    assert result.errors is None
    order = {"orderNo": "o1", "customer": {"name": "Ada"}, "assistants": [{"name": "Grace"}]}
    assert result.data == {"orders": [order]}


@in_memory_client
async def test_reference_objects_load_through_one_loader_per_request(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    grace = await Writer.create(name="Grace")
    gone = await Writer.create(name="Gone")
    for number, writer in enumerate([ada, grace, ada, grace]):
        await Note.create(
            text=f"n{number}",
            writer=bsonic.Ref(writer),
            editors=[bsonic.Ref(grace), bsonic.Ref(gone)],
            reviewer=bsonic.Ref(gone) if number == 3 else bsonic.Ref(ada) if number % 2 else None,
        )
    await gone.delete()
    query = "{ notes { text writer { name } editors { name } reviewer { name } } }"
    with bsonic.collect() as usage:
        result = await objects_schema.execute(query, context_value={})
    assert result.errors is None
    assert result.data is not None
    notes = result.data["notes"]
    assert [note["writer"] for note in notes] == [
        {"name": "Ada"},
        {"name": "Grace"},
        {"name": "Ada"},
        {"name": "Grace"},
    ]
    assert all(note["editors"] == [{"name": "Grace"}] for note in notes)  # a deleted document is left out
    assert [note["reviewer"] for note in notes] == [None, {"name": "Ada"}, None, None]  # optional: null when gone
    # The notes, and the writers of every field and note in one query.
    assert [record.collection for record in usage.records] == ["gql_notes", "gql_writers"]
    # References fetch() loaded with the read need no further query.
    with bsonic.collect() as usage:
        result = await objects_schema.execute("{ fetched { writer { name } } }", context_value={})
    assert result.errors is None
    assert result.data is not None
    assert [note["writer"] for note in result.data["fetched"]] == [
        {"name": "Ada"},
        {"name": "Grace"},
        {"name": "Ada"},
        {"name": "Grace"},
    ]
    assert [record.collection for record in usage.records] == ["gql_notes", "gql_writers"]  # fetch()'s own read
    # A context object (Strawberry's FastAPI BaseContext, ...) keeps the loaders as an attribute.

    class Context:
        pass

    result = await objects_schema.execute("{ notes { writer { name } } }", context_value=Context())
    assert result.errors is None
    result = await objects_schema.execute("{ notes { writer { name } } }")
    assert result.errors is not None
    assert "needs a context" in str(result.errors[0])

    class Slotted:
        __slots__ = ()

    result = await objects_schema.execute("{ notes { writer { name } } }", context_value=Slotted())
    assert result.errors is not None
    assert "and Slotted takes no attributes" in str(result.errors[0])

    @strawberry.type
    class ByHandQuery:
        @strawberry.field
        def note(self) -> NoteObjectsType:
            return NoteObjectsType(text="by hand")  # not from_pydantic(): no references kept

    result = await strawberry.Schema(ByHandQuery).execute("{ note { writer { name } } }", context_value={})
    assert result.errors is not None
    assert "NoteObjectsType.writer resolves the references from_pydantic() kept" in str(result.errors[0])
    assert "bsonic.strawberry.from_pydantic(NoteObjectsType, instance)" in str(result.errors[0])
    # to_pydantic() gives the kept references back to the model (the resolver fields hold none).
    note = await Note.find().sort(bsonic.attr(Note.text)).first()
    assert note is not None
    back = NoteObjectsType.from_pydantic(note).to_pydantic()
    assert (back.writer, back.editors, back.reviewer) == (note.writer, note.editors, note.reviewer)


@in_memory_client
async def test_a_required_reference_whose_document_is_gone_is_an_error_naming_the_model_and_the_id(
    client: bsonic.Client,
) -> None:
    # A required reference is a non-null field (#615): when its document is gone, the field fails
    # with an error that names the model and the id, and GraphQL nulls the parent, as for any
    # non-null field that fails. Whether the loader read it, or fetch() did with the read.
    gone = await Writer.create(name="Gone")
    note = await Note.create(text="orphan", writer=bsonic.Ref(gone))
    await gone.delete()

    @strawberry.type
    class OneQuery:
        @strawberry.field
        async def note(self, fetched: bool = False) -> NoteObjectsType | None:
            query = Note.find(bsonic.attr(Note.id) == note.id)
            found = await (query.fetch(bsonic.attr(Note.writer)) if fetched else query).first()
            return None if found is None else NoteObjectsType.from_pydantic(found)

    one_schema = strawberry.Schema(OneQuery)
    for query in ("{ note { text writer { name } } }", "{ note(fetched: true) { text writer { name } } }"):
        result = await one_schema.execute(query, context_value={})
        assert result.data == {"note": None}
        assert result.errors is not None
        (error,) = result.errors
        assert error.path == ["note", "writer"]
        assert str(error.message) == (
            f"Note.writer refers to a Writer that does not exist (id {gone.id}), and the field is required: "
            "was it deleted?"
        )
        assert isinstance(error.original_error, bsonic.DocumentNotFoundError)
        assert (error.original_error.model, error.original_error.id) == (Writer, gone.id)
    # Nothing else of the note fails: its other fields resolve.
    result = await one_schema.execute("{ note { text reviewer { name } editors { name } } }", context_value={})
    assert result.errors is None
    assert result.data == {"note": {"text": "orphan", "reviewer": None, "editors": []}}


class Member(bsonic.PydanticModel, collection="gql_members"):
    id: str  # an email address: personal data
    name: str


class Badge(bsonic.PydanticModel, collection="gql_badges"):
    label: str
    holder: bsonic.Ref[Member]


@bsonic_strawberry.type(model=Member)
class MemberType:
    name: strawberry.auto


@bsonic_strawberry.type(model=Badge, refs={"holder": MemberType})
class BadgeType:
    label: strawberry.auto
    holder: strawberry.auto


@in_memory_client
async def test_a_required_reference_whose_document_is_gone_names_an_id_the_application_chose_nowhere(
    client: bsonic.Client,
) -> None:
    # An id that is not an ObjectId may be personal data (an email address): the error GraphQL sends
    # the client names the model alone, and keeps the id in .id for the application.
    gone = await Member.create(id="ada@example.com", name="Ada")
    await Badge.create(label="gold", holder=bsonic.Ref(gone))
    await gone.delete()

    @strawberry.type
    class BadgeQuery:
        @strawberry.field
        async def badge(self) -> BadgeType | None:
            found = await Badge.find().first()
            return None if found is None else BadgeType.from_pydantic(found)

    result = await strawberry.Schema(BadgeQuery).execute("{ badge { label holder { name } } }", context_value={})
    assert result.data == {"badge": None}
    assert result.errors is not None
    (error,) = result.errors
    assert (
        error.message
        == "Badge.holder refers to a Member that does not exist, and the field is required: was it deleted?"
    )
    assert "ada@example.com" not in error.message
    assert isinstance(error.original_error, bsonic.DocumentNotFoundError)
    assert error.original_error.id == "ada@example.com"


class Venue(bsonic.Model, collection="gql_venues"):
    name: bsonic.Attr[str]


class Gig(bsonic.PydanticModel, collection="gql_gigs"):
    title: str
    venue: bsonic.Ref[Venue]


def test_native_models_are_refused_with_the_way_to_a_type_of_them() -> None:
    # A native model has no bsonic.strawberry type, so refs= cannot take one of its target: the
    # message says so, and how to resolve the reference instead (it once advised
    # @bsonic.strawberry.type(model=Venue), which refuses native models).
    @strawberry.type
    class VenueType:
        name: str

    with pytest.raises(TypeError) as refused:

        @bsonic_strawberry.type(model=Gig, refs={"venue": VenueType})
        class GigType:
            title: strawberry.auto
            venue: strawberry.auto

    message = str(refused.value)
    assert "refs={'venue': ...}: Venue is a native model (bsonic.Model)" in message
    assert "@bsonic.strawberry.type(model=Venue)" not in message
    assert "refs={'venue': (VenueType, convert)}" in message
    assert "declare Venue a bsonic.PydanticModel" in message
    assert "bsonic guide web-applications#with-references" in message

    with pytest.raises(TypeError) as refused:

        @bsonic_strawberry.type(model=Venue)
        class NativeType:
            name: strawberry.auto

    message = str(refused.value)
    assert message.startswith("bsonic.strawberry takes a bsonic.PydanticModel, got <class")
    assert "Venue is a native model: write its Strawberry type by hand (@strawberry.type)" in message
    assert "bsonic guide web-applications#with-references" in message

    with pytest.raises(TypeError, match=r"takes a bsonic\.PydanticModel, got <class 'int'>$"):
        bsonic_strawberry.input(model=int)(type("Plain", (), {}))


@strawberry.type
class VenueObject:
    name: str


def venue_object(venue: Venue) -> VenueObject:
    return VenueObject(name=venue.name)


class Tour(bsonic.PydanticModel, collection="gql_tours"):
    title: str
    venues: list[bsonic.Ref[Venue]]
    home: bsonic.Ref[Venue] | None = None


@bsonic_strawberry.type(model=Tour, refs={"venues": (VenueObject, venue_object), "home": (VenueObject, venue_object)})
class TourType:
    title: strawberry.auto
    venues: strawberry.auto
    home: strawberry.auto


@strawberry.type
class TourQuery:
    @strawberry.field
    async def tours(self) -> list[TourType]:
        found = await Tour.find().sort(bsonic.attr(Tour.title)).all()
        return [TourType.from_pydantic(tour) for tour in found]  # type: ignore[attr-defined]


@in_memory_client
async def test_refs_takes_a_type_and_a_converter_for_a_native_target(client: bsonic.Client) -> None:
    # #370: a native model's documents become a Strawberry type written by hand, through the converter.
    hall = await Venue.create(name="Hall")
    club = await Venue.create(name="Club")
    gone = await Venue.create(name="Gone")
    await Tour.create(title="a", venues=[bsonic.Ref(hall), bsonic.Ref(gone), bsonic.Ref(club)], home=bsonic.Ref(club))
    await Tour.create(title="b", venues=[bsonic.Ref(club)])
    await gone.delete()
    schema = strawberry.Schema(TourQuery)
    assert "venues: [VenueObject!]!" in str(schema)
    with bsonic.collect() as usage:
        result = await schema.execute("{ tours { title venues { name } home { name } } }", context_value={})
    assert result.errors is None
    assert result.data == {
        "tours": [
            {"title": "a", "venues": [{"name": "Hall"}, {"name": "Club"}], "home": {"name": "Club"}},
            {"title": "b", "venues": [{"name": "Club"}], "home": None},
        ]
    }
    # The tours, and the venues of every field and tour in one query.
    assert [record.collection for record in usage.records] == ["gql_tours", "gql_venues"]
    # References fetch() loaded with the read need no further query.

    @strawberry.type
    class FetchedQuery:
        @strawberry.field
        async def tours(self) -> list[TourType]:
            found = await Tour.find().sort(bsonic.attr(Tour.title)).fetch(bsonic.attr(Tour.venues)).all()
            return [TourType.from_pydantic(tour) for tour in found]  # type: ignore[attr-defined]

    with bsonic.collect() as usage:
        result = await strawberry.Schema(FetchedQuery).execute("{ tours { venues { name } } }", context_value={})
    assert result.errors is None
    assert result.data == {"tours": [{"venues": [{"name": "Hall"}, {"name": "Club"}]}, {"venues": [{"name": "Club"}]}]}
    assert [record.collection for record in usage.records] == ["gql_tours", "gql_venues"]  # with the read


class Stage(bsonic.PydanticModel, collection="gql_stages"):
    main: bsonic.Ref[Venue]
    backup: bsonic.Ref[Venue] | None = None


def shouted_venue(venue: Venue) -> VenueObject:
    return VenueObject(name=venue.name.upper())


@bsonic_strawberry.type(model=Stage, refs={"main": (VenueObject, venue_object), "backup": (VenueObject, shouted_venue)})
class StageType:
    main: strawberry.auto
    backup: strawberry.auto


@strawberry.type
class StageQuery:
    @strawberry.field
    async def stages(self) -> list[StageType]:
        return [StageType.from_pydantic(stage) for stage in await Stage.find().all()]  # type: ignore[attr-defined]


@in_memory_client
async def test_fields_of_one_type_and_different_functions_load_through_loaders_of_their_own(
    client: bsonic.Client,
) -> None:
    hall = await Venue.create(name="Hall")
    await Stage.create(main=bsonic.Ref(hall), backup=bsonic.Ref(hall))
    with bsonic.collect() as usage:
        result = await strawberry.Schema(StageQuery).execute(
            "{ stages { main { name } backup { name } } }", context_value={}
        )
    assert result.errors is None
    assert result.data == {"stages": [{"main": {"name": "Hall"}, "backup": {"name": "HALL"}}]}
    assert [record.collection for record in usage.records] == ["gql_stages", "gql_venues", "gql_venues"]


def test_refs_of_a_type_and_a_converter_refuses_what_is_no_strawberry_type_or_function() -> None:
    with pytest.raises(TypeError, match=r"refs=\{'venue': \.\.\.\}: \(VenueObject, convert\) takes a function"):

        @bsonic_strawberry.type(model=Gig, refs={"venue": (VenueObject, "venue_object")})  # type: ignore[dict-item]
        class Bad:
            venue: strawberry.auto

    with pytest.raises(TypeError, match=r"a tuple of refs= is \(StrawberryType, convert\), got 3 items"):

        @bsonic_strawberry.type(model=Gig, refs={"venue": (VenueObject, venue_object, None)})  # type: ignore[dict-item]
        class Bad3:
            venue: strawberry.auto

    @strawberry.input
    class VenueInput:
        name: str

    with pytest.raises(TypeError, match=r"VenueInput is an input type: refs= makes fields object types"):

        @bsonic_strawberry.type(model=Gig, refs={"venue": (VenueInput, venue_object)})
        class Bad4:
            venue: strawberry.auto

    @dataclasses.dataclass
    class Converter:  # eq=True without frozen=True: no __hash__
        def __call__(self, venue: Venue) -> VenueObject:
            return VenueObject(name=venue.name)

    with pytest.raises(TypeError, match=r"takes a function .*\(hashable: the request's loaders are kept by it\)"):

        @bsonic_strawberry.type(model=Gig, refs={"venue": (VenueObject, Converter())})
        class Bad5:
            venue: strawberry.auto

    class Plain:
        pass

    with pytest.raises(TypeError, match=r"refs=\{'venue': \.\.\.\}: <class '.*Plain'> is not a Strawberry type"):

        @bsonic_strawberry.type(model=Gig, refs={"venue": (Plain, venue_object)})
        class Bad2:
            venue: strawberry.auto


def test_refs_refuses_what_is_not_a_reference_or_not_the_targets_type() -> None:
    with pytest.raises(TypeError, match=r"refs=\{'text': \.\.\.\}: Note\.text is str, not a reference"):

        @bsonic_strawberry.type(model=Note, refs={"text": WriterType})
        class Bad:
            text: strawberry.auto

    with pytest.raises(TypeError, match=r"refs=\{'missing': \.\.\.\}: Note has no field missing"):

        @bsonic_strawberry.type(model=Note, refs={"missing": WriterType})
        class Missing:
            text: strawberry.auto

    with pytest.raises(TypeError, match=r"NoteIds is not a Strawberry type of Writer"):

        @bsonic_strawberry.type(model=Note, refs={"writer": NoteIdsType})
        class Other:
            writer: strawberry.auto

    with pytest.raises(TypeError, match=r"Note\.writer is declared by hand.*strawberry\.auto"):

        @bsonic_strawberry.type(model=Note, refs={"writer": WriterType})
        class ByHand:
            writer: strawberry.ID

    with pytest.raises(TypeError, match=r"an input type takes ids"):

        @bsonic_strawberry.type(model=Note, is_input=True, refs={"writer": WriterType})
        class Input:
            writer: strawberry.auto


@in_memory_client
async def test_to_pydantic_of_a_stored_instance_returns_it_with_the_changes(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    grace = await Writer.create(name="Grace")
    note = await Note.create(text="t", writer=bsonic.Ref(ada), editors=[bsonic.Ref(grace)], tags=[bsonic.ObjectId()])
    shown = NoteType.from_pydantic(note)
    shown.text = "changed"
    shown.editors = [str(ada.id)]  # an ID from a client
    back = shown.to_pydantic()
    assert back is note  # the instance read, so that save() updates its document
    assert note.text == "changed"
    assert note.editors == [bsonic.Ref(ada)]
    assert bsonic.changed(note) == {"text", "editors"}  # only what changed: the other fields are not written
    await back.save()
    stored = await Note.get(note.id)
    assert stored is not None
    assert (stored.text, stored.editors, stored.writer) == ("changed", [bsonic.Ref(ada)], bsonic.Ref(ada))
    assert await Note.find().count() == 1
    # A type of some of the fields keeps the others; refs= types give their references back.
    assert NoteIdsType.from_pydantic(note).to_pydantic() is note
    objects = NoteObjectsType.from_pydantic(note)
    objects.text = "again"
    assert objects.to_pydantic() is note
    assert bsonic.changed(note) == {"text"}
    # Keywords change fields too; a value the model refuses is refused, and the instance keeps its own.
    assert NoteIdsType.from_pydantic(note).to_pydantic(text="kw") is note
    assert note.text == "kw"
    refused = NoteType.from_pydantic(note)
    refused.editors = ["not an id"]
    with pytest.raises(pydantic.ValidationError):
        refused.to_pydantic()
    assert note.editors == [bsonic.Ref(ada)]
    # An instance never stored: a new one, as Strawberry makes it.
    fresh = Note(text="new", writer=bsonic.Ref(ada))
    made = NoteType.from_pydantic(fresh).to_pydantic()
    assert made is not fresh
    assert made.text == "new"


@in_memory_client
async def test_the_typed_helpers_do_what_the_methods_do(client: bsonic.Client) -> None:
    # bsonic_strawberry.from_pydantic()/to_pydantic() call the methods the decorators add, which no
    # type checker sees (#637), and give what they give.
    ada = await Writer.create(name="Ada")
    note = await Note.create(text="t", writer=bsonic.Ref(ada), editors=[bsonic.Ref(ada)])
    shown = bsonic_strawberry.from_pydantic(NoteType, note)
    assert isinstance(shown, NoteType)
    assert shown == NoteType.from_pydantic(note)
    assert shown.editors == [ada.id]  # the ids, as the method gives them
    objects = bsonic_strawberry.from_pydantic(NoteObjectsType, note)
    assert objects._bsonic_refs == NoteObjectsType.from_pydantic(note)._bsonic_refs
    extra = bsonic_strawberry.from_pydantic(NoteIdsType, note, extra={"writer": "x"})
    assert extra.writer == NoteIdsType.from_pydantic(note, {"writer": "x"}).writer
    # to_pydantic() of an object of a stored instance: that instance, with the changes.
    shown.text = "changed"
    back = bsonic_strawberry.to_pydantic(shown, Note)
    assert back is note
    assert note.text == "changed"
    assert bsonic_strawberry.to_pydantic(objects, Note, text="kw") is note
    assert note.text == "kw"
    # an input: a new instance, validated by the model; a base class of the model is taken too.
    given = NoteIn(text="new", writer=str(ada.id), editors=[])
    made = bsonic_strawberry.to_pydantic(given, bsonic.PydanticModel)
    assert isinstance(made, Note)
    assert (made.text, made.writer) == ("new", bsonic.Ref(ada))
    with pytest.raises(pydantic.ValidationError):
        bsonic_strawberry.to_pydantic(NoteIn(text="new", writer="not an id", editors=[]), Note)


def test_the_typed_helpers_refuse_what_no_decorator_of_bsonic_made() -> None:
    @strawberry.type
    class Plain:
        name: str

    with pytest.raises(
        TypeError, match=r"from_pydantic\(\) takes a class made by bsonic\.strawberry\.type\(\) or input\(\)"
    ):
        bsonic_strawberry.from_pydantic(Plain, Writer(name="Ada"))
    with pytest.raises(TypeError, match=r"got str 'NoteType'"):
        bsonic_strawberry.from_pydantic("NoteType", Writer(name="Ada"))  # type: ignore[arg-type]
    with pytest.raises(
        TypeError, match=r"to_pydantic\(\) takes an object of a class made by .*got an instance of Plain"
    ):
        bsonic_strawberry.to_pydantic(Plain(name="Ada"), Writer)
    note = Note(text="t", writer=bsonic.Ref(Writer(name="Ada")))
    with pytest.raises(TypeError, match=r"NoteType was made for Note, not Writer: .*to_pydantic\(value, Note\)"):
        bsonic_strawberry.to_pydantic(NoteType.from_pydantic(note), Writer)


class Span(bsonic.PydanticModel, collection="gql_spans"):
    low: int
    high: int
    label: str = pydantic.Field(default="", max_length=5)

    @pydantic.model_validator(mode="after")
    def ordered(self) -> "Span":
        if self.low > self.high:
            raise ValueError("low must not exceed high")
        return self


@bsonic_strawberry.type(model=Span)
class SpanType:
    low: strawberry.auto
    high: strawberry.auto
    label: strawberry.auto


@in_memory_client
async def test_to_pydantic_validates_the_changes_together(client: bsonic.Client) -> None:
    span = await Span.create(low=1, high=5)
    shown = SpanType.from_pydantic(span)
    shown.low = 10  # valid only with the new high
    shown.high = 20
    assert shown.to_pydantic() is span
    assert (span.low, span.high) == (10, 20)
    assert bsonic.changed(span) == {"low", "high"}
    await span.save()
    refused = SpanType.from_pydantic(span)
    refused.low, refused.high, refused.label = 1, 2, "too long"
    with pytest.raises(pydantic.ValidationError, match="label"):
        refused.to_pydantic()
    assert (span.low, span.high, span.label) == (10, 20, "")  # as it was
    assert bsonic.changed(span) == frozenset()
    with pytest.raises(pydantic.ValidationError, match="low must not exceed high"):
        SpanType.from_pydantic(span).to_pydantic(low=30)
    assert span.low == 10


class Payment(bsonic.PydanticModel, collection="gql_payments"):
    amount: int = 0


class CardPayment(Payment, entity="card"):
    last4: str


@bsonic_strawberry.type(model=Payment)
class PaymentType:
    amount: strawberry.auto


@in_memory_client
async def test_to_pydantic_keeps_a_subclass_and_leaves_untouched_stored_values_alone(client: bsonic.Client) -> None:
    card = await CardPayment.create(amount=5, last4="4242")
    shown = PaymentType.from_pydantic(card)  # a base's type of a subclass's instance
    shown.amount = 7
    assert shown.to_pydantic() is card
    assert (card.amount, card.last4) == (7, "4242")
    await card.save()
    # A stored code longer than the bound allows (reads of a model without validators do not check
    # bounds): an edit of another field still goes through, as a plain assignment would.
    await client.collection("gql_signs").insert_one({"code": "far too long", "text": "a"})
    sign = await Sign.find().one()
    edit = SignType.from_pydantic(sign)
    edit.text = "b"
    assert edit.to_pydantic() is sign
    assert (sign.text, sign.code) == ("b", "far too long")
    assert bsonic.changed(sign) == {"text"}
    edit.code = "also too long"
    with pytest.raises(pydantic.ValidationError, match="code"):
        edit.to_pydantic()


class Sign(bsonic.PydanticModel, collection="gql_signs"):
    code: str = pydantic.Field(max_length=5)
    text: str = ""


@bsonic_strawberry.type(model=Sign)
class SignType:
    code: strawberry.auto
    text: strawberry.auto


class Account(bsonic.PydanticModel, collection="gql_accounts"):
    owner: str = pydantic.Field(frozen=True)
    text: str = ""


@bsonic_strawberry.type(model=Account)
class AccountType:
    owner: strawberry.auto
    text: strawberry.auto


class Ledger(bsonic.PydanticModel, collection="gql_ledgers"):
    model_config = pydantic.ConfigDict(frozen=True)

    total: int
    writer: bsonic.Ref[Writer]
    editors: list[bsonic.Ref[Writer]] = pydantic.Field(default_factory=list)


@bsonic_strawberry.type(model=Ledger)
class LedgerType:
    total: strawberry.auto
    writer: strawberry.auto  # shown as the id it refers to
    editors: strawberry.auto


@in_memory_client
async def test_to_pydantic_refuses_changes_to_frozen_fields_as_assignment_does(client: bsonic.Client) -> None:
    account = await Account.create(owner="alice", text="a")
    with pytest.raises(pydantic.ValidationError) as assigned:
        account.owner = "mallory"
    shown = AccountType.from_pydantic(account)
    shown.owner = "mallory"
    shown.text = "b"
    with pytest.raises(pydantic.ValidationError) as converted:
        shown.to_pydantic()
    assert [error["type"] for error in converted.value.errors()] == ["frozen_field"]
    assert converted.value.errors() == assigned.value.errors()
    assert (account.owner, account.text) == ("alice", "a")  # nothing stored
    assert bsonic.changed(account) == frozenset()
    with pytest.raises(pydantic.ValidationError, match="frozen"):
        AccountType.from_pydantic(account).to_pydantic(owner="mallory")
    # A frozen field left as it is does not stop a change of another one.
    edit = AccountType.from_pydantic(account)
    edit.text = "c"
    assert edit.to_pydantic() is account
    assert (account.owner, account.text) == ("alice", "c")


@in_memory_client
async def test_to_pydantic_refuses_changes_to_a_frozen_model_and_keeps_its_references(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    ledger = await Ledger.create(total=1, writer=bsonic.Ref(ada), editors=[bsonic.Ref(ada)])
    # The references shown as ids are no change: nothing to refuse, and the instance is given back.
    assert LedgerType.from_pydantic(ledger).to_pydantic() is ledger
    shown = LedgerType.from_pydantic(ledger)
    shown.total = 2
    with pytest.raises(pydantic.ValidationError) as converted:
        shown.to_pydantic()
    assert [(error["type"], error["loc"]) for error in converted.value.errors()] == [("frozen_instance", ("total",))]
    assert ledger.total == 1
    assert bsonic.changed(ledger) == frozenset()


@in_memory_client
async def test_to_pydantic_of_unchanged_references_runs_no_validation(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    note = await Note.create(text="t", writer=bsonic.Ref(ada), editors=[bsonic.Ref(ada)])
    calls: list[str] = []
    original = Note.model_validate

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append("validate")
        return original(*args, **kwargs)

    Note.model_validate = counted  # type: ignore[method-assign]
    try:
        assert NoteIdsType.from_pydantic(note).to_pydantic() is note
        assert NoteType.from_pydantic(note).to_pydantic() is note
    finally:
        del Note.model_validate
    assert calls == []


@in_memory_client
async def test_to_pydantic_ignores_unknown_keywords_as_strawberry_does(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    note = await Note.create(text="t", writer=bsonic.Ref(ada))
    assert NoteIdsType.from_pydantic(note).to_pydantic(unknown=1) is note
    assert NoteIdsType.from_pydantic(note).to_pydantic(text="kw", unknown=1) is note
    assert note.text == "kw"
    assert not hasattr(note, "unknown")
    # As the type of an instance never stored does: the model's extra="ignore" leaves it out.
    made = NoteType.from_pydantic(Note(text="new", writer=bsonic.Ref(ada))).to_pydantic(unknown=1)
    assert not hasattr(made, "unknown")


class Pinboard(bsonic.PydanticModel, collection="gql_pinboards"):
    title: str = ""
    pinned: bsonic.Ref[Writer] | bsonic.Ref[Note]


def test_a_union_of_references_as_auto_alone_is_refused_with_what_to_write_instead() -> None:
    resolver = (
        r"declare it in the Strawberry type with a resolver of its own \(ref\.model and ref\.key name the document\)"
    )
    with pytest.raises(
        TypeError,
        match=r"Pinboard\.pinned holds references to one of several models, which strawberry\.auto alone gives no "
        r"GraphQL type: give refs= a Strawberry type of each model, in the union's order \(refs=\{'pinned': "
        rf"\(WriterType, NoteType\)\}}: .*GraphQL union of them; or {resolver}, or leave it out$",
    ):

        @bsonic_strawberry.type(model=Pinboard, name="PinboardAuto")
        class Auto:
            pinned: strawberry.auto

    # all_fields=True takes every field: leaving it out means declaring the fields one by one.
    with pytest.raises(TypeError, match=rf"{resolver}, or declare the type's fields one by one \(all_fields=True"):

        @bsonic_strawberry.type(model=Pinboard, all_fields=True, name="PinboardAll")
        class All:
            pass

    # An input type takes no objects: refs= is no way out there.
    with pytest.raises(TypeError, match=rf"which strawberry\.auto alone gives no GraphQL type: {resolver}"):

        @bsonic_strawberry.input(model=Pinboard, name="PinboardIn")
        class In:
            pinned: strawberry.auto


def test_refs_of_a_union_takes_one_type_of_each_member_in_its_order() -> None:
    for given, why in (
        (
            WriterType,
            r"give a Strawberry type of each, in that order \(refs=\{'pinned': \(WriterType, NoteType\)\}; "
            r".*got WriterType",
        ),
        ((WriterType,), "got 1 items"),
        ((NoteType, WriterType), "is not a Strawberry type of Writer, which Pinboard.pinned refers to, but of Note"),
        ((WriterType, (WriterType, lambda note: note)), "give each model of the union .* a Strawberry type of its own"),
    ):
        with pytest.raises(TypeError, match=rf"refs={{'pinned': \.\.\.}}: .*{why}"):

            @bsonic_strawberry.type(model=Pinboard, refs={"pinned": given}, name="PinboardRefs")
            class Refs:
                pinned: strawberry.auto


@strawberry.type
class Show:
    title: str


def show_of(gig: "Gig") -> Show:
    return Show(title=gig.title)


class Corkboard(bsonic.PydanticModel, collection="gql_corkboards"):
    title: str
    pinned: bsonic.Ref[Writer] | bsonic.Ref[Note] | bsonic.Ref[Gig]
    seen: list[bsonic.Ref[Writer] | bsonic.Ref[Note] | bsonic.Ref[Gig]] = pydantic.Field(default_factory=list)
    backup: bsonic.Ref[Writer] | bsonic.Ref[Note] | bsonic.Ref[Gig] | None = None


@bsonic_strawberry.type(model=Note, name="NoteText")
class NoteTextType:
    text: strawberry.auto


MEMBERS = (WriterType, NoteTextType, (Show, show_of))


@bsonic_strawberry.type(model=Corkboard, refs={"pinned": MEMBERS, "seen": MEMBERS, "backup": MEMBERS})
class CorkboardType:
    title: strawberry.auto
    pinned: strawberry.auto
    seen: strawberry.auto
    backup: strawberry.auto


@strawberry.type
class CorkboardQuery:
    @strawberry.field
    async def boards(self) -> list[CorkboardType]:
        found = await Corkboard.find().sort(bsonic.attr(Corkboard.title)).all()
        return [CorkboardType.from_pydantic(board) for board in found]  # type: ignore[attr-defined]

    @strawberry.field
    async def fetched(self) -> list[CorkboardType]:
        found = await Corkboard.find().sort(bsonic.attr(Corkboard.title)).fetch(bsonic.attr(Corkboard.seen)).all()
        return [CorkboardType.from_pydantic(board) for board in found]  # type: ignore[attr-defined]


@in_memory_client
async def test_refs_of_a_union_makes_a_graphql_union_read_through_each_models_loader(client: bsonic.Client) -> None:
    ada = await Writer.create(name="Ada")
    note = await Note.create(text="hello", writer=bsonic.Ref(ada))
    gig = await Gig.create(title="tour", venue=bsonic.Ref(Venue, bsonic.ObjectId()))
    gone = await Writer.create(name="Gone")
    await Corkboard.create(
        title="a", pinned=bsonic.Ref(ada), seen=[bsonic.Ref(note), bsonic.Ref(gone), bsonic.Ref(gig)]
    )
    await Corkboard.create(title="b", pinned=bsonic.Ref(note), backup=bsonic.Ref(gig))
    await Corkboard.create(title="c", pinned=bsonic.Ref(gig), seen=[bsonic.Ref(ada)])
    await gone.delete()
    schema = strawberry.Schema(CorkboardQuery)
    printed = str(schema)
    assert "union WriterTypeNoteTextShow = WriterType | NoteText | Show" in printed
    assert "  pinned: WriterTypeNoteTextShow!\n" in printed  # required, as one model's
    assert "  seen: [WriterTypeNoteTextShow!]!\n" in printed
    assert "  backup: WriterTypeNoteTextShow\n" in printed
    members = "__typename ... on WriterType { name } ... on NoteText { text } ... on Show { title }"
    query = f"{{ boards {{ title pinned {{ {members} }} seen {{ {members} }} backup {{ {members} }} }} }}"
    with bsonic.collect() as usage:
        result = await schema.execute(query, context_value={})
    assert result.errors is None
    assert result.data == {
        "boards": [
            {
                "title": "a",
                "pinned": {"__typename": "WriterType", "name": "Ada"},
                "seen": [{"__typename": "NoteText", "text": "hello"}, {"__typename": "Show", "title": "tour"}],
                "backup": None,
            },
            {
                "title": "b",
                "pinned": {"__typename": "NoteText", "text": "hello"},
                "seen": [],
                "backup": {"__typename": "Show", "title": "tour"},
            },
            {
                "title": "c",
                "pinned": {"__typename": "Show", "title": "tour"},
                "seen": [{"__typename": "WriterType", "name": "Ada"}],
                "backup": None,
            },
        ]
    }
    # The boards, then one query per model, for every field and board of the request.
    assert sorted(record.collection for record in usage.records) == sorted(
        ["gql_corkboards", "gql_writers", "gql_notes", "gql_gigs"]
    )
    # References fetch() loaded with the read need no further query.
    with bsonic.collect() as usage:
        result = await schema.execute(f"{{ fetched {{ seen {{ {members} }} }} }}", context_value={})
    assert result.errors is None
    assert result.data is not None
    assert [len(board["seen"]) for board in result.data["fetched"]] == [2, 0, 1]
    assert usage.records[0].collection == "gql_corkboards"
    assert len(usage.records) == 4  # the boards, and fetch()'s read of each model
    # to_pydantic() gives the kept references back.
    board = await Corkboard.find().sort(bsonic.attr(Corkboard.title)).first()
    assert board is not None
    back = CorkboardType.from_pydantic(board).to_pydantic()  # type: ignore[attr-defined]
    assert (back.pinned, back.seen, back.backup) == (board.pinned, board.seen, board.backup)


# ---- datetime fields: bsonic makes them AwareDatetime, which Strawberry does not know (#508) ------------------------


class Meeting(bsonic.PydanticModel, collection="gql_meetings"):
    name: str
    starts: datetime.datetime
    ends: datetime.datetime | None = None
    reminders: list[datetime.datetime] = pydantic.Field(default_factory=list)
    declared: pydantic.AwareDatetime | None = None


@bsonic_strawberry.type(model=Meeting)
class MeetingType:
    id: strawberry.auto
    name: strawberry.auto
    starts: strawberry.auto
    ends: strawberry.auto
    reminders: strawberry.auto
    declared: strawberry.auto


@bsonic_strawberry.input(model=Meeting)
class MeetingIn:
    name: strawberry.auto
    starts: strawberry.auto
    reminders: strawberry.auto


@strawberry.type
class MeetingQuery:
    @strawberry.field
    async def meetings(self) -> list[MeetingType]:
        return [MeetingType.from_pydantic(meeting) for meeting in await Meeting.find().sort(Meeting.starts).all()]


@strawberry.type
class MeetingMutation:
    @strawberry.mutation
    async def add_meeting(self, data: MeetingIn) -> MeetingType:
        return MeetingType.from_pydantic(await data.to_pydantic().save())


def test_a_datetime_field_as_auto_is_a_graphql_datetime() -> None:
    printed = str(strawberry.Schema(MeetingQuery, mutation=MeetingMutation))
    assert "  starts: DateTime!\n  ends: DateTime\n  reminders: [DateTime!]!\n  declared: DateTime\n" in printed
    assert "input MeetingIn {\n  name: String!\n  starts: DateTime!\n  reminders: [DateTime!]! = []\n}" in printed


@in_memory_client
async def test_a_datetime_field_reads_and_writes_through_graphql_and_an_input_refuses_a_naive_one(
    client: bsonic.Client,
) -> None:
    del client
    meeting_schema = strawberry.Schema(MeetingQuery, mutation=MeetingMutation)
    mutation = 'mutation($starts: DateTime!) { addMeeting(data: {name: "m", starts: $starts}) { starts } }'
    added = await meeting_schema.execute(mutation, variable_values={"starts": "2026-12-10T09:30:00+00:00"})
    assert added.errors is None
    assert added.data == {"addMeeting": {"starts": "2026-12-10T09:30:00+00:00"}}
    read = await meeting_schema.execute("{ meetings { name starts ends reminders } }")
    assert read.errors is None
    assert read.data == {
        "meetings": [{"name": "m", "starts": "2026-12-10T09:30:00+00:00", "ends": None, "reminders": []}]
    }
    # A naive datetime is refused by the model, as it is when the model is made directly.
    naive = await meeting_schema.execute(mutation, variable_values={"starts": "2026-12-10T09:30:00"})
    assert naive.errors is not None
    assert "timezone" in naive.errors[0].message
    assert await Meeting.find().count() == 1


_SERIALS = itertools.count()


class Draft(bsonic.PydanticModel, collection="gql_drafts"):
    title: str
    serial: int = pydantic.Field(default_factory=lambda: next(_SERIALS))  # a new value each call, as a timestamp's
    labels: list[str] = pydantic.Field(default_factory=list)


@bsonic_strawberry.input(model=Draft, all_fields=True)
class DraftIn:
    pass


@bsonic_strawberry.input(model=Draft, name="DraftIdIn")
class DraftIdIn:
    id: strawberry.auto
    title: strawberry.auto


@strawberry.type
class DraftMutation:
    @strawberry.mutation
    async def add_draft(self, data: DraftIn) -> str:
        return str((await data.to_pydantic().put()).id)

    @strawberry.mutation
    async def add_draft_by_id(self, data: DraftIdIn) -> str:
        return str((await data.to_pydantic().put()).id)


def test_an_input_shows_no_default_that_a_factory_made_once_for_the_schema() -> None:
    # Strawberry calls a field's default_factory once, for the schema's default, which GraphQL
    # then fills in for every request that leaves the field out: one id for every new document.
    printed = str(strawberry.Schema(MeetingQuery, mutation=DraftMutation))
    assert "input DraftIn {\n  id: ID\n  title: String!\n  serial: Int\n  labels: [String!]! = []\n}" in printed
    assert "input DraftIdIn {\n  id: ID\n  title: String!\n}" in printed


@in_memory_client
async def test_each_input_without_an_id_makes_a_new_document(client: bsonic.Client) -> None:
    del client
    draft_schema = strawberry.Schema(MeetingQuery, mutation=DraftMutation)
    ids = []
    for mutation in ["addDraft", "addDraft", "addDraftById", "addDraftById"]:
        result = await draft_schema.execute(f'mutation {{ {mutation}(data: {{title: "t"}}) }}')
        assert result.errors is None
        assert result.data is not None
        ids.append(result.data[mutation])
    # An explicit null takes the model's default too.
    result = await draft_schema.execute('mutation { addDraft(data: {title: "t", id: null, serial: null}) }')
    assert result.errors is None
    assert result.data is not None
    ids.append(result.data["addDraft"])
    assert len(set(ids)) == 5
    assert await Draft.find().count() == 5
    serials = {draft.serial for draft in await Draft.find().all()}
    assert len(serials) == 5  # each made when its request came


@in_memory_client
async def test_an_input_keeps_an_id_it_is_given(client: bsonic.Client) -> None:
    del client
    given = bsonic.ObjectId()
    draft_schema = strawberry.Schema(MeetingQuery, mutation=DraftMutation)
    result = await draft_schema.execute(f'mutation {{ addDraftById(data: {{title: "t", id: "{given}"}}) }}')
    assert result.errors is None
    assert result.data == {"addDraftById": str(given)}
