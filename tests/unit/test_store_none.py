"""``store_none=False``: a ``None`` leaves its key out of the stored document (ADR 0045)."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar

import pydantic
import pytest

import bsonic
from bsonic import Attr, ObjectId, field
from bsonic.expressions import compile_update
from bsonic.indexes import model_indexes


class Profile(bsonic.Model, collection="profiles", store_none=False):
    name: Attr[str]
    nickname: Attr[str | None] = field(default=None)
    bio: Attr[str | None] = field(default=None, store_none=True)
    tags: Attr[list[str | None]] = field(default_factory=list)
    extra: Attr[Any] = field(default=None)


class Address(bsonic.Document, store_none=False):
    street: Attr[str]
    unit: Attr[str | None] = field(default=None)


class Located(bsonic.Model, collection="located"):
    address: Attr[Address]
    other: Attr[str | None] = field(default=None)


def stored(instance: Any) -> dict[str, Any]:
    document = instance.to_document()
    document.pop("_id", None)
    return document


def test_a_none_leaves_its_key_out_and_the_field_option_keeps_the_null() -> None:
    assert stored(Profile(name="Ada")) == {"name": "Ada", "bio": None, "tags": []}
    assert stored(Profile(name="Ada", nickname="ada", bio="x", extra=1)) == {
        "name": "Ada",
        "nickname": "ada",
        "bio": "x",
        "tags": [],
        "extra": 1,
    }


def test_only_fields_leave_none_out_not_the_nones_inside_values() -> None:
    assert stored(Profile(name="Ada", tags=[None, "a"]))["tags"] == [None, "a"]


def test_a_missing_key_reads_as_none_and_so_does_a_stored_null() -> None:
    profile = Profile.from_document({"_id": ObjectId(), "name": "Ada"})
    assert profile.nickname is None
    assert Profile.from_document({"_id": ObjectId(), "name": "Ada", "nickname": None}).nickname is None


def test_embedded_documents_declare_their_own_and_models_without_it_store_nulls() -> None:
    located = Located(address=Address(street="Main"))
    assert stored(located) == {"address": {"street": "Main"}, "other": None}


def test_subclasses_inherit_it_and_may_turn_it_off() -> None:
    class Child(Profile, entity="child"):
        mood: Attr[str | None] = field(default=None)

    class Loud(Profile, entity="loud", store_none=True):
        mood: Attr[str | None] = field(default=None)

    assert "mood" not in stored(Child(name="a"))
    assert stored(Loud(name="a"))["mood"] is None
    assert bsonic.schema_of(Child).store_none is False
    assert bsonic.schema_of(Loud).store_none is True


def test_set_none_of_such_a_field_is_an_unset_and_set_on_insert_none_is_refused() -> None:
    assert compile_update([Profile.nickname.set(None)], Profile).update == {"$unset": {"nickname": ""}}
    assert list(compile_update([Profile.bio.set(None)], Profile).update) == ["$set"]  # the null of bio stays
    assert list(compile_update([Profile.nickname.set("x")], Profile).update) == ["$set"]
    with pytest.raises(bsonic.ValidationError, match="nothing to insert"):
        Profile.nickname.set_on_insert(None)


def test_a_field_that_cannot_leave_its_key_out_is_refused_when_the_class_is_made() -> None:
    with pytest.raises(TypeError, match=r"Cannot\.name: store_none=False .* cannot be None"):

        class Cannot(bsonic.Model, collection="cannots"):
            name: Attr[str] = field(store_none=False)

    with pytest.raises(TypeError, match=r"Defaulted\.size: store_none=False .* has a default that is not None"):

        class Defaulted(bsonic.Model, collection="defaulted", store_none=False):
            size: Attr[int | None] = field(default=3)

    with pytest.raises(TypeError, match=r"Factory\.items: .* has a default"):

        class Factory(bsonic.Model, collection="factories"):
            items: Attr[list[int] | None] = field(default_factory=list, store_none=False)

    with pytest.raises(TypeError, match="store_none must be a bool"):
        field(store_none="no")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="store_none must be a bool"):

        class Wrong(bsonic.Model, collection="wrong", store_none="no"):  # type: ignore[arg-type]
            name: Attr[str]


def test_a_class_keyword_leaves_fields_that_cannot_be_none_alone_and_the_id_too() -> None:
    class Plain(bsonic.Model, collection="plains", store_none=False):
        name: Attr[str]
        age: Attr[int] = field(default=3)

    assert stored(Plain(name="x")) == {"name": "x", "age": 3}
    with pytest.raises(TypeError, match=r"Ided\.id: .* cannot be None"):

        class Ided(bsonic.Model, collection="ideds"):
            id: Attr[str] = field(stored_name="_id", default="a", store_none=False)


class Pydantic(bsonic.PydanticModel, collection="pydantic_profiles", store_none=False):
    name: str
    nickname: str | None = None
    bio: Annotated[str | None, bsonic.StoreNone(True)] = None


def test_pydantic_models_take_the_keyword_and_the_marker() -> None:
    assert stored(Pydantic(name="Ada")) == {"name": "Ada", "bio": None}
    assert stored(Pydantic(name="Ada", nickname="a")) == {"name": "Ada", "nickname": "a", "bio": None}
    assert Pydantic.from_document({"_id": ObjectId(), "name": "Ada"}).nickname is None
    assert compile_update([Pydantic.nickname.set(None)], Pydantic)  # pyright: ignore[reportAttributeAccessIssue].update == {"$unset": {"nickname": ""}}


def test_a_pydantic_field_without_a_default_cannot_leave_its_key_out() -> None:
    with pytest.raises(TypeError, match=r"Needs\.nickname: store_none=False .* is required"):

        class Needs(bsonic.PydanticModel, collection="needs", store_none=False):
            nickname: str | None

    with pytest.raises(TypeError, match="takes True or False"):
        bsonic.StoreNone("no")  # type: ignore[arg-type]
    assert pydantic.BaseModel is not None


def test_a_required_any_field_is_refused_with_the_way_out() -> None:
    with pytest.raises(TypeError, match=r"Loose\.payload: .* is required, it has no default .*field\(default=None\)"):

        class Loose(bsonic.Model, collection="loose", store_none=False):
            payload: Attr[Any]


def test_the_schema_shows_what_each_field_stores() -> None:
    fields = bsonic.schema_of(Profile).fields
    assert fields["nickname"].store_none is False
    assert fields["bio"].store_none is True
    assert fields["name"].store_none is True


def test_a_partial_filter_for_the_nulls_of_a_field_that_has_none_is_refused() -> None:
    with pytest.raises(TypeError, match=r"selects the nulls of phone"):

        class Nulls(bsonic.Model, collection="nulls", store_none=False):
            name: Attr[str]
            phone: Attr[str | None] = field(default=None)
            nulls: ClassVar = bsonic.Index("name", partial_filter={"phone": {"$type": "null"}})

    class Kept(bsonic.Model, collection="kept", store_none=False):
        name: Attr[str]
        phone: Attr[str | None] = field(default=None, store_none=True)
        nulls: ClassVar = bsonic.Index("name", partial_filter={"phone": {"$type": "null"}})

    assert model_indexes(Kept)
