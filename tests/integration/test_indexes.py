"""Indexes declared on models, unique errors, get_or_create and shard keys, on a real server."""

from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal, override

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field, geo


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    org_id: Attr[ObjectId]
    number: Attr[int]
    handle: Attr[str | None] = field(default=None, unique=True)
    name: Attr[str] = field(default="", index=True)
    expires: Attr[datetime | None] = bsonic.ttl(default=None)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    number_per_org = bsonic.Index("org_id", "number", unique=True)
    newest_per_org = bsonic.Index("org_id", bsonic.desc("created_at"))
    positive = bsonic.Index("number", partial_filter=F("number") > 0)
    by_name_folded = bsonic.Index("name", collation={"locale": "en", "strength": 2})


class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[int]


class Card(Payment, entity="card"):
    last4: Attr[str] = field(unique=True)


class Iban(Payment, entity="iban"):
    last4: Attr[str] = field(default="")


class Address(bsonic.Document):
    city: Attr[str]


class Author(bsonic.Document):
    name: Attr[str]


class Profile(bsonic.Model, collection="profiles"):
    work: Attr[Address | None] = field(default=None)
    authors: Attr[list[Author]] = field(default_factory=list)
    aliases: Attr[list[str]] = field(default_factory=list, unique=True)

    by_work_city = bsonic.Index("work.city", unique=True)
    by_author = bsonic.Index("authors.name", unique=True)


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[ObjectId]
    total: Attr[int] = field(default=0)
    status: Attr[str] = field(default="placed")
    version: Attr[str] = bsonic.version()

    shard_key = bsonic.ShardKey("customer_id", "id")


async def indexes(client: bsonic.Client, model: type[bsonic.Model]) -> dict[str, dict[str, Any]]:
    return {index["name"]: index for index in await client.model(model).collection.list_indexes()}


def names(entries: tuple[bsonic.IndexEntry, ...]) -> set[str]:
    return {entry.name for entry in entries}


# ---- ensure_indexes ------------------------------------------------------------------------------


async def test_ensure_indexes_creates_the_declared_indexes_under_their_names(models: bsonic.Client) -> None:
    report = await models.ensure_indexes(Member)
    created = names(report.created)
    assert {"email_1", "name_1", "expires_1", "org_id_1_number_1", "org_id_1_created_at_-1"} <= created
    handle = next(name for name in created if name.startswith("handle_1_"))
    positive = next(name for name in created if name.startswith("number_1_"))
    folded = next(name for name in created if name.startswith("name_1_"))
    assert len(created) == 8
    assert all(entry.collection == models.model(Member).collection.full_name for entry in report.created)
    found = await indexes(models, Member)
    assert found["email_1"]["unique"] is True
    assert found[handle]["partialFilterExpression"] == {"handle": {"$type": "string"}}
    assert found[handle]["unique"] is True
    assert found["expires_1"]["expireAfterSeconds"] == 0
    assert found["org_id_1_created_at_-1"]["key"] == {"org_id": 1, "created_at": -1}
    assert found[positive]["partialFilterExpression"] == {"number": {"$gt": 0}}
    assert found[folded]["collation"]["locale"] == "en"
    assert found[folded]["collation"]["strength"] == 2

    again = await models.ensure_indexes(Member)
    assert again.created == ()
    assert names(again.unchanged) == created
    assert again.undeclared == ()
    assert (await models.plan_indexes(Member)).created == ()


async def test_plan_indexes_changes_nothing(models: bsonic.Client) -> None:
    report = await models.plan_indexes(Member)
    assert "email_1" in names(report.created)
    assert await models.model(Member).collection.list_indexes() == []  # not even the collection exists


async def test_an_index_with_the_declared_keys_and_options_under_another_name_is_adopted(
    models: bsonic.Client,
) -> None:
    collection = models.model(Member).collection
    await collection.create_indexes([bsonic.Index("email", name="by_email", unique=True)])
    report = await models.ensure_indexes(Member)
    assert names(report.adopted) == {"by_email"}
    assert "email_1" not in names(report.created)
    assert "email_1" not in await indexes(models, Member)

    # A unique error of the adopted index names its field from the key pattern the server reports.
    members = models.model(Member)
    org = ObjectId()
    await members.create(Member(email="ada@example.com", org_id=org, number=1))
    with pytest.raises(bsonic.UniqueConstraintError) as raised:
        await members.create(Member(email="ada@example.com", org_id=org, number=2))
    assert raised.value.index == "by_email"
    assert raised.value.fields == ("email",)


class Stock(bsonic.Model, collection="stock"):
    sku: Attr[str]
    kind: Attr[str]
    count: Attr[int]

    of_kinds = bsonic.Index("sku", partial_filter=F("kind").is_in({"a", "b", "c", "d"}))
    over_five = bsonic.Index("count", partial_filter={"count": {"$gt": bsonic.Int64(5)}})


