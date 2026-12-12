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

import enum
import functools
import inspect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, cast, overload, override

from bsonic.codecs import Codec  # noqa: TC001 - typing.get_type_hints() reads it (#533)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from bsonic.expressions import Attr

__all__ = [
    "MISSING",
    "TTL",
    "ChosenBy",
    "CreatedAt",
    "FieldInfo",
    "Id",
    "Indexed",
    "OnDelete",
    "OnDeleteRule",
    "OwnsFiles",
    "StoreNone",
    "Stored",
    "StoredName",
    "Unique",
    "UpdatedAt",
    "UseCodec",
    "Version",
    "created_at",
    "field",
    "id_field",
    "stored",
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

#: What a delete of a document that a reference points to does to the documents that hold the
#: reference (``field(on_delete=...)``, ADR 0038): ``"ignore"`` (the default) leaves them, ``"cascade"``
#: deletes them, ``"nullify"`` sets the field to ``None``, ``"pull"`` removes the reference from a
#: list, and ``"deny"`` refuses the delete while one holds it.
type OnDeleteRule = Literal["ignore", "cascade", "nullify", "deny", "pull"]

#: The values of :data:`OnDeleteRule`.
ON_DELETE: Final = ("ignore", "cascade", "nullify", "deny", "pull")


#: What ``default_factory=`` takes: a callable without parameters (``list``, ``uuid4``), or one with
#: one, which gets a dict of the validated values of the fields declared before the field.
type DefaultFactory = Callable[[], Any] | Callable[[dict[str, Any]], Any]


def factory_takes_values(factory: Callable[..., Any]) -> bool:
    """Whether a ``default_factory`` takes the values of the earlier fields: it has one required positional parameter.

    Factories without a required parameter (``list``, ``uuid4``, ``datetime.now``, classes whose
    parameters all have defaults) and those whose signature Python cannot read (most builtins) are
    called without arguments, as before.

    Raises:
        TypeError: The factory has more required parameters, or one that is keyword-only.
    """
    try:
        parameters = list(inspect.signature(factory).parameters.values())
    except (ValueError, TypeError):
        return False
    required = [
        parameter
        for parameter in parameters
        if parameter.default is inspect.Parameter.empty
        and parameter.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if not required:
        return False
    if len(required) == 1 and required[0].kind is not inspect.Parameter.KEYWORD_ONLY:
        return True
    raise TypeError(
        f"default_factory takes no parameters, or one that gets a dict of the values of the fields before this one "
        f"(lambda values: values['start'] + timedelta(days=1)); {getattr(factory, '__name__', factory)!r} requires "
        f"{', '.join(parameter.name for parameter in required)}"
    )


def check_subtype(subtype: int | Iterable[int] | None) -> tuple[int, ...] | None:
    """The binary subtypes of ``subtype=``, as a tuple (``None``: any).

    Raises:
        TypeError: Not an int from 0 to 255, or several of them.
    """
    if subtype is None:
        return None
    items = (subtype,) if isinstance(subtype, int) else tuple(subtype) if not isinstance(subtype, str) else ()
    if not items or not all(
        isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= 255 for item in items
    ):
        raise TypeError(f"subtype must be an int from 0 to 255, or several of them, got {subtype!r}")
    return items


def check_on_delete(value: object, where: str) -> OnDeleteRule:
    """``value`` as a delete rule, or ``TypeError`` naming ``where`` (``field()``, ``bsonic.OnDelete()``)."""
    if not isinstance(value, str) or value not in ON_DELETE:
        raise TypeError(f"{where} takes one of {', '.join(map(repr, ON_DELETE))}, got {value!r}")
    return cast("OnDeleteRule", value)


def check_owns_files(value: object, where: str) -> str | None:
    """``value`` as the logical name of a GridFS bucket, or ``None``.

    Raises:
        TypeError: Not a str.
        ValueError: A name that names no bucket's collections (empty, ``$``, a NUL, ``system.``).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(
            f"{where} takes the logical name of a GridFS bucket (client.gridfs(name)'s), got {type(value).__name__}"
        )
    if not value or "$" in value or "\0" in value or value.startswith("system."):
        raise ValueError(
            f"{where} takes the logical name of a GridFS bucket, whose collections are <name>.files and "
            f"<name>.chunks, got {value!r}"
        )
    return value


#: What a field is to bsonic: a plain field, the id, a value bsonic sets on writes, the date that
#: expires the document, or a value a property computes, stored on writes (:func:`stored`).
type Role = Literal["id", "created_at", "updated_at", "version", "ttl", "computed"]


class FieldInfo:
    """What a field specifier declares: the field's default and options.

    The model's class holds it only while it is being created; its schema keeps the options.
    """

    __slots__ = (
        "chosen_by",
        "codec",
        "default",
        "default_factory",
        "description",
        "discriminator",
        "factory_values",
        "ge",
        "gt",
        "immutable",
        "index",
        "init",
        "le",
        "lt",
        "max_length",
        "min_length",
        "on_delete",
        "on_delete_hooks",
        "owns_files",
        "pattern",
        "read_names",
        "repr",
        "role",
        "secret",
        "store_none",
        "stored_name",
        "subtype",
        "unique",
        "validators",
    )

    def __init__(
        self,
        *,
        default: Any = MISSING,
        default_factory: DefaultFactory | None = None,
        stored_name: str | None = None,
        read_names: Sequence[str] = (),
        codec: Codec[Any] | None = None,
        unique: bool = False,
        index: bool = False,
        min_length: int | None = None,
        max_length: int | None = None,
        subtype: int | Iterable[int] | None = None,
        pattern: str | None = None,
        ge: Any = None,
        gt: Any = None,
        le: Any = None,
        lt: Any = None,
        validators: Sequence[Callable[[Any], Any]] = (),
        immutable: bool = False,
        secret: bool = False,
        discriminator: str | Callable[[dict[str, Any]], type | None] | None = None,
        chosen_by: tuple[str, Mapping[Any, type]] | None = None,
        description: str | None = None,
        repr: bool = True,
        role: Role | None = None,
        init: bool = True,
        on_delete: OnDeleteRule = "ignore",
        hooks: bool = False,
        owns_files: str | None = None,
        store_none: bool | None = None,
    ) -> None:
        if not isinstance(hooks, bool):
            raise TypeError(f"hooks= takes True or False, not {hooks!r}")
        if store_none is not None and not isinstance(store_none, bool):
            raise TypeError(f"store_none must be a bool, got {store_none!r}")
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
        if chosen_by is not None:
            chosen_by = check_chosen_by(chosen_by, "chosen_by=")
        self.default = default
        self.default_factory = default_factory
        #: Whether the factory takes the values of the fields before the field (one parameter).
        self.factory_values = default_factory is not None and factory_takes_values(default_factory)
        self.stored_name = stored_name
        self.read_names = tuple(read_names)
        self.codec = codec
        self.unique = unique
        self.index = index
        self.min_length = min_length
        self.max_length = max_length
        self.subtype = check_subtype(subtype)
        self.pattern = pattern
        self.ge = ge
        self.gt = gt
        self.le = le
        self.lt = lt
        self.validators = tuple(validators)
        self.immutable = immutable
        self.secret = secret
        self.discriminator = discriminator
        #: The field of the document that chooses the union's member, and the member of each of its values.
        self.chosen_by = chosen_by
        self.description = description
        self.repr = repr
        self.role: Role | None = role
        self.init = init
        self.on_delete: OnDeleteRule = check_on_delete(on_delete, "on_delete=")
        #: The rule runs the hooks of the documents it deletes or changes (``hooks=True``, ADR 0059).
        self.on_delete_hooks = hooks
        #: The GridFS bucket (its logical name) of the files whose ids the field holds, which a
        #: delete of the document deletes once it is applied (``None``: no files).
        self.owns_files = check_owns_files(owns_files, "owns_files=")
        #: ``False``: a ``None`` leaves the key out; ``True``: stored as null; ``None``: the class's choice.
        self.store_none = store_none

    @property
    def has_default(self) -> bool:
        """Whether the constructor may leave the field out."""
        return self.default is not MISSING or self.default_factory is not None

    def __repr__(self) -> str:
        options = ", ".join(
            f"{name}={getattr(self, name)!r}"
            for name in self.__slots__
            if getattr(self, name) not in (None, False, (), MISSING, "ignore") and name != "repr"
        )
        return f"FieldInfo({options})"


def field(
    *,
    default: Any = MISSING,
    default_factory: DefaultFactory | None = None,
    stored_name: str | None = None,
    read_names: Sequence[str] = (),
    codec: Codec[Any] | None = None,
    unique: bool = False,
    index: bool = False,
    min_length: int | None = None,
    max_length: int | None = None,
    subtype: int | Iterable[int] | None = None,
    pattern: str | None = None,
    ge: Any = None,
    gt: Any = None,
    le: Any = None,
    lt: Any = None,
    validators: Sequence[Callable[[Any], Any]] = (),
    immutable: bool = False,
    secret: bool = False,
    discriminator: str | Callable[[dict[str, Any]], type | None] | None = None,
    chosen_by: tuple[str, Mapping[Any, type]] | None = None,
    description: str | None = None,
    repr: bool = True,
    on_delete: OnDeleteRule = "ignore",
    hooks: bool = False,
    owns_files: str | None = None,
    store_none: bool | None = None,
) -> Any:
    """Declares a field of a model or an embedded document.

    Args:
        default: The value when the constructor gets none, and when a stored document lacks the
            field. Each instance gets its own copy of a mutable one (a list, a dict, a document).
        default_factory: Creates the value when none is given (``list``, ``uuid4``, ...). A
            factory with one parameter gets a dict of the validated values of the fields declared
            before this one (``lambda values: values["start"] + timedelta(days=1)``), as pydantic's
            does; its result is validated like a given value, it is not called when an earlier
            field is invalid, and it also runs for a stored document that lacks the field, from the
            values the document holds.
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
        min_length: The least length of strings, bytes, lists, sets and dicts (of a
            :class:`bsonic.Binary`: its data).
        max_length: The greatest length.
        subtype: For a :class:`bsonic.Binary` field: the binary subtype it accepts (``5`` for MD5
            digests, ``128`` and up for your own), or several (``subtype=(0, 128)``). Reads do not
            check it, as they do not check lengths.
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
            which class a stored document is (``field(discriminator="kind")``), or a function
            that returns the class of a stored document, given it as a dict of its stored names
            and values (``field(discriminator=shape)``: nothing is stored to tell them apart, and
            a write refuses an instance whose document it would read back as another class).
            Without it, the one field that every member declares as a ``Literal`` of a value of
            its own is.
        chosen_by: For a union of embedded documents (``Grid | Stack``, or ``| None``) whose
            member another field of the same document chooses: that field's name and the member
            of each of its values (``field(chosen_by=("layout", {"grid": Grid, "stack":
            Stack}))``). The field is declared before this one, as a ``Literal`` or an enum, each
            of whose values names a member, or as an ``int`` or a ``str``, whose values that
            choose are the mapping's keys (a schema version). Nothing is stored to tell the members apart: a read
            decodes the document as the member the field's stored value names, and a write
            refuses a member that the field's value does not name.
        description: Documentation of the field.
        repr: Show the field in ``repr()``.
        on_delete: For a field of references (``Ref[Author]``, optional, or a list, tuple or set of
            them): what a delete of a document it refers to does to the documents that hold it.
            ``"ignore"`` (the default) leaves the reference dangling; ``"cascade"`` deletes them
            (applying their own rules); ``"nullify"`` sets the field to ``None`` (an optional
            reference); ``"pull"`` removes the reference from the list; ``"deny"`` refuses the
            delete while one holds it (:class:`bsonic.ReferencedError`). Deletes apply the rules in
            a transaction with the delete (see the modeling guide).
        hooks: With ``on_delete="cascade"``, ``"nullify"`` or ``"pull"``: the rule runs the hooks of
            the documents it deletes (``before_delete``, ``after_delete``) or changes
            (``before_update``, ``after_update``), the model's and the client's. It reads those
            documents whole, in the delete's transaction, rather than their ids (see the modeling
            guide for what that costs).
        owns_files: For a model's field of GridFS file ids (``ObjectId``, ``str``, ``int`` or
            ``uuid.UUID``, optional, or a list, tuple or set of them): the logical name of their
            bucket (``client.gridfs(name)``'s, in the model's database). The document owns the
            files: a delete of it by the model layer (cascades of delete rules included) deletes
            them once the delete is applied (after its transaction commits). A file that cannot
            be deleted then is left behind, and a ``gridfs.files_left`` event says so.
        store_none: ``False`` leaves the key out of the stored document while the value is
            ``None`` (an optional field with no default, or ``None`` as its default): ``save()``
            and ``update()`` remove the key, and reads give ``None`` for it. ``True`` stores a
            null, as a class's ``store_none=False`` would otherwise leave out (the default,
            ``None``, takes the class's choice).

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
        subtype=subtype,
        pattern=pattern,
        ge=ge,
        gt=gt,
        le=le,
        lt=lt,
        validators=validators,
        immutable=immutable,
        secret=secret,
        discriminator=discriminator,
        chosen_by=chosen_by,
        description=description,
        repr=repr,
        on_delete=on_delete,
        hooks=hooks,
        owns_files=owns_files,
        store_none=store_none,
    )


