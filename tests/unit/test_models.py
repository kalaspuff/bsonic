"""Models and embedded documents: class rules, construction, assignment, paths and copies."""

from __future__ import annotations

import copy
import functools
import inspect
import itertools
import pickle
import traceback
import typing
from datetime import UTC, datetime, timedelta, timezone
from enum import IntEnum, StrEnum
from typing import Any, ClassVar

import pytest

import bsonic
from bsonic import Attr, FieldNotLoadedError, ObjectId, ValidationError, field
from bsonic._schema import exact_test, schema_of
from bsonic.expressions import Path, compile_sort
from bsonic.indexes import model_indexes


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


class Slot(bsonic.Document):
    starts: Attr[int]
    ends: Attr[int]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


class Planned(bsonic.Model, collection="planned", validate_reads=True):
    slot: Attr[Slot]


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


# ---- the constructor each class compiles ---------------------------------------------------------


class Kinds(bsonic.Model, collection="kinds"):
    text: Attr[str]
    count: Attr[int]
    ratio: Attr[float]
    flag: Attr[bool]
    at: Attr[datetime]
    ref: Attr[ObjectId]
    blob: Attr[bytes]
    place: Attr[Address]
    maybe: Attr[int | None] = field(default=None)


class Color(StrEnum):
    RED = "red"


class Size(IntEnum):
    LARGE = 3


class Text(str):
    pass


def test_values_that_need_normalizing_are_checked_as_assignment_checks_them() -> None:
    oslo = timezone(timedelta(hours=1))
    ref = ObjectId()
    values: dict[str, Any] = {
        "text": Color.RED,
        "count": Size.LARGE,
        "ratio": 2,
        "flag": True,
        "at": datetime(2026, 1, 1, 1, 0, 0, 123456, tzinfo=oslo),
        "ref": str(ref),
        "blob": bytearray(b"x"),
        "place": Address(street="Main"),
        "maybe": Size.LARGE,
    }
    kinds = Kinds(**values)
    assert (type(kinds.text), kinds.text) == (str, "red")
    assert (type(kinds.count), kinds.count) == (int, 3)
    assert (type(kinds.ratio), kinds.ratio) == (float, 2.0)
    assert kinds.at == datetime(2026, 1, 1, 0, 0, 0, 123000, tzinfo=UTC)
    assert kinds.at.tzinfo is UTC
    assert kinds.ref == ref
    assert type(kinds.blob) is bytes
    assert (type(kinds.maybe), kinds.maybe) == (int, 3)
    values["text"] = Text("t")
    assert type(Kinds(**values).text) is str
    wrong: dict[str, Any] = {
        "text": 1,
        "count": True,
        "ratio": "2",
        "flag": 1,
        "at": datetime(2026, 1, 1),  # naive, which is refused
        "ref": "x",
        "blob": "x",
        "place": {"street": "Main"},
        "maybe": 2**63,
    }
    with pytest.raises(ValidationError) as caught:
        Kinds(**wrong)
    assert [problem.path for problem in caught.value.errors] == list(wrong)


def test_a_value_set_without_its_check_is_one_the_check_returns_as_it_is() -> None:
    oslo = timezone(timedelta(hours=1))
    samples = [
        "a",
        Text("a"),
        Color.RED,
        0,
        -(2**63),
        2**63,
        Size.LARGE,
        True,
        False,
        1.5,
        b"x",
        bytearray(b"x"),
        None,
        ObjectId(),
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 0, 0, 1000, tzinfo=UTC),
        datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=oslo),
        datetime(2026, 1, 1),
        Address(street="Main"),
    ]
    fields = schema_of(Kinds).fields
    for name in ("text", "count", "ratio", "flag", "at", "ref", "blob", "place", "maybe"):
        spec = fields[name].type
        names: dict[str, Any] = {}

        def bind(value: Any, names: dict[str, Any] = names) -> str:
            names[f"_o{len(names)}"] = value
            return f"_o{len(names) - 1}"

        test = exact_test(spec, "value", bind)
        assert test is not None, name
        for value in samples:
            if eval(test, names, {"value": value}):
                assert spec.check(value) is value, (name, value)


def test_fields_may_be_named_as_builtins_and_as_the_constructors_own_names() -> None:
    class Odd(bsonic.Model, collection="odd"):
        type: Attr[str]
        self: Attr[int] = field(default=0)
        values: Attr[list[str]] = field(default_factory=list)
        error: Attr[str | None] = field(default=None)

    odd = Odd(type="a", self=1, values=["x"])
    assert (odd.type, odd.self, odd.values, odd.error) == ("a", 1, ["x"], None)
    with pytest.raises(ValidationError) as caught:
        Odd(type=1, self="x")  # type: ignore[arg-type]
    assert [problem.path for problem in caught.value.errors] == ["type", "self"]
    with pytest.raises(TypeError, match="unexpected keyword argument '_self'"):
        Odd(type="a", _self=1)  # type: ignore[call-arg]


