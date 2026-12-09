"""References loaded with the query that reads them (Query.fetch()), and conditions on them (Query.join())."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, override

import pydantic
import pytest

import bsonic
from bsonic import Attr, Ref, field


class Owner(bsonic.Model, collection="qr_owners"):
    name: Attr[str] = field(default="")
    age: Attr[int] = field(default=0)


class Tag(bsonic.Model, collection="qr_tags"):
    id: Attr[int] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Address(bsonic.Document):
    city: Attr[str] = field(default="")
    landlord: Attr[Ref[Owner] | None] = field(default=None)


class Room(bsonic.Document):
    name: Attr[str] = field(default="")
    painter: Attr[Ref[Owner] | None] = field(default=None)


class House(bsonic.Model, collection="qr_houses"):
    number: Attr[int] = field(default=0, index=True)
    owner: Attr[Ref[Owner]]
    agent: Attr[Ref[Owner] | None] = field(default=None)
    tags: Attr[list[Ref[Tag]]] = field(default_factory=list)
    address: Attr[Address] = field(default_factory=Address)
    rooms: Attr[list[Room]] = field(default_factory=list)


class Pet(bsonic.Model, collection="qr_pets"):
    name: Attr[str] = field(default="")


class Dog(Pet, entity="dog"):
    breed: Attr[str] = field(default="")


class Cat(Pet, entity="cat"):
    lives: Attr[int] = field(default=9)


class Visit(bsonic.Model, collection="qr_visits"):
    pet: Attr[Ref[Pet]]
    dog: Attr[Ref[Dog] | None] = field(default=None)


class Writer(bsonic.PydanticModel, collection="qr_writers"):
    name: str = ""


class Post(bsonic.PydanticModel, collection="qr_posts"):
    number: Annotated[int, bsonic.Indexed()] = 0
    writer: Ref[Writer]
    editors: list[Ref[Writer]] = pydantic.Field(default_factory=list)


class BoardRepository(bsonic.Repository["Board"]):
    """Leaves the archived boards out of its reads, as the soft-delete pattern does."""

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> bsonic.Query[Board]:
        return super().find(Board.archived == False, *conditions)  # noqa: E712


class Board(bsonic.Model, collection="qr_boards", repository=BoardRepository):
    name: Attr[str] = field(default="")
    archived: Attr[bool] = field(default=False)


class Pin(bsonic.Model, collection="qr_pins"):
    number: Attr[int] = field(default=0)
    board: Attr[Ref[Board]]


async def _houses(client: bsonic.Client) -> tuple[list[Owner], list[Tag]]:
    """Owners Ann, Bob and Cy (Cy deleted after the houses refer to him), tags 0-2, and houses 0-8."""
    owners = [await Owner.create(client, name=name, age=30 + index) for index, name in enumerate(("Ann", "Bob", "Cy"))]
    tags = [await Tag.create(client, id=number, label=f"t{number}") for number in range(3)]
    await client.model(House).batch_create(
        House(
            number=number,
            owner=Ref(owners[number % 3]),
            agent=Ref(owners[1]) if number % 2 else None,
            tags=[Ref(tags[number % 3]), Ref(Tag, 9)],
            address=Address(city=f"c{number}", landlord=Ref(owners[0])),
            rooms=[Room(name="hall", painter=Ref(owners[1])), Room(name="attic")],
        )
        for number in range(9)
    )
    await owners[2].delete()
    return owners, tags


def _commands(calls: bsonic.Collector) -> list[str]:
    return [record.command for record in calls.records]


def _names(houses: list[House]) -> list[tuple[int, str | None]]:
    return [(house.number, house.owner.value.name if house.owner.value else None) for house in houses]


async def test_fetch_loads_the_references_of_each_batch_with_one_read_per_model(models: bsonic.Client) -> None:
    owners, tags = await _houses(models)
    query = House.find(models).sort(House.number).fetch(House.owner, House.agent, House.tags)
    with bsonic.collect() as calls:
        houses = await query.all()
    assert _commands(calls) == ["find", "find", "find"]  # the houses, the owners (of two fields), the tags
    assert _names(houses) == [(number, ("Ann", "Bob", None)[number % 3]) for number in range(9)]
    assert [house.agent.value.name if house.agent and house.agent.value else None for house in houses[:2]] == [
        None,
        "Bob",
    ]
    assert houses[0].tags[0].value == tags[0]
    assert houses[0].tags[1].fetched
    assert houses[0].tags[1].value is None  # no tag 9
    assert houses[1].owner.value is houses[4].owner.value  # one instance of each owner the batch refers to
    assert houses[1].agent is not None
    assert houses[1].owner.value is houses[1].agent.value  # across fields too
    # Batch by batch: each batch's references are read when it is.
    with bsonic.collect() as calls:
        iterated = [house async for house in query.batch_size(4).prefetch(0)]
    assert _names(iterated) == _names(houses)
    assert _commands(calls) == ["find", "find", "find", "getMore", "find", "find", "getMore", "find", "find"]
    assert owners[0] in [house.owner.value for house in iterated]


async def test_fetch_loads_references_in_embedded_documents_and_lists_of_them(models: bsonic.Client) -> None:
    owners, _ = await _houses(models)
    houses = await House.find(models).sort(House.number).fetch(House.address.landlord, House.rooms.painter).all()
    assert {
        house.address.landlord.value.name for house in houses if house.address.landlord and house.address.landlord.value
    } == {"Ann"}
    hall, attic = houses[0].rooms
    assert hall.painter is not None
    assert hall.painter.value == owners[1]
    assert attic.painter is None
    found = await bsonic.fetch_refs(houses, House.rooms.painter)
    assert list(found.values()) == [owners[1]]


async def test_first_and_one_with_fetch_read_once(models: bsonic.Client) -> None:
    owners, tags = await _houses(models)
    query = House.find(models).sort(House.number).fetch(House.owner, House.tags, House.address.landlord)
    with bsonic.collect() as calls:
        first = await query.first()
        only = await query.filter(House.number == 4).one()
        none = await query.filter(House.number == 100).first()
    assert _commands(calls) == ["aggregate", "aggregate", "aggregate"]
    assert first is not None
    assert first.owner.value == owners[0]
    assert [tag.value for tag in first.tags] == [tags[0], None]
    assert first.address.landlord is not None
    assert first.address.landlord.value == owners[0]
    assert only.owner.value == owners[1]
    assert none is None
    gone = await query.filter(House.number == 2).one()
    assert gone.owner.fetched
    assert gone.owner.value is None
    with pytest.raises(bsonic.DocumentNotFoundError):
        await query.filter(House.number == 100).one()
    with pytest.raises(ValueError, match="several"):
        await House.find(models).fetch(House.owner).one()
    # A target whose repository= class leaves documents out reads through it, as fetch_refs() does.
    board = await Board.create(models, name="old", archived=True)
    await Pin.create(models, board=Ref(board))
    with bsonic.collect() as calls:
        pin = await Pin.find(models).fetch(Pin.board).first()
    assert _commands(calls) == ["find", "find"]
    assert pin is not None
    assert pin.board.fetched
    assert pin.board.value is None


class Blob(bsonic.Model, collection="qr_blobs"):
    id: Attr[int] = bsonic.id_field()
    data: Attr[str] = field(default="")


class Bundle(bsonic.Model, collection="qr_bundles"):
    number: Attr[int] = field(default=0)
    blobs: Attr[list[Ref[Blob]]] = field(default_factory=list)
    main: Attr[Ref[Blob] | None] = field(default=None)


async def test_first_and_one_with_fetch_read_targets_over_16_mib_as_all_does(
    models: bsonic.Client, topology: str
) -> None:
    # One aggregate would put every target in one result, over the 16 MiB a server's document
    # holds: first() and one() read the document, then its targets, as all() does.
    await models.model(Blob).batch_create(Blob(id=number, data="x" * 200_000) for number in range(100))
    await Bundle.create(models, number=1, blobs=[Ref(Blob, number) for number in range(100)], main=Ref(Blob, 0))
    query = Bundle.find(models).fetch(Bundle.blobs, Bundle.main)
    for read in ((await query.all())[0], await query.first(), await query.one()):
        assert read is not None
        assert [blob.value.id for blob in read.blobs if blob.value is not None] == list(range(100))
        assert read.main is not None
        assert read.main.value is not None
        assert read.main.value.id == 0
    # In a transaction, which a refused command aborts, they read as all() does from the start.
    if topology != "standalone":

        async def read(session: bsonic.Session) -> None:
            in_transaction = Bundle.find(session).fetch(Bundle.blobs).filter(Bundle.number == 1)
            with bsonic.collect() as calls:
                for found in (await in_transaction.first(), await in_transaction.one()):
                    assert found is not None
                    assert len([blob for blob in found.blobs if blob.value is not None]) == 100
            assert "aggregate" not in _commands(calls)  # finds of the documents and of their targets

        await models.run_transaction(read, timeout=30)
    # A document with few targets still reads with one aggregate.
    await Bundle.create(models, number=2, blobs=[Ref(Blob, 1)])
    with bsonic.collect() as calls:
        small = await query.filter(Bundle.number == 2).first()
    assert _commands(calls) == ["aggregate"]
    assert small is not None
    assert [blob.value for blob in small.blobs] == [await models.model(Blob).get(1)]


class Slug(bsonic.Model, collection="qr_slugs"):
    slug: Attr[str] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Article(bsonic.Model, collection="qr_articles"):
    number: Attr[int] = field(default=0)
    topic: Attr[Ref[Slug] | None] = field(default=None)
    owner: Attr[Ref[Owner] | None] = field(default=None)


@pytest.mark.server("collation")
async def test_join_conditions_with_a_collation_compare_ids_exactly_or_are_refused(models: bsonic.Client) -> None:
    folded = {"locale": "en", "strength": 2}
    await Slug.create(models, slug="ABC", label="x")
    ann = await Owner.create(models, name="Ann")
    await Article.create(models, number=0, topic=Ref(Slug, "abc"), owner=Ref(ann))  # dangling: no "abc"
    articles = Article.find(models).collation(folded)
    with pytest.raises(ValueError, match=r"\$lookup compares the ids of Slug"):
        articles.join(Article.topic, Slug.label == "x")
    # Conditions on targets of ObjectId ids take the collation, which compares the conditions' strings.
    found = await articles.join(Article.owner, Owner.name == "ANN").all()
    assert [article.number for article in found] == [0]
    # A join that only loads keys the targets by their exact ids: the dangling reference reads None.
    (loaded,) = await articles.join(Article.topic).all()
    assert loaded.topic is not None
    assert loaded.topic.fetched
    assert loaded.topic.value is None


async def test_pages_and_cursors_keep_working_with_fetch(models: bsonic.Client) -> None:
    await _houses(models)
    query = House.find(models).sort(House.number.desc()).page_size(4).fetch(House.owner)
    pages = [page async for page in query.pages()]
    assert [[house.number for house in page] for page in pages] == [[8, 7, 6, 5], [4, 3, 2, 1], [0]]
    assert all(house.owner.fetched for page in pages for house in page)
    first = await query.page()
    second = await query.after(first.cursor).page()
    assert _names(second.items) == [(4, "Bob"), (3, "Ann"), (2, None), (1, "Bob")]
    partial = await House.find(models, House.number == 3).only(House.owner, House.number).fetch(House.owner).one()
    assert partial.owner.value is not None
    assert partial.owner.value.name == "Ann"
    readonly = await House.find(models, House.number == 3).read_only().fetch(House.owner).all()
    assert _names(readonly) == [(3, "Ann")]
    assert await House.find(models).fetch(House.owner).count() == 9
    assert sorted(await House.find(models).fetch(House.owner).distinct(House.number)) == list(range(9))


async def test_join_filters_by_a_field_of_the_referenced_document(models: bsonic.Client) -> None:
    owners, tags = await _houses(models)
    query = House.find(models, House.number >= 1).sort(House.number).join(House.owner, Owner.name == "Ann")
    with bsonic.collect() as calls:
        houses = await query.all()
    assert _commands(calls) == ["aggregate"]
    assert _names(houses) == [(3, "Ann"), (6, "Ann")]
    assert houses[0].owner.value == owners[0]
    assert not houses[0].tags[0].fetched  # only the joined path is loaded
    older = await House.find(models).sort(House.number).join(House.owner, Owner.age > 30, Owner.age < 40).all()
    assert _names(older) == [(1, "Bob"), (4, "Bob"), (7, "Bob")]
    # Lists: any of the references; every condition of one join holds for one document.
    tagged = await House.find(models).join(House.tags, Tag.label == "t1", Tag.id == 1).sort(House.number).all()
    assert [house.number for house in tagged] == [1, 4, 7]
    assert [tag.value for tag in tagged[0].tags] == [tags[1], None]  # every tag of the list is loaded
    assert await House.find(models).join(House.tags, Tag.label == "t1", Tag.id == 2).count() == 0
    # Two joins: both hold; a deleted owner meets no condition, and Owner.id.exists() keeps those that exist.
    both = await House.find(models).join(House.owner, Owner.name == "Bob").join(House.agent, Owner.name == "Bob").all()
    assert sorted(house.number for house in both) == [1, 7]
    existing = await House.find(models).join(House.owner, Owner.id.exists()).count()
    assert existing == 6
    embedded = await House.find(models).join(House.rooms.painter, Owner.name == "Bob").count()
    assert embedded == 9
    # Without conditions it keeps every document and loads the references in the same read.
    with bsonic.collect() as calls:
        loaded = await House.find(models).sort(House.number).join(House.owner).fetch(House.tags).all()
    assert _commands(calls) == ["aggregate"]
    assert _names(loaded) == [(number, ("Ann", "Bob", None)[number % 3]) for number in range(9)]
    assert loaded[0].tags[0].value == tags[0]


async def test_join_counts_pages_and_limits_after_its_conditions(models: bsonic.Client) -> None:
    await _houses(models)
    query = House.find(models).join(House.owner, Owner.name.is_in(["Ann", "Bob"])).sort(House.number.desc())
    assert await query.count() == 6
    assert await query.limit(2).count() == 2
    assert await query.skip(5).count() == 1
    assert await query.exists()
    assert not await House.find(models).join(House.owner, Owner.name == "Zed").exists()
    assert await query.ids() == [house.id for house in await query.all()]
    assert [house.number for house in await query.skip(1).limit(3).all()] == [6, 4, 3]
    first = await query.first()
    assert first is not None
    assert (first.number, first.owner.value) == (7, await Owner.find(models, Owner.name == "Bob").one())
    pages = [page async for page in query.page_size(4).pages()]
    assert [[house.number for house in page] for page in pages] == [[7, 6, 4, 3], [1, 0]]
    page = await query.page_size(4).page()
    assert page.cursor is not None
    after = await query.page_size(4).after(page.cursor).page()
    assert [house.number for house in after] == [1, 0]
    assert after.cursor is None
    assert all(house.owner.value is not None for house in after)
    cards = await query.project(HouseCard).all()
    assert [card.number for card in cards] == [7, 6, 4, 3, 1, 0]
    raw = await query.limit(1).raw().all()
    assert set(raw[0]) >= {"_id", "number", "owner"}
    assert "d" not in raw[0]


class HouseCard(bsonic.Document):
    number: Attr[int] = field(default=0)


async def test_instances_a_join_read_save_as_any_other(models: bsonic.Client) -> None:
    await _houses(models)
    house = await House.find(models, House.number == 3).join(House.owner, Owner.name == "Ann").fetch(House.tags).one()
    house.number = 30
    await house.save()
    stored = await models.model(House).collection.find_one({"_id": house.id})
    assert stored is not None
    assert stored["number"] == 30
    assert set(stored) == {"_id", "number", "owner", "agent", "tags", "address", "rooms"}
    assert await House.find(models).join(House.owner, Owner.name == "Ann").sort(House.number).ids() == [
        (await House.find(models, House.number == 0).one()).id,
        (await House.find(models, House.number == 6).one()).id,
        house.id,
    ]


async def test_polymorphic_targets_load_as_their_subclass(models: bsonic.Client) -> None:
    rex = await Dog.create(models, name="Rex", breed="lab")
    tom = await Cat.create(models, name="Tom")
    await Visit.create(models, pet=Ref(Pet, rex.id), dog=Ref(rex))
    await Visit.create(models, pet=Ref(Pet, tom.id), dog=Ref(Dog, tom.id))  # a Dog reference to a cat
    visits = await Visit.find(models).sort(Visit.id).fetch(Visit.pet, Visit.dog).all()
    assert [type(visit.pet.value) for visit in visits] == [Dog, Cat]
    assert [visit.dog.value if visit.dog else None for visit in visits] == [rex, None]
    joined = await Visit.find(models).sort(Visit.id).join(Visit.dog).join(Visit.pet).all()
    assert [type(visit.pet.value) for visit in joined] == [Dog, Cat]
    assert [visit.dog.value if visit.dog else None for visit in joined] == [rex, None]
    first = await Visit.find(models).sort(Visit.id.desc()).fetch(Visit.pet, Visit.dog).first()
    assert first is not None
    assert first.pet.value == tom
    assert first.dog is not None
    assert first.dog.value is None
    cats = await Visit.find(models).join(Visit.pet, Cat.lives == 9).all()
    assert [visit.pet.value for visit in cats] == [tom]
    assert await Visit.find(models).join(Visit.dog, Dog.name == "Tom").count() == 0


async def test_pydantic_models_fetch_and_join(models: bsonic.Client) -> None:
    ann = await Writer.create(models, name="Ann")
    bob = await Writer.create(models, name="Bob")
    for number in range(4):
        await Post.create(models, number=number, writer=Ref((ann, bob)[number % 2]), editors=[Ref(ann), Ref(bob)])
    await bob.delete()
    writer = bsonic.attr(Post.writer)
    posts = await Post.find(models).sort(bsonic.attr(Post.number)).fetch(writer, bsonic.attr(Post.editors)).all()
    assert [post.writer.value for post in posts] == [ann, None, ann, None]
    assert [editor.value for editor in posts[0].editors] == [ann, None]
    joined = (
        await Post.find(models).join(writer, bsonic.attr(Writer.name) == "Ann").sort(bsonic.attr(Post.number)).all()
    )
    assert [post.number for post in joined] == [0, 2]
    assert joined[0].writer.value == ann
    first = await Post.find(models).sort(bsonic.attr(Post.number).desc()).fetch(writer).first()
    assert first is not None
    assert first.writer.fetched
    assert first.writer.value is None


async def test_join_reads_in_the_session_of_its_repository(models: bsonic.Client) -> None:
    await _houses(models)
    async with models.start_session() as session:
        houses = await session.model(House).find().join(House.owner, Owner.name == "Bob").fetch(House.tags).all()
        fetched = await session.model(House).find().fetch(House.owner).all()
    assert sorted(house.number for house in houses) == [1, 4, 7]
    assert all(house.tags[0].value is not None for house in houses)
    assert len([house for house in fetched if house.owner.value is not None]) == 6


async def test_join_values_are_never_operators(models: bsonic.Client) -> None:
    await _houses(models)
    await Owner.create(models, name="$ne")
    with pytest.raises(bsonic.ValidationError):
        House.find(models).join(House.owner, Owner.name == {"$ne": None})  # type: ignore[comparison-overlap]
    assert await House.find(models).join(House.owner, Owner.name == "$ne").count() == 0


async def test_writes_and_explain_refuse_joins(models: bsonic.Client) -> None:
    query = House.find(models, House.number > 1).join(House.owner, Owner.name == "Ann")
    with pytest.raises(ValueError, match=r"would ignore join\(\)"):
        await query.update(House.number.increment())
    with pytest.raises(ValueError, match=r"would ignore fetch\(\)"):
        await House.find(models, House.number > 1).fetch(House.owner).delete()
    with pytest.raises(ValueError, match=r"distinct\(\) cannot follow the conditions of join\(\)"):
        await query.distinct(House.number)
    with pytest.raises(ValueError, match=r"explain\(\) shows the plan of a find"):
        await query.explain()


async def test_join_with_fetch_reads_other_databases_and_hiding_repositories_as_fetch_does(
    models: bsonic.Client, client: bsonic.Client
) -> None:
    name = f"qr_{uuid.uuid4().hex[:12]}"

    class Country(bsonic.Model, collection="qr_countries", database=name):
        id: Attr[str] = bsonic.id_field()
        name: Attr[str] = field(default="")

    class Listing(bsonic.Model, collection="qr_listings"):
        owner: Attr[Ref[Owner]]
        country: Attr[Ref[Country]]
        board: Attr[Ref[Board]]

    try:
        ann = await Owner.create(models, name="Ann")
        sweden = await Country.create(models, id="se", name="Sweden")
        old = await Board.create(models, name="old", archived=True)
        await models.collection("qr_countries").insert_one({"_id": "se", "name": "decoy"})  # same name, this database
        await Listing.create(models, owner=Ref(ann), country=Ref(sweden), board=Ref(old))
        for query in (
            Listing.find(models).join(Listing.owner, Owner.name == "Ann").fetch(Listing.country, Listing.board),
            Listing.find(models).fetch(Listing.country, Listing.board).join(Listing.owner),
        ):
            for read in (await query.all(), [await query.first()], [await query.one()], (await query.page()).items):
                (listing,) = read
                assert listing is not None
                assert listing.owner.value == ann
                assert listing.country.value == sweden  # read in its own database
                assert listing.board.fetched
                assert listing.board.value is None  # through BoardRepository.find(), as fetch() alone reads it
    finally:
        await client[name].drop()


async def test_after_load_hooks_of_the_client_run_on_the_loaded_targets(models: bsonic.Client) -> None:
    await _houses(models)
    loaded: list[tuple[str, str]] = []

    def seen(instance: bsonic.Model, context: bsonic.HookContext) -> None:
        loaded.append((type(instance).__name__, context.operation))

    remove = models.hook("after_load", None, seen)
    try:
        houses = await House.find(models, House.number < 2).sort(House.number).join(House.owner).fetch(House.tags).all()
        assert sorted(name for name, _ in loaded) == ["House", "House", "Owner", "Owner", "Tag", "Tag"]
        loaded.clear()
        assert _names(houses) == [(0, "Ann"), (1, "Bob")]
        first = await House.find(models, House.number == 0).fetch(House.owner).one()
        assert first.owner.value is not None
        assert sorted(name for name, _ in loaded) == ["House", "Owner"]
    finally:
        remove()


class Animal(bsonic.Model, collection="qr_animals"):
    number: Attr[int] = field(default=0)
    vet: Attr[Ref[Owner] | None] = field(default=None)


class Bird(Animal, entity="bird"):
    wings: Attr[int] = field(default=2)


async def test_a_path_through_a_subclass_loads_the_references_of_every_class_that_has_the_field(
    models: bsonic.Client,
) -> None:
    ann = await Owner.create(models, name="Ann")
    await Animal.create(models, number=0, vet=Ref(ann))
    await Bird.create(models, number=1, vet=Ref(ann))
    for query in (
        Animal.find(models).sort(Animal.number).join(Bird.vet, Owner.name == "Ann"),
        Animal.find(models).sort(Animal.number).fetch(Bird.vet),
    ):
        animals = await query.all()
        assert [type(animal) for animal in animals] == [Animal, Bird]
        assert [animal.vet.value if animal.vet is not None else None for animal in animals] == [ann, ann]


class DogVisit(Visit, entity="dog_visit"):
    pet: Attr[Ref[Dog]]  # pyrefly: ignore[bad-override]


async def test_a_subclass_that_declares_the_field_again_loads_only_its_own_references(models: bsonic.Client) -> None:
    rex = await Dog.create(models, name="Rex")
    tom = await Cat.create(models, name="Tom")
    await Visit.create(models, pet=Ref(Pet, tom.id))
    await DogVisit.create(models, pet=Ref(rex))
    visits = await Visit.find(models).fetch(DogVisit.pet).all()
    assert [type(visit) for visit in visits] == [Visit, DogVisit]
    assert visits[1].pet.value == rex
    with pytest.raises(bsonic.RefNotFetchedError):
        _ = visits[0].pet.value  # a reference to a Pet, which the Dog scope of DogVisit.pet does not read


class Lease(bsonic.Model, collection="qr_leases"):
    tenant: Attr[Ref[Owner]]

    @bsonic.stored
    def payer(self) -> Ref[Owner]:
        return self.tenant


class SubLease(Lease, entity="sub"):
    note: Attr[str] = field(default="")


async def test_a_stored_property_of_a_reference_is_joined(models: bsonic.Client) -> None:
    ann = await Owner.create(models, name="Ann")
    await Lease.create(models, tenant=Ref(ann))
    (lease,) = await Lease.find(models).join(Lease.payer, Owner.name == "Ann").all()
    assert lease.tenant.id == ann.id
    assert await Lease.find(models).join(Lease.payer, Owner.name == "Bo").count() == 0
    # Inherited, and reached through a subclass: the base's documents get theirs too.
    await SubLease.create(models, tenant=Ref(ann))
    leases = await Lease.find(models).fetch(SubLease.payer).all()
    assert [lease.payer.value for lease in leases] == [ann, ann]


class Day(bsonic.Model, collection="qr_days"):
    day: Attr[datetime] = bsonic.id_field()
    label: Attr[str] = field(default="")


class Price(bsonic.Model, collection="qr_prices"):
    amount: Attr[Decimal] = bsonic.id_field()


class Digest(bsonic.Model, collection="qr_digests"):
    value: Attr[bytes] = bsonic.id_field()


class Entry(bsonic.Model, collection="qr_entries"):
    number: Attr[int] = field(default=0)
    day: Attr[Ref[Day] | None] = field(default=None)
    price: Attr[Ref[Price] | None] = field(default=None)
    digests: Attr[list[Ref[Digest]]] = field(default_factory=list)


async def test_decimal_ids_of_another_exponent_load_the_document_they_match(models: bsonic.Client) -> None:
    # MongoDB compares Decimal128 values as numbers: Decimal("1.5") finds the document of 1.50, and
    # 0 that of -0, so the loaded references and batch_get() take them for the same id.
    price = await Price.create(models, amount=Decimal("1.50"))
    zero = await Price.create(models, amount=Decimal("-0"))
    entry = await Entry.create(models, number=1, price=Ref(Price, Decimal("1.5")))
    free = await Entry.create(models, number=2, price=Ref(Price, Decimal("0E+3")))
    await bsonic.fetch_refs([entry.price, free.price], client=models)
    assert entry.price is not None
    assert free.price is not None
    assert (entry.price.value, free.price.value) == (price, zero)
    query = Entry.find(models).sort(Entry.number)
    for read in (query.fetch(Entry.price), query.join(Entry.price), query.join(Entry.price, Price.amount >= 0)):
        assert [(found.price.value if found.price else None) for found in await read.all()] == [price, zero]
        first = await read.first()
        assert first is not None
        assert first.price is not None
        assert first.price.value == price
    prices = models.model(Price)
    assert await prices.batch_get([Decimal("1.500"), Decimal(0), Decimal(2)]) == [price, zero]
    hundred = await Price.create(models, amount=Decimal(100))  # stored as 100, read back as 1E+2 normalized
    assert await prices.batch_get([100, Decimal("100.0")]) == [hundred, hundred]
    top = await Price.create(models, amount=Decimal("10E+6111"))  # the largest exponent: kept, not 1E+6112
    assert await prices.batch_get([Decimal("10E+6111"), Decimal("100E+6110")]) == [top, top]
    # Ids are checked as given, before they are normalized.
    with pytest.raises(bsonic.ValidationError):
        await prices.batch_get([Decimal("1" * 39)])
    with pytest.raises(bsonic.ValidationError):
        await prices.batch_get([Decimal("1E+7000")])
    owner = await Owner.create(models, name="Ann")
    assert await models.model(Owner).batch_get([str(owner.id)]) == [owner]  # an ObjectId's text


async def test_fetch_loads_targets_whose_ids_are_stored_in_another_form(models: bsonic.Client) -> None:
    day = await Day.create(models, day=datetime(2026, 1, 2, tzinfo=UTC), label="d")
    price = await Price.create(models, amount=Decimal("1.50"))
    digest = await Digest.create(models, value=b"\x01\x02")
    entry = await Entry.create(
        models, number=1, day=Ref(day), price=Ref(price), digests=[Ref(digest), Ref(Digest, b"\x03")]
    )
    await bsonic.fetch_refs([entry.day, entry.price, *entry.digests])
    assert entry.day is not None
    assert entry.price is not None
    assert (entry.day.value, entry.price.value) == (day, price)
    assert [ref.value for ref in entry.digests] == [digest, None]
    paths = (Entry.day, Entry.price, Entry.digests)
    for query in (Entry.find(models).fetch(*paths), Entry.find(models).join(Entry.day).fetch(*paths)):
        (read,) = await query.all()
        assert read.day is not None
        assert read.price is not None
        assert (read.day.value, read.price.value) == (day, price)
        assert [ref.value for ref in read.digests] == [digest, None]


class Country(bsonic.Model, collection="qr_countries"):
    name: Attr[str] = field(default="")


class Region(bsonic.Model, collection="qr_regions"):
    name: Attr[str] = field(default="")
    country: Attr[Ref[Country] | None] = field(default=None)


class Shopper(bsonic.Model, collection="qr_shoppers"):
    name: Attr[str] = field(default="")
    region: Attr[Ref[Region] | None] = field(default=None)
    favourites: Attr[list[Ref[Region]]] = field(default_factory=list)


class Purchase(bsonic.Model, collection="qr_purchases"):
    number: Attr[int] = field(default=0)
    shopper: Attr[Ref[Shopper]]
    payer: Attr[Ref[Shopper] | None] = field(default=None)


async def _purchases(client: bsonic.Client) -> tuple[list[Shopper], list[Region], Country]:
    """Purchases 0-5 of shoppers Ann, Bob and Cy (Cy has no region), regions North and South of one country."""
    norway = await Country.create(client, name="Norway")
    regions = [
        await Region.create(client, name="North", country=Ref(norway)),
        await Region.create(client, name="South"),
    ]
    shoppers = [
        await Shopper.create(client, name="Ann", region=Ref(regions[0]), favourites=[Ref(regions[1])]),
        await Shopper.create(client, name="Bob", region=Ref(regions[1])),
        await Shopper.create(client, name="Cy"),
    ]
    await client.model(Purchase).batch_create(
        Purchase(number=number, shopper=Ref(shoppers[number % 3]), payer=Ref(shoppers[0]) if number == 4 else None)
        for number in range(6)
    )
    return shoppers, regions, norway


def _regions(purchases: list[Purchase]) -> list[str | None]:
    found: list[str | None] = []
    for purchase in purchases:
        shopper = purchase.shopper.value
        assert shopper is not None
        region = shopper.region.value if shopper.region is not None else None
        found.append(region.name if region is not None else None)
    return found


async def test_fetch_through_loads_references_of_references_level_by_level(models: bsonic.Client) -> None:
    await _purchases(models)
    query = Purchase.find(models).sort(Purchase.number)
    with bsonic.collect() as calls:
        purchases = await query.fetch(Purchase.shopper, Purchase.payer, through=(Shopper.region,)).all()
    # The purchases; the shoppers of both fields (one read); the regions of every shopper loaded (one read).
    assert _commands(calls) == ["find", "find", "find"]
    assert _regions(purchases) == ["North", "South", None, "North", "South", None]
    payer = purchases[4].payer
    assert payer is not None
    assert payer.value is purchases[0].shopper.value  # one instance of each shopper, across fields
    ann = purchases[0].shopper.value
    assert ann is not None
    assert ann.region is not None
    assert not ann.favourites[0].fetched  # only the paths named
    assert ann.region.value is not None
    assert ann.region.value.country is not None
    assert not ann.region.value.country.fetched
    # A third level: one more read, of the countries.
    with bsonic.collect() as calls:
        deep = await query.fetch(Purchase.shopper, through=(Shopper.region, Shopper.favourites, Region.country)).all()
    assert _commands(calls) == ["find", "find", "find", "find"]
    shopper = deep[0].shopper.value
    assert shopper is not None
    assert shopper.region is not None
    region = shopper.region.value
    assert region is not None
    assert region.country is not None
    assert region.country.value is not None
    assert region.country.value.name == "Norway"
    assert [favourite.value.name for favourite in shopper.favourites if favourite.value] == ["South"]
    # first() and one(): the first level in the aggregate, the next ones after it.
    with bsonic.collect() as calls:
        first = await query.fetch(Purchase.shopper, through=(Shopper.region,)).first()
        only = await query.filter(Purchase.number == 1).fetch(Purchase.shopper, through=(Shopper.region,)).one()
    assert _commands(calls) == ["aggregate", "find", "aggregate", "find"]
    assert first is not None
    assert only is not None
    assert _regions([first, only]) == ["North", "South"]
    # Batch by batch, and with join().
    with bsonic.collect() as calls:
        iterated = [
            purchase
            async for purchase in query.fetch(Purchase.shopper, through=(Shopper.region,)).batch_size(4).prefetch(0)
        ]
    assert _regions(iterated) == _regions(purchases)
    assert _commands(calls) == ["find", "find", "find", "getMore", "find", "find"]
    joined = (
        await query.join(Purchase.shopper, Shopper.name == "Bob")
        .fetch(Purchase.shopper, through=(Shopper.region,))
        .all()
    )
    assert _regions(joined) == ["South", "South"]


async def test_fetch_refs_through_loads_references_of_references(models: bsonic.Client) -> None:
    await _purchases(models)
    purchases = await Purchase.find(models).sort(Purchase.number).all()
    with bsonic.collect() as calls:
        found = await bsonic.fetch_refs(purchases, Purchase.shopper, through=(Shopper.region, Region.country))
    assert _commands(calls) == ["find", "find", "find"]
    assert sorted(shopper.name for shopper in found.values()) == ["Ann", "Bob", "Cy"]  # the first level's
    assert _regions(purchases) == ["North", "South", None, "North", "South", None]
    refs = [purchase.shopper for purchase in purchases[:2]]
    with bsonic.collect() as calls:
        await bsonic.fetch_refs(refs, through=[Shopper.region])
    assert _commands(calls) == ["find", "find"]
    assert _regions(purchases[:2]) == ["North", "South"]
