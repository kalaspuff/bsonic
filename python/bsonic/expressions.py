"""Typed paths to the fields of models, and the conditions, sorts and updates they build.

To type checkers, a field annotated ``Attr[int]`` is a descriptor: ``User.age`` is an
``Attr[int]``, ``user.age`` an ``int``, and ``user.age = ...`` takes an ``int``. At runtime the
values live in the instances' slots, and the model's metaclass answers ``User.age`` with the path.

Comparing a path builds a :class:`Condition` (``User.age >= 18``); its methods build more
conditions (``User.name.starts_with("A")``), update actions (``User.visits.increment()``) and
sort keys (``User.age.desc()``). Every value is checked against the field's type and encoded as
the field stores it when the expression is built, and equality is always ``$eq``: a value is
never read by MongoDB as an operator or a path (api.md section 4.2). ``raw_filter()``,
``raw_update()`` and ``raw_pipeline()`` are MongoDB's own language, sent as given.

Paths into embedded documents are attributes of their path (``User.address.city``), checked
against the document's class. A path's own methods come first: a field named like one
(``size``, ``min``, ``max``, ``set``) is reached by name, ``User.shirt["size"]``.
"""

from __future__ import annotations

import datetime as _datetime
import difflib
import functools
import itertools
import math
import re
import uuid as _uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableSequence, MutableSet, Sequence
from collections.abc import Set as AbstractSet
from decimal import Decimal
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Literal,
    LiteralString,
    NamedTuple,
    Protocol,
    cast,
    overload,
    override,
)

from bsonic import _core, _delete_rules
from bsonic._core import EncodedValue, Ref, ValueKind
from bsonic._schema import (
    FieldSpec,
    Invalid,
    Schema,
    TypeSpec,
    check_key,
    field_errors,
    is_pydantic,
    mask_keys,
    schema_of,
    subclasses,
)
from bsonic._utils import described, with_article
from bsonic.errors import FieldError, InvalidDocumentError, ValidationError, validation_error
from bsonic.geo import EARTH_RADIUS, Geometry, GeometryCodec, MultiPolygon, Point, Polygon
from bsonic.refs import find_unwritten
from bsonic.types import ObjectId, Regex

if TYPE_CHECKING:
    import uuid
    from datetime import datetime, timedelta

    from bsonic._schema import Chosen
    from bsonic.expr import Expression
    from bsonic.models import _Persistence

__all__ = [
    "Attr",
    "Condition",
    "F",
    "Path",
    "RawPipeline",
    "Size",
    "SortKey",
    "TextScore",
    "UpdateAction",
    "and_",
    "attr",
    "not_",
    "or_",
    "path",
    "raw_filter",
    "raw_pipeline",
    "raw_update",
    "text_score",
    "text_search",
]

_UNRESOLVED: Final[Any] = object()
#: Values of untyped paths (``F()``, ``Any`` fields): any BSON value, keys checked.
_ANY: Final = ValueKind("any")

# Where a path starts, which decides where it can be used.
_ABSOLUTE: Final = 0  # a model's field: filters, sorts and updates of that model
_RELATIVE: Final = 1  # an embedded document class's field: inside elem_match(), pull(), where()
_ELEMENT: Final = 2  # an array's element, given to the functions of elem_match(), pull(), where()
_FREE: Final = 3  # F("name"): anywhere

_ARRAYS: Final = frozenset({"list", "tuple", "set", "frozenset"})
_SETS: Final = frozenset({"set", "frozenset"})
# Operators that combine filters rather than test a value (an operator document has none).
_LOGICAL: Final = frozenset({"$and", "$or", "$nor", "$expr", "$text", "$where", "$jsonSchema", "$comment"})


# ---- what type checkers match paths with -----------------------------------------------------
#
# A path's value type is `_bsonic_value_` to type checkers only. The methods that apply to some
# types declare `self` as one of these protocols, so that `User.tags.append(["a"])` takes the
# list's elements and `User.name.append(...)` is refused (`MutableSequence` and `MutableSet` are
# invariant: a `list[str]` is not a `MutableSequence[str | int]`).


#: The ids a condition on a reference takes besides the model's instances and references (type
#: checkers know a model's id only as ``Any``; the field checks the id's type when the condition is
#: built).
type _RefId = ObjectId | str | int | uuid.UUID | bytes | Decimal | datetime


class _Value[V](Protocol):
    @property
    def _bsonic_value_(self) -> V | None: ...


class _Of[V](Protocol):
    """An operand whose values are ``V``, never ``None`` (``_Value[V]`` takes ``V | None`` too)."""

    @property
    def _bsonic_value_(self) -> V: ...


class _Elements[E](Protocol):
    @property
    def _bsonic_value_(self) -> MutableSequence[E] | tuple[E, ...] | MutableSet[E] | frozenset[E] | None: ...


class _Sequence[E](Protocol):
    @property
    def _bsonic_value_(self) -> MutableSequence[E] | tuple[E, ...] | None: ...


class _Set[E](Protocol):
    @property
    def _bsonic_value_(self) -> MutableSet[E] | frozenset[E] | None: ...


# ---- operands of aggregation expressions -------------------------------------------------------


def _expressions() -> Any:
    """The module :mod:`bsonic.expr`, which builds expressions (imported when first needed: it imports this one)."""
    from bsonic import expr

    return expr


class _Operand[T]:
    """What paths and :class:`~bsonic.Expression` share: the operators that build aggregation expressions.

    ``Order.price * Order.qty`` is an ``Expression[float]``: the overloads give the result's type
    from the operands' value types (``_Of``: never ``None``; ``_Value``: maybe ``None``, which makes
    the result maybe ``None``, as MongoDB gives null for a null operand). Operands are paths,
    expressions and constants, which become ``$literal`` values. See :mod:`bsonic.expr`.
    """

    __slots__ = ()

    if TYPE_CHECKING:

        @property
        def _bsonic_value_(self) -> T:
            """The type of the values, for type checkers (see the protocols above)."""
            raise NotImplementedError

    @overload
    def __add__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __add__(self: _Of[int], other: Decimal | _Of[Decimal], /) -> Expression[Decimal]: ...
    @overload
    def __add__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __add__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __add__(self: _Of[datetime], other: timedelta | _Of[timedelta], /) -> Expression[datetime]: ...
    @overload
    def __add__(self: _Of[timedelta], other: _Of[datetime], /) -> Expression[datetime]: ...
    @overload
    def __add__(self: _Of[timedelta], other: timedelta | _Of[timedelta], /) -> Expression[timedelta]: ...
    @overload
    def __add__(self: _Of[str], other: str | _Of[str], /) -> Expression[str]: ...
    @overload
    def __add__(self: _Value[int], other: int | _Value[int], /) -> Expression[int | None]: ...
    @overload
    def __add__(self: _Value[int], other: Decimal | _Value[Decimal], /) -> Expression[Decimal | None]: ...
    @overload
    def __add__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    @overload
    def __add__(
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /
    ) -> Expression[Decimal | None]: ...
    @overload
    def __add__(self: _Value[datetime], other: timedelta | _Value[timedelta], /) -> Expression[datetime | None]: ...
    @overload
    def __add__(self: _Value[timedelta], other: _Value[datetime], /) -> Expression[datetime | None]: ...
    @overload
    def __add__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Expression[timedelta | None]: ...
    @overload
    def __add__(self: _Value[str], other: str | _Value[str], /) -> Expression[str | None]: ...
    def __add__(self, other: Any, /) -> Expression[Any]:
        """``$add`` of numbers, a duration to a datetime or to a duration; ``$concat`` of strings."""
        return _expressions()._arithmetic("+", self, other)

    @overload
    def __radd__(self: _Of[int], other: int, /) -> Expression[int]: ...
    @overload
    def __radd__(self: _Of[int], other: Decimal, /) -> Expression[Decimal]: ...
    @overload
    def __radd__(self: _Of[float], other: float, /) -> Expression[float]: ...
    @overload
    def __radd__(self: _Of[Decimal], other: Decimal | int, /) -> Expression[Decimal]: ...
    @overload
    def __radd__(self: _Of[timedelta], other: datetime, /) -> Expression[datetime]: ...
    @overload
    def __radd__(self: _Of[timedelta], other: timedelta, /) -> Expression[timedelta]: ...
    @overload
    def __radd__(self: _Of[str], other: str, /) -> Expression[str]: ...
    @overload
    def __radd__(self: _Value[int], other: int, /) -> Expression[int | None]: ...
    @overload
    def __radd__(self: _Value[int], other: Decimal, /) -> Expression[Decimal | None]: ...
    @overload
    def __radd__(self: _Value[float], other: float, /) -> Expression[float | None]: ...
    @overload
    def __radd__(self: _Value[Decimal], other: Decimal | int, /) -> Expression[Decimal | None]: ...
    @overload
    def __radd__(self: _Value[timedelta], other: datetime, /) -> Expression[datetime | None]: ...
    @overload
    def __radd__(self: _Value[timedelta], other: timedelta, /) -> Expression[timedelta | None]: ...
    @overload
    def __radd__(self: _Value[str], other: str, /) -> Expression[str | None]: ...
    def __radd__(self, other: Any, /) -> Expression[Any]:
        """``constant + self``."""
        return _expressions()._arithmetic("r+", self, other)

    @overload
    def __sub__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __sub__(self: _Of[int], other: Decimal | _Of[Decimal], /) -> Expression[Decimal]: ...
    @overload
    def __sub__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __sub__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __sub__(self: _Of[datetime], other: datetime | _Of[datetime], /) -> Expression[timedelta]: ...
    @overload
    def __sub__(self: _Of[datetime], other: timedelta | _Of[timedelta], /) -> Expression[datetime]: ...
    @overload
    def __sub__(self: _Of[timedelta], other: timedelta | _Of[timedelta], /) -> Expression[timedelta]: ...
    @overload
    def __sub__(self: _Value[int], other: int | _Value[int], /) -> Expression[int | None]: ...
    @overload
    def __sub__(self: _Value[int], other: Decimal | _Value[Decimal], /) -> Expression[Decimal | None]: ...
    @overload
    def __sub__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    @overload
    def __sub__(
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /
    ) -> Expression[Decimal | None]: ...
    @overload
    def __sub__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Expression[timedelta | None]: ...
    @overload
    def __sub__(self: _Value[datetime], other: timedelta | _Value[timedelta], /) -> Expression[datetime | None]: ...
    @overload
    def __sub__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Expression[timedelta | None]: ...
    def __sub__(self, other: Any, /) -> Expression[Any]:
        """``$subtract`` of numbers or durations; of two datetimes, the duration between them."""
        return _expressions()._arithmetic("-", self, other)

    @overload
    def __rsub__(self: _Of[int], other: int, /) -> Expression[int]: ...
    @overload
    def __rsub__(self: _Of[int], other: Decimal, /) -> Expression[Decimal]: ...
    @overload
    def __rsub__(self: _Of[float], other: float, /) -> Expression[float]: ...
    @overload
    def __rsub__(self: _Of[Decimal], other: Decimal | int, /) -> Expression[Decimal]: ...
    @overload
    def __rsub__(self: _Of[datetime], other: datetime, /) -> Expression[timedelta]: ...
    @overload
    def __rsub__(self: _Of[timedelta], other: timedelta, /) -> Expression[timedelta]: ...
    @overload
    def __rsub__(self: _Value[int], other: int, /) -> Expression[int | None]: ...
    @overload
    def __rsub__(self: _Value[int], other: Decimal, /) -> Expression[Decimal | None]: ...
    @overload
    def __rsub__(self: _Value[float], other: float, /) -> Expression[float | None]: ...
    @overload
    def __rsub__(self: _Value[Decimal], other: Decimal | int, /) -> Expression[Decimal | None]: ...
    @overload
    def __rsub__(self: _Value[datetime], other: datetime, /) -> Expression[timedelta | None]: ...
    @overload
    def __rsub__(self: _Value[timedelta], other: timedelta, /) -> Expression[timedelta | None]: ...
    def __rsub__(self, other: Any, /) -> Expression[Any]:
        """``constant - self``."""
        return _expressions()._arithmetic("r-", self, other)

    @overload
    def __mul__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __mul__(self: _Of[int], other: Decimal | _Of[Decimal], /) -> Expression[Decimal]: ...
    @overload
    def __mul__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __mul__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __mul__(self: _Value[int], other: int | _Value[int], /) -> Expression[int | None]: ...
    @overload
    def __mul__(self: _Value[int], other: Decimal | _Value[Decimal], /) -> Expression[Decimal | None]: ...
    @overload
    def __mul__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    @overload
    def __mul__(
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /
    ) -> Expression[Decimal | None]: ...
    def __mul__(self, other: Any, /) -> Expression[Any]:
        """``$multiply`` of numbers."""
        return _expressions()._arithmetic("*", self, other)

    @overload
    def __rmul__(self: _Of[int], other: int, /) -> Expression[int]: ...
    @overload
    def __rmul__(self: _Of[int], other: Decimal, /) -> Expression[Decimal]: ...
    @overload
    def __rmul__(self: _Of[float], other: float, /) -> Expression[float]: ...
    @overload
    def __rmul__(self: _Of[Decimal], other: Decimal | int, /) -> Expression[Decimal]: ...
    @overload
    def __rmul__(self: _Value[int], other: int, /) -> Expression[int | None]: ...
    @overload
    def __rmul__(self: _Value[int], other: Decimal, /) -> Expression[Decimal | None]: ...
    @overload
    def __rmul__(self: _Value[float], other: float, /) -> Expression[float | None]: ...
    @overload
    def __rmul__(self: _Value[Decimal], other: Decimal | int, /) -> Expression[Decimal | None]: ...
    def __rmul__(self, other: Any, /) -> Expression[Any]:
        """``constant * self``."""
        return _expressions()._arithmetic("r*", self, other)

    @overload
    def __truediv__(self: _Of[int], other: Decimal | _Of[Decimal], /) -> Expression[Decimal]: ...
    @overload
    def __truediv__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __truediv__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __truediv__(self: _Value[int], other: Decimal | _Value[Decimal], /) -> Expression[Decimal | None]: ...
    @overload
    def __truediv__(
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /
    ) -> Expression[Decimal | None]: ...
    @overload
    def __truediv__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    def __truediv__(self, other: Any, /) -> Expression[Any]:
        """``$divide`` of numbers: a float (a ``Decimal`` of ``Decimal`` values), as ``/`` gives in Python."""
        return _expressions()._arithmetic("/", self, other)

    @overload
    def __rtruediv__(self: _Of[int], other: Decimal, /) -> Expression[Decimal]: ...
    @overload
    def __rtruediv__(self: _Of[Decimal], other: Decimal | int, /) -> Expression[Decimal]: ...
    @overload
    def __rtruediv__(self: _Of[float], other: float, /) -> Expression[float]: ...
    @overload
    def __rtruediv__(self: _Value[int], other: Decimal, /) -> Expression[Decimal | None]: ...
    @overload
    def __rtruediv__(self: _Value[Decimal], other: Decimal | int, /) -> Expression[Decimal | None]: ...
    @overload
    def __rtruediv__(self: _Value[float], other: float, /) -> Expression[float | None]: ...
    def __rtruediv__(self, other: Any, /) -> Expression[Any]:
        """``constant / self``."""
        return _expressions()._arithmetic("r/", self, other)

    def if_null[V](self: _Value[V], default: V | _Of[V], /) -> Expression[V]:
        """``{"$ifNull": [self, default]}``: ``default`` where the value is null or missing.

        ``Order.discount.if_null(0)`` is an ``Expression[float]`` of a ``float | None`` field: the
        default takes ``None`` out of the type. The default is checked and encoded by the value's type.
        """
        return cast("Expression[V]", _expressions()._if_null(self, default))


# ---- paths -------------------------------------------------------------------------------------


class _Each:
    """``$[]``: every element of an array (updates only)."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return "$[]"


_EACH: Final = _Each()
#: The operator that refuses an array (where a key of a value of any type is set: MongoDB would read
#: a key of digits as an index of the array, and pad it up to that index).
_NOT_AN_ARRAY: Final = ("$not", {"$type": "array"})
_NOT_A_DOCUMENT: Final = "the value that holds the key is missing, null or not a document (an array, say)"


class _Matching:
    """``$[<identifier>]``: the elements of an array that a condition matches (updates only)."""

    __slots__ = ("condition", "element")

    def __init__(self, condition: Condition, element: TypeSpec | None) -> None:
        self.condition = condition
        self.element = element

    @override
    def __repr__(self) -> str:
        return "$[…]"


type _Segment = str | _Each | _Matching


def _unwrap(spec: TypeSpec | None) -> TypeSpec | None:
    """The type of the values of ``X | None`` other than ``None``, or ``spec``."""
    while spec is not None and spec.form == "optional":
        spec = spec.inner
    return spec


def _documents_of(spec: TypeSpec | None) -> tuple[type, ...]:
    """The document classes whose fields are the fields of a path of type ``spec`` (through arrays)."""
    spec = _unwrap(spec)
    if spec is None:
        return ()
    if spec.form in _ARRAYS:
        return _documents_of(spec.element)
    if spec.form in ("document", "tagged", "union"):
        return spec.documents
    return ()


def _told_by_function(spec: TypeSpec | None) -> bool:
    """Whether ``spec`` (or its elements) is a union of documents told apart by a discriminator function."""
    spec = _unwrap(spec)
    if spec is not None and spec.form in _ARRAYS:
        spec = _unwrap(spec.element)
    return spec is not None and spec.form == "tagged" and len(spec.kind) > 4 and spec.kind[4] is not None


def _ref_target(spec: TypeSpec | None) -> type | None:
    """The model that references of ``spec`` point to (a reference, or a list, tuple or set of them; else ``None``)."""
    if spec is not None and spec.form in _ARRAYS:
        spec = _unwrap(spec.element)
    if spec is None or spec.form != "ref":
        return None
    return cast("type", spec.kind[3])  # ("ref", name, the id's kind, the model)


def _through_reference(path: Path[Any], shown: str, target: type, name: str, many: bool) -> str:
    """What ``House.owner.name`` says: a path of references has no fields, and how to reach the target's."""
    owner = path._model.__name__ if path._model is not None else "Model"
    instance = f"{owner[:1].lower()}{owner[1:]}.{path._python}{'[i]' if many else ''}.value.{name}"
    held = (
        f"the ids of the {target.__name__} documents it points to"
        if many
        else f"the id of the {target.__name__} document it points to"
    )
    return (
        f"{path!r} is {shown}, which has no fields: it holds {held}. "
        f"Filter by the {target.__name__}'s fields with {owner}.find(...).join({path!r}, {target.__name__}.{name} == "
        f"...), load {target.__name__} documents with .fetch({path!r}) and read {instance}, or use an "
        f"aggregation's lookup({path!r}, into=...)"
    )


def _secret_inside(spec: TypeSpec | None) -> str | None:
    """A ``secret=True`` field of the embedded documents that values of ``spec`` hold, at any depth.

    Its name (``"Login.password"``), or ``None``. Subclasses of the documents count: a field of a
    document class takes their instances too.
    """
    if spec is None:
        return None
    pending = list(spec.documents)
    seen: set[type] = set()
    while pending:
        cls = pending.pop()
        if cls in seen:
            continue
        seen.add(cls)
        try:
            fields = schema_of(cls).declared.values()
        except NameError:  # a subclass whose annotations name a class not defined yet: no instance yet
            continue
        for field in fields:
            if field.info.secret:
                return f"{cls.__name__}.{field.name}"
            pending.extend(field.type.documents)
        pending.extend(cls.__subclasses__())
    return None


def _secret_on(path: Path[Any], element: TypeSpec | None = None) -> FieldSpec | None:
    """The ``secret=True`` field that ``path`` is, or goes through.

    Where the documents at a step may be of several classes (a union), a secret field of any of
    them that has the name counts: the others declare it with the same type, but not as secret.
    A path of an array's element (the one given to a function in ``elem_match()``, ``pull()`` and
    ``where()``) is walked from ``element``, the element's type.
    """
    stored = path._stored
    if path._root == _ELEMENT:
        return _secret_from(element, stored)
    for depth in range(1, len(stored) + 1):
        field = _field_at(path, stored[:depth])
        if field is not None and field.info.secret:
            return field
        if depth > 1 and isinstance(segment := stored[depth - 1], str):
            for cls in _documents_of(_unwrap(_type_at(path, stored[: depth - 1]))):
                other = schema_of(cls).by_stored.get(segment)
                if other is not None and other.info.secret:
                    return other
    return None


def _secret_from(spec: TypeSpec | None, stored: tuple[_Segment, ...]) -> FieldSpec | None:
    """The ``secret=True`` field that the path ``stored``, from a value of type ``spec``, is or goes through.

    Walked as ``_walk`` walks (a dict's values and an array's elements are one segment each), along
    every class of a union.
    """
    specs = [spec]  # the types the value at the step may have
    for segment in stored:
        following: list[TypeSpec | None] = []
        for each in specs:
            base = _unwrap(each)
            if base is None:
                continue
            if (base.form in _ARRAYS and (not isinstance(segment, str) or segment.isdigit())) or base.form == "dict":
                following.append(base.element)
                continue
            if not isinstance(segment, str):
                continue
            for cls in _documents_of(base):
                field = schema_of(cls).by_stored.get(segment)
                if field is None:
                    continue
                if field.info.secret:
                    return field
                following.append(field.type)
        specs = following
    return None


def _hides(path: Path[Any], element: TypeSpec | None = None) -> bool:
    """Whether a ``repr()`` hides the values of ``path``: a secret field's, or documents that hold one.

    ``element``: the element's type, for a path of an array's element.
    """
    if _secret_on(path, element) is not None:
        return True
    spec = path._type() if path._root == _ELEMENT else _type_at(path, path._stored)
    return _secret_inside(spec) is not None


class _Hidden:
    """Stands for a secret value in reprs of conditions and updates."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return "<secret>"


#: What reprs show for the values of secret fields.
_SECRET: Final = _Hidden()


def _is_text(spec: TypeSpec) -> bool:
    return spec.form in ("str", "any") or (spec.form in ("enum", "literal") and "string" in spec.bson)


def _invalid(path: Path[Any], error: ValueError | Invalid, value: Any) -> ValidationError:
    """The :class:`~bsonic.ValidationError` of a value that the path's type refuses."""
    errors = field_errors(path._python, error, value)
    owner = path._owner()
    summary = "; ".join(f"{owner}{mask_keys(error.path)}: {error.message}" for error in errors)
    return validation_error(summary, errors)


def _refuse(path: Path[Any], message: str, value: Any = None) -> ValidationError:
    """A :class:`~bsonic.ValidationError` for the path's field."""
    return validation_error(f"{path!r}: {message}", [FieldError(path._python, message, value)])


def _no_pattern(path: Path[Any], value: Any) -> None:
    if isinstance(value, (re.Pattern, Regex)):
        raise _refuse(
            path,
            "a regular expression is not a value; match patterns with starts_with(), ends_with(), "
            "contains_text() or regex()",
        )


#: Types whose encoding is never a regular expression (no codec of their type can apply): the
#: values of ``$in`` and the like that need no check of what they encode to.
_NEVER_PATTERNS: Final = frozenset(
    {str, int, float, bool, bytes, Decimal, ObjectId, _datetime.datetime, _uuid.UUID, type(None)}
)


def _no_encoded_pattern(path: Path[Any], value: Any, encoded: Any, spec: TypeSpec | None) -> Any:
    """``encoded``, refused when a codec made a regular expression of ``value``.

    ``$in``, ``$nin``, ``$all`` and ``$pull``'s ``$in`` match a regular expression among their values
    as a pattern, so a value whose codec stores it as one would match every string its pattern
    matches: such a value is refused, as a regular expression given there is. ``spec`` is the type
    the value is encoded by (a field's own codec applies to any value).
    """
    if type(value) in _NEVER_PATTERNS and (spec is None or spec.form != "codec"):
        return encoded
    if isinstance(encoded.decode(), Regex):
        raise _refuse(
            path,
            f"{with_article(type(value).__name__)} is stored as a regular expression, which $in, $nin, $all and "
            f"$pull match "
            "as a pattern: compare such values one at a time, with == or contains() (or_() of them)",
        )
    return encoded


def _values(path: Path[Any], values: Iterable[Any], what: str) -> list[Any]:
    if isinstance(values, (str, bytes, bytearray, Mapping)) or not isinstance(values, Iterable):
        raise TypeError(f"{path!r}.{what}() takes an iterable of values, got {type(values).__name__}")
    return list(values)


def _listed(path: Path[Any], values: Iterable[Any], what: str) -> tuple[list[Any], bool]:
    """The values of a condition's array (``$in``, ``$nin``, ``$all``), and whether they are a set's.

    A set's order changes from one process to the next (the hashes of strings do), so that a
    view's pipeline and an index's partial filter are the same wherever they are declared, a set's
    values are sorted: as they compare where Python orders them strictly (strings, numbers, ids,
    dates of one kind), which costs no encoding, else by their encoded BSON (:func:`_in_order`,
    for which this returns ``True``).
    """
    kind = type(values)
    if kind is list or kind is tuple:  # the most common: no check of a set
        return list(values), False
    listed = _values(path, values, what)
    if not isinstance(values, AbstractSet):
        return listed, False
    try:
        ordered = sorted(listed)
    except (TypeError, ArithmeticError):  # documents, values of several types, or a Decimal NaN
        return listed, True
    if all(before < after for before, after in itertools.pairwise(ordered)):  # (NaN compares unordered)
        return ordered, False
    return listed, True


def _in_order(encoded: list[Any]) -> list[Any]:
    """Encoded values in an order of their own (that of their BSON), whatever the order given."""
    return sorted(encoded, key=lambda value: _core.encode({"": value}))


def _index(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"MongoDB's paths have no negative indexes, got {value}")
    return value


def _spelled(path: Path[Any]) -> str:
    """How code writes ``path`` in messages: ``Article.labels`` (``bsonic.attr(Article.labels)`` on pydantic models)."""
    model = path._model
    if model is None or path._root == _FREE or not is_pydantic(model):
        return repr(path)
    head = re.match(r"[^.\[]*", path._python)
    name = head.group() if head is not None else path._python
    return f"bsonic.attr({model.__name__}.{name}){path._python[len(name) :]}"