def test_the_constructor_takes_the_fields_as_keyword_arguments_only() -> None:
    class Region(bsonic.Model, collection="regions"):
        id: Attr[str] = bsonic.id_field()
        name: Attr[str]
        population: Attr[int] = field(default=0)
        tags: Attr[list[str]] = field(default_factory=list)
        created_at: Attr[datetime] = bsonic.created_at()

    # The same before the class's first instance is built (it compiles its __init__) and after (#39).
    for _ in range(2):
        assert str(inspect.signature(Region)) == (
            "(*, id: str, name: str, population: int = 0, tags: list[str] = <factory>) -> None"
        )
        Region(id="eu", name="Europe")
    with pytest.raises(TypeError, match="positional argument"):
        Country("SE", name="Sweden")  # type: ignore[misc]


def test_the_signature_of_an_embedded_document_and_of_a_model_with_an_object_id() -> None:
    class Place(bsonic.Document):
        city: Attr[str]
        zone: Attr[str | None] = field(default=None)

    class Visit(bsonic.Model, collection="visits"):
        place: Attr[Place]

    assert str(inspect.signature(Place)) == "(*, city: str, zone: str | None = None) -> None"
    parameters = inspect.signature(Visit).parameters
    assert [(name, parameter.annotation, repr(parameter.default)) for name, parameter in parameters.items()] == [
        ("id", ObjectId, "<factory>"),
        ("place", Place, repr(inspect.Parameter.empty)),
    ]


def test_get_type_hints_of_a_model_and_an_embedded_document() -> None:
    """The annotations bsonic's base classes declare resolve at runtime, as tools that read hints need (#522)."""
    hints = typing.get_type_hints(User)
    assert (hints["id"], hints["email"], hints["address"]) == (Attr[ObjectId], Attr[str], Attr[Address | None])
    assert hints["limit"] == ClassVar[int]
    assert typing.get_type_hints(Address)["street"] == Attr[str]
    assert typing.get_type_hints(Pet)["nickname"] == Attr[str | None]
    assert typing.get_type_hints(Pet, include_extras=True)["legs"] == Attr[int]
    for base in (bsonic.Model, bsonic.Document):
        assert "__bsonic_plan__" in typing.get_type_hints(base)


def test_abstract_classes_and_classes_that_define_init_keep_their_signatures() -> None:
    class Greeting(bsonic.Model, collection="greetings"):
        text: Attr[str]

        def __init__(self, *, text: str = "hello") -> None:
            values: dict[str, Any] = {"text": text}
            super().__init__(**values)

    assert str(inspect.signature(Greeting)) == "(*, text: 'str' = 'hello') -> 'None'"
    assert list(inspect.signature(Named).parameters) == ["values"]
    assert list(inspect.signature(bsonic.Model).parameters) == ["values"]

    class Signed(bsonic.Model, collection="signed"):
        text: Attr[str]
        __signature__ = inspect.Signature([inspect.Parameter("words", inspect.Parameter.KEYWORD_ONLY)])

    assert str(inspect.signature(Signed)) == "(*, words)"


def test_the_signature_shows_a_copy_of_a_mutable_default() -> None:
    class Shelf(bsonic.Model, collection="shelves"):
        tags: Attr[list[str]] = field(default=["a"])

    inspect.signature(Shelf).parameters["tags"].default.append("x")
    assert Shelf().tags == ["a"]
    assert inspect.signature(Shelf).parameters["tags"].default == ["a"]


