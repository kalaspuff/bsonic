"""Pydantic models as bsonic models: class rules, stored forms, exact and validated reads, and paths."""

from __future__ import annotations

import ast
import collections
import copy
import dataclasses
import enum
import inspect
import ipaddress
import json
import pickle
import subprocess
import sys
import textwrap
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any, Literal

import pydantic
import pytest
from pydantic import (
    AliasPath,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    NaiveDatetime,
    RootModel,
    SecretStr,
    field_validator,
    model_validator,
)

import bsonic
from bsonic import DocumentDecodeError, InvalidDocumentError, ObjectId
from bsonic._schema import schema_of
from bsonic.attributes import MISSING
from bsonic.expressions import Path, compile_filter
from bsonic.indexes import model_indexes
from bsonic.models import _get
from bsonic.testing import memory_client


class Address(BaseModel):  # a plain pydantic model: an embedded document
    street: str
    city: str = "Oslo"


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1, max_length=20)
    nickname: Annotated[str | None, bsonic.StoredName("nick", read_names=("alias",))] = None
    visits: int = Field(default=0, ge=0)
    tags: list[str] = Field(default_factory=list)
    address: Address | None = None
    website: HttpUrl | None = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    updated_at: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city = bsonic.Index("address.city")


class Card(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class Invoice(BaseModel):
    kind: Literal["invoice"] = "invoice"
    number: int


class Order(bsonic.PydanticModel, collection="orders"):
    payment: Card | Invoice = Field(discriminator="kind")
    history: list[Annotated[Card | Invoice, Field(discriminator="kind")]] = Field(default_factory=list)


class Extras(BaseModel):
    """An embedded document that takes extra values, and whose assignments pydantic validates."""

    model_config = ConfigDict(extra="allow", validate_assignment=True)
    size: int = 0
    label: str = Field(default="", alias="Label")


class Holder(bsonic.PydanticModel, collection="holders"):
    model_config = ConfigDict(extra="allow")
    name: str = ""
    extras: Extras = Field(default_factory=Extras)


class Street(BaseModel):  # exact: built as model_construct() builds it, unless a read validates
    name: str = Field(min_length=2)
    zip_code: str = Field(default="0000", alias="zipCode", min_length=4)


class CheckedStreets(bsonic.PydanticModel, collection="checked_streets", validate_reads=True):
    street: Street
    streets: list[Street] = Field(default_factory=list)


class NativeStreets(bsonic.Model, collection="native_streets", validate_reads=True):
    street: bsonic.Attr[Street]


class Streets(bsonic.PydanticModel, collection="streets"):
    street: Street


def stored(instance: bsonic.PydanticModel) -> dict[str, Any]:
    return instance.to_document()


# ---- the class ------------------------------------------------------------------------------------


def test_a_pydantic_model_is_a_pydantic_model_with_paths_on_the_class() -> None:
    ada = Customer(email="ada@example.com", name="Ada")
    assert isinstance(ada, BaseModel)
    assert isinstance(ada.id, ObjectId)
    assert (ada.email, ada.visits, ada.tags) == ("ada@example.com", 0, [])
    assert ada.model_dump(exclude={"id"}) == {
        "email": "ada@example.com",
        "name": "Ada",
        "nickname": None,
        "visits": 0,
        "tags": [],
        "address": None,
        "website": None,
        "created_at": None,
        "updated_at": None,
        "version": None,
    }
    # On the class, fields are paths, under their stored names.
    assert isinstance(Customer.email, Path)
    condition = Customer.email == "ada@example.com"
    assert condition.to_filter() == {"email": {"$eq": "ada@example.com"}}  # pyright: ignore[reportAttributeAccessIssue]
    assert (Customer.nickname == "A").to_filter() == {"nick": {"$eq": "A"}}  # pyright: ignore[reportAttributeAccessIssue]
    assert (Customer.id == ada.id).to_filter() == {"_id": {"$eq": ada.id}}  # pyright: ignore[reportAttributeAccessIssue]
    assert bsonic.attr(Customer.email) is Customer.email
    assert str(bsonic.attr(Customer.address).city) == "address.city"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(TypeError, match=r"bsonic.attr\(\) takes a field of a model's class"):
        bsonic.attr(ada.email)
    # Pydantic's own view of the class is unchanged.
    assert list(Customer.model_fields)[:3] == ["id", "email", "name"]
    assert Customer.model_fields["visits"].default == 0


def test_markers_declare_what_field_options_do() -> None:
    fields = schema_of(Customer).fields
    assert fields["email"].info.unique
    assert (fields["nickname"].stored, fields["nickname"].info.read_names) == ("nick", ("alias",))
    assert [(name, spec.role) for name, spec in fields.items() if spec.role] == [
        ("id", "id"),
        ("created_at", "created_at"),
        ("updated_at", "updated_at"),
        ("version", "version"),
    ]
    assert [(index.name, index.unique) for index in model_indexes(Customer)] == [
        ("email_1", True),
        ("address.city_1", False),
    ]


def test_assignments_are_validated_by_pydantic() -> None:
    ada = Customer(email="ada@example.com", name="Ada")
    with pytest.raises(pydantic.ValidationError, match="greater than or equal to 0"):
        ada.visits = -1
    ada.website = "https://example.com"  # pyright: ignore[reportAttributeAccessIssue]
    assert ada.website == HttpUrl("https://example.com/")


class Replaced(bsonic.PydanticModel, collection="replaced"):
    name: str = ""

    @model_validator(mode="wrap")
    @classmethod
    def _replace(cls, data: Any, handler: pydantic.ValidatorFunctionWrapHandler) -> Any:
        handler(data)
        return cls.model_construct(name="other")


def test_the_constructor_is_pydantics_and_starts_the_state_writes_read() -> None:
    # As bsonic.Model's: no write whose outcome is unknown, not read (an empty slot costs each read).
    ada = Customer(email="ada@example.com", name="Ada")
    assert (_get(ada, "_bsonic_unresolved"), _get(ada, "_bsonic_read")) == (None, None)
    # Otherwise pydantic's: the signature of the fields, validation, and model_validate() and nested
    # models that do not call it (pydantic takes it for its own).
    assert list(inspect.signature(Customer).parameters)[:3] == ["id", "email", "name"]
    with pytest.raises(pydantic.ValidationError, match="at least 1 character"):
        Customer(email="bob@example.com", name="")
    assert Customer.__pydantic_custom_init__ is False
    bob = Customer.model_validate({"email": "bob@example.com", "name": "Bob"})
    assert _get(bob, "_bsonic_read") is MISSING  # its first write puts None there (models._fill)
    with pytest.warns(UserWarning, match="A custom validator is returning a value other than `self`"):
        Replaced(name="mine")


# pydantic's `BaseModel.__init__` as `PydanticModel.__init__` copies it (2.11 to 2.14), less its
# docstring and its warning's message (only the link in it differs between releases).
PYDANTIC_INIT = """
def __init__(self, /, **data: Any) -> None:
    __tracebackhide__ = True
    validated_self = self.__pydantic_validator__.validate_python(data, self_instance=self)
    if self is not validated_self:
        warnings.warn("...", stacklevel=2)
"""


def constructor(source: str, *, without: tuple[str, ...] = ()) -> str:
    """The AST of a constructor's source, less its docstring, the statements that set the slots
    ``without``, and the message of the warning it gives."""
    function = ast.parse(textwrap.dedent(source)).body[0]
    assert isinstance(function, ast.FunctionDef)
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # the docstring
    kept = []
    for statement in body:
        call = statement.value if isinstance(statement, ast.Expr) else None
        if (
            isinstance(call, ast.Call)
            and ast.unparse(call.func) == "object.__setattr__"
            and isinstance(call.args[1], ast.Constant)
            and call.args[1].value in without
        ):
            continue
        kept.append(statement)
    function.body = kept
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "warnings.warn" and node.args:
            node.args[0] = ast.Constant("...")
    return ast.dump(function)


def test_the_constructor_is_still_a_copy_of_pydantics() -> None:
    # PydanticModel.__init__ copies pydantic's (#120), to start the slots of a write's state: a
    # pydantic release that changes it must not go unnoticed.
    update = (
        "pydantic's BaseModel.__init__ is no longer what bsonic.PydanticModel.__init__ copies: update "
        "PydanticModel.__init__ (python/bsonic/_pydantic.py) to do what it does now, then PYDANTIC_INIT here"
    )
    assert constructor(inspect.getsource(BaseModel.__init__)) == constructor(PYDANTIC_INIT), update
    assert getattr(BaseModel.__init__, "__pydantic_base_init__", False), update
    copied = constructor(
        inspect.getsource(bsonic.PydanticModel.__init__), without=("_bsonic_unresolved", "_bsonic_read")
    )
    assert copied == constructor(PYDANTIC_INIT), "PydanticModel.__init__ does more than pydantic's and its slots"
    assert getattr(bsonic.PydanticModel.__init__, "__pydantic_base_init__", False)


def test_native_documents_and_attr_in_a_pydantic_model_are_refused_with_what_to_write() -> None:
    # Pydantic's own message pointed to arbitrary_types_allowed (#372).
    class Line(bsonic.Document):
        qty: bsonic.Attr[int]

    class Customer(bsonic.Model, collection="customers"):
        name: bsonic.Attr[str]

    with pytest.raises(
        TypeError,
        match=(
            r"^Order\.lines: Line is a native bsonic\.Document, which a pydantic model cannot hold: embed a pydantic "
            r"model \(class Line\(pydantic\.BaseModel\)\) with fields of plain types \(qty: int\), or declare the "
            r"model that holds it a native bsonic\.Model with Attr\[\.\.\.\] fields throughout$"
        ),
    ):

        class Order(bsonic.PydanticModel, collection="orders"):
            lines: list[Line]

    with pytest.raises(TypeError, match=r"^Invoice\.customer: Customer is a native bsonic\.Model, .*: refer to it"):

        class Invoice(bsonic.PydanticModel, collection="invoices"):
            customer: Customer

    with pytest.raises(
        TypeError,
        match=(
            r"^PlainLine\.qty: Attr\[int\] declares a field of a native model \(bsonic\.Model, bsonic\.Document\); a "
            r"pydantic model's field is the type alone \(qty: int\), with Annotated\[int, \.\.\.\] for constraints and "
            r"bsonic's markers$"
        ),
    ):

        class PlainLine(pydantic.BaseModel):
            qty: bsonic.Attr[int]

    with pytest.raises(TypeError, match=r"^Priced\.price: Attr\[float \| None\] declares a field of a native model"):

        class Priced(bsonic.PydanticModel, collection="priced"):
            price: bsonic.Attr[float | None] = None  # pyrefly: ignore[bad-assignment]

    with pytest.raises(TypeError, match=r"^Line is a native bsonic\.Document, which a pydantic model cannot hold"):
        pydantic.TypeAdapter(Line)


def test_a_native_document_in_a_pydantic_model_that_allows_arbitrary_types_is_held_as_it_is() -> None:
    class Line(bsonic.Document):
        qty: bsonic.Attr[int]

    class Order(bsonic.PydanticModel, collection="orders"):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        lines: list[Line]

    order = Order(lines=[Line(qty=2)])
    assert order.lines[0].qty == 2
    # A type bsonic stores as pydantic dumps it to JSON: refused as before, naming the field.
    with pytest.raises(TypeError, match=r"^Listed\.lines: bsonic stores .* as pydantic dumps it to JSON"):

        class Listed(bsonic.PydanticModel, collection="listed"):
            model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
            lines: Sequence[Line]

    with pytest.raises(pydantic.ValidationError):
        Order(lines=[{"qty": 2}])  # pyright: ignore[reportArgumentType]  # pyrefly: ignore[bad-argument-type]


def test_the_model_api_and_misplaced_markers_are_refused() -> None:
    with pytest.raises(TypeError, match=r"Bad\.save: save is a name of the model API.*StoredName\('save'\)"):

        class Bad(bsonic.PydanticModel, collection="bad"):
            save: int = 0  # pyrefly: ignore[bad-override]  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Bad2: key and code are both declared the id; a model has one id"):

        class Bad2(bsonic.PydanticModel, collection="bad"):
            key: Annotated[str, bsonic.Id()]
            code: Annotated[str, bsonic.StoredName("_id")]

    with pytest.raises(TypeError, match=r"bsonic\.CreatedAt\(\) marks a field of datetime \| None with the default"):

        class Bad3(bsonic.PydanticModel, collection="bad"):
            created: Annotated[datetime, bsonic.CreatedAt()]

    with pytest.raises(TypeError, match=r"bsonic\.Unique\(\) marks a field: put it in the Annotated"):

        class Bad4(bsonic.PydanticModel, collection="bad"):
            emails: list[Annotated[str, bsonic.Unique()]]

    class Embedded(BaseModel):
        code: Annotated[str, bsonic.Unique()]

    with pytest.raises(
        TypeError, match=r'Embedded\.code: the marker declares an index.*bsonic\.Index\("<field>\.code"'
    ):

        class Bad5(bsonic.PydanticModel, collection="bad"):
            embedded: Embedded

    with pytest.raises(TypeError, match=r"Customer is a model, with a collection of its own"):

        class Bad6(bsonic.PydanticModel, collection="bad"):
            customer: Customer

    with pytest.raises(TypeError, match=r"needs a collection"):

        class Bad7(bsonic.PydanticModel):
            name: str


class Untagged(BaseModel):
    number: int


def test_unions_that_reads_cannot_tell_apart_are_refused() -> None:
    with pytest.raises(
        TypeError,
        match=(
            r"Card and Untagged are both stored as BSON object, so a stored value cannot tell them apart\. Give the "
            r"union a discriminator: Field\(discriminator=\"kind\"\) names a Literal field that each member declares "
            r"with a value of its own, and Discriminator\(function\) takes a function that returns the tag of a "
            r"stored document, given it as a dict, with each member Annotated\[Card, Tag\(\.\.\.\)\]; or, when another "
            r"field of the model says which member it is \(a version number\), let it choose: Annotated\[Card \| "
            r"Untagged, bsonic\.ChosenBy\(\"version\", \{1: Card, 2: Untagged\}\)\] \(an int, a str, a Literal or an "
            r"enum declared before the union; bsonic guide modeling, Unions\); or store one of them differently "
            r"\(bsonic\.UseCodec\(\.\.\.\)\)$"
        ),
    ):

        class Bad(bsonic.PydanticModel, collection="bad"):
            payment: Card | Untagged

    with pytest.raises(TypeError, match="NaiveDatetime would not read back as it was"):

        class Bad3(bsonic.PydanticModel, collection="bad"):
            when: NaiveDatetime


def test_class_keywords_are_the_native_models() -> None:
    class Account(bsonic.PydanticModel, collection="accounts", undeclared="forbid", validate_reads=True):
        name: str

    options = Account.__bsonic_options__  # pyright: ignore[reportAttributeAccessIssue]
    assert (options.collection, options.undeclared, options.validate_reads) == ("accounts", "forbid", True)
    with pytest.raises(TypeError, match=r"abstract base \(class Shared\(bsonic\.PydanticModel, abstract=True\)\)"):

        class Other(Account, collection="others"):
            pass

    with pytest.raises(TypeError, match="validate_reads must be a bool"):

        class Wrong(bsonic.PydanticModel, collection="wrong", validate_reads="yes"):  # type: ignore[call-arg]
            pass


# ---- stored forms ---------------------------------------------------------------------------------


def test_documents_are_stored_under_stored_names_and_read_back_equal() -> None:
    ada = Customer(
        email="ada@example.com",
        name="Ada",
        nickname="A",
        tags=["x"],
        address=Address(street="Main 1"),
        website="https://example.com",  # pyright: ignore[reportArgumentType]
    )
    document = stored(ada)
    assert document == {
        "_id": ada.id,
        "email": "ada@example.com",
        "name": "Ada",
        "nick": "A",
        "visits": 0,
        "tags": ["x"],
        "address": {"street": "Main 1", "city": "Oslo"},
        "website": "https://example.com/",
        "created_at": None,
        "updated_at": None,
        "version": None,
    }
    back = Customer.from_document(document)
    assert back == ada
    assert back.model_fields_set == set(Customer.model_fields)
    # A key of the field's read_names reads too.
    document["alias"] = document.pop("nick")
    assert Customer.from_document(document).nickname == "A"


def test_aliases_are_pydantic_keys_and_stored_names_are_documents_keys() -> None:
    class Person(bsonic.PydanticModel, collection="people"):
        model_config = ConfigDict(alias_generator=lambda name: name.upper())

        given_name: str
        family_name: Annotated[str, bsonic.StoredName("family")]

    person = Person(GIVEN_NAME="Ada", FAMILY_NAME="Lovelace")  # pyright: ignore[reportCallIssue]
    assert stored(person) == {"_id": person.id, "given_name": "Ada", "family": "Lovelace"}
    assert Person.from_document(stored(person)) == person
    assert person.model_dump(by_alias=True, exclude={"id"}) == {"GIVEN_NAME": "Ada", "FAMILY_NAME": "Lovelace"}


def test_types_bsonic_does_not_know_are_stored_as_pydantic_dumps_them() -> None:
    @dataclasses.dataclass
    class Point:
        x: int
        y: int

    class Tags(RootModel[list[str]]):
        pass

    class Device(bsonic.PydanticModel, collection="devices"):
        ip: ipaddress.IPv4Address
        pair: tuple[int, str] = (0, "")
        by_number: dict[int, str] = Field(default_factory=dict)
        point: Point | None = None
        tags: Tags | None = None
        seen: AwareDatetime | None = None
        password: SecretStr | None = None

    device = Device(
        ip="10.0.0.1",  # pyright: ignore[reportArgumentType]
        pair=(1, "a"),
        by_number={1: "one"},
        point=Point(1, 2),
        tags=Tags(["a"]),
        seen=datetime(2026, 1, 1, tzinfo=UTC),
        password="s3cr3t",  # pyright: ignore[reportArgumentType]
    )
    assert stored(device) == {
        "_id": device.id,
        "ip": "10.0.0.1",
        "pair": [1, "a"],
        "by_number": {"1": "one"},
        "point": {"x": 1, "y": 2},
        "tags": ["a"],
        "seen": datetime(2026, 1, 1, tzinfo=UTC),
        "password": "s3cr3t",  # stored as its value: its JSON form masks it
    }
    assert schema_of(Device).pydantic.exact  # pyright: ignore[reportOptionalMemberAccess]
    back = Device.from_document(stored(device))
    assert back == device
    assert isinstance(back.ip, ipaddress.IPv4Address)
    assert repr(back.password) == "SecretStr('**********')"
    # Conditions take the field's values, and store them in the same form.
    assert (Device.ip == "10.0.0.1").to_filter() == {"ip": {"$eq": "10.0.0.1"}}  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(bsonic.ValidationError, match="ip"):
        _ = Device.ip == "not an address"
    with pytest.raises(DocumentDecodeError, match=r"ip: .*IPv4"):
        Device.from_document({**stored(device), "ip": "10.0.0"})


def test_datetimes_are_stored_in_utc_milliseconds() -> None:
    class Event(bsonic.PydanticModel, collection="events"):
        at: datetime
        took: timedelta = timedelta(0)

    event = Event(
        at=datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone(timedelta(hours=2))),
        took=timedelta(microseconds=1500),
    )
    assert stored(event)["at"] == datetime(2026, 1, 1, 10, 0, 0, 123000, tzinfo=UTC)
    back = Event.from_document(stored(event))
    assert back.at == datetime(2026, 1, 1, 10, 0, 0, 123000, tzinfo=UTC)
    assert back.took == timedelta(milliseconds=1)
    with pytest.raises(pydantic.ValidationError, match="timezone info"):  # as native models refuse it
        Event(at=datetime(2026, 1, 1))
    with pytest.raises(pydantic.ValidationError, match="timezone info"):
        event.at = datetime(2026, 1, 1)
    assert event.at.tzinfo is not None


