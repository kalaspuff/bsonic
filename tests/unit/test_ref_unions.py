"""References to one of several models (``Ref[Post] | Ref[Photo]``, ADR 0056): storage, checks and refusals."""

from __future__ import annotations

import collections
import itertools
import json
import sys
import types
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from typing import Annotated

import pydantic
import pytest

import bsonic
from bsonic import Attr, ObjectId, Ref, ValidationError, field
from bsonic.expressions import _plain, compile_filter, compile_update
from bsonic.testing import memory_client


class Post(bsonic.Model, collection="union_posts"):
    title: Attr[str] = field(default="")


class Photo(bsonic.Model, collection="union_photos"):
    id: Attr[int] = bsonic.id_field()
    url: Attr[str] = field(default="")


class Animal(bsonic.Model, collection="union_animals"):
    name: Attr[str] = field(default="")


class Dog(Animal, entity="dog"):
    pass


class Comment(bsonic.Model, collection="union_comments"):
    target: Attr[Ref[Post] | Ref[Photo]]
    seen: Attr[list[Ref[Post] | Ref[Photo]]] = field(default_factory=list)
    pinned: Attr[Ref[Post] | Ref[Photo] | None] = field(default=None)


class Sighting(bsonic.Model, collection="union_sightings"):
    of: Attr[Ref[Dog] | Ref[Post]]


@pytest.fixture
async def client() -> AsyncIterator[bsonic.Client]:
    async with memory_client() as made:
        yield made


def test_stored_as_the_models_name_and_the_id() -> None:
    post = Post()
    # At run time a field also takes an instance and the stored form; type checkers take a Ref.
    comment = Comment(target=post, seen=[Ref(Photo, 7), Ref(post)], pinned={"model": "Photo", "id": 8})  # type: ignore[arg-type]
    stored = comment.to_document()
    assert list(stored["target"].items()) == [("model", "Post"), ("id", post.id)]
    assert stored["seen"] == [{"model": "Photo", "id": 7}, {"model": "Post", "id": post.id}]
    assert stored["pinned"] == {"model": "Photo", "id": 8}
    read = Comment.from_document(stored)
    assert read.target == Ref(post)
    assert type(read.target) is Ref
    assert read.target.model is Post
    assert read.seen == [Ref(Photo, 7), Ref(post)]
    assert read.pinned == Ref(Photo, 8)
    assert read == comment


