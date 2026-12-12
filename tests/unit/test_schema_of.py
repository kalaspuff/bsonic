"""``bsonic.schema_of()``: what a model class declares, as read-only data (ADR 0043)."""

# ruff: noqa: PT018

from __future__ import annotations

import dataclasses
import enum
import re
from datetime import datetime
from typing import Annotated, Any, Literal, Optional, Union

import pydantic
import pytest
from pydantic import Field

import bsonic
from bsonic import Attr, field


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo", max_length=40)


class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Author(bsonic.Model, collection="schema_authors"):
    name: Attr[str] = field(unique=True, max_length=30, description="The name")


class Account(bsonic.Model, collection="schema_accounts", database="main", undeclared="forbid"):
    email: Attr[str] = field(unique=True, pattern=".+@.+", stored_name="mail", read_names=("email",))
    age: Attr[int | None] = field(default=None, ge=0, le=150)
    tags: Attr[list[str]] = field(default_factory=list, min_length=0, max_length=5)
    color: Attr[Color] = field(default=Color.RED)
    mode: Attr[Literal["fast", "safe"]] = field(default="safe")
    address: Attr[Address | None] = field(default=None)
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")
    either: Attr[int | str] = field(default=0)
    author: Attr[bsonic.Ref[Author]] = field(on_delete="cascade")
    friends: Attr[list[bsonic.Ref[Author]]] = field(default_factory=list)
    digest: Attr[bsonic.Binary | None] = field(default=None, subtype=5, min_length=16, max_length=16)
    password: Attr[str] = field(default="", secret=True)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    seen: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()

    by_age = bsonic.Index("age", unique=True, name="by_age")

    @bsonic.stored
    def domain(self) -> str:
        return self.email.partition("@")[2]


class Pet(bsonic.Model, collection="schema_pets", type_attribute="kind"):
    name: Attr[str]


class Dog(Pet, entity="dog"):
    breed: Attr[str] = field(default="", index=True)


class Cat(Pet, entity="cat"):
    lives: Attr[int] = field(default=9)


class Event(bsonic.Model, collection="schema_events"):
    tenant: Attr[str]
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)

    shard_key = bsonic.ShardKey("tenant", bsonic.hashed("id"))


class Base(bsonic.Model, abstract=True):
    title: Attr[str] = field(max_length=10)


class Article(Base, collection="schema_articles"):
    body: Attr[str] = field(default="")


def test_a_model_describes_its_collection_and_options() -> None:
    schema = bsonic.schema_of(Account)
    assert schema.model is Account
    assert (schema.kind, schema.collection, schema.database, schema.pydantic, schema.abstract) == (
        "model",
        "schema_accounts",
        "main",
        False,
        False,
    )
    assert schema.id == "id"
    assert schema.undeclared == "forbid"
    assert schema.entity is None and schema.type_attribute is None and not schema.entities
    assert schema.repository is None and not schema.validate_reads and not schema.change_stream_images


def test_fields_keep_their_declaration_order_with_the_id_first() -> None:
    schema = bsonic.schema_of(Account)
    assert list(schema.fields)[:4] == ["id", "email", "age", "tags"]
    assert list(schema.fields)[-2:] == ["created_at", "version"]
    assert list(schema.properties) == ["domain"]
    assert schema.properties["domain"].role == "computed"
    assert schema.properties["domain"].type.kind == "str"


def test_a_field_describes_its_names_default_and_constraints() -> None:
    fields = bsonic.schema_of(Account).fields
    email = fields["email"]
    assert (email.name, email.stored_name, email.read_names) == ("email", "mail", ("email",))
    assert (email.required, email.has_default, email.unique, email.pattern) == (True, False, True, ".+@.+")
    assert email.declared_in is Account
    age = fields["age"]
    assert (age.required, age.has_default, age.default, age.ge, age.le, age.gt, age.lt) == (
        False,
        True,
        None,
        0,
        150,
        None,
        None,
    )
    tags = fields["tags"]
    assert tags.default_factory is list and tags.default is None and tags.has_default
    assert (tags.min_length, tags.max_length) == (0, 5)
    assert fields["password"].secret
    assert fields["color"].default is Color.RED
    digest = fields["digest"]
    assert (digest.subtype, digest.min_length, digest.max_length) == ((5,), 16, 16)
    assert bsonic.schema_of(Author).fields["name"].description == "The name"


