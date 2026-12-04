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
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from bsonic.types import Binary

__all__ = ["Codec", "UUIDCodec"]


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

        Raises:
            ValueError: The stored value cannot be read (``DocumentDecodeError`` names the field).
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
