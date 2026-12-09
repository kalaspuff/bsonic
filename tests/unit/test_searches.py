"""Text search, text scores and geo conditions in queries and aggregations: what is refused before I/O (#146)."""

from __future__ import annotations

import re

import pytest

import bsonic
from bsonic import Attr, F, field, geo
from bsonic.testing import memory_client

CENTER = geo.Point(10.75, 59.91)


class Owner(bsonic.Model, collection="search_owners"):
    name: Attr[str]
    home: Attr[geo.Point | None] = field(default=None)


class Cafe(bsonic.Model, collection="search_cafes"):
    name: Attr[str]
    location: Attr[geo.Point]
    rating: Attr[float] = field(default=0.0)
    owner: Attr[bsonic.Ref[Owner] | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)

    search = bsonic.Index(bsonic.text("name"))
    nearby = bsonic.Index(bsonic.geosphere("location"))
    by_rating = bsonic.Index("rating")


class Hit(bsonic.Document):
    name: Attr[str]
    score: Attr[float]


class Wrong(bsonic.Document):
    name: Attr[str]
    score: Attr[str]


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client("mongodb://localhost:1/app")


def test_a_query_sorts_by_the_text_score(client: bsonic.Client) -> None:
    query = Cafe.find(client, bsonic.text_search("flat white")).sort(bsonic.text_score(), Cafe.rating.desc())
    assert query._filter() == {"$text": {"$search": "flat white"}}
    assert query._sort_document() == {"_textScore": {"$meta": "textScore"}, "rating": -1}


def test_a_query_refuses_what_mongodb_refuses_with_searches(client: bsonic.Client) -> None:
    text = bsonic.text_search("coffee")
    with pytest.raises(TypeError, match=re.escape("a query has one bsonic.text_search()")):
        Cafe.find(client, text).filter(bsonic.text_search("tea"))
    with pytest.raises(TypeError, match=re.escape("no text_search() and near() in one query")):
        Cafe.find(client, text).filter(Cafe.location.near(CENTER))
    with pytest.raises(TypeError, match=re.escape("a query has one near()")):
        Cafe.find(client, Cafe.location.near(CENTER)).filter(Cafe.location.near(CENTER, max_distance=5))
    with pytest.raises(TypeError, match=re.escape("no hint() in a query with bsonic.text_search()")):
        Cafe.find(client, text).hint(Cafe.by_rating)
    with pytest.raises(TypeError, match=re.escape("no hint() in a query with bsonic.text_search()")):
        Cafe.find(client).hint(Cafe.by_rating).filter(text)
    with pytest.raises(TypeError, match=re.escape("sort(bsonic.text_score()) orders by the score of a text search")):
        Cafe.find(client, Cafe.rating > 1).sort(bsonic.text_score())._sort_document()
    with pytest.raises(TypeError, match=re.escape("an order by bsonic.text_score() takes limit() and skip()")):
        Cafe.find(client, text).sort(bsonic.text_score()).page_size(10)._check_pages()
    with pytest.raises(TypeError, match=re.escape("join() reads through an aggregation, where MongoDB refuses near()")):
        Cafe.find(client, Cafe.location.near(CENTER)).join(Cafe.owner, Owner.name == "Ann")
    with pytest.raises(TypeError, match=re.escape("join() reads through an aggregation, where MongoDB refuses near()")):
        Cafe.find(client).join(Cafe.owner, Owner.name == "Ann").filter(Cafe.location.near(CENTER))
    # In the conditions of the join itself, which go in an $elemMatch of the looked-up documents.
    for condition in (
        bsonic.text_search("ann"),
        Owner.home.near(CENTER),
        Owner.home.near(CENTER) | (Owner.name == "x"),
    ):
        with pytest.raises(TypeError, match=re.escape("takes no bsonic.text_search() or near() in the conditions")):
            Cafe.find(client).join(Cafe.owner, condition)
    joined = Cafe.find(client).join(Cafe.owner, Owner.home.within_distance(CENTER, 1000))
    assert joined._joins


def test_searches_are_counted_inside_other_conditions_and_across_filters(client: bsonic.Client) -> None:
    text = bsonic.text_search("coffee")
    nested = (Cafe.rating > 1) & ((Cafe.name == "a") & text)
    query = Cafe.find(client, nested)
    assert "$text" in str(query._filter())
    with pytest.raises(TypeError, match=re.escape("a query has one bsonic.text_search()")):
        query.filter((Cafe.rating < 5) & bsonic.text_search("tea"))
    with pytest.raises(TypeError, match=re.escape("no text_search() and near() in one query")):
        query.filter(Cafe.tags.contains("x"), (Cafe.rating < 5) & Cafe.location.near(CENTER))
    with pytest.raises(TypeError, match=re.escape("a query has one bsonic.text_search()")):
        Cafe.find(client, text, (Cafe.rating < 5) & bsonic.text_search("tea"))
    with pytest.raises(TypeError, match=re.escape("join() reads through an aggregation, where MongoDB refuses near()")):
        Cafe.find(client, Cafe.rating > 1).filter((Cafe.rating < 5) & Cafe.location.near(CENTER)).join(Cafe.owner)