def id_field(
    *,
    default: Any = MISSING,
    default_factory: DefaultFactory | None = None,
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
    default_factory: DefaultFactory | None = None,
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


# ---- stored computed fields ----------------------------------------------------------------------


if TYPE_CHECKING:

    class Stored[T]:
        """A property whose value is stored with the document: its path on the class, its value on instances."""

        info: FieldInfo
        name: str
        fget: Callable[[Any], T]

        def __init__(self, fget: Callable[[Any], T], /) -> None: ...
        @overload
        def __get__(self, instance: None, owner: type, /) -> Attr[T]: ...
        @overload
        def __get__(self, instance: object, owner: type | None = None, /) -> T: ...
        def __get__(self, instance: object, owner: type | None = None, /) -> Any: ...

else:

    class Stored(property):
        """A property whose value is stored with the document (see :func:`stored`).

        It computes its value on instances, as a property does, and answers class access with
        the field's path (``Article.slug == "x"``), once the class has one.
        """

        def __init__(self, fget: Callable[[Any], Any], /, info: FieldInfo | None = None) -> None:
            if not callable(fget):
                raise TypeError(f"bsonic.stored decorates a method (def slug(self) -> str), got {fget!r}")
            super().__init__(fget, doc=getattr(fget, "__doc__", None))
            self.info = info if info is not None else FieldInfo(role="computed", init=False)
            self.name: str = getattr(fget, "__name__", "")

        def __set_name__(self, owner: type, name: str) -> None:
            self.name = name

        def __get__(self, instance: object, owner: type | None = None, /) -> Any:
            if instance is None:
                if owner is not None:
                    paths = getattr(owner, "__bsonic_paths__", None)
                    path = paths.get(self.name) if isinstance(paths, dict) else None
                    if path is not None:
                        return path
                return self
            return super().__get__(instance, owner)

        def __set__(self, instance: object, value: object) -> None:
            raise AttributeError(
                f"{type(instance).__name__}.{self.name} is computed by its property, and stored when the document is "
                "written: set the fields it reads"
            )


def _refuse_wrapped_stored(where: str, value: object) -> None:
    """Refuses ``@property`` (or ``functools.cached_property``) over ``@bsonic.stored``.

    ``bsonic.stored`` makes the method a property itself: wrapped in another, the class has no
    stored field, and reading the attribute calls the ``Stored`` object (``TypeError: 'Stored'
    object is not callable``).

    Raises:
        TypeError: ``value`` is a property whose getter is a stored property.
    """
    if isinstance(value, Stored) or not isinstance(value, (property, functools.cached_property)):
        return
    inner = value.fget if isinstance(value, property) else value.func
    if isinstance(inner, Stored):
        raise TypeError(
            f"{where}: @{type(value).__name__} over @bsonic.stored: bsonic.stored makes the method a property itself, "
            "so leave @property out (on a PydanticModel, put @computed_field directly over @bsonic.stored)"
        )


class _StoredDecorator(Protocol):
    """What ``bsonic.stored(...)`` with options returns: the decorator of the method."""

    def __call__[T](self, fget: Callable[[Any], T], /) -> Stored[T]: ...


@overload
def stored[T](fget: Callable[[Any], T], /) -> Stored[T]: ...
@overload
def stored(
    *,
    stored_name: str | None = None,
    unique: bool = False,
    index: bool = False,
    description: str | None = None,
) -> _StoredDecorator: ...
def stored(
    fget: Callable[[Any], Any] | None = None,
    /,
    *,
    stored_name: str | None = None,
    unique: bool = False,
    index: bool = False,
    description: str | None = None,
) -> Any:
    """Makes a method a property whose value is stored with the document: a stored computed field.

    Every write computes it and stores it under its name (or ``stored_name``), so that conditions,
    sorts and indexes reach it (``Article.slug == "x"``, ``bsonic.Index("slug")``); a read does not
    assign the stored value, since the property computes it again. ``save()`` writes it when its
    value changed since the instance was read, which it does when a field it reads changed. On a
    pydantic model, it goes under ``@computed_field``, which keeps it in ``model_dump()`` and the
    JSON schema.

    Example::

        class Article(bsonic.Model, collection="articles"):
            title: Attr[str]

            @bsonic.stored(unique=True)
            def slug(self) -> str:
                return slugify(self.title)


        class Post(bsonic.PydanticModel, collection="posts"):
            title: str

            @computed_field
            @bsonic.stored
            def slug(self) -> str:
                return slugify(self.title)

    The method's return annotation is the field's type, checked and stored as a field of that
    type is. Type checkers see the field's path on the class (``Article.slug`` is ``Attr[str]``)
    and its value on instances; the constructor does not take it, and assigning it raises
    ``AttributeError``.

    Args:
        fget: The method that computes the value (``@bsonic.stored`` without options).
        stored_name: The key it is stored under (default: its name).
        unique: No two documents may have the same value (a unique index).
        index: Index it (``ensure_indexes()`` creates the index).
        description: Documentation of the field.

    Returns:
        The property, or with options a decorator that makes it.
    """
    if stored_name is not None and (not isinstance(stored_name, str) or not stored_name):
        raise TypeError(f"stored_name must be a non-empty str, got {stored_name!r}")
    info = FieldInfo(
        stored_name=stored_name, unique=unique, index=index, description=description, role="computed", init=False
    )
    if fget is not None:
        return Stored(fget, info)  # pyrefly: ignore[bad-argument-count]

    def decorate(method: Callable[[Any], Any], /) -> Any:
        return Stored(method, info)  # pyrefly: ignore[bad-argument-count]

    return decorate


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
class BinaryOptions:
    """The subtype and the length of the data that a :class:`bsonic.Binary` field of a pydantic model accepts.

    The marker of ``field(subtype=..., min_length=..., max_length=...)`` for a field of
    ``bsonic.Binary`` (or ``bsonic.Binary | None``): pydantic validates values with it, and
    ``bsonic.path()`` conditions and updates guard them::

        class Document(bsonic.PydanticModel, collection="documents"):
            digest: Annotated[bsonic.Binary, bsonic.BinaryOptions(subtype=5, min_length=16, max_length=16)]

    Attributes:
        subtype: The binary subtype (0-255), or several of them (``None``: any).
        min_length: The least length of the data.
        max_length: The greatest length of the data.
    """

    subtype: int | Iterable[int] | None = None
    min_length: int | None = None
    max_length: int | None = None

    def __post_init__(self) -> None:
        check_subtype(self.subtype)
        for name in ("min_length", "max_length"):
            bound = getattr(self, name)
            if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool) or bound < 0):
                raise TypeError(f"{name} must be a non-negative int, got {bound!r}")

    @property
    def subtypes(self) -> tuple[int, ...] | None:
        """The subtypes as a tuple."""
        return check_subtype(self.subtype)

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        """Pydantic's schema of the field: its type's, then a check of the subtype and the length."""
        from pydantic_core import core_schema

        from bsonic.types import Binary

        subtypes, least, most = self.subtypes, self.min_length, self.max_length

        def check(value: Any) -> Any:
            if not isinstance(value, Binary):
                return value
            if subtypes is not None and value.subtype not in subtypes:
                shown = " or ".join(str(subtype) for subtype in subtypes)
                raise ValueError(f"must have the binary subtype {shown}, got subtype {value.subtype}")
            if least is not None and len(value.data) < least:
                raise ValueError(f"must have a length of at least {least}")
            if most is not None and len(value.data) > most:
                raise ValueError(f"must have a length of at most {most}")
            return value

        return core_schema.no_info_after_validator_function(check, handler(source))