class Path[T](_Operand[T]):
    """A typed path to a field of a model, a value inside it, or (with :func:`F`) any key.

    Paths compare into conditions (``User.age >= 18``), and their methods build conditions,
    update actions and sort keys. ``str(path)`` is the stored path (``"address.city"``,
    ``"_id"``). Paths are immutable; ``==`` builds a condition, so paths are hashed by identity.
    """

    __slots__ = (
        "_alike",
        "_array",
        "_chooser",
        "_field",
        "_members",
        "_model",
        "_python",
        "_reads",
        "_root",
        "_scope",
        "_spec",
        "_stored",
        "_unique",
    )

    _model: type | None
    _python: str
    _stored: tuple[_Segment, ...]
    _field: FieldSpec | None
    _spec: TypeSpec | None
    _root: int
    _array: bool
    #: The path of a union told apart by a discriminator function that this path goes into a member
    #: of (``None``: none), whose parts update actions leave alone (:meth:`_writable`).
    _chooser: Path[Any] | None
    #: The unions this path goes into a part of that some of their members declare: each union's
    #: path, those members and the field's name, for the guards of update actions (:func:`_member_guard`).
    _members: tuple[tuple[Path[Any], tuple[type, ...], str], ...]
    #: What limits conditions on the path in queries of a model (:meth:`_Context.scope`): the model,
    #: the token of the model classes, and the scope. Unset until a query of a base asks.
    _scope: tuple[type, object, dict[str, Any] | None]
    #: The guard that a computed value reading the path takes (:func:`_read_guard`): ``None`` for
    #: none. Unset until a computed update reads the path.
    _reads: _ReadGuard | None
    #: The last model, a subclass of this path's, found to declare the path's field as this path's
    #: model does (:func:`check_redeclared`). Unset until a query of a subclass takes the path.
    _alike: type

    def __init__(self, model: type, name: str, stored: str, *, relative: bool = False) -> None:
        """The path of the field ``name`` of ``model``, stored as ``stored`` (models create these).

        ``relative``: ``model`` is an embedded document class, whose paths are relative to a
        document that holds it.
        """
        self._model = model
        self._python = name
        self._stored = (stored,)
        self._field = _UNRESOLVED
        self._spec = _UNRESOLVED
        self._root = _RELATIVE if relative else _ABSOLUTE
        self._array = False
        self._unique: Any = _UNRESOLVED
        self._chooser = None
        self._members = ()

    @staticmethod
    def _make(
        model: type | None,
        root: int,
        python: str,
        stored: tuple[_Segment, ...],
        field: FieldSpec | None,
        spec: TypeSpec | None,
        array: bool,
    ) -> Path[Any]:
        path: Path[Any] = object.__new__(Path)
        path._model = model
        path._python = python
        path._stored = stored
        path._field = field
        path._spec = spec
        path._root = root
        path._array = array
        path._unique = _UNRESOLVED
        path._chooser = None
        path._members = ()
        return path

    # ---- what the path is -------------------------------------------------------------------

    def _field_spec(self) -> FieldSpec | None:
        """The field the path ends at (``None`` for elements, dict values and untyped paths)."""
        field = self._field
        if field is _UNRESOLVED:
            assert self._model is not None
            field = schema_of(self._model).declared[self._python]
            self._spec = field.type
            self._field = field
        return field

    def _unique_type(self) -> Any:
        """The ``$type`` condition that equalities add for a partial unique index (``None``: none)."""
        found = self._unique
        if found is _UNRESOLVED:
            found = None
            model = self._model
            if model is not None and self._root == _ABSOLUTE and not self._positional():
                from bsonic.indexes import unique_types

                types = unique_types(model)
                if types is None:
                    return None  # the indexes are not known yet: this condition goes without
                found = types.get(".".join(str(segment) for segment in self._stored))
            self._unique = found
        return found

    def _type(self) -> TypeSpec | None:
        """The type of the path's values (``None``: untyped, any value)."""
        spec = self._spec
        if spec is _UNRESOLVED:
            self._field_spec()
            spec = self._spec
        return spec

    def _owner(self) -> str:
        """What messages put before a path of a value (``"User."``)."""
        return f"{self._model.__name__}." if self._model is not None and self._root != _FREE else ""

    def _positional(self) -> bool:
        """Whether the path names the elements an update changes (``each()``, ``where()``): a segment that is no key."""
        # (Each update and each condition a filter compiles asks: any() of a generator cost them ~130 ns.)
        for segment in self._stored:  # noqa: SIM110 - a loop: any() of a generator costs more here
            if not isinstance(segment, str):
                return True
        return False

    def _child(
        self, python: str, stored: _Segment, field: FieldSpec | None, spec: TypeSpec | None, *, through: bool = False
    ) -> Path[Any]:
        """A path inside this one; ``through``: a field of the elements of this array (any element)."""
        path = Path._make(self._model, self._root, python, (*self._stored, stored), field, spec, self._array or through)
        path._chooser = self._chooser
        path._members = self._members
        return path

    def _untyped(self, python: str, stored: str) -> Path[Any]:
        path = Path._make(self._model, self._root, python, (*self._stored, stored), None, None, self._array)
        path._chooser = self._chooser
        path._members = self._members
        return path

    def _element(self) -> Path[Any]:
        """The path of the array's elements, relative to an element (for elem_match(), pull(), where())."""
        spec = self._type()
        base = _unwrap(spec)
        if base is None or base.form == "any":
            element = None
        elif base.form in _ARRAYS:
            element = base.element
        else:
            raise TypeError(f"{self!r} is {base.name}, not a list or a set")
        return Path._make(self._model, _ELEMENT, f"{self._python}[*]", (), None, element, False)

    def _check(self, value: Any) -> Any:
        """``value`` checked by the path's type (normalized), without the field's constraints."""
        spec = self._type()
        if spec is None or spec.form == "any":
            _no_pattern(self, value)
            return value
        try:
            return spec.check(value)
        except (ValueError, Invalid) as error:
            raise _invalid(self, error, value) from None

    def _encode(self, value: Any, spec: TypeSpec | None = _UNRESOLVED) -> EncodedValue:
        """``value`` checked by the path's type (or ``spec``) and encoded as it is stored."""
        if spec is _UNRESOLVED:
            spec = self._type()
        if spec is None or spec.form == "any":
            _no_pattern(self, value)
            return _ANY.encode(value, self)
        try:
            checked = spec.check(value)
        except (ValueError, Invalid) as error:
            raise _invalid(self, error, value) from None
        return spec.encode(checked, self)

    def _encode_stored(self, value: Any, depth: int | None = None) -> EncodedValue:
        """``value`` checked by the path's type and encoded as an update stores it.

        Unlike :meth:`_encode` (what a condition compares with), the discriminator functions of the
        unions it holds check what it is stored as, as a write of an instance does. ``depth``: the
        level the value is stored at (default: the path's, :meth:`_depth`).
        """
        if depth is None:
            depth = self._depth()
        spec = self._type()
        if spec is None or spec.form == "any":
            _no_pattern(self, value)
            return _ANY.encode(value, self, depth)
        try:
            checked = spec.check(value)
        except (ValueError, Invalid) as error:
            raise _invalid(self, error, value) from None
        return spec.encode(checked, self, True, depth)

    def _depth(self) -> int:
        """The level that an update stores a value of the path at, as a write of a document counts it.

        A field of the document is at 1, and each document or array that holds the value adds one
        (``address.city``: 2; ``lines.$[].qty``: 3), so that the nesting of what an update stores
        is limited as a write of the whole document limits it (100 levels).
        """
        return max(len(self._stored), 1)

    def _element_type(self) -> TypeSpec | None:
        """The type of the elements of this array path (``None``: any value)."""
        base = _unwrap(self._type())
        return _unwrap(base.element) if base is not None and base.form in _ARRAYS else None

    def _encode_element(self, value: Any, what: str, *, stored: bool = False) -> EncodedValue:
        spec = _unwrap(self._type())
        if spec is None or spec.form == "any":
            if stored:  # an element of the array the path holds: one level below it
                _no_pattern(self, value)
                return _ANY.encode(value, self, self._depth() + 1)
            return self._encode(value, None)
        if spec.form not in _ARRAYS:
            raise TypeError(f"{self!r}.{what}() is for lists and sets; {self!r} is {spec.name}")
        element = self._element()
        return element._encode_stored(value, self._depth() + 1) if stored else element._encode(value)

    # ---- paths into values ------------------------------------------------------------------

    def __getattr__(self, name: str) -> Path[Any]:
        """The path of a field of the embedded document (``User.address.city``)."""
        if name.startswith("_"):
            raise AttributeError(name)
        return self._attribute(name)

    def _attribute(self, name: str) -> Path[Any]:
        spec = self._type()
        base = _unwrap(spec)
        if spec is None or base is None or base.form == "any":
            problem = check_key(name)
            if problem is not None:
                raise ValueError(f"{self!r}.{name}: {problem}")
            return self._untyped(f"{self._python}.{name}", name)
        classes = _documents_of(spec)
        if not classes:
            hint = _spelling_hint(self, name, _METHODS)
            target = _ref_target(base)
            if target is not None:
                raise AttributeError(_through_reference(self, spec.name, target, name, base.form in _ARRAYS))
            element = _unwrap(base.element) if base.form in _ARRAYS else base
            if element is not None and element.form == "refs":
                raise AttributeError(
                    f"{self!r} is {spec.name}, which has no fields: {self!r}.refers_to(Model) keeps the documents "
                    f"whose references point to a model, {self!r} == document (or is_in()) compares the model and "
                    "the id, "
                    "and fetch() loads what they point to"
                )
            raise AttributeError(f"{self!r} is {spec.name}, which has no fields{hint}")
        found = []
        declaring: list[type] = []
        for cls in classes:
            field = schema_of(cls).declared.get(name)
            if field is not None:
                found.append(field)
                declaring.append(cls)
        if not found:
            names = sorted({field for cls in classes for field in schema_of(cls).declared})
            if name in _OTHER_SPELLINGS:
                hint = _spelling_hint(self, name, ())
            else:
                close = difflib.get_close_matches(name, [*names, *_METHODS], n=1)
                hint = f"; did you mean {close[0]!r}?" if close else ""
            owners = " | ".join(cls.__name__ for cls in classes)
            raise AttributeError(f"{owners} has no field {name!r} ({self!r}.{name}){hint}")
        field = found[0]
        for other in found[1:]:
            if other.stored != field.stored or not _same_type(other.type, field.type):
                raise TypeError(
                    f"{self!r}.{name}: the documents of {spec.name} declare {name!r} differently; "
                    f'name it with bsonic.F("{".".join(map(str, self._stored))}.{other.stored}")'
                )
        path = self._child(f"{self._python}.{name}", field.stored, field, field.type, through=base.form in _ARRAYS)
        if _told_by_function(base):
            if path._chooser is None:  # (the outermost: only it may be set whole)
                path._chooser = self
        elif len(declaring) < len(classes) and base.form == "tagged":
            path = _of_members(self, path, tuple(declaring), name)
        return path

    # Concrete self types rather than the protocols of the methods below: pyright does not match
    # protocol self types in subscripts (`path[0]`), only in calls.
    @overload
    def __getitem__[E](self: Path[list[E]], key: int, /) -> Path[E]: ...
    @overload
    def __getitem__[E](self: Path[list[E] | None], key: int, /) -> Path[E]: ...
    @overload
    def __getitem__[E](self: Path[tuple[E, ...]], key: int, /) -> Path[E]: ...
    @overload
    def __getitem__[E](self: Path[tuple[E, ...] | None], key: int, /) -> Path[E]: ...
    @overload
    def __getitem__[V](self: Path[dict[str, V]], key: str, /) -> Path[V]: ...
    @overload
    def __getitem__[V](self: Path[dict[str, V] | None], key: str, /) -> Path[V]: ...
    @overload
    def __getitem__(self, key: int | str, /) -> Path[Any]: ...
    def __getitem__(self, key: int | str, /) -> Path[Any]:
        """An element, a dict's value, or a field by name: ``User.tags[0]``, ``User.labels["x"]``.

        A field of an embedded document is reached by its name too (``User.shirt["size"]``), for
        fields named like a method of paths.
        """
        spec = self._type()
        base = _unwrap(spec)
        if isinstance(key, bool) or not isinstance(key, (int, str)):
            raise TypeError(f"{self!r}[...] takes an int index or a str key, got {type(key).__name__}")
        if isinstance(key, int):
            index = _index(key)
            if base is None or base.form == "any":
                return self._untyped(f"{self._python}[{index}]", str(index))
            if base.form not in ("list", "tuple"):
                raise TypeError(f"{self!r} is {base.name}: only lists and tuples have indexes")
            return self._child(f"{self._python}[{index}]", str(index), None, base.element)
        problem = check_key(key)
        if problem is not None:
            raise ValueError(f"{self!r}[...]: {problem}")
        if base is None or base.form == "any":
            return self._untyped(f"{self._python}[{key!r}]", key)
        if base.form == "dict":
            return self._child(f"{self._python}[{key!r}]", key, None, base.element)
        if _documents_of(base) and base.form not in _ARRAYS:
            return self._attribute(key)
        raise TypeError(f"{self!r} is {base.name}: only dicts have keys")

    # Not iterable, and no container: `x in User.tags` would iterate `__getitem__` forever. Use
    # contains() and is_in().
    __iter__: ClassVar[None] = None  # type: ignore[assignment]
    __contains__: ClassVar[None] = None  # type: ignore[assignment]

    def each[E](self: _Sequence[E]) -> Path[E]:
        """Every element of the array, in an update: ``Order.lines.each().qty.increment()`` (``$[]``)."""
        path = _path(self)
        base = _unwrap(path._type())
        if base is not None and base.form not in ("list", "tuple", "any"):
            raise TypeError(f"{path!r} is {base.name}: each() is for lists")
        element = base.element if base is not None and base.form != "any" else None
        return path._child(f"{path._python}.each()", _EACH, None, element)

    def where[E](self: _Sequence[E], condition: Condition | bool | Callable[[Path[E]], Condition | bool]) -> Path[E]:
        """The elements that ``condition`` matches, in an update (``$[<identifier>]`` with an array filter).

        ``Order.lines.where(Line.sku == "x").qty.set(0)``; for arrays of values, a function of the
        element: ``User.tags.where(lambda tag: tag == "old").set("new")``.
        """
        path = _path(self)
        element = path._element()
        matched = _matching(element, condition, "where")
        _compile(matched, _Context(None).inside(element._type(), "l"))  # refuse bad paths now
        return path._child(f"{path._python}.where(…)", _Matching(matched, element._type()), None, element._type())

    # ---- conditions -------------------------------------------------------------------------

    @overload  # type: ignore[override]
    def __eq__(self: _Value[Decimal], other: Decimal | int | None, /) -> Condition: ...  # pyrefly: ignore[bad-override]
    @overload
    def __eq__[M](self: Path[Ref[M]], other: M | Ref[M] | _RefId, /) -> Condition: ...
    @overload
    def __eq__[M](self: Path[Ref[M] | None], other: M | Ref[M] | _RefId | None, /) -> Condition: ...
    @overload  # a reference to one of several models (ADR 0056): a reference, or an instance of one (of
    # any model: mypy solves no union against a union; the runtime refuses an instance of another)
    def __eq__[R: Ref[Any]](self: Path[R], other: R | _Persistence, /) -> Condition: ...
    @overload
    def __eq__[R: Ref[Any]](self: Path[R | None], other: R | _Persistence | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __eq__(self, other: T | _Value[T] | None, /) -> Condition: ...
    def __eq__(self, other: Any, /) -> Condition:  # pyright: ignore[reportIncompatibleMethodOverride]
        """``{path: {"$eq": value}}``: ``None`` matches null and missing; a set matches any order.

        Of another path or an expression, ``{"$expr": {"$eq": [...]}}``, where null and missing are equal.
        """
        if isinstance(other, _Operand):
            return _expressions()._comparison("$eq", self, other)
        if other is None:
            return _Field(self, (("$eq", None),))
        try:
            return self._equal(other)
        except ValidationError as error:
            raise self._holds(error, (other,), "contains", "") from None

    def _equal(self, other: Any) -> Condition:
        base = _unwrap(self._type())
        if base is not None and base.form in _SETS:
            checked = self._check(other)
            element = self._element()
            elements = [
                _no_encoded_pattern(self, item, element._encode(item), _unwrap(element._type())) for item in checked
            ]
            if not elements:
                return _Field(self, (("$size", 0),))
            # $size counts what the field stores: every element, though several NaNs, which MongoDB
            # compares equal, are one element of $all (in an order of their own, as a set has none).
            return _Field(self, (("$size", len(elements)), ("$all", _in_order(list(dict.fromkeys(elements))))))
        typed = self._unique_type()
        if typed is not None and (base is None or base.form not in _ARRAYS):
            # So that the query planner can use the field's partial unique index (of an array, its
            # elements' types: an array value has none of them).
            return _Field(self, (("$eq", self._encode(other)), ("$type", typed)))
        if base is not None and base.form == "tagged" and self._field is not None and self._field.chosen is not None:
            # Its stored form cannot tell the member: an upsert's insert checks it as given (pinned_values()).
            return _Equal(self, (("$eq", self._encode(other)),), other)
        return _Field(self, (("$eq", self._encode(other)),))

    @overload  # type: ignore[override]
    def __ne__(self: _Value[Decimal], other: Decimal | int | None, /) -> Condition: ...  # pyrefly: ignore[bad-override]
    @overload
    def __ne__[M](self: Path[Ref[M]], other: M | Ref[M] | _RefId, /) -> Condition: ...
    @overload
    def __ne__[M](self: Path[Ref[M] | None], other: M | Ref[M] | _RefId | None, /) -> Condition: ...
    @overload  # a reference to one of several models (ADR 0056): a reference, or an instance of one (of
    # any model: mypy solves no union against a union; the runtime refuses an instance of another)
    def __ne__[R: Ref[Any]](self: Path[R], other: R | _Persistence, /) -> Condition: ...
    @overload
    def __ne__[R: Ref[Any]](self: Path[R | None], other: R | _Persistence | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __ne__(self, other: T | _Value[T] | None, /) -> Condition: ...
    def __ne__(self, other: Any, /) -> Condition:  # pyright: ignore[reportIncompatibleMethodOverride]
        """``{path: {"$ne": value}}``, which also matches documents without the field.

        Of another path or an expression, ``{"$expr": {"$ne": [...]}}``, where null and missing are equal.
        """
        if isinstance(other, _Operand):
            return _expressions()._comparison("$ne", self, other)
        if other is None:
            return _Field(self, (("$ne", None),))
        base = _unwrap(self._type())
        try:
            if base is not None and base.form in _SETS:
                return _Not(self._equal(other))
            return _Field(self, (("$ne", self._encode(other)),))
        except ValidationError as error:
            raise self._holds(error, (other,), "contains", "~") from None

    __hash__ = object.__hash__

    def _compare(self, operator: str, other: Any) -> Condition:
        if isinstance(other, _Operand):
            return _expressions()._comparison(operator, self, other)
        if other is None:
            raise TypeError(f"{self!r} {operator} None: compare with None by == None, or use exists()")
        return _Field(self, ((operator, self._encode(other)),))

    @overload
    def __lt__(self: _Value[Decimal], other: Decimal | int, /) -> Condition: ...
    @overload
    def __lt__(self: _Value[Decimal], other: _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __lt__(self, other: T | _Value[T], /) -> Condition: ...
    def __lt__(self, other: Any, /) -> Condition:
        """``{path: {"$lt": value}}``; of another path or an expression, ``$expr`` (both must have a value)."""
        return self._compare("$lt", other)

    @overload
    def __le__(self: _Value[Decimal], other: Decimal | int, /) -> Condition: ...
    @overload
    def __le__(self: _Value[Decimal], other: _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __le__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __le__(self, other: T | _Value[T], /) -> Condition: ...
    def __le__(self, other: Any, /) -> Condition:
        """``{path: {"$lte": value}}``; of another path or an expression, ``$expr`` (both must have a value)."""
        return self._compare("$lte", other)

    @overload
    def __gt__(self: _Value[Decimal], other: Decimal | int, /) -> Condition: ...
    @overload
    def __gt__(self: _Value[Decimal], other: _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __gt__(self, other: T | _Value[T], /) -> Condition: ...
    def __gt__(self, other: Any, /) -> Condition:
        """``{path: {"$gt": value}}``; of another path or an expression, ``$expr`` (both must have a value)."""
        return self._compare("$gt", other)

    @overload
    def __ge__(self: _Value[Decimal], other: Decimal | int, /) -> Condition: ...
    @overload
    def __ge__(self: _Value[Decimal], other: _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[float], other: _Value[float], /) -> Condition: ...
    @overload
    def __ge__(self, other: T | _Value[T], /) -> Condition: ...
    def __ge__(self, other: Any, /) -> Condition:
        """``{path: {"$gte": value}}``; of another path or an expression, ``$expr`` (both must have a value)."""
        return self._compare("$gte", other)

    @overload
    def between(self: _Value[Decimal], low: Decimal | int, high: Decimal | int) -> Condition: ...
    @overload
    def between(self, low: T, high: T) -> Condition: ...
    def between(self, low: Any, high: Any) -> Condition:
        """``low <= path <= high``: ``{path: {"$gte": low, "$lte": high}}``."""
        if low is None or high is None:
            raise TypeError(f"{self!r}.between() takes two values, not None")
        return _Field(self, (("$gte", self._encode(low)), ("$lte", self._encode(high))))

    @overload
    def is_in[M](self: Path[Ref[M]], values: Iterable[M | Ref[M] | _RefId]) -> Condition: ...
    @overload
    def is_in[M](self: Path[Ref[M] | None], values: Iterable[M | Ref[M] | _RefId | None]) -> Condition: ...
    @overload
    def is_in(self, values: Iterable[T | None]) -> Condition: ...
    def is_in(self, values: Iterable[Any]) -> Condition:
        """``{path: {"$in": [...]}}``: equals one of ``values``.

        No values match nothing; ``None`` matches null and missing. A list keeps its order, and a
        set's values are sorted, so that the condition is the same in every process.
        """
        return _Field(self, (("$in", self._candidates(values, "is_in")),))

    @overload
    def not_in[M](self: Path[Ref[M]], values: Iterable[M | Ref[M] | _RefId]) -> Condition: ...
    @overload
    def not_in[M](self: Path[Ref[M] | None], values: Iterable[M | Ref[M] | _RefId | None]) -> Condition: ...
    @overload
    def not_in(self, values: Iterable[T | None]) -> Condition: ...
    def not_in(self, values: Iterable[Any]) -> Condition:
        """``{path: {"$nin": [...]}}``: equals none of ``values`` (also matches documents without the field)."""
        return _Field(self, (("$nin", self._candidates(values, "not_in")),))

    def _candidates(self, values: Iterable[Any], what: str) -> list[Any]:
        base = _unwrap(self._type())
        if base is not None and base.form in _SETS:
            raise TypeError(
                f"{self!r} is {base.name}: a set's stored order is not its own, so {what}() of sets cannot match; "
                "compare with ==, contains_all() or contains_any()"
            )
        spec = _unwrap(self._type())
        given, unordered = _listed(self, values, what)
        try:
            encoded = [
                None if value is None else _no_encoded_pattern(self, value, self._encode(value), spec)
                for value in given
            ]
        except ValidationError as error:
            raise self._holds(error, given, "contains_any", "~" if what == "not_in" else "") from None
        return _in_order(encoded) if unordered else encoded

    def _holds(self, error: ValidationError, values: Sequence[Any], method: str, negation: str) -> ValidationError:
        """``error``, pointing at ``method`` when this is an array compared with its elements (the error path only).

        MongoDB reads ``{"labels": "featured"}`` on an array as "holds it": code written for
        filters of dicts compares a list field with one element (``==``) or a few (``is_in()``),
        which bsonic refuses, as a value read as something else would be. When every value is
        valid as an element, the error names the condition that says so (``contains()``,
        ``contains_any()``; ``negation`` is ``"~"`` for ``!=`` and ``not_in()``).
        """
        base = _unwrap(self._type())
        if base is None or base.form not in _ARRAYS:
            return error
        element = self._element()
        try:
            for value in values:
                if value is not None:
                    element._check(value)
        except (ValidationError, TypeError, ValueError):
            return error
        path = _spelled(self)
        if method == "contains":
            holds = "does not hold it" if negation else "holds it"
            hint = f"to match documents whose {self!r} {holds}, use {negation}{path}.contains(value)"
        elif negation:
            hint = f"to match documents whose {self!r} holds none of them, use ~{path}.contains_any(values)"
        else:
            hint = (
                f"to match documents whose {self!r} holds one of them, use {path}.contains_any(values) "
                "(every one of them: contains_all(values))"
            )
        return validation_error(f"{error}; {hint}", error.errors)

    def exists(self) -> Condition:
        """``{path: {"$exists": true}}``: the document has the field (even null)."""
        return _Field(self, (("$exists", True),))

    def not_exists(self) -> Condition:
        """``{path: {"$exists": false}}``: the document has no such field."""
        return _Field(self, (("$exists", False),))

    def refers_to(self, *models: type) -> Condition:
        """``{path.model: {"$in": [...]}}``: the reference points to a document of one of ``models``.

        For a field of references to one of several models (``Ref[Post] | Ref[Photo]``, optional, or
        a list, tuple or set of them: any of its references), by the names they store
        (``Comment.target.refers_to(Post)``). Compare the references themselves (``==``,
        ``is_in()``) for the model and the id at once.

        Raises:
            TypeError: The path does not hold references to one of several models, or a model is
                not one of its union's.
        """
        from bsonic._schema import _literal_spec

        spec = _unwrap(self._type())
        many = spec is not None and spec.form in _ARRAYS
        if many:
            assert spec is not None
            spec = _unwrap(spec.element)
        if spec is None or spec.form != "refs":
            shown = "an untyped value" if spec is None else spec.name
            raise TypeError(
                f"{self!r}.refers_to() is for references to one of several models (Attr[Ref[Post] | Ref[Photo]]), and "
                f"{self!r} holds {shown}"
            )
        if not models:
            raise TypeError(f"{self!r}.refers_to() takes the models to keep the references of ({spec.name})")
        names: dict[type, str] = {cast("type", model): cast("str", stored) for stored, _, model in spec.kind[2]}
        wanted: list[str] = []
        for model in models:
            stored = names.get(model) if isinstance(model, type) else None
            if stored is None:
                shown = model.__name__ if isinstance(model, type) else repr(model)
                raise TypeError(
                    f"{self!r}.refers_to({shown}): {self!r} holds {spec.name}, whose references point to "
                    f"{' or '.join(model.__name__ for model in names)}"
                )
            if stored not in wanted:
                wanted.append(stored)
        kind = _literal_spec(tuple(wanted), f"{self!r}.refers_to()")
        model_path = Path._make(
            self._model,
            self._root,
            f"{self._python}.model",
            (*self._stored, "model"),
            None,
            kind,
            self._array or many,
        )
        return model_path == wanted[0] if len(wanted) == 1 else model_path.is_in(wanted)

    def contains[E](self: _Elements[E], value: E) -> Condition:
        """``{path: {"$eq": value}}`` on an array: an element equals ``value``."""
        path = _path(self)
        encoded = path._encode_element(value, "contains")
        typed = path._unique_type() if value is not None else None
        from bsonic.indexes import NON_EMPTY

        if typed == NON_EMPTY:  # elements of any type: the index takes the arrays with a first element
            return _And((_Field(path, (("$eq", encoded),)), _NonEmpty(path)))
        if typed is not None:  # so that the query planner can use the array's partial unique index
            return _Field(path, (("$eq", encoded), ("$type", typed)))
        return _Field(path, (("$eq", encoded),))

    def contains_all[E](self: _Elements[E], values: Iterable[E]) -> Condition:
        """``{path: {"$all": [...]}}``: the array has every one of ``values``."""
        path = _path(self)
        given, unordered = _listed(path, values, "contains_all")
        items = [
            _no_encoded_pattern(path, value, path._encode_element(value, "contains_all"), path._element_type())
            for value in given
        ]
        if unordered:
            items = _in_order(items)
        if not items:
            raise ValueError(
                f"{path!r}.contains_all() needs at least one value (MongoDB's $all of none matches nothing)"
            )
        return _Field(path, (("$all", items),))

    def contains_any[E](self: _Elements[E], values: Iterable[E]) -> Condition:
        """``{path: {"$in": [...]}}`` on an array: some element equals one of ``values``."""
        path = _path(self)
        given, unordered = _listed(path, values, "contains_any")
        items = [
            _no_encoded_pattern(path, value, path._encode_element(value, "contains_any"), path._element_type())
            for value in given
        ]
        if unordered:
            items = _in_order(items)
        return _Field(path, (("$in", items),))

    def size(self: _Elements[Any]) -> Size:
        """The array's length, to compare with a number: ``User.tags.size() > 2``."""
        path = _path(self)
        base = _unwrap(path._type())
        if base is not None and base.form not in (*_ARRAYS, "any"):
            raise TypeError(f"{path!r} is {base.name}: size() is for lists and sets")
        return Size(path)

    def elem_match[E](
        self: _Elements[E], *conditions: Condition | bool | Callable[[Path[E]], Condition | bool]
    ) -> Condition:
        """``{path: {"$elemMatch": ...}}``: one element satisfies every condition.

        Conditions use the paths of the element's document class (``Order.lines.elem_match(
        Line.sku == "x", Line.qty >= 2)``), or a function of the element
        (``User.tags.elem_match(lambda tag: (tag >= "a") & (tag < "b"))``).
        """
        path = _path(self)
        if not conditions:
            raise ValueError(f"{path!r}.elem_match() needs at least one condition")
        element = path._element()
        parts = [_matching(element, condition, "elem_match") for condition in conditions]
        inner = _Context(None).inside(element._type())
        for part in parts:
            _compile(part, inner)  # refuse what conditions on an element cannot be ($expr) now
        if any(part is _NOTHING for part in parts):  # every condition, one of them or_(): no element
            parts = [_NOTHING]
        return _ElemMatch(path, tuple(parts), element._type())

    def starts_with(self: _Value[str], text: str, *, ignore_case: bool = False) -> Condition:
        """``$regex`` of the escaped ``text`` anchored at the start (the form for user input).

        Only a case-sensitive ``starts_with()`` uses an index well.
        """
        return _path(self)._text("starts_with", text, "^{}", ignore_case)

    def ends_with(self: _Value[str], text: str, *, ignore_case: bool = False) -> Condition:
        """``$regex`` of the escaped ``text`` anchored at the end."""
        return _path(self)._text("ends_with", text, "{}\\z", ignore_case)

    def contains_text(self: _Value[str], text: str, *, ignore_case: bool = False) -> Condition:
        """``$regex`` of the escaped ``text``: the value contains it."""
        return _path(self)._text("contains_text", text, "{}", ignore_case)

    def regex(
        self: _Value[str],
        pattern: LiteralString,
        *,
        ignore_case: bool = False,
        multiline: bool = False,
        dot_all: bool = False,
        verbose: bool = False,
    ) -> Condition:
        """``{path: {"$regex": pattern}}`` (MongoDB's PCRE2).

        ``pattern`` is a ``LiteralString``: a pattern built from user input could match more than
        meant, or backtrack for long; use :meth:`starts_with`, :meth:`ends_with` or
        :meth:`contains_text` for user input.
        """
        path = _path(self)
        if not isinstance(pattern, str):
            raise TypeError(f"{path!r}.regex() takes a str pattern, got {type(pattern).__name__}")
        path._text_field("regex")
        if "\0" in pattern:
            raise ValueError(f"{path!r}.regex(): patterns cannot hold NUL characters")
        flags = "".join(
            flag for flag, wanted in (("i", ignore_case), ("m", multiline), ("s", dot_all), ("x", verbose)) if wanted
        )
        operators: tuple[tuple[str, Any], ...] = (("$regex", pattern),)
        if flags:
            operators += (("$options", flags),)
        return _Field(path, operators)

    def _text_field(self, what: str) -> None:
        base = _unwrap(self._type())
        if base is not None and not _is_text(base):
            raise TypeError(f"{self!r} is {base.name}: {what}() is for str fields")

    def _text(self, what: str, text: str, template: str, ignore_case: bool) -> Condition:
        if not isinstance(text, str):
            raise TypeError(f"{self!r}.{what}() takes a str, got {type(text).__name__}")
        self._text_field(what)
        if "\0" in text:
            raise ValueError(f"{self!r}.{what}(): the text cannot hold NUL characters")
        operators: tuple[tuple[str, Any], ...] = (("$regex", template.format(re.escape(text))),)
        if ignore_case:
            operators += (("$options", "i"),)
        return _Field(self, operators)

    # ---- geospatial conditions --------------------------------------------------------------

    def near(
        self: _Value[Geometry],
        point: Point,
        *,
        min_distance: float | None = None,
        max_distance: float | None = None,
    ) -> Condition:
        """The documents whose geometry is within the distances of ``point``, nearest first (``$near``).

        Distances are in meters, on the sphere. MongoDB orders the results by distance (a
        ``sort()`` replaces that order) and needs a 2dsphere index of the field
        (``bsonic.Index(bsonic.geosphere("location"))``).

        A query has one ``near()``, at the top of its filter or under ``&``: never under ``|`` or
        ``~``, in ``elem_match()``, beside ``bsonic.text_search()``, in a ``count()`` or a
        ``join()`` (which MongoDB sends as an aggregation, where ``$near`` is refused), or in pages
        without a ``sort()``. On a field of points, :meth:`within_distance` finds the same
        documents as ``max_distance=``, without the order, and goes in all of those (for
        ``min_distance=``, ``(path != None) & ~path.within_distance(...)``: ``~`` alone also
        matches the documents without the field). On lines and polygons it does not: ``near()`` finds a shape that
        comes within the distance, ``within_distance()`` only one that lies entirely inside it;
        count or aggregate those with a ``$geoNear`` stage
        (``aggregate().stage(bsonic.raw_pipeline([{"$geoNear": ...}, ...]))``).

        Raises:
            TypeError: The field holds no :mod:`bsonic.geo` values, or ``point`` is no ``geo.Point``.
            ValueError: A distance that is negative, not finite or an int too large for a float, or
                a ``min_distance`` above the ``max_distance``.
        """
        path = _path(self)
        path._geo_field("near")
        if not isinstance(point, Point):
            raise TypeError(f"{path!r}.near() takes a geo.Point, got {type(point).__name__}")
        near: dict[str, Any] = {"$geometry": point.to_geojson()}
        low = _distance(path, "near", "min_distance", min_distance)
        high = _distance(path, "near", "max_distance", max_distance)
        if low is not None and high is not None and low > high:
            raise ValueError(f"{path!r}.near(): min_distance={low} is above max_distance={high}")
        if low is not None:
            near["$minDistance"] = low
        if high is not None:
            near["$maxDistance"] = high
        return _Near(path, (("$near", near),))

    def within(self: _Value[Geometry], area: Polygon | MultiPolygon) -> Condition:
        """The documents whose geometry lies entirely inside ``area`` (``$geoWithin`` of a ``$geometry``).

        Edges are the shortest paths on the sphere (great circles), as MongoDB reads them. Works
        without an index; a 2dsphere index of the field makes it fast.

        Raises:
            TypeError: The field holds no :mod:`bsonic.geo` values, or ``area`` is no ``geo.Polygon``
                or ``geo.MultiPolygon``.
        """
        path = _path(self)
        path._geo_field("within")
        if not isinstance(area, (Polygon, MultiPolygon)):
            raise TypeError(f"{path!r}.within() takes a geo.Polygon or a geo.MultiPolygon, got {type(area).__name__}")
        return _Field(path, (("$geoWithin", {"$geometry": area.to_geojson()}),))

    def within_distance(self: _Value[Geometry], center: Point, distance: float) -> Condition:
        """The documents whose geometry lies within ``distance`` meters of ``center`` (``$centerSphere``).

        The distance is on the sphere of MongoDB's radius of the earth (``bsonic.geo.EARTH_RADIUS``,
        6,378.1 km), sent as an angle in radians. Unlike :meth:`near`, it keeps the query's order,
        combines with ``|`` and ``~``, and counts. A line or a polygon must lie entirely inside the
        circle, where ``near()`` finds one that comes within the distance: the two find the same
        documents on fields of points only.

        Raises:
            TypeError: The field holds no :mod:`bsonic.geo` values, or ``center`` is no ``geo.Point``.
            ValueError: A distance that is negative, not finite or an int too large for a float.
        """
        path = _path(self)
        path._geo_field("within_distance")
        if not isinstance(center, Point):
            raise TypeError(f"{path!r}.within_distance() takes a geo.Point, got {type(center).__name__}")
        meters = _distance(path, "within_distance", "distance", distance)
        assert meters is not None
        sphere = [list(center.coordinates), meters / EARTH_RADIUS]
        return _Field(path, (("$geoWithin", {"$centerSphere": sphere}),))

    def intersects(self: _Value[Geometry], geometry: Geometry) -> Condition:
        """The documents whose geometry shares a point with ``geometry`` (``$geoIntersects``).

        Raises:
            TypeError: The field holds no :mod:`bsonic.geo` values, or ``geometry`` is no
                :mod:`bsonic.geo` value.
        """
        path = _path(self)
        path._geo_field("intersects")
        if not isinstance(geometry, Geometry):
            raise TypeError(f"{path!r}.intersects() takes a bsonic.geo geometry, got {type(geometry).__name__}")
        return _Field(path, (("$geoIntersects", {"$geometry": geometry.to_geojson()}),))

    def _geo_field(self, what: str) -> None:
        spec = _unwrap(self._type())
        if spec is None or spec.form == "any":
            return
        kind = spec.kind
        if isinstance(kind, tuple) and kind[0] == "codec" and isinstance(kind[3], GeometryCodec):
            return
        raise TypeError(
            f"{self!r} is {spec.name}: {what}() is for fields of bsonic.geo values (geo.Point, geo.Polygon, ..., "
            "geo.Geometry)"
        )

    # ---- sorting ----------------------------------------------------------------------------

    def asc(self) -> SortKey:
        """Sorts by the path, smallest first (a bare path sorts so too)."""
        return SortKey(self, 1)

    def desc(self) -> SortKey:
        """Sorts by the path, largest first."""
        return SortKey(self, -1)

    # ---- update actions ---------------------------------------------------------------------

    @overload
    def set(self: _Value[Decimal], value: Decimal | int | _Of[Decimal] | _Of[int], /) -> UpdateAction: ...
    @overload
    def set(self, value: T | _Of[T], /) -> UpdateAction: ...
    def set(self, value: Any, /) -> UpdateAction:
        """``$set``: the value, validated by the field's type, constraints and validators.

        ``set(None)`` of a field that leaves ``None`` out of the document (``store_none=False``)
        is a ``$unset``. Of another path or an expression (``Order.total.set(Order.price *
        Order.qty)``), MongoDB computes the value from the document: the update is sent as a
        pipeline, the field's type must hold the expression's values, and its bounds become guards.
        """
        if isinstance(value, _Operand):
            return _expressions()._set(self, value)
        if value is None:
            field = self._field_spec()
            if field is not None and field.omit_none:
                self._validated(value, "set")
                return self.remove()
        action = UpdateAction(
            "$set",
            self,
            self._validated(value, "set"),
            self._key_room(self._parent_guard(), "set"),
            self._unwritten_in([value], False),
        )
        field = self._field  # resolved by _validated()
        if field is not None and field.paired:
            action._given = value  # a union whose member a field chooses, or that field: compile_update() pairs them
            if field.chosen is not None and isinstance(value, Mapping):
                action._value = _Unchosen(value, action._value)
        return action

    @overload
    def set_on_insert(self: _Value[Decimal], value: Decimal | int, /) -> UpdateAction: ...
    @overload
    def set_on_insert(self, value: T, /) -> UpdateAction: ...
    def set_on_insert(self, value: Any, /) -> UpdateAction:
        """``$setOnInsert``: the value, when an upsert inserts the document."""
        if value is None:
            field = self._field_spec()
            if field is not None and field.omit_none:
                raise _refuse(
                    self,
                    "set_on_insert(None) of a field that leaves None out of the document (store_none=False) has "
                    "nothing to insert: an upsert leaves the field out, and reads give None",
                )
        action = UpdateAction(
            "$setOnInsert", self, self._validated(value, "set_on_insert"), None, self._unwritten_in([value], False)
        )
        field = self._field
        if field is not None and field.paired:
            action._given = value
            if field.chosen is not None and isinstance(value, Mapping):
                action._value = _Unchosen(value, action._value)
        return action

    def remove(self) -> UpdateAction:
        """``$unset``: removes the field; reads give its default (or ``None``) then.

        Refused for required fields (documents without them could not be read), array elements
        (MongoDB leaves a null: use ``pull()``), and dict keys of a dict with a minimum length.
        """
        self._writable("remove")
        if len(self._stored) > 1:
            holder, holder_type = _walk(self, self._stored[:-1])
            holder_type = _unwrap(holder_type)
            if holder_type is not None and holder_type.form in _ARRAYS:
                raise _refuse(self, "remove() of an array element leaves a null in the array; use pull()")
            if holder_type is not None and holder_type.form == "dict" and holder is not None and holder.info.min_length:
                raise _refuse(self, f"remove() could leave fewer keys than min_length={holder.info.min_length}")
        field = self._field_spec()
        if field is not None and field.missing[0] == "required":
            raise _refuse(self, "the field is required: documents without it could not be read")
        return UpdateAction("$unset", self, "", self._parent_guard())

    @overload
    def increment(self: _Value[timedelta], amount: timedelta, /) -> UpdateAction: ...
    @overload
    def increment(self: _Value[int], amount: int = 1, /) -> UpdateAction: ...
    @overload
    def increment(self: _Value[float], amount: float = 1, /) -> UpdateAction: ...
    @overload
    def increment(self: _Value[Decimal], amount: Decimal | int = 1, /) -> UpdateAction: ...
    def increment(self, amount: Any = 1, /) -> UpdateAction:
        """``$inc``: adds ``amount`` (a missing field counts as 0).

        A bound that the new value must keep (``le=``, or ``ge=`` for a negative amount) is
        checked by a guard in the update's filter.
        """
        return self._increment(amount, negate=False, what="increment")

    @overload
    def decrement(self: _Value[timedelta], amount: timedelta, /) -> UpdateAction: ...
    @overload
    def decrement(self: _Value[int], amount: int = 1, /) -> UpdateAction: ...
    @overload
    def decrement(self: _Value[float], amount: float = 1, /) -> UpdateAction: ...
    @overload
    def decrement(self: _Value[Decimal], amount: Decimal | int = 1, /) -> UpdateAction: ...
    def decrement(self, amount: Any = 1, /) -> UpdateAction:
        """``$inc`` of ``-amount``; ``ge=0`` adds the guard ``{path: {"$gte": amount}}``."""
        return self._increment(amount, negate=True, what="decrement")

    @overload
    def add[E](self: _Set[E], values: Iterable[E], /) -> UpdateAction: ...
    @overload
    def add(self: _Value[timedelta], amount: timedelta, /) -> UpdateAction: ...
    @overload
    def add(self: _Value[int], amount: int, /) -> UpdateAction: ...
    @overload
    def add(self: _Value[float], amount: float, /) -> UpdateAction: ...
    @overload
    def add(self: _Value[Decimal], amount: Decimal | int, /) -> UpdateAction: ...
    def add(self, values: Any, /) -> UpdateAction:
        """``$addToSet`` with ``$each`` on a set field; ``$inc`` on a number."""
        base = _unwrap(self._type())
        if base is not None and base.form in _SETS:
            self._writable("add")
            given = _values(self, values, "add")
            items = self._new_elements(given, "add")
            return UpdateAction(
                "$addToSet",
                self,
                {"$each": items},
                self._key_room(
                    self._created_guard(len(items), self._grow_guard(len(items), "add")) or self._parent_guard(), "add"
                ),
                self._unwritten_in(given, True),
            )
        return self._increment(values, negate=False, what="add")

    def add_to_set[E](self: _Sequence[E], values: Iterable[E], /) -> UpdateAction:
        """``$addToSet`` with ``$each``: adds each of ``values`` that the list lacks (those it has stay as they are).

        ``User.tags.add_to_set(["a", "b"])``: a list that stays free of duplicates without a read.
        It takes an iterable, as ``append()`` and a set's ``add()`` do; each value is checked by the
        element's type, as ``push()`` checks it. Set fields take ``add()``.
        """
        path = _path(self)
        path._writable("add_to_set")
        base = _unwrap(path._type())
        if base is not None and base.form in _SETS:
            raise TypeError(f"{path!r} is {base.name}: use add() and discard() on sets")
        if base is not None and base.form not in ("list", "tuple", "any"):
            raise TypeError(f"{path!r} is {base.name}: add_to_set() is for lists")
        given = _values(path, values, "add_to_set")
        items = path._new_elements(given, "add_to_set")
        field = path._field_spec()
        if field is not None and field.info.min_length:
            # $addToSet stores each distinct value once (BSON equality: field order counts).
            distinct = len({_core.encode({"": item}) for item in items})
        else:
            distinct = len(items)  # (only min_length= asks how many it stores)
        return UpdateAction(
            "$addToSet",
            path,
            {"$each": items},
            path._key_room(
                path._created_guard(distinct, path._grow_guard(len(items), "add_to_set")) or path._parent_guard(),
                "add_to_set",
            ),
            path._unwritten_in(given, True),
        )

    def discard[E](self: _Set[E], values: Iterable[E], /) -> UpdateAction:
        """``$pull`` with ``$in``: removes ``values`` from a set field (those it has)."""
        path = _path(self)
        path._writable("discard")
        path._shrinkable("discard")
        items = [
            _no_encoded_pattern(path, value, path._encode_element(value, "discard"), path._element_type())
            for value in _values(path, values, "discard")
        ]
        return UpdateAction("$pull", path, {"$in": items}, path._parent_guard())

    @overload
    def mul(self: _Value[int], factor: int, /) -> UpdateAction: ...
    @overload
    def mul(self: _Value[float], factor: float, /) -> UpdateAction: ...
    @overload
    def mul(self: _Value[Decimal], factor: Decimal | int, /) -> UpdateAction: ...
    def mul(self, factor: Any, /) -> UpdateAction:
        """``$mul``: multiplies the number by ``factor`` (refused for fields with bounds: no guard can bound it)."""
        self._writable("mul")
        base = self._number("mul")
        field = self._field_spec()
        if field is not None and any(bound is not None for bound in _bounds(field)):
            raise _refuse(self, "mul() of a field with bounds (ge=, gt=, le=, lt=) cannot be checked; set() the value")
        return UpdateAction("$mul", self, self._encode(factor, base), self._key_room(self._parent_guard(), "mul"))

    @overload
    def min(self: _Value[Decimal], value: Decimal | int, /) -> UpdateAction: ...
    @overload
    def min(self, value: T, /) -> UpdateAction: ...
    def min(self, value: Any, /) -> UpdateAction:
        """``$min``: sets the field to ``value`` if it is smaller than the stored value."""
        return UpdateAction("$min", self, self._validated(value, "min"), self._key_room(self._parent_guard(), "min"))

    @overload
    def max(self: _Value[Decimal], value: Decimal | int, /) -> UpdateAction: ...
    @overload
    def max(self, value: T, /) -> UpdateAction: ...
    def max(self, value: Any, /) -> UpdateAction:
        """``$max``: sets the field to ``value`` if it is larger than the stored value."""
        return UpdateAction("$max", self, self._validated(value, "max"), self._key_room(self._parent_guard(), "max"))

    def append[E](self: _Sequence[E], values: Iterable[E], /) -> UpdateAction:
        """``$push`` with ``$each``: adds ``values`` at the end (creating the array if missing)."""
        return _path(self)._push(_values(_path(self), values, "append"), "append", position=None, slice=None, sort=None)

    def prepend[E](self: _Sequence[E], values: Iterable[E], /) -> UpdateAction:
        """``$push`` with ``$each`` and ``$position: 0``: adds ``values`` at the start."""
        return _path(self)._push(_values(_path(self), values, "prepend"), "prepend", position=0, slice=None, sort=None)

    def push[E](
        self: _Sequence[E],
        *values: E,
        slice: int | None = None,
        sort: Literal[1, -1] | SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None = None,
    ) -> UpdateAction:
        """``$push`` with ``$each``, and ``$sort`` then ``$slice`` when given.

        ``User.recent.push(item, slice=-100)`` keeps the last 100; ``sort`` is ``1`` or ``-1`` for
        arrays of values, the paths of the element's document class for arrays of documents
        (``Order.lines.push(line, sort=Line.qty.desc())``).
        """
        path = _path(self)
        if slice is not None and (isinstance(slice, bool) or not isinstance(slice, int)):
            raise TypeError(f"{path!r}.push(): slice takes an int, got {type(slice).__name__}")
        return path._push(list(values), "push", position=None, slice=slice, sort=sort)

    def pull[E](self: _Elements[E], value: E | Condition | Callable[[Path[E]], Condition | bool], /) -> UpdateAction:
        """``$pull``: removes the elements equal to ``value``, or that a condition matches.

        ``User.tags.pull("x")``, ``Order.lines.pull(Line.qty == 0)``,
        ``User.scores.pull(lambda score: score < 10)``.
        """
        path = _path(self)
        path._writable("pull")
        path._shrinkable("pull")
        element = path._element()
        if isinstance(value, Condition) or (callable(value) and not isinstance(value, type)):
            condition = _matching(element, value, "pull")
            compiled = _compile(condition, _Context(None).inside(element._type()))  # refuse bad paths now
            base = _unwrap(element._type())
            if base is not None and base.form in _ARRAYS and not _is_operators(compiled):
                # $pull tests the fields of document elements only: one of an array's indexes never matches.
                raise TypeError(
                    f"{path!r}.pull(): MongoDB tests indexes of elements that are documents only, and these are "
                    "arrays; compare whole elements, their size() with == or !=, or what they contain()"
                )
            return UpdateAction("$pull", path, _Pull(condition, element._type()), path._parent_guard())
        return UpdateAction("$pull", path, {"$eq": element._encode(value)}, path._parent_guard())

    def pop_first(self: _Sequence[Any]) -> UpdateAction:
        """``$pop`` of ``-1``: removes the first element."""
        return _path(self)._pop(-1, "pop_first")

    def pop_last(self: _Sequence[Any]) -> UpdateAction:
        """``$pop`` of ``1``: removes the last element."""
        return _path(self)._pop(1, "pop_last")

    def set_now(self: _Value[datetime]) -> UpdateAction:
        """``$currentDate`` of type ``date``: sets the field to the server's time, in the millisecond a datetime stores.

        For a ``datetime`` field (a stored date). It is refused for fields whose values the
        action could not check against what the field declares (bounds such as ``ge=``, or
        validators), and for those stored as something else, such as epoch milliseconds.
        """
        path = _path(self)
        path._writable("set_now")
        base = _unwrap(path._type())
        if base is not None and base.form != "any" and base.name != "datetime":
            raise TypeError(
                f"{path!r} is {base.name}: set_now() is for datetime fields, which store a date (a codec such as "
                "EpochMillisCodec stores another type: set() a datetime there)"
            )
        field = path._field_spec()
        if field is not None:
            info = field.info
            if info.validators or any(bound is not None for bound in (info.ge, info.gt, info.le, info.lt)):
                raise _refuse(path, "set_now() cannot check the server's time against the field's bounds or validators")
        return UpdateAction("$currentDate", path, {"$type": "date"}, path._key_room(path._parent_guard(), "set_now"))

    def rename_to(self, key: str, /) -> UpdateAction:
        """``$rename``: moves the value of this field to the stored key ``key``, next to it (a migration step).

        The new key is a stored name that no field declares (``User.nick.rename_to("legacy_nick")``);
        documents without this field are left alone. It is refused for a required field (documents
        without it could not be read), and for the key of another field (of a subclass too: of the
        model, whose documents an update through it writes, or of an embedded document, whose
        instances the field may hold). See :meth:`rename_from`
        for the other direction.
        """
        path = _path(self)
        other = path._renamed("rename_to", key)
        field = path._field_spec()
        if field is not None and field.missing[0] == "required":
            raise _refuse(path, "the field is required: documents without it could not be read")
        return UpdateAction("$rename", path, _Rename(True, other), path._parent_guard())

    def rename_from(self, key: str, /) -> UpdateAction:
        """``$rename``: moves the value of the stored key ``key``, next to this field, to this field.

        The old key is a stored name that no field declares, nor a subclass's field
        (``User.nick.rename_from("old_nick")``):
        the way to move data written under an old name into a declared field. Documents without
        the key are left alone; one that has both gets the old key's value, and bsonic does not
        check that value against the field (a read that finds one of another type raises
        ``DocumentDecodeError``). Prefer ``read_names=`` on the field to read old keys without
        rewriting them.
        """
        path = _path(self)
        other = path._renamed("rename_from", key)
        return UpdateAction("$rename", path, _Rename(False, other), path._parent_guard())

    # ---- helpers of the update actions ------------------------------------------------------

    def _renamed(self, what: str, key: Any) -> str:
        """The stored key ``what`` renames from or to (checked), next to this path's own."""
        self._writable(what)
        problem = check_key(key)
        if problem is not None:
            raise ValueError(f"{self!r}.{what}({key!r}): {problem}")
        stored = self._stored
        if key == stored[-1]:
            raise ValueError(f"{self!r}.{what}({key!r}): that is the field's own key")
        if self._positional():
            raise TypeError(f"{self!r}.{what}(): MongoDB cannot rename a field of an array element")
        for depth in range(1, len(stored)):
            holder = _unwrap(_walk(self, stored[:depth])[1])
            if holder is not None and holder.form in _ARRAYS:
                raise TypeError(f"{self!r}.{what}(): MongoDB cannot rename a field of an array element")
        if self._model is not None and self._root == _ABSOLUTE:
            # The documents of subclasses too: an update through the model writes those of its own
            # subclasses, and a field of an embedded document may hold an instance of a subclass.
            holders = (self._model,) if len(stored) == 1 else _documents_of(_walk(self, stored[:-1])[1])
            classes: tuple[type, ...] = tuple(
                dict.fromkeys(klass for holder in holders for klass in (holder, *subclasses(holder)))
            )
            for cls in classes:
                declared = schema_of(cls).by_stored.get(key)
                if declared is not None or (len(stored) == 1 and key == "_id"):
                    owner = "the id" if declared is None else f"the stored name of {cls.__name__}.{declared.name}"
                    raise ValueError(
                        f"{self!r}.{what}({key!r}): {key!r} is {owner}; rename to or from a key no field declares"
                    )
            if len(stored) == 1:
                from bsonic.aggregation import _entity_key

                if key == _entity_key(self._model):
                    raise ValueError(
                        f"{self!r}.{what}({key!r}): {key!r} is the type attribute of {self._model.__name__}'s "
                        "documents, which says the class each is read as; rename to or from a key no field declares"
                    )
        return key

    def _writable(self, what: str) -> None:
        """Refuses updates that MongoDB or bsonic cannot apply to this path."""
        if self._array:
            raise TypeError(
                f"{self!r}.{what}(): the path goes through an array; update one element ([0]), every element "
                "(each()) or those a condition matches (where(...))"
            )
        if self._root == _ELEMENT:
            raise TypeError(f"{self!r}.{what}(): an element's path is for conditions only")
        chooser = self._chooser
        if chooser is not None:
            union = chooser._type()
            assert union is not None
            raise TypeError(
                f"{self!r}.{what}(): {chooser!r} is {union.name}, told apart by a discriminator function "
                "of the whole stored document, and a change of a part of it could make it read back as another "
                f"member, or as none: set {chooser!r} to a whole member ({chooser!r}.set(...)), or change the "
                "instance and save() it"
            )
        field = self._field_spec()
        if field is not None and len(self._stored) == 1 and self._root == _ABSOLUTE:
            if field.role == "id":
                raise TypeError(f"{self!r}.{what}(): the id cannot change once stored")
            if field.role in ("updated_at", "version"):
                raise TypeError(f"{self!r}.{what}(): bsonic sets {field.role} on every update")
        if what != "set_on_insert" and self._root in (_ABSOLUTE, _RELATIVE):
            stored = self._stored
            for depth in range(1, len(stored) + 1):
                holder = _field_at(self, stored[:depth]) if depth < len(stored) else field
                if holder is not None and holder.info.immutable:
                    shown = f"{self!r}" if depth == len(stored) else f"{self!r}, a part of {holder.name},"
                    raise ValueError(
                        f"{shown} cannot change once stored ({holder.name} is immutable=True); set_on_insert() sets "
                        "it when an upsert creates the document"
                    )

    def _unwritten_in(self, values: list[Any], element: bool) -> list[tuple[str, Any]] | None:
        """The references among ``values`` (checked by the path's type, or its element's) to instances never written."""
        spec = self._element()._type() if element else self._type()
        if spec is None or not spec.holds_refs():
            return None
        found: list[tuple[str, Any]] = []
        for value in values:
            try:
                checked = spec.check(value)
            except (ValueError, Invalid):  # refused already, when the value was encoded
                continue
            find_unwritten(checked, self._python, None, found)
        return found or None

    def _validated(self, value: Any, what: str) -> EncodedValue:
        """``value`` validated by the field (type, constraints, validators) and encoded as an update stores it."""
        self._writable(what)
        field = self._field_spec()
        if field is None:
            return self._encode_stored(value)
        try:
            checked = field.check(value)
        except (ValueError, Invalid) as error:
            raise _invalid(self, error, value) from None
        return field.type.encode(checked, self, True, self._depth())

    def _number(self, what: str) -> TypeSpec | None:
        base = _unwrap(self._type())
        if base is not None and base.form not in ("int", "float", "decimal", "timedelta", "any"):
            raise TypeError(f"{self!r} is {base.name}: {what}() is for numbers and timedeltas")
        return base

    def _increment(self, amount: Any, *, negate: bool, what: str) -> UpdateAction:
        self._writable(what)
        base = self._number(what)
        if amount is None:
            raise TypeError(f"{self!r}.{what}() takes an amount, not None")
        if base is None or base.form == "any":
            if isinstance(amount, bool) or not isinstance(amount, (int, float, Decimal)):
                raise TypeError(f"{self!r}.{what}() takes a number, got {type(amount).__name__}")
            checked = amount
        else:
            try:
                checked = base.check(amount)
            except (ValueError, Invalid) as error:
                raise _invalid(self, error, amount) from None
        delta = -checked if negate else checked
        guard = self._key_room(self._bound_guard(delta) or self._parent_guard(), what)
        return UpdateAction("$inc", self, self._encode(delta, base), guard)

    def _bound_guard(self, delta: Any) -> _Guard | None:
        """The guard that keeps ``stored + delta`` within the field's bounds.

        ``$inc`` of a field that a document lacks (read as its default) stores ``delta``: the
        guard takes such a document where ``delta`` keeps the bounds, and leaves it out where it
        would not.
        """
        field = self._field_spec()
        if field is None:
            return None
        info = field.info
        if info.ge is None and info.gt is None and info.le is None and info.lt is None:
            return None  # (a field without bounds pays these four reads, and nothing else)
        parts: list[Condition] = []
        messages: list[str] = []
        names: list[str] = []  # the bounds the comparisons keep (``le=150``)
        zero = type(delta)()
        positive = delta > zero
        negative = delta < zero
        if positive:
            for bound, operator, name in ((info.le, "$lte", "le"), (info.lt, "$lt", "lt")):
                if bound is not None:
                    parts.append(_Field(self, ((operator, self._encode(bound - delta)),)))
                    messages.append(f"would be above its bound {name}={bound!r}")
                    names.append(f"{name}={bound!r}")
        if negative:
            for bound, operator, name in ((info.ge, "$gte", "ge"), (info.gt, "$gt", "gt")):
                if bound is not None:
                    parts.append(_Field(self, ((operator, self._encode(bound - delta)),)))
                    messages.append(f"would be below its bound {name}={bound!r}")
                    names.append(f"{name}={bound!r}")
        # What a document without the field would store, where it can have none (a default).
        alone = _out_of_bounds(info, delta) if field.missing[0] != "required" else None
        if not parts and alone is None:
            return None
        if self._positional():
            if not parts:  # (the elements' field has its value: bsonic cannot check that it has)
                return None
            raise _refuse(
                self,
                f"the bounds ({', '.join(names)}) cannot be checked in several elements at once; update one element "
                "([0]), or set() the value",
            )
        if alone is not None:
            # A comparison leaves out a document without the field, as the amount would break a bound.
            lacking = f"a document without it (read as its default) would store {delta!r}, out of its bound {alone}"
            if not parts:
                parts.append(self.exists())
                messages.append(lacking)
            elif alone not in names:
                # Either may be why the guard failed: name both bounds.
                messages = [f"{' and '.join(messages)}, or {lacking}"]
        elif field.missing[0] != "required":
            # A document without the field stores the amount, within the bounds.
            bounded = parts[0] if len(parts) == 1 else _And(tuple(parts))
            parts = [bounded | self.not_exists()]
        parent = self._parent_guard()
        if parent is not None:
            parts.insert(0, parent.condition)
        condition = parts[0] if len(parts) == 1 else _And(tuple(parts))
        return _Guard(condition, FieldError(self._python, " and ".join(messages), delta))

    def _parent_guard(self) -> _Guard | None:
        """A guard that the document or array holding the path's field exists.

        ``$set`` of ``address.city`` on a document without ``address`` would store an ``address``
        of one field, and of ``tags.5`` on a shorter array would pad it with nulls.
        """
        if len(self._stored) < 2 or self._root == _FREE:
            return None
        if self._positional():
            # $[] and $[x] name elements that exist, and filters cannot name them; the values of
            # any type before them that hold keys are documents still.
            return self._documents_guard(self._untyped_holders())
        parent = self._stored[:-1]
        last = self._stored[-1]
        parent_type = _unwrap(_type_at(self, parent))
        if parent_type is not None and parent_type.form in _ARRAYS:
            guard_path = Path._make(self._model, self._root, self._python, self._stored, None, None, False)
            return _Guard(guard_path.exists(), FieldError(self._python, "the array has no such element"))
        if isinstance(last, str):
            if parent_type is None or parent_type.form == "any":
                # Keys of values of any type: on an array (also one of documents, which $type
                # "object" matches by its elements), MongoDB would read a key of digits as an
                # index, at every level of the path that such a value holds.
                return self._documents_guard(self._untyped_holders())
            parent_path = Path._make(self._model, self._root, self._python, parent, None, None, False)
            return _Guard(
                _Field(parent_path, (("$type", "object"),)),
                FieldError(self._python, "the document that holds the field is missing or null"),
            )
        return None

    def _untyped_holders(self) -> list[int]:
        """The positions of the keys of this path that a value of any type holds (none for ``F()`` paths).

        Below such a value every value is of any type: the walk stops at the first.
        """
        stored = self._stored
        if self._root in (_FREE, _ELEMENT) or self._model is None:
            return []
        for index in range(1, len(stored)):
            if not isinstance(stored[index], str):
                continue
            holder = _unwrap(_type_at(self, stored[:index]))
            if holder is None or holder.form == "any":
                return [later for later in range(index, len(stored)) if isinstance(stored[later], str)]
        return []

    def _documents_guard(self, holders: list[int]) -> _Guard | None:
        """A guard that the values holding the keys at ``holders`` (before any element) are documents, not arrays."""
        stored = self._stored
        conditions: list[Condition] = []
        for index in holders:
            if any(not isinstance(segment, str) for segment in stored[:index]):
                break  # an element's: its array filter tests it (_elements_holding_keys())
            holder = Path._make(self._model, self._root, self._python, stored[:index], None, None, False)
            conditions.append(_Field(holder, (("$type", "object"), _NOT_AN_ARRAY)))
        if not conditions:
            return None
        condition = conditions[0] if len(conditions) == 1 else _And(conditions)
        return _Guard(condition, FieldError(self._python, _NOT_A_DOCUMENT))

    def _key_room(self, guard: _Guard | None, what: str) -> _Guard | tuple[_Guard, ...] | None:
        """``guard``, and the guard that a dict with ``max_length=`` has room for the key the action may add.

        An action on a key of such a dict (``labels["de"].set(1)``) adds the key when the dict
        lacks it: the filter requires that the dict holds the key already, or fewer keys than
        ``max_length`` (counted by ``$expr``, ``$objectToArray``).
        """
        stored = self._stored
        if len(stored) < 2 or not isinstance(stored[-1], str) or self._root != _ABSOLUTE:
            return guard  # (a path relative to an embedded document is refused when the update compiles)
        if self._field is not None:
            return guard  # a declared field, of a document: a dict's keys have no field
        holder, holder_type = _walk(self, stored[:-1])
        holder_type = _unwrap(holder_type)
        if holder is None or holder_type is None or holder_type.form != "dict" or holder.info.max_length is None:
            return guard
        most = holder.info.max_length
        python = self._python.removesuffix(f"[{stored[-1]!r}]")
        holder_path = Path._make(self._model, self._root, python, stored[:-1], holder, holder.type, False)
        if not Size(holder_path)._flat():
            raise _refuse(
                self,
                f"{what}() cannot check max_length={most} of {python}: $expr counts the keys of a dict only where no "
                "array holds it; set() the dict",
            )
        key_path = Path._make(self._model, self._root, self._python, stored, None, None, False)
        room = _Guard(
            _Or((key_path.exists(), _KeyCount(holder_path, most))),
            FieldError(python, f"would have more keys than max_length={most}"),
        )
        return room if guard is None else (guard, room)

    def _new_elements(self, values: Any, what: str) -> list[EncodedValue]:
        items = [self._encode_element(value, what, stored=True) for value in _values(self, values, what)]
        base = _unwrap(self._type())
        if base is not None and base.form in _SETS:
            items = list(dict.fromkeys(items))
        return items

    def _grow_guard(self, count: int, what: str) -> _Guard | None:
        """The guard that an array with ``max_length=`` has room for ``count`` more elements."""
        field = self._field_spec()
        if field is None or field.info.max_length is None or count == 0:
            return None
        most = field.info.max_length
        if count > most:
            raise _refuse(self, f"{what}() of {count} elements exceeds max_length={most}")
        if self._positional():
            raise _refuse(self, f"{what}() cannot check max_length={most} of the arrays of several elements")
        try:
            condition = Size(self)._room(most - count, "")
        except TypeError:
            raise _refuse(self, f"{what}() cannot check max_length={most} {_UNCOUNTABLE}") from None
        parent = self._parent_guard()
        if parent is not None:
            condition = _And((parent.condition, condition))
        return _Guard(condition, FieldError(self._python, f"would have more elements than max_length={most}", count))

    def _created_guard(self, count: int, guard: _Guard | None) -> _Guard | None:
        """``guard``, with the field required where ``count`` elements alone are fewer than its ``min_length=``.

        ``$push`` and ``$addToSet`` of a field that a document lacks (read as its default) store
        the elements they add alone.
        """
        field = self._field_spec()
        least = field.info.min_length if field is not None else None
        if field is None or not least or count >= least or field.missing[0] == "required" or self._positional():
            return guard
        condition: Condition = self.exists()
        message = (
            f"a document without it (read as its default) would store {count} element{'' if count == 1 else 's'}, "
            f"fewer than min_length={least}"
        )
        if guard is None:
            parent = self._parent_guard()
            if parent is not None:
                condition = _And((parent.condition, condition))
            return _Guard(condition, FieldError(self._python, message, count))
        return _Guard(
            _And((guard.condition, condition)),
            FieldError(self._python, f"{guard.error.message}, or {message}", guard.error.value),
        )

    def _shrinkable(self, what: str) -> None:
        field = self._field_spec()
        if field is not None and field.info.min_length:
            raise _refuse(
                self, f"{what}() cannot check min_length={field.info.min_length}: no guard can count what it removes"
            )

    def _push(
        self,
        values: list[Any],
        what: str,
        *,
        position: int | None,
        slice: int | None,
        sort: Any,
    ) -> UpdateAction:
        self._writable(what)
        base = _unwrap(self._type())
        if base is not None and base.form in _SETS:
            raise TypeError(f"{self!r} is {base.name}: use add() and discard() on sets")
        if base is not None and base.form not in ("list", "tuple", "any"):
            raise TypeError(f"{self!r} is {base.name}: {what}() is for lists")
        items = self._new_elements(values, what)
        modifiers: dict[str, Any] = {"$each": items}
        if position is not None:
            modifiers["$position"] = position
        if sort is not None:
            modifiers["$sort"] = _PushSort(sort, self._element()._type(), self)
        guard: _Guard | None
        field = self._field_spec()
        if slice is not None:
            modifiers["$slice"] = slice
            least = field.info.min_length if field is not None else None
            if least is not None and abs(slice) < least:
                raise _refuse(self, f"push(slice={slice}) keeps fewer elements than min_length={least}")
            most = field.info.max_length if field is not None else None
            guard = None if most is None or abs(slice) <= most else self._grow_guard(len(items), what)
            created = min(len(items), abs(slice))
        else:
            guard = self._grow_guard(len(items), what)
            created = len(items)
        guard = self._created_guard(created, guard)
        guarded = self._key_room(guard or self._parent_guard(), what)
        return UpdateAction("$push", self, modifiers, guarded, self._unwritten_in(values, True))

    def _pop(self, side: int, what: str) -> UpdateAction:
        self._writable(what)
        base = _unwrap(self._type())
        if base is not None and base.form not in ("list", "tuple", "any"):
            raise TypeError(f"{self!r} is {base.name}: {what}() is for lists")
        field = self._field_spec()
        least = field.info.min_length if field is not None else None
        guard = self._parent_guard()
        if least:
            if self._positional():
                raise _refuse(self, f"{what}() cannot check min_length={least} of the arrays of several elements")
            try:
                condition = Size(self)._at_least(least + 1, "")
            except TypeError:
                raise _refuse(self, f"{what}() cannot check min_length={least} {_UNCOUNTABLE}") from None
            if guard is not None:
                condition = _And((guard.condition, condition))
            guard = _Guard(condition, FieldError(self._python, f"would have fewer elements than min_length={least}"))
        return UpdateAction("$pop", self, side, guard)

    # ---- text -------------------------------------------------------------------------------

    @override
    def __repr__(self) -> str:
        if self._root == _FREE:
            return f"F({self._python!r})"
        assert self._model is not None
        return f"{self._model.__name__}.{self._python}"

    @override
    def __str__(self) -> str:
        return ".".join(segment if isinstance(segment, str) else repr(segment) for segment in self._stored)


def _recorded(method: Callable[..., UpdateAction], arity: int) -> Callable[..., UpdateAction]:
    """``method``, an update action of :class:`Path`, recording on each action it builds how it was built.

    An update builds the action again through the path of a model it reaches that declares the
    field with another type (:func:`check_reached`). ``arity``: the method takes one argument
    (``1``), none or one (``0``), an iterable of values (``2``: an iterator, which would be empty
    for the second build, is read into a list first), or any (``-1``).
    """
    build: Callable[..., UpdateAction]
    if arity == 1:

        def build(self: Path[Any], value: Any, /) -> UpdateAction:
            action = method(self, value)
            action._call = (method, (value,), _NO_KEYWORDS)
            return action

    elif arity == 2:

        def build(self: Path[Any], values: Any, /) -> UpdateAction:
            if isinstance(values, Iterator):
                values = list(values)
            action = method(self, values)
            action._call = (method, (values,), _NO_KEYWORDS)
            return action

    else:

        def build(self: Path[Any], /, *args: Any, **kwargs: Any) -> UpdateAction:
            action = method(self, *args, **kwargs)
            action._call = (method, args, kwargs)
            return action

    return functools.wraps(method)(build)


_NO_KEYWORDS: Final[dict[str, Any]] = {}

#: The update actions of paths, built again through the paths of other models (:func:`check_reached`),
#: and the arguments each takes (:func:`_recorded`).
_ACTIONS: Final = {
    "add": 2,
    "add_to_set": 2,
    "append": 2,
    "decrement": 0,
    "discard": 2,
    "increment": 0,
    "max": 1,
    "min": 1,
    "mul": 1,
    "pop_first": 0,
    "pop_last": 0,
    "prepend": 2,
    "pull": 1,
    "push": -1,
    "remove": 0,
    "rename_from": 1,
    "rename_to": 1,
    "set": 1,
    "set_now": 0,
    "set_on_insert": 1,
}
for _name, _arity in _ACTIONS.items():
    type.__setattr__(Path, _name, _recorded(type.__getattribute__(Path, _name), _arity))
del _name, _arity


def _out_of_bounds(info: Any, value: Any) -> str | None:
    """Which bound of a field (``ge=``, ``gt=``, ``le=``, ``lt=``) ``value`` breaks (``ge=5``); ``None``: none."""
    if (bound := info.ge) is not None and value < bound:
        return f"ge={bound!r}"
    if (bound := info.gt) is not None and value <= bound:
        return f"gt={bound!r}"
    if (bound := info.le) is not None and value > bound:
        return f"le={bound!r}"
    if (bound := info.lt) is not None and value >= bound:
        return f"lt={bound!r}"
    return None


def _distance(path: Path[Any], method: str, name: str, value: object) -> float | None:
    """A distance in meters: a finite number, 0 or more."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{path!r}.{method}(): {name}= takes a number of meters, got {type(value).__name__}")
    refused = f"{path!r}.{method}(): {name}= is a distance in meters, 0 or more, got"
    try:
        meters = float(value)
    except OverflowError:
        # An int beyond any double (a JSON body may hold one of 400 digits) is no distance MongoDB
        # takes, like an infinite one; its digits stay out of the message (repr() refuses ints of
        # more than 4,300 digits).
        raise ValueError(f"{refused} an int too large for a float") from None
    if not math.isfinite(meters) or meters < 0:
        raise ValueError(f"{refused} {'a negative number' if meters < 0 else 'a number that is not finite'}")
    return meters


def _path(value: object) -> Path[Any]:
    """``self`` of the methods whose ``self`` is a protocol (always a path at runtime)."""
    assert isinstance(value, Path)
    return value


def _bounds(field: FieldSpec) -> tuple[Any, Any, Any, Any]:
    info = field.info
    return (info.ge, info.gt, info.le, info.lt)


def _elements_holding_keys(path: Path[Any]) -> Path[Any]:
    """``path`` changing only the elements of its ``each()`` and ``where()`` whose values holding keys are no arrays.

    Where a value of any type holds a key of ``path`` after elements (``Order.items.each().extra["5"]``),
    MongoDB would read a key of digits as an index of an array, and pad the array up to it. No filter
    names the elements that the update changes, so their array filter keeps out those in which such a
    value is an array (``_parent_guard()`` guards the values before the first element).
    """
    stored = path._stored
    if not path._positional():
        return path
    holders = path._untyped_holders()
    if not holders:
        return path
    segments = list(stored)
    changed = False
    for position, segment in enumerate(stored):
        if isinstance(segment, str):
            continue
        later = (index for index in range(position + 1, len(stored)) if not isinstance(stored[index], str))
        following = next(later, None)
        tests: list[Condition] = []
        for index in holders:
            if index > position and (following is None or index <= following):
                relative = stored[position + 1 : index]
                holder = Path._make(path._model, _ELEMENT, path._python, relative, None, None, False)
                tests.append(_Field(holder, (_NOT_AN_ARRAY,)))
        if not tests:
            continue
        if isinstance(segment, _Matching):
            segments[position] = _Matching(_And((segment.condition, *tests)), segment.element)
        else:
            test = tests[0] if len(tests) == 1 else _And(tests)
            segments[position] = _Matching(test, _type_at(path, stored[: position + 1]))
        changed = True
    if not changed:
        return path
    result = Path._make(path._model, path._root, path._python, tuple(segments), path._field, path._spec, path._array)
    result._chooser = path._chooser
    result._members = path._members
    return result


def _type_at(path: Path[Any], stored: tuple[_Segment, ...]) -> TypeSpec | None:
    """The type of the value at ``stored`` (a prefix of ``path``'s stored path)."""
    return _walk(path, stored)[1]


def _field_at(path: Path[Any], stored: tuple[_Segment, ...]) -> FieldSpec | None:
    return _walk(path, stored)[0]


def _walk(path: Path[Any], stored: tuple[_Segment, ...]) -> tuple[FieldSpec | None, TypeSpec | None]:
    """The field and type at ``stored``, walked from the root of ``path``."""
    model = path._model
    if model is None or path._root in (_FREE, _ELEMENT):
        return None, None
    schema = schema_of(model)
    field = schema.by_stored.get(stored[0]) if isinstance(stored[0], str) else None
    spec = field.type if field is not None else None
    for segment in stored[1:]:
        base = _unwrap(spec)
        if base is None:
            return None, None
        if (base.form in _ARRAYS and (not isinstance(segment, str) or segment.isdigit())) or base.form == "dict":
            field, spec = None, base.element
        else:
            classes = _documents_of(base)
            found = None
            for cls in classes:
                found = schema_of(cls).by_stored.get(segment) if isinstance(segment, str) else None
                if found is not None:
                    break
            if found is None:
                return None, None
            field, spec = found, found.type
    return field, spec


def _of_members(union: Path[Any], path: Path[Any], members: tuple[type, ...], name: str) -> Path[Any]:
    """``path``, a field ``name`` of the union at ``union`` that only ``members`` declare, kept to them.

    A change of it in a document that holds another member would store a key that reads of that
    member ignore. Where the union is in the elements that ``each()`` or ``where()`` names, the
    array filter of the nearest such segment takes the elements that hold one of ``members``
    (others are left as they are); else update actions guard that the document holds one
    (:func:`_member_guard`).
    """
    stored = union._stored
    positions = [index for index, segment in enumerate(stored) if not isinstance(segment, str)]
    if not positions:
        path._members = (*path._members, (union, members, name))
        return path
    at = positions[-1]
    chosen = _member_condition(union, members, at + 1)
    segment = stored[at]
    if isinstance(segment, _Matching):
        matching = _Matching(segment.condition & chosen, segment.element)
    else:
        matching = _Matching(chosen, _type_at(union, stored[: at + 1]))
    kept = Path._make(
        path._model,
        path._root,
        path._python,
        (*stored[:at], matching, *path._stored[at + 1 :]),
        path._field,
        path._spec,
        path._array,
    )
    kept._chooser = path._chooser
    kept._members = path._members
    return kept


def _field_paths(near: Path[Any], field: FieldSpec, stored: tuple[_Segment, ...], root: int) -> list[Path[Any]]:
    """The paths of ``field`` of the document at ``stored``, where ``near`` names another of its fields.

    Its key, then its old names (``read_names``), where reads take it from. ``root``: of ``near``,
    or of an element (an array filter's).
    """
    prefix = near._python.rpartition(".")[0]
    python = f"{prefix}.{field.name}" if prefix else field.name
    array = near._array if root != _ELEMENT else False
    return [
        Path._make(near._model, root, python, (*stored, key), field, field.type, array)
        for key in (field.stored, *field.info.read_names)
    ]


def _member_condition(union: Path[Any], members: Sequence[type], start: int | None = None) -> Condition:
    """Where what tells the member of the union at ``union`` names one of ``members``.

    That is the field that chooses it (``chosen_by=``), read as reads take it, or the union's
    discriminator field. ``start``: relative to the element of the array whose segment ends before
    it (for an array filter), rather than to the document.
    """
    base = _unwrap(union._type())
    assert base is not None
    kind = base.kind
    stored = union._stored if start is None else union._stored[start:]
    root = union._root if start is None else _ELEMENT
    if len(kind) > 5:  # ("tagged", name, "", plans, None, the stored name of the field that chooses)
        field = union._field_spec()
        chosen = field.chosen if field is not None else None
        assert chosen is not None
        sibling = chosen.sibling
        values = [value for member in members for value in chosen.values_of(member)]
        return _read_as(
            _field_paths(union, sibling, stored[:-1], root),
            lambda stored, values=values: stored.is_in(values),
            sibling.missing[0] == "value" and chosen.member(sibling.missing[-1]) in members,
        )
    key = kind[2]  # ("tagged", name, the discriminator's stored name, {tag: plan})
    tags = dict(zip(base.documents, kind[3], strict=True))
    array = union._array if root != _ELEMENT else False
    tag = Path._make(union._model, root, f"{union._python}.{key}", (*stored, key), None, None, array)
    return tag.is_in([tags[member] for member in members])


def _member_guard(path: Path[Any], union: Path[Any], members: tuple[type, ...], name: str) -> _Guard:
    """The guard that the document holds one of ``members`` of the union at ``union``.

    An action on ``path`` goes through ``name``, a field that only they declare.
    """
    base = _unwrap(union._type())
    assert base is not None
    others = " or ".join(cls.__name__ for cls in base.documents if cls not in members)
    owners = " or ".join(cls.__name__ for cls in members)
    kind = base.kind
    if len(kind) > 5:
        field = union._field_spec()
        chosen = field.chosen if field is not None else None
        assert chosen is not None
        values = " or ".join(repr(value) for member in members for value in chosen.values_of(member))
        told = f"{chosen.sibling.name} chooses it"
        advice = f"set {union!r} whole, to {with_article(owners)}, and {chosen.sibling.name} to {values} with it"
    else:
        told = f"by its {kind[2]}"
        advice = f"set {union!r} whole, to {with_article(owners)}"
    # A document without the union passes: the action's own guards say it is missing.
    absent = ~_Field(union, (("$type", "object"),))
    return _Guard(
        absent | _member_condition(union, members),
        FieldError(
            path._python,
            f"the document's {union._python} is {with_article(others)} ({told}), and {name} is a field of {owners}: "
            f"{advice}",
        ),
    )


def _matching(element: Path[Any], condition: object, what: str) -> Condition:
    """A condition given to ``elem_match()``, ``where()`` or ``pull()``: called with the element if a function."""
    if callable(condition) and not isinstance(condition, Condition):
        condition = condition(element)
    if not isinstance(condition, Condition):
        raise TypeError(
            f"{what}() takes conditions (or a function of the element that returns one), got {type(condition).__name__}"
        )
    return condition


_METHODS: Final = tuple(
    sorted(name for name in vars(Path) if not name.startswith("_") and callable(getattr(Path, name, None)))
)

#: Other ODMs' names of conditions and update actions, and what bsonic calls them (``{path}``: the
#: path as code writes it): checked before the closest of bsonic's names, which would guess another
#: method (``in_`` is closest to ``min``).
_OTHER_SPELLINGS: Final[Mapping[str, str]] = {
    **dict.fromkeys(("in_", "is_in_", "any_of"), "bsonic's is_in() matches one of the values: {path}.is_in([...])"),
    **dict.fromkeys(
        ("nin", "nin_", "not_in_", "notin", "notin_"),
        "bsonic's not_in() matches none of the values: {path}.not_in([...])",
    ),
    **dict.fromkeys(("match", "regexp", "iregex"), "bsonic's regex() matches a pattern: {path}.regex(pattern)"),
    **dict.fromkeys(
        ("startswith", "istartswith"),
        "bsonic's starts_with() matches a prefix: {path}.starts_with(text, ignore_case=...)",
    ),
    **dict.fromkeys(
        ("endswith", "iendswith"), "bsonic's ends_with() matches a suffix: {path}.ends_with(text, ignore_case=...)"
    ),
    **dict.fromkeys(
        ("icontains", "like", "ilike"),
        "bsonic's contains_text() matches a text inside: {path}.contains_text(text, ignore_case=...)",
    ),
    **dict.fromkeys(
        ("eq", "ne", "gt", "gte", "ge", "lt", "lte", "le"),
        "bsonic's conditions are comparisons: {path} == value (!=, <, <=, >, >=)",
    ),
    **dict.fromkeys(
        ("is_", "is_not", "isnot", "is_null"), "{path} == None matches null and missing ({path} != None the others)"
    ),
    "all": "bsonic's contains_all() matches lists that hold every value: {path}.contains_all([...])",
    "inc": "bsonic's increment() is that update action: {path}.increment(amount)",
    "unset": "bsonic's remove() is that update action: {path}.remove()",
}


#: The spellings of membership on arrays: their elements are compared (is_in() compares whole arrays).
_ARRAY_SPELLINGS: Final[Mapping[str, str]] = {
    **dict.fromkeys(
        ("in_", "is_in_", "any_of"),
        "bsonic's contains_any() matches arrays that hold one of the values: {path}.contains_any([...])",
    ),
    **dict.fromkeys(
        ("nin", "nin_", "not_in_", "notin", "notin_"),
        "~{path}.contains_any([...]) matches arrays that hold none of the values",
    ),
}
#: The spellings whose bsonic method is for str fields alone (``_text_field``).
_TEXT_SPELLINGS: Final = frozenset(
    {"match", "regexp", "iregex", "startswith", "istartswith", "endswith", "iendswith", "icontains", "like", "ilike"}
)


def _spelling_hint(path: Path[Any], name: str, methods: Sequence[str]) -> str:
    """The hint of a path's attribute error for ``name``: another ODM's spelling, else the closest method.

    Another ODM's spelling is named as bsonic spells it for the path's type: membership on arrays
    is ``contains_any()``, and a method that the type refuses (``starts_with()`` of a number,
    ``contains_all()`` of what is not an array) is not named.
    """
    known = _OTHER_SPELLINGS.get(name)
    if known is not None:
        base = _unwrap(path._type())
        if base is not None and base.form != "any":
            arrays = base.form in _ARRAYS
            if arrays and name in _ARRAY_SPELLINGS:
                known = _ARRAY_SPELLINGS[name]
            elif (name in _TEXT_SPELLINGS and not _is_text(base)) or (name == "all" and not arrays):
                return ""  # (the method bsonic spells it with would refuse the path)
        return f"; {known.format(path=_spelled(path))}"
    close = difflib.get_close_matches(name, methods, n=1)
    return f"; did you mean {close[0]}()?" if close else ""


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

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any, /) -> Any:
        """Refuses ``Attr[X]`` in a pydantic model, whose field is ``X`` alone (``bsonic._pydantic.attr_schema``)."""
        from bsonic._pydantic import attr_schema

        return attr_schema(source, handler)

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


_UNCOUNTABLE: Final = (
    "of this array: its elements may be documents, whose keys MongoDB cannot tell from indexes, and $expr counts "
    "only the elements of a field at the top of a document; set() the array"
)


class Size:
    """The length of an array path, to compare with a number: ``User.tags.size() > 2``.

    ``==`` and ``!=`` are ``$size``. The other comparisons test whether the array has an element
    at an index (``size() > 2`` is ``{"tags.2": {"$exists": true}}``), as MongoDB has no operator
    for them. MongoDB reads such a path as an index or as a key of the elements, so for elements
    that may be documents (embedded documents, dicts, untyped values) only the comparisons with
    0 and 1 are offered, in forms that hold for any element.
    """

    __slots__ = ("_path",)

    def __init__(self, path: Path[Any]) -> None:
        self._path = path

    def _at(self, index: int) -> Path[Any]:
        path = self._path
        return path._child(f"{path._python}[{index}]", str(index), None, None)

    def _is_array(self) -> Condition:
        return _Field(self._path, (("$type", "array"),))

    def _documents(self) -> bool:
        """Whether the elements may be documents, whose keys MongoDB cannot tell from indexes."""
        base = _unwrap(self._path._type())
        element = None if base is None or base.form == "any" else base.element
        return element is None or not element.bson.isdisjoint(("object", "*"))

    def _through(self) -> bool:
        """Whether the path may go through an array (any element's), where ``$not`` means none."""
        path = self._path
        stored = path._stored
        if path._array:
            return True
        if len(stored) < 2:
            return False
        if path._model is None or path._root in (_FREE, _ELEMENT):
            return True
        return any(
            (base := _unwrap(_type_at(path, stored[:depth]))) is None or base.form == "any"
            for depth in range(1, len(stored))
        )

    def _flat(self) -> bool:
        """Whether ``$expr`` reads the path as filters do: from the top, through no array or untyped value."""
        path = self._path
        stored = path._stored
        if path._array or path._positional():
            return False
        if path._root == _FREE:
            return len(stored) == 1
        if path._root != _ABSOLUTE:
            return False
        return all(
            (base := _unwrap(_type_at(path, stored[:depth]))) is not None and base.form not in ("any", *_ARRAYS)
            for depth in range(1, len(stored))
        )

    def _ambiguous(self, comparison: str, *, through: bool) -> TypeError:
        path = self._path
        if through:
            return TypeError(
                f"{self!r} {comparison}: {path!r} may go through an array, and its elements may be documents, whose "
                "keys MongoDB cannot tell from indexes; compare in elem_match() of the outer array"
            )
        return TypeError(
            f"{self!r} {comparison}: the elements of {path!r} may be documents, whose keys MongoDB cannot tell from "
            "indexes, and only a field at the top of a filter can be counted ($expr); compare with ==, != or 0 "
            "(size() > 0), or write the filter with bsonic.raw_filter()"
        )

    def _at_least(self, length: int, comparison: str) -> Condition:
        if length == 0:
            return self._is_array()
        if not self._documents():
            return self._at(length - 1).exists()
        if length == 1:
            if self._through():
                raise self._ambiguous(comparison, through=True)
            return _Field(self._path, (("$type", "array"), ("$not", {"$size": 0})))
        if self._flat():
            return _SizeExpression(self._path, "$gte", length)
        raise self._ambiguous(comparison, through=False)

    def _at_most(self, length: int, comparison: str) -> Condition:
        if length == 0:
            return _Field(self._path, (("$size", 0),))
        if not self._documents():
            return _Shorter(self._path, length)
        if self._flat():
            return _SizeExpression(self._path, "$lte", length)
        raise self._ambiguous(comparison, through=False)

    def _room(self, length: int, comparison: str) -> Condition:
        """No array of more than ``length`` elements: missing, null, or short enough (for guards)."""
        if not self._documents():
            return self._at(length).not_exists()
        return _Not(self._at_least(length + 1, comparison))

    def __eq__(self, length: int) -> Condition:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
        """``{path: {"$size": length}}``."""
        return _Field(self._path, (("$size", _index(length)),))

    def __ne__(self, length: int) -> Condition:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
        """Not of that length (also matches documents without the array)."""
        return _Not(self == length)

    __hash__ = object.__hash__

    def __gt__(self, length: int) -> Condition:
        """An array with an element at index ``length``."""
        length = _index(length)
        return self._at_least(length + 1, f"> {length}")

    def __ge__(self, length: int) -> Condition:
        """An array with an element at index ``length - 1`` (any array for 0)."""
        length = _index(length)
        return self._at_least(length, f">= {length}")

    def __lt__(self, length: int) -> Condition:
        """An array without an element at index ``length - 1``."""
        length = _index(length)
        if length == 0:
            raise ValueError(f"{self!r} < 0 never holds")
        return self._at_most(length - 1, f"< {length}")

    def __le__(self, length: int) -> Condition:
        """An array without an element at index ``length``."""
        length = _index(length)
        return self._at_most(length, f"<= {length}")

    def between(self, low: int, high: int) -> Condition:
        """``low <= size <= high``."""
        return _And((self >= low, self <= high))

    @override
    def __repr__(self) -> str:
        return f"{self._path!r}.size()"


def F(name: LiteralString) -> Path[Any]:  # noqa: N802 - the conventional name of field references
    """An untyped path by its stored name: ``F("legacy.code")``.

    For keys that no field declares, and for fields inside the class body that declares them.
    Values compared with it are stored as given (keys checked). ``name`` is a ``LiteralString``:
    a path that an API client chooses goes through :func:`path` and its allowlist.

    Raises:
        ValueError: A part of the name is empty, starts with ``$`` or holds a NUL.
    """
    if not isinstance(name, str):
        raise TypeError(f"F() takes the path as a str, got {type(name).__name__}")
    parts = tuple(name.split("."))
    for part in parts:
        if not part or part.startswith("$") or "\0" in part:
            raise ValueError(f"F({name!r}): each part of a path is a non-empty key without a leading '$' or NUL")
    return Path._make(None, _FREE, name, parts, None, None, False)


@overload
def attr[T](path: Attr[T], /) -> Attr[T]: ...  # type: ignore[overload-overlap]  # a stored property's path
@overload
def attr[T](path: T, /) -> Attr[T]: ...
def attr(path: Any, /) -> Attr[Any]:
    """A field of a pydantic model as type checkers see a native model's: ``bsonic.attr(Customer.email)``.

    At runtime ``Customer.email`` is already the field's path, and this returns it. Type checkers
    see a pydantic model's class attributes as values (``str``), so ``Customer.email == x`` is
    ``bool`` to them; ``bsonic.attr(Customer.email) == x`` is a typed condition, and
    ``bsonic.attr(Customer.visits).increment()`` a typed update action, as on native models. A
    stored property (``bsonic.stored``) is a path to type checkers already, and stays one.

    Raises:
        TypeError: ``path`` is not a path (a value, or a class attribute that is no field).
    """
    if not isinstance(path, Path):
        raise TypeError(
            f"bsonic.attr() takes a field of a model's class (bsonic.attr(Customer.email)), got {type(path).__name__}"
        )
    return cast("Attr[Any]", path)


def path(model: type, name: str, *, allow: Iterable[Path[Any]]) -> Path[Any]:
    """The path of ``model`` named ``name``, if ``allow`` has it: for names that API clients choose.

    ``query.sort(bsonic.path(User, params.sort, allow=(User.name, User.created_at)))``. Names
    are the Python ones, dotted into embedded documents (``"address.city"``).

    Raises:
        ValueError: ``name`` is not one of ``allow``'s, or ``allow`` has a ``secret=True`` field,
            or a path whose documents hold one (whose order, in a sort, would reveal its values).
        TypeError: ``allow`` has a path of another model.
    """
    if not isinstance(name, str):
        raise TypeError(f"path() takes the name as a str, got {type(name).__name__}")
    found: Path[Any] | None = None
    names: list[str] = []
    for candidate in allow:
        if not isinstance(candidate, Path) or candidate._root != _ABSOLUTE or candidate._positional():
            raise TypeError(f"path(): allow= takes paths of {model.__name__} (User.name), got {candidate!r}")
        owner = candidate._model
        assert owner is not None
        if not (issubclass(owner, model) or issubclass(model, owner)):
            raise TypeError(f"path(): {candidate!r} is not a path of {model.__name__}")
        if _secret_on(candidate) is not None:
            raise ValueError(f"path(): {candidate!r} is a secret field, which cannot be allowed")
        inside = _secret_inside(_type_at(candidate, candidate._stored))
        if inside is not None:
            raise ValueError(f"path(): {candidate!r} holds a secret field ({inside}), which cannot be allowed")
        names.append(candidate._python)
        if found is None and candidate._python == name:
            found = candidate
    if found is None:
        # The name comes from a request: left out of the message, which ends up in logs.
        raise ValueError(f"path(): the name is not one of the allowed paths of {model.__name__} ({', '.join(names)})")
    return found


# ---- conditions --------------------------------------------------------------------------------


class Condition:
    """A filter: combine with ``&`` (and), ``|`` (or) and ``~`` (not), a list with :func:`and_`.

    Conditions nest at most 100 levels deep (``|`` inside ``&`` inside ``|`` ...): combining
    them deeper raises ``InvalidDocumentError``.

    ``to_filter()`` gives the MongoDB filter. Using a condition as a boolean (``and``, ``or``,
    ``not``, ``if``) raises ``TypeError``: it is always a mistake.
    """

    __slots__ = ()

    #: How many conditions nest in this one (``&`` in ``|`` in ``~``), it included: 0 for one
    #: that holds none, else at most :data:`_MAX_NESTING`.
    _depth: int = 0

    def _compile(self, context: _Context) -> dict[str, Any]:
        raise NotImplementedError

    def __and__(self, other: Condition | bool) -> Condition:
        return _joined(_And, self, _condition(other))

    def __rand__(self, other: Condition | bool) -> Condition:
        return _joined(_And, _condition(other), self)

    def __or__(self, other: Condition | bool) -> Condition:
        return _joined(_Or, self, _condition(other))

    def __ror__(self, other: Condition | bool) -> Condition:
        return _joined(_Or, _condition(other), self)

    def __invert__(self) -> Condition:
        return _Not(self)

    def __bool__(self) -> bool:
        raise TypeError(
            "a bsonic condition is not a boolean: combine conditions with & | ~ (not `and`, `or`, `not`), and "
            "pass them to find()"
        )

    def to_filter(self) -> dict[str, Any]:
        """The MongoDB filter, with values as bsonic reads them back (for logs, tests and ``Collection``).

        Raises:
            TypeError: The condition uses a path relative to an embedded document outside
                ``elem_match()``.
        """
        return _plain(_compile(self, _Context(None)))

    @override
    def __repr__(self) -> str:
        try:
            return f"Condition({_plain(_compile(self, _Context(None, lenient=True)))!r})"
        except Exception as error:  # noqa: BLE001 - a repr never raises
            return f"<Condition: {error}>"


def _typed(value: object, *, sort: bool = False) -> tuple[str, str] | None:
    """What a refusal of a typed object of bsonic's where a document goes calls it, and what to write.

    A condition, an update action or a sort key: a port that moves to typed conditions one call at
    a time hands them to raw collection calls, which take MongoDB's documents (#626). ``None`` for
    anything else. A path counts where a sort goes (``sort``), where it is a sort key.

    The native encoder asks it as it refuses a value, never on the way of a value it takes.
    """
    if isinstance(value, Condition):
        return (
            "a bsonic condition",
            "a raw collection takes its MongoDB filter, condition.to_filter(); or read and write through the "
            "model: Model.find(client, condition) and .count(), .ids(), .distinct(path), .update(...) or .delete()",
        )
    if isinstance(value, UpdateAction):
        return (
            "a bsonic update action",
            "update through the model, Model.find(client, condition).update(action); or give a raw collection an "
            'update document ({"$set": {"field": value}})',
        )
    if isinstance(value, SortKey) or (sort and isinstance(value, Path)):
        return (
            "a bsonic sort key" if isinstance(value, SortKey) else "a bsonic path",
            'sort through the model, Model.find(client).sort(key); or give a raw collection a dict ({"field": -1})',
        )
    return None


def _condition(value: object) -> Condition:
    if isinstance(value, Condition):
        return value
    raise _not_a_condition(value)


#: Where the moving guide shows dict filters as typed conditions.
_RAW_FILTERS_GUIDE: Final = "bsonic guide moving-from-another-odm#raw-dict-filters-become-typed-conditions"


def _not_a_condition(value: object) -> TypeError:
    """The error of something given where a condition goes (a filter of ``find()``, ``&``, ``and_()``)."""
    if isinstance(value, Mapping):
        return TypeError(
            "expected a bsonic condition, got a dict filter: write it as typed conditions (Customer.name == "
            '"Ada"; bsonic.attr(Customer.name) == "Ada" on pydantic models), or wrap a filter of constants in '
            f"bsonic.raw_filter({{...}}); a value from a request never goes in a raw filter ({_RAW_FILTERS_GUIDE})"
        )
    if isinstance(value, Path):
        return TypeError(f"expected a bsonic condition, got the path {value!r}: compare it ({value!r} == value)")
    hint = (
        "; did you compare two values rather than a path (User.age == 3)? To match no document, pass bsonic.or_() "
        "(of no conditions); to match every document, call find() without a condition"
        if isinstance(value, bool)
        else ""
    )
    return TypeError(f"expected a bsonic condition, got {type(value).__name__}{hint}")


def _plain(value: Any) -> Any:
    if isinstance(value, EncodedValue):
        return value.decode()
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _is_operators(document: Mapping[str, Any]) -> bool:
    """Whether a compiled filter tests a value itself (``{"$gte": 1}``), not fields."""
    return bool(document) and all(key.startswith("$") and key not in _LOGICAL for key in document)


def _merge(parts: list[dict[str, Any]], where: str) -> dict[str, Any]:
    """Parts that must all hold, as one document, or ``$and`` when that cannot be.

    Keys that differ go side by side, and the operators of one key together
    (``{"qty": {"$gte": 1, "$lt": 5}}``).
    """
    if len(parts) == 1:
        return parts[0]
    operators = [_is_operators(part) for part in parts]
    if any(operators) and not all(operators):
        raise TypeError(f"{where}: conditions on the element itself and on its fields cannot combine")
    merged: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            known = merged.get(key)
            if known is None:
                merged[key] = value
            elif (
                isinstance(known, dict)
                and isinstance(value, dict)
                and _is_operators(known)
                and _is_operators(value)
                and not known.keys() & value.keys()
            ):
                merged[key] = {**known, **value}
            elif all(operators):
                raise TypeError(f"{where}: two conditions on the element itself use {key}; combine them in one")
            else:
                return {"$and": parts}
    return merged


class _Context:
    """Where a condition, sort or update is compiled, and what its paths may be.

    Attributes:
        model: The model of the query (absolute paths must be of its class, a base or a subclass).
        documents: Inside ``elem_match()``, ``pull()`` or ``where()``: the element's document
            classes; ``None`` at the top level.
        element: Inside ``elem_match()``, ``pull()`` or ``where()``: the element's type.
        prefix: The identifier of a ``where()`` array filter, put before its paths.
        update: Compiling an update: ``$[]`` and ``$[x]`` are allowed.
        lenient: ``repr()``: no checks, and the values of secret fields hidden.
        filters: The array filters of an update, by the ``where()`` they come from.
    """

    __slots__ = ("documents", "element", "filters", "lenient", "model", "prefix", "scopes", "seen", "update")

    def __init__(
        self,
        model: type | None,
        *,
        documents: tuple[type, ...] | None = None,
        prefix: str = "",
        update: bool = False,
        lenient: bool = False,
        filters: dict[_Matching, tuple[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.model = model
        self.documents = documents
        self.element: TypeSpec | None = None
        self.prefix = prefix
        self.update = update
        self.lenient = lenient
        self.filters = filters
        #: The models whose absolute paths were compiled, when asked for (:func:`models_of`).
        self.seen: set[type] | None = None
        #: The scopes of the paths that :meth:`operand` compiles, when a condition of several paths
        #: (an expression's comparison) collects them (:meth:`scope`).
        self.scopes: list[dict[str, Any]] | None = None

    def inside(self, element: TypeSpec | None, prefix: str = "") -> _Context:
        """The context of the conditions on the elements of an array whose elements are of type ``element``."""
        context = _Context(
            self.model,
            documents=_documents_of(element),
            prefix=prefix,
            update=False,
            lenient=self.lenient,
            filters=self.filters,
        )
        context.element = element
        return context

    def missing(self, operand: object) -> bool:
        """Whether an operand of an expression may be null or missing here where its type says it is not.

        Never in a filter or an update; in an aggregation, where an earlier stage left it out
        (``unwind()`` with ``preserve_empty=True``).
        """
        return False

    def key(self, path: Path[Any]) -> str:
        """The stored path to put in a filter or an update, checked for this context."""
        if not self.lenient:
            self._check(path)
        parts: list[str] = []
        for segment in path._stored:
            if isinstance(segment, str):
                parts.append(segment)
            elif isinstance(segment, _Each):
                parts.append("$[]")
            else:
                parts.append(f"$[{self._identifier(segment)}]")
        key = ".".join(parts)
        if self.prefix:
            return f"{self.prefix}.{key}" if key else self.prefix
        return key

    def note_scope(self, path: Path[Any]) -> None:
        """Adds the scope of ``path`` to :attr:`scopes`, where a comparison of expressions collects them."""
        scopes = self.scopes
        if scopes is not None:
            scope = self.scope(path)
            if scope is not None and scope not in scopes:
                scopes.append(scope)

    def scope(self, path: Path[Any]) -> dict[str, Any] | None:
        """What limits a condition on ``path`` to the documents that have its field (``None``: nothing).

        A path of a subclass of the query's model whose field the subclass declares (``Dog.toy``
        in a query of ``Pet``): the condition on the type attribute that keeps the entities of the
        class that declares it, and of its subclasses (ADR 0061). A condition on such a field means
        that class's field: other classes of the hierarchy may store another field of the same name.
        """
        owner = path._model
        model = self.model
        if owner is model or model is None or self.documents is not None or path._root != _ABSOLUTE:
            return None  # (the paths of the query's own model: an identity test is all they pay)
        assert owner is not None
        generation = _delete_rules._generation  # read first: a class created meanwhile makes the answer stale
        known: tuple[type, object, dict[str, Any] | None] | None = getattr(path, "_scope", None)
        if known is not None and known[0] is model and known[1] is generation:
            return known[2]
        # A base's path, or one of documents that an aggregation looked up, have none.
        found = _subclass_scope(model, owner, path._stored[0]) if issubclass(owner, model) else None
        path._scope = (model, generation, found)  # replaced whole
        return found

    def operand(self, path: Path[Any], what: str) -> str:
        """``"$stored.path"``: the path as a field path of an aggregation expression, checked for this context.

        An expression reads a path through an array as the list of its elements' values, and an
        index (``tags.0``) as a field name, which the path's type does not say: both are refused, as
        are the paths of an array's elements (``elem_match()``, ``pull()``, ``where()``), since
        ``$expr`` reads fields from the top of the document only.

        Raises:
            TypeError: The path cannot be read by an expression here.
        """
        if path._root == _ELEMENT or self.documents is not None:
            raise TypeError(
                f"{what}: {path!r} is inside elem_match(), pull() or where(), and expressions ($expr) read the fields "
                "of the document itself: compare the element's fields with values there, or use the expression at "
                "the top of the filter"
            )
        if path._positional():
            raise TypeError(f"{what}: {path!r} names elements for updates (each(), where()), not a value")
        key = self.key(path)
        if self.scopes is not None:
            self.note_scope(path)
        if not self.lenient:
            stored = path._stored
            for depth in range(1, len(stored)):
                parent = _unwrap(_type_at(path, stored[:depth]))
                if parent is None or parent.form not in _ARRAYS:
                    continue
                segment = stored[depth]
                if isinstance(segment, str) and segment.isdigit() and parent.form in ("list", "tuple"):
                    raise TypeError(
                        f"{what}: {path!r} names an element by its position, which expressions read as a field name"
                    )
                raise TypeError(
                    f"{what}: {path!r} goes through the array {'.'.join(map(str, stored[:depth]))!r}, which "
                    "expressions read as the list of its elements' values"
                )
        return f"${key}"

    def elements(self, path: Path[Any], what: str) -> str:
        """``"$stored.path"``: an array whose elements an expression reads one by one (``$map``'s input)."""
        return self.operand(path, what)

    def _identifier(self, matching: _Matching) -> str:
        filters = self.filters
        if filters is None:
            return "…"
        known = filters.get(matching)
        if known is not None:
            return known[0]
        identifier = f"l{len(filters)}"
        filters[matching] = (identifier, {})  # reserved before its own where()s get theirs
        compiled = _compile(matching.condition, self.inside(matching.element, identifier))
        filters[matching] = (identifier, compiled)
        return identifier

    def _check(self, path: Path[Any]) -> None:
        if not self.update and path._positional():
            raise TypeError(f"{path!r} names elements for updates (each(), where()); in filters, use elem_match()")
        root = path._root
        if root in (_FREE, _ELEMENT):
            return
        owner = path._model
        assert owner is not None
        if self.documents is None:
            if root == _RELATIVE:
                raise TypeError(
                    f"{path!r} is relative to {owner.__name__} documents: use it inside elem_match(), pull() or "
                    f"where() of the array that holds them (Order.lines.elem_match(Line.sku == ...)), or in the value "
                    "of expr.sum_of() of it"
                )
            if root == _ABSOLUTE and self.seen is not None:
                self.seen.add(owner)
            model = self.model
            if model is not None and owner is not model:
                if issubclass(model, owner):
                    check_redeclared(path, model)
                elif not issubclass(owner, model):
                    hint = _shared(path, model)
                    raise TypeError(f"{path!r} is a path of {owner.__name__}, not of {model.__name__}{hint}")
            return
        if root == _ABSOLUTE:
            names = " | ".join(cls.__name__ for cls in self.documents) or "the element"
            raise TypeError(
                f"{path!r} is a path of {owner.__name__} documents; inside elem_match(), pull() and where() use "
                f"the paths of {names}, or the element the function receives"
            )
        if not any(issubclass(owner, cls) or issubclass(cls, owner) for cls in self.documents):
            names = " | ".join(cls.__name__ for cls in self.documents) or "values"
            raise TypeError(f"{path!r} is not a field of the array's elements ({names})")


def check_redeclared(path: Path[Any], model: type) -> None:
    """Refuses a path of a base of ``model`` whose field ``model`` declares again under another stored name or type.

    Such a path compiles to the base's stored name and checks values against the base's type: a
    condition on it would match nothing in ``model``'s documents, and an update would write a value
    they cannot read back. A field ``model`` declares alike (another default, say) keeps its base's
    path. Found once per base and stored key, in ``model``'s schema (classes do not change once made).

    Raises:
        TypeError: ``model`` declares the field differently; the message names ``model``'s own path.
    """
    if getattr(path, "_alike", None) is model:
        return  # (a path a query of the model took before: an attribute read is all it pays)
    stored = path._stored
    if not stored:
        return
    owner = path._model
    assert owner is not None
    known = schema_of(model).redeclared
    key = (owner, stored[0])
    found = known.get(key, _UNRESOLVED)
    if found is _UNRESOLVED:
        found = known[key] = _redeclared(owner, model, stored[0])
    if found is None:
        path._alike = model
        return
    name, differences = found
    written = f"{model.__name__}.{path._python}"
    if is_pydantic(model):
        written = f"bsonic.attr({model.__name__}.{name}){path._python[len(name) :]}"
    raise TypeError(
        f"{path!r} is a path of {owner.__name__}, whose {name} {model.__name__} declares again ({differences}): "
        f"use {written}"
    )


def _redeclared(owner: type, model: type, stored: object) -> tuple[str, str] | None:
    """The field of ``owner`` stored as ``stored`` and how ``model`` declares it differently (``None``: alike)."""
    declared = schema_of(owner).by_stored.get(stored) if isinstance(stored, str) else None
    if declared is None:
        return None
    found = schema_of(model).declared.get(declared.name)
    if found is None:
        return None
    differences: list[str] = []
    if found.stored != declared.stored:
        differences.append(f"stored as {found.stored!r}, not {declared.stored!r}")
    if not _narrows(found.type, declared.type):
        differences.append(f"of type {found.type.name}, not {declared.type.name}")
    return (declared.name, "; ".join(differences)) if differences else None


def check_reached(
    actions: Sequence[object], model: type, exact: bool = False, method: str = "update", schema: Schema | None = None
) -> None:
    """Refuses, before any I/O, an action that writes a value a model the update reaches cannot read (issue #553).

    An action checks its value against the type of its path's model. Where a model whose documents
    the update changes declares the field with another type (a subclass that narrows the base's
    ``str`` to a ``Literal``, or a polymorphic subclass of ``model`` that declares it again), the
    action is built again, with the same arguments, through that model's path, and refused as that
    path refuses it: ``Sub.find(...).update(Base.kind.set("zzz"))`` as ``Sub.kind.set("zzz")``.

    The documents an update reaches are those of ``model`` and of its subclasses (a polymorphic
    model's collection holds both); with ``exact``, an update of one instance, those of ``model``
    alone, as an upsert's insert (``set_on_insert()``) stores. Found once per path's model and
    field, and again once a model class is created. ``method`` names the call in messages, and
    ``schema`` is ``model``'s, when the caller has it.

    Raises:
        ValidationError: A model reached refuses the value (or ``TypeError``, ``ValueError``: the
            action, as its path's methods refuse it).
    """
    if schema is None:
        schema = schema_of(model)
    generation = _delete_rules._generation  # read first: a class created meanwhile makes the answer stale
    known = schema.reached
    if known[0] is not generation:
        known = (generation, {}, {})
        schema.reached = known  # replaced whole: a thread never pairs one generation with another's answers
    differs = known[1].get(exact)
    if differs is None:
        differs = known[1][exact] = _typed_otherwise(model, exact)
    if not differs:
        return  # (most models: no class the update reaches, nor a base, declares a field with another type)
    found: Any
    for action in actions:
        if type(action) is not UpdateAction or (path := action.path) is None or path._root != _ABSOLUTE:
            continue  # (a raw_update() or raw_pipeline(): none of bsonic's checks apply)
        stored = path._stored
        if not stored:
            continue
        key = (path._model, stored[0], exact)
        found = known[2].get(key, _UNRESOLVED)
        if found is _UNRESOLVED:
            found = known[2][key] = _declared_otherwise(path._model, stored[0], model, exact)
        for reached, name in found:
            if reached is model or action.operator != "$setOnInsert":  # (an insert stores a document of model)
                _build_again(action, path, reached, name, model, method)


def _typed_otherwise(model: type, exact: bool) -> bool:
    """Whether the models an update of ``model`` reaches, and its bases, declare a field with types that differ."""
    classes = [model] if exact else [model, *subclasses(model)]
    classes.extend(cls for cls in model.__mro__[1:] if type.__getattribute__(cls, "__dict__").get("__bsonic_created__"))
    types: dict[str, tuple[str, tuple[type, ...]]] = {}
    for cls in classes:
        for name, field in schema_of(cls).declared.items():
            typed = (field.type.name, field.type.documents)
            if types.setdefault(name, typed) != typed and field.role != "id":  # (bsonic.Model's id: an ObjectId)
                return True
    return False


def _declared_otherwise(owner: type | None, stored: object, model: type, exact: bool) -> tuple[tuple[type, str], ...]:
    """The models an update of ``model`` reaches that declare ``owner``'s field stored as ``stored`` with another type.

    Each with the field's name. Models that store the field under another name are left out: a
    query of ``model`` refuses the path of such a field (:func:`check_redeclared`), and the base's
    key is no field of a subclass that does.
    """
    if owner is None or not isinstance(stored, str) or not (issubclass(model, owner) or issubclass(owner, model)):
        return ()
    declared = schema_of(owner).by_stored.get(stored)
    if declared is None:
        return ()
    found: list[tuple[type, str]] = []
    for cls in (model,) if exact else (model, *subclasses(model)):
        if cls is owner:
            continue
        schema = schema_of(cls)
        if schema.abstract and cls is not model:
            continue  # (no documents of its own; its subclasses are among these)
        field = schema.declared.get(declared.name)
        if field is None or field.stored != declared.stored:
            continue
        if field.type.name != declared.type.name or field.type.documents != declared.type.documents:
            found.append((cls, declared.name))
    return tuple(found)


def _build_again(action: UpdateAction, path: Path[Any], reached: type, name: str, model: type, method: str) -> None:
    """Builds ``action`` again through ``reached``'s path of the field ``name`` (:func:`check_reached`)."""
    call = getattr(action, "_call", None)
    if call is None:  # (every update action of a path records its call: a safeguard)
        raise TypeError(
            f"{path!r}: {reached.__name__} declares {name} with another type; build the action with "
            f"{reached.__name__}'s path of it"
        )
    build, args, kwargs = call
    try:
        build(_path_in(path, reached, name), *args, **kwargs)
    except (ValidationError, TypeError, ValueError, AttributeError) as error:
        if reached is model:
            raise  # (what the model's own path raises: Sub.kind.set("zzz"))
        message = (
            f"{method}() of {model.__name__}: {path!r} writes the documents of {reached.__name__} too, whose {name} "
            f"is {schema_of(reached).declared[name].type.name} ({error}): update them through "
            f"client.model({reached.__name__}), and the others through the model of each"
        )
        if isinstance(error, ValidationError):
            raise validation_error(message, getattr(error, "errors", ())) from None
        raise type(error)(message) from None


def _path_in(path: Path[Any], model: type, name: str) -> Path[Any]:
    """``model``'s path of what ``path`` names, a path into ``model``'s field ``name`` (``path``'s own field)."""
    paths: Mapping[str, Path[Any]] = type.__getattribute__(model, "__bsonic_paths__")
    found = paths[name]
    for segment in path._stored[1:]:
        if isinstance(segment, _Each):
            found = found.each()  # type: ignore[misc]  # (a path of a list: each() takes a protocol)
        elif isinstance(segment, _Matching):
            element = found._element()
            found = found._child(f"{found._python}.where(…)", segment, None, element._type())
        else:
            base = _unwrap(found._type())
            if base is None or base.form in ("any", "dict"):
                found = found[segment]
            elif base.form in _ARRAYS:
                found = found[int(segment)]
            else:
                field = next(
                    (
                        each
                        for cls in _documents_of(base)
                        if (each := schema_of(cls).by_stored.get(segment)) is not None
                    ),
                    None,
                )
                if field is None:
                    raise AttributeError(f"{found!r} has no field stored as {segment!r} ({path!r})")
                found = found._attribute(field.name)
    return found


def _same_type(one: TypeSpec, other: TypeSpec) -> bool:
    """Whether two declarations of a field are one type, perhaps written in another order.

    ``int | str`` and ``str | int``, ``Literal["a", "b"]`` and ``Literal["b", "a"]``, or ``A | B``
    and ``B | A`` of embedded documents (inside ``None``, lists and dicts too): each class names its
    unions in the order it wrote them, and a path reads the field of both alike.
    """
    if one.name == other.name and one.documents == other.documents:
        return True
    if one.form != other.form or one.nullable != other.nullable or set(one.documents) != set(other.documents):
        return False
    if one.form == "tagged":
        # ("tagged", name, the tag's key, {tag: plan}, a function, ...): the key and the members' tags
        # and plans, as names that match compare them (each field makes a function of its own).
        return isinstance(one.kind, tuple) and isinstance(other.kind, tuple) and one.kind[2:4] == other.kind[2:4]
    if one.inner is not None and other.inner is not None:  # X | None
        return _same_type(one.inner, other.inner)
    if one.element is not None and other.element is not None:  # a list's, a set's or a dict's
        return _same_type(one.element, other.element)
    if one.form == "union":
        return len(one.members) == len(other.members) and all(
            any(_same_type(member, each) for each in theirs)
            for mine, theirs in ((one.members, other.members), (other.members, one.members))
            for member in mine
        )
    return _narrows(one, other) and _narrows(other, one)


def _narrows(found: TypeSpec, declared: TypeSpec) -> bool:
    """Whether ``found`` is ``declared``, or a narrower type of it whose values ``declared`` reads alike.

    ``Literal["a"]`` or a ``StrEnum`` of ``str``, ``int`` of ``int | None``, a member of a union, a
    subclass of an embedded document, a reference to a subclass, a list of narrower elements: the
    base's path reads every document of the model as the base's type does. Types that only share a
    BSON type (``UUID`` and ``bytes``, ``date`` and ``datetime``, references to unrelated models,
    a field stored by a codec) are not narrower.
    """
    if found.name == declared.name and found.documents == declared.documents:
        return True
    if (declared.inner or declared).form == "any":  # (Any, or Any | None: any value the base encodes as it is)
        return (found.inner or found).form != "codec"  # (a codec's field stores its values its own way)
    if found.nullable and not declared.nullable:
        return False
    found = found.inner or found
    declared = declared.inner or declared
    if found.name == declared.name and found.documents == declared.documents:
        return True
    if found.form == "union":
        return all(_narrows(member, declared) for member in found.members)
    if declared.form == "union":
        return any(_narrows(found, member) for member in declared.members)
    if found.literal is not None:
        return found.bson <= declared.bson and all(declared.accepts(value) for value in found.literal)
    if found.form == "enum" and declared.form != "enum":  # stored as its values: ("enum", name, class, by value)
        return found.bson <= declared.bson and all(declared.accepts(value) for value in found.kind[3])
    if found.form != declared.form:
        return False
    if found.form == "document":
        return all(any(issubclass(cls, base) for base in declared.documents) for cls in found.documents)
    if found.form == "ref":  # ("ref", name, how the id is stored, the model)
        target, base = found.kind[3], declared.kind[3]
        return (
            found.kind[2] == declared.kind[2]
            and isinstance(target, type)
            and isinstance(base, type)
            and issubclass(target, base)
        )
    if found.element is not None and declared.element is not None:
        return _narrows(found.element, declared.element)
    return False


def _shared(path: Path[Any], model: type) -> str:
    """The hint of a path of a model given to a query of another: the path of an abstract base of both."""
    owner = path._model
    assert owner is not None
    name = re.match(r"[^.\[]*", path._python)
    field = name.group() if name is not None else path._python
    for base in owner.__mro__[1:]:
        options = type.__getattribute__(base, "__dict__").get("__bsonic_options__")
        if options is None or not options.abstract or not issubclass(model, base):
            continue
        infos = type.__getattribute__(base, "__dict__").get("__bsonic_infos__") or {}
        if field not in infos:
            continue
        declared = schema_of(base).declared.get(field)
        if declared is None or any(
            (found := schema_of(cls).declared.get(field)) is None
            or found.stored != declared.stored
            or not _narrows(found.type, declared.type)
            for cls in (owner, model)
        ):
            return ""  # one of them declares it again, otherwise: the base's path would not read its documents
        written = f"{base.__name__}.{path._python}"
        if is_pydantic(base):
            written = f"bsonic.attr({base.__name__}.{field}){path._python[len(field) :]}"
        return f"; the path of their abstract base, {written}, is a path of both"
    return ""


def _compile(condition: Condition, context: _Context) -> dict[str, Any]:
    return condition._compile(context)


def declaring_class(model: type, name: str) -> type:
    """The class that declares the field ``name`` of ``model``: its most basic class that has it as ``model`` does.

    A path reached through a subclass (``Bird.vet`` of a field that ``Animal`` declares) is the
    field of every class that has it. A subclass that declares the field again with another type
    (``Ref[Dog]`` where its base has ``Ref[Pet]``) declares a field of its own.
    """
    own = schema_of(model).declared.get(name)  # a field, or a stored property
    if own is None:
        return model
    kind = own.type.kind
    for klass in reversed(model.__mro__):
        if "__bsonic_infos__" not in type.__getattribute__(klass, "__dict__"):
            continue
        field = schema_of(klass).declared.get(name)
        if field is not None and field.type.kind == kind:
            return klass
    return model


def _subclass_scope(model: type, owner: type, stored: object) -> dict[str, Any] | None:
    """:meth:`_Context.scope` of a path of ``owner``, a subclass of ``model``, whose top-level stored key is ``stored``.

    Found once per pair of classes and key, and again once a model class is created (a new
    subclass is one more entity).
    """
    schema = schema_of(owner)
    generation = _delete_rules._generation  # read first: a class created meanwhile makes the answer stale
    known = schema.scopes
    if known[0] is not generation:
        known = (generation, {})
        schema.scopes = known  # replaced whole: a thread never pairs one generation with another's scopes
    key = (model, stored)
    found = known[1].get(key, _UNRESOLVED)
    if found is _UNRESOLVED:
        found = None
        field = schema.by_stored.get(stored) if isinstance(stored, str) else None
        if field is not None:
            declaring = declaring_class(owner, field.name)
            if declaring is not model and issubclass(declaring, model):
                attribute = type.__getattribute__(model, "__bsonic_options__").type_attribute or "_type"
                entities = sorted(
                    {
                        entity
                        for klass in (declaring, *subclasses(declaring))
                        if (entity := type.__getattribute__(klass, "__bsonic_options__").entity) is not None
                    }
                )
                # No entities: the classes store no type attribute to tell them apart (no scope, as
                # their repository has none).
                found = {attribute: {"$in": entities}} if entities else None
        known[1][key] = found
    return found


def _scoped(document: dict[str, Any], scope: dict[str, Any] | None) -> dict[str, Any]:
    """A leaf condition's ``document`` limited by ``scope`` (:meth:`_Context.scope`), where the condition stands.

    ``document`` is one the condition just built, which this changes.
    """
    if scope is None:
        return document
    for attribute in scope:  # one: the type attribute
        if attribute in document:
            return {"$and": [document, scope]}
    document.update(scope)  # (a document the condition just built)
    return document


def _scoped_all(document: dict[str, Any], scopes: list[dict[str, Any]]) -> dict[str, Any]:
    """``document`` limited by each of ``scopes`` (an expression of the fields of several classes)."""
    if len(scopes) > 1:  # those of the narrowest classes: Dog.toy > Dog.legs (Mammal's) needs dogs only
        entities = [set(next(iter(scope.values()))["$in"]) for scope in scopes]  # {attribute: {"$in": [...]}}
        scopes = [
            scope for scope, own in zip(scopes, entities, strict=True) if not any(other < own for other in entities)
        ]
    if not scopes:
        return document
    if len(scopes) == 1:
        return _scoped(document, scopes[0])
    return {"$and": [document, *scopes]}  # (of disjoint classes: no document has both fields)


def models_of(condition: Condition | bool | None, actions: Iterable[Any] = ()) -> set[type]:
    """The models that the absolute paths of a condition and of update actions are of (none: no paths)."""
    context = _Context(None)
    context.seen = set()
    if condition is not None:
        _compile(_condition(condition), context)
    for action in actions:
        path = action.path if isinstance(action, UpdateAction) else None
        if path is not None and path._root == _ABSOLUTE and path._model is not None:
            context.seen.add(path._model)
    return context.seen


def compile_filter(condition: Condition | None, model: type | None = None) -> dict[str, Any]:
    """The filter document of ``condition`` (``{}`` for ``None``) for a query of ``model``, values encoded.

    Raises:
        TypeError: The condition is no condition, uses a path of another model, or holds what
            MongoDB refuses in a filter (two text searches, ``near()`` under ``|``, ...).
    """
    if condition is None:
        return {}
    return compile_searched(condition, model)[0]


def compile_searched(condition: Condition, model: type | None = None) -> tuple[dict[str, Any], bool, bool]:
    """:func:`compile_filter` of a condition, and whether it holds a ``text_search()`` and a ``near()``.

    Raises:
        TypeError: As :func:`compile_filter`.
    """
    checked = _condition(condition)
    text, near = searches((checked,))
    compiled = _compile(checked, _Context(model))
    if model is not None and (  # (inlined sorts_meta(): ~20 ns, which other models pay)
        (options := model.__bsonic_options__).timeseries is not None or options.view_on is not None
    ):
        meta = sorted_meta(model)
        if meta is not None:
            compiled = sort_meta(compiled, meta)
    return compiled, text, near


def sorts_meta(model: type) -> bool:
    """Whether ``model`` may read a time series collection's meta field: a time series model's, or a view's.

    A quick check before :func:`sorted_meta`, which tells.
    """
    options = model.__bsonic_options__
    return options.timeseries is not None or options.view_on is not None


def sorted_meta(model: type | None) -> str | None:
    """The stored name of the meta field of ``model``'s time series collection, if it is one with one.

    MongoDB stores the embedded documents of that field with their fields sorted (ADR 0053), so
    the documents that conditions compare it with and that updates set it to are sorted too
    (:func:`sort_meta`). A view of a time series collection (or of such a view) reads the
    documents as the collection stores them: its field of the meta field's stored name is sorted
    alike, and none of its fields when it has none of that name.
    """
    if model is None:
        return None
    options = getattr(model, "__bsonic_options__", None)
    source = model
    while options is not None and options.view_on is not None:
        source = options.view_on
        options = type.__getattribute__(source, "__bsonic_options__")
    timeseries = options.timeseries if options is not None else None
    if timeseries is None or timeseries.meta_field is None:
        return None
    from bsonic.indexes import collection_root, timeseries_fields

    meta = timeseries_fields(collection_root(source))[1]
    if source is not model and all(spec.stored != meta for spec in schema_of(model).fields.values()):
        return None
    return meta


def sort_meta(compiled: dict[str, Any], meta: str) -> dict[str, Any]:
    """``compiled`` (a filter, or an update document) with the documents of the meta field ``meta`` sorted.

    The encoded values (bsonic's own: never those of ``raw_filter()`` or ``raw_update()``) given to
    the paths of the meta field, or of what it holds, get the fields of their documents sorted by
    name, byte by byte, at every level, as a time series collection stores its meta field when a
    document is inserted (issue #412): an equality with a whole document then finds what bsonic
    and other writers inserted, and what an update sets is stored as an insert stores it.
    """
    sorted_document: dict[str, Any] = {}
    prefix = f"{meta}."
    for key, value in compiled.items():
        if key == meta or key.startswith(prefix):
            value = _sorted_values(value)
        elif key == "$expr":
            value = sort_meta_expression(value, meta)
        elif key.startswith("$") and key not in ("$text", "$where"):  # $and, $or, $nor; update operators
            if isinstance(value, dict):
                value = sort_meta(value, meta)
            elif isinstance(value, list):
                value = [sort_meta(part, meta) if isinstance(part, dict) else part for part in value]
        sorted_document[key] = value
    return sorted_document


#: The operators of the expressions that bsonic builds which compare their two arguments.
_EXPRESSION_COMPARISONS: Final = frozenset({"$eq", "$ne", "$lt", "$lte", "$gt", "$gte", "$cmp"})


def sort_meta_expression(expression: Any, meta: str) -> Any:
    """``expression`` (compiled) with the documents that it compares with the meta field ``meta`` sorted.

    The encoded constants (``$literal``) that a comparison or an ``$in`` puts beside a value that
    may be the meta field's (a path of it, or an ``$ifNull`` or ``$cond`` that may give one), and
    those that such an ``$ifNull`` or ``$cond`` may give in its place, get the fields of their
    documents sorted, as :func:`sort_meta` sorts those of a filter: ``Reading.sensor.if_null(...)
    == sensor`` and ``expr.cond(Reading.sensor == sensor, ...)`` then compare as the stored
    documents do (#450).
    """
    if isinstance(expression, list):
        return [sort_meta_expression(part, meta) for part in expression]
    if not isinstance(expression, dict) or "$literal" in expression:
        return expression
    if len(expression) == 1:
        ((operator, arguments),) = expression.items()
        if operator in _EXPRESSION_COMPARISONS and isinstance(arguments, list) and len(arguments) == 2:
            if any(_holds_meta(argument, meta) for argument in arguments):
                arguments = [_sorted_branches(argument) for argument in arguments]
        elif operator == "$in" and isinstance(arguments, list) and len(arguments) == 2:
            if _holds_meta(arguments[0], meta):
                arguments = [arguments[0], _sorted_branches(arguments[1])]
        elif _holds_meta(expression, meta):  # an $ifNull or a $cond that may give the meta field's value
            expression = _sorted_branches(expression)
            arguments = expression[operator]
        return {operator: sort_meta_expression(arguments, meta)}
    return {key: sort_meta_expression(part, meta) for key, part in expression.items()}


def _holds_meta(expression: Any, meta: str) -> bool:
    """Whether a compiled expression may give a value of the meta field ``meta``: a path of it, an $ifNull or a $cond.

    Other operators compute values of their own (numbers, strings, ...), never a document of it.
    """
    if isinstance(expression, str):
        return expression == f"${meta}" or expression.startswith(f"${meta}.")
    if not isinstance(expression, dict) or len(expression) != 1:
        return False
    ((operator, arguments),) = expression.items()
    if operator == "$ifNull" and isinstance(arguments, list):
        return any(_holds_meta(argument, meta) for argument in arguments)
    if operator == "$cond" and isinstance(arguments, dict):
        return _holds_meta(arguments.get("then"), meta) or _holds_meta(arguments.get("else"), meta)
    return False


def _sorted_branches(expression: Any) -> Any:
    """``expression`` with the documents of the constants it may give sorted (``$literal``, $ifNull, $cond)."""
    if not isinstance(expression, dict) or len(expression) != 1:
        return expression
    ((operator, arguments),) = expression.items()
    if operator == "$literal":
        return {"$literal": _sorted_values(arguments)}
    if operator == "$ifNull" and isinstance(arguments, list):
        return {"$ifNull": [_sorted_branches(argument) for argument in arguments]}
    if operator == "$cond" and isinstance(arguments, dict):
        return {
            "$cond": {
                key: _sorted_branches(part) if key in ("then", "else") else part for key, part in arguments.items()
            }
        }
    return expression


def sort_values(compiled: dict[str, Any]) -> dict[str, Any]:
    """``compiled`` with the documents of all its encoded values sorted, as :func:`sort_meta` sorts them."""
    return {key: _sorted_values(value) for key, value in compiled.items()}


def _sorted_values(value: Any) -> Any:
    if type(value) is EncodedValue:
        return value.sorted()
    if isinstance(value, dict):
        return {key: _sorted_values(part) for key, part in value.items()}
    if isinstance(value, list):
        return [_sorted_values(part) for part in value]
    return value


class _Field(Condition):
    """Operators on one path: ``{path: {op: value, ...}}``."""

    __slots__ = ("operators", "path")

    def __init__(self, path: Path[Any], operators: tuple[tuple[str, Any], ...]) -> None:
        self.path = path
        self.operators = operators

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        key = context.key(self.path)
        if context.lenient and _hides(self.path, context.element):
            document = {name: value if name == "$exists" else _SECRET for name, value in self.operators}
        else:
            document = dict(self.operators)
        if not key:
            return document
        if self.path._model is context.model:
            return {key: document}
        return _scoped({key: document}, context.scope(self.path))


class _Equal(_Field):
    """An equality that keeps the value given (of a union whose member a field chooses, ``chosen_by=``)."""

    __slots__ = ("given",)

    def __init__(self, path: Path[Any], operators: tuple[tuple[str, Any], ...], given: Any) -> None:
        super().__init__(path, operators)
        self.given = given


def pinned_values(condition: Condition) -> dict[str, Any]:
    """What an upsert's insert takes from a filter's equalities on the fields of a ``chosen_by=`` pair.

    MongoDB copies a filter's top-level equalities (and those of its top-level ``&``) into the
    document an upsert inserts. This gives them by stored name, for top-level fields that choose
    the member of a union (their values, as the field's type holds them) and for such unions (as
    given, so that their member is known; left out where the given value is no member, and so
    cannot be told).
    """
    found: dict[str, Any] = {}
    pending = [condition]
    while pending:
        part = pending.pop()
        if isinstance(part, _And):
            pending.extend(part.parts)
            continue
        if not isinstance(part, _Field):
            continue
        path = part.path
        if len(path._stored) != 1 or path._root != _ABSOLUTE:
            continue
        if path._field is _UNRESOLVED and path._model is None:
            continue
        field = path._field_spec()
        if field is None or not field.paired:
            continue
        equal = dict(part.operators).get("$eq", _UNRESOLVED)
        if equal is _UNRESOLVED:
            continue
        if field.chosen is not None:
            if isinstance(part, _Equal):
                if type(part.given) not in field.chosen.by_tag.values():
                    continue
                equal = part.given
            elif equal is not None:
                continue
        else:
            tag = _plain(equal)
            stored = field.chooses[0].values  # {tag: value}: as the field's type holds the value
            equal = stored.get(tag, tag)
        found[field.stored] = equal
    return found


class _Near(_Field):
    """``$near``: a query has one, at its top level or under ``&`` (MongoDB's rule)."""

    __slots__ = ()

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        if context.documents is not None:
            raise TypeError(
                f"{self.path!r}.near() orders a query's documents by distance: it cannot be inside elem_match(), "
                "pull() or where(); use within_distance() (which finds a line or a polygon only when it lies inside "
                "the distance)"
            )
        return super()._compile(context)


class _TextSearch(Condition):
    """``$text``: a query has one, never under ``~`` or inside ``elem_match()`` (MongoDB's rule)."""

    __slots__ = ("operand",)

    def __init__(self, operand: dict[str, Any]) -> None:
        self.operand = operand

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        if context.documents is not None:
            raise TypeError(
                "bsonic.text_search() searches the text index of the query's collection: it cannot be inside "
                "elem_match(), pull() or where()"
            )
        return {"$text": dict(self.operand)}


#: The comparisons of ``$expr`` that MongoDB answers from an index where they compare a field with a constant
#: (never ``$ne``: 7.0 and 9.0 find no plan for it beside ``$text``).
_INDEXED_COMPARISONS: Final = frozenset({"$eq", "$lt", "$lte", "$gt", "$gte"})


def _never_indexed(document: Mapping[str, Any]) -> bool:
    """Whether no index can answer a compiled filter, whatever the deployment's indexes.

    MongoDB refuses ``$text`` under ``$or`` unless an index answers every other clause
    (``NoQueryExecutionPlans``). An ``$and`` needs one of its parts answered, an ``$or`` all of
    them; an ``$expr`` is answered where it compares a field with a constant (MongoDB rewrites
    those into index bounds; ``$ne`` never is), and ``$size`` never is. A ``$nor`` is answered
    only where it negates one condition, and never one that holds a ``$size`` or an ``$expr``
    other than an equality (7.0 answers none, 9.0 an equality). Anything else may be: ``False``
    when unsure.
    """
    entries = [(key, value) for key, value in document.items() if key != "$comment"]
    if not entries:
        return False
    return all(_never_indexed_entry(key, value) for key, value in entries)


def _never_indexed_entry(key: str, value: Any) -> bool:
    if key == "$and":
        return isinstance(value, list) and bool(value) and all(_never_indexed(part) for part in value)
    if key == "$nor":  # an index answers the negation of one condition at most
        if not isinstance(value, list) or not value:
            return False
        return len(value) > 1 or any(_never_indexed(part) or _never_negated(part) for part in value)
    if key == "$or":
        return isinstance(value, list) and any(_never_indexed(part) for part in value)
    if key == "$expr":
        return not _expression_indexed(value)
    if key.startswith("$"):
        return False
    if isinstance(value, Mapping) and value and _is_operators(value):
        return all(
            operator == "$size" or (operator == "$not" and isinstance(operand, Mapping) and set(operand) == {"$size"})
            for operator, operand in value.items()
        )
    return False


def _never_negated(document: Any) -> bool:
    """Whether no index answers the negation of a compiled filter (a part of a ``$nor``), whatever the indexes.

    MongoDB 7.0 and 9.0 find no plan for a ``$nor`` beside ``$text`` where its part holds an
    ``$expr`` other than an equality of a field and a constant, or a ``$size``, at any depth.
    """
    return isinstance(document, Mapping) and any(_never_negated_entry(key, value) for key, value in document.items())


def _never_negated_entry(key: str, value: Any) -> bool:
    if key == "$expr":
        return not (isinstance(value, Mapping) and set(value) == {"$eq"} and _expression_indexed(value))
    if key in ("$and", "$or", "$nor"):
        return isinstance(value, list) and any(_never_negated(part) for part in value)
    if key.startswith("$") or not isinstance(value, Mapping) or not value or not _is_operators(value):
        return False
    negated = value.get("$not")
    return "$size" in value or (isinstance(negated, Mapping) and "$size" in negated)


def _expression_indexed(expression: Any) -> bool:
    """Whether an index may answer ``{"$expr": expression}``: a field compared with a constant, or an $and of one."""
    if not isinstance(expression, Mapping) or len(expression) != 1:
        return True  # a constant, or a shape bsonic does not compile: left to MongoDB
    ((operator, operands),) = expression.items()
    if operator == "$and":
        return isinstance(operands, list) and any(_expression_indexed(operand) for operand in operands)
    if operator in _INDEXED_COMPARISONS and isinstance(operands, list) and len(operands) == 2:
        left, right = operands
        return (_is_field_path(left) and not _reads_fields(right)) or (
            _is_field_path(right) and not _reads_fields(left)
        )
    return False


def _is_field_path(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("$") and not value.startswith("$$")


def _reads_fields(value: Any) -> bool:
    """Whether an aggregation expression reads a field of the document (``"$path"``), outside a ``$literal``."""
    if isinstance(value, str):
        return _is_field_path(value)
    if isinstance(value, Mapping):
        return any(key != "$literal" and _reads_fields(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_reads_fields(item) for item in value)
    return False


def _parts(condition: Condition) -> Iterable[Condition]:
    """The condition and every condition inside it."""
    yield condition
    if isinstance(condition, (_And, _Or, _ElemMatch)):
        for part in condition.parts:
            yield from _parts(part)
    elif isinstance(condition, _Not):
        yield from _parts(condition.inner)


def _has(condition: Condition, kind: type[Condition] | tuple[type[Condition], ...]) -> bool:
    return any(isinstance(part, kind) for part in _parts(condition))


def searches(conditions: Iterable[Condition]) -> tuple[bool, bool]:
    """Whether the conditions of a query hold a ``text_search()`` and a ``near()``, checked as MongoDB takes them.

    Raises:
        TypeError: Two text searches, two ``near()``, or one of each: MongoDB takes one of them per query.
    """
    texts = nears = 0
    # A loop rather than `_parts()`'s generators: every query and match() walks its conditions here.
    pending = list(conditions)
    while pending:
        part = pending.pop()
        if type(part) is _Field:  # the most common, and never a search
            continue
        if isinstance(part, _TextSearch):
            texts += 1
        elif isinstance(part, _Near):
            nears += 1
        elif isinstance(part, _Junction):
            pending.extend(part._flat or part.parts)
        elif isinstance(part, _ElemMatch):
            pending.extend(part.parts)
        elif isinstance(part, _Not):
            pending.append(part.inner)
    if texts > 1:
        raise TypeError("a query has one bsonic.text_search(): search for all the words in one (text_search('a b'))")
    if nears > 1:
        raise TypeError("a query has one near(), which orders its documents: use within_distance() for the others")
    if texts and nears:
        raise TypeError(
            "MongoDB takes no text_search() and near() in one query: use within_distance() or within() beside a "
            "text search"
        )
    return bool(texts), bool(nears)


class _NonEmpty(Condition):
    """``{"path.0": {"$exists": true}}``: the array at the path has an element (its unique index's partial filter)."""

    __slots__ = ("path",)

    def __init__(self, path: Path[Any]) -> None:
        self.path = path

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        return _scoped({f"{context.key(self.path)}.0": {"$exists": True}}, context.scope(self.path))


class _ElemMatch(Condition):
    __slots__ = ("_depth", "element", "parts", "path")

    def __init__(self, path: Path[Any], parts: tuple[Condition, ...], element: TypeSpec | None) -> None:
        self._depth = max(part._depth for part in parts) + 1
        if self._depth > _MAX_NESTING:
            raise _too_deep()
        self.path = path
        self.parts = parts
        self.element = element

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        key = context.key(self.path)
        if context.lenient and _secret_on(self.path, context.element) is not None:
            return {key: {"$elemMatch": _SECRET}} if key else {"$elemMatch": _SECRET}
        inner = context.inside(self.element)
        merged = _merge([_compile(part, inner) for part in self.parts], f"{self.path!r}.elem_match()")
        document = {"$elemMatch": merged}
        return _scoped({key: document}, context.scope(self.path)) if key else document


#: How deep conditions nest (``|`` inside ``&`` inside ``|`` ...): MongoDB parses a filter at most
#: 100 levels deep, and each level is at least one level of the filter's documents and arrays, which
#: bsonic writes at most 100 deep. Deeper conditions are refused as they are combined, so that
#: compiling them never exhausts Python's stack.
_MAX_NESTING: Final = 100


def _too_deep() -> InvalidDocumentError:
    return InvalidDocumentError(
        f"conditions nest more than {_MAX_NESTING} levels deep (| inside & inside | ...), deeper than a filter can "
        "be: combine a list of conditions with bsonic.and_(*conditions) or bsonic.or_(*conditions)"
    )


#: How many parts a junction copies from one of its own kind that it is made of: up to this many,
#: its parts are flattened as it is made; past it, when they are first read.
_COPIED: Final = 16


class _Junction(Condition):
    """``&`` (:class:`_And`) or ``|`` (:class:`_Or`) of conditions: ``parts``, with those of its own kind flattened.

    ``condition = condition & part`` in a loop makes a chain of junctions each holding the one
    before it: flattening each as it is made would copy every part at each step (quadratic). So
    a junction copies the parts of one of its kind only while they are few (:data:`_COPIED`), and
    otherwise holds it, and flattens the chain when ``parts`` is first read (when it compiles).
    """

    __slots__ = ("_depth", "_flat", "_items")

    #: The parts, once flattened; ``None`` while :attr:`_items` holds junctions of this kind.
    _flat: tuple[Condition, ...] | None
    _items: tuple[Condition, ...]

    def __init__(self, parts: Iterable[Condition]) -> None:
        given = parts if type(parts) is tuple else tuple(parts)
        kind = type(self)
        depth = 1
        for part in given:
            if isinstance(part, kind):
                break
            if part._depth >= depth:
                depth = part._depth + 1
        else:  # none of this kind: the parts are as given
            if depth > _MAX_NESTING:
                raise _too_deep()
            self._depth = depth
            self._items = self._flat = given
            return
        items: list[Condition] = []
        lazy = False
        depth = 1
        for part in given:
            if isinstance(part, kind):
                flat = part._flat
                if flat is not None and len(flat) <= _COPIED:
                    items.extend(flat)
                else:
                    items.append(part)
                    lazy = True
                if part._depth > depth:
                    depth = part._depth
            else:
                items.append(part)
                if part._depth >= depth:
                    depth = part._depth + 1
        if depth > _MAX_NESTING:
            raise _too_deep()
        self._depth = depth
        self._items = flat = tuple(items)
        self._flat = None if lazy else flat

    @property
    def parts(self) -> tuple[Condition, ...]:
        """The conditions combined, none of them of this one's kind."""
        flat = self._flat
        if flat is not None:
            return flat
        kind = type(self)
        found: list[Condition] = []
        pending = list(reversed(self._items))
        while pending:  # a loop, not recursion: a chain of junctions is as long as its parts
            part = pending.pop()
            if isinstance(part, kind):
                known = part._flat
                pending.extend(reversed(part._items if known is None else known))
            else:
                found.append(part)
        flat = tuple(found)
        # In this order, a thread reading the junction meanwhile finds it either lazy or flat.
        self._items = flat  # lets go of the chain of the junctions it was made of
        self._flat = flat
        return flat


class _And(_Junction):
    __slots__ = ()

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        parts = [_compile(part, context) for part in self._flat or self.parts]
        if context.documents is not None:  # inside elem_match(), pull() and where(): one document
            return _merge(parts, "&")
        return {"$and": parts}


class _Or(_Junction):
    __slots__ = ()

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        given = self._flat or self.parts
        if any(_has(part, _Near) for part in given):
            raise TypeError(
                "near() orders a query's documents by distance, and MongoDB takes it at the top of a filter or under "
                "& only: on a field of points, within_distance() finds the same documents and goes under |"
            )
        parts = [_compile(part, context) for part in given]
        if any(_is_operators(part) for part in parts):
            raise TypeError(
                "conditions on an element itself combine with & only: for one of several values use is_in() "
                "(or contains_any() on the array)"
            )
        if any(_has(part, _TextSearch) for part in given):
            for part, compiled in zip(given, parts, strict=True):
                # a raw_filter() is sent as given: none of bsonic's checks apply to it
                if not _has(part, (_TextSearch, _Raw)) and _never_indexed(compiled):
                    raise TypeError(
                        "MongoDB takes bsonic.text_search() under | only where an index answers each other condition, "
                        f"and none answers {part!r}: a comparison of two fields or of a computed value (bsonic.expr), "
                        "!= of an expression, an array's size, and ~ of an | of several conditions or of such a "
                        "comparison never are. Combine it with & instead, or find the documents of each side in a "
                        "query of its own"
                    )
        return {"$or": parts}


def _joined(kind: type[_Junction], left: Condition, right: Condition) -> Condition:
    """``kind((left, right))``, as ``&`` and ``|`` make it: without its loops where ``right`` is not of ``kind``.

    The operators' common case is a few conditions combined one at a time (``a & b & c``). The
    condition that matches nothing (:func:`or_` of none) goes away: ``x & nothing`` is nothing,
    ``x | nothing`` is ``x``.
    """
    if right is _NOTHING:  # (a left one combines in its own methods)
        return right if kind is _And else left
    if isinstance(right, kind):
        return kind((left, right))
    if isinstance(left, kind):
        flat = left._flat
        if flat is None or len(flat) >= _COPIED:
            return kind((left, right))
        items: tuple[Condition, ...] = (*flat, right)
        depth = left._depth
        if right._depth >= depth:
            depth = right._depth + 1
    else:
        items = (left, right)
        depth = left._depth + 1  # (not max(): a call, in the operators' hot path)
        if right._depth >= depth:
            depth = right._depth + 1
    if depth > _MAX_NESTING:
        raise _too_deep()
    junction = object.__new__(kind)
    junction._depth = depth
    junction._items = junction._flat = items
    return junction


class _Not(Condition):
    __slots__ = ("_depth", "inner")

    def __init__(self, inner: Condition) -> None:
        if inner._depth >= _MAX_NESTING:
            raise _too_deep()
        self._depth = inner._depth + 1
        self.inner = inner

    @override
    def __invert__(self) -> Condition:
        return self.inner

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        inner = self.inner
        if inner is _NOTHING:  # every document or element: $nin of none, which $pull takes too (not $not)
            return _Nothing._form(context, "$nin")
        if _has(inner, _TextSearch):
            raise TypeError(
                "MongoDB takes no bsonic.text_search() under ~ (or not_()): exclude words in the search itself "
                "(text_search('coffee -decaf'))"
            )
        if _has(inner, _Near):
            raise TypeError(
                "near() cannot be under ~ (or not_()): on a field of points, "
                "(path != None) & ~path.within_distance(center, meters) finds the documents further than the "
                "distance (~ alone also matches the documents without the field)"
            )
        if isinstance(inner, _Or):
            parts = [_compile(part, context) for part in inner.parts]
            if any(_is_operators(part) for part in parts):
                raise TypeError("conditions on an element itself combine with & only: use not_in() for none of several")
            return {"$nor": parts}
        compiled = _compile(inner, context)
        if _is_operators(compiled):  # the element itself, in elem_match()
            return {"$not": compiled}
        if len(compiled) == 1:
            ((key, value),) = compiled.items()
            if not key.startswith("$") and isinstance(value, dict) and _is_operators(value):
                return {key: {"$not": value}}
        return {"$nor": [compiled]}


class _Raw(Condition):
    __slots__ = ("document",)

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        return dict(self.document)


class _Nothing(Condition):
    """The condition that no document matches: :func:`or_` of no conditions (there is one, :data:`_NOTHING`).

    Its filter matches nothing on every server and on the in-memory MongoDB, at the top of a
    filter as inside ``elem_match()``, ``pull()`` and the array filters of ``where()``, on arrays
    of documents as of values: no value is in an empty list.
    """

    __slots__ = ()

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        return self._form(context, "$in")

    @staticmethod
    def _form(context: _Context, operator: str) -> dict[str, Any]:
        """``$in`` of no values (nothing), or ``$nin`` of none (everything: what ``~`` of it is)."""
        if context.prefix:  # an array filter, whose keys start with the element's identifier
            return {context.prefix: {operator: []}}
        if context.documents is not None:  # the elements of an array (elem_match(), pull())
            spec = _unwrap(context.element)
            if not context.documents or spec is None or spec.form not in ("document", "tagged"):
                # Elements that are (or may be) values: the element itself, which the field form
                # (of documents only) would never match, nor ~ of it every element.
                return {operator: []}
        return {"_id": {operator: []}}

    def _expression(self, context: object, hide: bool) -> Any:
        """Its form in an expression (``expr.cond()``): false."""
        return {"$literal": False}

    # Combined with another condition, it goes away (and _joined() for one on the right).
    @override
    def __and__(self, other: Condition | bool) -> Condition:
        _condition(other)
        return self

    @override
    def __rand__(self, other: Condition | bool) -> Condition:
        _condition(other)
        return self

    @override
    def __or__(self, other: Condition | bool) -> Condition:
        return _condition(other)

    @override
    def __ror__(self, other: Condition | bool) -> Condition:
        return _condition(other)


#: The condition that no document matches: what :func:`or_` of no conditions returns.
_NOTHING: Final = _Nothing()


class _Shorter(Condition):
    """An array of at most ``length`` elements (that are not documents): none at index ``length``."""

    __slots__ = ("length", "path")

    def __init__(self, path: Path[Any], length: int) -> None:
        self.path = path
        self.length = length

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        key = context.key(self.path)
        if not key:
            # The element itself, inside elem_match(): its fields' form considers the elements that are
            # arrays (as these are) or documents only, so no $type, which could not stand beside it.
            return {str(self.length): {"$exists": False}}
        document = {key: {"$type": "array"}, f"{key}.{self.length}": {"$exists": False}}
        return _scoped(document, context.scope(self.path))


class _SizeExpression(Condition):
    """A bound of an array's length, counted by ``$expr`` (elements that may be documents)."""

    __slots__ = ("length", "operator", "path")

    def __init__(self, path: Path[Any], operator: str, length: int) -> None:
        self.path = path
        self.operator = operator
        self.length = length

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        key = context.key(self.path)
        if context.documents is not None:
            raise TypeError(
                f"{self.path!r}.size() {'>=' if self.operator == '$gte' else '<='} {self.length}: $expr counts the "
                "elements of a field at the top of a filter only; compare with ==, != or 0 (size() > 0) here"
            )
        field = f"${key}"
        bound = {"$literal": self.length}  # constants in expressions are literals (api.md 4.2)
        document = {"$expr": {"$and": [{"$isArray": field}, {self.operator: [{"$size": field}, bound]}]}}
        return _scoped(document, context.scope(self.path))


class _KeyCount(Condition):
    """Fewer keys than ``length`` in a dict (none when it is missing or null), counted by ``$expr``."""

    __slots__ = ("length", "path")

    def __init__(self, path: Path[Any], length: int) -> None:
        self.path = path
        self.length = length

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        field = f"${context.key(self.path)}"
        keys = {"$objectToArray": {"$ifNull": [field, {"$literal": {}}]}}
        return {"$expr": {"$lt": [{"$size": keys}, {"$literal": self.length}]}}


def raw_filter(document: Mapping[str, Any]) -> Condition:
    """A filter in MongoDB's own language, sent as given; it combines with typed conditions.

    None of bsonic's checks apply to it: values in it are read as MongoDB reads them, operators
    included. Keep user input out of it, or in ``{"$eq": value}``.
    """
    if not isinstance(document, Mapping):
        raise TypeError(f"raw_filter() takes a mapping, got {type(document).__name__}")
    for key in document:
        if not isinstance(key, str):
            raise TypeError(f"raw_filter(): keys must be str, got {type(key).__name__}")
    return _Raw(dict(document))


def and_(*conditions: Condition | bool) -> Condition:
    """Every condition holds (``a & b & ...``).

    ``and_()`` of no conditions is refused rather than matching every document: a list of
    conditions (of what a user may see, say) left empty by mistake must never open every
    document. To match every document on purpose, call ``find()`` without a condition.

    Raises:
        ValueError: No condition is given.
        InvalidDocumentError: The conditions nest more than 100 levels deep (``|`` inside ``&``
            inside ``|`` ...), deeper than a filter can be.
    """
    if not conditions:
        raise ValueError(
            "and_() needs at least one condition: and_() of none would match every document, which a list of "
            "conditions left empty by mistake must never do. To match every document on purpose, call find() "
            "without a condition (bsonic.or_() of no conditions matches no document)"
        )
    parts = [_condition(item) for item in conditions]
    if len(parts) == 1:
        return parts[0]
    for part in parts:  # (a plain loop: any() of a generator costs ~150 ns of each query's and_())
        if part is _NOTHING:
            return _NOTHING
    return _And(parts)


def or_(*conditions: Condition | bool) -> Condition:
    """Some condition holds (``a | b | ...``).

    ``or_()`` of no conditions matches no document, as no condition holds: a filter built from
    a list that may be empty (``or_(*(Order.customer == c for c in visible))``) then finds
    nothing when the list is. It goes away when combined: ``x | or_()`` is ``x``, and
    ``x & or_()`` matches nothing.

    Raises:
        InvalidDocumentError: The conditions nest more than 100 levels deep (``|`` inside ``&``
            inside ``|`` ...), deeper than a filter can be.
    """
    parts = [_condition(item) for item in conditions]
    for part in parts:  # (a plain loop, as in and_())
        if part is _NOTHING:
            parts = [kept for kept in parts if kept is not _NOTHING]
            break
    if not parts:
        return _NOTHING
    return parts[0] if len(parts) == 1 else _Or(parts)


def not_(condition: Condition | bool) -> Condition:
    """The condition does not hold (``~condition``).

    Raises:
        InvalidDocumentError: The condition nests 100 levels deep already.
    """
    return _Not(_condition(condition))


def text_search(
    text: str, /, *, language: str | None = None, case_sensitive: bool = False, diacritic_sensitive: bool = False
) -> Condition:
    """The documents whose text index matches ``text`` (``$text``), on the query's collection.

    ``text`` is the search as a user types it: words (any of them matches, stemmed in the
    index's language), ``"phrases in quotes"`` (all of them must match) and ``-words`` to exclude.
    It is a value, never read as an operator: user input is safe here. The collection needs a
    text index (``bsonic.Index(bsonic.text("title"), ...)``), and the score of each match orders
    a query by :func:`text_score`.

    A query has one text search, never under ``~``, inside ``elem_match()``, beside ``near()``
    or with ``hint()``; in an aggregation, its ``match()`` is the first stage. Under ``|``, an
    index must answer each other condition (``_id``, or a field with an index of its own), else
    MongoDB refuses the query when it is sent; a comparison of two fields or of a computed value,
    ``!=`` of an expression, an array's size, and ``~`` of an ``|`` of several conditions or of
    such a comparison, which no index answers, are refused when the query is built.

    Args:
        text: What to search for.
        language: The language that stems the search's words and drops its stop words (the
            index's ``default_language`` when not given): ``"none"``, ``"english"``, ``"french"``,
            ..., or their two-letter codes.
        case_sensitive: Match the case of the words too.
        diacritic_sensitive: Match diacritics too (``café`` is not ``cafe``).

    Raises:
        TypeError: ``text`` is not a ``str``, or a flag not a ``bool``. A query built of it raises
            ``TypeError`` too where it breaks one of the rules above.
        ValueError: A ``language`` that MongoDB does not know, or ``text`` holds a NUL character.
    """
    from bsonic.collection import text_language

    if not isinstance(text, str):
        raise TypeError(f"text_search() takes the text as a str, got {type(text).__name__}")
    if "\0" in text:
        raise ValueError("text_search(): the text cannot hold NUL characters")
    operand: dict[str, Any] = {"$search": text}
    if language is not None:
        operand["$language"] = text_language(language, "text_search(language=...)")
    for name, flag, key in (
        ("case_sensitive", case_sensitive, "$caseSensitive"),
        ("diacritic_sensitive", diacritic_sensitive, "$diacriticSensitive"),
    ):
        if not isinstance(flag, bool):
            raise TypeError(f"text_search(): {name}= takes a bool, got {type(flag).__name__}")
        if flag:
            operand[key] = True
    return _TextSearch(operand)


class TextScore:
    """The score of a document's match of :func:`text_search`: what :func:`text_score` returns.

    ``query.sort(bsonic.text_score())`` orders a query's documents by it, best first, and
    ``aggregate().match(bsonic.text_search(...)).project(Hit, score=bsonic.text_score())`` puts
    it in a ``float`` field of the results.
    """

    __slots__ = ()

    #: The key of the score in a sort document; MongoDB orders by the ``$meta`` whatever the key.
    key: ClassVar[str] = "_textScore"

    def _compile(self) -> dict[str, str]:
        return {"$meta": "textScore"}

    @override
    def __repr__(self) -> str:
        return "bsonic.text_score()"


_TEXT_SCORE: Final = TextScore()


def text_score() -> TextScore:
    """The score of each document's match of the query's :func:`text_search`, for ``sort()`` and ``project()``.

    Higher is better: sorting by it puts the best matches first. A query that sorts by it needs a
    text search, and pages (``page()``, ``pages()``) take no such order. In an aggregation, the
    stages after ``group()`` cannot read it, as its documents have no score: project it into a
    field before ``group()``.
    """
    return _TEXT_SCORE


# ---- sorting -----------------------------------------------------------------------------------


class SortKey:
    """A path and a direction to sort by: ``User.age.desc()``.

    Attributes:
        path: The path.
        direction: ``1`` (smallest first) or ``-1``.
    """

    __slots__ = ("direction", "path")

    def __init__(self, path: Path[Any], direction: Literal[1, -1]) -> None:
        if not isinstance(path, Path):
            raise TypeError(
                f"sorting takes paths of the model (User.name, User.age.desc()), got {type(path).__name__}: "
                "for a field name from a request, choose the path with bsonic.path(User, name, allow=(...))"
            )
        if direction not in (1, -1) or isinstance(direction, bool):
            raise ValueError(f"the direction of a sort is 1 or -1, got {direction!r}")
        self.path = path
        self.direction = direction

    @override
    def __repr__(self) -> str:
        return f"{self.path!r}.{'asc' if self.direction == 1 else 'desc'}()"


def compile_sort(keys: Iterable[SortKey | Path[Any] | TextScore], model: type | None = None) -> dict[str, Any]:
    """The sort document of ``keys`` (bare paths sort ascending; :func:`text_score` best first).

    Raises:
        ValueError: A path is given twice.
    """
    context = _Context(model)
    document: dict[str, Any] = {}
    for key in keys:
        if isinstance(key, TextScore):
            if key.key in document:
                raise ValueError("sort(): bsonic.text_score() is given twice")
            document[key.key] = key._compile()
            continue
        sort_key = key if isinstance(key, SortKey) else SortKey(key, 1)
        name = context.key(sort_key.path)
        if name in document:
            raise ValueError(f"sort(): {sort_key.path!r} is given twice")
        document[name] = sort_key.direction
    return document


class _PushSort:
    """The ``$sort`` of a ``push()``: a direction for values, or the element's paths for documents."""

    __slots__ = ("element", "path", "sort")

    def __init__(self, sort: Any, element: TypeSpec | None, path: Path[Any]) -> None:
        if type(sort) is int and sort in (1, -1):  # not `sort in (1, -1)` first: a path's == is a condition
            pass
        elif isinstance(sort, (SortKey, Path)):
            sort = (sort,)
        elif isinstance(sort, Sequence) and not isinstance(sort, str) and sort:
            sort = tuple(sort)
            if not all(isinstance(item, (SortKey, Path)) for item in sort):
                raise TypeError(f"{path!r}.push(sort=...) takes 1, -1, or paths of the elements")
        else:
            raise TypeError(f"{path!r}.push(sort=...) takes 1, -1, or paths of the elements, got {sort!r}")
        self.sort = sort
        self.element = element
        self.path = path
        if isinstance(sort, tuple):
            self.compile(_Context(None))  # refuse bad paths now

    def compile(self, context: _Context) -> int | dict[str, int]:
        if not isinstance(self.sort, tuple):
            return self.sort
        inner = context.inside(self.element)
        document: dict[str, int] = {}
        for item in self.sort:
            key = item if isinstance(item, SortKey) else SortKey(item, 1)
            document[inner.key(key.path)] = key.direction
        return document


# ---- update actions ----------------------------------------------------------------------------


class _Guard(NamedTuple):
    """A condition that the document must meet for an action to keep its field valid."""

    condition: Condition
    error: FieldError


class _Computed:
    """The value of a ``set()`` that MongoDB computes from the document: a path or an expression.

    An update that holds one is sent as a pipeline (:func:`compile_update`).
    """

    __slots__ = ("value",)

    def __init__(self, value: _Operand[Any]) -> None:
        self.value = value


class _Unchosen:
    """The value of a ``set()`` of a dict to a union whose member another field chooses (``chosen_by=``).

    The member it builds is the one that the value the update sets that field to chooses, as
    validation of an instance builds it: :func:`compile_update` builds it (:func:`_chosen_members`).
    """

    __slots__ = ("given", "picked")

    def __init__(self, given: Mapping[str, Any], picked: Any) -> None:
        self.given = given
        #: What the first member that takes it stores (shown by ``repr()`` of the action alone).
        self.picked = picked


def _pull_condition(compiled: dict[str, Any]) -> dict[str, Any]:
    """A ``$pull`` condition servers take: one on the element itself must not start with ``$not``.

    A server reads a ``$pull`` condition whose first key is an operator it knows as one on the
    element itself, and any other as a query on the fields of document elements, where ``$not``
    at the top is refused ("unknown top level operator: $not"; #639). Another of the condition's
    operators goes first, or, when ``$not`` is its only one, ``$nin`` of no values, which every
    element passes: the same elements, as a condition servers and the in-memory MongoDB take.
    """
    if next(iter(compiled), None) != "$not":
        return compiled
    if len(compiled) == 1:
        return {"$nin": [], **compiled}
    return {**{key: value for key, value in compiled.items() if key != "$not"}, "$not": compiled["$not"]}


class _Pull:
    """The condition of a ``pull()``, compiled relative to the elements."""

    __slots__ = ("condition", "element")

    def __init__(self, condition: Condition, element: TypeSpec | None) -> None:
        self.condition = condition
        self.element = element


class UpdateAction:
    """One change of an update, built by a path's methods: ``User.visits.increment()``.

    Attributes:
        operator: The update operator (``"$set"``, ``"$inc"``, ...).
        path: The path it changes (``None`` for :func:`raw_update`).
    """

    __slots__ = ("_call", "_given", "_guard", "_unwritten", "_value", "operator", "path")

    #: The method of :class:`Path` that built the action and its arguments (``_recorded``), unset for
    #: actions built otherwise: an update builds it again through the path of each model it reaches
    #: that declares the field with another type (:func:`check_reached`).
    _call: tuple[Callable[..., UpdateAction], tuple[Any, ...], Mapping[str, Any]]

    #: The value a ``set()`` or ``set_on_insert()`` stores, kept (as an instance attribute) only where
    #: a field chooses the member of a union in another (``chosen_by=``), for :func:`_chosen_guards`.
    _given: Any

    def __init__(
        self,
        operator: str,
        path: Path[Any] | None,
        value: Any,
        guard: _Guard | tuple[_Guard, ...] | None = None,
        unwritten: list[tuple[str, Any]] | None = None,
    ) -> None:
        self.operator = operator
        self.path = path
        self._value = value
        self._guard = guard
        #: The references the value holds to instances that were never written, as ``(path, instance)``:
        #: what the encoding leaves of them is their ids, so a write learns of them here.
        self._unwritten = unwritten

    @override
    def __repr__(self) -> str:
        try:
            update = compile_update((self,), None, lenient=True)
            return f"UpdateAction({_plain(update.update)!r})"
        except Exception as error:  # noqa: BLE001 - a repr never raises
            return f"<UpdateAction {self.operator} {self.path!r}: {error}>"


class _Rename:
    """The other key of a ``$rename`` (next to its path's own): where it moves to, or where it comes from."""

    __slots__ = ("key", "to")

    def __init__(self, to: bool, key: str) -> None:
        self.to = to
        self.key = key


class _RawUpdate(UpdateAction):
    __slots__ = ()


def raw_update(document: Mapping[str, Mapping[str, Any]]) -> UpdateAction:
    """Update operators in MongoDB's own language (``{"$currentDate": {"seen": True}}``), sent as given.

    It combines with typed actions; none of bsonic's checks apply to it. Its keys are field paths:
    never build them from user input. A value of ``$set`` or ``$push`` is stored as given, so check
    a value from user input with the type you expect first (a dict of it could hold keys that
    start with ``$``), and ``$pull`` takes a condition: put such a value in ``{"$eq": value}``
    there. A typed action (``User.email.set(value)``) does both for you.
    """
    if not isinstance(document, Mapping) or not document:
        raise TypeError("raw_update() takes a non-empty mapping of update operators")
    for operator, fields in document.items():
        if not isinstance(operator, str) or not operator.startswith("$"):
            raise ValueError(f"raw_update(): {operator!r} is not an update operator (they start with '$')")
        if not isinstance(fields, Mapping):
            raise TypeError(f"raw_update(): the value of {operator} must be a mapping of paths")
    return _RawUpdate("$raw", None, {operator: dict(fields) for operator, fields in document.items()})


class RawPipeline:
    """An aggregation pipeline in MongoDB's own language, sent as given (``bsonic.raw_pipeline([...])``).

    None of bsonic's checks apply to it: in expressions a string that starts with ``$`` is a field
    path and a dict with ``$`` keys an operator, so a value from user input goes in
    ``{"$literal": value}`` there (or in the variables of ``let()``), and in ``{"$eq": value}`` in
    a ``$match``.

    Attributes:
        stages: The stages, each a mapping of one ``$stage`` key.
    """

    __slots__ = ("stages",)

    def __init__(self, stages: Sequence[Mapping[str, Any]]) -> None:
        if isinstance(stages, (str, bytes, Mapping)) or not isinstance(stages, Sequence):
            raise TypeError("raw_pipeline() takes a list of stages")
        checked: list[dict[str, Any]] = []
        for stage in stages:
            if not isinstance(stage, Mapping) or len(stage) != 1:
                raise ValueError("raw_pipeline(): each stage is a mapping of one key ({'$match': {...}})")
            (name,) = stage
            if not isinstance(name, str) or not name.startswith("$"):
                raise ValueError(f"raw_pipeline(): {name!r} is not a stage (stages start with '$')")
            checked.append(dict(stage))
        self.stages = tuple(checked)

    @override
    def __repr__(self) -> str:
        return f"raw_pipeline({list(self.stages)!r})"


def raw_pipeline(stages: Sequence[Mapping[str, Any]]) -> RawPipeline:
    """An aggregation pipeline in MongoDB's own language, sent as given.

    None of bsonic's checks apply to it: a value from user input goes in ``{"$literal": value}`` in
    expressions (or in the variables of ``let()``), and in ``{"$eq": value}`` in a ``$match``.
    """
    return RawPipeline(stages)


class CompiledUpdate(NamedTuple):
    """An update, ready to send.

    Attributes:
        update: The update document (``{"$set": {...}, ...}``), values encoded; or, when an
            action sets an expression, the stages of a pipeline (``[{"$set": {...}}, {"$unset": [...]}]``).
        array_filters: The ``arrayFilters`` of its ``where()`` paths (empty without).
        guards: Conditions the document must meet, each with the error to raise when it does not.
    """

    update: dict[str, dict[str, Any]] | list[dict[str, Any]]
    array_filters: list[dict[str, Any]]
    guards: list[tuple[Condition, FieldError]]


def _wildcards(key: str) -> tuple[str, ...]:
    return tuple("*" if part == "$" or part.startswith("$[") else part for part in key.split("."))


def _overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    return all(a == b or "*" in (a, b) for a, b in zip(first, second, strict=False))


def compile_update(
    actions: Iterable[UpdateAction],
    model: type | None = None,
    *,
    lenient: bool = False,
    pinned: Mapping[str, Any] | None = None,
) -> CompiledUpdate:
    """The update document, array filters and guards of ``actions``, for documents of ``model``.

    ``pinned`` are the values that an upsert's filter gives the fields of ``chosen_by=`` pairs
    (:func:`pinned_values`): what one of a pair set alone is checked against, rather than guarded with.

    Raises:
        ValueError: Two actions change the same field, or one changes a field inside another's.
    """
    if not isinstance(actions, (tuple, list)):
        actions = tuple(actions)
    if any(isinstance(action, UpdateAction) and type(action._value) in _LATER for action in actions):
        unchosen = computed = paired = False
        for action in actions:
            if not isinstance(action, UpdateAction) or isinstance(action, _RawUpdate):
                continue
            kind = type(action._value)
            unchosen = unchosen or kind is _Unchosen
            computed = computed or kind is _Computed
            field = action.path._field if action.path is not None else None
            if field is not None and (field is _UNRESOLVED or field.paired):
                paired = True  # (only then are the pairs looked for, as below)
        if unchosen:
            actions = _chosen_members(actions, lenient)
        if computed:
            # Refuses a computed value of a union whose member a field chooses, or of the field; guards one set alone.
            chosen = _chosen_guards(actions, pinned) if paired and not lenient else []
            compiled = _compile_pipeline(actions, model, lenient)
            compiled.guards.extend(chosen)
            return compiled
    filters: dict[_Matching, tuple[str, dict[str, Any]]] = {}
    context = _Context(model, update=True, lenient=lenient, filters=filters)
    update: dict[str, dict[str, Any]] = {}
    guards: list[tuple[Condition, FieldError]] = []
    # The fields written so far, with what writes them (described only for an error).
    written: list[tuple[tuple[str, ...], str, Path[Any] | str]] = []
    # Whether an action changes a union whose member a field chooses, or that field (or one whose
    # field is not resolved yet): only then are the pairs looked for.
    paired = False
    # The unions whose member actions are guarded already (_add_member_guards()).
    kept: set[tuple[tuple[_Segment, ...], tuple[type, ...]]] = set()

    def describe(operator: str, target: Path[Any] | str) -> str:
        return f"{operator} of {target!r}" if isinstance(target, Path) else f"{operator} of {target!r} (raw_update)"

    def claim(key: str, operator: str, target: Path[Any] | str) -> None:
        parts = _wildcards(key)
        for other, other_operator, other_target in written:
            if _overlap(parts, other):
                raise ValueError(
                    f"{describe(operator, target)} and {describe(other_operator, other_target)} change the same "
                    "field: MongoDB refuses such an update"
                )
        written.append((parts, operator, target))

    for action in actions:
        if not isinstance(action, UpdateAction):
            raise TypeError(f"expected update actions (User.name.set(...)), got {type(action).__name__}")
        if isinstance(action, _RawUpdate):
            for operator, fields in action._value.items():
                for key, value in fields.items():
                    claim(key, operator, key)
                    update.setdefault(operator, {})[key] = value
            continue
        path = action.path
        assert path is not None
        path = _elements_holding_keys(path)
        field = path._field
        if field is not None and (field is _UNRESOLVED or field.paired):
            paired = True
        key = context.key(path)
        claim(key, action.operator, path)
        value = action._value
        if isinstance(value, _Rename):
            parent = key.rpartition(".")[0]
            other = f"{parent}.{value.key}" if parent else value.key
            claim(other, action.operator, other)
            source, target = (key, other) if value.to else (other, key)
            update.setdefault("$rename", {})[source] = target
            continue
        if lenient and _hides(path):
            value = _SECRET
        elif isinstance(value, _Pull):
            value = _pull_condition(_compile(value.condition, context.inside(value.element)))
        elif isinstance(value, dict) and isinstance(value.get("$sort"), _PushSort):
            value = {**value, "$sort": value["$sort"].compile(context)}
        update.setdefault(action.operator, {})[key] = value
        if path._members and not lenient:  # (first: the member explains what fails in the others)
            _add_member_guards(action, guards, kept)
        if action._guard is not None:
            _add_guards(guards, action._guard)
        if field is _UNRESOLVED:
            field = path._field_spec()
        if field is not None and field.info.read_names and not lenient:
            if action.operator == "$unset":
                # Reads would take the value of an old key: it goes too.
                for old in _old_keys(path, key, field):
                    update["$unset"].setdefault(old, "")
            elif action.operator in _READING and not path._positional():
                guards.append(_old_names_guard(path, field))
    if not update:
        raise ValueError("an update needs at least one action")
    if paired and not lenient:  # (a repr of one action shows it, and its refusals name it: they never compile it again)
        guards.extend(_chosen_guards(actions, pinned))
    array_filters = [compiled for _, compiled in filters.values()]
    if model is not None and model.__bsonic_options__.timeseries is not None and not lenient:
        meta = sorted_meta(model)
        if meta is not None:
            # A time series collection's update changes its meta field alone (refused otherwise), so
            # its array filters are of what the meta field holds.
            update = sort_meta(update, meta)
            array_filters = [sort_values(compiled) for compiled in array_filters]
    return CompiledUpdate(update, array_filters, guards)


def _add_guards(guards: list[tuple[Condition, FieldError]], guard: _Guard | tuple[_Guard, ...]) -> None:
    """Adds the guard of an action, or its guards (a tuple of them), to ``guards``."""
    if isinstance(guard, _Guard):
        guards.append((guard.condition, guard.error))
    else:
        guards.extend((each.condition, each.error) for each in guard)


#: The update operators whose result depends on the field's stored value.
_READING: Final = frozenset({"$inc", "$mul", "$min", "$max", "$push", "$addToSet", "$pull", "$pullAll", "$pop"})


def _old_names_guard(path: Path[Any], field: FieldSpec) -> tuple[Condition, FieldError]:
    """The guard that a document holds the field under its key, or under none of its old names (``read_names``).

    Reads take the value of an old key where the document lacks the field's key, and an update
    operator would change the field's key alone, as if the document had no value: an increment
    would store the amount and lose the value read.
    """
    current = Path._make(path._model, path._root, path._python, path._stored, field, field.type, path._array)
    names = ", ".join(field.info.read_names)
    return _old_names_held(path, field, current.exists()), FieldError(
        path._python,
        f"the document holds it under an old name ({names}), which the update would not read: set() the field, or "
        "save() the document read (which moves it to its key) first",
    )


def _old_keys(path: Path[Any], key: str, field: FieldSpec | None = _UNRESOLVED) -> list[str]:
    """The stored keys of the old names (``read_names``) of the field at ``key``, the stored key of ``path``."""
    if field is _UNRESOLVED:
        field = path._field_spec()
    if field is None or not field.info.read_names:
        return []
    parent = key.rpartition(".")[0]
    return [f"{parent}.{old}" if parent else old for old in field.info.read_names]


#: The values of update actions that :func:`compile_update` completes with the other actions.
_LATER: Final = (_Computed, _Unchosen)


def _add_member_guards(
    action: UpdateAction,
    guards: list[tuple[Condition, FieldError]],
    kept: set[tuple[tuple[_Segment, ...], tuple[type, ...]]],
) -> None:
    """Adds the guards that the document holds the members of unions that ``action``'s path goes into a part of.

    ``set_on_insert()`` takes none: it changes no document that exists. ``kept`` holds the unions
    guarded already (by their stored paths and members), which take one guard.
    """
    if action.operator == "$setOnInsert":
        return
    path = action.path
    assert path is not None
    for union, members, name in path._members:
        key = (union._stored, members)
        if key not in kept:
            kept.add(key)
            guard = _member_guard(path, union, members, name)
            guards.append((guard.condition, guard.error))


def _chosen_members(actions: Sequence[UpdateAction], lenient: bool) -> list[UpdateAction]:
    """``actions``, where a union whose member a field chooses is set to a dict, set to that member.

    The member is the one that the value the update sets the field to chooses, built from the
    dict as validation of an instance builds it.

    Raises:
        ValueError: The update does not set the field, or changes it otherwise than by set() of a value.
        ValidationError: The member refuses the dict.
    """
    built = list(actions)
    for index, action in enumerate(built):
        value = action._value if isinstance(action, UpdateAction) else None
        if type(value) is not _Unchosen:
            continue
        path = action.path
        assert path is not None
        field = path._field_spec()
        assert field is not None
        chosen = field.chosen
        assert chosen is not None
        sibling = chosen.sibling
        given: Any = _UNRESOLVED
        for other in actions:
            other_path = other.path if isinstance(other, UpdateAction) else None
            if (
                other_path is not None
                and other_path._stored[:-1] == path._stored[:-1]
                and other_path._field_spec() is sibling
            ):
                if hasattr(other, "_given"):
                    given = other._given
                elif not lenient:  # a computed value or another operator: no value that chooses a member
                    raise ValueError(
                        f"{_named(other)}: {sibling.name} chooses the member of {field.name} ({field.type.name}), "
                        "and an update changes them with set() of values, which bsonic checks agree"
                    )
        if given is _UNRESOLVED:
            if lenient:  # repr() of the action alone
                built[index] = UpdateAction(action.operator, path, value.picked)
                continue
            members = " or ".join(dict.fromkeys(member.__name__ for member in chosen.by_tag.values()))
            what, verb = ("set", "set") if action.operator == "$set" else ("set_on_insert", "set_on_insert()")
            raise ValueError(
                f"{path!r}.{what}() of a dict: {sibling.name} chooses which member of {field.type.name} it builds, and "
                f"the update does not {verb} {sibling.name}: {verb} {path!r} to an instance of {members}, or {verb} "
                f"{sibling.name} with it"
            )
        member = chosen.member(given)
        if member is None:  # an int or a str that chooses (a Literal's or an enum's values all do)
            if lenient:
                built[index] = UpdateAction(action.operator, path, value.picked)
                continue
            choosing = " or ".join(repr(value) for value in chosen.values.values())
            raise ValueError(
                f"{path!r}.set() of a dict, and {sibling.name} is set to {described(given)} that chooses no member "
                f"of {field.type.name}: set {sibling.name} to {choosing}"
            )
        validate = getattr(member, "model_validate", None)  # dicts are pydantic's: native members refuse them
        assert validate is not None
        try:
            instance = validate(value.given)
        except ValueError as error:
            from bsonic._pydantic import problems_without_input

            # pydantic's own text quotes the input (values may be personal data): its problems only.
            raise _invalid(path, Invalid(problems_without_input(error)), value.given) from None
        built[index] = path.set(instance) if action.operator == "$set" else path.set_on_insert(instance)
    return built


def _chosen_guards(
    actions: Sequence[UpdateAction], pinned: Mapping[str, Any] | None = None
) -> list[tuple[Condition, FieldError]]:
    """The guards that keep a union and the field that chooses its member (``chosen_by=``) in agreement.

    Setting both checks that the field's value chooses the union's member; setting one alone
    guards it with the document's stored field (the stored member stays the one it chooses), read
    as reads take it (an old name of ``read_names`` too, or its default): a document that disagrees
    is not changed, and an update of one document raises ``ValidationError``.

    In an upsert whose filter gives the other one by an equality (``pinned``), the one set alone
    is checked against that value instead: the filter already holds every document it changes to
    it (no guard repeats the equality, which MongoDB refuses in an upsert), and its insert gets it.

    Raises:
        ValueError: Both are set, to values that disagree; or one is changed otherwise than by
            ``set()`` alone (a computed value, ``remove()``, a rename, ``set_on_insert()`` of the
            union without the field, or of the field alone inside an embedded document, or through
            ``$[]``/``$[x]`` without the other); or one is set alone to a value that disagrees with
            the other's in ``pinned``. ``set_on_insert()`` of the field alone at the top level is
            taken, and the upsert checks the union it inserts.
    """
    pairs: dict[tuple[tuple[_Segment, ...], int], tuple[Chosen, dict[str, UpdateAction]]] = {}
    for action in actions:
        path = action.path
        if path is None or isinstance(action, _RawUpdate) or (path._field is _UNRESOLVED and path._model is None):
            continue
        field = path._field_spec()
        if field is None or (field.chosen is None and not field.chooses):
            continue
        roles = [(field.chosen, "union")] if field.chosen is not None else []
        roles.extend((chosen, "sibling") for chosen in field.chooses)
        for chosen, role in roles:
            pairs.setdefault((path._stored[:-1], id(chosen)), (chosen, {}))[1][role] = action
    guards: list[tuple[Condition, FieldError]] = []
    for chosen, found in pairs.values():
        union = chosen.union
        assert union is not None
        sibling = chosen.sibling
        pair = f"{sibling.name} chooses the member of {union.name} ({union.type.name})"
        for action in found.values():
            assert action.path is not None
            fine = action.operator in ("$set", "$setOnInsert") and type(action._value) is not _Computed
            if action.operator == "$unset" and action is found.get("union") and union.type.nullable:
                fine = True  # reads None, which any value of the field takes
            if not fine:
                raise ValueError(
                    f"{_named(action)}: {pair}, and an update changes them with set() of values, which bsonic checks "
                    "agree"
                )
        union_action = found.get("union")
        sibling_action = found.get("sibling")
        if union_action is not None and sibling_action is not None:
            if union_action.operator != sibling_action.operator and "$setOnInsert" in (
                union_action.operator,
                sibling_action.operator,
            ):
                raise ValueError(
                    f"{_named(union_action)} and {_named(sibling_action)}: {pair}: set both, or set_on_insert() both"
                )
            member = getattr(union_action, "_given", None)
            if member is None:
                continue
            value = sibling_action._given
            chosen_member = chosen.member(value)
            if chosen_member is not type(member):
                given = type(member).__name__
                raise ValueError(
                    f"{union_action.path!r} is set to {with_article(given)}, and {sibling_action.path!r} to "
                    f"{described(value)} "
                    f"that chooses {chosen_member.__name__ if chosen_member else 'no member'}: set {sibling.name} to "
                    f"{' or '.join(repr(value) for value in chosen.values_of(type(member)))}"
                )
            continue
        action = union_action or sibling_action
        assert action is not None
        path = action.path
        assert path is not None
        alone = "union" if union_action is not None else "sibling"
        other = sibling.name if alone == "union" else union.name
        if pinned and len(path._stored) == 1 and (sibling.stored if alone == "union" else union.stored) in pinned:
            if alone == "union":
                # The filter holds the documents it changes (and its insert) to its value of the field.
                value = pinned[sibling.stored]
                member = getattr(action, "_given", None)
                chosen_member = chosen.member(value)
                if member is not None and chosen_member is not type(member):
                    raise ValueError(
                        f"{path!r} is set to {with_article(type(member).__name__)}, and the filter's equality "
                        f"gives {sibling.name} "
                        f"{described(value)} that chooses {chosen_member.__name__ if chosen_member else 'no member'}: "
                        "set "
                        f"{union.name} to "
                        f"{with_article(chosen_member.__name__ if chosen_member else 'member it chooses')}, or "
                        f"put {sibling.name} == "
                        f"{' or '.join(repr(value) for value in chosen.values_of(type(member)))} in the filter"
                    )
                continue
            # The insert gets the filter's union: the value set must choose its member.
            given = pinned[union.stored]
            value = action._given
            chosen_member = chosen.member(value)
            if given is not None and chosen_member is not type(given):
                raise ValueError(
                    f"the filter's equality gives {path._owner()}{union.name} "
                    f"{with_article(type(given).__name__)}, and {path!r} "
                    f"is set to {described(value)} that chooses "
                    f"{chosen_member.__name__ if chosen_member else 'no member'}: set {sibling.name} to "
                    f"{' or '.join(repr(value) for value in chosen.values_of(type(given)))}"
                )
            if action.operator == "$setOnInsert":
                continue  # documents that exist keep their pair
        if action.operator == "$setOnInsert":
            if alone == "sibling" and len(path._stored) == 1:
                # Documents that exist keep their pair, and an upsert's insert checks the union it gets
                # (its default, or the instance's) against the value (Repository._complete()).
                continue
            raise ValueError(
                f"{_named(action)}: {pair}, and an insert would store {path._python} without {other} to agree "
                f"with: set_on_insert() {other} too"
            )
        if path._positional():
            raise ValueError(
                f"{_named(action)}: {pair}, which bsonic checks in the one document it changes, and cannot check in "
                f"several elements at once: set {other} with it"
            )
        parent = path._stored[:-1]
        sibling_paths = _field_paths(path, sibling, parent, path._root)
        if alone == "union":
            member = getattr(action, "_given", None)
            if action.operator == "$unset" or member is None:
                continue  # None: any value of the field takes it
            values = chosen.values_of(type(member))
            condition: Condition = _read_as(
                sibling_paths,
                lambda stored, values=values: stored.is_in(values),
                sibling.missing[0] == "value" and chosen.member(sibling.missing[-1]) is type(member),
            )
            error = FieldError(
                path._python,
                f"the document's {sibling.name} chooses another member than {type(member).__name__}: set "
                f"{sibling.name} to {' or '.join(repr(value) for value in values)} with it",
                member,
            )
        else:
            value = action._given
            member = chosen.member(value)
            if member is None:  # an int or a str that chooses (a Literal's or an enum's values all do)
                raise ValueError(
                    f"{path!r} is set to {described(value)} that chooses no member of {union.name} "
                    f"({union.type.name}): set it to {' or '.join(repr(value) for value in chosen.values.values())}"
                )
            values = chosen.values_of(member)
            condition = _read_as(
                sibling_paths,
                lambda stored, values=values: stored.is_in(values),
                sibling.missing[0] == "value" and chosen.member(sibling.missing[-1]) is member,
            )
            if union.type.nullable:
                union_paths = _field_paths(path, union, parent, path._root)
                missing = union.missing == ("value", None)  # not a default factory's member
                if len(union_paths) == 1 and missing:
                    none = union_paths[0] == None  # noqa: E711 - a condition, not a comparison
                else:
                    none = _read_as(union_paths, lambda stored: (stored == None) & stored.exists(), missing)  # noqa: E711
                condition = condition | none
            error = FieldError(
                path._python,
                f"the document's {union.name} is a member that the value set does not choose ({member.__name__}): "
                f"set {union.name} with it",
                value,
            )
        guards.append((condition, error))
    return guards


#: The methods of paths that build the update operators that :func:`_named` names.
_ACTION_METHODS: Final = {"$set": "set", "$setOnInsert": "set_on_insert", "$unset": "remove"}


def _named(action: UpdateAction) -> str:
    """An action in a message of :func:`compile_update`: ``Page.layout.set()``, ``$inc of Page.views``.

    Never the action's repr, which compiles it alone, and so could raise the same error again.
    """
    method = _ACTION_METHODS.get(action.operator)
    return f"{action.path!r}.{method}()" if method is not None else f"{action.operator} of {action.path!r}"


def _read_as(paths: Sequence[Path[Any]], holds: Callable[[Path[Any]], Condition], missing: bool) -> Condition:
    """Where a document's field reads as a value that ``holds`` matches, read as reads do.

    ``paths`` are the field's key, then its old names (``read_names``): a document without the key
    reads the field from an old name it has, else as its default, which ``missing`` says ``holds``
    matches. ``holds`` matches a key that exists. Where a document has several old names, each of
    them must hold such a value, whichever a read takes.
    """
    current, *old = paths
    condition = holds(current)
    if not old:
        return condition | current.not_exists() if missing else condition
    rest = current.not_exists()
    for path in old:
        rest = rest & (holds(path) | path.not_exists())
    if not missing:
        found = holds(old[0])
        for path in old[1:]:
            found = found | holds(path)
        rest = rest & found
    return condition | rest


def _paths_read(value: object) -> Iterator[tuple[Path[Any], bool]]:
    """The paths of the document that an expression (or a path, or a condition of ``cond()``) reads.

    Each with whether an ``if_null()`` gives its value a default (``{"$ifNull": [path, default]}``):
    the expression then never computes with its null.
    """
    expr = _expressions()
    expression_class, literal_class = expr.Expression, expr._Literal
    comparison_class, test_class = expr._Comparison, expr._Test
    pending: list[tuple[object, bool]] = [(value, False)]
    while pending:
        item, defaulted = pending.pop()
        if isinstance(item, Path):
            yield item, defaulted
        elif isinstance(item, literal_class):
            continue
        elif isinstance(item, expression_class):
            children = item._children()  # (sum_of()'s value reads the elements: its child is the array)
            fallback = children[1] if item._operator == "$ifNull" and len(children) == 2 else None
            # (by identity: == of a path or an expression builds a condition)
            if fallback is not None and not (isinstance(fallback, str) and fallback == "$$REMOVE"):
                pending.extend(((children[0], True), (children[1], False)))
            else:
                pending.extend((child, False) for child in children)
        elif isinstance(item, (list, tuple)):
            pending.extend((part, False) for part in item)
        elif isinstance(item, dict):
            pending.extend((part, False) for part in item.values())
        elif isinstance(item, _Field):
            pending.append((item.path, False))
        elif isinstance(item, (_And, _Or)):
            pending.extend((part, False) for part in item.parts)
        elif isinstance(item, _Not):
            pending.append((item.inner, False))
        elif isinstance(item, comparison_class):
            pending.extend(((item.left, False), (item.right, False)))
        elif isinstance(item, test_class):  # cond()'s condition
            pending.append((item.condition, False))


class _ReadGuard:
    """The guard that a computed value reading a path takes (:func:`_read_guard`)."""

    __slots__ = ("condition", "head", "last", "old", "tail")

    def __init__(self, condition: Condition, old: bool, head: str, tail: str) -> None:
        #: That the document holds what reads take.
        self.condition = condition
        #: Whether the field has old names (``read_names=``): an ``if_null()`` default leaves those to guard.
        self.old = old
        #: The message of the error, around the path of the field the update sets.
        self.head = head
        self.tail = tail
        #: The field the update set the last time, and the error made for it (replaced whole).
        self.last: tuple[Path[Any], FieldError] | None = None

    def error(self, path: Path[Any], target: Path[Any]) -> FieldError:
        """The error of a document that lacks what reads take, where an update sets ``target``."""
        last = self.last
        if last is not None and last[0] is target:
            return last[1]
        error = FieldError(path._python, f"{self.head}{target!r}{self.tail}")
        self.last = (target, error)
        return error


def _read_guards(
    operand: object,
    target: Path[Any],
    guards: list[tuple[Condition, FieldError]],
    read: set[tuple[_Segment, ...]],
) -> None:
    """Adds the guards that the fields a computed value reads hold what reads take, to ``guards``.

    An expression reads a field's stored key: where a document lacks it, reads give the field's
    default (or the value of an old key, ``read_names=``), and the expression computes with null,
    which a field that takes no ``None`` would then store, and every read of it fail. A document
    without the key is left alone where the default is not ``None``, and one that holds the field
    under an old name only. A field under an optional document is the expression's to handle
    (``if_null()``).
    """
    for path, defaulted in _paths_read(operand):
        # (each path's guard is worked out once, from its model's fields, and kept on the path)
        try:
            found = path._reads
        except AttributeError:
            found = path._reads = _read_guard(path)
        if found is None or (defaulted and not found.old):
            continue  # (if_null() gives it a value where the document lacks it)
        stored = path._stored
        if stored in read:
            continue
        read.add(stored)
        guards.append((found.condition, found.error(path, target)))


def _read_guard(path: Path[Any]) -> _ReadGuard | None:
    """The guard that a computed value reading ``path`` takes (``None``: none), for :func:`_read_guards`."""
    stored = path._stored
    if path._root != _ABSOLUTE or path._positional():
        return None
    field = path._field_spec()
    if field is None:
        return None
    old = field.info.read_names
    base = _unwrap(field.type)
    if base is not None and (base.form in _ARRAYS or base.form == "dict"):
        return None  # (sum_of() and size() count nothing of a missing array)
    if any((spec := _type_at(path, stored[:end])) is None or spec.nullable for end in range(1, len(stored))):
        return None
    # The documents the path is under whose defaults reads give where a document lacks them
    # (home = field(default_factory=Address): home.zip has a value though the document has no home).
    parents: list[Path[Any]] = []
    names: list[str] = []
    for end in range(1, len(stored)):
        parent = _field_at(path, stored[:end])
        if parent is None:
            break
        names.append(parent.name)
        if parent.missing[0] != "required" and parent.missing != ("value", None):
            parents.append(
                Path._make(path._model, path._root, ".".join(names), stored[:end], parent, parent.type, path._array)
            )
    absent = field.missing == ("value", None) or field.missing[0] == "required"  # what reads give: None
    if absent and not old and not parents:
        return None
    # (the key of a field with a default implies those of the documents it is under)
    conditions: list[Condition] = [path.exists()] if not absent else [parent.exists() for parent in parents]
    if absent and old:  # reads give None, as the expression computes with, unless an old key holds a value
        conditions.append(_old_names_held(path, field, path.exists()))
    condition = conditions[0] if len(conditions) == 1 else _And(tuple(conditions))
    names_held = f" (or holds it under an old name: {', '.join(old)})" if old else ""
    advice = "" if old else f", or give the expression its default ({path!r}.if_null(...))"
    return _ReadGuard(
        condition,
        bool(old),
        f"a document without it{names_held} reads its default, and ",
        f".set() would compute with null: write {path._python} first{advice}",
    )


def _old_names_held(path: Path[Any], field: FieldSpec, condition: Condition) -> Condition:
    """``condition``, or a document that holds none of the field's old names (``read_names``)."""
    parent = path._stored[:-1]
    prefix = path._python.rpartition(".")[0]
    none: Condition | None = None
    for old in field.info.read_names:
        stored = Path._make(
            path._model, path._root, f"{prefix}.{old}" if prefix else old, (*parent, old), None, None, path._array
        )
        none = stored.not_exists() if none is None else none & stored.not_exists()
    return condition if none is None else condition | none


def _compile_pipeline(actions: Sequence[UpdateAction], model: type | None, lenient: bool) -> CompiledUpdate:
    """The pipeline of an update whose actions set expressions: one ``$set`` stage, then one ``$unset``.

    Each expression of the ``$set`` stage reads the document as it was before the update, and
    the values set beside them are ``$literal`` s. A pipeline takes no update operators, so
    actions other than ``set()`` and ``remove()`` are refused, and so are paths that a stage
    reads otherwise than an update operator does (an index, or through an array).

    Raises:
        TypeError: An action has no form in a pipeline.
        ValueError: Two actions change the same field, or one changes a field inside another's.
    """
    context = _Context(model, lenient=lenient)
    sets: dict[str, Any] = {}
    unsets: list[str] = []
    guards: list[tuple[Condition, FieldError]] = []
    kept: set[tuple[tuple[_Segment, ...], tuple[type, ...]]] = set()
    written: list[tuple[tuple[str, ...], Path[Any]]] = []
    computed = next(action for action in actions if type(action._value) is _Computed)
    read: set[tuple[_Segment, ...]] = set()  # the fields whose guards are in (_read_guards)
    for action in actions:
        if not isinstance(action, UpdateAction):
            raise TypeError(f"expected update actions (User.name.set(...)), got {type(action).__name__}")
        if isinstance(action, _RawUpdate):
            raise TypeError(
                f"{computed!r} sets an expression, which makes the update a pipeline, and raw_update() holds update "
                "operators, which a pipeline does not take: send them in updates of their own"
            )
        path = action.path
        assert path is not None
        if action.operator not in ("$set", "$unset"):
            hint = f" ({path!r}.set({path!r} + ...) for an increment)" if action.operator == "$inc" else ""
            raise TypeError(
                f"{action!r}: {computed!r} sets an expression, which makes the update a pipeline, and a pipeline "
                f"takes set() and remove() only{hint}; send the other actions in an update of their own"
            )
        key = context.operand(path, f"{path!r} in an update that sets an expression")[1:]
        parts = tuple(key.split("."))
        for other, other_path in written:
            if _overlap(parts, other):
                raise ValueError(
                    f"{action!r} and the change of {other_path!r} change the same field: MongoDB refuses such an update"
                )
        written.append((parts, path))
        value = action._value
        if action.operator == "$unset":
            unsets.append(key)
            if not lenient:
                unsets.extend(_old_keys(path, key))  # (reads would take the value of an old key: it goes too)
        elif type(value) is _Computed:
            operand: Any = value.value
            sets[key] = context.operand(operand, "set()") if isinstance(operand, Path) else operand._compile(context)
        else:
            sets[key] = {"$literal": _SECRET if lenient and _hides(path) else value}
        if path._members and not lenient:  # (first: the member explains what fails in the others)
            _add_member_guards(action, guards, kept)
        if type(value) is _Computed and not lenient:  # (then: a missing field explains a failed bound)
            _read_guards(value.value, path, guards, read)
        if action._guard is not None:
            _add_guards(guards, action._guard)
    stages: list[dict[str, Any]] = []
    if sets:
        stages.append({"$set": sets})
    if unsets:
        stages.append({"$unset": unsets})
    return CompiledUpdate(stages, [], guards)
