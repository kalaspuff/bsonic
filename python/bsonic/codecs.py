"""Codecs: how a field stores values of a type that bsonic does not store itself.

A field's annotation decides how its values are stored (see the BSON types reference). For any
other type, give the field a codec: ``field(codec=MoneyCodec())``. A codec validates the values
assigned to the field and converts them to and from a value that bsonic stores without a model::

    class Money:
        def __init__(self, cents: int, currency: str) -> None:
            self.cents = cents
            self.currency = currency


    class MoneyCodec(bsonic.Codec[Money]):
        def validate(self, value: object) -> Money:
            if not isinstance(value, Money):
                raise ValueError(f"expected Money, got {type(value).__name__}")
            return value

        def encode(self, value: Money) -> dict[str, object]:
            return {"cents": value.cents, "currency": value.currency}

        def decode(self, value: object) -> Money:
            if not isinstance(value, dict):
                raise ValueError(f"expected a document, got {type(value).__name__}")
            return Money(value["cents"], value["currency"])


    class Invoice(bsonic.Model, collection="invoices"):
        total: Attr[Money] = field(codec=MoneyCodec())

A type that many fields hold declares its codec once, for every field of every model and for the
documents of the dict-level API: on the class itself (``__bsonic_codec__``), or, for a class the
application does not own, with :func:`register_codec` (ADR 0040).
"""

from __future__ import annotations

import datetime as _dt
import enum
import sys
import threading
import uuid
from collections.abc import Iterator, Mapping
from typing import Any, Final, Literal, override

from bsonic.types import Binary, Int64

__all__ = ["Codec", "EpochMillisCodec", "UUIDCodec", "register_codec"]


class Codec[T]:
    """Converts between a Python value and the value it is stored as.

    Subclass it (or write a class with the same methods) for a type bsonic does not store itself.
    The stored form is any value that bsonic stores without a model (``str``, ``int``, ``dict``,
    ``list``, ...; see the BSON types reference), and ``decode`` receives it as bsonic decodes
    documents without a model (embedded documents as ``dict``, arrays as ``list``).
    """

    def validate(self, value: Any) -> T:
        """Checks a value assigned to the field, and returns it (possibly normalized).

        Raises:
            ValueError: The value is not acceptable; the message says what is allowed, without
                quoting the value.
        """
        return value

    def encode(self, value: T) -> Any:
        """Converts a valid value to the value it is stored as."""
        return value

    def decode(self, value: Any) -> T:
        """Converts a stored value back.

        Any exception it raises (a ``KeyError`` of a document that lacks a key as much as a
        ``ValueError``) says that the stored value cannot be read: the read raises
        ``DocumentDecodeError``, which names the field and takes the message of a ``ValueError`` or
        a ``TypeError`` as it is (say what is wrong without quoting the value, as ``validate()``
        does); any other exception is named by its class, and is the error's ``__cause__`` (its
        text may quote the value), or the read follows the query's
        ``on_decode_error``. ``MemoryError``, and what is not an ``Exception``
        (``KeyboardInterrupt``), stop the read.

        Raises:
            ValueError: The stored value cannot be read; the message says what was expected.
        """
        return value

    def describe(self) -> str:
        """How messages name the type (``"Money"``)."""
        return type(self).__name__.removesuffix("Codec") or "value"


#: Byte orders of the legacy UUID representation (binary subtype 3) that drivers wrote before
#: the standard one (subtype 4).
type LegacyUUID = Literal["python", "java", "csharp"]