@dataclass(frozen=True, slots=True)
class OnDelete:
    """What a delete of a referenced document does to the pydantic model's documents that refer to it.

    The marker of ``field(on_delete=...)``, for a field of references (``Ref[Author]``, optional,
    or a list, tuple or set of them)::

        class Book(bsonic.PydanticModel, collection="books"):
            author: Annotated[bsonic.Ref[Author], bsonic.OnDelete("cascade")]
            editor: Annotated[bsonic.Ref[Author] | None, bsonic.OnDelete("nullify")] = None
            notes: Annotated[list[bsonic.Ref[Note]], bsonic.OnDelete("cascade", hooks=True)] = []

    Attributes:
        rule: ``"cascade"``, ``"nullify"``, ``"deny"``, ``"pull"`` or ``"ignore"``.
        hooks: The rule runs the hooks of the documents it deletes or changes (``field(hooks=True)``).
    """

    rule: OnDeleteRule
    hooks: bool = False

    def __post_init__(self) -> None:
        check_on_delete(self.rule, "bsonic.OnDelete()")
        if not isinstance(self.hooks, bool):
            raise TypeError(f"bsonic.OnDelete() takes hooks=True or False, not {self.hooks!r}")


@dataclass(frozen=True, slots=True)
class OwnsFiles:
    """The pydantic model's documents own the GridFS files whose ids the field holds.

    The marker of ``field(owns_files=...)``, for a field of file ids (``ObjectId``, ``str``,
    ``int`` or ``uuid.UUID``, optional, or a list, tuple or set of them)::

        class Attachment(bsonic.PydanticModel, collection="attachments"):
            file_id: Annotated[bsonic.ObjectId, bsonic.OwnsFiles("attachments")]

    A delete of a document by the model layer (cascades of delete rules included) deletes its
    files from the bucket once the delete is applied.

    Attributes:
        bucket: The bucket's logical name (``client.gridfs(name)``'s), in the model's database.
    """

    bucket: str

    def __post_init__(self) -> None:
        check_owns_files(self.bucket, "bsonic.OwnsFiles()")


