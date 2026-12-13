"""Indexes and shard keys declared on models: names, partial filters and refusals, before any request."""

from __future__ import annotations

import re
import sys
import types
from datetime import datetime, timedelta
from typing import Any, ClassVar, Literal, override

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field, geo
from bsonic._schema import schema_of
from bsonic.indexes import DeclaredIndex, model_indexes, shard_key_of

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Review(bsonic.Document):
    author: Attr[str]
    stars: Attr[int] = field(default=5)


class Place(bsonic.Model, collection="places"):
    name: Attr[str]
    kind: Attr[str]
    rating: Attr[float] = field(default=0.0)
    email: Attr[str] = field(default="", unique=True, stored_name="mail")
    handle: Attr[str | None] = field(default=None, unique=True)
    code: Attr[int | str | None] = field(default=None, unique=True)
    tag: Attr[str] = field(default="", index=True)
    expires: Attr[datetime | None] = bsonic.ttl(default=None)
    reviews: Attr[list[Review]] = field(default_factory=list)

    by_kind_rating = bsonic.Index("kind", bsonic.desc("rating"))
    open_only = bsonic.Index("rating", partial_filter=F("kind") == "open")
    by_author = bsonic.Index("reviews.author")
    forget = bsonic.Index("name", expire_after=timedelta(days=90), name="forget_names")
    by_name = bsonic.Index("name", collation={"locale": "en", "strength": 2})
    typed: ClassVar = bsonic.Index("kind", "name", unique=True)


class Payment(bsonic.Model, collection="payments", type_attribute="kind"):
    amount: Attr[int]
    note: Attr[str | None] = field(default=None, unique=True)


class Card(Payment, entity="card"):
    last4: Attr[str] = field(unique=True)
    holder: Attr[str | None] = field(default=None, unique=True)


class Visa(Card, entity="visa"):
    pass


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[ObjectId]
    number: Attr[int]
    total: Attr[int] = field(default=0)

    shard_key = bsonic.ShardKey("customer_id", "id")
    per_customer = bsonic.Index("customer_id", "id", "number", unique=True)


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def declared(model: type[bsonic.Model]) -> dict[str, DeclaredIndex]:
    return {index.declared_by: index for index in model_indexes(model)}


# ---- Index and its keys --------------------------------------------------------------------------


def test_index_keys_are_names_pairs_a_mapping_or_a_list_of_pairs() -> None:
    assert bsonic.Index("a", bsonic.desc("b"), bsonic.hashed("c")).keys == (("a", 1), ("b", -1), ("c", "hashed"))
    assert bsonic.Index({"a": 1, "b": -1}).keys == (("a", 1), ("b", -1))
    assert bsonic.Index([("a", 1), ("b", "text")]).keys == (("a", 1), ("b", "text"))
    assert bsonic.Index(("loc", "2dsphere")).to_core()["keys"] == {"loc": "2dsphere"}
    assert bsonic.Index("a", partial_filter=F("a") > 1).to_core()["partial_filter"] == {"a": {"$gt": 1}}


@pytest.mark.parametrize(
    ("make", "error", "message"),
    [
        (lambda: bsonic.Index(), ValueError, "an index needs at least one key"),
        (lambda: bsonic.Index("a", ("b", 2)), ValueError, "the kind of index key 'b' must be 1, -1"),
        (lambda: bsonic.Index("a", ("b", True)), ValueError, "the kind of index key 'b'"),
        (lambda: bsonic.Index("a", "a"), ValueError, "index key 'a' is given twice"),
        (lambda: bsonic.Index(""), ValueError, "an index key needs a field name"),
        (lambda: bsonic.Index(3), TypeError, "index keys are field names or"),  # type: ignore[arg-type]
        (lambda: bsonic.Index("a", unique=1), TypeError, "unique must be a bool"),  # type: ignore[arg-type]
        (lambda: bsonic.Index("a", partial_filter=3), TypeError, "partial_filter must be a filter or a condition"),  # type: ignore[arg-type]
        (lambda: bsonic.Index("a", collation="en"), TypeError, "collation must be a mapping"),  # type: ignore[arg-type]
        (lambda: bsonic.desc(3), TypeError, "desc() takes a field name"),  # type: ignore[arg-type]
        (lambda: bsonic.hashed(""), TypeError, "hashed() takes a field name"),
        (lambda: bsonic.text(""), TypeError, "text() takes a field name"),
        (lambda: bsonic.geosphere(3), TypeError, "geosphere() takes a field name"),  # type: ignore[arg-type]
        (lambda: bsonic.Index("a", weights={"a": 2}), ValueError, "weights= is an option of text indexes"),
        (lambda: bsonic.Index("a", default_language="french"), ValueError, "default_language= is an option of text"),
        (
            lambda: bsonic.Index(bsonic.text("a"), weights={"a": 100_000}),
            ValueError,
            "the weight of 'a' must be from 1 to 99999, got 100000",
        ),
        (lambda: bsonic.Index(bsonic.text("a"), weights={"a": 1.5}), TypeError, "the weight of 'a' must be an int"),  # type: ignore[dict-item]
        (lambda: bsonic.Index(bsonic.text("a"), weights=["a"]), TypeError, "weights must be a mapping"),  # type: ignore[arg-type]
        (
            lambda: bsonic.Index(bsonic.text("a"), default_language="klingon"),
            ValueError,
            "default_language must be a language of MongoDB's text search",
        ),
        (
            lambda: bsonic.Index(bsonic.text("a"), language_override="meta.lang"),
            ValueError,
            "language_override must be the name of a top-level field",
        ),
        (lambda: bsonic.ShardKey("a", bsonic.desc("b")), ValueError, "shard key 'b' must be ranged (1) or hashed"),  # type: ignore[arg-type]
        (
            lambda: bsonic.ShardKey(bsonic.hashed("a"), bsonic.hashed("b")),
            ValueError,
            "a shard key has at most one hashed field",
        ),
    ],
)
def test_index_and_shard_key_refuse_what_mongodb_would(make: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=re.escape(message)):
        make()


def test_indexes_annotated_as_class_variables_are_declared() -> None:
    # pydantic's mypy plugin refuses a pydantic model's class attribute without an annotation, so
    # the guides give a PydanticModel's indexes as ClassVar[bsonic.Index] (#624): they are declared
    # as the bare form is, and pydantic makes no field of them.
    class Shipment(bsonic.PydanticModel, collection="shipments_class_vars"):
        customer: str
        total: int = 0

        by_customer: ClassVar[bsonic.Index] = bsonic.Index("customer", bsonic.desc("total"))
        by_total = bsonic.Index("total")
        shard_key: ClassVar[bsonic.ShardKey] = bsonic.ShardKey("customer")

    class Parcel(bsonic.Model, collection="parcels_class_vars"):
        customer: Attr[str]

        by_customer: ClassVar[bsonic.Index] = bsonic.Index("customer", unique=True)

    assert [(index.name, index.keys) for index in model_indexes(Shipment)] == [
        ("customer_1_total_-1", (("customer", 1), ("total", -1))),
        ("total_1", (("total", 1),)),
    ]
    assert list(Shipment.model_fields) == ["id", "customer", "total"]
    assert shard_key_of(Shipment) is Shipment.shard_key
    assert [(index.name, index.unique) for index in model_indexes(Parcel)] == [("customer_1", True)]
    assert isinstance(Shipment.by_customer, bsonic.Index)  # the class attribute names it: query.hint(...)


def test_key_helpers_given_a_path_name_the_field_and_desc_the_paths_own_sort() -> None:
    class Ranked(bsonic.PydanticModel, collection="ranked"):
        age: int = 0

    cases = [
        (
            lambda: bsonic.desc(bsonic.attr(Ranked.age)),  # type: ignore[arg-type]
            "desc() takes a field name (an index key: bsonic.desc('age')), got the path Ranked.age: to sort by it, "
            "write bsonic.attr(Ranked.age).desc()",
        ),
        (
            lambda: bsonic.desc(Place.reviews.author),  # type: ignore[arg-type]
            "desc() takes a field name (an index key: bsonic.desc('reviews.author')), got the path "
            "Place.reviews.author: to sort by it, write Place.reviews.author.desc()",
        ),
        (
            lambda: bsonic.hashed(Order.number),  # type: ignore[arg-type]
            "hashed() takes a field name, got the path Order.number: write bsonic.hashed('number')",
        ),
    ]
    for make, message in cases:
        with pytest.raises(TypeError) as caught:
            make()
        assert str(caught.value) == message


