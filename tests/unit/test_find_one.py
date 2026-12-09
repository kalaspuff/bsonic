"""``Model.find_one(client, *conditions)`` and ``repository.find_one(...)``: ``find(...).first()`` (#323)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field
from bsonic.testing import memory_client


class SoftRepository(bsonic.Repository["Note"]):
    def find(self, *conditions: bsonic.Condition | bool) -> bsonic.Query[Note]:
        return super().find(Note.deleted == False, *conditions)  # noqa: E712


class Note(bsonic.Model, collection="fo_notes", repository=SoftRepository):
    title: Attr[str]
    rank: Attr[int] = field(default=0)
    deleted: Attr[bool] = field(default=False)


@pytest.fixture
async def client() -> AsyncIterator[bsonic.Client]:
    async with memory_client() as client:
        yield client


async def test_find_one_returns_the_first_match_or_none(client: bsonic.Client) -> None:
    a = await Note.create(client, title="a", rank=1)
    await Note.create(client, title="b", rank=2)
    assert await Note.find_one(client, Note.title == "a") == a
    assert await Note.find_one(client, Note.rank >= 1, Note.title == "b") is not None
    assert await Note.find_one(client, Note.title == "zzz") is None
    assert await client.model(Note).find_one(Note.title == "a") == a
    assert await Note.find_one(client) is not None  # no condition: any document
    with bsonic.use(client):
        assert await Note.find_one(Note.title == "a") == a
    found = await Note.find_one(client, Note.title == "a")
    assert found is not None
    found.rank = 5
    await found.save()  # bound, as a read of find() is
    assert (await Note.find_one(client, Note.rank == 5)) == found


async def test_find_one_goes_through_the_repositorys_find(client: bsonic.Client) -> None:
    await Note.create(client, title="gone", deleted=True)
    assert await Note.find_one(client, Note.title == "gone") is None
    assert await client.model(Note).find_one(Note.title == "gone") is None


async def test_find_one_in_a_session_reads_in_its_transaction(client: bsonic.Client) -> None:
    async with client.start_session() as session:
        await session.start_transaction()
        written = await Note.create(session, title="t")
        found = await Note.find_one(session, Note.title == "t")
        assert found == written
        assert await Note.find_one(client, Note.title == "t") is None  # outside: not committed
        await session.abort_transaction()


async def test_find_one_refuses_misuse_before_any_io(client: bsonic.Client) -> None:
    bad: Any = "title == a"
    with pytest.raises(TypeError, match=r"Note\.find_one\(\) takes a bsonic\.Client \(or a bsonic\.Session\) first"):
        await Note.find_one(bad)
    with pytest.raises(TypeError, match=r"Note\.find_one\(\) needs a client: pass one"):
        await Note.find_one(Note.title == "a")
    with pytest.raises(TypeError):
        await Note.find_one(client, bad)


pydantic = pytest.importorskip("pydantic")


class Card(bsonic.PydanticModel, collection="fo_cards"):
    name: str


async def test_pydantic_models_find_one_too(client: bsonic.Client) -> None:
    card = await Card.create(client, name="x")
    assert await Card.find_one(client, bsonic.attr(Card.name) == "x") == card
    assert await Card.find_one(client, bsonic.attr(Card.name) == "y") is None


def test_find_one_is_a_name_of_the_model_api() -> None:
    with pytest.raises(TypeError, match=r"find_one is a name of the model API"):

        class Bad(bsonic.Model, collection="fo_bad"):
            find_one: Attr[int]  # pyrefly: ignore[bad-override]  # type: ignore[assignment]
