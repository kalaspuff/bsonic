"""A prototype of typed aggregation expressions, for docs/design/expressions.md (no runtime, types only).

It checks with pyright, mypy and pyrefly (``scripts/check_typing.py``) that the proposed API types as
the design says: arithmetic of numeric paths stays numeric, ``str + int`` is refused, a nullable
operand makes a nullable result until ``if_null()``, comparing two fields gives a ``Condition``, and
``set()`` takes an expression of the field's type. The real classes replace it once they exist.
"""

# mypy: disable-error-code="overload-overlap, override"
# pyright: reportIncompatibleMethodOverride=false
# overload-overlap: mypy does not promote int to float inside a generic, so Expression[int] and
# Expression[float | None] look incompatible to it where pyright and pyrefly see one inside the other.
# override: __eq__ and __ne__ build conditions (the real classes mark those lines as Path does).

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol, assert_type, overload


class Condition:
    """Stands for ``bsonic.Condition``."""


class UpdateAction:
    """Stands for ``bsonic.UpdateAction``."""


class _Of[V](Protocol):
    """An operand whose values are ``V``, never ``None``."""

    @property
    def _bsonic_value_(self) -> V: ...


class _Value[V](Protocol):
    """An operand whose values are ``V`` or ``None``."""

    @property
    def _bsonic_value_(self) -> V | None: ...


class _Operand[T]:
    """What paths and expressions share: the operators that build expressions."""

    if TYPE_CHECKING:

        @property
        def _bsonic_value_(self) -> T:
            raise NotImplementedError

    @overload
    def __add__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __add__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __add__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __add__(self: _Of[datetime], other: timedelta | _Of[timedelta], /) -> Expression[datetime]: ...
    @overload
    def __add__(self: _Of[timedelta], other: timedelta | _Of[timedelta], /) -> Expression[timedelta]: ...
    @overload
    def __add__(self: _Of[str], other: str | _Of[str], /) -> Expression[str]: ...
    @overload
    def __add__(self: _Value[int], other: int | _Value[int], /) -> Expression[int | None]: ...
    @overload
    def __add__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    @overload
    def __add__(self: _Value[datetime], other: timedelta | _Value[timedelta], /) -> Expression[datetime | None]: ...
    @overload
    def __add__(self: _Value[str], other: str | _Value[str], /) -> Expression[str | None]: ...
    def __add__(self, other: object, /) -> Expression[Any]:
        raise NotImplementedError

    @overload
    def __radd__(self: _Of[int], other: int, /) -> Expression[int]: ...
    @overload
    def __radd__(self: _Of[float], other: float, /) -> Expression[float]: ...
    @overload
    def __radd__(self: _Value[float], other: float, /) -> Expression[float | None]: ...
    def __radd__(self, other: object, /) -> Expression[Any]:
        raise NotImplementedError

    @overload
    def __sub__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __sub__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __sub__(self: _Of[datetime], other: _Of[datetime], /) -> Expression[timedelta]: ...
    @overload
    def __sub__(self: _Of[datetime], other: timedelta | _Of[timedelta], /) -> Expression[datetime]: ...
    @overload
    def __sub__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    @overload
    def __sub__(self: _Value[datetime], other: _Value[datetime], /) -> Expression[timedelta | None]: ...
    def __sub__(self, other: object, /) -> Expression[Any]:
        raise NotImplementedError

    @overload
    def __mul__(self: _Of[int], other: int | _Of[int], /) -> Expression[int]: ...
    @overload
    def __mul__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __mul__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __mul__(self: _Value[int], other: int | _Value[int], /) -> Expression[int | None]: ...
    @overload
    def __mul__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    def __mul__(self, other: object, /) -> Expression[Any]:
        raise NotImplementedError

    @overload
    def __truediv__(self: _Of[Decimal], other: Decimal | int | _Of[Decimal] | _Of[int], /) -> Expression[Decimal]: ...
    @overload
    def __truediv__(self: _Of[float], other: float | _Of[float], /) -> Expression[float]: ...
    @overload
    def __truediv__(self: _Value[float], other: float | _Value[float], /) -> Expression[float | None]: ...
    def __truediv__(self, other: object, /) -> Expression[Any]:
        raise NotImplementedError

    def if_null[V](self: _Value[V], default: V | _Of[V], /) -> Expression[V]:
        """``{$ifNull: [self, default]}``: the default where the value is null or missing."""
        raise NotImplementedError