# ---- names and partial filters -------------------------------------------------------------------


def test_indexes_take_mongodb_names_and_stored_paths() -> None:
    indexes = declared(Place)
    assert indexes["Place.email"].name == "mail_1"
    assert indexes["Place.email"].keys == (("mail", 1),)
    assert indexes["Place.email"].fields == ("email",)
    assert indexes["Place.email"].unique
    assert indexes["Place.tag"].name == "tag_1"
    assert not indexes["Place.tag"].unique
    assert indexes["Place.expires"].name == "expires_1"
    assert indexes["Place.expires"].expire_after == 0
    assert indexes["Place.by_kind_rating"].name == "kind_1_rating_-1"
    assert indexes["Place.by_author"].name == "reviews.author_1"
    assert indexes["Place.forget"].name == "forget_names"  # a name given is kept
    assert indexes["Place.forget"].expire_after == 90 * 86400
    assert indexes["Place.typed"].name == "kind_1_name_1"
    assert len(indexes) == 11


def test_a_unique_optional_epoch_millis_field_indexes_only_the_documents_that_have_one() -> None:
    class Login(bsonic.Model, collection="logins"):
        user: Attr[str]
        last_seen: Attr[datetime | None] = field(default=None, unique=True, codec=bsonic.EpochMillisCodec())

    index = declared(Login)["Login.last_seen"]
    assert index.unique
    # Stored as a number, so two documents without one (null) do not collide.
    assert index.partial_filter == {"last_seen": {"$type": ["double", "int", "long"]}}


class Tag:
    """A class stored by the codec of its type (``__bsonic_codec__``), as a string."""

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
    def encode(self, value: Tag) -> str:
        return value.name

    @override
    def decode(self, value: object) -> Tag:
        return Tag(str(value))


Tag.__bsonic_codec__ = TagCodec()

#: Every BSON type but null and undefined: what a value of a codec or of ``Any`` may be stored as.
VALUE_TYPES = [
    "array",
    "binData",
    "bool",
    "date",
    "dbPointer",
    "decimal",
    "double",
    "int",
    "javascript",
    "javascriptWithScope",
    "long",
    "maxKey",
    "minKey",
    "object",
    "objectId",
    "regex",
    "string",
    "symbol",
    "timestamp",
]


def test_a_unique_optional_or_array_field_of_values_of_any_type_indexes_only_the_documents_that_have_one() -> None:
    class Labelled(bsonic.Model, collection="labelled"):
        tag: Attr[Tag | None] = field(default=None, unique=True)
        tags: Attr[list[Tag]] = field(default_factory=list, unique=True)
        own: Attr[Tag | None] = field(default=None, unique=True, codec=TagCodec())
        anything: Attr[Any] = field(default=None, unique=True)
        required: Attr[Tag] = field(default_factory=lambda: Tag("x"), unique=True)

    indexes = declared(Labelled)
    # A codec stores any value, so the filter names every type but null.
    assert indexes["Labelled.tag"].partial_filter == {"tag": {"$type": VALUE_TYPES}}
    assert indexes["Labelled.own"].partial_filter == {"own": {"$type": VALUE_TYPES}}
    assert indexes["Labelled.anything"].partial_filter == {"anything": {"$type": VALUE_TYPES}}
    # An array's elements may be arrays (a codec that stores a list), which only "array" matches,
    # and "array" matches an empty array too: the index takes the arrays with a first element.
    assert indexes["Labelled.tags"].partial_filter == {"tags.0": {"$exists": True}}
    assert indexes["Labelled.required"].partial_filter is None  # every document has one
    # Equalities add the filter, so that the query planner can use the partial index.
    assert (Labelled.tag == Tag("a")).to_filter() == {"tag": {"$eq": "a", "$type": VALUE_TYPES}}
    assert Labelled.tags.contains(Tag("a")).to_filter() == {
        "$and": [{"tags": {"$eq": "a"}}, {"tags.0": {"$exists": True}}]
    }
    assert (Labelled.tag == None).to_filter() == {"tag": {"$eq": None}}  # noqa: E711


def test_a_partial_filter_or_a_collation_adds_a_hash_to_the_name() -> None:
    indexes = declared(Place)
    handle = indexes["Place.handle"]
    assert re.fullmatch(r"handle_1_[0-9a-f]{8}", handle.name)
    assert handle.partial_filter == {"handle": {"$type": "string"}}
    assert indexes["Place.code"].partial_filter == {"code": {"$type": ["int", "long", "string"]}}
    open_only = indexes["Place.open_only"]
    assert re.fullmatch(r"rating_1_[0-9a-f]{8}", open_only.name)
    assert open_only.partial_filter == {"kind": {"$eq": "open"}}
    by_name = indexes["Place.by_name"]
    assert re.fullmatch(r"name_1_[0-9a-f]{8}", by_name.name)
    assert by_name.collation == {"locale": "en", "strength": 2}
    assert len({handle.name, open_only.name, by_name.name, indexes["Place.code"].name}) == 4
    # The hash depends on the options alone, so the name is the same in every process.
    assert model_indexes(Place) == model_indexes(Place)


class Address(bsonic.Document):
    city: Attr[str]
    zip: Attr[str | None] = field(default=None)


class Profile(bsonic.Model, collection="profiles"):
    home: Attr[Address]
    work: Attr[Address | None] = field(default=None)
    reviews: Attr[list[Review]] = field(default_factory=list)
    aliases: Attr[list[str]] = field(default_factory=list, unique=True)

    by_home_city = bsonic.Index("home.city", unique=True)
    by_home_zip = bsonic.Index("home.zip", unique=True)
    by_work_city = bsonic.Index("work.city", unique=True)
    by_reviewer = bsonic.Index("reviews.author", unique=True)
    by_work_city_and_home = bsonic.Index("work.city", "home.city", unique=True)


def test_unique_keys_that_a_document_can_lack_index_only_the_documents_with_a_value() -> None:
    # A unique index takes a document without a value for null, once (the field missing or null,
    # an empty array on the way): those documents stay out of the index.
    indexes = declared(Profile)
    assert indexes["Profile.by_home_city"].partial_filter is None  # every document has one
    assert indexes["Profile.by_home_city"].name == "home.city_1"
    assert indexes["Profile.by_home_zip"].partial_filter == {"home.zip": {"$type": "string"}}
    assert indexes["Profile.by_work_city"].partial_filter == {"work.city": {"$type": "string"}}
    assert re.fullmatch(r"work\.city_1_[0-9a-f]{8}", indexes["Profile.by_work_city"].name)
    assert indexes["Profile.by_reviewer"].partial_filter == {"reviews.author": {"$type": "string"}}
    assert indexes["Profile.aliases"].partial_filter == {"aliases": {"$type": "string"}}  # the elements' types
    assert indexes["Profile.by_work_city_and_home"].partial_filter == {"work.city": {"$type": "string"}}


def test_equalities_on_such_keys_add_the_type_where_it_changes_no_result() -> None:
    assert (Profile.work.city == "Oslo").to_filter() == {"work.city": {"$eq": "Oslo", "$type": "string"}}
    assert (Profile.home.city == "Oslo").to_filter() == {"home.city": {"$eq": "Oslo"}}
    assert (Profile.reviews.author == "Ada").to_filter() == {"reviews.author": {"$eq": "Ada", "$type": "string"}}
    assert Profile.aliases.contains("ada").to_filter() == {"aliases": {"$eq": "ada", "$type": "string"}}
    # An array value has none of the elements' types: [] would match nothing with them.
    assert (Profile.aliases == []).to_filter() == {"aliases": {"$eq": []}}
    assert (Profile.aliases == ["ada"]).to_filter() == {"aliases": {"$eq": ["ada"]}}


def test_index_options_on_fields_of_embedded_documents_are_refused() -> None:
    with pytest.raises(TypeError, match=re.escape('declare bsonic.Index("<field>.city", unique=True) on the models')):

        class Unique(bsonic.Document):
            city: Attr[str] = field(unique=True)

    with pytest.raises(TypeError, match=re.escape("Indexed.city: field(index=True) declares an index")):

        class Indexed(bsonic.Document):
            city: Attr[str] = field(index=True)

    with pytest.raises(TypeError, match=re.escape('bsonic.Index("<field>.expires", expire_after=0)')):

        class Expiring(bsonic.Document):
            expires: Attr[datetime | None] = bsonic.ttl(default=None)