def test_the_signature_waits_for_the_classes_that_annotations_name(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace: dict[str, Any] = {"__annotations__": {"stop": "Attr[LaterStop]"}, "__module__": __name__}
    trip = type(bsonic.Model)("Trip", (bsonic.Model,), namespace, collection="trips")
    assert list(inspect.signature(trip).parameters) == ["values"]

    class Stop(bsonic.Document):
        name: Attr[str]

    monkeypatch.setitem(globals(), "LaterStop", Stop)
    parameters = inspect.signature(trip).parameters
    assert (list(parameters), parameters["stop"].annotation) == (["id", "stop"], Stop)


def test_a_field_named_like_a_keyword_leaves_the_generic_signature() -> None:
    namespace: dict[str, Any] = {"__annotations__": {"name": "Attr[str]", "class": "Attr[str]"}, "__module__": __name__}
    lesson = type(bsonic.Model)("Lesson", (bsonic.Model,), namespace, collection="lessons")
    assert list(inspect.signature(lesson).parameters) == ["values"]
    assert getattr(lesson(name="a", **{"class": "b"}), "class") == "b"


def test_a_class_that_defines_init_keeps_it() -> None:
    class Greeting(bsonic.Model, collection="greetings"):
        text: Attr[str]

        def __init__(self, **values: Any) -> None:
            values.setdefault("text", "hello")
            super().__init__(**values)

    own = Greeting.__dict__["__init__"]
    assert [Greeting().text, Greeting(text="hi").text, Greeting().text] == ["hello", "hi", "hello"]
    assert Greeting.__dict__["__init__"] is own
    with pytest.raises(ValidationError, match="text: expected str"):
        Greeting(text=1)


def test_a_subclass_compiles_a_constructor_of_its_own() -> None:
    class Animal(bsonic.Model, collection="animals", type_attribute="kind"):
        name: Attr[str]

    class Bird(Animal, entity="bird"):
        wings: Attr[int] = field(default=2)

    assert Animal(name="Rex").name == "Rex"
    bird = Bird(name="Tweety", wings=1)  # through Animal's, which hands it to the generic one
    assert (type(bird), bird.name, bird.wings) == (Bird, "Tweety", 1)
    assert Bird.__dict__["__init__"] is not Animal.__dict__["__init__"]
    assert Bird(name="Polly").wings == 2
    with pytest.raises(TypeError, match="unexpected keyword argument 'tail'"):
        Bird(name="Polly", tail=1)  # type: ignore[call-arg]


def test_tracebacks_show_the_line_of_the_compiled_constructor() -> None:
    with pytest.raises(ValidationError) as caught:
        Country(name="Sweden")  # type: ignore[call-arg]
    frames = [frame for frame in traceback.extract_tb(caught.value.__traceback__) if frame.name == "__init__"]
    assert frames[-1].filename == f"<bsonic __init__ of {__name__}.Country>"
    assert frames[-1].line == "_raise_invalid(_cls, _errors)"

    def defined(*, short: bool) -> type[bsonic.Document]:  # two classes of one name, with constructors of other lengths
        if short:

            class Place(bsonic.Document):
                name: Attr[str]

        else:

            class Place(bsonic.Document):  # type: ignore[no-redef]
                code: Attr[int] = field(default=1)
                name: Attr[str]

        return Place

    errors: list[ValidationError] = []
    for place in (defined(short=True), defined(short=False), defined(short=True)):
        with pytest.raises(ValidationError) as caught:
            place()
        errors.append(caught.value)
    frames = [
        [frame for frame in traceback.extract_tb(error.__traceback__) if frame.name == "__init__"][-1]
        for error in errors
    ]  # read once every class was compiled
    assert [frame.line for frame in frames] == ["_raise_invalid(_cls, _errors)"] * 3
    assert frames[0].filename == frames[2].filename != frames[1].filename  # a source each; one for the same source


def test_model_validators_run_on_construction_and_validate() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    booking = Booking(starts=start, ends=start.replace(hour=1))
    with pytest.raises(ValidationError, match="Booking is invalid: ends must be after starts") as caught:
        Booking(starts=start, ends=start)
    assert caught.value.errors[0].path == "__model__"
    assert str(caught.value.errors[0]) == "ends must be after starts"
    assert str(bsonic.FieldError("slot.__model__", "too short")) == "slot: too short"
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

    with pytest.raises(TypeError) as caught:

        class Moved(User, collection="other"):
            pass

    assert str(caught.value) == (
        "Moved: a subclass keeps its base's collection ('users'): its documents are the base's, told apart by "
        "entity=. For the same fields in another collection (drafts, an archive), declare them on an abstract base "
        "(class Shared(bsonic.Model, abstract=True)) and derive each collection's model from it (bsonic guide "
        "modeling#the-same-shape-in-two-collections)"
    )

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
        ("int", "field(ge='a')", "the bound >= 'a' is not an int"),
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
    with pytest.raises(bsonic.DocumentDecodeError, match="does not fit the model: too old"):
        Checked.from_document({"_id": ObjectId(), "email": "a", "age": 200})
    # An embedded document's validator: its path, without bsonic's __model__.
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        Planned.from_document({"_id": ObjectId(), "slot": {"starts": 2, "ends": 1}})
    assert "Planned: a stored document does not fit the model: slot: ends must be after starts" in str(caught.value)
    assert caught.value.errors[0].path == "slot.__model__"
    # Without it, reads check types only: constraints hold for what the application sets.
    assert User.from_document({"_id": ObjectId(), "email": "A", "name": "", "age": -1}).age == -1


# ---- the id under another name -------------------------------------------------------------------


class Product(bsonic.Model, collection="products"):
    name: Attr[str]
    sku: Attr[str] = bsonic.id_field(min_length=3)


class Account(bsonic.Model, collection="accounts"):
    internal_id: Attr[ObjectId] = field(stored_name="_id", default_factory=ObjectId)
    id: Attr[str] = field(unique=True)  # the application's id: an ordinary field
    name: Attr[str] = field(default="")


def test_any_field_may_be_the_id() -> None:
    schema = schema_of(Product)
    assert list(schema.fields) == ["sku", "name"]  # the id first, stored first
    assert schema.id is schema.fields["sku"]
    assert (schema.id.stored, schema.id.role, schema.id.info.immutable) == ("_id", "id", True)
    product = Product(sku="abc", name="Lamp")
    assert product.sku == "abc"
    assert product.to_document() == {"_id": "abc", "name": "Lamp"}
    assert Product.from_document({"_id": "xyz", "name": "Desk"}) == Product(sku="xyz", name="Desk")
    assert repr(product) == "Product(sku='abc', name='Lamp')"
    assert product.copy(name="Desk").sku == "abc"
    assert product.to_dict() == {"sku": "abc", "name": "Lamp"}
    assert pickle.loads(pickle.dumps(product)) == product
    assert copy.deepcopy(product).sku == "abc"
    assert product.copy(sku="xyz").to_document() == {"_id": "xyz", "name": "Lamp"}
    assert (Product.sku == "abc").to_filter() == {"_id": {"$eq": "abc"}}
    assert compile_sort([Product.sku.desc()]) == {"_id": -1}
    with pytest.raises(ValidationError, match="sku: must have a length of at least 3"):
        Product(sku="a", name="Lamp")
    with pytest.raises(ValidationError, match="sku: is required"):
        Product(name="Lamp")  # type: ignore[call-arg]  # a natural key


def test_a_model_whose_id_has_another_name_has_no_field_id() -> None:
    product = Product(sku="abc", name="Lamp")
    message = r"Product has no field id: its id is the field sku \(Product\.sku\)"
    with pytest.raises(AttributeError, match=message):
        _ = Product.id
    with pytest.raises(AttributeError, match=message):
        _ = product.id
    with pytest.raises(TypeError, match="unexpected keyword argument 'id'"):
        Product(sku="abc", name="Lamp", id="abc")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="unexpected field"):
        product.copy(id="other")


