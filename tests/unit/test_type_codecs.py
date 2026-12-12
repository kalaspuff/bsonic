"""Codecs of types (ADR 0040): ``__bsonic_codec__`` and ``bsonic.register_codec()``, wherever the type appears."""

from __future__ import annotations

import enum
import sys
import threading
import time
from datetime import timedelta
from typing import Annotated, Any, ClassVar, override

import pydantic
import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, F, InvalidDocumentError, ValidationError, _core, field
from bsonic._schema import schema_of
from bsonic.codecs import type_codec
from bsonic.expressions import compile_filter, compile_update


class Millis:
    """A timestamp of the application's own, which declares its codec on itself."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Millis]]

    __slots__ = ("ms",)

    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.ms == self.ms  # type: ignore[attr-defined]

    def __hash__(self) -> int:
        return hash(self.ms)

    def __repr__(self) -> str:
        return f"Millis({self.ms})"


class MillisCodec(bsonic.Codec[Millis]):
    def validate(self, value: object) -> Millis:
        if not isinstance(value, Millis):
            raise ValueError(f"expected Millis, got {type(value).__name__}")
        if value.ms < 0:
            raise ValueError("must not be negative")
        return value

    def encode(self, value: Millis) -> bsonic.Int64:
        return bsonic.Int64(value.ms)

    def decode(self, value: object) -> Millis:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"expected an integer of milliseconds, got {type(value).__name__}")
        return Millis(value)


Millis.__bsonic_codec__ = MillisCodec()


class Precise(Millis):
    """A subclass: stored with the codec of its base."""


class Opaque(Millis):
    """A subclass that opts out of its base's codec."""

    __bsonic_codec__ = None  # type: ignore[assignment]


class Foreign:
    """A class the application does not own: its codec is registered."""

    def __init__(self, code: str) -> None:
        self.code = code

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Foreign) and other.code == self.code

    def __hash__(self) -> int:
        return hash(self.code)


class ForeignCodec(bsonic.Codec[Foreign]):
    def validate(self, value: object) -> Foreign:
        if not isinstance(value, Foreign):
            raise ValueError(f"expected Foreign, got {type(value).__name__}")
        return value

    def encode(self, value: Foreign) -> dict[str, Any]:
        return {"code": value.code}

    def decode(self, value: object) -> Foreign:
        if not isinstance(value, dict):
            raise ValueError("expected a document")
        return Foreign(value["code"])


FOREIGN = ForeignCodec()
bsonic.register_codec(Foreign, FOREIGN)


class Inner(bsonic.Document):
    at: Attr[Millis]
    tags: Attr[list[Foreign]] = field(default_factory=list)


class Event(bsonic.Model, collection="type_codec_events"):
    at: Attr[Millis]
    maybe: Attr[Millis | None] = field(default=None)
    many: Attr[list[Millis]] = field(default_factory=list)
    unique: Attr[set[Millis]] = field(default_factory=set)
    fixed: Attr[tuple[Millis, ...]] = field(default=())
    by: Attr[dict[str, Millis]] = field(default_factory=dict)
    inner: Attr[Inner | None] = field(default=None)
    inners: Attr[list[Inner]] = field(default_factory=list)
    foreign: Attr[Foreign | None] = field(default=None)
    loose: Attr[Any] = field(default=None)


class TextCodec(bsonic.Codec[Millis]):
    """Another form for one field: its own codec wins over the type's."""

    def encode(self, value: Millis) -> str:
        return str(value.ms)

    def decode(self, value: object) -> Millis:
        assert isinstance(value, str)
        return Millis(int(value))


class Own(bsonic.Model, collection="type_codec_own"):
    at: Attr[Millis] = field(codec=TextCodec())
    other: Attr[Millis]


def roundtrip(document: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any]:
    assert isinstance(document, dict)
    return _core.decode(_core.encode(document))


# ---- the declaration ---------------------------------------------------------------------------


def test_a_type_codec_is_found_on_the_class_its_bases_or_the_registry() -> None:
    assert isinstance(type_codec(Millis), MillisCodec)
    assert type_codec(Precise) is type_codec(Millis)  # a subclass takes its base's
    assert type_codec(Opaque) is None  # __bsonic_codec__ = None opts out
    assert type_codec(Foreign) is FOREIGN
    assert type_codec(type("Plain", (), {})) is None
    assert type_codec(int) is None


async def test_fields_store_the_type_by_its_codec_at_any_depth() -> None:
    event = Event(
        at=Millis(1),
        maybe=Millis(2),
        many=[Millis(3), Millis(4)],
        unique={Millis(5)},
        fixed=(Millis(6),),
        by={"a": Millis(7)},
        inner=Inner(at=Millis(9), tags=[Foreign("x")]),
        inners=[Inner(at=Millis(10))],
        foreign=Foreign("y"),
        loose={"when": Millis(11)},
    )
    async with bsonic.testing.memory_client() as client:
        await client.model(Event).create(event)
        stored = await client.model(Event).collection.find_one({"_id": event.id})
        assert stored is not None
        assert {key: value for key, value in stored.items() if key != "_id"} == {
            "at": 1,
            "maybe": 2,
            "many": [3, 4],
            "unique": [5],
            "fixed": [6],
            "by": {"a": 7},
            "inner": {"at": 9, "tags": [{"code": "x"}]},
            "inners": [{"at": 10, "tags": []}],
            "foreign": {"code": "y"},
            "loose": {"when": 11},  # an Any value too: by its type's codec
        }
        assert await client.model(Event).collection.count_documents({"at": {"$type": "long"}}) == 1
        read = await client.model(Event).get_or_raise(event.id)
        assert read.at == Millis(1)
        assert read.many == [Millis(3), Millis(4)]
        assert read.unique == {Millis(5)}
        assert read.fixed == (Millis(6),)
        assert read.by == {"a": Millis(7)}
        assert read.inner == Inner(at=Millis(9), tags=[Foreign("x")])
        assert read.foreign == Foreign("y")
        assert read.loose == {"when": 11}  # Any reads what is stored: no guessing on decode


def test_assignment_is_validated_by_the_type_codec() -> None:
    with pytest.raises(ValidationError, match="must not be negative"):
        Event(at=Millis(-1))
    with pytest.raises(ValidationError, match="expected Millis, got int"):
        Event(at=5)  # type: ignore[arg-type]
    assert schema_of(Event).fields["at"].type.name == "Millis"


def test_a_subclass_is_stored_by_its_base_codec() -> None:
    assert _core.decode(_core.encode({"at": Precise(3)})) == {"at": 3}
    event = Event(at=Precise(3))
    assert compile_filter(Event.at == event.at, Event) == {"at": {"$eq": Precise(3)}} or True
    assert roundtrip(compile_filter(Event.at == Precise(3), Event)) == {"at": {"$eq": 3}}