class UUIDCodec(Codec[uuid.UUID]):
    """UUIDs stored as binary subtype 3, the legacy representation older drivers wrote.

    ``uuid.UUID`` fields store the standard representation (subtype 4) without a codec. Documents
    that older drivers wrote hold subtype 3, in the byte order of the driver's language:
    ``legacy="python"`` (as the standard), ``"java"`` (each half reversed) or ``"csharp"`` (the
    first three groups little-endian). The codec reads both representations and writes the legacy
    one, so that queries by the stored value keep matching.

    Example::

        class Account(bsonic.Model, collection="accounts"):
            external_id: Attr[UUID] = field(codec=bsonic.UUIDCodec(legacy="java"))
    """

    def __init__(self, *, legacy: LegacyUUID) -> None:
        if legacy not in ("python", "java", "csharp"):
            raise ValueError(f'legacy must be "python", "java" or "csharp", got {legacy!r}')
        self.legacy: LegacyUUID = legacy

    def validate(self, value: Any) -> uuid.UUID:
        """Takes a ``uuid.UUID`` or its text."""
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError:
                raise ValueError("expected a UUID (or its text)") from None
        raise ValueError(f"expected UUID, got {type(value).__name__}")

    def encode(self, value: uuid.UUID) -> Binary:
        """The UUID as binary subtype 3, in the legacy byte order."""
        return Binary(self._legacy_bytes(value.bytes), 3)

    def decode(self, value: Any) -> uuid.UUID:
        """Reads subtype 3 in the legacy byte order, and the standard subtype 4."""
        if isinstance(value, uuid.UUID):  # subtype 4: bsonic decodes it as a UUID already
            return value
        if isinstance(value, Binary) and value.subtype == 3 and len(value.data) == 16:
            return uuid.UUID(bytes=self._legacy_bytes(value.data))
        raise ValueError("expected a UUID stored as binary subtype 3 or 4")

    def describe(self) -> str:
        """``UUID (legacy java)``."""
        return f"UUID (legacy {self.legacy})"

    def _legacy_bytes(self, data: bytes) -> bytes:
        """Converts between the standard byte order and the legacy one (the conversion is its own inverse)."""
        if self.legacy == "java":
            return data[7::-1] + data[:7:-1]
        if self.legacy == "csharp":
            return data[3::-1] + data[5:3:-1] + data[7:5:-1] + data[8:]
        return data

    def __repr__(self) -> str:
        return f"UUIDCodec(legacy={self.legacy!r})"


_EPOCH: Final = _dt.datetime(1970, 1, 1, tzinfo=_dt.UTC)
_MILLISECOND: Final = _dt.timedelta(milliseconds=1)
#: The epoch milliseconds of the years 1 to 9999 in UTC, which Python's datetime holds.
_LEAST: Final = (_dt.datetime(1, 1, 1, tzinfo=_dt.UTC) - _EPOCH) // _MILLISECOND
_MOST: Final = (_dt.datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=_dt.UTC) - _EPOCH) // _MILLISECOND
#: The largest integer a double holds exactly.
_EXACT_DOUBLE: Final = 2**53


class EpochMillisCodec(Codec[_dt.datetime]):
    """Datetimes stored as 64-bit integers of milliseconds since 1970-01-01 in UTC, rather than as BSON dates.

    For collections whose documents other programs wrote with timestamps as numbers
    (``Date.now()`` in JavaScript, ``System.currentTimeMillis()`` in Java). The field holds
    ``datetime`` values, aware and in UTC, as a ``datetime`` field does; conditions and sorts
    compare the stored integers, so ``Event.at >= since`` sends ``{"at": {"$gte": <milliseconds>}}``.

    The conversion is exact: a datetime with microseconds that are not whole milliseconds, or
    without a time zone, is refused rather than rounded (where it is assigned, and in the values of
    conditions and update actions, which the field checks the same way: take "now" from
    :meth:`now`, rather than ``datetime.now(UTC)``), and so is a stored number that is not a whole count of
    milliseconds within the years 1 to 9999. A read takes 32- and 64-bit integers,
    and doubles that hold a whole number exactly (as JavaScript's drivers store large numbers);
    a write stores a 64-bit integer. ``bsonic.created_at()`` and ``bsonic.updated_at()`` take it
    (``codec=``); a TTL index does not, since MongoDB expires documents only by BSON dates.

    Example::

        class Event(bsonic.Model, collection="events"):
            at: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=bsonic.EpochMillisCodec())
            updated: Attr[datetime] = bsonic.updated_at(codec=bsonic.EpochMillisCodec())


        recent = Event.find(client, Event.at >= bsonic.EpochMillisCodec.now() - timedelta(hours=1))
    """

    @staticmethod
    def now() -> _dt.datetime:
        """The time now in UTC, truncated to whole milliseconds: what a field of epoch milliseconds takes.

        ``datetime.now(UTC)`` nearly always has microseconds, which the codec refuses rather than
        rounds. This is the default of such a field (``default_factory=bsonic.EpochMillisCodec.now``)
        and the bound of a condition on it (``Event.at >= bsonic.EpochMillisCodec.now() - timedelta(hours=1)``).
        ``bsonic.created_at()`` and ``bsonic.updated_at()`` take their time to the millisecond already.
        """
        now = _dt.datetime.now(_dt.UTC)
        return now.replace(microsecond=now.microsecond - now.microsecond % 1000)

    @override
    def validate(self, value: Any) -> _dt.datetime:
        """Takes an aware ``datetime`` of whole milliseconds, and returns it in UTC."""
        if not isinstance(value, _dt.datetime):
            raise ValueError(f"expected datetime, got {type(value).__name__}")  # noqa: TRY004 - codecs raise ValueError
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "datetimes must be aware (have a time zone), such as datetime.now(UTC): epoch milliseconds count "
                "from a time in UTC, and a naive datetime does not say which time it is"
            )
        if value.tzinfo is not _dt.UTC:
            try:
                value = value.astimezone(_dt.UTC)
            except OverflowError:
                raise ValueError("is outside the years 1 to 9999 in UTC, which Python's datetime holds") from None
        if value.microsecond % 1000:  # in UTC: a time zone's offset may have microseconds too
            raise ValueError(
                "has microseconds that milliseconds cannot hold: round it to the millisecond first "
                "(value.replace(microsecond=value.microsecond // 1000 * 1000))"
            )
        return value

    @override
    def encode(self, value: _dt.datetime) -> Int64:
        """The milliseconds since the epoch, as a 64-bit integer."""
        return Int64((self.validate(value) - _EPOCH) // _MILLISECOND)

    @override
    def decode(self, value: Any) -> _dt.datetime:
        """The datetime (in UTC) of a stored count of milliseconds."""
        if type(value) is float:
            if not value.is_integer() or abs(value) > _EXACT_DOUBLE:
                raise ValueError("a double that is not a whole number of milliseconds")
            value = int(value)
        elif not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"expected an integer of milliseconds, got {type(value).__name__}")
        if not _LEAST <= value <= _MOST:
            raise ValueError("milliseconds outside the years 1 to 9999, which Python's datetime holds")
        return _EPOCH + _dt.timedelta(milliseconds=value)

    @override
    def describe(self) -> str:
        """``datetime (epoch milliseconds)``."""
        return "datetime (epoch milliseconds)"

    def __repr__(self) -> str:
        return "EpochMillisCodec()"

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self)

    def __hash__(self) -> int:
        return hash(type(self))


