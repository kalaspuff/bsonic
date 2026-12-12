"""Repositories, queries and model persistence: what is built and refused before any request."""

from __future__ import annotations

import base64
import copy
import pickle
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field
from bsonic._core import encode
from bsonic.client import _uri_database
from bsonic.query import _after_filter, _fingerprint
from bsonic.repository import _actions, _applied, _Unresolved

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str]
    age: Attr[int | None] = field(default=None, ge=0)
    score: Attr[int | str] = field(default=0)
    anything: Attr[Any] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    token: Attr[str] = field(default="", secret=True)
    country: Attr[str] = field(default="SE", immutable=True)
    home: Attr[Address | None] = field(default=None, immutable=True)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


class Note(bsonic.Model, collection="notes", database="other"):
    title: Attr[str]


class Base(bsonic.Model, abstract=True):
    name: Attr[str]


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def test_client_model_returns_one_repository_per_model(client: bsonic.Client) -> None:
    users = client.model(User)
    assert client.model(User) is users
    assert users.model_class is User
    assert users.collection.full_name == "app.users"
    assert client.model(Note).collection.full_name == "other.notes"
    assert repr(users) == "<Repository User @ app.users>"


def test_client_model_refuses_what_has_no_collection(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match="Address"):
        client.model(Address)  # type: ignore[type-var]
    with pytest.raises(TypeError, match="Base is abstract and has no collection"):
        client.model(Base)
    with pytest.raises(TypeError, match="a model class"):
        client.model("users")  # type: ignore[type-var]
    with pytest.raises(bsonic.ConfigurationError, match="has no database"):
        bsonic.Client("mongodb://127.0.0.1:9").model(User)
    with pytest.raises(TypeError, match="does not know its model"):
        bsonic.Repository(client)


def test_repository_subclasses_name_their_model(client: bsonic.Client) -> None:
    class Users(bsonic.Repository[User]):
        pass

    class Notes(bsonic.Repository[Any]):
        model = Note

    assert Users(client).model_class is User
    assert Notes(client).model_class is Note
    with pytest.raises(TypeError, match=r"bsonic\.Client"):
        Users("client")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("uri", "database"),
    [
        ("mongodb://host", None),
        ("mongodb://host/", None),
        ("mongodb://host/app", "app"),
        ("mongodb://user:p%40ss@host:27017,other:27018/app?replicaSet=rs0", "app"),
        ("mongodb://host/?replicaSet=rs0", None),
        ("mongodb+srv://cluster0.example.net/my%20app?retryWrites=true", "my app"),
        ("mongodb://%2Ftmp%2Fmongodb-27017.sock/app", "app"),
        ("not a uri", None),
    ],
)
def test_the_default_database_comes_from_the_connection_string(uri: str, database: str | None) -> None:
    assert _uri_database(uri) == database


def test_default_database_takes_the_place_of_the_connection_strings() -> None:
    assert bsonic.Client("mongodb://127.0.0.1:9/app", default_database="other").default_database == "other"
    client = bsonic.Client("mongodb://127.0.0.1:9", default_database="shop")
    assert client.default_database == "shop"
    assert client.model(User).collection.full_name == "shop.users"
    assert client.model(Note).collection.full_name == "other.notes"  # the class's database comes first
    assert client.collection("audit").full_name == "shop.audit"
    with pytest.raises(TypeError, match="database name must be a str"):
        bsonic.Client("mongodb://127.0.0.1:9", default_database=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must not contain"):
        bsonic.Client("mongodb://127.0.0.1:9", default_database="a.b")


def test_collection_names_are_checked() -> None:
    with pytest.raises(TypeError, match="collection_prefix"):
        bsonic.Client(URI, collection_prefix=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="collection_names"):
        bsonic.Client(URI, collection_names={"users": ""})
    client = bsonic.Client(URI, collection_prefix="dev_", collection_names={"notes": "notes_v2"})
    assert client.model(User).collection.name == "dev_users"
    assert client.model(Note).collection.name == "notes_v2"
    assert client.collection("audit").full_name == "app.dev_audit"


async def test_unbound_instances_name_the_call_to_use(client: bsonic.Client) -> None:
    user = User(email="a@example.com", name="A")
    assert not user.is_loaded
    with pytest.raises(RuntimeError, match=r"client\.model\(User\)\.create\(instance\)"):
        await user.save()
    with pytest.raises(RuntimeError, match=r"client\.model\(User\)\.update\(instance, \.\.\.\)"):
        await user.increment(User.score)  # type: ignore[call-overload]
    with pytest.raises(RuntimeError, match=r"client\.model\(User\)\.delete\(instance\)"):
        await user.delete()
    with pytest.raises(TypeError, match=r"User\.get\(\) takes a bsonic\.Client \(or a bsonic\.Session\) first"):
        await User.get("client", ObjectId())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"User\.find\(\) takes a bsonic\.Client \(or a bsonic\.Session\) first"):
        User.find(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"keyword arguments"):
        await User.create(client, "a")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="of User got a Note"):
        await client.model(User).save(Note(title="t"))  # type: ignore[arg-type]


async def test_create_of_a_repository_given_field_values_names_the_calls_that_take_them(client: bsonic.Client) -> None:
    users = client.model(User)
    with pytest.raises(TypeError) as refused:
        await users.create(email="a@example.com", name="A")  # type: ignore[call-arg]
    assert str(refused.value) == (
        "Repository.create() takes an instance, got field values (email, name): "
        "`await repository.create(User(field=value, ...))`, or `await User.create(client, field=value, ...)`, which "
        "builds it from field values"
    )
    with pytest.raises(TypeError, match=r"^Repository\.create\(\) takes an instance, got no instance"):
        await users.create()  # type: ignore[call-arg]


def test_model_calls_take_the_client_passed_then_the_scope_then_the_default() -> None:
    scoped, default, explicit = bsonic.Client(URI), bsonic.Client(URI), bsonic.Client(URI)
    session = explicit.start_session()
    raw = bsonic.raw_pipeline([{"$match": {"name": "Ada"}}])
    try:
        bsonic.set_default_client(default)
        assert User.find()._repository is default.model(User)
        assert User.aggregate()._repository is default.model(User)
        with bsonic.use(scoped):
            assert User.find(User.age > 3)._repository is scoped.model(User)
            assert User.aggregate(raw)._repository is scoped.model(User)
            assert User.find(explicit, User.age > 3)._repository is explicit.model(User)
            assert User.find(session)._repository is session.model(User)
            assert User.aggregate(explicit, raw)._repository is explicit.model(User)
            assert User.aggregate(session)._repository is session.model(User)
            with bsonic.use(explicit):
                assert bsonic.current_client() is explicit
            assert bsonic.current_client() is scoped
        assert bsonic.current_client() is default
        bsonic.set_default_client(None)
        with pytest.raises(RuntimeError, match=r"^bsonic\.current_client\(\): no client is set"):
            bsonic.current_client()
        with pytest.raises(TypeError, match=r"^User\.find\(\) needs a client: pass one \(`User\.find\(client, "):
            User.find()
    finally:
        bsonic.set_default_client(None)


async def test_unbound_instances_write_through_the_current_client(client: bsonic.Client) -> None:
    user = User(email="a@example.com", name="A")
    with bsonic.use(client):
        assert bsonic.models._repository_of(user, "save") is client.model(User)
    with pytest.raises(RuntimeError, match=r"no client is set: .*or set one with `with bsonic\.use\(client\):`"):
        await user.save()


def test_models_declare_what_queries_do_with_documents_that_do_not_fit() -> None:
    def keep(error: bsonic.DocumentDecodeError) -> None:
        return None

    class Kept(bsonic.Model, collection="kept", on_decode_error=keep):
        name: Attr[str]

    class Child(Kept):
        pass

    assert Child.__bsonic_options__.on_decode_error is keep
    with pytest.raises(TypeError, match="on_decode_error must be"):

        class Wrong(bsonic.Model, collection="wrong", on_decode_error="ignore"):  # type: ignore[arg-type]
            name: Attr[str]

    with pytest.raises(TypeError, match="on_decode_error= is for models"):

        class Embedded(bsonic.Document, on_decode_error="skip"):  # type: ignore[call-arg]
            name: Attr[str]


# ---- queries -------------------------------------------------------------------------------------


def test_queries_are_immutable_and_check_their_arguments(client: bsonic.Client) -> None:
    users = client.model(User)
    query = users.find(User.age >= 18)
    sorted_query = query.sort(User.name, User.age.desc())
    assert sorted_query is not query
    assert query._sort == ()
    assert sorted_query._sort_document() == {"name": 1, "age": -1}
    assert query._filter() == query.filter()._filter()
    both = query.filter(User.name == "Ada")
    assert len(both._conditions) == 2
    assert query.limit(0)._limit == 0
    with pytest.raises(ValueError, match="limit must be from 0"):
        query.limit(-1)
    with pytest.raises(TypeError, match="limit must be an int"):
        query.limit(True)
    with pytest.raises(ValueError, match="skip must be from 0"):
        query.skip(-1)
    with pytest.raises(ValueError, match="batch_size"):
        query.batch_size(0)
    with pytest.raises(ValueError, match="prefetch"):
        query.prefetch(-1)
    with pytest.raises(TypeError, match="hint"):
        query.hint(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="comment"):
        query.comment(1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout"):
        query.timeout(0)
    with pytest.raises(TypeError, match="on_decode_error"):
        query.on_decode_error("ignore")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="page_size"):
        query.page_size(0)
    with pytest.raises(TypeError, match="not a boolean"):
        users.find(User.age >= 18 and User.name == "a")
    with pytest.raises(TypeError, match="a path of Note"):
        users.find(Note.title == "a")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="given twice"):
        query.sort(User.name, User.name.desc())