def test_naive_datetimes_are_refused_where_they_come_in_for_plain_datetime_fields() -> None:
    class Slot(bsonic.PydanticModel, collection="slots"):
        starts: datetime
        ends: datetime | None = None
        marks: list[datetime] = Field(default_factory=list)
        by_name: dict[str, datetime] = Field(default_factory=dict)
        free: Annotated[datetime, Field(description="its own constraints are left as declared")]

    naive = datetime(2026, 1, 1)
    aware = datetime(2026, 1, 1, tzinfo=UTC)
    given: dict[str, Any]
    for given in (
        {"starts": naive, "free": aware},
        {"starts": aware, "free": aware, "ends": naive},
        {"starts": aware, "free": aware, "marks": [aware, naive]},
        {"starts": aware, "free": aware, "by_name": {"a": naive}},
    ):
        with pytest.raises(pydantic.ValidationError, match="timezone info"):
            Slot(**given)
    assert Slot(starts=aware, free=aware).ends is None


def test_datetime_fields_that_say_more_are_left_as_declared() -> None:
    class Loose(bsonic.PydanticModel, collection="loose_slots"):
        after: Annotated[datetime, Field(gt=datetime(2000, 1, 1))] = datetime(2001, 1, 1, tzinfo=UTC)
        millis: Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())] = datetime(2001, 1, 1, tzinfo=UTC)
        fixed: datetime = datetime(2001, 1, 1, tzinfo=UTC)
        kept: datetime = Field(default=datetime(2001, 1, 1, tzinfo=UTC), validate_default=True)

        @pydantic.field_validator("fixed", mode="after")
        @classmethod
        def aware(cls, value: datetime) -> datetime:
            return value.replace(tzinfo=UTC)

    naive = datetime(2026, 1, 1)
    assert Loose(fixed=naive).fixed == naive.replace(tzinfo=UTC)  # the validator makes it aware
    with pytest.raises(pydantic.ValidationError, match="greater than"):
        Loose(after=datetime(1999, 1, 1))
    assert Loose(after=naive).after == naive  # a constraint is all it says; a write still refuses a naive one
    assert Loose(kept=naive).kept == naive


def test_a_model_whose_annotations_name_later_classes_refuses_naive_datetimes_from_its_first_instance() -> None:
    class Early(bsonic.PydanticModel, collection="early"):
        at: datetime
        where: LaterPlace | None = None

    class LaterPlace(bsonic.PydanticModel, collection="later_places"):
        name: str = ""

    with pytest.raises(pydantic.ValidationError, match="timezone info"):
        Early(at=datetime(2026, 1, 1))
    Early.model_rebuild()
    with pytest.raises(pydantic.ValidationError, match="timezone info"):
        Early(at=datetime(2026, 1, 1))


def test_a_datetime_in_a_field_that_names_a_later_class_is_refused_naive_from_the_first_instance() -> None:
    class Trip(bsonic.PydanticModel, collection="trips"):
        stop: tuple[datetime, LaterStop] | None = None

    class LaterStop(BaseModel):
        name: str = ""

    with pytest.raises(pydantic.ValidationError, match="timezone info"):
        Trip(stop=(datetime(2026, 1, 1), LaterStop()))
    assert Trip(stop=(datetime(2026, 1, 1, tzinfo=UTC), LaterStop())).stop is not None