def test_the_field_named_id_is_ordinary_next_to_an_id_of_another_name() -> None:
    schema = schema_of(Account)
    assert list(schema.fields) == ["internal_id", "id", "name"]
    assert schema.id is schema.fields["internal_id"]
    assert (schema.fields["id"].stored, schema.fields["id"].role) == ("id", None)
    account = Account(id="acc-1")
    assert isinstance(account.internal_id, ObjectId)
    assert account.to_document() == {"_id": account.internal_id, "id": "acc-1", "name": ""}
    assert (Account.id == "acc-1").to_filter() == {"id": {"$eq": "acc-1"}}
    assert (Account.internal_id == account.internal_id).to_filter() == {"_id": {"$eq": account.internal_id}}
    account.id = "acc-2"
    assert account.to_document()["id"] == "acc-2"


def test_the_id_is_declared_three_ways_and_inherited() -> None:
    class Keyed(bsonic.Model, abstract=True):
        key: Attr[str] = bsonic.id_field()

    class Shelf(Keyed, collection="shelves"):
        size: Attr[int] = field(default=0)

    class Wide(Shelf):
        id: Attr[str] = field(default="")  # an ordinary field of a subclass

    class Plain(bsonic.Model, collection="plain"):
        id: Attr[str]  # the field named id is the id when no other field is

    class Stored(bsonic.Model, collection="stored"):
        code: Attr[int] = field(stored_name="_id")

    assert schema_of(Shelf).id is schema_of(Shelf).fields["key"]
    assert list(schema_of(Wide).fields) == ["key", "size", "id"]
    assert schema_of(Wide).fields["id"].stored == "id"
    assert schema_of(Plain).id is schema_of(Plain).fields["id"]
    assert schema_of(Stored).id is schema_of(Stored).fields["code"]
    assert schema_of(Stored).fields["code"].info.immutable
    assert Stored(code=1).to_document() == {"_id": 1}