def test_page_and_after_refuse_orders_no_range_condition_follows(client: bsonic.Client) -> None:
    users = client.model(User)
    for path, problem in [
        (User.score, "several types"),
        (User.anything, "cannot sort"),
        (User.tags, "cannot sort"),
        (User.token, "a secret field"),
        (F("legacy"), "untyped"),
    ]:
        with pytest.raises(TypeError, match=problem):
            users.find().sort(path)._keyset()
    keys = users.find().sort(User.address.city, User.labels["de"].desc())._keyset()
    assert [(name, direction) for name, direction, _ in keys] == [("address.city", 1), ("labels.de", -1), ("_id", -1)]
    keys = users.find().sort(User.created_at.desc())._keyset()
    assert [(name, direction) for name, direction, _ in keys] == [("created_at", -1), ("_id", -1)]


def test_page_and_after_refuse_documents_that_hold_secrets(client: bsonic.Client) -> None:
    # A cursor holds the sort values of the last document: a document's secret field would show.
    class Login(bsonic.Document):
        name: Attr[str] = field(default="")
        password: Attr[str] = field(default="", secret=True)

    class Holder(bsonic.Document):
        login: Attr[Login | None] = field(default=None)

    class Ticket(bsonic.Document):
        kind: Attr[Literal["ticket"]] = field(default="ticket")
        number: Attr[str] = field(default="")

    class Seal(bsonic.Document):
        kind: Attr[Literal["seal"]] = field(default="seal")
        number: Attr[str] = field(default="", secret=True)

    class Account(bsonic.Model, collection="accounts"):
        login: Attr[Login | None] = field(default=None)
        holder: Attr[Holder | None] = field(default=None)
        ticket: Attr[Ticket | Seal | None] = field(default=None, discriminator="kind")

    accounts = client.model(Account)
    for path in (Account.login, Account.holder, Account.holder.login):
        with pytest.raises(TypeError, match=r"Login\.password, a secret field"):
            accounts.find().sort(path)._keyset()
    with pytest.raises(TypeError, match=r"ticket\.number, a secret field"):
        accounts.find().sort(Account.ticket.number)._keyset()  # secret in one of the documents
    keys = accounts.find().sort(Account.holder.login.name)._keyset()
    assert [name for name, _, _ in keys] == ["holder.login.name", "_id"]


def test_query_reprs_hide_the_values_of_secret_fields(client: bsonic.Client) -> None:
    users = client.model(User)
    query = users.find(User.token == "S3NTINEL", User.name == "Ada")
    assert repr(query) == ("<bsonic.Query User {'$and': [{'token': {'$eq': <secret>}}, {'name': {'$eq': 'Ada'}}]}>")
    assert "S3NTINEL" in repr(query._filter())


def test_cursors_continue_the_order_they_were_made_for(client: bsonic.Client) -> None:
    users = client.model(User)
    query = users.find().sort(User.age)
    keys = query._keyset()
    fingerprint = _fingerprint(keys)

    def cursor(payload: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(encode(payload)).decode().rstrip("=")

    good = cursor({"f": fingerprint, "v": [30, ObjectId()]})
    assert query.after(good)._after is not None
    assert query.after(None)._after is None
    for bad in [
        "!!!",
        cursor({"f": fingerprint, "v": [30]}),
        cursor({"f": fingerprint, "v": "30"}),
        cursor({"v": [30, ObjectId()]}),
        "A" * 70_000,
        cursor({"f": fingerprint, "v": [bsonic.Regex("^3"), ObjectId()]}),  # a value no age can be
        cursor({"f": fingerprint, "v": ["30", ObjectId()]}),
        cursor({"f": fingerprint, "v": [30, "an id"]}),
    ]:
        with pytest.raises(bsonic.InvalidCursorError, match="not a page cursor"):
            query.after(bad)
    with pytest.raises(bsonic.InvalidCursorError, match="another order"):
        users.find().sort(User.name).after(good)
    with pytest.raises(ValueError, match="answer 400") as caught:  # an InvalidCursorError is a ValueError
        query.after("garbage-value-12345")
    assert isinstance(caught.value, bsonic.InvalidCursorError)
    assert "garbage-value-12345" not in str(caught.value)  # the message never holds the cursor
    with pytest.raises(TypeError, match="cursor of a page"):
        query.after(5)  # type: ignore[arg-type]
    for values in ([None, ObjectId()], [30.5, ObjectId()], [bsonic.Int64(30), ObjectId()]):  # numbers sort as one
        assert query.after(cursor({"f": fingerprint, "v": values}))._after is not None


def test_a_cursor_too_deep_for_the_filter_is_refused_as_a_cursor(client: bsonic.Client) -> None:
    # A crafted cursor's document nested so deep that the filter it goes in could not be sent:
    # InvalidCursorError (which a web API answers with 400), never an error of the read.
    users = client.model(User)
    fingerprint = _fingerprint(users.find().sort(User.address)._keyset())

    def cursor(levels: int) -> str:
        deep: dict[str, Any] = {"city": "x"}
        for _ in range(levels):
            deep = {"city": deep}
        return base64.urlsafe_b64encode(encode({"f": fingerprint, "v": [deep, ObjectId()]})).decode().rstrip("=")

    # Too deep for any read: after() refuses it.
    with pytest.raises(bsonic.InvalidCursorError, match="not a page cursor"):
        users.find().sort(User.address).after(cursor(96))
    # Too deep for the filter of this query only (its conditions nest it): the read refuses it.
    query = users.find(User.age >= 18, User.name == "Ada").sort(User.address).after(cursor(94))
    with pytest.raises(bsonic.InvalidCursorError, match="not a page cursor"):
        query._filter()
    # As deep a cursor as a page of a query without conditions writes, read as in 0.7.1.
    assert users.find().sort(User.address).after(cursor(95))._filter()["$or"]
    assert users.find().sort(User.address).after(cursor(0))._after is not None


async def test_ids_takes_only_the_path_of_the_id(client: bsonic.Client) -> None:
    query = client.model(User).find().limit(0)
    for wrong in (User.name, bsonic.F("_id"), "id", User.address.city):
        with pytest.raises(TypeError, match=r"ids\(\) takes the path of the id of User \(User\.id\)"):
            await query.ids(wrong)  # type: ignore[arg-type]


async def test_a_limit_of_0_reads_nothing_and_sends_nothing(client: bsonic.Client) -> None:
    # Nothing listens at URI: a request would fail.
    query = client.model(User).find(User.age >= 18).sort(User.name).limit(0)
    assert await query.all() == []
    assert await query.first() is None
    assert await query.count() == 0
    assert await query.exists() is False
    assert await query.ids() == []
    assert await query.ids(User.id) == []
    assert await query.distinct(User.name) == []
    assert [user async for user in query] == []
    async with query.cursor() as cursor:
        assert [user async for user in cursor] == []
    with pytest.raises(bsonic.DocumentNotFoundError, match="its limit is 0"):
        await query.one()
    with pytest.raises(ValueError, match="skip\\(\\) and limit\\(\\)"):
        await query.page()


async def test_distinct_refuses_what_it_cannot_read_before_any_request(client: bsonic.Client) -> None:
    users = client.model(User)
    with pytest.raises(TypeError, match="takes a path of User"):
        await users.find().distinct("name")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="Note"):
        await users.find().distinct(Note.title)
    with pytest.raises(TypeError, match="names elements"):
        await users.find().distinct(User.tags.each())
    for query in (users.find().skip(1), users.find().limit(3), users.find().skip(0)):
        with pytest.raises(ValueError, match="skip\\(\\) and limit\\(\\) would not apply"):
            await query.distinct(User.name)


def test_distinct_decodes_values_with_the_type_of_the_field() -> None:
    from bsonic.query import _distinct_kind

    def decode(path: bsonic.Path[Any], values: list[Any]) -> list[Any]:
        kind = _distinct_kind(path._type())
        errors: list[tuple[str, str]] = []
        data = encode({str(position): value for position, value in enumerate(values)})
        decoded = list(bsonic._core.decode_fields(data, lambda _: kind, errors).values())
        assert not errors, errors
        return decoded

    assert decode(User.tags, ["a", "b"]) == ["a", "b"]  # an array's elements
    assert decode(User.age, [None, 3]) == [None, 3]
    assert decode(User.address, [{"street": "s", "city": "c"}]) == [Address(street="s", city="c")]
    assert decode(User.anything, [1, "x"]) == [1, "x"]
    assert decode(F("free"), [1, {"a": 2}]) == [1, {"a": 2}]


class Pet(bsonic.Model, collection="pets"):
    name: Attr[str]
    owner: Attr[str] = field(default="", read_names=("keeper",))
    version: Attr[str] = bsonic.version()

    shard_key = bsonic.ShardKey("owner", "id")


class Dog(Pet, entity="dog"):
    tricks: Attr[int] = field(default=0)