def check_chosen_by(chosen_by: object, spelled: str) -> tuple[str, Mapping[Any, type]]:
    """``chosen_by``, a field's name and a mapping of its values to classes, as given to ``spelled``.

    Raises:
        TypeError: It is not a name and a non-empty mapping of values to classes.
    """
    if (
        not isinstance(chosen_by, tuple)
        or len(chosen_by) != 2  # pyrefly: ignore[bad-argument-type]
        or not isinstance(chosen_by[0], str)
        or not isinstance(chosen_by[1], Mapping)
    ):
        raise TypeError(
            f'{spelled} takes the name of a field and the member of each of its values: ("layout", {{"grid": Grid, '
            f'"stack": Stack}}), got {chosen_by!r}'
        )
    name, members = cast("tuple[str, Mapping[Any, Any]]", chosen_by)
    if not members:
        raise TypeError(f"{spelled} gives the member of each value of {name}, and gives none")
    for value, member in members.items():
        if not isinstance(member, type):
            raise TypeError(f"{spelled} gives {member!r} for {value!r}, which is not a class of the union")
    return name, dict(members)


def _typed_items(members: Mapping[Any, type]) -> tuple[tuple[type, Any, type], ...]:
    """The items of a ``ChosenBy``'s mapping, in order, each with its key's type."""
    return tuple((type(key), key, member) for key, member in members.items())


