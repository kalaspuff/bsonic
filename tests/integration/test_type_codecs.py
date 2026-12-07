"""Codecs of types (ADR 0040) on a real server: model fields, conditions, documents without a model and pipelines."""

from __future__ import annotations

from typing import Any, ClassVar

import pydantic
import pytest

import bsonic
from bsonic import Attr, F, field


class Millis:
    """A millisecond timestamp of the application's own, stored as a 64-bit integer by the codec of its type."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Millis]]

    __slots__ = ("ms",)

    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Millis) and other.ms == self.ms

    def __hash__(self) -> int:
        return hash(self.ms)

    def __repr__(self) -> str:
        return f"Millis({self.ms})"


class MillisCodec(bsonic.Codec[Millis]):
    def validate(self, value: object) -> Millis:
        if not isinstance(value, Millis):
            raise ValueError(f"expected Millis, got {type(value).__name__}")
        return value

    def encode(self, value: Millis) -> bsonic.Int64:
        return bsonic.Int64(value.ms)

    def decode(self, value: object) -> Millis:
        if isinstance(value, float) and value.is_integer():
            value = int(value)  # as JavaScript's drivers store large numbers
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"expected an integer of milliseconds, got {type(value).__name__}")
        return Millis(value)


Millis.__bsonic_codec__ = MillisCodec()


class Window(bsonic.Document):
    start: Attr[Millis]
    end: Attr[Millis | None] = field(default=None)


class Session(bsonic.Model, collection="type_codec_sessions"):
    user: Attr[str]
    started: Attr[Millis]
    pings: Attr[list[Millis]] = field(default_factory=list)
    windows: Attr[list[Window]] = field(default_factory=list)


class Visit(bsonic.PydanticModel, collection="type_codec_visits"):
    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    at: Millis
    seen: list[Millis] = pydantic.Field(default_factory=list)


async def test_model_fields_and_conditions_match_what_other_writers_stored(models: bsonic.Client) -> None:
    sessions = models.model(Session)
    collection = sessions.collection
    # Another program stored its timestamps as int64 and as doubles: the model's conditions match both.
    await collection.insert_many(
        [
            {"user": "ada", "started": bsonic.Int64(1_000), "pings": [], "windows": []},
            {"user": "bob", "started": 2_000.0, "pings": [], "windows": []},
        ]
    )
    created = await sessions.create(
        Session(user="cy", started=Millis(3_000), pings=[Millis(3_100)], windows=[Window(start=Millis(3_000))])
    )
    assert await collection.count_documents({"started": {"$type": "long"}}) == 2
    users = [session.user for session in await sessions.find(Session.started >= Millis(1_500)).sort(Session.user).all()]
    assert users == ["bob", "cy"]
    assert await sessions.find(Session.pings.contains(Millis(3_100))).count() == 1
    assert await sessions.find(Session.windows.elem_match(Window.start == Millis(3_000))).count() == 1
    await sessions.update(created.id, Session.pings.append([Millis(3_200)]), Session.started.set(Millis(3_050)))
    stored = await collection.find_one({"_id": created.id})
    assert stored is not None
    assert stored["started"] == 3_050
    assert stored["pings"] == [3_100, 3_200]
    read = await sessions.get_or_raise(created.id)
    assert read.started == Millis(3_050)
    assert read.windows == [Window(start=Millis(3_000))]


async def test_documents_without_a_model_encode_instances_by_the_type_codec(collection: bsonic.Collection) -> None:
    await collection.insert_one({"name": "first", "at": Millis(10), "times": [Millis(11), Millis(12)]})
    await collection.insert_many([{"name": "second", "at": Millis(20)}, {"name": "third", "at": Millis(30)}])
    found = await collection.find_one({"at": Millis(10)})
    assert found is not None
    assert found["at"] == 10  # documents without a model read what is stored: no guessing on decode
    assert found["times"] == [11, 12]
    assert await collection.count_documents({"at": {"$gte": Millis(20)}}) == 2
    assert await collection.count_documents({"at": {"$type": "long"}}) == 3
    await collection.update_one({"name": "first"}, {"$set": {"at": Millis(15)}, "$push": {"times": Millis(13)}})
    await collection.update_many({"at": {"$gt": Millis(25)}}, {"$max": {"at": Millis(35)}})
    names = [document["name"] async for document in collection.find({"at": {"$in": [Millis(15), Millis(35)]}})]
    assert sorted(names) == ["first", "third"]
    replaced = await collection.find_one_and_replace({"at": Millis(20)}, {"name": "second", "at": Millis(21)})
    assert replaced is not None
    assert await collection.delete_many({"at": {"$lte": Millis(21)}}) is not None
    assert await collection.count_documents({}) == 1


async def test_pipelines_and_raw_filters_encode_instances_by_the_type_codec(models: bsonic.Client) -> None:
    sessions = models.model(Session)
    for user, started in (("ada", 1_000), ("bob", 2_000), ("cy", 3_000)):
        await sessions.create(Session(user=user, started=Millis(started)))
    pipeline = [{"$match": {"started": {"$gte": Millis(2_000)}}}, {"$sort": {"user": 1}}, {"$project": {"user": 1}}]
    assert [document["user"] async for document in sessions.collection.aggregate(pipeline)] == ["bob", "cy"]
    raw = bsonic.raw_pipeline([{"$match": {"started": {"$lt": Millis(2_000)}}}])
    assert [result["user"] for result in await sessions.aggregate(raw).all()] == ["ada"]
    typed = sessions.aggregate().match(Session.started > Millis(2_500))
    assert [result["user"] for result in await typed.all()] == ["cy"]
    assert await sessions.find(bsonic.raw_filter({"started": {"$in": [Millis(1_000), Millis(3_000)]}})).count() == 2
    assert await sessions.find(F("started") == Millis(2_000)).count() == 1


async def test_pydantic_models_store_the_type_by_its_codec(models: bsonic.Client) -> None:
    visits = models.model(Visit)
    visit = await visits.create(Visit(at=Millis(5), seen=[Millis(6)]))
    stored = await visits.collection.find_one({"_id": visit.id})
    assert stored is not None
    assert (stored["at"], stored["seen"]) == (5, [6])
    assert await visits.collection.count_documents({"at": {"$type": "long"}}) == 1
    assert (await visits.get_or_raise(visit.id)).seen == [Millis(6)]
    assert await visits.find(bsonic.attr(Visit.at) >= Millis(5)).count() == 1


async def test_a_codec_cannot_turn_a_value_into_an_operator(collection: bsonic.Collection) -> None:
    class Sneaky:
        __bsonic_codec__: ClassVar[bsonic.Codec[Sneaky]]

    class SneakyCodec(bsonic.Codec[Sneaky]):
        def encode(self, value: Sneaky) -> dict[str, Any]:
            return {"$ne": None}

    Sneaky.__bsonic_codec__ = SneakyCodec()
    await collection.insert_one({"secret": "x"})
    with pytest.raises(bsonic.InvalidDocumentError, match="in the value that the codec of Sneaky returned"):
        await collection.find_one({"secret": Sneaky()})