async def test_a_partial_filter_compares_with_its_declaration_as_the_server_stores_it(models: bsonic.Client) -> None:
    created = await models.ensure_indexes(Stock)
    assert len(created.created) == 2
    found = await indexes(models, Stock)
    over_five = next(name for name in found if name.startswith("count_1_"))
    assert found[over_five]["partialFilterExpression"] == {"count": {"$gt": 5}}  # read back as an int
    again = await models.ensure_indexes(Stock)
    assert (again.created, again.modified, names(again.unchanged)) == ((), (), set(found) - {"_id_"})
    await models.verify_indexes(Stock)
    # A process before bsonic sorted a set's values created the index with them in another order,
    # under another name: MongoDB takes the filters for the same (85), and so does bsonic.
    await models.model(Stock).collection.drop()
    old = {"kind": {"$in": ["d", "c", "b", "a"]}}
    await models.model(Stock).collection.create_indexes([bsonic.Index("sku", name="old", partial_filter=old)])
    report = await models.ensure_indexes(Stock)
    assert names(report.adopted) == {"old"}
    assert [entry.name for entry in report.created] == [over_five]
    await models.verify_indexes(Stock)


async def test_an_index_with_other_options_is_a_conflict_raised_before_any_change(models: bsonic.Client) -> None:
    collection = models.model(Member).collection
    await collection.create_indexes([bsonic.Index("email")])  # email_1, not unique
    with pytest.raises(
        bsonic.IndexConflictError, match=r"the index email_1 \(Member.email\) exists with other unique"
    ) as raised:
        await models.ensure_indexes(Member)
    assert raised.value.index == "email_1"
    assert raised.value.collection == collection.full_name
    assert set(await indexes(models, Member)) == {"_id_", "email_1"}  # nothing else was created
    with pytest.raises(bsonic.IndexConflictError):
        await models.plan_indexes(Member)


async def test_modify_changes_a_ttl_and_hidden_in_place(models: bsonic.Client) -> None:
    collection = models.model(Member).collection
    await collection.create_indexes([bsonic.Index("expires", expire_after=3600, hidden=True)])
    with pytest.raises(bsonic.IndexConflictError, match=r"ensure_indexes\(modify=True\) changes it in place"):
        await models.ensure_indexes(Member)
    assert names((await models.plan_indexes(Member)).modified) == {"expires_1"}
    report = await models.ensure_indexes(Member, modify=True)
    assert names(report.modified) == {"expires_1"}
    found = (await indexes(models, Member))["expires_1"]
    assert found["expireAfterSeconds"] == 0
    assert not found.get("hidden", False)
    assert (await models.ensure_indexes(Member)).modified == ()


async def test_indexes_no_model_declares_are_left_alone(models: bsonic.Client) -> None:
    collection = models.model(Member).collection
    await collection.create_indexes([bsonic.Index("number", bsonic.desc("name"))])
    report = await models.ensure_indexes(Member)
    assert names(report.undeclared) == {"number_1_name_-1"}
    assert report.undeclared[0].keys == {"number": 1, "name": -1}
    assert "number_1_name_-1" in await indexes(models, Member)


async def test_the_indexes_of_subclasses_cover_their_entities(models: bsonic.Client) -> None:
    report = await models.ensure_indexes(Iban)  # any class of the collection stands for all
    (last4,) = [name for name in names(report.created) if name.startswith("last4_1_")]
    found = (await indexes(models, Payment))[last4]
    assert found["partialFilterExpression"] == {"kind": {"$in": ["card"]}}
    cards = models.model(Card)
    await cards.create(Card(amount=1, last4="4242"))
    with pytest.raises(bsonic.UniqueConstraintError) as raised:
        await cards.create(Card(amount=2, last4="4242"))
    assert raised.value.fields == ("last4",)
    ibans = models.model(Iban)
    await ibans.create(Iban(amount=1, last4="4242"))
    await ibans.create(Iban(amount=2, last4="4242"))  # the index leaves other entities out


async def test_a_declared_index_is_a_hint(models: bsonic.Client) -> None:
    members = models.model(Member)
    await members.create(Member(email="ada@example.com", org_id=ObjectId(), number=1))
    query = members.find(Member.org_id == ObjectId()).hint(Member.number_per_org)
    with pytest.raises(bsonic.ServerError):
        await query.all()  # the index does not exist yet
    await models.ensure_indexes(Member)
    assert await query.all() == []


# ---- unique errors -------------------------------------------------------------------------------


