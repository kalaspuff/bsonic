"""Stored properties (``bsonic.stored``) and ``bsonic.changed()`` on a real server and the in-memory MongoDB."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from pydantic import computed_field

import bsonic
from bsonic import Attr, field

seen: list[tuple[str, frozenset[str]]] = []


def slugify(text: str) -> str:
    return "-".join(text.lower().split())


class Article(bsonic.Model, collection="articles"):
    title: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)
    views: Attr[int] = field(default=0)

    @bsonic.stored(unique=True)
    def slug(self) -> str:
        return slugify(self.title)

    @bsonic.stored(stored_name="n")
    def tag_count(self) -> int:
        return len(self.tags)


class Versioned(bsonic.Model, collection="versioned"):
    title: Attr[str]
    version: Attr[str] = bsonic.version()
    updated_at: Attr[datetime] = bsonic.updated_at()

    @bsonic.stored
    def slug(self) -> str:
        return slugify(self.title)

    @bsonic.before_save
    def before(self) -> None:
        seen.append(("before_save", bsonic.changed(self)))

    @bsonic.after_save
    def after(self) -> None:
        seen.append(("after_save", bsonic.changed(self)))

    @bsonic.before_update
    def before_update(self) -> None:
        seen.append(("before_update", bsonic.changed(self)))

    @bsonic.after_update
    def after_update(self) -> None:
        seen.append(("after_update", bsonic.changed(self)))


class Post(bsonic.PydanticModel, collection="posts"):
    title: str
    views: int = 0

    @computed_field
    @bsonic.stored(unique=True)
    def slug(self) -> str:
        return slugify(self.title)


class Card(bsonic.Document):
    slug: Attr[str]
    title: Attr[str]


async def stored(repository: bsonic.Repository[Any], id: Any) -> dict[str, Any] | None:
    return await repository.collection.find_one({"_id": id})


async def test_every_write_stores_the_value_and_queries_reach_it(models: bsonic.Client) -> None:
    await models.ensure_indexes(Article)
    articles = models.model(Article)
    article = await articles.create(Article(title="Hello World", tags=["a"]))
    assert await stored(articles, article.id) == {
        "_id": article.id,
        "title": "Hello World",
        "tags": ["a"],
        "views": 0,
        "slug": "hello-world",
        "n": 1,
    }
    await articles.put(Article(title="Second One"))
    await articles.create(Article(title="Third"))
    assert (await articles.find(Article.slug == "hello-world").one()).id == article.id
    assert [a.slug for a in await articles.find().sort(Article.slug.desc()).all()] == [
        "third",
        "second-one",
        "hello-world",
    ]
    assert [a.title for a in await articles.find(Article.tag_count >= 1).all()] == ["Hello World"]
    with pytest.raises(bsonic.UniqueConstraintError):
        await articles.create(Article(title="hello  WORLD"))
    # project() reads the stored value, as a field of the smaller class.
    cards = await articles.find(Article.slug == "third").project(Card).all()
    assert [(card.slug, card.title) for card in cards] == [("third", "Third")]


async def test_save_writes_the_value_when_a_field_it_reads_changes(
    models: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    articles = models.model(Article)
    article = await articles.create(Article(title="Hello"))
    sent: list[dict[str, Any]] = []
    update_one = bsonic.Collection.update_one

    async def capture(self: bsonic.Collection, filter: Any, update: Any, **options: Any) -> Any:
        sent.append(
            {operator: bsonic._core.decode(bsonic._core.encode(dict(keys))) for operator, keys in update.items()}
        )
        return await update_one(self, filter, update, **options)

    monkeypatch.setattr(bsonic.Collection, "update_one", capture)
    article.views = 2
    assert bsonic.changed(article) == {"views"}
    await articles.save(article)
    article.title = "New Title"
    assert bsonic.changed(article) == {"title", "slug"}
    await articles.save(article)
    assert sent == [{"$set": {"views": 2}}, {"$set": {"title": "New Title", "slug": "new-title"}}]
    assert bsonic.changed(article) == frozenset()
    assert (await stored(articles, article.id) or {})["slug"] == "new-title"


async def test_reads_compute_the_value_again(models: bsonic.Client) -> None:
    articles = models.model(Article)
    id = bsonic.ObjectId()
    await articles.collection.insert_one({"_id": id, "title": "Fresh Title", "slug": "stale", "n": 7})
    article = await articles.get_or_raise(id)
    assert (article.slug, article.tag_count) == ("fresh-title", 0)
    # The stored value stays until a write computes it: put() writes the document whole.
    assert bsonic.changed(article) == frozenset()
    await articles.put(article)
    assert (await stored(articles, id) or {})["slug"] == "fresh-title"
    # A partial read computes it from the fields it read.
    partial = await articles.find(Article.id == id).only(Article.title).one()
    assert partial.slug == "fresh-title"
    partial.title = "Other"
    with pytest.raises(bsonic.FieldNotLoadedError, match="tag_count is a stored property"):
        await articles.save(partial)


async def test_update_computes_the_values_of_the_fields_it_sets(models: bsonic.Client) -> None:
    articles = models.model(Article)
    article = await articles.create(Article(title="Hello", tags=["a"]))
    await articles.update(article, Article.views.increment())  # slug and tag_count read neither
    await articles.update(article, Article.title.set("Set Title"), Article.tags.set(["a", "b"]))
    assert (article.title, article.slug, article.views) == ("Set Title", "set-title", 1)
    document = await stored(articles, article.id) or {}
    assert (document["slug"], document["n"], document["views"]) == ("set-title", 2, 1)
    with pytest.raises(ValueError, match="in a way bsonic cannot compute"):
        await articles.update(article, Article.tags.append(["c"]))
    # Without a version, the update holds only if the fields it computed from did not change.
    await articles.collection.update_one({"_id": article.id}, {"$set": {"tags": ["z"]}})
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await articles.update(article, Article.title.set("Lost"))
    assert (await stored(articles, article.id) or {})["title"] == "Set Title"


async def test_an_upsert_of_an_instance_inserts_the_values(models: bsonic.Client) -> None:
    articles = models.model(Article)
    article = Article(title="Upserted")
    await articles.update(article, Article.views.increment(), upsert=True)
    document = await stored(articles, article.id) or {}
    assert (document["slug"], document["n"], document["views"]) == ("upserted", 0, 1)


async def test_batches_compute_the_values(models: bsonic.Client) -> None:
    articles = models.model(Article)
    first, second = Article(title="One"), Article(title="Two")
    async with models.batch_writer() as batch:
        batch.create(first)
        batch.create(second)
    second.title = "Two Changed"
    async with models.batch_writer() as batch:
        batch.save(second)
        batch.update(first, Article.title.set("One Changed"))
    assert {a.slug for a in await articles.find().all()} == {"one-changed", "two-changed"}


async def test_changed_in_hooks_is_what_the_write_sends(models: bsonic.Client) -> None:
    seen.clear()
    items = models.model(Versioned)
    item = await items.create(Versioned(title="Hello"))
    item.title = "Changed"
    await items.save(item)
    await items.save(item)  # nothing changed: nothing sent
    await items.update(item, Versioned.title.set("Updated"))
    everything = frozenset({"id", "title", "slug"})
    assert seen == [
        ("before_save", everything),
        ("after_save", everything),
        ("before_save", {"title", "slug"}),
        ("after_save", {"title", "slug"}),
        ("before_save", frozenset()),
        ("before_update", frozenset()),
        ("after_update", frozenset()),
    ]
    assert (await stored(items, item.id) or {})["slug"] == "updated"


async def test_pydantic_models_store_their_stored_computed_fields(models: bsonic.Client) -> None:
    await models.ensure_indexes(Post)
    posts = models.model(Post)
    post = await posts.create(Post(title="Hello World"))
    assert (await stored(posts, post.id) or {})["slug"] == "hello-world"
    post.title = "New Title"
    assert bsonic.changed(post) == {"title", "slug"}
    await posts.save(post)
    read = await posts.find(bsonic.attr(Post.slug) == "new-title").one()
    assert read.model_dump()["slug"] == "new-title"
    await posts.update(read, bsonic.attr(Post.title).set("Third"))
    assert (await stored(posts, post.id) or {})["slug"] == "third"
    with pytest.raises(bsonic.UniqueConstraintError):
        await posts.create(Post(title="third"))


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")


@pytest.mark.usefixtures("replicated")
async def test_transactions_compute_the_values(models: bsonic.Client) -> None:
    articles = models.model(Article)
    first, second = Article(title="One"), Article(title="Two")
    async with models.transaction() as tx:
        tx.create(first)
        tx.create(second)
    second.title = "Two Changed"
    async with models.transaction() as tx:
        tx.save(second)
        tx.update(first, Article.title.set("One Changed"))
    assert {a.slug for a in await articles.find().all()} == {"one-changed", "two-changed"}


async def test_partial_instances_and_stored_properties_that_read_fields_they_lack(models: bsonic.Client) -> None:
    articles = models.model(Article)
    article = await articles.create(Article(title="Hello", tags=["a"]))
    partial = await articles.find(Article.id == article.id).only(Article.views).one()
    assert bsonic.changed(partial) == frozenset()  # slug and tag_count read fields it lacks: left out
    partial.views = 5
    assert bsonic.changed(partial) == {"views"}
    with pytest.raises(bsonic.FieldNotLoadedError, match="slug is a stored property"):
        await articles.save(partial)
    with pytest.raises(bsonic.FieldNotLoadedError, match="slug is a stored property"):
        await articles.update(
            await articles.find(Article.id == article.id).only(Article.views).one(), Article.views.increment()
        )
    # With the fields they read, a partial instance saves and updates.
    with_inputs = await articles.find(Article.id == article.id).only(Article.title, Article.tags).one()
    await articles.update(with_inputs, Article.title.set("Partial"))
    assert (await stored(articles, article.id) or {})["slug"] == "partial"


class Owned(bsonic.Model, collection="owned"):
    title: Attr[str]
    owner: Attr[str]  # required: a partial read of title alone lacks it

    @bsonic.stored
    def slug(self) -> str:
        return slugify(self.title)


async def test_a_partial_instance_with_the_fields_its_properties_read_updates(models: bsonic.Client) -> None:
    owned = models.model(Owned)
    doc = await owned.create(Owned(title="First", owner="ada"))
    partial = await owned.find(Owned.id == doc.id).only(Owned.title).one()
    await owned.update(partial, Owned.title.set("Second Title"))
    assert await stored(owned, doc.id) == {
        "_id": doc.id,
        "title": "Second Title",
        "owner": "ada",
        "slug": "second-title",
    }
