"""Model classes that nothing refers to any more are freed: the cycle class -> plan -> class is visible."""

from __future__ import annotations

import enum
import gc
import typing
import weakref
from datetime import datetime
from typing import Literal

import pydantic

import bsonic
from bsonic import Attr, field
from bsonic.testing import memory_client


def collect() -> None:
    """A full collection, after emptying typing's caches of subscripted generics (``Attr[Inner]``,
    ``bsonic.Ref[Target]``), which hold the classes they name until 128 others push them out."""
    for clear in typing._cleanups:  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
        clear()
    gc.collect()


def alive(refs: list[weakref.ref[type]]) -> list[str]:
    return [cls.__name__ for ref in refs if (cls := ref()) is not None]


def define_models() -> list[weakref.ref[type]]:
    """Models of every kind of field a plan refers to Python objects for, used once each."""

    class Status(enum.Enum):
        ACTIVE = "active"

    class Node(bsonic.Document):  # a plan that refers to itself
        label: Attr[str] = field(default="")
        children: Attr[list[Node]] = field(default_factory=list)

    class Target(bsonic.Model, collection="gc_targets"):
        name: Attr[str] = field(default="")

    class Payment(bsonic.Model, collection="gc_payments", type_attribute="kind"):
        amount: Attr[int] = field(default=0)

    class Card(Payment, entity="card"):
        last4: Attr[str] = field(default="")

    class Circle(bsonic.Document):
        shape: Attr[Literal["circle"]] = field(default="circle")
        radius: Attr[int] = field(default=1)

    class Square(bsonic.Document):
        shape: Attr[Literal["square"]] = field(default="square")
        side: Attr[int] = field(default=1)

    class Fleeting(bsonic.Model, collection="gc_fleeting", validate_reads=True):
        tree: Attr[Node] = field(default_factory=Node)
        status: Attr[Status] = field(default=Status.ACTIVE)
        size: Attr[Literal["s", "m"]] = field(default="s")
        either: Attr[int | str] = field(default=0)
        when: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
        target: Attr[bsonic.Ref[Target] | None] = field(default=None)
        figure: Attr[Circle | Square] = field(default_factory=Circle, discriminator="shape")

    class Address(pydantic.BaseModel):
        city: str = ""

    class Customer(bsonic.PydanticModel, collection="gc_customers"):
        name: str = ""
        address: Address = pydantic.Field(default_factory=Address)

    fleeting = Fleeting(tree=Node(children=[Node(label="leaf")]), target=bsonic.Ref(Target()), figure=Square())
    assert Fleeting.from_document(fleeting.to_document()) is not None
    assert Card.from_document(Card(last4="4242").to_document()) is not None
    assert Customer.from_document(Customer(name="Ada").to_document()) is not None
    classes = (Status, Node, Circle, Square, Target, Payment, Card, Fleeting, Address, Customer)
    return [weakref.ref(cls) for cls in classes]


def test_model_classes_defined_in_a_function_are_freed() -> None:
    refs = define_models()
    collect()
    assert alive(refs) == []


def test_model_classes_defined_in_a_loop_do_not_accumulate() -> None:
    refs = [ref for _ in range(20) for ref in define_models()]
    collect()
    assert alive(refs) == []


async def test_models_used_through_a_client_are_freed_with_it() -> None:
    async def use() -> list[weakref.ref[type]]:
        class Item(bsonic.Model, collection="gc_items"):
            name: Attr[str] = field(default="")

        class Note(bsonic.PydanticModel, collection="gc_notes"):
            text: str = ""

        async with memory_client() as client:
            await client.model(Item).batch_create([Item(name="a"), Item(name="b")])
            found = await Item.find(client).all()
            found[0].name = "c"
            await found[0].save()
            await client.model(Note).create(Note(text="n"))
            assert len(await Note.find(client).all()) == 1
        return [weakref.ref(Item), weakref.ref(Note)]

    refs = await use()
    collect()
    assert alive(refs) == []


def test_declared_models_forget_a_local_model_once_it_is_freed() -> None:
    def define() -> weakref.ref[type]:
        class Passing(bsonic.Model, collection="gc_passing"):
            name: Attr[str] = field(default="")

        assert Passing in bsonic.declared_models(module=__name__, local=True)
        return weakref.ref(Passing)

    ref = define()
    collect()
    assert ref() is None
    assert [cls.__name__ for cls in bsonic.declared_models(module=__name__, local=True)] == []