def test_discriminated_unions_read_each_document_as_its_class() -> None:
    order = Order(payment=Card(last4="4242"), history=[Invoice(number=7), Card(last4="1")])
    document = stored(order)
    assert document["payment"] == {"kind": "card", "last4": "4242"}
    back = Order.from_document(document)
    assert back == order
    assert [type(item) for item in back.history] == [Invoice, Card]
    assert (bsonic.F("payment.kind") == "card").to_filter() == {"payment.kind": {"$eq": "card"}}


def test_enum_fields_and_use_enum_values() -> None:
    class Color(enum.Enum):
        RED = "red"
        BLUE = "blue"

    class Paint(bsonic.PydanticModel, collection="paints"):
        color: Color = Color.RED
        shade: Literal[Color.BLUE] = Color.BLUE

    class PaintValues(bsonic.PydanticModel, collection="paints"):
        model_config = ConfigDict(use_enum_values=True)

        colors: list[Color] = Field(default_factory=list)
        shade: Literal[Color.BLUE] = Color.BLUE

    paint = Paint(color=Color.BLUE)
    assert stored(paint)["color"] == "blue"
    assert Paint.from_document(stored(paint)).color is Color.BLUE
    values = PaintValues(colors=[Color.BLUE])
    assert values.colors == ["blue"]
    assert stored(values) == {"_id": values.id, "colors": ["blue"], "shade": "blue"}
    assert PaintValues.from_document(stored(values)).model_dump() == {
        "id": values.id,
        "colors": ["blue"],
        "shade": "blue",
    }
    assert (PaintValues.colors == [Color.BLUE]).to_filter() == {"colors": {"$eq": ["blue"]}}  # pyright: ignore[reportAttributeAccessIssue]


# ---- reads: exact or validated ----------------------------------------------------------------------


def test_exact_models_are_read_without_validation() -> None:
    assert schema_of(Customer).pydantic.exact  # pyright: ignore[reportOptionalMemberAccess]
    ada = Customer(email="ada@example.com", name="Ada")
    # Constraints are checked when values are set, as native models' are, not when read.
    document = {**stored(ada), "visits": -1}
    assert Customer.from_document(document).visits == -1
    # Types are, exactly.
    with pytest.raises(DocumentDecodeError, match=r"visits: expected int, got BSON string"):
        Customer.from_document({**stored(ada), "visits": "1"})
    # A field the document lacks gets its default, and is not in the fields set.
    del document["tags"]
    back = Customer.from_document(document)
    assert back.tags == []
    assert "tags" not in back.model_fields_set
    with pytest.raises(DocumentDecodeError, match="email: a required field is missing"):
        Customer.from_document({"_id": ObjectId(), "name": "Ada"})


def test_models_that_validation_changes_are_validated_on_reads() -> None:
    class Shouty(bsonic.PydanticModel, collection="shouty"):
        name: str

        @field_validator("name")
        @classmethod
        def upper(cls, value: str) -> str:
            return value.upper()

        @model_validator(mode="after")
        def not_bob(self) -> Shouty:
            if self.name == "BOB":
                raise ValueError("no Bob")
            return self

    schema = schema_of(Shouty).pydantic
    assert schema is not None
    assert (schema.exact, schema.reasons) == (False, ("model validators", "field validators"))
    document = {"_id": ObjectId(), "name": "ada"}
    assert Shouty.from_document(document).name == "ADA"
    with pytest.raises(
        DocumentDecodeError, match=r"Shouty: a stored document does not fit the model: Value error, no Bob"
    ):
        Shouty.from_document({"_id": ObjectId(), "name": "bob"})
    with pytest.raises(DocumentDecodeError, match="name: Field required"):
        Shouty.from_document({"_id": ObjectId()})


def test_validate_reads_checks_constraints_on_reads() -> None:
    class Checked(bsonic.PydanticModel, collection="checked", validate_reads=True):
        visits: int = Field(default=0, ge=0)
        address: Address | None = None

    assert schema_of(Checked).pydantic.reasons == ("validate_reads=True",)  # pyright: ignore[reportOptionalMemberAccess]
    with pytest.raises(DocumentDecodeError, match=r"visits: Input should be greater than or equal to 0") as caught:
        Checked.from_document({"_id": ObjectId(), "visits": -5})
    assert "-5" not in str(caught.value)  # messages leave out the values
    assert Checked.from_document({"_id": ObjectId(), "address": {"street": "Main 1"}}).address == Address(
        street="Main 1"
    )


def test_validate_reads_validates_the_pydantic_models_a_document_embeds() -> None:
    too_short = "String should have at least 2 characters"
    cases: list[tuple[type[Any], dict[str, Any], str]] = [
        (CheckedStreets, {"street": {"name": "x"}}, rf"street\.name: {too_short}"),
        (CheckedStreets, {"street": {"name": "ok"}, "streets": [{"name": "x"}]}, rf"streets\[0\]\.name: {too_short}"),
        (
            CheckedStreets,
            {"street": {"name": "ok", "zip_code": "1"}},
            r"street\.zip_code: String should have at least 4",
        ),
        (NativeStreets, {"street": {"name": "x"}}, rf"street\.name: {too_short}"),
    ]
    for model, document, message in cases:
        with pytest.raises(DocumentDecodeError, match=message):
            model.from_document({"_id": ObjectId(), **document})
    read = CheckedStreets.from_document({"_id": ObjectId(), "street": {"name": "ok", "zip_code": "1234", "x": 1}})
    assert read.street == Street(name="ok", zipCode="1234")
    assert bsonic.undeclared(read.street) == {"x": 1}
    # Without validate_reads=True, an exact embedded model is read as stored.
    assert Streets.from_document({"_id": ObjectId(), "street": {"name": "x"}}).street.name == "x"


def test_what_makes_a_model_validated_on_reads() -> None:
    class Plain(bsonic.PydanticModel, collection="plain"):
        name: str = Field(min_length=1, pattern="^[a-z]+$")
        count: Annotated[int, pydantic.Strict()] = 0

    class Stripped(bsonic.PydanticModel, collection="stripped"):
        model_config = ConfigDict(str_strip_whitespace=True)
        name: str

    class Transformed(bsonic.PydanticModel, collection="transformed"):
        name: Annotated[str, pydantic.AfterValidator(str.strip)]
        code: Annotated[str, pydantic.StringConstraints(to_upper=True)] = ""

    class Private(bsonic.PydanticModel, collection="private"):
        _cache: dict[str, int] = pydantic.PrivateAttr(default_factory=dict)

    class Extra(bsonic.PydanticModel, collection="extra"):
        model_config = ConfigDict(extra="allow")

    class Derived(bsonic.PydanticModel, collection="derived"):
        price: int
        total: int = Field(default_factory=lambda data: data["price"] * 2)

    def reasons(model: type) -> tuple[str, ...]:
        schema = schema_of(model).pydantic
        assert schema is not None
        return schema.reasons

    assert reasons(Plain) == ()
    assert reasons(Stripped) == ("str_strip_whitespace=True",)
    assert reasons(Transformed) == ("name: AfterValidator", "code: StringConstraints(to_upper=True)")
    assert reasons(Private) == ("model_post_init() or private attributes",)
    assert reasons(Extra) == ('extra="allow"',)
    assert reasons(Derived) == ("total: a default_factory that takes the validated data",)


def test_a_default_factory_that_takes_the_validated_data_runs_on_reads() -> None:
    class Priced(bsonic.PydanticModel, collection="priced"):
        price: int
        total: int = Field(default_factory=lambda data: data["price"] * 2)

    # A read without the field has pydantic validate the document, which calls the factory with it.
    assert Priced.from_document({"_id": ObjectId(), "price": 5}).total == 10
    assert Priced.from_document({"_id": ObjectId(), "price": 5, "total": 7}).total == 7


def test_extra_allow_keeps_undeclared_keys_in_model_extra() -> None:
    class Profile(bsonic.PydanticModel, collection="profiles"):
        model_config = ConfigDict(extra="allow")
        customer_name: str = Field(alias="customerName")

    profile = Profile.from_document({"_id": ObjectId(), "customer_name": "Ada", "plan": "pro"})
    assert profile.customer_name == "Ada"
    assert profile.model_extra == {"plan": "pro"}
    profile.theme = "dark"  # pyright: ignore[reportAttributeAccessIssue]
    assert stored(profile) == {"_id": profile.id, "customer_name": "Ada", "plan": "pro", "theme": "dark"}
    # Extra keys come from requests: they are checked as keys of a dict field are.
    profile.__pydantic_extra__["$where"] = "1"  # pyright: ignore[reportOptionalSubscript]
    with pytest.raises(InvalidDocumentError, match=r"keys must not start with '\$'"):
        stored(profile)
    del profile.__pydantic_extra__["$where"]  # pyright: ignore[reportOptionalSubscript]
    profile.__pydantic_extra__["customer_name"] = "Eve"  # pyright: ignore[reportOptionalSubscript]
    with pytest.raises(InvalidDocumentError, match='the undeclared key "customer_name" is a field\'s stored name'):
        stored(profile)


def test_secret_str_values_stay_out_of_reprs_cursors_and_allowed_paths() -> None:
    class Credentials(BaseModel):
        login: str = ""
        key: SecretStr = SecretStr("")

    class Account(bsonic.PydanticModel, collection="accounts"):
        token: SecretStr = SecretStr("")
        credentials: Credentials | None = None

    secret = SecretStr("S3NTINEL")
    for shown in (
        repr(Account.token == secret),  # pyright: ignore[reportAttributeAccessIssue]
        repr(Account.credentials.key == secret),  # pyright: ignore[reportAttributeAccessIssue]
        repr(Account.credentials == Credentials(login="a", key=secret)),  # pyright: ignore[reportAttributeAccessIssue]
        repr(Account.token.set(secret)),  # pyright: ignore[reportAttributeAccessIssue]
    ):
        assert "S3NTINEL" not in shown
        assert "<secret>" in shown
    with pytest.raises(ValueError, match=r"holds a secret field \(Credentials.key\)"):
        bsonic.path(Account, "credentials", allow=(Account.credentials,))  # pyright: ignore[reportAttributeAccessIssue]
    users = bsonic.Client("mongodb://127.0.0.1:1/app").model(Account)
    with pytest.raises(TypeError, match=r"Credentials\.key, a secret field"):
        users.find().sort(Account.credentials)._keyset()  # pyright: ignore[reportAttributeAccessIssue]


def test_documents_given_to_from_document_cannot_hold_operators_or_paths() -> None:
    class Profile(bsonic.PydanticModel, collection="profiles"):
        model_config = ConfigDict(extra="allow")
        name: str

    class Plain(bsonic.PydanticModel, collection="plain"):
        name: str
        address: Address | None = None

    base = {"_id": ObjectId(), "name": "Ada"}
    for cls in (Profile, Plain):
        for extra in ({"$where": "1"}, {"a.b": 1}, {"legacy": {"$gt": 1}}, {"address": {"street": "s", "$ne": 1}}):
            with pytest.raises(InvalidDocumentError, match=r"keys must not (start with '\$'|contain '\.')"):
                cls.from_document({**base, **extra})
    assert Profile.from_document({**base, "plan": "$where"}).model_extra == {"plan": "$where"}


