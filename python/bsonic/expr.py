"""Typed aggregation expressions: what a document's fields compute (docs/design/expressions.md).

Arithmetic of paths builds an :class:`Expression`, a tree of MongoDB's aggregation operators whose
value type type checkers follow (``Order.price * Order.qty`` is an ``Expression[float]``), and the
functions of this module build the others::

    from bsonic import expr

    expr.cond(Order.qty >= 100, then="bulk", otherwise="single")  # Expression[str]
    expr.year(Order.paid_at, timezone="Europe/Oslo")  # Expression[int]
    expr.lower(User.email)  # Expression[str]
    Order.discount.if_null(0)  # Expression[float]

Values stay values: every constant is a ``$literal``, encoded as the type of the value beside it
stores it (a ``timedelta`` in milliseconds), so that a string that starts with ``$`` or a document
with ``$`` keys is never read as a field path or an operator, and field paths come from paths only.
``Expression.to_expression()`` gives the compiled form, as ``Condition.to_filter()`` gives a filter's.
"""

from __future__ import annotations

import datetime as _dt
import functools
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, cast, overload, override

from bsonic._schema import FieldSpec, Invalid, TypeSpec, resolve_type, schema_of
from bsonic.errors import FieldError
from bsonic.expressions import (
    _ANY,
    _ARRAYS,
    _ELEMENT,
    _RELATIVE,
    _SECRET,
    Condition,
    Path,
    UpdateAction,
    _And,
    _Computed,
    _condition,
    _Context,
    _documents_of,
    _Elements,
    _Equal,
    _Field,
    _Guard,
    _hides,
    _is_text,
    _Not,
    _Of,
    _Operand,
    _Or,
    _plain,
    _scoped_all,
    _type_at,
    _unwrap,
    _Value,
    sorted_meta,
    sorts_meta,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, MutableSequence, MutableSet, Sequence
    from datetime import date, datetime, timedelta

    from bsonic._core import EncodedValue

__all__ = [
    "Expression",
    "abs",
    "ceil",
    "concat",
    "cond",
    "date_add",
    "date_diff",
    "date_trunc",
    "day",
    "day_of_week",
    "day_of_year",
    "floor",
    "hour",
    "lower",
    "millisecond",
    "minute",
    "mod",
    "month",
    "now",
    "round",
    "second",
    "size",
    "str_len",
    "substr",
    "sum_of",
    "trim",
    "upper",
    "week",
    "year",
]

#: The units of :func:`date_add`, :func:`date_diff` and :func:`date_trunc`, as MongoDB names them.
type DateUnit = Literal["year", "quarter", "month", "week", "day", "hour", "minute", "second", "millisecond"]
#: The first day of a week, for ``unit="week"``.
type Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_UNITS: Final = frozenset({"year", "quarter", "month", "week", "day", "hour", "minute", "second", "millisecond"})
_WEEKDAYS: Final = frozenset({"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"})
_NUMBERS: Final = frozenset({"int", "float", "decimal"})
_DATES: Final = frozenset({"datetime", "date"})
#: The Python types of the value forms an expression computes.
_TYPES: Final[dict[str, Any]] = {
    "int": int,
    "float": float,
    "decimal": Decimal,
    "str": str,
    "bool": bool,
    "datetime": _dt.datetime,
    "date": _dt.date,
    "timedelta": _dt.timedelta,
}


@functools.cache
def _spec(form: str, nullable: bool) -> TypeSpec:
    """The type of values of ``form`` (``"int"``, ``"str"``, ...), ``| None`` when ``nullable``."""
    annotation = _TYPES[form]
    return resolve_type(annotation | None if nullable else annotation, "an expression")


def _form_of_constant(value: object) -> str | None:
    """The form of a constant's Python type (``None``: none that expressions compute with)."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, Decimal):
        return "decimal"
    if isinstance(value, str):
        return "str"
    if isinstance(value, _dt.datetime):
        return "datetime"
    if isinstance(value, _dt.date):
        return "date"
    if isinstance(value, _dt.timedelta):
        return "timedelta"
    return None


class _Literal:
    """A constant of an expression, encoded: compiled as ``{"$literal": value}``.

    ``given`` holds the value it was encoded from (``None`` for constants of bsonic's own: a
    ``None`` branch, ``[]``, a time zone), which an update that stores the constant checks again
    by the field it stores it in.
    """

    __slots__ = ("given", "value")

    def __init__(self, value: EncodedValue, given: tuple[object] | None = None) -> None:
        self.value = value
        self.given = given


class _Test:
    """A condition used as a boolean expression (``$cond``'s ``if``), compiled by :func:`_condition_expression`."""

    __slots__ = ("condition",)

    def __init__(self, condition: Condition) -> None:
        self.condition = condition


class _Info:
    """What an operand's values are: a form (``"int"``, ``"any"``, ...), whether they may be ``None``, and the type."""

    __slots__ = ("form", "nullable", "spec")

    def __init__(self, form: str, nullable: bool, spec: TypeSpec | None) -> None:
        self.form = form
        self.nullable = nullable
        self.spec = spec


def _info_of_spec(spec: TypeSpec | None) -> _Info:
    base = _unwrap(spec)
    if spec is None or base is None or base.form == "any":
        return _Info("any", True, None)
    form = base.form
    if form in ("enum", "literal") and _is_text(base):
        form = "text"  # a str enum or Literal: a string to MongoDB
    return _Info(form, spec is not base or spec.nullable, spec)


def _missing_above(path: Path[Any]) -> bool:
    """Whether the value of ``path`` may be missing because a document or dict it is in may be.

    ``Order.address.city`` is missing where ``address`` is ``None`` or missing, ``Order.meta["k"]``
    where the dict has no key ``k``, and ``Owner.pet.lives`` of a ``Cat | Dog`` where the pet is a
    ``Dog``: an expression reads them as missing, whatever the leaf's type.
    """
    stored = path._stored
    for depth in range(1, len(stored)):
        parent = _type_at(path, stored[:depth])
        base = _unwrap(parent)
        if parent is None or base is None or parent is not base or parent.nullable:
            return True
        if base.form in ("any", "dict"):
            return True  # a key of a dict
        if base.form in ("union", "tagged") and _some_member_lacks(base, stored[depth]):
            return True
    return False


def _some_member_lacks(union: TypeSpec, segment: object) -> bool:
    """Whether a member of a union lacks the field ``segment``, or may hold ``None`` in it: its value may be missing.

    ``Owner.pet.lives`` of a ``Cat | Dog`` is missing where the pet is a ``Dog``.
    """
    if not isinstance(segment, str):
        return True
    members = union.members or ()
    if not union.documents or any(not member.documents for member in members):
        return True  # a member that is no document (Cat | str) has no fields
    for cls in union.documents:
        field = schema_of(cls).by_stored.get(segment)
        if field is None or field.type.nullable or field.type.form == "optional":
            return True
    return False


def _info(value: object) -> _Info | None:
    """What an operand's values are (``None``: ``value`` is a constant).

    A path is nullable where its type is ``X | None`` or a document or dict above it may lack it.
    """
    if isinstance(value, Path):
        info = _info_of_spec(value._type())
        if not info.nullable and _missing_above(value):
            info.nullable = True
            if info.form in _TYPES:
                info.spec = _spec(info.form, True)
        return info
    if isinstance(value, Expression):
        return _info_of_spec(value._type)
    return None


def _shown(value: object) -> str:
    """An operand as messages show it: a path or an expression (code) as written, a constant by its type.

    A constant may come from a request, and messages end up in logs.
    """
    if isinstance(value, (Path, Expression)):
        return repr(value)
    name = type(value).__name__
    return f"{'an' if name[:1].lower() in 'aeiou' else 'a'} {name}"


class _Text:
    """The text of a message, made when it is first shown: what an error names, never needed otherwise.

    The ``what`` of checks and of ``TypeSpec.encode()`` (which takes an object whose ``repr()`` is
    the text): an operand's ``repr()`` compiles it, which an expression built in a hot path must
    not pay for unless it fails.
    """

    __slots__ = ("_make", "_text")

    def __init__(self, make: Callable[[], str]) -> None:
        self._make = make
        self._text: str | None = None

    @override
    def __repr__(self) -> str:
        if self._text is None:
            self._text = self._make()
        return self._text

    __str__ = __repr__


def _constant(value: object, form: str, what: str | _Text) -> _Literal:
    """A constant of form ``form``, checked and encoded by the type of that form."""
    spec = _spec(form, False)
    try:
        checked = spec.check(value)
    except (ValueError, Invalid) as error:
        raise ValueError(f"{what}: {error}") from None
    return _Literal(spec.encode(checked, what), (value,))


def _like(value: object, spec: TypeSpec | None, what: str | _Text) -> _Literal:
    """A constant encoded as values of ``spec`` are stored (``None``: any value, keys checked)."""
    base = _unwrap(spec)
    if base is None or base.form == "any":
        if isinstance(value, (Path, Expression, Condition)):
            raise TypeError(f"{what}: expected a value, got {type(value).__name__}")
        return _Literal(_ANY.encode(value, what), (value,))
    try:
        checked = base.check(value)
    except (ValueError, Invalid) as error:
        raise TypeError(f"{what}: {base.name} does not take {_shown(value)}: {error}") from None
    return _Literal(base.encode(checked, what), (value,))


def _operand(value: object, what: str) -> Path[Any] | Expression[Any]:
    if isinstance(value, (Path, Expression)):
        return value
    raise TypeError(
        f"{what} takes a path or an expression (Order.paid_at, Order.price * Order.qty), got {_shown(value)}"
    )


def _refuse_forms(info: _Info, operand: object, what: str | _Text) -> None:
    if info.form == "codec":
        raise TypeError(
            f"{what}: {operand!r} has a codec, and bsonic knows its stored values only as BSON: compute with fields of "
            "bsonic's own types"
        )


# ---- expressions -------------------------------------------------------------------------------


class Expression[T](_Operand[T]):
    """An aggregation expression whose values are ``T``: what MongoDB computes from a document's fields.

    Build them with arithmetic of paths (``Order.price * Order.qty``), :meth:`if_null`, and the
    functions of :mod:`bsonic.expr`. Expressions are immutable; their constants are checked and
    encoded when they are built, and :meth:`to_expression` gives the compiled form.
    """

    __slots__ = ("_arguments", "_operator", "_shape", "_type")

    _operator: str
    _arguments: tuple[Any, ...] | dict[str, Any]
    _type: TypeSpec | None
    _shape: Literal["list", "one", "fields", "variable"]

    def __init__(
        self,
        operator: str,
        arguments: tuple[Any, ...] | dict[str, Any],
        spec: TypeSpec | None,
        shape: Literal["list", "one", "fields", "variable"] = "list",
    ) -> None:
        """An operator and its arguments (``bsonic.expr`` and the operators of paths build these).

        The arguments are sent as given, unchecked: build expressions with the functions of
        :mod:`bsonic.expr` and the operators of paths, which encode constants as ``$literal``.
        """
        self._operator = operator
        self._arguments = arguments
        self._type = spec
        self._shape = shape

    def _children(self) -> tuple[Any, ...]:
        arguments = self._arguments
        return tuple(arguments.values()) if isinstance(arguments, dict) else arguments

    def _secret(self) -> bool:
        """Whether a path of the expression is a secret field's (or holds one): ``repr()`` hides its constants."""
        for child in self._children():
            if isinstance(child, Path) and _hides(child):
                return True
            if isinstance(child, Expression) and child._secret():
                return True
        return False

    def _compile(self, context: _Context) -> Any:
        """The expression as MongoDB reads it, constants encoded, paths checked for ``context``."""
        return self._build(context, context.lenient and self._secret())

    def _build(self, context: _Context, hide: bool) -> Any:
        shape = self._shape
        if shape == "variable":
            return self._operator
        arguments = self._arguments
        if shape == "fields":
            assert isinstance(arguments, dict)
            built = {name: _build(value, context, hide) for name, value in arguments.items()}
            return {self._operator: built}
        assert isinstance(arguments, tuple)
        if shape == "one":
            return {self._operator: _build(arguments[0], context, hide)}
        return {self._operator: [_build(value, context, hide) for value in arguments]}

    def to_expression(self) -> Any:
        """The compiled expression, with values as bsonic reads them back (for logs and tests).

        Raises:
            TypeError: A path that an expression cannot read (through an array, by position, or
                relative to an embedded document class).
        """
        return _plain(self._compile(_Context(None)))

    # ---- comparisons: conditions ------------------------------------------------------------

    @overload  # type: ignore[override]
    def __eq__(  # pyrefly: ignore[bad-override]
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int] | None, /
    ) -> Condition: ...
    @overload
    def __eq__(self: _Value[float], other: float | _Value[float] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[str], other: str | _Value[str] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[datetime], other: datetime | _Value[datetime] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[timedelta], other: timedelta | _Value[timedelta] | None, /) -> Condition: ...
    @overload
    def __eq__[V](self: _Value[V], other: V | _Value[V] | None, /) -> Condition: ...
    def __eq__(self, other: Any, /) -> Condition:  # pyright: ignore[reportIncompatibleMethodOverride]
        """``{"$expr": {"$eq": [self, other]}}``: null and missing are equal, as ``== None`` in a filter."""
        return _comparison("$eq", self, other)

    @overload  # type: ignore[override]
    def __ne__(  # pyrefly: ignore[bad-override]
        self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int] | None, /
    ) -> Condition: ...
    @overload
    def __ne__(self: _Value[float], other: float | _Value[float] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[str], other: str | _Value[str] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[datetime], other: datetime | _Value[datetime] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[timedelta], other: timedelta | _Value[timedelta] | None, /) -> Condition: ...
    @overload
    def __ne__[V](self: _Value[V], other: V | _Value[V] | None, /) -> Condition: ...
    def __ne__(self, other: Any, /) -> Condition:  # pyright: ignore[reportIncompatibleMethodOverride]
        """``{"$expr": {"$ne": [self, other]}}``: null and missing are equal, as ``!= None`` in a filter."""
        return _comparison("$ne", self, other)

    __hash__ = object.__hash__

    @overload
    def __lt__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __lt__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __lt__(self, other: Any, /) -> Condition:
        """``{"$expr": {"$lt": [self, other]}}``, which holds only where both have a value, as in a filter."""
        return _comparison("$lt", self, other)

    @overload
    def __le__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __le__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __le__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __le__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __le__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __le__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __le__(self, other: Any, /) -> Condition:
        """``{"$expr": {"$lte": [self, other]}}``, which holds only where both have a value, as in a filter."""
        return _comparison("$lte", self, other)

    @overload
    def __gt__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __gt__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __gt__(self, other: Any, /) -> Condition:
        """``{"$expr": {"$gt": [self, other]}}``, which holds only where both have a value, as in a filter."""
        return _comparison("$gt", self, other)

    @overload
    def __ge__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __ge__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __ge__(self, other: Any, /) -> Condition:
        """``{"$expr": {"$gte": [self, other]}}``, which holds only where both have a value, as in a filter."""
        return _comparison("$gte", self, other)

    @override
    def __repr__(self) -> str:
        try:
            return f"Expression({_plain(self._compile(_Context(None, lenient=True)))!r})"
        except Exception as error:  # noqa: BLE001 - a repr never raises
            return f"<Expression {self._operator}: {error}>"


