"""Models and embedded documents: class rules, construction, assignment, paths and copies."""

from __future__ import annotations

import copy
import pickle
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

import bsonic
from bsonic import Attr, FieldNotLoadedError, ObjectId, ValidationError, field
from bsonic.expressions import Path


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1, max_length=20)
    age: Attr[int | None] = field(default=None, ge=0, lt=200)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    scores: Attr[dict[str, int]] = field(default={})
    password: Attr[str] = field(default="", secret=True)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    limit: ClassVar[int] = 10


class Country(bsonic.Model, collection="countries"):
    id: Attr[str] = bsonic.id_field(min_length=2, max_length=2)
    name: Attr[str]


class Named(bsonic.Model, abstract=True):
    name: Attr[str]
    nickname: Attr[str | None] = field(default=None, stored_name="nick")


class Pet(Named, collection="pets"):
    legs: Attr[int] = field(default=4)


class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[datetime]
    ends: Attr[datetime]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


def make_user(**changes: Any) -> User:
    values: dict[str, Any] = {"email": "Ada@Example.com", "name": "Ada", "age": 36, "tags": ["math"]}
    values.update(changes)
    return User(**values)


# ---- construction ----------------------------------------------------------------------------


def test_the_constructor_validates_and_fills_defaults() -> None:
    user = make_user()
    assert user.email == "ada@example.com"  # the validator normalizes
    assert user.name == "Ada"
    assert user.age == 36
    assert user.address is None
    assert user.tags == ["math"]
    assert user.scores == {}
    assert isinstance(user.id, ObjectId)
    assert make_user().id != user.id


def test_mutable_defaults_are_copied_for_each_instance() -> None:
    first, second = make_user(), make_user()
    first.scores["chess"] = 1
    first.tags.append("chess")
    assert second.scores == {}
    assert second.tags == ["math"]
    assert User(email="a@b.c", name="A").tags is not User(email="a@b.c", name="A").tags


def test_the_constructor_reports_every_problem() -> None:
    with pytest.raises(ValidationError) as caught:
        User(name="", age=-1, tags=["a", 2])  # type: ignore[call-arg]
    error = caught.value
    assert [(problem.path, problem.message) for problem in error.errors] == [
        ("email", "is required"),
        ("name", "must have a length of at least 1"),
        ("age", "must be >= 0"),
        ("tags[1]", "expected str, got int"),
    ]
    assert str(error).startswith("User is invalid: email: is required; name: must have a length")


def test_the_constructor_refuses_unknown_and_automatic_fields() -> None:
    with pytest.raises(TypeError, match="unexpected keyword argument 'mail'"):
        User(email="a@b.c", name="A", mail="x")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match=r"User.version is set when the document is written"):
        User(email="a@b.c", name="A", version="v")  # type: ignore[call-arg]


def test_a_natural_key_is_required_and_validated() -> None:
    assert Country(id="SE", name="Sweden").id == "SE"
    with pytest.raises(ValidationError, match="id: is required"):
        Country(name="Sweden")  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="id: must have a length of at most 2"):
        Country(id="SWE", name="Sweden")


def test_abstract_classes_have_no_instances() -> None:
    with pytest.raises(TypeError, match="Named is abstract"):
        Named(name="x")


def test_model_validators_run_on_construction_and_validate() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    booking = Booking(starts=start, ends=start.replace(hour=1))
    with pytest.raises(ValidationError, match="__model__: ends must be after starts") as caught:
        Booking(starts=start, ends=start)
    assert caught.value.errors[0].path == "__model__"
    booking.ends = start  # assignment checks the field only
    with pytest.raises(ValidationError, match="ends must be after starts"):
        booking.validate()


# ---- assignment and reads ----------------------------------------------------------------------


def test_assignment_validates_and_normalizes() -> None:
    user = make_user()
    user.email = "GRACE@example.com"
    assert user.email == "grace@example.com"
    with pytest.raises(ValidationError, match="age: expected int, got str") as caught:
        user.age = "37"  # type: ignore[assignment]
    assert caught.value.errors[0].value == "37"
    assert user.age == 36
    user.age = None
    assert user.age is None


