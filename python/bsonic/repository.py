"""Repositories: the typed operations of a model on a client (docs/design/api.md sections 5 and 6).

``client.model(User)`` returns the :class:`Repository` of ``User`` on that client. It reads
documents into instances, finds them with typed queries (:class:`~bsonic.Query`), and writes
instances back. Instances that a repository read or wrote remember it, so ``await user.save()``
goes through it.

Subclass ``Repository[User]`` to keep the queries of an aggregate in one place::

    class UserRepository(bsonic.Repository[User]):
        async def by_email(self, email: str) -> User | None:
            return await self.find(User.email == email).first()


    users = UserRepository(client)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy as _copy
import dataclasses
import datetime as _dt
import difflib
import inspect
import secrets
import types
import typing
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, NoReturn, Self, overload, override

from bsonic import _core
from bsonic import _delete_rules as _rules
from bsonic._normalize import stored_forms
from bsonic._schema import Invalid, epoch_millis, mask_keys, raise_invalid, schema_of, stored_values, subclasses
from bsonic._utils import described, with_article
from bsonic.aggregation import Aggregation
from bsonic.attributes import MISSING
from bsonic.changes import OPERATIONS, ModelChangeStream, OperationType
from bsonic.changes import watch as _watch
from bsonic.client import Client  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.codecs import EpochMillisCodec
from bsonic.collection import Collection  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.errors import (
    BsonicError,
    CommandError,
    ConditionalCheckFailedError,
    DocumentAlreadyExistsError,
    DocumentDecodeError,
    DocumentNotFoundError,
    DuplicateKeyError,
    FieldError,
    FieldNotLoadedError,
    InvalidDocumentError,
    InvalidResponseError,
    NetworkError,
    OperationTimeoutError,
    ServerError,
    ShutdownError,
    UniqueConstraintError,
    VersionConflictError,
    WriteError,
    WriteOutcomeUnknownError,
    problem_text,
    validation_error,
)
from bsonic.events import EventKind
from bsonic.expressions import (
    Condition,
    Path,
    RawPipeline,
    SortKey,
    UpdateAction,
    _condition,
    _subclass_scope,
    _unwrap,
    check_reached,
    compile_filter,
    compile_sort,
    compile_update,
    declaring_class,
    pinned_values,
    raw_filter,
)
from bsonic.hooks import HookContext
from bsonic.indexes import NON_EMPTY, DeclaredIndex, collection_root, index_named, model_indexes, shard_key_fields
from bsonic.models import (
    _PARTIAL,
    _READ_ONLY,
    _get,
    _Persistence,
    _read_as,
    _run_validators,
    _schema,
    _unresolved,
)
from bsonic.query import DecodeErrorPolicy, Query
from bsonic.refs import check_written, is_bound, refuse_unwritten
from bsonic.session import Session

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from datetime import datetime, timedelta

    from bsonic._core import BulkWriteSpec, RawBatch, RawDocument
    from bsonic._schema import FieldSpec, Schema
    from bsonic.change_stream import FullDocument, FullDocumentBeforeChange
    from bsonic.concerns import ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
    from bsonic.hooks import HookOperation, _Hook
    from bsonic.indexes import TimeSeries
    from bsonic.results import BatchWriteResult, UpdateResult
    from bsonic.types import Timestamp

__all__ = ["Repository"]

#: Ids per ``$in`` of :meth:`Repository.batch_get`.
_BATCH_GET_CHUNK: Final = 1000

_UNCHECKED: Final[Any] = object()


#: The client's time, truncated to the millisecond: what BSON dates store, so reads return it, and
#: what fields stored as epoch milliseconds take.
_now: Final = EpochMillisCodec.now


def _stamp(spec: FieldSpec, now: datetime) -> Any:
    """``now`` as the automatic field ``spec`` stores it in an update: a date, or epoch milliseconds."""
    return spec.type.encode(now, spec.name) if epoch_millis(spec.type) else now


def _token() -> str:
    """A new version token: random, so a document deleted and created again never repeats one."""
    return secrets.token_hex(8)


def _unknown_value(cls: type, name: str, error: KeyError) -> str:
    """The refusal of an upsert whose default reads a value that the write does not give it."""
    return (
        f"upsert of {cls.__name__}: the default of {name} reads {error}, which an upsert does not give it (it "
        "knows the fields it completes before this one, not the id, the filter's equalities or what the actions "
        f"set): give {name} with an action ({cls.__name__}.{name}.set_on_insert(...)) or create the document first"
    )


def _read_defaults(instances: list[Any], fields: tuple[bool, frozenset[str]]) -> None:
    """Gives the fields that a projection read and the documents lack their defaults, as a whole read does.

    A partial decode leaves every field a document lacks empty (not read); those the projection
    asked for are absent from the document itself (a ``None`` that ``store_none=False`` left out,
    a document written before the field existed). A default that reads the earlier fields gets those
    the instance has, and the field stays unread when it needs one the projection left out. The
    stored values of the defaults join the bytes the instance read, so that writes compare with
    them as with what a whole read decodes, and leave them out.
    """
    include, keys = fields
    found: dict[type, list[tuple[Any, tuple[str, ...]]]] = {}
    for instance in instances:
        cls = type(instance)
        defaults = found.get(cls)
        if defaults is None:
            # The read fields with a default, once per class, each with the names of the fields before it.
            defaults = found[cls] = []
            names: list[str] = []
            for spec in _schema(instance).fields.values():
                if (
                    (spec.stored in keys) == include
                    and spec.role not in ("computed", "id")
                    and spec.missing[0] in ("value", "factory", "factory_values")
                ):
                    defaults.append((spec, tuple(names)))
                names.append(spec.name)
        if not defaults:
            continue
        added: dict[str, Any] = {}
        for spec, before in defaults:
            if _get(instance, spec.name) is not MISSING:
                continue
            how, payload = spec.missing
            if how == "value":
                value = payload
            elif how == "factory":
                value = payload()
            else:
                earlier = {name: value for name in before if (value := _get(instance, name)) is not MISSING}
                try:
                    value = payload(earlier)
                except KeyError:  # the default reads a field that the projection left out
                    continue
            object.__setattr__(instance, spec.name, value)
            if value is not None or not spec.omit_none:
                added[spec.stored] = spec.type.encode(value, f"{cls.__name__}.{spec.name}")
        raw = _get(instance, "_bsonic_raw")
        if added and isinstance(raw, bytes):
            elements = bytes(_core.encode(added))[4:-1]
            body = raw[4:-1] + elements
            object.__setattr__(instance, "_bsonic_raw", (len(body) + 5).to_bytes(4, "little") + body + b"\x00")


def _model_of_class(cls: type) -> type | None:
    """The model of a repository class: its ``model``, or ``M`` of a ``Repository[M]`` base."""
    for klass in cls.__mro__:
        declared = klass.__dict__.get("model")
        if isinstance(declared, type):
            return declared
        for base in types.get_original_bases(klass) if "__orig_bases__" in klass.__dict__ else ():
            origin = typing.get_origin(base)
            arguments = typing.get_args(base)
            generic = isinstance(origin, type) and issubclass(origin, Repository) and len(arguments) == 1
            if generic and isinstance(arguments[0], type) and arguments[0] is not typing.Any:
                return arguments[0]
    return None


def _repository_class(model: Any) -> type[Repository[Any]]:
    """The repository class of a model: its ``repository=`` class keyword (inherited), else ``Repository``."""
    if isinstance(model, type):
        try:
            options = type.__getattribute__(model, "__bsonic_options__")
        except AttributeError:
            return Repository
        if options.repository is not None:
            return options.repository  # type: ignore[no-any-return]
    return Repository


def _subclasses(cls: type) -> list[type]:
    return subclasses(cls)


def _options(cls: type) -> Any:
    return type.__getattribute__(cls, "__bsonic_options__")


def _collection_root(cls: type) -> type:
    """The class that declares the collection of ``cls`` (its own, or a base's)."""
    root = cls
    for klass in cls.__mro__[1:]:
        options = type.__getattribute__(klass, "__dict__").get("__bsonic_options__")
        if options is not None and options.is_model and options.collection is not None:
            root = klass
    return root


@dataclass(frozen=True, slots=True)
class _Kind:
    """What a repository needs to know of one class of its model's hierarchy (built once per class)."""

    schema: Schema
    version: FieldSpec | None
    created_at: FieldSpec | None
    updated_at: FieldSpec | None
    #: Fields with ``read_names=``: (name, stored name, old names).
    renamed: tuple[tuple[str, str, tuple[str, ...]], ...]
    #: ``immutable=True`` fields by stored name.
    immutable: dict[str, str]
    #: Whether the class has subclasses (a document may then be read as another class).
    branches: bool
    #: Whether its writes store the client's time (``created_at`` or ``updated_at``).
    timed: bool
    #: Whether its documents hold a union told apart by a function (``Discriminator(function)``),
    #: which a save checks in the fields it changes.
    chooses: bool
    #: Whether pydantic validates its documents on reads, or documents they embed: their
    #: validators may change what was stored, which a save then writes.
    validated: bool


class _WrittenIds:
    """The ids of the instances that a batch or a transaction writes, made when a reference asks.

    A reference to one of them is to an instance that is written: models without references never
    ask.
    """

    __slots__ = ("_ids", "_targets")

    def __init__(self, targets: Callable[[], Iterable[object]]) -> None:
        self._targets = targets
        self._ids: set[int] | None = None

    def __contains__(self, key: object) -> bool:
        if self._ids is None:
            self._ids = {id(target) for target in self._targets()}
        return key in self._ids


@dataclass(slots=True)
class _Prepared:
    """A write of one document, checked and encoded: its request, and what its answer means.

    Writes of one document send it as a request of their own; batches send many in one.
    """

    #: What the write does: ``"create"``, ``"put"``, ``"save"``, ``"update"`` or ``"delete"``.
    kind: str
    repository: Repository[Any]
    #: The class written: the instance's, or the repository's model for a write by id.
    cls: type
    info: _Kind
    #: The instance written, or ``None`` for a write by id.
    instance: Any
    id_value: Any = None
    #: The filter (``None`` for an insert).
    filter: dict[str, Any] | None = None
    #: The update document or pipeline of an update.
    update: Any = None
    array_filters: list[dict[str, Any]] | None = None
    upsert: bool = False
    #: An update or a delete of every document its filter matches (``update_many``, ``delete_many``).
    multi: bool = False
    #: The document as the write leaves it (create, put, save), which the instance is bound to.
    document: RawDocument | None = None
    #: The automatic fields the write sets on the instance, by attribute name.
    stamps: dict[str, Any] = dataclasses.field(default_factory=dict)
    #: The version the instance was read with (or unchecked), and the conditions and guards of
    #: the filter, which say why it matched nothing.
    expected: Any = _UNCHECKED
    conditions: Sequence[dict[str, Any]] = ()
    guards: Sequence[tuple[Condition, FieldError]] = ()
    shard: dict[str, Any] | None = None
    #: What an upsert's filter gives the fields of ``chosen_by=`` pairs (``pinned_values()``).
    pinned: Mapping[str, Any] | None = None
    #: References that the actions of an update hold to instances never written, as ``(path, instance)``
    #: (checked again when the write is prepared: a batch or a transaction may write them by then).
    unwritten: Sequence[tuple[str, Any]] = ()
    #: A delete whose rules are written after it, without a transaction (``atomic=False``).
    rules_after: bool = False

    def request(self, database: str, name: str) -> BulkWriteSpec:
        """The write as ``CoreClient.bulk_write`` takes it, to the collection ``name`` of ``database``.

        They are the repository's (:meth:`Repository._namespace`), which a batch looks up once.
        """
        filter = self.filter if self.filter is not None else {}
        if self.kind == "create":
            assert self.document is not None
            return ("insert", database, name, self.document)
        if self.kind == "put":
            assert self.document is not None
            return ("replace", database, name, filter, self.document, True)
        if self.kind == "delete":
            return ("delete", database, name, filter, self.multi)
        return ("update", database, name, filter, self.update, self.upsert, self.array_filters, self.multi)

    @property
    def conditional(self) -> bool:
        """Whether the filter checks more than the id and the shard key (a version, conditions, guards)."""
        return self.expected is not _UNCHECKED or bool(self.conditions) or bool(self.guards)

    async def refusal(self, what: str, *, refused: bool = False) -> BsonicError:
        """The error of the write, whose filter matched nothing: one read by id tells why.

        After MongoDB refused the write (``refused``), a transaction it ran in is aborted: the
        read goes outside it, and sees what was committed.
        """
        repository = self.repository._outside() if refused else self.repository
        return await repository._refusal(
            self.cls, self.id_value, self.info, self.expected, self.conditions, self.guards, what, self.shard
        )

    async def duplicate(self, error: DuplicateKeyError, what: str) -> BsonicError:
        """The error of the write, which a unique index refused (read outside its transaction, which that aborted)."""
        if self.upsert and self.kind == "update" and not self.multi and error.index_name == "_id_":
            # The document exists, and the filter's other conditions do not hold.
            return await self.refusal(what, refused=True)
        sent = self.document if self.kind in ("create", "put", "save") else None
        return await self.repository._outside()._duplicate(self.cls, self.id_value, error, sent)


#: The hooks that the writes of a repository skip: none, all (``True``), or those named.
type HookSkips = Literal[True] | frozenset[str] | None

#: The hooks that run after a write of each kind.
_AFTER_HOOKS: Final = {
    "create": "after_save",
    "put": "after_save",
    "save": "after_save",
    "update": "after_update",
    "delete": "after_delete",
}


@dataclass(frozen=True, slots=True)
class _Unresolved:
    """A write of an instance whose outcome is unknown: sent without an answer, or cancelled (section 6.7).

    The instance keeps it (``_bsonic_unresolved``) until its next write settles it
    (:meth:`Repository._settle`), or ``refresh()`` reads the document.
    """

    #: What the write did: ``"create"``, ``"put"``, ``"save"``, ``"update"`` or ``"delete"``.
    kind: str
    id_value: Any
    shard: dict[str, Any] | None
    #: The version the write set (``None``: the model has none, or a delete).
    token: Any
    #: Its filter checked the version the instance was read with (a flag rather than that version
    #: or ``_UNCHECKED``, whose identity copies and pickles of the instance would not keep).
    checked: bool
    #: The document as the write leaves it (create, put, save), and the automatic fields it set.
    document: bytes | None
    stamps: dict[str, Any]
    #: An update's actions, as :func:`_actions` gives them: a call with the same ones is its retry.
    actions: Any
    #: Its filter checks a condition or a guard.
    conditional: bool
    #: Its call was cancelled: the core may still be finishing it, and a read waits for it to end.
    cancelled: bool = False
    #: The hooks the write skipped (:meth:`Repository.without_hooks`): settling it runs the others' ``after_*``.
    skip: HookSkips = None
    #: A delete that writes its rules after it (``atomic=False``): found applied, its rules are written then.
    rules_after: bool = False


@dataclass(slots=True)
class _Settling:
    """What settling an instance's unresolved write takes: the write, its model's kind, and the filter of its read."""

    unresolved: _Unresolved
    info: _Kind
    filter: dict[str, Any]
    #: A delete found applied: the document as the instance was read, which its rules take (the
    #: ids of the files it owned), once :meth:`Repository._settled` unloaded the instance.
    deleted: bytes | None = None


def _actions(write: _Prepared) -> Any:
    """An update as its caller asked for it: without the fields bsonic sets on every update or insert."""
    info = write.info
    automatic = {spec.stored for spec in (info.updated_at, info.version) if spec is not None}
    update = write.update
    if isinstance(update, list):
        stages = update[:-1] if automatic else update
        return (stages, write.array_filters, write.conditions, write.upsert)
    trimmed: dict[str, Any] = {}
    for operator, fields in update.items():
        if operator == "$setOnInsert":  # what an insert needs, made anew by each call
            continue
        if operator == "$set":
            fields = {key: value for key, value in fields.items() if key not in automatic}
            if not fields:
                continue
        trimmed[operator] = fields
    return (trimmed, write.array_filters, write.conditions, write.upsert)


def _remember(write: _Prepared, *, cancelled: bool = False) -> None:
    """Keeps a write of an instance whose outcome is unknown on the instance, so that its next write settles it.

    ``cancelled``: its call was cancelled, and the core finishes on its own a write it had sent.
    """
    instance = write.instance
    if instance is None:
        return
    info = write.info
    token = None
    if info.version is not None:
        if write.kind == "update":
            update = write.update
            stored = info.version.stored
            token = update[-1]["$set"][stored]["$literal"] if isinstance(update, list) else update["$set"][stored]
        else:
            token = write.stamps.get(info.version.name)
    unresolved = _Unresolved(
        write.kind,
        write.id_value,
        write.shard,
        token,
        write.expected is not _UNCHECKED,
        bytes(write.document) if write.document is not None and write.kind != "update" else None,
        dict(write.stamps),
        _actions(write) if write.kind == "update" else None,
        bool(write.conditions or write.guards),
        cancelled,
        write.repository._skip,
        write.rules_after,
    )
    object.__setattr__(instance, "_bsonic_unresolved", unresolved)


def _forget(instance: Any) -> None:
    """Forgets the instance's unresolved write, if it has one: a write or a read settled it.

    Its slot then holds ``None``, which instances built by their class's ``__init__`` start with
    too: reading a slot that holds nothing raises (and catches) an ``AttributeError``, which took
    a tenth of the time of a create in a batch.
    """
    if _unresolved(instance) is not None:
        object.__setattr__(instance, "_bsonic_unresolved", None)


async def _remove(
    collection: Collection, filter: dict[str, Any], returning: bool, projection: dict[str, Any] | None = None
) -> bytes | bool | None:
    """Deletes the document ``filter`` matches: its bytes (``findAndModify``), or ``True`` (``deleteOne``).

    ``projection`` (without ``returning``): the fields of it to return, by ``findAndModify`` (the
    ids of the files it owns, ADR 0058). ``None`` or ``False``: it matched nothing (gone, or its
    version or condition does not hold).
    """
    if returning or projection is not None:
        return await collection._find_and_modify_raw(filter, projection=None if returning else projection)
    return (await collection.delete_one(filter)).deleted_count > 0


@contextlib.contextmanager
def _sending(write: _Prepared, method: str) -> Generator[None]:
    """Around the request of a write: an instance remembers a write whose outcome is unknown, or that was cancelled.

    ``WriteOutcomeUnknownError`` of a write of an instance is raised again with what to do, from the
    native one.
    """
    try:
        yield
    except WriteOutcomeUnknownError as error:
        if write.instance is None:
            raise
        _remember(write)
        raise _unknown_outcome(write, method, error) from error
    except asyncio.CancelledError:
        if not write.repository._in_transaction():  # a transaction cancelled is aborted: nothing applied
            _remember(write, cancelled=True)
        raise
    except (CommandError, WriteError) as error:
        if write.kind == "update" and (named := _overflow(error, write.cls, write.update, method)) is not None:
            raise named from error
        raise


_INC_FAILED: Final = "Failed to apply $inc operations"


def _overflow(error: ServerError, model: type, update: Any, method: str) -> ServerError | None:
    """The server's refusal of an ``$inc`` that does not fit, with the model and the fields named.

    MongoDB answers ``BadValue`` (2) "Failed to apply $inc operations to current value ..." when the
    sum of an int64 and the amount overflows it. ``None`` for any other error.
    """
    if error.code != 2 or _INC_FAILED not in (error.message or "") or not isinstance(update, Mapping):
        return None
    increments = update.get("$inc")
    if not isinstance(increments, Mapping) or not increments:
        return None
    by_stored = schema_of(model).by_stored
    fields = []
    for path in increments:  # stored paths, as the model's fields name them
        top, dot, rest = str(path).partition(".")
        spec = by_stored.get(top)
        fields.append(f"{spec.name if spec is not None else top}{dot}{rest}")
    where = f"adding to {fields[0]}" if len(fields) == 1 else f"one of the increments to {', '.join(fields)}"
    named = type(error)(
        f"{method}() of {model.__name__}: {where} overflows a 64-bit integer (the stored value plus the amount "
        f"does not fit in 64 bits: keep such a counter in a float or a Decimal field, or reset it); "
        f"MongoDB said: {error.message}"
    )
    named.__dict__.update(error.__dict__)
    named.message = str(named)
    return named


def _unknown_outcome(write: _Prepared, method: str, error: WriteOutcomeUnknownError) -> WriteOutcomeUnknownError:
    """The error of a write of an instance that was sent and got no answer."""
    cause = error.__cause__
    if isinstance(cause, NetworkError):
        reason = "the connection failed before its answer came"
    elif isinstance(cause, OperationTimeoutError) and cause.code is None:
        reason = "the client's timeout expired before its answer came"
    elif isinstance(cause, ShutdownError):
        reason = "the client was closed before its answer came"
    else:
        reason = "the error that ended it does not say whether it was applied"
    unknown = WriteOutcomeUnknownError(
        f"{method}() of {with_article(write.cls.__name__)}: the write was sent and {reason}, so it may have been "
        f"applied. The "
        f"instance remembers it: its next write ({method}() again) reads the document to settle it first, and "
        "refresh() reads the document and forgets it"
    )
    unknown.message = str(unknown)
    unknown.operation = error.operation
    unknown.code = error.code
    unknown.code_name = error.code_name
    return unknown


def _applied(unresolved: _Unresolved, info: _Kind, data: bytes | None) -> bool | None:
    """Whether an unresolved write was applied, given its document as stored now (``None``: none).

    ``None`` when that cannot be told.
    """
    kind = unresolved.kind
    if kind == "delete":
        return data is None  # gone: deleted, by it or by another writer, as delete() says either way
    if data is None:
        return False  # a create was not applied; the document of any other write is gone, and the write with it
    document = _core.decode(data)
    if info.version is None:
        # A create (only its document can tell): the document it sent, or another writer's.
        assert unresolved.document is not None
        return True if document == _core.decode(unresolved.document) else None
    stored = document.get(info.version.stored)
    if stored == unresolved.token:
        return True
    if kind == "create" or (kind == "update" and not unresolved.checked):
        # Another version: this write, changed since by another writer, or that writer's write alone.
        return None
    return False  # the version read (not applied), or another writer's: the call goes on, and refuses it


class Repository[M: _Persistence]:
    """The typed operations of a model on a client: reads, queries and writes of its documents.

    ``client.model(User)`` returns the client's repository of ``User``, built on first use; or
    subclass ``Repository[User]`` and create it with the client. ``User.get(client, ...)``,
    ``User.find(client, ...)`` and ``User.create(client, ...)`` go through ``client.model(User)``,
    and instances that a repository read or wrote write themselves through it
    (``await user.save()``).

    Writes of one document never overwrite another writer's work without saying so:
    :meth:`create` refuses an id that is taken, :meth:`save` sends only what changed and checks
    the version read (with ``bsonic.version()``), and only :meth:`put` replaces a document.

    Example::

        users = client.model(User)
        ada = await users.create(User(email="ada@example.com", name="Ada"))
        ada.name = "Ada Lovelace"
        await users.save(ada)  # {"$set": {"name": ...}}, if nobody wrote ada meanwhile
        await users.update(ada, User.visits.increment())  # atomic; ada holds the result
        adults = await users.find(User.age >= 18).sort(User.name).all()

    A repository of a :class:`~bsonic.Session` (``session.model(User)``, or
    ``Repository(session, User)``) runs its operations in the session, and in its transaction
    when one is in progress: instances it reads or writes are bound to it until the session
    ends, and to the client's repository afterwards.

    Args:
        client: The client, or a session of it.
        model: The model class (optional in subclasses of ``Repository[Model]``).

    Attributes:
        client: The client.
        session: The session its operations run in (``None``: none).
        model_class: The model class.
        collection: The collection of its documents (``client.collection()`` naming applies).
    """

    #: The model of a subclass, as an alternative to ``Repository[Model]``.
    model: ClassVar[type[Any] | None] = None

    client: Client
    session: Session | None
    model_class: type[M]
    collection: Collection

    def __init__(self, client: Client | Session, model: type[M] | None = None) -> None:
        resolved = model if model is not None else _model_of_class(type(self))
        if resolved is None:
            raise TypeError(
                f"{type(self).__name__} does not know its model: pass it (Repository(client, User)) or subclass "
                "Repository[User]"
            )
        if not isinstance(resolved, type) or not issubclass(resolved, _Persistence):
            raise TypeError(
                f"a repository is of a model class (bsonic.Model or bsonic.PydanticModel), got {resolved!r}"
            )
        options = _options(resolved)
        if options.collection is None:
            raise TypeError(f"{resolved.__name__} is abstract and has no collection; use a model that declares one")
        from bsonic.client import Client

        session: Session | None = None
        if isinstance(client, Session):
            session, client = client, client.client
        elif not isinstance(client, Client):
            raise TypeError(f"a repository takes a bsonic.Client or a bsonic.Session, got {type(client).__name__}")
        schema = schema_of(resolved)
        self.client = client
        self.session = session
        self.model_class = typing.cast("type[M]", resolved)
        self.collection = client._database_of(options.database, resolved.__name__).collection(
            client._physical_name(options.collection)
        )
        # Its operations name the model to middleware, spans and usage records (bsonic.telemetry).
        self.collection._model = resolved
        if session is not None:
            self.collection = self.collection._in_session(session)
        # The repository without the session, once built (see `_outside`).
        self._without_session: Repository[M] | None = None
        # The hooks its writes skip: None (none), True (all), or the names of the hooks (`without_hooks`).
        self._skip: HookSkips = None
        # The repository that instances it reads or writes are bound to: itself, but for the clones that
        # the blocks of batch writers and transactions make to skip hooks (they bind to what they came from).
        self._home: Repository[M] = self
        self._plan = schema.plan
        self._binding: tuple[tuple[str, Repository[Any]]] = (("_bsonic_repo", self),)
        # The id, whatever its name (`id` unless the model declares another field the id).
        id_spec = schema.id
        assert id_spec is not None
        self._id_name = id_spec.name
        self._id_path: Path[Any] = type.__getattribute__(resolved, "__bsonic_paths__")[id_spec.name]
        self._kinds: dict[type, _Kind] = {}
        self._on_decode_error: DecodeErrorPolicy = options.on_decode_error or "raise"
        hierarchy = [resolved, *_subclasses(resolved)]
        # Reads of a subclass of the class that declares the collection see its documents only:
        # those whose type attribute names it or one of its subclasses.
        self._scope: dict[str, Any] | None = None
        root = _collection_root(resolved)
        # The plan that reads any document of the collection as the class it names (for errors).
        self._root_plan = schema_of(root).plan
        if root is not resolved:
            entities = sorted({entity for klass in hierarchy if (entity := _options(klass).entity) is not None})
            if entities:
                self._scope = {options.type_attribute or "_type": {"$in": entities}}
        schemas = [schema_of(klass) for klass in hierarchy if _options(klass).is_model]
        self._upgrades = any(item.upgrades for item in schemas)
        self._loads = any(item.hooks.get("after_load") for item in schemas)
        # The client's lifecycle hooks (`Client.hook`), and the contexts given to them, by operation.
        self._hooks = client._hooks
        self._contexts: dict[str, HookContext] = {}
        # The shard key's fields: (name, stored path, path). Writes of an instance filter on those
        # other than the id, so that they go to one shard.
        self._shard_key: tuple[tuple[str, str, Path[Any]], ...] = shard_key_fields(resolved)
        self._shard = tuple(entry for entry in self._shard_key if entry[1] != "_id")
        # The generation of the model classes (`_delete_rules`) and the delete rules of the references
        # to the model found then (`field(on_delete=...)`): one reference, replaced whole, so that a thread
        # never pairs one generation with the rules of another.
        self._rules: tuple[object, tuple[_rules.Rule, ...]] = (None, ())
        # Why its writes are refused before anything is sent: the model is a view's (``view_on=``).
        self._read_only: str | None = None
        if options.view_on is not None:
            source = options.view_on.__name__
            self._read_only = (
                f"{resolved.__name__} is a view of {source}'s collection (view_on={source}), which MongoDB keeps "
                f"read-only: write the documents through {source} (client.model({source})), and the view shows them"
            )
        # The time series collection the model's is (``timeseries=``), whose writes MongoDB limits.
        self._timeseries: TimeSeries | None = options.timeseries

    @override
    def __repr__(self) -> str:
        where = " in a session" if self.session is not None else ""
        skip = self._skip
        hooks = (
            "" if skip is None else " without hooks" if skip is True else f" without hooks {', '.join(sorted(skip))}"
        )
        return f"<{type(self).__name__} {self.model_class.__name__} @ {self.collection.full_name}{where}{hooks}>"

    def _outside(self) -> Repository[M]:
        """This repository without its session: what instances it bound use once the session ended.

        Writes that must not run in the session use it too: batches, and the reads that explain
        a write MongoDB refused in a transaction, which aborted it.
        """
        if self.session is None:
            return self
        outside = self._without_session
        if outside is None:
            outside = object.__new__(type(self))
            outside.__dict__.update(self.__dict__)
            outside.session = None
            outside._home = outside if self._home is self else self._home._outside()
            outside._binding = (("_bsonic_repo", outside._home),)
            outside.collection = self.collection._in_session(None)
            outside._without_session = None
            self._without_session = outside
        return outside

    def _within(self, session: Session) -> Repository[M]:
        """This repository in ``session``: a transaction's reads of why one of its writes matched nothing."""
        inside = object.__new__(type(self))
        inside.__dict__.update(self.__dict__)
        inside.session = session
        inside._home = inside if self._home is self else self._home._within(session)
        inside._binding = (("_bsonic_repo", inside._home),)
        inside.collection = self.collection._in_session(session)
        inside._without_session = self._outside()
        return inside

    def _in_transaction(self) -> bool:
        """Whether its operations run in a transaction now."""
        session = self.session
        return session is not None and session.in_transaction

    def _primary(self) -> ReadPreferenceMode | None:
        """The read preference of reads that must see the latest write: the primary's.

        In a transaction none: its reads go to the primary, and take no read preference of their own.
        """
        return None if self._in_transaction() else "primary"

    def with_options(
        self,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Repository[M]:
        """This repository with other settings for its collection (see ``Collection.with_options``).

        Example::

            nearby = client.model(User).with_options(read_preference=bsonic.ReadPreference.nearest())
        """
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__)
        clone._home = clone if self._home is self else self._home
        clone._binding = (("_bsonic_repo", clone._home),)
        clone.collection = self.collection.with_options(
            read_preference=read_preference, read_concern=read_concern, write_concern=write_concern
        )
        clone._without_session = None
        return clone

    def without_hooks(self, *names: str) -> Self:
        """This repository with writes of instances that skip their hooks: all of them, or those named.

        The ``before_*`` and ``after_*`` hooks of the model (``@bsonic.before_save``, ...) and of the
        client (:meth:`Client.hook() <bsonic.Client.hook>`) do not run in its :meth:`create`,
        :meth:`put`, :meth:`save`, :meth:`update` and :meth:`delete`, and in its batches
        (:meth:`batch_create`, ...). Nothing else is skipped: model validators, automatic
        fields (``created_at``, ``updated_at``, ``version``), version and unique checks, the rules
        across the fields of an update and every error still apply, and ``after_load`` hooks still
        run on what is read (they are no write hooks). Use it for backfills, imports and repairs
        that must not send emails, bump counters or evict caches.

        Instances this repository reads or writes are bound to it, so their own ``save()`` and
        ``delete()`` skip the same hooks (``client.model(User)`` still runs them). A batch writer or a
        transaction that writes many models has ``with batch.without_hooks():`` for the writes of a block.

        Example::

            users = client.model(User)
            await users.without_hooks().create(User(email="ada@example.com"))  # no hook runs
            await users.without_hooks("send_welcome").create(user)  # send_welcome() is skipped, the others run
            await users.without_hooks().batch_create(imported)

        Args:
            *names: The names of the hooks to skip (none: all): of hook methods, and of the client's
                hooks (their function's ``__name__``, or the ``name=`` they were registered with).
                Calling it again on the result adds to them.

        Raises:
            ValueError: A name is not that of a ``before_*`` or ``after_*`` hook of the model or of
                its subclasses, or of a hook of the client that runs for them.
        """
        if names:
            if not all(isinstance(name, str) for name in names):
                raise TypeError("without_hooks() takes the names of hook methods (strings), or none for every hook")
            self._check_hook_names(names)
        return self._with_skip(_merge_skips(self._skip, names))

    def _with_skip(self, skip: HookSkips, *, bound: bool = True) -> Self:
        """This repository with the hooks ``skip`` says its writes skip (see :meth:`without_hooks`).

        The instances that the clone reads or writes are bound to it, unless ``bound`` is false (the
        blocks of batch writers and transactions): they stay bound to this repository.
        """
        if skip == self._skip:
            return self
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__)
        clone._home = clone if bound else self._home
        clone._binding = (("_bsonic_repo", clone._home),)
        clone._without_session = None
        clone._skip = skip
        return clone

    def _check_hook_names(self, names: Iterable[str]) -> None:
        """Refuses names that are no write hook of the model or its subclasses (a misspelt name skips nothing).

        The client's hooks for the model, one of its bases or subclasses, or every model count too.
        """
        known: set[str] = set()
        loading: set[str] = set()
        hierarchy = [self.model_class, *_subclasses(self.model_class)]
        for klass in hierarchy:
            if not _options(klass).is_model:
                continue
            for kind, hooks in schema_of(klass).hooks.items():
                (loading if kind == "after_load" else known).update(hook.__name__ for hook in hooks)
        for hook in self._hooks.hooks:
            target = hook.model
            if target is None or any(issubclass(klass, target) for klass in hierarchy):
                (loading if hook.point == "after_load" else known).add(hook.name)
        for name in names:
            if name in known:
                continue
            if name in loading:
                raise ValueError(
                    f"without_hooks({name!r}): {name} is an after_load hook, which runs on every read and is "
                    "no write hook; without_hooks() skips the hooks that run around writes"
                )
            hint = f"its hooks are {', '.join(sorted(known))}" if known else "it has no write hooks"
            raise ValueError(
                f"without_hooks({name!r}): {self.model_class.__name__} has no before_* or after_* hook named "
                f"{name!r}, neither a method nor a hook of the client ({hint})"
            )

    def _loading(self) -> bool:
        """Whether its reads run ``after_load`` hooks: the model's, or the client's for it or a subclass."""
        return self._loads or (
            "after_load" in self._hooks.points and self._hooks.reaches("after_load", self.model_class)
        )

    def _hook_context(self, operation: str) -> HookContext:
        """What the client's hooks are told of an operation of this repository (made once per operation)."""
        context = self._contexts.get(operation)
        # Clones share the cache; one in another session makes its own contexts.
        if context is None or context.session is not self.session:
            context = HookContext(typing.cast("HookOperation", operation), self.model_class, self.client, self.session)
            self._contexts[operation] = context
        return context

    # ---- what the repository knows of its classes ----------------------------------------------

    def _kind(self, cls: type) -> _Kind:
        kind = self._kinds.get(cls)
        if kind is None:
            schema = schema_of(cls)
            fields = schema.fields.values()
            kind = _Kind(
                schema=schema,
                version=schema.auto.get("version"),
                created_at=schema.auto.get("created_at"),
                updated_at=schema.auto.get("updated_at"),
                renamed=tuple(
                    (spec.name, spec.stored, spec.info.read_names) for spec in fields if spec.info.read_names
                ),
                immutable={spec.stored: spec.name for spec in fields if spec.info.immutable and spec.role != "id"},
                branches=bool(type.__subclasses__(cls)),
                timed="created_at" in schema.auto or "updated_at" in schema.auto,
                chooses=_chooses(schema),
                validated=_validated(schema),
            )
            self._kinds[cls] = kind
        return kind

    def _delete_rules(self, cls: type) -> tuple[_rules.Rule, ...]:
        """The delete rules that a delete of documents of ``cls`` (the model, or a subclass) applies.

        Found again once a model class was created since: a model without them pays a comparison.

        Raises:
            TypeError: A model that declares a rule cannot be built (its rules cannot be told), or
                another model of the collection, of another class hierarchy, is the target of rules
                that a delete through this one would skip.
        """
        if self._read_only is not None:
            return ()  # a view's documents are deleted as its source's: a rule of a union applies to its other models
        generation = _rules._generation
        at, found = self._rules
        if at is not generation:
            found = _rules.rules_for(self.model_class)
            client = self.client
            _rules.check_shared(self.model_class, self._namespace(), lambda other: client.model(other)._namespace())
            self._rules = (generation, found)  # (not when refused: every delete asks again, and is refused)
        if found and cls is not self.model_class:
            found = tuple(rule for rule in found if _rules.related(rule, cls))
        return found

    def _refuse_write(self, method: str) -> NoReturn:
        """Refuses a write through a read-only model (a view's), before any hook runs or anything is sent."""
        raise TypeError(f"{self.model_class.__name__}.{method}(): {self._read_only}")

    def _refuse_timeseries(self, method: str, why: str) -> NoReturn:
        """Refuses a write that MongoDB refuses on a time series collection, before any hook runs or any request."""
        name = self.model_class.__name__
        raise TypeError(f"{name}.{method}(): {name}'s collection is a time series collection, {why}")

    def _check_timeseries_update(
        self, method: str, query: Mapping[str, Any], update: Mapping[str, Any] | list[Any], upsert: bool
    ) -> None:
        """Refuses an update of many documents of a time series collection that MongoDB refuses (72).

        MongoDB takes one whose filter reads the meta field alone (no ``$expr``) and whose
        operators change the meta field alone, without an upsert or a pipeline.
        """
        from bsonic.indexes import timeseries_fields

        _, meta = timeseries_fields(collection_root(self.model_class))
        if upsert:
            self._refuse_timeseries(method, "and MongoDB upserts no document of one (72)")
        if isinstance(update, list):
            self._refuse_timeseries(
                method, "and MongoDB takes no pipeline update of one (72): change the meta field with actions"
            )
        about = f"its meta field {meta!r}" if meta is not None else "the meta field, and the model declares none"
        read = _filter_fields(query)
        other = next((name for name in read if not _under(name, meta)), None)
        if other is not None:
            what = "$expr" if other == "$expr" else repr(other)
            self._refuse_timeseries(
                method,
                f"and MongoDB updates its documents by a filter on {about} alone, and this one reads {what} (72): "
                "delete the documents and create them again to change them",
            )
        nested = _nested_documents(query)
        if nested is not None:
            self._refuse_timeseries(
                method,
                f"and MongoDB refuses an update of its documents whose filter compares {nested!r} with documents in "
                "a list (is_in() or not_in() of documents, == of a list of documents or of a document holding one) "
                "(72): compare their fields (Reading.sensor.name == ...), or delete the documents and create them "
                "again",
            )
        for operator, changes in update.items():
            paths = list(changes) if isinstance(changes, Mapping) else []
            if operator == "$rename":
                paths += [value for value in changes.values() if isinstance(value, str)]
            other = next((path for path in paths if not _under(path, meta)), None)
            if other is not None:
                self._refuse_timeseries(
                    method,
                    f"and MongoDB updates {about} alone of its documents, and this update changes {other!r} (72): "
                    "delete the documents and create them again to change them",
                )

    def _refuse_timeseries_transaction(self, method: str) -> None:
        """Refuses a write of a time series model in a transaction that MongoDB refuses there (263)."""
        if self._timeseries is not None and self._in_transaction():
            self._refuse_timeseries(
                method,
                "and MongoDB takes no write of one in a transaction but the delete of one document (263): write it "
                "outside the transaction",
            )

    def _refuse_timeseries_delete_many(self, method: str, rules: Sequence[_rules.Rule], *, atomic: bool) -> None:
        """Refuses a delete of many documents of a time series model with delete rules, before any request.

        MongoDB deletes no more than one document of a time series collection in a transaction
        (263): neither in the application's, nor in the one that applies the rules with the delete.
        """
        name = "find(...).delete" if method == "delete" else method
        self._refuse_timeseries_transaction(name)
        if atomic:
            self._refuse_timeseries(
                name,
                f"and {_rules.describe(rules)}, whose delete rules run in a transaction with the delete, where "
                "MongoDB deletes no more than one document of a time series collection (263): say atomic=False to "
                "apply them after the delete, without a transaction (a failure part way leaves what was written), "
                "or rules=False to delete without them",
            )

    def _namespace(self) -> tuple[str, str]:
        """The names of the database and of the collection that the repository writes to."""
        collection = self.collection
        return collection.database.name, collection.name

    def _own(self, instance: object, method: str) -> type:
        cls = type(instance)
        if not isinstance(instance, self.model_class):
            raise TypeError(
                f"{type(self).__name__}.{method}() of {self.model_class.__name__} got "
                f"{with_article(cls.__name__)}: use "
                f"client.model({cls.__name__})"
            )
        return cls

    def _scoped(self, document: dict[str, Any]) -> dict[str, Any]:
        """``document`` (a filter) limited to the documents of the repository's model."""
        scope = self._scope
        if scope is None:
            return document
        if not document:
            return dict(scope)
        if scope.keys() & document.keys():
            return {"$and": [document, scope]}
        return {**document, **scope}

    def _id_filter(self, id_value: Any) -> dict[str, Any]:
        return {"_id": {"$eq": self._id_path._encode(id_value)}}

    # ---- shard keys ------------------------------------------------------------------------------

    def _shard_of(self, instance: Any) -> dict[str, Any]:
        """Equalities on the shard key of an instance's document: as stored when it was read, else its values."""
        if not self._shard:
            return {}
        found: dict[str, Any] = {}
        raw = _get(instance, "_bsonic_raw")
        if raw is not MISSING and raw is not None:
            stored: Any = _core.decode(raw)
            for _, path, _ in self._shard:
                value = stored
                for key in path.split("."):
                    value = value.get(key) if isinstance(value, dict) else None
                found[path] = {"$eq": value}  # a missing shard key field is null to MongoDB
            return found
        for name, path, typed in self._shard:
            value = instance
            for attribute in name.split("."):
                value = (
                    _get(value, attribute) if isinstance(value, _Persistence) else getattr(value, attribute, MISSING)
                )
                if value is MISSING or value is None:
                    break
            if value is not MISSING:
                found[path] = {"$eq": None if value is None else typed._encode(value)}
        return found

    def _shard_given(self, values: Mapping[str, Any], method: str) -> dict[str, Any]:
        """Equalities on the shard key values given to a call by id (``get(order_id, customer_id=...)``)."""
        if not values:
            return {}
        known = {name: (path, typed) for name, path, typed in self._shard}
        name = self.model_class.__name__
        found: dict[str, Any] = {}
        for key, value in values.items():
            entry = known.get(key)
            if entry is None:
                if not known:
                    raise TypeError(f"{method}() of {name} got {key}=, but {name} declares no shard key")
                close = difflib.get_close_matches(key, list(known), n=1)
                hint = f"; did you mean {close[0]}=?" if close else ""
                raise TypeError(
                    f"{method}() of {name} takes the fields of its shard key as keywords ({', '.join(known)}), "
                    f"not {key}={hint}"
                )
            path, typed = entry
            found[path] = {"$eq": None if value is None else typed._encode(value)}
        return found

    async def _check_shard_key(self, document: Mapping[str, Any], method: str, *, instance: bool = False) -> None:
        """Refuses a ``findAndModify`` without an equality on the whole shard key on a server before 7.1.

        MongoDB 7.0 needs one on a sharded collection: the id alone does not do.
        """
        if not self._shard_key:
            return
        equal = _equal_values(document, only=False) or {}
        missing = [name for name, path, _ in self._shard_key if path not in equal]
        if not missing:
            return
        version = await self.client.server_version()
        if version >= (7, 1):
            return
        name = self.model_class.__name__
        if instance:
            how = f"the instance has no value for {', '.join(missing)}"
        else:
            keywords = ", ".join(f"{field}=..." for field in missing)
            how = f"give {keywords} (or a condition {name}.{missing[0]} == ...)"
        raise ValueError(
            f"{method}() of {name}: before MongoDB 7.1, findAndModify on a sharded collection needs an equality on "
            f"the whole shard key, and the server is {version}; {how}"
        )

    # ---- decoding ------------------------------------------------------------------------------

    def _load(self, data: bytes) -> M:
        """A document the repository read, as a bound instance (upgraded if it must be; ``after_load`` run)."""
        try:
            instance = _core.decode_model(self._plan, data, bind=self._binding)
        except DocumentDecodeError as error:
            instance = self._upgraded(data, error)
        if self._loading():
            _after_load(instance, self)
        return instance

    def _located(self, error: DocumentDecodeError, *, policy: bool = True) -> DocumentDecodeError:
        """``error`` with the document's collection, and how to go on, in its message.

        An ``ObjectId`` ``_id`` is named, so that a reader of the log line alone can find the
        document: it is never personal data. Any other ``_id`` is a value the application chose
        (an email address, say), so it stays in ``.id`` and out of the message, which ends up in
        logs. ``policy``: the read has an ``on_decode_error`` to say (queries; not ``get()``, which
        always raises).
        """
        if isinstance(error.id, _core.ObjectId):
            where = f"document {error.id!r} of {self.collection.full_name}"
        elif error.id is not None:
            where = f"a document of {self.collection.full_name}; its _id is in .id"
        else:
            where = f"a document of {self.collection.full_name}"
        how = 'read past such documents with .on_decode_error("skip"), or repair them' if policy else "repair it"
        located = DocumentDecodeError(
            f"{error.message} ({where}; {how})",
            model=error.model,
            id=error.id,
            errors=error.errors,
        )
        located.__cause__ = error.__cause__  # a discriminator function's exception, kept out of the message
        return located

    def _deleted(self, data: bytes) -> M:
        """A document a delete returned, as an unbound instance that is not loaded (upgraded if it must be)."""
        try:
            instance = _core.decode_model(self._plan, data, keep_raw=False)
        except DocumentDecodeError as error:
            instance = self._upgraded(data, error)
            object.__setattr__(instance, "_bsonic_raw", None)
            object.__setattr__(instance, "_bsonic_repo", None)
        if self._loading():
            _after_load(instance, self)
        return instance

    def _upgraded(self, data: bytes, error: DocumentDecodeError, read: int = 0) -> Any:
        """The document upgraded by the ``@bsonic.upgrade`` methods of the class it was read as.

        The instance keeps the stored bytes, so that ``save()`` writes what the upgrade changed
        (unless ``read`` says ``read_only()``, which keeps none; ``_PARTIAL``: a projection read it).

        Raises:
            DocumentDecodeError: ``error``, when there are no upgrades or they do not help.
        """
        cls = error.model if isinstance(error.model, type) else self.model_class
        upgrades = schema_of(cls).upgrades
        if not upgrades:
            raise error
        try:
            document = _core.decode(data)
            for step in upgrades:
                document = step(document)
            upgraded = _core.encode(document)
        except (ValueError, TypeError, KeyError, InvalidResponseError) as problem:
            # the upgrade cannot read the document either (or it holds a string that is not valid UTF-8)
            raise error from problem
        try:
            if read:
                instance = _core.decode_model(
                    self._plan, upgraded, partial=bool(read & _PARTIAL), bind=(*self._binding, ("_bsonic_read", read))
                )
            else:
                instance = _core.decode_model(self._plan, upgraded, bind=self._binding)
        except DocumentDecodeError:
            raise error from error.__cause__
        object.__setattr__(instance, "_bsonic_raw", None if read & _READ_ONLY else data)
        return instance

    def _load_batch(
        self,
        batch: RawBatch,
        policy: DecodeErrorPolicy,
        read: int = 0,
        fields: tuple[bool, frozenset[str]] | None = None,
    ) -> list[M]:
        """The documents of a batch as bound instances, those that do not fit handled by ``policy``.

        ``read``: how the query read them (``_PARTIAL``: a projection left fields out, which stay
        empty; ``_READ_ONLY``: the instances keep no copy of their bytes), kept in their
        ``_bsonic_read`` slot. ``fields``: the projection of a partial read (``Query._fields``), whose
        fields a document lacks read as their defaults, as a whole read gives them.
        """
        if read:
            options: dict[str, Any] = {
                "keep_raw": not read & _READ_ONLY,
                "partial": bool(read & _PARTIAL),
                "bind": (*self._binding, ("_bsonic_read", read)),
            }
        else:
            options = {"bind": self._binding}
        if policy == "raise" and not self._upgrades:
            try:
                instances: list[M] = _core.decode_models(self._plan, batch, **options)
            except DocumentDecodeError as error:
                raise self._located(error) from error.__cause__
        else:
            failures: list[tuple[int, BaseException]] = []
            instances = _core.decode_models(self._plan, batch, errors=failures, **options)
            if failures:
                instances = self._recover(batch, instances, dict(failures), policy, read)
        if fields is not None and read & _PARTIAL:
            _read_defaults(instances, fields)
        if self._loading():
            _after_loads(instances, self)
        return instances

    def _recover(
        self,
        batch: RawBatch,
        decoded: list[M],
        failures: dict[int, BaseException],
        policy: DecodeErrorPolicy,
        read: int = 0,
    ) -> list[M]:
        documents = batch.documents()
        instances: list[M] = []
        ready = iter(decoded)
        for position, data in enumerate(documents):
            failure = failures.get(position)
            if failure is None:
                instances.append(next(ready))
                continue
            assert isinstance(failure, DocumentDecodeError)
            try:
                instances.append(self._upgraded(data, failure, read))
                continue
            except DocumentDecodeError:
                pass
            if policy == "raise":
                raise self._located(failure)
            replacement = None if policy == "skip" else policy(failure)
            if replacement is None:
                self._skipped(failure)
            elif isinstance(replacement, self.model_class):
                instances.append(replacement)
            else:
                raise TypeError(
                    f"on_decode_error: the function returned {with_article(type(replacement).__name__)}; it returns "
                    f"{with_article(self.model_class.__name__)} or None"
                )
        return instances

    def _skipped(self, error: DocumentDecodeError) -> None:
        events = self.client.events
        if not events.wants(EventKind.DOCUMENT_SKIPPED):
            return
        model = error.model.__name__ if isinstance(error.model, type) else self.model_class.__name__
        paths = [mask_keys(problem.path) for problem in error.errors]
        events.emit(
            EventKind.DOCUMENT_SKIPPED,
            f"{with_article(model)} document of {self.collection.full_name} was skipped: "
            f"{', '.join(paths) or 'it'} does not fit",
            {"model": model, "collection": self.collection.full_name, "fields": paths},
        )

    def _refill(self, instance: Any, data: bytes) -> None:
        """Fills ``instance`` with the stored document ``data`` (bound, keeping the bytes)."""
        cls = type(instance)
        if not self._kind(cls).branches:
            try:
                _core.decode_model(cls.__bsonic_plan__, data, bind=self._binding, target=instance)
            except DocumentDecodeError as error:
                upgraded = self._upgraded(data, error)
                _copy_slots(upgraded, instance)
            object.__setattr__(instance, "_bsonic_read", None)  # whole now, with its bytes
            return
        # A class with subclasses: the document may name another class, whose fields the
        # instance has no slots for, so it is decoded apart first.
        try:
            fresh = _core.decode_model(cls.__bsonic_plan__, data, bind=self._binding)
        except DocumentDecodeError as error:
            fresh = self._upgraded(data, error)
        if type(fresh) is not cls:
            raise DocumentDecodeError(
                f"the {cls.__name__} document is {with_article(type(fresh).__name__)} now; read it again", model=cls
            )
        _copy_slots(fresh, instance)

    # ---- reads -----------------------------------------------------------------------------------

    async def get(self, id: Any, /, **shard_key: Any) -> M | None:
        """The document with this id, or ``None``.

        Example::

            user = await users.get(user_id)
            order = await orders.get(order_id, customer_id=customer_id)  # read from one shard

        Args:
            id: The id.
            shard_key: The values of the model's shard key fields: the read then goes to the shard
                that holds the document, rather than to every shard.

        Raises:
            ValidationError: ``id`` is not of the id's type.
            DocumentDecodeError: The document does not fit the model.
            TypeError: A keyword is not a field of the shard key.
        """
        filter = self._id_filter(id)
        if shard_key:
            filter.update(self._shard_given(shard_key, "get"))
        data = await self.collection._find_one_raw(self._scoped(filter))
        if data is None:
            return None
        try:
            return self._load(data)
        except DocumentDecodeError as error:
            raise self._located(error, policy=False) from error.__cause__

    async def get_or_raise(self, id: Any, /, **shard_key: Any) -> M:
        """The document with this id (``shard_key`` as in :meth:`get`).

        Raises:
            DocumentNotFoundError: No document of the model has the id (it is in ``.id``).
        """
        found = await self.get(id, **shard_key)
        if found is None:
            name = self.model_class.__name__
            raise DocumentNotFoundError(f"no {name} document has the id (it is in .id)", model=self.model_class, id=id)
        return found

    async def exists(self, id: Any, /, **shard_key: Any) -> bool:
        """Whether a document of the model has this id (reads only its ``_id``; ``shard_key`` as in :meth:`get`)."""
        filter = self._id_filter(id)
        if shard_key:
            filter.update(self._shard_given(shard_key, "exists"))
        data = await self.collection._find_one_raw(self._scoped(filter), projection={"_id": 1})
        return data is not None

    async def refresh(self, instance: M, /) -> M:
        """Reads the instance's document again, in place, from the primary (so it sees its own writes).

        It binds the instance to this repository, and forgets a write of it whose outcome was unknown
        (a write whose call was cancelled once it was sent is waited for first, so that the document
        read shows what it did).

        Raises:
            DocumentNotFoundError: The document is gone.
        """
        cls = self._own(instance, "refresh")
        id_value = _get(instance, self._id_name)
        filter = self._id_filter(id_value)
        if self._shard:
            filter.update(self._shard_of(instance))
        unresolved = _unresolved(instance)
        if unresolved is not None and unresolved.cancelled:
            await _core.cancelled_writes_ended()
        data = await self.collection._find_one_raw(filter, read_preference=self._primary())
        if data is None:
            _forget(instance)  # gone: what a write of it whose outcome was unknown did no longer matters
            raise DocumentNotFoundError(
                f"refresh(): the {cls.__name__} document does not exist (deleted, or never stored)",
                model=cls,
                id=id_value,
            )
        self._refill(instance, data)
        _forget(instance)
        if self._loading():
            _after_load(instance, self)
        return instance

    async def batch_get(self, ids: Iterable[Any], /) -> list[M]:
        """The documents with these ids, in the order given; missing ones are left out.

        It sends ``{"_id": {"$in": [...]}}`` for every thousand ids.
        """
        from bsonic.refs import _same, id_key

        with self.client._model_span(self.model_class, "batch_get"):
            # Each id checked and in its stored form (an ObjectId's text as the ObjectId); a Decimal's
            # normalized, since MongoDB compares Decimal("1.5") and the stored 1.50 as one number.
            key = id_key(self)
            if key is _same:
                key = self._id_path._encode
            keys = [key(value) for value in ids]
            found: dict[Any, M] = {}
            unique = list(dict.fromkeys(keys))
            for start in range(0, len(unique), _BATCH_GET_CHUNK):
                chunk = unique[start : start + _BATCH_GET_CHUNK]
                query = self.find().filter(raw_filter({"_id": {"$in": chunk}}))
                async for instance in query:
                    found[key(_get(instance, self._id_name))] = instance
            return [found[key] for key in keys if key in found]

    def find(self, *conditions: Condition | bool) -> Query[M]:
        """A query of the documents that meet every condition (none: every document); nothing is read yet.

        Example::

            adults = await users.find(User.age >= 18).sort(User.name).limit(50).all()

        Raises:
            TypeError: A condition is not one (``User.age == 3`` builds one; ``3 == 3`` does not), or
                uses a path of another model.
        """
        query: Query[M] = Query(self)
        return query.filter(*conditions) if conditions else query

    async def find_one(self, *conditions: Condition | bool) -> M | None:
        """The first document that meets every condition, or ``None``: ``find(*conditions).first()``.

        It goes through :meth:`find`, so a repository of your own whose ``find()`` hides documents
        hides them here too. Without a sort, which of several documents comes first is the server's
        choice: ``find(...).sort(...).first()`` picks one, and ``find(...).one()`` refuses a second.

        Example::

            ada = await users.find_one(User.email == "ada@example.com")

        Raises:
            TypeError: A condition is not one, or uses a path of another model; before any I/O.
        """
        return await self.find(*conditions).first()

    def aggregate(self, pipeline: RawPipeline | None = None, /) -> Aggregation[dict[str, Any]]:
        """An aggregation of the model's documents, built with typed paths; nothing is read yet.

        A subclass of a polymorphic model aggregates its own documents (its entities). The
        results are dicts until :meth:`~bsonic.Aggregation.into` names a result model.

        Example::

            top = await (
                users.aggregate()
                .match(User.active == True)
                .group(User.address.city, users=bsonic.count())
                .into(CityStats)
                .sort(CityStats.users.desc())
                .all()
            )

        Args:
            pipeline: Stages to start with, in MongoDB's own language
                (``bsonic.raw_pipeline([{"$geoNear": {...}}])``), sent as given.
        """
        aggregation: Aggregation[dict[str, Any]] = Aggregation(self)
        return aggregation if pipeline is None else aggregation.stage(pipeline)

    async def estimated_count(self) -> int:
        """The number of documents in the collection, from its metadata (fast, not exact).

        On sharded clusters it counts orphaned documents, and after an unclean shutdown it can be
        off; ``find().count()`` is exact. It counts every document of the collection, those of
        other entities too.
        """
        reply = await self.collection.database.command({"count": self.collection.name})
        return int(reply.get("n", 0))

    # ---- change streams --------------------------------------------------------------------------

    def watch(
        self,
        *,
        operations: Iterable[OperationType] = OPERATIONS,
        full_document: FullDocument | None = None,
        full_document_before_change: FullDocumentBeforeChange | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at: Timestamp | None = None,
        raw_pipeline: Sequence[Mapping[str, Any]] = (),
        batch_size: int | None = None,
        max_await_time: float | timedelta | None = None,
        comment: str | None = None,
    ) -> ModelChangeStream[M]:
        """The changes to the model's documents, as they happen (nothing is sent yet).

        A :class:`~bsonic.ModelChangeStream` of :class:`~bsonic.Change` objects, which starts on
        the server when it is entered, started or first read. Change streams need a replica set
        or a sharded cluster (on a standalone server, starting one raises
        :class:`~bsonic.errors.UnsupportedTopologyError`). A subclass of a polymorphic model
        watches its own entities. See ``docs/guides/change-streams.md``::

            async with client.model(Order).watch(full_document="update_lookup") as stream:
                async for change in stream:
                    if change.operation_type == "update" and change.update.touches(Order.status):
                        await notify(change.new)

        Args:
            operations: The operations to report (``"insert"``, ``"update"``, ``"replace"``,
                ``"delete"``; all of them by default).
            full_document: What an update's ``change.new`` holds: ``"update_lookup"`` (the
                document as it is when the change is read), ``"when_available"`` or
                ``"required"`` (the document the update left, which the collection keeps with
                ``change_stream_images=True``); ``None`` without it. Inserts and replaces
                carry the document anyway.
            full_document_before_change: ``"when_available"`` or ``"required"``: ``change.old``
                holds the document before an update, a replace or a delete (which the collection
                keeps with ``change_stream_images=True``).
            resume_after: Start after the change of this token (``change.resume_token``,
                ``stream.resume_token``).
            start_after: As ``resume_after``, and also after an invalidation (the token of a
                :class:`~bsonic.errors.ChangeStreamInvalidatedError`).
            start_at: Start at this cluster time (``change.cluster_time``).
            raw_pipeline: Stages added after bsonic's ``$match`` (raw MongoDB, sent as given:
                values from user input go in ``{"$eq": value}`` in a ``$match`` and in
                ``{"$literal": value}`` in expressions); they must keep the event's ``_id``.
            batch_size: Changes per batch from the server.
            max_await_time: How long the server waits for changes before it answers a batch
                with none (seconds or ``timedelta``; the server's default is 1 s).
            comment: Shown with the operation in the server's logs and profiler.

        Raises:
            ConfigurationError: Images asked of a model without ``change_stream_images=True``, or
                a subclass's watch whose operations would not tell their entity (an update
                without ``full_document=`` or ``full_document_before_change=``, a delete without
                ``full_document_before_change=``).
            TypeError: An argument of the wrong type.
            ValueError: An unknown operation, more than one of ``resume_after``,
                ``start_after`` and ``start_at``, or a resume token without its ``_data`` text or
                with a key that starts with ``$`` (a token from a request: answer 400).
        """
        if self._timeseries is not None:
            name = self.model_class.__name__
            raise TypeError(
                f"watch() of {name}: its collection is a time series collection, and MongoDB has no change streams "
                "of them (166 on 7.0 and 8.0, 115 on 9.0)"
            )
        view_on = _options(self.model_class).view_on
        if view_on is not None:
            raise TypeError(
                f"watch() of {self.model_class.__name__}: it is a view of {view_on.__name__}'s collection, and "
                f"MongoDB has no change streams of views (166): watch {view_on.__name__} "
                f"(client.model({view_on.__name__}).watch())"
            )
        if self.session is not None:
            raise ValueError(
                f"watch() of {self.model_class.__name__}: change streams do not run in a session; use "
                f"client.model({self.model_class.__name__}).watch()"
            )
        return _watch(
            self.client,
            [self],
            operations=operations,
            full_document=full_document,
            full_document_before_change=full_document_before_change,
            resume_after=resume_after,
            start_after=start_after,
            start_at=start_at,
            raw_pipeline=raw_pipeline,
            batch_size=batch_size,
            max_await_time=max_await_time,
            comment=comment,
        )

    # ---- writes of instances -------------------------------------------------------------------

    if TYPE_CHECKING:

        async def create(self, instance: M, /) -> M:
            """Inserts the instance as a new document; it never overwrites one.

            ``before_save`` hooks and model validators run first; the instance gets its automatic
            fields (``created_at``, ``updated_at``, ``version``) and is bound to this repository.
            It takes an instance: ``Model.create(client, **values)`` builds one from field values.

            Raises:
                DocumentAlreadyExistsError: A document has the instance's id (``put()`` replaces it).
                UniqueConstraintError: Another document has the value of a unique field (or of the
                    fields of a unique index).
                ValidationError: A model validator refused the instance, or a value cannot be stored.
            """
            ...

    else:

        async def create(self, instance: M = MISSING, /, **values: Any) -> M:
            """Inserts the instance as a new document; it never overwrites one.

            ``before_save`` hooks and model validators run first; the instance gets its automatic
            fields (``created_at``, ``updated_at``, ``version``) and is bound to this repository.
            It takes an instance: ``Model.create(client, **values)`` builds one from field values.

            Raises:
                DocumentAlreadyExistsError: A document has the instance's id (``put()`` replaces it).
                UniqueConstraintError: Another document has the value of a unique field (or of the
                    fields of a unique index).
                ValidationError: A model validator refused the instance, or a value cannot be stored.
                TypeError: Field values rather than an instance, before any I/O.
            """
            if values or instance is MISSING:
                raise self._values_refused(values)
            with self.client._model_span(self.model_class, "create"):
                if await self._settle(instance, "create") == "done":
                    return instance
                return await self._create(await self._prepare_create(instance, "create"), "create")

    def _values_refused(self, values: Mapping[str, Any]) -> TypeError:
        """The error of ``create()`` given field values (or nothing) rather than an instance."""
        name = self.model_class.__name__
        got = f"field values ({', '.join(values)})" if values else "no instance"
        return TypeError(
            f"{type(self).__name__}.create() takes an instance, got {got}: "
            f"`await repository.create({name}(field=value, ...))`, "
            f"or `await {name}.create(client, field=value, ...)`, which builds it from field values"
        )

    async def _prepare_create(self, instance: Any, method: str, queued: Container[int] | None = None) -> _Prepared:
        cls, kind = self._creating(instance, method)
        schema = kind.schema
        if "before_save" in schema.hooks or (
            "before_save" in self._hooks.points and self._hooks.matching("before_save", cls)
        ):
            await _run_hooks(instance, schema, "before_save", skip=self._skip, repository=self, operation="create")
        return self._encode_create(instance, cls, kind, queued)

    def _prepare_create_now(self, instance: Any, queued: Container[int] | None = None) -> _Prepared | None:
        """:meth:`_prepare_create` of a batch's create without a coroutine: ``None`` when ``before_save`` hooks apply.

        Most models have none: a batch of them then spares a coroutine for each instance (about
        a tenth of the CPU of ``batch_create()``). For the others, :meth:`_prepare_create` runs the
        hooks and prepares the write.
        """
        # (The batch checked that the instance is of the repository's model: no _own() again.)
        cls, kind = self._creating(instance, "create", owned=True)
        if "before_save" in kind.schema.hooks or (
            "before_save" in self._hooks.points and self._hooks.matching("before_save", cls)
        ):
            return None
        return self._encode_create(instance, cls, kind, queued)

    def _creating(self, instance: Any, method: str, *, owned: bool = False) -> tuple[type, _Kind]:
        """The class and kind of an instance to create, checked before its hooks run (``owned``: of the model)."""
        if self._read_only is not None:
            self._refuse_write(method)
        if self._timeseries is not None:  # (checked here: a call per write costs models of other collections)
            self._refuse_timeseries_transaction(method)
        cls = type(instance) if owned else self._own(instance, method)
        if _read_as(instance) & _PARTIAL:
            raise _partial_refused(instance, method)
        return cls, self._kind(cls)

    def _encode_create(self, instance: Any, cls: type, kind: _Kind, queued: Container[int] | None) -> _Prepared:
        """The create of ``instance`` once its ``before_save`` hooks ran: validators, checks, stamps, encoding."""
        schema = kind.schema
        if schema.validators:
            _run_validators(instance, schema)
        if schema.refs:  # (a call less for models without references)
            check_written(instance, schema, queued, self.client._unsaved_refs)
        if kind.timed:
            now = _now()
            stamps = _stamps(kind, now, created=now)
        else:  # (a call less for models without created_at() and updated_at())
            stamps = _stamps(kind, None, created=None) if kind.version is not None else {}
        # What the encoding takes besides the slots: a model without stored properties needs no call.
        values = stored_values(schema, instance, stamps or None) if schema.computed else stamps or None
        document = _core.encode_model(schema.plan, instance, values, True, True)
        # Positional, up to the document and the stamps (filter, update, array filters, upsert and multi
        # as their defaults): keywords cost a third of the call, which every create of a batch makes.
        return _Prepared(
            "create",
            self,
            cls,
            kind,
            instance,
            _get(instance, self._id_name),
            None,
            None,
            None,
            False,
            False,
            document,
            stamps,
        )

    async def _create(self, write: _Prepared, method: str) -> Any:
        instance = write.instance
        assert write.document is not None
        try:
            with _sending(write, method):
                await self.collection.insert_one(typing.cast("Mapping[str, Any]", write.document))
        except DuplicateKeyError as error:
            # A create of the instance whose outcome was unknown may have been applied since.
            if error.index_name == "_id_" and await self._settle(instance, "create") == "done":
                return instance
            raise await write.duplicate(error, method) from error
        _forget(instance)
        self._written(instance, write.document, write.stamps)
        if "after_save" in write.info.schema.hooks or (
            "after_save" in self._hooks.points and self._hooks.matching("after_save", type(instance))
        ):
            await _run_hooks(instance, write.info.schema, "after_save", write, skip=self._skip, repository=self)
        return instance

    async def put(self, instance: M, /) -> M:
        """Writes the instance whole: creates its document, or replaces the one with its id.

        A loaded instance writes back the keys its model does not declare, and keeps its
        ``created_at``. ``before_save`` and ``after_save`` hooks run.

        Raises:
            ValueError: A field declared ``immutable=True`` changed since the instance was read.
            UniqueConstraintError: Another document has the value of a unique field.
        """
        with self.client._model_span(self.model_class, "put"):
            await self._settle(instance, "put")
            write = await self._prepare_put(instance, "put")
            assert write.filter is not None
            assert write.document is not None
            try:
                with _sending(write, "put"):
                    await self.collection.replace_one(
                        write.filter, typing.cast("Mapping[str, Any]", write.document), upsert=True
                    )
            except DuplicateKeyError as error:
                raise await self._duplicate(write.cls, write.id_value, error) from error
            _forget(instance)
            self._written(instance, write.document, write.stamps)
            if "after_save" in write.info.schema.hooks or (
                "after_save" in self._hooks.points and self._hooks.matching("after_save", type(instance))
            ):
                await _run_hooks(instance, write.info.schema, "after_save", write, skip=self._skip, repository=self)
            return instance

    async def _prepare_put(self, instance: Any, method: str, queued: Container[int] | None = None) -> _Prepared:
        if self._read_only is not None:
            self._refuse_write(method)
        if self._timeseries is not None:
            self._refuse_timeseries(method, _TIMESERIES_REPLACE)
        cls = self._own(instance, method)
        if _read_as(instance) & _PARTIAL:
            raise _partial_refused(instance, method)
        kind = self._kind(cls)
        if "before_save" in kind.schema.hooks or (
            "before_save" in self._hooks.points and self._hooks.matching("before_save", type(instance))
        ):
            await _run_hooks(instance, kind.schema, "before_save", skip=self._skip, repository=self, operation="put")
        if kind.schema.validators:
            _run_validators(instance, kind.schema)
        check_written(instance, kind.schema, queued, self.client._unsaved_refs)
        raw = _get(instance, "_bsonic_raw")
        if kind.immutable and (raw is MISSING or raw is None) and _read_as(instance) & _READ_ONLY:
            fields = ", ".join(f"{cls.__name__}.{name}" for name in kind.immutable.values())
            raise ValueError(
                f"{cls.__name__}.{method}(): this instance was read with read_only(), which keeps no copy of the "
                f"document to check its immutable fields ({fields}) against: refresh() it first, or read it without "
                "read_only()"
            )
        if kind.immutable and raw is not MISSING and raw is not None:
            _, as_read, _, _ = self._baseline(instance, kind, raw, compared=False)
            _refuse_immutable(cls, kind, *_core.diff_documents(_encode(kind.schema, instance, stored=raw), as_read))
        now = _now() if kind.timed else None
        created = MISSING
        if kind.created_at is not None:
            created = _get(instance, kind.created_at.name)
        stamps = _stamps(kind, now, created=now if created is MISSING or created is None else created)
        schema = kind.schema
        values = stored_values(schema, instance, stamps or None) if schema.computed else stamps or None
        stored = raw if isinstance(raw, bytes) else None
        document = _encode_values(schema, instance, values, stored, checked=True)
        id_value = _get(instance, self._id_name)
        filter = self._id_filter(id_value)
        if self._shard:
            filter.update(self._shard_of(instance))
        return _Prepared(
            "put", self, cls, kind, instance, id_value, filter=filter, upsert=True, document=document, stamps=stamps
        )

    async def save(self, instance: M, /, *, condition: Condition | bool | None = None) -> M:
        """Writes what changed since the instance was read; a new instance is created instead.

        It compares the instance's encoding with that of its state as read, and sends ``$set`` and
        ``$unset`` of the fields that differ (paths into embedded documents, arrays whole) with a
        new ``updated_at`` and ``version``. The filter is the id, the version read (with
        ``bsonic.version()``) and ``condition``. When nothing changed, nothing is sent. Undeclared
        keys are left alone; a field read under one of its ``read_names`` is written under its
        stored name, and the old key removed.

        Raises:
            DocumentNotFoundError: The document is gone (``put()`` writes it again).
            VersionConflictError: Another writer changed the document since it was read.
            ConditionalCheckFailedError: ``condition`` does not hold.
            UniqueConstraintError: Another document has the new value of a unique field.
            ValueError: The id, or a field declared ``immutable=True``, changed.
        """
        with self.client._model_span(self.model_class, "save"):
            await self._settle(instance, "save")
            write = await self._prepare_save(instance, condition, "save")
            if write is None:
                return instance
            if write.kind == "create":
                return await self._create(write, "save")
            assert write.filter is not None
            assert write.document is not None
            try:
                with _sending(write, "save"):
                    result = await self.collection.update_one(write.filter, write.update)
            except DuplicateKeyError as error:
                raise await self._duplicate(write.cls, write.id_value, error) from error
            if result.matched_count == 0:
                if await self._settle(instance, "save") is not None:
                    # Its earlier write was applied since: save what is left.
                    return await self.save(instance, condition=condition)
                raise await write.refusal("save")
            _forget(instance)
            self._written(instance, write.document, write.stamps)
            if "after_save" in write.info.schema.hooks or (
                "after_save" in self._hooks.points and self._hooks.matching("after_save", type(instance))
            ):
                await _run_hooks(instance, write.info.schema, "after_save", write, skip=self._skip, repository=self)
            return instance

    def _check_save(self, instance: Any, condition: Condition | bool | None, method: str) -> None:
        """Refuses a condition on the save of an instance that was not read, which creates it."""
        raw = _get(instance, "_bsonic_raw")
        if condition is not None and (raw is MISSING or raw is None):
            raise ValueError(
                f"{type(instance).__name__}.{method}(): this instance was not read from MongoDB, so {method}() "
                "creates it, and condition= is for documents that exist"
            )

    async def _prepare_save(
        self, instance: Any, condition: Condition | bool | None, method: str, queued: Container[int] | None = None
    ) -> _Prepared | None:
        """The write of what changed, the creation of a new instance, or ``None`` when nothing changed."""
        if self._read_only is not None:
            self._refuse_write(method)
        cls = self._own(instance, method)
        raw = _get(instance, "_bsonic_raw")
        if raw is MISSING or raw is None:
            _refuse_read_only(instance, method)
            self._check_save(instance, condition, method)
            return await self._prepare_create(instance, method, queued)
        if self._timeseries is not None:
            self._refuse_timeseries(method, _TIMESERIES_UPDATE)
        kind = self._kind(cls)
        schema = kind.schema
        if "before_save" in schema.hooks or (
            "before_save" in self._hooks.points and self._hooks.matching("before_save", type(instance))
        ):
            await _run_hooks(instance, schema, "before_save", skip=self._skip, repository=self, operation="save")
        if schema.validators:
            _run_validators(instance, schema)
        check_written(instance, schema, queued, self.client._unsaved_refs)
        loaded, as_read, baseline, old_keys = self._baseline(instance, kind, raw)
        computed = stored_values(schema, instance)
        current = _encode_values(schema, instance, computed, raw)
        changes, removals = _core.diff_documents(current, baseline)
        if changes is None and removals is None and not old_keys:
            return None
        if kind.immutable:
            # Against the instance as read: a field moved from an old key, or upgraded, is no change.
            _refuse_immutable(cls, kind, *_core.diff_documents(current, as_read))
        if kind.chooses:
            # The unions told apart by a function where the save sets or unsets a path read back as written.
            paths = [path for part in (changes, removals) if part is not None for path in part]  # (keys only)
            _core.encode_model(schema.plan, instance, computed, False, paths)
        stamps = _stamps(kind, _now(), created=None)
        if stamps:
            current = _encode_values(schema, instance, {**computed, **stamps} if computed else stamps, raw)
            changes, removals = _core.diff_documents(current, baseline)
        update: dict[str, Any] = {}
        if changes is not None:
            update["$set"] = changes
        if old_keys:
            update["$unset"] = {**(removals.decode() if removals is not None else {}), **dict.fromkeys(old_keys, "")}
        elif removals is not None:
            update["$unset"] = removals
        source = loaded if loaded is not None else instance
        id_value = _get(source, self._id_name)
        expected = _version_of(source, kind)
        conditions = _compiled(condition, self.model_class)
        shard = self._shard_of(instance) if self._shard else None
        return _Prepared(
            "save",
            self,
            cls,
            kind,
            instance,
            id_value,
            filter=self._write_filter(id_value, kind, expected, conditions, shard),
            update=update,
            document=current,
            stamps=stamps,
            expected=expected,
            conditions=conditions,
            shard=shard,
        )

    def _baseline(
        self, instance: Any, kind: _Kind, raw: bytes, *, compared: bool = True
    ) -> tuple[Any, bytes, bytes, list[str]]:
        """The instance as read, its encoding, the encoding that writes compare with, and old keys.

        The document is decoded again and encoded, so that what decoding normalizes (a default for
        a missing key, an int64 that fits an int32) never looks like a change: changes of the
        instance are differences from that encoding. What a write sends differs from it where the
        document is not stored as the model reads it. A field read under one of its ``read_names``
        is missing from the encoding that writes compare with, so that it is written under its
        stored name (the last item lists the old keys to remove). A document that needed an upgrade
        is compared with its stored bytes, so that saving it writes what the upgrade changed; one
        that pydantic validates on reads, with the document decoded without validation (as
        ``model_construct()`` builds it), so that saving it writes what the validators changed. The
        bytes of a partial instance (``only()``, ``exclude()``) are decoded as partial too: the
        fields they lack stay out of both encodings, so that writes leave them alone. ``compared=False``:
        the caller needs the instance as read alone (the third item is then its encoding too).
        """
        plan = kind.schema.plan
        # A partial instance leaves out the stored properties that read a field it lacks.
        lenient = bool(_read_as(instance) & _PARTIAL)
        try:
            if lenient:
                loaded = _core.decode_model(plan, raw, keep_raw=False, partial=True)
            else:
                loaded = _core.decode_model(plan, raw, keep_raw=False)
        except DocumentDecodeError as error:
            try:
                upgraded = self._upgraded(raw, error)
            except DocumentDecodeError:
                return None, raw, raw, []
            return upgraded, bytes(_encode(kind.schema, upgraded, lenient=lenient, strict=False)), raw, []
        as_read = bytes(_encode(kind.schema, loaded, lenient=lenient, strict=False))
        source, computed, stored = loaded, None, as_read
        if kind.validated and compared:
            # What the validators changed on the read (a value they derive or normalize, a default
            # they fill) is a change: compare with the document as stored, decoded as it is.
            try:
                source = _core.decode_model(plan, raw, keep_raw=False, partial=lenient, construct=True)
            except DocumentDecodeError:
                # A value that only a validator makes readable (a `mode="before"` one that rescues
                # a legacy form): the instance as read is all there is to compare with.
                source = loaded
            else:
                computed = self._computed_as_stored(kind.schema, source, loaded, lenient)
                stored = bytes(_encode_values(kind.schema, source, computed, None, False))
        if not kind.renamed:
            return loaded, as_read, stored, []
        old_keys: list[str] = []
        moved: Any = None
        keys = _core.decode(raw).keys()
        for name, stored_name, olds in kind.renamed:
            present = [old for old in olds if old in keys]
            if not present:
                continue
            old_keys.extend(present)
            if stored_name not in keys:  # read from an old key: written under the stored name
                if moved is None:
                    moved = _copy.copy(source)
                object.__delattr__(moved, name)
        if moved is None:
            return loaded, as_read, stored, old_keys
        if computed is None:  # the stored properties as read: the copy lacks the field read under an old key
            computed = stored_values(kind.schema, source, lenient=lenient)
        return loaded, as_read, bytes(_encode_values(kind.schema, moved, computed, None, False)), old_keys

    @staticmethod
    def _computed_as_stored(schema: Schema, compared: Any, loaded: Any, lenient: bool) -> dict[str, Any] | None:
        """The stored properties of a document decoded without validation (``compared``), for ``_baseline``.

        A property is the application's code, which may read what only validation sets (a private
        attribute that ``model_post_init()`` fills): such a document's properties are those of the
        instance as read.
        """
        if not schema.computed:
            return None
        try:
            return stored_values(schema, compared, lenient=lenient)
        except Exception:  # noqa: BLE001  # (whatever the property raises)
            return stored_values(schema, loaded, lenient=lenient)

    def _write_filter(
        self,
        id_value: Any,
        kind: _Kind,
        expected: Any,
        conditions: Sequence[dict[str, Any]],
        shard: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The filter of a write of one document: its id, its shard key, the version read, and conditions."""
        document: dict[str, Any] = self._id_filter(id_value)
        if shard:
            document.update(shard)
        if expected is not _UNCHECKED and kind.version is not None:
            document[kind.version.stored] = {"$eq": expected}
        if conditions:
            return {"$and": [document, *conditions]}
        return document

    def _written(
        self, instance: Any, document: RawDocument | bytes, stamps: dict[str, Any], schema: Schema | None = None
    ) -> None:
        """Binds ``instance`` to the document a write left (``schema``: its class's, when the caller has it)."""
        set_slot = object.__setattr__
        for name, value in stamps.items():
            set_slot(instance, name, value)
        set_slot(instance, "_bsonic_raw", bytes(document))
        set_slot(instance, "_bsonic_repo", self._home)
        read = _read_as(instance)
        if read & _READ_ONLY:  # it keeps the bytes it wrote now, as an instance read for saving does
            set_slot(instance, "_bsonic_read", read & _PARTIAL or None)
        if schema is None:
            schema = _schema(instance)
        extra = schema.pydantic
        if extra is not None:
            # A pydantic model holds its datetimes as validated: now as stored, as a read returns them.
            extra.written(instance, stamps)
        else:
            forms = schema.forms
            if forms:  # containers edited in place hold what the program put in: now as stored
                stored_forms(instance, forms)

    # ---- unresolved writes (section 6.7) ---------------------------------------------------------

    async def _settle(self, instance: Any, method: str, planned: _Prepared | None = None) -> str | None:
        """Settles the instance's unresolved write, if it has one, before (or after a refusal of) a write of it.

        It reads the document by id: a version token the write set, a document as a create sent it,
        or a document gone after a delete says that the write was applied, and the instance becomes
        what the write left it (its ``after_*`` hooks run; an applied update keeps the fields changed
        on the instance since, unsaved). Writes that are the same when sent again (``put()``, and
        ``save()`` without a condition, of a model without a version) need no read, and the other
        writes of such a model are settled only by their document being gone.

        Returns:
            ``None`` when there is none, or it was not applied (the call goes on and sends its
            own write; the instance keeps it, since its request may still be applied), or its
            document is gone and the model has no version; ``"applied"`` when it was applied;
            ``"done"`` when it was this call's own write (``create()``, ``delete()``, or ``update()``
            with the same actions, ``planned``), which is not sent again.

        Raises:
            WriteOutcomeUnknownError: Reading the document cannot tell whether the write was applied.
            ValueError: An update that was applied changed fields that the instance has unsaved
                changes of.
        """
        settling = self._settling(instance, method)
        if settling is None:
            return None
        outcome = self._settled(instance, method, planned, settling, await self._settling_read(settling))
        if outcome is not None:
            await self._settled_hooks(instance, settling)
        return outcome

    def _settling(self, instance: Any, method: str) -> _Settling | None:
        """What settling the instance's unresolved write takes: ``None`` when it has none, or needs no read.

        Writes that are the same when sent again (``put()``, and ``save()`` without a condition, of a
        model without a version) are forgotten without a read.
        """
        unresolved = _unresolved(instance)
        if unresolved is None:
            return None
        info = self._kind(self._own(instance, method))
        kind = unresolved.kind
        if info.version is None and (kind == "put" or (kind == "save" and not unresolved.conditional)):
            _forget(instance)  # sent again, it writes the same values
            return None
        filter = self._id_filter(unresolved.id_value)
        if unresolved.shard:
            filter.update(unresolved.shard)
        return _Settling(unresolved, info, filter)

    async def _settling_read(self, settling: _Settling) -> bytes | None:
        """The read that settles an unresolved write: its document as stored, from the primary.

        A write whose call was cancelled once it was sent goes on until it ends: the read waits for
        that first, or it could come before the write and find it not applied.
        """
        if settling.unresolved.cancelled:
            await _core.cancelled_writes_ended()
        return await self.collection._find_one_raw(settling.filter, read_preference=self._primary())

    def _settled(
        self, instance: Any, method: str, planned: _Prepared | None, settling: _Settling, data: bytes | None
    ) -> str | None:
        """Settles the instance's unresolved write from ``data``, its document as stored (see :meth:`_settle`).

        The ``after_*`` hooks of a write found applied are left to :meth:`_settled_hooks`, so that
        what the call is to do is known also when they raise.
        """
        unresolved, info = settling.unresolved, settling.info
        kind = unresolved.kind
        if info.version is None and kind in ("put", "save", "update"):
            if data is None:  # gone: whatever the write did, the call goes on without it
                _forget(instance)
                return None
            raise self._still_unknown(instance, unresolved, info, data)
        applied = _applied(unresolved, info, data)
        if applied is None:
            raise self._still_unknown(instance, unresolved, info, data)
        if not applied:
            return None
        if kind == "update":
            assert data is not None
            edits = self._edits_since(instance, info, data, method)
            _forget(instance)
            self._refill(instance, data)
            if self._loading():
                _after_load(instance, self)
            for name, value in edits.items():  # the caller's changes since the update, still to be saved
                object.__setattr__(instance, name, value)
        elif kind == "delete":
            _forget(instance)
            raw = _get(instance, "_bsonic_raw")
            if raw is not None and raw is not MISSING:
                settling.deleted = bytes(raw)
            object.__setattr__(instance, "_bsonic_raw", None)
        else:
            _forget(instance)
            assert unresolved.document is not None
            self._written(instance, unresolved.document, unresolved.stamps)
        if kind != method:
            return "applied"
        if kind in ("create", "delete") or (planned is not None and unresolved.actions == _actions(planned)):
            return "done"
        return "applied"

    async def _settled_hooks(self, instance: Any, settling: _Settling) -> None:
        """Runs the ``after_*`` hooks of the instance's earlier write, which :meth:`_settled` found applied.

        A delete that writes its rules after it (``atomic=False``) and whose outcome was unknown
        wrote none: they are written first, as that delete would have before its hooks.
        """
        if settling.unresolved.rules_after:
            await self._settled_rules(instance, settling.deleted)
        await _run_hooks(
            instance,
            settling.info.schema,
            _AFTER_HOOKS[settling.unresolved.kind],
            skip=settling.unresolved.skip,
            repository=self,
            operation=settling.unresolved.kind,
        )

    def _edits_since(self, instance: Any, info: _Kind, data: bytes, method: str) -> dict[str, Any]:
        """The fields changed on a read instance since its update whose outcome was unknown, with their values.

        Settling the update, which was applied, fills the instance with the stored document
        ``data``, and keeps these on it, unsaved.

        Raises:
            ValueError: The stored document changed one of them too, so that keeping either value
                would lose the other.
        """
        raw = _get(instance, "_bsonic_raw")
        if raw is MISSING or raw is None:
            return {}  # not read: it takes the stored document, as an update's result
        plan = info.schema.plan
        fields = info.schema.fields
        _, as_read, _, _ = self._baseline(instance, info, raw, compared=False)
        current = _encode(info.schema, instance, lenient=True, stored=raw)
        edited = [name for name in _changed_fields(current, as_read, info) if name in fields]
        if not edited:
            return {}
        try:
            stored = _core.decode_model(plan, data, keep_raw=False)
        except DocumentDecodeError as error:
            stored = self._upgraded(data, error)
        if type(stored) is type(instance):  # otherwise filling the instance refuses the document
            changed = _changed_fields(_encode(info.schema, stored, stored=data), as_read, info)
            both = [name for name in edited if name in changed]
            if both:
                raise ValueError(
                    f"{method}() of {with_article(type(instance).__name__)}: its update() whose outcome was "
                    f"unknown was applied, "
                    f"and it changed {', '.join(both)}, which the instance has unsaved changes of; refresh() the "
                    "instance (it reads the document and forgets the update), and make the changes again"
                )
        return {name: value for name in edited if (value := _get(instance, name)) is not MISSING}

    def _still_unknown(
        self, instance: Any, unresolved: _Unresolved, info: _Kind, data: bytes | None
    ) -> WriteOutcomeUnknownError:
        """The error of a write of an instance whose unresolved write a read cannot settle.

        Its ``.document`` is the document the read found (``data``), as the model decodes it.
        """
        name = type(instance).__name__
        kind = unresolved.kind
        if kind == "create":
            why = (
                "a document has the instance's id, and it is not the one create() sent (another writer's, or "
                "changed since)"
            )
        elif info.version is None:
            why = (
                f"{name} has no version, so an update or a write with a condition cannot be told apart from "
                "another writer's"
            )
        else:
            why = "the instance was not read, so the update did not check its version"
        error = WriteOutcomeUnknownError(
            f"{name}: whether its {kind}() was applied is still unknown: {why}; refresh() the instance (it reads "
            "the document and forgets the write), see what it holds, and write again (the error's .document is the "
            "document as stored)"
        )
        error.message = str(error)
        if data is not None:
            error.document = _decoded(self._root_plan if self._scope is not None else self._plan, data)
        return error

    # ---- updates -------------------------------------------------------------------------------

    @overload
    async def update(
        self,
        target: Any,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[True] = True,
        **shard_key: Any,
    ) -> M: ...
    @overload
    async def update(
        self,
        target: Any,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[False],
        **shard_key: Any,
    ) -> None: ...
    async def update(
        self,
        target: Any,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: bool = True,
        **shard_key: Any,
    ) -> M | None:
        """Applies update actions to one document atomically, and returns it as stored after them.

        ``target`` is an instance of the model, which is refreshed in place with the result (its
        version is checked when it was read), or an id. It is ``findOneAndUpdate``: it reads
        nothing first. Values were checked when the actions were built, and bounds that depend on
        the stored value join the filter as guards. ``updated_at`` and ``version`` are set too.

        The model's rules across fields (``@bsonic.validator``, pydantic's model validators) run
        before an update of an instance whose actions all set or remove fields, on the instance
        with those values applied, as before ``save()``. With ``upsert``, the ``set_on_insert()``
        values are checked too, as the insert would store them, since bsonic cannot tell whether
        the server will insert or update. Of other updates (increments and the other actions, a
        pipeline, an update by id) only the server knows the result: they run no rules, and a rule
        they must keep belongs in ``condition=``.

        Example::

            await users.update(user, User.visits.increment(), User.tags.append(["vip"]))
            await users.update(user_id, User.name.set("Bob"), condition=User.active == True)
            await stats.update(day_id, DailyStat.views.increment(), upsert=True)

        Args:
            target: An instance of the model, or the id of a document.
            actions: Update actions (``User.visits.increment()``), or one ``raw_pipeline()``.
            condition: A condition the document must meet.
            upsert: Create the document when none has the id: fields the actions leave alone get
                the instance's values (or their defaults for an id) through ``$setOnInsert``.
            returning: ``False`` sends ``updateOne``, which costs the server less, and returns
                ``None``; an instance is left as it was then (``refresh()`` it before saving it).
            shard_key: With an id, the values of the model's shard key fields, so that the write
                goes to one shard (an instance gives its own). MongoDB 7.0 needs them unless
                ``returning=False``.

        Raises:
            DocumentNotFoundError: No document has the id (without ``upsert``).
            VersionConflictError: Another writer changed the instance's document since it was read.
            ConditionalCheckFailedError: ``condition`` does not hold.
            UniqueConstraintError: Another document has the new value of a unique field.
            ValidationError: A guard failed: the change would take a field out of its bounds; or a
                rule across fields refused the instance as the update would leave it (nothing sent).
            DocumentDecodeError: The update was applied, and the document it returned does not
                fit the model (it ran no rules); the message says so: do not send it again.
            ValueError: The instance has unsaved changes (``save()`` or ``refresh()`` it first), an
                upsert would leave a required field without a value or has an action whose guard
                is counted with ``$expr``, which MongoDB refuses in an upsert's filter (a key of a
                dict with ``max_length=``, an ``append()`` to a list of embedded documents with
                ``max_length=``), there is no action, or MongoDB 7.0 would refuse the write
                without the shard key.
        """
        with self.client._model_span(self.model_class, "update"):
            planned = self._plan_update(target, actions, condition, upsert, shard_key, "update")
            instance = planned.instance
            if instance is not None and await self._settle(instance, "update", planned) == "done":
                return instance if returning else None
            write = await self._prepare_update(planned)
            filter = write.filter
            assert filter is not None
            if returning:
                await self._check_shard_key(filter, "update", instance=instance is not None)
            try:
                with _sending(write, "update"):
                    if returning:
                        data = await self.collection._find_and_modify_raw(
                            filter,
                            update=write.update,
                            upsert=upsert,
                            return_after=True,
                            array_filters=write.array_filters,
                        )
                        written = data is not None
                    else:
                        result = await self.collection.update_one(
                            filter, write.update, upsert=upsert, array_filters=write.array_filters
                        )
                        written = result.matched_count > 0 or result.upserted_id is not None
                        data = None
            except DuplicateKeyError as error:
                raise await write.duplicate(error, "update") from error
            if not written:
                if instance is not None and (settled := await self._settle(instance, "update", write)) is not None:
                    # Its earlier write was applied since: done, or this one goes on from there.
                    if settled == "done":
                        return instance if returning else None
                    return await self.update(
                        instance, *actions, condition=condition, upsert=upsert, returning=returning
                    )
                raise await write.refusal("update")
            if instance is not None:
                _forget(instance)
            if data is None:  # returning=False: the instance is left as it was
                if instance is not None and (
                    "after_update" in write.info.schema.hooks
                    or ("after_update" in self._hooks.points and self._hooks.matching("after_update", type(instance)))
                ):
                    await _run_hooks(
                        instance, write.info.schema, "after_update", write, skip=self._skip, repository=self
                    )
                return None
            try:
                if instance is None:
                    return self._load(data)
                self._refill(instance, data)
            except DocumentDecodeError as error:
                raise _applied_unread(error, "update()") from error
            if self._loading():
                _after_load(instance, self)
            if "after_update" in write.info.schema.hooks or (
                "after_update" in self._hooks.points and self._hooks.matching("after_update", type(instance))
            ):
                await _run_hooks(instance, write.info.schema, "after_update", write, skip=self._skip, repository=self)
            return instance

    def _plan_update(
        self,
        target: Any,
        actions: Sequence[UpdateAction | RawPipeline],
        condition: Condition | bool | None,
        upsert: bool,
        shard_key: Mapping[str, Any],
        method: str,
    ) -> _Prepared:
        """The update of ``target``, checked: what the instance's hooks cannot change.

        :meth:`_prepare_update` completes it.
        """
        if self._read_only is not None:
            self._refuse_write(method)
        if self._timeseries is not None:
            self._refuse_timeseries(method, _TIMESERIES_UPDATE)
        model = self.model_class
        instance: Any = target if isinstance(target, model) else None
        cls: type = type(instance) if instance is not None else model
        if instance is not None and shard_key:
            raise TypeError(
                f"{method}() of {with_article(cls.__name__)} instance takes its shard key from the instance"
            )
        if instance is None and isinstance(target, _Persistence):
            raise TypeError(
                f"{method}() of {model.__name__} got {with_article(type(target).__name__)}: use client.model() of it"
            )
        kind = self._kind(cls)
        if instance is None:
            _refuse_stored(kind, cls, f"{method}() by id")
        unwritten: list[tuple[str, Any]] = []
        pinned = pinned_values(condition) if upsert and isinstance(condition, Condition) else None
        update, array_filters, guards = self._compile_update(
            actions, cls, kind, unwritten, method, pinned, instance is not None
        )
        write = _Prepared(
            "update",
            self,
            cls,
            kind,
            instance,
            update=update,
            array_filters=array_filters or None,
            upsert=upsert,
            conditions=_compiled(condition, model),
            guards=guards,
            unwritten=unwritten,
            pinned=pinned,
        )
        if instance is None:
            write.id_value = target
            write.shard = self._shard_given(shard_key, method)
        return write

    async def _prepare_update(self, write: _Prepared, queued: Container[int] | None = None) -> _Prepared:
        """Completes a planned update: runs the instance's ``before_update`` hooks and rules, and builds the filter.

        The model's rules across fields run when every action sets or removes a field
        (:func:`_check_rules`).
        """
        instance = write.instance
        kind = write.info
        if write.unwritten:
            self._check_unwritten(write, queued)
        if instance is not None:
            _refuse_read_only(instance, "update")
            if "before_update" in kind.schema.hooks or (
                "before_update" in self._hooks.points and self._hooks.matching("before_update", type(instance))
            ):
                await _run_hooks(
                    instance, kind.schema, "before_update", skip=self._skip, repository=self, operation="update"
                )
            raw = _get(instance, "_bsonic_raw")
            loaded = raw is not MISSING and raw is not None
            if loaded:
                _refuse_unsaved(instance, kind, raw, self)
            write.id_value = _get(instance, self._id_name)
            write.expected = _version_of(instance, kind) if loaded else _UNCHECKED
            write.shard = self._shard_of(instance)
            if kind.schema.validators:
                _check_rules(write)
        if kind.schema.computed:
            self._stored_update(write, "update")
        model = self.model_class
        guard_filters = [compile_filter(guard, model) for guard, _ in write.guards]
        conditions = [*write.conditions, *guard_filters]
        filter = self._write_filter(write.id_value, kind, write.expected, conditions, write.shard)
        write.filter = self._scoped(filter) if instance is None else filter
        if write.upsert:
            _refuse_counted_upsert(write.cls, "update", write.guards, guard_filters)
            given: set[str] = {"_id"}
            partial: dict[str, str] = {}
            nulls: set[str] = set()
            for part in (*write.conditions, write.shard or {}):
                whole, parts, empty = _equalities(part, kind)
                given |= whole
                partial.update(parts)
                nulls |= empty
            keyed = _dict_keys((*write.conditions, write.shard or {}), kind)
            self._complete(
                write.update,
                write.cls,
                kind,
                instance,
                frozenset(given),
                partial,
                frozenset(nulls),
                write.pinned,
                keyed,
            )
        return write

    def _check_unwritten(self, write: _Prepared, queued: Container[int] | None) -> None:
        """Refuses an update whose actions hold a reference to an instance never written (not a ``queued`` one)."""
        if write.unwritten:
            held = [
                (path, found)
                for path, found in write.unwritten
                if not is_bound(found) and id(found) not in (queued or ())
            ]
            refuse_unwritten(write.cls, held)

    def _stored_update(self, write: _Prepared, method: str) -> None:
        """Adds the new values of the stored properties that an update of an instance changes, or refuses it.

        bsonic computes them before MongoDB applies the update: from the instance, with the
        values that the update's ``$set`` and ``$unset`` give the fields they read. They join the
        update, which stays one atomic write; without a version to check, the filter requires the
        other fields they read to hold the instance's values. Any other change of a field they
        read (an increment, an element appended) is refused, since bsonic would not know the
        result: set the field, or change it on the instance and ``save()`` it.
        """
        kind = write.info
        schema = kind.schema
        cls = write.cls
        name = cls.__name__
        instance = write.instance
        assert instance is not None  # refused by _plan_update
        update = write.update
        if isinstance(update, list):
            raise TypeError(
                f"{method}() of {name} with a pipeline (a raw_pipeline(), or a set() of a path or an expression): "
                "bsonic computes its stored properties "
                f"({_names(schema.computed)}) from the document, and cannot tell what a pipeline stores; change the "
                "fields on the instance and save() it"
            )
        stamps = {spec.stored for spec in (kind.updated_at, kind.version) if spec is not None}
        changed: dict[str, list[tuple[str, str]]] = {}
        for operator, keys in update.items():
            if operator == "$setOnInsert":
                continue
            for key in [*keys, *keys.values()] if operator == "$rename" else keys:
                top = key.partition(".")[0]
                if top in stamps:
                    continue
                spec = schema.by_stored.get(top)
                if spec is not None and spec.role == "computed":
                    raise ValueError(
                        f"{method}() of {name}: {name}.{spec.name} is a stored property, which computes its value; "
                        "change the fields it reads"
                    )
                changed.setdefault(spec.name if spec is not None else top, []).append((operator, key))
        reads = _reads(instance, schema) if changed else set()
        affected = [field for field in changed if reads is None or field in reads]
        if affected:
            others = [key for field in affected for operator, key in changed[field] if operator not in _SIMULATED]
            if others:
                raise ValueError(
                    f"{method}() of {name}: it changes {', '.join(others)} in a way bsonic cannot compute, and the "
                    f"stored properties ({_names(schema.computed)}) read {', '.join(affected)}: set the whole field "
                    f"({name}.{affected[0]}.set(...)), or change it on the instance and save() it"
                )
            document = _encode(schema, instance, stored=_stored_bytes(instance)).decode()
            for operator, keys in update.items():
                if operator not in _SIMULATED:
                    continue
                for key, value in keys.items():
                    if key.partition(".")[0] not in stamps and not _apply(document, key, value, operator):
                        raise ValueError(
                            f"{method}() of {name}: bsonic cannot compute what {key} stores, and the stored "
                            f"properties ({_names(schema.computed)}) read {key.partition('.')[0]}: set the whole "
                            "field, or change it on the instance and save() it"
                        )
            partial = bool(_read_as(instance) & _PARTIAL)  # the fields it lacks are not in the document
            result = _core.decode_model(schema.plan, _core.encode(document), keep_raw=False, partial=partial)
            values = stored_values(schema, result)
            assert values is not None
            sets = update.setdefault("$set", {})
            for spec in schema.computed:
                sets[spec.stored] = spec.type.encode(values[spec.name], f"{name}.{spec.name}", True)
            if write.expected is _UNCHECKED or kind.version is None:
                # What the values were computed from: the fields read that the update leaves alone.
                paths: Mapping[str, Path[Any]] = type.__getattribute__(cls, "__bsonic_paths__")
                held = [
                    compile_filter(paths[field] == value, cls)
                    for field in (schema.fields if reads is None else sorted(reads))
                    if field in schema.fields
                    and field not in changed
                    and schema.fields[field].role != "id"
                    and (value := _get(instance, field)) is not MISSING
                ]
                write.conditions = [*write.conditions, *held]
        if write.upsert:
            # An insert stores the instance's values (and those the update sets).
            inserts = update.setdefault("$setOnInsert", {})
            sets = update.get("$set", {})
            values = stored_values(schema, instance)
            assert values is not None
            for spec in schema.computed:
                if spec.stored not in sets:
                    inserts.setdefault(spec.stored, spec.type.encode(values[spec.name], f"{name}.{spec.name}", True))

    def _compile_update(
        self,
        actions: Sequence[UpdateAction | RawPipeline],
        cls: type,
        kind: _Kind,
        unwritten: list[tuple[str, Any]] | None = None,
        method: str = "update",
        pinned: Mapping[str, Any] | None = None,
        exact: bool = False,
    ) -> tuple[Any, list[dict[str, Any]], list[tuple[Condition, FieldError]]]:
        """The update document (or pipeline), with ``updated_at`` and a new version, its array filters and guards.

        Actions that hold a reference to an instance never written are refused, or (with
        ``unwritten``, a list) handed back in it for the caller to refuse when it sends the write.
        ``pinned``: what an upsert's filter gives the fields of ``chosen_by=`` pairs (``compile_update()``).
        ``exact``: the update is of one instance of ``cls``, whose document is no subclass's
        (``check_reached()``).

        Raises:
            TypeError: An action is neither an update action nor a ``raw_pipeline()`` (``method``
                names the call in the message).
        """
        _refuse_non_actions(actions, cls, method)
        if type.__subclasses__(cls):  # (a class without subclasses has no action of one)
            _refuse_subclass_fields(actions, cls, method)
        held = unwritten if unwritten is not None else []
        for action in actions:
            if not isinstance(action, RawPipeline) and action._unwritten:
                held.extend(action._unwritten)
        if unwritten is None:
            # An instance may have been written since the action was built.
            refuse_unwritten(cls, [(path, found) for path, found in held if not is_bound(found)])
        stamps: dict[str, Any] = {}
        now = _now()
        if kind.updated_at is not None:
            stamps[kind.updated_at.stored] = _stamp(kind.updated_at, now)
        if kind.version is not None:
            stamps[kind.version.stored] = _token()
        if len(actions) == 1 and isinstance(actions[0], RawPipeline):
            stages: list[Any] = list(actions[0].stages)
            if stamps:
                stages.append({"$set": {key: {"$literal": value} for key, value in stamps.items()}})
            return stages, [], []
        if any(isinstance(action, RawPipeline) for action in actions):
            raise TypeError("update(): a raw_pipeline() is the only action of its update")
        if not actions:
            if not stamps:
                raise ValueError(f"update() of {cls.__name__} needs an action (it has no updated_at or version to set)")
            return {"$set": stamps}, [], []
        compiled = compile_update(typing.cast("Sequence[UpdateAction]", actions), cls, pinned=pinned)
        check_reached(actions, cls, exact, method, kind.schema)
        update = compiled.update
        if isinstance(update, list):  # an action sets an expression: a pipeline
            if stamps:
                update.append({"$set": {key: {"$literal": value} for key, value in stamps.items()}})
            return update, compiled.array_filters, compiled.guards
        if stamps:
            sets = update.setdefault("$set", {})
            for key, value in stamps.items():
                if key in sets:
                    raise ValueError(f"update(): {key} is set by bsonic on every update")
                sets[key] = value
        return update, compiled.array_filters, compiled.guards

    def _complete(
        self,
        update: Any,
        cls: type,
        kind: _Kind,
        instance: Any,
        given: frozenset[str],
        partial: Mapping[str, str] | None = None,
        nulls: frozenset[str] = frozenset(),
        pinned: Mapping[str, Any] | None = None,
        keyed: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """Completes an upsert's update: what an insert needs and the actions leave alone, by ``$setOnInsert``.

        ``given`` are the fields that the insert takes whole from the filter's equalities, and
        ``partial`` those it would make of part of them (``address.city``, or an element of an
        array), by their stored paths: an action must set those whole. ``pinned`` are the values
        that the equalities give the fields of ``chosen_by=`` pairs (``pinned_values()``).

        Raises:
            ValueError: A required field without a default is left alone, or an action or the
                filter changes part of a field that an insert would create with that part only.
        """
        if isinstance(update, list):
            raise TypeError(
                "an upsert takes update operators, not a pipeline (a raw_pipeline(), or a set() of a path or an "
                "expression, whose pipeline has no $setOnInsert to fill an inserted document with)"
            )
        for source, target in update.get("$rename", {}).items():
            for key in (source, target):
                if key.partition(".")[0] in kind.schema.by_stored:
                    raise ValueError(
                        f"upsert of {cls.__name__}: $rename of {source} to {target} moves the value of a declared "
                        "field of a document that exists, and an upsert may insert one (with the field's default): "
                        "rename in an update without upsert"
                    )
        touched: set[str] = set(given)
        acted: set[str] = set()  # the fields that the actions change
        set_whole: set[str] = set()
        schema = kind.schema
        _check_inserted(cls, schema, update, given, keyed or {})
        # MongoDB copies an equality with None into the insert as a null: a field that leaves None
        # out has no key then (and documents that match keep none).
        removed = [key for key in sorted(nulls) if not any(key in fields for fields in update.values())]
        for operator, fields in update.items():
            for key in fields:
                top, dot, rest = key.partition(".")
                touched.add(top)
                acted.add(top)
                if not dot:
                    set_whole.add(top)
                if operator == "$setOnInsert" or not dot:
                    continue
                spec = schema.by_stored.get(top)
                base = _unwrap(spec.type) if spec is not None else None
                form = base.form if base is not None else "any"
                if form != "dict" or "." in rest or rest.startswith("$"):
                    raise ValueError(
                        f"update(upsert=True) of {cls.__name__}: {key} changes part of {top}, which an insert would "
                        f"create with that part only; set {top} whole, or create the document first"
                    )
        for top, key in (partial or {}).items():
            if top not in set_whole:
                raise ValueError(
                    f"upsert of {cls.__name__}: MongoDB makes the inserted document of the filter's equalities, and "
                    f"the condition on {key} would create {top} as part of its value; set {top} whole with an "
                    "action, put an equality on the whole field in the filter, or create the document first"
                )
        if removed:
            update.setdefault("$unset", {}).update(dict.fromkeys(removed, ""))
        inserts: dict[str, Any] = {}
        known: dict[str, Any] = {}  # the values of the fields before this one, for defaults that take them
        for spec in schema.fields.values():
            if spec.stored in touched or spec.role in ("updated_at", "version"):
                continue
            if spec.role == "created_at":
                inserts[spec.stored] = _stamp(spec, _now())
                continue
            value = _get(instance, spec.name) if instance is not None else MISSING
            if value is MISSING and spec.role == "id":  # an upsert by filter: a new id, as the constructor makes
                info = spec.info
                if info.default_factory is not None:
                    try:
                        value = info.default_factory({}) if info.factory_values else info.default_factory()  # type: ignore[call-arg]
                    except KeyError as error:
                        raise ValueError(_unknown_value(cls, spec.name, error)) from None
                elif info.default is not MISSING:
                    value = info.default
                else:
                    raise ValueError(
                        f"update(upsert=True) of {cls.__name__} would create a document without an id, and the id "
                        f"has no default: put {cls.__name__}.{spec.name} == ... in the filter"
                    )
            if value is MISSING:
                how, *payload = spec.missing
                if how == "required":
                    raise ValueError(
                        f"update(upsert=True) of {cls.__name__} would create a document without {spec.name}, which "
                        f"has no default: set it with an action ({cls.__name__}.{spec.name}.set_on_insert(...))"
                    )
                if how == "empty":
                    continue
                if how == "value":
                    value = payload[0]
                elif how == "factory_values":
                    try:
                        value = payload[0](dict(known))
                    except KeyError as error:
                        raise ValueError(_unknown_value(cls, spec.name, error)) from None
                else:
                    value = payload[0]()
            known[spec.name] = value
            if value is None and spec.omit_none:
                continue  # left out: reads give None
            inserts[spec.stored] = spec.type.encode(value, f"{cls.__name__}.{spec.name}", True)
        _check_chosen_inserts(cls, schema, touched, acted, known, pinned or {}, update)
        entity = _options(cls).entity
        if entity is not None:
            inserts[_options(cls).type_attribute or "_type"] = entity
        if inserts:
            existing = update.setdefault("$setOnInsert", {})
            for key, value in inserts.items():
                existing.setdefault(key, value)

    async def get_or_create(self, filter: Condition | bool, /, **values: Any) -> tuple[M, bool]:
        """The document that meets ``filter``, or a new one made of its equalities and ``values``.

        It sends one ``findOneAndUpdate`` with ``upsert``, which inserts the document when none
        meets the filter. The filter must be equality on exactly the fields of a unique index of
        the model, or on its id: then callers that race create one document, because the index
        refuses a second one and the losing insert reads the winner's document instead. The new
        document's other fields get ``values`` and their defaults, with its automatic fields.
        Like other upserts, it runs no hooks and no model validators.

        Example::

            user, created = await users.get_or_create(User.email == email, name="Ada")

        Args:
            filter: Equality on the fields of a unique index (``User.email == email``, or
                ``(Member.org_id == org) & (Member.number == 7)``).
            values: Values of other fields for a new document, by field name, checked as
                ``set_on_insert()`` checks them. A ``None`` for a field that leaves ``None`` out of
                documents (``store_none=False``) leaves the key out of the new document.

        Returns:
            The instance, bound to this repository, and whether this call created it.

        Raises:
            TypeError: The filter is not equality on the fields of a unique index of the model, or
                a keyword names no field.
            ValueError: A field without a default has no value, a value is for a field of the
                filter, or the filter compares a field with ``None`` or a list field with an
                empty list (which its unique index leaves out).
            UniqueConstraintError: Another unique index refused the new document.
        """
        if self._read_only is not None:
            self._refuse_write("get_or_create")
        if self._timeseries is not None:
            self._refuse_timeseries("get_or_create", _TIMESERIES_FIND_AND_MODIFY)
        with self.client._model_span(self.model_class, "get_or_create"):
            model = self.model_class
            name = model.__name__
            kind = self._kind(model)
            _refuse_stored(kind, model, "get_or_create()")
            condition = _condition(filter)
            document = compile_filter(condition, model)
            equal = _equal_values(document)
            declared = self._unique_declared(frozenset(equal)) if equal else None
            index = declared.name if declared is not None else None
            if equal is not None and equal.keys() == {"_id"}:
                index = "_id_"
            if equal is None or index is None:
                raise TypeError(
                    f"get_or_create() of {name} takes equality on the fields of one of its unique indexes "
                    f"({self._unique_choices()}): with other conditions, callers that race could create two documents"
                )
            for path, value in equal.items():
                if value is None:
                    raise ValueError(
                        f"get_or_create() of {name}: the filter compares {path} with None; a unique index tells "
                        "documents apart by their values, so give one"
                    )
                if declared is not None and not _held(declared.types.get(path), value):
                    # The partial filter of the unique index of a list leaves the document out: the index
                    # would not refuse the second of two callers that race.
                    raise ValueError(
                        f"get_or_create() of {name}: the filter compares {path} with an empty list (or one of nulls "
                        f"only), which its unique index leaves out, so callers that race could each "
                        f"create a document; give {path} an element, or look the document up with find_one() and "
                        "create() it where a race cannot happen"
                    )
            paths: Mapping[str, Path[Any]] = type.__getattribute__(model, "__bsonic_paths__")
            actions: list[UpdateAction] = []
            for key, value in values.items():
                path = paths.get(key)
                if path is None:
                    close = difflib.get_close_matches(key, list(paths), n=1)
                    hint = f"; did you mean {close[0]}=?" if close else ""
                    raise TypeError(f"get_or_create() of {name} got {key}=, which is not a field{hint}")
                if str(path).partition(".")[0] in {key.partition(".")[0] for key in equal}:
                    raise ValueError(
                        f"get_or_create() of {name}: {key} has its value from the filter; leave out {key}="
                    )
                field = path._field_spec()
                if value is None and field is not None and field.omit_none:
                    continue  # a None that the model leaves out: the new document has no key
                actions.append(path.set_on_insert(value))
            pinned = pinned_values(condition)
            compiled = compile_update(actions, model, pinned=pinned).update if actions else {}
            assert isinstance(compiled, dict)  # set_on_insert() values only
            update: dict[str, Any] = compiled
            inserts = update.setdefault("$setOnInsert", {})
            now = _now()
            for spec, value in ((kind.created_at, now), (kind.updated_at, now), (kind.version, None)):
                if spec is not None:
                    inserts[spec.stored] = _token() if value is None else _stamp(spec, value)
            given, partial, nulls = _equalities(document, kind)
            self._complete(update, model, kind, None, given, partial, nulls, pinned, _dict_keys((document,), kind))
            query = self._scoped(document)
            await self._check_shard_key(query, "get_or_create")
            try:
                data = await self.collection._find_and_modify_raw(query, update=update, upsert=True)
            except DuplicateKeyError as error:
                if error.index_name != index:
                    raise await self._duplicate(model, MISSING, error) from error
                # Another caller inserted it first, and the server did not turn this upsert into an
                # update of its document (it does only for a filter of equalities alone): again.
                try:
                    data = await self.collection._find_and_modify_raw(query, update=update, upsert=True)
                except DuplicateKeyError as again:
                    raise await self._duplicate(model, MISSING, again) from again
            if data is not None:
                return self._load(data), False
            # The document as the server inserted it: the filter's equalities, then $setOnInsert.
            inserted: dict[str, Any] = {}
            if "_id" in equal:
                inserted["_id"] = equal["_id"]
            elif "_id" in inserts:
                inserted["_id"] = inserts["_id"]
            for key, value in [*equal.items(), *update["$setOnInsert"].items()]:
                holder = inserted
                *parents, last = key.split(".")
                for parent in parents:
                    holder = holder.setdefault(parent, {})
                holder[last] = value
            return self._load(_core.encode(inserted)), True

    def _unique_declared(self, paths: frozenset[str]) -> DeclaredIndex | None:
        """A unique index that the model declares, of its documents, on exactly these stored paths."""
        model = self.model_class
        for index in model_indexes(model):
            if (
                index.unique
                and frozenset(path for path, _ in index.keys) == paths
                and (index.model is None or issubclass(model, index.model))
                and (index.source is None or index.source.partial_filter is None)
            ):
                return index
        return None

    def _refuse_guarded_upsert(
        self,
        method: str,
        guards: Sequence[tuple[Condition, FieldError]],
        given: frozenset[str],
        document: Mapping[str, Any],
    ) -> None:
        """Refuses an upsert by filter whose actions are checked in its filter, unless a unique index holds them.

        A bound or a ``max_length`` that an action keeps is checked in the update's filter, and so
        is the dict that holds a key an action changes (``labels['de']``: a document stored before
        the field was declared has none): a document that the filter finds and the check skips
        does not match, and the upsert would insert another beside it. A unique index of the
        filter's equalities refuses that insert (``UniqueConstraintError``), as the ``_id`` index
        refuses that of an update by id. The unique index of an optional field, or of a list,
        holds the documents with a value (an element) only: an equality with ``None`` (an empty
        list) gives an insert that it leaves out, and so does not refuse. A guard that the field
        exists (``$inc`` of a field that a document lacks would store what its bounds refuse) is
        met by the filter's equality on it with a value.

        Raises:
            ValueError: The update has such a check, and no unique index of the model holds the
                fields that the filter's equalities give.
        """
        if not guards or "_id" in given:
            return
        model = self.model_class
        values = _equal_values(document, only=False) or {}
        guards = [guard for guard in guards if not _met(compile_filter(guard[0], model), values)]
        if not guards:
            return
        left_out: list[str] = []  # the keys whose equality the unique index leaves out (None, [])
        for index in model_indexes(model):
            if (
                index.unique
                and frozenset(path for path, _ in index.keys) <= given
                and (index.model is None or issubclass(model, index.model))
                and (index.source is None or index.source.partial_filter is None)
            ):
                if index.types:
                    missing = [key for key, types in index.types.items() if not _held(types, values.get(key))]
                    if missing:
                        left_out.extend(key for key in missing if key not in left_out)
                        continue
                return
        error = guards[0][1]
        held = (
            f" (an equality of {', '.join(left_out)} with None or an empty list does not count: the unique index "
            "holds only the documents with a value, so it would not refuse that insert)"
            if left_out
            else ""
        )
        raise ValueError(
            f"{method}(upsert=True) of {model.__name__}: {error.path}: {error.message}, which the update checks in its "
            "filter: a document that the filter finds and the check skips would not match, and the upsert would "
            "insert another beside it; filter with equalities on the fields of a unique index "
            f"({self._unique_choices()}), whose index refuses that insert{held}, or create the document first "
            "(get_or_create()) and update it without upsert=True"
        )

    def _unique_choices(self) -> str:
        model = self.model_class
        found = [
            " and ".join(index.fields)
            for index in model_indexes(model)
            if index.unique
            and (index.model is None or issubclass(model, index.model))
            and (index.source is None or index.source.partial_filter is None)
        ]
        return "; ".join([*found, self._id_name])

    # ---- deletes ---------------------------------------------------------------------------------

    @overload
    async def delete(
        self,
        target: Any,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: Literal[True] = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
        **shard_key: Any,
    ) -> M | None: ...
    @overload
    async def delete(
        self,
        target: Any,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: Literal[False],
        max_cascade: int | None = _rules.MAX_CASCADE,
        **shard_key: Any,
    ) -> bool: ...
    async def delete(
        self,
        target: Any,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: bool = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
        **shard_key: Any,
    ) -> M | bool | None:
        """Deletes one document and returns it as it was, or ``None`` when it was gone already.

        ``target`` is an instance of the model (its version is checked when it was read; it is no
        longer loaded afterwards, so ``save()`` would create it again) or an id, with the values of
        the model's shard key fields as keywords (``delete(order_id, customer_id=...)``), which
        MongoDB 7.0 needs unless ``returning=False``. It is ``findAndModify``, which returns the
        document; ``returning=False`` sends ``deleteOne`` instead, which costs less, and returns
        whether it deleted the document::

            await users.delete(user_id, returning=False)  # True, or False when it was gone already

        When fields of other models refer to the model and declare a delete rule
        (``field(on_delete=...)``), the delete applies them in one transaction with it (the
        session's, when one is in progress): ``"cascade"`` deletes the documents that refer to it
        (applying their own rules), ``"nullify"`` and ``"pull"`` remove the reference, and
        ``"deny"`` refuses the delete. A model that no rule refers to deletes as before.
        ``max_cascade`` bounds how many documents the cascades delete, at every level together:
        a delete whose cascades would delete more is refused, and nothing is deleted.

        Args:
            target: An instance of the model, or an id.
            condition: The delete happens only if the document meets it.
            rules: Apply the delete rules of the references to the model (``False``: delete
                without them, leaving the references dangling).
            atomic: Apply them in a transaction with the delete. ``False`` applies them without
                one, for a standalone server: the checks of ``"deny"`` first, then the delete,
                then the other rules, and a failure part way leaves what was written.
            returning: ``False`` sends ``deleteOne`` and returns ``True``, or ``False`` when the
                document was gone already: nothing is read or decoded (no ``after_load`` hooks).
                An earlier delete of the instance whose outcome was unknown, found applied,
                counts as this one's: ``True``, as ``batch_delete()`` counts it.
                Hooks, checks and rules are those of the default.
            max_cascade: How many documents the cascades of the delete may delete, at every
                level together (10,000 by default); ``None`` for no bound.
            shard_key: The values of the shard key's fields, for a delete by id.

        Returns:
            The document as it was (an instance that is not loaded), or ``None`` when it was gone
            already; with ``returning=False``, whether the delete deleted it.

        Raises:
            VersionConflictError: Another writer changed the instance's document since it was read.
            ConditionalCheckFailedError: ``condition`` does not hold.
            ReferencedError: A reference to the document says ``on_delete="deny"``, a cascade
                goes deeper than bsonic follows, or the cascades would delete more documents than
                ``max_cascade`` (nothing is deleted).
            UnsupportedTopologyError: Rules apply, and the server is standalone (say ``atomic=False``).
            DocumentDecodeError: The deleted document does not fit the model (it is deleted).
            ValueError: MongoDB 7.0 would refuse the delete without the shard key.
        """
        if max_cascade is not _rules.MAX_CASCADE:
            _rules.check_max_cascade(max_cascade, "delete")
        if returning and self._timeseries is not None:
            self._refuse_timeseries(
                "delete",
                "and MongoDB refuses findAndModify on one, which returns the document (7.0: 166; 8.0 and later as a "
                "retryable write): delete(returning=False) sends deleteOne",
            )
        with self.client._model_span(self.model_class, "delete"):
            planned = self._plan_delete(target, condition, shard_key, "delete")
            instance = planned.instance
            if instance is not None and await self._settle(instance, "delete") == "done":
                return None if returning else True  # its earlier delete deleted it
            # (Inlined: a model that no rule refers to pays an attribute read, not a call.)
            known_at, known = self._rules  # one read: the pair stays together
            ruled = rules and (known or known_at is not _rules._generation)
            applied = self._delete_rules(planned.cls) if ruled else ()
            data: bytes | bool | None
            cascaded: _rules.Applying | None = None
            if applied:
                data, write, cascaded = await _rules.delete_one(
                    self, planned, applied, atomic=atomic, returning=returning, max_cascade=max_cascade
                )
            else:
                write = await self._prepare_delete(planned)
                assert write.filter is not None
                if returning:
                    await self._check_shard_key(write.filter, "delete", instance=instance is not None)
                with _sending(write, "delete"):  # (not through _remove: a coroutine less for each delete)
                    if returning:
                        data = await self.collection._find_and_modify_raw(write.filter)
                    else:
                        data = (await self.collection.delete_one(write.filter)).deleted_count > 0
            if not data:
                if instance is not None and (settled := await self._settle(instance, "delete")) is not None:
                    # Its earlier write was applied since: done, or this one goes on from there.
                    if settled == "done":
                        return None if returning else True  # its earlier delete deleted it
                    return await self.delete(
                        instance,
                        condition=condition,
                        rules=rules,
                        atomic=atomic,
                        returning=returning,
                        max_cascade=max_cascade,
                    )
                refusal = await write.refusal("delete")
                if not isinstance(refusal, DocumentNotFoundError):
                    raise refusal
                if instance is not None:
                    _forget(instance)  # the document is gone, and what was unresolved with it
                return None if returning else False
            deleted = self._deleted(data) if data is not True else True
            if instance is not None:
                _forget(instance)
                object.__setattr__(instance, "_bsonic_raw", None)
                if "after_delete" in write.info.schema.hooks or (
                    "after_delete" in self._hooks.points and self._hooks.matching("after_delete", type(instance))
                ):
                    try:
                        await _run_hooks(
                            instance, write.info.schema, "after_delete", write, skip=self._skip, repository=self
                        )
                    except Exception as error:
                        if cascaded is not None:
                            # The documents its rules reached were deleted or changed too: their hooks run.
                            await _rules.run_after_besides(cascaded, error)
                        raise
            if cascaded is not None:
                await cascaded.run_after()  # those of the documents its rules reached (hooks=True)
            return deleted

    async def _settled_rules(self, instance: Any, raw: bytes | None) -> None:
        """Applies the delete rules of ``instance``, whose earlier ``atomic=False`` delete was found applied.

        Such a delete writes its rules after the delete, so one whose outcome was unknown wrote
        none. Its ``"deny"`` rules were checked before it: the document is gone. ``raw`` is the
        document as the instance was read (the files it owned), ``None`` when it was not read.
        """
        cls = type(instance)
        if not self._delete_rules(cls):
            return
        deleted = f"the {cls.__name__} document was deleted by an earlier delete whose outcome was unknown"
        applying = _rules.Applying(self.client, self.session, "delete", cls, skip=self._skip, gone=True)
        if raw is not None and applying.owned(cls):
            applying.own(cls, [raw])  # the files of the document as it was read
        try:
            await applying.plan(cls, [_get(instance, self._id_name)])
        except Exception as error:
            error.add_note(
                f"atomic=False: {deleted}, and its delete rules were not applied (the references to it may "
                "remain); apply them by hand, or delete with atomic=True on a replica set"
            )
            raise
        try:
            await _rules._write_after(applying, deleted)
        finally:
            await applying.delete_files()
        await applying.run_after()

    def _plan_delete(
        self, target: Any, condition: Condition | bool | None, shard_key: Mapping[str, Any], method: str
    ) -> _Prepared:
        """The delete of ``target``, checked; :meth:`_prepare_delete` completes it."""
        if self._read_only is not None:
            self._refuse_write(method)
        model = self.model_class
        instance: Any = target if isinstance(target, model) else None
        cls: type = type(instance) if instance is not None else model
        if instance is not None and shard_key:
            raise TypeError(
                f"{method}() of {with_article(cls.__name__)} instance takes its shard key from the instance"
            )
        if instance is None and isinstance(target, _Persistence):
            raise TypeError(
                f"{method}() of {model.__name__} got {with_article(type(target).__name__)}: use client.model() of it"
            )
        kind = self._kind(cls)
        write = _Prepared("delete", self, cls, kind, instance, conditions=_compiled(condition, model))
        if instance is None:
            write.id_value = target
            write.shard = self._shard_given(shard_key, method)
            write.filter = self._scoped(self._write_filter(target, kind, _UNCHECKED, write.conditions, write.shard))
        return write

    def _plan_check(
        self, target: Any, condition: Condition | bool | None, shard_key: Mapping[str, Any], method: str
    ) -> _Prepared:
        """The check of ``target`` in a transaction: an update that replaces its version alone.

        Its filter is the id, the version the instance was read with, and ``condition``. It runs
        no hooks, and leaves ``updated_at`` alone: the document's data does not change.

        Raises:
            TypeError: The model has no version (``bsonic.version()``), or ``target`` is an
                instance of another model, or the model is a view's.
        """
        if self._read_only is not None:
            self._refuse_write(method)
        if self._timeseries is not None:
            self._refuse_timeseries(method, _TIMESERIES_UPDATE)
        model = self.model_class
        instance: Any = target if isinstance(target, model) else None
        cls: type = type(instance) if instance is not None else model
        if instance is not None and shard_key:
            raise TypeError(
                f"{method}() of {with_article(cls.__name__)} instance takes its shard key from the instance"
            )
        if instance is None and isinstance(target, _Persistence):
            raise TypeError(
                f"{method}() of {model.__name__} got {with_article(type(target).__name__)}: use client.model() of it"
            )
        kind = self._kind(cls)
        if kind.version is None:
            raise TypeError(
                f"{method}() of {cls.__name__}: a check replaces the document's version, so that a writer that "
                f"changes it meanwhile conflicts with the transaction, and {cls.__name__} has no version field; "
                "declare one (version: Attr[str] = bsonic.version())"
            )
        conditions = _compiled(condition, model)
        write = _Prepared(
            "update", self, cls, kind, instance, update={"$set": {kind.version.stored: _token()}}, conditions=conditions
        )
        if instance is None:
            write.id_value = target
            write.shard = self._shard_given(shard_key, method)
            write.filter = self._scoped(self._write_filter(target, kind, _UNCHECKED, conditions, write.shard))
            return write
        write.id_value = _get(instance, self._id_name)
        write.expected = _version_of(instance, kind) if _was_read(instance) else _UNCHECKED
        write.shard = self._shard_of(instance)
        write.filter = self._write_filter(write.id_value, kind, write.expected, conditions, write.shard)
        return write

    def _checked(self, write: _Prepared) -> None:
        """Gives an instance that a committed check wrote the version it set (its other fields are as they were)."""
        instance = write.instance
        version = write.info.version
        if instance is None or version is None:
            return
        raw = _get(instance, "_bsonic_raw")
        if raw is MISSING or raw is None:
            if _read_as(instance) & _READ_ONLY:  # read without its bytes: only the version to give
                object.__setattr__(instance, version.name, write.update["$set"][version.stored])
            return
        token = write.update["$set"][version.stored]
        document = _core.decode(raw)
        document[version.stored] = token
        object.__setattr__(instance, version.name, token)
        object.__setattr__(instance, "_bsonic_raw", _core.encode(document))
        object.__setattr__(instance, "_bsonic_repo", self._home)

    async def _prepare_delete(self, write: _Prepared) -> _Prepared:
        """Completes a planned delete of an instance: runs its ``before_delete`` hooks, and builds the filter."""
        instance = write.instance
        if instance is not None:
            kind = write.info
            if "before_delete" in kind.schema.hooks or (
                "before_delete" in self._hooks.points and self._hooks.matching("before_delete", type(instance))
            ):
                await _run_hooks(
                    instance, kind.schema, "before_delete", skip=self._skip, repository=self, operation="delete"
                )
            write.id_value = _get(instance, self._id_name)
            write.expected = _version_of(instance, kind) if _was_read(instance) else _UNCHECKED
            write.shard = self._shard_of(instance)
            write.filter = self._write_filter(write.id_value, kind, write.expected, write.conditions, write.shard)
        return write

    # ---- writes by filter ------------------------------------------------------------------------

    async def find_one_and_update(
        self,
        filter: Condition | bool,
        /,
        *actions: UpdateAction,
        sort: SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None = None,
        upsert: bool = False,
        return_document: Literal["before", "after"] = "after",
    ) -> M | None:
        """Updates the first document that meets ``filter`` (in ``sort`` order) and returns it.

        It runs no instance hooks. Guards of the actions join the filter: a document whose field
        an action would take out of its bounds is not matched.

        Example::

            order = await orders.find_one_and_update(
                Order.status == "placed", Order.status.set("packing"), sort=Order.placed_at
            )  # claims the oldest placed order

        Args:
            filter: Which documents.
            actions: Update actions.
            sort: Which document is first.
            upsert: Insert a document when none matches, from the filter's equalities, the
                actions and the defaults of the other fields.
            return_document: The document ``"after"`` the update (the default) or ``"before"``.

        Returns:
            The document, or ``None`` when none matches (``"before"``: also after an upsert).

        Raises:
            UniqueConstraintError: Another document has the new value of a unique field.
            DocumentDecodeError: The update was applied, and the document returned does not fit
                the model (it runs no rules across fields); the message says so.
            ValueError: The model is sharded, the server is MongoDB 7.0, and the filter has no
                equality on the whole shard key; or an upsert's action has a bound or
                ``max_length=`` (or the dict that holds a key it changes) checked in the filter
                and no unique index holds the filter's equalities, or one counted with ``$expr``,
                which MongoDB refuses in an upsert's filter (a key of a dict with ``max_length=``,
                an ``append()`` to a list of embedded documents with ``max_length=``), or its insert
                would store what a field refuses or leave a required field out.
        """
        if self._read_only is not None:
            self._refuse_write("find_one_and_update")
        if self._timeseries is not None:
            self._refuse_timeseries("find_one_and_update", _TIMESERIES_UPDATE)
        with self.client._model_span(self.model_class, "find_one_and_update"):
            if return_document not in ("before", "after"):
                raise ValueError(f'return_document is "before" or "after", got {return_document!r}')
            model = self.model_class
            kind = self._kind(model)
            _refuse_stored(kind, model, "find_one_and_update()")
            condition = _condition(filter)
            pinned = pinned_values(condition) if upsert else None
            update, array_filters, guards = self._compile_update(
                actions, model, kind, method="find_one_and_update", pinned=pinned
            )
            document = compile_filter(condition, model)
            guard_filters = [compile_filter(guard, model) for guard, _ in guards]
            query = self._scoped({"$and": [document, *guard_filters]} if guard_filters else document)
            if upsert:
                _refuse_counted_upsert(model, "find_one_and_update", guards, guard_filters)
                given, partial, nulls = _equalities(document, kind)
                self._complete(update, model, kind, None, given, partial, nulls, pinned, _dict_keys((document,), kind))
                self._refuse_guarded_upsert("find_one_and_update", guards, given, document)
            await self._check_shard_key(query, "find_one_and_update")
            try:
                data = await self.collection._find_and_modify_raw(
                    query,
                    update=update,
                    sort=_sort(sort, model),
                    upsert=upsert,
                    return_after=return_document == "after",
                    array_filters=array_filters or None,
                )
            except DuplicateKeyError as error:
                raise await self._duplicate(model, MISSING, error) from error
            except (CommandError, WriteError) as error:
                if (named := _overflow(error, model, update, "find_one_and_update")) is not None:
                    raise named from error
                raise
            if data is None:
                return None
            try:
                return self._load(data)
            except DocumentDecodeError as error:
                raise _applied_unread(error, "find_one_and_update()") from error

    async def find_one_and_delete(
        self,
        filter: Condition | bool,
        /,
        *,
        sort: SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None = None,
        rules: bool = True,
        atomic: bool = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
    ) -> M | None:
        """Deletes the first document that meets ``filter`` (in ``sort`` order) and returns it, or ``None``.

        The delete rules of the references to the model apply with it, as with :meth:`delete`
        (``rules=False``, ``atomic=False`` and ``max_cascade`` as there).

        Raises:
            DocumentDecodeError: The deleted document does not fit the model (it is deleted).
            ReferencedError: A reference to the document says ``on_delete="deny"``, or its
                cascades would delete more than ``max_cascade`` documents (nothing is deleted).
            UnsupportedTopologyError: Rules apply, and the server is standalone (say ``atomic=False``).
            ValueError: The model is sharded, the server is MongoDB 7.0, and the filter has no
                equality on the whole shard key.
        """
        if self._read_only is not None:
            self._refuse_write("find_one_and_delete")
        if self._timeseries is not None:
            self._refuse_timeseries("find_one_and_delete", _TIMESERIES_FIND_AND_MODIFY)
        if max_cascade is not _rules.MAX_CASCADE:
            _rules.check_max_cascade(max_cascade, "find_one_and_delete")
        with self.client._model_span(self.model_class, "find_one_and_delete"):
            model = self.model_class
            applied = self._delete_rules(model) if rules else ()
            if applied:
                data = await _rules.find_one_and_delete(
                    self, filter, sort, applied, atomic=atomic, max_cascade=max_cascade
                )
                return None if data is None else self._deleted(data)
            query = self._scoped(compile_filter(_condition(filter), model))
            await self._check_shard_key(query, "find_one_and_delete")
            data = await self.collection._find_and_modify_raw(query, sort=_sort(sort, model))
            return None if data is None else self._deleted(data)

    async def update_many(
        self, filter: Condition | bool, /, *actions: UpdateAction, upsert: bool = False
    ) -> UpdateResult:
        """Applies update actions to every document that meets ``filter`` (no instance hooks).

        Guards of the actions join the filter: documents whose field an action would take out of
        its bounds are left alone. It is not a retryable write.

        With ``upsert``, a filter that matches nothing inserts one document, as ``update(id,
        ..., upsert=True)`` does: from the filter's equalities, the actions, and the defaults of
        the other fields (``$setOnInsert``); a field without a default that nothing gives is
        refused.

        Example::

            result = await stats.update_many(Stat.day == day, Stat.views.increment(), upsert=True)
            result.upserted_id  # the id of the document it inserted, or None

        Args:
            filter: Which documents.
            actions: Update actions.
            upsert: Insert a document when none matches.

        Returns:
            How many documents matched and how many changed, and the id of an inserted document.

        Raises:
            UniqueConstraintError: A unique index refused a document's new value (the documents
                updated before it keep their change).
            ValueError: An upsert would leave a field without a value, or an action or the filter
                changes part of a field that an insert would create with that part only, or an
                action's bound or ``max_length=`` (or the dict that holds a key it changes) is
                checked in the filter and no unique index holds the filter's equalities (a
                document that the check skips would get another beside it), or is counted with
                ``$expr``, which MongoDB refuses in an upsert's filter (a key of a dict with
                ``max_length=``, an ``append()`` to a list of embedded documents with
                ``max_length=``), or the insert would store what a field refuses (an increment's
                amount, too few elements or keys for ``min_length=``) or leave a required field
                out (``pull()``).
            TypeError: An upsert takes a ``raw_pipeline()``.
        """
        write = self._plan_update_many(filter, actions, upsert, "update_many")
        return await self._send_update_many(write)

    def _plan_update_many(
        self,
        filter: Condition | bool,
        actions: Sequence[UpdateAction | RawPipeline],
        upsert: bool,
        method: str,
        unwritten: list[tuple[str, Any]] | None = None,
    ) -> _Prepared:
        """The update of every document that meets ``filter``, checked and completed (it runs no hooks).

        ``unwritten`` (a list) takes the references that the actions hold to instances never
        written, for the caller to refuse when it sends the write; without it they are refused.
        """
        if self._read_only is not None:
            self._refuse_write(method)
        if self._timeseries is not None:  # (checked here: a call per write costs models of other collections)
            self._refuse_timeseries_transaction(method)
        model = self.model_class
        kind = self._kind(model)
        _refuse_stored(kind, model, f"{method}()")
        condition = _condition(filter)
        pinned = pinned_values(condition) if upsert else None
        update, array_filters, guards = self._compile_update(actions, model, kind, unwritten, method, pinned)
        document = compile_filter(condition, model)
        guard_filters = [compile_filter(guard, model) for guard, _ in guards]
        query = self._scoped({"$and": [document, *guard_filters]} if guard_filters else document)
        if self._timeseries is not None:
            self._check_timeseries_update(method, query, update, upsert)
        if upsert:
            _refuse_counted_upsert(model, method, guards, guard_filters)
            given, partial, nulls = _equalities(document, kind)
            self._complete(update, model, kind, None, given, partial, nulls, pinned, _dict_keys((document,), kind))
            self._refuse_guarded_upsert(method, guards, given, document)
        return _Prepared(
            "update",
            self,
            model,
            kind,
            None,
            id_value=MISSING,
            filter=query,
            update=update,
            array_filters=array_filters or None,
            upsert=upsert,
            multi=True,
            unwritten=unwritten if unwritten is not None else [],
        )

    async def _send_update_many(
        self,
        write: _Prepared,
        *,
        hint: str | dict[str, Any] | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> UpdateResult:
        assert write.filter is not None
        try:
            return await self.collection.update_many(
                write.filter,
                write.update,
                upsert=write.upsert,
                array_filters=write.array_filters,
                hint=hint,
                collation=collation,
                comment=comment,
            )
        except DuplicateKeyError as error:
            raise await self._duplicate(write.cls, MISSING, error) from error
        except (CommandError, WriteError) as error:
            if (named := _overflow(error, write.cls, write.update, "update_many")) is not None:
                raise named from error
            raise

    async def delete_many(
        self,
        filter: Condition | bool,
        /,
        *,
        rules: bool = True,
        atomic: bool = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
    ) -> int:
        """Deletes every document that meets ``filter`` (no instance hooks) and returns how many.

        To delete every document of the model, pass ``bsonic.raw_filter({})``. It is not a
        retryable write.

        When references to the model declare delete rules, it reads the ids of the documents
        that meet the filter, deletes them and applies the rules to those, in one transaction, as
        :meth:`delete` does (``rules=False``, ``atomic=False`` and ``max_cascade`` as there:
        ``max_cascade`` counts what the cascades of all of them delete, not the documents that
        meet the filter).

        Raises:
            ReferencedError: A reference to a document says ``on_delete="deny"``, or the cascades
                would delete more than ``max_cascade`` documents (nothing is deleted).
            UnsupportedTopologyError: Rules apply, and the server is standalone (say ``atomic=False``).
            TypeError: The model's collection is a time series collection, rules apply, and
                ``atomic=False`` or ``rules=False`` is not said: MongoDB deletes many of its
                documents outside transactions only (also in the application's transaction).
        """
        if max_cascade is not _rules.MAX_CASCADE:
            _rules.check_max_cascade(max_cascade, "delete_many")
        applied = self._delete_rules(self.model_class) if rules else ()
        if applied:
            with self.client._model_span(self.model_class, "delete_many"):
                return await _rules.delete_many(
                    self, filter, applied, atomic=atomic, method="delete_many", max_cascade=max_cascade
                )
        return await self._send_delete_many(self._plan_delete_many(filter))

    def _plan_delete_many(self, filter: Condition | bool) -> _Prepared:
        """The delete of every document that meets ``filter``, checked (it runs no hooks)."""
        if self._read_only is not None:
            self._refuse_write("delete_many")
        self._refuse_timeseries_transaction("delete_many")
        model = self.model_class
        query = self._scoped(compile_filter(_condition(filter), model))
        return _Prepared("delete", self, model, self._kind(model), None, id_value=MISSING, filter=query, multi=True)

    async def _send_delete_many(
        self,
        write: _Prepared,
        *,
        hint: str | dict[str, Any] | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> int:
        assert write.filter is not None
        result = await self.collection.delete_many(write.filter, hint=hint, collation=collation, comment=comment)
        return result.deleted_count

    # ---- batches ---------------------------------------------------------------------------------

    async def batch_create(self, instances: Iterable[M], /, *, ordered: bool = False) -> BatchWriteResult:
        """Creates many documents in one request, each as :meth:`create` creates it.

        Hooks, model validators and automatic fields apply to each instance as with
        :meth:`create`, and each instance created is bound. The batch is not atomic: an instance
        that a unique index refuses fails alone, and the others are created. See
        :mod:`bsonic.batch`.

        Example::

            result = await users.batch_create([User(email="ada@example.com"), User(email="bob@example.com")])
            result.created  # 2

        Args:
            instances: Instances of the model.
            ordered: Create them in order, and stop at the first that fails (by default MongoDB
                may insert them in any order, and goes on after one fails).

        Returns:
            What was written (``.created``).

        Raises:
            BatchWriteError: Instances were refused (each in ``.failed``, with its
                ``DocumentAlreadyExistsError``, ``UniqueConstraintError`` or
                ``DocumentTooLargeError``) or not sent (``.unsent``); the others were created.
            TypeError: An item is not an instance of the model.
            ValueError: An instance is given twice.
        """
        return await self._batch("create", instances, ordered, "batch_create")

    async def batch_put(self, instances: Iterable[M], /, *, ordered: bool = False) -> BatchWriteResult:
        """Writes many instances whole in one request, each as :meth:`put` writes it.

        Each creates its document, or replaces the one with its id (``replaceOne`` with
        ``upsert``). Hooks, model validators and automatic fields apply as with :meth:`put`, and
        each instance written is bound. The batch is not atomic.

        Returns:
            What was written (``.created`` and ``.replaced``).

        Raises:
            BatchWriteError: Instances were refused (each in ``.failed`` with its error) or not
                sent (``.unsent``); the others were written.
            TypeError: An item is not an instance of the model.
            ValueError: An instance is given twice, or a field declared ``immutable=True``
                changed since it was read (nothing is sent).
        """
        return await self._batch("put", instances, ordered, "batch_put")

    async def batch_delete(
        self, targets: Iterable[M | Any], /, *, ordered: bool = False, rules: bool = True
    ) -> BatchWriteResult:
        """Deletes many documents in one request, by instance or by id, each as :meth:`delete` deletes it.

        An instance's version is checked when it was read (a document another writer changed
        fails with ``VersionConflictError``), its hooks run, and it is no longer loaded
        afterwards. A document that is gone already counts as no delete, and is no error. The
        batch is not atomic, so it cannot apply delete rules: a model that references declare
        them for is refused before anything is sent, unless ``rules=False`` says to delete
        without them.

        Example::

            await users.batch_delete([user, other_id])

        Returns:
            What was written (``.deleted``).

        Raises:
            BatchWriteError: Deletes failed (each in ``.failed`` with its error) or were not sent
                (``.unsent``); the others were made.
            TypeError: An item is an instance of another model.
            ValueError: An instance is given twice, or references to the model declare delete
                rules (``field(on_delete=...)``) and ``rules=False`` is not said.
        """
        return await self._batch("delete", targets, ordered, "batch_delete", rules=rules)

    async def _batch(
        self,
        kind: Literal["create", "put", "delete"],
        targets: Iterable[Any],
        ordered: bool,
        method: str,
        *,
        rules: bool = True,
    ) -> BatchWriteResult:
        with self.client._model_span(self.model_class, method):
            from bsonic.batch import Queued, note_done, prepare, requests, settle, write_batch

            if self._in_transaction():
                raise ValueError(
                    f"{method}() in a transaction: the writes of a batch each have their own outcome, and a "
                    "transaction's succeed or fail together; write them one by one in the transaction, or batch "
                    f"them outside it (client.model({self.model_class.__name__}).{method}(...))"
                )
            if isinstance(targets, (str, bytes, Mapping, _Persistence)) or not isinstance(targets, Iterable):
                raise TypeError(f"{method}() takes an iterable of instances, got {type(targets).__name__}")
            if not isinstance(ordered, bool):
                raise TypeError(f"ordered must be a bool, got {type(ordered).__name__}")
            queued: list[Queued] = []
            seen: set[int] = set()
            for target in targets:
                if kind == "delete":
                    plan = self._plan_delete(target, None, {}, method)
                    known_at, known = self._rules  # one read: the pair stays together
                    ruled = rules and (known or known_at is not _rules._generation)
                    if ruled and (applied := self._delete_rules(plan.cls)):
                        _rules.refuse_batch(plan.cls, applied, method)
                    queued.append(Queued(kind, self, target, plan=plan))
                    if not isinstance(target, _Persistence):
                        continue  # an id
                else:
                    self._own(target, method)  # an instance of the model, or it raises
                    queued.append(Queued(kind, self, target))
                key = id(target)
                if key in seen:
                    raise ValueError(
                        f"{method}(): {with_article(type(target).__name__)} instance is given twice; a batch "
                        f"writes each "
                        "instance once (MongoDB may apply the writes of a batch in any order)"
                    )
                seen.add(key)
            found = await settle(queued, ordered=ordered)
            if found is None:
                prepared = await prepare(queued)
            elif found.raised is not None:  # nothing was sent, but the writes found done are
                error = found.raised[1]
                note_done(error, queued, found)
                raise error
            else:
                try:
                    prepared = await prepare(
                        [entry for _, entry in found.sending], [place for place, _ in found.sending]
                    )
                except Exception as error:
                    note_done(error, queued, found)
                    raise
            collection = self.collection
            return await write_batch(
                prepared,
                lambda part, answered: collection._bulk_write(requests(part), ordered=ordered, answered=answered),
                ordered=ordered,
                found=found,
            )

    # ---- why a write was refused ------------------------------------------------------------------

    async def _duplicate(
        self, cls: type, id_value: Any, error: DuplicateKeyError, sent: RawDocument | None = None
    ) -> ConditionalCheckFailedError:
        """The error of a write that a unique index refused: the id's, or another's, which names its fields.

        The server reports the index's key pattern and the key, except to inserts: then the
        declaration (or the collection's indexes, for an index bsonic did not name) gives the
        pattern, and the document ``sent`` the key.
        """
        refused: ConditionalCheckFailedError
        if error.index_name == "_id_":
            if id_value is MISSING:
                id_value = (error.key_value or {}).get("_id")
            refused = DocumentAlreadyExistsError(
                f"{with_article(cls.__name__)} document has this id already (it is in .id); put() replaces it, "
                f"get() reads it",
                id=id_value,
            )
        else:
            pattern: Mapping[str, Any] | None = error.key_pattern
            key_value: Mapping[str, Any] | None = error.key_value
            if pattern is None and error.index_name is not None:
                declared = index_named(cls, error.index_name)
                if declared is not None:
                    pattern = dict(declared.keys)
                else:
                    with contextlib.suppress(BsonicError):
                        for index in await self.collection.list_indexes():
                            if index.get("name") == error.index_name:
                                pattern = index.get("key")
                                break
            if key_value is None and pattern and sent is not None:
                document = sent.decode()
                key_value = {}
                for path in pattern:
                    value: Any = document
                    for key in path.split("."):
                        value = value.get(key) if isinstance(value, dict) else None
                    key_value[path] = value
            refused = _unique_error(cls, error, pattern, key_value)
        refused.code = error.code
        refused.code_name = error.code_name
        refused.labels = error.labels
        return refused

    # ---- why a write matched nothing -------------------------------------------------------------

    async def _refusal(
        self,
        cls: type,
        id_value: Any,
        kind: _Kind,
        expected: Any,
        conditions: Sequence[dict[str, Any]],
        guards: Sequence[tuple[Condition, FieldError]],
        what: str,
        shard: Mapping[str, Any] | None = None,
    ) -> BsonicError:
        """The error of a write of one document whose filter matched nothing: one read by id tells why."""
        name = cls.__name__
        by_id = self._id_filter(id_value)
        if shard:
            by_id.update(shard)
        collection = self.collection
        data = await collection._find_one_raw(by_id, read_preference=self._primary())
        if data is None:
            where = "with this id and shard key" if shard else "(deleted, or never stored; the id is in .id)"
            message = f"{what}(): the {name} document does not exist {where}"
            return DocumentNotFoundError(message, model=cls, id=id_value)
        stored = _decoded(self._root_plan if self._scope is not None else self._plan, data)
        if stored is not None and not isinstance(stored, self.model_class):
            return DocumentNotFoundError(
                f"{what}(): the document with the id is {with_article(type(stored).__name__)}, not "
                f"{with_article(self.model_class.__name__)}",
                model=cls,
                id=id_value,
            )
        if expected is not _UNCHECKED and kind.version is not None:
            current = _core.decode(data).get(kind.version.stored)
            if current != expected:
                return VersionConflictError(
                    f"{name} was written by another writer since this instance was read (or by this program: "
                    "update(returning=False) and batch.update() leave the instance as it was); refresh() it, apply "
                    f"the change again and {what}() again",
                    expected_version=expected,
                    document=stored,
                )
        for condition in conditions:
            if (
                await collection._find_one_raw(
                    {"$and": [by_id, condition]}, projection={"_id": 1}, read_preference=self._primary()
                )
                is None
            ):
                return ConditionalCheckFailedError(
                    f"{what}(): the condition does not hold for the {name} document, so nothing was written (the "
                    "error's .document is the document as stored)",
                    document=stored,
                )
        for guard, error in guards:
            guard_filter = compile_filter(guard, self.model_class)
            if (
                await collection._find_one_raw(
                    {"$and": [by_id, guard_filter]}, projection={"_id": 1}, read_preference=self._primary()
                )
                is None
            ):
                return validation_error(problem_text(f"{name}.{mask_keys(error.path)}", error.message), [error])
        return ConditionalCheckFailedError(
            f"{what}(): the {name} document changed while the write ran, so its filter matched nothing; try again",
            document=stored,
        )


def _copy_slots(source: Any, target: Any) -> None:
    """Gives ``target`` the slots of ``source`` (an instance of the same class), emptying the others."""
    for klass in type(target).__mro__:
        for name in vars(klass).get("__slots__", ()):
            value = _get(source, name)
            if value is MISSING:
                with contextlib.suppress(AttributeError):
                    object.__delattr__(target, name)
            else:
                object.__setattr__(target, name, value)


def _decoded(plan: Any, data: bytes) -> Any:
    """A document as an unbound, new instance, or ``None`` when it does not fit."""
    try:
        return _core.decode_model(plan, data, keep_raw=False)
    except DocumentDecodeError:
        return None


def _after_load(instance: Any, repository: Repository[Any]) -> None:
    """Runs the ``after_load`` hooks of the instance's model, then those of the repository's client."""
    _after_loads((instance,), repository)


def _after_loads(instances: Iterable[Any], repository: Repository[Any], model: type | None = None) -> None:
    """Runs the ``after_load`` hooks of each instance: its model's, then the client's (found once per class).

    ``model``: the class the instances were read as, when it is not the repository's model (an
    aggregation's results ``into()`` another model), which the context of the client's hooks names.

    Raises:
        TypeError: A hook returned an awaitable: ``after_load`` hooks are synchronous.
    """
    found: dict[type, tuple[Sequence[Callable[[Any], Any]], tuple[_Hook, ...]]] = {}
    registry = repository._hooks
    context: HookContext | None = None
    for instance in instances:
        cls = type(instance)
        hooks = found.get(cls)
        if hooks is None:
            client = registry.matching("after_load", cls) if "after_load" in registry.points else ()
            hooks = found[cls] = (_schema(instance).hooks.get("after_load", ()), client)
        own, client = hooks
        for hook in own:
            result = hook(instance)
            if result is not None:
                _loaded(result, instance, hook.__name__)
        if client:
            if context is None:
                if model is None or issubclass(model, repository.model_class):
                    context = repository._hook_context("load")
                else:
                    context = HookContext("load", model, repository.client, repository.session)
            for entry in client:
                result = entry.function(instance, context)
                if result is not None:
                    _loaded(result, instance, entry.name)


def _loaded(result: Any, instance: Any, name: str) -> None:
    """Refuses what an ``after_load`` hook returned when it is awaitable: they are synchronous."""
    if inspect.isawaitable(result):
        close = getattr(result, "close", None)
        if close is not None:
            close()
        raise TypeError(
            f"{type(instance).__name__}: after_load hooks are synchronous (they run as documents are read), and "
            f"{name}() returned an awaitable"
        )


def _union_skips(first: HookSkips, second: HookSkips) -> HookSkips:
    """The hooks that ``first`` and ``second`` skip together."""
    if first is True or second is True:
        return True
    if first is None or second is None:
        return second if first is None else first
    return first | second


def _merge_skips(skip: HookSkips, names: Iterable[str]) -> Literal[True] | frozenset[str]:
    """The hooks skipped when ``names`` (none: all) join those ``skip`` skips already."""
    if skip is True:
        return True
    given = frozenset(names)
    if not given:
        return True
    return given if skip is None else skip | given


async def _run_hooks(
    instance: Any,
    schema: Schema,
    kind: str,
    write: _Prepared | None = None,
    *,
    skip: HookSkips,
    repository: Repository[Any],
    operation: str | None = None,
) -> None:
    """Runs the instance's hooks of a kind, then the client's, but those that ``skip`` names (``True``: all).

    ``operation`` is what :class:`~bsonic.HookContext` says the write does (by default ``write``'s kind).
    """
    hooks = schema.hooks.get(kind, ())
    registry = repository._hooks
    client = registry.matching(kind, type(instance)) if kind in registry.points else ()
    if not hooks and not client:
        return
    if skip is not None:
        if skip is True:
            return
        if hooks:
            hooks = [hook for hook in hooks if hook.__name__ not in skip]
        if client:
            client = tuple(hook for hook in client if hook.name not in skip)
        if not hooks and not client:
            return
    # In after_save hooks, changed() answers what the write sent (the instance matches it now).
    token = _JUST_SAVED.set((instance, write)) if write is not None and kind == "after_save" else None
    # A before_* hook that raises stops the write and the hooks after it. An after_* hook runs once
    # the write was applied: one that raises does not keep the others (an audit after a cache
    # eviction) from running, and the first error is raised after them, saying so.
    after = kind.startswith("after_")
    failed: list[tuple[str, Exception]] = []
    try:
        for hook in hooks:
            try:
                result = hook(instance)
                if inspect.isawaitable(result):
                    await result
            except Exception as error:
                if not after:
                    raise
                failed.append((hook.__name__, error))
        if client:
            if operation is None:
                assert write is not None
                operation = write.kind
            context = repository._hook_context(operation)
            for entry in client:
                try:
                    result = entry.function(instance, context)
                    if inspect.isawaitable(result):
                        await result
                except Exception as error:
                    if not after:
                        raise
                    failed.append((entry.name, error))
    finally:
        if token is not None:
            _JUST_SAVED.reset(token)
    if failed:
        (name, error), others = failed[0], failed[1:]
        error.add_note(
            f"{kind} hook {name} of {type(instance).__name__} raised after the write was applied (it is not undone): "
            f"the {kind} hooks after it ran"
            + (
                f", and {len(others)} other(s) raised too: "
                + ", ".join(f"{other} ({type(problem).__name__}: {problem})" for other, problem in others)
                if others
                else ""
            )
        )
        raise error


#: The instance whose after_save hooks run, and its write (:func:`changed`).
_JUST_SAVED: Final[contextvars.ContextVar[tuple[Any, _Prepared] | None]] = contextvars.ContextVar(
    "bsonic_just_saved", default=None
)

#: The roles of the fields that bsonic sets on writes, which :func:`changed` leaves out.
_STAMPED: Final = frozenset({"created_at", "updated_at", "version"})


def changed(instance: object, /) -> frozenset[str]:
    """The fields (by attribute name) that ``save()`` of the instance would write now.

    For an instance read from MongoDB, the top-level fields whose values differ from what it
    read: those whose changes ``save()`` sends, stored properties included when their computed
    value changed. A pydantic model that pydantic validates on reads compares with the document as
    stored, so what its validators changed on the read is a change too. For a new instance, which
    ``save()`` creates, every field it holds. The fields
    that bsonic sets on every write (``created_at``, ``updated_at``, ``version``) are left out:
    an empty set means that ``save()`` sends nothing.

    In ``before_save`` hooks it answers what the save will write, with what earlier hooks
    changed; in ``after_save`` hooks, what the write sent (the instance matches its document
    then, so outside them the answer is empty); in ``before_update``, ``after_update`` and
    ``after_load`` hooks it is empty (but what a validated read's validators changed), since
    ``update()`` refuses an instance with unsaved changes and fills it with the stored document.

    Example::

        @bsonic.before_save
        def audit(self) -> None:
            if "email" in bsonic.changed(self):
                self.email_verified = False

    A partial instance (``only()``, ``exclude()``) leaves out the stored properties that read a
    field it lacks (``save()`` refuses to write it then).

    Raises:
        TypeError: ``instance`` is not an instance of a model.
        ValueError: The instance was read with ``read_only()``, which keeps no copy of the document
            to compare with.
    """
    if not isinstance(instance, _Persistence):
        raise TypeError(f"changed() takes an instance of a model, got {type(instance).__name__}")
    just = _JUST_SAVED.get()
    if just is not None and just[0] is instance:
        return _sent_fields(just[1])
    cls = type(instance)
    schema = schema_of(cls)
    raw = _get(instance, "_bsonic_raw")
    if raw is MISSING or raw is None:
        _refuse_read_only(instance, "changed")
        return _fields_of(schema, _encode(schema, instance).decode())
    repository: Repository[Any] | Any = _get(instance, "_bsonic_repo")
    if repository is MISSING or repository is None:
        raise ValueError(f"changed(): this {cls.__name__} holds a document but no repository; refresh() it")
    kind = repository._kind(cls)
    _, _, baseline, old_keys = repository._baseline(instance, kind, raw)
    names = set(_changed_fields(_encode(schema, instance, lenient=True, stored=raw), baseline, kind))
    for key in old_keys:  # read under an old name: written under its stored name
        spec = kind.schema.by_stored.get(key) or next(
            (spec for spec in kind.schema.fields.values() if key in spec.info.read_names), None
        )
        if spec is not None:
            names.add(spec.name)
    return frozenset(name for name in names if (spec := schema.declared.get(name)) is None or spec.role not in _STAMPED)


def _fields_of(schema: Schema, document: Mapping[str, Any]) -> frozenset[str]:
    """The fields (by attribute name) whose stored keys ``document`` holds, but those bsonic sets on writes."""
    by_stored = schema.by_stored
    return frozenset(
        spec.name for key in document if (spec := by_stored.get(key)) is not None and spec.role not in _STAMPED
    )


def _sent_fields(write: _Prepared) -> frozenset[str]:
    """The fields that a write of one document sent (for :func:`changed` in ``after_save`` hooks)."""
    schema = write.info.schema
    if write.kind != "save":  # create and put write the document whole
        return _fields_of(schema, write.document.decode() if write.document is not None else {})
    tops: dict[str, None] = {}
    for operator in ("$set", "$unset"):
        keys = write.update.get(operator) if isinstance(write.update, dict) else None
        for key in keys.decode() if isinstance(keys, _core.RawDocument) else keys or ():
            tops[key.partition(".")[0]] = None
    by_stored = schema.by_stored
    named = {key: spec for spec in schema.fields.values() for key in spec.info.read_names}
    return frozenset(
        spec.name
        for key in tops
        if (spec := by_stored.get(key) or named.get(key)) is not None and spec.role not in _STAMPED
    )


def _stamps(kind: _Kind, now: datetime | None, *, created: datetime | None) -> dict[str, Any]:
    """The automatic fields a write sets, by attribute name (``created``: the creation time, if it sets it).

    ``now`` is the client's time: ``None`` for a model that stores none (``kind.timed`` is false).
    """
    stamps: dict[str, Any] = {}
    if created is not None and kind.created_at is not None:
        stamps[kind.created_at.name] = created
    if kind.updated_at is not None:
        stamps[kind.updated_at.name] = now
    if kind.version is not None:
        stamps[kind.version.name] = _token()
    return stamps


def _version_of(instance: Any, kind: _Kind) -> Any:
    """The version an instance was read with (``None`` for a document without one), or unchecked."""
    if kind.version is None:
        return _UNCHECKED
    value = _get(instance, kind.version.name)
    return None if value is MISSING else value


def _compiled(condition: Condition | bool | None, model: type) -> list[dict[str, Any]]:
    if condition is None:
        return []
    return [compile_filter(_condition(condition), model)]


def _unique_error(
    cls: type, error: DuplicateKeyError, pattern: Mapping[str, Any] | None, key_value: Mapping[str, Any] | None
) -> UniqueConstraintError:
    """A unique index refused a value: the fields from its declaration, else from its key pattern."""
    name = cls.__name__
    index = error.index_name
    declared = index_named(cls, index) if index is not None else None
    fields: tuple[str, ...] = ()
    if declared is not None:
        fields = declared.fields
    elif pattern:
        by_stored = schema_of(cls).by_stored
        named: list[str] = []
        for key in pattern:
            top, dot, rest = key.partition(".")
            spec = by_stored.get(top)
            named.append(f"{spec.name if spec is not None else top}{dot}{rest}")
        fields = tuple(named)
    value: Any = None
    if key_value is not None:
        values = list(key_value.values())
        if len(fields) == 1 and len(values) == 1:
            value = values[0]
        elif len(fields) == len(values):
            value = dict(zip(fields, values, strict=True))
        else:
            value = dict(key_value)
    which = f"unique index {index}" if index else "a unique index"
    if len(fields) == 1:
        message = f"{name}.{fields[0]} is taken ({which}; the value is in .value)"
    elif fields:
        message = f"another {name} has the same {', '.join(fields)} ({which}; the values are in .value)"
    else:
        message = f"{name}: {which} refused the write; another document has the same key (it is in .value)"
    return UniqueConstraintError(message, model=cls, fields=fields, index=index, value=value)


def _refuse_immutable(cls: type, kind: _Kind, changes: RawDocument | None, removals: RawDocument | None) -> None:
    if not kind.immutable:
        return
    for changed in (changes, removals):
        if changed is None:
            continue
        for key in changed.decode():
            name = kind.immutable.get(key.partition(".")[0])
            if name is not None:
                raise ValueError(f"{cls.__name__}.{name} is immutable: it cannot change once stored")


def _refuse_non_actions(actions: Sequence[object], cls: type, method: str) -> None:
    """Refuses, before any I/O, what is neither an update action nor a ``raw_pipeline()`` among ``actions``.

    Raises:
        TypeError: An action is something else: a client or a session (which a repository's
            writes do not take), ``None``, a condition or any other value.
    """
    for action in actions:
        if isinstance(action, (UpdateAction, RawPipeline)):
            continue
        from bsonic.client import Client

        name = cls.__name__
        hint = ""
        if isinstance(action, (Client, Session)):
            hint = f": to write in a session, use `session.model({name}).{method}(...)`"
        raise TypeError(
            f"{method}() takes update actions ({name}.field.set(value)) or one bsonic.raw_pipeline(), got "
            f"{type(action).__name__}{hint}"
        )


def _refuse_subclass_fields(actions: Sequence[UpdateAction | RawPipeline], cls: type, method: str) -> None:
    """Refuses, before any I/O, an action on a field that a subclass of ``cls`` declares (issue #454).

    The update goes to documents of ``cls`` and of every subclass, and another subclass may store a
    field of the same name, of another type: ``Pet.find(...).update(Dog.toy.set(ball))`` would set
    a cat's toy to a ball. The repository of the class that declares the field writes its documents
    only. Fields that ``cls`` declares, reached through a subclass (``Dog.name``), are every
    document's.

    Raises:
        ValueError: An action writes a field that a subclass of ``cls`` declares.
    """
    for action in actions:
        if isinstance(action, RawPipeline) or (path := action.path) is None:
            continue
        owner = path._model
        if owner is cls or owner is None or not path._stored or not issubclass(owner, cls):
            continue
        top = path._stored[0]
        # Where a condition on the field is scoped to the entities of the class that declares it
        # (ADR 0061): classes without entities store no type attribute, and their repositories
        # write the same documents.
        if _subclass_scope(cls, owner, top) is not None:
            field = schema_of(owner).by_stored[typing.cast("str", top)]
            name = declaring_class(owner, field.name).__name__
            raise ValueError(
                f"{method}() of {cls.__name__}: {path!r} is a field that {name} declares, and the update would write "
                f"it on every {cls.__name__} it finds, whose other classes may store a field of that name of their "
                f"own: update through client.model({name}), whose updates write {name}'s documents only"
            )


def _refuse_stored(kind: _Kind, cls: type, what: str) -> None:
    """Refuses a write that cannot compute stored properties: it does not hold the document.

    The documents it may change are those of ``cls`` and of its subclasses (a polymorphic model's
    collection holds both), so theirs count too.
    """
    for klass in (cls, *subclasses(cls)):
        schema = kind.schema if klass is cls else schema_of(klass)
        if not schema.computed:
            continue
        whose = "its stored properties" if klass is cls else f"the stored properties of {klass.__name__}"
        raise ValueError(
            f"{what} of {cls.__name__}: {whose} ({_names(schema.computed)}) are computed from the document on every "
            "write, and this write does not hold it; update an instance (update(instance, ...)), or change it and "
            "save() it"
        )


#: The update operators whose result bsonic computes for the stored properties.
_SIMULATED: Final = frozenset({"$set", "$unset"})


def _names(specs: Sequence[FieldSpec]) -> str:
    return ", ".join(spec.name for spec in specs)


def _apply(document: dict[str, Any], key: str, value: Any, operator: str) -> bool:
    """Applies ``$set`` or ``$unset`` of ``key`` to a decoded document; ``False`` for a path it cannot follow."""
    *parents, last = key.split(".")
    target: Any = document
    for segment in parents:
        target = target.get(segment) if isinstance(target, dict) else None
        if not isinstance(target, dict):
            return False
    if not isinstance(target, dict) or last.startswith("$"):  # a document's key, digits too: never an element
        return False
    if operator == "$unset":
        target.pop(last, None)
    else:
        target[last] = value
    return True


def _check_rules(write: _Prepared) -> None:
    """Runs the model's rules across fields on the instance as an update of it would leave it, before it is sent.

    When every action of the update sets or removes a field (``$set``, ``$unset``: whole fields
    or paths into embedded documents and dicts), the instance's document with those values applied
    is read as an instance of its class, and the model validators (``@bsonic.validator``, and
    pydantic's model validators) run on it, as they run on an instance before ``save()``: a rule
    that refuses raises the ``ValidationError`` that ``save()`` would raise for it, and nothing is
    sent. The rules see the instance's view of the document, as before ``save()``. An upsert with
    ``set_on_insert()`` values may insert the document instead: the rules check it as the insert
    would store it too. Of any other update (an increment, an element appended, a pipeline, an
    array element by position or filter) only the server knows the result: its rules cannot run.

    Raises:
        ValidationError: A rule refused the instance as the update would leave it.
    """
    update = write.update
    if isinstance(update, list) or any(
        operator not in _SIMULATED and operator != "$setOnInsert" for operator in update
    ):
        return
    kind = write.info
    stamps = {spec.stored for spec in (kind.updated_at, kind.version) if spec is not None}
    changes = [
        (operator, key, value)
        for operator in _SIMULATED
        for key, value in update.get(operator, {}).items()
        if key.partition(".")[0] not in stamps
    ]
    outcomes = [changes]
    inserts = update.get("$setOnInsert") if write.upsert else None
    if inserts:  # an insert stores them too (an update of a document that exists ignores them)
        outcomes.append([*changes, *(("$set", key, value) for key, value in inserts.items())])
    for outcome in outcomes:
        _check_outcome(write, outcome)


def _check_outcome(write: _Prepared, changes: Sequence[tuple[str, str, Any]]) -> None:
    """Runs the rules on the instance's document with ``changes`` (``$set``/``$unset``, key, value) applied.

    Nothing runs when a change has a path that the document cannot follow (an array element).
    """
    instance = write.instance
    schema = write.info.schema
    partial = bool(_read_as(instance) & _PARTIAL)  # the fields it lacks are not in the document
    document = _encode(schema, instance, lenient=partial, stored=_stored_bytes(instance)).decode()
    for operator, key, value in changes:
        if not _apply(document, key, value, operator):
            return
    bind = (("_bsonic_read", _PARTIAL),) if partial else None
    try:
        result = _core.decode_model(schema.plan, _core.encode(document), keep_raw=False, partial=partial, bind=bind)
    except DocumentDecodeError as error:
        # A model whose reads validate (a pydantic model with model validators) ran its rules here.
        raise_invalid(write.cls, error.errors)
    checks = schema.validators
    if schema.pydantic is not None and not schema.pydantic.exact:
        from bsonic._pydantic import _Revalidate  # pydantic models only: pydantic is installed

        # Pydantic validated the document as it read it: what revalidating the instance does.
        checks = tuple(check for check in checks if not isinstance(check, _Revalidate))
    _run_validators(result, schema, checks)


def _applied_unread(error: DocumentDecodeError, method: str) -> DocumentDecodeError:
    """The error of the document an applied update returned, which does not fit the model: it says that it was applied.

    The update ran no rules across fields (only the server knew its result), so the document now
    breaks one, or the model changed since the document was written. Sending it again would apply
    it again; reads of the document fail the same way until it is fixed.
    """
    model = error.model if isinstance(error.model, type) else None
    name = model.__name__ if model is not None else "the model"
    message = (
        f"{name}: {method} was applied (do not retry it), and the document it returned does not fit the model, "
        "so reads of it fail too until it is fixed: write it so that it fits (save(), an update by id), or read it "
        f"with an @bsonic.upgrade; {error.message}"
    )
    return DocumentDecodeError(message, model=error.model, id=error.id, errors=error.errors)


class _Reading:
    """A stand-in of an instance that records the fields a stored property reads (:func:`_reads`)."""

    __slots__ = ("_bsonic_fields", "_bsonic_instance", "_bsonic_read_names")

    def __init__(self, instance: Any, fields: Mapping[str, Any]) -> None:
        self._bsonic_instance = instance
        self._bsonic_fields = fields
        self._bsonic_read_names: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        instance = self._bsonic_instance
        if name in self._bsonic_fields:
            self._bsonic_read_names.add(name)
            return getattr(instance, name)
        found = inspect.getattr_static(type(instance), name, None)
        if isinstance(found, property) and found.fget is not None:
            return found.fget(self)  # another property, or a stored one: what it reads
        if isinstance(found, types.FunctionType):
            return types.MethodType(found, self)
        return getattr(instance, name)


def _reads(instance: Any, schema: Schema) -> set[str] | None:
    """The fields that the stored properties read on ``instance``; ``None`` when that cannot be told.

    A property is run on a stand-in that records the fields asked of it (through the model's
    other properties and methods too): with the same values, a property that depends on its
    fields only reads the same fields, so an update that changes none of them leaves its value
    as it is. A property that needs the instance itself (``isinstance()``, pydantic's methods)
    fails on the stand-in: every field counts as read then.
    """
    reading = _Reading(instance, schema.fields)
    for spec in schema.computed:
        method = getattr(inspect.getattr_static(type(instance), spec.name, None), "fget", None)
        if method is None:
            return None
        try:
            method(reading)
        except FieldNotLoadedError:
            # A partial instance lacks a field it reads: its value, and what else it reads, are unknown.
            stored_values(schema, instance)  # raises the error that names the property
            return None
        except Exception:  # noqa: BLE001 - any failure of the stand-in: every field counts
            return None
    return reading._bsonic_read_names


def _encode(
    schema: Schema, instance: Any, *, lenient: bool = False, stored: bytes | None = None, strict: bool = True
) -> RawDocument:
    """The instance's document as a write would store it, with its stored properties computed (no stamps).

    ``lenient``: a stored property that reads a field a partial instance lacks is left out.
    ``stored``: the document the instance was read from. Keys that MongoDB reads as operators or
    paths (``"a.b"``, ``"$x"``, ``""``) are refused in what a write sends, but another writer may
    have stored them: those the stored document holds are let through, so that the fields of such
    a document can still be changed. ``strict=False`` lets every key through, for the encoding of
    a stored document that writes compare with.
    """
    values = stored_values(schema, instance, lenient=lenient) if schema.computed else None
    return _encode_values(schema, instance, values, stored, strict)


def _encode_values(
    schema: Schema,
    instance: Any,
    values: dict[str, Any] | None,
    stored: bytes | None,
    strict: bool = True,
    *,
    checked: bool = False,
) -> RawDocument:
    """:func:`_encode` with the values to write in place of some fields' (the stored properties, the stamps).

    ``checked``: the document is stored whole, so its unions told apart by a function are checked.
    """
    if not strict:
        return _core.encode_model(schema.plan, instance, values, False, checked)
    try:
        return _core.encode_model(schema.plan, instance, values, True, checked)
    except InvalidDocumentError:
        if stored is None:
            raise
        document = _core.encode_model(schema.plan, instance, values, False, checked)
        if _odd_keys(document.decode()) - _odd_keys(_core.decode(stored)):
            raise  # a key that the stored document does not hold: a write may not add it
        return document


def _validated(schema: Schema) -> bool:
    """Whether pydantic validates the documents of ``schema``, or documents they embed, on reads."""
    seen: set[type] = set()

    def walk(found: Schema) -> bool:
        if found.pydantic is not None and not found.pydantic.exact:
            return True
        for spec in (*found.fields.values(), *found.computed):
            for cls in spec.type.documents:
                if cls not in seen:
                    seen.add(cls)
                    if walk(schema_of(cls)):
                        return True
        return False

    return walk(schema)


def _chooses(schema: Schema) -> bool:
    """Whether the documents of ``schema`` hold a union told apart by a function, at any depth."""
    seen: set[type] = set()

    def kind_chooses(kind: Any) -> bool:
        if isinstance(kind, tuple | list):
            if len(kind) > 4 and kind[0] == "tagged":
                return True
            return any(kind_chooses(item) for item in kind)
        return False

    def walk(found: Schema) -> bool:
        for spec in (*found.fields.values(), *found.computed):
            if kind_chooses(spec.type.kind):
                return True
            for cls in spec.type.documents:
                if cls not in seen:
                    seen.add(cls)
                    if walk(schema_of(cls)):
                        return True
        return False

    return walk(schema)


def _check_chosen_inserts(
    cls: type,
    schema: Schema,
    touched: set[str],
    acted: set[str],
    known: Mapping[str, Any],
    pinned: Mapping[str, Any],
    update: Mapping[str, Any],
) -> None:
    """Refuses an upsert whose insert would store a union and the field that chooses its member in disagreement.

    The update's actions and the filter's equalities (``touched``; ``acted``: the actions') give
    both or neither (the instance's values or the defaults then give both, checked here): one alone
    would be inserted beside the other's value as the instance or the default has it, which nothing
    checks against it. The exception is ``set_on_insert()`` of the field that chooses alone (from
    ``update``), whose value the union's, as the instance or its default has it, is checked against
    here. ``set()`` of that field alone is refused: its guard joins the filter, so a document that
    the filter matches and whose member the value does not choose would be skipped and another
    inserted. Where the filter gives either, ``pinned`` has its value
    (:func:`~bsonic.expressions.pinned_values`); ``compile_update()`` checked one that an action sets
    against the other's there.

    Raises:
        ValueError: One is given alone, the values inserted disagree, or the filter gives one in a
            form that bsonic cannot check (a raw filter's, or a union's stored form).
    """
    name = cls.__name__
    for spec in schema.fields.values():
        chosen = spec.chosen
        if chosen is None:
            continue
        sibling = chosen.sibling
        union_set, sibling_set = spec.stored in touched, sibling.stored in touched
        if sibling_set and not union_set and spec.name in known:
            value = known[spec.name]
            chooser = _set_on_insert(update, sibling.stored)
            if chooser is not MISSING and (value is None or chosen.member(chooser) is type(value)):
                continue  # None, which any value of the field takes, or the member the value set chooses
        if union_set != sibling_set:
            given, other = (spec.name, sibling.name) if union_set else (sibling.name, spec.name)
            raise ValueError(
                f"upsert of {name}: {sibling.name} chooses the member of {spec.name}, and the new document would "
                f"hold the {given} that the actions or the filter's equalities give beside {other} as the instance "
                f"or its default has it: give {other} an action too (set_on_insert() for the new document alone)"
            )
        if not union_set:
            if spec.name not in known or sibling.name not in known:
                continue
            value, chooser = known[spec.name], known[sibling.name]
            member = chosen.member(chooser)
            if value is not None and member is not type(value):
                raise ValueError(
                    f"upsert of {name}: the new document would hold {with_article(type(value).__name__)} as "
                    f"{spec.name}, and {with_article(sibling.name)} that chooses "
                    f"{member.__name__ if member is not None else 'no member'}"
                )
            continue
        if spec.stored not in acted and spec.stored not in pinned:
            raise ValueError(
                f"upsert of {name}: {sibling.name} chooses the member of {spec.name}, and bsonic cannot tell which "
                f"member of {name}.{spec.name} the filter's equality gives its insert (its stored form does not "
                f"say): give {spec.name} an action too (set_on_insert() for the new document alone)"
            )
        if sibling.stored not in acted and sibling.stored not in pinned:  # a raw filter's equality
            raise ValueError(
                f"upsert of {name}: {sibling.name} chooses the member of {spec.name}, and bsonic cannot tell the "
                f"value of {name}.{sibling.name} that the filter gives its insert: put {name}.{sibling.name} == ... "
                f"in the filter, or give {sibling.name} an action too (set_on_insert() for the new document alone)"
            )
        if spec.stored in acted or sibling.stored in acted:
            continue  # one set by an action: checked against the other by compile_update()
        value, chooser = pinned[spec.stored], pinned[sibling.stored]
        member = chosen.member(chooser)
        if value is not None and member is not type(value):
            raise ValueError(
                f"upsert of {name}: the filter's equality gives {name}.{spec.name} "
                f"{with_article(type(value).__name__)}, and "
                f"{name}.{sibling.name} {described(chooser)} that chooses "
                f"{member.__name__ if member is not None else 'no member'}: put {name}.{sibling.name} == "
                f"{' or '.join(repr(value) for value in chosen.values_of(type(value)))} in the filter"
            )


#: The update operators whose upsert stores nothing in a new document, by the methods that send them.
_REMOVING: Final = {"$pull": "pull() or discard()", "$pullAll": "pull()", "$pop": "pop_first() or pop_last()"}


def _check_inserted(
    cls: type, schema: Schema, update: Mapping[str, Any], given: frozenset[str], keyed: Mapping[str, frozenset[str]]
) -> None:
    """Refuses an upsert whose insert would store, from what its actions give a new document, what the model refuses.

    In a new document, ``$inc`` stores the amount (``increment(1)`` of a field with ``ge=3``
    would insert 1), ``$push`` and ``$addToSet`` store the elements they add (which
    ``min_length=`` counts), actions on keys of a dict store a dict of those keys (which
    ``min_length=`` and ``max_length=`` count), and ``$pull``, ``$pullAll`` and ``$pop`` store
    nothing (a required field that only they name would be missing, and every read of the
    document would fail). A field that the filter's equalities give is left alone: the actions
    apply to its value. An equality of a key of a dict (``keyed``: ``labels.de``) gives that key,
    which the insert's dict holds beside those of the actions.

    Raises:
        ValueError: The field refuses what the insert would store, or would have no value.
    """
    created = {
        key.partition(".")[0] for operator, fields in update.items() if operator not in _REMOVING for key in fields
    }
    _check_inserted_keys(cls, schema, update, given, keyed)
    for operator, fields in update.items():
        for key, value in fields.items():
            spec = schema.by_stored.get(key)
            if spec is None or key in given:
                continue
            if operator == "$inc":
                amount = value.decode() if isinstance(value, _core.EncodedValue) else value
                base = _unwrap(spec.type)
                if base is not None and base.form == "timedelta" and isinstance(amount, int):
                    amount = _dt.timedelta(milliseconds=amount)  # (stored as milliseconds)
                try:
                    spec.check(amount)
                except Invalid as error:
                    problem = "; ".join(message for _, message in error.problems)
                except ValueError as error:
                    problem = str(error)
                else:
                    continue
                raise ValueError(
                    f"upsert of {cls.__name__}: an insert would store {spec.name} as the amount of its increment: "
                    f"{problem}; create the document first (get_or_create()), or give {spec.name} in the filter "
                    f"({cls.__name__}.{spec.name} == ...)"
                )
            if operator in ("$push", "$addToSet"):
                least = spec.info.min_length
                if not least or not isinstance(value, Mapping) or "$each" not in value:
                    continue
                added = value["$each"]
                # $addToSet stores each distinct value once (BSON equality: field order counts).
                count = len({_core.encode({"": item}) for item in added}) if operator == "$addToSet" else len(added)
                kept = value.get("$slice")
                if isinstance(kept, int):
                    count = min(count, abs(kept))
                if count < least:
                    raise ValueError(
                        f"upsert of {cls.__name__}: an insert would store {count} element"
                        f"{'' if count == 1 else 's'} of {spec.name}, which takes at least min_length={least}; "
                        "create the document first (get_or_create()), or set() the whole list"
                    )
            elif operator in _REMOVING and key not in created and spec.missing == ("required",):
                raise ValueError(
                    f"upsert of {cls.__name__}: {_REMOVING[operator]} of {spec.name} leaves a new document without "
                    f"it, and it is required: create the document first (get_or_create()), or give {spec.name} in "
                    f"the filter ({cls.__name__}.{spec.name} == ...)"
                )


def _refuse_counted_upsert(
    cls: type, method: str, guards: Sequence[tuple[Condition, FieldError]], filters: Sequence[Mapping[str, Any]]
) -> None:
    """Refuses an upsert whose actions are checked in its filter by ``$expr``, which MongoDB refuses there.

    The room of a dict with ``max_length=`` for a key (``labels['de'].set(1)``) is counted by
    ``$expr``, and MongoDB answers an upsert whose filter holds one with an error ("$expr is not
    allowed in the query predicate for an upsert"), whether it inserts or not.

    Raises:
        ValueError: A guard of the update holds ``$expr``.
    """
    for (_, error), compiled in zip(guards, filters, strict=True):
        if _holds_expr(compiled):
            raise ValueError(
                f"{method}(upsert=True) of {cls.__name__}: {mask_keys(error.path)}: {error.message}, which the update "
                "checks in its filter with $expr, and MongoDB takes no $expr in the filter of an upsert: create the "
                "document first (get_or_create() or create()) and update it without upsert=True"
            )


def _holds_expr(value: Any) -> bool:
    """Whether a compiled filter holds ``$expr`` at any level."""
    if isinstance(value, Mapping):
        return any(key == "$expr" or _holds_expr(inner) for key, inner in value.items())
    if isinstance(value, list):
        return any(_holds_expr(item) for item in value)
    return False


def _check_inserted_keys(
    cls: type, schema: Schema, update: Mapping[str, Any], given: frozenset[str], keyed: Mapping[str, frozenset[str]]
) -> None:
    """Refuses an upsert whose insert would store a dict of fewer or more keys than it takes, from actions on its keys.

    An action on a key (``labels['de'].set(1)``) of a dict that a new document lacks creates the
    dict with that key: the insert holds the keys that the actions other than ``$unset``,
    ``$rename``, ``$pull``, ``$pullAll`` and ``$pop`` name, and those that the filter's equalities
    give (``keyed``: ``labels.de == 1``), or the latter alone where no action names the dict.

    Raises:
        ValueError: The dict's ``min_length=`` or ``max_length=`` refuses that many keys.
    """

    def bounded(top: str) -> Any:
        spec = schema.by_stored.get(top)
        if spec is None or (spec.info.min_length is None and spec.info.max_length is None):
            return None
        base = _unwrap(spec.type)
        return spec if base is not None and base.form == "dict" else None

    keys: dict[str, set[str]] = {}
    for operator, fields in update.items():
        if operator in _REMOVING or operator in ("$unset", "$rename"):
            continue
        for key in fields:
            top, dot, rest = key.partition(".")
            if dot and (top not in given or top in keyed) and bounded(top) is not None:
                keys.setdefault(top, set(keyed.get(top, ()))).add(rest.partition(".")[0])
    # A dict the filter's keys alone give (the actions name none of its keys, nor set it whole).
    whole = {key for operator, fields in update.items() if operator not in _REMOVING for key in fields}
    for top, given_keys in keyed.items():
        if top not in keys and top not in whole and bounded(top) is not None:
            keys[top] = set(given_keys)
    for top, made in keys.items():
        spec = bounded(top)
        least, most = spec.info.min_length, spec.info.max_length
        count = len(made)
        if least is not None and count < least:
            bound = f"at least min_length={least}"
        elif most is not None and count > most:
            bound = f"at most max_length={most}"
        else:
            continue
        raise ValueError(
            f"upsert of {cls.__name__}: an insert would store {count} key{'' if count == 1 else 's'} of {spec.name}, "
            f"which takes {bound}; create the document first (get_or_create()), or set() the whole dict"
        )


def _set_on_insert(update: Mapping[str, Any], key: str) -> Any:
    """The value that a ``$setOnInsert`` of ``update`` gives the top-level field ``key``, or ``MISSING``."""
    fields = update.get("$setOnInsert")
    if fields is None or key not in fields:
        return MISSING
    value = fields[key]
    return value.decode() if isinstance(value, _core.EncodedValue) else value


def _stored_bytes(instance: Any) -> bytes | None:
    """The document an instance was read from (what its odd keys are let through against), or ``None``."""
    raw = _get(instance, "_bsonic_raw")
    return raw if isinstance(raw, bytes) else None


def _odd_keys(value: Any) -> set[tuple[tuple[str, ...], str]]:
    """The keys of ``value``, a decoded document, that MongoDB reads as operators or paths, with where they are.

    A place is the keys leading to the dict that holds the key (array positions leave no trace).
    """
    found: set[tuple[tuple[str, ...], str]] = set()
    stack: list[tuple[tuple[str, ...], Any]] = [((), value)]
    while stack:
        path, item = stack.pop()
        if isinstance(item, Mapping):
            for key, inner in item.items():
                if not key or key.startswith("$") or "." in key:
                    found.add((path, key))
                stack.append(((*path, key), inner))
        elif isinstance(item, list):
            stack.extend((path, inner) for inner in item)
    return found


def _changed_fields(document: RawDocument, as_read: bytes, kind: _Kind) -> list[str]:
    """The top-level fields (by attribute name; a key that is no field by itself) that differ in ``document``."""
    changes, removals = _core.diff_documents(document, as_read)
    by_stored = kind.schema.by_stored
    names: dict[str, None] = {}  # (each once, in order: any number of them, where the keys are data)
    for changed in (changes, removals):
        if changed is None:
            continue
        for key in changed.decode():
            top = key.partition(".")[0]
            spec = by_stored.get(top)
            names[spec.name if spec is not None else top] = None
    return list(names)


def _was_read(instance: Any) -> bool:
    """Whether a repository read or wrote the instance (``read_only()`` ones too, which keep no bytes)."""
    raw = _get(instance, "_bsonic_raw")
    return (raw is not MISSING and raw is not None) or bool(_read_as(instance) & _READ_ONLY)


#: Why the writes that MongoDB refuses on a time series collection are refused.
_TIMESERIES_REPLACE: Final = (
    "and MongoDB replaces no document of one (72): create() new documents, and delete() the ones they replace"
)
_TIMESERIES_UPDATE: Final = (
    "and MongoDB updates no single document of one, only the meta field of many (update_many(), 72): delete the "
    "document and create it again to change it"
)
_TIMESERIES_FIND_AND_MODIFY: Final = (
    "and MongoDB refuses findAndModify on one (7.0: 166; 8.0 and later as a retryable write): find() the "
    "document, then create() or delete(returning=False) it"
)


def _filter_fields(query: Mapping[str, Any]) -> list[str]:
    """The fields that a filter reads (``"$expr"`` for an expression), through ``$and``, ``$or`` and ``$nor``."""
    found: list[str] = []
    for key, value in query.items():
        if key in ("$and", "$or", "$nor") and isinstance(value, list):
            for part in value:
                if isinstance(part, Mapping):
                    found.extend(_filter_fields(part))
        elif key == "$comment":
            continue
        else:
            found.append(key)
    return found


def _nested_documents(query: Mapping[str, Any]) -> str | None:
    """The first field of a filter compared with a value that holds a document inside an array, if any.

    ``is_in()`` or ``not_in()`` of documents, an equality with a list of documents or a document
    that holds one: MongoDB 7.0-9.0 refuse such a filter in an update of a time series collection
    (72), as if it read another field than the meta field (a ``$all`` of ``$elemMatch`` conditions
    aside).
    """
    for key, value in query.items():
        if key in ("$and", "$or", "$nor") and isinstance(value, list):
            for part in value:
                if isinstance(part, Mapping):
                    found = _nested_documents(part)
                    if found is not None:
                        return found
        elif key != "$comment" and _nests_documents(value):
            return key
    return None


def _nests_documents(value: Any) -> bool:
    if type(value) is _core.EncodedValue:
        value = value.decode()
    if isinstance(value, Mapping):
        for key, part in value.items():
            if key == "$all" and isinstance(part, list) and part and all(_element_match(e) is not None for e in part):
                if any(_nests_documents(_element_match(element)) for element in part):
                    return True
            elif _nests_documents(part):
                return True
        return False
    if isinstance(value, (list, tuple)):
        for element in value:
            if type(element) is _core.EncodedValue:
                element = element.decode()
            if isinstance(element, Mapping) or _nests_documents(element):
                return True
    return False


def _element_match(element: Any) -> Any:
    """The condition of ``{"$elemMatch": condition}`` (an element of a ``$all``), else ``None``."""
    if isinstance(element, Mapping) and len(element) == 1 and "$elemMatch" in element:
        return element["$elemMatch"]
    return None


def _under(path: str, field: str | None) -> bool:
    """Whether ``path`` is ``field`` or inside it."""
    return field is not None and (path == field or path.startswith(f"{field}."))


def _refuse_read_only(instance: Any, method: str) -> None:
    """Refuses ``save()`` and ``update()`` of an instance read with ``read_only()``: nothing to compare with."""
    if _read_as(instance) & _READ_ONLY:
        name = type(instance).__name__
        raise ValueError(
            f"{name}.{method}(): this instance was read with read_only(), which keeps no copy of the document to "
            f"tell what changed: read it without read_only() to {method}() it, or write by id "
            f"(client.model({name}).update(instance.{_schema(instance).id.name}, ...))"  # pyrefly: ignore[missing-attribute]
        )


def _partial_refused(instance: Any, method: str) -> ValueError:
    """The refusal of ``put()`` and ``create()`` of a partial instance: they would store it without the fields not read.

    The writes test ``_read_as(instance) & _PARTIAL`` themselves: it is on the path of every write
    of a whole document, batches' too.
    """
    return ValueError(
        f"{type(instance).__name__}.{method}(): this instance holds only the fields only() or exclude() read, and "
        f"{method}() writes the document whole, without the others: save() writes its changes, or refresh() it "
        "first"
    )


def _refuse_unsaved(instance: Any, kind: _Kind, raw: bytes, repository: Repository[Any]) -> None:
    """Refuses an update of an instance whose fields changed since it was read: its refresh would lose them."""
    # A key read under an old name is no change.
    _, as_read, _, _ = repository._baseline(instance, kind, raw, compared=False)
    names = _changed_fields(_encode(kind.schema, instance, lenient=True, stored=raw), as_read, kind)
    if not names:
        return
    cls = type(instance)
    raise ValueError(
        f"update() of {with_article(cls.__name__)} with unsaved changes ({', '.join(names)}): its result replaces the "
        "instance's values, so save() them first, or refresh() the instance"
    )


def _refuse_expr(document: Mapping[str, Any]) -> None:
    """Refuses ``$expr`` in an upsert's filter, which MongoDB refuses (a comparison of fields or expressions)."""
    for key, value in document.items():
        if key == "$expr":
            raise TypeError(
                "an upsert's filter cannot compare fields or expressions ($expr, which MongoDB refuses in the query of "
                "an upsert): upsert by equalities, or find the document first"
            )
        if key in ("$and", "$or", "$nor") and isinstance(value, list):
            for part in value:
                if isinstance(part, Mapping):
                    _refuse_expr(part)


def _equalities(document: dict[str, Any], kind: _Kind) -> tuple[frozenset[str], dict[str, str], frozenset[str]]:
    """What an upsert's insert takes from a filter's equalities (``$eq``), which MongoDB copies into it.

    Returns:
        The top-level fields it takes whole, those it would make of part of their value, with
        the key that would: a path into an embedded document (``address.city``), or one element
        of an array field (``tags.contains("x")`` is ``{"tags": {"$eq": "x"}}``), and the fields
        that leave ``None`` out (``store_none=False``) that it would take as nulls. A key of a
        dict field makes a dict of one key, which is whole.
    """
    _refuse_expr(document)
    whole: set[str] = set()
    partial: dict[str, str] = {}
    nulls: set[str] = set()
    for key, value in document.items():
        if key == "$and" and isinstance(value, list):
            for part in value:
                if isinstance(part, dict):
                    found, parts, empty = _equalities(part, kind)
                    whole |= found
                    partial.update(parts)
                    nulls |= empty
        elif not key.startswith("$") and isinstance(value, dict) and "$eq" in value:
            top, dot, rest = key.partition(".")
            spec = kind.schema.by_stored.get(top)
            base = _unwrap(spec.type) if spec is not None else None
            if not dot and value["$eq"] is None and spec is not None and spec.omit_none:
                nulls.add(top)
            if dot:
                if base is not None and base.form == "dict" and "." not in rest:
                    whole.add(top)
                else:
                    partial.setdefault(top, key)
            elif base is not None and "array" in base.bson and bytes(_core.encode({"v": value["$eq"]}))[4] != 4:
                partial.setdefault(top, key)  # an element: MongoDB would store it as the whole array
            else:
                whole.add(top)
    return frozenset(whole), partial, frozenset(nulls)


def _dict_keys(documents: Iterable[Mapping[str, Any]], kind: _Kind) -> dict[str, frozenset[str]]:
    """The keys of dict fields that filters' equalities give an upsert's insert (``labels.de``), by field.

    A dict that an equality gives whole (``labels == {...}``) is not among them.
    """
    found: dict[str, set[str]] = {}
    whole: set[str] = set()
    pending = list(documents)
    while pending:
        document = pending.pop()
        for key, value in document.items():
            if key == "$and" and isinstance(value, list):
                pending.extend(part for part in value if isinstance(part, Mapping))
            elif not key.startswith("$") and isinstance(value, Mapping) and "$eq" in value:
                top, dot, rest = key.partition(".")
                spec = kind.schema.by_stored.get(top)
                base = _unwrap(spec.type) if spec is not None else None
                if base is None or base.form != "dict":
                    continue
                if not dot:
                    whole.add(top)
                elif "." not in rest:
                    found.setdefault(top, set()).add(rest)
    return {top: frozenset(keys) for top, keys in found.items() if top not in whole}


def _equal_values(document: Mapping[str, Any], *, only: bool = True) -> dict[str, Any] | None:
    """The values of a filter's equalities (``$eq``, at its top level or in a top-level ``$and``), by path.

    With ``only``, ``None`` when the filter has anything else (but the ``$type`` that equalities
    on an optional unique field have), or two equalities on one path.
    """
    found: dict[str, Any] = {}
    for key, value in document.items():
        if key == "$and" and isinstance(value, list):
            for part in value:
                inner = _equal_values(part, only=only) if isinstance(part, Mapping) else None
                if inner is None or (only and inner.keys() & found.keys()):
                    if only:
                        return None
                    continue
                found.update(inner)
        elif not key.startswith("$") and isinstance(value, Mapping) and "$eq" in value:
            # The $type of an optional unique field joins its equalities (Path.__eq__).
            if only and (not value.keys() <= {"$eq", "$type"} or key in found):
                return None
            found[key] = value["$eq"]
        elif only:
            return None
    return found


def _met(guard: Mapping[str, Any], values: Mapping[str, Any]) -> bool:
    """Whether a filter's equality on a field with a value (``values``) holds a guard.

    Such a guard is that the field exists (``{key: {"$exists": true}}``), or that it exists or
    something else holds (``{"$or": [{key: {"$exists": true}}, ...]}``: that it is not held
    under an old name).
    """
    if len(guard) != 1:
        return False
    ((key, condition),) = guard.items()
    if key == "$or" and isinstance(condition, list) and condition and isinstance(condition[0], Mapping):
        return _met(condition[0], values)
    return condition == {"$exists": True} and values.get(key) is not None


def _held(types: Any, value: Any) -> bool:
    """Whether a unique index holds a document whose key field equals ``value``.

    ``types`` is what the index's partial filter asks of the field (:attr:`DeclaredIndex.types`):
    nothing (``None``: it holds every document), a first element (``NON_EMPTY``), or a value of
    these BSON types (``$type``, which an array meets with an element of one of them, or with
    ``"array"`` itself).
    """
    if types is None:
        return True
    if isinstance(value, _core.EncodedValue):
        value = value.decode()
    if not isinstance(value, list):
        return value is not None
    if types == NON_EMPTY:
        return bool(value)
    return "array" in ([types] if isinstance(types, str) else types) or any(item is not None for item in value)


def _sort(sort: SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None, model: type) -> dict[str, int] | None:
    if sort is None:
        return None
    if isinstance(sort, (SortKey, Path)):
        return compile_sort((sort,), model)
    return compile_sort(sort, model)
