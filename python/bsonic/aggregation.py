"""Aggregations of a model's documents, built with typed paths (docs/design/api.md section 9).

``client.model(User).aggregate()``, or ``User.aggregate(client)``, returns an :class:`Aggregation`:
an immutable builder of a pipeline whose stages take the paths, conditions and sort keys that
queries take. Its results are dicts, or instances of a result model (:meth:`Aggregation.into`)
that the model's Rust plan decodes from the server's batches::

    class CityStats(bsonic.Document):
        city: Attr[str | None] = field(stored_name="_id")
        users: Attr[int]
        average_age: Attr[float | None]


    top = await (
        User.aggregate(client)
        .match(User.active == True)
        .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
        .into(CityStats)
        .sort(CityStats.users.desc())
        .limit(10)
        .all()
    )  # list[CityStats]

Values stay values: conditions compile as queries' do, and every constant the builder puts in an
expression (a :meth:`~Aggregation.project` value, a :meth:`~Aggregation.let` variable) is a
``$literal``. :func:`~bsonic.raw_pipeline` stages are MongoDB's own language, sent as given.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, LiteralString, Self, cast, overload, override

from bsonic import _core
from bsonic._joins import found_by_entities, found_kept
from bsonic._schema import Invalid, check_key, field_errors, is_pydantic, mask_keys, plan_of, raise_invalid, schema_of
from bsonic._utils import count as _count
from bsonic._utils import seconds, slot_copier, with_article
from bsonic.concerns import read_concern_argument, read_preference_argument
from bsonic.errors import DocumentDecodeError, DocumentNotFoundError, InvalidResponseError
from bsonic.events import EventKind
from bsonic.expr import _NEVER_NULL, Expression, _check_holds, _info, _info_of_spec, _refuse_forms, _Test
from bsonic.expressions import (
    _ABSOLUTE,
    _ANY,
    _ELEMENT,
    _FREE,
    _RELATIVE,
    Condition,
    Path,
    RawPipeline,
    SortKey,
    TextScore,
    _compile,
    _condition,
    _Context,
    _plain,
    _type_at,
    _unwrap,
    _Value,
    and_,
    check_redeclared,
    searches,
    sort_meta,
    sort_meta_expression,
    sorted_meta,
    sorts_meta,
)
from bsonic.indexes import (
    SIMPLE_COLLATION,
    VIEW_COLLATION,
    VIEW_TEXT_SEARCH,
    Index,
    declared_index,
    undeclared_hint,
    view_refusal,
)
from bsonic.query import DecodeErrorPolicy, _check_policy, _ReadAhead

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from datetime import timedelta
    from decimal import Decimal
    from types import TracebackType

    from bsonic._core import RawBatch, Ref
    from bsonic._schema import FieldSpec, Schema, TypeSpec
    from bsonic.concerns import ReadConcern, ReadPreference, ReadPreferenceMode
    from bsonic.cursor import RawBatchCursor
    from bsonic.models import _Persistence
    from bsonic.repository import Repository

    #: A path of references, which :meth:`Aggregation.lookup` joins to the documents they refer to.
    type _RefPath = (
        Path[Ref[Any]]
        | Path[Ref[Any] | None]
        | Path[list[Ref[Any]]]
        | Path[list[Ref[Any]] | None]
        | Path[tuple[Ref[Any], ...]]
        | Path[tuple[Ref[Any], ...] | None]
        | Path[set[Ref[Any]]]
        | Path[set[Ref[Any]] | None]
        | Path[frozenset[Ref[Any]]]
        | Path[frozenset[Ref[Any]] | None]
    )

__all__ = [
    "Accumulator",
    "Aggregation",
    "AggregationCursor",
    "add_to_set",
    "avg",
    "count",
    "first",
    "last",
    "max",
    "min",
    "push",
    "sum",
]

#: Forms of a field's type (``TypeSpec.form``, unwrapped) that no check of what fills it can judge.
_UNJUDGED: Final = frozenset({"any", "union", "tagged", "codec", "python"})
_ARRAY_FORMS: Final = frozenset({"list", "tuple", "set", "frozenset"})
_DOCUMENT_FORMS: Final = frozenset({"document", "dict"})
_NUMBER_FORMS: Final = frozenset({"int", "float", "decimal"})
#: While ``ensure_indexes()`` builds a view's pipeline: the subclasses of polymorphic models that
#: its ``lookup()`` stages scope to their entities (``None`` otherwise), which it checks (issue #388).
BUILDING_VIEW: Final[ContextVar[list[type] | None]] = ContextVar("bsonic_building_view", default=None)

#: Stages that MongoDB takes only as the first of a pipeline (of a collection's aggregate).
_FIRST_STAGES: Final = frozenset(
    {
        "$collStats",
        "$geoNear",
        "$indexStats",
        "$listSearchIndexes",
        "$planCacheStats",
        "$rankFusion",
        "$scoreFusion",
        "$search",
        "$searchMeta",
        "$vectorSearch",
    }
)


# ---- accumulators ------------------------------------------------------------------------------


class Accumulator[T]:
    """An output field of :meth:`Aggregation.group`: what MongoDB accumulates over a group's documents.

    Build them with :func:`count`, :func:`sum`, :func:`avg`, :func:`min`, :func:`max`,
    :func:`first`, :func:`last`, :func:`push` and :func:`add_to_set`. ``T`` is the type of the
    value it produces, which :meth:`Aggregation.into` checks the result model's field against.
    """

    __slots__ = ("_holds", "_operand", "_operator")

    def __init__(
        self, operator: str, operand: Path[Any] | Expression[Any] | type | None, holds: frozenset[str] | None
    ) -> None:
        self._operator = operator
        self._operand = operand
        # The forms of the fields that can hold the value (None: not judged).
        self._holds = holds

    def _compile(self, context: _Shape, what: str) -> dict[str, Any]:
        operand = self._operand
        if operand is None:  # count()
            return {"$sum": 1}
        if isinstance(operand, Path):
            return {self._operator: _expression_path(operand, context, what)}
        if isinstance(operand, Expression):
            return {self._operator: _expression(operand, context, what)}
        return {self._operator: _document_operand(operand, context, what)}

    @override
    def __repr__(self) -> str:
        operand = self._operand
        if operand is None:
            return "bsonic.count()"
        name = _NAMES[self._operator]
        shown = operand.__name__ if isinstance(operand, type) else repr(operand)
        return f"bsonic.{name}({shown})"


_NAMES: Final = {
    "$sum": "sum",
    "$avg": "avg",
    "$min": "min",
    "$max": "max",
    "$first": "first",
    "$last": "last",
    "$push": "push",
    "$addToSet": "add_to_set",
}


def _operand_path(value: object, what: str) -> Path[Any] | Expression[Any]:
    if not isinstance(value, (Path, Expression)):
        raise TypeError(
            f'bsonic.{what}() takes a path (User.age, or bsonic.F("name")) or an expression (Order.price * Order.qty), '
            f"got {type(value).__name__}"
        )
    return value


def _number_form(path: Path[Any] | Expression[Any], what: str) -> str | None:
    """The number form of a path's or an expression's values (``"int"``, ``"float"``, ...; ``None``: untyped).

    Raises:
        TypeError: The values are not numbers (``$sum`` and ``$avg`` would skip them all).
    """
    spec = _unwrap(path._type() if isinstance(path, Path) else path._type)
    if spec is None or spec.form == "any":
        return None
    if spec.form in _NUMBER_FORMS or (spec.form == "timedelta" and what == "sum"):
        return spec.form
    allowed = "numbers or durations" if what == "sum" else "numbers"
    raise TypeError(f"bsonic.{what}() takes a path or an expression of {allowed}; {path!r} is {spec.name}")


def count() -> Accumulator[int]:
    """The number of documents in the group (``{"$sum": 1}``)."""
    return Accumulator("$sum", None, _NUMBER_FORMS)


@overload
def sum(path: _Value[int], /) -> Accumulator[int]: ...
@overload
def sum(path: _Value[float], /) -> Accumulator[float]: ...
@overload
def sum(path: _Value[Decimal], /) -> Accumulator[Decimal]: ...
@overload
def sum(path: _Value[timedelta], /) -> Accumulator[timedelta]: ...
def sum(path: Any, /) -> Accumulator[Any]:
    """The sum of the numbers of a path or an expression in the group (``$sum``): missing and null values add nothing.

    The sum of ints is an int (a double once it outgrows 64 bits), of floats a float (``0`` when
    no document has a number), of ``Decimal`` values a ``Decimal``, and of durations a duration.

    Raises:
        TypeError: The path or expression is not one of numbers or durations.
    """
    checked = _operand_path(path, "sum")
    form = _number_form(checked, "sum")
    holds = {
        None: None,
        "int": _NUMBER_FORMS,
        "float": frozenset({"float"}),
        "decimal": frozenset({"decimal"}),
        "timedelta": frozenset({"timedelta", *_NUMBER_FORMS}),
    }[form]
    return Accumulator("$sum", checked, holds)


@overload
def avg(path: _Value[Decimal], /) -> Accumulator[Decimal | None]: ...
@overload
def avg(path: _Value[float], /) -> Accumulator[float | None]: ...
def avg(path: Any, /) -> Accumulator[Any]:
    """The average of the numbers of a path or an expression in the group (``$avg``), ``None`` when it has none.

    The average of ints or floats is a float, of ``Decimal`` values a ``Decimal``.

    Raises:
        TypeError: The path or expression is not one of numbers.
    """
    checked = _operand_path(path, "avg")
    form = _number_form(checked, "avg")
    holds = None if form is None else frozenset({"decimal"}) if form == "decimal" else frozenset({"float"})
    return Accumulator("$avg", checked, holds)


def min[V](path: Path[V] | Expression[V], /) -> Accumulator[V | None]:
    """The smallest value of a path or an expression in the group (``$min``, in MongoDB's order); ``None`` for none."""
    return Accumulator("$min", _operand_path(path, "min"), None)


def max[V](path: Path[V] | Expression[V], /) -> Accumulator[V | None]:
    """The largest value of a path or an expression in the group (``$max``, in MongoDB's order); ``None`` for none."""
    return Accumulator("$max", _operand_path(path, "max"), None)


def _value_or_document(value: object, what: str) -> Path[Any] | Expression[Any] | type:
    if isinstance(value, type):
        return value
    return _operand_path(value, what)


@overload
def first[V](path: Path[V] | Expression[V], /) -> Accumulator[V | None]: ...
@overload
def first[D](document: type[D], /) -> Accumulator[D]: ...
def first(value: Any, /) -> Accumulator[Any]:
    """The value of a path or an expression in the group's first document (``$first``), or the whole document.

    ``first(Order)`` is the whole first document.

    The order is the documents' as they reach the group: :meth:`Aggregation.sort` them first.
    A document without the path gives ``None``.
    """
    operand = _value_or_document(value, "first")
    return Accumulator("$first", operand, _DOCUMENT_FORMS if isinstance(operand, type) else None)


@overload
def last[V](path: Path[V] | Expression[V], /) -> Accumulator[V | None]: ...
@overload
def last[D](document: type[D], /) -> Accumulator[D]: ...
def last(value: Any, /) -> Accumulator[Any]:
    """The value of a path or an expression in the group's last document (``$last``), or the whole document.

    ``last(Order)`` is the whole last document.

    The order is the documents' as they reach the group: :meth:`Aggregation.sort` them first.
    """
    operand = _value_or_document(value, "last")
    return Accumulator("$last", operand, _DOCUMENT_FORMS if isinstance(operand, type) else None)


@overload
def push[V](path: Path[V] | Expression[V], /) -> Accumulator[list[V]]: ...
@overload
def push[D](document: type[D], /) -> Accumulator[list[D]]: ...
def push(value: Any, /) -> Accumulator[Any]:
    """The path's values in the group, in the documents' order (``$push``), or the whole documents: ``push(Order)``.

    Documents without the path add nothing, and a ``None`` it holds adds ``None`` (a field that may be ``None`` may
    hold null, even with ``store_none=False``, which leaves out only the ``None`` values it writes); an expression adds
    its value, ``None`` too. MongoDB keeps the list within 100 MB of memory.
    """
    return Accumulator("$push", _value_or_document(value, "push"), _ARRAY_FORMS)


def add_to_set[V](path: Path[V] | Expression[V], /) -> Accumulator[list[V]]:
    """The distinct values of a path or an expression in the group, in no particular order (``$addToSet``)."""
    return Accumulator("$addToSet", _operand_path(path, "add_to_set"), _ARRAY_FORMS)


# ---- where paths may be used ---------------------------------------------------------------------


class _Shape(_Context):
    """The context of a stage: the class whose paths name the fields of the documents there.

    At the start, the aggregation's model; after :meth:`Aggregation.into` or
    :meth:`~Aggregation.project`, the result model (an embedded document class's own paths are
    the documents' top-level fields there); after a group, none, so that only ``F()`` paths name
    its fields. The paths of a model that :meth:`~Aggregation.lookup` added name the fields of
    the documents it added (``Order.total`` is ``orders.total`` after a lookup into ``orders``).

    Attributes:
        joined: The models that lookups added, and the fields they added them in (``None``: in
            several, so that their paths are ambiguous).
        unwound: The keys of the arrays that :meth:`~Aggregation.unwind` made one element each.
        preserved: Those of them it kept documents without elements of (``preserve_empty=True``).
    """

    __slots__ = ("joined", "preserved", "unwound")

    def __init__(
        self,
        model: type | None,
        joined: tuple[tuple[type, str | None], ...] = (),
        unwound: frozenset[str] = frozenset(),
        preserved: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(model)
        self.joined = joined
        self.unwound = unwound
        self.preserved = preserved

    def _matches(self, owner: type) -> bool:
        shape = self.model
        return shape is not None and (issubclass(owner, shape) or issubclass(shape, owner))

    def _joined(self, owner: type) -> tuple[type, str | None] | None:
        for model, field in reversed(self.joined):
            if issubclass(owner, model) or issubclass(model, owner):
                return model, field
        return None

    @override
    def key(self, path: Path[Any]) -> str:
        owner = path._model
        if self.documents is None and path._root == _ABSOLUTE and owner is not None and not self._matches(owner):
            joined = self._joined(owner)
            if joined is not None:
                model, field = joined
                if field is None:
                    raise TypeError(
                        f"{path!r}: {model.__name__} documents were looked up into several fields; name the field "
                        'with bsonic.F("field.name")'
                    )
                return f"{field}.{_Shape(model).key(path)}"
        return super().key(path)

    @override
    def _check(self, path: Path[Any]) -> None:
        root = path._root
        if self.documents is not None or root in (_FREE, _ELEMENT) or path._positional():
            super()._check(path)
            return
        owner = path._model
        assert owner is not None
        shape = self.model
        if shape is None:
            raise TypeError(
                f"{path!r}: after group(), the documents are the groups, not {owner.__name__} documents: declare them "
                'with into(Model) and use its paths (into(CityStats).sort(CityStats.users)), or bsonic.F("name")'
            )
        if self._matches(owner):
            if owner is not shape and issubclass(shape, owner):
                check_redeclared(path, shape)
            return
        if root == _RELATIVE:
            super()._check(path)  # an embedded document's path: the hint to elem_match()
        raise TypeError(
            f"{path!r} is a path of {owner.__name__}, and the documents here are {shape.__name__} documents: "
            f"use paths of {shape.__name__} (or of a model a lookup() added), declare the documents with "
            'into(Model), or name fields with bsonic.F("name")'
        )

    @override
    def operand(self, path: Path[Any], what: str) -> str:
        """A path in an expression here: an array that :meth:`Aggregation.unwind` made one element is one value."""
        if self.documents is not None:
            return super().operand(path, what)  # refused: the element of an elem_match()
        if path._positional():
            raise TypeError(f"{what}: {path!r} names elements for updates (each(), where()), not a value")
        if self.scopes is not None:
            self.note_scope(path)
        return _expression_path(path, self, what)

    @override
    def missing(self, operand: object) -> bool:
        return bool(self.preserved) and _null_where(operand, self, self.preserved) is not None

    @override
    def elements(self, path: Path[Any], what: str) -> str:
        """An array whose elements an expression reads one by one: refused where unwind() made it one element."""
        operand = self.operand(path, what)
        if operand[1:] in self.unwound:
            raise TypeError(
                f"{what}: {path!r} is one element in each document here, since unwind() made the array one element: "
                "sum the array before unwind(), or accumulate the elements with group()"
            )
        return operand


def _expression_path(path: Path[Any], context: _Shape, what: str) -> str:
    """``"$stored.path"``: a field path in an aggregation expression.

    An expression reads a path through an array as the array of its elements' values, which
    neither the path's type nor an accumulator expects: such a path is refused until
    :meth:`Aggregation.unwind` made the array one element.

    Raises:
        TypeError: The path names elements by position (``User.tags[0]``), which expressions read
            as a field name, goes through an array that is not unwound, or is a path of the
            elements of ``elem_match()``.
    """
    if path._root == _ELEMENT:
        raise TypeError(f"{what}: {path!r} is the element of an elem_match() function, not a field")
    key = context.key(path)
    stored = path._stored
    parts = key.split(".")
    # A path of a looked-up model starts with the field the lookup added its documents in: a list.
    joined = len(parts) - len(stored)
    if joined > 0:
        field = ".".join(parts[:joined])
        if field not in context.unwound:
            owner = path._model
            assert owner is not None
            raise TypeError(
                f"{what}: {path!r} is in the list of {owner.__name__} documents that lookup() added in {field!r}, "
                f'which expressions read as the list of their values: unwind(bsonic.F("{field}")) first'
            )
    for depth in range(1, len(stored)):
        parent = _unwrap(_type_at(path, stored[:depth]))
        if parent is None or parent.form not in _ARRAY_FORMS:
            continue
        segment = stored[depth]
        if isinstance(segment, str) and segment.isdigit() and parent.form in ("list", "tuple"):
            raise TypeError(
                f"{what}: {path!r} names an element by its position, which aggregation expressions read as a "
                "field name: unwind() the array, or use a raw stage with $arrayElemAt"
            )
        array = ".".join(parts[: joined + depth])
        if array not in context.unwound:
            raise TypeError(
                f"{what}: {path!r} goes through the array {array!r}, which expressions read as the list of its "
                f"elements' values: unwind() it first"
            )
    return f"${key}"


def _expression(expression: Expression[Any], context: _Shape, what: str) -> Any:
    """An expression as a stage reads it, its paths checked for the documents there (as :func:`_expression_path`)."""
    try:
        compiled = expression._compile(context)
    except TypeError as error:
        message = str(error).removeprefix("an expression: ")
        raise TypeError(message if message.startswith(what) else f"{what}: {message}") from None
    if context.preserved:
        _refuse_failing(expression, context, what)
    return compiled


#: Operators that fail on a null or missing operand, which bsonic refuses where the operand's type
#: says it may be None: after unwind(preserve_empty=True), also where an earlier stage left it out.
_FAIL_ON_NULL: Final = frozenset({"$strLenCP", "$size"})


def _refuse_failing(value: object, context: _Shape, what: str) -> None:
    """Refuses ``str_len()`` and ``size()`` of a field that ``unwind(preserve_empty=True)`` left out.

    It looks through every operand (``if_null()`` stops no error of its own operand) and the
    conditions of ``cond()`` and of comparisons (``match()``).

    Raises:
        TypeError: MongoDB would fail the aggregation on the documents without the field.
    """
    if isinstance(value, Expression):
        children = value._children()
        if value._operator in _FAIL_ON_NULL and children:
            where = _null_where(children[0], context, context.preserved)
            if where is not None:
                raise TypeError(
                    f"{what}: {children[0]!r} is missing where {where}, and {value._operator} fails on a missing "
                    "value: give it a default with if_null()"
                )
        for child in children:
            _refuse_failing(child, context, what)
        return
    # A condition: of cond() (its test), a comparison's sides, or &, | and ~ of them. Paths and
    # constants hold no operator (and a path's attributes are its fields: never read them).
    if not isinstance(value, (Condition, _Test)):
        return
    for name in ("condition", "left", "right", "inner"):
        part = getattr(value, name, None)
        if part is not None and part is not value:
            _refuse_failing(part, context, what)
    for part in getattr(value, "parts", ()) or ():
        _refuse_failing(part, context, what)


def _null_where(value: object, context: _Shape, preserved: frozenset[str]) -> str | None:
    """Where an expression is null although its type says it is not: a path missing because of an earlier stage.

    An array that :meth:`Aggregation.unwind` kept documents without elements of (``preserve_empty=True``)
    is missing there, which the paths' types do not say. A default of ``if_null()`` covers its
    operand, a condition (of ``cond()``) is true or false, and ``upper()``, ``lower()`` and
    ``substr()`` give ``""`` for a missing string.
    """
    if isinstance(value, Path):
        null = _optional_on(value, context, preserved)
        if null is None:
            return None
        info = _info(value)
        return None if info is None or info.nullable else null[0]
    if isinstance(value, Expression):
        if value._operator in _NEVER_NULL:
            return None
        children = value._children()
        for child in children[1:] if value._operator == "$ifNull" else children:
            found = _null_where(child, context, preserved)
            if found is not None:
                return found
    return None


def _document_operand(cls: type, context: _Shape, what: str) -> str:
    """The whole document of a class, in an expression: ``$$ROOT``, or the unwound field a lookup added it in."""
    if context._matches(cls):
        return "$$ROOT"
    joined = context._joined(cls)
    if joined is not None and joined[1] is not None:
        field = joined[1]
        if field not in context.unwound:
            raise TypeError(
                f"{what}: lookup() added a list of {cls.__name__} documents in {field!r}, not one: "
                f'unwind(bsonic.F("{field}")) first'
            )
        return f"${field}"
    shape = context.model
    here = "the groups of group()" if shape is None else f"{shape.__name__} documents"
    raise TypeError(f"{what}: the documents here are {here}, not {cls.__name__} documents")


def _overwritten(unwound: frozenset[str] | set[str], field: str) -> set[str]:
    """The unwound arrays that remain once a stage replaced ``field``: those outside it."""
    return {key for key in unwound if key != field and not key.startswith(f"{field}.")}


#: The field that holds each member's documents while ``lookup()`` of a union of references runs,
#: unset at its end.
_LOOKED_UP: Final = "__bsonic_lookup"


def _name(value: object, what: str) -> str:
    """A name of a field the builder adds (``as``, an accumulator, ``includeArrayIndex``), checked."""
    problem = check_key(value)
    if problem is not None:
        raise ValueError(f"{what}: {value!r} is refused: {problem}")
    assert isinstance(value, str)
    return value


def _variable(name: str) -> str:
    """A variable of ``let``: MongoDB's rule for names users define (``validateNameForUserWrite``)."""
    first = name[:1]
    valid = bool(first) and (("a" <= first <= "z") or ord(first) > 127)
    valid = valid and all((char.isascii() and (char.isalnum() or char == "_")) or ord(char) > 127 for char in name)
    if not valid:
        raise ValueError(
            f"let(): {name!r} is not a variable name MongoDB takes: start with a lowercase letter, then letters, "
            "digits and _"
        )
    return name


# ---- what the documents are ---------------------------------------------------------------------

_NO_NULLS: Final[Mapping[str, str]] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class _Fields:
    """The top-level fields the documents at a stage are known to have, and what gives each.

    Attributes:
        names: Stored name → what produces it: an :class:`Accumulator`, a ``TypeSpec`` or ``None``
            (not judged).
        made_by: The stage that made them (``"group()"``, ``"project()"``, ...) for messages.
        exact: The documents have these fields and no others (after a group or a projection).
        nulls: Stored name → why its value can be ``None`` where its type says it cannot (the
            ``_id`` of a group by a path through an optional field), for messages.
        element_nulls: Stored name → why an element of its list can be ``None`` (a ``push()`` of
            an expression that may be ``None``), for messages.
    """

    names: Mapping[str, Accumulator[Any] | TypeSpec | None]
    made_by: str
    exact: bool
    nulls: Mapping[str, str] = _NO_NULLS
    element_nulls: Mapping[str, str] = _NO_NULLS


def _class_fields(cls: type, made_by: str, *, exact: bool) -> _Fields:
    schema = schema_of(cls)
    names: dict[str, Accumulator[Any] | TypeSpec | None] = {}
    for spec in schema.fields.values():
        names[spec.stored] = spec.type
        for old in spec.info.read_names:
            names.setdefault(old, spec.type)
    return _Fields(names, made_by, exact)


def _result_class(cls: object, what: str) -> type:
    """A class results decode into: a model, an embedded document class or a pydantic model.

    Raises:
        TypeError: Another class, or an abstract one.
    """
    from bsonic.models import Document

    if not isinstance(cls, type) or not (issubclass(cls, Document) or is_pydantic(cls)):
        got = cls.__name__ if isinstance(cls, type) else type(cls).__name__
        raise TypeError(
            f"{what} takes a bsonic.Model, bsonic.Document or pydantic model class, got {got}: results without "
            "into() are dicts"
        )
    schema = schema_of(cls)
    if schema.abstract:
        raise TypeError(f"{what}: {cls.__name__} is abstract; use a class with instances")
    return cls


def _holds(spec: TypeSpec, forms: frozenset[str]) -> bool:
    """Whether a field of type ``spec`` can hold a value of the given forms."""
    base = _unwrap(spec)
    return base is None or base.form in _UNJUDGED or base.form in forms


def _check_fit(cls: type, fields: _Fields | None, given: Mapping[str, Any], what: str, *, keeps: bool) -> None:
    """Refuses a result model whose required fields the documents lack, or that they do not fit.

    ``keeps``: the documents keep their other fields (``into()``; a projection drops them).

    Raises:
        TypeError: A required field the documents lack (``given`` fills fields by name), a field
            an accumulator cannot fill, or a field the documents have that the model forbids.
    """
    if fields is None:  # a raw stage made them: only reading tells
        return
    schema = schema_of(cls)
    name = cls.__name__
    for spec in schema.fields.values():
        if spec.name in given:
            continue
        stored = (spec.stored, *spec.info.read_names)
        found = next((fields.names[key] for key in stored if key in fields.names), _MISSING)
        if found is _MISSING:
            if spec.missing == ("required",):
                raise TypeError(
                    f"{what}: {name}.{spec.name} is required, and the documents of {fields.made_by} have no "
                    f"{spec.stored!r} field ({', '.join(fields.names) or 'none'}): name it so, give it a default, "
                    f"or fill it with project({name}, {spec.name}=...)"
                )
            continue
        if isinstance(found, Accumulator) and found._holds is not None and not _holds(spec.type, found._holds):
            raise TypeError(
                f"{what}: {name}.{spec.name} is {spec.type.name}, which cannot hold the value of {found!r}: "
                f"declare it as {_holds_name(found)}"
            )
        null = next((fields.nulls[key] for key in stored if key in fields.nulls), None)
        if null is not None and not _holds_none(spec.type):
            raise TypeError(
                f"{what}: {name}.{spec.name} is {spec.type.name}, which cannot hold None, and {null}: declare it "
                f"as {spec.type.name} | None"
            )
        null = next((fields.element_nulls[key] for key in stored if key in fields.element_nulls), None)
        base = _unwrap(spec.type)
        element = base.element if base is not None and base.form in _ARRAY_FORMS else None
        if null is not None and element is not None and not _holds_none(element):
            raise TypeError(
                f"{what}: {name}.{spec.name} is {spec.type.name}, whose elements cannot be None, and {null}: give "
                f"the expression a default with if_null(), or declare the elements as {element.name} | None"
            )
    if keeps and fields.exact and _undeclared(cls) == "forbid":
        known = {key for spec in schema.fields.values() for key in (spec.stored, *spec.info.read_names)}
        extra = [key for key in fields.names if key not in known]
        if extra:
            raise TypeError(
                f"{what}: the documents of {fields.made_by} have {', '.join(map(repr, extra))}, which {name} does "
                'not declare (undeclared="forbid")'
            )


def _holds_none(spec: TypeSpec) -> bool:
    """Whether a field of type ``spec`` can hold ``None``."""
    return spec.nullable or spec.form in _UNJUDGED


def _optional_on(path: Path[Any], context: _Shape, preserved: frozenset[str]) -> tuple[str, bool] | None:
    """Where an expression reads ``path`` as null, or ``None`` when it never does.

    An expression reads a path as null where a field it is or goes through is ``None`` or
    missing, where a dict it goes through has no such key, and where an unwound array kept a
    document without elements (``preserve_empty=True``). An array that ``unwind()`` dropped such
    documents of has one element in its place, which is null only where the elements can be.

    Returns:
        The documents it is null for (``"User.address is None or missing"``), and whether the
        value itself can be ``None`` (``False``: only fields it goes through, so that a
        ``$project`` of it leaves the field out rather than set it to ``None``).
    """
    stored = path._stored
    parts = context.key(path).split(".")
    joined = len(parts) - len(stored)
    names = path._python.split(".")
    preserved = preserved & context.unwound  # stages since may have replaced them
    owner = path._model

    def name(depth: int) -> str:
        """How messages name the path's first ``depth`` segments (its Python names when they align)."""
        if owner is None or path._root != _ABSOLUTE:
            return repr(path)
        if len(names) != len(stored):  # keys of dicts are written labels['de']
            return repr(path) if depth == len(stored) else f"{owner.__name__}.{'.'.join(map(str, stored[:depth]))}"
        return f"{owner.__name__}.{'.'.join(names[:depth])}"

    if joined > 0 and ".".join(parts[:joined]) in preserved:
        field = ".".join(parts[:joined])
        return f"the list {field!r} that lookup() added is empty (unwind() with preserve_empty=True)", False
    # The arrays unwind() made one element without keeping documents that had none: the
    # documents left have them, and so every field they are in.
    present = context.unwound - preserved
    found: list[tuple[str, bool]] = []
    for depth in range(1, len(stored) + 1):
        last = depth == len(stored)
        spec = _type_at(path, stored[:depth])
        key = ".".join(parts[: joined + depth])
        if key in context.unwound:
            base = _unwrap(spec)
            element = base.element if base is not None else None
            if key in preserved:
                # $unwind keeps a None array as None, and leaves an empty or missing one out.
                none = spec is not None and spec.nullable
                found.append(
                    (f"{name(depth)} is empty, None or missing (unwind() with preserve_empty=True)", last and none)
                )
            if element is not None and element.nullable:
                found.append((f"an element of {name(depth)} is None", last))
            continue
        if any(unwound.startswith(f"{key}.") for unwound in present):
            continue
        if depth > 1:
            parent = _unwrap(_type_at(path, stored[: depth - 1]))
            if parent is not None and parent.form == "dict":
                found.append((f"{name(depth - 1)} has no key {stored[depth - 1]!r}", False))
        if spec is not None and spec.nullable:
            found.append((f"{name(depth)} is None or missing", last))
    # The value itself can be None (not only missing) where any reason says so.
    return next((reason for reason in found if reason[1]), found[0] if found else None)


_FORM_NAMES: Final = {"int": "int", "float": "float", "decimal": "Decimal", "timedelta": "timedelta"}


def _holds_name(accumulator: Accumulator[Any]) -> str:
    forms = accumulator._holds or frozenset()
    if forms == _ARRAY_FORMS:
        return "a list"
    if forms == _DOCUMENT_FORMS:
        return "an embedded document or a dict"
    return " | ".join(_FORM_NAMES.get(form, form) for form in sorted(forms))


def _options_of(cls: type) -> Any:
    """A class's bsonic options (``ModelOptions``), or ``None``."""
    try:
        return type.__getattribute__(cls, "__bsonic_options__")
    except AttributeError:
        return None


def _undeclared(cls: type) -> str:
    return getattr(_options_of(cls), "undeclared", "keep")


_MISSING: Final[Any] = object()


# ---- the builder --------------------------------------------------------------------------------


#: Why a pipeline with a text search takes no hint().
_TEXT_HINTED: Final = "MongoDB takes no hint() in a pipeline with bsonic.text_search(), which uses the text index"


class Aggregation[R]:
    """An aggregation pipeline over a model's documents, built with typed paths; immutable, read on demand.

    Build it with the repository's :meth:`~bsonic.Repository.aggregate` (or
    ``Model.aggregate(client)``), add stages, each method returning a new aggregation, and read
    it as a query is read: ``async for``, :meth:`first`, :meth:`one`, :meth:`all`, or a
    :meth:`cursor`. ``R`` is what it returns: dicts, or the instances of :meth:`into`'s model.

    Paths name the fields of the documents at each stage: those of the aggregation's model at
    first, of the result model after :meth:`into` or :meth:`project`, and after :meth:`group`
    only ``bsonic.F("name")`` until :meth:`into` declares the groups.

    Example::

        top = await (
            users.aggregate()
            .match(User.active == True)
            .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
            .into(CityStats)
            .sort(CityStats.users.desc())
            .limit(10)
            .all()
        )
    """

    __slots__ = (
        "_allow_disk_use",
        "_batch_size",
        "_collation",
        "_comment",
        "_fields",
        "_hint",
        "_joined",
        "_let",
        "_max_time",
        "_on_decode_error",
        "_prefetch",
        "_preserved",
        "_read_concern",
        "_read_preference",
        "_repository",
        "_result",
        "_searched",
        "_shape",
        "_stages",
        "_unscored",
        "_unwound",
    )

    def __init__(self, repository: Repository[Any]) -> None:
        model = repository.model_class
        self._repository = repository
        self._stages: tuple[dict[str, Any], ...] = ()
        # Whether the first stage is a $match with a text search, whose scores later stages may read.
        self._searched = False
        # The stage that made documents without the search's text score (group()), which no later stage reads.
        self._unscored: str | None = None
        self._shape: type | None = model
        # The models that lookups added to the documents, and the fields they are in.
        self._joined: tuple[tuple[type, str | None], ...] = ()
        # The keys of the arrays that unwind() made one element each, and of those it kept
        # documents without elements of (preserve_empty=True), where the element is missing.
        self._unwound: frozenset[str] = frozenset()
        self._preserved: frozenset[str] = frozenset()
        self._fields: _Fields | None = _class_fields(model, f"{model.__name__}'s collection", exact=False)
        self._result: type | None = None
        self._batch_size: int | None = None
        self._prefetch = 1
        self._hint: str | dict[str, Any] | None = None
        self._collation: dict[str, Any] | None = None
        self._max_time: float | None = None
        self._comment: str | None = None
        self._allow_disk_use: bool | None = None
        self._let: dict[str, Any] | None = None
        self._read_preference: ReadPreference | None = None
        self._read_concern: ReadConcern | None = None
        self._on_decode_error: DecodeErrorPolicy | None = None

    def _replace(self, **changes: Any) -> Any:
        aggregation = _copy_aggregation(self)
        for name, value in changes.items():
            object.__setattr__(aggregation, name, value)
        return aggregation

    def _then(self, stage: dict[str, Any], **changes: Any) -> Any:
        return self._replace(_stages=(*self._stages, stage), **changes)

    def _stored_metas(self) -> list[str]:
        """The paths of the time series meta fields that the documents here hold as their collections store them.

        MongoDB stores the embedded documents of a meta field with their fields sorted (#412): the
        documents that conditions and expressions compare it with are sorted too (``sort_meta()``).
        The model's own (of a time series collection, or a view of one, whose documents are as its
        source stores them), while the documents keep its shape, and that of each time series
        model whose documents :meth:`lookup` added (``into.meta``).
        """
        paths: list[str] = []
        repository = self._repository
        if (repository._timeseries is not None or repository._read_only is not None) and (
            self._shape is repository.model_class
        ):
            meta = sorted_meta(self._shape)
            if meta is not None:
                paths.append(meta)
        for model, into in self._joined:
            if into is not None and sorts_meta(model) and (meta := sorted_meta(model)) is not None:
                paths.append(f"{into}.{meta}")
        return paths

    def _context(self) -> _Shape:
        return _Shape(self._shape, self._joined, self._unwound, self._preserved)

    @override
    def __repr__(self) -> str:
        model = self._repository.model_class.__name__
        stages = ", ".join(next(iter(stage)) for stage in self._stages) or "no stages"
        result = self._result.__name__ if self._result is not None else "dict"
        return f"<bsonic.Aggregation {model}: {stages} → {result}>"

    # ---- stages ---------------------------------------------------------------------------------

    def match(self, *conditions: Condition | bool) -> Self:
        """Keeps the documents that meet every condition (``$match``).

        Example::

            users.aggregate().match(User.active == True, User.age >= 18)

        Raises:
            TypeError: No condition, a condition that is not one, or a path that does not name a
                field of the documents here (see :class:`Aggregation`).
        """
        if not conditions:
            raise TypeError("match() takes at least one condition (User.active == True)")
        condition = _condition(and_(*conditions))
        text, near = searches((condition,))
        if near:
            raise TypeError(
                "MongoDB refuses near() in an aggregation's $match: start the aggregation with a $geoNear stage "
                "(stage(bsonic.raw_pipeline([{'$geoNear': ...}]))), or, on a field of points, match "
                "within_distance(), which finds the same documents without the order"
            )
        if text and self._stages:
            raise TypeError(
                "match(bsonic.text_search(...)) is the first stage of an aggregation, as MongoDB requires: "
                "call it first"
            )
        if text and self._hint is not None:
            raise TypeError(_TEXT_HINTED)
        if text:
            refused = view_refusal(self._repository.model_class, VIEW_TEXT_SEARCH)
            if refused is not None:
                raise TypeError(refused)
        context = self._context()
        compiled = _compile(condition, context)
        for meta in self._stored_metas():
            compiled = sort_meta(compiled, meta)
        if self._preserved:
            _refuse_failing(condition, context, "match()")
        return cast("Self", self._then({"$match": compiled}, _searched=self._searched or text))

    def sort(self, *keys: SortKey | Path[Any] | TextScore) -> Self:
        """Sorts the documents (``$sort``): ``sort(User.age.desc(), User.name)``; a bare path sorts ascending.

        ``bsonic.text_score()`` sorts by the score of the first stage's ``bsonic.text_search()``,
        best first, until a :meth:`group` makes documents without it.

        Raises:
            TypeError: No key, a path that does not name a field of the documents here, or
                ``text_score()`` without a text search or after :meth:`group`.
            ValueError: A path is given twice.
        """
        if not keys:
            raise TypeError("sort() takes at least one path or sort key (User.name, User.age.desc())")
        context = self._context()
        document: dict[str, Any] = {}
        for key in keys:
            if isinstance(key, TextScore):
                self._check_searched("sort(bsonic.text_score())")
                if key.key in document:
                    raise ValueError("sort(): bsonic.text_score() is given twice")
                document[key.key] = key._compile()
                continue
            if not isinstance(key, (SortKey, Path)):
                raise TypeError(f"sort() takes paths and sort keys (User.age.desc()), got {type(key).__name__}")
            sort_key = key if isinstance(key, SortKey) else SortKey(key, 1)
            name = context.key(sort_key.path)
            if name in document:
                raise ValueError(f"sort(): {sort_key.path!r} is given twice")
            document[name] = sort_key.direction
        return cast("Self", self._then({"$sort": document}))

    def _check_searched(self, what: str) -> None:
        if not self._searched:
            raise TypeError(
                f"{what} reads the score of a text search: start the aggregation with match(bsonic.text_search(...))"
            )
        if self._unscored is not None:
            # MongoDB 7.0-9.0 sort by nothing there and project no score, so a result model's field fails the read
            raise TypeError(
                f"{what} reads the score of a text search, which {self._unscored} leaves out of the documents it "
                f"makes: put it in a field before {self._unscored} (project(Hit, score=bsonic.text_score())) and "
                "group by or accumulate that field"
            )

    def skip(self, skip: int) -> Self:
        """Skips the first ``skip`` documents (``$skip``)."""
        return cast("Self", self._then({"$skip": _count(skip, "skip", minimum=0, maximum=2**63 - 1)}))

    def limit(self, limit: int) -> Self:
        """Passes on at most ``limit`` documents (``$limit``)."""
        return cast("Self", self._then({"$limit": _count(limit, "limit", minimum=1, maximum=2**63 - 1)}))

    def group(
        self,
        by: Path[Any] | Expression[Any] | Mapping[str, Path[Any] | Expression[Any]] | None,
        /,
        **accumulators: Accumulator[Any],
    ) -> Aggregation[dict[str, Any]]:
        """Groups the documents by a path or an expression (``$group``): a document per value, with accumulated fields.

        The value grouped by is the group's ``_id``: a result model names it with
        ``field(stored_name="_id")``. Several paths or expressions group by their combination
        (``_id`` is then a document of those names), and ``None`` makes one group of every document.

        Example::

            users.aggregate().group(User.address.city, users=bsonic.count(), oldest=bsonic.max(User.age))
            orders.aggregate().group(expr.year(Order.paid_at), revenue=bsonic.sum(Order.price * Order.qty))

        Raises:
            TypeError: ``by`` is not a path, an expression, a mapping of names to them or ``None``;
                an accumulator is not one.
            ValueError: A name that MongoDB would read as an operator or a path, or ``_id``.
        """
        context = self._context()
        what = "group()"
        names: dict[str, Accumulator[Any] | TypeSpec | None] = {}
        nulls: dict[str, str] = {}
        element_nulls: dict[str, str] = {}
        if by is None:
            key: Any = None
            names["_id"] = None
            nulls["_id"] = "group(None) makes one group, whose _id is None"
        elif isinstance(by, Path):
            key = _expression_path(by, context, what)
            names["_id"] = by._type()
            null = _optional_on(by, context, self._preserved)
            if null is not None:
                nulls["_id"] = f"the _id of group() is None for the documents where {null[0]}"
        elif isinstance(by, Expression):
            key = _expression(by, context, what)
            names["_id"] = by._type
            info = _info(by)
            if info is not None and info.nullable:
                nulls["_id"] = f"the _id of group() is None where {by!r} is"
            else:
                reason = _null_where(by, context, self._preserved)
                if reason is not None:
                    nulls["_id"] = f"the _id of group() is None for the documents where {reason}"
        elif isinstance(by, Mapping):
            if not by:
                raise TypeError("group(): a mapping of names to paths groups by their combination; it is empty")
            key = {}
            for name, path in by.items():
                if isinstance(path, Path):
                    key[_name(name, what)] = _expression_path(path, context, what)
                elif isinstance(path, Expression):
                    key[_name(name, what)] = _expression(path, context, what)
                else:
                    raise TypeError(
                        f"group(): the mapping takes paths and expressions, got {type(path).__name__} for {name!r}"
                    )
            names["_id"] = None
        else:
            raise TypeError(
                "group() takes a path, an expression, a mapping of names to them, or None (one group), got "
                f"{type(by).__name__}"
            )
        document: dict[str, Any] = {"_id": key}
        for name, accumulator in accumulators.items():
            if name == "_id":
                raise ValueError("group(): _id is the value grouped by; name the accumulator otherwise")
            if not isinstance(accumulator, Accumulator):
                raise TypeError(
                    f"group(): {name}= takes an accumulator (bsonic.count(), bsonic.sum(User.visits), ...), got "
                    f"{type(accumulator).__name__}"
                )
            document[_name(name, what)] = accumulator._compile(context, f"group(): {name}=")
            names[name] = accumulator
            operand = accumulator._operand
            if isinstance(operand, Path) and accumulator._operator in ("$push", "$addToSet"):
                # $push adds the null that a path holds, and nothing where it is missing
                null = _optional_on(operand, context, self._preserved)
                if null is not None and null[1]:
                    element_nulls[name] = f"{accumulator!r} adds None for the documents where {null[0]}"
            elif isinstance(operand, Expression) and accumulator._operator in ("$push", "$addToSet"):
                # $push adds the null of an expression, whether a path's is missing or null
                info = _info(operand)
                if info is not None and info.nullable:
                    element_nulls[name] = f"{accumulator!r} adds None where the expression is"
                else:
                    where = _null_where(operand, context, self._preserved)
                    if where is not None:
                        element_nulls[name] = f"{accumulator!r} adds None for the documents where {where}"
        for meta in self._stored_metas():
            document = sort_meta_expression(document, meta)
        return self._then(
            {"$group": document},
            _unscored="group()" if self._searched else None,
            _shape=None,
            _joined=(),
            _unwound=frozenset(),
            _fields=_Fields(names, "group()", exact=True, nulls=nulls, element_nulls=element_nulls),
            _result=None,
        )

    def project[P](self, model: type[P], /, **fields: Any) -> Aggregation[P]:
        """Keeps the fields of a result model (``$project``), and decodes the results into it.

        Each field of ``model`` keeps the documents' field of its stored name, unless a keyword
        gives it a value: a path of the documents (``customer=bsonic.F("customer.name")``), an
        expression that MongoDB computes from them (``total=Order.price * Order.qty``), whose values
        the field's type must hold, or a constant, checked by the field and sent as a ``$literal``.

        Example::

            cards = await users.aggregate().match(User.active == True).project(UserCard).all()

        Raises:
            TypeError: ``model`` is no result model, a keyword names no field of it, a required
                field has no field of its stored name in the documents, a path or an expression
                gives values its field does not hold, or ``bsonic.text_score()`` has no text search
                or comes after :meth:`group`.
            ValidationError: A constant that its field refuses.
        """
        cls = _result_class(model, "project()")
        schema = schema_of(cls)
        context = self._context()
        document: dict[str, Any] = {}
        for name, value in fields.items():
            if name not in schema.fields:
                raise TypeError(f"project(): {cls.__name__} has no field {name!r}")
            if isinstance(value, TextScore):
                self._check_searched(f"project({cls.__name__}, {name}=bsonic.text_score())")
        _check_fit(cls, self._fields, fields, f"project({cls.__name__})", keeps=False)
        for spec in schema.fields.values():
            if spec.name in fields:
                document[spec.stored] = _projected(spec, fields[spec.name], context, cls, self._preserved)
            else:
                for key in (spec.stored, *spec.info.read_names):
                    document[key] = 1
        if "_id" not in document:
            document = {"_id": 0, **document}
        entity = _entity_key(cls)
        if entity is not None and entity not in document:
            document[entity] = 1
        for meta in self._stored_metas():
            document = sort_meta_expression(document, meta)
        made = _class_fields(cls, "project()", exact=True)
        return self._then(
            {"$project": document}, _shape=cls, _joined=(), _unwound=frozenset(), _fields=made, _result=cls
        )

    def unwind(
        self, path: Path[Any], /, *, preserve_empty: bool = False, include_index: LiteralString | None = None
    ) -> Aggregation[dict[str, Any]]:
        """One document per element of an array (``$unwind``), the element in the array's place.

        The array's path then names one element: compare it with ``contains()`` and its
        elements' paths (``Order.lines.sku == "x"``), group by it, or declare the documents with
        :meth:`into`.

        Args:
            path: The array.
            preserve_empty: Keep documents whose array is missing, null or empty (without the field).
            include_index: A field to hold the element's position in its array.

        Raises:
            TypeError: The path is not of an array, or does not name a field of the documents here.
        """
        what = "unwind()"
        if not isinstance(path, Path):
            raise TypeError(f"unwind() takes the path of an array, got {type(path).__name__}")
        spec = _unwrap(path._type())
        if spec is not None and spec.form not in _ARRAY_FORMS and spec.form != "any":
            raise TypeError(f"unwind(): {path!r} is {spec.name}, not a list or a set")
        if not isinstance(preserve_empty, bool):
            raise TypeError(f"unwind(): preserve_empty takes a bool, got {type(preserve_empty).__name__}")
        field = _expression_path(path, self._context(), what)
        stage: dict[str, Any] = {"path": field}
        if preserve_empty:
            stage["preserveNullAndEmptyArrays"] = True
        key = field[1:]
        unwound = {*self._unwound, key}
        preserved = {*self._preserved, key} if preserve_empty else self._preserved - {key}
        fields = self._fields
        names = dict(fields.names) if fields is not None else None
        nulls = dict(fields.nulls) if fields is not None else {}
        element_nulls = dict(fields.element_nulls) if fields is not None else {}
        if names is not None:
            top = key.split(".", 1)[0]
            if top in names:
                names[top] = None  # an element now: not what the field's type says
            # A list that may hold None (a push() of an expression) has elements that may be None.
            reason = element_nulls.pop(top, None)
            if reason is not None and top == key:
                nulls[top] = f"an element of {top!r} may be None ({reason})"
        if include_index is not None:
            index = stage["includeArrayIndex"] = _name(include_index, "unwind(include_index=...)")
            unwound = _overwritten(unwound, index)
            if names is not None:
                names[index] = None
            nulls.pop(index, None)
            element_nulls.pop(index, None)
        made = (
            None
            if fields is None or names is None
            else _Fields(names, f"unwind({path!r})", exact=fields.exact, nulls=nulls, element_nulls=element_nulls)
        )
        return self._then(
            {"$unwind": stage},
            _fields=made,
            _result=None,
            _unwound=frozenset(unwound),
            _preserved=frozenset(preserved & unwound),
        )

    @overload
    def lookup(
        self, model: type[_Persistence], /, *, local: Path[Any], foreign: Path[Any], into: LiteralString
    ) -> Aggregation[dict[str, Any]]: ...
    @overload
    def lookup[A, B](
        self,
        reference: _RefPath | Path[Ref[A] | Ref[B] | None] | Path[list[Ref[A] | Ref[B]] | None],
        /,
        *,
        into: LiteralString,
    ) -> Aggregation[dict[str, Any]]: ...
    @overload
    def lookup[A, B, C](
        self,
        reference: _RefPath | Path[Ref[A] | Ref[B] | Ref[C] | None] | Path[list[Ref[A] | Ref[B] | Ref[C]] | None],
        /,
        *,
        into: LiteralString,
    ) -> Aggregation[dict[str, Any]]: ...
    @overload
    def lookup[F: Ref[Any]](
        self,
        reference: _RefPath
        | Path[F | None]
        | Path[list[F] | None]
        | Path[tuple[F, ...] | None]
        | Path[set[F] | None]
        | Path[frozenset[F] | None],
        /,
        *,
        into: LiteralString,
    ) -> Aggregation[dict[str, Any]]: ...
    def lookup(
        self,
        model: type[_Persistence] | _RefPath | Path[Any],
        /,
        *,
        local: Path[Any] | None = None,
        foreign: Path[Any] | None = None,
        into: LiteralString,
    ) -> Aggregation[dict[str, Any]]:
        """Adds the documents of another model whose ``foreign`` path equals the ``local`` one (``$lookup``).

        Each document gets the list of those documents in the field ``into``, empty when none
        matches. The other model's collection must be in the same database; a subclass of a
        polymorphic model finds its own documents only.

        Given a path of references (``Attr[bsonic.Ref[Customer]]``, optional, or a list of them)
        instead of a model, it adds the documents they refer to: the model is the references'
        target, ``local`` the path and ``foreign`` the target's id. A reference to no document adds
        nothing, so the list is empty, or shorter than a list of references. A path of references
        to one of several models (``Attr[Ref[Post] | Ref[Photo]]``) is one ``$lookup`` per model,
        each keeping the documents whose model and id a reference names (the ids of two models may
        be equal): the list holds the documents of each model in turn.

        Example::

            users.aggregate().lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
            orders.aggregate().lookup(Order.customer, into="customer")  # the same as below
            orders.aggregate().lookup(Customer, local=Order.customer, foreign=Customer.id, into="customer")

        Raises:
            TypeError: ``model`` is not a model or a path of references, ``local=`` and
                ``foreign=`` are missing with a model or given with a path, the model's collection
                is in another database, a path does not name a field of its documents, or
                ``local=`` or ``foreign=`` is a path of references to one of several models
                (whose stored ``{"model", "id"}`` never equals an id).
            ValueError: ``into`` is a name MongoDB would read as an operator or a path.
        """
        repository = self._repository
        if isinstance(model, Path):
            if local is not None or foreign is not None:
                raise TypeError(
                    f"lookup({model!r}, ...) joins the documents its references point to: leave out local= and "
                    "foreign=, or pass the model instead of the path"
                )
            from bsonic.refs import _targets

            targets = _targets(model, "lookup()")
            if len(targets) > 1:
                return self._lookup_union(model, targets, into)
            local = model
            model = targets[0]
            foreign = repository.client.model(model)._id_path
        elif local is None or foreign is None:
            raise TypeError(
                "lookup() takes the model and the paths to compare (lookup(Order, local=User.id, "
                "foreign=Order.customer_id, into=...)), or a path of references (lookup(Order.customer, into=...))"
            )
        other = repository.client.model(model)
        if other.collection.database.name != repository.collection.database.name:
            raise TypeError(
                f"lookup(): {model.__name__} is stored in the database {other.collection.database.name!r}, and "
                f"$lookup reads collections of {repository.collection.database.name!r} only"
            )
        from bsonic.refs import refuse_union

        for name, path in (("local", local), ("foreign", foreign)):
            if not isinstance(path, Path):
                raise TypeError(f"lookup(): {name}= takes a path, got {type(path).__name__}")
            refuse_union(path, "lookup()", name)
        name = _name(into, "lookup(into=...)")
        stage = {
            "from": other.collection.name,
            "localField": self._context().key(local),
            "foreignField": _Shape(model).key(foreign),
            "as": name,
        }
        aggregation = self._then({"$lookup": stage})
        scope = other._scope
        if scope is not None:  # a subclass of a polymorphic model: its own entities
            building = BUILDING_VIEW.get()
            if building is not None:  # a view's pipeline, which stores the entities (issue #388)
                building.append(model)
            only = found_kept(name, scope=scope)
            aggregation = aggregation._then({"$set": {name: only}})
        entities = self._context().scope(local)
        if entities is not None:  # a subclass's own field: the documents of its entities only (ADR 0061)
            aggregation = aggregation._then(found_by_entities(name, entities))
        return self._looked_up(aggregation, (model,), name)

    def _lookup_union(self, path: Path[Any], targets: tuple[type, ...], into: str) -> Aggregation[dict[str, Any]]:
        """``lookup()`` of a path of references to one of several models (ADR 0056): one ``$lookup`` per model.

        Each looks up the documents of its model by the references' ids and keeps those whose
        model and id a reference names (``{"model": name, "id": _id}``: the ids of two models may
        be equal), into a scratch field of its own; ``into`` gets them all, model after model,
        once every member is read.
        """
        from bsonic._joins import array_levels, stored_names_of

        repository = self._repository
        name = _name(into, "lookup(into=...)")
        key = self._context().key(path)
        stored = stored_names_of(path)
        levels = array_levels(path)
        aggregation: Aggregation[Any] = self
        # Each member's documents go in a field of their own until the references are all read: into
        # may be the references' own field (lookup(Comment.target, into="target")), which the
        # first $lookup would overwrite. One field of bsonic's own holds them, unset at the end.
        scratch = _LOOKED_UP if name != _LOOKED_UP else f"{_LOOKED_UP}_"
        parts: list[str] = []
        for position, target in enumerate(targets):
            other = repository.client.model(cast("Any", target))
            if other.collection.database.name != repository.collection.database.name:
                raise TypeError(
                    f"lookup(): {target.__name__} is stored in the database {other.collection.database.name!r}, and "
                    f"$lookup reads collections of {repository.collection.database.name!r} only"
                )
            part = f"{scratch}.m{position}"
            parts.append(part)
            stage = {"from": other.collection.name, "localField": f"{key}.id", "foreignField": "_id", "as": part}
            aggregation = aggregation._then({"$lookup": stage})
            scope = other._scope
            if scope is not None:
                building = BUILDING_VIEW.get()
                if building is not None:  # a view's pipeline, which stores the entities (issue #388)
                    building.append(target)
            kept = found_kept(part, union=(f"${key}", stored[position], levels), scope=scope)
            assert kept is not None
            aggregation = aggregation._then({"$set": {part: kept}})
        aggregation = aggregation._then({"$set": {name: {"$concatArrays": [f"${part}" for part in parts]}}})
        aggregation = aggregation._then({"$unset": scratch})
        entities = self._context().scope(path)
        if entities is not None:  # a subclass's own field: the documents of its entities only (ADR 0061)
            aggregation = aggregation._then(found_by_entities(name, entities))
        return self._looked_up(aggregation, targets, name)

    def _looked_up(
        self, aggregation: Aggregation[Any], models: tuple[type, ...], name: str
    ) -> Aggregation[dict[str, Any]]:
        """``aggregation`` (this one with a lookup into ``name`` of the documents of ``models``), its shape updated."""
        fields = self._fields
        if fields is not None:
            names = {**fields.names, name: None}
            # The documents the lookup added replace what the field held.
            nulls = {key: reason for key, reason in fields.nulls.items() if key != name}
            element_nulls = {key: reason for key, reason in fields.element_nulls.items() if key != name}
            shown = " | ".join(model.__name__ for model in models)
            fields = _Fields(names, f"lookup({shown})", exact=fields.exact, nulls=nulls, element_nulls=element_nulls)
        joined = self._joined
        for model in models:
            # A model looked up twice: its paths are ambiguous.
            twice = any(issubclass(known, model) or issubclass(model, known) for known, _ in joined)
            joined = (*joined, (model, None if twice else name))
        unwound = frozenset(_overwritten(self._unwound, name))
        return cast(
            "Aggregation[dict[str, Any]]",
            aggregation._replace(_fields=fields, _joined=joined, _unwound=unwound, _result=None),
        )

    def stage(self, pipeline: RawPipeline, /) -> Aggregation[dict[str, Any]]:
        """Appends stages in MongoDB's own language, sent as given: ``stage(bsonic.raw_pipeline([...]))``.

        None of bsonic's checks apply to them: in their expressions, a string that starts with
        ``$`` is a field path. Pass values from user input as :meth:`let` variables
        (``"$$name"``), or wrap them in ``{"$literal": value}``. The paths of the documents
        before them still compile, as bsonic cannot know what the stages changed.

        Raises:
            TypeError: ``pipeline`` is not a :func:`~bsonic.raw_pipeline`.
        """
        if not isinstance(pipeline, RawPipeline):
            raise TypeError(f"stage() takes a bsonic.raw_pipeline([...]), got {type(pipeline).__name__}")
        stages = tuple(dict(stage) for stage in pipeline.stages)
        return self._replace(_stages=(*self._stages, *stages), _fields=None, _result=None)

    def into[P](self, model: type[P], /) -> Aggregation[P]:
        """Decodes the results into a result model, whose paths then name the documents' fields.

        ``model`` is a ``bsonic.Model``, a ``bsonic.Document`` or a pydantic model. Its plan
        decodes each document from the server's batches; the instances are not bound to a
        repository (they are results, not stored documents). After :meth:`group` or
        :meth:`project`, bsonic checks before sending that the documents fill every required
        field, that accumulators fill fields that can hold their values, and that a group's
        ``_id`` that can be ``None`` (grouped by a path through an optional field, or by
        ``None``) goes into a field that can hold ``None``.

        Example::

            users.aggregate().group(User.address.city, users=bsonic.count()).into(CityStats)

        Raises:
            TypeError: ``model`` is no result model, or the documents here do not fit it.
        """
        cls = _result_class(model, "into()")
        _check_fit(cls, self._fields, {}, f"into({cls.__name__})", keeps=True)
        return self._replace(
            _shape=cls,
            _joined=(),
            _unwound=frozenset(),
            _fields=_class_fields(cls, f"into({cls.__name__})", exact=False),
            _result=cls,
        )

    # ---- options ---------------------------------------------------------------------------------

    def allow_disk_use(self, allow: bool = True) -> Self:
        """Lets stages that outgrow their memory limit (100 MB) write temporary files on the server."""
        if not isinstance(allow, bool):
            raise TypeError(f"allow_disk_use() takes a bool, got {type(allow).__name__}")
        return cast("Self", self._replace(_allow_disk_use=allow))

    def batch_size(self, size: int | None) -> Self:
        """Documents per batch from the server (default: the server's, 101 in the first and up to 16 MiB)."""
        return cast("Self", self._replace(_batch_size=None if size is None else _count(size, "batch_size")))

    def prefetch(self, batches: int = 1) -> Self:
        """Batches to read ahead while iterating (default 1; ``0`` reads each when it is needed).

        Aggregations of a session's repository read no batch ahead: a session runs one operation
        at a time.
        """
        return cast("Self", self._replace(_prefetch=_count(batches, "prefetch", minimum=0)))

    def hint(self, index: Index | str | dict[str, Any]) -> Self:
        """The index of the model's collection to use: one declared on the model, its name or its keys.

        A view's model takes the indexes of its source.

        Raises:
            TypeError: An :class:`~bsonic.Index` that the model's collection does not declare.
        """
        model = self._repository.model_class
        if self._searched:
            raise TypeError(_TEXT_HINTED)
        if isinstance(index, Index):
            declared = declared_index(model, index)
            if declared is None:
                raise TypeError(undeclared_hint(model))
            return cast("Self", self._replace(_hint=declared.name))
        if not isinstance(index, (str, dict)):
            raise TypeError(f"hint() takes an index declared on the model, its name or its keys, got {index!r}")
        return cast("Self", self._replace(_hint=index))

    def collation(self, collation: Mapping[str, Any]) -> Self:
        """Language-aware string comparison for the pipeline's matches, sorts and groups (``{"locale": "sv"}``)."""
        if not isinstance(collation, Mapping):
            raise TypeError(f"collation() takes a mapping, got {type(collation).__name__}")
        if dict(collation) != SIMPLE_COLLATION:
            refused = view_refusal(self._repository.model_class, VIEW_COLLATION)
            if refused is not None:
                raise TypeError(refused)
        return cast("Self", self._replace(_collation=dict(collation)))

    def timeout(self, timeout: float | timedelta) -> Self:
        """The server's time limit for each of the aggregation's requests (seconds or ``timedelta``)."""
        return cast("Self", self._replace(_max_time=seconds(timeout, "timeout")))

    def comment(self, comment: str) -> Self:
        """A comment shown with the aggregation in the server's logs and profiler."""
        if not isinstance(comment, str):
            raise TypeError(f"comment() takes a str, got {type(comment).__name__}")
        return cast("Self", self._replace(_comment=comment))

    def let(self, **variables: Any) -> Self:
        """Variables for raw stages (``"$$name"``), each value sent as a ``$literal``: the way to pass user input.

        Example::

            recent = (
                users.aggregate()
                .let(since=cutoff)
                .stage(bsonic.raw_pipeline([{"$match": {"$expr": {"$gte": ["$created_at", "$$since"]}}}]))
            )

        Raises:
            ValueError: A name MongoDB does not take for a variable.
            InvalidDocumentError: A value with keys MongoDB would read as operators or paths.
        """
        defined = dict(self._let or {})
        for name, value in variables.items():
            defined[_variable(name)] = {"$literal": _ANY.encode(value, f"let({name}=...)")}
        return cast("Self", self._replace(_let=defined))

    def read_preference(self, preference: ReadPreference | ReadPreferenceMode) -> Self:
        """Which members serve the aggregation (default: the repository's)."""
        return cast("Self", self._replace(_read_preference=read_preference_argument(preference)))

    def read_concern(self, level: ReadConcern) -> Self:
        """The read concern level of the aggregation (default: the repository's)."""
        return cast("Self", self._replace(_read_concern=read_concern_argument(level)))

    def on_decode_error(self, policy: DecodeErrorPolicy) -> Self:
        """What to do with a result that does not fit :meth:`into`'s model (default: the model's, else ``"raise"``).

        ``"skip"`` leaves it out and emits ``document.skipped``; a function receives the
        :class:`~bsonic.errors.DocumentDecodeError` and returns an instance in its place, or
        ``None`` to leave it out.
        """
        _check_policy(policy)
        return cast("Self", self._replace(_on_decode_error=policy))

    # ---- what is sent ---------------------------------------------------------------------------

    def _pipeline(self) -> list[dict[str, Any]]:
        stages = list(self._stages)
        repository = self._repository
        if repository._scope is not None:  # a subclass of a polymorphic model: its own entities
            # The scope's $match goes first, or right after a stage that MongoDB takes only first.
            at = 1 if stages and next(iter(stages[0])) in _FIRST_STAGES else 0
            if len(stages) > at and "$match" in stages[at]:
                stages[at] = {"$match": repository._scoped(stages[at]["$match"])}
            else:
                stages.insert(at, {"$match": dict(repository._scope)})
        return stages

    def to_pipeline(self) -> list[dict[str, Any]]:
        """The pipeline as it is sent, with values as bsonic reads them back (for logs and tests)."""
        return cast("list[dict[str, Any]]", _plain(self._pipeline()))

    def _raw_cursor(self, *, limit: int | None = None) -> RawBatchCursor:
        pipeline = self._pipeline()
        batch_size = self._batch_size
        if limit is not None:
            pipeline.append({"$limit": limit})
            batch_size = limit
        return self._repository.collection.aggregate_raw_batches(
            pipeline,
            batch_size=batch_size,
            max_time=self._max_time,
            allow_disk_use=self._allow_disk_use,
            let=self._let,
            hint=self._hint,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
            read_concern=self._read_concern,
        )

    def _policy(self) -> DecodeErrorPolicy:
        if self._on_decode_error is not None:
            return self._on_decode_error
        result = self._result
        declared = getattr(_options_of(result), "on_decode_error", None) if result is not None else None
        return cast("DecodeErrorPolicy", declared) if declared is not None else "raise"

    def _decode(self, batch: RawBatch) -> list[R]:
        """A batch of results, as dicts or instances of the result model (unbound)."""
        result = self._result
        if result is None:
            return cast("list[R]", batch.decode())
        return cast("list[R]", _decode_batch(self._repository, result, batch, self._policy()))

    # ---- reading ----------------------------------------------------------------------------

    def cursor(self) -> AggregationCursor[R]:
        """A cursor over the results, which closes the server cursor when its block ends.

        Example::

            async with users.aggregate().match(User.active == True).into(UserCard).cursor() as cursor:
                async for card in cursor:
                    ...
        """
        return AggregationCursor(self)

    def __aiter__(self) -> AggregationCursor[R]:
        return AggregationCursor(self)

    async def first(self) -> R | None:
        """The first result, or ``None`` (the pipeline with ``{"$limit": 1}``): the first that :meth:`all` would return.

        A result that does not fit :meth:`into`'s model is handled by :meth:`on_decode_error`:
        with ``"skip"`` or a function, the pipeline is then read again without its ``$limit``
        until the policy keeps a result.
        """
        found = await self._read(1)
        return found[0] if found else None

    async def one(self) -> R:
        """The only result (those that :meth:`on_decode_error` leaves out do not count).

        Raises:
            DocumentNotFoundError: There is none.
            ValueError: There are several.
        """
        found = await self._read(2)
        model = self._repository.model_class
        if not found:
            raise DocumentNotFoundError(f"the aggregation of {model.__name__} has no result", model=model)
        if len(found) > 1:
            raise ValueError(
                f"one() expects a single result, and the aggregation of {model.__name__} has several: narrow it, add "
                "limit(1), or use first()"
            )
        return found[0]

    async def all(self) -> list[R]:
        """Every result, in the pipeline's order."""
        repository = self._repository
        with repository.client._model_span(repository.model_class, "aggregate"):
            async with self.cursor() as cursor:
                return [result async for result in cursor]

    async def _read(self, limit: int) -> list[R]:
        """The first ``limit`` results, after the policy of :meth:`on_decode_error` left out those it does.

        The pipeline goes with ``{"$limit": limit}``. Only when one of those results does not fit
        and the policy is not ``"raise"``, it is read again without the limit, the policy deciding
        on each result once, until it kept ``limit`` (a read on with ``$skip`` could miss or
        repeat results whose order the pipeline does not fix).
        """
        documents = await self._documents(limit)
        if not documents:
            return []
        batch = _core.RawBatch.from_documents(documents)
        result = self._result
        if result is None:
            return cast("list[R]", batch.decode())
        policy = self._policy()
        try:
            return cast("list[R]", _decode_batch(self._repository, result, batch, "raise"))
        except DocumentDecodeError:
            if policy == "raise":
                raise
        kept: list[R] = []
        async with self._raw_cursor() as raw:
            async for each in raw:
                kept.extend(self._decode(each))
                if len(kept) >= limit:
                    break
        return kept[:limit]

    async def _documents(self, limit: int) -> list[bytes]:
        """The first ``limit`` results as raw BSON (the pipeline with ``{"$limit": limit}``)."""
        documents: list[bytes] = []
        async with self._raw_cursor(limit=limit) as raw:
            async for batch in raw:
                documents.extend(batch.documents())
                if len(documents) >= limit:
                    break
        return documents[:limit]


#: A copy of a aggregation with the same values, which ``_replace()`` changes.
_copy_aggregation = slot_copier(Aggregation)


def _projected(spec: FieldSpec, value: Any, context: _Shape, cls: type, preserved: frozenset[str]) -> Any:
    """What ``$project`` computes for a field of the result model: a path's value, or a constant."""
    what = f"project({cls.__name__}, {spec.name}=...)"
    if isinstance(value, TextScore):
        base = _unwrap(spec.type)
        if base is not None and base.form != "any" and base.name != "float":
            raise TypeError(f"{what}: the text score is a float, and {cls.__name__}.{spec.name} is {spec.type.name}")
        return value._compile()
    if isinstance(value, Path):
        operand = _expression_path(value, context, what)
        null = _optional_on(value, context, preserved)
        if null is not None and not _holds_none(spec.type):
            where, itself = null
            # $project leaves the field out where the path's value is missing (the model's
            # default then applies), and keeps a None the path itself holds.
            if itself:
                raise TypeError(
                    f"{what}: {cls.__name__}.{spec.name} is {spec.type.name}, which cannot hold None, and {value!r} "
                    f"is None where {where}: declare it as {spec.type.name} | None"
                )
            if spec.missing == ("required",):
                raise TypeError(
                    f"{what}: {cls.__name__}.{spec.name} is required, and {value!r} is missing where {where}: "
                    f"declare it as {spec.type.name} | None, or give it a default"
                )
        return operand
    if isinstance(value, Expression):
        return _projected_expression(spec, value, context, cls, preserved, what)
    if isinstance(value, (Condition, SortKey, Accumulator)):
        raise TypeError(f"{what} takes a path, an expression or a value, got {with_article(type(value).__name__)}")
    try:
        checked = spec.check(value)
    except (ValueError, Invalid) as error:
        raise_invalid(cls, field_errors(spec.name, error, value))
    return {"$literal": spec.type.encode(checked, what)}


def _projected_expression(
    spec: FieldSpec, value: Expression[Any], context: _Shape, cls: type, preserved: frozenset[str], what: str
) -> Any:
    """What ``$project`` computes for a field of the result model from an expression, whose values the field must hold.

    Raises:
        TypeError: The field's type does not hold the expression's values, or ``None`` where it may be.
    """
    compiled = _expression(value, context, what)
    result = _info(value)
    assert result is not None
    _refuse_forms(result, value, what)
    target = _info_of_spec(spec.type)
    base = _unwrap(spec.type)
    field = f"{cls.__name__}.{spec.name}"
    if base is not None and base.form not in _UNJUDGED:
        _check_holds(field, target, result, what)
    if not _holds_none(spec.type):
        where = _null_where(value, context, preserved)
        if result.nullable or where is not None:
            because = f"{value!r} is None where {where}" if where is not None else f"{value!r} may be None"
            raise TypeError(
                f"{what}: {field} is {spec.type.name}, which cannot hold None, and {because}: give the expression a "
                f"default with if_null(), or declare it as {spec.type.name} | None"
            )
    return compiled


def _entity_key(cls: type) -> str | None:
    """The type attribute of a polymorphic model's documents, which decoding picks the class by."""
    options = _options_of(cls)
    if options is None or not getattr(options, "is_model", False):
        return None
    if options.entity is None and not type.__subclasses__(cls):
        return None
    return options.type_attribute or "_type"


def _decode_batch(
    repository: Repository[Any], cls: type, batch: RawBatch, policy: DecodeErrorPolicy, *, result: bool = True
) -> list[Any]:
    """The documents of a batch as unbound instances of ``cls``, those that do not fit handled by ``policy``.

    ``result``: the documents are results of an aggregation, which errors say (``False``: stored
    documents, as ``Query.project()`` reads them).
    """
    schema = schema_of(cls)
    plan = plan_of(cls)
    words = _of_result if result else _as_is
    if policy == "raise" and not schema.upgrades:
        try:
            instances: list[Any] = _core.decode_models(plan, batch, keep_raw=False)
        except DocumentDecodeError as error:
            raise words(error) from error.__cause__
    else:
        failures: list[tuple[int, BaseException]] = []
        instances = _core.decode_models(plan, batch, keep_raw=False, errors=failures)
        if failures:
            found = {position: words(failure) for position, failure in failures}
            instances = _recover(repository, cls, schema, batch, instances, found, policy)
    if schema.hooks.get("after_load") or (
        "after_load" in repository._hooks.points and repository._hooks.matching("after_load", cls)
    ):
        from bsonic.repository import _after_loads

        _after_loads(instances, repository, cls)
    return instances


def _as_is(error: BaseException) -> BaseException:
    return error


def _of_result(error: BaseException) -> BaseException:
    """The decoder's error of a result that does not fit, which it words for a stored document."""
    if not isinstance(error, DocumentDecodeError) or type(error) is not DocumentDecodeError:
        return error
    message = str(error).replace(
        ": a stored document does not fit the model: ", ": a result of the aggregation does not fit the model: ", 1
    )
    worded = DocumentDecodeError(message, model=error.model, id=error.id, errors=error.errors)
    worded.__cause__ = error.__cause__
    return worded


def _recover(
    repository: Repository[Any],
    cls: type,
    schema: Schema,
    batch: RawBatch,
    decoded: list[Any],
    failures: dict[int, BaseException],
    policy: DecodeErrorPolicy,
) -> list[Any]:
    documents = batch.documents()
    instances: list[Any] = []
    ready = iter(decoded)
    for position, data in enumerate(documents):
        failure = failures.get(position)
        if failure is None:
            instances.append(next(ready))
            continue
        assert isinstance(failure, DocumentDecodeError)
        upgraded = _upgraded(cls, schema, data)
        if upgraded is not None:
            instances.append(upgraded)
            continue
        if policy == "raise":
            raise failure
        replacement = None if policy == "skip" else policy(failure)
        if replacement is None:
            _skipped(repository, cls, failure)
        elif isinstance(replacement, cls):
            instances.append(replacement)
        else:
            raise TypeError(
                f"on_decode_error: the function returned {with_article(type(replacement).__name__)}; it returns "
                f"{with_article(cls.__name__)} "
                "or None"
            )
    return instances


def _upgraded(cls: type, schema: Schema, data: bytes) -> Any:
    """The document upgraded by the class's ``@bsonic.upgrade`` methods and decoded, or ``None``."""
    if not schema.upgrades:
        return None
    try:
        document = _core.decode(data)
        for step in schema.upgrades:
            document = step(document)
        upgraded = _core.encode(document)
        return _core.decode_model(plan_of(cls), upgraded, keep_raw=False)
    except (ValueError, TypeError, KeyError, DocumentDecodeError, InvalidResponseError):
        return None  # (a string that is not valid UTF-8 is a document that does not fit, as for a model's read)


def _skipped(repository: Repository[Any], cls: type, error: DocumentDecodeError) -> None:
    events = repository.client.events
    if not events.wants(EventKind.DOCUMENT_SKIPPED):
        return
    model = error.model.__name__ if isinstance(error.model, type) else cls.__name__
    paths = [mask_keys(problem.path) for problem in error.errors]
    collection = repository.collection.full_name
    events.emit(
        EventKind.DOCUMENT_SKIPPED,
        f"{with_article(model)} result of an aggregation of {collection} was skipped: {', '.join(paths) or 'it'} "
        f"does not fit",
        {"model": model, "collection": collection, "fields": paths},
    )


# ---- cursors ------------------------------------------------------------------------------------


class AggregationCursor[R]:
    """The results of an aggregation, read batch by batch with the next batch in flight.

    ``async for`` over an :class:`Aggregation` uses one; ``async with aggregation.cursor()``
    closes its server cursor when the block ends, and :meth:`batches` hands out each server batch
    whole. A cancelled read (a timeout around it) loses nothing: the cursor stays open, and the
    next read goes on with the batch that was on its way.
    """

    __slots__ = ("_aggregation", "_ahead", "_buffer", "_closed", "_raw")

    def __init__(self, aggregation: Aggregation[R]) -> None:
        self._aggregation = aggregation
        self._raw: RawBatchCursor | None = None
        self._ahead: _ReadAhead | None = None
        self._buffer: deque[R] = deque()
        self._closed = False

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> R:
        buffer = self._buffer
        while not buffer:
            batch = await self._next_batch()
            if batch is None:
                raise StopAsyncIteration
            buffer.extend(self._aggregation._decode(batch))
        return buffer.popleft()

    async def batches(self) -> AsyncIterator[list[R]]:
        """The results batch by batch, as the server sends them (what iteration left buffered first).

        Example::

            async with aggregation.cursor() as cursor:
                async for batch in cursor.batches():
                    await export(batch)
        """
        if self._buffer:
            buffered = list(self._buffer)
            self._buffer.clear()
            yield buffered
        while True:
            batch = await self._next_batch()
            if batch is None:
                return
            yield self._aggregation._decode(batch)

    async def _next_batch(self) -> RawBatch | None:
        if self._closed:
            return None
        raw = self._raw
        if raw is None:
            raw = self._raw = self._aggregation._raw_cursor()
        # A session runs one operation at a time: a batch read ahead would hold it while the
        # caller reads or writes in it, so a session's aggregations read each batch when it is needed.
        aggregation = self._aggregation
        depth = aggregation._prefetch if aggregation._repository.session is None else 0
        if depth:
            ahead = self._ahead
            if ahead is None:
                ahead = self._ahead = _ReadAhead(raw, depth)
            batch = await ahead.next()
        else:
            batch = await anext(raw, None)
        if batch is None:
            await self.close()
        return batch

    async def close(self) -> None:
        """Closes the server cursor and drops what was read ahead. Safe to repeat."""
        self._closed = True
        ahead, self._ahead = self._ahead, None
        if ahead is not None:
            ahead.cancel()
        raw = self._raw
        if raw is not None:
            await raw.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.close()