def test_fields_cannot_be_deleted_and_internals_are_refused() -> None:
    user = make_user()
    with pytest.raises(AttributeError, match="fields cannot be deleted"):
        del user.age
    with pytest.raises(AttributeError):
        user.other = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match="is bsonic's"):
        user._bsonic_raw = b""  # type: ignore[attr-defined]


def test_automatic_fields_raise_until_written() -> None:
    user = make_user()
    with pytest.raises(FieldNotLoadedError, match=r"User\.created_at is set when the document is written"):
        _ = user.created_at
    assert isinstance(FieldNotLoadedError("x"), AttributeError)
    assert not hasattr(user, "version")
    with pytest.raises(AttributeError, match="has no attribute 'missing'"):
        _ = user.missing  # type: ignore[attr-defined]


# ---- class paths -----------------------------------------------------------------------------


def test_class_attributes_are_typed_paths() -> None:
    assert isinstance(User.age, Path)
    assert (repr(User.age), str(User.age)) == ("User.age", "age")
    assert str(User.id) == "_id"
    assert repr(User.email) == "User.email"
    assert str(Pet.nickname) == "nick"
    assert repr(Pet.name) == "Pet.name"
    assert repr(Named.name) == "Named.name"
    assert User.limit == 10
    assert make_user().age == 36  # instances hold values


def test_a_subclass_gets_paths_of_its_own() -> None:
    class Admin(User):
        level: Attr[int] = field(default=1)

    assert repr(Admin.level) == "Admin.level"
    assert repr(Admin.email) == "Admin.email"
    assert repr(User.email) == "User.email"
    assert type(Admin) is not type(User)
    assert issubclass(type(Admin), type(User))
    admin = Admin(email="a@b.c", name="A")
    assert admin.level == 1
    assert isinstance(admin, User)


# ---- repr, equality and dicts ----------------------------------------------------------------


def test_repr_leaves_out_secrets_and_unset_fields() -> None:
    user = make_user(password="hunter2", address=Address(street="Main 1"))
    text = repr(user)
    assert text.startswith(f"User(id={user.id!r}, email='ada@example.com', name='Ada', age=36, ")
    assert "address=Address(street='Main 1', city='Oslo')" in text
    assert "hunter2" not in text
    assert "created_at" not in text


def test_equality_compares_classes_and_values() -> None:
    user = make_user()
    twin = copy.copy(user)
    assert user == twin
    twin.age = 1
    assert user != twin
    assert Address(street="a") == Address(street="a")
    assert Address(street="a") != Address(street="b")
    assert user != "user"
    with pytest.raises(TypeError, match="unhashable"):
        hash(user)


def test_to_dict_gives_plain_values() -> None:
    user = make_user(address=Address(street="Main 1"))
    assert user.to_dict() == {
        "id": user.id,
        "email": "ada@example.com",
        "name": "Ada",
        "age": 36,
        "address": {"street": "Main 1", "city": "Oslo"},
        "tags": ["math"],
        "scores": {},
        "password": "",
    }


# ---- copies --------------------------------------------------------------------------------


def test_copy_keeps_the_id_and_validates_changes() -> None:
    user = make_user(address=Address(street="Main 1"))
    clone = user.copy(name="Grace")
    assert clone.id == user.id
    assert clone.name == "Grace"
    assert clone.address == user.address
    assert clone.address is not user.address
    fresh = user.copy(id=ObjectId())
    assert fresh.id != user.id
    with pytest.raises(ValidationError):
        user.copy(age=-5)
    with pytest.raises(TypeError, match="unexpected field"):
        user.copy(nmae="x")