def test_abstract_documents_declare_indexed_fields_for_the_models_that_inherit_them() -> None:
    class Stamped(bsonic.Document, abstract=True):
        slug: Attr[str] = field(unique=True)

    class Page(Stamped, bsonic.Model, collection="pages"):
        title: Attr[str]

    assert [(index.name, index.unique) for index in model_indexes(Page)] == [("slug_1", True)]

    with pytest.raises(TypeError, match=re.escape("Tag.slug: field(unique=True), which Tag inherits from Stamped")):

        class Tag(Stamped):
            label: Attr[str] = field(default="")

    class Label(Stamped):  # redeclared without the index
        slug: Attr[str] = field()

    assert Label(slug="a").slug == "a"


def test_the_indexes_of_a_subclass_cover_its_entities() -> None:
    indexes = declared(Payment)
    assert indexes["Payment.note"].partial_filter == {"note": {"$type": "string"}}
    assert indexes["Card.last4"].partial_filter == {"kind": {"$in": ["card", "visa"]}}
    assert indexes["Card.holder"].partial_filter == {"holder": {"$type": "string"}, "kind": {"$in": ["card", "visa"]}}
    assert indexes["Card.last4"].model is Card
    assert "Visa.last4" not in indexes  # declared by Card, which lists it
    assert declared(Visa) == indexes  # any class of the collection gives them all


def test_the_shard_key_gets_an_index_unless_another_starts_with_it() -> None:
    class Ranged(bsonic.Model, collection="ranged"):
        tenant: Attr[str]
        shard_key = bsonic.ShardKey("tenant", "id")

    class Hashed(bsonic.Model, collection="hashed"):
        tenant: Attr[str]
        shard_key = bsonic.ShardKey(bsonic.hashed("tenant"))
        by_tenant = bsonic.Index("tenant")

    assert [index.name for index in model_indexes(Ranged)] == ["tenant_1__id_1"]
    assert [index.name for index in model_indexes(Hashed)] == ["tenant_1", "tenant_hashed"]
    assert [index.name for index in model_indexes(Order)] == ["customer_id_1__id_1_number_1"]


# ---- refusals when the class is created ----------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"by": bsonic.Index("nmae")}, "M.by: M has no field 'nmae'; did you mean 'name'?"),
        ({"by": bsonic.Index("name.first")}, "M.by: "),
        ({"by": bsonic.Index(("name", "2d"))}, "model indexes take no 2d keys"),
        (
            {"by": bsonic.Index(bsonic.text("name"), bsonic.hashed("other"))},
            "an index has one kind of hashed, text keys",
        ),
        ({"by": bsonic.Index(bsonic.text("name"), unique=True)}, "a text index cannot be unique"),
        ({"by": bsonic.Index(bsonic.geosphere("name"), expire_after=5)}, "a 2dsphere index cannot be a TTL index"),
        ({"by": bsonic.Index(bsonic.text("name"), collation={"locale": "en"})}, "text indexes take no collation"),
        (
            {"by": bsonic.Index(bsonic.text("name"), "id", bsonic.text("other"))},
            "the text keys of an index are side by side",
        ),
        (
            {"by": bsonic.Index(bsonic.text("name"), weights={"other": 2})},
            "weights= names 'other', which is no text key of the index",
        ),
        (
            {"a": bsonic.Index(bsonic.text("name")), "b": bsonic.Index(bsonic.text("other"))},
            "M.b: a collection has one text index, and M.a declares one already",
        ),
        (
            {"by": bsonic.Index(bsonic.geosphere("name"))},
            "bsonic.geosphere('name') indexes GeoJSON values, and M.name is str",
        ),
        ({"by": bsonic.Index(bsonic.hashed("name"), bsonic.hashed("other"))}, "an index has at most one hashed key"),
        ({"by": bsonic.Index(bsonic.hashed("name"), unique=True)}, "hashed indexes cannot be unique"),
        ({"by": bsonic.Index("name", sparse=True)}, "model indexes have no sparse="),
        ({"by": bsonic.Index("name", "other", expire_after=10)}, "a TTL index (expire_after=) has one key"),
        ({"by": bsonic.Index("id", expire_after=10)}, "a TTL index cannot be on the id"),
        ({"by": bsonic.Index("name", expire_after=2**31)}, "expire_after is at most 2147483647 seconds"),
        ({"by": bsonic.Index("name", partial_filter={"name": {"$ne": "a"}})}, "partial filters take equality"),
        ({"by": bsonic.Index("name", partial_filter={"name": {"$exists": False}})}, "$exists: true only"),
        ({"by": bsonic.Index("name", partial_filter={"$nor": [{"name": "a"}]})}, "partial filters cannot use $nor"),
        (
            {"by": bsonic.Index("name", partial_filter={"$or": [{"$and": [{"name": "a"}]}]})},
            "a partial filter takes $and at its top level only",
        ),
        ({"a": bsonic.Index("name"), "b": bsonic.Index("name")}, "the index name_1 is declared twice"),
        ({"by": bsonic.Index(*(f"f{n}" for n in range(33)))}, "an index has at most 32 keys"),
        ({"key": bsonic.ShardKey("nmae")}, "the shard key names 'nmae', which is not a field; did you mean 'name'?"),
        ({"a": bsonic.ShardKey("name"), "b": bsonic.ShardKey("other")}, "a model has one shard key"),
        (
            {"key": bsonic.ShardKey("other"), "by": bsonic.Index("name", unique=True)},
            "MongoDB cannot enforce the unique index name_1 across shards; a unique index must start with the "
            "shard key (other)",
        ),
    ],
)
def test_models_refuse_indexes_that_mongodb_would(body: dict[str, Any], message: str) -> None:
    namespace: dict[str, Any] = {"__annotations__": {"name": "Attr[str]", "other": "Attr[str]"}, **body}
    namespace["__module__"] = __name__
    with pytest.raises(TypeError, match=re.escape(message)):
        type(bsonic.Model)("M", (bsonic.Model,), namespace, collection="m")


def test_more_indexes_than_mongodb_allows_are_refused() -> None:
    namespace: dict[str, Any] = {
        "__annotations__": {f"f{n}": "Attr[int]" for n in range(64)},
        **{f"f{n}": field(default=0, index=True) for n in range(64)},
        "__module__": __name__,
    }
    with pytest.raises(TypeError, match="64 indexes are declared on its collection; MongoDB allows 64 with the _id"):
        type(bsonic.Model)("Many", (bsonic.Model,), namespace, collection="many")


def test_indexes_and_shard_keys_belong_on_models() -> None:
    with pytest.raises(TypeError, match="indexes are declared on models, not on embedded documents"):

        class Embedded(bsonic.Document):
            name: Attr[str]
            by_name = bsonic.Index("name")

    with pytest.raises(TypeError, match="shard keys are declared on models"):

        class Shard(bsonic.Document):
            name: Attr[str]
            key = bsonic.ShardKey("name")

    class Root(bsonic.Model, collection="roots"):
        amount: Attr[int]

    with pytest.raises(TypeError, match="the shard key is declared on the class that declares the collection"):

        class Sub(Root, entity="sub"):
            key = bsonic.ShardKey("amount")


def test_shard_key_fields_are_immutable_in_that_model_only() -> None:
    class Tenanted(bsonic.Model, abstract=True):
        tenant: Attr[str]

    class Sharded(Tenanted, collection="sharded"):
        shard_key = bsonic.ShardKey("tenant")

    class Unsharded(Tenanted, collection="unsharded"):
        pass

    assert schema_of(Sharded).fields["tenant"].info.immutable
    assert not schema_of(Unsharded).fields["tenant"].info.immutable
    with pytest.raises(ValueError, match=re.escape("cannot change once stored (tenant is immutable=True)")):
        Sharded.tenant.set("other")
    Unsharded.tenant.set("other")


# ---- equality on optional unique fields ------------------------------------------------------------


def test_equality_on_an_optional_unique_field_adds_the_type_of_its_partial_index() -> None:
    assert (Place.handle == "ada").to_filter() == {"handle": {"$eq": "ada", "$type": "string"}}
    assert (Place.code == 3).to_filter() == {"code": {"$eq": 3, "$type": ["int", "long", "string"]}}
    assert (Place.handle == None).to_filter() == {"handle": {"$eq": None}}  # noqa: E711
    assert (Place.email == "a").to_filter() == {"mail": {"$eq": "a"}}  # required: its index has every document
    assert (Place.name == "a").to_filter() == {"name": {"$eq": "a"}}
    assert (Card.holder == "Ada").to_filter() == {"holder": {"$eq": "Ada", "$type": "string"}}
    assert (Visa.holder == "Ada").to_filter() == {"holder": {"$eq": "Ada", "$type": "string"}}
    assert (Payment.note == "n").to_filter() == {"note": {"$eq": "n", "$type": "string"}}