def test_the_name_of_a_polymorphic_subclass_is_its_entity() -> None:
    dog = Dog(name="Rex")
    stored = Sighting(of=Ref(dog)).to_document()
    assert stored["of"] == {"model": "dog", "id": dog.id}
    assert Sighting.from_document(stored).of == Ref(dog)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (ObjectId(), r"an id alone does not say which model it is of"),
        (3, r"an id alone does not say which model it is of"),
        ({"model": "Video", "id": 1}, r"the model is one of 'Post', 'Photo', got str"),
        ({"model": "Photo"}, r"got a document of other keys"),
        ({"model": "Photo", "id": 1, "x": 2}, r"got a document of other keys"),
        ({"model": "Photo", "id": "seven"}, r"Ref\[Photo\]"),
        (Ref(Animal, ObjectId()), r"expected Ref\[Post\] \| Ref\[Photo\], got a reference to Animal"),
        (Animal(), r"expected Ref\[Post\] \| Ref\[Photo\] \(an instance of Post or Photo\), got"),
    ],
)
def test_what_a_field_refuses(value: object, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Comment(target=value)  # type: ignore[arg-type]


def test_the_stored_form_must_be_exact() -> None:
    post_id = ObjectId()
    for stored, message in [
        ({"id": post_id, "model": "Post"}, r"in that order, got a document of two other keys, or of these in another"),
        ({"model": "Post"}, r"stored as \{\"model\": name, \"id\": id\}, got a document of other keys"),
        ({"model": "Video", "id": post_id}, r"a reference to a model that Ref\[Post\] \| Ref\[Photo\] does not"),
        ({"model": 1, "id": post_id}, r"names its model with a string, got int"),
        ({"model": "Photo", "id": "x"}, r"target"),
        (post_id, r"target"),
    ]:
        with pytest.raises(bsonic.DocumentDecodeError, match=message):
            Comment.from_document({"_id": ObjectId(), "target": stored})


def test_conditions_compare_the_model_and_the_id() -> None:
    post = Post()
    assert _plain(compile_filter(Comment.target == Ref(post), Comment)) == {
        "target": {"$eq": {"model": "Post", "id": post.id}}
    }
    assert _plain(compile_filter(Comment.target.is_in([Ref(Photo, 1), Ref(post)]), Comment)) == {
        "target": {"$in": [{"model": "Photo", "id": 1}, {"model": "Post", "id": post.id}]}
    }
    assert _plain(compile_filter(Comment.seen.contains(Ref(Photo, 2)), Comment)) == {
        "seen": {"$eq": {"model": "Photo", "id": 2}}
    }
    assert _plain(compile_filter(Comment.target.refers_to(Post), Comment)) == {"target.model": {"$eq": "Post"}}
    assert _plain(compile_filter(Comment.seen.refers_to(Post, Photo, Post), Comment)) == {
        "seen.model": {"$in": ["Post", "Photo"]}
    }
    assert _plain(compile_filter(Sighting.of.refers_to(Dog), Sighting)) == {"of.model": {"$eq": "dog"}}
    update = compile_update([Comment.pinned.set(Ref(Photo, 3)), Comment.seen.push(Ref(post))], Comment)
    assert _plain(update.update) == {
        "$set": {"pinned": {"model": "Photo", "id": 3}},
        "$push": {"seen": {"$each": [{"model": "Post", "id": post.id}]}},
    }
    with pytest.raises(ValidationError, match=r"an id alone does not say which model"):
        _ = Comment.target == post.id
    with pytest.raises(ValidationError, match=r"the model is one of"):
        Comment.target.is_in([{"model": {"$ne": "Post"}, "id": 1}])  # type: ignore[list-item]


def test_refers_to_refusals() -> None:
    with pytest.raises(TypeError, match=r"Comment.target holds Ref\[Post\] \| Ref\[Photo\], whose references point"):
        Comment.target.refers_to(Animal)
    with pytest.raises(TypeError, match=r"Sighting.of holds Ref\[Dog\] \| Ref\[Post\]"):
        Sighting.of.refers_to(Animal)  # the name it stores is Dog's: a base would mean other entities
    with pytest.raises(TypeError, match=r"refers_to\(\) is for references to one of several models"):
        Comment.id.refers_to(Post)
    with pytest.raises(TypeError, match=r"takes the models"):
        Comment.target.refers_to()
    with pytest.raises(AttributeError, match=r"Comment.target.refers_to\(Model\) keeps the documents"):
        _ = Comment.target.title  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("annotation", "message"),
    [
        (Ref[Post] | str, r"a union of references holds references alone, and str is not one"),
        (Ref[Animal] | Ref[Dog], r"Dog is a subclass of Animal, so a reference to one would be a reference to both"),
    ],
)
def test_unions_refused_when_the_class_is_created(annotation: object, message: str) -> None:
    with pytest.raises(TypeError, match=message):

        class Broken(bsonic.Model, collection="union_broken"):
            on: Attr[annotation]  # type: ignore[valid-type]


def test_the_id_cannot_be_a_union_of_references() -> None:
    with pytest.raises(TypeError, match=r"the id cannot be a reference"):

        class Broken(bsonic.Model, collection="union_broken"):
            id: Attr[Ref[Post] | Ref[Photo]] = bsonic.id_field()

    with pytest.raises(TypeError, match=r"the id cannot be a reference"):

        class BrokenPydantic(bsonic.PydanticModel, collection="union_broken"):
            id: Annotated[Ref[Article] | Ref[Video], bsonic.Id()]