def test_copy_module_and_pickle_duplicate_instances() -> None:
    user = make_user(address=Address(street="Main 1"))
    deep = copy.deepcopy(user)
    assert deep == user
    assert deep.address is not user.address
    restored = pickle.loads(pickle.dumps(user))
    assert restored == user
    assert restored.to_document() == user.to_document()
    replaced = user.__replace__(age=40)
    assert replaced.age == 40
    assert replaced.name == "Ada"
    with pytest.raises(ValidationError):
        user.__replace__(age=-1)


# ---- class rules -----------------------------------------------------------------------------


def test_fields_must_be_annotated_attr() -> None:
    with pytest.raises(TypeError, match=r"Bad.age: annotate fields as Attr\[...\] \(age: Attr\[int\]\)"):

        class Bad(bsonic.Model, collection="bad"):
            age: int  # type: ignore[misc]

    with pytest.raises(TypeError, match="other instance attributes need a slot"):

        class Cached(bsonic.Document):
            _cache: dict[str, int]  # type: ignore[misc]

    class Slotted(bsonic.Document):
        __slots__ = ("_cache",)
        name: Attr[str]

    slotted = Slotted(name="x")
    slotted._cache = {}  # type: ignore[attr-defined]
    assert slotted._cache == {}  # type: ignore[attr-defined]


def test_field_names_and_api_names_are_checked() -> None:
    with pytest.raises(TypeError, match="field names cannot start with '_'"):

        class Private(bsonic.Document):
            _secret: Attr[str]

    with pytest.raises(TypeError, match=r"save is a name of the model API.*stored_name='save'"):

        class Api(bsonic.Model, collection="api"):
            save: Attr[str]  # type: ignore[assignment]

    with pytest.raises(TypeError, match="a field needs an annotation"):

        class Unannotated(bsonic.Document):
            name = field(default="x")  # type: ignore[misc]


def test_models_need_a_collection_once() -> None:
    with pytest.raises(TypeError, match="a model needs a collection"):

        class Homeless(bsonic.Model):
            name: Attr[str]

    with pytest.raises(TypeError, match="a subclass keeps its base's collection"):

        class Moved(User, collection="other"):
            pass

    with pytest.raises(TypeError, match="are for models"):

        class Embedded(bsonic.Document, collection="x"):  # type: ignore[call-arg]
            name: Attr[str]


def test_a_base_field_is_redeclared_with_its_annotation() -> None:
    with pytest.raises(TypeError, match="age is a field of a base; redeclare it"):

        class Older(User):
            age = 50  # type: ignore[assignment]

    class Adult(User):
        age: Attr[int | None] = field(default=18, ge=18)

    assert Adult(email="a@b.c", name="A").age == 18
    with pytest.raises(ValidationError, match="must be >= 18"):
        Adult(email="a@b.c", name="A", age=17)


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ("field(stored_name='$name')", "keys must not start with '\\$'"),
        ("field(stored_name='a.b')", "keys must not contain '.'"),
        ("field(stored_name='')", "stored_name must be a non-empty str"),
        ("field(stored_name='_id')", "only the id is stored as _id"),
        ("field(stored_name='email')", "'email' is also the stored name of email"),
        ("field(read_names=('email',))", "'email' is also the stored name of email"),
    ],
)
def test_stored_names_are_checked(declaration: str, message: str) -> None:
    source = f"""
class Bad(bsonic.Model, collection="bad"):
    email: Attr[str]
    other: Attr[str] = {declaration}
"""
    with pytest.raises(TypeError, match=message):
        exec(source, {"bsonic": bsonic, "Attr": Attr, "field": field})