def test_equality_before_a_class_an_annotation_names_is_defined_adds_the_type_once_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = types.ModuleType("bsonic_test_forward")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    namespace = module.__dict__
    namespace.update(bsonic=bsonic, Attr=Attr, field=field)
    exec(
        """
from __future__ import annotations

class Person(bsonic.Model, collection="people"):
    handle: Attr[str | None] = field(default=None, unique=True)

class Owner(Person, entity="owner"):
    pet: Attr[Pet | None] = None
""",
        namespace,
    )
    person = namespace["Person"]
    assert (person.handle == "ada").to_filter() == {"handle": {"$eq": "ada"}}  # Owner's indexes are not known yet
    exec("class Pet(bsonic.Document):\n    name: Attr[str]\n", namespace)
    assert (person.handle == "ada").to_filter() == {"handle": {"$eq": "ada", "$type": "string"}}


# ---- repositories --------------------------------------------------------------------------------


async def test_get_or_create_refuses_filters_that_could_create_two_documents(client: bsonic.Client) -> None:
    places = client.model(Place)
    choices = "email; handle; code; kind and name; id"
    with pytest.raises(TypeError, match=re.escape(f"one of its unique indexes ({choices})")):
        await places.get_or_create(Place.name == "a", kind="b")
    with pytest.raises(TypeError, match="one of its unique indexes"):
        await places.get_or_create((Place.email == "a") & (Place.rating > 1), name="a", kind="b")
    with pytest.raises(TypeError, match="one of its unique indexes"):
        await places.get_or_create(Place.kind == "a", name="a")  # part of kind_1_name_1
    with pytest.raises(TypeError, match="one of its unique indexes"):
        await places.get_or_create((Place.email == "a") | (Place.email == "b"), name="a", kind="b")
    with pytest.raises(ValueError, match="the filter compares handle with None"):
        await places.get_or_create(Place.handle == None, name="a", kind="b")  # noqa: E711
    with pytest.raises(TypeError, match=re.escape("got nmae=, which is not a field; did you mean name=?")):
        await places.get_or_create(Place.email == "a", nmae="a", kind="b")
    with pytest.raises(ValueError, match="email has its value from the filter; leave out email="):
        await places.get_or_create(Place.email == "a", email="b", name="a", kind="b")
    with pytest.raises(ValueError, match="would create a document without kind"):
        await places.get_or_create(Place.email == "a", name="a")
    # A subclass's unique index covers its entities only, not the documents of the root class.
    with pytest.raises(TypeError, match=re.escape("(note; id)")):
        await client.model(Payment).get_or_create(Payment.amount == 1)
    with pytest.raises(TypeError, match=re.escape("(note; last4; holder; id)")):
        await client.model(Visa).get_or_create(Visa.amount == 1)


class Basket(bsonic.Model, collection="baskets"):
    """Unique list fields, whose indexes' partial filters differ by the type of their elements."""

    skus: Attr[list[str | None]] = field(default_factory=list, unique=True)
    items: Attr[list[Any]] = field(default_factory=list, unique=True)
    anything: Attr[Any] = field(default=0, unique=True)
    rows: Attr[list[list[int]]] = field(default_factory=list, unique=True)
    owner: Attr[str] = field(default="")
    codes: Attr[list[str]] = field(default_factory=list)

    by_owner_codes = bsonic.Index("owner", "codes", unique=True)


async def test_get_or_create_refuses_lists_that_the_unique_index_leaves_out(client: bsonic.Client) -> None:
    baskets = client.model(Basket)
    refused = [
        (Basket.skus == [], "skus"),
        (Basket.skus == [None], "skus"),  # $type string: an element of nulls only is not a string
        (Basket.items == [], "items"),  # items.0 exists
        ((Basket.owner == "a") & (Basket.codes == []), "codes"),
    ]
    for condition, path in refused:
        with pytest.raises(ValueError, match=re.escape(f"the filter compares {path} with an empty list")):
            await baskets.get_or_create(condition)
    # What the index holds: get_or_create() takes it (checked without I/O through the index's types).
    from bsonic.repository import _held

    types = {path: index.types.get(path) for index in model_indexes(Basket) for path, _ in index.keys}
    assert _held(types["items"], [None])  # items.0 exists
    assert _held(types["anything"], [])  # $type names array
    assert _held(types["rows"], [])  # $type array: an array of arrays
    assert _held(types["skus"], ["a", None])
    assert types["owner"] is None  # every document has an owner: the index holds them all
    assert _held(types["owner"], "")
    assert not _held(types["skus"], [])
    assert not _held(types["items"], [])


async def test_calls_by_id_take_the_shard_key_as_keywords(client: bsonic.Client) -> None:
    orders = client.model(Order)
    with pytest.raises(TypeError, match=re.escape("get() of Order takes the fields of its shard key as keywords")):
        await orders.get(ObjectId(), customer=ObjectId())
    with pytest.raises(TypeError, match=re.escape("did you mean customer_id=?")):
        await orders.exists(ObjectId(), customer=ObjectId())
    with pytest.raises(TypeError, match="got customer_id=, but Place declares no shard key"):
        await client.model(Place).get(ObjectId(), customer_id=1)
    with pytest.raises(bsonic.ValidationError):
        await orders.get(ObjectId(), customer_id="not an id")
    order = Order(customer_id=ObjectId(), number=1)
    with pytest.raises(TypeError, match="takes its shard key from the instance"):
        await orders.update(order, Order.total.increment(), customer_id=ObjectId())
    with pytest.raises(TypeError, match="takes its shard key from the instance"):
        await orders.delete(order, customer_id=ObjectId())


def test_hint_takes_a_declared_index(client: bsonic.Client) -> None:
    places = client.model(Place)
    assert places.find().hint(Place.by_kind_rating)._hint == "kind_1_rating_-1"
    assert places.find().hint(Place.open_only)._hint == declared(Place)["Place.open_only"].name
    with pytest.raises(TypeError, match="hint\\(\\) takes an index declared on Place"):
        places.find().hint(bsonic.Index("kind"))
    with pytest.raises(TypeError, match="hint\\(\\) takes an index declared on Payment"):
        client.model(Payment).find().hint(Place.by_kind_rating)
    with pytest.raises(TypeError, match="got int"):
        places.find().hint(3)  # type: ignore[arg-type]


def test_unique_constraint_error_keeps_its_fields() -> None:
    error = bsonic.UniqueConstraintError("m", model=Place, fields=("email",), index="mail_1", value="a")
    assert (error.model, error.field, error.fields, error.index, error.value) == (
        Place,
        "email",
        ("email",),
        "mail_1",
        "a",
    )
    compound = bsonic.UniqueConstraintError("m", fields=("kind", "name"), index="kind_1_name_1", value={})
    assert compound.field is None
    assert isinstance(compound, bsonic.ConditionalCheckFailedError)
    assert issubclass(bsonic.IndexConflictError, bsonic.ServerError)


def test_missing_index_error_is_a_configuration_error_that_lists_the_indexes() -> None:
    import pickle

    entry = bsonic.IndexEntry("app.users", "email_1", {"email": 1})
    error = bsonic.MissingIndexError("User.email: the unique index email_1 does not exist", missing=[entry])
    assert isinstance(error, bsonic.ConfigurationError)
    assert (error.collection, error.index, error.missing) == ("app.users", "email_1", (entry,))
    assert str(error) == "User.email: the unique index email_1 does not exist"
    restored = pickle.loads(pickle.dumps(error))
    assert (type(restored), restored.missing, restored.index) == (bsonic.MissingIndexError, (entry,), "email_1")
    assert bsonic.MissingIndexError("none").index is None


async def test_verify_indexes_names_the_models_of_a_memory_client() -> None:
    from bsonic.testing import memory_client

    class Account(bsonic.Model, collection="verify_accounts"):
        email: Attr[str] = field(unique=True)
        nick: Attr[str] = field(default="", index=True)

    async with memory_client() as client:
        with pytest.raises(bsonic.MissingIndexError, match=r"Account\.email: the unique index email_1") as raised:
            await client.verify_indexes(Account)
        assert "nick" not in str(raised.value)
        with pytest.raises(bsonic.MissingIndexError, match=r"Account\.nick"):
            await client.verify_indexes(Account, strict=True)
        await client.ensure_indexes(Account)
        assert (await client.verify_indexes(Account, strict=True)).created == ()