def test_pages_refuse_the_order_of_near(client: bsonic.Client) -> None:
    query = Cafe.find(client, Cafe.location.near(CENTER, max_distance=500)).page_size(2)
    message = "pages follow the order of fields, and near() orders by distance"
    with pytest.raises(TypeError, match=re.escape(message)):
        query._check_pages()
    with pytest.raises(TypeError, match=re.escape(message)):
        query.after("anything")._filter()
    # A sort of fields replaces near()'s order (as MongoDB's does), and pages follow it.
    assert query.sort(Cafe.rating.desc())._check_pages()[0][0] == "rating"


async def test_count_refuses_near_and_counts_within_distance() -> None:
    async with memory_client() as client:
        with pytest.raises(
            TypeError, match=re.escape("on a field of points, count the same documents with within_distance(")
        ):
            await Cafe.find(client, Cafe.location.near(CENTER, max_distance=100)).count()


def test_a_fetch_of_a_near_query_reads_apart(client: bsonic.Client) -> None:
    query = Cafe.find(client, Cafe.location.near(CENTER)).fetch(Cafe.owner)
    assert query._one_read() is query  # find, then the owners: $near is refused in the aggregate's $match


def test_an_aggregation_starts_with_its_text_search_and_projects_the_score(client: bsonic.Client) -> None:
    aggregation = (
        Cafe.aggregate(client)
        .match(bsonic.text_search("coffee"))
        .sort(bsonic.text_score())
        .project(Hit, score=bsonic.text_score())
    )
    assert aggregation.to_pipeline() == [
        {"$match": {"$text": {"$search": "coffee"}}},
        {"$sort": {"_textScore": {"$meta": "textScore"}}},
        {"$project": {"_id": 0, "name": 1, "score": {"$meta": "textScore"}}},
    ]


def test_an_aggregation_refuses_what_mongodb_refuses_with_searches(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match=re.escape("match(bsonic.text_search(...)) is the first stage")):
        Cafe.aggregate(client).match(Cafe.rating > 1).match(bsonic.text_search("coffee"))
    with pytest.raises(TypeError, match=re.escape("refuses near() in an aggregation's $match")):
        Cafe.aggregate(client).match(Cafe.location.near(CENTER))
    with pytest.raises(TypeError, match=re.escape("reads the score of a text search")):
        Cafe.aggregate(client).sort(bsonic.text_score())
    with pytest.raises(TypeError, match=re.escape("reads the score of a text search")):
        Cafe.aggregate(client).match(Cafe.rating > 1).project(Hit, score=bsonic.text_score())
    with pytest.raises(TypeError, match=re.escape("the text score is a float, and Wrong.score is str")):
        Cafe.aggregate(client).match(bsonic.text_search("x")).project(Wrong, score=bsonic.text_score())
    with pytest.raises(TypeError, match=re.escape("no hint() in a pipeline with bsonic.text_search()")):
        Cafe.aggregate(client).match(bsonic.text_search("x")).hint(Cafe.by_rating)
    with pytest.raises(TypeError, match=re.escape("no hint() in a pipeline with bsonic.text_search()")):
        Cafe.aggregate(client).hint(Cafe.by_rating).match(bsonic.text_search("x"))


class Rated(bsonic.Document):
    rating: Attr[float] = field(stored_name="_id")
    n: Attr[int]


def test_an_aggregation_refuses_the_text_score_after_group(client: bsonic.Client) -> None:
    # $group makes new documents, without the text score: MongoDB sorts by nothing and projects no score
    searched = Cafe.aggregate(client).match(bsonic.text_search("coffee"))
    grouped = searched.group(Cafe.rating, n=bsonic.count())
    message = "reads the score of a text search, which group() leaves out of the documents it makes"
    for later in (grouped, grouped.match(F("n") > 1), grouped.sort(F("n")).limit(3), grouped.into(Rated)):
        with pytest.raises(TypeError, match=re.escape(f"sort(bsonic.text_score()) {message}")):
            later.sort(bsonic.text_score())
        with pytest.raises(TypeError, match=re.escape(f"project(Hit, score=bsonic.text_score()) {message}")):
            later.project(Hit, score=bsonic.text_score())
    # what group() takes of the score is a field that a stage before it projected
    best = searched.project(Hit, score=bsonic.text_score()).group(Hit.name, best=bsonic.max(Hit.score))
    assert best.to_pipeline()[-1] == {"$group": {"_id": "$name", "best": {"$max": "$score"}}}


def test_the_other_stages_keep_the_text_score(client: bsonic.Client) -> None:
    # MongoDB 7.0-9.0 keep it through $match, $sort, $skip, $limit, $project, $unwind, $lookup and $set
    kept = (
        Cafe.aggregate(client)
        .match(bsonic.text_search("coffee"))
        .match(Cafe.rating > 1)
        .sort(Cafe.rating)
        .skip(1)
        .limit(10)
        .lookup(Cafe.owner, into="owners")
        .unwind(Cafe.tags, preserve_empty=True)
        .into(Cafe)
        .sort(bsonic.text_score())
        .project(Hit, score=bsonic.text_score())
        .sort(bsonic.text_score())
    )
    assert kept.to_pipeline()[-1] == {"$sort": {"_textScore": {"$meta": "textScore"}}}


def test_updates_and_deletes_take_searches(client: bsonic.Client) -> None:
    # MongoDB takes $text and $near in the filters of updates and deletes.
    query = Cafe.find(client, Cafe.location.near(CENTER, max_distance=10))
    query._check_write("delete")
    Cafe.find(client, bsonic.text_search("closed"))._check_write("update")
