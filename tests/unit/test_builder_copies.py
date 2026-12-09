"""The copies that the builders of queries and aggregations make at each call (bsonic._utils.slot_copier)."""

from __future__ import annotations

import pytest

import bsonic
from bsonic import Attr, field
from bsonic._utils import slot_copier
from bsonic.aggregation import Aggregation
from bsonic.query import Query


class Author(bsonic.Model, collection="copy_authors"):
    name: Attr[str] = field(default="")


class Book(bsonic.Model, collection="copy_books"):
    title: Attr[str] = field(default="")
    pages: Attr[int] = field(default=0)
    author: Attr[bsonic.Ref[Author] | None] = field(default=None)


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client("mongodb://localhost:1/app")


class Pair:
    __slots__ = ("left", "right")

    def __init__(self, left: object, right: object) -> None:
        self.left = left
        self.right = right


class Child(Pair):
    __slots__ = ("extra",)


def test_a_copy_holds_the_same_objects_in_every_slot() -> None:
    copy = slot_copier(Pair)
    left, right = [1], {"a": 2}
    pair = Pair(left, right)
    copied = copy(pair)
    assert type(copied) is Pair
    assert copied is not pair
    assert copied.left is left
    assert copied.right is right
    child = Child(left, right)
    assert type(copy(child)) is Child  # its own class, with the slots of the class the copier was made for


def test_a_copier_refuses_what_it_cannot_copy_by_assignment() -> None:
    class Guarded:
        __slots__ = ("value",)

        def __setattr__(self, name: str, value: object) -> None:
            raise AttributeError(name)

    class Private:
        __slots__ = ("__value",)

    with pytest.raises(TypeError, match="has a __setattr__ of its own"):
        slot_copier(Guarded)
    with pytest.raises(TypeError, match="slots must be plain names"):
        slot_copier(Private)


def test_a_builder_call_keeps_every_other_slot_of_a_query(client: bsonic.Client) -> None:
    query = (
        Book.find(client, Book.pages > 10)
        .sort(Book.title)
        .limit(5)
        .skip(2)
        .batch_size(3)
        .comment("c")
        .timeout(1.5)
        .fetch(Book.author)
        .only(Book.title, Book.author)
    )
    later = query.prefetch(0)
    assert later is not query
    assert later._prefetch == 0
    for name in Query.__slots__:
        if name != "_prefetch":
            assert getattr(later, name) is getattr(query, name), name
    assert later._filter() == query._filter()


def test_a_stage_keeps_every_other_slot_of_an_aggregation(client: bsonic.Client) -> None:
    aggregation = client.model(Book).aggregate().match(Book.pages > 10).sort(Book.title)
    later = aggregation.limit(3)
    assert later._stages == (*aggregation._stages, {"$limit": 3})
    for name in Aggregation.__slots__:
        if name != "_stages":
            assert getattr(later, name) is getattr(aggregation, name), name