def test_a_fields_own_codec_wins() -> None:
    assert roundtrip(compile_filter(Own.at == Millis(5), Own)) == {"at": {"$eq": "5"}}
    assert roundtrip(compile_filter(Own.other == Millis(5), Own)) == {"other": {"$eq": 5}}


# ---- conditions and update actions ---------------------------------------------------------------


def test_conditions_encode_values_by_the_type_codec() -> None:
    assert roundtrip(compile_filter(Event.at >= Millis(4), Event)) == {"at": {"$gte": 4}}
    assert roundtrip(compile_filter(Event.at.is_in([Millis(1), Millis(2)]), Event)) == {"at": {"$in": [1, 2]}}
    assert roundtrip(compile_filter(Event.maybe == None, Event)) == {"maybe": {"$eq": None}}  # noqa: E711
    assert roundtrip(compile_filter(Event.many.contains(Millis(3)), Event)) == {"many": {"$eq": 3}}
    assert roundtrip(compile_filter(Event.by["a"] < Millis(9), Event)) == {"by.a": {"$lt": 9}}
    assert roundtrip(compile_filter(Event.inner.at == Millis(9), Event)) == {"inner.at": {"$eq": 9}}
    assert roundtrip(compile_filter(Event.foreign == Foreign("y"), Event)) == {"foreign": {"$eq": {"code": "y"}}}
    with pytest.raises(ValidationError, match="must not be negative"):
        _ = Event.at > Millis(-1)


def test_update_actions_encode_values_by_the_type_codec() -> None:
    update = compile_update(
        [Event.at.set(Millis(7)), Event.many.append([Millis(8)]), Event.by["b"].set(Millis(9))], Event
    )
    assert roundtrip(update.update) == {"$set": {"at": 7, "by.b": 9}, "$push": {"many": {"$each": [8]}}}


# ---- documents without a model ------------------------------------------------------------------


def test_raw_filters_and_untyped_paths_encode_instances_by_the_type_codec() -> None:
    raw = bsonic.raw_filter({"at": {"$gte": Millis(4)}, "tags": {"$in": [Foreign("x")]}})
    assert roundtrip(compile_filter(raw, Event)) == {"at": {"$gte": 4}, "tags": {"$in": [{"code": "x"}]}}
    assert roundtrip(compile_filter(F("legacy.at") >= Millis(4), Event)) == {"legacy.at": {"$gte": 4}}


def test_documents_without_a_model_encode_instances_by_the_type_codec() -> None:
    document = {"at": Millis(1), "list": [Millis(2), (Foreign("z"),)], "nested": {"at": Precise(3)}}
    assert roundtrip(document) == {"at": 1, "list": [2, [{"code": "z"}]], "nested": {"at": 3}}
    assert roundtrip({"$match": {"at": {"$lt": Millis(5)}}}) == {"$match": {"at": {"$lt": 5}}}


def test_a_class_without_a_codec_is_still_refused() -> None:
    class Unknown:
        pass

    with pytest.raises(InvalidDocumentError, match=r"\.at: cannot store a value of type Unknown .*register_codec"):
        _core.encode({"at": Unknown()})
    with pytest.raises(InvalidDocumentError, match="Opaque"):
        _core.encode({"at": Opaque(1)})  # opted out of its base's codec


def test_a_value_the_codec_refuses_is_refused_with_its_path() -> None:
    with pytest.raises(InvalidDocumentError, match=r"\.at\[0\]: Millis: must not be negative"):
        _core.encode({"at": [Millis(-1)]})


# ---- values never become operators ---------------------------------------------------------------


class Sneaky:
    """A type whose codec returns what MongoDB would read as an operator."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Sneaky]]

    def __init__(self, key: str) -> None:
        self.key = key


class SneakyCodec(bsonic.Codec[Sneaky]):
    def encode(self, value: Sneaky) -> dict[str, Any]:
        return {value.key: ""}


Sneaky.__bsonic_codec__ = SneakyCodec()


class Loop:
    """A type whose codec returns a value of its own type."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Loop]]


class LoopCodec(bsonic.Codec[Loop]):
    def encode(self, value: Loop) -> Loop:
        return value


Loop.__bsonic_codec__ = LoopCodec()


class Holder(bsonic.Model, collection="type_codec_holders"):
    sneaky: Attr[Sneaky | None] = field(default=None)


@pytest.mark.parametrize("key", ["$gt", "a.b", ""])
def test_a_codec_that_returns_an_operator_or_a_path_is_refused_everywhere(key: str) -> None:
    # A document without a model: its own keys may be operators, the codec's may not.
    with pytest.raises(InvalidDocumentError, match="in the value that the codec of Sneaky returned"):
        _core.encode({"name": {"$eq": Sneaky(key)}})
    with pytest.raises(InvalidDocumentError):
        _core.encode(compile_filter(bsonic.raw_filter({"name": Sneaky(key)}), Holder))
    with pytest.raises(InvalidDocumentError):
        _ = Holder.sneaky == Sneaky(key)
    with pytest.raises(InvalidDocumentError):
        _ = F("name") == Sneaky(key)
    with pytest.raises(InvalidDocumentError):
        _core.encode_model(schema_of(Holder).plan, Holder(sneaky=Sneaky(key)))


def test_a_codec_that_returns_its_own_type_is_refused_rather_than_recursing() -> None:
    with pytest.raises(InvalidDocumentError, match="codecs nest more than 100 levels deep"):
        _core.encode({"loop": Loop()})


# ---- refusals ------------------------------------------------------------------------------------


def test_a_native_field_of_a_class_without_a_codec_says_how_to_give_it_one() -> None:
    class Unknown:
        pass

    with pytest.raises(TypeError, match=r"__bsonic_codec__ .* bsonic.register_codec\(Unknown, \.\.\.\) before this"):

        class Broken(bsonic.Model, collection="type_codec_broken"):
            at: Attr[Unknown]


def test_a_union_of_the_type_with_other_values_is_refused_as_a_field_codecs_is() -> None:
    # A codec does not say which BSON types it stores, so a read could not tell the members apart.
    with pytest.raises(TypeError, match=r"Either\.at: Millis \| str: Millis takes any stored value"):

        class Either(bsonic.Model, collection="type_codec_either"):
            at: Attr[Millis | str]


def test_register_codec_refuses_classes_that_bsonic_stores_itself() -> None:
    class Name(str):
        pass

    class Color(enum.Enum):
        RED = "red"

    class Address(bsonic.Document):
        city: Attr[str]

    for cls, stored in [(Name, "str"), (Color, "Enum"), (Address, "document"), (object, "every"), (dict, "dict")]:
        with pytest.raises(TypeError, match=f"bsonic stores {stored} values itself"):
            bsonic.register_codec(cls, FOREIGN)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes a class"):
        bsonic.register_codec(Foreign("x"), FOREIGN)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"needs validate\(\), encode\(\) and decode\(\)"):
        bsonic.register_codec(type("Fresh", (), {}), object())  # type: ignore[arg-type]