class PetCard(bsonic.Document):
    id: Attr[ObjectId] = field(stored_name="_id")
    name: Attr[str]
    nickname: Attr[str] = field(default="")


async def test_updates_through_the_base_of_a_field_a_subclass_declares_are_refused(client: bsonic.Client) -> None:
    # Other subclasses may store a field of that name of their own: the update would write it on
    # their documents too (#454). The subclass's own repository says what is meant.
    pets, dogs = client.model(Pet), client.model(Dog)
    refused = r"Dog\.tricks is a field that Dog declares, .* client\.model\(Dog\)"
    pet = Pet(name="tom", owner="ann")
    batch = client.batch_writer()
    for write in (
        lambda: pets.find(Pet.name == "rex").update(Dog.tricks.set(1)),
        lambda: pets.update_many(Pet.name == "rex", Dog.tricks.increment()),
        lambda: pets.update_many(Pet.name == "rex", Pet.name.set("max"), Dog.tricks.set(1), upsert=True),
        lambda: pets.find_one_and_update(Pet.name == "rex", Dog.tricks.set(1)),
        lambda: pets.update(pet, Dog.tricks.set(1)),
        lambda: pets.update(ObjectId(), Dog.tricks.set(1), shard_key={"owner": "ann"}),
    ):
        with pytest.raises(ValueError, match=refused):
            await write()
    with pytest.raises(ValueError, match=refused):
        batch.update(pet, Dog.tricks.set(1))
    with pytest.raises(ValueError, match=refused):
        client.transaction().update_many(Pet.name == "rex", Dog.tricks.set(1), model=Pet)
    client.transaction().update_many(Pet.name == "rex", Dog.tricks.set(1))  # (its model: the narrowest, Dog)
    # Fields the base declares, reached through the subclass too, and the subclass's own updates are taken.
    assert pets._plan_update_many(Pet.name == "rex", (Dog.name.set("max"),), False, "update_many") is not None
    assert dogs._plan_update_many(Dog.name == "rex", (Dog.tricks.set(1),), False, "update_many") is not None
    assert pets._plan_update_many(Pet.name == "rex", (F("tricks").set(1),), False, "update_many") is not None


class Animal(bsonic.Model, collection="unit_animals", type_attribute="kind"):
    name: Attr[str] = field(default="")


class Mammal(Animal, entity="mammal"):
    legs: Attr[int] = field(default=4)


class Horse(Mammal, entity="horse"):
    name: Attr[Literal["star", "bolt"]] = field(default="star")  # type: ignore[bad-override]  # another type


class Person(bsonic.Model, collection="unit_persons"):
    name: Attr[str] = field(default="")


class Admin(Person):  # no entity=: its documents carry no type attribute, as its base's
    perms: Attr[int] = field(default=0)


def test_updates_through_the_base_name_the_class_that_declares_the_field(client: bsonic.Client) -> None:
    animals, mammals, horses = client.model(Animal), client.model(Mammal), client.model(Horse)

    def plan(repository: bsonic.Repository[Any], *actions: bsonic.UpdateAction) -> object:
        return repository._plan_update_many(F("name") == "x", actions, False, "update_many")

    # A field of an intermediate class, reached through a subclass: that class's repository.
    with pytest.raises(ValueError, match=r"Horse\.legs is a field that Mammal declares, .* client\.model\(Mammal\)"):
        plan(animals, Horse.legs.set(3))
    assert plan(mammals, Horse.legs.set(3)) is not None
    # A field that a subclass declares again with another type is its own.
    with pytest.raises(ValueError, match=r"Horse\.name is a field that Horse declares, .* client\.model\(Horse\)"):
        plan(animals, Horse.name.set("bolt"))
    assert plan(horses, Horse.name.set("bolt")) is not None
    # The base's field, reached through a subclass, with a value that Horse, whose documents it reaches, reads.
    assert plan(animals, Mammal.name.set("star")) is not None
    # A value that Horse does not read is refused: the update would write it on horses too (#553).
    with pytest.raises(bsonic.ValidationError) as caught:
        plan(animals, Mammal.name.set("x"))
    assert str(caught.value) == (
        "update_many() of Animal: Mammal.name writes the documents of Horse too, whose name is Literal['star', "
        "'bolt'] (Horse.name: expected Literal['star', 'bolt']): update them through client.model(Horse), and the "
        "others through the model of each"
    )
    with pytest.raises(bsonic.ValidationError, match=r"of Mammal: Animal\.name writes the documents of Horse too"):
        plan(mammals, Animal.name.set("x"))
    assert plan(client.model(Person), Person.name.set("x")) is not None
    # Without entities, the subclass's repository writes the same documents: nothing to refuse.
    assert plan(client.model(Person), Admin.perms.set(1)) is not None


async def test_an_update_of_one_instance_checks_its_own_class_only() -> None:
    # The document of an instance is of its class: the subclasses' types of the field do not apply,
    # nor to what an upsert inserts, a document of the repository's class (#553).
    from bsonic.testing import memory_client

    async with memory_client() as client:
        animals = client.model(Animal)
        animal, horse = await animals.create(Animal(name="a")), await animals.create(Horse())
        await animals.update(animal, Animal.name.set("x"))
        await animal.update(client, Animal.name.set("y"))
        with pytest.raises(bsonic.ValidationError, match=re.escape("Horse.name: expected Literal['star', 'bolt']")):
            await animals.update(horse, Animal.name.set("x"))
        with pytest.raises(bsonic.ValidationError, match="writes the documents of Horse too"):
            await animals.update(animal.id, Animal.name.set("x"))
        await animals.update_many(Animal.name == "none", Animal.name.set_on_insert("z"), upsert=True)
        assert sorted(found.name for found in await animals.find().all()) == ["star", "y", "z"]


def test_only_and_exclude_read_the_fields_partial_instances_need(client: bsonic.Client) -> None:
    users, pets = client.model(User), client.model(Pet)
    assert users.find()._projection() is None
    assert users.find().only(User.name)._projection() == {"_id": 1, "name": 1, "version": 1}
    # The id, version, shard key (a field's old names too) and type attribute are always read.
    assert pets.find().only(Pet.name)._projection() == {
        "_id": 1,
        "_type": 1,
        "keeper": 1,
        "name": 1,
        "owner": 1,
        "version": 1,
    }
    assert pets.find().only(Dog.tricks)._projection() == {
        "_id": 1,
        "_type": 1,
        "keeper": 1,
        "owner": 1,
        "tricks": 1,
        "version": 1,
    }
    assert users.find().exclude(User.address, User.tags)._projection() == {"address": 0, "tags": 0}
    # A later call replaces an earlier one; a page reads its sort fields, whole.
    assert users.find().only(User.name).exclude(User.tags)._projection() == {"tags": 0}
    keyset = users.find().only(User.name).sort(User.address.city)._projection(keyset=True)
    assert keyset == {"_id": 1, "address": 1, "name": 1, "version": 1}
    assert users.find().exclude(User.age).sort(User.age)._projection(keyset=True) is None
    assert users.find().read_only()._projection() is None
    assert users.find().only(User.name).raw()._query._projection() == {"_id": 1, "name": 1, "version": 1}
    assert users.find().raw()._query._projection() is None


def test_only_and_exclude_refuse_what_they_cannot_read(client: bsonic.Client) -> None:
    users = client.model(User)
    with pytest.raises(TypeError, match="takes the fields"):
        users.find().only()
    with pytest.raises(TypeError, match=r"top-level fields of User, not User\.address\.city"):
        users.find().only(User.address.city)
    with pytest.raises(TypeError, match="takes fields of User"):
        users.find().exclude(F("name"))
    with pytest.raises(TypeError, match="takes fields of User"):
        users.find().only("name")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Note"):
        users.find().only(Note.title)
    with pytest.raises(TypeError, match="takes fields of User"):
        users.find().only(User.tags.each())
    for always in (User.id, User.version):
        with pytest.raises(ValueError, match="partial instances always read the id, the version"):
            users.find().exclude(always)
    with pytest.raises(ValueError, match=r"cannot leave out Pet\.owner, Pet\.id:"):
        client.model(Pet).find().exclude(Pet.owner, Pet.name, Pet.id)


def test_project_refuses_classes_it_cannot_read_into(client: bsonic.Client) -> None:
    pets = client.model(Pet)
    assert pets.find().project(PetCard)._query._projection() == {"_id": 1, "name": 1, "nickname": 1}

    class Named(bsonic.Document):
        name: Attr[str]

    assert pets.find().project(Named)._query._projection() == {"_id": 0, "name": 1}
    assert pets.find().project(Named)._query._projection(keyset=True) == {"_id": 1, "name": 1}
    assert repr(pets.find().project(Named)).startswith("<bsonic.ProjectedQuery Named of <bsonic.Query Pet")

    class Missing(bsonic.Document):
        name: Attr[str]
        colour: Attr[str]

    with pytest.raises(TypeError, match=r"Missing\.colour is required, and Pet stores no 'colour' field"):
        pets.find().project(Missing)
    with pytest.raises(TypeError, match="Dog is a model: read partial instances of a model with only"):
        pets.find().project(Dog)
    with pytest.raises(TypeError, match=r"takes a bsonic\.Document or pydantic BaseModel class, got dict"):
        pets.find().project(dict)
    with pytest.raises(ValueError, match="remove only\\(\\) and exclude\\(\\)"):
        pets.find().only(Pet.name).project(PetCard)