# ---- codecs of types ----------------------------------------------------------------------------

#: The codecs that :func:`register_codec` registered, by class: module state, the third after the
#: default client and the cache of delete rules (ADR 0040). A single reference that each
#: registration replaces with a new mapping, never changed in place, so that a lookup on another
#: thread sees the old mapping or the new one, whole.
_registered: Mapping[type, Codec[Any]] = {}
#: Registrations take turns (without the GIL, two at once would each replace the mapping).
_REGISTERING: Final = threading.Lock()
_MISSING: Final = object()


def _lookup(cls: type) -> Codec[Any] | None:
    """The codec of the class ``cls`` as declared: its own or registered one, else its nearest base's."""
    registered = _registered
    for klass in type.__getattribute__(cls, "__mro__"):
        own = type.__getattribute__(klass, "__dict__").get("__bsonic_codec__", _MISSING)
        if own is not _MISSING:
            return own
        codec = registered.get(klass)
        if codec is not None:
            return codec
    return None


def type_codec(cls: type) -> Codec[Any] | None:
    """The codec of the class ``cls``: its own ``__bsonic_codec__`` or registered one, else its nearest base's.

    A class that declares ``__bsonic_codec__ = None`` has none (nor its subclasses, unless they
    declare one). Model classes call this as they resolve their fields.

    Raises:
        TypeError: The class is one that bsonic stores itself (a ``str`` subclass, an ``Enum``, a
            document class, ...), which a codec of its type would store in two ways.
    """
    codec = _lookup(cls)
    if codec is None:
        return None
    stored = _stored_by_bsonic(cls)
    if stored is not None:
        raise TypeError(
            f"{cls.__name__} has a codec of its type, but bsonic stores {stored} values itself, and would store them "
            f"in two ways (as {stored} in documents without a model); drop its __bsonic_codec__, and give the fields "
            "that need another form field(codec=...)"
        )
    return codec


#: Of the classes bsonic stores itself, those whose values reach :func:`encoding_codec`: the Rust
#: encoder stores (or refuses with a message of its own) every other one before it asks, except
#: pydantic models, which :func:`_reaching` adds (pydantic may not be imported).
_REACHING: Final = (enum.Enum, _dt.timedelta)


def _reaching(cls: type) -> bool:
    """Whether ``cls`` is one of the classes bsonic stores itself that the Rust encoder asks about."""
    if issubclass(cls, _REACHING):
        return True
    pydantic = sys.modules.get("pydantic")
    return pydantic is not None and issubclass(cls, pydantic.BaseModel)  # an embedded document, without a plan