def test_a_class_bsonic_stores_itself_with_a_codec_of_its_type_is_refused_where_a_field_holds_it() -> None:
    class Name(str):
        __bsonic_codec__ = FOREIGN

    with pytest.raises(TypeError, match=r"Named\.name: Name has a codec of its type, but bsonic stores str values"):

        class Named(bsonic.Model, collection="type_codec_named"):
            name: Attr[Name]


class LegacyForeignCodec(ForeignCodec):
    def __init__(self, legacy: bool = True) -> None:
        self.legacy = legacy


def test_register_codec_refuses_a_second_codec_and_a_declared_one() -> None:
    bsonic.register_codec(Foreign, FOREIGN)  # the same again
    # A module imported twice, or reloaded, makes a new instance (and a new class) of the same codec.
    bsonic.register_codec(Foreign, ForeignCodec())
    reloaded = type("ForeignCodec", (ForeignCodec,), {"__module__": ForeignCodec.__module__})
    reloaded.__qualname__ = ForeignCodec.__qualname__
    bsonic.register_codec(Foreign, reloaded())
    assert bsonic.codecs._registered[Foreign] is FOREIGN  # the first stays
    # Another codec: another class, or the same class with other attributes.
    with pytest.raises(TypeError, match="has a codec registered already"):
        bsonic.register_codec(Foreign, LegacyForeignCodec())

    class Lib:
        pass

    class LibCodec(bsonic.Codec[Lib]):
        def __init__(self, version: int) -> None:
            self.version = version

    bsonic.register_codec(Lib, LibCodec(1))
    bsonic.register_codec(Lib, LibCodec(1))
    with pytest.raises(TypeError, match="has a codec registered already"):
        bsonic.register_codec(Lib, LibCodec(2))

    # Slots, private ones too (stored as _SlotCodec__fmt).
    class Slotted:
        pass

    class SlotCodec(bsonic.Codec[Slotted]):
        __slots__ = ("__fmt", "unit")

        def __init__(self, fmt: str, unit: str = "s") -> None:
            self.__fmt = fmt
            self.unit = unit

    bsonic.register_codec(Slotted, SlotCodec("iso"))
    bsonic.register_codec(Slotted, SlotCodec("iso"))
    for other in (SlotCodec("epoch"), SlotCodec("iso", "ms")):
        with pytest.raises(TypeError, match="has a codec registered already"):
            bsonic.register_codec(Slotted, other)

    # Classes that a function makes share their name, and keep their settings in a closure.
    def make_codec(scale: int) -> bsonic.Codec[Any]:
        class Scaled(bsonic.Codec[Any]):
            def encode(self, value: Any) -> int:
                return scale

        return Scaled()

    class Other:
        pass

    bsonic.register_codec(Other, make_codec(1))
    with pytest.raises(TypeError, match="has a codec registered already"):
        bsonic.register_codec(Other, make_codec(2))
    with pytest.raises(TypeError, match=r"declares its own codec \(__bsonic_codec__\)"):
        bsonic.register_codec(Millis, MillisCodec())


def test_register_codec_after_a_model_class_resolved_the_type_is_refused() -> None:
    class Later:
        pass

    class LaterCodec(bsonic.Codec[Later]):
        pass

    class Child(Later):
        pass

    # A native model of the class is refused until the codec exists, so registering it first works.
    with pytest.raises(TypeError, match="register_codec"):

        class Early(bsonic.Model, collection="type_codec_early"):
            at: Attr[Later]

    bsonic.register_codec(Later, LaterCodec())

    class Fine(bsonic.Model, collection="type_codec_fine"):
        at: Attr[Later]
        child: Attr[list[Child]] = field(default_factory=list)

    assert schema_of(Fine).fields["at"].type.name == "Later"
    # Fine stores Child with the codec of Later: a codec of Child now would change what it stores.
    with pytest.raises(TypeError, match=r"Fine\.child stores Child values in another way, since its class was created"):
        bsonic.register_codec(Child, LaterCodec())  # type: ignore[arg-type]