class Expression[T](_Operand[T]):
    """An aggregation expression whose values are ``T``."""

    @overload
    def __eq__(self: _Value[float], other: float | _Value[float] | None, /) -> Condition: ...  # pyrefly: ignore[bad-override]
    @overload
    def __eq__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[str], other: str | _Value[str] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[datetime], other: datetime | _Value[datetime] | None, /) -> Condition: ...
    @overload
    def __eq__(self: _Value[timedelta], other: timedelta | _Value[timedelta] | None, /) -> Condition: ...
    @overload
    def __eq__[V](self: _Value[V], other: V | _Value[V] | None, /) -> Condition: ...
    def __eq__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __ne__(self: _Value[float], other: float | _Value[float] | None, /) -> Condition: ...  # pyrefly: ignore[bad-override]
    @overload
    def __ne__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[str], other: str | _Value[str] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[datetime], other: datetime | _Value[datetime] | None, /) -> Condition: ...
    @overload
    def __ne__(self: _Value[timedelta], other: timedelta | _Value[timedelta] | None, /) -> Condition: ...
    @overload
    def __ne__[V](self: _Value[V], other: V | _Value[V] | None, /) -> Condition: ...
    def __ne__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __lt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __lt__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __lt__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __lt__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __le__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __le__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __le__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __le__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __le__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __le__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __le__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __gt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __gt__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __gt__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __gt__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __ge__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[Decimal], other: Decimal | int | _Value[Decimal] | _Value[int], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[str], other: str | _Value[str], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[datetime], other: datetime | _Value[datetime], /) -> Condition: ...
    @overload
    def __ge__(self: _Value[timedelta], other: timedelta | _Value[timedelta], /) -> Condition: ...
    @overload
    def __ge__[V](self: _Value[V], other: V | _Value[V], /) -> Condition: ...
    def __ge__(self, other: object, /) -> Condition:
        raise NotImplementedError


class Path[T](_Operand[T]):
    """A path of a field whose values are ``T``."""

    @overload
    def __gt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __gt__(self, other: T | _Value[T], /) -> Condition: ...
    def __gt__(self, other: object, /) -> Condition:
        raise NotImplementedError

    @overload
    def __lt__(self: _Value[float], other: float | _Value[float], /) -> Condition: ...
    @overload
    def __lt__(self, other: T | _Value[T], /) -> Condition: ...
    def __lt__(self, other: object, /) -> Condition:
        raise NotImplementedError

    def __eq__(self, other: T | _Value[T] | None, /) -> Condition:  # pyrefly: ignore[bad-override]
        raise NotImplementedError

    @overload
    def set(self: Path[Decimal], value: Decimal | int | _Of[Decimal] | _Of[int], /) -> UpdateAction: ...
    @overload
    def set(self, value: T | _Of[T], /) -> UpdateAction: ...
    def set(self, value: object, /) -> UpdateAction:
        raise NotImplementedError


def cond[V](condition: Condition, /, then: V | _Of[V], otherwise: V | _Of[V]) -> Expression[V]:
    """``{$cond: [condition, then, otherwise]}``."""
    raise NotImplementedError


@overload
def year(value: _Of[datetime], /) -> Expression[int]: ...
@overload
def year(value: _Value[datetime], /) -> Expression[int | None]: ...
def year(value: object, /) -> Expression[Any]:
    raise NotImplementedError


@overload
def lower(value: _Of[str], /) -> Expression[str]: ...
@overload
def lower(value: _Value[str], /) -> Expression[str | None]: ...
def lower(value: object, /) -> Expression[Any]:
    raise NotImplementedError


def date_diff(
    start: _Value[datetime], end: _Value[datetime], /, unit: Literal["day", "hour", "minute", "second"]
) -> Expression[int]:
    raise NotImplementedError


