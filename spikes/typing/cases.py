"""What type checkers infer and refuse for slots-backed models (``python check.py``; not run).

Each ``assert_type`` must hold for pyright, mypy and pyrefly, and each line marked
``# type: ignore[<mypy's code>]`` must be refused by all three, as in the repository's
``tests/typecheck`` suite.
"""

from __future__ import annotations

from typing import assert_type

from slotmodel import Attr, Condition, Model, field


class Timestamped(Model, abstract=True):
    created: Attr[int] = field(default=0)


class Named(Model, abstract=True):
    name: Attr[str]


class User(Timestamped, Named):
    age: Attr[int] = field(default=0)
    nickname: Attr[str | None] = field(default=None)


ada = User(name="Ada", age=36)

# The paths on the class, the values on instances.
assert_type(User.age, Attr[int])
assert_type(ada.age, int)
assert_type(User.age > 3, Condition)
assert_type(User.age == 3, Condition)
assert_type(User.nickname, Attr[str | None])
assert_type(ada.nickname, str | None)
assert_type(User.name, Attr[str])  # inherited from an abstract base
assert_type(ada.created, int)
ada.age = 37
ada.nickname = None

# Refused.
User(name="Ada", age="3")  # type: ignore[arg-type]
_ = User.age > "3"  # type: ignore[operator]
ada.age = "3"  # type: ignore[assignment]
User(age=3)  # type: ignore[call-arg]
User(name="Ada", agee=3)  # type: ignore[call-arg]
User("Ada")  # type: ignore[call-arg]
_ = ada.agee  # type: ignore[attr-defined]
_ = User.agee  # type: ignore[attr-defined]