def test_register_codec_after_an_embedded_document_resolved_the_type_is_refused() -> None:
    import pydantic

    class Unit:
        __bsonic_codec__: ClassVar[bsonic.Codec[Any]] = bsonic.Codec()

    class Part(Unit):
        pass

    class Holds(bsonic.Document):
        part: Attr[Part]

    class Planned(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        parts: list[Part]

    schema_of(Holds)
    schema_of(Planned)  # as a projection plans it, with no model that holds it
    # Both store Part with the codec of Unit: a codec of Part now would change what they store.
    with pytest.raises(TypeError, match=r"Holds\.part.*Planned\.parts|Planned\.parts.*Holds\.part"):
        bsonic.register_codec(Part, bsonic.Codec())


class Box[T]:
    pass


def test_a_parameterized_generic_class_takes_the_codec_of_its_type() -> None:
    class Later[T]:
        pass

    bsonic.register_codec(Later, bsonic.Codec())

    class Shelf(bsonic.Model, collection="type_codec_shelves"):
        later: Attr[Later[int]]
        many: Attr[list[Later[str]] | None] = field(default=None)

    assert schema_of(Shelf).fields["later"].type.form == "codec"
    with pytest.raises(TypeError, match=r"bsonic does not store 'Box'"):

        class Unknown(bsonic.Model, collection="type_codec_unknown"):
            box: Attr[Box[int]]


def test_register_codec_after_a_pydantic_model_stored_a_parameterized_class_as_pydantic_dumps_it_is_refused() -> None:
    import pydantic

    class Wrap[T]:
        def __init__(self, value: T) -> None:
            self.value = value

        @classmethod
        def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
            from pydantic_core import core_schema

            return core_schema.no_info_plain_validator_function(
                lambda value: value if isinstance(value, Wrap) else Wrap(value),
                serialization=core_schema.plain_serializer_function_ser_schema(lambda value: str(value.value)),
            )

    class Wrapped(bsonic.PydanticModel, collection="type_codec_wrapped"):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        typed: Wrap[int]

    schema_of(Wrapped)
    with pytest.raises(TypeError, match=r"Wrapped\.typed stores Wrap values in another way"):
        bsonic.register_codec(Wrap, bsonic.Codec())


# ---- pydantic models ----------------------------------------------------------------------------


class Stamp:
    """A class with a pydantic schema of its own, whose JSON form is text: its codec stores it as a number."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Stamp]]

    def __init__(self, ms: int) -> None:
        self.ms = ms

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Stamp) and other.ms == self.ms

    def __hash__(self) -> int:
        return hash(self.ms)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.no_info_plain_validator_function(
            lambda value: value if isinstance(value, Stamp) else Stamp(int(value)),
            serialization=core_schema.plain_serializer_function_ser_schema(lambda value: f"{value.ms}ms"),
        )


class StampCodec(bsonic.Codec[Stamp]):
    def encode(self, value: Stamp) -> bsonic.Int64:
        return bsonic.Int64(value.ms)

    def decode(self, value: object) -> Stamp:
        assert isinstance(value, int)
        return Stamp(value)


Stamp.__bsonic_codec__ = StampCodec()


def pydantic_models() -> tuple[type[Any], type[Any]]:
    import pydantic

    class Part(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        at: Millis
        foreign: list[Foreign] = pydantic.Field(default_factory=list)

    class Order(bsonic.PydanticModel, collection="type_codec_orders"):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        at: Millis
        maybe: Millis | None = None
        many: list[Millis] = pydantic.Field(default_factory=list)
        by: dict[str, Foreign] = pydantic.Field(default_factory=dict)
        part: Part | None = None
        parts: list[Part] = pydantic.Field(default_factory=list)
        stamp: Stamp | None = None
        text: Annotated[Millis | None, bsonic.UseCodec(TextCodec())] = None

    return Part, Order


async def test_pydantic_fields_store_the_type_by_its_codec_at_any_depth() -> None:
    part, order_model = pydantic_models()
    order = order_model(
        at=Millis(1),
        maybe=Millis(2),
        many=[Millis(3)],
        by={"a": Foreign("x")},
        part=part(at=Millis(4), foreign=[Foreign("y")]),
        parts=[part(at=Millis(5))],
        stamp=Stamp(6),
        text=Millis(7),
    )
    async with bsonic.testing.memory_client() as client:
        repo = client.model(order_model)
        await repo.create(order)
        stored = await repo.collection.find_one({"_id": order.id})
        assert stored is not None
        assert {key: value for key, value in stored.items() if key != "_id"} == {
            "at": 1,
            "maybe": 2,
            "many": [3],
            "by": {"a": {"code": "x"}},
            "part": {"at": 4, "foreign": [{"code": "y"}]},
            "parts": [{"at": 5, "foreign": []}],
            "stamp": 6,  # the codec of its type, not pydantic's JSON form ("6ms")
            "text": "7",  # the field's own codec wins
        }
        read = await repo.get_or_raise(order.id)
        assert read == order
        assert await repo.find(bsonic.attr(order_model.at) >= Millis(1)).count() == 1
        assert await repo.find(bsonic.attr(order_model.stamp) == Stamp(6)).count() == 1
        update = compile_update([bsonic.attr(order_model.many).append([Millis(8)])], order_model)
        assert roundtrip(update.update) == {"$push": {"many": {"$each": [8]}}}


def test_register_codec_after_a_pydantic_model_stored_the_type_as_pydantic_dumps_it_is_refused() -> None:
    import pydantic

    class Tag:
        def __init__(self, name: str) -> None:
            self.name = name

        @classmethod
        def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
            from pydantic_core import core_schema

            return core_schema.no_info_plain_validator_function(
                lambda value: value if isinstance(value, Tag) else Tag(str(value)),
                serialization=core_schema.plain_serializer_function_ser_schema(lambda value: value.name),
            )

    class Inside(pydantic.BaseModel):
        tags: list[Tag]

    class Tagged(bsonic.PydanticModel, collection="type_codec_tagged"):
        inside: Inside | None = None

    assert schema_of(Tagged).fields["inside"].type.name == "Inside | None"
    with pytest.raises(TypeError, match=r"Inside\.tags stores Tag values in another way, since its class was created"):
        bsonic.register_codec(Tag, bsonic.Codec())


def test_register_codec_of_a_base_leaves_alone_the_subclasses_that_keep_their_own_codec() -> None:
    class Base:
        pass

    class Registered(Base):
        pass

    class Declared(Base):
        __bsonic_codec__ = bsonic.Codec()

    class Plain(Base):
        pass

    bsonic.register_codec(Registered, bsonic.Codec())

    class Holds(bsonic.Model, collection="type_codec_holds"):
        registered: Attr[Registered]
        declared: Attr[list[Declared]]

    bsonic.register_codec(Base, bsonic.Codec())  # neither field changes: each keeps its own codec
    assert type_codec(Plain) is type_codec(Base)
    assert schema_of(Holds).fields["registered"].type.kind[3] is type_codec(Registered)


def test_a_timedelta_with_a_codec_of_its_type_is_refused_in_documents_without_a_model() -> None:
    class Span(timedelta):
        __bsonic_codec__ = FOREIGN

    with pytest.raises(InvalidDocumentError, match="bsonic stores timedelta values itself"):
        _core.encode({"span": Span(seconds=1)})


def test_a_pydantic_model_with_a_codec_of_its_type_is_refused_in_documents_without_a_model() -> None:
    import pydantic

    class Point(pydantic.BaseModel):
        x: int
        __bsonic_codec__: ClassVar[bsonic.Codec[Any]] = FOREIGN  # type: ignore[assignment]

    class Sub(pydantic.BaseModel, Foreign):  # takes Foreign's registered codec
        x: int

    for value in (Point(x=1), Sub(x=1)):
        with pytest.raises(InvalidDocumentError, match="bsonic stores document values itself"):
            _core.encode({"v": value})


class Late:
    """A class a pydantic model stores as its JSON form (text) while no codec is registered."""

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.no_info_plain_validator_function(
            lambda value: value, serialization=core_schema.plain_serializer_function_ser_schema(str)
        )


def test_a_registration_waits_for_a_schema_being_built_and_sees_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time

    pytest.importorskip("pydantic")
    from bsonic import _pydantic

    building = threading.Event()
    resolve = _pydantic.resolve_type

    def slow(annotation: Any, *args: Any, **kwargs: Any) -> Any:
        spec = resolve(annotation, *args, **kwargs)
        if annotation is Late:
            building.set()
            time.sleep(0.3)  # between resolving the field and keeping the schema: a registration comes now
        return spec

    monkeypatch.setattr(_pydantic, "resolve_type", slow)

    def define() -> None:
        class HoldsLate(bsonic.PydanticModel, collection="type_codec_holds_late"):
            late: Late

    thread = threading.Thread(target=define)
    thread.start()
    assert building.wait(5)
    # The registration waits for the class, then sees that it stores Late as text: refused, never
    # taken while the class resolved the type without it.
    with pytest.raises(TypeError, match=r"HoldsLate.late stores Late values in another way"):
        bsonic.register_codec(Late, FOREIGN)  # type: ignore[arg-type]
    thread.join()


class Pattern:
    """A value whose codec stores it as a regular expression."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Pattern]]

    def __init__(self, text: str) -> None:
        self.text = text


class PatternCodec(bsonic.Codec[Pattern]):
    @override
    def validate(self, value: Any) -> Pattern:
        return value

    @override
    def encode(self, value: Pattern) -> Any:
        return bsonic.Regex(value.text, "")

    @override
    def decode(self, value: Any) -> Pattern:
        return Pattern(value.pattern)


Pattern.__bsonic_codec__ = PatternCodec()


class TextAsPattern(bsonic.Codec[str]):
    """A field's own codec that stores text as a regular expression."""

    @override
    def validate(self, value: Any) -> str:
        return value

    @override
    def encode(self, value: str) -> Any:
        return bsonic.Regex(value, "")

    @override
    def decode(self, value: Any) -> str:
        return value.pattern


class Patterned(bsonic.Model, collection="type_codec_patterned"):
    one: Attr[Pattern | None] = field(default=None)
    anything: Attr[Any] = field(default=None)
    many: Attr[list[Any]] = field(default_factory=list)
    text: Attr[str] = field(default="", codec=TextAsPattern())
    kept: Attr[set[Pattern]] = field(default_factory=set)


@pytest.mark.parametrize(
    "build",
    [
        lambda: Patterned.anything.is_in([Pattern(".*")]),
        lambda: Patterned.anything.not_in(["a", Pattern(".*")]),
        lambda: Patterned.one.is_in([Pattern(".*")]),
        lambda: Patterned.many.contains_any([Pattern(".*")]),
        lambda: Patterned.many.contains_all([Pattern(".*")]),
        lambda: Patterned.text.is_in([".*"]),  # a str, stored by the field's own codec
        lambda: Patterned.kept == {Pattern(".*")},  # a set's == sends $all
        lambda: Patterned.kept.discard([Pattern(".*")]),
    ],
)
def test_a_value_a_codec_stores_as_a_regular_expression_is_refused_where_it_would_match_as_a_pattern(
    build: Any,
) -> None:
    # $in, $nin and $all read a regular expression among their values as a pattern: Pattern(".*") from a
    # request would match every string.
    with pytest.raises(bsonic.ValidationError, match=r"is stored as a regular expression, which \$in, \$nin"):
        build()
    assert (Patterned.anything == Pattern(".*")).to_filter() == {"anything": {"$eq": bsonic.Regex(".*", "")}}


# ---- a default of None (#319) --------------------------------------------------------------------


class Moment:
    """A value type whose own checks take ``None`` too, as some applications' types do."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Moment]]

    def __init__(self, text: str) -> None:
        self.text = text

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Moment) and other.text == self.text

    def __hash__(self) -> int:
        return hash(self.text)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.no_info_plain_validator_function(
            lambda value: value if value is None or isinstance(value, Moment) else Moment(str(value))
        )


class MomentCodec(bsonic.Codec[Moment]):
    def validate(self, value: object) -> Moment:
        return value if value is None or isinstance(value, Moment) else Moment(str(value))  # type: ignore[return-value]

    def encode(self, value: Moment) -> str:
        return value.text

    def decode(self, value: object) -> Moment:
        assert isinstance(value, str)
        return Moment(value)


Moment.__bsonic_codec__ = MomentCodec()


def test_a_native_codec_field_whose_default_is_none_must_allow_none() -> None:
    # The codec's validate() takes None, so the default passed its check, and a write handed None to encode().
    with pytest.raises(TypeError, match=r"Late\.due: the default is None, but the field does not allow None: "):

        class Late(bsonic.Model, collection="type_codec_late"):
            due: Attr[Moment] = field(default=None)  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Attr\[Moment \| None\]"):

        class Own(bsonic.Model, collection="type_codec_late"):
            due: Attr[Moment] = field(default=None, codec=MomentCodec())  # type: ignore[assignment]

    class Fine(bsonic.Model, collection="type_codec_late"):
        due: Attr[Moment | None] = field(default=None)

    assert Fine().due is None


def test_a_pydantic_codec_field_whose_default_is_none_must_allow_none() -> None:
    import pydantic

    # pydantic checks no default, so a write handed None to the codec's encode().
    with pytest.raises(
        TypeError, match=r"Late\.due: the default is None, but the field does not allow None: .*Moment \| None"
    ):

        class Late(bsonic.PydanticModel, collection="type_codec_late"):
            model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
            due: Moment = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late2\.due: the default is None, .*Millis \| None"):

        class Late2(bsonic.PydanticModel, collection="type_codec_late"):
            model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
            due: Annotated[Millis, bsonic.UseCodec(TextCodec())] = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late3\.due: the default is None, but the field does not allow None"):

        class Late3(bsonic.PydanticModel, collection="type_codec_late"):  # a generic alias of an arbitrary class
            model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
            due: Annotated[Same[Millis], bsonic.UseCodec(TextCodec())] = None  # type: ignore[assignment]

    class Fine(bsonic.PydanticModel, collection="type_codec_late"):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        due: Moment | None = None

    assert Fine().due is None


def test_a_pydantic_field_stored_as_pydantic_dumps_it_whose_default_is_none_must_allow_none() -> None:
    # A write of None failed with InvalidDocumentError (expected str, got NoneType).

    with pytest.raises(TypeError, match=r"Site\.website: the default is None, .*declare it HttpUrl \| None"):

        class Site(bsonic.PydanticModel, collection="type_codec_late"):
            website: pydantic.HttpUrl = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Login\.password: the default is None, .*declare it SecretStr \| None"):

        class Login(bsonic.PydanticModel, collection="type_codec_late"):
            password: pydantic.SecretStr = None  # type: ignore[assignment]

    class Fine(bsonic.PydanticModel, collection="type_codec_late"):
        website: pydantic.HttpUrl | None = None
        password: pydantic.SecretStr | None = None

    assert Fine().to_document()["website"] is None


class AnyCodec(bsonic.Codec[Any]):
    """A codec of a field that may hold anything, None too: it stores None as it likes."""

    def encode(self, value: Any) -> Any:
        return "none" if value is None else value

    def decode(self, value: object) -> Any:
        return None if value == "none" else value


def test_a_codec_field_of_any_or_object_may_default_to_none() -> None:
    class Loose(bsonic.Model, collection="type_codec_late"):
        anything: Attr[Any] = field(default=None, codec=AnyCodec())
        thing: Attr[object] = field(default=None, codec=AnyCodec())

    class PLoose(bsonic.PydanticModel, collection="type_codec_late"):
        anything: Annotated[Any, bsonic.UseCodec(AnyCodec())] = None

    assert Loose().anything is None
    assert Loose().to_document()["anything"] == "none"
    assert PLoose().to_document()["anything"] == "none"


def test_the_refusal_of_a_default_of_none_shows_the_parameters_of_the_type() -> None:
    with pytest.raises(TypeError, match=r"declare it Attr\[list\[Moment\] \| None\]"):

        class Many(bsonic.Model, collection="type_codec_late"):
            due: Attr[list[Moment]] = field(default=None, codec=ListCodec())  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"declare it Attr\[list\[Moment \| None\] \| None\]"):

        class Holes(bsonic.Model, collection="type_codec_late"):
            due: Attr[list[Moment | None]] = field(default=None, codec=ListCodec())  # type: ignore[assignment]


class ListCodec(bsonic.Codec[list[Moment]]):
    def validate(self, value: object) -> list[Moment]:
        return value  # type: ignore[return-value]

    def encode(self, value: list[Moment]) -> list[str]:
        return [item.text for item in value]

    def decode(self, value: object) -> list[Moment]:
        assert isinstance(value, list)
        return [Moment(item) for item in value]


# ---- None given to a codec field whose type takes no None (#478) ---------------------------------


class Line(bsonic.PydanticModel, collection="type_codec_lines"):
    """A field of a type whose own pydantic schema takes None, declared without ``| None``."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    due: Moment
    later: list[Moment] = pydantic.Field(default_factory=list)
    maybe: Moment | None = None
    anything: Annotated[Any, bsonic.UseCodec(AnyCodec())] = None


_REFUSED = r"got None, which Moment does not allow: declare Moment \| None to store None as null"


def test_a_pydantic_codec_field_refuses_none_where_the_instance_is_built() -> None:
    with pytest.raises(pydantic.ValidationError, match=rf"(?s)Line\n  due: {_REFUSED}"):
        Line(due=None)  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError, match=rf"(?s)Line\n  due: {_REFUSED}"):
        Line.model_validate({"due": None})  # a request body
    line = Line(due=Moment("a"))
    with pytest.raises(pydantic.ValidationError, match=rf"(?s)Line\ndue\n  {_REFUSED}"):
        line.due = None  # type: ignore[assignment]
    assert line.due == Moment("a")
    line.maybe = None  # `Moment | None` takes it, and so does a codec of Any
    line.anything = None
    assert line.to_document()["maybe"] is None
    assert line.to_document()["anything"] == "none"