def _build(value: object, context: _Context, hide: bool) -> Any:
    if isinstance(value, Path):
        return context.operand(value, "an expression")
    if isinstance(value, Expression):
        return value._build(context, hide)
    if isinstance(value, _Literal):
        return {"$literal": _SECRET if hide else value.value}
    if isinstance(value, _Test):
        return _condition_expression(value.condition, context, hide)
    return value  # a name or a number that bsonic chose (units, places), never user input


# ---- arithmetic ---------------------------------------------------------------------------------


def _refuse_decimal_beside_float(forms: Sequence[str | None], what: str) -> None:
    """Refuses a choice between a Decimal and a float value (cond(), if_null()): it would give doubles as Decimal."""
    if "decimal" in forms and "float" in forms:
        # a double where Decimal values are expected: a Decimal field refuses it when read
        raise TypeError(
            f"{what}: one value is Decimal and the other float, and the float one would give doubles where Decimal "
            'values are expected: give both the same type (Decimal("1.5"), not 1.5)'
        )


def _widest(left: str, right: str) -> str:
    if "decimal" in (left, right):
        return "decimal"
    if "float" in (left, right):
        return "float"
    return "int"


def _combined(symbol: str, left: str, right: str) -> tuple[str, str] | None:
    """The operator and the result's form of ``left symbol right`` (forms), or ``None`` when MongoDB has none."""
    if "any" in (left, right):
        other = right if left == "any" else left
        if symbol == "+" and other in ("str", "text"):
            return "$concat", "str"
        operator = {"+": "$add", "-": "$subtract", "*": "$multiply", "/": "$divide"}[symbol]
        return operator, "any"
    if left in _NUMBERS and right in _NUMBERS:
        if symbol == "/":
            return "$divide", "decimal" if "decimal" in (left, right) else "float"
        return {"+": "$add", "-": "$subtract", "*": "$multiply"}[symbol], _widest(left, right)
    pair = (left, right)
    if symbol == "+":
        if pair in (("datetime", "timedelta"), ("timedelta", "datetime")):
            return "$add", "datetime"
        if pair == ("timedelta", "timedelta"):
            return "$add", "timedelta"
        if left in ("str", "text") and right in ("str", "text"):
            return "$concat", "str"
    if symbol == "-":
        if pair == ("datetime", "datetime"):
            return "$subtract", "timedelta"
        if pair == ("datetime", "timedelta"):
            return "$subtract", "datetime"
        if pair == ("timedelta", "timedelta"):
            return "$subtract", "timedelta"
    return None


def _arithmetic(symbol: str, self: object, other: object) -> Expression[Any]:
    """``self symbol other`` (``"r+"``: ``other + self``), checked: the operators of paths and expressions call it."""
    reflected = symbol.startswith("r")
    symbol = symbol[-1]
    left, right = (other, self) if reflected else (self, other)
    shown = _Text(lambda: f"{_shown(left)} {symbol} {_shown(right)}")  # made only for a message
    infos: list[_Info] = []
    for value in (left, right):
        info = _info(value)
        if info is None:
            if value is None:
                raise TypeError(f"{shown}: None is no operand of arithmetic; a null operand makes the result null")
            if isinstance(value, Condition):
                raise TypeError(f"{shown}: a condition is no number; use expr.cond(condition, then=..., otherwise=...)")
            form = _form_of_constant(value)
            if form is None:
                raise TypeError(f"{shown}: arithmetic takes numbers, datetimes, durations and strings")
            info = _Info(form, False, None)
        else:
            _refuse_forms(info, value, shown)
        if info.form == "bool":
            raise TypeError(f"{shown}: MongoDB's arithmetic takes numbers, not bools")
        infos.append(info)
    combined = _combined(symbol, infos[0].form, infos[1].form)
    if combined is None:
        raise TypeError(f"{shown}: MongoDB has no {symbol} of {infos[0].form} and {infos[1].form}")
    operator, form = combined
    operands: list[Any] = []
    for value, info in zip((left, right), infos, strict=True):
        if isinstance(value, (Path, Expression)):
            operands.append(value)
        else:
            if operator == "$divide" and value == 0 and value is right:
                raise ValueError(f"{shown}: MongoDB refuses a division by zero")
            operands.append(_constant(value, info.form, shown))
    nullable = infos[0].nullable or infos[1].nullable
    spec = None if form == "any" else _spec(form, nullable)
    first = operands[0]
    if (
        operator in ("$add", "$multiply", "$concat")
        and isinstance(first, Expression)
        and first._operator == operator
        and first._shape == "list"
    ):
        return Expression(operator, (*first._children(), operands[1]), spec)  # a + b + c: one $add
    return Expression(operator, tuple(operands), spec)