def test_a_model_whose_id_has_another_name_hides_the_id_of_an_abstract_base() -> None:
    class Named(bsonic.Model, abstract=True):
        name: Attr[str]

    class Item(Named, collection="items"):
        sku: Attr[str] = bsonic.id_field()

    class Labelled(bsonic.Model, collection="labelled"):
        key: Attr[str] = bsonic.id_field()

        @property
        def id(self) -> str:  # pyrefly: ignore[bad-override]  # the application's own attribute stays
            return f"label:{self.key}"

    assert isinstance(Named.id, Path)  # the abstract base keeps its default id
    with pytest.raises(AttributeError, match=r"Item has no field id: its id is the field sku"):
        _ = Item.id
    with pytest.raises(AttributeError, match=r"Item has no field id: its id is the field sku"):
        _ = Item(sku="a", name="b").id
    assert Labelled(key="a").id == "label:a"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "slug: Attr[str] = bsonic.id_field()\n    code: Attr[str] = field(stored_name='_id')",
            r"Bad: slug and code are both declared the id; a model has one id",
        ),
        (
            "id: Attr[str] = bsonic.id_field()\n    slug: Attr[str] = bsonic.id_field()",
            r"Bad: id and slug are both declared the id; a model has one id",
        ),
        (
            "slug: Attr[str] = field(stored_name='_id', unique=True)",
            r"Bad\.slug: the id is unique and indexed already \(MongoDB's _id index\): leave out unique=True",
        ),
        (
            "slug: Attr[str] = field(stored_name='_id', index=True)",
            r"Bad\.slug: the id is unique and indexed already \(MongoDB's _id index\): leave out index=True",
        ),
        (
            "id: Attr[str] = field(unique=True)",
            r"Bad\.id: the id is unique and indexed already \(MongoDB's _id index\): leave out unique=True",
        ),
        (
            "slug: Attr[str | None] = bsonic.id_field()",
            "the id cannot be None, Any or an array",
        ),
        *(
            (
                f"stamp: Attr[{kind}] = bsonic.{role}(stored_name='_id')",
                rf"Bad\.stamp: the stored name _id is the id's, and bsonic sets {role} itself",
            )
            for role, kind in (("created_at", "datetime"), ("updated_at", "datetime"), ("version", "str"))
        ),
        (
            "stamp: Attr[datetime] = bsonic.ttl(stored_name='_id')",
            r"Bad\.stamp: the stored name _id is the id's, and bsonic sets ttl itself",
        ),
    ],
)
def test_one_id_is_declared_and_it_takes_no_index(body: str, message: str) -> None:
    source = f"class Bad(bsonic.Model, collection='bad'):\n    {body}\n"
    with pytest.raises(TypeError, match=message):
        exec(source, {"bsonic": bsonic, "Attr": Attr, "field": field, "datetime": datetime})


def test_a_subclass_keeps_the_id_of_its_bases() -> None:
    with pytest.raises(TypeError, match=r"Variant: sku and code are both declared the id; a model has one id"):

        class Variant(Product):
            code: Attr[str] = bsonic.id_field()

    class Keyed(bsonic.Model, abstract=True):
        key: Attr[str] = bsonic.id_field()

    with pytest.raises(TypeError, match=r"Renamed: key and id are both declared the id"):

        class Renamed(Keyed, collection="renamed"):
            id: Attr[str] = bsonic.id_field()

    class Plain(bsonic.Model, collection="plain"):
        name: Attr[str]

    with pytest.raises(TypeError, match=r"Moved: code and id are both declared the id; .*keeps the id of Plain"):

        class Moved(Plain):
            code: Attr[str] = field(stored_name="_id")

    with pytest.raises(TypeError, match=r"Embedded\.code: an embedded document has no id"):

        class Embedded(bsonic.Document):
            code: Attr[str] = bsonic.id_field()


# ---- stacked hook decorators ---------------------------------------------------------------------

EVENTS = ("before_save", "after_save", "before_update", "after_update", "before_delete", "after_delete", "after_load")


@pytest.mark.parametrize(("outer", "inner"), list(itertools.permutations(EVENTS, 2)))
def test_stacked_hook_decorators_mark_one_method_for_each_event(outer: str, inner: str) -> None:
    def evict(self: object) -> None: ...

    class Plan(bsonic.Model, collection="plans"):
        name: Attr[str]
        hook = getattr(bsonic, outer)(getattr(bsonic, inner)(evict))

    hooks = schema_of(Plan).hooks
    assert sorted(hooks) == sorted((outer, inner))
    assert hooks[outer] == hooks[inner] == [Plan.hook]


def test_every_event_hook_decorator_stacks_on_one_method() -> None:
    class Plan(bsonic.Model, collection="plans"):
        name: Attr[str]

        @bsonic.before_save
        @bsonic.before_update
        @bsonic.before_delete
        @bsonic.after_save
        @bsonic.after_update
        @bsonic.after_delete
        @bsonic.after_load
        @bsonic.after_load  # twice: once
        def touch(self) -> None: ...

        @bsonic.after_save
        def other(self) -> None: ...

    hooks = schema_of(Plan).hooks
    assert sorted(hooks) == sorted(EVENTS)
    assert all(found == [Plan.touch] for event, found in hooks.items() if event != "after_save")
    assert hooks["after_save"] == [Plan.touch, Plan.other]


