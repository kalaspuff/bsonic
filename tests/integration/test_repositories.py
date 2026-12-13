"""Repositories and model instances on a real server: reads, queries, pages and writes of one document."""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field
from tests.integration.conftest import (
    FailPoints,
    cancel_once_answered,
    cancel_once_handed_over,
    cancel_once_held,
    cancelled_event,
)


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str]
    age: Attr[int | None] = field(default=None, ge=0)
    visits: Attr[int] = field(default=0, ge=0, le=10)
    tags: Attr[list[str]] = field(default_factory=list)
    roles: Attr[set[str]] = field(default_factory=set)
    address: Attr[Address | None] = field(default=None)
    country: Attr[str] = field(default="SE", immutable=True)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


class Note(bsonic.Model, collection="notes"):
    """An unversioned model without automatic fields."""

    title: Attr[str]
    body: Attr[str] = field(default="")
    stars: Attr[int] = field(default=0)


async def stored(client: bsonic.Client, model: type[bsonic.Model], id: Any) -> dict[str, Any]:
    document = await client.model(model).collection.find_one({"_id": id})
    assert document is not None
    return document


def calls(client: bsonic.Client, operation: str) -> int:
    found = client.metrics().operations.get(operation)
    return found.calls if found is not None else 0


# ---- create, get and the automatic fields ------------------------------------------------------


async def test_create_sets_the_automatic_fields_and_binds_the_instance(models: bsonic.Client) -> None:
    users = models.model(User)
    assert models.model(User) is users
    before = datetime.now(UTC) - timedelta(seconds=1)  # room for clocks that disagree (#205)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    assert ada.is_loaded
    assert ada.created_at == ada.updated_at
    assert ada.created_at >= before
    assert ada.created_at.microsecond % 1000 == 0
    assert len(ada.version) == 16
    read = await users.get(ada.id)
    assert read == ada
    assert read is not None
    assert read.is_loaded
    document = await stored(models, User, ada.id)
    assert document["created_at"] == ada.created_at
    assert document["version"] == ada.version
    assert await users.get(ObjectId()) is None
    assert await users.exists(ada.id)
    assert not await users.exists(ObjectId())
    with pytest.raises(bsonic.DocumentNotFoundError) as caught:
        await users.get_or_raise(missing := ObjectId())
    assert caught.value.id == missing
    assert caught.value.model is User
    assert str(missing) not in str(caught.value)


async def test_create_never_overwrites(models: bsonic.Client) -> None:
    ada = await User.create(models, email="ada@example.com", name="Ada")
    with pytest.raises(bsonic.DocumentAlreadyExistsError) as caught:
        await User.create(models, id=ada.id, email="bob@example.com", name="Bob")
    error = caught.value
    assert isinstance(error, bsonic.ConditionalCheckFailedError)
    assert isinstance(error, bsonic.ServerError)
    assert error.code == 11000
    assert error.id == ada.id
    assert not error.retryable
    assert str(ada.id) not in str(error)
    assert (await stored(models, User, ada.id))["name"] == "Ada"


async def test_the_classmethods_and_instance_create_go_through_client_model(models: bsonic.Client) -> None:
    built = User(email="eve@example.com", name="Eve")
    assert not built.is_loaded
    assert await built.create(models) is built
    assert built.is_loaded
    got = await User.get(models, built.id)
    assert got == built
    assert [user.name async for user in User.find(models, User.name == "Eve")] == ["Eve"]
    with pytest.raises(TypeError, match=r"User\.get\(\) takes a bsonic\.Client \(or a bsonic\.Session\) first"):
        await User.get(models.model(User), built.id)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="keyword arguments"):
        await User.create(models, "positional")  # type: ignore[call-arg]


async def test_find_one_reads_the_first_document_that_meets_the_conditions(models: bsonic.Client) -> None:
    # #323: one call for find(...).first(), on the class and the repository.
    eve = await User.create(models, email="eve@example.com", name="Eve")
    assert await User.find_one(models, User.email == "eve@example.com") == eve
    assert await models.model(User).find_one(User.name == "Eve", User.email == "eve@example.com") == eve
    assert await User.find_one(models, User.name == "Nobody") is None
    reads = calls(models, "find_one")
    await User.find_one(models, User.name == "Eve")
    assert calls(models, "find_one") == reads + 1  # one read, as first() sends


# ---- save ----------------------------------------------------------------------------------------


async def test_save_writes_only_what_changed(models: bsonic.Client) -> None:
    notes = models.model(Note)
    note = await notes.create(Note(title="a", body="x"))
    await notes.collection.update_one(
        {"_id": note.id}, {"$set": {"stars": 5, "legacy": "kept", "nested": {"keep": 1}}}
    )  # another writer, and keys no field declares
    note.title = "b"
    updates = calls(models, "update_one")
    await note.save()
    assert calls(models, "update_one") == updates + 1
    assert await stored(models, Note, note.id) == {
        "_id": note.id,
        "title": "b",
        "body": "x",
        "stars": 5,
        "legacy": "kept",
        "nested": {"keep": 1},
    }
    await note.save()  # nothing changed: nothing is sent
    assert calls(models, "update_one") == updates + 1
    loaded = await notes.get_or_raise(note.id)
    assert bsonic.undeclared(loaded) == {"legacy": "kept", "nested": {"keep": 1}}
    loaded.body = "y"
    await loaded.save()
    assert (await stored(models, Note, note.id))["legacy"] == "kept"