def test_an_extra_value_cannot_pass_for_the_undeclared_keys_bsonic_keeps() -> None:
    # An extra value of a request named as bsonic's own state is an extra value like the others.
    forged = {"$set": {"x": 1}, "a.b": 2, "": 3}
    for body in ({"name": "n", "_bsonic_extra": forged}, {"extras": {"_bsonic_extra": forged}}):
        with pytest.raises(InvalidDocumentError, match=r"keys must not start with '\$'"):
            stored(Holder.model_validate(body))
    holder = Holder.model_validate({"_bsonic_extra": {"x": 1}, "extras": {"_bsonic_extra": {"y": 2}}})
    assert stored(holder) == {
        "_id": holder.id,
        "name": "",
        "extras": {"size": 0, "label": "", "_bsonic_extra": {"y": 2}},
        "_bsonic_extra": {"x": 1},
    }
    assert (bsonic.undeclared(holder), bsonic.undeclared(holder.extras)) == ({}, {})
    # What bsonic keeps of an extra="allow" model (a stored key that is also a field's alias, which
    # pydantic would read as the field's) survives validated assignments, and stays out of dumps.
    document = {"_id": ObjectId(), "name": "n", "extras": {"size": 1, "label": "l", "Label": "kept", "other": 3}}
    holder = Holder.from_document(document)
    assert bsonic.undeclared(holder.extras) == {"Label": "kept"}
    holder.extras.size = 2
    assert holder.extras.model_extra == {"other": 3}
    assert holder.extras.model_dump() == {"size": 2, "label": "l", "other": 3}
    assert bsonic.undeclared(holder.extras) == {"Label": "kept"}
    assert stored(holder)["extras"] == {"size": 2, "label": "l", "Label": "kept", "other": 3}
    assert bsonic.undeclared(copy.deepcopy(holder).extras) == {"Label": "kept"}


def test_undeclared_keys_are_kept_and_written_back() -> None:
    document = {
        "_id": ObjectId(),
        "email": "ada@example.com",
        "name": "Ada",
        "address": {"street": "Main 1", "city": "Oslo", "zip": "0150"},
        "legacy": True,
    }
    ada = Customer.from_document(document)
    assert bsonic.undeclared(ada) == {"legacy": True}
    assert bsonic.undeclared(ada.address) == {"zip": "0150"}
    assert "legacy" not in ada.model_dump()
    assert stored(ada)["legacy"] is True
    assert stored(ada)["address"] == {"street": "Main 1", "city": "Oslo", "zip": "0150"}
    # Assignments keep them (pydantic's validated assignments replace the instance's state).
    ada.name = "Ada L"
    ada.address.city = "Bergen"  # pyright: ignore[reportOptionalMemberAccess]
    assert bsonic.undeclared(ada) == {"legacy": True}
    assert stored(ada)["address"]["zip"] == "0150"
    with pytest.raises(TypeError, match="undeclared\\(\\) takes a model or document instance"):
        bsonic.undeclared(object())


def test_copies_and_pickles_keep_what_bsonic_knows() -> None:
    ada = Customer.from_document({"_id": ObjectId(), "email": "ada@example.com", "name": "Ada", "legacy": 1})
    for clone in (copy.copy(ada), copy.deepcopy(ada), pickle.loads(pickle.dumps(ada)), ada.model_copy()):
        assert clone == ada
        assert bsonic.undeclared(clone) == {"legacy": 1}
        assert _get(clone, "_bsonic_raw") == _get(ada, "_bsonic_raw")


def test_the_json_schema_of_an_object_id_is_a_string() -> None:
    schema = Customer.model_json_schema()
    assert schema["properties"]["id"] == {"pattern": "^[0-9a-fA-F]{24}$", "title": "Id", "type": "string"}
    assert Customer.model_validate_json(
        '{"id": "6b128bbc264bb777b0b8f184", "email": "a@b.c", "name": "A"}'
    ).id == ObjectId("6b128bbc264bb777b0b8f184")
    assert (
        '"id":"6b128bbc264bb777b0b8f184"'
        in Customer(id=ObjectId("6b128bbc264bb777b0b8f184"), email="a@b.c", name="A").model_dump_json()
    )


def test_a_value_that_is_no_object_id_is_one_error_at_its_location() -> None:
    # A path or a query parameter (FastAPI validates them in Python mode) gets one error, not one for
    # each of the schema's choices with pydantic's names of them in its location (#604).
    adapter = pydantic.TypeAdapter(ObjectId)
    for value in ("not-an-id", "6b128bbc264bb777b0b8f18", 5, None):
        with pytest.raises(pydantic.ValidationError) as caught:
            adapter.validate_python(value)
        assert caught.value.errors(include_url=False, include_input=False) == [
            {"type": "object_id", "loc": (), "msg": "Input should be an ObjectId: 24 hexadecimal digits"}
        ]
    with pytest.raises(pydantic.ValidationError) as caught:
        Customer.model_validate({"id": "not-an-id", "email": "a@b.c", "name": "A"})
    assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [(("id",), "object_id")]
    with pytest.raises(pydantic.ValidationError) as caught:  # JSON (a body): one error too
        adapter.validate_json('"not-an-id"')
    assert [(error["loc"], error["type"]) for error in caught.value.errors()] == [((), "string_pattern_mismatch")]
    assert adapter.validate_python("6b128bbc264bb777b0b8f184") == ObjectId("6b128bbc264bb777b0b8f184")
    oid = ObjectId()
    assert adapter.validate_python(oid) is oid


# ---- models and their bases ---------------------------------------------------------------------


class Existing(BaseModel):
    email: str
    name: str


class StoredExisting(Existing, bsonic.PydanticModel, collection="existing"):
    email: Annotated[str, bsonic.Unique()]  # only the field that needs a marker


class Payment(bsonic.PydanticModel, collection="payments"):
    amount: int


class CardPayment(Payment, entity="card"):
    last4: str


class InvoicePayment(Payment, entity="invoice"):
    number: int


def test_existing_models_are_stored_by_subclassing_them() -> None:
    instance = StoredExisting(email="a@b.c", name="Ada")
    assert isinstance(instance, Existing)
    assert stored(instance) == {"_id": instance.id, "email": "a@b.c", "name": "Ada"}
    assert [(index.name, index.unique) for index in model_indexes(StoredExisting)] == [("email_1", True)]


def test_subclasses_with_entities_read_as_their_class() -> None:
    card = CardPayment(amount=5, last4="4242")
    assert stored(card) == {"_id": card.id, "_type": "card", "amount": 5, "last4": "4242"}
    assert type(Payment.from_document(stored(card))) is CardPayment
    assert type(Payment.from_document(stored(InvoicePayment(amount=1, number=2)))) is InvoicePayment


class Parent(bsonic.PydanticModel, collection="parents"):
    child: Child  # declared below
    children: list[Child] = Field(default_factory=list)


class Child(BaseModel):
    x: int


def test_annotations_of_classes_declared_later_resolve_on_first_use() -> None:
    parent = Parent(child=Child(x=1), children=[Child(x=2)])
    assert stored(parent) == {"_id": parent.id, "child": {"x": 1}, "children": [{"x": 2}]}

    class Orphan(bsonic.PydanticModel, collection="orphans"):
        missing: Missing  # pyright: ignore[reportUndefinedVariable]  # noqa: F821

    with pytest.raises(NameError, match=r"Orphan: an annotation names 'Missing', which is not defined"):
        schema_of(Orphan)


def test_plain_pydantic_models_nest_in_native_models() -> None:
    class Shop(bsonic.Model, collection="shops"):
        address: bsonic.Attr[Address]

    shop = Shop(address=Address(street="Main 1"))
    assert shop.to_document() == {"_id": shop.id, "address": {"street": "Main 1", "city": "Oslo"}}
    assert Shop.from_document(shop.to_document()).address == Address(street="Main 1")


def test_update_actions_check_values_with_the_fields_validation() -> None:
    assert Customer.visits.increment(2) is not None  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(bsonic.ValidationError, match=r"name: String should have at least 1 character"):
        Customer.name.set("")  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(bsonic.ValidationError, match="website"):
        Customer.website.set("not a url")  # pyright: ignore[reportAttributeAccessIssue]
    action = Customer.website.set("https://example.com")  # pyright: ignore[reportAttributeAccessIssue]
    assert action is not None


def test_validation_aliases_that_are_paths_are_refused_when_validated() -> None:
    with pytest.raises(TypeError, match=r"its validation alias is a path"):

        class Nested(bsonic.PydanticModel, collection="nested", validate_reads=True):
            name: str = Field(validation_alias=AliasPath("names", 0))


# ---- on the in-memory MongoDB -----------------------------------------------------------------------


async def test_pydantic_models_run_on_the_in_memory_mongodb() -> None:
    async with memory_client() as client:
        await client.ensure_indexes(Customer)
        ada = await Customer.create(client, email="ada@example.com", name="Ada", address=Address(street="Main 1"))
        with pytest.raises(bsonic.UniqueConstraintError, match=r"Customer\.email is taken"):
            await Customer.create(client, email="ada@example.com", name="Other")
        ada.visits = 2
        await ada.save()
        await ada.increment(bsonic.attr(Customer.visits))
        found = await Customer.find(client, bsonic.attr(Customer.address).city == "Oslo").all()
        assert found == [ada]
        assert (found[0].visits, found[0].version) == (3, ada.version)
        stale = await Customer.get(client, ada.id)
        assert stale is not None
        await ada.update(bsonic.attr(Customer.name).set("Ada L"))
        stale.name = "Mine"
        with pytest.raises(bsonic.VersionConflictError):
            await stale.save()


async def test_instances_pydantic_builds_without_the_constructor_write_and_settle_as_others() -> None:
    async with memory_client() as client:
        built = [Customer.model_validate({"email": f"{n}@example.com", "name": f"N{n}"}) for n in range(3)]
        assert all(_get(each, "_bsonic_unresolved") is MISSING for each in built)
        assert (await client.model(Customer).batch_create(built)).created == 3
        # Their first write put None in the slots that were empty: later reads find them at no cost.
        assert all((_get(each, "_bsonic_unresolved"), _get(each, "_bsonic_read")) == (None, None) for each in built)
        one = Customer.model_validate({"email": "one@example.com", "name": "One"})
        await client.model(Customer).create(one)
        assert (_get(one, "_bsonic_unresolved"), _get(one, "_bsonic_read")) == (None, None)
        assert await Customer.find(client).count() == 4


# ---- bsonic without pydantic -----------------------------------------------------------------------


