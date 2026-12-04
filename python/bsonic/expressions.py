"""Typed paths to the fields of models: ``User.age`` on the class is the field's path.

To type checkers, a field annotated ``Attr[int]`` is a descriptor: ``User.age`` is an
``Attr[int]``, ``user.age`` an ``int``, and ``user.age = ...`` takes an ``int``. At runtime the
values live in the instances' slots, and the model's metaclass answers ``User.age`` with the path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, overload

__all__ = ["Attr", "Path"]


class Path[T]:
    """A typed path to a field of a model, with the field's Python name and its stored name.

    Attributes:
        model: The model class the path belongs to (for an inherited field, the subclass).
        name: The Python name (``"email"``).
        stored: The stored name, as filters, updates and indexes use it (``"_id"`` for ``id``).
    """

    __slots__ = ("_model", "_name", "_stored")

    def __init__(self, model: type, name: str, stored: str) -> None:
        self._model = model
        self._name = name
        self._stored = stored

    @property
    def model(self) -> type:
        """The model class the path belongs to."""
        return self._model

    @property
    def name(self) -> str:
        """The field's Python name."""
        return self._name

    @property
    def stored(self) -> str:
        """The field's stored name."""
        return self._stored

    def __repr__(self) -> str:
        return f"{self._model.__name__}.{self._name}"


class Attr[T](Path[T]):
    """A field of a model, annotated ``Attr[T]``: on the class, its path; on instances, its value.

    Example::

        class User(bsonic.Model, collection="users"):
            name: Attr[str]
            age: Attr[int] = field(default=0, ge=0)


        User.age  # the path: Attr[int]
        User(name="Ada").age  # the value: int
    """

    __slots__ = ()

    if TYPE_CHECKING:

        @overload
        def __get__(self, instance: None, owner: type[object], /) -> Attr[T]: ...
        @overload
        def __get__(self, instance: object, owner: type[object], /) -> T: ...
        def __get__(self, instance: object | None, owner: type[object], /) -> Attr[T] | T:
            """The path on the class, the value on instances."""
            raise NotImplementedError

        def __set__(self, instance: object, value: T, /) -> None:
            """Assigns a value (validated)."""
            raise NotImplementedError