def _if_null(self: object, default: object) -> Expression[Any]:
    """``{"$ifNull": [self, default]}``, for :meth:`~bsonic.Expression.if_null`."""
    operand = _operand(self, "if_null()")
    info = _info(operand)
    assert info is not None
    what = f"{operand!r}.if_null()"
    base = _unwrap(info.spec)
    if default is None:
        raise TypeError(f"{what}: a default of None changes nothing")
    fallback: Any
    number: str | None = None  # the number type of both, when the default is a path or an expression of numbers
    if isinstance(default, (Path, Expression)):
        other = _info(default)
        assert other is not None
        _check_alike(info, other, what)
        _refuse_decimal_beside_float((info.form, other.form), what)
        if info.form in _NUMBERS and other.form in _NUMBERS:
            number = _widest(info.form, other.form)
        fallback = default
        nullable = other.nullable
    elif isinstance(operand, Path) and base is not None:
        fallback = _Literal(operand._encode(default, base), (default,))
        nullable = False
    else:
        fallback = _like(default, base, what)
        nullable = False
    spec = None if base is None else _spec_like(base, info.form, nullable)
    if number is not None:
        # the default gives its own numbers where the operand is null: the result is the widest of both
        spec = _spec(number, nullable)
    return Expression("$ifNull", (operand, fallback), spec)


def _spec_like(base: TypeSpec, form: str, nullable: bool) -> TypeSpec:
    """``base`` (a type without ``None``), or ``base | None``."""
    if not nullable:
        return base
    if form in _TYPES:
        return _spec(form, True)
    return base  # a type of its own (an enum, a document): its optional form is not needed to encode


def _check_alike(first: _Info, second: _Info, what: str | _Text) -> None:
    """Refuses two operands whose values are of different types (numbers are alike)."""
    if {"any", "union"} & {first.form, second.form} or first.form == second.form:
        return  # values of a union are of several types, which MongoDB orders by type
    if {first.form, second.form} == {"str", "text"}:  # a str enum or Literal is a string to MongoDB
        return
    if first.form in _NUMBERS and second.form in _NUMBERS:
        return
    raise TypeError(f"{what}: values of {first.form} and of {second.form} do not mix")


# ---- comparisons as conditions ------------------------------------------------------------------


_SYMBOLS: Final = {"$eq": "==", "$ne": "!=", "$lt": "<", "$lte": "<=", "$gt": ">", "$gte": ">="}


class _Comparison(Condition):
    """A comparison of a path or an expression with another, or with a constant: ``$expr``.

    It keeps the meaning a filter's comparison has: ``<``, ``<=``, ``>`` and ``>=`` hold only where
    both sides have a value (the side that must be the smaller one is checked when it may be null
    or missing), and ``==`` and ``!=`` treat null and missing alike.
    """

    __slots__ = ("left", "left_nullable", "operator", "right", "right_nullable")

    def __init__(self, operator: str, left: object, right: object, left_nullable: bool, right_nullable: bool) -> None:
        self.operator = operator
        self.left = left
        self.right = right  # a path, an expression, a _Literal, or None
        self.left_nullable = left_nullable
        self.right_nullable = right_nullable

    def _secret(self) -> bool:
        for side in (self.left, self.right):
            if isinstance(side, Path) and _hides(side):
                return True
            if isinstance(side, Expression) and side._secret():
                return True
        return False

    @override
    def _compile(self, context: _Context) -> dict[str, Any]:
        if context.documents is not None:
            raise TypeError(
                f"{self!r}: $expr reads the fields of the top-level document, not those of the elements that "
                "elem_match(), pull() and where() match: compare an element's field with a value there"
            )
        outer = context.scopes
        scopes: list[dict[str, Any]] = []
        context.scopes = scopes  # the scopes of the paths it compares (ADR 0061)
        try:
            expression = self._expression(context, context.lenient and self._secret())
        finally:
            context.scopes = outer
        return _scoped_all({"$expr": expression}, scopes)

    def _expression(self, context: _Context, hide: bool) -> Any:
        """The boolean expression (also what ``expr.cond()`` puts in its ``if``)."""
        left = _build(self.left, context, hide)
        right = _build(self.right, context, hide)
        operator = self.operator
        left_nullable = self.left_nullable or context.missing(self.left)
        right_nullable = self.right_nullable or context.missing(self.right)
        if operator in ("$eq", "$ne"):
            # {"$eq": ["$a", null]} is false where a is missing: where both sides may lack a value,
            # read a missing one as null (beside a side that has one, missing and null compare alike)
            if left_nullable and (right_nullable or self.right is None):
                left = {"$ifNull": [left, None]}
            if right_nullable and left_nullable:
                right = {"$ifNull": [right, None]}
            return {operator: [left, right]}
        compared = {operator: [left, right]}
        # null and missing order before every value: the side that must be the smaller one needs one
        smaller, nullable = (left, left_nullable) if operator in ("$lt", "$lte") else (right, right_nullable)
        if nullable:
            return {"$and": [{"$gt": [smaller, None]}, compared]}
        return compared


def _comparison(operator: str, left: object, right: object) -> Condition:
    """``left operator right`` where ``right`` (or both) is a path or an expression: the operators call it."""
    symbol = _SYMBOLS[operator]
    shown = _Text(lambda: f"{_shown(left)} {symbol} {_shown(right)}")  # made only for a message
    info = _info(left)
    assert info is not None
    _refuse_forms(info, left, shown)
    other = _info(right)
    if other is not None:
        _refuse_forms(other, right, shown)
        _check_alike(info, other, shown)
        _refuse_unsorted_documents(left, right, shown)
        return _Comparison(operator, left, right, info.nullable, other.nullable)
    if right is None:
        if operator not in ("$eq", "$ne"):
            raise TypeError(f"{shown}: compare with None by == None or != None, or give a default with if_null()")
        return _Comparison(operator, left, None, info.nullable, False)
    if isinstance(right, Condition):
        raise TypeError(f"{shown}: a condition is no value; use expr.cond(condition, then=..., otherwise=...)")
    if isinstance(left, Expression) and left._operator in ("$ifNull", "$cond"):
        _refuse_unsorted_documents(left, None, shown)  # a branch of the meta field's documents, one of another's
    form = _form_of_constant(right)
    if info.form in _NUMBERS and form in _NUMBERS:
        constant = _constant(right, form, shown)  # a number of another type compares as it is
    else:
        constant = _like(right, info.spec, shown)
    return _Comparison(operator, left, constant, info.nullable, False)


def _refuse_unsorted_documents(left: object, right: object, shown: _Text) -> None:
    """Refuses a comparison of the documents of a time series meta field with those of another field.

    A time series collection stores the embedded documents of its meta field with their fields
    sorted by name (ADR 0053), and MongoDB compares documents field by field, in order: the same
    values elsewhere, in the order their class declares, would compare as other documents (#466).
    The constants beside such a value are sorted when compiled (:func:`sort_meta_expression`);
    another field's documents cannot be. ``right`` is ``None`` for a comparison with a constant,
    where an ``if_null()`` or a ``cond()`` may still give documents of both.
    """
    meta = _meta_documents(left) or _meta_documents(right)
    if meta is None:
        return
    unsorted = _unsorted_documents(left) or _unsorted_documents(right)
    if unsorted is not None:
        raise TypeError(
            f"{shown}: the meta field of {_model_name(meta)}'s time series collection stores its embedded "
            f"documents with their fields sorted by name, and {unsorted!r} may hold its documents in the order "
            "their class declares, which MongoDB compares as other documents: compare their fields one by one "
            f"({meta!r}.<field> == {unsorted!r}.<field>)"
        )


def _model_name(path: Path[Any]) -> str:
    return path._model.__name__ if path._model is not None else "Model"


def _meta_path(path: Path[Any]) -> bool:
    """Whether ``path`` reads the meta field of a time series collection (a time series model's, or a view's)."""
    model = path._model
    return model is not None and bool(path._stored) and sorts_meta(model) and sorted_meta(model) == path._stored[0]


def _meta_documents(value: object) -> Path[Any] | None:
    """The path of a time series meta field whose embedded documents ``value`` may give (a path, if_null(), cond())."""
    if isinstance(value, Path):
        return value if _meta_path(value) and _may_hold_documents(value._type()) else None
    if isinstance(value, Expression):
        for branch in _branches(value):
            found = _meta_documents(branch)
            if found is not None:
                return found
    return None


def _unsorted_documents(value: object) -> Path[Any] | Expression[Any] | None:
    """The operand of ``value`` that may give documents not sorted as a meta field's (``None``: none does).

    A path of the meta field gives sorted ones, a constant is sorted when compiled beside one, and
    if_null() and cond() give their branches'.
    """
    if isinstance(value, Path):
        if not value._stored or _meta_path(value) or not _may_hold_documents(value._type()):
            return None  # (an element's path, of where() or elem_match(): refused where it is compiled)
        return value
    if isinstance(value, Expression):
        branches = _branches(value)
        if not branches:
            return value if _may_hold_documents(value._type) else None
        for branch in branches:
            found = _unsorted_documents(branch)
            if found is not None:
                return found
    return None