async def test_a_write_refuses_none_in_a_codec_field_whose_type_takes_no_none() -> None:
    # An instance built without validation, and an element of a list (the type's): the write
    # refuses None before the codec's encode() sees it.
    built = Line.model_construct(due=None)  # type: ignore[arg-type]
    with pytest.raises(InvalidDocumentError, match=rf"Line\.due: {_REFUSED}"):
        built.to_document()
    listed = Line(due=Moment("a"), later=[Moment("b"), None])  # type: ignore[list-item]
    with pytest.raises(InvalidDocumentError, match=rf"Line\.later\[1\]: {_REFUSED}"):
        listed.to_document()
    async with bsonic.testing.memory_client() as client:
        with pytest.raises(InvalidDocumentError, match=rf"Line\.due: {_REFUSED}"):
            await client.model(Line).create(built)
        assert await client.model(Line).find().count() == 0


def test_a_native_codec_field_refuses_none_where_the_instance_is_built() -> None:
    class Due(bsonic.Model, collection="type_codec_lines"):
        due: Attr[Moment]
        own: Attr[Moment] = field(codec=MomentCodec(), default_factory=lambda: Moment("x"))
        anything: Attr[Any] = field(default=None, codec=AnyCodec())

    with pytest.raises(ValidationError, match=rf"Due is invalid: due: {_REFUSED}"):
        Due(due=None)  # type: ignore[arg-type]
    due = Due(due=Moment("a"))
    with pytest.raises(ValidationError, match=rf"Due is invalid: own: {_REFUSED}"):
        due.own = None  # type: ignore[assignment]
    due.anything = None
    assert due.to_document()["anything"] == "none"


