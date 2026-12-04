"""Repositories, queries and model persistence: what is built and refused before any request."""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Any

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field
from bsonic._core import encode
from bsonic.client import _uri_database
from bsonic.query import _after_filter, _fingerprint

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
    with pytest.raises(TypeError, match=r"User\.get\(\) takes a bsonic\.Client first"):
        await User.get("client", ObjectId())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"User\.find\(\) takes a bsonic\.Client first"):
        User.find(None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"keyword arguments"):
        await User.create(client, "a")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="of User got a Note"):
        await client.model(User).save(Note(title="t"))  # type: ignore[arg-type]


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
    with pytest.raises(ValueError, match="limit must be from 1"):
        query.limit(0)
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
        with pytest.raises(ValueError, match="not a page cursor"):
            query.after(bad)
    with pytest.raises(ValueError, match="another order"):
        users.find().sort(User.name).after(good)
    with pytest.raises(TypeError, match="cursor of a page"):
        query.after(5)  # type: ignore[arg-type]
    for values in ([None, ObjectId()], [30.5, ObjectId()], [bsonic.Int64(30), ObjectId()]):  # numbers sort as one
        assert query.after(cursor({"f": fingerprint, "v": values}))._after is not None


async def test_page_refuses_skip_and_limit_before_any_request(client: bsonic.Client) -> None:
    users = client.model(User)
    for query in (users.find().skip(10), users.find().limit(50), users.find().sort(User.age).skip(0).page_size(5)):
        with pytest.raises(ValueError, match="skip\\(\\) and limit\\(\\)"):
            await query.page()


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
    with pytest.raises(TypeError, match="not a raw_pipeline"):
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