def test_two_models_of_one_name_are_refused() -> None:
    def make() -> type[bsonic.Model]:
        class Post(bsonic.Model, collection="union_other_posts"):
            pass

        return Post

    other = make()
    with pytest.raises(TypeError, match=r"would both store the model's name 'Post'"):

        class Broken(bsonic.Model, collection="union_broken"):
            on: Attr[Ref[Post] | Ref[other]]  # type: ignore[valid-type]


async def test_fetch_and_fetch_refs_read_one_query_per_model(client: bsonic.Client) -> None:
    post = await Post.create(client, title="hello")
    photo = await Photo.create(client, id=1, url="u")
    twin = await Photo.create(client, id=2)
    await Comment.create(client, target=Ref(post), seen=[Ref(photo), Ref(twin), Ref(post)])
    await Comment.create(client, target=Ref(photo), pinned=Ref(Photo, 99))
    comments = await Comment.find(client).all()
    assert await comments[0].target.fetch() == post
    found = await bsonic.fetch_refs(comments, Comment.seen)
    assert found == {Ref(photo): photo, Ref(twin): twin, Ref(post): post}
    client.reset_metrics()
    read = await Comment.find(client).fetch(Comment.target, Comment.seen, Comment.pinned).all()
    assert [comment.target.value for comment in read] == [post, photo]
    assert [ref.value for ref in read[0].seen] == [photo, twin, post]
    assert read[1].pinned is not None
    assert read[1].pinned.value is None  # a dangling reference
    assert client.metrics().operations["find"].calls == 3  # the comments, then the posts and the photos
    first = await Comment.find(client, Comment.target.refers_to(Photo)).fetch(Comment.target).first()
    assert first is not None
    assert first.target.value == photo
    assert await Comment.find(client, Comment.target == photo).count() == 1
    assert await Comment.find(client, Comment.seen.contains(Ref(twin))).count() == 1


def test_a_join_of_a_union_looks_up_each_member_by_the_model_and_the_id(client: bsonic.Client) -> None:
    from bsonic import _joins
    from bsonic.expressions import _plain

    query = Comment.find(client).join(Comment.target, Post.title == "x").join(Comment.seen)
    stages = _joins.pipeline(query, limit=None)
    lookups = [stage["$lookup"] for stage in stages if "$lookup" in stage]
    assert [(lookup["from"], lookup["localField"], lookup["as"]) for lookup in lookups] == [
        ("union_posts", "d.target.id", "j0"),  # the member the conditions are on, then the others
        ("union_photos", "d.target.id", "j1"),
        ("union_posts", "d.seen.id", "j2"),
        ("union_photos", "d.seen.id", "j3"),
    ]
    kept = [stage["$set"] for stage in stages if "$set" in stage]
    assert kept[0] == {
        "j0": {
            "$filter": {
                "input": "$j0",
                "as": "found",
                "cond": {
                    "$let": {
                        "vars": {"refs": {"$cond": [{"$isArray": "$d.target"}, "$d.target", ["$d.target"]]}},
                        "in": {"$in": [{"model": {"$literal": "Post"}, "id": "$$found._id"}, "$$refs"]},
                    }
                },
            }
        }
    }
    assert kept[3]["j3"]["$filter"]["cond"]["$let"]["in"]["$in"][0] == {
        "model": {"$literal": "Photo"},
        "id": "$$found._id",
    }
    matched = [stage["$match"] for stage in stages if "$match" in stage]
    assert _plain(matched[1]) == {"j0": {"$elemMatch": {"title": {"$eq": "x"}}}}
    assert "join(Comment.target, {'title': {'$eq': 'x'}}) join(Comment.seen)" in repr(query)


def test_a_union_inside_lists_is_looked_into_level_by_level() -> None:
    from bsonic import _joins

    contains = _joins.references_contain("$d.marks.also", "x", 2)
    assert contains == {
        "$let": {
            "vars": {"refs": {"$cond": [{"$isArray": "$d.marks.also"}, "$d.marks.also", ["$d.marks.also"]]}},
            "in": {
                "$gt": [
                    {
                        "$size": {
                            "$filter": {
                                "input": "$$refs",
                                "as": "level2",
                                "cond": {"$in": ["x", {"$cond": [{"$isArray": "$$level2"}, "$$level2", ["$$level2"]]}]},
                            }
                        }
                    },
                    0,
                ]
            },
        }
    }