def test_project_refuses_a_datetime_where_the_model_stores_epoch_milliseconds(client: bsonic.Client) -> None:
    class Event(bsonic.Model, collection="project_millis_events"):
        name: Attr[str]
        at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
        seen: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
        made: Attr[datetime] = bsonic.created_at()

    class Plain(bsonic.Document):
        at: Attr[datetime]

    class PlainOptional(bsonic.Document):
        seen: Attr[datetime | None] = field(default=None)

    class Same(bsonic.Document):
        at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
        seen: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
        made: Attr[datetime]  # a BSON date in the model: no codec

    class Raw(bsonic.Document):
        at: Attr[int]  # the stored number itself

    events = client.model(Event)
    events.find().project(Same)  # the same codec, or the stored number: nothing to refuse
    events.find().project(Raw)
    for refused, name in ((Plain, "at"), (PlainOptional, "seen")):
        with pytest.raises(
            TypeError, match=rf"{refused.__name__}\.{name} is a datetime, and Event stores '{name}' as epoch"
        ):
            events.find().project(refused)
    with pytest.raises(TypeError, match=r"give the field the same codec \(field\(codec=bsonic\.EpochMillisCodec\(\)\)"):
        events.find().project(Plain)


async def test_page_refuses_a_projected_class_that_forbids_the_keys_a_page_reads(client: bsonic.Client) -> None:
    class Strict(bsonic.Document, undeclared="forbid"):
        name: Attr[str]

    class Declares(bsonic.Document, undeclared="forbid"):
        id: Attr[ObjectId] = field(stored_name="_id")
        name: Attr[str]

    pets = client.model(Pet)
    # Nothing listens at URI: the refusal comes before any request.
    with pytest.raises(TypeError, match=r"project\(Strict\): a page reads the sort fields and _id .*\(_id, owner\)"):
        await pets.find().sort(Pet.owner).project(Strict).page()
    with pytest.raises(TypeError, match=r"\(_id\)"):
        await pets.find().project(Strict).page()
    from bsonic.query import _check_page_class

    _check_page_class(Declares, pets.find().sort(Pet.name).project(Declares)._query._projection(keyset=True) or {})


async def test_page_refuses_skip_and_limit_before_any_request(client: bsonic.Client) -> None:
    users = client.model(User)
    for query in (users.find().skip(10), users.find().limit(50), users.find().sort(User.age).skip(0).page_size(5)):
        with pytest.raises(ValueError, match="skip\\(\\) and limit\\(\\)"):
            await query.page()


async def test_pages_refuses_what_page_refuses_before_any_request(client: bsonic.Client) -> None:
    # Nothing listens at URI: the refusals come when pages() is called, before any request.
    users = client.model(User)
    with pytest.raises(ValueError, match="skip\\(\\) would apply to every page"):
        users.find().skip(10).pages()
    with pytest.raises(TypeError, match="cannot sort"):
        users.find().sort(User.tags).pages()

    class Card(bsonic.Document):
        name: Attr[str]

    with pytest.raises(TypeError, match="cannot sort"):
        users.find().sort(User.tags).project(Card).pages()

    class Strict(bsonic.Document, undeclared="forbid"):
        name: Attr[str]

    with pytest.raises(TypeError, match=r"project\(Strict\): a page reads the sort fields and _id"):
        users.find().sort(User.name).project(Strict).pages()
    # A limit is the number of documents in all: allowed, and a limit of 0 reads and sends nothing.
    assert [page async for page in users.find().sort(User.name).limit(0).pages()] == []
    assert users.find().limit(5).pages() is not None


def test_only_after_and_page_sort_in_the_order_of_pages(client: bsonic.Client) -> None:
    users = client.model(User)
    query = users.find().sort(User.tags).page_size(20)  # pages cannot follow tags, but reads can sort on it
    assert query._sort_document() == {"tags": 1}
    assert users.find().page_size(20)._sort_document() is None
    assert users.find().sort(User.age).page_size(20)._sort_document(keyset=True) == {"age": 1, "_id": 1}
    with pytest.raises(TypeError, match="cannot sort"):
        query._sort_document(keyset=True)


def test_page_filters_follow_mongodbs_sort_order() -> None:
    """The three examples of docs/design/api.md section 5.4."""
    oid = ObjectId()
    ascending = [("age", 1, None), ("_id", 1, None)]
    descending = [("age", -1, None), ("_id", -1, None)]
    assert _after_filter(ascending, [30, oid]) == {
        "$or": [{"age": {"$gt": 30}}, {"age": {"$eq": 30}, "_id": {"$gt": oid}}]
    }
    assert _after_filter(descending, [30, oid]) == {
        "$or": [{"age": {"$lt": 30}}, {"age": {"$eq": None}}, {"age": {"$eq": 30}, "_id": {"$lt": oid}}]
    }
    assert _after_filter(ascending, [None, oid]) == {
        "$or": [{"age": {"$ne": None}}, {"age": {"$eq": None}, "_id": {"$gt": oid}}]
    }
    assert _after_filter(descending, [None, oid]) == {"$or": [{"age": {"$eq": None}, "_id": {"$lt": oid}}]}


# ---- writes refused before any request -----------------------------------------------------------


def test_update_actions_refuse_immutable_fields() -> None:
    with pytest.raises(ValueError, match=r"User\.country cannot change once stored"):
        User.country.set("NO")
    with pytest.raises(ValueError, match="a part of home"):
        User.home.city.set("Oslo")
    assert User.country.set_on_insert("NO").operator == "$setOnInsert"
    with pytest.raises(TypeError, match="the id cannot change"):
        User.id.set(ObjectId())


async def test_updates_refuse_what_they_cannot_send(client: bsonic.Client) -> None:
    users = client.model(User)
    notes = client.model(Note)
    with pytest.raises(ValueError, match="needs an action"):
        await notes.update(ObjectId())
    with pytest.raises(TypeError, match="the only action"):
        await users.update(ObjectId(), bsonic.raw_pipeline([{"$set": {"a": 1}}]), User.name.set("A"))
    with pytest.raises(TypeError, match="not a pipeline"):
        await users.update(ObjectId(), bsonic.raw_pipeline([{"$set": {"a": 1}}]), upsert=True)
    with pytest.raises(ValueError, match="without email, which has no default"):
        await users.update(ObjectId(), User.name.set("A"), upsert=True)
    with pytest.raises(ValueError, match="changes part of address"):
        await users.update(
            ObjectId(), User.email.set("a"), User.name.set("A"), User.address.city.set("Oslo"), upsert=True
        )
    with pytest.raises(ValueError, match="changes part of tags"):
        await users.update(ObjectId(), User.email.set("a"), User.name.set("A"), User.tags[0].set("x"), upsert=True)
    with pytest.raises(ValueError, match='"before" or "after"'):
        await users.find_one_and_update(User.age == 1, User.name.set("A"), return_document="new")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="of User got a Note"):
        await users.update(Note(title="t"), User.name.set("A"))


async def test_upserts_refuse_filters_that_make_part_of_a_field(client: bsonic.Client) -> None:
    users = client.model(User)
    required = (User.email.set_on_insert("a@example.com"), User.name.set_on_insert("A"))
    # MongoDB would insert {"address": {"city": "Oslo"}} and {"tags": "vip"}: documents that do not fit
    for condition in (User.address.city == "Oslo", User.tags.contains("vip")):
        with pytest.raises(ValueError, match="as part of its value"):
            await users.find_one_and_update(condition, *required, upsert=True)
        with pytest.raises(ValueError, match="as part of its value"):
            await users.update(ObjectId(), *required, condition=condition, upsert=True)


async def test_upserts_refuse_comparisons_of_fields(client: bsonic.Client) -> None:
    users = client.model(User)
    required = (User.email.set_on_insert("a@example.com"), User.name.set_on_insert("A"))
    # MongoDB refuses $expr in the query of an upsert: bsonic refuses it before sending
    for condition in (User.age > User.score, (User.age == 1) | (User.name == User.email)):
        with pytest.raises(TypeError, match="upsert's filter cannot compare fields"):
            await users.find_one_and_update(condition, *required, upsert=True)
        with pytest.raises(TypeError, match="upsert's filter cannot compare fields"):
            await users.update(ObjectId(), *required, condition=condition, upsert=True)
        with pytest.raises(TypeError, match="upsert's filter cannot compare fields"):
            await users.update_many(condition, *required, upsert=True)


async def test_upserts_refuse_pipeline_updates(client: bsonic.Client) -> None:
    users = client.model(User)
    computed = User.email.set(User.name)
    # a pipeline has no $setOnInsert to complete an inserted document with
    with pytest.raises(TypeError, match="not a pipeline"):
        await users.update(ObjectId(), computed, upsert=True)
    with pytest.raises(TypeError, match="not a pipeline"):
        await users.update_many(User.age == 1, computed, upsert=True)
    with pytest.raises(TypeError, match="not a pipeline"):
        await users.find_one_and_update(User.age == 1, computed, upsert=True)