def test_a_subclass_overrides_the_events_of_a_stacked_hook() -> None:
    class Plan(bsonic.Model, abstract=True):
        @bsonic.after_save
        @bsonic.after_update
        def evict(self) -> None: ...

    class Priced(Plan, collection="priced"):
        @bsonic.after_delete
        def evict(self) -> None: ...

    class Free(Plan, collection="free"):
        def evict(self) -> None: ...  # without a mark: no hook

    assert schema_of(Priced).hooks == {"after_delete": [Priced.evict]}
    assert schema_of(Free).hooks == {}


def test_validators_and_upgrades_stack_with_no_other_mark() -> None:
    with pytest.raises(TypeError, match=r"Plan\.check: @bsonic\.validator stacks with no other decorator"):

        class Plan(bsonic.Model, collection="plans"):
            @bsonic.before_save
            @bsonic.validator
            def check(self) -> None: ...

    with pytest.raises(TypeError, match=r"Old\.fix: @bsonic\.upgrade stacks with no other decorator"):

        class Old(bsonic.Model, collection="old"):
            @bsonic.upgrade
            @bsonic.after_load
            @classmethod
            def fix(cls, document: dict[str, Any]) -> dict[str, Any]:
                return document


def test_after_load_refuses_an_async_method_when_the_class_is_created() -> None:
    with pytest.raises(TypeError, match=r"Plan\.loaded: @bsonic\.after_load marks a synchronous method"):

        class Plan(bsonic.Model, collection="plans"):
            @bsonic.after_load
            @bsonic.after_save
            async def loaded(self) -> None: ...


def test_a_function_marked_in_two_classes_runs_for_the_events_of_each() -> None:
    def touch(self: object) -> None: ...

    class Saved(bsonic.Model, collection="saved"):
        hook = bsonic.after_save(touch)

    class Checked(bsonic.Model, collection="checked"):
        hook = bsonic.before_save(touch)

    assert schema_of(Saved).hooks == {"after_save": [Saved.hook]}
    assert schema_of(Checked).hooks == {"before_save": [Checked.hook]}
    assert not hasattr(touch, "__bsonic_marks__")  # the decorators marked copies
    assert (Saved.hook.__name__, Saved.hook.__qualname__, Saved.hook.__code__) == (
        touch.__name__,
        touch.__qualname__,
        touch.__code__,
    )


def test_stacked_decorators_mark_classmethods_and_keep_the_function_s_attributes() -> None:
    def evict(self: object, *, now: bool = True) -> None:
        """Evicts."""

    evict.extra = 1  # type: ignore[attr-defined]
    marked = bsonic.after_update(bsonic.after_save(evict))
    assert marked.__bsonic_marks__ == ("after_save", "after_update")  # type: ignore[attr-defined]
    assert (marked.__doc__, marked.__kwdefaults__, marked.extra) == ("Evicts.", {"now": True}, 1)  # type: ignore[attr-defined]
    assert inspect.signature(marked) == inspect.signature(evict)
    assert not hasattr(marked, "__wrapped__")

    @functools.wraps(evict)
    def logged(*args: Any, **kwargs: Any) -> None:
        evict(*args, **kwargs)

    marked = bsonic.after_save(logged)
    assert marked.__wrapped__ is evict  # type: ignore[attr-defined]
    assert str(inspect.signature(marked)) == "(self: 'object', *, now: 'bool' = True) -> 'None'"

    class Old(bsonic.Model, collection="old"):
        @bsonic.upgrade
        @classmethod
        def fix(cls, document: dict[str, Any]) -> dict[str, Any]:
            return document

    assert isinstance(vars(Old)["fix"], classmethod)
    assert schema_of(Old).upgrades == (Old.fix,)


# ---- automatic datetimes stored as epoch milliseconds ---------------------------------------------


def test_created_at_and_updated_at_take_epoch_millis() -> None:
    class Stamped(bsonic.Model, collection="stamped"):
        created: Attr[datetime] = bsonic.created_at(codec=bsonic.EpochMillisCodec())
        updated: Attr[datetime | None] = bsonic.updated_at(codec=bsonic.EpochMillisCodec())

    fields = schema_of(Stamped).fields
    assert fields["created"].role == "created_at"
    assert fields["updated"].type.name == "datetime (epoch milliseconds) | None"
    assert Stamped().to_document().keys() == {"_id"}  # both are set when written


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "stamp: Attr[datetime] = bsonic.created_at(codec=bsonic.UUIDCodec(legacy='java'))",
            r"Bad\.stamp: bsonic\.created_at\(\) declares a datetime that bsonic sets, stored as a BSON date or, with "
            r"codec=bsonic\.EpochMillisCodec\(\), as epoch milliseconds; it takes no other codec",
        ),
        (
            "expires: Attr[datetime] = field(codec=bsonic.EpochMillisCodec())\n"
            "    gone = bsonic.Index('expires', expire_after=60)",
            r"Bad\.gone: a TTL index \(expire_after=\) expires documents by a BSON date, and expires is stored as "
            r"epoch milliseconds",
        ),
    ],
)
def test_epoch_millis_are_refused_where_bsonic_needs_dates(body: str, message: str) -> None:
    source = f"class Bad(bsonic.Model, collection='bad'):\n    {body}\n"
    with pytest.raises(TypeError, match=message):
        exec(source, {"bsonic": bsonic, "Attr": Attr, "field": field, "datetime": datetime})