def _branches(expression: Expression[Any]) -> tuple[Any, ...]:
    """The operands whose values ``expression`` gives as they are: if_null()'s, cond()'s ``then`` and ``otherwise``."""
    if expression._operator == "$ifNull":
        return cast("tuple[Any, ...]", expression._arguments)
    if expression._operator == "$cond":
        arguments = cast("dict[str, Any]", expression._arguments)
        return (arguments["then"], arguments["else"])
    return ()


def _may_hold_documents(spec: TypeSpec | None) -> bool:
    """Whether values of ``spec`` may be or hold embedded documents (``None``: any value may)."""
    if spec is None or {"object", "*"} & spec.bson:
        return True
    return any(
        _may_hold_documents(part) for part in (spec.inner, spec.element, *(spec.members or ())) if part is not None
    )


# ---- set(): updates that MongoDB computes -------------------------------------------------------


#: The forms of values a field of each form holds: an int stays an int in a float or Decimal field,
#: which reads it back as its own type.
_HOLDS: Final[dict[str, frozenset[str]]] = {
    "int": frozenset({"int"}),
    "float": frozenset({"int", "float"}),
    "decimal": frozenset({"int", "decimal"}),
    "str": frozenset({"str", "text"}),
    "bool": frozenset({"bool"}),
    "datetime": frozenset({"datetime"}),
    "date": frozenset({"date"}),
    "timedelta": frozenset({"timedelta"}),
}


def _set(path: Path[Any], value: object) -> UpdateAction:
    """``path.set(value)`` of a path or an expression: a value that MongoDB computes, in a pipeline update.

    The field's type must hold the values, and its bounds become a guard (``$expr``) that the
    update's filter checks against the same document the update reads.
    """
    what = f"{path!r}.set()"
    operand = _operand(value, what)
    path._writable("set")
    # A stage reads a path otherwise than an operator does (an index, through an array): refuse those
    # of the target and of the value now. An update is never compiled inside an aggregation (no
    # unwind() makes a path through an array read one value), so the checks of _compile_pipeline are
    # final here already.
    context = _Context(None)
    context.operand(path, what)
    if isinstance(operand, Path):
        context.operand(operand, "set()")
    else:
        operand._compile(context)
    field = path._field_spec()
    target = _info_of_spec(path._type())
    result = _info(operand)
    assert result is not None
    _refuse_forms(result, operand, what)
    _refuse_forms(target, path, what)
    _check_holds(repr(path), target, result, what)
    if result.nullable and not target.nullable:
        raise TypeError(
            f"{what}: {operand!r} may be None (null or missing), which {path!r} does not take: give it a default with "
            "if_null()"
        )
    parts: list[Condition] = []
    messages: list[str] = []
    if field is not None:
        _refuse_checks(path, field, target, what)
        info = field.info
        for bound, operator, name in (
            (info.ge, "$gte", "ge"),
            (info.gt, "$gt", "gt"),
            (info.le, "$lte", "le"),
            (info.lt, "$lt", "lt"),
        ):
            if bound is not None:
                parts.append(_comparison(operator, operand, bound))
                messages.append(f"{name}={bound!r}")
        if info.min_length is not None or info.max_length is not None:
            text = _if_null(operand, "") if result.nullable else operand
            length = Expression("$strLenCP", (text,), _spec("int", False), "one")
            for bound, operator, name in (
                (info.min_length, "$gte", "min_length"),
                (info.max_length, "$lte", "max_length"),
            ):
                if bound is not None:
                    parts.append(_comparison(operator, length, bound))
                    messages.append(f"{name}={bound!r}")
    guard = None
    if parts:
        condition: Condition = parts[0] if len(parts) == 1 else _And(parts)
        if result.nullable:  # None passes the bounds, as it does when set as a value
            condition = _Or((_comparison("$eq", operand, None), condition))
        error = FieldError(path._python, f"would be outside its bounds ({', '.join(messages)})", None)
        parent = path._parent_guard()
        if parent is not None:
            condition = _And((parent.condition, condition))
        guard = _Guard(condition, error)
    else:
        guard = path._parent_guard()
    guarded = path._key_room(guard, "set")
    depth = path._depth()
    for constant in _constants(operand):
        # A constant that the value holds is stored at the path's level and below: limited as a
        # write of the whole document limits its nesting, as set() of a value is.
        _ANY.encode(constant.value.decode(), path, depth)
    target_type = path._type()
    if target_type is not None and target_type.holds_choices():
        # The constants it stores (a branch of cond(), the default of if_null()) were encoded as
        # values to compare with: check what they are stored as by the field's union of documents
        # told apart by a function, as set() of a value does.
        for constant in _stored_constants(operand):
            if constant.given is not None:
                path._encode_stored(constant.given[0])
    stored: Path[Any] | Expression[Any] = operand
    if result.nullable:
        # None is stored as set(None) stores it: no key where the field leaves None out
        # (store_none=False), else null, never no key, which a missing operand would leave (exists()
        # would differ, and a field with another default would read it).
        if field is not None and field.omit_none:
            stored = Expression("$ifNull", (operand, "$$REMOVE"), result.spec)
        else:
            stored = Expression("$ifNull", (operand, None), result.spec)
    return UpdateAction("$set", path, _Computed(stored), guarded)


def _constants(operand: object) -> Iterator[_Literal]:
    """Every constant of ``operand`` (its arguments', at any depth), but those of conditions."""
    if isinstance(operand, _Literal):
        yield operand
    elif isinstance(operand, Expression):
        for child in operand._children():
            yield from _constants(child)
    elif isinstance(operand, (list, tuple)):
        for item in cast("list[Any] | tuple[Any, ...]", operand):
            yield from _constants(item)
    elif isinstance(operand, dict):
        for item in cast("dict[str, Any]", operand).values():
            yield from _constants(item)


def _stored_constants(operand: object) -> Iterator[_Literal]:
    """The constants that ``operand``'s value may be: itself, a branch of ``cond()``, the default of ``if_null()``."""
    if isinstance(operand, _Literal):
        yield operand
    elif isinstance(operand, Expression):
        if operand._operator == "$cond":
            arguments = cast("dict[str, Any]", operand._arguments)
            yield from _stored_constants(arguments["then"])
            yield from _stored_constants(arguments["else"])
        elif operand._operator == "$ifNull":
            for argument in cast("tuple[Any, ...]", operand._arguments):
                yield from _stored_constants(argument)


def _check_holds(field: str, target: _Info, result: _Info, what: str) -> None:
    """Refuses an expression whose values the field's type does not hold (``field``: how messages name it)."""
    if target.form == "any":
        return
    if result.form == "any":
        held = _unwrap(target.spec)
        raise TypeError(
            f"{what}: the values of the expression are of any type, which bsonic cannot check against "
            f"{held.name if held is not None else target.form}: compute from typed fields"
        )
    if result.form in _HOLDS.get(target.form, ()):
        return
    held, given = _unwrap(target.spec), _unwrap(result.spec)
    if held is not None and given is not None and held.form == given.form and held.name == given.name:
        return  # a value of the same type (a document, a list, an enum)
    shown = given.name if given is not None else result.form
    raise TypeError(f"{what}: {field} is {held.name if held is not None else target.form}, and the values are {shown}")


def _refuse_checks(path: Path[Any], field: FieldSpec, target: _Info, what: str) -> None:
    """Refuses a field whose checks bsonic cannot make of a value it never sees (bounds become guards)."""
    info = field.info
    if info.validators or info.pattern is not None or info.subtype is not None:
        raise TypeError(
            f"{what}: {path!r} has validators or a pattern, which bsonic cannot run on a value that MongoDB computes; "
            "read the document, compute the value and set() it"
        )
    if (info.min_length is not None or info.max_length is not None) and target.form not in ("str", "text"):
        raise TypeError(f"{what}: bsonic checks the length of computed strings only, and {path!r} has a length bound")
    check = field.check
    if type(check).__module__ == "bsonic._pydantic":
        from bsonic._pydantic import field_is_plain  # pydantic models only: pydantic is installed

        if not field_is_plain(check.model, check.name):  # pyright: ignore[reportAttributeAccessIssue]
            raise TypeError(
                f"{what}: {path!r} has pydantic constraints or validators, which bsonic cannot run on a value that "
                "MongoDB computes; read the document, compute the value and set() it"
            )


# ---- conditions as boolean expressions ----------------------------------------------------------


_COMPARISONS: Final = frozenset({"$eq", "$ne", "$gt", "$gte", "$lt", "$lte"})


