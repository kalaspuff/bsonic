"""A slots-backed model, typed the way docs/design/api.md promises (a throwaway prototype).

What type checkers see: a field annotated ``Attr[T]`` is a descriptor, so ``User.age`` is an
``Attr[int]`` (a typed path), ``ada.age`` is an ``int``, and ``ada.age = ...`` takes an ``int``.
``Model`` carries ``dataclass_transform`` with ``field`` as its field specifier, so they know the
constructor too. This is dynamoxy's user-facing API.

What runs: ``ModelMeta`` turns the fields into ``__slots__``, whose C member descriptors read and
write the values without running Python. Each concrete model gets a metaclass of its own, whose
properties answer ``User.age`` with the field's path: a metaclass's data descriptors come before
the class's own attributes in class attribute lookups, and instance attribute lookups never see
them. Other class attribute lookups (``User.find``) stay as fast as on any class from Python 3.14
on, which specializes them on classes with a metaclass (3.12 and 3.13 don't). The model's
``__setattr__`` validates assignments. No ``Attr`` sits on instances or in class dictionaries.

Abstract models (``abstract=True``) declare fields without slots or a metaclass of their own, and
the first concrete subclass makes the slots, so a model can combine several abstract bases. Their
paths are plain class attributes, which the subclasses' slots shadow. CPython refuses a class
with two bases that both have slots, and so two concrete models cannot be combined.
"""

from __future__ import annotations

import re
import sys
import types
import typing
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, Final, dataclass_transform, overload

MISSING: Final[Any] = object()


class ValidationError(ValueError):
    """A value does not have its field's type."""


class FieldNotLoadedError(AttributeError):
    """A field of a partial instance that was not read."""


class Condition:
    """A comparison of a path with a value: ``{path: {operator: value}}``."""

    __slots__ = ("operator", "path", "value")

    def __init__(self, path: str, operator: str, value: object) -> None:
        self.path = path
        self.operator = operator
        self.value = value

    def to_filter(self) -> dict[str, dict[str, object]]:
        return {self.path: {self.operator: self.value}}

    def __bool__(self) -> bool:
        raise TypeError("a condition is not a boolean: combine conditions with &, | and ~")

    def __repr__(self) -> str:
        return f"Condition({self.to_filter()!r})"


class Path[T]:
    """A typed path to a field of a model: comparing it with a value builds a condition."""

    __slots__ = ("model", "name")

    def __init__(self, model: type, name: str) -> None:
        self.model = model
        self.name = name

    def _compare(self, operator: str, other: object) -> Condition:
        return Condition(self.name, operator, _validated(self.model, self.name, other))

    def __gt__(self, other: T) -> Condition:
        return self._compare("$gt", other)

    def __ge__(self, other: T) -> Condition:
        return self._compare("$gte", other)

    def __lt__(self, other: T) -> Condition:
        return self._compare("$lt", other)

    def __le__(self, other: T) -> Condition:
        return self._compare("$lte", other)

    def __eq__(self, other: T) -> Condition:  # type: ignore[override]
        return self._compare("$eq", other)

    def __ne__(self, other: T) -> Condition:  # type: ignore[override]
        return self._compare("$ne", other)

    def __repr__(self) -> str:
        return f"{self.model.__name__}.{self.name}"


class Attr[T](Path[T]):
    """A field of a model: to type checkers, a descriptor (the path on the class, the value on
    instances); at runtime, the path that ``User.age`` returns."""

    __slots__ = ()

    if TYPE_CHECKING:

        @overload
        def __get__(self, instance: None, owner: type[object], /) -> Attr[T]: ...
        @overload
        def __get__(self, instance: object, owner: type[object], /) -> T: ...
        def __get__(self, instance: object | None, owner: type[object], /) -> Attr[T] | T:
            raise NotImplementedError

        def __set__(self, instance: object, value: T, /) -> None:
            raise NotImplementedError


class FieldSpec:
    """What ``field()`` returns: the field's default, held by the class until it has its slots."""

    __slots__ = ("default", "default_factory")

    def __init__(self, default: object, default_factory: Callable[[], object] | None) -> None:
        self.default = default
        self.default_factory = default_factory


def field(*, default: Any = MISSING, default_factory: Callable[[], Any] | None = None) -> Any:
    """Declares a field's default (``age: Attr[int] = field(default=0)``)."""
    return FieldSpec(default, default_factory)


_ATTR = re.compile(r"\s*(?:[\w.]+\.)?Attr\[")


def _is_field(annotation: object) -> bool:
    if isinstance(annotation, str):  # from __future__ import annotations
        return _ATTR.match(annotation) is not None
    forward = getattr(annotation, "__forward_arg__", None)  # an unresolved name inside
    if isinstance(forward, str):
        return _ATTR.match(forward) is not None
    return typing.get_origin(annotation) is Attr


def _own_annotations(namespace: dict[str, Any]) -> dict[str, object]:
    """The class body's annotations, before the class exists (its slots must be declared first)."""
    if "__annotations__" in namespace:  # Python 3.12 and 3.13, or `from __future__ import annotations`
        return dict(namespace["__annotations__"])
    annotate = namespace.get("__annotate_func__") or namespace.get("__annotate__")
    if annotate is None:
        return {}
    if sys.version_info >= (3, 14):  # deferred annotations (PEP 649)
        import annotationlib

        return dict(annotationlib.call_annotate_function(annotate, annotationlib.Format.FORWARDREF))
    return {}