def test_the_id_and_the_automatic_fields_have_roles() -> None:
    fields = bsonic.schema_of(Account).fields
    assert (fields["id"].role, fields["id"].stored_name, fields["id"].immutable) == ("id", "_id", True)
    assert fields["id"].has_default and fields["id"].default_factory is bsonic.ObjectId
    assert (fields["created_at"].role, fields["created_at"].init, fields["created_at"].required) == (
        "created_at",
        False,
        False,
    )
    assert fields["version"].role == "version"
    assert bsonic.schema_of(Event).fields["expires_at"].role == "ttl"


def test_types_say_what_they_are_made_of() -> None:
    fields = bsonic.schema_of(Account).fields
    age = fields["age"].type
    assert (age.kind, age.name, age.nullable, age.bson) == ("int", "int | None", True, ("int", "long", "null"))
    tags = fields["tags"].type
    assert (tags.kind, tags.name, tags.nullable) == ("list", "list[str]", False)
    assert tags.element is not None and tags.element.kind == "str"
    assert fields["labels"].type.kind == "dict" and fields["labels"].type.element is not None
    color = fields["color"].type
    assert (color.kind, color.enum, color.values) == ("enum", Color, ("red", "blue"))
    assert (fields["mode"].type.kind, fields["mode"].type.values) == ("literal", ("fast", "safe"))
    address = fields["address"].type
    assert (address.kind, address.classes, address.nullable) == ("document", (Address,), True)
    shapes = fields["shapes"].type
    assert shapes.kind == "list" and shapes.element is not None
    assert (shapes.element.kind, shapes.element.classes, shapes.element.discriminator) == (
        "tagged",
        (Circle, Square),
        "kind",
    )
    either = fields["either"].type
    assert either.kind == "union" and [member.kind for member in either.members] == ["int", "str"]
    assert fields["digest"].type.kind == "binary" and fields["digest"].type.nullable
    assert fields["id"].type.kind == "objectid"


def test_references_name_their_model_and_delete_rule() -> None:
    fields = bsonic.schema_of(Account).fields
    assert (fields["author"].type.kind, fields["author"].type.model) == ("ref", Author)
    assert (fields["author"].reference, fields["author"].on_delete) == (Author, "cascade")
    assert (fields["friends"].reference, fields["friends"].on_delete) == (Author, "ignore")
    assert fields["email"].reference is None


def test_codecs_are_named() -> None:
    seen = bsonic.schema_of(Account).fields["seen"].type
    assert seen.kind == "codec" and seen.nullable
    assert isinstance(seen.codec, bsonic.EpochMillisCodec)


def test_indexes_and_the_shard_key_are_what_ensure_indexes_creates() -> None:
    accounts = {index.name: index for index in bsonic.schema_of(Account).indexes}
    assert set(accounts) == {"mail_1", "by_age"}
    assert (
        accounts["mail_1"].unique
        and accounts["mail_1"].keys == (("mail", 1),)
        and accounts["mail_1"].fields == ("email",)
    )
    assert accounts["mail_1"].declared_by == "Account.email"
    assert accounts["by_age"].declared_by == "Account.by_age" and accounts["by_age"].model is Account
    events = bsonic.schema_of(Event)
    assert events.shard_key is not None
    assert events.shard_key.keys == (("tenant", 1), ("_id", "hashed"))
    assert events.shard_key.fields == ("tenant", "id")
    ttl = next(index for index in events.indexes if index.expire_after is not None)
    assert ttl.expire_after == 0 and ttl.fields == ("expires_at",)
    assert bsonic.schema_of(Author).shard_key is None