def run(script: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_bsonic_imports_pydantic_only_for_pydantic_models() -> None:
    assert (
        run(
            """
            import sys
            import bsonic
            assert "pydantic" not in sys.modules, "imported by bsonic"
            assert "PydanticModel" in bsonic.__all__
            model = bsonic.PydanticModel
            assert "pydantic" in sys.modules
            print(model.__name__)
            """
        )
        == "PydanticModel"
    )


def test_without_pydantic_the_extra_is_named() -> None:
    assert (
        run(
            """
            import sys
            sys.modules["pydantic"] = None  # as if it were not installed
            import bsonic
            from bsonic import *  # noqa: F403
            assert "PydanticModel" not in bsonic.__all__
            try:
                bsonic.PydanticModel
            except ImportError as error:
                print(error)
            """
        )
        == "bsonic.PydanticModel needs pydantic: uv add 'bsonic[pydantic]'"
    )


def test_pydantic_models_refuse_partial_reads_and_project_into_pydantic_classes() -> None:
    customers = bsonic.Client("mongodb://127.0.0.1:1/app").model(Customer)
    for method in (customers.find().only, customers.find().exclude):
        with pytest.raises(TypeError, match=r"a pydantic model's instances are whole .* with project\(\)"):
            method(Customer.name)  # type: ignore[arg-type]

    class Card(BaseModel):
        name: str
        nickname: str | None = None

    projected = customers.find().project(Card)
    assert projected._query._projection() == {"_id": 0, "name": 1, "nickname": 1}
    assert customers.find().read_only()._read() == 2  # read_only() reads pydantic models too
    with pytest.raises(TypeError, match="Customer is a model"):
        customers.find().project(Customer)


# ---- the id under another name -------------------------------------------------------------------


class Item(bsonic.PydanticModel, collection="items"):
    name: str
    sku: Annotated[str, bsonic.Id()]


class SpecialItem(Item):
    note: str = ""


class Member(bsonic.PydanticModel, collection="members"):
    internal_id: Annotated[ObjectId, bsonic.StoredName("_id")] = Field(default_factory=ObjectId)
    id: Annotated[str, bsonic.Unique()]  # the application's id: an ordinary field


def test_any_field_of_a_pydantic_model_may_be_the_id() -> None:
    assert list(Item.model_fields) == ["name", "sku"]  # pydantic's: no field id
    assert list(SpecialItem.model_fields) == ["name", "sku", "note"]
    assert "id" not in Item.model_json_schema()["properties"]
    assert list(schema_of(Item).fields) == ["sku", "name"]
    assert schema_of(SpecialItem).id is schema_of(SpecialItem).fields["sku"]
    item = Item(name="Lamp", sku="abc")
    assert item.to_document() == {"_id": "abc", "name": "Lamp"}
    assert item.model_dump() == {"name": "Lamp", "sku": "abc"}
    assert Item.from_document({"_id": "xyz", "name": "Desk"}) == Item(name="Desk", sku="xyz")
    assert (bsonic.attr(Item.sku) == "abc").to_filter() == {"_id": {"$eq": "abc"}}
    with pytest.raises(AttributeError, match=r"Item has no field id: its id is the field sku \(Item\.sku\)"):
        _ = Item.id
    with pytest.raises(AttributeError, match=r"Item has no field id: its id is the field sku"):
        _ = item.id
    with pytest.raises(pydantic.ValidationError, match="sku"):
        Item(name="Lamp")  # type: ignore[call-arg]


def test_the_field_id_of_a_pydantic_model_is_ordinary_next_to_an_id_of_another_name() -> None:
    assert list(schema_of(Member).fields) == ["internal_id", "id"]
    assert schema_of(Member).id is schema_of(Member).fields["internal_id"]
    assert schema_of(Member).fields["id"].stored == "id"
    member = Member(id="m-1")
    assert member.to_document() == {"_id": member.internal_id, "id": "m-1"}
    assert member.model_dump() == {"internal_id": member.internal_id, "id": "m-1"}
    assert (bsonic.attr(Member.id) == "m-1").to_filter() == {"id": {"$eq": "m-1"}}
    assert [(index.name, index.keys, index.unique) for index in model_indexes(Member)] == [("id_1", (("id", 1),), True)]


def test_a_pydantic_model_s_id_takes_no_index_of_its_own() -> None:
    with pytest.raises(
        TypeError, match=r"Bad\.sku: the id is unique and indexed already .*leave out bsonic\.Unique\(\)"
    ):

        class Bad(bsonic.PydanticModel, collection="bad"):
            sku: Annotated[str, bsonic.Id(), bsonic.Unique()]

    with pytest.raises(
        TypeError, match=r"Bad2\.id: the id is unique and indexed already .*leave out bsonic\.Indexed\(\)"
    ):

        class Bad2(bsonic.PydanticModel, collection="bad"):
            id: Annotated[str, bsonic.Indexed()]


def test_a_pydantic_model_whose_id_has_another_name_hides_the_id_of_an_abstract_base() -> None:
    class Named(bsonic.PydanticModel, abstract=True):
        name: str

    class Part(Named, collection="parts"):
        sku: Annotated[str, bsonic.Id()]

    assert list(Part.model_fields) == ["name", "sku"]
    with pytest.raises(AttributeError, match=r"Part has no field id: its id is the field sku"):
        _ = Part.id
    with pytest.raises(AttributeError, match=r"Part has no field id: its id is the field sku"):
        _ = Part(name="Bolt", sku="b-1").id
    with pytest.raises(TypeError, match=r"Bad\.made: the stored name _id is the id's, and bsonic sets created_at"):

        class Bad(bsonic.PydanticModel, collection="bad"):
            made: Annotated[datetime | None, bsonic.CreatedAt(), bsonic.StoredName("_id")] = None


def test_a_subclass_of_a_pydantic_model_keeps_its_id() -> None:
    with pytest.raises(TypeError, match=r"Moved: code and id are both declared the id; .*keeps the id of Customer"):

        class Moved(Customer):
            code: Annotated[str, bsonic.Id()]

    with pytest.raises(TypeError, match=r"Coded: sku and code are both declared the id"):

        class Coded(Item):
            code: Annotated[str, bsonic.StoredName("_id")]


async def test_pydantic_models_with_an_id_of_another_name_run_on_the_in_memory_mongodb() -> None:
    async with memory_client() as client:
        await client.ensure_indexes(Member)
        lamp = await Item.create(client, name="Lamp", sku="lamp")
        assert await Item.get(client, "lamp") == lamp
        await lamp.update(bsonic.attr(Item.name).set("Desk lamp"))
        assert (await client.model(Item).get_or_raise("lamp")).name == "Desk lamp"
        assert await Item.find(client).ids() == ["lamp"]
        member = await Member.create(client, id="m-1")
        with pytest.raises(bsonic.UniqueConstraintError, match=r"Member\.id is taken"):
            await Member.create(client, id="m-1")
        found = await Member.find(client, bsonic.attr(Member.id) == "m-1").one()
        assert found.internal_id == member.internal_id
        member.id = "m-2"
        await member.save()
        assert (await client.model(Member).get_or_raise(member.internal_id)).id == "m-2"
        await member.delete()
        assert await Member.get(client, member.internal_id) is None


class Evicted(bsonic.PydanticModel, collection="evicted"):
    name: str

    @bsonic.after_save
    @bsonic.after_update
    @bsonic.after_delete
    def evict(self) -> None:
        EVICTED.append(self.name)


EVICTED: list[str] = []


async def test_stacked_hook_decorators_run_one_method_for_each_event_of_a_pydantic_model() -> None:
    EVICTED.clear()
    async with memory_client() as client:
        plan = await Evicted.create(client, name="a")
        await plan.update(bsonic.attr(Evicted.name).set("b"))
        await plan.delete()
    assert EVICTED == ["a", "b", "b"]


# ---- datetimes stored as epoch milliseconds -------------------------------------------------------

MILLIS = bsonic.UseCodec(bsonic.EpochMillisCodec())


class Measurement(bsonic.PydanticModel, collection="measurements"):
    at: Annotated[datetime, MILLIS]
    created: Annotated[datetime | None, bsonic.CreatedAt(), MILLIS] = None
    updated: Annotated[datetime | None, bsonic.UpdatedAt(), MILLIS] = None


async def test_epoch_millis_store_a_pydantic_models_datetimes_as_milliseconds() -> None:
    at = datetime(2024, 5, 1, 12, 30, 15, 123000, tzinfo=timezone(timedelta(hours=2)))
    async with memory_client() as client:
        made = await Measurement.create(client, at=at)
        assert made.at == at
        assert made.at.tzinfo is UTC  # as stored: a read returns it in UTC
        stored = await client.model(Measurement).collection.find_one({"_id": made.id})
        assert stored is not None
        assert stored["at"] == 1714559415123
        assert isinstance(stored["created"], int)
        assert stored["created"] == stored["updated"]
        assert made.created is not None
        assert stored["created"] == int(made.created.timestamp() * 1000)
        read = await Measurement.get(client, made.id)
        assert read == made
        found = await Measurement.find(client, bsonic.attr(Measurement.at) >= at).count()
        assert found == 1
        made.at = datetime(2024, 5, 1, 0, 0, 0, 1, tzinfo=UTC)  # pydantic takes it; the write refuses it
        with pytest.raises(InvalidDocumentError, match="at: has microseconds that milliseconds cannot hold"):
            await made.save()


class Visit(bsonic.PydanticModel, collection="visits"):
    at: Annotated[datetime, MILLIS] = Field(default_factory=bsonic.EpochMillisCodec.now)
    updated: Annotated[datetime | None, bsonic.UpdatedAt(), MILLIS] = None


async def test_epoch_millis_now_is_a_default_a_pydantic_model_writes() -> None:
    async with memory_client() as client:
        for _ in range(50):  # pydantic does not know the codec: only the write would refuse microseconds
            visit = await Visit.create(client)
            assert visit.at.tzinfo is UTC
            visit.at = bsonic.EpochMillisCodec.now()
            await visit.save()
        since = bsonic.EpochMillisCodec.now() - timedelta(minutes=1)
        assert await Visit.find(client, bsonic.attr(Visit.at) >= since).count() == 50


def test_markers_of_automatic_datetimes_take_epoch_millis_only() -> None:
    with pytest.raises(TypeError, match=r"Bad\.stamp: bsonic\.UpdatedAt\(\) declares a datetime that bsonic sets"):

        class Bad(bsonic.PydanticModel, collection="bad"):
            stamp: Annotated[datetime | None, bsonic.UpdatedAt(), bsonic.UseCodec(bsonic.UUIDCodec(legacy="java"))] = (
                None
            )

    with pytest.raises(TypeError, match=r"Bad2\.stamp: bsonic\.CreatedAt\(\) marks a field of datetime \| None"):

        class Bad2(bsonic.PydanticModel, collection="bad"):
            stamp: Annotated[datetime, bsonic.CreatedAt(), MILLIS]

    with pytest.raises(
        TypeError, match=r"Bad3\.expires: bsonic\.TTL\(\) declares a TTL index, and MongoDB expires documents only by"
    ):

        class Bad3(bsonic.PydanticModel, collection="bad"):
            expires: Annotated[datetime, bsonic.TTL(), MILLIS]


# ---- discriminators inferred from Literal tags ----------------------------------------------------


class Checkout(bsonic.PydanticModel, collection="checkouts"):
    """``Order`` without ``discriminator=``: ``kind``, a Literal of one value in each member, tells them apart."""

    payment: Card | Invoice
    history: list[Card | Invoice] = Field(default_factory=list)
    refund: Card | Invoice | None = None


def test_a_union_of_models_with_literal_tags_infers_its_discriminator() -> None:
    explicit = schema_of(Order).fields
    inferred = schema_of(Checkout).fields
    assert inferred["payment"].type.form == explicit["payment"].type.form == "tagged"
    assert inferred["history"].type.name == explicit["history"].type.name
    checkout = Checkout(payment=Invoice(number=7), history=[Card(last4="4242"), Invoice(number=8)])
    document = checkout.to_document()
    assert document["payment"] == {"kind": "invoice", "number": 7}
    back = Checkout.from_document(document)
    assert back == checkout
    assert isinstance(back.history[0], Card)
    for model in (Order, Checkout):
        with pytest.raises(DocumentDecodeError, match=r"a discriminator value that Card \| Invoice does not declare"):
            model.from_document({**document, "payment": {"kind": "cheque"}})
    assert compile_filter(bsonic.attr(Checkout.payment) == Card(last4="1"), Checkout) == compile_filter(
        bsonic.attr(Order.payment) == Card(last4="1"), Order
    )


def test_a_union_of_models_with_several_tags_that_would_do_is_refused() -> None:
    class Ticket(BaseModel):
        kind: Literal["ticket"] = "ticket"
        version: Literal[1] = 1

    class Seal(BaseModel):
        kind: Literal["seal"] = "seal"
        version: Literal[2] = 2

    with pytest.raises(TypeError, match=r"the fields 'kind' and 'version' each tell .* Field\(discriminator=\.\.\.\)"):

        class Bad(bsonic.PydanticModel, collection="bad"):
            item: Ticket | Seal

    class Good(bsonic.PydanticModel, collection="good"):
        item: Ticket | Seal = Field(discriminator="version")

    assert Good(item=Seal()).to_document()["item"] == {"kind": "seal", "version": 2}


# ---- the stored key of the id is not an input key ---------------------------------------------------


class Plain(bsonic.PydanticModel, collection="plain_ids"):
    email: str


class Keyed(bsonic.PydanticModel, collection="keyed_ids"):
    sku: Annotated[str, bsonic.Id()]
    name: str = "x"


class Typed(bsonic.PydanticModel, collection="typed_ids"):
    id: Annotated[str, bsonic.Id()]
    name: str = "x"


class Validated(bsonic.PydanticModel, collection="validated_ids"):
    name: str

    @field_validator("name")
    @classmethod
    def lower(cls, value: str) -> str:
        return value.lower()


class Aliased(bsonic.PydanticModel, collection="aliased_ids"):
    id: Annotated[ObjectId, bsonic.Id()] = Field(default_factory=ObjectId, alias="_id")
    name: str = "x"


ID_NAMES = {Plain: "id", Keyed: "sku", Typed: "id", Validated: "id"}
DATA = {Plain: {"email": "a"}, Keyed: {"name": "n"}, Typed: {"name": "n"}, Validated: {"name": "N"}}


@pytest.mark.parametrize("model", [Plain, Keyed, Typed, Validated])
def test_the_stored_key_of_the_id_is_refused_as_input(model: Any) -> None:
    oid = ObjectId()
    data = {**DATA[model], "_id": str(oid)}
    with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
        model.model_validate(data)
    with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
        model.model_validate_json(json.dumps(data))
    with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
        model(**data)
    # The message names the id field to use instead.
    with pytest.raises(pydantic.ValidationError, match=f"`{ID_NAMES[model]}`"):
        model.model_validate(data)


def test_the_id_by_its_name_and_stored_documents_still_work() -> None:
    oid = ObjectId()
    assert Plain.model_validate({"id": str(oid), "email": "a"}).id == oid
    assert Plain.model_validate_json(json.dumps({"id": str(oid), "email": "a"})).id == oid
    assert Plain(id=oid, email="a").id == oid
    assert Keyed.model_validate({"sku": "s1"}).sku == "s1"
    assert Typed.model_validate({"id": "t1"}).id == "t1"
    assert Plain.from_document({"_id": oid, "email": "a"}).id == oid
    assert Validated.from_document({"_id": oid, "name": "N"}).name == "n"
    assert Validated.from_document({"_id": oid, "name": "N"}).id == oid
    # A model that declares `_id` as the alias of its id takes it.
    assert Aliased.model_validate({"_id": str(oid)}).id == oid


def test_a_nested_model_refuses_it_too() -> None:
    class Wrapper(BaseModel):
        user: Plain

    with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
        Wrapper.model_validate({"user": {"_id": str(ObjectId()), "email": "a"}})


def test_the_refusal_costs_no_pydantic_validator_to_exact_models() -> None:
    # The refusal is not a model validator of the class: reads of Plain stay exact.
    assert schema_of(Plain).pydantic is not None
    assert schema_of(Plain).pydantic.exact is True


class UserKeyed(bsonic.PydanticModel, collection="user_keyed_ids"):
    id: Annotated[ObjectId, bsonic.Id()] = Field(default_factory=ObjectId, alias="userId")
    name: str = "x"


def test_the_refusal_names_the_key_that_validation_reads_the_id_from() -> None:
    oid = ObjectId()
    with pytest.raises(pydantic.ValidationError, match="`userId`"):
        UserKeyed.model_validate({"_id": str(oid)})
    assert UserKeyed.model_validate({"userId": str(oid)}).id == oid


def test_a_mapping_that_is_not_a_dict_is_checked_too() -> None:
    from collections import OrderedDict
    from types import MappingProxyType

    oid = str(ObjectId())
    for data in (OrderedDict(email="a", _id=oid), MappingProxyType({"email": "a", "_id": oid})):
        with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
            Plain.model_validate(data)
    assert Plain.model_validate(OrderedDict(email="a", id=oid)).id == ObjectId(oid)
    assert Plain.model_validate(MappingProxyType({"email": "a"})).email == "a"


# ---- the fields bsonic sets are not input ------------------------------------------------------------


class Stamped(bsonic.PydanticModel, collection="stamped_inputs", validate_reads=True):
    name: str
    created: Annotated[datetime | None, bsonic.CreatedAt()] = Field(default=None, alias="createdAt")
    updated: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    @pydantic.model_validator(mode="after")
    def named(self) -> Stamped:  # a model validator: writes revalidate the instance's values
        if not self.name:
            raise ValueError("a name")
        return self


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("createdAt", "2024-01-01T00:00:00Z"),
        ("created", "2024-01-01T00:00:00Z"),  # its name too, whichever the model takes
        ("updated", "2024-01-01T00:00:00Z"),
        ("version", "v1"),
    ],
)
def test_the_fields_bsonic_sets_are_refused_as_input(key: str, value: str) -> None:
    # A request body validated into the model cannot set what bsonic sets on writes.
    message = rf"`{key}` is not input: bsonic sets Stamped\.\w+ when it writes the document"
    with pytest.raises(pydantic.ValidationError, match=message):
        Stamped.model_validate({"name": "a", key: value})
    with pytest.raises(pydantic.ValidationError, match=message):
        Stamped.model_validate_json(json.dumps({"name": "a", key: value}))
    with pytest.raises(pydantic.ValidationError, match=message):
        Stamped(name="a", **{key: value})  # pyright: ignore[reportArgumentType]

    class Body(BaseModel):
        item: Stamped

    with pytest.raises(pydantic.ValidationError, match=message):
        Body.model_validate({"item": {"name": "a", key: value}})