def test_a_union_of_polymorphic_subclasses_keeps_each_members_entities(client: bsonic.Client) -> None:
    from bsonic import _joins

    stages = _joins.pipeline(Sighting.find(client).join(Sighting.of), limit=None)
    (dog, post) = [stage["$set"] for stage in stages if "$set" in stage]
    conditions = dog["j0"]["$filter"]["cond"]["$and"]
    assert conditions[1] == {"$in": ["$$found._type", {"$literal": ["dog"]}]}
    assert "$and" not in post["j1"]["$filter"]["cond"]


def test_the_conditions_of_a_join_of_a_union_name_one_member(client: bsonic.Client) -> None:
    for conditions, why in (
        ((Post.title == "x", Photo.url == "u"), "they name the fields of Post and Photo, while a document is of one"),
        ((bsonic.raw_filter({"title": "x"}),), "they name the fields of none of them"),
    ):
        with pytest.raises(
            TypeError,
            match=rf"join\(Comment\.target, \.\.\.\): its references point to one of several models \(Post or Photo\), "
            rf"and the conditions are on the documents of one of them, .*{why}",
        ):
            Comment.find(client).join(Comment.target, *conditions)


def test_an_aggregation_looks_up_a_union_one_member_after_the_other(client: bsonic.Client) -> None:
    pipeline = client.model(Comment).aggregate().lookup(Comment.seen, into="seen_found").to_pipeline()
    assert [next(iter(stage)) for stage in pipeline] == ["$lookup", "$set", "$lookup", "$set", "$set", "$unset"]
    assert pipeline[0]["$lookup"] == {
        "from": "union_posts",
        "localField": "seen.id",
        "foreignField": "_id",
        "as": "__bsonic_lookup.m0",
    }
    assert pipeline[2]["$lookup"]["as"] == "__bsonic_lookup.m1"
    # into is set once every member is read: it may be the references' own field.
    assert pipeline[4] == {"$set": {"seen_found": {"$concatArrays": ["$__bsonic_lookup.m0", "$__bsonic_lookup.m1"]}}}
    assert pipeline[5] == {"$unset": "__bsonic_lookup"}
    # Named as the paths to compare, it would compare the {model, id} documents with ids: refused.
    for local in (Comment.target, Comment.seen, Comment.pinned):
        with pytest.raises(TypeError, match=r"local=Comment\.\w+ holds references to one of several models"):
            client.model(Comment).aggregate().lookup(Post, local=local, foreign=Post.id, into="t")
    with pytest.raises(TypeError, match=r"foreign=Comment\.target holds .* look up what they point to with lookup"):
        client.model(Post).aggregate().lookup(Comment, local=Post.id, foreign=Comment.target, into="comments")


def test_schema_of() -> None:
    schema = bsonic.schema_of(Comment)
    target = schema.fields["target"].type
    assert target.kind == "refs"
    assert target.bson == ("object",)
    assert dict(target.models or {}) == {"Post": Post, "Photo": Photo}
    assert schema.fields["seen"].type.element is not None
    assert schema.fields["seen"].type.element.kind == "refs"
    assert schema.fields["pinned"].type.nullable
    assert dict(schema.fields["pinned"].type.models or {}) == {"Post": Post, "Photo": Photo}


class Article(bsonic.PydanticModel, collection="union_articles"):
    title: str = ""


class Video(bsonic.PydanticModel, collection="union_videos"):
    id: Annotated[int, bsonic.Id()]


class Reaction(bsonic.PydanticModel, collection="union_reactions"):
    on: Ref[Article] | Ref[Video]
    also: list[Ref[Article] | Ref[Video]] = pydantic.Field(default_factory=list)
    maybe: Ref[Article] | Ref[Video] | None = None