# ---- the registry of declared models ------------------------------------------------------------


class Shelf(bsonic.Model, collection="shelves", abstract=True):
    label: Attr[str]


def test_declared_models_lists_the_concrete_models_in_definition_order() -> None:
    found = bsonic.declared_models(module=__name__)
    assert {Place, Payment, Card, Visa} <= set(found)
    assert found.index(Payment) < found.index(Card) < found.index(Visa)
    assert Shelf not in found  # abstract
    assert Review not in found  # an embedded document, not a model
    assert bsonic.Model not in found
    assert all(model.__module__ == __name__ for model in found)


def test_declared_models_filters_by_module_and_its_submodules() -> None:
    assert bsonic.declared_models(module=__name__)
    assert bsonic.declared_models(module=[__name__, "nothing.here"]) == bsonic.declared_models(module=__name__)
    assert bsonic.declared_models(module=__name__.rsplit(".", 1)[0])  # the package: its submodules count
    assert bsonic.declared_models(module=__name__[:-2]) == ()  # a prefix of a name is not the module
    assert bsonic.declared_models(module="nothing.here") == ()
    assert bsonic.declared_models(module=[]) == ()  # no module named: no models, not all of them
    assert bsonic.declared_models(module=()) == ()
    assert set(bsonic.declared_models(module=__name__)) <= set(bsonic.declared_models())


def test_models_defined_in_functions_are_left_out_unless_asked_for() -> None:
    def define() -> type:
        class Scratch(bsonic.Model, collection="scratch_registry"):
            note: Attr[str]

        return Scratch

    scratch = define()
    assert scratch not in bsonic.declared_models()
    assert scratch not in bsonic.declared_models(module=__name__)
    assert scratch in bsonic.declared_models(local=True)
    assert scratch in bsonic.declared_models(module=__name__, local=True)


def test_the_indexes_of_a_subclass_are_checked_when_it_is_defined() -> None:
    class Pet(bsonic.Model, collection="pets_checked_at_definition"):
        name: Attr[str] = field(default="")

    with pytest.raises(TypeError, match=r"Dog.by_nothing: Dog has no field 'nonexistent'"):

        class Dog(Pet, entity="dog"):
            by_nothing = bsonic.Index("nonexistent")

    class Cat(Pet, entity="cat"):  # the refused Dog is no subclass of Pet's: its index is not Cat's error
        by_name = bsonic.Index("name")

    assert [index.keys for index in model_indexes(Cat)] == [(("name", 1),)]


def test_the_indexes_of_a_pydantic_subclass_are_checked_when_it_is_defined() -> None:
    pytest.importorskip("pydantic")

    class Bird(bsonic.PydanticModel, collection="birds_checked_at_definition"):
        name: str = ""

    with pytest.raises(TypeError, match=r"has no field 'nonexistent'"):

        class Crow(Bird, entity="crow"):
            by_nothing = bsonic.Index("nonexistent")


def test_a_refused_model_class_still_held_is_no_declared_model() -> None:
    class Kennel(bsonic.Model, collection="kennels_refused"):
        name: Attr[str] = field(default="")

    with pytest.raises(TypeError, match=r"has no field 'nonexistent'") as refused:

        class Refused(Kennel, entity="refused"):
            by_nothing = bsonic.Index("nonexistent")

    held = refused.value  # the traceback holds the class: Python still lists it as a subclass
    assert [klass.__name__ for klass in type.__subclasses__(Kennel)] == ["Refused"]
    declared = bsonic.declared_models(local=True)
    assert Kennel in declared
    assert not any(model.__name__ == "Refused" for model in declared)
    del held


def test_pydantic_models_are_registered_too() -> None:
    pytest.importorskip("pydantic")

    class Pupil(bsonic.PydanticModel, collection="pupils_registry"):
        name: str

    assert Pupil in bsonic.declared_models(local=True)
    assert Pupil not in bsonic.declared_models()  # defined in a function


async def test_ensure_indexes_takes_every_declared_model_when_given_none() -> None:
    client = bsonic.Client(URI)
    with pytest.raises(TypeError, match="models or module="):
        await client.ensure_indexes(Place, module=__name__)
    with pytest.raises(TypeError, match="models or module="):
        await client.plan_indexes(Place, module=__name__)
    report = await bsonic.testing.memory_client().plan_indexes(module="no.such.module")  # nothing declared there
    assert report.created == ()


# ---- the index lint ---------------------------------------------------------------------------


def lint_of(model: type) -> dict[str, bsonic.IndexLint]:
    """The lint of a model's collection, by index name."""
    from bsonic.indexes import _shard_keys, lint_indexes

    return {lint.index: lint for lint in lint_indexes("app.things", model_indexes(model), _shard_keys(model))}


def test_an_index_that_starts_with_the_id_is_linted() -> None:
    class Thing(bsonic.Model, collection="lint_id_prefix"):
        number: Attr[int]
        by_id = bsonic.Index("id", "number")
        by_id_descending = bsonic.Index(bsonic.desc("id"), name="by_id_descending")
        by_number = bsonic.Index("number", "id")  # the id second is a different index
        by_id_hashed = bsonic.Index(bsonic.hashed("id"))  # what a hashed shard key needs

    found = lint_of(Thing)
    assert sorted(found) == ["by_id_descending", "_id_1_number_1"] or set(found) == {
        "_id_1_number_1",
        "by_id_descending",
    }
    compound = found["_id_1_number_1"]
    assert (compound.collection, compound.code, compound.other) == ("app.things", "id_prefix", None)
    assert "Thing.by_id: the index _id_1_number_1 starts with the id (id), which is unique already" in compound.message
    assert "allow='id_prefix'" in compound.message
    assert "duplicates the index every collection has on the id" in found["by_id_descending"].message


def test_the_message_names_the_field_that_is_the_id() -> None:
    class Sku(bsonic.Model, collection="lint_sku"):
        sku: Attr[str] = bsonic.id_field()
        stock: Attr[int]
        by_sku = bsonic.Index("sku", "stock")

    assert "starts with the id (sku)" in lint_of(Sku)["_id_1_stock_1"].message


def test_an_index_another_starts_with_is_redundant() -> None:
    class Thing(bsonic.Model, collection="lint_redundant"):
        a: Attr[int]
        b: Attr[int]
        c: Attr[int]
        short = bsonic.Index("a")
        long = bsonic.Index("a", "b")
        longer = bsonic.Index("a", "b", "c")
        other = bsonic.Index("b", "a")  # keys in another order: no prefix
        flipped = bsonic.Index(bsonic.desc("b"), "c")  # b descending: not a prefix of anything

    found = lint_of(Thing)
    assert set(found) == {"a_1", "a_1_b_1"}
    assert (found["a_1"].code, found["a_1"].other) == ("redundant", "a_1_b_1")
    assert (found["a_1_b_1"].code, found["a_1_b_1"].other) == ("redundant", "a_1_b_1_c_1")
    assert "Thing.short: the index a_1 is redundant: a_1_b_1 (Thing.long) starts with its keys" in found["a_1"].message
    assert "allow='redundant'" in found["a_1"].message


def test_one_key_is_read_in_either_direction_but_compound_directions_must_match() -> None:
    class Thing(bsonic.Model, collection="lint_directions"):
        a: Attr[int]
        b: Attr[int]
        down = bsonic.Index(bsonic.desc("a"))  # a_1_b_1 serves it: one key reads either way
        up_then_b = bsonic.Index("a", "b")
        b_down_a = bsonic.Index("b", bsonic.desc("a"))  # b_1_a_1_id_1 does not start with these directions
        b_a_id = bsonic.Index("b", "a", "id", name="b_a_id")

    assert set(lint_of(Thing)) == {"a_-1"}


def test_what_enforces_or_expires_or_differs_is_not_redundant() -> None:
    class Thing(bsonic.Model, collection="lint_not_redundant"):
        a: Attr[int]
        b: Attr[int]
        expires: Attr[datetime | None] = bsonic.ttl(default=None)
        unique_a = bsonic.Index("a", unique=True)  # enforces what the longer one does not
        filtered = bsonic.Index("b", partial_filter=F("a") > 0, name="filtered_b")
        collated = bsonic.Index("b", collation={"locale": "en"}, name="collated_b")
        hidden_a = bsonic.Index("a", hidden=True, name="hidden_a")  # being tried out for removal
        a_b = bsonic.Index("a", "b", name="a_b")
        b_a = bsonic.Index("b", "a", name="b_a")  # not filtered, not collated, so unlike the two above

    assert lint_of(Thing) == {}