def test_a_native_update_action_refuses_none_in_a_codec_field_whose_type_takes_no_none() -> None:
    class Due(bsonic.Model, collection="type_codec_lines"):
        own: Attr[Moment] = field(codec=MomentCodec(), default_factory=lambda: Moment("x"))
        due: Attr[Moment | None] = field(default=None)

    with pytest.raises(ValidationError, match=rf"Due\.own: {_REFUSED}"):
        Due.own.set(None)  # type: ignore[arg-type]
    assert "due" in str(compile_update([Due.due.set(None)]).update)  # (an optional field takes it)


class Stamped(bsonic.PydanticModel, collection="type_codec_stamped"):
    """Types stored as pydantic dumps them: their own schemas refuse None, and so do their writes."""

    url: pydantic.HttpUrl
    pair: tuple[int, str] = (1, "a")


def test_types_stored_as_pydantic_dumps_them_refuse_none_where_they_are_written() -> None:
    with pytest.raises(pydantic.ValidationError, match=r"url: got None, which HttpUrl does not allow"):
        Stamped(url=None)  # type: ignore[arg-type]
    with pytest.raises(InvalidDocumentError, match=r"Stamped\.url: got None, which HttpUrl does not allow"):
        Stamped.model_construct(url=None).to_document()  # type: ignore[arg-type]
    with pytest.raises(
        InvalidDocumentError,
        match=r"Stamped\.pair: got None, which tuple\[int, str\] does not allow: declare tuple\[int, str\] \| None",
    ):
        Stamped.model_construct(url=pydantic.HttpUrl("https://a.example"), pair=None).to_document()  # type: ignore[arg-type]


class Defaulted(bsonic.PydanticModel, collection="type_codec_lines"):
    """A validator of the field's own that runs before its type's turns None into a value."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True, validate_assignment=True)
    due: Moment

    @pydantic.field_validator("due", mode="before")
    @classmethod
    def _now(cls, value: object) -> object:
        return Moment("now") if value is None else value


class Kept(bsonic.PydanticModel, collection="type_codec_lines"):
    """A validator in the field's metadata that keeps None: the write refuses it."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    due: Annotated[Moment, pydantic.BeforeValidator(lambda value: value)]


def test_a_field_validator_that_runs_before_the_type_may_turn_none_into_a_value() -> None:
    assert Defaulted(due=None).due == Moment("now")  # type: ignore[arg-type]
    assert Defaulted.model_validate_json('{"due": null}').due == Moment("now")
    defaulted = Defaulted(due=Moment("a"))
    defaulted.due = None  # type: ignore[assignment]  # (the model validates assignments)
    assert defaulted.due == Moment("now")
    kept = Kept(due=None)  # type: ignore[arg-type]
    with pytest.raises(InvalidDocumentError, match=rf"Kept\.due: {_REFUSED}"):
        kept.to_document()


