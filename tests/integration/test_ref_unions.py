"""References to one of several models (``Ref[Post] | Ref[Photo]``, ADR 0056) on a real server."""

from __future__ import annotations

from typing import Annotated, Any

import pydantic
import pytest

import bsonic
from bsonic import Attr, Ref, field


class Post(bsonic.Model, collection="ref_union_posts"):
    title: Attr[str] = field(default="")


class Photo(bsonic.Model, collection="ref_union_photos"):
    id: Attr[int] = bsonic.id_field()
    url: Attr[str] = field(default="")


class Comment(bsonic.Model, collection="ref_union_comments"):
    target: Attr[Ref[Post] | Ref[Photo]] = field(on_delete="cascade")
    seen: Attr[list[Ref[Post] | Ref[Photo]]] = field(default_factory=list, on_delete="pull")
    pinned: Attr[Ref[Post] | Ref[Photo] | None] = field(default=None, on_delete="nullify")


class Hold(bsonic.Model, collection="ref_union_holds"):
    on: Attr[Ref[Post] | Ref[Photo]] = field(on_delete="deny")


async def test_stored_read_compared_and_fetched(models: bsonic.Client) -> None:
    post = await Post.create(models, title="hello")
    photo = await Photo.create(models, id=1, url="u")
    first = await Comment.create(models, target=Ref(post), seen=[Ref(photo), Ref(post)], pinned=Ref(photo))
    await Comment.create(models, target=Ref(photo))
    stored = await models.collection("ref_union_comments").find_one({"_id": first.id})
    assert stored is not None
    assert list(stored["target"].items()) == [("model", "Post"), ("id", post.id)]
    assert stored["seen"] == [{"model": "Photo", "id": 1}, {"model": "Post", "id": post.id}]
    read = await models.model(Comment).get_or_raise(first.id)
    assert read == first
    assert await read.target.fetch() == post
    comments = models.model(Comment)
    assert await comments.find(Comment.target == Ref(post)).count() == 1
    assert await comments.find(Comment.target.is_in([Ref(photo), Ref(Post, post.id)])).count() == 2
    assert await comments.find(Comment.target.refers_to(Photo)).count() == 1
    assert await comments.find(Comment.seen.refers_to(Photo)).count() == 1
    assert await comments.find(Comment.seen.contains(Ref(photo))).count() == 1
    assert await comments.find(Comment.pinned == Ref(photo)).count() == 1
    loaded = await comments.find().sort(Comment.id).fetch(Comment.target, Comment.seen).all()
    assert [comment.target.value for comment in loaded] == [post, photo]
    assert [ref.value for ref in loaded[0].seen] == [photo, post]
    one = await comments.find(Comment.target.refers_to(Photo)).fetch(Comment.target).one()
    assert one.target.value == photo
    found = await bsonic.fetch_refs(loaded, Comment.seen)
    assert found == {Ref(photo): photo, Ref(post): post}
    updated = await comments.update(read, Comment.target.set(Ref(photo)), Comment.seen.pull(lambda ref: ref == post))
    assert (updated.target, updated.seen) == (Ref(photo), [Ref(photo)])
    assert await comments.find(Comment.target == Ref(photo)).count() == 2


async def test_delete_rules_follow_the_model_and_the_id(models: bsonic.Client, topology: str) -> None:
    if topology == "standalone":
        pytest.skip("delete rules run in a transaction")
    post = await Post.create(models, title="hello")
    photo = await Photo.create(models, id=1)
    other = await Photo.create(models, id=2)
    kept = await Comment.create(models, target=Ref(other), seen=[Ref(photo), Ref(other)], pinned=Ref(photo))
    await Comment.create(models, target=Ref(photo))
    await Comment.create(models, target=Ref(post), seen=[Ref(post)])
    await photo.delete()
    comments = models.model(Comment)
    assert await comments.find().count() == 2  # the comment on the photo, in cascade
    read = await comments.get_or_raise(kept.id)
    assert (read.seen, read.pinned) == ([Ref(other)], None)
    await Hold.create(models, on=Ref(post))
    with pytest.raises(bsonic.ReferencedError, match=r"Hold.on refers to it"):
        await post.delete()
    await other.delete()  # no Hold refers to a Photo
    assert await comments.find().count() == 1


class Article(bsonic.PydanticModel, collection="ref_union_articles"):
    title: str = ""


class Video(bsonic.PydanticModel, collection="ref_union_videos"):
    url: str = ""


class Reaction(bsonic.PydanticModel, collection="ref_union_reactions"):
    on: Ref[Article] | Ref[Video]


async def test_a_pydantic_union_of_references(models: bsonic.Client) -> None:
    video = await models.model(Video).create(Video(url="v"))
    reaction = await models.model(Reaction).create(
        Reaction.model_validate_json(f'{{"on": {{"model": "Video", "id": "{video.id}"}}}}')
    )
    read = await models.model(Reaction).get_or_raise(reaction.id)
    assert read.on == Ref(video)
    assert await read.on.fetch(models) == video
    assert read.model_dump(mode="json")["on"] == {"model": "Video", "id": str(video.id)}
    with pytest.raises(pydantic.ValidationError):
        Reaction.model_validate({"on": video.id})