def _condition_expression(condition: Condition, context: _Context, hide: bool = False) -> Any:
    """A condition as a boolean expression, with the meaning it has in a filter.

    Only conditions that translate exactly do: the comparisons, ``is_in()``, ``not_in()``,
    ``exists()`` and ``not_exists()`` of fields that are not arrays, and ``&``, ``|`` and ``~``.

    Raises:
        TypeError: Any other condition (it matches elements of arrays, or needs the query engine).
    """
    if isinstance(condition, _And):
        return {"$and": [_condition_expression(part, context, hide) for part in condition.parts]}
    if isinstance(condition, _Or):
        return {"$or": [_condition_expression(part, context, hide) for part in condition.parts]}
    if isinstance(condition, _Not):
        return {"$not": [_condition_expression(condition.inner, context, hide)]}
    expression = getattr(condition, "_expression", None)
    if expression is not None:  # a comparison of expressions
        return expression(context, hide)
    # An equality of a union whose member a field chooses keeps its value (_Equal); $near (_Near) has none.
    if not isinstance(condition, _Field) or type(condition) not in (_Field, _Equal):
        raise TypeError(
            f"{condition!r} has no expression form: an expression takes comparisons, is_in(), not_in(), exists() and "
            "not_exists() of fields that are not arrays, combined with & | ~"
        )
    path = condition.path
    spec = _unwrap(path._type())
    array = spec is not None and spec.form in ("list", "tuple", "set", "frozenset")
    if path._array or (array and any(operator != "$exists" for operator, _ in condition.operators)):
        raise TypeError(
            f"{condition!r}: {path!r} is an array (or goes through one), whose conditions match its elements, and an "
            "expression compares the whole array"
        )
    field = context.operand(path, "a condition in an expression")
    info = _info(path)
    assert info is not None
    nullable = info.nullable or context.missing(path)
    if context.lenient and (hide or _hides(path)):
        hide = True
    parts: list[Any] = []
    for operator, value in condition.operators:
        if operator == "$type":  # the type that equalities add for a partial unique index: a filter's concern
            continue
        shown = _SECRET if hide else value
        if operator in _COMPARISONS:
            if value is None:
                parts.append({operator: [{"$ifNull": [field, None]}, None]})
                continue
            literal = {"$literal": shown}
            parts.append({operator: [field, literal]})
            if operator in ("$lt", "$lte") and nullable:
                # A filter's $lt matches no null or missing value; an expression orders them first.
                parts[-1] = {"$and": [{"$gt": [field, None]}, parts[-1]]}
        elif operator in ("$in", "$nin"):
            values = cast("list[Any]", value)
            listed = {"$in": [{"$ifNull": [field, None]}, {"$literal": _SECRET if hide else list(values)}]}
            parts.append(listed if operator == "$in" else {"$not": [listed]})
        elif operator == "$exists":
            parts.append({"$ne" if value else "$eq": [{"$type": field}, "missing"]})
        else:
            raise TypeError(f"{condition!r}: {operator} has no expression form")
    return parts[0] if len(parts) == 1 else {"$and": parts}


# ---- functions -----------------------------------------------------------------------------------


@overload
def cond[V](condition: Condition, /, then: _Of[V], otherwise: V | _Of[V]) -> Expression[V]: ...
@overload
def cond[V](condition: Condition, /, then: V, otherwise: _Of[V]) -> Expression[V]: ...
@overload
def cond[V](condition: Condition, /, then: V, otherwise: V) -> Expression[V]: ...
def cond(condition: Condition, /, then: Any, otherwise: Any) -> Expression[Any]:
    """``{"$cond": {"if": condition, "then": then, "else": otherwise}}``: one value or the other.

    The condition has the meaning it has in a filter (``Order.qty >= 100``, combined with ``&``,
    ``|`` and ``~``); MongoDB evaluates only the branch it takes, so a branch may divide by a
    field that the condition checks is not zero. Constants are encoded by the type of the other
    branch when it is a path or an expression.

    Example::

        expr.cond(Order.qty >= 100, then="bulk", otherwise="single")  # Expression[str]

    Raises:
        TypeError: The condition has no expression form (it matches elements of arrays, or is a
            pattern, a size, a text or geospatial condition), or the branches are of different types.
    """
    test = _condition(condition)
    _condition_expression(test, _Building())  # refuse what has no expression form now
    what = "expr.cond()"
    branches = (then, otherwise)
    infos = [_info(branch) for branch in branches]
    known = [info for info in infos if info is not None]
    if len(known) == 2:
        _check_alike(known[0], known[1], what)
    nullable = any(info.nullable for info in known) or any(branch is None for branch in branches)
    forms = [
        info.form if info is not None else _form_of_constant(branch)
        for branch, info in zip(branches, infos, strict=True)
        if branch is not None
    ]
    by: TypeSpec | None = None  # the type that encodes a constant branch (None: its own)
    spec: TypeSpec | None = None  # None: values of any type
    if any(info.form == "any" for info in known):
        pass
    elif forms and all(form in _NUMBERS for form in forms):
        # an int and a float are both numbers: the result is the widest, each branch keeps its own values
        _refuse_decimal_beside_float(forms, what)
        spec = _spec(functools.reduce(_widest, cast("list[str]", forms)), nullable)
    elif known:
        by = known[0].spec
        if {info.form for info in known} == {"str", "text"}:
            spec = _spec("str", nullable)  # a str enum or Literal beside a str: strings
        else:
            spec = by
            if nullable and known[0].form in _TYPES:
                spec = _spec(known[0].form, True)
    elif forms and None not in forms and len(set(forms)) == 1:
        spec = _spec(cast("str", forms[0]), nullable)
    built: list[Any] = []
    for branch, info in zip(branches, infos, strict=True):
        if info is not None:
            built.append(branch)
        elif branch is None:
            built.append(_Literal(_ANY.encode(None, what)))
        elif by is not None:
            built.append(_like(branch, by, what))
        else:
            form = _form_of_constant(branch)
            built.append(_constant(branch, form, what) if form is not None else _like(branch, None, what))
    return Expression("$cond", {"if": _Test(test), "then": built[0], "else": built[1]}, spec, "fields")


def now() -> Expression[datetime]:
    """``$$NOW``: the time the server runs the command at, the same for every document it reads."""
    return Expression("$$NOW", (), _spec("datetime", False), "variable")


def _timezone(timezone: object, what: str) -> _Literal | None:
    if timezone is None:
        return None
    if not isinstance(timezone, str) or not timezone:
        raise TypeError(f"{what}: timezone= takes the name of a time zone (Europe/Oslo) or an offset (+02:00)")
    return _Literal(_ANY.encode(timezone, what))  # a $literal: a time zone from a request is never a field path


def _refuse_zoned_date(operand: object, info: _Info, what: str) -> None:
    """Refuses ``timezone=`` of a ``date``: stored as midnight UTC, it is the day before west of UTC."""
    if info.form == "date":
        raise TypeError(
            f"{what}: timezone= does not apply to {operand!r}, a date: bsonic stores a date as midnight UTC, so a "
            "time zone west of UTC would read every date as the day before. Leave out timezone= (a date's year, "
            "month and day in UTC are its own), or store a datetime to compute in a time zone"
        )


def _choice(value: object, choices: frozenset[str], name: str, what: str) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{what}: {name}= takes one of {', '.join(sorted(choices))}, got {value!r}")
    return value


def _dated(value: object, what: str, forms: frozenset[str] = _DATES) -> tuple[Path[Any] | Expression[Any], _Info]:
    operand = _operand(value, what)
    info = _info(operand)
    assert info is not None
    _refuse_forms(info, operand, what)
    if info.form != "any" and info.form not in forms:
        kinds = " or ".join(sorted(forms))
        raise TypeError(f"{what} takes a path or an expression of a {kinds}; {operand!r} is {info.form}")
    return operand, info