def test_polymorphic_models_name_their_entities() -> None:
    pets = bsonic.schema_of(Pet)
    assert pets.type_attribute == "kind" and pets.entity is None
    assert dict(pets.entities) == {"cat": Cat, "dog": Dog}
    dog = bsonic.schema_of(Dog)
    assert (dog.entity, dog.collection, dog.type_attribute) == ("dog", "schema_pets", "kind")
    assert dict(dog.entities) == {"cat": Cat, "dog": Dog}
    assert list(dog.fields) == ["id", "name", "breed"]
    assert dog.fields["name"].declared_in is Pet and dog.fields["breed"].declared_in is Dog
    assert [index.fields for index in pets.indexes] == [("breed",)]  # the index of an entity is limited to it
    assert pets.indexes[0].model is Dog and pets.indexes[0].partial_filter == {"kind": {"$in": ("dog",)}}


def test_an_abstract_base_describes_fields_without_a_collection_and_its_models_inherit_them() -> None:
    base = bsonic.schema_of(Base)
    assert base.abstract and base.collection is None and base.indexes == ()
    assert list(base.fields) == ["id", "title"]
    article = bsonic.schema_of(Article)
    assert article.collection == "schema_articles" and not article.abstract
    assert list(article.fields) == ["id", "title", "body"]
    assert article.fields["title"].declared_in is Base and article.fields["title"].max_length == 10


def test_an_embedded_document_has_no_id_collection_or_indexes() -> None:
    schema = bsonic.schema_of(Address)
    assert (schema.kind, schema.collection, schema.id, schema.indexes) == ("document", None, None, ())
    assert list(schema.fields) == ["street", "city"]
    assert schema.fields["city"].max_length == 40 and schema.fields["city"].default == "Oslo"


class PAddress(pydantic.BaseModel):
    street: str
    city: str = "Oslo"


class PAccount(bsonic.PydanticModel, collection="schema_paccounts"):
    email: Annotated[str, bsonic.Unique(), bsonic.StoredName("mail"), Field(min_length=3, description="Where to write")]
    age: Annotated[int | None, Field(ge=0, le=150)] = None
    tags: list[str] = Field(default_factory=list)
    address: PAddress | None = None
    digest: Annotated[bsonic.Binary | None, bsonic.BinaryOptions(subtype=5, max_length=16)] = None
    author: Annotated[bsonic.Ref[Author], bsonic.OnDelete("cascade")]
    seen: Annotated[datetime | None, bsonic.UseCodec(bsonic.EpochMillisCodec())] = None
    created: Annotated[datetime | None, bsonic.CreatedAt()] = None


def test_pydantic_models_are_described_as_native_ones_are() -> None:
    schema = bsonic.schema_of(PAccount)
    assert (schema.kind, schema.pydantic, schema.collection, schema.id) == ("model", True, "schema_paccounts", "id")
    fields = schema.fields
    assert (fields["email"].stored_name, fields["email"].unique, fields["email"].min_length) == ("mail", True, 3)
    assert fields["email"].description == "Where to write" and fields["email"].required
    assert (fields["age"].ge, fields["age"].le, fields["age"].has_default) == (0, 150, True)
    assert fields["tags"].default_factory is list
    assert fields["address"].type.kind == "document" and fields["address"].type.classes == (PAddress,)
    assert (fields["digest"].subtype, fields["digest"].max_length) == ((5,), 16)
    assert (fields["author"].reference, fields["author"].on_delete) == (Author, "cascade")
    assert isinstance(fields["seen"].type.codec, bsonic.EpochMillisCodec)
    assert fields["created"].role == "created_at"
    assert {index.name for index in schema.indexes} == {"mail_1"}
    assert bsonic.schema_of(PAddress).kind == "document"