def test_a_subclass_cannot_name_a_collection_and_the_error_shows_the_abstract_base() -> None:
    with pytest.raises(TypeError, match=r"abstract base .*abstract=True.*the-same-shape-in-two-collections"):

        class Draft(User, collection="drafts"):
            pass

    assert "Draft" not in {klass.__name__ for klass in User.__subclasses__()}


def test_an_abstract_base_gives_the_same_shape_to_two_collections() -> None:
    class Shared(bsonic.Model, abstract=True):
        title: Attr[str] = field(min_length=1)
        slug: Attr[str] = field(unique=True)
        by_title = bsonic.Index("title")

        @bsonic.validator
        def not_untitled(self) -> None:
            if self.title == "untitled":
                raise ValueError("give it a title")

    class Published(Shared, collection="shared_published"):
        views: Attr[int] = field(default=0)

    class Pending(Shared, collection="shared_pending"):
        note: Attr[str] = field(default="")

    assert not issubclass(Pending, Published)
    assert not isinstance(Pending(title="x", slug="x"), Published)
    assert [index.name for index in model_indexes(Pending)] == ["slug_1", "title_1"]
    assert [index.name for index in model_indexes(Published)] == ["slug_1", "title_1"]
    assert Pending.__bsonic_options__.collection == "shared_pending"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(bsonic.ValidationError, match="give it a title"):
        Pending(title="untitled", slug="u")


# ---- default factories that take the values of the fields before them --------------------------------


class Stay(bsonic.Model, collection="stays"):
    start: Attr[datetime]
    days: Attr[int] = field(default=2, ge=1)
    end: Attr[datetime] = field(default_factory=lambda values: values["start"] + timedelta(days=values["days"]))
    label: Attr[str] = field(default_factory=lambda values: f"{values['days']} days", max_length=20)
    notes: Attr[list[str]] = field(default_factory=list)  # a factory without a parameter, as before
    expires_at: Attr[datetime | None] = bsonic.ttl(
        default_factory=lambda values: values["end"] + timedelta(days=60) if values["days"] else None
    )


class LongStay(Stay, entity="long"):
    days: Attr[int] = field(default=14, ge=1)


JAN_1 = datetime(2026, 1, 1, tzinfo=UTC)


def test_a_factory_of_one_parameter_gets_the_validated_values_of_the_fields_before_it() -> None:
    booking = Stay(start=JAN_1)
    assert booking.end == JAN_1 + timedelta(days=2)
    assert booking.label == "2 days"
    assert booking.expires_at == JAN_1 + timedelta(days=62)
    assert booking.notes == []
    seen: dict[str, Any] = {}

    class Order(bsonic.Document):
        name: Attr[str]
        count: Attr[int] = field(default=1)
        code: Attr[str] = field(default_factory=lambda values: seen.update(values) or "x")

    # The values are checked ones, in the order of the fields: what a constructor sets.
    Order(name="a", count=5)
    assert list(seen) == ["name", "count"]


def test_an_explicit_value_is_used_and_the_factory_is_not_called() -> None:
    calls: list[dict[str, Any]] = []

    class Rule(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: calls.append(values) or values["a"] + 1)

    assert Rule(a=1, b=7).b == 7
    assert calls == []
    assert Rule(a=1).b == 2
    assert len(calls) == 1


def test_the_result_is_validated_like_a_given_value() -> None:
    class Rule(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: str(values["a"]), ge=0)  # type: ignore[arg-type, return-value]

    with pytest.raises(ValidationError, match="b: expected int, got str"):
        Rule(a=1)

    class Bounded(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: values["a"] - 10, ge=0)

    with pytest.raises(ValidationError, match="b: must be >= 0"):
        Bounded(a=1)
    assert Bounded(a=10).b == 0


def test_the_factory_is_not_called_when_an_earlier_field_is_invalid() -> None:
    calls: list[int] = []

    class Rule(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: calls.append(1) or values["a"])

    with pytest.raises(ValidationError) as error:
        Rule(a="x")  # type: ignore[arg-type]
    assert [problem.path for problem in error.value.errors] == ["a"]
    with pytest.raises(ValidationError, match="a: is required"):
        Rule()  # type: ignore[call-arg]
    assert calls == []


def test_a_factory_after_an_invalid_earlier_field_still_checks_a_value_given_for_it() -> None:
    class Rule(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: values["a"])

    with pytest.raises(ValidationError) as error:
        Rule(a="x", b="y")  # type: ignore[arg-type]
    assert sorted(problem.path for problem in error.value.errors) == ["a", "b"]