def encoding_codec(cls: type) -> Codec[Any] | None:
    """:func:`type_codec` for the Rust encoder, which calls it for each value it would otherwise refuse.

    It runs once per value (a bulk insert, a long ``$in`` list), so it checks only the classes
    bsonic stores itself that the encoder has not stored already.

    Raises:
        TypeError: As :func:`type_codec`.
    """
    codec = _lookup(cls)
    if codec is not None and _reaching(cls):
        return type_codec(cls)  # raises, naming what bsonic stores it as
    return codec


def register_codec[T](cls: type[T], codec: Codec[T]) -> None:
    """Stores the values of ``cls`` with ``codec`` wherever they appear: for a class the application does not own.

    A class of the application's own declares its codec on itself instead
    (``__bsonic_codec__ = MoneyCodec()``), which needs no registration. Either way, every field
    of that type (native and pydantic models, at any depth: lists, sets, dicts, embedded
    documents, unions, ``| None``) stores its values with the codec, unless the field gives its
    own (``field(codec=...)``); conditions and update actions encode their values with it; and
    the documents of the dict-level API (``client.collection(...)``'s writes and filters,
    :func:`bsonic.raw_filter`, pipeline stages, :func:`bsonic.F` paths) encode instances of the
    class with it rather than refuse them. Reads of plain documents stay as stored. Subclasses of
    ``cls`` take its codec too, unless they have one of their own.

    Register as the application starts, before the model classes that hold the type are
    created (in the module that defines or imports the type for the application, which the
    models' modules import): model classes resolve how they store their fields when they are
    created.

    Example::

        bsonic.register_codec(pendulum.DateTime, PendulumCodec())

    Raises:
        TypeError: ``cls`` is not a class, or one that bsonic stores itself (``str`` and its
            subclasses, ``Enum`` s, documents, ...); ``codec`` lacks ``validate()``, ``encode()``
            or ``decode()``; ``cls`` declares ``__bsonic_codec__``, or has another codec
            registered already (the same codec again, or an instance of its class with the same
            attributes, as a module imported twice or reloaded registers, is a no-op); or a
            model class created before stores a field of the type (or of a subclass) in another
            way.
    """
    global _registered  # the registry of codecs of types, on purpose (AGENTS.md, ADR 0040)
    if not isinstance(cls, type):
        raise TypeError(f"register_codec() takes a class, got {type(cls).__name__}")
    name = cls.__name__
    for method in ("validate", "encode", "decode"):
        if not callable(getattr(codec, method, None)):
            raise TypeError(
                f"register_codec({name}, ...): a codec needs validate(), encode() and decode() (see bsonic.Codec)"
            )
    stored = _stored_by_bsonic(cls)
    if stored is not None:
        raise TypeError(
            f"register_codec({name}, ...): bsonic stores {stored} values itself (as {stored} in documents without a "
            "model too); give the fields that need another form field(codec=...)"
        )
    if "__bsonic_codec__" in type.__getattribute__(cls, "__dict__"):
        raise TypeError(f"register_codec({name}, ...): {name} declares its own codec (__bsonic_codec__)")
    from bsonic._schema import _BUILD_LOCK

    # No schema is built while the registry changes: a model class built meanwhile would resolve the type
    # without the codec, and _resolved_elsewhere() would not see it yet.
    with _REGISTERING, _BUILD_LOCK:
        found = _registered.get(cls)
        if found is not None:
            if _same_codec(found, codec):
                return  # the same registration again (a module imported twice, or reloaded)
            raise TypeError(
                f"register_codec({name}, ...): {name} has a codec registered already ({found!r}); a type's codec is "
                "declared once, since documents already written hold its form"
            )
        used = _resolved_elsewhere(cls)
        if used:
            raise TypeError(
                f"register_codec({name}, ...): {', '.join(used)} stores {name} values in another way, since its class "
                f"was created before this registration; register the codec before the model classes that hold "
                f"{name} are created (when the application starts, in a module that their modules import)"
            )
        _registered = {**_registered, cls: codec}


