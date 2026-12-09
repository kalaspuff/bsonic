"""Text search, text scores and geospatial conditions on a real server: what they find, and in which order (#146)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import bsonic
from bsonic import Attr, expr, field, geo

CENTER = geo.Point(10.75, 59.91)
# About 557 m, 2.8 km and 45 km east of the center.
NEAR = geo.Point(10.76, 59.91)
FURTHER = geo.Point(10.80, 59.91)
FAR = geo.Point(11.5, 60.0)
AREA = geo.Polygon([(10.74, 59.90), (10.77, 59.90), (10.77, 59.92), (10.74, 59.92), (10.74, 59.90)])


class Cafe(bsonic.Model, collection="cafes"):
    name: Attr[str]
    about: Attr[str] = field(default="")
    location: Attr[geo.Point]
    rating: Attr[float] = field(default=0.0)
    tags: Attr[list[str]] = field(default_factory=list)

    search = bsonic.Index(bsonic.text("name"), bsonic.text("about"), weights={"name": 5})
    nearby = bsonic.Index(bsonic.geosphere("location"))


class Hit(bsonic.Document):
    name: Attr[str]
    score: Attr[float]


async def cafes(models: bsonic.Client) -> None:
    await models.ensure_indexes(Cafe)
    await Cafe.create(models, name="Bean there", about="coffee and cake", location=CENTER, rating=4)
    await Cafe.create(models, name="Tea house", about="tea, and coffee for guests", location=NEAR, rating=3)
    await Cafe.create(models, name="Coffee lab", about="coffee, coffee and more coffee", location=FURTHER, rating=5)
    await Cafe.create(models, name="Café crème", about="croissants", location=FAR, rating=2)


def names(found: list[Cafe]) -> list[str]:
    return [cafe.name for cafe in found]


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_text_search_finds_the_matches_best_first(models: bsonic.Client) -> None:
    await cafes(models)
    found = await Cafe.find(models, bsonic.text_search("coffee")).sort(bsonic.text_score()).all()
    assert names(found)[0] == "Coffee lab"  # in its name, weighted 5
    assert set(names(found)) == {"Coffee lab", "Bean there", "Tea house"}
    assert names(await Cafe.find(models, bsonic.text_search("coffee -tea")).sort(Cafe.name).all()) == [
        "Bean there",
        "Coffee lab",
    ]
    assert await Cafe.find(models, bsonic.text_search('"more coffee"')).count() == 1
    # Diacritics: insensitive by default.
    assert names(await Cafe.find(models, bsonic.text_search("creme")).all()) == ["Café crème"]
    assert await Cafe.find(models, bsonic.text_search("creme", diacritic_sensitive=True)).count() == 0
    assert await Cafe.find(models, bsonic.text_search("COFFEE", case_sensitive=True)).count() == 0
    # Stemming follows the language: "cakes" finds "cake" in English, not without a language.
    assert await Cafe.find(models, bsonic.text_search("cakes", language="english")).count() == 1
    assert await Cafe.find(models, bsonic.text_search("cakes", language="none")).count() == 0
    # A search that looks like an operator is text.
    assert await Cafe.find(models, bsonic.text_search('{"$gt": ""}')).count() == 0


class Rated(bsonic.Model, collection="rated"):
    name: Attr[str]
    rating: Attr[float] = field(default=0.0)

    search = bsonic.Index(bsonic.text("name"))
    by_rating = bsonic.Index("rating")


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_text_search_under_or_needs_an_index_for_each_other_condition(models: bsonic.Client) -> None:
    await cafes(models)
    # no index answers the rating of cafes: MongoDB finds no plan for the query (NoQueryExecutionPlans)
    with pytest.raises(bsonic.CommandError) as refused:
        await Cafe.find(models, bsonic.text_search("croissants") | (Cafe.rating == 5)).all()
    assert refused.value.code == 291
    # the _id index answers a condition of the id
    (lab,) = await Cafe.find(models, Cafe.rating == 5).all()
    either = bsonic.text_search("croissants") | (Cafe.id == lab.id)
    assert names(await Cafe.find(models, either).sort(Cafe.name).all()) == ["Café crème", "Coffee lab"]

    await models.ensure_indexes(Rated)
    await Rated.create(models, name="Café crème", rating=2)
    await Rated.create(models, name="Coffee lab", rating=5)
    await Rated.create(models, name="Tea house", rating=3)
    either = bsonic.text_search("crème") | (Rated.rating == 5)
    found = await Rated.find(models, either).sort(Rated.name).all()
    assert [rated.name for rated in found] == ["Café crème", "Coffee lab"]
    assert await Rated.find(models, either).count() == 2
    by_score = Rated.find(models, either).sort(bsonic.text_score())
    if await models.server_version() < (8, 0):
        with pytest.raises(bsonic.CommandError) as refused:  # 7.0 has no score to sort the $or by
            await by_score.all()
        assert refused.value.code == 40218
    else:
        best = await by_score.first()
        assert best is not None
        assert best.name == "Café crème"

    # no index answers a comparison of two fields, whatever the indexes: bsonic refuses it as it is built
    raw = {"$or": [{"$text": {"$search": "crème"}}, {"$expr": {"$gt": ["$rating", "$name"]}}]}
    with pytest.raises(bsonic.CommandError) as refused:
        await Rated.find(models, bsonic.raw_filter(raw)).all()
    assert refused.value.code == 291
    with pytest.raises(TypeError, match=r"under \| only where an index answers each other condition"):
        Rated.find(models, bsonic.text_search("crème") | (Rated.rating * 2 > 9))


class Opened(bsonic.Model, collection="opened"):
    name: Attr[str]
    rating: Attr[float] = field(default=0.0)
    opened: Attr[datetime] = field(default=datetime(2026, 1, 1, tzinfo=UTC))

    search = bsonic.Index(bsonic.text("name"))
    by_rating = bsonic.Index("rating")
    by_opened = bsonic.Index("opened")


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_text_search_under_or_is_refused_beside_negations_that_no_index_answers(models: bsonic.Client) -> None:
    await models.ensure_indexes(Opened)
    await Opened.create(models, name="cake", rating=5)
    search = bsonic.text_search("cake")
    for other in (
        Opened.opened != expr.now(),
        ~(Opened.opened > expr.now()),
        ~((Opened.rating == 5) | (Opened.rating == 6)),
    ):
        # MongoDB finds no plan for them whatever the indexes: bsonic refuses them as they are built
        raw = {"$or": [{"$text": {"$search": "cake"}}, other.to_filter()]}
        with pytest.raises(bsonic.CommandError) as refused:
            await Opened.find(models, bsonic.raw_filter(raw)).all()
        assert refused.value.code == 291
        with pytest.raises(TypeError, match=r"under \| only where an index answers each other condition"):
            Opened.find(models, search | other)
    # The index of rating answers the & of a condition on it and of the negation of several.
    either = search | ((Opened.rating > 1) & ~((Opened.rating == 5) | (Opened.rating == 6)))
    assert await Opened.find(models, either).count() == 1
    assert await Opened.find(models, search | ~(Opened.rating == 6)).count() == 1


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_text_scores_sort_and_project_in_aggregations(models: bsonic.Client) -> None:
    await cafes(models)
    hits = await (
        models.model(Cafe)
        .aggregate()
        .match(bsonic.text_search("coffee"), Cafe.rating >= 4)
        .sort(bsonic.text_score())
        .project(Hit, score=bsonic.text_score())
        .all()
    )
    assert [hit.name for hit in hits] == ["Coffee lab", "Bean there"]
    assert hits[0].score > hits[1].score > 0


class Best(bsonic.Document):
    name: Attr[str] = field(stored_name="_id")
    best: Attr[float]


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_the_text_score_stays_until_a_group(models: bsonic.Client) -> None:
    await cafes(models)
    searched = models.model(Cafe).aggregate().match(bsonic.text_search("coffee"))
    hits = await (
        searched.lookup(Cafe, local=Cafe.name, foreign=Cafe.name, into="same")
        .unwind(Cafe.tags, preserve_empty=True)
        .project(Hit, score=bsonic.text_score())
        .sort(bsonic.text_score())
        .all()
    )
    assert [hit.name for hit in hits] == ["Coffee lab", "Bean there", "Tea house"]
    assert all(hit.score > 0 for hit in hits)
    # a field the score was projected into before group() goes through it
    best = await (
        searched.project(Hit, score=bsonic.text_score()).group(Hit.name, best=bsonic.max(Hit.score)).into(Best).all()
    )
    assert {found.name for found in best} == {"Coffee lab", "Bean there", "Tea house"}
    assert all(found.best > 0 for found in best)

    # after $group, MongoDB sorts by no score and projects none, so bsonic refuses them as they are built
    score = {"$meta": "textScore"}
    after = [{"$group": {"_id": "$name"}}, {"$sort": {"s": score, "_id": 1}}, {"$project": {"s": score}}]
    grouped = searched.stage(bsonic.raw_pipeline(after))
    assert await grouped.all() == [{"_id": "Bean there"}, {"_id": "Coffee lab"}, {"_id": "Tea house"}]
    with pytest.raises(TypeError, match=r"which group\(\) leaves out of the documents it makes"):
        searched.group(Cafe.name).sort(bsonic.text_score())


@pytest.mark.server("the in-memory MongoDB refuses $text")
async def test_updates_and_deletes_take_a_text_search(models: bsonic.Client) -> None:
    await cafes(models)
    result = await Cafe.find(models, bsonic.text_search("tea")).update(Cafe.rating.set(1.0))
    assert result.modified_count == 1
    assert await Cafe.find(models, bsonic.text_search("croissants")).delete() == 1


@pytest.mark.server("the in-memory MongoDB refuses $near, which orders every command's reads by distance")
async def test_near_finds_the_nearest_first_within_its_distances(models: bsonic.Client) -> None:
    await cafes(models)
    assert names(await Cafe.find(models, Cafe.location.near(CENTER)).all()) == [
        "Bean there",
        "Tea house",
        "Coffee lab",
        "Café crème",
    ]
    assert names(await Cafe.find(models, Cafe.location.near(CENTER, max_distance=3000)).all()) == [
        "Bean there",
        "Tea house",
        "Coffee lab",
    ]
    within = Cafe.location.near(CENTER, min_distance=100, max_distance=3000)
    assert names(await Cafe.find(models, within, Cafe.rating >= 4).all()) == ["Coffee lab"]
    assert names(await Cafe.find(models, Cafe.location.near(FAR)).limit(1).all()) == ["Café crème"]
    assert await Cafe.find(models, Cafe.location.near(CENTER, max_distance=1000)).delete() == 2


async def test_within_and_intersects_find_the_geometries_in_an_area(models: bsonic.Client) -> None:
    await cafes(models)
    assert names(await Cafe.find(models, Cafe.location.within(AREA)).sort(Cafe.name).all()) == [
        "Bean there",
        "Tea house",
    ]
    assert names(await Cafe.find(models, ~Cafe.location.within(AREA)).sort(Cafe.name).all()) == [
        "Café crème",
        "Coffee lab",
    ]
    assert await Cafe.find(models, Cafe.location.within(geo.MultiPolygon([AREA]))).count() == 2
    assert await Cafe.find(models, Cafe.location.intersects(AREA)).count() == 2
    assert await Cafe.find(models, Cafe.location.within_distance(CENTER, 3000)).count() == 3
    assert await Cafe.find(models, Cafe.location.within_distance(CENTER, 500)).count() == 1
    either = Cafe.location.within_distance(FAR, 10) | (Cafe.rating == 5)
    assert names(await Cafe.find(models, either).sort(Cafe.name).all()) == ["Café crème", "Coffee lab"]


async def test_the_in_memory_mongodb_refuses_what_it_cannot_answer_exactly(models: bsonic.Client, backend: str) -> None:
    if backend != "memory":
        pytest.skip("what the in-memory MongoDB refuses")
    await cafes(models)
    with pytest.raises(bsonic.UnsupportedFeatureError, match=r"\$near"):
        await Cafe.find(models, Cafe.location.near(CENTER)).all()
    corner = geo.Polygon([(10.75, 59.91), (10.8, 59.0), (10.8, 60.0), (10.75, 59.91)])  # Bean there is a vertex
    with pytest.raises(bsonic.UnsupportedFeatureError, match="boundary"):
        await Cafe.find(models, Cafe.location.within(corner)).all()


class Zone(bsonic.Model, collection="zones"):
    name: Attr[str]
    area: Attr[geo.Polygon]

    shapes = bsonic.Index(bsonic.geosphere("area"))


@pytest.mark.server("the in-memory MongoDB refuses $near")
async def test_near_and_within_distance_differ_on_shapes(models: bsonic.Client) -> None:
    # About 110 m square around the center: near() finds a shape that comes within the distance,
    # within_distance() only one that lies inside the circle, so the guides send counts of shapes to $geoNear.
    await models.ensure_indexes(Zone)
    square = geo.Polygon(
        [(10.749, 59.9095), (10.751, 59.9095), (10.751, 59.9105), (10.749, 59.9105), (10.749, 59.9095)]
    )
    await Zone.create(models, name="square", area=square)
    assert [zone.name for zone in await Zone.find(models, Zone.area.near(CENTER, max_distance=20)).all()] == ["square"]
    assert await Zone.find(models, Zone.area.within_distance(CENTER, 20)).count() == 0
    assert await Zone.find(models, Zone.area.within_distance(CENTER, 1000)).count() == 1
    geo_near = {"near": CENTER.to_geojson(), "key": "area", "distanceField": "distance", "maxDistance": 20}
    counted = models.model(Zone).aggregate().stage(bsonic.raw_pipeline([{"$geoNear": geo_near}, {"$count": "n"}]))
    assert await counted.all() == [{"n": 1}]


class Stop(bsonic.Model, collection="stops"):
    name: Attr[str]
    location: Attr[geo.Point | None] = field(default=None)

    nearby = bsonic.Index(bsonic.geosphere("location"))


@pytest.mark.server("the in-memory MongoDB refuses $near")
async def test_beyond_a_distance_needs_the_field_as_near_does(models: bsonic.Client) -> None:
    # near(min_distance=) never finds a document without the field; ~within_distance() alone does.
    await models.ensure_indexes(Stop)
    await Stop.create(models, name="here", location=CENTER)
    await Stop.create(models, name="further", location=FURTHER)
    await Stop.create(models, name="nowhere")
    beyond = [stop.name for stop in await Stop.find(models, Stop.location.near(CENTER, min_distance=1000)).all()]
    assert beyond == ["further"]
    outside = ~Stop.location.within_distance(CENTER, 1000)
    assert {stop.name for stop in await Stop.find(models, outside).all()} == {"further", "nowhere"}
    assert [stop.name for stop in await Stop.find(models, (Stop.location != None) & outside).all()] == beyond  # noqa: E711


async def test_polygons_mongodb_refuses_fail_alike_on_every_backend(models: bsonic.Client) -> None:
    # S2 refuses a ring that crosses itself or has a vertex twice; repeats of a vertex in a row count once.
    await cafes(models)
    bowtie = geo.Polygon([(10.0, 59.0), (11.0, 60.0), (11.0, 59.0), (10.0, 60.0), (10.0, 59.0)])
    with pytest.raises(bsonic.CommandError, match="Edges 0 and 2 cross") as refused:
        await Cafe.find(models, Cafe.location.within(bowtie)).all()
    assert refused.value.code == 2
    twice = geo.Polygon(
        [(10.0, 59.0), (11.0, 59.0), (10.8, 59.5), (11.0, 60.0), (10.0, 60.0), (10.8, 59.5), (10.0, 59.0)]
    )
    with pytest.raises(bsonic.CommandError, match="Duplicate vertices: 2 and 5"):
        await Cafe.find(models, Cafe.location.within(twice)).count()
    repeated = geo.Polygon(
        [(10.74, 59.90), (10.77, 59.90), (10.77, 59.90), (10.77, 59.92), (10.74, 59.92), (10.74, 59.90)]
    )
    assert names(await Cafe.find(models, Cafe.location.within(repeated)).sort(Cafe.name).all()) == [
        "Bean there",
        "Tea house",
    ]
