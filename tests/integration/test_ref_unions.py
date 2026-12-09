"""References to one of several models (``Ref[Post] | Ref[Photo]``, ADR 0056) on a real server."""

from __future__ import annotations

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