def test_none_is_taken_and_code_assigns_the_fields_bsonic_sets() -> None:
    assert Stamped.model_validate({"name": "a", "createdAt": None, "version": None}).created is None
    at = datetime(2024, 1, 1, tzinfo=UTC)
    stamped = Stamped(name="a")
    stamped.created = at  # an import or a migration, in code (assignments are validated)
    stamped.version = "v1"
    assert (stamped.created, stamped.version) == (at, "v1")


def test_a_nested_model_under_a_field_of_one_of_its_names_is_checked_too() -> None:
    class Body(BaseModel):
        name: Stamped  # the name of one of Stamped's own fields

    with pytest.raises(pydantic.ValidationError, match=r"`created` is not input"):
        Body.model_validate({"name": {"name": "a", "created": "2024-01-01T00:00:00Z"}})
    with pytest.raises(pydantic.ValidationError, match=r"from_document\(\)"):
        Body.model_validate({"name": {"name": "a", "_id": str(ObjectId())}})


class PathStamped(bsonic.PydanticModel, collection="path_stamped_inputs"):
    name: str
    created: Annotated[datetime | None, bsonic.CreatedAt()] = Field(
        default=None, validation_alias=pydantic.AliasPath("meta", "created")
    )
    version: Annotated[str | None, bsonic.Version()] = Field(
        default=None, validation_alias=pydantic.AliasChoices("ver", pydantic.AliasPath("m", 0))
    )


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"name": "a", "meta": {"created": "1999-01-01T00:00:00Z"}}, "meta.created"),
        ({"name": "a", "m": ["v1"]}, "m.0"),
        ({"name": "a", "ver": "v1"}, "ver"),
    ],
)
def test_the_fields_bsonic_sets_are_refused_under_a_path_alias(data: dict[str, Any], key: str) -> None:
    # An AliasPath (bare or among AliasChoices) reads the field from inside the input: it is not input there either.
    message = rf"`{key}` is not input: bsonic sets PathStamped\.\w+ when it writes the document"
    with pytest.raises(pydantic.ValidationError, match=message):
        PathStamped.model_validate(data)
    with pytest.raises(pydantic.ValidationError, match=message):
        PathStamped.model_validate_json(json.dumps(data))
    # The path holding None, another value beside it, or no value is taken.
    assert PathStamped.model_validate({"name": "a", "meta": {"created": None, "other": 1}}).created is None
    assert PathStamped.model_validate({"name": "a", "meta": "x", "m": []}).version is None


def test_a_path_alias_and_a_plain_alias_of_the_same_text_are_both_refused() -> None:
    class Both(bsonic.PydanticModel, collection="both_alias_inputs"):
        name: str
        created: Annotated[datetime | None, bsonic.CreatedAt()] = Field(
            default=None, validation_alias=pydantic.AliasChoices("meta.created", pydantic.AliasPath("meta", "created"))
        )

    for data in ({"name": "a", "meta.created": "1999-01-01T00:00:00Z"}, {"name": "a", "meta": {"created": "1999"}}):
        with pytest.raises(pydantic.ValidationError, match=r"`meta\.created` is not input"):
            Both.model_validate(data)


def test_the_check_of_the_fields_bsonic_sets_never_reads_a_missing_key() -> None:
    # A mapping's missing key is never read through __missing__, which would add it (a defaultdict)
    # or give a value that is not None (a Counter's 0), and refuse what holds none of them.
    class Zeros(dict[str, Any]):  # as a Counter reads a missing key
        def __missing__(self, key: str) -> int:
            return 0

    for mapping in (collections.defaultdict(list, name="a"), Zeros(name="a")):
        assert Stamped.model_validate(mapping).name == "a"
        assert PathStamped.model_validate(mapping).name == "a"
        assert dict(mapping) == {"name": "a"}


def test_the_fields_bsonic_sets_are_refused_from_attributes() -> None:
    # from_attributes reads an object's attributes (another model, a dataclass, an ORM row): a request
    # body validated into a plain model with extra="allow", then into the bsonic model, is still input.
    class Body(BaseModel):
        model_config = pydantic.ConfigDict(extra="allow")
        name: str

    @dataclasses.dataclass
    class Row:
        name: str
        version: str | None = None

    body = Body.model_validate_json('{"name": "a", "createdAt": "1999-01-01T00:00:00Z"}')
    with pytest.raises(pydantic.ValidationError, match=r"`createdAt` is not input: bsonic sets Stamped\.created"):
        Stamped.model_validate(body, from_attributes=True)
    with pytest.raises(pydantic.ValidationError, match=r"`version` is not input: bsonic sets Stamped\.version"):
        Stamped.model_validate(Row("a", "v1"), from_attributes=True)
    body = Body.model_validate_json('{"name": "a", "meta": {"created": "1999-01-01T00:00:00Z"}}')
    with pytest.raises(pydantic.ValidationError, match=r"`meta\.created` is not input"):
        PathStamped.model_validate(body, from_attributes=True)

    class Envelope(BaseModel):
        item: Stamped

    @dataclasses.dataclass
    class Outer:
        item: Row

    with pytest.raises(pydantic.ValidationError, match=r"`version` is not input"):
        Envelope.model_validate(Outer(Row("a", "v1")), from_attributes=True)
    # What holds none of them, or None in them, is taken; and so is an instance of the model, which is code.
    assert Stamped.model_validate(Row("a"), from_attributes=True).name == "a"
    assert Stamped.model_validate(Body(name="b"), from_attributes=True).name == "b"
    assert Envelope.model_validate(Outer(Row("c")), from_attributes=True).item.name == "c"
    stamped = Stamped(name="d")
    stamped.version = "v1"
    assert Stamped.model_validate(stamped).version == "v1"
    assert Stamped.model_validate(stamped, from_attributes=True).version == "v1"