async def test_every_write_raises_unique_constraint_error_naming_the_field(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    members = models.model(Member)
    org = ObjectId()
    await members.create(Member(email="ada@example.com", org_id=org, number=1))
    bob = await members.create(Member(email="bob@example.com", org_id=org, number=2))

    with pytest.raises(bsonic.UniqueConstraintError) as raised:
        await members.create(Member(email="ada@example.com", org_id=org, number=3))
    error = raised.value
    assert str(error) == "Member.email is taken (unique index email_1; the value is in .value)"
    assert (error.field, error.fields, error.index, error.value) == ("email", ("email",), "email_1", "ada@example.com")
    assert error.model is Member
    assert error.code == 11000
    assert error.document is None
    assert isinstance(error, bsonic.ConditionalCheckFailedError)

    bob.email = "ada@example.com"
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.save(bob)
    await members.refresh(bob)
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.update(bob, Member.email.set("ada@example.com"))
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.update(bob.id, Member.email.set("ada@example.com"), returning=False)
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.put(Member(email="ada@example.com", org_id=org, number=4))
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.find_one_and_update(Member.id == bob.id, Member.email.set("ada@example.com"))
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.email is taken"):
        await members.update_many(Member.org_id == org, Member.email.set("same@example.com"))

    with pytest.raises(bsonic.UniqueConstraintError) as compound:
        await members.create(Member(email="cy@example.com", org_id=org, number=1))
    assert str(compound.value) == (
        "another Member has the same org_id, number (unique index org_id_1_number_1; the values are in .value)"
    )
    assert compound.value.field is None
    assert compound.value.fields == ("org_id", "number")
    assert compound.value.value == {"org_id": org, "number": 1}
    # update_many() is not atomic: the document it updated before the refusal keeps its change.
    emails = {member.email for member in await members.find(Member.org_id == org).all()}
    assert "same@example.com" in emails


async def test_an_optional_unique_field_is_unique_among_documents_with_a_value(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    members = models.model(Member)
    org = ObjectId()
    for number in range(3):  # any number of members without a handle
        await members.create(Member(email=f"{number}@example.com", org_id=org, number=number))
    await members.create(Member(email="ada@example.com", org_id=org, number=10, handle="ada"))
    with pytest.raises(bsonic.UniqueConstraintError) as raised:
        await members.create(Member(email="bob@example.com", org_id=org, number=11, handle="ada"))
    assert raised.value.field == "handle"
    assert raised.value.index is not None
    assert raised.value.index.startswith("handle_1_")


async def test_unique_keys_under_optional_documents_and_arrays_are_unique_among_documents_with_a_value(
    models: bsonic.Client, backend: str
) -> None:
    report = await models.ensure_indexes(Profile)
    profiles = models.model(Profile)
    for _ in range(3):  # no work address, no authors and no aliases: none of them in the indexes
        await profiles.create(Profile())
    await profiles.create(Profile(work=Address(city="Oslo"), authors=[Author(name="Ada")], aliases=["ada"]))
    cases = [
        (Profile(work=Address(city="Oslo")), "work.city"),
        (Profile(authors=[Author(name="Ada")]), "authors.name"),
        (Profile(aliases=["bob", "ada"]), "aliases"),
    ]
    for profile, field_name in cases:
        with pytest.raises(bsonic.UniqueConstraintError) as raised:
            await profiles.create(profile)
        assert raised.value.field == field_name
    (by_city,) = [name for name in names(report.created) if name.startswith("work.city_1_")]
    condition = Profile.work.city == "Oslo"
    if backend == "mongodb":  # the in-memory MongoDB has no query planner to explain
        assert by_city in await planned(profiles.collection, condition)
    assert len(await profiles.find(condition).all()) == 1
    assert len(await profiles.find(Profile.aliases.contains("ada")).all()) == 1
    assert len(await profiles.find(Profile.aliases == []).all()) == 3


class Tag:
    """A class stored by the codec of its type, as a document."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Tag]]

    def __init__(self, name: str) -> None:
        self.name = name


class TagCodec(bsonic.Codec["Tag"]):
    @override
    def validate(self, value: object) -> Tag:
        if not isinstance(value, Tag):
            raise ValueError("expected a Tag")
        return value

    @override
    def encode(self, value: Tag) -> dict[str, str]:
        return {"name": value.name}

    @override
    def decode(self, value: object) -> Tag:
        if not isinstance(value, dict):
            raise ValueError("expected a document")
        return Tag(value["name"])


Tag.__bsonic_codec__ = TagCodec()


class Point:
    """A class stored by the codec of its type, as an array ``[x, y]``."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Point]]

    def __init__(self, x: int, y: int) -> None:
        self.x, self.y = x, y


class PointCodec(bsonic.Codec["Point"]):
    @override
    def validate(self, value: object) -> Point:
        if not isinstance(value, Point):
            raise ValueError("expected a Point")
        return value

    @override
    def encode(self, value: Point) -> list[int]:
        return [value.x, value.y]

    @override
    def decode(self, value: object) -> Point:
        if not isinstance(value, list):
            raise ValueError("expected an array")
        return Point(*value)


Point.__bsonic_codec__ = PointCodec()


class Labelled(bsonic.Model, collection="labelled"):
    number: Attr[int]
    tag: Attr[Tag | None] = field(default=None, unique=True)
    tags: Attr[list[Tag]] = field(default_factory=list, unique=True)
    anything: Attr[Any] = field(default=None, unique=True)
    points: Attr[list[Point]] = field(default_factory=list, unique=True)


async def test_unique_optional_and_array_fields_of_codec_types_and_any_are_unique_among_documents_with_a_value(
    models: bsonic.Client, backend: str
) -> None:
    report = await models.ensure_indexes(Labelled)
    labelled = models.model(Labelled)
    for number in range(3):  # any number of documents without a tag, tags or anything
        await labelled.create(Labelled(number=number))
    await labelled.create(Labelled(number=10, tag=Tag("a"), tags=[Tag("b")], anything={"c": 1}, points=[Point(1, 2)]))
    for duplicate, field_name in [
        (Labelled(number=11, tag=Tag("a")), "tag"),
        (Labelled(number=12, tags=[Tag("x"), Tag("b")]), "tags"),
        (Labelled(number=13, anything={"c": 1}), "anything"),
        (Labelled(number=14, points=[Point(3, 4), Point(1, 2)]), "points"),
    ]:
        with pytest.raises(bsonic.UniqueConstraintError) as raised:
            await labelled.create(duplicate)
        assert raised.value.field == field_name
    (by_tag,) = [name for name in names(report.created) if name.startswith("tag_1_")]
    condition = Labelled.tag == Tag("a")
    if backend == "mongodb":  # the in-memory MongoDB has no query planner to explain
        assert by_tag in await planned(labelled.collection, condition)
    assert [found.number for found in await labelled.find(condition).all()] == [10]
    assert [found.number for found in await labelled.find(Labelled.tags.contains(Tag("b"))).all()] == [10]
    # Elements that are arrays themselves are found, through the index.
    (by_points,) = [name for name in names(report.created) if name.startswith("points_1_")]
    holding = Labelled.points.contains(Point(1, 2))
    if backend == "mongodb":
        assert by_points in await planned(labelled.collection, holding)
    assert [found.number for found in await labelled.find(holding).all()] == [10]
    assert len(await labelled.find(Labelled.tag == None).all()) == 3  # noqa: E711


async def planned(collection: bsonic.Collection, condition: bsonic.Condition) -> set[str]:
    """The indexes the server's plans of a ``find`` of ``condition`` scan."""
    explained = await collection.database.command(
        {"explain": {"find": collection.name, "filter": condition.to_filter()}, "verbosity": "queryPlanner"}
    )
    return scanned(explained["queryPlanner"])


def scanned(explained: Any) -> set[str]:
    """The indexes that the plans of an ``explain`` reply scan."""
    found: set[str] = set()
    if isinstance(explained, dict):
        if explained.get("stage") == "IXSCAN":
            found.add(explained["indexName"])
        for value in explained.values():
            found |= scanned(value)
    elif isinstance(explained, list):
        for value in explained:
            found |= scanned(value)
    return found


async def test_lookups_by_an_optional_unique_field_use_its_partial_index(models: bsonic.Client, backend: str) -> None:
    report = await models.ensure_indexes(Member)
    (handle,) = [name for name in names(report.created) if name.startswith("handle_1_")]
    members = models.model(Member)
    org = ObjectId()
    for number in range(3):
        await members.create(Member(email=f"{number}@example.com", org_id=org, number=number, handle=f"h{number}"))
    condition = Member.handle == "h1"
    assert condition.to_filter() == {"handle": {"$eq": "h1", "$type": "string"}}
    if backend == "mongodb":  # the in-memory MongoDB has no query planner to explain
        assert handle in await planned(members.collection, condition)
    assert [member.number for member in await members.find(condition).all()] == [1]

    ada, created = await members.get_or_create(Member.handle == "ada", email="ada@example.com", org_id=org, number=9)
    assert created is True
    again, created = await members.get_or_create(Member.handle == "ada", email="x@example.com", org_id=org, number=9)
    assert (created, again.id) == (False, ada.id)


async def test_create_of_a_taken_id_is_still_document_already_exists(models: bsonic.Client) -> None:
    members = models.model(Member)
    ada = await members.create(Member(email="ada@example.com", org_id=ObjectId(), number=1))
    with pytest.raises(bsonic.DocumentAlreadyExistsError):
        await members.create(Member(id=ada.id, email="other@example.com", org_id=ObjectId(), number=2))


# ---- get_or_create -------------------------------------------------------------------------------


async def test_get_or_create_creates_a_document_once_and_then_finds_it(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    members = models.model(Member)
    org = ObjectId()
    before = datetime.now(UTC) - timedelta(seconds=1)  # room for clocks that disagree (#205)
    ada, created = await members.get_or_create(Member.email == "ada@example.com", org_id=org, number=1, name="Ada")
    assert created is True
    assert (ada.email, ada.org_id, ada.number, ada.name, ada.handle) == ("ada@example.com", org, 1, "Ada", None)
    assert ada.is_loaded
    assert ada.created_at == ada.updated_at
    assert ada.created_at >= before
    stored = await members.collection.find_one({"_id": ada.id})
    assert stored is not None
    assert {key: stored[key] for key in ("email", "org_id", "number", "name", "version")} == {
        "email": "ada@example.com",
        "org_id": org,
        "number": 1,
        "name": "Ada",
        "version": ada.version,
    }
    again, created = await members.get_or_create(Member.email == "ada@example.com", org_id=org, number=2)
    assert created is False
    assert (again.id, again.number, again.version) == (ada.id, 1, ada.version)  # left as it was
    ada.name = "Ada Lovelace"
    await ada.save()  # bound, with the version it was created with

    by_org, created = await members.get_or_create(
        (Member.org_id == org) & (Member.number == 1), email="other@example.com"
    )
    assert (created, by_org.id) == (False, ada.id)
    other, created = await members.get_or_create((Member.org_id == org) & (Member.number == 2), email="bob@example.com")
    assert created is True
    assert (other.org_id, other.number) == (org, 2)
    by_id, created = await members.get_or_create(Member.id == other.id, email="x@example.com", org_id=org, number=9)
    assert (created, by_id.email) == (False, "bob@example.com")


async def test_callers_that_race_create_one_document(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member, Card)
    members = models.model(Member)
    org = ObjectId()
    results = await asyncio.gather(
        *(members.get_or_create(Member.email == "race@example.com", org_id=org, number=n) for n in range(8))
    )
    assert sum(created for _, created in results) == 1
    assert len({member.id for member, _ in results}) == 1
    assert await members.find(Member.email == "race@example.com").count() == 1

    # A subclass's filter has its scope too, so the server does not retry the losing insert: bsonic does.
    cards = models.model(Card)
    found = await asyncio.gather(*(cards.get_or_create(Card.last4 == "4242", amount=n) for n in range(8)))
    assert sum(created for _, created in found) == 1
    assert len({card.id for card, _ in found}) == 1
    assert isinstance(found[0][0], Card)


class Bundle(bsonic.Model, collection="bundles"):
    """A unique list field: its index holds the documents with an element only."""

    skus: Attr[list[str]] = field(default_factory=list, unique=True)
    note: Attr[str] = field(default="")


async def test_get_or_create_by_an_empty_list_of_a_unique_field_is_refused(models: bsonic.Client) -> None:
    # The unique index of a list leaves out a document without an element (its partial filter), so it
    # would not stop callers that race from each creating one: they did, eight documents.
    await models.ensure_indexes(Bundle)
    bundles = models.model(Bundle)
    with pytest.raises(ValueError, match=r"get_or_create\(\) of Bundle: the filter compares skus with a list without"):
        await bundles.get_or_create(Bundle.skus == [], note="n")
    assert await bundles.find().count() == 0
    made, created = await bundles.get_or_create(Bundle.skus == ["a"], note="n")
    assert created
    assert made.skus == ["a"]


async def test_get_or_create_raises_unique_constraint_error_for_another_index(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    members = models.model(Member)
    org = ObjectId()
    await members.create(Member(email="ada@example.com", org_id=org, number=1))
    with pytest.raises(bsonic.UniqueConstraintError) as raised:
        await members.get_or_create(Member.email == "bob@example.com", org_id=org, number=1)
    assert raised.value.fields == ("org_id", "number")


# ---- shard keys ----------------------------------------------------------------------------------


async def test_shard_key_fields_target_writes_and_are_immutable(models: bsonic.Client, topology: str) -> None:
    orders = models.model(Order)
    if topology == "sharded":
        await models.shard_collection(Order)
        found = await models["config"]["collections"].find_one({"_id": orders.collection.full_name})
        assert found is not None
        assert found["key"] == {"customer_id": 1, "_id": 1}
    else:
        with pytest.raises(bsonic.ServerError):
            await models.shard_collection(Order)
    customer = ObjectId()
    order = await orders.create(Order(customer_id=customer, total=10))
    assert (await orders.get(order.id, customer_id=customer)) == order
    assert await orders.get(order.id, customer_id=ObjectId()) is None
    assert await orders.exists(order.id, customer_id=customer)
    order.total = 20
    await order.save()
    await orders.update(order, Order.total.increment(5))
    assert order.total == 25
    await orders.update(order.id, Order.status.set("paid"), customer_id=customer)
    await orders.update(order.id, Order.total.increment(1), returning=False)  # updateOne by _id needs no shard key
    with pytest.raises(bsonic.DocumentNotFoundError, match="with this id and shard key"):
        await orders.update(order.id, Order.status.set("lost"), customer_id=ObjectId())
    order.customer_id = ObjectId()
    with pytest.raises(ValueError, match=r"Order\.customer_id is immutable"):
        await order.save()
    await orders.refresh(order)
    deleted = await orders.delete(order.id, customer_id=customer)
    assert deleted is not None
    assert (deleted.status, deleted.total) == ("paid", 26)
    other = await orders.create(Order(customer_id=customer))
    assert await orders.delete(other.id, returning=False) is True  # deleteOne by _id needs no shard key


async def test_mongodb_7_0_needs_the_shard_key_for_find_and_modify(models: bsonic.Client) -> None:
    orders = models.model(Order)
    customer = ObjectId()
    order = await orders.create(Order(customer_id=customer))
    if await models.server_version() >= (7, 1):
        await orders.update(order.id, Order.total.increment())  # the id alone does
        await orders.find_one_and_update(Order.id == order.id, Order.total.increment())
        assert (await orders.get_or_raise(order.id)).total == 2
        return
    with pytest.raises(ValueError, match=r"before MongoDB 7\.1, findAndModify on a sharded collection") as raised:
        await orders.update(order.id, Order.total.increment())
    assert "customer_id=..." in str(raised.value)
    with pytest.raises(ValueError, match="customer_id"):
        await orders.delete(order.id)
    with pytest.raises(ValueError, match="customer_id"):
        await orders.find_one_and_update(Order.id == order.id, Order.total.increment())
    with pytest.raises(ValueError, match="customer_id"):
        await orders.find_one_and_delete(Order.id == order.id)
    await orders.update(order, Order.total.increment())  # an instance gives its shard key
    assert order.total == 1
    await orders.update(order.id, Order.total.increment(), customer_id=customer)
    assert (await orders.get_or_raise(order.id, customer_id=customer)).total == 2
    claimed = await orders.find_one_and_update(
        (Order.customer_id == customer) & (Order.id == order.id), Order.status.set("packing")
    )
    assert claimed is not None
    assert await orders.delete(order.id, returning=False) is True  # deleteOne by _id needs no shard key


# ---- change stream images ------------------------------------------------------------------------


class Ledger(bsonic.Model, collection="ledgers", change_stream_images=True):
    total: Attr[int] = field(default=0)


class Entry(bsonic.Model, collection="entries", type_attribute="kind", change_stream_images=True):
    amount: Attr[int] = field(default=0)


class Credit(Entry, entity="credit"):
    pass


async def _images(models: bsonic.Client, name: str) -> Any:
    reply = await models.model(Ledger).collection.database.command(
        {"listCollections": 1, "filter": {"name": {"$eq": name}}}
    )
    (entry,) = reply["cursor"]["firstBatch"]
    return entry["options"].get("changeStreamPreAndPostImages")


async def test_ensure_indexes_makes_collections_keep_change_stream_images(models: bsonic.Client) -> None:
    ledgers = models.model(Ledger).collection
    report = await models.ensure_indexes(Ledger, Member)
    assert report.change_stream_images == (ledgers.full_name,)  # created so
    assert await _images(models, "ledgers") == {"enabled": True}
    assert (await models.plan_indexes(Ledger)).change_stream_images == ()
    assert (await models.ensure_indexes(Ledger)).change_stream_images == ()
    # A collection that exists without images is changed (collMod); a subclass stands for its base.
    entries = models.model(Credit).collection
    await entries.insert_one({"amount": 1})
    assert (await models.plan_indexes(Credit)).change_stream_images == (entries.full_name,)
    assert await _images(models, "entries") is None  # planning changes nothing
    assert (await models.ensure_indexes(Credit)).change_stream_images == (entries.full_name,)
    assert await _images(models, "entries") == {"enabled": True}
    assert (await models.ensure_indexes(Member)).change_stream_images == ()


async def test_ensure_indexes_without_models_takes_every_declared_model_of_the_module(models: bsonic.Client) -> None:
    def names(entries: tuple[bsonic.IndexEntry, ...]) -> set[tuple[str, str]]:
        return {(entry.collection, entry.name) for entry in entries}

    explicit = await models.plan_indexes(Member, Payment)
    assert explicit.created
    planned = await models.plan_indexes(module=__name__)
    assert names(explicit.created) <= names(planned.created)  # the models of this module, and more
    report = await models.ensure_indexes(module=__name__)
    assert names(report.created) == names(planned.created)
    again = await models.ensure_indexes(module=__name__)
    assert again.created == ()
    assert names(explicit.created) <= names(again.unchanged)


async def test_linted_indexes_are_created_all_the_same_and_warned_about(models: bsonic.Client) -> None:
    class Gizmo(bsonic.Model, collection="lint_gizmos"):
        a: Attr[int]
        b: Attr[int]
        short = bsonic.Index("a", name="short")
        long = bsonic.Index("a", "b", name="long")
        by_id = bsonic.Index("id", "b", name="by_id")
        quiet = bsonic.Index("b", "a", name="quiet", allow="redundant")

    with pytest.warns(bsonic.IndexWarning) as warned:
        report = await models.ensure_indexes(Gizmo)
    assert {(lint.index, lint.code) for lint in report.warnings} == {("short", "redundant"), ("by_id", "id_prefix")}
    assert len(warned) == 2
    assert {entry.name for entry in report.created} == {"short", "long", "by_id", "quiet"}
    names = {index["name"] for index in await models.model(Gizmo).collection.list_indexes()}
    assert {"_id_", "short", "long", "by_id", "quiet"} == names
    with pytest.warns(bsonic.IndexWarning):
        again = await models.ensure_indexes(Gizmo)  # warned about again, and nothing changes
    assert again.created == ()
    assert len(again.warnings) == 2


async def test_an_index_on_the_id_alone_is_warned_about_before_the_server_refuses_it(models: bsonic.Client) -> None:
    class Widget(bsonic.Model, collection="lint_widgets"):
        a: Attr[int]
        by_id = bsonic.Index("id")

    # A server refuses a second index on the id (85); the in-memory MongoDB takes it.
    with (
        pytest.warns(bsonic.IndexWarning, match="duplicates the index every collection has on the id"),
        contextlib.suppress(bsonic.IndexConflictError),
    ):
        await models.ensure_indexes(Widget)


# ---- verify_indexes ---------------------------------------------------------------------------


async def test_verify_indexes_refuses_missing_unique_and_ttl_indexes_naming_them(models: bsonic.Client) -> None:
    with pytest.raises(bsonic.MissingIndexError) as raised:
        await models.verify_indexes(Member)
    message = str(raised.value)
    assert isinstance(raised.value, bsonic.ConfigurationError)
    for declared in ("Member.email", "Member.handle", "Member.expires", "Member.number_per_org"):
        assert declared in message
    assert "Member.name" not in message  # a plain index is no correctness matter
    assert "ensure_indexes()" in message
    assert {"email_1", "expires_1", "org_id_1_number_1"} <= {entry.name for entry in raised.value.missing}
    assert raised.value.collection == models.model(Member).collection.full_name
    assert raised.value.index in {entry.name for entry in raised.value.missing}
    assert await models.model(Member).collection.list_indexes() == []  # nothing was created, not even the collection


async def test_verify_indexes_strict_names_every_missing_index(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    await models.model(Member).collection.drop_index("name_1")
    await models.verify_indexes(Member)  # a plain index is not checked
    with pytest.raises(bsonic.MissingIndexError, match=r"Member\.name: the index name_1 .* does not exist") as raised:
        await models.verify_indexes(Member, strict=True)
    assert [entry.name for entry in raised.value.missing] == ["name_1"]


async def test_verify_indexes_passes_when_the_indexes_exist_and_returns_the_report(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    report = await models.verify_indexes(Member, strict=True)
    assert report.created == ()
    assert len(report.unchanged) == 8
    await models.ensure_indexes(module=__name__)
    assert (await models.verify_indexes(module=__name__, strict=True)).created == ()


async def test_verify_indexes_accepts_an_index_adopted_under_another_name(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    collection = models.model(Member).collection
    await collection.drop_index("email_1")
    await collection.create_indexes([bsonic.Index("email", name="by_email", unique=True)])
    report = await models.verify_indexes(Member, strict=True)
    assert {entry.name for entry in report.adopted} == {"by_email"}


async def test_verify_indexes_refuses_a_ttl_that_differs_and_a_hidden_one_when_strict(models: bsonic.Client) -> None:
    await models.ensure_indexes(Member)
    collection = models.model(Member).collection
    await collection.database.command(
        {"collMod": collection.name, "index": {"name": "expires_1", "expireAfterSeconds": 60}}
    )
    with pytest.raises(bsonic.MissingIndexError, match=r"Member\.expires: the index expires_1 .* another expire_after"):
        await models.verify_indexes(Member)
    await models.ensure_indexes(Member, modify=True)
    await models.verify_indexes(Member, strict=True)
    await collection.database.command({"collMod": collection.name, "index": {"name": "name_1", "hidden": True}})
    await models.verify_indexes(Member)  # a hidden plain index still serves as the declaration of the model
    with pytest.raises(bsonic.MissingIndexError, match=r"Member\.name: .* another hidden"):
        await models.verify_indexes(Member, strict=True)


async def test_verify_indexes_leaves_an_index_conflict_to_raise(models: bsonic.Client) -> None:
    await models.model(Member).collection.create_indexes([bsonic.Index("email")])  # not unique
    with pytest.raises(bsonic.IndexConflictError):
        await models.verify_indexes(Member)


async def test_verify_indexes_refuses_to_check_no_models(models: bsonic.Client) -> None:
    # A module that is not imported, or misspelled, would pass a start-up check without checking anything.
    with pytest.raises(bsonic.ConfigurationError, match=r"no models found .*\bmyapp\.nowhere\b"):
        await models.verify_indexes(module="myapp.nowhere")
    with pytest.raises(bsonic.ConfigurationError, match="no models found"):
        await models.verify_indexes(module=["myapp.nowhere", "myapp.nothing"], strict=True)


async def test_verify_indexes_refuses_one_misspelled_module_among_several(models: bsonic.Client) -> None:
    await models.ensure_indexes(module=__name__)
    await models.verify_indexes(module=[__name__])
    with pytest.raises(bsonic.ConfigurationError, match=r"no models found in module 'tests\.nowhere'") as raised:
        await models.verify_indexes(module=[__name__, "tests.nowhere"])
    assert __name__ not in str(raised.value)


# ---- text and 2dsphere indexes ---------------------------------------------------------------------


class Note(bsonic.Model, collection="notes"):
    title: Attr[str]
    body: Attr[str] = field(default="")
    lang: Attr[Literal["english", "french", "none"]] = field(default="english", stored_name="language")
    place: Attr[geo.Point | None] = field(default=None)
    area: Attr[geo.Geometry | None] = field(default=None)

    search = bsonic.Index(bsonic.text("title"), bsonic.text("body"), weights={"title": 5}, default_language="none")
    by_place = bsonic.Index(bsonic.geosphere("place"))
    by_area_title = bsonic.Index(bsonic.geosphere("area"), "title")


async def test_ensure_indexes_creates_text_and_2dsphere_indexes_as_mongodb_lists_them(models: bsonic.Client) -> None:
    report = await models.ensure_indexes(Note)
    assert names(report.created) == {"title_text_body_text", "place_2dsphere", "area_2dsphere_title_1"}
    found = await indexes(models, Note)
    search = found["title_text_body_text"]
    assert search["key"] == {"_fts": "text", "_ftsx": 1}
    assert search["weights"] == {"body": 1, "title": 5}
    assert search["default_language"] == "none"
    assert search["language_override"] == "language"
    assert found["place_2dsphere"]["key"] == {"place": "2dsphere"}
    sphere_version = 4 if await models.server_version() >= (9, 0) else 3  # 9.0 builds version 4
    assert found["place_2dsphere"]["2dsphereIndexVersion"] == sphere_version
    assert found["area_2dsphere_title_1"]["key"] == {"area": "2dsphere", "title": 1}

    again = await models.ensure_indexes(Note)
    assert again.created == ()
    assert names(again.unchanged) == names(report.created)


async def test_a_text_index_with_other_weights_is_a_conflict(models: bsonic.Client) -> None:
    collection = models.model(Note).collection
    await collection.create_indexes(
        [bsonic.Index(bsonic.text("title"), bsonic.text("body"), default_language="none")]
    )  # every weight 1
    message = r"the text index title_text_body_text \(Note.search\) exists with other weights; a collection has one"
    with pytest.raises(bsonic.IndexConflictError, match=message) as raised:
        await models.ensure_indexes(Note)
    assert "drop title_text_body_text first" in str(raised.value)


async def test_a_second_text_index_is_refused_before_anything_is_created(models: bsonic.Client) -> None:
    # MongoDB would refuse it (85 with the same key pattern, 67 with other keys): planning does first.
    collection = models.model(Note).collection
    await collection.create_indexes([bsonic.Index(bsonic.text("body"), name="other")])
    message = (
        "the text index title_text_body_text (Note.search) differs from the text index other that exists (other "
        "weights, default_language); a collection has one text index: drop other first"
    )
    for check in (models.plan_indexes, models.verify_indexes, models.ensure_indexes):
        with pytest.raises(bsonic.IndexConflictError, match=re.escape(message)):
            await check(Note)
    assert set(await indexes(models, Note)) == {"_id_", "other"}  # not even the 2dsphere indexes


class Tagged(bsonic.Model, collection="tagged"):
    tag: Attr[str]
    by_tag = bsonic.Index("tag")


async def test_a_text_index_changed_to_another_name_is_refused_until_the_old_one_is_dropped(
    models: bsonic.Client,
) -> None:
    class Post(bsonic.Model, collection="posts"):
        title: Attr[str]
        kind: Attr[str]
        search = bsonic.Index(bsonic.text("title"))

    class KindPost(bsonic.Model, collection="posts"):
        title: Attr[str]
        kind: Attr[str]
        search = bsonic.Index("kind", bsonic.text("title"))  # its name is kind_1_title_text

    await models.ensure_indexes(Post)
    message = (
        "the text index kind_1_title_text (KindPost.search) differs from the text index title_text that exists "
        "(other key); a collection has one text index: drop title_text first"
    )
    for check in (models.plan_indexes, models.verify_indexes, models.ensure_indexes):
        with pytest.raises(bsonic.IndexConflictError, match=re.escape(message)):
            await check(Tagged, KindPost)
    assert set(await indexes(models, KindPost)) == {"_id_", "title_text"}
    assert set(await indexes(models, Tagged)) <= {"_id_"}  # a collection planned before it is left alone

    await models.model(Post).collection.drop_index("title_text")
    report = await models.ensure_indexes(Tagged, KindPost)
    assert names(report.created) == {"tag_1", "kind_1_title_text"}
    assert set(await indexes(models, KindPost)) == {"_id_", "kind_1_title_text"}


async def test_a_second_text_index_on_other_keys_is_refused(collection: bsonic.Collection) -> None:
    await collection.create_indexes([bsonic.Index(bsonic.text("x"), "a", name="one")])
    message = 'only one text index per collection allowed, found existing text index "one"'
    with pytest.raises(bsonic.BsonicError, match=message) as raised:
        await collection.create_indexes([bsonic.Index("b", bsonic.text("y"), name="two")])
    assert getattr(raised.value, "code", None) == 67
    await collection.drop_index("one")
    with pytest.raises(bsonic.BsonicError, match="only one text index per collection allowed") as raised:
        await collection.create_indexes(
            [bsonic.Index(bsonic.text("x"), name="one"), bsonic.Index("b", bsonic.text("y"))]
        )
    assert getattr(raised.value, "code", None) == 67
    assert [index["name"] for index in await collection.list_indexes()] == ["_id_"]


class Translated(bsonic.Model, collection="translated"):
    title: Attr[str]
    language: Attr[Literal["english", "french"] | None] = field(default=None, store_none=False)

    search = bsonic.Index(bsonic.text("title"))


async def test_an_optional_language_field_leaves_none_out_of_the_document(models: bsonic.Client) -> None:
    await models.ensure_indexes(Translated)
    note = await Translated.create(models, title="bonjour", language=None)
    assert (await Translated.get(models, note.id)) == note
    note.language = "french"
    await note.save()
    note.language = None
    await note.save()  # $unset
    assert (await Translated.get(models, note.id)) == note


async def test_the_language_of_documents_on_a_text_key_path_is_checked(collection: bsonic.Collection) -> None:
    # Why bsonic checks the language fields of embedded documents along a text key's path.
    await collection.create_indexes([bsonic.Index(bsonic.text("comments.body"))])
    with pytest.raises(bsonic.WriteError, match="language override unsupported: en-US") as raised:
        await collection.insert_one({"comments": [{"body": "x", "language": "en-US"}]})
    assert raised.value.code == 17262
    await collection.insert_one({"notes": [{"body": "x", "language": "en-US"}], "comments": [{"body": "y"}]})


async def test_documents_a_text_or_2dsphere_index_cannot_hold_are_refused(models: bsonic.Client) -> None:
    await models.ensure_indexes(Note)
    collection = models.model(Note).collection
    geo_code = 510 if await models.server_version() >= (9, 0) else 16755  # 9.0: "Could not extract geo keys"
    with pytest.raises(bsonic.WriteError, match="language override unsupported: en-US") as raised:
        await collection.insert_one({"title": "x", "language": "en-US"})
    assert raised.value.code == 17262
    with pytest.raises(bsonic.WriteError, match="Longitude/latitude is out of bounds, lng: 200 lat: 1") as raised:
        await collection.insert_one({"title": "x", "place": {"type": "Point", "coordinates": [200, 1]}})
    assert raised.value.code == geo_code
    with pytest.raises(bsonic.WriteError, match="Loop is not closed") as raised:
        await collection.insert_one(
            {"title": "x", "area": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1]]]}}
        )
    assert raised.value.code == geo_code
    note = await Note.create(
        models, title="ok", place=geo.Point(1, 2), area=geo.Polygon([(0, 0), (1, 0), (1, 1), (0, 0)])
    )
    assert (await Note.get(models, note.id)) == note


class Shipment(bsonic.Model, collection="shared_logistics"):
    tracking: Attr[str]
    day: Attr[int] = field(default=0)
    by_day = bsonic.Index("day")


class Return(bsonic.Model, collection="shared_logistics"):
    reason: Attr[str] = field(index=True)
    day: Attr[int] = field(default=0)
    by_day = bsonic.Index("day")


async def test_unrelated_models_of_one_collection_have_their_indexes_ensured_together(models: bsonic.Client) -> None:
    report = await models.ensure_indexes(Shipment, Return)
    assert names(report.created) == {"day_1", "reason_1"}
    assert set(await indexes(models, Shipment)) == {"_id_", "day_1", "reason_1"}
    again = await models.ensure_indexes(Return, Shipment)
    assert (names(again.created), names(again.unchanged), again.undeclared) == (set(), {"day_1", "reason_1"}, ())