async def test_save_sets_paths_into_embedded_documents(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada", address=Address(street="S", city="London")))
    await users.collection.update_one({"_id": ada.id}, {"$set": {"address.zip": "SW1"}})
    loaded = await users.get_or_raise(ada.id)
    assert loaded.address is not None
    loaded.address.city = "Bath"  # a change in place: the instance's encoding changes
    await loaded.save()
    document = await stored(models, User, ada.id)
    assert document["address"] == {"street": "S", "city": "Bath", "zip": "SW1"}
    assert document["version"] == loaded.version != ada.version
    assert document["updated_at"] == loaded.updated_at
    assert document["created_at"] == ada.created_at


async def test_save_checks_the_version_and_the_condition(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    other = await users.get_or_raise(ada.id)
    other.name = "Other"
    await other.save()
    ada.name = "Mine"
    with pytest.raises(bsonic.VersionConflictError) as caught:
        await ada.save()
    assert caught.value.expected_version == ada.version
    assert isinstance(caught.value.document, User)
    assert caught.value.document.name == "Other"
    assert "refresh()" in str(caught.value)
    await ada.refresh()
    assert ada.name == "Other"
    ada.name = "Mine"
    with pytest.raises(bsonic.ConditionalCheckFailedError) as refused:
        await ada.save(condition=User.age == 99)
    assert type(refused.value) is bsonic.ConditionalCheckFailedError
    assert refused.value.document.name == "Other"
    await ada.save(condition=User.age == None)  # noqa: E711 - a condition
    assert (await stored(models, User, ada.id))["name"] == "Mine"
    await users.collection.delete_one({"_id": ada.id})
    ada.name = "Gone"
    with pytest.raises(bsonic.DocumentNotFoundError):
        await ada.save()


async def test_save_of_a_new_instance_creates_it(models: bsonic.Client) -> None:
    users = models.model(User)
    user = User(email="new@example.com", name="New")
    await users.save(user)
    assert user.is_loaded
    assert (await stored(models, User, user.id))["name"] == "New"
    with pytest.raises(ValueError, match="condition= is for documents that exist"):
        await users.save(User(email="b@example.com", name="B"), condition=User.age == 1)


async def test_save_refuses_changes_of_the_id_and_of_immutable_fields(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    ada.country = "NO"
    with pytest.raises(ValueError, match=r"User\.country is immutable"):
        await ada.save()
    with pytest.raises(ValueError, match=r"User\.country is immutable"):
        await users.put(ada)
    ada.country = "SE"
    ada.id = ObjectId()
    with pytest.raises(ValueError, match="the id cannot change"):
        await ada.save()


class Renamed(bsonic.Model, collection="renamed"):
    email: Attr[str] = field(read_names=("mail", "e_mail"))
    name: Attr[str] = field(default="")


async def test_save_writes_renamed_fields_under_their_stored_name(models: bsonic.Client) -> None:
    renamed = models.model(Renamed)
    old_id, both_id = ObjectId(), ObjectId()
    await renamed.collection.insert_many(
        [
            {"_id": old_id, "mail": "a@example.com"},
            {"_id": both_id, "email": "new@example.com", "e_mail": "old@example.com"},
        ]
    )
    old = await renamed.get_or_raise(old_id)
    assert old.email == "a@example.com"
    await old.save()  # nothing changed, but the field moves to its stored name
    # (a key read as its default is no change: `name` stays missing)
    assert await stored(models, Renamed, old_id) == {"_id": old_id, "email": "a@example.com"}
    both = await renamed.get_or_raise(both_id)
    assert both.email == "new@example.com"
    both.name = "B"
    await both.save()
    assert await stored(models, Renamed, both_id) == {"_id": both_id, "email": "new@example.com", "name": "B"}


class Tally(bsonic.Model, collection="tallies"):
    points: Attr[int] = field(default=0, read_names=("pts",))
    tags: Attr[list[str]] = field(default_factory=list, stored_name="t", read_names=("labels", "lbl"))


async def test_updates_of_a_field_read_under_an_old_name(models: bsonic.Client) -> None:
    # An update operator changes the field's key alone: of a document that holds the value under an
    # old name, an increment would store the amount and lose the value read. Its guard leaves it alone.
    tallies = models.model(Tally)
    oid = ObjectId()
    await tallies.collection.insert_one({"_id": oid, "pts": 7, "labels": ["a"]})
    assert await tallies.get_or_raise(oid) == Tally(id=oid, points=7, tags=["a"])
    with pytest.raises(bsonic.ValidationError, match=r"points: the document holds it under an old name \(pts\)"):
        await tallies.update(oid, Tally.points.increment())
    with pytest.raises(bsonic.ValidationError, match=r"tags: the document holds it under an old name \(labels, lbl\)"):
        await tallies.update(oid, Tally.tags.append(["b"]))
    assert (await tallies.update_many(Tally.id == oid, Tally.points.increment())).modified_count == 0
    assert await stored(models, Tally, oid) == {"_id": oid, "pts": 7, "labels": ["a"]}
    # set() writes the key, which reads take from then on; remove() takes the old keys too, so
    # that reads give the default rather than an old value.
    tally = await tallies.update(oid, Tally.points.set(8))
    assert tally is not None
    tally = await tallies.update(tally, Tally.points.increment(), Tally.tags.remove())
    assert tally is not None
    assert (tally.points, tally.tags) == (9, [])
    assert await stored(models, Tally, oid) == {"_id": oid, "pts": 7, "points": 9}
    # So does a remove() beside an expression, which makes the update a pipeline.
    other = ObjectId()
    await tallies.collection.insert_one({"_id": other, "points": 1, "labels": ["a"]})
    tally = await tallies.update(other, Tally.tags.remove(), Tally.points.set(Tally.points + 1))
    assert tally is not None
    assert (tally.points, tally.tags) == (2, [])
    assert await stored(models, Tally, other) == {"_id": other, "points": 2}


class Versioned(bsonic.Model, collection="versioned"):
    age: Attr[int]

    @bsonic.upgrade
    @classmethod
    def from_text(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("age"), str):
            document["age"] = int(document["age"])
        return document


async def test_upgraded_documents_are_read_and_saved_upgraded(models: bsonic.Client) -> None:
    repository = models.model(Versioned)
    old = ObjectId()
    await repository.collection.insert_many([{"_id": old, "age": "41"}, {"age": 7}])
    instance = await repository.get_or_raise(old)
    assert instance.age == 41
    assert sorted(item.age for item in await repository.find().all()) == [7, 41]
    await instance.save()  # writes what the upgrade changed
    assert (await stored(models, Versioned, old))["age"] == 41
    gone = ObjectId()
    await repository.collection.insert_one({"_id": gone, "age": "3"})
    deleted = await repository.delete(gone)  # a delete returns the document upgraded, unbound
    assert deleted is not None
    assert deleted.age == 3
    assert not deleted.is_loaded
    await repository.collection.insert_one({"_id": gone, "age": "three"})
    with pytest.raises(bsonic.DocumentDecodeError):
        await repository.delete(gone)  # deleted, but it does not fit
    assert await repository.collection.count_documents({"_id": gone}) == 0


class Frozen(bsonic.Model, collection="frozen"):
    code: Attr[str] = field(immutable=True, read_names=("legacy_code",))
    level: Attr[int] = field(immutable=True)
    note: Attr[str] = field(default="")

    @bsonic.upgrade
    @classmethod
    def from_text(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("level"), str):
            document["level"] = int(document["level"])
        return document


async def test_immutable_fields_moved_or_upgraded_are_unchanged(models: bsonic.Client) -> None:
    frozen = models.model(Frozen)
    moved, upgraded = ObjectId(), ObjectId()
    await frozen.collection.insert_many(
        [{"_id": moved, "legacy_code": "A", "level": 1}, {"_id": upgraded, "code": "B", "level": "2"}]
    )
    first = await frozen.get_or_raise(moved)
    await first.update(Frozen.note.set("x"))  # read under an old name: no unsaved change
    first.note = "y"
    await first.save()  # moves code to its stored name
    assert await stored(models, Frozen, moved) == {"_id": moved, "level": 1, "note": "y", "code": "A"}
    second = await frozen.get_or_raise(upgraded)
    await second.update(Frozen.note.set("x"))  # upgraded: no unsaved change either
    await frozen.collection.update_one({"_id": upgraded}, {"$set": {"level": "2"}})
    third = await frozen.get_or_raise(upgraded)
    third.note = "z"
    await third.save()  # the upgrade changed how level is stored, not its value
    assert await stored(models, Frozen, upgraded) == {"_id": upgraded, "code": "B", "level": 2, "note": "z"}
    await frozen.collection.update_one({"_id": upgraded}, {"$set": {"level": "2"}})
    await frozen.put(await frozen.get_or_raise(upgraded))
    assert (await stored(models, Frozen, upgraded))["level"] == 2
    changed = await frozen.get_or_raise(moved)
    changed.code = "C"
    with pytest.raises(ValueError, match=r"Frozen\.code is immutable"):
        await changed.save()


# ---- put ---------------------------------------------------------------------------------------


async def test_put_creates_or_replaces_and_keeps_what_it_read(models: bsonic.Client) -> None:
    users = models.model(User)
    user = User(email="a@example.com", name="A", tags=["x"])
    await users.put(user)
    created = user.created_at
    assert (await stored(models, User, user.id))["tags"] == ["x"]
    await users.collection.update_one({"_id": user.id}, {"$set": {"legacy": 1}})
    loaded = await users.get_or_raise(user.id)
    loaded.tags = []
    await users.put(loaded)
    document = await stored(models, User, user.id)
    assert document["tags"] == []
    assert document["legacy"] == 1  # undeclared keys of a loaded instance are written back
    assert document["created_at"] == created
    fresh = User(id=user.id, email="b@example.com", name="B")
    await users.put(fresh)  # replaces whatever has the id
    document = await stored(models, User, user.id)
    assert document["name"] == "B"
    assert "legacy" not in document


# ---- update ------------------------------------------------------------------------------------


async def test_update_refreshes_the_instance_with_the_result(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    version = ada.version
    assert await ada.update(User.visits.increment(), User.tags.append(["vip"])) is ada
    assert (ada.visits, ada.tags) == (1, ["vip"])
    assert ada.version != version
    assert ada.updated_at >= ada.created_at
    await users.collection.update_one({"_id": ada.id}, {"$inc": {"visits": 2}})  # no version change
    await ada.increment(User.visits)
    assert ada.visits == 4  # the stored result, with the other writer's increment
    await ada.add(User.roles, "admin")
    await ada.add(User.tags, "new")
    await ada.decrement(User.visits, 2)
    assert (ada.roles, ada.tags, ada.visits) == ({"admin"}, ["vip", "new"], 2)
    document = await stored(models, User, ada.id)
    assert document["version"] == ada.version
    assert document["visits"] == 2


async def test_update_by_id_returns_the_stored_document(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    result = await users.update(ada.id, User.name.set("Countess"))
    assert result is not ada
    assert result.name == "Countess"
    assert result.is_loaded
    assert await users.update(ada.id, User.visits.increment(), returning=False) is None
    assert (await stored(models, User, ada.id))["visits"] == 1
    with pytest.raises(bsonic.DocumentNotFoundError):
        await users.update(ObjectId(), User.name.set("Nobody"))
    with pytest.raises(bsonic.DocumentNotFoundError):
        await users.update(ObjectId(), User.name.set("Nobody"), returning=False)


async def test_an_instance_updates_without_reading_back_with_returning_false(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    assert await ada.update(User.visits.increment(), returning=False) is None
    assert ada.visits == 0  # left as it was: nothing was read back
    assert (await stored(models, User, ada.id))["visits"] == 1
    assert await ada.refresh() is ada
    assert ada.visits == 1


class Bin(bsonic.Document):
    counts: Attr[dict[str, int]] = field(default_factory=dict, max_length=2)


class Rack(bsonic.Model, collection="racks"):
    name: Attr[str]
    counts: Attr[dict[str, int]] = field(default_factory=dict, max_length=2)
    lists: Attr[dict[str, list[int]]] = field(default_factory=dict, max_length=1)
    bin: Attr[Bin] = field(default_factory=Bin)
    bins: Attr[list[Bin]] = field(default_factory=list, max_length=3)


async def test_key_actions_keep_the_max_length_of_a_dict(models: bsonic.Client) -> None:
    racks = models.model(Rack)
    full = await racks.create(Rack(name="full", counts={"a": 1, "b": 2}, lists={"a": [1]}, bin=Bin(counts={"a": 1})))
    # A key the dict holds changes; a new key is refused, naming the bound.
    await racks.update(full.id, Rack.counts["a"].increment(), Rack.lists["a"].append([2]), returning=False)
    for action in (
        Rack.counts["c"].set(3),
        Rack.counts["c"].increment(),
        Rack.counts["c"].max(3),
        Rack.lists["b"].append([1]),
    ):
        with pytest.raises(bsonic.ValidationError, match="more keys than max_length") as refused:
            await racks.update(full.id, action)
        name = refused.value.errors[0].path
        assert name in ("counts", "lists")
        assert str(refused.value).startswith(f"Rack.{name}: would have more keys than max_length")
    assert (await stored(models, Rack, full.id))["counts"] == {"a": 2, "b": 2}
    # Inside an embedded document, and where the dict has room.
    await racks.update(full.id, Rack.bin.counts["b"].set(2), returning=False)
    with pytest.raises(bsonic.ValidationError, match=r"Rack\.bin\.counts: would have more keys than max_length=2"):
        await racks.update(full.id, Rack.bin.counts["c"].set(3))
    # A dict a document lacks has room (the guard of the dict that holds the key refuses it first).
    empty = await racks.create(Rack(name="empty"))
    await racks.collection.update_one({"_id": empty.id}, {"$unset": {"counts": ""}})
    with pytest.raises(bsonic.ValidationError, match="the document that holds the field is missing or null"):
        await racks.update(empty.id, Rack.counts["a"].set(1))
    await racks.collection.update_one({"_id": empty.id}, {"$set": {"counts": {}}})
    updated = await racks.update(empty.id, Rack.counts["a"].set(1), Rack.counts["b"].set(2))
    assert updated is not None
    assert updated.counts == {"a": 1, "b": 2}
    # Updates by filter leave the full dicts alone.
    result = await racks.update_many(Rack.name.is_in(["full", "empty"]), Rack.counts["z"].set(9))
    assert (result.matched_count, result.modified_count) == (0, 0)
    result = await racks.update_many(Rack.name.is_in(["full", "empty"]), Rack.counts["a"].set(9))
    assert result.modified_count == 2


class Holder(bsonic.Document):
    extra: Attr[Any] = field(default=None)


class Settings(bsonic.Model, collection="settings"):
    values: Attr[Any] = field(default=None)
    holders: Attr[list[Holder]] = field(default_factory=list)


async def test_keys_of_values_of_any_type_never_name_elements_of_an_array(models: bsonic.Client) -> None:
    # A key that a request chooses ("1000", digits) is a key of a document: where the value is an
    # array (of documents too), the update is refused rather than read as an index that pads it.
    settings = models.model(Settings)
    listed = await settings.create(Settings(values=[{"theme": "dark"}], holders=[Holder(extra=[1]), Holder(extra={})]))
    with pytest.raises(bsonic.ValidationError, match=r"Settings\.values\[…\]: the value that holds the key is missing"):
        await settings.update(listed.id, Settings.values["1000"].set("x"))
    result = await settings.update_many(Settings.id == listed.id, Settings.values["0"].set("x"))
    assert result.modified_count == 0
    # Also a key further up the path, which an element's key of that name would let through.
    keyed_elements = await settings.create(Settings(values=[{"1000": {"a": 1}}]))
    with pytest.raises(bsonic.ValidationError, match="the value that holds the key is missing"):
        await settings.update(keyed_elements.id, Settings.values["1000"]["b"].set("x"))
    assert (await stored(models, Settings, keyed_elements.id))["values"] == [{"1000": {"a": 1}}]
    # each() changes the elements whose value is a document, and leaves the arrays as they are.
    await settings.update(listed.id, Settings.holders.each().extra["1000"].set("x"), returning=False)
    await settings.update(listed.id, Settings.holders.each().extra["2000"]["b"].set("y"), returning=False)
    document = await stored(models, Settings, listed.id)
    assert document["values"] == [{"theme": "dark"}]
    assert document["holders"] == [{"extra": [1]}, {"extra": {"1000": "x", "2000": {"b": "y"}}}]
    # A document takes the key.
    keyed = await settings.create(Settings(values={"theme": "dark"}))
    await settings.update(keyed.id, Settings.values["1000"].set("x"), returning=False)
    assert (await stored(models, Settings, keyed.id))["values"] == {"theme": "dark", "1000": "x"}


async def test_upserts_of_a_key_of_a_dict_with_max_length_are_refused(models: bsonic.Client) -> None:
    # The room for the key is counted by $expr, which MongoDB refuses in the filter of an upsert:
    # such upserts are refused before anything is sent.
    racks = models.model(Rack)
    refused = r"counts: would have more keys than max_length=2, which the update checks in its filter with \$expr"
    with pytest.raises(ValueError, match=rf"update\(upsert=True\) of Rack: {refused}"):
        await racks.update(ObjectId(), Rack.name.set_on_insert("new"), Rack.counts["a"].set(1), upsert=True)
    with pytest.raises(ValueError, match=rf"update_many\(upsert=True\) of Rack: {refused}"):
        await racks.update_many(Rack.name == "new", Rack.counts["a"].set(1), upsert=True)
    with pytest.raises(ValueError, match=rf"find_one_and_update\(upsert=True\) of Rack: {refused}"):
        await racks.find_one_and_update(Rack.name == "new", Rack.counts["a"].increment(), upsert=True)
    with pytest.raises(ValueError, match=rf"update\(upsert=True\) of Rack: {refused}"):
        async with models.batch_writer() as batch:
            batch.update(Rack(name="new"), Rack.counts["a"].set(1), upsert=True)
    # So is an append() to a list of embedded documents with max_length=, whose room $expr counts.
    with pytest.raises(ValueError, match=r"update\(upsert=True\) of Rack: bins: would have more elements .* \$expr"):
        await racks.update(ObjectId(), Rack.name.set_on_insert("new"), Rack.bins.append([Bin()]), upsert=True)
    assert await racks.find(Rack.name == "new").count() == 0
    # What MongoDB answers such an upsert (as it answered these before they were refused).
    with pytest.raises((bsonic.WriteError, bsonic.CommandError), match=r"\$expr is not allowed in the query predicate"):
        await racks.collection.update_one(
            {"$expr": {"$lt": [{"$size": {"$objectToArray": "$counts"}}, 2]}}, {"$set": {"counts.a": 1}}, upsert=True
        )
    # Whether the document exists or not (MongoDB refuses the filter either way); without upsert it works.
    created = await racks.create(Rack(name="new"))
    with pytest.raises(ValueError, match=r"bin\.counts: would have more keys"):
        await racks.update(created.id, Rack.bin.counts["b"].set(1), upsert=True)
    updated = await racks.update(created.id, Rack.counts["a"].set(1))
    assert updated is not None
    assert updated.counts == {"a": 1}


async def test_update_explains_what_did_not_hold(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada", visits=9))
    stale = await users.get_or_raise(ada.id)
    await ada.increment(User.visits)
    with pytest.raises(bsonic.VersionConflictError):
        await stale.increment(User.visits)
    with pytest.raises(bsonic.ValidationError) as guard:
        await ada.increment(User.visits)  # 10 is the bound
    assert "le=10" in str(guard.value)
    assert guard.value.errors[0].path == "visits"
    with pytest.raises(bsonic.ConditionalCheckFailedError) as refused:
        await ada.update(User.name.set("X"), condition=User.age >= 18)
    assert refused.value.document.name == "Ada"
    ada.age = 40
    with pytest.raises(ValueError, match=r"unsaved changes \(age\)"):
        await ada.increment(User.visits)
    await ada.refresh()
    assert ada.age is None
    assert (await stored(models, User, ada.id))["visits"] == 10


async def test_update_with_no_action_checks_the_version(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    version = ada.version
    await users.update(ada)
    assert ada.version != version
    with pytest.raises(ValueError, match="needs an action"):
        await models.model(Note).update(ObjectId())


async def test_upserts_create_complete_documents(models: bsonic.Client) -> None:
    users = models.model(User)
    new_id = ObjectId()
    with pytest.raises(ValueError, match="without email, which has no default"):
        await users.update(new_id, User.name.set("A"), upsert=True)
    created = await users.update(
        new_id, User.email.set_on_insert("a@example.com"), User.name.set("A"), User.visits.increment(), upsert=True
    )
    assert (created.email, created.name, created.visits, created.country) == ("a@example.com", "A", 1, "SE")
    document = await stored(models, User, new_id)
    assert document["created_at"] == created.created_at
    assert document["tags"] == []
    assert document["roles"] == []
    again = await users.update(
        new_id,
        User.email.set_on_insert("b@example.com"),
        User.name.set_on_insert("B"),
        User.visits.increment(),
        upsert=True,
    )
    assert (again.email, again.visits, again.created_at) == ("a@example.com", 2, created.created_at)
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await users.update(
            new_id, User.email.set_on_insert("c@example.com"), User.name.set("C"), condition=User.age == 5, upsert=True
        )
    with pytest.raises(ValueError, match="changes part of address"):
        await users.update(new_id, User.address.city.set("Oslo"), upsert=True)
    built = User(email="built@example.com", name="Built", tags=["t"])
    await users.update(built, User.visits.increment(), upsert=True)
    assert (built.visits, built.tags, built.is_loaded) == (1, ["t"], True)


async def test_raw_pipelines_update_and_set_the_automatic_fields(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    version = ada.version
    await ada.update(bsonic.raw_pipeline([{"$set": {"name": {"$concat": ["$name", "!"]}}}]))
    assert ada.name == "Ada!"
    assert ada.version != version


async def test_upserts_take_whole_fields_from_the_filter(models: bsonic.Client) -> None:
    users = models.model(User)
    required = (User.email.set_on_insert("t@example.com"), User.name.set_on_insert("T"))
    tagged = await users.find_one_and_update(User.tags == ["a"], *required, upsert=True)
    assert tagged is not None
    assert tagged.tags == ["a"]
    vip = await users.find_one_and_update(
        User.tags.contains("vip"), User.tags.set(["vip", "x"]), *required, upsert=True
    )
    assert vip is not None
    assert vip.tags == ["vip", "x"]
    assert (await stored(models, User, vip.id))["tags"] == ["vip", "x"]


class Stay(bsonic.Model, collection="stays"):
    """Rules across fields, which an update() of sets and removals runs on the instance it would leave."""

    guest: Attr[str]
    starts: Attr[int]
    ends: Attr[int | None] = field(default=None)
    checked_out: Attr[bool] = field(default=False)
    address: Attr[Address | None] = field(default=None)
    version: Attr[str] = bsonic.version()

    @bsonic.validator
    def ordered(self) -> None:
        if self.ends is not None and self.ends < self.starts:
            raise ValueError("a stay ends after it starts")

    @bsonic.validator
    def ended(self) -> None:
        if self.checked_out and self.ends is None:
            raise ValueError("a stay checked out has an end")

    @bsonic.validator
    def somewhere(self) -> None:
        if self.address is not None and self.address.city == "Nowhere":
            raise ValueError("a stay is somewhere")


async def test_update_of_an_instance_runs_the_rules_on_its_sets_and_removals(
    models: bsonic.Client, topology: str
) -> None:
    stays = models.model(Stay)
    stay = await Stay.create(
        models, guest="Ada", starts=5, ends=9, checked_out=True, address=Address(street="S", city="C")
    )
    as_stored = await stored(models, Stay, stay.id)
    refused = (
        (Stay.ends.set(1), "a stay ends after it starts"),
        (Stay.ends.remove(), "a stay checked out has an end"),
        (Stay.address.city.set("Nowhere"), "a stay is somewhere"),  # pyright: ignore[reportAttributeAccessIssue]
        (Stay.address.set(Address(street="S", city="Nowhere")), "a stay is somewhere"),
    )
    for action, message in refused:
        for update in (stay.update, functools.partial(stays.update, stay)):
            with bsonic.collect() as usage, pytest.raises(bsonic.ValidationError) as caught:
                await update(action)
            assert type(caught.value) is bsonic.ValidationError  # as save() raises it, before anything is sent
            assert str(caught.value) == f"Stay is invalid: {message}"
            assert [(error.path, error.message) for error in caught.value.errors] == [("__model__", message)]
            assert usage.records == []
        async with models.batch_writer() as batch:
            batch.update(stay, action)
            with pytest.raises(bsonic.ValidationError, match=message):
                await batch.flush()  # nothing sent, and the write that could not be prepared is dropped
        if topology != "standalone":
            with pytest.raises(bsonic.ValidationError, match=message):
                async with models.transaction() as transaction:
                    transaction.update(stay, action)
    assert await stored(models, Stay, stay.id) == as_stored
    assert (stay.ends, stay.checked_out) == (9, True)  # the instance is left as it was
    # What the rules take is applied, with the other actions of the update.
    await stay.update(Stay.ends.set(7), Stay.starts.set(6))
    assert (stay.starts, stay.ends) == (6, 7)
    await stay.update(Stay.checked_out.set(False), Stay.ends.remove())
    assert (await stored(models, Stay, stay.id)).get("ends") is None
    async with models.batch_writer() as batch:
        batch.update(stay, Stay.ends.set(8))
    await stay.refresh()
    assert stay.ends == 8
    # A partial instance: the rules that read a field it lacks have nothing to judge, as before save().
    card = await stays.find(Stay.id == stay.id).only(Stay.starts, Stay.ends).one()
    with pytest.raises(bsonic.ValidationError, match="a stay ends after it starts"):
        await card.update(Stay.ends.set(1))
    await card.update(Stay.ends.set(9))
    assert (await stays.get_or_raise(stay.id)).ends == 9


async def test_updates_the_rules_cannot_judge_are_applied_as_sent(models: bsonic.Client) -> None:
    """Only the server knows what other actions store: they, and writes by id or filter, run no rules."""
    stays = models.model(Stay)
    stay = await Stay.create(models, guest="Ada", starts=5, ends=9)
    await stay.update(Stay.starts.increment(10))  # ends before it starts now
    assert (stay.starts, stay.ends) == (15, 9)
    await stays.update(stay.id, Stay.ends.set(1))
    await stays.update_many(Stay.guest == "Ada", Stay.ends.set(0))
    found = await stays.find_one_and_update(Stay.guest == "Ada", Stay.ends.set(2))
    assert found is not None
    assert found.ends == 2
    await stay.refresh()
    await stay.update(Stay.ends.set(3), Stay.starts.increment(1))  # mixed: the server computes starts
    assert (stay.starts, stay.ends) == (16, 3)


# ---- delete --------------------------------------------------------------------------------------


async def test_delete_returns_the_deleted_document(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    stale = await users.get_or_raise(ada.id)
    await ada.increment(User.visits)
    with pytest.raises(bsonic.VersionConflictError):
        await stale.delete()
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await ada.delete(condition=User.visits == 0)
    deleted = await ada.delete()
    assert deleted is not None
    assert deleted is not ada
    assert (deleted.name, deleted.visits) == ("Ada", 1)
    assert not ada.is_loaded
    assert not deleted.is_loaded
    assert await users.get(ada.id) is None
    assert await ada.delete() is None  # gone already
    await ada.save()  # no longer loaded: creates it again
    assert await users.get(ada.id) is not None
    assert await users.delete(ada.id) is not None
    assert await users.delete(ada.id) is None


async def test_delete_without_returning_sends_delete_and_says_whether_it_deleted(models: bsonic.Client) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    stale = await users.get_or_raise(ada.id)
    await ada.increment(User.visits)
    with pytest.raises(bsonic.VersionConflictError):
        await stale.delete(returning=False)  # the version it was read with is in the filter
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await ada.delete(condition=User.visits == 0, returning=False)
    with pytest.raises(bsonic.ConditionalCheckFailedError):
        await users.delete(ada.id, condition=User.visits == 0, returning=False)
    assert stale.is_loaded
    with bsonic.collect() as seen:
        assert await ada.delete(returning=False) is True
    assert [record.command for record in seen.records] == ["delete"]
    assert not ada.is_loaded
    assert await users.get(ada.id) is None
    assert await ada.delete(returning=False) is False  # gone already
    await ada.save()  # no longer loaded: creates it again
    with bsonic.collect() as seen:
        assert await users.delete(ada.id, returning=False) is True
    assert [record.command for record in seen.records] == ["delete"]
    assert await users.delete(ada.id, returning=False) is False


# ---- writes by filter ----------------------------------------------------------------------------


async def test_writes_by_filter(models: bsonic.Client) -> None:
    users = models.model(User)
    for index in range(6):
        await users.create(User(email=f"{index}@example.com", name=f"U{index}", age=index % 3, visits=index))
    claimed = await users.find_one_and_update(User.age == 1, User.name.set("Claimed"), sort=User.name.desc())
    assert claimed is not None
    assert claimed.name == "Claimed"
    assert claimed.email == "4@example.com"
    before = await users.find_one_and_update(
        User.age == 2, User.name.set("B"), sort=User.name, return_document="before"
    )
    assert before is not None
    assert before.name == "U2"
    assert await users.find_one_and_update(User.age == 9, User.name.set("None")) is None
    upserted = await users.find_one_and_update(User.email == "x@example.com", User.name.set("X"), upsert=True)
    assert upserted is not None
    assert (upserted.email, upserted.name, upserted.age) == ("x@example.com", "X", None)
    result = await users.update_many(User.age == 0, User.visits.increment(5))  # U3 has 3 visits: 8; U0: 5
    assert (result.matched_count, result.modified_count) == (2, 2)
    result = await users.update_many(User.age == 0, User.visits.increment(5))  # both would pass le=10
    assert result.matched_count == 1
    gone = await users.find_one_and_delete(User.age == 2, sort=User.name)
    assert gone is not None
    assert gone.name == "B"
    assert await users.delete_many(User.age == 1) == 2
    assert sorted(user.name for user in await users.find().all()) == ["U0", "U3", "U5", "X"]


# ---- hooks ---------------------------------------------------------------------------------------


class Hooked(bsonic.Model, collection="hooked"):
    name: Attr[str]
    log: Attr[list[str]] = field(default_factory=list)

    __slots__ = ("events",)

    @bsonic.before_save
    def stamp(self) -> None:
        self.events = [*getattr(self, "events", []), "before_save"]
        self.log = [*self.log, "saved"]

    @bsonic.after_save
    async def saved(self) -> None:
        await asyncio.sleep(0)
        self.events.append("after_save")

    @bsonic.before_update
    def updating(self) -> None:
        self.events = [*getattr(self, "events", []), "before_update"]

    @bsonic.after_update
    def updated(self) -> None:
        self.events.append("after_update")

    @bsonic.before_delete
    def deleting(self) -> None:
        if self.name == "keep":
            raise ValueError("kept")

    @bsonic.after_load
    def loaded(self) -> None:
        self.events = ["after_load"]


async def test_hooks_run_around_writes_and_after_reads(models: bsonic.Client) -> None:
    hooked = models.model(Hooked)
    item = await hooked.create(Hooked(name="a"))
    assert item.events == ["before_save", "after_save"]
    assert item.log == ["saved"]
    assert (await stored(models, Hooked, item.id))["log"] == ["saved"]
    read = await hooked.get_or_raise(item.id)
    assert read.events == ["after_load"]
    assert [found.events for found in await hooked.find().all()] == [["after_load"]]
    await read.update(Hooked.name.set("b"))
    assert read.events == ["after_load", "after_update"]  # the stored result refilled it
    await hooked.update(read, Hooked.name.set("c"), returning=False)  # the instance is not refreshed
    assert read.events == ["after_load", "after_update", "before_update", "after_update"]
    deleted = await read.delete()
    assert deleted is not None
    assert deleted.events == ["after_load"]
    assert not deleted.is_loaded
    keep = await hooked.create(Hooked(name="keep"))
    with pytest.raises(ValueError, match="kept"):
        await keep.delete()
    assert await hooked.get(keep.id) is not None


class Cached(bsonic.Model, collection="cached"):
    name: Attr[str]

    __slots__ = ("evictions",)

    @bsonic.before_save
    @bsonic.before_update
    @bsonic.before_delete
    def check(self) -> None:
        if self.name == "frozen":
            raise ValueError("frozen")

    @bsonic.after_save
    @bsonic.after_update
    @bsonic.after_delete
    async def evict(self) -> None:
        await asyncio.sleep(0)
        self.evictions = [*getattr(self, "evictions", []), self.name]


async def test_one_method_runs_for_each_event_its_stacked_hook_decorators_name(models: bsonic.Client) -> None:
    cached = models.model(Cached)
    item = await cached.create(Cached(name="a"))
    assert item.evictions == ["a"]
    await item.update(Cached.name.set("b"))
    assert item.evictions == ["a", "b"]
    item.name = "c"
    await item.save()
    assert item.evictions == ["a", "b", "c"]
    await cached.update(item, Cached.name.set("d"), returning=False)
    assert item.evictions == ["a", "b", "c", "c"]  # not refreshed: the name it holds
    deleted = await item.delete()
    assert deleted is not None
    assert item.evictions == ["a", "b", "c", "c", "c"]
    frozen = await cached.create(Cached(name="x"))
    frozen.name = "frozen"
    with pytest.raises(ValueError, match="frozen"):
        await frozen.save()
    with pytest.raises(ValueError, match="frozen"):
        await frozen.update(Cached.name.set("y"))
    with pytest.raises(ValueError, match="frozen"):
        await frozen.delete()
    assert (await stored(models, Cached, frozen.id))["name"] == "x"
    assert frozen.evictions == ["x"]
    with pytest.raises(ValueError, match="frozen"):
        await frozen.delete(returning=False)
    assert (await stored(models, Cached, frozen.id))["name"] == "x"
    frozen.name = "x"
    assert await frozen.delete(returning=False) is True
    assert frozen.evictions == ["x", "x"]  # after_delete runs with the instance, as without returning=False


# ---- queries -------------------------------------------------------------------------------------


async def make_users(models: bsonic.Client, count: int) -> list[User]:
    users = models.model(User)
    made = []
    for index in range(count):
        user = User(
            email=f"{index:03d}@example.com", name=f"User {index % 7}", age=None if index % 4 == 0 else index % 5
        )
        made.append(await users.create(user))
    return made


async def test_queries_read_in_the_order_given(models: bsonic.Client) -> None:
    await make_users(models, 20)
    users = models.model(User)
    adults = users.find(User.age >= 3).sort(User.age.desc(), User.email)
    found = await adults.all()
    ages = [user.age or 0 for user in found]
    assert ages == sorted(ages, reverse=True)
    assert all(user.is_loaded for user in found)
    assert await adults.count() == len(found)
    first = await adults.first()
    assert first is not None
    assert first.id == found[0].id
    assert [user.id for user in await adults.skip(2).limit(3).all()] == [user.id for user in found[2:5]]
    assert await adults.exists()
    assert not await users.find(User.age > 100).exists()
    # skip() applies, as it does to count(): whether a document follows the skipped ones.
    assert await adults.skip(len(found) - 1).exists()
    assert not await adults.skip(len(found)).exists()
    assert await adults.skip(len(found)).count() == 0
    assert await users.find(User.age > 100).first() is None
    only = await users.find(User.email == "001@example.com").one()
    assert only.email == "001@example.com"
    with pytest.raises(bsonic.DocumentNotFoundError):
        await users.find(User.email == "nobody").one()
    with pytest.raises(ValueError, match="several"):
        await users.find(User.age == 1).one()
    assert await users.find(User.age == 1).filter(User.name == "User 1").count() == 1
    assert await users.estimated_count() == 20
    assert "<bsonic.Query User" in repr(adults)


class Place(bsonic.Model, collection="places"):
    id: Attr[str] = bsonic.id_field()
    kind: Attr[str]
    rating: Attr[float | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    labels: Attr[list[int] | None] = field(default=None)
    address: Attr[Address | None] = field(default=None)
    opened: Attr[datetime | None] = field(default=None)


async def make_places(models: bsonic.Client) -> None:
    places = models.model(Place)
    when = datetime(2024, 5, 1, tzinfo=UTC)
    for id, kind, rating, tags, labels, address in [
        ("p1", "cafe", 4.5, ["wifi", "quiet"], [1, 2], Address(street="a", city="Oslo")),
        ("p2", "bar", 4.5, ["loud"], None, Address(street="b", city="Lund")),
        ("p3", "cafe", None, ["wifi"], [], None),
        ("p4", "park", 3.0, [], [2], Address(street="c", city="Oslo")),
    ]:
        await places.create(
            Place(id=id, kind=kind, rating=rating, tags=tags, labels=labels, address=address, opened=when)
        )


async def test_distinct_reads_the_values_of_a_field_with_its_type(models: bsonic.Client) -> None:
    await make_places(models)
    places = models.model(Place)
    assert await places.find().distinct(Place.kind) == ["bar", "cafe", "park"]
    assert await places.find(Place.kind == "cafe").distinct(Place.kind) == ["cafe"]
    assert await places.find().distinct(Place.rating) == [None, 3.0, 4.5]
    # An array gives its elements; an optional one stored as null gives None.
    assert await places.find().distinct(Place.tags) == ["loud", "quiet", "wifi"]
    assert await places.find().distinct(Place.labels) == [None, 1, 2]
    # Embedded documents decode into their class, and paths go into them.
    assert await places.find().distinct(Place.address.city) == ["Lund", "Oslo"]
    addresses = await places.find(Place.kind == "bar").distinct(Place.address)
    assert addresses == [Address(street="b", city="Lund")]
    (opened,) = await places.find().distinct(Place.opened)
    assert opened == datetime(2024, 5, 1, tzinfo=UTC)
    assert opened is not None
    assert opened.tzinfo is not None
    assert await places.find().distinct(F("kind")) == ["bar", "cafe", "park"]
    assert await places.find(Place.kind == "zoo").distinct(Place.kind) == []
    # The order, the hint, the timeout and the comment of the query go with it (the hint from 7.1).
    built = places.find(Place.rating >= 4).sort(Place.kind).hint("_id_").timeout(5).comment("why")
    assert await built.distinct(Place.kind) == ["bar", "cafe"]
    # A value that does not fit the field's type is refused, by name.
    await places.collection.insert_one({"_id": "p5", "kind": 5})
    with pytest.raises(bsonic.DocumentDecodeError, match=r"Place\.kind") as refused:
        await places.find().distinct(Place.kind)
    assert refused.value.model is Place
    assert [error.path for error in refused.value.errors] == ["kind"]


async def test_distinct_follows_the_session_and_settings_of_its_repository(
    models: bsonic.Client, topology: str
) -> None:
    await make_places(models)
    preferred = models.model(Place).with_options(read_preference="primaryPreferred", read_concern="local")
    assert await preferred.find().distinct(Place.kind) == ["bar", "cafe", "park"]
    if topology == "standalone":
        return

    async def read_in(session: bsonic.Session) -> tuple[list[str], list[str]]:
        places = session.model(Place)
        await places.create(Place(id="p9", kind="zoo"))
        # The transaction sees its own write; reads outside it do not, until it commits.
        return await places.find().distinct(Place.kind), await models.model(Place).find().distinct(Place.kind)

    assert await models.run_transaction(read_in) == (["bar", "cafe", "park", "zoo"], ["bar", "cafe", "park"])
    assert await models.model(Place).find().distinct(Place.kind) == ["bar", "cafe", "park", "zoo"]


async def test_ids_read_the_ids_of_what_a_query_finds(models: bsonic.Client) -> None:
    await make_places(models)
    places = models.model(Place)
    assert await places.find().sort(Place.id.desc()).ids() == ["p4", "p3", "p2", "p1"]
    assert await places.find(Place.kind == "cafe").sort(Place.id).ids() == ["p1", "p3"]
    assert await places.find().sort(Place.id).skip(1).limit(2).batch_size(1).ids() == ["p2", "p3"]
    made = await make_users(models, 3)
    assert await models.model(User).find().sort(User.email).ids() == [user.id for user in made]
    assert all(isinstance(id, ObjectId) for id in await models.model(User).find().ids())
    await places.collection.insert_one({"_id": 5, "kind": "odd"})
    with pytest.raises(bsonic.DocumentDecodeError, match="_id of a Place document"):
        await places.find(Place.kind == "odd").ids()


async def test_a_limit_of_0_reads_no_documents(models: bsonic.Client) -> None:
    await make_places(models)
    places = models.model(Place)
    with bsonic.collect() as usage:
        empty = places.find().limit(0)
        assert await empty.all() == []
        assert await empty.first() is None
        assert await empty.count() == 0
        assert await empty.ids() == []
        assert await empty.distinct(Place.kind) == []
        assert not await empty.exists()
        assert [place async for place in empty] == []
    assert usage.records == []  # MongoDB reads a limit of 0 as none: nothing is sent
    assert len(await places.find().limit(0).limit(None).all()) == 4


async def test_iteration_reads_batches_ahead_and_closes(models: bsonic.Client) -> None:
    made = await make_users(models, 30)
    users = models.model(User)
    for prefetch in (0, 1, 3):
        query = users.find().sort(User.email).batch_size(4).prefetch(prefetch)
        assert [user.id async for user in query] == [user.id for user in made]
    async with users.find().sort(User.email).batch_size(4).cursor() as cursor:
        async for user in cursor:
            if user.email == "005@example.com":
                break
    assert cursor._closed
    # A cancelled read leaves the cursor open, and loses nothing: the next read goes on.
    everyone = [user.id for user in made]
    for prefetch in (0, 1):
        waiting = users.find().sort(User.email).batch_size(2).prefetch(prefetch).cursor()
        task = asyncio.create_task(waiting.__anext__())
        await asyncio.sleep(0)  # the read waits for its first batch
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not waiting._closed
        assert [user.id async for user in waiting] == everyone
        reading = users.find().sort(User.email).batch_size(4).prefetch(prefetch).cursor()
        first = [await anext(reading) for _ in range(4)]
        await cancel_once_answered(anext(reading))
        assert [user.id for user in first] + [user.id async for user in reading] == everyone


@pytest.mark.parametrize("direction", [1, -1])
async def test_pages_follow_the_sort_with_nulls_and_ties(models: bsonic.Client, direction: int) -> None:
    made = await make_users(models, 23)
    users = models.model(User)
    key = User.age.asc() if direction == 1 else User.age.desc()
    query = users.find().sort(key).page_size(4)
    expected = await users.find().sort(key, User.id.asc() if direction == 1 else User.id.desc()).all()
    seen: list[ObjectId] = []
    page = await query.page()
    while True:
        seen.extend(user.id for user in page)
        assert len(page) <= 4
        if page.cursor is None:
            break
        page = await query.after(page.cursor).page()
    assert len(seen) == len(made)
    assert seen == [user.id for user in expected]
    with pytest.raises(bsonic.InvalidCursorError, match="another order"):
        users.find().sort(User.name).after((await query.page()).cursor)
    with pytest.raises(bsonic.InvalidCursorError, match="not a page cursor"):
        query.after("not-a-cursor!")


async def test_pages_of_the_default_order_and_the_last_page(models: bsonic.Client) -> None:
    made = await make_users(models, 5)
    users = models.model(User)
    page = await users.find().page_size(5).page()
    assert [user.id for user in page] == sorted(user.id for user in made)
    assert page.cursor is None
    assert not page.has_more
    first = await users.find().page_size(2).page()
    assert first.cursor is not None
    assert first.has_more
    rest = await users.find().page_size(10).after(first.cursor).page()
    assert [user.id for user in rest] == sorted(user.id for user in made)[2:]


@pytest.mark.parametrize("prefetch", [0, 1, 3])
@pytest.mark.parametrize("direction", [1, -1])
async def test_pages_are_the_pages_and_cursors_of_the_page_loop(
    models: bsonic.Client, direction: int, prefetch: int
) -> None:
    made = await make_users(models, 23)
    users = models.model(User)
    key = User.age.asc() if direction == 1 else User.age.desc()
    query = users.find().sort(key).page_size(4)
    by_hand: list[tuple[list[ObjectId], str | None]] = []
    page = await query.page()
    while True:
        by_hand.append(([user.id for user in page], page.cursor))
        if page.cursor is None:
            break
        page = await query.after(page.cursor).page()
    pages = [page async for page in query.prefetch(prefetch).pages()]
    assert [([user.id for user in page], page.cursor) for page in pages] == by_hand
    assert len(pages) == 6
    assert pages[-1].cursor is None
    assert all(page.cursor is not None for page in pages[:-1])
    everyone = await users.find().sort(key, User.id.asc() if direction == 1 else User.id.desc()).all()
    assert [user for page in pages for user in page] == everyone
    assert len(everyone) == len(made)
    # From a cursor: the pages after it.
    resumed = [page async for page in query.after(pages[1].cursor).pages()]
    assert [(list(page), page.cursor) for page in resumed] == [(list(page), page.cursor) for page in pages[2:]]


async def test_pages_of_a_query_without_documents_is_one_empty_page(models: bsonic.Client) -> None:
    pages = [page async for page in models.model(User).find(User.age > 100).pages()]
    assert [(page.items, page.cursor) for page in pages] == [([], None)]


async def test_pages_with_a_limit_cut_the_last_page(models: bsonic.Client) -> None:
    await make_users(models, 11)
    users = models.model(User)
    query = users.find().sort(User.email).page_size(4)
    everyone = await query.all()
    pages = [page async for page in query.limit(10).pages()]
    assert [len(page) for page in pages] == [4, 4, 2]
    assert [user for page in pages for user in page] == everyone[:10]
    # The cursor of the page that the limit cut continues after its last item.
    assert pages[-1].cursor is not None
    assert await query.after(pages[-1].cursor).all() == everyone[10:]
    # A limit that ends the result at a page's edge, or beyond it, leaves no cursor.
    for limit, sizes in ((11, [4, 4, 3]), (12, [4, 4, 3]), (8, [4, 4]), (3, [3]), (1, [1])):
        pages = [page async for page in query.limit(limit).pages()]
        assert [len(page) for page in pages] == sizes, limit
        assert (pages[-1].cursor is None) == (limit >= 11), limit
    assert [page async for page in query.limit(0).pages()] == []
    started = [page async for page in query.after(pages[0].cursor).limit(2).pages()]
    assert [user for page in started for user in page] == everyone[1:3]


async def test_pages_of_projected_and_partial_queries(models: bsonic.Client) -> None:
    made = await make_users(models, 9)
    users = models.model(User)
    query = users.find().sort(User.email).page_size(4)
    cards = await query.project(Card).all()
    pages = [page async for page in query.project(Card).pages()]
    assert [page.items for page in pages] == [cards[:4], cards[4:8], cards[8:]]
    assert pages[-1].cursor is None
    by_hand = [await query.project(Card).page()]
    by_hand.append(await query.after(by_hand[0].cursor).project(Card).page())
    by_hand.append(await query.after(by_hand[1].cursor).project(Card).page())
    assert [(page.items, page.cursor) for page in pages] == [(page.items, page.cursor) for page in by_hand]
    raw = [page async for page in query.raw().pages()]
    assert [len(page) for page in raw] == [4, 4, 1]
    assert [page.cursor for page in raw] == [page.cursor for page in pages]
    partial = [page async for page in query.only(User.name).pages()]
    assert [user.id for page in partial for user in page] == [user.id for user in made]
    assert all(user.name for page in partial for user in page)
    cut = [page async for page in query.limit(6).project(Card).pages()]
    assert [page.items for page in cut] == [cards[:4], cards[4:6]]


async def test_pages_follow_the_decode_policy_of_the_query(models: bsonic.Client) -> None:
    notes = models.model(Note)
    ids = [ObjectId() for _ in range(5)]
    await notes.collection.insert_many([{"_id": id, "title": "ok" if n != 1 else 5} for n, id in enumerate(ids)])
    query = notes.find().sort(Note.id).page_size(2)
    with pytest.raises(bsonic.DocumentDecodeError):
        _ = [page async for page in query.pages()]
    pages = [page async for page in query.on_decode_error("skip").pages()]
    assert [[note.id for note in page] for page in pages] == [[ids[0]], [ids[2], ids[3]], [ids[4]]]
    assert [page.cursor is None for page in pages] == [False, False, True]


async def test_leaving_the_pages_early_closes_the_cursor(
    models: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_users(models, 9)
    users = models.model(User)
    opened: list[Any] = []
    find_raw_batches = bsonic.Collection.find_raw_batches

    def spy(self: bsonic.Collection, *args: Any, **kwargs: Any) -> Any:
        opened.append(find_raw_batches(self, *args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(bsonic.Collection, "find_raw_batches", spy)
    for prefetch in (0, 1):
        opened.clear()
        query = users.find().sort(User.email).page_size(2).prefetch(prefetch)
        async for page in query.pages():
            assert len(page) == 2
            break  # the generator is finalized by the loop, in the next iteration of the event loop
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(opened) == 1
        assert not opened[0].alive
        opened.clear()
        async with contextlib.aclosing(query.pages()) as pages:
            assert len(await anext(pages)) == 2
        assert not opened[0].alive  # aclosing closes it at once
    assert len(await models.model(User).find().all()) == 9


async def test_pages_read_in_a_session(models: bsonic.Client) -> None:
    made = await make_users(models, 7)
    async with models.start_session() as session:
        pages = [page async for page in session.model(User).find().sort(User.email).page_size(3).pages()]
    assert [len(page) for page in pages] == [3, 3, 1]
    assert [user.id for page in pages for user in page] == [user.id for user in made]


# ---- documents that do not fit -------------------------------------------------------------------


class _Holder(bsonic.Document):
    data: Attr[Any] = field(default=None)


class Crate(bsonic.Model, collection="crates"):
    name: Attr[str] = field(default="")
    holder: Attr[_Holder | None] = field(default=None)
    holders: Attr[list[_Holder]] = field(default_factory=list)


def _nested(levels: int) -> dict[str, Any]:
    value: dict[str, Any] = {"a": 1}
    for _ in range(levels - 1):
        value = {"a": value}
    return value


async def test_an_update_refuses_a_value_too_deep_for_the_documents_that_models_read(models: bsonic.Client) -> None:
    # One request's value, set through a path inside an embedded document, would otherwise store
    # a document nested deeper than a write of the whole document takes, which every model read
    # of the collection then failed on.
    crates = models.model(Crate)
    crate = await crates.create(Crate(name="c", holder=_Holder(), holders=[_Holder()]))
    for path in (Crate.holder.data, Crate.holders.each().data):
        with pytest.raises(bsonic.InvalidDocumentError, match="nest more than 100 levels deep"):
            await crates.find(Crate.id == crate.id).update(path.set(_nested(99)))
    await crates.find(Crate.id == crate.id).update(Crate.holder.data.set(_nested(98)))
    assert [found.name for found in await crates.find().all()] == ["c"]


async def test_a_document_too_deep_for_models_is_a_decode_error_of_its_own(models: bsonic.Client) -> None:
    crates = models.model(Crate)
    good = await crates.create(Crate(name="good"))
    deep = await crates.create(Crate(name="deep", holder=_Holder(data={})))
    # Another writer's raw update stores more levels than a model reads (100).
    path = "holder.data." + ".".join(["a"] * 50)
    await crates.collection.update_one({"_id": {"$eq": deep.id}}, {"$set": {path: _nested(60)}})
    with pytest.raises(bsonic.DocumentDecodeError, match="nest more than 100 levels deep") as caught:
        await crates.find().all()
    assert caught.value.id == deep.id
    assert [crate.id for crate in await crates.find().on_decode_error("skip").all()] == [good.id]


async def test_decode_errors_raise_skip_or_call_a_function(models: bsonic.Client) -> None:
    notes = models.model(Note)
    good = await notes.create(Note(title="good"))
    bad = ObjectId()
    await notes.collection.insert_one({"_id": bad, "title": 5})
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await notes.find().all()
    assert caught.value.id == bad
    # An ObjectId id is named, so that the log line alone finds the document (never personal data).
    assert f"(document {bad!r} of {notes.collection.full_name}; " in str(caught.value)
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await notes.get(bad)
    assert f"(document {bad!r} of {notes.collection.full_name}; repair it)" in str(caught.value)
    skipped: list[bsonic.Event] = []
    models.on("document.skipped", skipped.append)
    assert [note.id for note in await notes.find().on_decode_error("skip").all()] == [good.id]
    assert len(skipped) == 1
    assert skipped[0].fields["model"] == "Note"
    assert skipped[0].fields["fields"] == ["title"]
    assert str(bad) not in skipped[0].message

    def replace(error: bsonic.DocumentDecodeError) -> Note | None:
        return Note(id=error.id, title="replaced")

    titles = sorted(note.title for note in await notes.find().on_decode_error(replace).all())
    assert titles == ["good", "replaced"]


async def insert_invalid_utf8(notes: bsonic.Repository[Note], field_name: str = "title") -> ObjectId:
    """Inserts a document whose string is not valid UTF-8, as another writer's driver may (a raw document)."""
    id = ObjectId()
    marker = "MARKER"
    document = bsonic._core.encode({"_id": id, field_name: marker})
    assert marker.encode() in document
    await notes.collection.insert_one(bsonic.RawDocument(document.replace(marker.encode(), b"ab\xff\xfe!!")))
    return id


async def test_a_decode_error_never_quotes_an_id_the_application_chose(models: bsonic.Client) -> None:
    # A str id may be data (an email address): it is in .id, and the message only says so.
    places = models.model(Place)
    email = "-".join(("ada", "example", "com"))
    await places.collection.insert_one({"_id": email, "kind": 5})
    for read in (lambda: places.find().all(), lambda: places.get(email)):
        with pytest.raises(bsonic.DocumentDecodeError) as caught:
            await read()
        assert caught.value.id == email
        assert email not in str(caught.value)
        assert f"a document of {places.collection.full_name}; its _id is in .id" in str(caught.value)


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
async def test_a_string_that_is_not_valid_utf8_fails_only_its_document(models: bsonic.Client) -> None:
    notes = models.model(Note)
    good = await notes.create(Note(title="good"))
    bad = await insert_invalid_utf8(notes)

    # Without a policy the read fails for that document, and the error says which and how to go on.
    reads = (
        lambda: notes.find().all(),
        lambda: notes.find().page_size(1).sort(Note.id).all(),
        lambda: notes.find(Note.id == bad).first(),
        lambda: notes.find(Note.id == bad).one(),
        lambda: notes.get(bad),
    )
    for position, read in enumerate(reads):
        with pytest.raises(bsonic.DocumentDecodeError, match=r"UTF-8") as caught:
            await read()
        message = str(caught.value)
        assert caught.value.id == bad
        assert [error.path for error in caught.value.errors] == ["title"]
        assert f"document {bad!r} of {notes.collection.full_name}" in message
        assert "\ufffd" not in message
        # get() has no policy to name; queries do.
        assert ('on_decode_error("skip")' in message) == (position < 4)

    # A policy covers it like any other document that does not fit.
    skipped: list[bsonic.Event] = []
    models.on("document.skipped", skipped.append)
    assert [note.id for note in await notes.find().on_decode_error("skip").all()] == [good.id]
    assert len(skipped) == 1
    assert skipped[0].fields["fields"] == ["title"]
    assert [note.id async for page in notes.find().on_decode_error("skip").page_size(1).pages() for note in page] == [
        good.id
    ]

    seen: list[bsonic.DocumentDecodeError] = []

    def replace(error: bsonic.DocumentDecodeError) -> Note | None:
        seen.append(error)
        return Note(id=error.id, title="replaced")

    titles = sorted(note.title for note in await notes.find().on_decode_error(replace).all())
    assert titles == ["good", "replaced"]
    assert [error.id for error in seen] == [bad]

    # The document is still there for the reads that do not decode it.
    assert await notes.find().count() == 2
    assert len(await notes.find().raw().all()) == 2


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
async def test_a_string_that_is_not_valid_utf8_in_a_nested_value_names_its_path(models: bsonic.Client) -> None:
    class Tagged(bsonic.Model, collection="tagged_notes"):
        tags: Attr[list[str]] = field(default_factory=list)
        labels: Attr[dict[str, str]] = field(default_factory=dict)

    tagged = models.model(Tagged)
    id = ObjectId()
    marker = b"MARKER"
    document = bsonic._core.encode({"_id": id, "tags": ["a", "MARKER"], "labels": {"k": "MARKER"}})
    await tagged.collection.insert_one(bsonic.RawDocument(document.replace(marker, b"ab\xff\xfe!!")))
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await tagged.get(id)
    assert sorted(error.path for error in caught.value.errors) == ["labels['k']", "tags[1]"]
    assert await tagged.find().on_decode_error("skip").all() == []


async def test_first_and_one_follow_the_decode_error_policy(models: bsonic.Client) -> None:
    notes = models.model(Note)
    await notes.collection.insert_one({"_id": ObjectId(), "title": 1})  # the first in id order: does not fit
    good = await notes.create(Note(title="good"))
    ordered = notes.find().sort(Note.id)
    with pytest.raises(bsonic.DocumentDecodeError):
        await ordered.first()
    with pytest.raises(bsonic.DocumentDecodeError):
        await ordered.one()
    skipped: list[bsonic.Event] = []
    models.on("document.skipped", skipped.append)
    # As all() would: the first document that fits, and the only one.
    first = await ordered.on_decode_error("skip").first()
    assert first is not None
    assert first.id == good.id
    assert (await ordered.on_decode_error("skip").one()).id == good.id
    assert len(skipped) == 2
    replaced = await ordered.on_decode_error(lambda error: Note(id=error.id, title="replaced")).first()
    assert replaced is not None
    assert replaced.title == "replaced"
    with pytest.raises(ValueError, match=r"one\(\) expects a single Note document, and several match the query"):
        await ordered.on_decode_error(lambda error: Note(id=error.id, title="replaced")).one()
    assert await notes.find(bsonic.raw_filter({"title": 1})).on_decode_error("skip").first() is None
    with pytest.raises(bsonic.DocumentNotFoundError):
        await notes.find(Note.id != good.id).on_decode_error("skip").one()
    # When the documents fit, the policy costs nothing: one() reads two documents.
    await notes.create(Note(title="other"))
    fitting = notes.find(bsonic.raw_filter({"title": {"$type": "string"}})).on_decode_error("skip")
    with bsonic.collect() as usage, pytest.raises(ValueError, match="several match"):
        await fitting.one()
    assert usage.documents_read == 2


class Lenient(bsonic.Model, collection="notes", on_decode_error="skip"):
    title: Attr[str]


async def test_models_declare_what_queries_do_with_documents_that_do_not_fit(models: bsonic.Client) -> None:
    await models.model(Lenient).collection.insert_many([{"title": "a"}, {"title": 1}])
    assert [item.title for item in await Lenient.find(models).all()] == ["a"]
    with pytest.raises(bsonic.DocumentDecodeError):
        await Lenient.find(models).on_decode_error("raise").all()
    first = await Lenient.find(models).sort(Lenient.title).first()  # numbers sort before strings: 1 first
    assert first is not None
    assert first.title == "a"
    assert (await Lenient.find(models).one()).title == "a"


# ---- polymorphic models --------------------------------------------------------------------------


class Animal(bsonic.Model, collection="animals"):
    name: Attr[str]


class Dog(Animal, entity="dog"):
    tricks: Attr[int] = field(default=0)


class Puppy(Dog, entity="puppy"):
    pass


class Cat(Animal, entity="cat"):
    lives: Attr[int] = field(default=9)


async def test_repositories_of_subclasses_see_their_documents_only(models: bsonic.Client) -> None:
    animals = models.model(Animal)
    dogs = models.model(Dog)
    rex = await dogs.create(Dog(name="Rex"))
    tom = await models.model(Cat).create(Cat(name="Tom"))
    pip = await models.model(Puppy).create(Puppy(name="Pip"))
    plain = await animals.create(Animal(name="Plain"))
    assert sorted(type(animal).__name__ for animal in await animals.find().all()) == ["Animal", "Cat", "Dog", "Puppy"]
    assert sorted(dog.name for dog in await dogs.find().all()) == ["Pip", "Rex"]
    assert await dogs.get(tom.id) is None
    assert await dogs.find().count() == 2
    with pytest.raises(bsonic.DocumentNotFoundError, match="is a Cat, not a Dog"):
        await dogs.update(tom.id, Dog.tricks.increment())
    assert await dogs.delete(tom.id) is None
    assert await animals.get(tom.id) is not None
    upserted = await dogs.update(ObjectId(), Dog.name.set_on_insert("New"), Dog.tricks.increment(), upsert=True)
    assert type(upserted) is Dog
    assert (await stored(models, Dog, upserted.id))["_type"] == "dog"
    loaded = await animals.get_or_raise(rex.id)
    assert type(loaded) is Dog
    loaded.name = "Rexy"
    await loaded.save()
    assert (await stored(models, Dog, rex.id)) == {"_id": rex.id, "name": "Rexy", "tricks": 0, "_type": "dog"}
    assert await dogs.delete_many(bsonic.raw_filter({})) == 3
    assert {animal.id for animal in await animals.find().all()} == {tom.id, plain.id}
    del pip


# ---- partial and shaped reads --------------------------------------------------------------------


class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[int]
    ends: Attr[int]
    room: Attr[str] = field(default="")
    owner: Attr[ObjectId]
    version: Attr[str] = bsonic.version()

    shard_key = bsonic.ShardKey("owner", "id")

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


class Card(bsonic.Document):
    id: Attr[ObjectId] = field(stored_name="_id")
    name: Attr[str]
    age: Attr[int | None] = field(default=None)


async def test_only_reads_partial_instances_that_save_the_fields_they_read(models: bsonic.Client) -> None:
    made = await make_users(models, 3)
    users = models.model(User)
    made[0].tags = ["a"]
    made[0].address = Address(street="s", city="c")
    await made[0].save()
    query = users.find().sort(User.email)
    with bsonic.collect() as usage:
        cards = await query.only(User.name, User.age).all()
    assert usage.records[0].command == "find"
    assert [card.name for card in cards] == [user.name for user in made]
    card = cards[0]
    assert (card.id, card.version) == (made[0].id, made[0].version)  # always read
    with pytest.raises(bsonic.FieldNotLoadedError, match=r"User\.email was not read: a projection left it out"):
        card.email  # noqa: B018
    with pytest.raises(AttributeError):
        card.tags  # noqa: B018
    assert "email" not in repr(card)
    # save() writes the changes to the fields it read, checks the version, and leaves the others.
    card.name = "Renamed"
    card.age = 4
    await card.save()
    whole = await users.get_or_raise(card.id)
    assert (whole.name, whole.age, whole.email, whole.tags, whole.address) == (
        "Renamed",
        4,
        made[0].email,
        ["a"],
        Address(street="s", city="c"),
    )
    assert card.version == whole.version != made[0].version
    with pytest.raises(bsonic.FieldNotLoadedError):
        card.email  # noqa: B018
    stale = await query.only(User.name).first()
    assert stale is not None
    await users.update(whole, User.visits.increment())
    stale.name = "Late"
    with pytest.raises(bsonic.VersionConflictError):
        await stale.save()
    # Writes of the whole document refuse it; refresh() reads it whole.
    with pytest.raises(
        ValueError, match=r"User\.put\(\): this instance holds only the fields only\(\) or exclude\(\) read"
    ):
        await users.put(card)
    with pytest.raises(ValueError, match=r"create\(\) writes the document whole"):
        await users.create(card)
    with pytest.raises(ValueError, match="holds only the fields a projection read"):
        card.copy()
    batch = models.batch_writer()
    batch.put(card)  # batches and transactions prepare their writes as the repository does
    with pytest.raises(ValueError, match=r"put\(\) writes the document whole"):
        await batch.flush()
    await card.refresh()
    assert card.email == made[0].email
    card.email = "new@example.com"
    await users.put(card)
    # update() of a partial instance refills it with the whole document it returns.
    other = await users.find(User.id == card.id).only(User.name).one()
    await other.update(User.visits.increment())
    assert (other.visits, other.email) == (2, "new@example.com")


async def test_exclude_reads_every_other_field(models: bsonic.Client) -> None:
    await make_places(models)
    places = models.model(Place)
    slim = await places.find().sort(Place.id).exclude(Place.tags, Place.address).all()
    assert [(place.id, place.kind) for place in slim] == [("p1", "cafe"), ("p2", "bar"), ("p3", "cafe"), ("p4", "park")]
    with pytest.raises(bsonic.FieldNotLoadedError, match=r"Place\.tags"):
        slim[0].tags  # noqa: B018
    slim[0].rating = 5.0
    await slim[0].save()
    whole = await places.get_or_raise("p1")
    assert (whole.rating, whole.tags, whole.address) == (5.0, ["wifi", "quiet"], Address(street="a", city="Oslo"))
    # A page reads its sort fields, which its cursor takes from the last document.
    page = await places.find().sort(Place.address.city).exclude(Place.address, Place.tags).page_size(2).page()
    assert [place.id for place in page] == ["p3", "p2"]
    assert page.items[1].address == Address(street="b", city="Lund")
    rest = await places.find().sort(Place.address.city).exclude(Place.address).page_size(2).after(page.cursor).page()
    assert [place.id for place in rest] == ["p1", "p4"]


async def test_partial_instances_keep_the_shard_key_and_the_type_attribute(
    models: bsonic.Client, topology: str
) -> None:
    if topology == "sharded":
        await models.shard_collection(Booking)
    bookings = models.model(Booking)
    owner = ObjectId()
    booking = await bookings.create(Booking(starts=1, ends=2, room="a", owner=owner))
    partial = await bookings.find().only(Booking.room).one()
    assert (partial.owner, partial.version) == (owner, booking.version)
    partial.room = "b"
    await partial.save()  # targets its shard; the validator reads fields not read, so it does not judge
    assert (await stored(models, Booking, booking.id))["room"] == "b"
    times = await bookings.find().only(Booking.starts, Booking.ends).one()
    times.ends = 0
    with pytest.raises(bsonic.ValidationError, match="ends must be after starts"):
        await times.save()
    # A partial read of a polymorphic model reads the type attribute: documents keep their class.
    await models.model(Dog).create(Dog(name="Rex", tricks=3))
    await models.model(Cat).create(Cat(name="Tom"))
    animals = await models.model(Animal).find().sort(Animal.name).only(Animal.name).all()
    assert [(type(animal).__name__, animal.name) for animal in animals] == [("Dog", "Rex"), ("Cat", "Tom")]
    with pytest.raises(bsonic.FieldNotLoadedError, match=r"Dog\.tricks"):
        animals[0].tricks  # noqa: B018  # type: ignore[attr-defined]
    dogs = await models.model(Animal).find().only(Dog.tricks).all()
    assert sorted(getattr(animal, "tricks", None) or 0 for animal in dogs if isinstance(animal, Dog)) == [3]


async def test_read_only_instances_keep_no_bytes_and_write_by_id(models: bsonic.Client) -> None:
    made = await make_users(models, 2)
    users = models.model(User)
    first, second = await users.find().sort(User.email).read_only().all()
    assert (first.email, first.is_loaded) == (made[0].email, False)
    first.name = "Changed"
    with pytest.raises(ValueError, match=r"User\.save\(\): this instance was read with read_only\(\)"):
        await first.save()
    with pytest.raises(ValueError, match=r"User\.update\(\): this instance was read with read_only\(\)"):
        await first.update(User.visits.increment())
    with pytest.raises(ValueError, match="read with read_only"):
        await first.increment(User.visits)
    await users.update(first.id, User.visits.increment())
    # delete() checks the version read: the update by id changed it.
    with pytest.raises(bsonic.VersionConflictError):
        await first.delete()
    assert await second.delete() is not None
    # put() cannot check the immutable fields (User.country) of an instance without its bytes.
    again = await users.find().read_only().one()
    again.country = "NO"
    with pytest.raises(ValueError, match=r"immutable fields \(User\.country\) against: refresh\(\) it first"):
        await users.put(again)
    # Of a model without them, put() writes it whole, and binds it as a write does.
    await make_places(models)
    places = models.model(Place)
    place = await places.find(Place.id == "p1").read_only().one()
    place.kind = "bar"
    await places.put(place)
    place.rating = 1.0
    await place.save()
    assert (await places.get_or_raise("p1")).kind == "bar"
    assert (await places.get_or_raise("p1")).rating == 1.0
    partial = await users.find().only(User.name).read_only().one()
    with pytest.raises(ValueError, match="read_only"):
        await partial.save()
    await partial.refresh()
    partial.name = "Whole"
    await partial.save()
    assert (await users.get_or_raise(partial.id)).name == "Whole"


async def test_project_reads_the_fields_of_a_smaller_class(models: bsonic.Client) -> None:
    made = await make_users(models, 4)
    users = models.model(User)
    query = users.find().sort(User.email)
    cards = await query.project(Card).all()
    assert cards == [Card(id=user.id, name=user.name, age=user.age) for user in made]
    assert await users.find(User.email == made[0].email).project(Card).one() == cards[0]
    assert await users.find(User.email == "nobody").project(Card).first() is None
    assert [card.id async for card in query.skip(2).project(Card)] == [made[2].id, made[3].id]
    async with query.project(Card).cursor() as cursor:
        assert [card.id async for card in cursor] == [user.id for user in made]
    page = await query.page_size(3).project(Card).page()
    assert page.items == cards[:3]
    assert await query.page_size(3).after(page.cursor).project(Card).all() == cards[3:]

    class Named(bsonic.Document):
        name: Attr[str]

    assert await query.limit(2).project(Named).all() == [Named(name=user.name) for user in made[:2]]
    # A document that does not fit is decoded with on_decode_error, as reads of instances are.
    await users.collection.insert_one({"email": "zzz", "name": 5})
    with pytest.raises(bsonic.DocumentDecodeError, match="name"):
        await query.project(Named).all()
    assert len(await query.on_decode_error("skip").project(Named).all()) == 4


async def test_project_reads_epoch_milliseconds_into_fields_with_the_codec(models: bsonic.Client) -> None:
    class Event(bsonic.Model, collection="project_millis_events"):
        name: Attr[str]
        at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
        made: Attr[datetime] = bsonic.created_at()

    class Same(bsonic.Document):
        at: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())
        made: Attr[datetime]  # a BSON date in the model: no codec

    class Raw(bsonic.Document):
        at: Attr[int]  # the stored number itself

    at = datetime(2026, 12, 6, 12, 0, 0, 123000, tzinfo=UTC)
    events = models.model(Event)
    created = await events.create(Event(name="launch", at=at))
    assert [(card.at, card.made) for card in await events.find().project(Same).all()] == [(at, created.made)]
    assert [card.at for card in await events.find().project(Raw).all()] == [1796558400123]


async def test_raw_reads_raw_documents(models: bsonic.Client) -> None:
    made = await make_users(models, 2)
    users = models.model(User)
    documents = await users.find().sort(User.email).only(User.email).raw().all()
    first = documents[0]
    assert isinstance(first, bsonic.RawDocument)
    assert dict(first) == {"_id": made[0].id, "email": made[0].email, "version": made[0].version}
    assert (first["email"], first.get("name"), "email" in first, len(first)) == (made[0].email, None, True, 3)
    assert list(first.keys()) == ["_id", "email", "version"]
    with pytest.raises(KeyError):
        first["name"]
    assert "example.com" not in repr(first)
    whole = await users.find(User.email == made[1].email).raw().first()
    assert whole is not None
    assert whole.decode() == await stored(models, User, made[1].id)
    assert bytes(whole) == bytes(bsonic.RawDocument(bytes(whole)))
    await users.collection.insert_one({"email": 5})  # raw documents are not decoded into the model
    assert len([document async for document in users.find().raw()]) == 3


# ---- the rest ------------------------------------------------------------------------------------


async def test_batch_get_keeps_the_order_given(models: bsonic.Client) -> None:
    made = await make_users(models, 5)
    users = models.model(User)
    ids = [made[3].id, ObjectId(), made[0].id, made[3].id]
    assert [user.id for user in await users.batch_get(ids)] == [made[3].id, made[0].id, made[3].id]
    assert await users.batch_get([]) == []


class UserRepository(bsonic.Repository[User]):
    async def by_email(self, email: str) -> User | None:
        return await self.find(User.email == email).first()


async def test_repository_subclasses_bind_what_they_read(models: bsonic.Client) -> None:
    await User.create(models, email="ada@example.com", name="Ada")
    repository = UserRepository(models)
    assert repository.model_class is User
    ada = await repository.by_email("ada@example.com")
    assert ada is not None
    ada.name = "Ada L"
    await ada.save()
    assert (await repository.get_or_raise(ada.id)).name == "Ada L"


async def test_collection_names_follow_the_client(mongodb_uri: str, database: bsonic.Database, app_name: str) -> None:
    from tests.integration.conftest import with_database

    uri = with_database(mongodb_uri, database.name)
    async with bsonic.Client(uri, collection_prefix="dev_", collection_names={"notes": "notes_v2"}) as client:
        assert client.default_database == database.name
        assert client.model(User).collection.name == "dev_users"
        assert client.model(Note).collection.name == "notes_v2"
        assert client.collection("legacy").full_name == f"{database.name}.dev_legacy"
        await Note.create(client, title="t")
        assert await database["notes_v2"].count_documents() == 1


async def test_with_options_and_untyped_paths(models: bsonic.Client) -> None:
    users = models.model(User).with_options(write_concern=bsonic.WriteConcern(w=1), read_preference="primary")
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    assert ada._bsonic_repo is users  # type: ignore[attr-defined]
    await users.collection.update_one({"_id": ada.id}, {"$set": {"legacy": 1}})
    await ada.refresh()
    await ada.update(F("legacy").remove())
    assert "legacy" not in await stored(models, User, ada.id)


# ---- writes whose outcome is unknown, and cancelled writes (design section 6.7) ----------------


async def cancelled_after_sending(
    client: bsonic.Client, fail_points: FailPoints, command: str, write: Callable[[], Awaitable[object]]
) -> bsonic.Event:
    """Cancels ``write`` while the server holds its command, and returns its ``operation.cancelled`` event.

    It cancels once the server holds the command, never after a fixed delay: a write cancelled
    before it was sent (hooks, delete rules, a connection checked out on a loaded machine) is
    dropped unsent, and no event follows (#220).
    """
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    unsubscribe = client.on("operation.cancelled", reported.put_nowait)
    try:
        async with fail_points.fail([command], blockConnection=True, blockTimeMS=500):
            await cancel_once_held(write(), fail_points)
            return await cancelled_event(reported)
    finally:
        unsubscribe()


async def test_a_cancelled_create_that_was_applied_is_settled_by_creating_again(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = User(email="ada@example.com", name="Ada")
    event = await cancelled_after_sending(models, fail_points, "insert", lambda: users.create(ada))
    assert event.fields["outcome"] == "applied"
    assert not ada.is_loaded  # as before the call
    assert await users.create(ada) is ada  # it was applied: settled, not sent again
    assert ada.is_loaded
    assert (await stored(models, User, ada.id))["version"] == ada.version
    assert await users.find().count() == 1
    ada.name = "Ada Lovelace"
    await ada.save()


async def test_a_cancelled_write_is_settled_and_refreshed_once_the_core_finished_it(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    # A write cancelled once it was sent goes on until the server answers: the next write of its
    # instance, and refresh(), read only then, or they read before it was applied.
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    models.on("operation.cancelled", reported.put_nowait)
    notes = models.model(Note)
    note = Note(title="draft")
    async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(notes.create(note), fail_points)
        async with asyncio.timeout(30):
            assert await notes.create(note) is note  # found applied: not sent again
    event = await cancelled_event(reported)
    assert event.fields["outcome"] == "applied", "the create was sent once, and applied"
    assert note.is_loaded
    async with fail_points.fail(["findAndModify"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(notes.update(note, Note.stars.increment()), fail_points)
        async with asyncio.timeout(30):
            await notes.refresh(note)
    assert note.stars == 1
    assert (await cancelled_event(reported)).fields["outcome"] == "applied"


@pytest.mark.parametrize("cancel", [cancel_once_answered, cancel_once_handed_over])
async def test_a_write_cancelled_once_it_finished_is_reported_and_remembered(
    models: bsonic.Client, cancel: Callable[[Awaitable[object], bsonic.Client], Awaitable[None]]
) -> None:
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    models.on("operation.cancelled", reported.put_nowait)
    notes = models.model(Note)
    note = await notes.create(Note(title="draft"))
    await cancel(notes.update(note, Note.stars.increment()), models)
    event = await asyncio.wait_for(reported.get(), 10)
    assert (event.fields["outcome"], event.fields["operation"]) == ("applied", "find_one_and_update")
    assert note.stars == 0  # as before the call, with the update remembered
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match=r"refresh\(\) the instance"):
        await notes.update(note, Note.stars.increment())
    await notes.refresh(note)
    assert note.stars == 1
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    await cancel(users.update(ada, User.visits.increment()), models)
    assert (await asyncio.wait_for(reported.get(), 10)).fields["outcome"] == "applied"
    assert await users.update(ada, User.visits.increment()) is ada  # its retry: settled, not sent again
    assert ada.visits == 1
    assert (await stored(models, User, ada.id))["visits"] == 1
    assert reported.empty()


async def test_a_create_whose_answer_was_lost_is_sent_again_by_the_next_call(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    notes = models.model(Note)
    note = Note(title="draft")
    expected = r"create\(\) of a Note: .*\(create\(\) again\)"
    async with fail_points.fail(["insert"], times=2, closeConnection=True):  # the retry's too
        with pytest.raises(bsonic.WriteOutcomeUnknownError, match=expected) as caught:
            await notes.create(note)
    assert not caught.value.retryable
    assert caught.value.operation == "insert_one"
    assert isinstance(caught.value.__cause__, bsonic.WriteOutcomeUnknownError)
    assert isinstance(caught.value.__cause__.__cause__, bsonic.NetworkError)
    assert not note.is_loaded
    assert await notes.create(note) is note  # not applied: sent again
    assert note.is_loaded
    assert await notes.find().count() == 1


async def test_a_cancelled_save_that_was_applied_succeeds_without_writing_again(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    read = ada.version
    ada.name = "Ada Lovelace"
    event = await cancelled_after_sending(models, fail_points, "update", lambda: users.save(ada))
    assert event.fields["outcome"] == "applied"
    assert ada.version == read
    await users.save(ada)  # the stored version is the one the save set: no conflict, nothing sent
    assert ada.version != read
    assert (await stored(models, User, ada.id))["version"] == ada.version
    ada.visits = 2
    await users.save(ada)
    assert (await stored(models, User, ada.id))["visits"] == 2


async def test_an_update_whose_outcome_was_unknown_is_not_applied_twice(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    event = await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: users.update(ada, User.visits.increment())
    )
    assert event.fields["outcome"] == "applied"
    assert ada.visits == 0
    assert await users.update(ada, User.visits.increment()) is ada  # its retry: settled, not sent again
    assert ada.visits == 1
    await users.update(ada, User.visits.increment(2))  # other actions go on from there
    assert ada.visits == 3
    assert (await stored(models, User, ada.id))["visits"] == 3


async def test_an_unknown_update_of_an_unversioned_model_waits_for_a_refresh(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    notes = models.model(Note)
    note = await notes.create(Note(title="draft"))
    event = await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: notes.update(note, Note.stars.increment())
    )
    assert event.fields["outcome"] == "applied"
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match=r"refresh\(\) the instance"):
        await notes.update(note, Note.stars.increment())
    with pytest.raises(bsonic.WriteOutcomeUnknownError):
        await note.save()
    await notes.refresh(note)
    assert note.stars == 1
    await notes.update(note, Note.stars.increment())
    assert (await stored(models, Note, note.id))["stars"] == 2
    # A save with a condition cannot be told apart from another writer's either.
    note.title = "final"
    event = await cancelled_after_sending(
        models, fail_points, "update", lambda: notes.save(note, condition=Note.stars == 2)
    )
    assert event.fields["outcome"] == "applied"
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match="a write with a condition"):
        await notes.delete(note)


async def test_an_unknown_write_of_an_unversioned_model_is_settled_by_its_document_being_gone(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    notes = models.model(Note)
    note = await notes.create(Note(title="draft"))
    await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: notes.update(note, Note.stars.increment())
    )
    await notes.collection.delete_one({"_id": note.id})  # another writer
    assert await notes.create(note) is note  # what the update did no longer matters
    assert (await stored(models, Note, note.id))["stars"] == 0
    await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: notes.update(note, Note.stars.increment())
    )
    await notes.collection.delete_one({"_id": note.id})
    with pytest.raises(bsonic.DocumentNotFoundError):
        await notes.refresh(note)  # it forgets the write all the same
    assert await notes.create(note) is note


async def test_an_applied_update_keeps_the_changes_made_to_the_instance_since(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: users.update(ada, User.visits.increment())
    )
    ada.name = "Ada Lovelace"
    await users.save(ada)  # settles the update, then saves the change
    assert (ada.name, ada.visits) == ("Ada Lovelace", 1)
    document = await stored(models, User, ada.id)
    assert (document["name"], document["visits"], document["version"]) == ("Ada Lovelace", 1, ada.version)
    # A change of a field that the update changed too would lose one of them.
    await cancelled_after_sending(
        models, fail_points, "findAndModify", lambda: users.update(ada, User.name.set("Countess"))
    )
    ada.name = "Ada King"
    with pytest.raises(ValueError, match=r"changed name, which the instance has unsaved changes of; refresh\(\)"):
        await users.save(ada)
    assert ada.name == "Ada King"
    assert (await stored(models, User, ada.id))["name"] == "Countess"
    await users.refresh(ada)
    assert ada.name == "Countess"
    ada.name = "Ada King"
    await users.save(ada)
    assert (await stored(models, User, ada.id))["name"] == "Ada King"


async def test_a_batch_write_that_succeeds_settles_an_earlier_unknown_write(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = User(email="ada@example.com", name="Ada")
    async with fail_points.fail(["insert"], times=2, closeConnection=True):
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await users.create(ada)
    await users.batch_put([ada])  # it replaces whatever the create did
    ada.name = "Ada Lovelace"
    await users.save(ada)
    assert (await stored(models, User, ada.id))["name"] == "Ada Lovelace"


async def test_a_cancelled_delete_that_was_applied_returns_none_once_settled(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    event = await cancelled_after_sending(models, fail_points, "findAndModify", lambda: users.delete(ada))
    assert event.fields["outcome"] == "applied"
    assert ada.is_loaded
    assert await users.delete(ada) is None
    assert not ada.is_loaded
    assert await users.get(ada.id) is None


async def test_a_cancelled_delete_without_returning_that_was_applied_returns_true_once_settled(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    users = models.model(User)
    ada = await users.create(User(email="ada@example.com", name="Ada"))
    event = await cancelled_after_sending(models, fail_points, "delete", lambda: users.delete(ada, returning=False))
    assert event.fields["outcome"] == "applied"
    assert ada.is_loaded
    # Its earlier delete deleted it: the call returns as if it had (ADR 0027), as batch_delete() counts it.
    assert await users.delete(ada, returning=False) is True
    assert not ada.is_loaded
    assert await users.get(ada.id) is None


async def test_an_unknown_write_of_a_batch_is_settled_by_the_instance(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    notes = models.model(Note)
    note = Note(title="draft")
    async with fail_points.fail(["insert"], times=2, closeConnection=True):
        with pytest.raises(bsonic.BatchWriteError) as caught:
            await notes.batch_create([note])
    (failed,) = caught.value.failed
    assert isinstance(failed.error, bsonic.WriteOutcomeUnknownError)
    assert await notes.create(note) is note  # not applied: sent again
    assert await notes.find().count() == 1


# ---- datetimes stored as epoch milliseconds -------------------------------------------------------

MILLIS = bsonic.EpochMillisCodec()


class Reading(bsonic.Model, collection="readings"):
    sensor: Attr[str] = field(unique=True)
    at: Attr[datetime] = field(codec=MILLIS)
    value: Attr[int] = field(default=0)
    created: Attr[datetime] = bsonic.created_at(codec=MILLIS)
    updated: Attr[datetime] = bsonic.updated_at(codec=MILLIS)


async def _all_stored_as_longs(models: bsonic.Client) -> None:
    """Every document of Reading stores its three datetimes as 64-bit integers."""
    collection = models.model(Reading).collection
    total = await collection.count_documents({})
    for key in ("at", "created", "updated"):
        assert await collection.count_documents({key: {"$type": "long"}}) == total, key


async def test_epoch_millis_are_stored_as_milliseconds_by_every_write(models: bsonic.Client, topology: str) -> None:
    readings = models.model(Reading)
    await models.ensure_indexes(Reading)
    at = datetime(2024, 5, 1, 10, 30, 15, 123000, tzinfo=UTC)
    first = await readings.create(Reading(sensor="a", at=at))
    stored = await readings.collection.find_one({"_id": first.id})
    assert stored is not None
    assert stored["at"] == 1714559415123
    assert stored["created"] == stored["updated"] == int(first.created.timestamp() * 1000)
    assert await readings.get(first.id) == first
    first.at = datetime(1970, 1, 1, tzinfo=UTC)  # 0: still a 64-bit integer
    await first.save()
    await first.update(Reading.value.increment(1))  # updated_at in the update's $set
    await readings.update(first.id, Reading.at.set(at))
    await readings.update(ObjectId(), Reading.sensor.set("b"), Reading.at.set(at), upsert=True)  # created on insert
    made, created = await readings.get_or_create(Reading.sensor == "c", at=at)
    assert created
    assert made.created == made.updated
    async with models.batch_writer() as batch:
        batch.create(Reading(sensor="d", at=at))
        made.value = 5
        batch.save(made)
    if topology != "standalone":
        async with models.transaction() as transaction:
            transaction.create(Reading(sensor="e", at=at))
            transaction.update(first, Reading.value.increment(1))
    await _all_stored_as_longs(models)
    # Conditions and sorts compare the stored milliseconds.
    later = await readings.find(Reading.at > datetime(2024, 5, 1, 10, 30, 15, 122000, tzinfo=UTC)).count()
    assert later == await readings.find(Reading.at == at).count() == await readings.find().count()
    assert await readings.find(Reading.at > at).count() == 0
    newest = await readings.find().sort(Reading.updated.desc()).first()
    assert newest is not None
    await readings.collection.insert_one(
        {"sensor": "js", "at": 1714559415123.0, "value": 0}
    )  # a double from JavaScript
    assert (await readings.find(Reading.sensor == "js").one()).at == at
    # Pages sort on them: they are numbers, whatever their BSON type.
    query = readings.find().sort(Reading.at.desc(), Reading.created).page_size(2)
    seen: list[str] = []
    cursor = None
    while True:
        page = await query.after(cursor).page()
        seen.extend(reading.sensor for reading in page)
        if page.cursor is None:
            break
        cursor = page.cursor
    everything = await readings.find().sort(Reading.at.desc(), Reading.created, Reading.id).all()
    assert seen == [reading.sensor for reading in everything]
    assert len(seen) == len(everything) > 2


class Visit(bsonic.Model, collection="visits"):
    seen: Attr[datetime]
    tags: Attr[list[str]] = field(default_factory=list)
    nick: Attr[str] = field(default="")


async def test_add_to_set_set_now_and_rename_through_update_of_ids_and_instances(models: bsonic.Client) -> None:
    visits = models.model(Visit)
    id = ObjectId()
    await visits.update(id, Visit.seen.set_now(), Visit.tags.add_to_set(["a"]), upsert=True)  # inserts the document
    await visits.update(id, Visit.tags.add_to_set(["a", "b"]))
    stored = await models.collection("visits").find_one({"_id": id})
    assert stored is not None
    assert stored["tags"] == ["a", "b"]
    assert stored["seen"].microsecond % 1000 == 0
    await models.collection("visits").update_one({"_id": id}, {"$set": {"old_nick": "ada"}})
    await visits.update(id, Visit.nick.rename_from("old_nick"))
    visit = await Visit.get(models, id)
    assert visit is not None
    assert visit.nick == "ada"
    assert "old_nick" not in (await models.collection("visits").find_one({"_id": id}) or {})
    before = visit.seen
    await visit.update(Visit.seen.set_now())  # the instance holds what the server stored
    assert visit.seen >= before
    stored = await models.collection("visits").find_one({"_id": id})
    assert stored is not None
    assert stored["seen"].replace(tzinfo=UTC) == visit.seen


# ---- writes by filter: Query.update(), Query.delete(), update_many(upsert=True) -----------------


async def test_update_many_upserts_with_the_defaults_of_an_insert(models: bsonic.Client) -> None:
    users = models.model(User)
    result = await users.update_many(
        User.email == "ada@example.com", User.name.set("Ada"), User.age.increment(), upsert=True
    )
    assert (result.matched_count, result.modified_count) == (0, 0)
    assert result.upserted_id is not None
    ada = await users.get_or_raise(result.upserted_id)
    assert (ada.email, ada.name, ada.age, ada.country, ada.tags) == ("ada@example.com", "Ada", 1, "SE", [])
    assert abs(ada.created_at - ada.updated_at).total_seconds() < 5  # both stamped by the upsert
    assert len(ada.version) == 16
    # The next call finds it, and updates it: created_at stays.
    result = await users.update_many(
        User.email == "ada@example.com", User.name.set("Ada L"), User.age.increment(), upsert=True
    )
    assert (result.matched_count, result.modified_count, result.upserted_id) == (1, 1, None)
    again = await users.get_or_raise(ada.id)
    assert (again.name, again.age, again.created_at) == ("Ada L", 2, ada.created_at)
    assert await users.find().count() == 1
    # Without upsert, nothing is inserted.
    result = await users.update_many(User.email == "none@example.com", User.name.set("X"))
    assert (result.matched_count, result.upserted_id) == (0, None)
    assert await users.find().count() == 1


async def test_update_many_upserts_of_a_subclass_make_documents_of_its_entity(models: bsonic.Client) -> None:
    dogs = models.model(Dog)
    result = await dogs.update_many(Dog.name == "Rex", Dog.tricks.increment(2), upsert=True)
    assert result.upserted_id is not None
    document = await stored(models, Dog, result.upserted_id)
    assert (document["name"], document["tricks"], document["_type"]) == ("Rex", 2, "dog")


async def test_queries_update_and_delete_the_documents_they_find(models: bsonic.Client) -> None:
    users = models.model(User)
    for index in range(4):
        await users.create(User(email=f"u{index}@example.com", name=f"U{index}", age=index % 2))
    result = await users.find(User.age == 0).update(User.visits.increment(3))
    assert (result.matched_count, result.modified_count) == (2, 2)
    assert sorted(user.visits for user in await users.find().all()) == [0, 0, 3, 3]
    # Conditions given in several calls all hold; the actions' guards join them.
    result = await users.find(User.age == 0).filter(User.email == "u0@example.com").update(User.visits.increment(8))
    assert result.matched_count == 0  # 3 + 8 is beyond le=10: its guard leaves it alone
    assert await users.find(User.age == 0).filter(User.email == "u0@example.com").delete() == 1
    assert await users.find(User.age == 1).delete() == 2
    assert [user.email for user in await users.find().all()] == ["u2@example.com"]
    # An explicit filter for every document.
    assert await users.find(bsonic.raw_filter({})).delete() == 1
    assert await users.find().count() == 0


async def test_queries_of_a_subclass_write_its_entities_only(models: bsonic.Client) -> None:
    await models.model(Dog).create(Dog(name="Rex"))
    await models.model(Puppy).create(Puppy(name="Pip"))
    await models.model(Cat).create(Cat(name="Tom"))
    animals = models.model(Animal)
    result = await models.model(Dog).find(Dog.name != "x").update(Dog.tricks.increment())
    assert result.matched_count == 2  # the dog and the puppy
    assert (await models.model(Cat).find(Cat.name == "Tom").update(Cat.lives.decrement())).matched_count == 1
    assert await models.model(Dog).find(Dog.name == "Tom").delete() == 0  # Tom is a cat
    assert await models.model(Dog).find(Dog.name != "x").delete() == 2
    assert [animal.name for animal in await animals.find().all()] == ["Tom"]


async def test_queries_send_their_hint_and_comment_with_the_write(models: bsonic.Client) -> None:
    users = models.model(User)
    await users.create(User(email="a@example.com", name="A"))
    await users.collection.create_index({"name": 1}, name="by_name")
    assert (
        await users.find(User.name == "A").hint("by_name").comment("cleanup").update(User.visits.increment())
        is not None
    )
    assert await users.find(User.name == "A").hint({"name": 1}).comment("cleanup").delete() == 1
    with pytest.raises(bsonic.BsonicError):
        await users.find(User.name == "A").hint("no_such_index").delete()


async def test_a_session_repository_writes_by_query_in_its_transaction(models: bsonic.Client, topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")
    users = models.model(User)
    await users.collection.database.command({"create": users.collection.name})
    await users.create(User(email="a@example.com", name="A"))

    async def work(session: bsonic.Session) -> None:
        assert await session.model(User).find(User.name == "A").delete() == 1
        raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        await models.run_transaction(work)
    assert await users.find().count() == 1  # the delete was part of the aborted transaction


# ---- collation, allow_disk_use, read_preference and explain on queries ---------------------------

FOLDED = {"locale": "en", "strength": 2}


class ContactName(bsonic.Document):
    name: Attr[str]


class Contact(bsonic.Model, collection="contacts"):
    name: Attr[str]
    city: Attr[str] = field(default="")

    by_name_folded = bsonic.Index("name", collation=FOLDED, name="name_folded")


def scanned(plan: Any) -> set[str]:
    """The indexes that the plans of an explain scan."""
    found: set[str] = set()
    if isinstance(plan, dict):
        if plan.get("stage") == "IXSCAN":
            found.add(plan["indexName"])
        for value in plan.values():
            found |= scanned(value)
    elif isinstance(plan, list):
        for value in plan:
            found |= scanned(value)
    return found


async def contacts_of(models: bsonic.Client, *names: str) -> bsonic.Repository[Contact]:
    contacts = models.model(Contact)
    await contacts.collection.database.command({"create": contacts.collection.name})
    await models.ensure_indexes(Contact)
    await contacts.batch_create([Contact(name=name) for name in names])
    return contacts


@pytest.mark.server("the in-memory MongoDB refuses collations other than the simple one (ADR 0025)")
async def test_a_collation_compares_strings_by_language_in_every_read(models: bsonic.Client) -> None:
    contacts = await contacts_of(models, "Ada", "ada", "ADA", "Bo", "bo", "Åke")
    ada = Contact.name == "ada"
    assert [contact.name for contact in await contacts.find(ada).all()] == ["ada"]  # simple: bytes
    folded = contacts.find(ada).collation(FOLDED)
    assert sorted(contact.name for contact in await folded.all()) == ["ADA", "Ada", "ada"]
    assert await folded.count() == 3
    assert await folded.exists()
    assert await contacts.find(ada).exists() is True
    assert await contacts.find(Contact.name == "aDa").exists() is False
    assert await contacts.find(Contact.name == "aDa").collation(FOLDED).exists()
    first = await folded.sort(Contact.name).first()
    assert first is not None
    assert first.name.lower() == "ada"
    assert len(await folded.ids()) == 3
    assert len(await folded.raw().all()) == 3
    assert len(await folded.project(ContactName).all()) == 3
    # Distinct values that the collation compares as equal count once.
    assert len(await contacts.find().distinct(Contact.name)) == 6
    assert len(await contacts.find().collation(FOLDED).distinct(Contact.name)) == 3  # ada, åke, bo
    # The order is the language's (a, å, b), rather than every capital first.
    ordered = [contact.name.lower() for contact in await contacts.find().sort(Contact.name).collation(FOLDED).all()]
    assert ordered == ["ada", "ada", "ada", "åke", "bo", "bo"]
    plain = [contact.name for contact in await contacts.find().sort(Contact.name).all()]
    assert plain[:3] == ["ADA", "Ada", "Bo"]  # bytes: capitals first


async def test_pages_follow_the_collations_order(models: bsonic.Client, backend: str) -> None:
    if backend == "memory":
        pytest.skip("the in-memory MongoDB refuses collations other than the simple one (ADR 0025)")
    contacts = await contacts_of(models, "b", "A", "a", "B", "c", "C")
    query = contacts.find().sort(Contact.name).collation(FOLDED).page_size(2)
    expected = [contact.name for contact in await contacts.find().sort(Contact.name).collation(FOLDED).all()]
    assert [name.lower() for name in expected] == ["a", "a", "b", "b", "c", "c"]
    seen: list[str] = []
    page = await query.page()
    seen.extend(contact.name for contact in page)
    while page.cursor is not None:
        page = await query.after(page.cursor).page()
        seen.extend(contact.name for contact in page)
    assert seen == expected
    assert [contact.name async for page in query.pages() for contact in page] == expected
    first = await query.page()
    with pytest.raises(bsonic.InvalidCursorError, match="another order"):
        contacts.find().sort(Contact.name).page_size(2).after(first.cursor)  # no collation: another order


@pytest.mark.server("the in-memory MongoDB has no query planner to explain, and refuses collations (ADR 0025)")
async def test_explain_shows_the_index_a_collated_query_uses(models: bsonic.Client) -> None:
    contacts = await contacts_of(models, "Ada", "ada", "Bo")
    folded = contacts.find(Contact.name == "ADA").collation(FOLDED)
    plan = await folded.explain()
    assert scanned(plan["queryPlanner"]) == {"name_folded"}
    assert "executionStats" not in plan  # queryPlanner does not run the query
    # Without the collation, the index is of no use to the filter.
    assert scanned((await contacts.find(Contact.name == "ADA").explain())["queryPlanner"]) == set()
    stats = await folded.explain("executionStats")
    assert stats["executionStats"]["nReturned"] == 2
    assert stats["executionStats"]["totalDocsExamined"] == 2
    assert scanned((await folded.hint(Contact.by_name_folded).explain("allPlansExecution"))["queryPlanner"]) == {
        "name_folded"
    }
    # The order, skip and limit are part of what is explained.
    ordered_plan = await folded.sort(Contact.name).skip(1).limit(5).explain()
    assert scanned(ordered_plan["queryPlanner"]) == {"name_folded"}
    assert scanned((await folded.raw().explain())["queryPlanner"]) == {"name_folded"}  # a projected read, too
    unindexed = await folded.allow_disk_use().sort(Contact.city).explain()
    assert "SORT" in str(unindexed["queryPlanner"]["winningPlan"])  # no index orders by city


async def test_what_the_in_memory_mongodb_does_not_do_is_refused_by_name(models: bsonic.Client, backend: str) -> None:
    if backend != "memory":
        pytest.skip("the real servers do both")
    contacts = models.model(Contact)
    await contacts.create(Contact(name="Ada"))
    simple = {"locale": "simple"}
    assert len(await contacts.find().collation(simple).all()) == 1
    with pytest.raises(bsonic.UnsupportedFeatureError, match="collations other than the simple one"):
        await contacts.find().collation(FOLDED).all()
    with pytest.raises(bsonic.UnsupportedFeatureError, match="collations other than the simple one"):
        await contacts.find().collation(FOLDED).count()
    with pytest.raises(bsonic.UnsupportedFeatureError, match="explain"):
        await contacts.find().explain()


async def test_a_disk_use_and_a_read_preference_apply_to_the_reads(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    await contacts.batch_create([Contact(name=f"n{index}", city=f"c{index % 3}") for index in range(30)])
    ordered = await contacts.find().sort(Contact.city, Contact.name).allow_disk_use().all()
    assert [contact.name for contact in ordered][:2] == ["n0", "n12"]
    assert len(await contacts.find().allow_disk_use(False).all()) == 30
    assert len(await contacts.find().read_preference("primary").all()) == 30
    assert await contacts.find().read_preference(bsonic.ReadPreference.primary_preferred()).count() == 30
    assert await contacts.find().read_preference("primaryPreferred").exists()
    assert await contacts.find().read_preference("primaryPreferred").first() is not None
    assert len(await contacts.find().read_preference("primaryPreferred").distinct(Contact.city)) == 3
    assert len(await contacts.find().read_preference("primaryPreferred").ids()) == 30


async def test_a_read_preference_of_a_query_chooses_the_members_by_their_tags(
    mongodb_uri: str, database: bsonic.Database, topology: str
) -> None:
    if topology != "replset":
        pytest.skip("a replica set's members are chosen by their tags")
    async with bsonic.Client(mongodb_uri, default_database=database.name, server_selection_timeout=0.5) as client:
        contacts = client.model(Contact)
        await contacts.create(Contact(name="Ada"))
        query = contacts.find()
        nowhere = bsonic.ReadPreference.secondary(tags=[{"region": "nowhere"}])
        for read in (query.all, query.first, query.count, query.exists, query.ids):
            with pytest.raises(bsonic.ServerSelectionError, match="suits the operation"):
                await getattr(query.read_preference(nowhere), read.__name__)()
        with pytest.raises(bsonic.ServerSelectionError, match="suits the operation"):
            await query.read_preference(nowhere).distinct(Contact.name)
        # The empty tag set matches every secondary, as a last resort: the query is served.
        anywhere = bsonic.ReadPreference.secondary(tags=[{"region": "nowhere"}, {}])
        await query.read_preference(anywhere).count()
        assert len(await query.all()) == 1  # the repository's own preference is the primary


class Counter(bsonic.Model, collection="counters"):
    hits: Attr[int] = field(default=0)
    misses: Attr[int] = field(default=0, stored_name="m")


async def test_an_increment_that_overflows_an_int64_names_the_model_and_the_field(models: bsonic.Client) -> None:
    counters = models.model(Counter)
    full = await counters.create(Counter(hits=2**63 - 1))
    with pytest.raises(bsonic.CommandError, match=r"update\(\) of Counter: adding to hits overflows a 64-bit") as one:
        await counters.update(full, Counter.hits.increment())
    assert one.value.code == 2  # the server's code stays
    assert "Failed to apply $inc" in str(one.value)  # and its message
    with pytest.raises(
        bsonic.CommandError, match=r"find_one_and_update\(\) of Counter: one of the increments to hits, misses overflow"
    ):
        await counters.find_one_and_update(Counter.id == full.id, Counter.hits.increment(), Counter.misses.increment())
    with pytest.raises(bsonic.WriteError, match=r"update_many\(\) of Counter: adding to hits overflows"):
        await counters.update_many(Counter.id == full.id, Counter.hits.increment(2))
    with pytest.raises(bsonic.WriteError, match=r"update_many\(\) of Counter: adding to hits overflows"):
        await counters.find(Counter.id == full.id).update(Counter.hits.increment(2))
    assert (await counters.get_or_raise(full.id)).hits == 2**63 - 1


class Level(bsonic.Model, collection="levels"):
    name: Attr[str] = field(default="")
    level: Attr[int] = field(default=5, ge=5)
    views: Attr[int] = field(default=0, le=3)
    pair: Attr[list[str]] = field(default_factory=lambda: ["a", "b"], min_length=2)


async def test_updates_of_a_field_that_a_document_lacks_keep_its_bounds(models: bsonic.Client) -> None:
    # $inc of a field that a document lacks (read as its default) stores the amount, and $push the
    # elements it adds: where that breaks a bound, the guard leaves the document alone.
    levels = models.model(Level)
    collection = models.collection("levels")
    oid = ObjectId()
    await collection.insert_one({"_id": oid})
    assert await levels.get_or_raise(oid) == Level(id=oid)
    with pytest.raises(bsonic.ValidationError, match=r"level: a document without it .* would store 1, out of its"):
        await levels.update(oid, Level.level.increment())
    with pytest.raises(bsonic.ValidationError, match=r"pair: a document without it .* would store 1 element, fewer"):
        await levels.update(oid, Level.pair.append(["x"]))
    assert (await levels.update_many(Level.id == oid, Level.level.increment())).modified_count == 0
    assert (await levels.update_many(Level.id == oid, Level.pair.add_to_set(["x", "x"]))).modified_count == 0
    assert await collection.find_one({"_id": oid}) == {"_id": oid}
    # Where the amount keeps the bounds, the document takes it.
    updated = await levels.update(
        oid, Level.views.increment(2), Level.level.increment(6), Level.pair.append(["x", "y"])
    )
    assert updated is not None
    assert (updated.views, updated.level, updated.pair) == (2, 6, ["x", "y"])
    assert (await levels.update_many(Level.id == oid, Level.level.increment())).modified_count == 1
    # An upsert whose filter gives the field holds it: its guard is met.
    await levels.update_many((Level.name == "new") & (Level.level == 5), Level.level.increment(), upsert=True)
    assert (await Level.find(models, Level.name == "new").one()).level == 6


class Upgradable(bsonic.Model, collection="upgradable_notes"):
    title: Attr[str]
    stars: Attr[int] = field(default=0)

    @bsonic.upgrade
    @classmethod
    def rename(cls, document: dict[str, Any]) -> dict[str, Any]:
        document.setdefault("stars", 0)
        return document


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
async def test_a_string_that_is_not_valid_utf8_is_skipped_by_models_with_upgrades(models: bsonic.Client) -> None:
    notes = models.model(Upgradable)
    good = await notes.create(Upgradable(title="good"))
    marker = b"MARKER"
    bad = ObjectId()
    document = bsonic._core.encode({"_id": bad, "title": "MARKER"})
    await notes.collection.insert_one(bsonic.RawDocument(document.replace(marker, b"ab\xff\xfe!!")))
    with pytest.raises(bsonic.DocumentDecodeError, match="UTF-8"):
        await notes.find().all()
    with pytest.raises(bsonic.DocumentDecodeError, match="UTF-8"):
        await notes.get(bad)
    assert [note.id for note in await notes.find().on_decode_error("skip").all()] == [good.id]


@pytest.mark.server("strings that are not valid UTF-8, which it refuses")
async def test_a_string_that_is_not_valid_utf8_in_an_undeclared_key_keeps_the_other_problems(
    models: bsonic.Client,
) -> None:
    class Counted(bsonic.Model, collection="counted_notes", undeclared="keep"):
        count: Attr[int] = field(default=0)

    counted = models.model(Counted)
    bad = ObjectId()
    marker = b"MARKER"
    document = bsonic._core.encode({"_id": bad, "count": "x", "extra": "MARKER"})
    await counted.collection.insert_one(bsonic.RawDocument(document.replace(marker, b"ab\xff\xfe!!")))
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await counted.get(bad)
    assert sorted(error.path for error in caught.value.errors) == ["['extra']", "count"]


class Heading(bsonic.Document):
    title: Attr[str]

    @bsonic.upgrade
    @classmethod
    def fill(cls, document: dict[str, Any]) -> dict[str, Any]:
        return document


async def test_results_of_a_class_with_upgrades_skip_a_string_that_is_not_valid_utf8(models: bsonic.Client) -> None:
    # (The in-memory MongoDB drops such a field from a projection, so the batch is built by hand.)
    from bsonic.aggregation import _decode_batch

    notes = models.model(Note)
    document = bsonic._core.encode({"_id": ObjectId(), "title": "MARKER"})
    bad = document.replace(b"MARKER", b"ab\xff\xfe!!")
    good = bsonic._core.encode({"_id": ObjectId(), "title": "good"})
    batch = bsonic._core.RawBatch.from_documents([bad, good])
    assert [heading.title for heading in _decode_batch(notes, Heading, batch, "skip", result=False)] == ["good"]
    replaced = _decode_batch(notes, Heading, batch, lambda error: Heading(title="replaced"), result=False)
    assert [heading.title for heading in replaced] == ["replaced", "good"]
    with pytest.raises(bsonic.DocumentDecodeError, match="UTF-8"):
        _decode_batch(notes, Heading, batch, "raise", result=False)