class Stock(bsonic.Model, collection="stocks"):
    sku: Attr[str]
    count: Attr[int] = field(default=0, ge=0)
    least: Attr[int] = field(default=5, ge=3)
    most: Attr[int] = field(default=0, le=10)
    counts: Attr[dict[str, int]] = field(default_factory=dict)
    bins: Attr[list[str]] = field(default_factory=list, max_length=2)
    rate: Attr[float] = field(default=1.0, gt=0)


async def test_upserts_by_filter_refuse_guards_that_would_insert_beside_what_they_skip(client: bsonic.Client) -> None:
    # A bound or max_length is checked in the update's filter: a document that the filter finds
    # and the check skips would not match, and the upsert would insert another beside it.
    stocks = client.model(Stock)
    for action, problem in (
        (Stock.most.increment(1), "most: would be above its bound le=10"),
        (Stock.bins.append(["a"]), "bins: would have more elements than max_length=2"),
        # A document stored before counts was declared has none, which the key's guard skips.
        (Stock.counts["de"].set(1), r"counts\['de'\]: the document that holds the field is missing or null"),
    ):
        with pytest.raises(ValueError, match=rf"update_many\(upsert=True\) of Stock: {problem}, which the update"):
            await stocks.update_many(Stock.sku == "a", action, upsert=True)
        with pytest.raises(ValueError, match=rf"find_one_and_update\(upsert=True\) of Stock: {problem}, which"):
            await stocks.find_one_and_update(Stock.sku == "a", action, upsert=True)


async def test_upserts_check_the_amount_that_an_insert_gets_from_an_increment(client: bsonic.Client) -> None:
    # $inc of a field that a new document does not have stores the amount: least=1 is below ge=3,
    # and count=-1 below ge=0.
    stocks = client.model(Stock)
    for action, name, bound in (
        (Stock.least.increment(1), "least", ">= 3"),
        (Stock.count.decrement(1), "count", ">= 0"),
    ):
        refused = rf"upsert of Stock: an insert would store {name} as the amount of its increment: .*{bound}"
        with pytest.raises(ValueError, match=refused):
            await stocks.update_many(Stock.sku == "a", action, upsert=True)
        with pytest.raises(ValueError, match=refused):
            await stocks.find_one_and_update(Stock.sku == "a", action, upsert=True)
        with pytest.raises(ValueError, match=refused):
            await stocks.update(ObjectId(), Stock.sku.set("a"), action, upsert=True)


class Quota(bsonic.Model, collection="quotas"):
    key: Attr[str] = field(unique=True)
    used: Attr[int] = field(default=0, le=2)


async def test_upserts_by_a_unique_key_take_guards_whose_insert_the_index_refuses() -> None:
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Quota)
        quotas = client.model(Quota)
        for _ in range(2):
            await quotas.update_many(Quota.key == "a", Quota.used.increment(1), upsert=True)
        # The check skips the document, and the unique index refuses a second one.
        with pytest.raises(bsonic.UniqueConstraintError):
            await quotas.update_many(Quota.key == "a", Quota.used.increment(1), upsert=True)
        with pytest.raises(bsonic.UniqueConstraintError):
            await quotas.find_one_and_update(Quota.key == "a", Quota.used.increment(1), upsert=True)
        assert [(quota.key, quota.used) for quota in await Quota.find(client).all()] == [("a", 2)]


class Score(bsonic.Model, collection="scores"):
    key: Attr[str] = field(default="")
    points: Attr[int] = field(default=0, read_names=("pts",))


async def test_upserts_by_filter_refuse_actions_on_a_field_with_old_names(client: bsonic.Client) -> None:
    # A document that holds the field under an old name is skipped by the action's guard, and the
    # upsert would insert another beside it; an equality on the field holds its key.
    scores = client.model(Score)
    refused = r"update_many\(upsert=True\) of Score: points: the document holds it under an old name"
    with pytest.raises(ValueError, match=refused):
        await scores.update_many(Score.key == "a", Score.points.increment(), upsert=True)
    async with bsonic.testing.memory_client() as memory:
        scores = memory.model(Score)
        await scores.update_many((Score.key == "a") & (Score.points == 3), Score.points.increment(), upsert=True)
        assert [(score.key, score.points) for score in await Score.find(memory).all()] == [("a", 4)]


class Visitor(bsonic.Model, collection="visitors"):
    email: Attr[str | None] = field(default=None, unique=True)
    tags: Attr[list[str]] = field(default_factory=list, unique=True)
    visits: Attr[int] = field(default=0, le=2)


async def test_upserts_by_a_unique_key_that_its_index_leaves_out_refuse_guards() -> None:
    # The unique index of an optional field holds the documents with a value only (its partial
    # filter is on the value's type), and that of a list those with an element: an equality with
    # None, or with an empty list, gives a new document that the index does not refuse.
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Visitor)
        visitors = client.model(Visitor)
        await Visitor.create(client, visits=2)
        for filter, name, key in (
            (Visitor.email == None, "update_many", "email"),  # noqa: E711
            (Visitor.tags == [], "find_one_and_update", "tags"),
        ):
            refused = (
                rf"{name}\(upsert=True\) of Visitor: visits: would be above its bound le=2, which the update.*"
                rf"\(an equality of {key} with None or an empty list does not count: the unique index holds only"
            )
            with pytest.raises(ValueError, match=refused):
                await getattr(visitors, name)(filter, Visitor.visits.increment(), upsert=True)
        assert [visitor.visits for visitor in await Visitor.find(client).all()] == [2]
        # With a value, the index refuses the second document.
        await Visitor.create(client, email="ada@example.com", tags=["a"], visits=2)
        for filter in (Visitor.email == "ada@example.com", Visitor.tags == ["a"]):
            with pytest.raises(bsonic.UniqueConstraintError):
                await visitors.update_many(filter, Visitor.visits.increment(), upsert=True)


class Holder(bsonic.Model, collection="holders"):
    items: Attr[list[Any]] = field(default_factory=list, unique=True)
    visits: Attr[int] = field(default=0, le=2)


async def test_upserts_by_a_list_that_its_unique_index_holds_take_guards() -> None:
    # The unique index of a list of Any holds the documents with a first element (items.0), even a
    # null: an equality with [None] has its index refuse the document an upsert would add.
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Holder)
        holders = client.model(Holder)
        await Holder.create(client, items=[None], visits=2)
        with pytest.raises(bsonic.UniqueConstraintError):
            await holders.update_many(Holder.items == [None], Holder.visits.increment(), upsert=True)
        with pytest.raises(ValueError, match=r"an equality of items with None or an empty list does not count"):
            await holders.update_many(Holder.items == [], Holder.visits.increment(), upsert=True)
        assert [holder.items for holder in await Holder.find(client).all()] == [[None]]


class Bag(bsonic.Model, collection="bags"):
    key: Attr[str] = field(default="")
    pair: Attr[list[str]] = field(default_factory=lambda: ["a", "b"], min_length=2)
    items: Attr[list[str]]
    roles: Attr[set[str]]
    label: Attr[str | None] = field(default="x")


async def test_upserts_refuse_inserts_that_the_model_cannot_read_or_refuses(client: bsonic.Client) -> None:
    bags = client.model(Bag)
    # $pull, $pop and a set's discard() store nothing in a new document: a required field would be missing.
    for actions, what in (
        ((Bag.items.pop_first(), Bag.roles.set(set())), r"pop_first\(\) or pop_last\(\) of items"),
        ((Bag.items.pull("a"), Bag.roles.set(set())), r"pull\(\) or discard\(\) of items"),
        ((Bag.roles.discard(["a"]), Bag.items.set([])), r"pull\(\) or discard\(\) of roles"),
    ):
        refused = rf"upsert of Bag: {what} leaves a new document without it, and it is required"
        with pytest.raises(ValueError, match=refused):
            await bags.update_many(Bag.key == "a", *actions, upsert=True)
        with pytest.raises(ValueError, match=refused):
            await bags.update(ObjectId(), *actions, upsert=True)
    # $push and $addToSet store the elements they add, which min_length= counts.
    required = (Bag.items.set([]), Bag.roles.set(set()))
    for action in (
        Bag.pair.append(["z"]),
        Bag.pair.add_to_set(["z"]),
        Bag.pair.add_to_set(["z", "z"]),  # (a set adds each distinct value once)
        Bag.pair.push("z", sort=1),
    ):
        with pytest.raises(ValueError, match=r"upsert of Bag: an insert would store 1 element of pair, .*min_length=2"):
            await bags.find_one_and_update(Bag.key == "a", action, *required, upsert=True)


class Shelf(bsonic.Model, collection="shelves"):
    key: Attr[str] = field(unique=True)
    most: Attr[dict[str, int]] = field(default_factory=dict, max_length=1)
    least: Attr[dict[str, int]] = field(default_factory=lambda: {"a": 1, "b": 2}, min_length=2)
    lines: Attr[list[Address]] = field(default_factory=list, max_length=3)