@dataclass(frozen=True, slots=True, init=False)
class ChosenBy:
    """The member of a pydantic model's union of embedded models, chosen by another field of the model.

    The marker of ``field(chosen_by=...)``::

        class Page(bsonic.PydanticModel, collection="pages"):
            layout: Literal["grid", "stack"]
            content: Annotated[Grid | Stack, bsonic.ChosenBy("layout", {"grid": Grid, "stack": Stack})]

    The field (``layout``) is declared before the union, as a ``Literal`` or an enum, each of
    whose values names a member, or as an ``int`` or a ``str``, whose values that choose are the
    mapping's keys (``schema_version: int`` with ``{1: ShippingV1, 2: ShippingV2}``): a value
    outside them chooses no member, which reads and writes refuse. Nothing is stored to tell the
    members apart: a read decodes the
    document as the member that the field's stored value names, validation builds that member from
    a dict of input (a request's JSON), and a write refuses a member that the field's value does
    not name.

    The marker goes at the top of the field's annotation, or of a type alias that the field names,
    around the whole union: an optional field's ``| None`` goes inside it (``Annotated[Grid | Stack
    | None, bsonic.ChosenBy(...)]``). Anywhere else, the class is refused when it is created.

    Attributes:
        field: The name of the field whose value chooses the member.
        members: The member of each of its values (a copy of the mapping given).
    """

    field: str
    members: Mapping[Any, type]

    def __init__(self, field: str, members: Mapping[Any, type], /) -> None:
        name, checked = check_chosen_by((field, members), "bsonic.ChosenBy()")
        object.__setattr__(self, "field", name)
        object.__setattr__(self, "members", checked)

    @override
    def __eq__(self, other: object) -> bool:
        # Its keys' types count, and their order: typing caches an Annotated[...] by equality, and a
        # marker equal to another's (a StrEnum's member and its str, 1 and True) would hand a later
        # annotation the earlier marker's keys (#554).
        if not isinstance(other, ChosenBy):
            return NotImplemented
        return self.field == other.field and _typed_items(self.members) == _typed_items(other.members)

    @override
    def __hash__(self) -> int:
        # Hashable as the other markers, so that annotations that hold it are (list[Annotated[...]]).
        return hash((self.field, frozenset(self.members.items())))

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        """Builds the member that the field names from a dict of input, before pydantic validates the union."""
        from pydantic_core import core_schema

        return core_schema.with_info_before_validator_function(self._member_of_input, handler(source))

    def _member_of_input(self, value: Any, info: Any) -> Any:
        if not isinstance(value, Mapping):
            return value  # an instance (a write checks it), or what pydantic refuses
        data = getattr(info, "data", None) or {}
        if self.field not in data:
            return value  # the field failed validation: pydantic reports it
        chosen = data[self.field]
        member = self.members.get(chosen)
        if member is None:
            # An enum member given by the mapping's value, or a value (use_enum_values=True) by its member.
            plain = chosen.value if isinstance(chosen, enum.Enum) else chosen
            member = self.members.get(plain)
            for key, found in self.members.items():
                if member is None and isinstance(key, enum.Enum) and key.value == plain:
                    member = found
        if member is None:
            # An int or a str outside the mapping (a Literal's or an enum's values all choose): the
            # union would take whichever member the dict fits.
            values = " or ".join(repr(key) for key in self.members)
            # The value may come from a request: its type only (pydantic's error holds the input).
            kind = type(chosen).__name__
            raise ValueError(
                f"{self.field} is {'an' if kind[:1].lower() in 'aeiou' else 'a'} {kind} that chooses no member: set "
                f"{self.field} to {values}"
            )
        validate = getattr(member, "model_validate", None)
        return value if validate is None else validate(value)


@dataclass(frozen=True, slots=True)
class StoreNone:
    """Whether a pydantic model's optional field stores ``None`` as a null, or leaves its key out.

    The marker of ``field(store_none=...)``, which overrides the class's ``store_none=``::

        class Profile(bsonic.PydanticModel, collection="profiles", store_none=False):
            nickname: str | None = None  # no key while None
            bio: Annotated[str | None, bsonic.StoreNone(True)] = None  # stored as null

    Attributes:
        store: ``False`` leaves the key out while the value is ``None``; ``True`` stores a null.
    """

    store: bool

    def __post_init__(self) -> None:
        if not isinstance(self.store, bool):
            raise TypeError(f"bsonic.StoreNone() takes True or False, got {self.store!r}")


@dataclass(frozen=True, slots=True)
class UseCodec:
    """Stores a field of a pydantic model with a :class:`bsonic.Codec` (``field(codec=...)``).

    Pydantic still validates the field's values as its type says; the codec says how bsonic
    stores and reads them.

    Attributes:
        codec: The codec.
    """

    codec: Codec[Any]