def test_pydantic_models_validate_and_dump_the_union() -> None:
    article = Article(title="a")
    reaction = Reaction(on=Ref(Video, 4), also=[article], maybe={"model": "Article", "id": str(article.id)})
    assert reaction.on == Ref(Video, 4)
    assert reaction.also == [Ref(article)]
    assert reaction.maybe == Ref(article)
    dumped = reaction.model_dump()
    assert dumped["on"] == {"model": "Video", "id": 4}
    assert dumped["also"] == [{"model": "Article", "id": article.id}]
    data = json.loads(reaction.model_dump_json())
    assert data["maybe"] == {"model": "Article", "id": str(article.id)}
    assert data["on"] == {"model": "Video", "id": 4}  # the id as JSON has the model's id: an int
    assert Reaction.model_validate_json(reaction.model_dump_json()) == reaction
    stored = reaction.to_document()
    assert stored["on"] == {"model": "Video", "id": 4}
    assert Reaction.from_document(stored) == reaction
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Reaction(on=article.id)  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError):
        Reaction.model_validate_json('{"on": {"model": "Post", "id": 1}}')
    on = Reaction.model_json_schema()["properties"]["on"]
    assert on["type"] == "object"
    assert on["properties"]["model"]["enum"] == ["Article", "Video"]
    assert on["required"] == ["model", "id"]


class Label(bsonic.PydanticModel, collection="union_labels"):
    id: Annotated[str, bsonic.Id()]


class Tagging(bsonic.PydanticModel, collection="union_taggings"):
    on: Ref[Article] | Ref[Label]
    pinned: Annotated[Ref[Label] | Ref[Video], bsonic.RefUnion()] | None = None


def test_json_reads_the_id_as_the_id_of_the_model_it_names() -> None:
    # A text id that looks like an ObjectId is the Label's text: the ObjectId of Article's ids, which
    # come first in the union, would make it a value the Label refuses.
    text = str(ObjectId())
    tagging = Tagging(on=Ref(Label, text), pinned=Ref(Label, "12"))
    read = Tagging.model_validate_json(tagging.model_dump_json())
    assert (read.on, read.pinned) == (Ref(Label, text), Ref(Label, "12"))
    read = Tagging.model_validate_json(json.dumps({"on": {"model": "Label", "id": text}}))
    assert read.on == Ref(Label, text)
    assert type(read.on.key) is str
    article = Article()
    read = Tagging.model_validate_json(json.dumps({"on": {"model": "Article", "id": str(article.id)}}))
    assert read.on == Ref(article)
    with pytest.raises(pydantic.ValidationError):
        Tagging.model_validate_json('{"on": {"model": "Article", "id": "not an ObjectId"}}')
    with pytest.raises(pydantic.ValidationError):
        Tagging.model_validate_json('{"on": {"model": "Post", "id": "x"}}')
    on = Tagging.model_json_schema()["properties"]["on"]
    assert on["properties"]["model"]["enum"] == ["Article", "Label"]
    assert on["required"] == ["model", "id"]


def test_a_union_of_models_declared_later_validates_as_one_from_the_first_instance() -> None:
    # The class is incomplete when it is created: pydantic completes it on its first use.
    class Pin(bsonic.PydanticModel, collection="union_pins"):
        on: Ref[Song] | Ref[Album]
        many: list[Ref[Song] | Ref[Album]] = pydantic.Field(default_factory=list)

    class Song(bsonic.PydanticModel, collection="union_songs"):
        title: str = ""

    class Album(bsonic.PydanticModel, collection="union_albums"):
        title: str = ""

    song, album = Song(), Album()
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Pin(on=album.id)  # type: ignore[arg-type]
    pin = Pin.model_validate(
        {"on": {"model": "Album", "id": str(album.id)}, "many": [{"model": "Song", "id": song.id}]}
    )
    assert pin.on == Ref(album)
    assert pin.many == [Ref(song)]
    assert pin.model_dump(mode="json")["on"] == {"model": "Album", "id": str(album.id)}


def _module(source: str) -> types.ModuleType:
    """A new module of ``source`` (with ``from __future__ import annotations``), which no other test has used."""
    module = types.ModuleType(f"tests_ref_unions_{next(_modules)}")
    sys.modules[module.__name__] = module
    exec("from __future__ import annotations\nimport bsonic\nfrom bsonic import Ref\n" + source, module.__dict__)
    return module


