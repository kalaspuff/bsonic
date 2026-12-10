# pyrefly: ignore-errors
"""``bsonic.strawberry`` in a module with ``from __future__ import annotations``, where every annotation is text.

Strawberry's pydantic integration reads ``strawberry.auto`` and ``strawberry.Private`` as they are,
so bsonic's ``type()`` and ``input()`` evaluate the text first: the module works with and without
the import (``test_strawberry.py`` is the one without).
"""

from __future__ import annotations

import sys
import types
from typing import Literal

import pytest

strawberry = pytest.importorskip("strawberry")
pydantic = pytest.importorskip("pydantic")

import bsonic  # noqa: E402
import bsonic.strawberry as bsonic_strawberry  # noqa: E402
from bsonic.testing import memory_client  # noqa: E402


class Writer(bsonic.PydanticModel, collection="gql_future_writers"):
    name: str


class Note(bsonic.PydanticModel, collection="gql_future_notes"):
    text: str
    writer: bsonic.Ref[Writer]
    editors: list[bsonic.Ref[Writer]] = pydantic.Field(default_factory=list)
    reviewer: bsonic.Ref[Writer] | None = None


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
    writer: strawberry.Private[bsonic.Ref[Writer]]

    @strawberry.field(name="writer")
    async def writer_object(self, info: strawberry.Info) -> WriterType | None:
        return await info.context["writers"].load(self.writer)


@bsonic_strawberry.type(model=Note, name="NoteIds")
class NoteIdsType:
    writer: strawberry.auto  # the id: the field is not a resolver here
    text: str  # an annotation of its own stays as written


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


schema = strawberry.Schema(Query, types=[NoteIdsType, NoteIn])


def test_auto_and_private_fields_are_read_from_text_annotations() -> None:
    printed = str(schema)
    assert "type NoteIds {\n  text: String!\n  writer: ID!\n}" in printed
    assert "  editors: [ID!]!\n  reviewer: ID" in printed
    assert "type WriterType {\n  id: ID!\n  name: String!\n}" in printed
    assert "input NoteIn {\n  text: String!\n  writer: ID!\n  editors: [ID!]! = []\n}" in printed
    graphql_names = [field.graphql_name or field.name for field in NoteType.__strawberry_definition__.fields]
    assert graphql_names.count("writer") == 1  # the resolver, not the model's field next to it


async def test_a_resolver_reads_a_private_reference_through_the_loader() -> None:
    client = memory_client()
    with bsonic.use(client):
        ada = await Writer.create(name="Ada")
        await Note.create(text="n", writer=bsonic.Ref(ada), reviewer=bsonic.Ref(ada))
        loader = bsonic_strawberry.ref_loader(WriterType.from_pydantic, client=client)
        result = await schema.execute("{ notes { text writer { name } reviewer } }", context_value={"writers": loader})
    assert result.errors is None
    assert result.data == {"notes": [{"text": "n", "writer": {"name": "Ada"}, "reviewer": str(ada.id)}]}


def test_a_class_inside_a_function_reads_the_names_of_the_function() -> None:
    class Local(bsonic.PydanticModel, collection="gql_future_local"):
        owner: bsonic.Ref[Writer]

    reference = strawberry.Private[bsonic.Ref[Writer]]

    @bsonic_strawberry.type(model=Local)
    class LocalType:
        id: strawberry.auto
        owner: reference

        @strawberry.field(name="owner")
        def owner_name(self) -> str:
            return "x"

    assert sorted(field.name for field in LocalType.__strawberry_definition__.fields) == ["id", "owner_name"]


def test_an_auto_or_private_that_cannot_be_read_says_how_to_fix_it() -> None:
    with pytest.raises(TypeError, match=r"cannot read the annotation .*Missing.*NameError"):

        @bsonic_strawberry.type(model=Note)
        class Broken:
            text: strawberry.auto
            writer: strawberry.Private[Missing[int]]  # noqa: F821


def test_text_that_only_quotes_auto_is_left_to_strawberry() -> None:
    @bsonic_strawberry.type(model=Note)
    class Quoting:
        text: strawberry.auto
        kind: Literal["auto", "Private"] | Missing = "auto"  # noqa: F821

    assert [field.name for field in Quoting.__strawberry_definition__.fields if field.name == "kind"] == ["kind"]


def test_a_name_in_the_class_body_does_not_hide_the_modules_type() -> None:
    @bsonic_strawberry.type(model=Note)
    class Shadowing:
        text: strawberry.auto
        note: Note | None = None  # `Note` is the module's model, not what the class body assigns below
        Note = None

    assert Shadowing.__annotations__["note"] == (Note | None)


type Phase = Literal["open", "closed"]


class Ticket(bsonic.PydanticModel, collection="gql_future_tickets"):
    title: str
    phase: Phase
    maybe: Phase | None = None


def test_a_literal_field_as_auto_is_refused_with_what_to_write_instead() -> None:
    with pytest.raises(TypeError, match=r"Ticket\.phase is a Literal.*declare it `phase: str`"):

        @bsonic_strawberry.type(model=Ticket)
        class Alias:
            title: strawberry.auto
            phase: strawberry.auto

    with pytest.raises(TypeError, match=r"Ticket\.maybe is a Literal.*declare it `maybe: str`"):

        @bsonic_strawberry.type(model=Ticket)
        class Optional:
            title: strawberry.auto
            phase: str
            maybe: strawberry.auto

    @bsonic_strawberry.type(model=Ticket, name="TicketByHand")
    class ByHand:
        title: strawberry.auto
        phase: str
        maybe: str | None


def test_a_union_of_references_to_models_declared_later_is_refused_by_auto() -> None:
    # A new module's model is incomplete until something uses it: the decorator completes it first.
    module = types.ModuleType("tests_strawberry_declared_later")
    sys.modules[module.__name__] = module
    source = """
from __future__ import annotations
import bsonic

class Pinboard(bsonic.PydanticModel, collection="gql_future_pinboards"):
    on: bsonic.Ref[Sketch] | bsonic.Ref[Doodle]

class Sketch(bsonic.PydanticModel, collection="gql_future_sketches"):
    title: str = ""

class Doodle(bsonic.PydanticModel, collection="gql_future_doodles"):
    title: str = ""
"""
    exec(source, module.__dict__)
    with pytest.raises(TypeError, match=r"Pinboard\.on holds references to one of several models"):

        @bsonic_strawberry.type(model=module.Pinboard)
        class PinboardType:
            on: strawberry.auto