@pytest.mark.parametrize(
    ("annotation", "declaration", "message"),
    [
        ("complex", "field()", "bsonic does not store 'complex'"),
        ("dict[int, str]", "field()", "dict keys must be str"),
        ("tuple[int, str]", "field()", r"bsonic stores tuple\[X, ...\]"),
        ("set[list[int]]", "field()", "set elements must be hashable"),
        ("int | timedelta", "field()", "int and timedelta are both stored as BSON"),
        ("str | Any", "field()", "Any takes any stored value"),
        ("int", "field(pattern='x')", "pattern= is for str fields"),
        ("int", "field(min_length=1)", "min_length= and max_length= are for"),
        ("int", "field(ge='a')", "the bound >= 'a' is not a int"),
        ("int", "field(default='a')", "the default is invalid: other: expected int, got str"),
        ("str", "field(pattern='(')", "pattern= is not a valid regular expression"),
        ("int", "field(discriminator='kind')", "discriminator= is for a union of documents"),
        ("datetime", "bsonic.version()", r"bsonic.version\(\) declares a str field"),
        ("str", "bsonic.created_at()", r"bsonic.created_at\(\) declares a datetime field"),
    ],
)
def test_types_and_options_are_checked_when_the_class_is_created(
    annotation: str, declaration: str, message: str
) -> None:
    source = f"""
class Bad(bsonic.Model, collection="bad"):
    other: Attr[{annotation}] = {declaration}
"""
    namespace = {"bsonic": bsonic, "Attr": Attr, "field": field, "Any": Any}
    exec("from datetime import timedelta, datetime", namespace)
    with pytest.raises(TypeError, match=message):
        exec(source, namespace)


def test_the_id_cannot_be_an_array_or_optional() -> None:
    with pytest.raises(TypeError, match="the id cannot be None, Any or an array"):

        class Listed(bsonic.Model, collection="listed"):
            id: Attr[list[str]] = bsonic.id_field()  # type: ignore[assignment]


def test_one_concrete_base() -> None:
    class Other(bsonic.Model, collection="other"):
        pass

    # Each concrete model has a metaclass of its own, so Python refuses the combination.
    with pytest.raises(TypeError, match="metaclass conflict"):

        class Both(User, Other):  # type: ignore[misc]
            pass

    class Tagged(bsonic.Model, abstract=True):
        tag: Attr[str] = field(default="")

    class Mixed(Pet, Tagged):
        pass

    assert Mixed(name="Rex").tag == ""
    assert repr(Mixed.tag) == "Mixed.tag"


class Order(bsonic.Model, collection="orders"):
    lines: Attr[list[Line]] = field(default_factory=list)


class Line(bsonic.Document):
    sku: Attr[str]


def test_annotations_may_name_classes_defined_later() -> None:
    order = Order(lines=[Line(sku="a")])
    assert Order.from_document(order.to_document()) == order


def test_an_annotation_that_names_nothing_fails_on_first_use() -> None:
    class Cart(bsonic.Model, collection="carts"):
        items: Attr[list[Item]]  # type: ignore[name-defined]  # noqa: F821

    with pytest.raises(NameError, match="Cart: an annotation names 'Item', which is not defined"):
        Cart(items=[])


class Zip(bsonic.Document):
    code: Attr[str] = field(min_length=4)


class Checked(bsonic.Model, collection="checked", validate_reads=True):
    email: Attr[str] = field(validators=(str.lower,))
    age: Attr[int] = field(default=0, ge=0)
    zips: Attr[list[Zip]] = field(default_factory=list)

    @bsonic.validator
    def plausible(self) -> None:
        if self.age > 150:
            raise ValueError("too old")


def test_validate_reads_checks_documents_as_constructing_them_would() -> None:
    read = Checked.from_document({"_id": ObjectId(), "email": "ADA@EXAMPLE.COM", "zips": [{"code": "0150"}]})
    assert read.email == "ada@example.com"  # normalized as construction normalizes it
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        Checked.from_document({"_id": ObjectId(), "email": "a", "age": -1, "zips": [{"code": "01"}]})
    assert [(problem.path, problem.message) for problem in caught.value.errors] == [
        ("age", "must be >= 0"),
        ("zips[0].code", "must have a length of at least 4"),
    ]
    with pytest.raises(bsonic.DocumentDecodeError, match="__model__: too old"):
        Checked.from_document({"_id": ObjectId(), "email": "a", "age": 200})
    # Without it, reads check types only: constraints hold for what the application sets.
    assert User.from_document({"_id": ObjectId(), "email": "A", "name": "", "age": -1}).age == -1