async def test_upserts_count_the_keys_that_an_insert_gets_from_key_actions(client: bsonic.Client) -> None:
    # Actions on keys of a dict that a new document lacks create it with those keys only.
    shelves = client.model(Shelf)
    for actions, problem in (
        # (set_on_insert() takes no guard: other actions on a key of most are refused for theirs, below)
        ((Shelf.most["x"].set_on_insert(1), Shelf.most["y"].set_on_insert(2)), "2 keys of most, .* max_length=1"),
        ((Shelf.least["x"].set(1),), "1 key of least, which takes at least min_length=2"),
    ):
        refused = rf"upsert of Shelf: an insert would store {problem}; create the document first"
        with pytest.raises(ValueError, match=refused):
            await shelves.update(ObjectId(), *actions, upsert=True)
        with pytest.raises(ValueError, match=refused):
            await shelves.update_many(Shelf.key == "a", *actions, upsert=True)
        with pytest.raises(ValueError, match=refused):
            await shelves.find_one_and_update(Shelf.key == "a", *actions, upsert=True)
    # The filter's equalities of a dict's keys give the insert those keys: counted against max_length= too.
    refused = r"upsert of Shelf: an insert would store 2 keys of most, which takes at most max_length=1"
    two = (Shelf.key == "a") & (Shelf.most["x"] == 1) & (Shelf.most["y"] == 2)
    with pytest.raises(ValueError, match=refused):
        await shelves.update_many(two, Shelf.lines.set([]), upsert=True)
    with pytest.raises(ValueError, match=refused):
        await shelves.find_one_and_update(two, Shelf.lines.set([]), upsert=True)
    beside = (Shelf.key == "a") & (Shelf.most["x"] == 1)
    with pytest.raises(ValueError, match=refused):
        await shelves.update_many(beside, Shelf.most["y"].set_on_insert(2), upsert=True)
    # The room of a dict with max_length= for a key is counted by $expr, which MongoDB refuses in an
    # upsert's filter.
    refused = r"most: would have more keys than max_length=1, which the update checks in its filter with \$expr"
    with pytest.raises(ValueError, match=rf"^update\(upsert=True\) of Shelf: {refused}"):
        await shelves.update(ObjectId(), Shelf.key.set_on_insert("a"), Shelf.most["x"].set(1), upsert=True)
    with pytest.raises(ValueError, match=rf"^update_many\(upsert=True\) of Shelf: {refused}"):
        await shelves.update_many(Shelf.key == "a", Shelf.most["x"].max(1), upsert=True)
    with pytest.raises(ValueError, match=rf"^find_one_and_update\(upsert=True\) of Shelf: {refused}"):
        await shelves.find_one_and_update(Shelf.key == "a", Shelf.most["x"].increment(), upsert=True)
    # So is the room of a list of embedded documents with max_length= for what append() adds.
    refused = r"lines: would have more elements than max_length=3, which the update checks in its filter with \$expr"
    append = Shelf.lines.append([Address(street="Main", city="Oslo")])
    with pytest.raises(ValueError, match=rf"^update\(upsert=True\) of Shelf: {refused}"):
        await shelves.update(ObjectId(), Shelf.key.set_on_insert("a"), append, upsert=True)
    with pytest.raises(ValueError, match=rf"^update_many\(upsert=True\) of Shelf: {refused}"):
        await shelves.update_many(Shelf.key == "a", append, upsert=True)
    with pytest.raises(ValueError, match=rf"^find_one_and_update\(upsert=True\) of Shelf: {refused}"):
        await shelves.find_one_and_update(Shelf.key == "a", append, upsert=True)


class Tagged(bsonic.Model, collection="tagged"):
    key: Attr[str] = field(default="", unique=True)
    labels: Attr[dict[str, int]] = field(default_factory=lambda: {"a": 1, "b": 2}, min_length=2)


async def test_upserts_refuse_a_dict_of_fewer_keys_than_its_min_length() -> None:
    # A new document's dict holds only the keys that the actions give it: one, under min_length=2.
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(Tagged)
        tagged = client.model(Tagged)
        refused = r"upsert of Tagged: an insert would store 1 key of labels, which takes at least min_length=2"
        for action in (Tagged.labels["de"].set(1), Tagged.labels["de"].increment(), Tagged.labels["de"].max(3)):
            with pytest.raises(ValueError, match=refused):
                await tagged.update(ObjectId(), action, upsert=True)
            with pytest.raises(ValueError, match=refused):
                await tagged.update_many(Tagged.key == "k", action, upsert=True)
            with pytest.raises(ValueError, match=refused):
                await tagged.find_one_and_update(Tagged.key == "k", action, upsert=True)
        assert await Tagged.find(client).count() == 0
        # Two keys, or the dict from the filter, are enough.
        await tagged.update_many(Tagged.key == "k", Tagged.labels["de"].set(1), Tagged.labels["en"].set(2), upsert=True)
        await tagged.update_many(
            (Tagged.key == "j") & (Tagged.labels == {"a": 1, "b": 2}), Tagged.labels["de"].set(1), upsert=True
        )
        # A filter's equality of one key gives that key alone: with the action's, one key is too few.
        with pytest.raises(ValueError, match=refused):
            await tagged.update_many(Tagged.labels["de"] == 3, Tagged.labels["de"].increment(), upsert=True)
        with pytest.raises(ValueError, match=refused):
            await tagged.update(
                ObjectId(), Tagged.labels["de"].increment(), condition=Tagged.labels["de"] == 3, upsert=True
            )
        # So does a filter's key alone, whatever the actions set beside it.
        with pytest.raises(ValueError, match=refused):
            await tagged.update_many(Tagged.labels["de"] == 3, Tagged.key.set("x"), upsert=True)
        await tagged.update_many(
            (Tagged.key == "i") & (Tagged.labels["de"] == 3), Tagged.labels["en"].set(1), upsert=True
        )
        assert {doc.key: doc.labels for doc in await Tagged.find(client).all()} == {
            "k": {"de": 1, "en": 2},
            "j": {"a": 1, "b": 2, "de": 1},
            "i": {"de": 3, "en": 1},
        }


class Job(bsonic.Model, collection="jobs"):
    key: Attr[str]
    spent: Attr[timedelta] = field(default=timedelta(0))
    least: Attr[timedelta] = field(default=timedelta(minutes=1), ge=timedelta(seconds=10))
    cost: Attr[Decimal] = field(default=Decimal(0))
    fee: Attr[Decimal] = field(default=Decimal(5), ge=3)
    ratio: Attr[float | None] = field(default=None)


async def test_upserts_check_the_amounts_of_timedeltas_and_decimals_as_the_field_reads_them() -> None:
    async with bsonic.testing.memory_client() as client:
        jobs = client.model(Job)
        actions = (
            Job.spent.increment(timedelta(seconds=5)),
            Job.cost.increment(Decimal("1.5")),
            Job.ratio.increment(0.5),
        )
        await jobs.update_many(Job.key == "a", *actions, upsert=True)
        found = await jobs.find_one_and_update(Job.key == "b", *actions, upsert=True)
        assert found is not None
        assert (found.spent, found.cost, found.ratio) == (timedelta(seconds=5), Decimal("1.5"), 0.5)
        for action, refused in (
            (Job.least.increment(timedelta(seconds=5)), "least"),
            (Job.fee.increment(Decimal(1)), "fee"),
        ):
            with pytest.raises(ValueError, match=rf"an insert would store {refused} as the amount of its increment"):
                await jobs.update_many(Job.key == "c", action, upsert=True)
        assert await Job.find(client).count() == 2


async def test_upserts_of_unguarded_amounts_insert_once() -> None:
    async with bsonic.testing.memory_client() as client:
        stocks = client.model(Stock)
        await stocks.create(Stock(sku="a", bins=["x", "y"]))
        for _ in range(2):
            await stocks.update_many(Stock.sku == "a", Stock.count.increment(2), upsert=True)
            await stocks.update_many(Stock.sku == "b", Stock.count.increment(2), upsert=True)
        found = {stock.sku: stock.count for stock in await Stock.find(client).all()}
        assert found == {"a": 4, "b": 4}
        # A field that the filter gives starts the insert, which the amount is added to.
        await stocks.update_many((Stock.sku == "c") & (Stock.least == 5), Stock.least.increment(1), upsert=True)
        assert (await Stock.find(client, Stock.sku == "c").one()).least == 6
        # An update by id inserts nothing beside a document that the guard skips: it is refused.
        stored = await stocks.update(await Stock.find(client, Stock.sku == "a").one(), Stock.most.set(8))
        assert stored is not None
        with pytest.raises(bsonic.ValidationError, match="would be above its bound le=10"):
            await stocks.update(stored, Stock.most.increment(5), upsert=True)
        assert await Stock.find(client).count() == 3


# ---- writes whose outcome is unknown (design section 6.7) ----------------------------------------


def unresolved(kind: str, **values: Any) -> _Unresolved:
    """An unresolved write of document 1 that checked the version it was read with and set ``"new"``."""
    fields: dict[str, Any] = {
        "id_value": 1,
        "shard": None,
        "token": "new",
        "checked": True,
        "document": None,
        "stamps": {},
        "actions": None,
        "conditional": False,
    }
    return _Unresolved(kind, **{**fields, **values})