class Pinned(pydantic.BaseModel):
    on: Annotated[Ref[Article] | Ref[Video], bsonic.RefUnion()]
    also: list[Annotated[Ref[Article] | Ref[Video], bsonic.RefUnion()]] = pydantic.Field(default_factory=list)


class Pinboard(bsonic.PydanticModel, collection="ref_union_pinboards"):
    name: str = ""
    pin: Pinned


async def test_a_union_marked_in_a_plain_pydantic_model_that_a_model_embeds(models: bsonic.Client) -> None:
    article = await models.model(Article).create(Article(title="a"))
    video = await models.model(Video).create(Video(url="v"))
    boards = models.model(Pinboard)
    await boards.create(Pinboard(name="a", pin=Pinned(on=Ref(video), also=[Ref(article), Ref(video)])))
    await boards.create(Pinboard(name="b", pin=Pinned(on=Ref(article))))
    stored = await models.collection("ref_union_pinboards").find_one({"name": "a"})
    assert stored is not None
    assert stored["pin"] == {
        "on": {"model": "Video", "id": video.id},
        "also": [
            {"model": "Article", "id": article.id},
            {"model": "Video", "id": video.id},
        ],
    }
    pin = bsonic.attr(Pinboard.pin)
    found = await boards.find(pin.on == Ref(article)).all()
    assert [board.name for board in found] == ["b"]
    joined = await boards.find().sort(bsonic.attr(Pinboard.name)).join(pin.on).join(pin.also).all()
    assert [board.pin.on.value for board in joined] == [video, article]
    assert [ref.value for ref in joined[0].pin.also] == [article, video]


class Animal(bsonic.Model, collection="ref_union_animals"):
    name: Attr[str] = field(default="")


class Dog(Animal, entity="dog"):
    pass


class Cat(Animal, entity="cat"):
    pass


class Sighting(bsonic.Model, collection="ref_union_sightings"):
    of: Attr[Ref[Dog] | Ref[Cat]] = field(on_delete="deny")
    seen: Attr[list[Ref[Dog] | Ref[Cat]]] = field(default_factory=list, on_delete="pull")