async def test_assigning_an_undeclared_attribute_of_a_written_instance_works() -> None:
    class Noted(bsonic.PydanticModel, collection="noted_inputs"):
        model_config = pydantic.ConfigDict(extra="allow")
        name: str
        created: Annotated[datetime | None, bsonic.CreatedAt()] = None

    async with memory_client() as client:
        noted = await Noted.create(client, name="a")
        assert noted.created is not None
        noted.note = "x"  # pydantic validates the instance's whole state, created included
        assert noted.note == "x"  # pyrefly: ignore[missing-attribute]
        noted.name = "b"
        assert noted.name == "b"


async def test_reads_refills_and_revalidation_take_the_fields_bsonic_set() -> None:
    async with memory_client() as client:
        stamped = await Stamped.create(client, name="a")
        assert stamped.created is not None
        read = await Stamped.get(client, stamped.id)  # validated as read (validate_reads=True)
        assert read is not None
        assert read.created == stamped.created
        await read.update(bsonic.attr(Stamped.name).set("b"))  # refilled from the returned document
        await read.refresh()
        read.name = "c"
        await read.save()
        assert (await Stamped.get(client, stamped.id)).name == "c"  # pyright: ignore[reportOptionalMemberAccess]


# ---- every way input reaches a model refuses what is not input --------------------------------------


class Tracked(bsonic.PydanticModel, collection="tracked_inputs"):
    name: str
    created: Annotated[datetime | None, bsonic.CreatedAt()] = None


class TrackedCard(Tracked, entity="card"):  # a polymorphic subclass
    last4: str = "0000"


class TrackedShape(bsonic.PydanticModel, abstract=True):
    name: str
    version: Annotated[str | None, bsonic.Version()] = None


class TrackedLive(TrackedShape, collection="tracked_live"):  # a model of an abstract base
    pass


def _input_paths(model: Any) -> dict[str, Callable[[dict[str, Any]], object]]:
    """Each way that input (a request body, a form, JSON) is validated into ``model``: data -> result."""
    holder: Any = pydantic.create_model(
        "Holder",
        one=(model | None, None),
        maybe=(model | None, None),
        many=(list[model], []),
        named=(dict[str, model], {}),
        pair=(tuple[model, ...], ()),
    )
    valid = {"name": "a"}
    return {
        "constructor": lambda data: model(**data),
        "model_validate": lambda data: model.model_validate(data),
        "model_validate_json": lambda data: model.model_validate_json(json.dumps(data)),
        "model_validate_strings": lambda data: model.model_validate_strings(data),
        "TypeAdapter": lambda data: pydantic.TypeAdapter(model).validate_python(data),
        # FastAPI validates a request body with a TypeAdapter of the annotated parameter.
        "TypeAdapter body": lambda data: pydantic.TypeAdapter(
            Annotated[model, Field(description="the body")]
        ).validate_json(json.dumps(data)),
        "TypeAdapter list": lambda data: pydantic.TypeAdapter(list[model]).validate_python([valid, data]),
        "nested": lambda data: holder.model_validate({"one": data}),
        "nested optional": lambda data: holder.model_validate({"maybe": data}),
        "nested list": lambda data: holder.model_validate({"many": [valid, data]}),
        "nested dict": lambda data: holder.model_validate({"named": {"key": data}}),
        "nested tuple": lambda data: holder.model_validate({"pair": [valid, data]}),
        "nested JSON": lambda data: holder.model_validate_json(json.dumps({"many": [data]})),
        "nested constructor": lambda data: holder(named={"key": data}),
    }


_AT = "2024-01-01T00:00:00Z"
_STORED_ID = r"the key '_id' is the stored name of the id, not an input key: use `id`.*{}\.from_document\(\)"
_NOT_INPUT = [
    (Stamped, "_id", str(ObjectId()), _STORED_ID.format("Stamped")),
    (Stamped, "createdAt", _AT, r"`createdAt` is not input: bsonic sets Stamped\.created when it writes"),
    (Stamped, "version", "v1", r"`version` is not input: bsonic sets Stamped\.version when it writes"),
    (Tracked, "_id", str(ObjectId()), _STORED_ID.format("Tracked")),
    (Tracked, "created", _AT, r"`created` is not input: bsonic sets Tracked\.created when it writes"),
    (TrackedCard, "_id", str(ObjectId()), _STORED_ID.format("TrackedCard")),
    (TrackedCard, "created", _AT, r"`created` is not input: bsonic sets TrackedCard\.created when it writes"),
    (TrackedLive, "_id", str(ObjectId()), _STORED_ID.format("TrackedLive")),
    (TrackedLive, "version", "v1", r"`version` is not input: bsonic sets TrackedLive\.version when it writes"),
]


@pytest.mark.parametrize("path", list(_input_paths(Tracked)))
@pytest.mark.parametrize(
    ("model", "key", "value", "message"),
    _NOT_INPUT,
    ids=[f"{model.__name__}-{key}" for model, key, _, _ in _NOT_INPUT],
)
def test_every_way_input_reaches_a_model_refuses_what_is_not_input(
    path: str, model: Any, key: str, value: str, message: str
) -> None:
    validate = _input_paths(model)[path]
    validate({"name": "a"})  # the same path takes input without the key
    with pytest.raises(pydantic.ValidationError, match=message):
        validate({"name": "a", key: value})


def test_reads_validate_with_a_validator_that_leaves_the_input_check_out() -> None:
    # Reads (validate_reads=True, or a model with validators) build instances of what bsonic stored,
    # the fields it sets included: their validator has every validator of the model but bsonic's
    # check of input keys, which would cost each document a Python call (#244).
    from bsonic._pydantic import _SEPARATE_READ_VALIDATORS, _trusted_validator

    validate = _trusted_validator(Stamped)
    read = validate({"name": "a", "createdAt": datetime(2024, 1, 1, tzinfo=UTC), "version": "v1"})
    assert (read.created, read.version) == (datetime(2024, 1, 1, tzinfo=UTC), "v1")
    with pytest.raises(pydantic.ValidationError, match="a name"):
        validate({"name": ""})  # the model's own validators run
    assert "_refuse_stored_input" in repr(Stamped.__pydantic_validator__)
    if not _SEPARATE_READ_VALIDATORS:
        pytest.skip("before pydantic 2.13, reads reuse the class's validator, whose check returns at once")
    assert "_refuse_stored_input" not in repr(validate.func.__self__)  # pyright: ignore[reportAttributeAccessIssue]


def test_validated_reads_keep_the_defaults_of_a_model_as_they_are() -> None:
    from collections import OrderedDict

    from bsonic._pydantic import _trusted_validator

    class Ordered(bsonic.PydanticModel, collection="ordered_defaults", validate_reads=True):
        name: str
        ranks: dict[str, int] = OrderedDict(a=1)  # noqa: RUF012 - pydantic copies it

    read = _trusted_validator(Ordered)({"name": "a"})  # a document without the field
    assert type(read.ranks) is OrderedDict
    assert read.ranks == Ordered(name="a").ranks


async def test_validated_reads_of_a_model_and_its_subclasses_take_the_fields_bsonic_set() -> None:
    class Audited(bsonic.PydanticModel, collection="audited_reads", validate_reads=True):
        name: str
        created: Annotated[datetime | None, bsonic.CreatedAt()] = None

    class AuditedCard(Audited, entity="card"):
        last4: str = "0000"

    async with memory_client() as client:
        plain = await Audited.create(client, name="a")
        card = await AuditedCard.create(client, name="b")
        read = sorted(await Audited.find(client).all(), key=lambda instance: instance.name)
        assert [type(instance) for instance in read] == [Audited, AuditedCard]
        assert [instance.created for instance in read] == [plain.created, card.created]
        assert read == [plain, card]


async def test_pydantic_plugins_see_the_reads_of_the_models_whose_validators_they_wrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic.plugin import _loader

    seen: list[object] = []

    class Handler:
        def on_enter(self, input: object, **kwargs: object) -> None:
            seen.append(input)

    class Plugin:
        def new_schema_validator(self, *args: object, **kwargs: object) -> tuple[Handler, None, None]:
            return Handler(), None, None

    monkeypatch.setattr(_loader, "_plugins", {"watching": Plugin()})

    class Watched(bsonic.PydanticModel, collection="watched_reads", validate_reads=True):
        name: str
        created: Annotated[datetime | None, bsonic.CreatedAt()] = None

    monkeypatch.undo()
    async with memory_client() as client:
        made = await Watched.create(client, name="a")
        seen.clear()
        assert await Watched.get(client, made.id) == made
    assert [entry["name"] for entry in seen] == ["a"]  # pyright: ignore[reportIndexIssue]


def test_a_subclass_cannot_name_a_collection_and_an_abstract_base_gives_two_collections_one_shape() -> None:
    class Account(bsonic.PydanticModel, collection="accounts_shape"):
        name: str

    with pytest.raises(TypeError, match=r"abstract base .*abstract=True"):

        class Archived(Account, collection="accounts_archive"):
            pass

    class Shape(bsonic.PydanticModel, abstract=True):
        name: Annotated[str, bsonic.Unique()]

    class Live(Shape, collection="shape_live"):
        pass

    class Old(Shape, collection="shape_old"):
        pass

    for model, collection in ((Live, "shape_live"), (Old, "shape_old")):
        assert model.__bsonic_options__.collection == collection  # pyright: ignore[reportAttributeAccessIssue]
        assert [index.name for index in model_indexes(model)] == ["name_1"]
    assert not isinstance(Old(name="x"), Live)


# ---- binary data with a subtype ---------------------------------------------------------------------


class Blob(bsonic.PydanticModel, collection="pydantic_blobs"):
    data: bsonic.Binary
    digest: Annotated[bsonic.Binary | None, bsonic.BinaryOptions(subtype=5, min_length=16, max_length=16)] = None
    kinds: Annotated[bsonic.Binary, bsonic.BinaryOptions(subtype=(0, 128))] = bsonic.Binary(b"", 0)


async def test_a_pydantic_models_binary_fields_keep_their_subtypes() -> None:
    value = bsonic.Binary(b"abc", 0x81)
    async with memory_client() as client:
        made = await Blob.create(client, data=value, digest=bsonic.Binary(b"\x01" * 16, 5))
        stored = await client.model(Blob).collection.find_one({"_id": made.id})
        assert stored is not None
        assert stored["data"] == value
        read = await Blob.get(client, made.id)
        assert read == made
        assert read is not None
        assert type(read.data) is bsonic.Binary
        found = await Blob.find(client, Blob.data == value).all()
        assert [blob.id for blob in found] == [made.id]
        assert await Blob.find(client, Blob.data == bsonic.Binary(b"abc", 0)).all() == []


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"data": b"abc"}, "data"),
        ({"data": bsonic.Binary(b""), "digest": bsonic.Binary(b"\x00" * 16, 4)}, "must have the binary subtype 5"),
        ({"data": bsonic.Binary(b""), "digest": bsonic.Binary(b"\x00" * 15, 5)}, "length of at least 16"),
        ({"data": bsonic.Binary(b""), "digest": bsonic.Binary(b"\x00" * 17, 5)}, "length of at most 16"),
        ({"data": bsonic.Binary(b""), "kinds": bsonic.Binary(b"", 5)}, "subtype 0 or 128, got subtype 5"),
    ],
)
def test_a_pydantic_models_binary_options_are_validated(values: dict[str, Any], message: str) -> None:
    with pytest.raises(pydantic.ValidationError, match=message):
        Blob(**values)