def test_a_document_that_does_not_fit_reports_its_problems_not_the_factorys_key_error() -> None:
    # `start` is missing and `days` is of the wrong type: the factories that read them do not run.
    with pytest.raises(bsonic.DocumentDecodeError) as error:
        Stay.from_document({"_id": ObjectId(), "days": "many"})
    assert "start" in str(error.value)
    assert not isinstance(error.value.__cause__, KeyError)


def test_a_subclass_that_redeclares_a_field_gives_the_factory_its_values() -> None:
    booking = LongStay(start=JAN_1)
    assert booking.days == 14
    assert booking.end == JAN_1 + timedelta(days=14)
    assert booking.label == "14 days"


def test_the_signature_shows_the_factory_as_a_default() -> None:
    parameters = inspect.signature(Stay).parameters
    assert repr(parameters["end"].default) == "<factory>"
    assert parameters["start"].default is inspect.Parameter.empty


def test_a_stored_document_without_the_field_gets_the_factory_run_with_its_stored_values() -> None:
    booking = Stay.from_document({"_id": ObjectId(), "start": JAN_1, "days": 5})
    assert booking.end == JAN_1 + timedelta(days=5)
    assert booking.label == "5 days"
    # Defaults of fields that the document lacks are values the factory sees, as when constructing.
    assert Stay.from_document({"_id": ObjectId(), "start": JAN_1}).end == JAN_1 + timedelta(days=2)
    # A field that the document holds is read as it is stored, whatever the factory would say.
    stored = datetime(2030, 1, 1, tzinfo=UTC)
    assert Stay.from_document({"_id": ObjectId(), "start": JAN_1, "end": stored}).end == stored


def test_copies_keep_the_values_and_do_not_run_factories_again() -> None:
    booking = Stay(start=JAN_1, days=3)
    assert copy.copy(booking).end == booking.end
    assert copy.deepcopy(booking).label == "3 days"
    changed = booking.__replace__(days=10)  # the other fields stay as they are, as pydantic's model_copy
    assert (changed.days, changed.end) == (10, booking.end)


def test_a_class_with_an_init_of_its_own_calls_the_factory_the_same_way() -> None:
    class Custom(bsonic.Document):
        a: Attr[int]
        b: Attr[int] = field(default_factory=lambda values: values["a"] * 3)

        def __init__(self, a: int) -> None:
            super().__init__(a=a)  # pyrefly: ignore[unexpected-keyword]

    assert Custom(4).b == 12


def test_factories_with_more_than_one_required_parameter_are_refused() -> None:
    with pytest.raises(TypeError, match=r"default_factory takes no parameters, or one .* requires a, b"):
        field(default_factory=lambda a, b: a)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="requires only"):
        field(default_factory=lambda *, only: only)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="requires a, b"):
        bsonic.ttl(default_factory=lambda a, b: a)  # type: ignore[arg-type]


def test_factories_with_optional_parameters_and_builtins_are_called_without_arguments() -> None:
    class Defaults(bsonic.Document):
        stamp: Attr[datetime] = field(default_factory=lambda: JAN_1)
        tz_now: Attr[datetime] = field(default_factory=functools.partial(datetime.now, UTC))
        ids: Attr[set[int]] = field(default_factory=set)
        mapping: Attr[dict[str, int]] = field(default_factory=dict)
        key: Attr[ObjectId] = field(default_factory=ObjectId)
        optional: Attr[int] = field(default_factory=lambda extra=5: extra)

    made = Defaults()
    assert made.optional == 5
    assert made.ids == set()


def test_the_schema_says_a_factory_takes_values() -> None:
    fields = bsonic.schema_of(Stay).fields
    assert fields["end"].factory_takes_values
    assert not fields["notes"].factory_takes_values
    assert fields["end"].default_factory is not None


type _Tree = int | list[_Tree] | None


def test_a_recursive_type_alias_is_refused_saying_what_to_declare() -> None:
    # The class raised RecursionError: resolve_type expanded the alias for ever (#431).
    with pytest.raises(
        TypeError,
        match=(
            r"^Grove\.tree: _Tree is a recursive type alias \(its value names _Tree again\), which a native model "
            r"cannot check: declare Attr\[bsonic\.JsonValue\] .*bsonic\.Document.*bsonic\.PydanticModel"
        ),
    ):

        class Grove(bsonic.Model, collection="recursive_aliases"):
            tree: Attr[_Tree]

    with pytest.raises(TypeError, match=r"^Grove\.trees: _Tree is a recursive type alias"):

        class Grove(bsonic.Model, collection="recursive_aliases"):  # type: ignore[no-redef]
            trees: Attr[list[_Tree]]