def test_a_read_tells_whether_an_unresolved_write_was_applied(client: bsonic.Client) -> None:
    versioned = client.model(User)._kind(User)

    def stored(version: str) -> bytes:
        return encode({"_id": 1, "version": version})

    created = unresolved("create", checked=False, document=stored("new"))
    assert _applied(created, versioned, None) is False
    assert _applied(created, versioned, stored("new")) is True
    assert _applied(created, versioned, stored("other")) is None  # changed since, or another writer's
    for kind in ("put", "save", "update"):
        assert _applied(unresolved(kind), versioned, stored("new")) is True
        assert _applied(unresolved(kind), versioned, stored("read")) is False
        assert _applied(unresolved(kind), versioned, stored("other")) is False  # the call goes on, and refuses it
        assert _applied(unresolved(kind), versioned, None) is False  # gone, and the write with it
    assert _applied(unresolved("update", checked=False), versioned, stored("other")) is None
    assert _applied(unresolved("delete", token=None), versioned, None) is True
    assert _applied(unresolved("delete", token=None), versioned, stored("read")) is False

    unversioned = client.model(Note)._kind(Note)
    sent = encode({"_id": 1, "title": "draft"})
    created = unresolved("create", token=None, checked=False, document=sent)
    assert _applied(created, unversioned, None) is False
    assert _applied(created, unversioned, encode({"title": "draft", "_id": 1})) is True  # the same, in any order
    assert _applied(created, unversioned, encode({"_id": 1, "title": "final"})) is None


def test_an_update_sent_again_has_the_same_actions_whatever_bsonic_sets_on_it(client: bsonic.Client) -> None:
    users = client.model(User)
    user = User(email="ada@example.com", name="Ada")
    first = users._plan_update(user, [User.age.set(36)], None, False, {}, "update")
    again = users._plan_update(user, [User.age.set(36)], None, False, {}, "update")
    other = users._plan_update(user, [User.age.set(37)], None, False, {}, "update")
    assert first.update != again.update  # each sets a new version
    assert _actions(first) == _actions(again)
    assert _actions(first) != _actions(other)


def test_duplicates_of_an_instance_keep_its_unresolved_write_and_copies_do_not(client: bsonic.Client) -> None:
    user = User(email="ada@example.com", name="Ada")
    remembered = unresolved("update", checked=False)  # of an instance that was not read
    object.__setattr__(user, "_bsonic_unresolved", remembered)
    info = client.model(User)._kind(User)
    changed = encode({"_id": 1, "version": "other"})
    for duplicate in (copy.copy(user), copy.deepcopy(user), pickle.loads(pickle.dumps(user))):
        kept = duplicate._bsonic_unresolved  # pyright: ignore[reportAttributeAccessIssue]
        assert kept == remembered
        assert _applied(kept, info, changed) is None  # still unchecked: a read cannot tell
    assert not hasattr(user.copy(), "_bsonic_unresolved")  # a new instance


# ---- rules across fields before updates of instances (ADR 0037) -----------------------------------


class Window(bsonic.Model, collection="windows"):
    limit: Attr[int]
    slots: Attr[list[int]] = field(default_factory=list)
    caps: Attr[dict[str, int]] = field(default_factory=dict)

    @bsonic.validator
    def within(self) -> None:
        if len(self.slots) > self.limit or any(cap > self.limit for cap in self.caps.values()):
            raise ValueError("more than the limit")


async def test_rules_run_on_sets_they_can_follow_and_not_on_what_only_the_server_computes() -> None:
    async with bsonic.testing.memory_client() as client:
        window = await Window.create(client, limit=2, slots=[1])
        for action in (
            Window.slots.set([1, 2, 3]),
            Window.caps["a"].set(3),
            Window.caps["2024"].set(3),
            Window.limit.set(0),
        ):
            with bsonic.collect() as usage, pytest.raises(bsonic.ValidationError, match="more than the limit"):
                await window.update(action)
            assert usage.records == []
        # Element paths, appends and increments: only the server knows what they leave.
        await window.update(Window.slots.append([2, 3]))
        await window.update(Window.slots[0].set(9))
        await window.update(Window.limit.increment(-2))
        assert (window.limit, window.slots) == (0, [9, 2, 3])
        # An upsert of an instance never stored: the rules see the instance with the values set.
        new = Window(limit=1)
        with bsonic.collect() as usage, pytest.raises(bsonic.ValidationError, match="more than the limit"):
            await client.model(Window).update(new, Window.slots.set([1, 2]), upsert=True)
        assert usage.records == []
        # What an insert would store: the set_on_insert() values too, which take the instance's place.
        breaking = Window.caps.set_on_insert({"a": 5})
        with bsonic.collect() as usage, pytest.raises(bsonic.ValidationError, match="more than the limit"):
            await client.model(Window).update(new, Window.slots.set([1]), breaking, upsert=True)
        assert usage.records == []
        with pytest.raises(bsonic.DocumentNotFoundError):  # no insert: ignored, as MongoDB ignores it
            await client.model(Window).update(new, Window.slots.set([1]), breaking)
        await client.model(Window).update(new, Window.slots.set([1]), Window.caps.set_on_insert({"a": 1}), upsert=True)
        assert (await client.model(Window).get_or_raise(new.id)).slots == [1]


class Tally(bsonic.Model, collection="tallies"):
    name: Attr[str]


async def test_updates_of_models_without_rules_do_not_simulate_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    monkeypatch.setattr(bsonic.repository, "_check_rules", lambda write: checked.append(write.cls.__name__))
    async with bsonic.testing.memory_client() as client:
        tally = await Tally.create(client, name="a")
        await tally.update(Tally.name.set("b"))
        window = await Window.create(client, limit=2)
        await window.update(Window.limit.set(3))
    assert checked == ["Window"]


async def test_queries_write_only_what_an_update_many_or_delete_many_follows(client: bsonic.Client) -> None:
    users = client.model(User)
    query = users.find(User.age == 1)
    for reads in (
        query.sort(User.name),
        query.skip(1),
        query.limit(5),
        query.limit(0),
        query.batch_size(10),
        query.prefetch(0),
        query.timeout(5),
        query.page_size(10),
        query.only(User.name),
        query.exclude(User.name),
        query.read_only(),
        query.on_decode_error("skip"),
    ):
        with pytest.raises(
            ValueError, match=r"Query\.update\(\) writes every document that meets the filter, and would"
        ):
            await reads.update(User.name.set("A"))
        with pytest.raises(
            ValueError, match=r"Query\.delete\(\) writes every document that meets the filter, and would"
        ):
            await reads.delete()
    with pytest.raises(ValueError, match=r"would ignore sort\(\), skip\(\), limit\(\)"):
        await query.sort(User.name).skip(1).limit(2).delete()
    # No filter: every document, which has to be said with the repository's raw_filter({}).
    with pytest.raises(ValueError, match=r"without a condition would write every document of User"):
        await users.find().delete()
    with pytest.raises(ValueError, match=r"update_many\(bsonic.raw_filter"):
        await users.find().update(User.name.set("A"))
    # What the update refuses by itself, as the repository's update_many does.
    with pytest.raises(ValueError, match="needs an action"):
        await client.model(Note).find(Note.title == "a").update()
    with pytest.raises(TypeError, match="a path of Note"):
        await users.find(User.age == 1).update(Note.title.set("x"))  # type: ignore[arg-type]


async def test_update_many_upserts_refuse_what_update_refuses(client: bsonic.Client) -> None:
    users = client.model(User)
    with pytest.raises(ValueError, match="without email, which has no default"):
        await users.update_many(User.age == 1, User.name.set("A"), upsert=True)
    with pytest.raises(TypeError, match="not a pipeline"):
        await users.update_many(User.age == 1, bsonic.raw_pipeline([{"$set": {"a": 1}}]), upsert=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="as part of its value"):
        await users.update_many(
            User.tags.contains("vip"),
            User.email.set_on_insert("a@example.com"),
            User.name.set_on_insert("A"),
            upsert=True,
        )


# ---- collation, allow_disk_use, read_preference and explain ---------------------------------------

FOLDED = {"locale": "en", "strength": 2}


