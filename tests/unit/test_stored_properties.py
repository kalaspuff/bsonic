"""Stored properties (``bsonic.stored``) and ``bsonic.changed()``, before any request."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, computed_field

import bsonic
from bsonic import Attr, _core, field
from bsonic._schema import schema_of
from bsonic.expressions import compile_filter
from bsonic.indexes import model_indexes

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


def slugify(text: str) -> str:
    return "-".join(text.lower().split())


class Article(bsonic.Model, collection="articles"):
    title: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list)
    views: Attr[int] = field(default=0)

    @bsonic.stored(unique=True)
    def slug(self) -> str:
        """The title as it goes in a URL."""
        return slugify(self.title)

    @bsonic.stored(stored_name="n")
    def tag_count(self) -> int:
        return len(self.tags)


class Post(bsonic.PydanticModel, collection="posts"):
    title: str
    views: int = 0

    @computed_field
    @bsonic.stored(index=True)
    def slug(self) -> str:
        return slugify(self.title)

    @bsonic.stored
    def hidden(self) -> int:  # stored, and left out of model_dump(): no @computed_field
        return len(self.title)


def compiled(condition: bsonic.Condition, model: type[Any]) -> dict[str, Any]:
    """A condition's filter as sent."""
    return _core.decode(_core.encode(compile_filter(condition, model)))


def loaded(model: type[Any], document: dict[str, Any]) -> Any:
    """An instance as a read of ``document`` builds it."""
    return bsonic.Client(URI).model(model)._load(_core.encode(document))


def test_the_class_has_the_path_and_instances_compute_the_value() -> None:
    article = Article(title="Hello Big World", tags=["a", "b"])
    assert article.slug == "hello-big-world"
    assert article.tag_count == 2
    assert repr(Article.slug) == "Article.slug"
    assert compiled(Article.slug == "x", Article) == {"slug": {"$eq": "x"}}
    assert compiled(Article.tag_count >= 2, Article) == {"n": {"$gte": 2}}
    assert type(Article.__dict__["slug"]) is bsonic.Stored
    assert Article.__dict__["slug"].__doc__ == "The title as it goes in a URL."
    article.title = "Other"
    assert article.slug == "other"  # computed on every access


def test_writes_store_the_computed_value_and_reads_compute_it_again() -> None:
    article = Article(title="Hello World")
    assert article.to_document() == {
        "_id": article.id,
        "title": "Hello World",
        "tags": [],
        "views": 0,
        "slug": "hello-world",
        "n": 0,
    }
    assert article.to_dict()["slug"] == "hello-world"
    # A read never assigns the stored value: the property computes it from the fields.
    read = loaded(Article, {"_id": article.id, "title": "Read Title", "slug": "stale", "n": 9})
    assert (read.slug, read.tag_count) == ("read-title", 0)
    assert "slug" not in read.to_document() or read.to_document()["slug"] == "read-title"


def test_the_constructor_and_assignments_refuse_a_stored_property() -> None:
    with pytest.raises(TypeError, match=r"Article\.slug is a stored property"):
        Article(title="Hello", slug="hello")  # type: ignore[call-arg]
    article = Article(title="Hello")
    with pytest.raises(AttributeError, match=r"Article\.slug is computed by its property"):
        article.slug = "x"  # type: ignore[misc]


def test_the_value_is_checked_with_the_return_type() -> None:
    class Bad(bsonic.Model, collection="bad"):
        name: Attr[str]

        @bsonic.stored
        def size(self) -> int:
            return self.name  # type: ignore[return-value]

    with pytest.raises(bsonic.ValidationError, match="size"):
        Bad(name="x").to_document()


def test_options_declare_indexes_and_stored_names() -> None:
    indexes = {index.declared_by: index for index in model_indexes(Article)}
    assert indexes["Article.slug"].unique
    assert indexes["Article.slug"].keys == (("slug", 1),)
    post_indexes = {index.declared_by: index for index in model_indexes(Post)}
    assert post_indexes["Post.slug"].keys == (("slug", 1),)
    assert not post_indexes["Post.slug"].unique
    schema = schema_of(Article)
    assert [spec.name for spec in schema.computed] == ["slug", "tag_count"]
    assert "slug" not in schema.fields
    assert schema.by_stored["n"].name == "tag_count"


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("@bsonic.stored\ndef _slug(self) -> str: return ''", "cannot start with '_'"),
        ("@bsonic.stored\ndef save(self) -> str: return ''", "is a name of the model API"),
        ("@bsonic.stored\ndef slug(self): return ''", "annotate the return type"),
        ("@bsonic.stored(stored_name='title')\ndef slug(self) -> str: return ''", "also the stored name of title"),
        ("@bsonic.stored\ndef title(self) -> str: return ''", "both an annotated field and a stored property"),
    ],
)
def test_a_stored_property_that_cannot_be_stored_is_refused(body: str, match: str) -> None:
    source = "class Bad(bsonic.Model, collection='bad'):\n    title: Attr[str]\n" + "".join(
        f"    {line}\n" for line in body.splitlines()
    )
    with pytest.raises(TypeError, match=match):
        exec(source, {"bsonic": bsonic, "Attr": Attr})