_modules = itertools.count()

_DECLARED_LATER = """
class Later(bsonic.PydanticModel, collection="union_laters"):
    on: Ref[Track] | Ref[Record]

class Track(bsonic.PydanticModel, collection="union_tracks"):
    title: str = ""

class Record(bsonic.PydanticModel, collection="union_records"):
    title: str = ""
"""


def test_the_json_schema_of_a_union_of_models_declared_later() -> None:
    module = _module(_DECLARED_LATER)
    on = module.Later.model_json_schema()["properties"]["on"]  # the first use of the class
    assert on["properties"]["model"]["enum"] == ["Track", "Record"]
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        module.Later.model_validate({"on": str(module.Track().id)})


def test_a_type_adapter_of_a_union_of_models_declared_later() -> None:
    # FastAPI builds one for a request body: pydantic builds an incomplete class's schema in it.
    module = _module(_DECLARED_LATER)
    adapter = pydantic.TypeAdapter(list[module.Later])
    record = module.Record()
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        adapter.validate_python([{"on": str(record.id)}])
    [read] = adapter.validate_python([{"on": {"model": "Record", "id": str(record.id)}}])
    assert read.on == Ref(record)


def _keep[T](value: T) -> T:
    return value


class Annotation(bsonic.PydanticModel, collection="union_annotations"):
    on: list[Annotated[Ref[Article] | Ref[Video], pydantic.AfterValidator(_keep)]] = pydantic.Field(
        default_factory=list
    )
    maybe: Annotated[Ref[Article] | Ref[Video], pydantic.AfterValidator(_keep)] | None = None
    seq: Sequence[Ref[Article] | Ref[Video]] = ()
    by_name: Mapping[str, Ref[Article] | Ref[Video]] = pydantic.Field(default_factory=dict)


def test_unions_in_annotated_and_abstract_containers_validate_as_one() -> None:
    # Pydantic validates them as the plan stores them: never an id alone, as {"model", "id"} in JSON.
    article = Article()
    for field_name, value in (("on", [article.id]), ("maybe", article.id), ("seq", [article.id])):
        with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
            Annotation.model_validate({field_name: value})
    video = Ref(Video, 4)
    stored = {"model": "Article", "id": str(article.id)}  # in JSON
    read = Annotation.model_validate_json(
        json.dumps({"on": [stored], "maybe": stored, "seq": [stored], "by_name": {"a": stored}})
    )
    assert read.on == [Ref(article)]
    assert read.maybe == Ref(article)
    assert list(read.seq) == [Ref(article)]
    assert dict(read.by_name) == {"a": Ref(article)}
    dumped = read.model_dump(mode="json")
    assert dumped["on"] == [stored]
    assert dumped["maybe"] == stored
    assert list(dumped["seq"]) == [stored]
    assert dumped["by_name"] == {"a": stored}
    assert Annotation.model_validate_json(read.model_dump_json()) == read
    written = Annotation(on=[video], maybe=video, seq=[video], by_name={"a": video})
    document = written.to_document()
    assert document["on"] == [{"model": "Video", "id": 4}]
    assert document["maybe"] == {"model": "Video", "id": 4}
    assert Annotation.from_document(document) == written
    assert json.loads(written.model_dump_json())["seq"] == [{"model": "Video", "id": 4}]


def test_a_member_of_a_union_of_references_takes_no_metadata_of_its_own() -> None:
    with pytest.raises(TypeError, match=r"Odd\.on: Ref\[Article\] \| Ref\[Video\]: .* put it on the whole union"):

        class Odd(bsonic.PydanticModel, collection="union_odd"):
            on: Annotated[Ref[Article], pydantic.AfterValidator(_keep)] | Ref[Video]


class Embedded(pydantic.BaseModel):
    on: Ref[Article] | Ref[Video]


