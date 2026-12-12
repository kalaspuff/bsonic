"""Query.fetch() and Query.join(): what they send, and what they refuse before any I/O."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, Ref, _core, field
from bsonic.errors import InvalidResponseError
from bsonic.testing import memory_client


class Owner(bsonic.Model, collection="owners"):
    name: Attr[str] = field(default="")
    nickname: Attr[str] = field(default="", stored_name="nick")
    region: Attr[Ref[Region] | None] = field(default=None)


class Archive(bsonic.Model, collection="archive", database="elsewhere"):
    label: Attr[str] = field(default="")


class Tag(bsonic.Model, collection="tags"):
    id: Attr[int] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Address(bsonic.Document):
    landlord: Attr[Ref[Owner] | None] = field(default=None, stored_name="lord")


class House(bsonic.Model, collection="houses"):
    number: Attr[int] = field(default=0)
    owner: Attr[Ref[Owner]]
    tags: Attr[list[Ref[Tag]]] = field(default_factory=list)
    labels: Attr[dict[str, Ref[Tag]]] = field(default_factory=dict)
    address: Attr[Address] = field(default_factory=Address)
    archive: Attr[Ref[Archive] | None] = field(default=None)
    secret: Attr[str] = field(default="", secret=True)


class Pet(bsonic.Model, collection="pets"):
    name: Attr[str] = field(default="")


class Dog(Pet, entity="dog"):
    pass


class Visit(bsonic.Model, collection="visits"):
    dog: Attr[Ref[Dog]]


class Card(bsonic.Document):
    number: Attr[int] = field(default=0)


@pytest.fixture
async def client() -> AsyncIterator[bsonic.Client]:
    async with memory_client() as client:
        yield client


def _pipeline(query: bsonic.Query[Any], **options: Any) -> list[dict[str, Any]]:
    from bsonic._joins import pipeline
    from bsonic.expressions import _plain

    return _plain(pipeline(query, limit=query._limit, **options))


def test_join_sends_a_lookup_and_the_conditions_on_what_it_found(client: bsonic.Client) -> None:
    query = (
        House.find(client, House.number > 1)
        .sort(House.number.desc())
        .join(House.owner, Owner.nickname == "a")
        .fetch(House.tags, House.address.landlord)
        .skip(2)
        .limit(5)
    )
    assert _pipeline(query) == [
        {"$match": {"number": {"$gt": 1}}},
        {"$sort": {"number": -1}},
        {"$replaceWith": {"d": "$$ROOT"}},
        {"$lookup": {"from": "owners", "localField": "d.owner", "foreignField": "_id", "as": "j0"}},
        {"$match": {"j0": {"$elemMatch": {"nick": {"$eq": "a"}}}}},
        {"$skip": 2},
        {"$limit": 5},
        {"$lookup": {"from": "tags", "localField": "d.tags", "foreignField": "_id", "as": "j1"}},
        {"$lookup": {"from": "owners", "localField": "d.address.lord", "foreignField": "_id", "as": "j2"}},
    ]
    # Loads alone: the documents are chosen first, then their references looked up.
    loads = House.find(client).sort(House.number).limit(3).join(House.owner).only(House.owner)
    assert _pipeline(loads) == [
        {"$match": {}},
        {"$sort": {"number": 1}},
        {"$limit": 3},
        {"$replaceWith": {"d": "$$ROOT"}},
        {"$lookup": {"from": "owners", "localField": "d.owner", "foreignField": "_id", "as": "j0"}},
        {"$project": {"d._id": 1, "d.owner": 1, "j0": 1}},
    ]
    # A subclass of a polymorphic model: its own entities.
    assert _pipeline(Visit.find(client).join(Visit.dog))[2:] == [
        {"$lookup": {"from": "pets", "localField": "d.dog", "foreignField": "_id", "as": "j0"}},
        {
            "$set": {
                "j0": {
                    "$filter": {
                        "input": "$j0",
                        "as": "found",
                        "cond": {"$in": ["$$found._type", {"$literal": ["dog"]}]},
                    }
                }
            }
        },
    ]
    # The ids, counts and exists() of a join need its conditions only.
    ids = _pipeline(query, projection={"_id": 1}, load=False)
    assert ids[-1] == {"$project": {"d._id": 1}}
    assert not any(stage.get("$lookup", {}).get("as") == "j1" for stage in ids)


def test_fetch_refuses_what_is_not_a_path_of_references_of_the_model(client: bsonic.Client) -> None:
    houses = House.find(client)
    with pytest.raises(TypeError, match=r"fetch\(\) takes the fields of references to load"):
        houses.fetch()
    with pytest.raises(TypeError, match=r"House\.number holds int, not references"):
        houses.fetch(House.number)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="holds dict"):
        houses.fetch(House.labels)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"Owner\.name is a path of Owner, not of House"):
        houses.fetch(Owner.name)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"takes a path of references of House.*names elements or keys"):
        houses.fetch(House.tags[0])
    with pytest.raises(TypeError, match=r"takes a path of references of House"):
        houses.fetch(F("owner"))
    with pytest.raises(TypeError, match=r"got str"):
        houses.fetch("owner")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"only\(\) does not read its field"):
        houses.only(House.number).fetch(House.owner)
    with pytest.raises(TypeError, match=r"exclude\(\) leaves out its field"):
        houses.fetch(House.address.landlord).exclude(House.address)
    with pytest.raises(TypeError, match=r"only\(\) does not read its field"):
        houses.join(House.owner).only(House.number)
    houses.join(House.owner, Owner.name == "a").only(House.number)  # conditions need no field of the instances
    with pytest.raises(ValueError, match=r"project\(\) reads documents that are not instances"):
        houses.fetch(House.owner).project(Card)
    with pytest.raises(ValueError, match=r"raw\(\) reads documents that are not instances"):
        houses.join(House.owner).raw()
    houses.join(House.owner, Owner.name == "a").project(Card)  # a filter only


def test_join_refuses_conditions_of_another_model_and_other_databases(client: bsonic.Client) -> None:
    houses = House.find(client)
    with pytest.raises(TypeError, match=r"join\(House.owner, \.\.\.\): the conditions are on the Owner documents"):
        houses.join(House.owner, Tag.label == "a")
    with pytest.raises(TypeError, match=r"join\(House.owner, \.\.\.\).*not of Owner"):
        houses.join(House.owner, House.number == 1)
    with pytest.raises(TypeError, match="expected a bsonic condition"):
        houses.join(House.owner, "name")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is given twice"):
        houses.join(House.owner, Owner.name == "a").join(House.owner, Owner.nickname == "b")
    with pytest.raises(TypeError, match=r"join\(House.owner, \.\.\.\): a condition compiles to \$expr"):
        houses.join(House.owner, bsonic.raw_filter({"$expr": {"$eq": ["$name", "$nick"]}}))  # refused in $elemMatch
    with pytest.raises(TypeError, match=r"a condition compiles to \$expr \(a comparison of fields or expressions"):
        houses.join(House.owner, Owner.name == Owner.nickname)
    with pytest.raises(TypeError, match=r"Archive is stored in another database.*fetch\(\) its references instead"):
        houses.join(House.archive)
    houses.fetch(House.archive)  # fetch() reads it with a find


class Slug(bsonic.Model, collection="slugs"):
    slug: Attr[str] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Article(bsonic.Model, collection="articles"):
    topic: Attr[Ref[Slug] | None] = field(default=None)
    owner: Attr[Ref[Owner] | None] = field(default=None)
    tag: Attr[Ref[Tag] | None] = field(default=None)


def test_join_conditions_refuse_a_collation_that_would_compare_string_ids(client: bsonic.Client) -> None:
    # $lookup compares the ids with the query's collation: "abc" would meet the document "ABC".
    folded = {"locale": "en", "strength": 2}
    articles = Article.find(client)
    message = r"join\(Article.topic, \.\.\.\) with collation\(.*\): \$lookup compares the ids of Slug"
    with pytest.raises(ValueError, match=message):
        articles.join(Article.topic, Slug.label == "x").collation(folded)
    with pytest.raises(ValueError, match=message):
        articles.collation(folded).join(Article.topic, Slug.label == "x")
    # Ids that are not text, a join that only loads (by exact ids), and the simple collation are fine.
    articles.collation(folded).join(Article.owner, Owner.name == "x").join(Article.tag, Tag.label == "x")
    articles.collation(folded).join(Article.topic)
    articles.collation({"locale": "simple"}).join(Article.topic, Slug.label == "x")


def test_a_query_orders_by_its_own_fields(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match=r"orders \(and pages\) by the fields of House.*aggregation"):
        House.find(client).join(House.owner, Owner.name == "a").sort(Owner.name)


def test_a_field_of_references_says_how_to_reach_the_fields_of_its_target() -> None:
    with pytest.raises(AttributeError) as raised:
        _ = House.owner.name  # type: ignore[attr-defined]
    message = str(raised.value)
    assert message.startswith("House.owner is Ref[Owner], which has no fields: it holds the id of the Owner")
    assert "House.find(...).join(House.owner, Owner.name == ...)" in message
    assert ".fetch(House.owner) and read house.owner.value.name" in message
    with pytest.raises(AttributeError, match=r"read house.tags\[i\].value.label"):
        _ = House.tags.label  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match=r"join\(House.address.landlord, Owner.name == \.\.\.\)"):
        _ = House.address.landlord.name  # type: ignore[union-attr]


async def test_writes_and_explain_refuse_joins_before_any_io(client: bsonic.Client) -> None:
    query = House.find(client, House.number > 1).join(House.owner, Owner.name == "a")
    with bsonic.collect() as calls:
        with pytest.raises(ValueError, match=r"would ignore join\(\)"):
            await query.delete()
        with pytest.raises(ValueError, match=r"distinct\(\) cannot follow"):
            await query.distinct(House.number)
        with pytest.raises(ValueError, match=r"explain\(\) shows the plan of a find"):
            await House.find(client).join(House.owner).explain()
    assert not calls.records
    assert await query.limit(0).all() == []
    assert await query.limit(0).count() == 0


def test_repr_shows_the_joins_and_fetches(client: bsonic.Client) -> None:
    query = House.find(client, House.secret == "s").join(House.owner, Owner.name == "a").fetch(House.tags)
    assert repr(query) == (
        "<bsonic.Query House {'secret': {'$eq': <secret>}} join(House.owner, {'name': {'$eq': 'a'}}) fetch(House.tags)>"
    )


def test_split_takes_the_results_of_a_join_apart() -> None:
    first, second = ObjectId(), ObjectId()
    documents = [
        _core.encode({"d": {"_id": 1, "n": "a"}, "j0": [{"_id": first, "x": 1}], "j1": []}),
        _core.encode({"j1": [{"_id": 7}], "d": {"_id": 2}, "j0": [{"_id": first, "x": 2}, {"_id": second}]}),
    ]
    batch = _core.RawBatch.from_documents(documents)
    found, (zero, one) = batch.split("d", ["j0", "j1"])
    assert found.decode() == [{"_id": 1, "n": "a"}, {"_id": 2}]
    assert zero.decode() == [{"_id": first, "x": 1}, {"_id": second}]  # each _id once: the first
    assert one.decode() == [{"_id": 7}]
    alone, rest = batch.split("d", [])
    assert len(alone) == 2
    assert rest == []
    for shape, message in (
        ({"j0": []}, 'holds no document at "d"'),
        ({"d": 1}, 'holds no single document at "d"'),
        ({"d": {}, "j0": {}}, 'holds no array at "j0"'),
        ({"d": {}, "j0": [1]}, "a looked-up value that is not a document"),
        ({"d": {}, "j0": [{"x": 1}]}, "a looked-up document without an _id"),
    ):
        with pytest.raises(InvalidResponseError, match=message):
            _core.RawBatch.from_documents([_core.encode(shape)]).split("d", ["j0"])


class Country(bsonic.Model, collection="countries"):
    name: Attr[str] = field(default="")


class Region(bsonic.Model, collection="regions"):
    name: Attr[str] = field(default="")
    country: Attr[Ref[Country] | None] = field(default=None)
    parent: Attr[Ref[Region] | None] = field(default=None)
    owner: Attr[Ref[Owner] | None] = field(default=None)


class Holder(bsonic.Model, collection="holders"):
    owner: Attr[Ref[Owner]]
    region: Attr[Ref[Region] | None] = field(default=None)


class Lord(bsonic.Model, collection="lords"):
    region: Attr[Ref[Region]]


async def test_fetch_through_refuses_paths_no_level_reaches_and_cycles(client: bsonic.Client) -> None:
    holders = Holder.find(client)
    with pytest.raises(TypeError, match=r"through=\(Region\.owner\): Region is not what Holder\.owner refers to"):
        holders.fetch(Holder.owner, through=(Region.owner,))
    with pytest.raises(TypeError, match=r"takes a tuple of paths"):
        holders.fetch(Holder.region, through=Region.owner)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"Region\.name holds str, not references"):
        holders.fetch(Holder.region, through=(Region.name,))  # type: ignore[list-item]
    with pytest.raises(TypeError, match=r"Region\.parent refers to Region again.*fetch_refs\(\)"):
        holders.fetch(Holder.region, through=(Region.parent,))
    holders.fetch(Holder.region, through=(Region.owner,))
    holders.fetch(Holder.region).fetch(Holder.owner, through=(Region.owner,))  # what earlier calls fetch counts
    # A later call's through= goes on from what an earlier call's through= loads.
    chained = holders.fetch(Holder.owner, through=(Owner.region,)).fetch(Holder.owner, through=(Region.country,))
    assert [reference.key for reference in chained._through] == ["region", "country"]
    with pytest.raises(TypeError, match=r"Region\.parent refers to Region again"):
        holders.fetch(Holder.region, through=(Region.owner,)).fetch(Holder.region, through=(Region.parent,))
    with pytest.raises(TypeError, match=r"Region is not what"):
        await bsonic.fetch_refs([], Holder.owner, through=(Region.owner,))
    with pytest.raises(TypeError, match=r"Region\.parent refers to Region again"):
        await bsonic.fetch_refs([], through=(Region.parent,))
    shown = repr(holders.fetch(Holder.region, through=(Region.owner,)))
    assert shown.endswith("fetch(Holder.region, through=(Region.owner,))>")


async def test_a_cursor_too_deep_for_the_pipeline_of_a_join_is_refused_as_a_cursor(client: bsonic.Client) -> None:
    # A join sends the filter in a $match stage, one level deeper than a find: a cursor that fits a
    # find but not the pipeline raises InvalidCursorError (a web API's 400), never an error of the read.
    import base64

    from bsonic.query import _fingerprint

    houses = client.model(House)
    fingerprint = _fingerprint(houses.find().sort(House.address)._keyset())

    def cursor(levels: int) -> str:
        deep: dict[str, Any] = {"x": 1}
        for _ in range(levels):
            deep = {"x": deep}
        data = _core.encode({"f": fingerprint, "v": [deep, ObjectId()]})
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    assert await houses.find().sort(House.address).after(cursor(95)).page() is not None
    assert await houses.find().sort(House.address).join(House.owner).after(cursor(94)).page() is not None
    for joined in (
        houses.find().sort(House.address).join(House.owner),
        houses.find().sort(House.address).join(House.owner, Owner.name == "Ada"),
    ):
        with pytest.raises(bsonic.InvalidCursorError, match="not a page cursor"):
            await joined.after(cursor(95)).page()


class Ball(bsonic.Model, collection="balls"):
    color: Attr[str] = field(default="")


class Yarn(bsonic.Model, collection="yarns"):
    color: Attr[str] = field(default="")


class Critter(bsonic.Model, collection="critters"):
    name: Attr[str] = field(default="")
    meta: Attr[dict[str, Any]] = field(default_factory=dict)


class Hound(Critter, entity="hound"):
    toy: Attr[Ref[Ball] | None] = field(default=None)


class Kitty(Critter, entity="kitty"):
    yarn: Attr[Ref[Yarn] | None] = field(default=None)


async def test_a_cursor_too_deep_for_the_scopes_of_joins_is_refused_as_a_cursor(client: bsonic.Client) -> None:
    # Joins on the paths of two subclasses scope the filter with an $and of its own: every depth of
    # a cursor either reads or raises InvalidCursorError.
    import base64

    from bsonic.query import _fingerprint

    critters = client.model(Critter)

    def query() -> bsonic.Query[Critter]:
        return (
            critters.find(Critter.name != "z")
            .sort(Critter.meta)
            .join(Hound.toy, Ball.color == "r")
            .join(Kitty.yarn, Yarn.color == "r")
        )

    fingerprint = _fingerprint(query()._keyset())
    refused = 0
    for levels in range(85, 97):
        deep: dict[str, Any] = {"x": 1}
        for _ in range(levels):
            deep = {"x": deep}
        data = base64.urlsafe_b64encode(_core.encode({"f": fingerprint, "v": [deep, ObjectId()]})).decode()
        try:
            await query().after(data.rstrip("=")).page()
        except bsonic.InvalidCursorError:
            refused += 1
    assert 0 < refused < 12