def test_stored_takes_a_method() -> None:
    with pytest.raises(TypeError, match="decorates a method"):
        bsonic.stored(3)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="stored_name must be a non-empty str"):
        bsonic.stored(stored_name="")


def test_subclasses_inherit_and_override_stored_properties() -> None:
    class Base(bsonic.Model, abstract=True):
        title: Attr[str]

        @bsonic.stored
        def slug(self) -> str:
            return slugify(self.title)

    class Page(Base, collection="pages"):
        pass

    class Shouting(Base, collection="shouting"):
        @bsonic.stored
        def slug(self) -> str:
            return slugify(self.title).upper()

    assert Page(title="A b").slug == "a-b"
    assert Page(title="A b").to_document()["slug"] == "a-b"
    assert Shouting(title="A b").to_document()["slug"] == "A-B"
    assert compiled(Page.slug == "x", Page) == {"slug": {"$eq": "x"}}


def test_pydantic_models_store_computed_fields_marked_stored() -> None:
    post = Post(title="Hello World")
    assert post.model_dump() == {"id": post.id, "title": "Hello World", "views": 0, "slug": "hello-world"}
    assert post.to_document() == {
        "_id": post.id,
        "title": "Hello World",
        "views": 0,
        "slug": "hello-world",
        "hidden": 11,
    }
    assert compiled(bsonic.attr(Post.slug) == "x", Post) == {"slug": {"$eq": "x"}}
    assert Post.model_json_schema(mode="serialization")["properties"]["slug"]["readOnly"]
    read = loaded(Post, {"_id": post.id, "title": "Read", "slug": "stale", "hidden": 0})
    assert (read.slug, read.hidden) == ("read", 4)
    assert read.model_dump()["slug"] == "read"


def test_a_pydantic_field_cannot_be_a_stored_property_too() -> None:
    with pytest.raises(TypeError, match="both a field and a stored property"):

        class Bad(bsonic.PydanticModel, collection="bad"):
            title: str

            @bsonic.stored  # type: ignore[misc]
            def title(self) -> str:  # type: ignore[no-redef]
                return ""


def test_a_property_over_a_stored_property_is_refused_when_the_class_is_created() -> None:
    # #516: accepted, stored, then reading the attribute raised "'Stored' object is not callable".
    with pytest.raises(TypeError, match=r"Listing\.label: @property over @bsonic\.stored.*@computed_field directly"):

        class Listing(bsonic.PydanticModel, collection="listings"):
            city: str

            @computed_field  # type: ignore[prop-decorator]
            @property
            @bsonic.stored(index=True)
            def label(self) -> str:
                return self.city.upper()

    with pytest.raises(TypeError, match=r"Place\.label: @property over @bsonic\.stored: .*leave @property out"):

        class Place(bsonic.Model, collection="places"):
            city: Attr[str]

            @property
            @bsonic.stored
            def label(self) -> str:
                return self.city.upper()


def test_partial_reads_refuse_only_of_a_stored_property() -> None:
    articles = bsonic.Client(URI).model(Article)
    with pytest.raises(TypeError, match=r"Article\.slug is a stored property, which a read does not assign"):
        articles.find().only(Article.slug)
    articles.find().only(Article.title).exclude(Article.slug)  # leaving it out is fine


async def test_updates_that_cannot_compute_the_stored_properties_are_refused() -> None:
    articles = bsonic.Client(URI).model(Article)
    by_id = r"its stored properties \(slug, tag_count\) are computed from the document"
    with pytest.raises(ValueError, match=rf"update\(\) by id of Article: {by_id}"):
        await articles.update(bsonic.ObjectId(), Article.views.increment())
    with pytest.raises(ValueError, match=rf"update_many\(\) of Article: {by_id}"):
        await articles.update_many(Article.views > 1, Article.views.increment())
    with pytest.raises(ValueError, match=rf"find_one_and_update\(\) of Article: {by_id}"):
        await articles.find_one_and_update(Article.views > 1, Article.views.increment())
    with pytest.raises(ValueError, match=rf"get_or_create\(\) of Article: {by_id}"):
        await articles.get_or_create(Article.slug == "x", title="X")
    article = loaded(Article, {"_id": bsonic.ObjectId(), "title": "A", "tags": ["x"], "views": 0})
    with pytest.raises(ValueError, match=r"changes tags in a way bsonic cannot compute.*read tags:"):
        await articles.update(article, Article.tags.append(["y"]))
    with pytest.raises(ValueError, match=r"Article\.slug is a stored property, which computes its value"):
        await articles.update(article, bsonic.F("slug").set("x"))
    with pytest.raises(TypeError, match="with a pipeline"):
        await articles.update(article, bsonic.raw_pipeline([{"$set": {"title": "B"}}]))


