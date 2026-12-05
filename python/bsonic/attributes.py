"""Field specifiers: how a model declares its fields' defaults and options.

Annotate each field of a :class:`bsonic.Model` (or :class:`bsonic.Document`) with ``Attr[T]``, and
configure it with a field specifier::

    class User(bsonic.Model, collection="users"):
        email: Attr[str] = field(unique=True, validators=(str.lower,))
        name: Attr[str] = field(min_length=1)
        age: Attr[int | None] = field(default=None, ge=0)
        tags: Attr[list[str]] = field(default_factory=list)
        created_at: Attr[datetime] = bsonic.created_at()
        version: Attr[str] = bsonic.version()

Type checkers then know the constructor (``User(email=..., name=...)``), the values on instances
(``user.age`` is ``int | None``) and the paths on the class (``User.age``). Defaults go in
``field(default=...)``: a bare ``= 0`` works at runtime, but type checkers reject it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from bsonic.codecs import Codec

__all__ = [
    "MISSING",
    "TTL",
    "CreatedAt",
    "FieldInfo",
    "Id",
    "Indexed",
    "StoredName",
    "Unique",
    "UpdatedAt",
    "UseCodec",
    "Version",
    "created_at",
    "field",
    "id_field",
    "ttl",
    "updated_at",
    "version",
]


class _Missing:
    """The type of :data:`MISSING`."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


#: No value given (a field without a default, an option left out).
MISSING: Final[Any] = _Missing()

#: What a field is to bsonic: a plain field, the id, a value bsonic sets on writes, or the date
#: that expires the document.
type Role = Literal["id", "created_at", "updated_at", "version", "ttl"]


class FieldInfo:
    """What a field specifier declares: the field's default and options.

    The model's class holds it only while it is being created; its schema keeps the options.
    """

    __slots__ = (
        "codec",
        "default",
        "default_factory",
        "description",
        "discriminator",
        "ge",
        "gt",
        "immutable",
        "index",
        "init",
        "le",
        "lt",
        "max_length",
        "min_length",
        "pattern",
        "read_names",
        "repr",
        "role",
        "secret",
        "stored_name",
        "unique",
        "validators",
    )

    def __init__(
        self,
        *,
        default: Any = MISSING,
        default_factory: Callable[[], Any] | None = None,
        stored_name: str | None = None,
        read_names: Sequence[str] = (),
        codec: Codec[Any] | None = None,
        unique: bool = False,
        index: bool = False,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | None = None,
        ge: Any = None,
        gt: Any = None,
        le: Any = None,
        lt: Any = None,
        validators: Sequence[Callable[[Any], Any]] = (),
        immutable: bool = False,
        secret: bool = False,
        discriminator: str | None = None,
        description: str | None = None,
        repr: bool = True,
        role: Role | None = None,
        init: bool = True,
    ) -> None:
        if default is not MISSING and default_factory is not None:
            raise TypeError("a field takes default= or default_factory=, not both")
        if default_factory is not None and not callable(default_factory):
            raise TypeError(f"default_factory must be callable, got {type(default_factory).__name__}")
        if stored_name is not None and (not isinstance(stored_name, str) or not stored_name):
            raise TypeError(f"stored_name must be a non-empty str, got {stored_name!r}")
        if isinstance(read_names, str):
            raise TypeError(f"read_names must be a sequence of names, got a str: read_names=({read_names!r},)")
        if not all(callable(validator) for validator in validators):
            raise TypeError("validators must be callables (value -> value, raising ValueError)")
        for name, bound in (("min_length", min_length), ("max_length", max_length)):
            if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool) or bound < 0):
                raise TypeError(f"{name} must be a non-negative int, got {bound!r}")
        if pattern is not None and not isinstance(pattern, str):
            raise TypeError(f"pattern must be a str, got {type(pattern).__name__}")
        self.default = default
        self.default_factory = default_factory
        self.stored_name = stored_name
        self.read_names = tuple(read_names)
        self.codec = codec
        self.unique = unique
        self.index = index
        self.min_length = min_length
        self.max_length = max_length
        self.pattern = pattern
        self.ge = ge
        self.gt = gt
        self.le = le
        self.lt = lt
        self.validators = tuple(validators)
        self.immutable = immutable
        self.secret = secret
        self.discriminator = discriminator
        self.description = description
        self.repr = repr
        self.role: Role | None = role
        self.init = init

    @property
    def has_default(self) -> bool:
        """Whether the constructor may leave the field out."""
        return self.default is not MISSING or self.default_factory is not None

    def __repr__(self) -> str:
        options = ", ".join(
            f"{name}={getattr(self, name)!r}"
            for name in self.__slots__
            if getattr(self, name) not in (None, False, (), MISSING) and name != "repr"
        )
        return f"FieldInfo({options})"