def test_native_and_pydantic_models_of_the_same_shape_have_the_same_description() -> None:
    class Native(bsonic.Model, collection="schema_same"):
        name: Attr[str] = field(unique=True, min_length=2)
        score: Attr[int | None] = field(default=None, ge=0)
        tags: Attr[list[str]] = field(default_factory=list)

    class Pydantic(bsonic.PydanticModel, collection="schema_same_p"):
        name: Annotated[str, bsonic.Unique(), Field(min_length=2)]
        score: Annotated[int | None, Field(ge=0)] = None
        tags: list[str] = Field(default_factory=list)

    def shape(model: type) -> list[tuple[Any, ...]]:
        return [
            (
                each.name,
                each.stored_name,
                each.type.name,
                each.type.kind,
                each.type.bson,
                each.required,
                each.has_default,
                each.unique,
                each.min_length,
                each.ge,
                each.role,
            )
            for each in bsonic.schema_of(model).fields.values()
        ]

    assert shape(Native) == shape(Pydantic)


def test_the_description_is_read_only() -> None:
    schema = bsonic.schema_of(Account)
    with pytest.raises(dataclasses.FrozenInstanceError):
        schema.collection = "other"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        schema.fields["email"].unique = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        schema.fields["extra"] = schema.fields["email"]  # type: ignore[index]
    with pytest.raises(TypeError):
        schema.entities["x"] = Account  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        schema.indexes[0].partial_filter = {}  # type: ignore[misc]


def test_the_description_holds_no_private_objects() -> None:
    schema = bsonic.schema_of(Account)

    def values(item: Any) -> Any:
        if dataclasses.is_dataclass(item) and not isinstance(item, type):
            for each in dataclasses.fields(item):
                yield from values(getattr(item, each.name))
        elif isinstance(item, dict | type(schema.fields)):
            for value in item.values():
                yield from values(value)
        elif isinstance(item, tuple):
            for value in item:
                yield from values(value)
        else:
            yield item

    for item in values(schema):
        module = getattr(type(item), "__module__", "")
        assert not module.startswith(("bsonic._", "bsonic.schema")) or isinstance(item, (str, int)), item
    assert not hasattr(schema, "plan") and not hasattr(schema, "check")


def test_a_class_that_is_not_a_model_is_refused() -> None:
    class Plain:
        pass

    with pytest.raises(TypeError, match="Plain is not a bsonic model or document"):
        bsonic.schema_of(Plain)
    with pytest.raises(TypeError, match=r"takes a model class, got Account: use type\(instance\)"):
        bsonic.schema_of(Account(email="a@b.c", author=bsonic.Ref(Author(name="x"))))  # type: ignore[arg-type]


def test_the_text_of_a_schema_is_a_readable_table() -> None:
    text = repr(bsonic.schema_of(Account))
    lines = text.splitlines()
    assert lines[0] == "ModelSchema Account (model, collection 'main.schema_accounts')"
    assert "  email: str -> 'mail'  [required, unique, pattern='.+@.+']" in lines
    assert "  author: Ref[Author]  [required, on_delete='cascade']" in lines
    assert "  password: str  [default=<secret>, secret]" in lines
    assert "  digest: Binary | None  [default=None, min_length=16, max_length=16, subtype=(5,)]" in lines
    assert "  domain: str  [stored property]" in lines
    assert any(line.startswith("  index by_age: (age) unique") for line in lines)
    assert str(bsonic.schema_of(Account)) == text
    assert repr(bsonic.schema_of(Account).fields["age"]) == "age: int | None  [default=None, ge=0, le=150]"
    pets = repr(bsonic.schema_of(Dog))
    assert "entity 'dog' in 'kind'; entities: 'cat' (Cat), 'dog' (Dog)" in pets
    assert "ShardKeySchema(tenant, _id hashed)" in repr(bsonic.schema_of(Event))


def test_secret_defaults_are_not_shown_in_the_text() -> None:
    class Vault(bsonic.Model, collection="schema_vaults"):
        key: Attr[str] = field(default="hunter2", secret=True)

    assert "hunter2" not in repr(bsonic.schema_of(Vault))