async def test_a_delete_through_the_base_applies_the_rules_of_every_member(
    models: bsonic.Client, topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("delete rules run in a transaction")
    dog = await Dog.create(models, name="Rex")
    cat = await Cat.create(models, name="Tom")
    await Sighting.create(models, of=Ref(dog), seen=[Ref(dog), Ref(cat)])
    animals = models.model(Animal)
    with pytest.raises(bsonic.ReferencedError, match=r"Sighting.of refers to it"):
        await animals.delete(dog.id)
    await animals.delete(cat.id)  # the base's delete of a Cat pulls it from the lists
    read = await models.model(Sighting).find().one()
    assert read.seen == [Ref(dog)]


# ---- join() and lookup() of a union (#387): one $lookup per member, by the model and the id --------


class Clip(bsonic.Model, collection="ref_union_clips"):
    """Ids of the same type as Photo's: a reference must match the model it names, not the id alone."""

    id: Attr[int] = bsonic.id_field()
    length: Attr[int] = field(default=0)


class Mark(bsonic.Document):
    on: Attr[Ref[Photo] | Ref[Clip]]
    also: Attr[list[Ref[Photo] | Ref[Clip]]] = field(default_factory=list)


class Board(bsonic.Model, collection="ref_union_boards"):
    name: Attr[str] = field(default="")
    first: Attr[Ref[Photo] | Ref[Clip] | None] = field(default=None)
    items: Attr[list[Ref[Photo] | Ref[Clip]]] = field(default_factory=list)
    marks: Attr[list[Mark]] = field(default_factory=list)


async def boards(models: bsonic.Client) -> tuple[Photo, Photo, Clip, Clip, list[Board]]:
    photo = await Photo.create(models, id=1, url="sun")
    other = await Photo.create(models, id=3, url="moon")
    clip = await Clip.create(models, id=1, length=30)  # the id of photo, another model
    long = await Clip.create(models, id=2, length=90)
    created = [
        await Board.create(models, name="a", first=Ref(photo), items=[Ref(long), Ref(photo)]),
        await Board.create(models, name="b", first=Ref(clip), items=[Ref(Clip, 3)]),  # Clip 3 does not exist
        await Board.create(
            models, name="c", marks=[Mark(on=Ref(clip), also=[Ref(other)]), Mark(on=Ref(Photo, 2), also=[Ref(long)])]
        ),
        await Board.create(models, name="d"),
    ]
    return photo, other, clip, long, created


async def test_a_join_of_a_union_loads_each_reference_from_the_model_it_names(models: bsonic.Client) -> None:
    photo, other, clip, long, _ = await boards(models)
    read = await Board.find(models).sort(Board.name).join(Board.first).join(Board.items).join(Board.marks.on).all()
    assert [board.first.value if board.first else None for board in read] == [photo, clip, None, None]
    assert [[ref.value for ref in board.items] for board in read] == [[long, photo], [None], [], []]
    assert [[mark.on.value for mark in board.marks] for board in read][2] == [clip, None]
    nested = await Board.find(models, Board.name == "c").join(Board.marks.also).one()
    assert [[ref.value for ref in mark.also] for mark in nested.marks] == [[other], [long]]
    # fetch() of a union: first() and one() read the targets with the same aggregate.
    fetched = await Board.find(models, Board.name == "a").fetch(Board.first, Board.items).first()
    assert fetched is not None
    assert (fetched.first.value if fetched.first else None, [ref.value for ref in fetched.items]) == (
        photo,
        [long, photo],
    )


async def test_the_conditions_of_a_join_of_a_union_are_on_the_model_they_name(models: bsonic.Client) -> None:
    photo, _, clip, long, _ = await boards(models)
    boards_ = models.model(Board)
    # Photo 1 and Clip 1 share their id: each condition matches the references to its own model only.
    by_photo = await boards_.find().sort(Board.name).join(Board.first, Photo.url == "sun").all()
    assert [(board.name, board.first.value if board.first else None) for board in by_photo] == [("a", photo)]
    by_clip = await boards_.find().join(Board.first, Clip.length == 30).all()
    assert [board.name for board in by_clip] == ["b"]
    assert await boards_.find().join(Board.first, Clip.length > 0).count() == 1
    long_clips = await boards_.find().join(Board.items, Clip.length > 60).all()
    assert [board.name for board in long_clips] == ["a"]
    assert [ref.value for ref in long_clips[0].items] == [long, photo]  # the other member loaded too
    assert await boards_.find().join(Board.marks.on, Clip.length == 30).ids() == [
        (await boards_.find(Board.name == "c").one()).id
    ]
    assert await boards_.find().join(Board.items, Photo.url == "moon").count() == 0
    assert await boards_.find().join(Board.marks.also, Photo.url == "moon").count() == 1
    assert clip.id == photo.id


async def test_an_aggregation_looks_up_a_union_by_the_model_and_the_id(models: bsonic.Client) -> None:
    await boards(models)
    rows = await (
        Board.aggregate(models)
        .sort(Board.name)
        .lookup(Board.first, into="first_found")
        .lookup(Board.items, into="items_found")
        .lookup(Board.marks.also, into="also_found")
        .all()
    )

    def found(row: dict[str, Any], key: str) -> list[dict[str, Any]]:
        return sorted(row[key], key=repr)

    # Photo 1 and Clip 1 share their id: each reference finds the document of the model it names.
    assert [row["first_found"] for row in rows] == [[{"_id": 1, "url": "sun"}], [{"_id": 1, "length": 30}], [], []]
    assert found(rows[0], "items_found") == sorted([{"_id": 2, "length": 90}, {"_id": 1, "url": "sun"}], key=repr)
    assert rows[1]["items_found"] == []  # Clip 3 does not exist
    assert found(rows[2], "also_found") == sorted([{"_id": 3, "url": "moon"}, {"_id": 2, "length": 90}], key=repr)
    assert [sorted(row) for row in rows][3] == sorted(
        ["_id", "name", "first", "items", "marks", "first_found", "items_found", "also_found"]
    )


async def test_an_aggregation_looks_up_a_union_into_the_field_of_the_references(models: bsonic.Client) -> None:
    photo, _, clip, long, _ = await boards(models)
    rows = await (
        Board.aggregate(models)
        .sort(Board.name)
        .lookup(Board.first, into="first")
        .lookup(Board.items, into="items")
        .lookup(Board.marks.on, into="marks")
        .all()
    )
    assert [row["first"] for row in rows] == [[{"_id": 1, "url": "sun"}], [{"_id": 1, "length": 30}], [], []]
    assert sorted(rows[0]["items"], key=repr) == sorted([{"_id": 2, "length": 90}, {"_id": 1, "url": "sun"}], key=repr)
    assert rows[2]["marks"] == [{"_id": 1, "length": 30}]  # Photo 2 does not exist
    assert all("__bsonic_lookup" not in row for row in rows)
    assert (photo.id, clip.id, long.id) == (1, 1, 2)


async def test_a_union_of_polymorphic_subclasses_is_joined_by_entity(models: bsonic.Client) -> None:
    dog = await Dog.create(models, name="Rex")
    cat = await Cat.create(models, name="Tom")
    await Sighting.create(models, of=Ref(dog), seen=[Ref(cat), Ref(dog)])
    await Sighting.create(models, of=Ref(cat))
    sightings = await Sighting.find(models).join(Sighting.of, Cat.name == "Tom").join(Sighting.seen).all()
    assert [(sighting.of.value, sighting.seen) for sighting in sightings] == [(cat, [])]
    (both,) = await Sighting.find(models).join(Sighting.seen).join(Sighting.of, Dog.name == "Rex").all()
    assert [ref.value for ref in both.seen] == [cat, dog]