def test_an_index_beside_a_hidden_one_is_not_redundant() -> None:
    class Thing(bsonic.Model, collection="lint_beside_hidden"):
        a: Attr[int]
        b: Attr[int]
        short = bsonic.Index("a", name="short")
        long = bsonic.Index("a", "b", hidden=True, name="long")  # the planner does not use it

    assert lint_of(Thing) == {}


def test_a_unique_index_makes_a_shorter_one_redundant_but_not_the_reverse() -> None:
    class Thing(bsonic.Model, collection="lint_unique_long"):
        a: Attr[int]
        b: Attr[int]
        short = bsonic.Index("a", name="short")
        long = bsonic.Index("a", "b", unique=True, name="long")
        keep = bsonic.Index("b", unique=True, name="keep")
        longer = bsonic.Index("b", "a", name="longer")

    assert set(lint_of(Thing)) == {"short"}


def test_allow_silences_a_lint_of_that_index_only() -> None:
    class Thing(bsonic.Model, collection="lint_allow"):
        a: Attr[int]
        b: Attr[int]
        short = bsonic.Index("a", name="short", allow="redundant")
        shorter = bsonic.Index("a", name="shorter")
        long = bsonic.Index("a", "b", name="long")
        by_id = bsonic.Index("id", "b", name="by_id", allow=("id_prefix",))
        by_id_too = bsonic.Index("id", "a", name="by_id_too", allow="redundant")  # another lint

    assert set(lint_of(Thing)) == {"shorter", "by_id_too"}


def test_the_index_of_a_shard_key_is_not_linted() -> None:
    class Sharded(bsonic.Model, collection="lint_sharded"):
        region: Attr[str]
        shard_key = bsonic.ShardKey("id", "region")  # bsonic creates the index (_id, region)

    assert lint_of(Sharded) == {}


def test_an_index_declared_for_the_shard_key_is_not_linted() -> None:
    class Sharded(bsonic.Model, collection="lint_sharded_explicit"):
        region: Attr[str]
        shard_key = bsonic.ShardKey("id", "region")
        supporting = bsonic.Index("id", "region")  # what bsonic would add: removing it changes nothing

    assert lint_of(Sharded) == {}

    class Other(bsonic.Model, collection="lint_sharded_other"):
        region: Attr[str]
        shard_key = bsonic.ShardKey("region")
        by_id = bsonic.Index("id", "region")  # not the shard key's index

    assert set(lint_of(Other)) == {"_id_1_region_1"}


def test_a_shard_key_on_the_id_alone_exempts_no_index() -> None:
    class ById(bsonic.Model, collection="lint_sharded_by_id"):
        region: Attr[str]
        shard_key = bsonic.ShardKey("id")  # the _id_ index supports it
        alone = bsonic.Index("id", name="alone")
        with_region = bsonic.Index("id", "region")

    assert set(lint_of(ById)) == {"alone", "_id_1_region_1"}


def test_the_indexes_of_fields_are_linted_too() -> None:
    class Thing(bsonic.Model, collection="lint_fields"):
        a: Attr[int] = field(index=True)
        pair = bsonic.Index("a", "id")

    found = lint_of(Thing)
    assert set(found) == {"a_1"}
    assert "Thing.a: the index a_1 is redundant" in found["a_1"].message
    assert "warnings.filterwarnings('ignore', category=bsonic.IndexWarning)" in found["a_1"].message


def test_a_subclass_index_is_scoped_to_its_entities() -> None:
    class Vehicle(bsonic.Model, collection="lint_vehicles", type_attribute="kind"):
        wheels: Attr[int]
        by_wheels = bsonic.Index("wheels")

    class Car(Vehicle, entity="car"):
        doors: Attr[int]
        by_wheels_doors = bsonic.Index("wheels", "doors")  # only cars: the filter differs from Vehicle's

    assert lint_of(Vehicle) == {}


def test_allow_is_checked_and_normalized() -> None:
    assert bsonic.Index("a").allow == ()
    assert bsonic.Index("a", allow="redundant").allow == ("redundant",)
    assert bsonic.Index("a", allow=["redundant", "id_prefix", "redundant"]).allow == ("redundant", "id_prefix")
    with pytest.raises(ValueError, match="allow= takes 'id_prefix' and 'redundant', got 'duplicate'"):
        bsonic.Index("a", allow="duplicate")  # type: ignore[arg-type]
    assert bsonic.Index("a", allow="redundant") != bsonic.Index("a")


async def test_ensure_and_plan_indexes_warn_and_report_and_still_create() -> None:
    class Thing(bsonic.Model, collection="lint_report"):
        a: Attr[int]
        b: Attr[int]
        short = bsonic.Index("a", name="short")
        long = bsonic.Index("a", "b", name="long")
        by_id = bsonic.Index("id", "b", name="by_id")
        quiet = bsonic.Index("b", name="quiet", allow="redundant")
        quieter = bsonic.Index("b", "a", name="quieter")

    async with bsonic.testing.memory_client() as client:
        with pytest.warns(bsonic.IndexWarning) as warned:
            planned = await client.plan_indexes(Thing)
        assert [(lint.index, lint.code) for lint in planned.warnings] == [
            ("short", "redundant"),
            ("by_id", "id_prefix"),
        ]
        assert sorted(str(warning.message) for warning in warned) == sorted(lint.message for lint in planned.warnings)
        assert all(warning.filename == __file__ for warning in warned)  # at the caller
        assert all(lint.collection.endswith(".lint_report") for lint in planned.warnings)
        assert await client.model(Thing).collection.list_indexes() == []  # nothing was created

        with pytest.warns(bsonic.IndexWarning) as warned:
            report = await client.ensure_indexes(Thing)
        assert report.warnings == planned.warnings
        assert all(warning.filename == __file__ for warning in warned)
        assert {entry.name for entry in report.created} == {"short", "long", "by_id", "quiet", "quieter"}  # all created

        with pytest.warns(bsonic.IndexWarning):
            assert (await client.ensure_indexes(Thing)).warnings == planned.warnings  # still, when nothing changes


async def test_the_warnings_filter_silences_them_all_and_the_report_still_lists_them() -> None:
    import warnings

    class Thing(bsonic.Model, collection="lint_filtered"):
        a: Attr[int]
        short = bsonic.Index("a", name="short")
        long = bsonic.Index("a", "id", name="long")

    async with bsonic.testing.memory_client() as client:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            warnings.filterwarnings("ignore", category=bsonic.IndexWarning)
            report = await client.ensure_indexes(Thing)
        assert [lint.index for lint in report.warnings] == ["short"]
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # unfiltered, a warning raises: what the lint tells you in a test run
            with pytest.raises(bsonic.IndexWarning, match="redundant"):
                await client.plan_indexes(Thing)


async def test_models_without_lint_give_no_warnings() -> None:
    import warnings

    class Clean(bsonic.Model, collection="lint_clean"):
        a: Attr[int]
        b: Attr[int]
        by_a = bsonic.Index("a")
        by_b_a = bsonic.Index("b", "a")

    async with bsonic.testing.memory_client() as client:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            report = await client.ensure_indexes(Clean)
        assert report.warnings == ()


# ---- text and 2dsphere indexes ---------------------------------------------------------------------


class Stop(bsonic.Document):
    name: Attr[str]
    location: Attr[geo.Point]


class Article(bsonic.Model, collection="articles"):
    title: Attr[str]
    body: Attr[str]
    tags: Attr[list[str]] = field(default_factory=list, stored_name="t")
    lang: Attr[Literal["english", "french"]] = field(default="english", stored_name="language")
    place: Attr[geo.Point | None] = field(default=None, stored_name="at")
    area: Attr[geo.Geometry | None] = field(default=None)
    stops: Attr[list[Stop]] = field(default_factory=list)

    search = bsonic.Index(bsonic.text("title"), bsonic.text("tags"), weights={"title": 10}, default_language="french")
    by_place = bsonic.Index(bsonic.geosphere("place"))
    by_area_title = bsonic.Index(bsonic.geosphere("area"), "title")
    by_stop = bsonic.Index(bsonic.geosphere("stops.location"))