def test_a_description_is_built_for_every_class_after_it_is_defined() -> None:
    class Later(bsonic.Model, collection="schema_later"):
        name: Attr[str]

    before = bsonic.schema_of(Later)
    assert list(before.fields) == ["id", "name"]
    assert bsonic.schema_of(Later).model is Later


class Shade(enum.Enum):
    DARK = "dark"
    LIGHT = "light"


class Mutable(bsonic.Model, collection="schema_mutable"):
    tags: Attr[list[str]] = field(default_factory=list)
    seeded: Attr[list[str]] = field(default=["a"])
    shade: Attr[Literal[Shade.DARK, "plain"]] = field(default="plain")
    scoped = bsonic.Index("tags", partial_filter={"tags": {"$in": ["a", "b"]}}, name="scoped")


def test_a_mutable_default_is_a_copy_that_cannot_change_the_models_default() -> None:
    schema = bsonic.schema_of(Mutable)
    schema.fields["seeded"].default.append("changed")
    assert Mutable().seeded == ["a"]
    assert bsonic.schema_of(Mutable).fields["seeded"].default == ["a"]


def test_the_filters_of_indexes_are_read_only_all_the_way_down() -> None:
    index = next(each for each in bsonic.schema_of(Mutable).indexes if each.name.startswith("scoped"))
    assert index.partial_filter is not None
    assert index.partial_filter["tags"]["$in"] == ("a", "b")  # lists are tuples
    with pytest.raises(TypeError):
        index.partial_filter["tags"]["$in"] += ("c",)  # type: ignore[index]
    with pytest.raises(TypeError):
        index.partial_filter["tags"]["$nin"] = ()  # type: ignore[index]


def test_literal_values_are_the_stored_values_as_enum_values_are() -> None:
    shade = bsonic.schema_of(Mutable).fields["shade"].type
    assert shade.kind == "literal"
    assert shade.values == ("dark", "plain")


class WrittenFirst(bsonic.Document):
    # (unions and Literals that no other test declares: typing's cache of aliases is per process)
    either: Attr[bytes | float] = field(default=0.0)
    maybe: Attr[Annotated[bytes | float, "note"] | None] = field(default=None)
    letter: Attr[Literal["p", "q"]] = field(default="p")
    labels: Attr[dict[str, bytes | float]] = field(default_factory=dict)
    optional: Attr[Optional[bytes | float]] = field(default=None)  # noqa: UP045 - the spelling under test
    union: Attr[list[Union[bytes, float]]] = field(default_factory=list)  # noqa: UP007


class WrittenSecond(bsonic.Document):
    either: Attr[float | bytes] = field(default=0.0)
    maybe: Attr[Annotated[float | bytes, "note"] | None] = field(default=None)
    letter: Attr[Literal["q", "p"]] = field(default="q")
    labels: Attr[dict[str, float | bytes]] = field(default_factory=dict)
    optional: Attr[Optional[float | bytes]] = field(default=None)  # noqa: UP045
    union: Attr[list[Union[float, bytes]]] = field(default_factory=list)  # noqa: UP007


def test_types_keep_the_order_their_class_wrote() -> None:
    # typing hands WrittenSecond's aliases those of WrittenFirst, which compare equal (#554): each
    # class names its unions and Literals as it wrote them, in schema_of() and in messages.
    for model, either, letter in (
        (WrittenFirst, "bytes | float", ("p", "q")),
        (WrittenSecond, "float | bytes", ("q", "p")),
    ):
        fields = bsonic.schema_of(model).fields
        assert fields["either"].type.name == either
        assert [member.name for member in fields["either"].type.members] == either.split(" | ")
        assert fields["maybe"].type.name == f"{either} | None"
        assert fields["letter"].type.values == letter
        assert fields["labels"].type.name == f"dict[str, {either}]"
        assert fields["optional"].type.name == f"{either} | None"
        assert fields["union"].type.name == f"list[{either}]"
        with pytest.raises(bsonic.ValidationError, match=rf"either: expected {re.escape(either)}, got str$"):
            model(either="x")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