def _same_codec(found: Codec[Any], codec: Codec[Any]) -> bool:
    """Whether ``codec`` is the codec registered already, made again: by a module imported twice, or reloaded.

    Either object, or one equal to it, or an instance of the same class (or of a class of the same
    module and name: a reload or a second import makes a new class) with the same attributes. Two
    classes that a function makes (``make_codec.<locals>.C``) share a name, but each may keep its
    own settings in a closure: they are different codecs.
    """
    if found is codec or found == codec:
        return True
    old, new = type(found), type(codec)
    if old is not new and (
        (old.__module__, old.__qualname__) != (new.__module__, new.__qualname__) or "<locals>" in new.__qualname__
    ):
        return False
    try:
        return _attributes(found) == _attributes(codec)
    except Exception:  # noqa: BLE001 - attributes that cannot be compared are not the same
        return False


def _attributes(codec: object) -> dict[str, Any]:
    """The attributes of an instance: its ``__dict__`` and its slots."""
    found: dict[str, Any] = dict(getattr(codec, "__dict__", {}))
    for cls in type(codec).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        for slot in (slots,) if isinstance(slots, str) else slots:
            if slot in ("__dict__", "__weakref__"):
                continue
            name = _mangled(cls, slot)
            if hasattr(codec, name):
                found[name] = getattr(codec, name)
    return found


def _mangled(cls: type, name: str) -> str:
    """The name a private attribute (``__fmt``) of ``cls`` is stored under (``_C__fmt``), as Python mangles it."""
    owner = cls.__name__.lstrip("_")
    if name.startswith("__") and not name.endswith("__") and owner:
        return f"_{owner}{name}"
    return name


def _stored_by_bsonic(cls: type) -> str | None:
    """What bsonic stores the values of ``cls`` as without a codec (``"str"``), or ``None`` for other classes."""
    import decimal
    import re

    from bsonic._core import EncodedValue, RawDocument, Ref
    from bsonic._schema import _is_document_class
    from bsonic.models import Document, _Persistence
    from bsonic.types import Code, MaxKey, MinKey, ObjectId, Regex, Timestamp

    if cls is object:
        return "every"
    if _is_document_class(cls) or issubclass(cls, (Document, _Persistence)):
        return "document"
    for base, stored in (
        (enum.Enum, "Enum"),
        (bool, "bool"),
        (int, "int"),
        (float, "float"),
        (str, "str"),
        ((bytes, bytearray, memoryview), "bytes"),
        (Mapping, "dict"),
        ((list, tuple, set, frozenset), "list"),
        (_dt.date, "datetime"),
        (_dt.timedelta, "timedelta"),
        (decimal.Decimal, "Decimal"),
        (uuid.UUID, "UUID"),
        ((re.Pattern, Regex), "regular expression"),
        ((ObjectId, Binary, Timestamp, Code, MinKey, MaxKey, Ref, EncodedValue, RawDocument), cls.__name__),
        (type(None), "None"),
    ):
        if issubclass(cls, base):
            return stored
    return None


def _resolved_elsewhere(cls: type) -> list[str]:
    """The fields of model classes created so far whose stored form a codec of ``cls`` would change.

    That is a field whose type is ``cls`` or a subclass, stored without a codec of its own field:
    as pydantic dumps it, or with the codec of a base of ``cls``.
    """
    from bsonic._schema import kind_classes

    found: list[str] = []
    seen: set[type] = set()
    for model in _planned_classes():
        for owner, field, held in kind_classes(model, seen):
            if issubclass(held, cls) and not _keeps_its_codec(held, cls):
                found.append(f"{owner.__name__}.{field}")
    return found


def _planned_classes() -> Iterator[type]:
    """Every class whose schema is built: models, embedded documents, and pydantic models that bsonic planned.

    An embedded document (or a plain pydantic model) is planned on its own too, before any model
    holds it: by a projection (``find().project(Inner)``), or by its own use.
    """
    from bsonic.models import Document

    roots: list[type] = [Document]
    pydantic = sys.modules.get("pydantic")
    if pydantic is not None:
        roots.append(pydantic.BaseModel)
    visited: set[type] = set()
    pending = list(roots)
    while pending:
        klass = pending.pop()
        if klass in visited:
            continue
        visited.add(klass)
        if type.__getattribute__(klass, "__dict__").get("__bsonic_schema__") is not None:
            yield klass
        pending.extend(type.__subclasses__(klass))


def _keeps_its_codec(held: type, cls: type) -> bool:
    """Whether a subclass ``held`` of ``cls`` has a codec (its own or a closer base's) that wins over one of ``cls``."""
    registered = _registered
    for klass in type.__getattribute__(held, "__mro__"):
        if klass is cls:
            return False
        if "__bsonic_codec__" in type.__getattribute__(klass, "__dict__") or klass in registered:
            return True  # (``__bsonic_codec__ = None`` too: the class keeps having none)
    return False
