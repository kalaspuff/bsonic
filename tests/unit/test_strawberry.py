# pyrefly: ignore-errors
"""``bsonic.strawberry``: GraphQL types of models with ids and references, and the loader of referenced documents.

Without ``from __future__ import annotations``: Strawberry reads ``Private`` and ``auto`` from real annotations.
"""

import collections.abc
import functools
import inspect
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