def test_text_and_2dsphere_indexes_take_stored_names_and_mongodb_names() -> None:
    indexes = declared(Article)
    search = indexes["Article.search"]
    assert search.name == "title_text_t_text"
    assert search.keys == (("title", "text"), ("t", "text"))
    assert search.weights == {"title": 10, "t": 1}
    assert search.default_language == "french"
    assert search.language_override is None
    assert search.to_core()["weights"] == {"title": 10}  # weights of 1 are MongoDB's default
    assert indexes["Article.by_place"].name == "at_2dsphere"
    assert indexes["Article.by_area_title"].keys == (("area", "2dsphere"), ("title", 1))
    assert indexes["Article.by_stop"].keys == (("stops.location", "2dsphere"),)


def test_a_text_index_compares_as_listindexes_shows_it() -> None:
    from bsonic.indexes import differences

    search = declared(Article)["Article.search"]
    existing = {
        "key": {"_fts": "text", "_ftsx": 1},
        "name": "title_text_t_text",
        "weights": {"t": 1, "title": 10},
        "default_language": "french",
        "language_override": "language",
        "textIndexVersion": 3,
    }
    assert differences(search, existing) == []
    assert differences(search, {**existing, "weights": {"t": 1, "title": 5}}) == ["weights"]
    assert differences(search, {**existing, "default_language": "english"}) == ["default_language"]
    assert differences(search, {**existing, "language_override": "idiom"}) == ["language_override"]
    assert differences(search, {**existing, "key": {"t": 1, "_fts": "text", "_ftsx": 1}}) == ["key"]
    place = declared(Article)["Article.by_place"]
    assert differences(place, {"key": {"at": "2dsphere"}, "name": "at_2dsphere", "2dsphereIndexVersion": 3}) == []


class Stock(bsonic.Model, collection="stock"):
    sku: Attr[str]
    kind: Attr[str]
    count: Attr[int]

    of_kinds = bsonic.Index("sku", partial_filter=F("kind").is_in({"a", "b", "c", "d"}))
    over_five = bsonic.Index("count", partial_filter={"count": {"$gt": bsonic.Int64(5)}})


def test_a_partial_filter_compares_as_listindexes_shows_it() -> None:
    from bsonic.indexes import differences

    indexes = declared(Stock)
    of_kinds = indexes["Stock.of_kinds"]
    for kinds in (["a", "b", "c", "d"], ["d", "c", "b", "a"]):  # MongoDB takes them for the same filter (85)
        existing = {"key": {"sku": 1}, "name": "other", "partialFilterExpression": {"kind": {"$in": kinds}}}
        assert differences(of_kinds, existing) == []
    other = {"key": {"sku": 1}, "name": "other", "partialFilterExpression": {"kind": {"$in": ["a", "b"]}}}
    assert differences(of_kinds, other) == ["partialFilterExpression"]
    # listIndexes reads a long that fits in 32 bits back as an int.
    over_five = indexes["Stock.over_five"]
    existing = {"key": {"count": 1}, "name": over_five.name, "partialFilterExpression": {"count": {"$gt": 5}}}
    assert differences(over_five, existing) == []
    assert differences(over_five, {**existing, "partialFilterExpression": {"count": {"$gt": 6}}}) == [
        "partialFilterExpression"
    ]


def test_text_keys_are_on_text_fields() -> None:
    with pytest.raises(TypeError, match=re.escape("bsonic.text('count') indexes words, and M.count is int")):

        class M(bsonic.Model, collection="text_int"):
            count: Attr[int]
            by = bsonic.Index(bsonic.text("count"))


def test_2dsphere_keys_are_on_geo_fields_and_not_on_lists_of_them() -> None:
    class Ok(bsonic.Model, collection="geo_ok"):
        anything: Attr[Any]
        point: Attr[geo.Point] = field(codec=geo.GeometryCodec(geo.Point))
        by_anything = bsonic.Index(bsonic.geosphere("anything"))
        by_point = bsonic.Index(bsonic.geosphere("point"))

    assert len(model_indexes(Ok)) == 2
    with pytest.raises(TypeError, match=re.escape("M.points is list[Point], and MongoDB reads an array at a 2dsphere")):

        class M(bsonic.Model, collection="geo_list"):
            points: Attr[list[geo.Point]]
            by = bsonic.Index(bsonic.geosphere("points"))


def test_a_field_where_mongodb_reads_the_language_holds_only_its_languages() -> None:
    message = "N.language is stored as 'language', the text index's language_override (by default 'language')"
    with pytest.raises(TypeError, match=re.escape(message)):

        class N(bsonic.Model, collection="text_language"):
            title: Attr[str]
            language: Attr[str] = field(default="en-US")
            search = bsonic.Index(bsonic.text("title"))

    class Renamed(bsonic.Model, collection="text_language_renamed"):
        title: Attr[str]
        language: Attr[str] = field(default="en-US")
        idiom: Attr[Literal["en", "fr"] | None] = field(default=None, store_none=False)
        search = bsonic.Index(bsonic.text("title"), language_override="idiom")

    assert declared(Renamed)["Renamed.search"].language_override == "idiom"

    # MongoDB refuses a null there too (17261): an optional field leaves None out of the document.
    with pytest.raises(TypeError, match=re.escape("refuses to store a document whose value there is null")):

        class Nullable(bsonic.Model, collection="text_language_null"):
            title: Attr[str]
            language: Attr[Literal["english", "french"] | None] = field(default=None)
            search = bsonic.Index(bsonic.text("title"))


def test_the_language_field_of_a_subclass_sharing_the_collection_is_checked() -> None:
    class Post(bsonic.Model, collection="text_language_polymorphic"):
        title: Attr[str]
        search = bsonic.Index(bsonic.text("title"))

    message = "Translated.language is stored as 'language', the text index's language_override"
    with pytest.raises(TypeError, match=re.escape(message)):

        class Translated(Post, entity="translated"):
            language: Attr[str] = field(default="en-US")

    class Fine(Post, entity="fine"):
        language: Attr[Literal["english", "french"]] = field(default="english")

    assert declared(Fine)["Post.search"].language_override is None


def test_the_language_field_of_documents_on_a_text_key_path_is_checked() -> None:
    class Comment(bsonic.Document):
        body: Attr[str]
        language: Attr[str] = field(default="en-US")

    class Thread(bsonic.Model, collection="text_language_embedded"):
        title: Attr[str]
        comments: Attr[list[Comment]] = field(default_factory=list)

    message = "Comment.language is stored as 'language' in the documents at 'comments', on the path of the text key"
    with pytest.raises(TypeError, match=re.escape(message)):

        class Indexed(Thread, entity="indexed"):
            search = bsonic.Index(bsonic.text("comments.body"))

    class Remark(bsonic.Document):
        body: Attr[str]
        language: Attr[Literal["english", "none"] | None] = field(default=None)  # stored as null

    message = "Remark.language is stored as 'language' in the documents at 'remarks'"
    with pytest.raises(TypeError, match=re.escape(message)):

        class Remarked(bsonic.Model, collection="text_language_embedded_null"):
            remarks: Attr[list[Remark]] = field(default_factory=list)
            search = bsonic.Index(bsonic.text("remarks.body"))

    class Note(bsonic.Document):
        body: Attr[str]
        language: Attr[str] = field(default="en-US")

    class Noted(bsonic.Model, collection="text_language_embedded_other"):
        notes: Attr[list[Note]] = field(default_factory=list)
        title: Attr[str] = field(default="")
        search = bsonic.Index(bsonic.text("title"))  # notes is on no text key's path: not read

    assert declared(Noted)["Noted.search"].language_override is None


def test_text_and_2dsphere_indexes_are_never_redundant() -> None:
    from bsonic.indexes import lint_indexes

    class Lint(bsonic.Model, collection="text_lint"):
        title: Attr[str]
        place: Attr[geo.Point]
        search = bsonic.Index(bsonic.text("title"))
        by_title = bsonic.Index("title")
        by_place = bsonic.Index(bsonic.geosphere("place"))
        by_place_title = bsonic.Index(bsonic.geosphere("place"), "title")

    assert lint_indexes("db.text_lint", model_indexes(Lint)) == []


async def test_ensure_indexes_creates_text_and_2dsphere_indexes_once() -> None:
    async with bsonic.testing.memory_client() as client:
        report = await client.ensure_indexes(Article)
        assert {entry.name for entry in report.created} == {
            "title_text_t_text",
            "at_2dsphere",
            "area_2dsphere_title_1",
            "stops.location_2dsphere",
        }
        again = await client.ensure_indexes(Article)
        assert again.created == ()
        assert len(again.unchanged) == 4