def test_a_plain_pydantic_model_refuses_a_union_of_references() -> None:
    def holder() -> type:
        class Holder(bsonic.PydanticModel, collection="union_holders"):
            inner: Embedded

        return Holder

    with pytest.raises(TypeError, match=r"Embedded.on: a union of references .* in a plain pydantic model"):
        holder()


class EmbeddedSequence(pydantic.BaseModel):
    on: Sequence[Ref[Article] | Ref[Video]] = ()


class EmbeddedMapping(pydantic.BaseModel):
    by_name: Mapping[str, Annotated[Ref[Article] | Ref[Video], pydantic.AfterValidator(_keep)]] = {}


@pytest.mark.parametrize("embedded", [EmbeddedSequence, EmbeddedMapping])
def test_a_plain_pydantic_model_refuses_a_union_of_references_in_an_abstract_container(embedded: type) -> None:
    # Types bsonic leaves to pydantic, which would validate the union member by member there too.
    with pytest.raises(
        TypeError, match=rf"{embedded.__name__}\.\w+: a union of references .* in a plain pydantic model"
    ):

        class Holder(bsonic.PydanticModel, collection="union_abstract_holders"):
            inner: embedded  # type: ignore[valid-type]


class Collected(bsonic.PydanticModel, collection="union_collected"):
    ordered: collections.OrderedDict[str, Ref[Article] | Ref[Video]] = pydantic.Field(
        default_factory=collections.OrderedDict
    )
    walked: Iterable[Ref[Article] | Ref[Video]] = ()


def test_unions_in_other_containers_of_collections_validate_as_one() -> None:
    # The containers of the collections modules too, not only lists, sets, tuples and dicts.
    article = Article()
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Collected.model_validate({"ordered": {"a": article.id}})
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        list(Collected.model_validate({"walked": [article.id]}).walked)
    stored = {"model": "Article", "id": str(article.id)}
    read = Collected.model_validate_json(json.dumps({"ordered": {"a": stored}}))
    assert dict(read.ordered) == {"a": Ref(article)}
    assert read.model_dump(mode="json", exclude={"walked"})["ordered"] == {"a": stored}


class EmbeddedOrdered(pydantic.BaseModel):
    ordered: collections.OrderedDict[str, Ref[Article] | Ref[Video]] = pydantic.Field(
        default_factory=collections.OrderedDict
    )


def test_a_plain_pydantic_model_refuses_a_union_of_references_in_any_container_of_collections() -> None:
    with pytest.raises(TypeError, match=r"EmbeddedOrdered\.ordered: a union of references .* in a plain pydantic"):

        class Holder(bsonic.PydanticModel, collection="union_ordered_holders"):
            inner: EmbeddedOrdered


class EmbeddedOdd(pydantic.BaseModel):
    on: Sequence[Annotated[Ref[Article], pydantic.AfterValidator(_keep)] | Ref[Video]] = ()


def test_a_member_with_metadata_in_a_plain_pydantic_model_names_its_field() -> None:
    with pytest.raises(
        TypeError, match=r"EmbeddedOdd\.on: Ref\[Article\] \| Ref\[Video\]: .* put it on the whole union"
    ):

        class Holder(bsonic.PydanticModel, collection="union_odd_holders"):
            inner: EmbeddedOdd


type Shown = Ref[Article] | Ref[Video]


class Pinned(pydantic.BaseModel):
    on: Annotated[Ref[Article] | Ref[Video], bsonic.RefUnion()]
    also: list[Annotated[Shown, bsonic.RefUnion()]] = pydantic.Field(default_factory=list)
    maybe: Annotated[Ref[Article] | Ref[Video] | None, bsonic.RefUnion()] = None


class Pinboard(bsonic.PydanticModel, collection="union_pinboards"):
    pin: Pinned
    pins: list[Pinned] = pydantic.Field(default_factory=list)


