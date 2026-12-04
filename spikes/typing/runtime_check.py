"""The prototype at runtime: behaviour, then what reads, paths and class lookups cost.

    python runtime_check.py

No ``from __future__ import annotations`` here, so that Python 3.14+ hands the metaclass deferred
annotations; ``cases.py`` uses the future import, the other form.
"""

import dataclasses
import sys
import timeit
import types

from slotmodel import Attr, Condition, FieldNotLoadedError, Model, ValidationError, field


class Timestamped(Model, abstract=True):
    created: Attr[int] = field(default=0)


class Named(Model, abstract=True):
    name: Attr[str]


class User(Timestamped, Named):
    age: Attr[int] = field(default=0)
    nickname: Attr[str | None] = field(default=None)

    def greeting(self) -> str:
        return f"Hello {self.name}"


class Admin(User):
    level: Attr[int] = field(default=1)


def refused(call, error):
    try:
        call()
    except error:
        return
    raise AssertionError(f"not refused: {call}")


def behaviour() -> None:
    ada = User(name="Ada", age=36)
    assert (ada.name, ada.age, ada.nickname, ada.created) == ("Ada", 36, None, 0)
    assert isinstance(User.age, Attr) and User.age.name == "age"
    condition = User.age > 3
    assert isinstance(condition, Condition) and condition.to_filter() == {"age": {"$gt": 3}}
    assert (User.age == 3).to_filter() == {"age": {"$eq": 3}}
    assert isinstance(User.name, Attr)  # a field of an abstract base
    assert isinstance(Named.name, Attr) and Named.name.model is Named  # on the abstract base itself
    refused(lambda: User.agee, AttributeError)
    assert isinstance(Admin.age, Attr) and Admin.age.model is Admin
    # Values live in slots (member descriptors), and instances have no __dict__.
    assert User.__slots__ == ("name", "created", "age", "nickname")  # base fields in reverse MRO order, as dataclasses
    assert Admin.__slots__ == ("level",)
    assert type(vars(User)["age"]) is types.MemberDescriptorType
    assert not hasattr(ada, "__dict__")
    refused(lambda: setattr(ada, "agee", 1), AttributeError)
    # Validation: construction, assignment and path comparisons.
    refused(lambda: User(name="Ada", age="3"), ValidationError)
    refused(lambda: setattr(ada, "age", "3"), ValidationError)
    refused(lambda: User.age > "3", ValidationError)
    refused(lambda: User(age=3), TypeError)
    refused(lambda: Timestamped(), TypeError)
    refused(lambda: bool(User.age > 3), TypeError)
    ada.age = 37
    assert ada.age == 37
    # A decoder fills the slots without __init__ or __setattr__: object.__new__ and the member
    # descriptors (what Rust does at offsets). A slot left empty reads as FieldNotLoadedError.
    partial = object.__new__(User)
    vars(User)["name"].__set__(partial, "Bo")
    assert partial.name == "Bo"
    refused(lambda: partial.age, FieldNotLoadedError)
    refused(lambda: ada.missing, AttributeError)
    assert ada.greeting() == "Hello Ada"
    admin = Admin(name="Root", level=3)
    assert (admin.name, admin.level, admin.age) == ("Root", 3, 0)
    print("behaviour: ok")


@dataclasses.dataclass(slots=True)
class SlotsUser:
    created: int
    name: str
    age: int
    nickname: str | None

    def greeting(self) -> str:
        return f"Hello {self.name}"


def ns(statement: str, scope: dict[str, object], number: int = 2_000_000) -> float:
    return min(timeit.repeat(statement, globals=scope, number=number, repeat=7)) / number * 1e9


def costs() -> None:
    ada = User(name="Ada", age=36)
    plain = SlotsUser(0, "Ada", 36, None)
    scope = {"ada": ada, "plain": plain, "User": User, "SlotsUser": SlotsUser}
    empty = ns("pass", scope)
    rows = {
        "instance field read, slots dataclass (plain.age)": ns("plain.age", scope),
        "instance field read, model (ada.age)": ns("ada.age", scope),
        "instance method lookup, slots dataclass (plain.greeting)": ns("plain.greeting", scope),
        "instance method lookup, model (ada.greeting)": ns("ada.greeting", scope),
        "class attribute lookup, slots dataclass (SlotsUser.greeting)": ns("SlotsUser.greeting", scope),
        "class attribute lookup, model (User.greeting)": ns("User.greeting", scope),
        "path, model (User.age)": ns("User.age", scope),
        "condition, model (User.age > 3)": ns("User.age > 3", scope, 500_000),
        "construction, slots dataclass": ns("SlotsUser(0, 'Ada', 36, None)", scope, 500_000),
        "construction, model (validating)": ns("User(name='Ada', age=36)", scope, 200_000),
    }
    print(f"Python {sys.version.split()[0]}; ns per operation, the loop's own cost ({empty:.1f} ns) taken off")
    for label, value in rows.items():
        print(f"  {label:<62} {value - empty:7.1f}")


if __name__ == "__main__":
    behaviour()
    costs()