class ModelMeta(type):
    """Makes a model's fields slots, and answers ``Model.field`` with the field's path."""

    __bsonic_fields__: dict[str, FieldSpec]
    __bsonic_paths__: dict[str, Attr[Any]]
    __bsonic_types__: dict[str, object] | None
    __bsonic_abstract__: bool

    def __new__(
        mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any], /, abstract: bool = False, **kwargs: Any
    ) -> ModelMeta:
        fields: dict[str, FieldSpec] = {}
        slotted: set[str] = set()  # fields that a concrete base already keeps in a slot
        for base in reversed(bases):
            fields.update(getattr(base, "__bsonic_fields__", {}))
            for klass in base.__mro__:
                slotted.update(getattr(klass, "__slots__", ()))
        for attr, annotation in _own_annotations(namespace).items():
            if _is_field(annotation):
                value = namespace.pop(attr, MISSING)
                fields[attr] = value if isinstance(value, FieldSpec) else FieldSpec(value, None)
        namespace["__slots__"] = () if abstract else tuple(attr for attr in fields if attr not in slotted)
        meta = mcs
        if not abstract:
            # A metaclass of the class's own: its properties answer `Model.field` with the path.
            # A subclass's metaclass derives from its base's, so only new fields need one.
            paths = {attr: property(_path_getter(attr)) for attr in fields if not hasattr(mcs, attr)}
            meta = type(f"{name}Meta", (mcs,), {"__module__": mcs.__module__, **paths})
        cls = super().__new__(meta, name, bases, namespace, **kwargs)
        type.__setattr__(cls, "__bsonic_fields__", fields)
        type.__setattr__(cls, "__bsonic_paths__", {attr: Attr(cls, attr) for attr in fields})
        type.__setattr__(cls, "__bsonic_types__", None)  # resolved on first use (forward references)
        type.__setattr__(cls, "__bsonic_abstract__", abstract)
        if abstract:  # no slots to shadow: the paths are class attributes
            for attr, path in type.__getattribute__(cls, "__bsonic_paths__").items():
                type.__setattr__(cls, attr, path)
        return cls


def _path_getter(name: str) -> Callable[[type], Attr[Any]]:
    def path(cls: type) -> Attr[Any]:
        return type.__getattribute__(cls, "__bsonic_paths__")[name]

    return path


def _types(model: type) -> dict[str, object]:
    resolved = type.__getattribute__(model, "__bsonic_types__")
    if resolved is None:
        hints = typing.get_type_hints(model)
        fields = type.__getattribute__(model, "__bsonic_fields__")
        resolved = {attr: typing.get_args(hints[attr])[0] for attr in fields}
        type.__setattr__(model, "__bsonic_types__", resolved)
    return resolved


def _accepts(expected: object, value: object) -> bool:
    if expected is Any:
        return True
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    origin = typing.get_origin(expected)
    if origin is typing.Union or origin is types.UnionType:
        return any(_accepts(option, value) for option in typing.get_args(expected))
    if expected is type(None):
        return value is None
    if origin is not None:
        return isinstance(value, origin)
    return isinstance(value, expected) if isinstance(expected, type) else True


def _validated(model: type, name: str, value: object) -> object:
    expected = _types(model)[name]
    if not _accepts(expected, value):
        raise ValidationError(f"{model.__name__}.{name}: expected {expected}, got {type(value).__name__}")
    return value


@dataclass_transform(kw_only_default=True, field_specifiers=(field,))
class Model(metaclass=ModelMeta, abstract=True):
    """The base of models: keyword-only constructor, validation on construction and assignment."""

    __slots__ = ()

    __bsonic_fields__: ClassVar[dict[str, FieldSpec]]

    if not TYPE_CHECKING:  # type checkers synthesize the constructor (dataclass_transform)

        def __init__(self, **values):
            cls = type(self)
            if type.__getattribute__(cls, "__bsonic_abstract__"):
                raise TypeError(f"{cls.__name__} is abstract")
            for name, spec in type.__getattribute__(cls, "__bsonic_fields__").items():
                if name in values:
                    value = values.pop(name)
                elif spec.default_factory is not None:
                    value = spec.default_factory()
                elif spec.default is not MISSING:
                    value = spec.default
                else:
                    raise TypeError(f"{cls.__name__}() is missing the field {name!r}")
                object.__setattr__(self, name, _validated(cls, name, value))
            if values:
                raise TypeError(f"{cls.__name__}() has no field {next(iter(values))!r}")

        def __setattr__(self, name, value):
            cls = type(self)
            if name in type.__getattribute__(cls, "__bsonic_fields__"):
                value = _validated(cls, name, value)
            object.__setattr__(self, name, value)

        def __getattr__(self, name):
            # Called only when the slot is empty (a field that a partial read left out) or the
            # name is no field: a full instance's reads never get here.
            if name in type.__getattribute__(type(self), "__bsonic_fields__"):
                raise FieldNotLoadedError(f"{type(self).__name__}.{name} was not read")
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

        def __repr__(self):
            cls = type(self)
            values = ", ".join(
                f"{name}={getattr(self, name)!r}" for name in type.__getattribute__(cls, "__bsonic_fields__")
            )
            return f"{cls.__name__}({values})"