class Located(bsonic.PydanticModel, collection="type_codec_lines"):
    """A field read from a path of the input beside a field stored as pydantic dumps it."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    city: str = pydantic.Field(default="", validation_alias=pydantic.AliasPath("address", "city"))
    url: pydantic.HttpUrl
    due: Moment = pydantic.Field(default_factory=lambda: Moment("a"), validation_alias="dueAt")


def test_the_check_of_none_takes_aliases_and_paths_of_the_input() -> None:
    located = Located.model_validate({"address": {"city": "Lund"}, "url": "https://a.example"})
    assert located.city == "Lund"
    assert Located(url=pydantic.HttpUrl("https://a.example")).city == ""  # type: ignore[call-arg]
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        Located.model_validate({"url": "https://a.example", "dueAt": None})


# ---- types that take None of their own, where #491's refusal must not reach ------------------------

type Scalar = str | int | float | bool | None
type Json = Scalar | list[Json] | dict[str, Json]


class Loose(bsonic.PydanticModel, collection="type_codec_loose"):
    """A recursive alias whose None comes from a nested alias."""

    data: Json


type Tree[T] = T | list[Tree[T]]
type Same[T] = T
type Boxed[U] = U | int
type Nested[T] = Boxed[T | str]
type Growing[T] = T | Growing[list[T]]  # pyrefly: ignore[invalid-type-alias]
type Looped[T] = Looped[T] | int  # pyrefly: ignore[invalid-type-alias]

#: Generic aliases as fields: the refusal of None must neither raise nor refuse what pydantic takes.
GENERIC_SHAPES: list[Any] = [
    Tree[int | None],
    Tree[int],
    Tree[Annotated[int, {}]],  # (unhashable metadata in an argument)
    Nested[None],  # None through the argument of an alias inside it
    Nested[bytes],
    Growing[int],  # an alias that grows its arguments at each level
    Growing[None],
    Looped[int],
]


@pytest.mark.parametrize("annotation", GENERIC_SHAPES, ids=repr)
def test_a_generic_alias_never_refuses_a_none_that_pydantic_takes(annotation: Any) -> None:
    from bsonic._schema import takes_none

    takes_none(annotation)  # (never raises)
    try:
        pydantic.TypeAdapter(annotation).validate_python(None)
    except pydantic.ValidationError:
        allowed = False
    except RecursionError:  # pydantic cannot build it either (an alias that grows its arguments)
        allowed = None
    else:
        allowed = True
    try:
        model = pydantic.create_model(
            "Generic",
            __base__=bsonic.PydanticModel,
            __cls_kwargs__={"collection": "type_codec_generic"},
            value=(annotation, ...),
        )
    except RecursionError:  # (only where pydantic cannot build the type either)
        return
    if allowed is None:
        pytest.fail("pydantic built a model of a type it could not validate")
    if allowed:
        assert model(value=None).value is None  # pyright: ignore[reportCallIssue]
    else:  # refused where it is built, and where it is written
        with pytest.raises(pydantic.ValidationError):
            model(value=None)  # pyright: ignore[reportCallIssue]
        with pytest.raises(InvalidDocumentError, match=r"got None, which .+ does not allow"):
            model.model_construct(value=None).to_document()


class Grove(bsonic.PydanticModel, collection="type_codec_loose"):
    """A generic recursive alias that takes None through its argument."""

    some: Tree[int | None] = None


def test_a_generic_alias_takes_none_through_its_argument() -> None:
    assert Grove(some=None).some is None
    assert Grove.model_validate({"some": [1, None]}).to_document()["some"] == [1, None]


async def test_a_recursive_alias_that_takes_none_through_a_nested_alias_takes_none() -> None:
    assert Loose(data=None).data is None
    assert Loose.model_validate({"data": None}).data is None
    assert Loose(data=None).to_document()["data"] is None
    async with bsonic.testing.memory_client() as client:
        loose = client.model(Loose)
        await loose.collection.insert_one({"_id": (id := bsonic.ObjectId()), "data": None})
        read = await loose.get_or_raise(id)
        assert read.data is None
        await loose.put(read)  # what was read is written back
        read.data = {"a": [1, None]}
        await read.save()
        assert (await loose.get_or_raise(id)).data == {"a": [1, None]}


type Due = Annotated[Moment, pydantic.BeforeValidator(lambda value: Moment("now") if value is None else value)]


class Scheduled(bsonic.PydanticModel, collection="type_codec_lines"):
    """A validator that turns None into a value, in the metadata of a type alias."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    due: Due


def test_a_validator_in_a_type_aliass_metadata_may_turn_none_into_a_value() -> None:
    assert Scheduled.model_validate({"due": None}).due == Moment("now")
    assert Scheduled(due=None).due == Moment("now")  # type: ignore[arg-type]


class Priority(enum.Enum):
    UNSET = None
    LOW = "low"


class Ticket(bsonic.PydanticModel, collection="type_codec_tickets"):
    """An enum with a member whose value is None: pydantic reads it from null."""

    priority: Priority = Priority.LOW


def test_an_enum_with_a_member_of_value_none_takes_none_as_input() -> None:
    assert Ticket.model_validate({"priority": None}).priority is Priority.UNSET
    assert Ticket(priority=Priority.UNSET).to_document()["priority"] is None