def test_changed_of_a_new_instance_is_every_field_it_holds() -> None:
    article = Article(title="Hello")
    assert bsonic.changed(article) == {"id", "title", "tags", "views", "slug", "tag_count"}
    with pytest.raises(TypeError, match="changed\\(\\) takes an instance of a model"):
        bsonic.changed(object())  # type: ignore[arg-type]


def test_changed_of_a_read_instance_is_what_save_would_write() -> None:
    article = loaded(Article, {"_id": bsonic.ObjectId(), "title": "A", "tags": [], "views": 0, "slug": "a", "n": 0})
    assert bsonic.changed(article) == frozenset()
    article.views = 3
    assert bsonic.changed(article) == {"views"}
    article.title = "B"
    assert bsonic.changed(article) == {"views", "title", "slug"}
    article.tags.append("x")
    assert bsonic.changed(article) == {"views", "title", "slug", "tags", "tag_count"}


def test_embedded_documents_refuse_stored_properties() -> None:
    with pytest.raises(TypeError, match=r"Address\.label: bsonic\.stored stores a property of a model"):

        class Address(bsonic.Document):
            city: Attr[str]

            @bsonic.stored
            def label(self) -> str:
                return self.city

    class Place(BaseModel):
        city: str

        @computed_field
        @bsonic.stored
        def label(self) -> str:
            return self.city

    with pytest.raises(TypeError, match=r"Place\.label: bsonic\.stored stores a property of a model"):

        class Visit(bsonic.PydanticModel, collection="visits"):
            place: Place


class Payment(bsonic.Model, collection="payments"):
    amount: Attr[int]


class CardPayment(Payment, entity="card"):
    last4: Attr[str]

    @bsonic.stored
    def masked(self) -> str:
        return f"**** {self.last4}"


async def test_writes_of_a_base_refuse_the_stored_properties_of_its_subclasses() -> None:
    payments = bsonic.Client(URI).model(Payment)
    by_id = r"of Payment: the stored properties of CardPayment \(masked\) are computed from the document"
    with pytest.raises(ValueError, match=rf"update\(\) by id {by_id}"):
        await payments.update(bsonic.ObjectId(), Payment.amount.increment())
    with pytest.raises(ValueError, match=rf"update_many\(\) {by_id}"):
        await payments.update_many(Payment.amount > 1, Payment.amount.increment())
    with pytest.raises(ValueError, match=rf"find_one_and_update\(\) {by_id}"):
        await payments.find_one_and_update(Payment.amount > 1, Payment.amount.increment())
    with pytest.raises(ValueError, match=rf"get_or_create\(\) {by_id}"):
        await payments.get_or_create(Payment.id == bsonic.ObjectId(), amount=1)


class Renamed(bsonic.Model, collection="renamed"):
    headline: Attr[str] = field(read_names=("title",))

    @bsonic.stored
    def slug(self) -> str:
        return slugify(self.headline)


def test_a_stored_property_of_a_field_under_an_old_key_is_computed_from_the_document_as_read() -> None:
    renamed = loaded(Renamed, {"_id": bsonic.ObjectId(), "title": "Old Key", "slug": "old-key"})
    assert renamed.slug == "old-key"
    assert bsonic.changed(renamed) == {"headline"}  # written under its stored name


class Ledger(bsonic.Model, collection="ledgers"):
    totals: Attr[dict[str, int]] = field(default_factory=dict)
    entries: Attr[list[int]] = field(default_factory=list)

    @bsonic.stored
    def total(self) -> int:
        return sum(self.totals.values()) + sum(self.entries)


async def test_an_update_of_a_dict_key_of_digits_computes_the_stored_properties() -> None:
    async with bsonic.testing.memory_client() as client:
        ledger = await Ledger.create(client, totals={"2023": 1}, entries=[10])
        await ledger.update(Ledger.totals["2024"].set(5))  # a key, not an element: computed
        stored = await client.model(Ledger).collection.find_one({"_id": ledger.id})
        assert stored is not None
        assert (stored["totals"], stored["total"]) == ({"2023": 1, "2024": 5}, 16)
        with pytest.raises(ValueError, match=r"bsonic cannot compute what entries\.0 stores"):
            await ledger.update(Ledger.entries[0].set(20))  # an element of an array: refused
