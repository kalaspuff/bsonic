"""Indexes and shard keys declared on models: names, partial filters and refusals, before any request."""

from __future__ import annotations

import re
import sys
import types
from datetime import datetime, timedelta
from typing import Any, ClassVar

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field
from bsonic._schema import schema_of
from bsonic.indexes import DeclaredIndex, model_indexes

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
        ({"by": bsonic.Index(("name", "text"))}, "model indexes take ascending, descending and hashed keys"),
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