def _date_part(operator: str, name: str) -> Any:
    def part(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
        what = f"expr.{name}()"
        operand, info = _dated(value, what)
        spec = _spec("int", info.nullable)
        zone = _timezone(timezone, what)
        if zone is None:
            return Expression(operator, (operand,), spec, "one")
        _refuse_zoned_date(operand, info, what)
        return Expression(operator, {"date": operand, "timezone": zone}, spec, "fields")

    part.__name__ = part.__qualname__ = name
    return part


@overload
def year(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def year(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def year(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The year of a datetime (``$year``), in UTC or in ``timezone`` (``"Europe/Oslo"``, ``"+02:00"``).

    The other date parts (:func:`month`, :func:`day`, ...) work alike. They take a ``date`` too,
    but without ``timezone``: bsonic stores a date as midnight UTC, whose parts in UTC are the
    date's own, and which a time zone west of UTC would read as the day before.

    Raises:
        TypeError: The value is no date or datetime, or ``timezone`` is given for a ``date``.
    """
    return cast("Expression[Any]", _year(value, timezone=timezone))


@overload
def month(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def month(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def month(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The month of a datetime, 1 to 12 (``$month``), in UTC or in ``timezone``."""
    return cast("Expression[Any]", _month(value, timezone=timezone))


@overload
def day(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def day(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def day(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The day of the month, 1 to 31 (``$dayOfMonth``), in UTC or in ``timezone``."""
    return cast("Expression[Any]", _day(value, timezone=timezone))


@overload
def hour(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def hour(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def hour(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The hour, 0 to 23 (``$hour``), in UTC or in ``timezone``."""
    return cast("Expression[Any]", _hour(value, timezone=timezone))


@overload
def minute(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def minute(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def minute(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The minute, 0 to 59 (``$minute``), in UTC or in ``timezone``."""
    return cast("Expression[Any]", _minute(value, timezone=timezone))


@overload
def second(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def second(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def second(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The second, 0 to 59 (``$second``), in UTC or in ``timezone``."""
    return cast("Expression[Any]", _second(value, timezone=timezone))


@overload
def millisecond(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def millisecond(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def millisecond(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The millisecond, 0 to 999 (``$millisecond``)."""
    return cast("Expression[Any]", _millisecond(value, timezone=timezone))


@overload
def day_of_week(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def day_of_week(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def day_of_week(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The day of the week, 1 (Sunday) to 7 (Saturday), as MongoDB counts them (``$dayOfWeek``)."""
    return cast("Expression[Any]", _day_of_week(value, timezone=timezone))


@overload
def day_of_year(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def day_of_year(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def day_of_year(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The day of the year, 1 to 366 (``$dayOfYear``)."""
    return cast("Expression[Any]", _day_of_year(value, timezone=timezone))


@overload
def week(value: _Of[date], /, *, timezone: str | None = None) -> Expression[int]: ...
@overload
def week(value: _Value[date], /, *, timezone: str | None = None) -> Expression[int | None]: ...
def week(value: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """The week of the year, 0 to 53 (``$week``).

    Weeks start on Sunday, and the days before the year's first Sunday are week 0.
    """
    return cast("Expression[Any]", _week(value, timezone=timezone))


_year = _date_part("$year", "year")
_month = _date_part("$month", "month")
_day = _date_part("$dayOfMonth", "day")
_hour = _date_part("$hour", "hour")
_minute = _date_part("$minute", "minute")
_second = _date_part("$second", "second")
_millisecond = _date_part("$millisecond", "millisecond")
_day_of_week = _date_part("$dayOfWeek", "day_of_week")
_day_of_year = _date_part("$dayOfYear", "day_of_year")
_week = _date_part("$week", "week")


def _amount(value: object, what: str) -> tuple[Any, bool]:
    if isinstance(value, (Path, Expression)):
        info = _info(value)
        assert info is not None
        if info.form not in ("int", "any"):
            raise TypeError(
                f"{what}: amount= takes an int, or a path or an expression of one; {value!r} is {info.form}"
            )
        return value, info.nullable
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what}: amount= takes an int, got {_shown(value)}")
    return _constant(value, "int", what), False


@overload
def date_add(
    value: _Of[datetime], amount: int | _Of[int], unit: DateUnit, /, *, timezone: str | None = None
) -> Expression[datetime]: ...
@overload
def date_add(
    value: _Value[datetime], amount: int | _Value[int], unit: DateUnit, /, *, timezone: str | None = None
) -> Expression[datetime | None]: ...
def date_add(value: Any, amount: Any, unit: Any, /, *, timezone: str | None = None) -> Expression[Any]:
    """``amount`` units after a datetime (``$dateAdd``); a negative amount goes back.

    Months and years keep the day of the month where the result has it, else end on the month's
    last day (January 31 plus a month is February 28 or 29). ``timezone`` decides where days,
    weeks, months and years begin.

    Example::

        Order.due_at.set(expr.date_add(Order.paid_at, 30, "day"))
    """
    what = "expr.date_add()"
    operand, info = _dated(value, what, frozenset({"datetime"}))
    count, nullable = _amount(amount, what)
    fields: dict[str, Any] = {"startDate": operand, "unit": _choice(unit, _UNITS, "unit", what), "amount": count}
    zone = _timezone(timezone, what)
    if zone is not None:
        fields["timezone"] = zone
    return Expression("$dateAdd", fields, _spec("datetime", info.nullable or nullable), "fields")


@overload
def date_diff(
    start: _Of[date],
    end: _Of[date],
    unit: DateUnit,
    /,
    *,
    timezone: str | None = None,
    start_of_week: Weekday | None = None,
) -> Expression[int]: ...
@overload
def date_diff(
    start: _Value[date],
    end: _Value[date],
    unit: DateUnit,
    /,
    *,
    timezone: str | None = None,
    start_of_week: Weekday | None = None,
) -> Expression[int | None]: ...
def date_diff(
    start: Any, end: Any, unit: Any, /, *, timezone: str | None = None, start_of_week: Any = None
) -> Expression[Any]:
    """How many unit boundaries lie between two datetimes (``$dateDiff``), negative when ``end`` comes first.

    It counts boundaries, not whole units: from 23:00 to 01:00 the next day is 1 day. Weeks begin
    on ``start_of_week`` (Sunday by default). ``timezone`` decides where days, weeks, months and
    years begin, and applies to datetimes only: bsonic stores a ``date`` as midnight UTC, which a
    time zone west of UTC would read as the day before.

    Raises:
        TypeError: A value is no date or datetime, or ``timezone`` is given with a ``date``.
        ValueError: An unknown unit, or ``start_of_week`` with a unit other than ``"week"``.
    """
    what = "expr.date_diff()"
    first, info = _dated(start, what)
    last, other = _dated(end, what)
    fields: dict[str, Any] = {"startDate": first, "endDate": last, "unit": _choice(unit, _UNITS, "unit", what)}
    zone = _timezone(timezone, what)
    if zone is not None:
        _refuse_zoned_date(first, info, what)
        _refuse_zoned_date(last, other, what)
        fields["timezone"] = zone
    if start_of_week is not None:
        if unit != "week":
            raise ValueError(f"{what}: start_of_week= applies to unit='week' only")
        fields["startOfWeek"] = _choice(start_of_week, _WEEKDAYS, "start_of_week", what)
    return Expression("$dateDiff", fields, _spec("int", info.nullable or other.nullable), "fields")


@overload
def date_trunc(
    value: _Of[datetime],
    unit: DateUnit,
    /,
    *,
    bin_size: int = 1,
    timezone: str | None = None,
    start_of_week: Weekday | None = None,
) -> Expression[datetime]: ...
@overload
def date_trunc(
    value: _Value[datetime],
    unit: DateUnit,
    /,
    *,
    bin_size: int = 1,
    timezone: str | None = None,
    start_of_week: Weekday | None = None,
) -> Expression[datetime | None]: ...
def date_trunc(
    value: Any, unit: Any, /, *, bin_size: int = 1, timezone: str | None = None, start_of_week: Any = None
) -> Expression[Any]:
    """The start of the unit (or of the bin of ``bin_size`` units) that a datetime falls in (``$dateTrunc``).

    Example::

        expr.date_trunc(Order.paid_at, "week", start_of_week="monday")
    """
    what = "expr.date_trunc()"
    operand, info = _dated(value, what, frozenset({"datetime"}))
    fields: dict[str, Any] = {"date": operand, "unit": _choice(unit, _UNITS, "unit", what)}
    if isinstance(bin_size, bool) or not isinstance(bin_size, int) or bin_size < 1:
        raise ValueError(f"{what}: bin_size= takes a positive int, got {bin_size!r}")
    if bin_size != 1:
        fields["binSize"] = bin_size
    zone = _timezone(timezone, what)
    if zone is not None:
        fields["timezone"] = zone
    if start_of_week is not None:
        if unit != "week":
            raise ValueError(f"{what}: start_of_week= applies to unit='week' only")
        fields["startOfWeek"] = _choice(start_of_week, _WEEKDAYS, "start_of_week", what)
    return Expression("$dateTrunc", fields, _spec("datetime", info.nullable), "fields")


# ---- strings -----------------------------------------------------------------------------------


def _text(value: object, what: str) -> tuple[Path[Any] | Expression[Any], _Info]:
    operand = _operand(value, what)
    info = _info(operand)
    assert info is not None
    _refuse_forms(info, operand, what)
    if info.form not in ("str", "text", "any"):
        raise TypeError(f"{what} takes a path or an expression of a str; {operand!r} is {info.form}")
    return operand, info


def lower(value: _Value[str], /) -> Expression[str]:
    """The string in lowercase (``$toLower``, ASCII letters only); null or missing gives ``""``."""
    operand, _ = _text(value, "expr.lower()")
    return Expression("$toLower", (operand,), _spec("str", False), "one")


def upper(value: _Value[str], /) -> Expression[str]:
    """The string in uppercase (``$toUpper``, ASCII letters only); null or missing gives ``""``."""
    operand, _ = _text(value, "expr.upper()")
    return Expression("$toUpper", (operand,), _spec("str", False), "one")


@overload
def trim(value: _Of[str], /, *, chars: str | None = None) -> Expression[str]: ...
@overload
def trim(value: _Value[str], /, *, chars: str | None = None) -> Expression[str | None]: ...
def trim(value: Any, /, *, chars: str | None = None) -> Expression[Any]:
    """The string without whitespace (or the characters of ``chars``) at either end (``$trim``)."""
    what = "expr.trim()"
    operand, info = _text(value, what)
    fields: dict[str, Any] = {"input": operand}
    if chars is not None:
        if not isinstance(chars, str) or not chars:
            raise TypeError(f"{what}: chars= takes a non-empty str")
        fields["chars"] = _constant(chars, "str", what)
    return Expression("$trim", fields, _spec("str", info.nullable), "fields")


@overload
def concat(*parts: str | _Of[str]) -> Expression[str]: ...
@overload
def concat(*parts: str | _Value[str]) -> Expression[str | None]: ...
def concat(*parts: Any) -> Expression[Any]:
    """The strings one after the other (``$concat``); a null or missing one makes the result null."""
    what = "expr.concat()"
    if not parts:
        raise TypeError(f"{what} takes at least one string")
    built: list[Any] = []
    nullable = False
    for part in parts:
        if isinstance(part, (Path, Expression)):
            _, info = _text(part, what)
            nullable = nullable or info.nullable
            built.append(part)
        elif isinstance(part, str):
            built.append(_constant(part, "str", what))
        else:
            raise TypeError(f"{what} takes strings, and paths and expressions of strings, got {_shown(part)}")
    return Expression("$concat", tuple(built), _spec("str", nullable))


def substr(value: _Value[str], start: int, length: int, /) -> Expression[str]:
    """``length`` characters (code points) from index ``start`` (``$substrCP``); null or missing gives ``""``."""
    what = "expr.substr()"
    operand, _ = _text(value, what)
    for name, number in (("start", start), ("length", length)):
        if isinstance(number, bool) or not isinstance(number, int) or number < 0:
            raise ValueError(f"{what}: {name} takes an int of 0 or more, got {number!r}")
    return Expression(
        "$substrCP", (operand, _constant(start, "int", what), _constant(length, "int", what)), _spec("str", False)
    )


def str_len(value: _Of[str], /) -> Expression[int]:
    """The number of characters (code points) of the string (``$strLenCP``).

    MongoDB refuses a null or missing string: give a nullable one a default first
    (``expr.str_len(User.nickname.if_null(""))``).
    """
    what = "expr.str_len()"
    operand, info = _text(value, what)
    if info.nullable and info.form != "any":
        raise TypeError(f'{what}: {operand!r} may be None, which $strLenCP refuses: use {operand!r}.if_null("")')
    return _StrLen("$strLenCP", (operand,), _spec("int", False), "one")


# ---- numbers -----------------------------------------------------------------------------------


def _number(value: object, what: str) -> tuple[Path[Any] | Expression[Any], _Info]:
    operand = _operand(value, what)
    info = _info(operand)
    assert info is not None
    _refuse_forms(info, operand, what)
    if info.form not in _NUMBERS and info.form != "any":
        raise TypeError(f"{what} takes a path or an expression of a number; {operand!r} is {info.form}")
    return operand, info


def _same(operator: str, name: str, value: object) -> Expression[Any]:
    operand, info = _number(value, f"expr.{name}()")
    return Expression(operator, (operand,), info.spec, "one")


@overload
def abs(value: _Of[int], /) -> Expression[int]: ...
@overload
def abs(value: _Of[float], /) -> Expression[float]: ...
@overload
def abs(value: _Of[Decimal], /) -> Expression[Decimal]: ...
@overload
def abs(value: _Value[int], /) -> Expression[int | None]: ...
@overload
def abs(value: _Value[float], /) -> Expression[float | None]: ...
@overload
def abs(value: _Value[Decimal], /) -> Expression[Decimal | None]: ...
def abs(value: Any, /) -> Expression[Any]:
    """The absolute value of a number (``$abs``)."""
    return _same("$abs", "abs", value)


@overload
def floor(value: _Of[int], /) -> Expression[int]: ...
@overload
def floor(value: _Of[float], /) -> Expression[float]: ...
@overload
def floor(value: _Of[Decimal], /) -> Expression[Decimal]: ...
@overload
def floor(value: _Value[int], /) -> Expression[int | None]: ...
@overload
def floor(value: _Value[float], /) -> Expression[float | None]: ...
@overload
def floor(value: _Value[Decimal], /) -> Expression[Decimal | None]: ...
def floor(value: Any, /) -> Expression[Any]:
    """The largest whole number not above the number (``$floor``), of the number's type."""
    return _same("$floor", "floor", value)


@overload
def ceil(value: _Of[int], /) -> Expression[int]: ...
@overload
def ceil(value: _Of[float], /) -> Expression[float]: ...
@overload
def ceil(value: _Of[Decimal], /) -> Expression[Decimal]: ...
@overload
def ceil(value: _Value[int], /) -> Expression[int | None]: ...
@overload
def ceil(value: _Value[float], /) -> Expression[float | None]: ...
@overload
def ceil(value: _Value[Decimal], /) -> Expression[Decimal | None]: ...
def ceil(value: Any, /) -> Expression[Any]:
    """The smallest whole number not below the number (``$ceil``), of the number's type."""
    return _same("$ceil", "ceil", value)


@overload
def round(value: _Of[int], /, places: int = 0) -> Expression[int]: ...
@overload
def round(value: _Of[float], /, places: int = 0) -> Expression[float]: ...
@overload
def round(value: _Of[Decimal], /, places: int = 0) -> Expression[Decimal]: ...
@overload
def round(value: _Value[int], /, places: int = 0) -> Expression[int | None]: ...
@overload
def round(value: _Value[float], /, places: int = 0) -> Expression[float | None]: ...
@overload
def round(value: _Value[Decimal], /, places: int = 0) -> Expression[Decimal | None]: ...
def round(value: Any, /, places: int = 0) -> Expression[Any]:
    """The number rounded to ``places`` decimal places, halves to even (``$round``).

    Negative places round to tens, hundreds, ...
    """
    what = "expr.round()"
    operand, info = _number(value, what)
    if isinstance(places, bool) or not isinstance(places, int) or not -20 < places < 100:
        raise ValueError(f"{what}: places takes an int from -19 to 99, got {places!r}")
    return Expression("$round", (operand, places), info.spec)


@overload
def mod(dividend: _Of[int], divisor: int | _Of[int], /) -> Expression[int]: ...
@overload
def mod(dividend: _Of[float], divisor: float | _Of[float], /) -> Expression[float]: ...
@overload
def mod(dividend: _Of[Decimal], divisor: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
@overload
def mod(dividend: _Value[int], divisor: int | _Value[int], /) -> Expression[int | None]: ...
@overload
def mod(dividend: _Value[float], divisor: float | _Value[float], /) -> Expression[float | None]: ...
@overload
def mod(
    dividend: _Value[Decimal], divisor: Decimal | int | _Value[Decimal] | _Value[int], /
) -> Expression[Decimal | None]: ...
def mod(dividend: Any, divisor: Any, /) -> Expression[Any]:
    """MongoDB's remainder of a division (``$mod``), which has the sign of the dividend.

    Unlike Python's ``%``: ``-7 mod 3`` is ``-1`` (Python's ``-7 % 3`` is ``2``). A divisor of 0
    fails the whole command on the server (code 16610): a constant 0 is refused here, and a
    divisor that may be 0 belongs in :func:`cond`.
    """
    what = "expr.mod()"
    operand, info = _number(dividend, what)
    if isinstance(divisor, (Path, Expression)):
        _, other = _number(divisor, what)
        argument: Any = divisor
    else:
        form = _form_of_constant(divisor)
        if form not in _NUMBERS:
            raise TypeError(f"{what}: the divisor is a number, got {_shown(divisor)}")
        if divisor == 0:
            raise ValueError(f"{what}: MongoDB refuses a divisor of 0")
        other = _Info(form, False, None)
        argument = _constant(divisor, form, what)
    if info.form == "any" or other.form == "any":
        spec = None
    else:
        spec = _spec(_widest(info.form, other.form), info.nullable or other.nullable)
    return Expression("$mod", (operand, argument), spec)


# ---- arrays ------------------------------------------------------------------------------------


def size(
    value: _Value[MutableSequence[Any] | tuple[Any, ...] | MutableSet[Any] | frozenset[Any]], /
) -> Expression[int]:
    """The number of elements of an array (``$size``); 0 where it is null or missing, which ``$size`` alone refuses."""
    what = "expr.size()"
    operand = _operand(value, what)
    info = _info(operand)
    assert info is not None
    if info.form not in ("list", "tuple", "set", "frozenset", "any"):
        raise TypeError(f"{what} takes a path of a list or a set; {operand!r} is {info.form}")
    counted: Any = operand
    if info.nullable:
        counted = _if_empty(operand, what)
    return _Size("$size", (counted,), _spec("int", False), "one")


def _if_empty(operand: Path[Any] | Expression[Any], what: str) -> Expression[Any]:
    """``{"$ifNull": [operand, []]}``: an empty array where ``operand`` is null or missing."""
    return Expression("$ifNull", (operand, _Literal(_ANY.encode([], what))), None)


class _Size(Expression[int]):
    """``$size``: 0 also where the context may lack the array although its type says it is there.

    ``$size`` fails on a null or missing array; :func:`size` guards one whose type may be ``None``,
    and this one whose element may be ``None`` or of a class without it (inside ``sum_of()``).
    Aggregations refuse one of a field that an earlier stage left out themselves (``_refuse_failing``).
    """

    __slots__ = ()

    @override
    def _build(self, context: _Context, hide: bool) -> Any:
        (operand,) = self._children()
        if isinstance(context, _ElementScope) and context.missing(operand):
            return {"$size": _build(_if_empty(operand, "expr.size()"), context, hide)}
        return super()._build(context, hide)


class _StrLen(Expression[int]):
    """``$strLenCP``, which fails on a null or missing string: refused where an element may lack it (``sum_of()``).

    Aggregations refuse one of a field that an earlier stage left out themselves (``_refuse_failing``).
    """

    __slots__ = ()

    @override
    def _build(self, context: _Context, hide: bool) -> Any:
        (operand,) = self._children()
        if isinstance(context, _ElementScope) and context.missing(operand):
            raise TypeError(
                f"expr.str_len(): {operand!r} may be missing here, which $strLenCP refuses: give it a default with "
                f'{operand!r}.if_null("")'
            )
        return super()._build(context, hide)


# ---- the elements of arrays ---------------------------------------------------------------------


class _Building(_Context):
    """The context that checks an expression's parts as they are built, before it is known where it goes.

    The paths of an array's elements (``Line.qty``, or the element a function of ``sum_of()``
    receives) are read inside ``sum_of()``, which checks them when it is built; anywhere else, the
    context the expression is compiled in refuses them.
    """

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__(None)

    @override
    def operand(self, path: Path[Any], what: str) -> str:
        if path._root in (_RELATIVE, _ELEMENT):
            return "$$this"
        return super().operand(path, what)


class _ElementScope(_Context):
    """The context of the value that ``sum_of()`` computes of each element of an array: ``$$this``.

    Its paths are the element's own: those of the element's document classes (``Line.qty``) or
    of the element a function receives, which ``$map`` reads from ``$$this``. A path of the
    document that holds the array is refused, and so is one through an array inside the element
    (read as the list of its elements' values), by position, or of another array's elements.
    """

    __slots__ = ("array", "python")

    def __init__(self, outer: _Context, array: Path[Any], element: TypeSpec | None) -> None:
        super().__init__(None, documents=_documents_of(element), lenient=outer.lenient)
        self.element = element
        self.array = array
        #: How the elements' paths of a function's element start (``lines[*]``).
        self.python = f"{array._python}[*]"

    @override
    def missing(self, operand: object) -> bool:
        """Whether an operand may be missing in an element although its type says it is not.

        ``$$this.qty`` is missing where the element is ``None`` (a ``list[Line | None]``), a member
        of a union without the field (``Ticket.seats`` of a ``Coupon``), or a dict without the key;
        an expression of it is null there, unless a default of ``if_null()`` covers it.
        """
        if isinstance(operand, Path):
            stored = operand._stored
            return operand._root in (_RELATIVE, _ELEMENT) and bool(stored) and _element_lacks(self.element, stored[0])
        if isinstance(operand, Expression):
            if operand._operator in _NEVER_NULL:
                return False
            children = operand._children()
            return any(self.missing(child) for child in (children[1:] if operand._operator == "$ifNull" else children))
        return False

    @override
    def operand(self, path: Path[Any], what: str) -> str:
        if not self.lenient:
            self._check_element_path(path, what)
        key = ".".join(str(segment) for segment in path._stored)
        return f"$$this.{key}" if key else "$$this"

    def _check_element_path(self, path: Path[Any], what: str) -> None:
        array = self.array
        root = path._root
        if path._positional():
            raise TypeError(f"{what}: {path!r} names elements for updates (each(), where()), not a value")
        if root == _ELEMENT:
            python = path._python
            if path._model is not array._model or not (
                python == self.python or python.startswith((f"{self.python}.", f"{self.python}["))
            ):
                raise TypeError(
                    f"{what}: {path!r} is an element of another array: the value of each element of {array!r} reads "
                    "that element's fields"
                )
            spec = self.element
            start = 0
        elif root == _RELATIVE:
            owner = path._model
            assert owner is not None
            classes = self.documents or ()
            if not any(issubclass(owner, cls) or issubclass(cls, owner) for cls in classes):
                names = " | ".join(cls.__name__ for cls in classes) or _element_name(self.element)
                raise TypeError(f"{what}: {path!r} is not a field of the elements of {array!r} ({names})")
            _refuse_subclass_fields(path, classes, owner, array, what)
            _refuse_other_members(path, classes, owner, what)
            spec = _type_at(path, path._stored[:1])
            start = 1
        else:
            raise TypeError(
                f"{what}: {path!r} is not a field of the elements of {array!r}: the value of each element reads only "
                f"the element's fields; compute with other fields outside it (expr.sum_of(...) * {path!r})"
            )
        stored = path._stored
        for depth in range(start, len(stored)):
            base = _unwrap(spec)
            if base is None:
                return
            segment = stored[depth]
            if base.form in _ARRAYS:
                raise TypeError(
                    f"{what}: {path!r} goes through an array of the element, which expressions read as the list of its "
                    "elements' values: sum it with expr.sum_of() of that array"
                )
            if base.form == "dict":
                spec = base.element
                continue
            following = None
            for cls in _documents_of(base):
                found = schema_of(cls).by_stored.get(segment) if isinstance(segment, str) else None
                if found is not None:
                    following = found.type
                    break
            spec = following


#: Operators whose value is never null, whatever their operands: "" for a null or missing string, 0 for an
#: array's sum (``expr.sum_of()``).
_NEVER_NULL: Final = frozenset({"$toUpper", "$toLower", "$substrCP", "$sum"})


def _element_lacks(element: TypeSpec | None, segment: object) -> bool:
    """Whether an element of type ``element`` may have no value at its field ``segment``.

    It does where the element may be ``None``, is a dict or of any type, or is of a class (or a
    member of a union) that does not declare the field.
    """
    base = _unwrap(element)
    if element is None or base is None or element is not base or element.nullable:
        return True
    if base.form in ("union", "tagged"):
        return _some_member_lacks(base, segment)
    classes = _documents_of(base)
    if not classes or not isinstance(segment, str):
        return True
    return any(schema_of(cls).by_stored.get(segment) is None for cls in classes)


def _element_name(spec: TypeSpec | None) -> str:
    base = _unwrap(spec)
    return base.name if base is not None else "values of any type"


def _refuse_subclass_fields(
    path: Path[Any], classes: tuple[type, ...], owner: type, array: Path[Any], what: str
) -> None:
    """Refuses a field that a subclass of the elements' class declares and the class does not.

    The elements read as the class: one of another subclass may store a field of that name with
    another type, which ``$$this.lives`` reads all the same (and arithmetic fails the command on).
    """
    segment = path._stored[0]
    if not isinstance(segment, str):
        return
    for cls in classes:
        if cls is not owner and issubclass(owner, cls) and schema_of(cls).by_stored.get(segment) is None:
            raise TypeError(
                f"{what}: {path!r} is a field of {owner.__name__}, not of {cls.__name__}, which the elements of "
                f"{array!r} are, and an element of another subclass may store {segment!r} with another type: declare "
                f"the field on {cls.__name__}, or make the elements a union of the classes they are "
                f"({owner.__name__} | ...)"
            )


def _refuse_other_members(path: Path[Any], classes: tuple[type, ...], owner: type, what: str) -> None:
    """Refuses a field of one member of a union that another member stores under its name with another type.

    ``$$this.amount`` reads the field of every element, whichever member it is.
    """
    if len(classes) < 2:
        return
    segment = path._stored[0]
    if not isinstance(segment, str):
        return
    mine = schema_of(owner).by_stored.get(segment)
    if mine is None:
        return
    for cls in classes:
        if issubclass(cls, owner) or issubclass(owner, cls):
            continue
        other = schema_of(cls).by_stored.get(segment)
        if other is not None and other.type.name != mine.type.name:
            raise TypeError(
                f"{what}: {path!r} is {mine.type.name} in {owner.__name__} and {other.type.name} in {cls.__name__}, "
                f"and the value reads it from every element, whichever class it is: give the field one type"
            )


class _Mapped(Expression[Any]):
    """``{"$map": {"input": array, "in": value}}``: the value of each element of an array (inside ``sum_of()``).

    Its only child is the array: the value's paths are the element's, which only its own scope
    reads (the walkers of aggregations look at the paths of the documents).
    """

    __slots__ = ("_array", "_element", "_value")

    _array: Path[Any]
    _value: Path[Any] | Expression[Any]
    _element: TypeSpec | None

    def __init__(self, array: Path[Any], value: Path[Any] | Expression[Any], element: TypeSpec | None) -> None:
        super().__init__("$map", (array,), None, "one")
        self._array = array
        self._value = value
        self._element = element

    @override
    def _secret(self) -> bool:
        return _hides(self._array)  # the value reads only the elements, which the array holds

    @override
    def _build(self, context: _Context, hide: bool) -> Any:
        array = self._array
        scope = _ElementScope(context, array, self._element)
        return {"$map": {"input": context.elements(array, "an expression"), "in": _build(self._value, scope, hide)}}


@overload
def sum_of(array: _Elements[int] | _Elements[int | None], /) -> Expression[int]: ...
@overload
def sum_of(array: _Elements[float] | _Elements[float | None], /) -> Expression[float]: ...
@overload
def sum_of(array: _Elements[Decimal] | _Elements[Decimal | None], /) -> Expression[Decimal]: ...
@overload
def sum_of[E](array: _Elements[E], value: Callable[[Path[E]], _Value[Any]], /) -> Expression[Any]: ...
@overload
def sum_of(array: _Elements[Any], value: _Value[int], /) -> Expression[int]: ...
@overload
def sum_of(array: _Elements[Any], value: _Value[float], /) -> Expression[float]: ...
@overload
def sum_of(array: _Elements[Any], value: _Value[Decimal], /) -> Expression[Decimal]: ...
def sum_of(array: Any, value: Any = None, /) -> Expression[Any]:
    """The sum of the numbers of an array, or of a value computed from each of its elements (``$sum`` of ``$map``).

    The value reads the element's fields: the paths of the element's document class
    (``Line.qty``), or those of the element that a function receives (``lambda line: ...``),
    which ``$map`` reads from ``$$this``. Type checkers cannot see the fields of a function's
    element, so its sum is ``Expression[Any]`` to them; bsonic checks the values' type when the
    sum is built, and ``set()`` and comparisons when they are. Elements whose value is null or
    missing count nothing, as with ``$sum`` (and SQL's ``SUM``), and an array that is null,
    missing or empty sums to 0, so the sum is never ``None``. A field of an element that is
    ``None``, or of a member of a union that does not declare it, is missing, as at the top level:
    ``<`` and ``<=`` hold for no missing value, ``size()`` counts 0 of a missing array, and
    ``str_len()`` asks for a default.

    Example::

        expr.sum_of(Order.lines, Line.qty * Line.unit_price) + Order.fee  # Expression[float]
        expr.sum_of(Order.lines, lambda line: line.qty)  # the element a function receives: Expression[Any]
        expr.sum_of(Order.scores)  # a list of numbers

    Raises:
        TypeError: The array is no path of a list or a set, the values are not numbers, or the
            value reads what is not the element's (a field of the document that holds the
            array, an array inside the element, another array's elements, a field that only a
            subclass of the elements' class declares), or ``str_len()`` of a field an element
            may lack.
    """
    what = "expr.sum_of()"
    if not isinstance(array, Path):
        raise TypeError(f"{what} takes the path of a list or a set (Order.lines), got {_shown(array)}")
    spec = _unwrap(array._type())
    if spec is None or spec.form not in _ARRAYS:
        shown = "of any type" if spec is None or spec.form == "any" else spec.name
        raise TypeError(f"{what} takes the path of a list or a set (Order.lines); {array!r} is {shown}")
    element = spec.element
    if array._positional():
        raise TypeError(f"{what}: {array!r} names elements for updates (each(), where()), not a value")
    # A path through another array is checked where the expression is compiled, as other paths
    # are: an aggregation reads it as one array after unwind() of the outer one.
    if value is None:
        info = _info_of_spec(element)
        summed: Path[Any] | Expression[Any] = array
        shown = f"the elements of {array!r} are"
    else:
        if callable(value) and not isinstance(value, (Path, Expression)):
            value = value(array._element())
        operand = _operand(value, what)
        info = _info(operand)
        assert info is not None
        try:  # refuse what the value cannot read now
            _build(operand, _ElementScope(_Context(None), array, element), False)
        except TypeError as error:
            raise TypeError(f"{what}: {str(error).removeprefix('an expression: ')}") from None
        summed = _Mapped(array, operand, element)
        shown = f"{operand!r} is" if info.form not in _NUMBERS else ""
    if info.form not in _NUMBERS:
        _refuse_forms(info, summed, what)
        raise TypeError(f"{what} sums numbers (int, float, Decimal); {shown} {info.form}")
    return Expression("$sum", (summed,), _spec(info.form, False), "one")