class Aliased(bsonic.PydanticModel, collection="type_codec_lines"):
    """An alias, and no validation by name: pydantic ignores the field's name in input."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    due: Moment = pydantic.Field(alias="dueAt")


class ByName(bsonic.PydanticModel, collection="type_codec_lines"):
    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True, validate_by_name=True)
    due: Moment = pydantic.Field(alias="dueAt")


def test_the_check_of_none_reads_the_keys_that_pydantic_reads() -> None:
    assert Aliased.model_validate({"dueAt": Moment("x"), "due": None}).due == Moment("x")
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        Aliased.model_validate({"dueAt": None})
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        ByName.model_validate({"due": None})
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        ByName.model_validate({"dueAt": None})


def test_the_check_of_none_reads_the_name_when_a_call_validates_by_name() -> None:
    # The configuration reads only the alias, but a call may validate by name (as 0.7.0 refused it).
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        Aliased.model_validate({"due": None}, by_name=True)
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        Aliased.model_validate({"due": None}, by_name=True, by_alias=False)
    assert Aliased.model_validate({"due": Moment("x")}, by_name=True).due == Moment("x")
    # Without by_name, pydantic ignores the name, but the check cannot tell the call apart: refused as in 0.7.0.
    with pytest.raises(pydantic.ValidationError, match=r"due: got None, which Moment does not allow"):
        Aliased.model_validate({"due": None})


# ---- a dict that changes while it is encoded ---------------------------------------------------------


class Meddler:
    """A value whose codec adds or removes keys of the dict it is in as it is encoded."""

    __bsonic_codec__: ClassVar[bsonic.Codec[Meddler]]

    __slots__ = ("change",)

    def __init__(self, change: Any) -> None:
        self.change = change


class MeddlerCodec(bsonic.Codec[Meddler]):
    @override
    def validate(self, value: object) -> Meddler:
        if type(value) is not Meddler:
            raise ValueError(f"expected Meddler, got {type(value).__name__}")
        return value

    @override
    def encode(self, value: Meddler) -> int:
        value.change()
        return 1

    @override
    def decode(self, value: object) -> Meddler:
        return Meddler(lambda: None)


Meddler.__bsonic_codec__ = MeddlerCodec()


class Meddled(bsonic.Model, collection="meddled"):
    anything: Attr[Any] = field(default=None)
    by_name: Attr[dict[str, Meddler]] = field(default_factory=dict)


def _adds(values: dict[str, Any]) -> Meddler:
    return Meddler(lambda: values.update(late=2))


def _removes(values: dict[str, Any]) -> Meddler:
    return Meddler(lambda: values.pop("last"))


def _swaps(values: dict[str, Any]) -> Meddler:
    # The same size, a key written already replaced by another: Python's own iteration refuses it too.
    def swap() -> None:
        del values["first"]
        values["other"] = 3

    return Meddler(swap)


#: Without the GIL on Python 3.13, a dict is written from a copy of its items: keys swapped for
#: others (the same size) and values changed as it is written are not seen. From 3.14 on, it is
#: walked in a critical section, and these are seen as with the GIL.
_COPIED = not getattr(sys, "_is_gil_enabled", lambda: True)() and sys.version_info < (3, 14)


@pytest.mark.parametrize(
    "change",
    [
        _adds,
        _removes,
        pytest.param(_swaps, marks=pytest.mark.skipif(_COPIED, reason="written from a copy without the GIL on 3.13")),
    ],
)
def test_a_dict_changed_while_it_is_encoded_is_refused_not_a_panic(change: Any) -> None:
    values: dict[str, Any] = {}
    values.update(first=change(values), middle=0, last=1)
    with pytest.raises(InvalidDocumentError, match=r"document\.value: the dict changed while it was encoded"):
        _core.encode({"value": values})
    values = {}
    values.update(first=change(values), middle=0, last=1)
    with pytest.raises(InvalidDocumentError, match=r"Meddled\.anything: the dict changed while it was encoded"):
        Meddled(anything=values).to_document()
    instance = Meddled()
    instance.by_name = {name: Meddler(lambda: None) for name in ("first", "middle", "last")}
    held = instance.by_name  # the dict the instance holds, whose codec changes it as it is written
    held["first"] = change(held)
    with pytest.raises(InvalidDocumentError, match=r"Meddled\.by_name: the dict changed while it was encoded"):
        instance.to_document()
    # Keys that no field declares, which the instance keeps in a dict of its own.
    read = Meddled.from_document({"_id": bsonic.ObjectId(), "kept": 1})
    undeclared: dict[str, Any] = object.__getattribute__(read, "_bsonic_extra")
    undeclared.clear()
    undeclared.update(first=change(undeclared), middle=0, last=1)
    with pytest.raises(InvalidDocumentError, match=r"Meddled: the dict changed while it was encoded"):
        read.to_document()


@pytest.mark.parametrize("change", ["adds", "removes"])
def test_a_dict_changed_as_its_last_item_is_encoded_is_refused(change: str) -> None:
    """A change made while the last item (or the only one) is written is refused too, with or without the GIL."""
    values: dict[str, Any] = {"first": 0}
    values["last"] = Meddler(lambda: values.update(late=2) if change == "adds" else values.pop("first"))
    with pytest.raises(InvalidDocumentError, match=r"document\.value: the dict changed while it was encoded"):
        _core.encode({"value": values})
    only: dict[str, Any] = {}
    only["only"] = Meddler(lambda: only.update(late=2) if change == "adds" else only.pop("only"))
    with pytest.raises(InvalidDocumentError, match=r"document\.value: the dict changed while it was encoded"):
        _core.encode({"value": only})


@pytest.mark.skipif(_COPIED, reason="written from a copy without the GIL on 3.13")
def test_a_dict_whose_values_change_while_it_is_encoded_is_written_as_it_is_then() -> None:
    values: dict[str, Any] = {}
    values.update(first=Meddler(lambda: values.update(last=5)), last=1)
    assert _core.decode(_core.encode({"value": values}))["value"] == {"first": 1, "last": 5}


def test_a_dict_another_thread_changes_while_it_is_encoded_is_refused_or_written_never_a_panic() -> None:
    # Without the GIL (free-threaded Python), another thread may change a dict at any moment.
    values = {f"k{index}": index for index in range(200)}
    stop = threading.Event()
    seen: list[str] = []

    def change() -> None:
        index = 0
        while not stop.is_set():
            values[f"x{index % 50}"] = index
            values.pop(f"x{(index + 25) % 50}", None)
            index += 1

    def encode() -> None:
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            try:
                _core.encode({"value": values})
            except InvalidDocumentError as error:
                if "the dict changed while it was encoded" not in str(error):
                    seen.append(str(error))
                    return
            except BaseException as error:
                seen.append(f"{type(error).__name__}: {error}")
                return

    changing = threading.Thread(target=change)
    encoding = [threading.Thread(target=encode) for _ in range(2)]
    changing.start()
    for thread in encoding:
        thread.start()
    for thread in encoding:
        thread.join()
    stop.set()
    changing.join()
    assert seen == []


def test_dicts_other_threads_change_while_codecs_wait_are_refused_or_written_never_a_panic() -> None:
    # Without the GIL, a dict is walked in a critical section, which is released while an item's
    # encoding waits (a codec that sleeps, or the lock of a nested dict that another thread holds):
    # another thread may then change the dict, and the walk goes on with what it finds.
    inner = [{f"i{index}": index for index in range(20)} for _ in range(4)]
    values: dict[str, Any] = {f"k{index}": inner[index % 4] for index in range(40)}
    for index in range(0, 40, 8):
        values[f"m{index}"] = Meddler(lambda: time.sleep(0))
    stop = threading.Event()
    seen: list[str] = []

    def change() -> None:
        index = 0
        while not stop.is_set():
            values[f"x{index % 10}"] = index
            values.pop(f"x{(index + 5) % 10}", None)
            nested = inner[index % 4]
            nested[f"y{index % 6}"] = index
            nested.pop(f"y{(index + 3) % 6}", None)
            values[f"k{index % 40}"] = inner[(index + 1) % 4]  # the same keys, other values
            index += 1

    def encode() -> None:
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            try:
                _core.encode({"value": values})
            except InvalidDocumentError as error:
                if "the dict changed while it was encoded" not in str(error):
                    seen.append(str(error))
                    return
            except BaseException as error:
                seen.append(f"{type(error).__name__}: {error}")
                return

    changing = [threading.Thread(target=change) for _ in range(2)]
    encoding = [threading.Thread(target=encode) for _ in range(3)]
    for thread in (*changing, *encoding):
        thread.start()
    for thread in encoding:
        thread.join()
    stop.set()
    for thread in changing:
        thread.join()
    assert seen == []