def field(
    *,
    default: Any = MISSING,
    default_factory: Callable[[], Any] | None = None,
    stored_name: str | None = None,
    read_names: Sequence[str] = (),
    codec: Codec[Any] | None = None,
    unique: bool = False,
    index: bool = False,
    min_length: int | None = None,
    max_length: int | None = None,
    pattern: str | None = None,
    ge: Any = None,
    gt: Any = None,
    le: Any = None,
    lt: Any = None,
    validators: Sequence[Callable[[Any], Any]] = (),
    immutable: bool = False,
    secret: bool = False,
    discriminator: str | None = None,
    description: str | None = None,
    repr: bool = True,
) -> Any:
    """Declares a field of a model or an embedded document.

    Args:
        default: The value when the constructor gets none, and when a stored document lacks the
            field. Each instance gets its own copy of a mutable one (a list, a dict, a document).
        default_factory: Creates the value when none is given (``list``, ``uuid4``, ...).
        stored_name: The key the field is stored under (default: its name). It cannot be empty,
            start with ``$`` or contain ``.``. ``"_id"`` makes the field the model's id (as
            :func:`id_field` does).
        read_names: Keys the field was stored under before a rename: a document without the
            field's key reads it from the first of them it has, and ``save()`` moves it.
        codec: How the value is stored, for a type bsonic does not store itself
            (:class:`bsonic.Codec`).
        unique: No two documents may have the same value (a unique index, created by
            ``client.ensure_indexes()``).
        index: Index the field (``ensure_indexes()`` creates it).
        min_length: The least length of strings, bytes, lists, sets and dicts.
        max_length: The greatest length.
        pattern: A regular expression that strings must match as a whole.
        ge: Values must be greater than or equal to this.
        gt: Values must be greater than this.
        le: Values must be less than or equal to this.
        lt: Values must be less than this.
        validators: Callables ``value -> value`` that check (and may normalize) a value, raising
            ``ValueError`` for an invalid one (``validators=(str.lower,)``).
        immutable: The value cannot change once stored: a write of a loaded instance whose value
            changed, and an update of it, raise ``ValueError``.
        secret: Keep the value out of ``repr()``, and out of the reprs of conditions, updates,
            queries and change descriptions (``<secret>``). Page cursors and ``bsonic.path()``
            refuse the field, and embedded documents that hold it.
        discriminator: For a union of embedded documents: the field whose ``Literal`` value tells
            which class a stored document is (``field(discriminator="kind")``). Without it, the
            one field that every member declares as a ``Literal`` of a value of its own is.
        description: Documentation of the field.
        repr: Show the field in ``repr()``.

    Returns:
        The declaration (type checkers see the field's type).
    """
    return FieldInfo(
        default=default,
        default_factory=default_factory,
        stored_name=stored_name,
        read_names=read_names,
        codec=codec,
        unique=unique,
        index=index,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
        ge=ge,
        gt=gt,
        le=le,
        lt=lt,
        validators=validators,
        immutable=immutable,
        secret=secret,
        discriminator=discriminator,
        description=description,
        repr=repr,
    )


def id_field(
    *,
    default: Any = MISSING,
    default_factory: Callable[[], Any] | None = None,
    codec: Codec[Any] | None = None,
    min_length: int | None = None,
    max_length: int | None = None,
    pattern: str | None = None,
    validators: Sequence[Callable[[Any], Any]] = (),
    description: str | None = None,
) -> Any:
    """Declares a model's id: the field, stored as ``_id``, that ``get()`` and every write find documents by.

    ``bsonic.Model`` declares ``id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=
    bsonic.ObjectId)``; a model redeclares it for another type, or declares another field the id
    (``slug: Attr[str] = bsonic.id_field()``), and then has no field ``id``: a field named ``id``
    that it declares is an ordinary one. Without a default, the id is required in the constructor
    (a natural key). An id cannot change once stored, and cannot be a list, a tuple or a set
    (MongoDB refuses arrays as ``_id``). A model has one id.

    Example::

        class Country(bsonic.Model, collection="countries"):
            id: Attr[str] = bsonic.id_field()  # "SE", "NO", ...


        class Product(bsonic.Model, collection="products"):
            sku: Attr[str] = bsonic.id_field()  # Product.get(client, "lamp-01"); Product.sku == ... is _id

    Returns:
        The declaration (type checkers see the field's type).
    """
    return FieldInfo(
        default=default,
        default_factory=default_factory,
        stored_name="_id",
        codec=codec,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
        validators=validators,
        immutable=True,
        description=description,
        role="id",
    )


def created_at(
    *,
    init: Literal[False] = False,
    stored_name: str | None = None,
    codec: Codec[datetime] | None = None,
    description: str | None = None,
) -> Any:
    """Declares a ``datetime`` that bsonic sets when the document is first written.

    It is not passed to the constructor, and reading it before the first write raises
    :class:`bsonic.FieldNotLoadedError`. The time is the client's, truncated to the millisecond,
    and one write gives ``created_at`` and ``updated_at`` the same time.

    Args:
        init: Ignored at runtime (type checkers read it).
        stored_name: The key the field is stored under.
        codec: ``bsonic.EpochMillisCodec()`` stores it as epoch milliseconds (a 64-bit integer)
            rather than a BSON date; it takes no other codec.
        description: Documentation of the field.

    Returns:
        The declaration (type checkers see the field's type).
    """
    del init
    return FieldInfo(stored_name=stored_name, codec=codec, description=description, role="created_at", init=False)