def test_queries_take_a_collation_a_disk_use_and_a_read_preference(client: bsonic.Client) -> None:
    query = client.model(User).find(User.name == "Ada")
    collated = query.collation(FOLDED)
    assert collated is not query
    assert query._collation is None
    assert collated._collation == FOLDED
    assert collated._collation is not FOLDED  # a copy: the caller's dict may change
    assert query.allow_disk_use()._allow_disk_use is True
    assert query.allow_disk_use(False)._allow_disk_use is False
    secondary = query.read_preference("secondaryPreferred")._read_preference
    assert secondary == bsonic.ReadPreference.secondary_preferred()
    nearby = bsonic.ReadPreference.nearest(tags=[{"region": "eu"}])
    assert query.read_preference(nearby)._read_preference is nearby
    chained = query.collation(FOLDED).allow_disk_use().read_preference("nearest").sort(User.name)
    assert (chained._collation, chained._allow_disk_use) == (FOLDED, True)
    with pytest.raises(TypeError, match=r"collation.*mapping"):
        query.collation("en")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="needs the locale"):
        query.collation({"strength": 2})
    with pytest.raises(TypeError, match="needs the locale"):
        query.collation({"locale": ""})
    with pytest.raises(TypeError, match=r"allow_disk_use.*bool"):
        query.allow_disk_use("yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="read_preference"):
        query.read_preference(1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="mode"):
        query.read_preference("nowhere")  # type: ignore[arg-type]
    assert "collation" not in repr(collated)  # the repr shows the filter


async def test_every_read_of_a_query_carries_its_options(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bsonic import _core
    from bsonic.collection import Collection

    seen: dict[str, dict[str, Any]] = {}

    def recorder(name: str, result: Any) -> Any:
        async def record(self: Collection, *args: Any, **options: Any) -> Any:
            seen[name] = options
            return result

        return record

    def find_raw_batches(self: Collection, *args: Any, **options: Any) -> Any:
        seen["find"] = options
        return "cursor"

    monkeypatch.setattr(Collection, "find_raw_batches", find_raw_batches)
    monkeypatch.setattr(Collection, "_find_one_raw", recorder("find_one", None))
    monkeypatch.setattr(Collection, "count_documents", recorder("count", 3))
    monkeypatch.setattr(Collection, "_distinct_raw", recorder("distinct", bytes(_core.encode({}))))  # no values
    monkeypatch.setattr(Collection, "explain", recorder("explain", {"queryPlanner": {}}))
    preference = bsonic.ReadPreference.secondary()
    query = (
        client.model(User)
        .find(User.age >= 1)
        .sort(User.name)
        .collation(FOLDED)
        .allow_disk_use()
        .read_preference(preference)
    )
    assert query._raw_cursor() == "cursor"
    assert (seen["find"]["collation"], seen["find"]["allow_disk_use"], seen["find"]["read_preference"]) == (
        FOLDED,
        True,
        preference,
    )
    assert query.raw()._query._raw_cursor() == "cursor"  # the projected reads are the same query
    assert seen["find"]["collation"] == FOLDED
    assert await query.first() is None
    assert await query.exists() is False
    assert await query.count() == 3
    assert await query.distinct(User.tags) == []
    for name in ("find_one", "count", "distinct"):
        assert (seen[name]["collation"], seen[name]["read_preference"]) == (FOLDED, preference), name
    hinted = query.hint("name_1").timeout(5).comment("why")
    assert await hinted.explain("executionStats") == {"queryPlanner": {}}
    explained = seen["explain"]
    assert (explained["collation"], explained["allow_disk_use"], explained["verbosity"]) == (
        FOLDED,
        True,
        "executionStats",
    )
    assert (explained["hint"], explained["sort"], explained["max_time"], explained["comment"]) == (
        "name_1",
        {"name": 1},
        5,
        "why",
    )
    assert await query.raw().explain() == {"queryPlanner": {}}
    assert seen["explain"]["verbosity"] == "queryPlanner"
    # A query that sets none of them sends none.
    assert client.model(User).find()._raw_cursor() == "cursor"
    assert (seen["find"]["collation"], seen["find"]["allow_disk_use"], seen["find"]["read_preference"]) == (
        None,
        None,
        None,
    )


async def test_collation_goes_with_updates_and_deletes_and_disk_use_and_read_preference_are_refused(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bsonic.collection import Collection
    from bsonic.results import DeleteResult, UpdateResult

    seen: dict[str, dict[str, Any]] = {}

    async def update_many(self: Collection, *args: Any, **options: Any) -> UpdateResult:
        seen["update"] = options
        return UpdateResult(1, 1)

    async def delete_many(self: Collection, *args: Any, **options: Any) -> DeleteResult:
        seen["delete"] = options
        return DeleteResult(1)

    monkeypatch.setattr(Collection, "update_many", update_many)
    monkeypatch.setattr(Collection, "delete_many", delete_many)
    query = client.model(User).find(User.name == "ada").collation(FOLDED)
    await query.update(User.age.set(1))
    assert await query.delete() == 1
    assert (seen["update"]["collation"], seen["delete"]["collation"]) == (FOLDED, FOLDED)
    for refused in (query.allow_disk_use(), query.read_preference("secondary")):
        with pytest.raises(ValueError, match=r"would ignore (allow_disk_use|read_preference)\(\)"):
            await refused.update(User.age.set(1))
        with pytest.raises(ValueError, match=r"would ignore (allow_disk_use|read_preference)\(\)"):
            await refused.delete()


async def test_explain_checks_before_it_sends_anything(client: bsonic.Client) -> None:
    query = client.model(User).find(User.name == "ada")
    with pytest.raises(ValueError, match="verbosity is one of 'queryPlanner', 'executionStats', 'allPlansExecution'"):
        await query.explain("everything")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"limit\(0\): it reads nothing"):
        await query.limit(0).explain()
    with pytest.raises(ValueError, match="verbosity"):
        await client["app"]["users"].explain(verbosity="slow")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="skip"):
        await client["app"]["users"].explain({}, skip=-1)


async def test_a_collection_explains_a_find_as_the_explain_command(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bsonic.database import Database

    sent: list[dict[str, Any]] = []

    async def command(self: Database, document: Any, **options: Any) -> dict[str, Any]:
        sent.append(dict(document))
        return {"queryPlanner": {}, "ok": 1.0}

    monkeypatch.setattr(Database, "command", command)
    users = client["app"]["users"]
    await users.explain()
    await users.explain(
        {"a": {"$eq": 1}},
        projection=["a"],
        sort=[("a", -1)],
        skip=2,
        limit=3,
        hint=[("a", 1)],
        max_time=1.5,
        allow_disk_use=True,
        collation=FOLDED,
        comment="why",
        verbosity="allPlansExecution",
    )
    await users.explain({}, limit=0)  # no limit
    assert sent == [
        {"explain": {"find": "users", "filter": {}}, "verbosity": "queryPlanner"},
        {
            "explain": {
                "find": "users",
                "filter": {"a": {"$eq": 1}},
                "projection": {"a": 1},
                "sort": {"a": -1},
                "skip": 2,
                "hint": {"a": 1},
                "allowDiskUse": True,
                "collation": FOLDED,
                "comment": "why",
                "limit": 3,
                "maxTimeMS": 1500,
            },
            "verbosity": "allPlansExecution",
        },
        {"explain": {"find": "users", "filter": {}}, "verbosity": "queryPlanner"},
    ]


async def test_a_page_cursor_is_of_the_collation_its_query_had(client: bsonic.Client) -> None:
    keys = client.model(User).find().sort(User.name)
    plain = keys._keyset()
    from bsonic.query import _encode_cursor

    assert _fingerprint(plain) == _fingerprint(plain, None) == _fingerprint(plain, {})
    assert _fingerprint(plain, FOLDED) != _fingerprint(plain)
    assert _fingerprint(plain, FOLDED) == _fingerprint(plain, {"strength": 2, "locale": "en"})  # in any key order
    cursor = _encode_cursor(plain, bytes(encode({"name": "a", "_id": ObjectId()})), FOLDED)
    keys.collation(FOLDED).after(cursor)
    for other in (keys, keys.collation({"locale": "sv"})):
        with pytest.raises(bsonic.InvalidCursorError, match="another order; sort the query, and give it the collation"):
            other.after(cursor)
    # A collation set after after() is noticed as the query reads.
    late = keys.after(_encode_cursor(plain, bytes(encode({"name": "a", "_id": ObjectId()}))))
    with pytest.raises(ValueError, match=r"call sort\(\) and collation\(\) before after\(\)"):
        late.collation(FOLDED)._filter()


class Notified(bsonic.Model, collection="notified"):
    name: Attr[str]

    @bsonic.before_save
    @bsonic.after_save
    def welcome(self) -> None: ...

    @bsonic.after_delete
    def goodbye(self) -> None: ...

    @bsonic.after_load
    def loaded(self) -> None: ...


class Plain(bsonic.Model, collection="plain"):
    name: Attr[str]


def test_without_hooks_makes_a_repository_that_skips_hooks_and_leaves_the_first_as_it_was(
    client: bsonic.Client,
) -> None:
    notified = client.model(Notified)
    every = notified.without_hooks()
    assert every is not notified
    assert type(every) is type(notified)
    assert (notified._skip, every._skip) == (None, True)
    assert every.collection.full_name == notified.collection.full_name
    assert every.without_hooks() is every  # skipping every hook again changes nothing
    assert every.without_hooks("welcome") is every  # nor does naming one of them
    assert repr(every) == f"<Repository Notified @ {every.collection.full_name} without hooks>"
    named = notified.without_hooks("welcome")
    assert named._skip == frozenset({"welcome"})
    assert named.without_hooks("goodbye")._skip == frozenset({"welcome", "goodbye"})
    assert named.without_hooks()._skip is True
    assert "without hooks welcome" in repr(named)
    assert client.model(Notified)._skip is None
    # The clone writes its instances as its own: they are bound to it.
    assert every._binding == (("_bsonic_repo", every),)


def test_without_hooks_refuses_names_that_are_no_write_hooks(client: bsonic.Client) -> None:
    notified = client.model(Notified)
    with pytest.raises(
        ValueError, match=r"without_hooks\('wellcome'\).*no before_\* or after_\* hook.*goodbye, welcome"
    ):
        notified.without_hooks("wellcome")
    with pytest.raises(ValueError, match=r"loaded is an after_load hook"):
        notified.without_hooks("loaded")
    with pytest.raises(ValueError, match="it has no write hooks"):
        client.model(Plain).without_hooks("welcome")
    with pytest.raises(ValueError, match="no before_"):
        notified.without_hooks("welcome", "nothing")
    with pytest.raises(TypeError, match="names of hook methods"):
        notified.without_hooks(1)  # type: ignore[arg-type]


def test_a_session_repository_and_one_with_options_keep_skipping(client: bsonic.Client) -> None:
    every = client.model(Notified).without_hooks()
    assert every.with_options(read_preference="secondary")._skip is True
    session = client.start_session()
    assert every._within(session)._skip is True
    assert every._within(session)._outside()._skip is True
