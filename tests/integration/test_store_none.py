"""``store_none=False`` on a deployment: what is stored, saved, updated, upserted and queried."""

from __future__ import annotations

from typing import Any

import pytest

import bsonic
from bsonic import Attr, field


class Contact(bsonic.Model, collection="store_none_contacts", store_none=False):
    name: Attr[str]
    email: Attr[str | None] = field(default=None, unique=True)
    phone: Attr[str | None] = field(default=None)
    note: Attr[str | None] = field(default=None, store_none=True)
    group: Attr[str | None] = field(default=None, index=True)


class Owner(bsonic.Model, collection="store_none_owners"):
    name: Attr[str]


class Pet(bsonic.Model, collection="store_none_pets"):
    name: Attr[str]
    owner: Attr[bsonic.Ref[Owner] | None] = field(default=None, on_delete="nullify", store_none=False)


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")


async def raw(models: bsonic.Client, name: str, id: Any) -> dict[str, Any]:
    document = await models.collection(name).find_one({"_id": id})
    assert document is not None
    return document


async def test_create_and_put_leave_none_out_and_reads_give_none(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    ada = await contacts.create(Contact(name="Ada"))
    document = await raw(models, "store_none_contacts", ada.id)
    assert "phone" not in document
    assert "email" not in document
    assert document["note"] is None
    read = await contacts.get_or_raise(ada.id)
    assert (read.phone, read.email, read.note) == (None, None, None)
    await contacts.put(read)
    assert "phone" not in await raw(models, "store_none_contacts", ada.id)


async def test_save_removes_the_key_of_a_field_that_became_none(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    ada = await contacts.create(Contact(name="Ada", phone="1", note="n"))
    ada.phone = None
    ada.note = None
    await contacts.save(ada)
    document = await raw(models, "store_none_contacts", ada.id)
    assert "phone" not in document
    assert document["note"] is None
    ada.phone = "2"
    await contacts.save(ada)
    assert (await raw(models, "store_none_contacts", ada.id))["phone"] == "2"
    # An old document with a stored null reads as None, and saving it unchanged writes nothing.
    await models.collection("store_none_contacts").update_one({"_id": ada.id}, {"$set": {"phone": None}})
    old = await contacts.get_or_raise(ada.id)
    assert old.phone is None
    assert await contacts.save(old) is old
    assert (await raw(models, "store_none_contacts", ada.id))["phone"] is None


async def test_update_set_none_unsets_the_key(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    ada = await contacts.create(Contact(name="Ada", phone="1"))
    await contacts.update(ada, Contact.phone.set(None), Contact.note.set(None))
    document = await raw(models, "store_none_contacts", ada.id)
    assert "phone" not in document
    assert document["note"] is None
    assert ada.phone is None


async def test_none_conditions_match_documents_without_the_key(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    ada = await contacts.create(Contact(name="Ada"))
    await contacts.create(Contact(name="Bo", phone="1", email="bo@example.com"))
    assert [c.id for c in await contacts.find(Contact.phone == None).all()] == [ada.id]  # noqa: E711
    assert [c.name for c in await contacts.find(Contact.phone != None).all()] == ["Bo"]  # noqa: E711
    assert [c.id for c in await contacts.find(Contact.phone.not_exists()).all()] == [ada.id]


async def test_partial_reads_give_none_for_a_none_left_out(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    ada = await contacts.create(Contact(name="Ada", group="a"))
    (read,) = await contacts.find(Contact.id == ada.id).only(Contact.phone, Contact.email).all()
    assert (read.phone, read.email) == (None, None)
    with pytest.raises(bsonic.FieldNotLoadedError):
        _ = read.name
    (read,) = await contacts.find(Contact.id == ada.id).exclude(Contact.name).all()
    assert (read.phone, read.email, read.group) == (None, None, "a")
    with pytest.raises(bsonic.FieldNotLoadedError):
        _ = read.name
    read.phone = "1"
    await contacts.save(read)
    document = await raw(models, "store_none_contacts", ada.id)
    assert (document["name"], document["phone"], "email" in document) == ("Ada", "1", False)


async def test_unique_fields_allow_many_documents_without_a_value(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    await models.ensure_indexes(Contact)
    for name in ("Ada", "Bo", "Cy"):
        await contacts.create(Contact(name=name))
    await contacts.create(Contact(name="Di", email="d@example.com"))
    with pytest.raises(bsonic.UniqueConstraintError):
        await contacts.create(Contact(name="Ed", email="d@example.com"))
    assert await contacts.find().count() == 4


async def test_an_upsert_leaves_a_none_out(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    new_id = bsonic.ObjectId()
    await contacts.update(new_id, Contact.name.set("Ada"), upsert=True)
    document = await raw(models, "store_none_contacts", new_id)
    assert "phone" not in document
    assert "email" not in document
    assert document["note"] is None


async def test_an_upsert_by_a_filter_that_compares_with_none_leaves_the_key_out(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    no_phone = Contact.phone == None  # noqa: E711
    result = await contacts.update_many((Contact.name == "Ada") & no_phone, Contact.group.set("a"), upsert=True)
    assert result.upserted_id is not None
    document = await raw(models, "store_none_contacts", result.upserted_id)
    assert ("phone" in document, document["group"]) == (False, "a")
    # A document that matches is updated, and a field that an action sets keeps its value.
    result = await contacts.update_many((Contact.name == "Ada") & no_phone, Contact.group.set("b"), upsert=True)
    assert (result.matched_count, result.upserted_id) == (1, None)
    result = await contacts.update_many((Contact.name == "Bo") & no_phone, Contact.phone.set("1"), upsert=True)
    assert result.upserted_id is not None
    assert (await raw(models, "store_none_contacts", result.upserted_id))["phone"] == "1"
    # A field that keeps its nulls keeps the filter's null.
    no_note = Contact.note == None  # noqa: E711
    result = await contacts.update_many((Contact.name == "Cy") & no_note, Contact.group.set("c"), upsert=True)
    assert result.upserted_id is not None
    assert (await raw(models, "store_none_contacts", result.upserted_id))["note"] is None


async def test_a_delete_rule_that_nullifies_unsets_the_reference(models: bsonic.Client, replicated: None) -> None:
    owners, pets = models.model(Owner), models.model(Pet)
    for repository in (owners, pets):
        await repository.collection.database.command({"create": repository.collection.name})
    ada = await owners.create(Owner(name="Ada"))
    rex = await pets.create(Pet(name="Rex", owner=bsonic.Ref(Owner, ada.id)))
    await owners.delete(ada)
    document = await raw(models, "store_none_pets", rex.id)
    assert "owner" not in document
    assert (await pets.get_or_raise(rex.id)).owner is None


async def test_batches_and_transactions_leave_none_out_too(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    made = [Contact(name="A"), Contact(name="B", phone="1")]
    await contacts.batch_create(made)
    put = Contact(name="C")
    await contacts.batch_put([put])
    for contact in (*made, put):
        document = await raw(models, "store_none_contacts", contact.id)
        assert ("phone" in document) is (contact.phone is not None)
    made[1].phone = None
    batch = models.batch_writer()
    batch.save(made[1])
    batch.update(made[0], Contact.phone.set("2"))
    await batch.flush()
    assert "phone" not in await raw(models, "store_none_contacts", made[1].id)
    assert (await raw(models, "store_none_contacts", made[0].id))["phone"] == "2"
    assert await contacts.find(Contact.phone == None).count() == 2  # noqa: E711


async def test_transactions_leave_none_out_too(models: bsonic.Client, replicated: None) -> None:
    contacts = models.model(Contact)
    await contacts.collection.database.command({"create": contacts.collection.name})
    ada = await contacts.create(Contact(name="Ada", phone="1"))
    async with models.transaction() as tx:
        tx.update(ada.id, Contact.phone.set(None), model=Contact)
        tx.create(Contact(name="D"))
    assert "phone" not in await raw(models, "store_none_contacts", ada.id)
    assert await contacts.find(Contact.phone == None).count() == 2  # noqa: E711


async def test_get_or_create_leaves_a_none_value_out(models: bsonic.Client) -> None:
    contacts = models.model(Contact)
    await models.ensure_indexes(Contact)
    ada, created = await contacts.get_or_create(Contact.email == "ada@example.com", name="Ada", phone=None)
    assert created
    document = await raw(models, "store_none_contacts", ada.id)
    assert "phone" not in document
    assert document["email"] == "ada@example.com"