def test_a_plain_pydantic_model_takes_a_union_marked_ref_union() -> None:
    article = Article(title="a")
    pinned = Pinned(on=Ref(Video, 4), also=[article], maybe={"model": "Article", "id": str(article.id)})  # type: ignore[arg-type]
    assert (pinned.on, pinned.also, pinned.maybe) == (Ref(Video, 4), [Ref(article)], Ref(article))
    assert Pinned(on=Ref(Video, 4)).maybe is None
    data = json.loads(pinned.model_dump_json())
    assert data["on"] == {"model": "Video", "id": 4}
    assert data["maybe"] == {"model": "Article", "id": str(article.id)}
    assert Pinned.model_validate_json(pinned.model_dump_json()) == pinned
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Pinned(on=4)  # type: ignore[arg-type]
    board = Pinboard(pin=pinned, pins=[Pinned(on=Ref(article))])
    stored = board.to_document()
    assert stored["pin"]["on"] == {"model": "Video", "id": 4}
    assert stored["pin"]["also"] == [{"model": "Article", "id": article.id}]
    assert stored["pins"][0]["on"] == {"model": "Article", "id": article.id}
    assert Pinboard.from_document(stored) == board
    filter_ = compile_filter(bsonic.attr(Pinboard.pin).on == Ref(Video, 4), Pinboard)
    assert _plain(filter_) == {"pin.on": {"$eq": {"model": "Video", "id": 4}}}
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Pinboard.model_validate({"pin": {"on": 4}})


def test_a_union_named_by_a_type_statement_validates_as_one() -> None:
    class Aliased(bsonic.PydanticModel, collection="union_aliased"):
        on: Shown

    assert Aliased(on=Ref(Video, 4)).model_dump()["on"] == {"model": "Video", "id": 4}
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Aliased(on=4)  # type: ignore[arg-type]


class EmbeddedAliased(pydantic.BaseModel):
    on: Shown


def test_a_plain_pydantic_model_refuses_an_unmarked_union_named_by_a_type_statement() -> None:
    with pytest.raises(TypeError, match=r"EmbeddedAliased.on: a union of references .* bsonic.RefUnion\(\)"):

        class Holder(bsonic.PydanticModel, collection="union_aliased_holders"):
            inner: EmbeddedAliased


def test_a_pydantic_model_may_mark_its_own_unions() -> None:
    class Marked(bsonic.PydanticModel, collection="union_marked"):
        on: Annotated[Ref[Article] | Ref[Video], bsonic.RefUnion()]

    assert Marked(on=Ref(Video, 4)).model_dump()["on"] == {"model": "Video", "id": 4}
    with pytest.raises(pydantic.ValidationError, match=r"an id alone does not say which model"):
        Marked(on=4)  # type: ignore[arg-type]


@pytest.mark.parametrize("annotation", [int, Ref[Article], Ref[Article] | int, Ref[Article] | None])
def test_ref_union_marks_only_a_union_of_references(annotation: object) -> None:
    with pytest.raises(TypeError, match=r"RefUnion\(\) marks a union of references \(Ref\[A\] \| Ref\[B\]\), not "):

        class Wrong(pydantic.BaseModel):
            on: Annotated[annotation, bsonic.RefUnion()]  # type: ignore[valid-type]


class EmbeddedJson(pydantic.BaseModel):
    value: bsonic.JsonValue = None


def test_an_alias_that_names_itself_is_left_as_it_is() -> None:
    # bsonic.JsonValue is a type statement that names itself: looking for unions of references
    # in it must not expand it for ever.
    class Holder(bsonic.PydanticModel, collection="union_json_holders"):
        value: bsonic.JsonValue = None
        inner: EmbeddedJson = pydantic.Field(default_factory=EmbeddedJson)

    held = Holder(value={"a": [1, None]}, inner=EmbeddedJson(value=["x", {"b": 2}]))
    assert Holder.from_document(held.to_document()) == held


def test_a_stored_reference_to_an_undeclared_model_is_not_quoted() -> None:
    # The stored name is another writer's: in the FieldError's value, not in the message.
    stored = {"model": "s3ntinel-572", "id": ObjectId()}
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        Comment.from_document({"_id": ObjectId(), "target": stored})
    assert "s3ntinel-572" not in str(caught.value)
    assert [error.value for error in caught.value.errors] == ["s3ntinel-572"]