def updated_at(
    *,
    init: Literal[False] = False,
    stored_name: str | None = None,
    codec: Codec[datetime] | None = None,
    description: str | None = None,
) -> Any:
    """Declares a ``datetime`` that bsonic sets on every write; see :func:`created_at`.

    Returns:
        The declaration (type checkers see the field's type).
    """
    del init
    return FieldInfo(stored_name=stored_name, codec=codec, description=description, role="updated_at", init=False)


def version(*, init: Literal[False] = False, stored_name: str | None = None, description: str | None = None) -> Any:
    """Declares a version for optimistic locking: a random token (``str``) that every write replaces.

    ``save()``, ``update()`` and ``delete()`` of a loaded instance write only if the stored version
    is still the one the instance read; otherwise they raise ``VersionConflictError``. A token
    never repeats, so an instance read before the document was replaced, or deleted and created
    again, never matches it. Declare the field ``Attr[str]``.

    Returns:
        The declaration (type checkers see the field's type).
    """
    del init
    return FieldInfo(stored_name=stored_name, description=description, role="version", init=False)


def ttl(
    *,
    default: Any = MISSING,
    default_factory: Callable[[], Any] | None = None,
    stored_name: str | None = None,
    description: str | None = None,
) -> Any:
    """Declares the date that expires the document: MongoDB deletes it once the date has passed.

    ``client.ensure_indexes()`` creates the TTL index (``expireAfterSeconds: 0``). MongoDB deletes
    expired documents in a task that runs every 60 seconds, so reads may still return one for a
    while. A document whose field is ``None`` never expires:
    ``expires_at: Attr[datetime | None] = bsonic.ttl(default=None)``.

    Returns:
        The declaration (type checkers see the field's type).
    """
    return FieldInfo(
        default=default, default_factory=default_factory, stored_name=stored_name, description=description, role="ttl"
    )


# ---- markers of pydantic models ---------------------------------------------------------------
#
# A bsonic.PydanticModel declares its fields as pydantic does, and gives them bsonic's options
# with these markers in Annotated[...]. They need no pydantic, which ignores them.


@dataclass(frozen=True, slots=True)
class Id:
    """Marks the id of a pydantic model, stored as ``_id`` (as :func:`id_field` declares it).

    ``bsonic.PydanticModel`` declares an ``ObjectId`` field ``id``; a model redeclares it for
    another type, or marks another field the id, and then has no field ``id`` (a field named
    ``id`` that it declares is an ordinary one)::

        class Country(bsonic.PydanticModel, collection="countries"):
            id: Annotated[str, bsonic.Id()]  # a natural key: required


        class Account(bsonic.PydanticModel, collection="accounts"):
            internal_id: Annotated[ObjectId, bsonic.Id()] = Field(default_factory=ObjectId)
            id: Annotated[str, bsonic.Unique()] = Field()  # the application's id
    """


@dataclass(frozen=True, slots=True)
class Unique:
    """Marks a field of a pydantic model whose values are unique: a unique index (``field(unique=True)``)."""


@dataclass(frozen=True, slots=True)
class Indexed:
    """Marks a field of a pydantic model that has an index of its own (``field(index=True)``)."""


@dataclass(frozen=True, slots=True)
class StoredName:
    """The key a field of a pydantic model is stored under (``field(stored_name=..., read_names=...)``).

    Pydantic's aliases name a field in its input and output (an API's JSON); the stored name
    names it in documents, filters, updates and indexes. ``StoredName("_id")`` makes the field the
    model's id (as :class:`Id` does).

    Attributes:
        name: The stored key.
        read_names: Keys the field had before a rename, read when ``name`` is missing.
    """

    name: str
    read_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CreatedAt:
    """Marks a ``datetime | None`` field of a pydantic model that bsonic sets when it creates (:func:`created_at`)."""


@dataclass(frozen=True, slots=True)
class UpdatedAt:
    """Marks a ``datetime | None`` field of a pydantic model that bsonic sets on every write (:func:`updated_at`)."""


@dataclass(frozen=True, slots=True)
class Version:
    """Marks a ``str | None`` field of a pydantic model that holds its version (:func:`version`)."""


@dataclass(frozen=True, slots=True)
class TTL:
    """Marks the ``datetime`` (or ``datetime | None``) that expires a pydantic model's document (:func:`ttl`)."""


@dataclass(frozen=True, slots=True)
class UseCodec:
    """Stores a field of a pydantic model with a :class:`bsonic.Codec` (``field(codec=...)``).

    Pydantic still validates the field's values as its type says; the codec says how bsonic
    stores and reads them.

    Attributes:
        codec: The codec.
    """

    codec: Codec[Any]