class Order:
    """Stands for a model: its class attributes are paths."""

    price: Path[float]
    qty: Path[int]
    total: Path[float]
    count: Path[int]
    discount: Path[float | None]
    balance: Path[Decimal]
    name: Path[str]
    note: Path[str | None]
    paid_at: Path[datetime]
    shipped_at: Path[datetime | None]
    window: Path[timedelta]


def arithmetic() -> None:
    assert_type(Order.price * Order.qty, Expression[float])
    assert_type(Order.qty * Order.qty, Expression[int])
    assert_type(Order.qty * 2, Expression[int])
    assert_type(Order.qty * 1.5, Expression[float])
    assert_type(Order.qty + Order.price, Expression[float])
    assert_type(2 + Order.qty, Expression[int])
    assert_type(Order.balance * 2, Expression[Decimal])
    assert_type(Order.balance + Order.qty, Expression[Decimal])
    assert_type(Order.price / Order.qty, Expression[float])
    assert_type(Order.price * Order.qty - Order.discount, Expression[float | None])
    assert_type(Order.price - Order.discount.if_null(0), Expression[float])
    assert_type(Order.name + "!", Expression[str])
    assert_type(Order.note + "!", Expression[str | None])
    assert_type(Order.paid_at + timedelta(days=1), Expression[datetime])
    assert_type(Order.paid_at + Order.window, Expression[datetime])
    assert_type(Order.paid_at - Order.paid_at, Expression[timedelta])
    assert_type(Order.shipped_at - Order.paid_at, Expression[timedelta | None])
    _ = Order.name + 1  # type: ignore[operator]
    _ = Order.qty + "1"  # type: ignore[operator]
    _ = Order.name * 2  # type: ignore[operator]
    _ = Order.paid_at * 2  # type: ignore[operator]


def conditions() -> None:
    assert_type(Order.shipped_at > Order.paid_at, Condition)
    assert_type(Order.paid_at < Order.shipped_at, Condition)
    assert_type(Order.price > Order.qty, Condition)
    assert_type(Order.qty < Order.price, Condition)
    assert_type(Order.price * Order.qty > 100, Condition)
    assert_type(Order.total == Order.price * Order.qty, Condition)
    assert_type(Order.shipped_at - Order.paid_at > timedelta(days=2), Condition)
    assert_type(lower(Order.name) == "ada", Condition)
    assert_type(year(Order.paid_at) == 2026, Condition)
    _ = Order.name > Order.qty  # type: ignore[operator]
    _ = Order.paid_at > Order.qty  # type: ignore[operator]


def updates() -> None:
    assert_type(Order.total.set(Order.price * Order.qty), UpdateAction)
    assert_type(Order.total.set(Order.qty * 2), UpdateAction)
    assert_type(Order.count.set(Order.qty + 1), UpdateAction)
    assert_type(Order.balance.set(Order.balance * 2), UpdateAction)
    assert_type(Order.total.set(Order.price - Order.discount.if_null(0)), UpdateAction)
    assert_type(Order.discount.set(Order.price - Order.discount), UpdateAction)
    assert_type(Order.name.set(lower(Order.name)), UpdateAction)
    assert_type(Order.total.set(cond(Order.qty > 10, then=Order.price * 0.9, otherwise=Order.price)), UpdateAction)
    Order.count.set(Order.price * 2)  # type: ignore[arg-type]
    Order.total.set(Order.price - Order.discount)  # type: ignore[arg-type]
    Order.name.set(Order.qty)  # type: ignore[arg-type]
    Order.paid_at.set(Order.shipped_at)  # type: ignore[arg-type]


def functions() -> None:
    assert_type(year(Order.paid_at), Expression[int])
    assert_type(year(Order.shipped_at), Expression[int | None])
    assert_type(lower(Order.note), Expression[str | None])
    assert_type(date_diff(Order.paid_at, Order.shipped_at, unit="day"), Expression[int])
    assert_type(cond(Order.qty > 10, then="bulk", otherwise="single"), Expression[str])
    year(Order.name)  # type: ignore[arg-type]
    lower(Order.qty)  # type: ignore[arg-type]