type _MaybeInt = int | None


def test_a_plain_field_whose_default_is_none_must_allow_none() -> None:
    # The class was accepted, and a write failed with InvalidDocumentError (expected int, got NoneType).
    with pytest.raises(
        TypeError, match=r"Late\.n: the default is None, but the field does not allow None: declare it int \| None"
    ):

        class Late(bsonic.PydanticModel, collection="pydantic_none_default"):
            n: int = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late2\.tags: the default is None, .*declare it list\[str\] \| None"):

        class Late2(bsonic.PydanticModel, collection="pydantic_none_default"):
            tags: list[str] = Field(default=None)  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late3\.due: the default is None, .*declare it datetime \| None"):

        class Late3(bsonic.PydanticModel, collection="pydantic_none_default"):
            due: Annotated[datetime, Field(description="when")] = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late4\.n: the default is None, .*declare it int \| None"):

        class Late4(bsonic.PydanticModel, collection="pydantic_none_default"):
            n: int = Field(None, validate_default=False)  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Late5\.due: the default is None, .*declare it AwareDatetime \| None"):

        class Late5(bsonic.PydanticModel, collection="pydantic_none_default"):
            due: Annotated[AwareDatetime, Field(description="when")] = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Base\.due: the default is None, .*declare it datetime \| None"):

        class Base(bsonic.PydanticModel, abstract=True):
            due: datetime = None  # type: ignore[assignment]

    # The id keeps its own check, whose advice holds: an id cannot be None.
    with pytest.raises(TypeError, match=r"Keyed\.id: .*cannot be None") as caught:

        class Keyed(bsonic.PydanticModel, collection="pydantic_none_default"):
            id: str | None = None

    assert "declare it" not in str(caught.value)
    with pytest.raises(TypeError, match=r"Keyed2\.id: the id cannot be None, so it cannot default to None: leave it"):

        class Keyed2(bsonic.PydanticModel, collection="pydantic_none_default"):
            id: str = None  # type: ignore[assignment]

    class Embedded(BaseModel):
        street: str = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"Embedded\.street: the default is None, .*declare it str \| None"):

        class Holder(bsonic.PydanticModel, collection="pydantic_none_default"):
            address: Embedded | None = None


def test_the_refusal_of_a_default_of_none_shows_the_type_a_subclass_declares() -> None:
    class Dated(bsonic.PydanticModel, collection="pydantic_none_default"):
        x: datetime | None = None

    with pytest.raises(TypeError, match=r"Counted\.x: the default is None, .*declare it int \| None"):

        class Counted(Dated, entity="counted"):
            x: int = None  # type: ignore[assignment]

    class Plain(bsonic.PydanticModel, collection="pydantic_none_default"):
        x: datetime | None = None

    with pytest.raises(TypeError, match=r"Aware\.x: the default is None, .*declare it AwareDatetime \| None"):

        class Aware(Plain, entity="aware"):
            x: AwareDatetime = None  # type: ignore[assignment]


def test_the_refusal_of_a_default_of_none_shows_datetime_in_a_class_completed_later() -> None:
    # The class names a class defined after it: bsonic makes its datetimes aware twice, when it is
    # created and when it is complete, and the second time kept no record of the first.
    class Early(bsonic.PydanticModel, collection="pydantic_none_default"):
        x: datetime = None  # type: ignore[assignment]
        child: Later | None = None

    class Later(BaseModel):
        n: int = 0

    Early.model_rebuild()
    with pytest.raises(TypeError, match=r"Early\.x: the default is None, .*declare it datetime \| None"):
        schema_of(Early)


def test_the_refusal_shows_datetime_in_a_subclass_completed_later_that_declares_it_again() -> None:
    class Dated(bsonic.PydanticModel, collection="pydantic_none_default"):
        x: datetime

    class Again(Dated, entity="again"):
        x: datetime = None  # type: ignore[assignment]  # the record its base has
        child: Afterwards | None = None

    class Afterwards(BaseModel):
        n: int = 0

    Again.model_rebuild()
    with pytest.raises(TypeError, match=r"Again\.x: the default is None, .*declare it datetime \| None"):
        schema_of(Again)


def test_an_id_whose_default_of_none_pydantic_validates_is_left_to_its_validators() -> None:
    import uuid

    class Keyed(bsonic.PydanticModel, collection="pydantic_none_default"):
        id: str = Field(None, validate_default=True)  # type: ignore[assignment]

        @field_validator("id", mode="before")
        @classmethod
        def _new(cls, value: object) -> object:
            return str(uuid.uuid4()) if value is None else value

    assert len(Keyed().id) == 36


def test_the_refusal_of_a_default_of_none_shows_a_declared_aware_datetime() -> None:
    class At(BaseModel):  # embedded: bsonic leaves its annotations as they are
        at: AwareDatetime = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match=r"At\.at: the default is None, .*declare it AwareDatetime \| None"):

        class Holder(bsonic.PydanticModel, collection="pydantic_none_default"):
            when: At | None = None


def test_a_plain_field_that_allows_none_may_default_to_none() -> None:
    import typing

    class Fine(bsonic.PydanticModel, collection="pydantic_none_default"):
        a: int | None = None
        b: typing.Optional[int] = None  # noqa: UP045
        c: typing.Union[int, str, None] = None  # noqa: UP007
        d: _MaybeInt = None
        e: Annotated[int | None, Field(ge=0)] = None
        f: Any = None
        g: Literal["x"] | None = None
        h: list[int] | None = Field(default=None)

    document = Fine().to_document()
    assert all(document[key] is None for key in "abcdefgh")


def test_a_default_of_none_that_pydantic_validates_is_left_to_the_validators() -> None:
    # validate_default=True runs the default through the field's validators: one may turn None into a value.
    class Counted(bsonic.PydanticModel, collection="pydantic_none_default"):
        n: int = Field(None, validate_default=True)  # type: ignore[assignment]

        @field_validator("n", mode="before")
        @classmethod
        def _zero(cls, value: object) -> object:
            return 0 if value is None else value

    assert Counted().n == 0
    assert Counted().to_document()["n"] == 0

    class Configured(bsonic.PydanticModel, collection="pydantic_none_default"):
        model_config = ConfigDict(validate_default=True)
        n: int = None  # type: ignore[assignment]

    # Without a validator that takes None, pydantic refuses the instance, not the class.
    with pytest.raises(pydantic.ValidationError):
        Configured()


type _Tree = int | list[_Tree] | None
type _Even = int | list[_Odd]
type _Odd = str | list[_Even]
type _Json = dict[str, _Json] | list[_Json] | str | int | float | bool | None


def test_a_recursive_type_alias_is_stored_as_pydantic_dumps_it() -> None:
    # The class raised RecursionError: resolve_type expanded the alias for ever (#431).
    class Grove(bsonic.PydanticModel, collection="pydantic_recursive_aliases"):
        tree: _Tree = None
        forest: list[_Tree] = Field(default_factory=list)
        even: _Even = 0
        data: Annotated[_Json, Field(description="any JSON")] = None
        by_name: dict[str, _Tree] | None = None

    grove = Grove(
        tree=[1, [2, None]], forest=[3, [4]], even=["a", [1]], data={"a": [1, {"b": None}]}, by_name={"k": [5]}
    )
    document = grove.to_document()
    assert {key: value for key, value in document.items() if key != "_id"} == {
        "tree": [1, [2, None]],
        "forest": [3, [4]],
        "even": ["a", [1]],
        "data": {"a": [1, {"b": None}]},
        "by_name": {"k": [5]},
    }
    assert Grove.from_document(document) == grove
    assert Grove.from_document({"_id": grove.id}) == Grove(id=grove.id)
    with pytest.raises(pydantic.ValidationError):
        Grove(tree=[1, ["two"]])  # type: ignore[list-item]
    fields = {name: field.type.name for name, field in bsonic.schema_of(Grove).fields.items()}
    assert (fields["tree"], fields["forest"], fields["even"], fields["data"]) == (
        "_Tree | None",
        "list[_Tree | None]",
        "_Even",
        "_Json | None",
    )


async def test_a_field_of_pydantic_json_value_is_stored_as_bsonic_json_value_is() -> None:
    # The class was refused: pydantic's JsonValue tells its members apart with a Discriminator of its
    # own, which was taken for the discriminator= of a union of documents (#521).
    class Event(bsonic.PydanticModel, collection="pydantic_json_values"):
        data: pydantic.JsonValue = None
        items: list[pydantic.JsonValue] = Field(default_factory=list)
        by_name: dict[str, pydantic.JsonValue] | None = None

    class Same(bsonic.PydanticModel, collection="pydantic_json_values"):
        data: bsonic.JsonValue = None
        items: list[bsonic.JsonValue] = Field(default_factory=list)
        by_name: dict[str, bsonic.JsonValue] | None = None

    def types(model: type[bsonic.PydanticModel]) -> dict[str, str]:
        return {name: field.type.name for name, field in bsonic.schema_of(model).fields.items() if name != "id"}

    assert types(Event) == types(Same)
    event = Event(data={"a": [1, 2.5, None, True, "x"]}, items=[None, {"b": []}], by_name={"k": "v"})
    async with memory_client() as client:
        await event.save(client)
        stored = await client.collection("pydantic_json_values").find_one({"_id": event.id})
        assert stored == {
            "_id": event.id,
            "data": {"a": [1, 2.5, None, True, "x"]},
            "items": [None, {"b": []}],
            "by_name": {"k": "v"},
        }
        assert await client.model(Event).get(event.id) == event
        empty = await Event.create(client)
        assert await client.model(Event).get(empty.id) == Event(id=empty.id)
    with pytest.raises(pydantic.ValidationError):
        Event(data={"a": {1, 2}})  # type: ignore[dict-item]  # pydantic's validation still applies


async def test_a_native_field_of_pydantic_json_value_is_stored_as_bsonic_json_value_is() -> None:
    # pydantic makes JsonValue a typing_extensions.TypeAliasType, a class of its own before 3.15 (#521).
    class Note(bsonic.Model, collection="native_json_values"):
        data: bsonic.Attr[pydantic.JsonValue] = bsonic.field(default=None)
        items: bsonic.Attr[list[pydantic.JsonValue]] = bsonic.field(default_factory=list)

    class Same(bsonic.Model, collection="native_json_values"):
        data: bsonic.Attr[bsonic.JsonValue] = bsonic.field(default=None)
        items: bsonic.Attr[list[bsonic.JsonValue]] = bsonic.field(default_factory=list)

    def types(model: type[bsonic.Model]) -> dict[str, str]:
        return {name: field.type.name for name, field in bsonic.schema_of(model).fields.items() if name != "id"}

    assert types(Note) == types(Same) == {"data": "Any", "items": "list[Any]"}
    async with memory_client() as client:
        note = await Note.create(client, data={"a": [1, None, "x"]}, items=[None, {"b": 2.5}])
        stored = await client.collection("native_json_values").find_one({"_id": note.id})
        assert stored == {"_id": note.id, "data": {"a": [1, None, "x"]}, "items": [None, {"b": 2.5}]}
        assert await client.model(Note).get(note.id) == note