async def test_a_changed_text_index_is_refused_before_anything_is_created() -> None:
    # A collection has one text index: a declared one beside an existing one of another name (a key
    # added before it changes its name) or of other weights cannot be built, nor declared under another name.
    class Post(bsonic.Model, collection="changed_texts"):
        title: Attr[str]
        kind: Attr[str]
        search = bsonic.Index(bsonic.text("title"))

    class Earlier(bsonic.Model, collection="changed_texts_earlier"):
        code: Attr[str]
        by_code = bsonic.Index("code")

    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Post)

        class Kinded(bsonic.Model, collection="changed_texts"):
            title: Attr[str]
            kind: Attr[str]
            search = bsonic.Index("kind", bsonic.text("title"))

        class Weighted(bsonic.Model, collection="changed_texts"):
            title: Attr[str]
            kind: Attr[str]
            search = bsonic.Index(bsonic.text("title"), bsonic.text("kind"), name="search")

        class Languaged(bsonic.Model, collection="changed_texts"):
            title: Attr[str]
            search = bsonic.Index(bsonic.text("title"), default_language="french")

        other = "differs from the text index title_text that exists"
        cases = [
            (Kinded, "kind_1_title_text", "Kinded.search", f"{other} (other key)"),
            (Weighted, "search", "Weighted.search", f"{other} (other weights)"),
            (Languaged, "title_text", "Languaged.search", "exists with other default_language"),
        ]
        for model, name, declared_by, what in cases:
            message = f"test.changed_texts: the text index {name} ({declared_by}) {what}"
            for check in (client.plan_indexes, client.verify_indexes, client.ensure_indexes):
                with pytest.raises(bsonic.IndexConflictError, match=re.escape(message)) as raised:
                    await check(Earlier, model)
                assert "a collection has one text index: drop title_text first" in str(raised.value)
                assert "under another name" not in str(raised.value)
                assert (raised.value.collection, raised.value.index) == ("test.changed_texts", name)
        # Refused before anything is created, on the collections planned before it too.
        assert {index["name"] for index in await client.model(Post).collection.list_indexes()} == {"_id_", "title_text"}
        assert {index["name"] for index in await client.model(Earlier).collection.list_indexes()} <= {"_id_"}

        # The way to change it: drop the old one first.
        await client.model(Post).collection.drop_index("title_text")
        report = await client.ensure_indexes(Kinded)
        assert [entry.name for entry in report.created] == ["kind_1_title_text"]
        # An existing text index of another name with the declared keys and options is adopted.
        adopted = await client.ensure_indexes(Kinded)
        assert [entry.name for entry in adopted.unchanged] == ["kind_1_title_text"]

        class Renamed(bsonic.Model, collection="changed_texts"):
            title: Attr[str]
            kind: Attr[str]
            search = bsonic.Index("kind", bsonic.text("title"), name="by_kind_text")

        assert [entry.name for entry in (await client.plan_indexes(Renamed)).adopted] == ["kind_1_title_text"]


async def test_unrelated_models_on_one_collection_have_all_their_indexes_ensured() -> None:
    # Issue #308: the second model of a collection was skipped, its indexes neither planned nor created.
    class Order(bsonic.Model, collection="shared_records"):
        number: Attr[int]
        by_number = bsonic.Index("number")
        by_day = bsonic.Index("day")
        day: Attr[int] = field(default=0)

    class Invoice(bsonic.Model, collection="shared_records"):
        total: Attr[int]
        day: Attr[int] = field(default=0)
        by_total = bsonic.Index("total")
        by_day = bsonic.Index("day")  # the same index as Order's: created once

    async with bsonic.testing.memory_client() as client:
        plan = await client.plan_indexes(Order, Invoice)
        assert sorted(entry.name for entry in plan.created) == ["day_1", "number_1", "total_1"]
        report = await client.ensure_indexes(Invoice, Order)
        assert sorted(entry.name for entry in report.created) == ["day_1", "number_1", "total_1"]
        names = {index["name"] for index in await client.model(Order).collection.list_indexes()}
        assert names == {"_id_", "day_1", "number_1", "total_1"}
        # Either model alone does not call the other's indexes undeclared.
        again = await client.ensure_indexes(Order, Invoice)
        assert (again.created, again.undeclared) == ((), ())
        assert sorted(entry.name for entry in again.unchanged) == ["day_1", "number_1", "total_1"]
        assert (await client.verify_indexes(Order, Invoice)).undeclared == ()


async def test_unrelated_models_on_one_collection_must_agree_on_an_index_name() -> None:
    class Ticket(bsonic.Model, collection="shared_tickets"):
        code: Attr[str]
        lookup = bsonic.Index("code", name="lookup")

    class Pass(bsonic.Model, collection="shared_tickets"):
        holder: Attr[str]
        lookup = bsonic.Index("holder", name="lookup")

    async with bsonic.testing.memory_client() as client:
        message = (
            "Pass.lookup: the index lookup of test.shared_tickets is declared twice (also by Ticket.lookup) with other"
        )
        with pytest.raises(TypeError, match=re.escape(message)):
            await client.plan_indexes(Ticket, Pass)
        names = {index["name"] for index in await client.model(Ticket).collection.list_indexes()}
        assert names <= {"_id_"}  # refused before anything is created


async def test_unrelated_models_on_one_collection_share_its_one_text_index() -> None:
    class Article(bsonic.Model, collection="shared_texts"):
        title: Attr[str]
        search = bsonic.Index(bsonic.text("title"))

    class Note(bsonic.Model, collection="shared_texts"):
        body: Attr[str]
        search = bsonic.Index(bsonic.text("body"), name="notes_text")

    async with bsonic.testing.memory_client() as client:
        message = "Note.search: a collection has one text index, and Article.search declares one already"
        with pytest.raises(TypeError, match=re.escape(message)):
            await client.ensure_indexes(Article, Note)
        names = {index["name"] for index in await client.model(Article).collection.list_indexes()}
        assert names <= {"_id_"}  # refused before anything is created


async def test_unrelated_models_on_one_collection_are_checked_against_its_text_index_language() -> None:
    # MongoDB reads every document of the collection's language from the override's field, the
    # documents of a model that declares no text index too.
    class Story(bsonic.Model, collection="shared_languages"):
        title: Attr[str]
        search = bsonic.Index(bsonic.text("title"))

    class Comment(bsonic.Model, collection="shared_languages"):
        body: Attr[str]
        language: Attr[str] = field(default="en-US")

    async with bsonic.testing.memory_client() as client:
        message = "Story.search: Comment.language is stored as 'language', the text index's language_override"
        with pytest.raises(TypeError, match=re.escape(message)):
            await client.ensure_indexes(Story, Comment)


async def test_unrelated_models_on_one_collection_share_its_shard_key() -> None:
    class Event(bsonic.Model, collection="shared_sharded"):
        tenant: Attr[str]
        shard_key = bsonic.ShardKey("tenant", "id")

    class Alert(bsonic.Model, collection="shared_sharded"):
        tenant: Attr[str]
        code: Attr[str] = field(unique=True)

    class Audit(bsonic.Model, collection="shared_sharded"):
        actor: Attr[str]
        shard_key = bsonic.ShardKey("actor")

    async with bsonic.testing.memory_client() as client:
        message = "Alert.code: MongoDB cannot enforce the unique index code_1 across shards"
        with pytest.raises(TypeError, match=re.escape(message)):
            await client.plan_indexes(Event, Alert)
        message = "Audit.shard_key: test.shared_sharded has one shard key, and Event.shard_key declares another"
        with pytest.raises(TypeError, match=re.escape(message)):
            await client.plan_indexes(Event, Audit)


async def test_a_text_index_named_as_an_existing_index_of_another_kind_gets_the_general_advice() -> None:
    # The existing index of that name is no text index: declaring the text index under another name works.
    class Plain(bsonic.Model, collection="named_like_a_text_index"):
        title: Attr[str]
        search = bsonic.Index("title", name="search")

    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Plain)

        class Searched(bsonic.Model, collection="named_like_a_text_index"):
            title: Attr[str]
            search = bsonic.Index(bsonic.text("title"), name="search")

        with pytest.raises(bsonic.IndexConflictError, match="declare it under another name") as raised:
            await client.plan_indexes(Searched)
        assert "one text index" not in str(raised.value)
