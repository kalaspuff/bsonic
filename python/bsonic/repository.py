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

import contextlib
import copy as _copy
import inspect
import secrets
import types
import typing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, overload, override

from bsonic import _core
from bsonic._schema import mask_keys, schema_of
from bsonic.attributes import MISSING
from bsonic.errors import (
    BsonicError,
    ConditionalCheckFailedError,
    DocumentAlreadyExistsError,
    DocumentDecodeError,
    DocumentNotFoundError,
    DuplicateKeyError,
    FieldError,
    VersionConflictError,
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
    _unwrap,
    compile_filter,
    compile_sort,
    compile_update,
    raw_filter,
)
from bsonic.models import Model, _get, _run_validators, _schema
from bsonic.query import DecodeErrorPolicy, Query

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from bsonic._core import RawBatch, RawDocument
    from bsonic._schema import FieldSpec, Schema
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.concerns import ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
    from bsonic.results import UpdateResult

__all__ = ["Repository"]

#: Ids per ``$in`` of :meth:`Repository.batch_get`.
_BATCH_GET_CHUNK: Final = 1000

_UNCHECKED: Final[Any] = object()


def _now() -> datetime:
    """The client's time, truncated to the millisecond (what BSON stores, so reads return it)."""
    now = datetime.now(UTC)
    return now.replace(microsecond=now.microsecond - now.microsecond % 1000)


def _token() -> str:
    """A new version token: random, so a document deleted and created again never repeats one."""
    return secrets.token_hex(8)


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
            if generic and isinstance(arguments[0], type):
                return arguments[0]
    return None


def _subclasses(cls: type) -> list[type]:
    found: list[type] = []
    pending = list(type.__subclasses__(cls))
    while pending:
        klass = pending.pop()
        if klass not in found:
            found.append(klass)
            pending.extend(type.__subclasses__(klass))
    return found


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


class Repository[M: Model]:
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

    Args:
        client: The client.
        model: The model class (optional in subclasses of ``Repository[Model]``).

    Attributes:
        client: The client.
        model_class: The model class.
        collection: The collection of its documents (``client.collection()`` naming applies).
    """

    #: The model of a subclass, as an alternative to ``Repository[Model]``.
    model: ClassVar[type[Any] | None] = None

    client: Client
    model_class: type[M]
    collection: Collection

    def __init__(self, client: Client, model: type[M] | None = None) -> None:
        resolved = model if model is not None else _model_of_class(type(self))
        if resolved is None:
            raise TypeError(
                f"{type(self).__name__} does not know its model: pass it (Repository(client, User)) or subclass "
                "Repository[User]"
            )
        if not isinstance(resolved, type) or not issubclass(resolved, Model):
            raise TypeError(f"a repository is of a model class (bsonic.Model), got {resolved!r}")
        options = _options(resolved)
        if options.collection is None:
            raise TypeError(f"{resolved.__name__} is abstract and has no collection; use a model that declares one")
        from bsonic.client import Client

        if not isinstance(client, Client):
            raise TypeError(f"a repository takes a bsonic.Client, got {type(client).__name__}")
        schema = schema_of(resolved)
        self.client = client
        self.model_class = typing.cast("type[M]", resolved)
        self.collection = client._database_of(options.database, resolved.__name__).collection(
            client._physical_name(options.collection)
        )
        # Its operations name the model to middleware, spans and usage records (bsonic.telemetry).
        self.collection._model = resolved
        self._plan = schema.plan
        self._binding = (("_bsonic_repo", self),)
        self._id_path: Path[Any] = type.__getattribute__(resolved, "__bsonic_paths__")["id"]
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

    @override
    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.model_class.__name__} @ {self.collection.full_name}>"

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
        clone._binding = (("_bsonic_repo", clone),)
        clone.collection = self.collection.with_options(
            read_preference=read_preference, read_concern=read_concern, write_concern=write_concern
        )
        return clone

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
            )
            self._kinds[cls] = kind
        return kind

    def _own(self, instance: object, method: str) -> type:
        cls = type(instance)
        if not isinstance(instance, self.model_class):
            raise TypeError(
                f"{type(self).__name__}.{method}() of {self.model_class.__name__} got a {cls.__name__}: use "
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

    # ---- decoding ------------------------------------------------------------------------------

    def _load(self, data: bytes) -> M:
        """A document the repository read, as a bound instance (upgraded if it must be; ``after_load`` run)."""
        try:
            instance = _core.decode_model(self._plan, data, bind=self._binding)
        except DocumentDecodeError as error:
            instance = self._upgraded(data, error)
        if self._loads:
            _after_load(instance)
        return instance

    def _deleted(self, data: bytes) -> M:
        """A document a delete returned, as an unbound instance that is not loaded (upgraded if it must be)."""
        try:
            instance = _core.decode_model(self._plan, data, keep_raw=False)
        except DocumentDecodeError as error:
            instance = self._upgraded(data, error)
            object.__setattr__(instance, "_bsonic_raw", None)
            object.__setattr__(instance, "_bsonic_repo", None)
        if self._loads:
            _after_load(instance)
        return instance

    def _upgraded(self, data: bytes, error: DocumentDecodeError) -> Any:
        """The document upgraded by the ``@bsonic.upgrade`` methods of the class it was read as.

        The instance keeps the stored bytes, so that ``save()`` writes what the upgrade changed.

        Raises:
            DocumentDecodeError: ``error``, when there are no upgrades or they do not help.
        """
        cls = error.model if isinstance(error.model, type) else self.model_class
        upgrades = schema_of(cls).upgrades
        if not upgrades:
            raise error
        document = _core.decode(data)
        try:
            for step in upgrades:
                document = step(document)
            upgraded = _core.encode(document)
        except (ValueError, TypeError, KeyError) as problem:  # the upgrade cannot read the document either
            raise error from problem
        try:
            instance = _core.decode_model(self._plan, upgraded, bind=self._binding)
        except DocumentDecodeError:
            raise error from None
        object.__setattr__(instance, "_bsonic_raw", data)
        return instance

    def _load_batch(self, batch: RawBatch, policy: DecodeErrorPolicy) -> list[M]:
        """The documents of a batch as bound instances, those that do not fit handled by ``policy``."""
        if policy == "raise" and not self._upgrades:
            instances: list[M] = _core.decode_models(self._plan, batch, bind=self._binding)
        else:
            failures: list[tuple[int, BaseException]] = []
            instances = _core.decode_models(self._plan, batch, bind=self._binding, errors=failures)
            if failures:
                instances = self._recover(batch, instances, dict(failures), policy)
        if self._loads:
            for instance in instances:
                _after_load(instance)
        return instances

    def _recover(
        self, batch: RawBatch, decoded: list[M], failures: dict[int, BaseException], policy: DecodeErrorPolicy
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
                instances.append(self._upgraded(data, failure))
                continue
            except DocumentDecodeError:
                pass
            if policy == "raise":
                raise failure
            replacement = None if policy == "skip" else policy(failure)
            if replacement is None:
                self._skipped(failure)
            elif isinstance(replacement, self.model_class):
                instances.append(replacement)
            else:
                raise TypeError(
                    f"on_decode_error: the function returned a {type(replacement).__name__}; it returns a "
                    f"{self.model_class.__name__} or None"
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
            f"a {model} document of {self.collection.full_name} was skipped: {', '.join(paths) or 'it'} does not fit",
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
            return
        # A class with subclasses: the document may name another class, whose fields the
        # instance has no slots for, so it is decoded apart first.
        try:
            fresh = _core.decode_model(cls.__bsonic_plan__, data, bind=self._binding)
        except DocumentDecodeError as error:
            fresh = self._upgraded(data, error)
        if type(fresh) is not cls:
            raise DocumentDecodeError(
                f"the {cls.__name__} document is a {type(fresh).__name__} now; read it again", model=cls
            )
        _copy_slots(fresh, instance)

    # ---- reads -----------------------------------------------------------------------------------

    async def get(self, id: Any, /) -> M | None:
        """The document with this id, or ``None``.

        Example::

            user = await users.get(user_id)

        Raises:
            ValidationError: ``id`` is not of the id's type.
            DocumentDecodeError: The document does not fit the model.
        """
        data = await self.collection._find_one_raw(self._scoped(self._id_filter(id)))
        return None if data is None else self._load(data)

    async def get_or_raise(self, id: Any, /) -> M:
        """The document with this id.

        Raises:
            DocumentNotFoundError: No document of the model has the id (it is in ``.id``).
        """
        found = await self.get(id)
        if found is None:
            name = self.model_class.__name__
            raise DocumentNotFoundError(f"no {name} document has the id (it is in .id)", model=self.model_class, id=id)
        return found

    async def exists(self, id: Any, /) -> bool:
        """Whether a document of the model has this id (reads only its ``_id``)."""
        data = await self.collection._find_one_raw(self._scoped(self._id_filter(id)), projection={"_id": 1})
        return data is not None

    async def refresh(self, instance: M, /) -> M:
        """Reads the instance's document again, in place, from the primary (so it sees its own writes).

        It binds the instance to this repository.

        Raises:
            DocumentNotFoundError: The document is gone.
        """
        cls = self._own(instance, "refresh")
        id_value = _get(instance, "id")
        data = await self.collection._find_one_raw(self._id_filter(id_value), read_preference="primary")
        if data is None:
            raise DocumentNotFoundError(
                f"refresh(): the {cls.__name__} document does not exist (deleted, or never stored)",
                model=cls,
                id=id_value,
            )
        self._refill(instance, data)
        if self._loads:
            _after_load(instance)
        return instance

    async def batch_get(self, ids: Iterable[Any], /) -> list[M]:
        """The documents with these ids, in the order given; missing ones are left out.

        It sends ``{"_id": {"$in": [...]}}`` for every thousand ids.
        """
        keys = [self._id_path._encode(value) for value in ids]
        found: dict[Any, M] = {}
        unique = list(dict.fromkeys(keys))
        for start in range(0, len(unique), _BATCH_GET_CHUNK):
            chunk = unique[start : start + _BATCH_GET_CHUNK]
            query = self.find().filter(raw_filter({"_id": {"$in": chunk}}))
            async for instance in query:
                found[self._id_path._encode(_get(instance, "id"))] = instance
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

    async def estimated_count(self) -> int:
        """The number of documents in the collection, from its metadata (fast, not exact).

        On sharded clusters it counts orphaned documents, and after an unclean shutdown it can be
        off; ``find().count()`` is exact. It counts every document of the collection, those of
        other entities too.
        """
        reply = await self.collection.database.command({"count": self.collection.name})
        return int(reply.get("n", 0))

    # ---- writes of instances -------------------------------------------------------------------

    async def create(self, instance: M, /) -> M:
        """Inserts the instance as a new document; it never overwrites one.

        ``before_save`` hooks and model validators run first; the instance gets its automatic
        fields (``created_at``, ``updated_at``, ``version``) and is bound to this repository.

        Raises:
            DocumentAlreadyExistsError: A document has the instance's id (``put()`` replaces it).
            DuplicateKeyError: Another unique index has the instance's values.
            ValidationError: A model validator refused the instance, or a value cannot be stored.
        """
        cls = self._own(instance, "create")
        kind = self._kind(cls)
        await _run_hooks(instance, kind.schema, "before_save")
        if kind.schema.validators:
            _run_validators(instance, kind.schema)
        now = _now()
        stamps = _stamps(kind, now, created=now)
        document = _core.encode_model(kind.schema.plan, instance, stamps or None)
        try:
            await self.collection.insert_one(typing.cast("Mapping[str, Any]", document))
        except DuplicateKeyError as error:
            if error.index_name != "_id_":
                raise
            raise _already_exists(cls, _get(instance, "id"), error) from error
        self._written(instance, document, stamps)
        await _run_hooks(instance, kind.schema, "after_save")
        return instance

    async def put(self, instance: M, /) -> M:
        """Writes the instance whole: creates its document, or replaces the one with its id.

        A loaded instance writes back the keys its model does not declare, and keeps its
        ``created_at``. ``before_save`` and ``after_save`` hooks run.

        Raises:
            ValueError: A field declared ``immutable=True`` changed since the instance was read.
            DuplicateKeyError: Another unique index has the instance's values.
        """
        cls = self._own(instance, "put")
        kind = self._kind(cls)
        await _run_hooks(instance, kind.schema, "before_save")
        if kind.schema.validators:
            _run_validators(instance, kind.schema)
        raw = _get(instance, "_bsonic_raw")
        if kind.immutable and raw is not MISSING and raw is not None:
            _, as_read, _, _ = self._baseline(instance, kind, raw)
            _refuse_immutable(cls, kind, *_core.diff_documents(_core.encode_model(kind.schema.plan, instance), as_read))
        now = _now()
        created = MISSING
        if kind.created_at is not None:
            created = _get(instance, kind.created_at.name)
        stamps = _stamps(kind, now, created=now if created is MISSING or created is None else created)
        document = _core.encode_model(kind.schema.plan, instance, stamps or None)
        await self.collection.replace_one(
            self._id_filter(_get(instance, "id")), typing.cast("Mapping[str, Any]", document), upsert=True
        )
        self._written(instance, document, stamps)
        await _run_hooks(instance, kind.schema, "after_save")
        return instance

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
            ValueError: The id, or a field declared ``immutable=True``, changed.
        """
        cls = self._own(instance, "save")
        raw = _get(instance, "_bsonic_raw")
        if raw is MISSING or raw is None:
            if condition is not None:
                raise ValueError(
                    f"{cls.__name__}.save(): this instance was not read from MongoDB, so save() creates it, and "
                    "condition= is for documents that exist"
                )
            return await self.create(instance)
        kind = self._kind(cls)
        schema = kind.schema
        await _run_hooks(instance, schema, "before_save")
        if schema.validators:
            _run_validators(instance, schema)
        loaded, as_read, baseline, old_keys = self._baseline(instance, kind, raw)
        current = _core.encode_model(schema.plan, instance)
        changes, removals = _core.diff_documents(current, baseline)
        if changes is None and removals is None and not old_keys:
            return instance
        if kind.immutable:
            # Against the instance as read: a field moved from an old key, or upgraded, is no change.
            _refuse_immutable(cls, kind, *_core.diff_documents(current, as_read))
        stamps = _stamps(kind, _now(), created=None)
        if stamps:
            current = _core.encode_model(schema.plan, instance, stamps)
            changes, removals = _core.diff_documents(current, baseline)
        update: dict[str, Any] = {}
        if changes is not None:
            update["$set"] = changes
        if old_keys:
            update["$unset"] = {**(removals.decode() if removals is not None else {}), **dict.fromkeys(old_keys, "")}
        elif removals is not None:
            update["$unset"] = removals
        source = loaded if loaded is not None else instance
        id_value = _get(source, "id")
        expected = _version_of(source, kind)
        conditions = _compiled(condition, self.model_class)
        result = await self.collection.update_one(self._write_filter(id_value, kind, expected, conditions), update)
        if result.matched_count == 0:
            raise await self._refusal(cls, id_value, kind, expected, conditions, [], "save")
        self._written(instance, current, stamps)
        await _run_hooks(instance, schema, "after_save")
        return instance

    def _baseline(self, instance: Any, kind: _Kind, raw: bytes) -> tuple[Any, bytes, bytes, list[str]]:
        """The instance as read, its encoding, the encoding that writes compare with, and old keys.

        The document is decoded again and encoded, so that what decoding normalizes (a default for
        a missing key, an int64 that fits an int32) never looks like a change: changes of the
        instance are differences from that encoding. What a write sends differs from it where the
        document is not stored as the model reads it. A field read under one of its ``read_names``
        is missing from the encoding that writes compare with, so that it is written under its
        stored name (the last item lists the old keys to remove). A document that needed an upgrade
        is compared with its stored bytes, so that saving it writes what the upgrade changed.
        """
        plan = kind.schema.plan
        try:
            loaded = _core.decode_model(plan, raw, keep_raw=False)
        except DocumentDecodeError as error:
            try:
                upgraded = self._upgraded(raw, error)
            except DocumentDecodeError:
                return None, raw, raw, []
            return upgraded, bytes(_core.encode_model(plan, upgraded)), raw, []
        as_read = bytes(_core.encode_model(plan, loaded))
        if not kind.renamed:
            return loaded, as_read, as_read, []
        old_keys: list[str] = []
        moved: Any = None
        keys = _core.decode(raw).keys()
        for name, stored, olds in kind.renamed:
            present = [old for old in olds if old in keys]
            if not present:
                continue
            old_keys.extend(present)
            if stored not in keys:  # read from an old key: written under the stored name
                if moved is None:
                    moved = _copy.copy(loaded)
                object.__delattr__(moved, name)
        if moved is None:
            return loaded, as_read, as_read, old_keys
        return loaded, as_read, bytes(_core.encode_model(plan, moved)), old_keys

    def _write_filter(
        self, id_value: Any, kind: _Kind, expected: Any, conditions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """The filter of a write of one document: its id, the version read, and conditions."""
        document: dict[str, Any] = self._id_filter(id_value)
        if expected is not _UNCHECKED and kind.version is not None:
            document[kind.version.stored] = {"$eq": expected}
        if conditions:
            return {"$and": [document, *conditions]}
        return document

    def _written(self, instance: Any, document: RawDocument, stamps: dict[str, Any]) -> None:
        set_slot = object.__setattr__
        for name, value in stamps.items():
            set_slot(instance, name, value)
        set_slot(instance, "_bsonic_raw", bytes(document))
        set_slot(instance, "_bsonic_repo", self)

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
    ) -> None: ...
    async def update(
        self,
        target: Any,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: bool = True,
    ) -> M | None:
        """Applies update actions to one document atomically, and returns it as stored after them.

        ``target`` is an instance of the model, which is refreshed in place with the result (its
        version is checked when it was read), or an id. It is ``findOneAndUpdate``: it reads
        nothing first. Values were checked when the actions were built, and bounds that depend on
        the stored value join the filter as guards. ``updated_at`` and ``version`` are set too.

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

        Raises:
            DocumentNotFoundError: No document has the id (without ``upsert``).
            VersionConflictError: Another writer changed the instance's document since it was read.
            ConditionalCheckFailedError: ``condition`` does not hold.
            ValidationError: A guard failed: the change would take a field out of its bounds.
            ValueError: The instance has unsaved changes (``save()`` or ``refresh()`` it first), an
                upsert would leave a required field without a value, or there is no action.
        """
        model = self.model_class
        instance: Any = target if isinstance(target, model) else None
        cls: type = type(instance) if instance is not None else model
        kind = self._kind(cls)
        update, array_filters, guards = self._compile_update(actions, cls, kind)
        if instance is not None:
            await _run_hooks(instance, kind.schema, "before_update")
            raw = _get(instance, "_bsonic_raw")
            loaded = raw is not MISSING and raw is not None
            if loaded:
                _refuse_unsaved(instance, kind, raw, self)
            id_value = _get(instance, "id")
            expected = _version_of(instance, kind) if loaded else _UNCHECKED
        else:
            if isinstance(target, Model):
                raise TypeError(f"update() of {model.__name__} got a {type(target).__name__}: use client.model() of it")
            id_value = target
            expected = _UNCHECKED
        conditions = _compiled(condition, model)
        guard_filters = [compile_filter(guard, model) for guard, _ in guards]
        filter = self._write_filter(id_value, kind, expected, [*conditions, *guard_filters])
        if instance is None:
            filter = self._scoped(filter)
        if upsert:
            given: set[str] = {"_id"}
            partial: dict[str, str] = {}
            for part in conditions:
                whole, parts = _equalities(part, kind)
                given |= whole
                partial.update(parts)
            self._complete(update, cls, kind, instance, frozenset(given), partial)
        try:
            if returning:
                data = await self.collection._find_and_modify_raw(
                    filter, update=update, upsert=upsert, return_after=True, array_filters=array_filters or None
                )
                written = data is not None
            else:
                result = await self.collection.update_one(
                    filter, update, upsert=upsert, array_filters=array_filters or None
                )
                written = result.matched_count > 0 or result.upserted_id is not None
                data = None
        except DuplicateKeyError as error:
            if not upsert or error.index_name != "_id_":
                raise
            # The document exists, and the filter's other conditions do not hold.
            raise await self._refusal(cls, id_value, kind, expected, conditions, guards, "update") from error
        if not written:
            raise await self._refusal(cls, id_value, kind, expected, conditions, guards, "update")
        if data is None:  # returning=False: the instance is left as it was
            if instance is not None:
                await _run_hooks(instance, kind.schema, "after_update")
            return None
        if instance is None:
            return self._load(data)
        self._refill(instance, data)
        if self._loads:
            _after_load(instance)
        await _run_hooks(instance, kind.schema, "after_update")
        return instance

    def _compile_update(
        self, actions: Sequence[UpdateAction | RawPipeline], cls: type, kind: _Kind
    ) -> tuple[Any, list[dict[str, Any]], list[tuple[Condition, FieldError]]]:
        """The update document (or pipeline), with ``updated_at`` and a new version, its array filters and guards."""
        stamps: dict[str, Any] = {}
        now = _now()
        if kind.updated_at is not None:
            stamps[kind.updated_at.stored] = now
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
        compiled = compile_update(typing.cast("Sequence[UpdateAction]", actions), cls)
        update = compiled.update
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
    ) -> None:
        """Completes an upsert's update: what an insert needs and the actions leave alone, by ``$setOnInsert``.

        ``given`` are the fields that the insert takes whole from the filter's equalities, and
        ``partial`` those it would make of part of them (``address.city``, or an element of an
        array), by their stored paths: an action must set those whole.

        Raises:
            ValueError: A required field without a default is left alone, or an action or the
                filter changes part of a field that an insert would create with that part only.
        """
        if isinstance(update, list):
            raise TypeError("update(upsert=True) takes update actions, not a raw_pipeline()")
        touched: set[str] = set(given)
        set_whole: set[str] = set()
        schema = kind.schema
        for operator, fields in update.items():
            for key in fields:
                top, dot, rest = key.partition(".")
                touched.add(top)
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
        inserts: dict[str, Any] = {}
        for spec in schema.fields.values():
            if spec.stored in touched or spec.role in ("updated_at", "version"):
                continue
            if spec.role == "created_at":
                inserts[spec.stored] = _now()
                continue
            value = _get(instance, spec.name) if instance is not None else MISSING
            if value is MISSING and spec.role == "id":  # an upsert by filter: a new id, as the constructor makes
                info = spec.info
                if info.default_factory is not None:
                    value = info.default_factory()
                elif info.default is not MISSING:
                    value = info.default
                else:
                    raise ValueError(
                        f"update(upsert=True) of {cls.__name__} would create a document without an id, and the id "
                        f"has no default: put {cls.__name__}.id == ... in the filter"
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
                value = payload[0] if how == "value" else payload[0]()
            inserts[spec.stored] = spec.type.encode(value, f"{cls.__name__}.{spec.name}")
        entity = _options(cls).entity
        if entity is not None:
            inserts[_options(cls).type_attribute or "_type"] = entity
        if inserts:
            existing = update.setdefault("$setOnInsert", {})
            for key, value in inserts.items():
                existing.setdefault(key, value)

    # ---- deletes ---------------------------------------------------------------------------------

    async def delete(self, target: Any, /, *, condition: Condition | bool | None = None) -> M | None:
        """Deletes one document and returns it as it was, or ``None`` when it was gone already.

        ``target`` is an instance of the model (its version is checked when it was read; it is no
        longer loaded afterwards, so ``save()`` would create it again) or an id.

        Raises:
            VersionConflictError: Another writer changed the instance's document since it was read.
            ConditionalCheckFailedError: ``condition`` does not hold.
            DocumentDecodeError: The deleted document does not fit the model (it is deleted).
        """
        model = self.model_class
        instance: Any = target if isinstance(target, model) else None
        cls: type = type(instance) if instance is not None else model
        kind = self._kind(cls)
        if instance is not None:
            await _run_hooks(instance, kind.schema, "before_delete")
            raw = _get(instance, "_bsonic_raw")
            id_value = _get(instance, "id")
            expected = _version_of(instance, kind) if raw is not MISSING and raw is not None else _UNCHECKED
        else:
            if isinstance(target, Model):
                raise TypeError(f"delete() of {model.__name__} got a {type(target).__name__}: use client.model() of it")
            id_value = target
            expected = _UNCHECKED
        conditions = _compiled(condition, model)
        filter = self._write_filter(id_value, kind, expected, conditions)
        if instance is None:
            filter = self._scoped(filter)
        data = await self.collection._find_and_modify_raw(filter)
        if data is None:
            refusal = await self._refusal(cls, id_value, kind, expected, conditions, [], "delete")
            if not isinstance(refusal, DocumentNotFoundError):
                raise refusal
            return None
        deleted = self._deleted(data)
        if instance is not None:
            object.__setattr__(instance, "_bsonic_raw", None)
            await _run_hooks(instance, kind.schema, "after_delete")
        return deleted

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
        """
        if return_document not in ("before", "after"):
            raise ValueError(f'return_document is "before" or "after", got {return_document!r}')
        model = self.model_class
        kind = self._kind(model)
        update, array_filters, guards = self._compile_update(actions, model, kind)
        document = compile_filter(_condition(filter), model)
        guard_filters = [compile_filter(guard, model) for guard, _ in guards]
        query = self._scoped({"$and": [document, *guard_filters]} if guard_filters else document)
        if upsert:
            given, partial = _equalities(document, kind)
            self._complete(update, model, kind, None, given, partial)
        data = await self.collection._find_and_modify_raw(
            query,
            update=update,
            sort=_sort(sort, model),
            upsert=upsert,
            return_after=return_document == "after",
            array_filters=array_filters or None,
        )
        return None if data is None else self._load(data)

    async def find_one_and_delete(
        self, filter: Condition | bool, /, *, sort: SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None = None
    ) -> M | None:
        """Deletes the first document that meets ``filter`` (in ``sort`` order) and returns it, or ``None``.

        Raises:
            DocumentDecodeError: The deleted document does not fit the model (it is deleted).
        """
        model = self.model_class
        query = self._scoped(compile_filter(_condition(filter), model))
        data = await self.collection._find_and_modify_raw(query, sort=_sort(sort, model))
        return None if data is None else self._deleted(data)

    async def update_many(self, filter: Condition | bool, /, *actions: UpdateAction) -> UpdateResult:
        """Applies update actions to every document that meets ``filter`` (no instance hooks).

        Guards of the actions join the filter: documents whose field an action would take out of
        its bounds are left alone. It is not a retryable write.

        Returns:
            How many documents matched and how many changed.
        """
        model = self.model_class
        kind = self._kind(model)
        update, array_filters, guards = self._compile_update(actions, model, kind)
        document = compile_filter(_condition(filter), model)
        guard_filters = [compile_filter(guard, model) for guard, _ in guards]
        query = self._scoped({"$and": [document, *guard_filters]} if guard_filters else document)
        return await self.collection.update_many(query, update, array_filters=array_filters or None)

    async def delete_many(self, filter: Condition | bool, /) -> int:
        """Deletes every document that meets ``filter`` (no instance hooks) and returns how many.

        To delete every document of the model, pass ``bsonic.raw_filter({})``. It is not a
        retryable write.
        """
        query = self._scoped(compile_filter(_condition(filter), self.model_class))
        result = await self.collection.delete_many(query)
        return result.deleted_count

    # ---- why a write matched nothing -------------------------------------------------------------

    async def _refusal(
        self,
        cls: type,
        id_value: Any,
        kind: _Kind,
        expected: Any,
        conditions: list[dict[str, Any]],
        guards: list[tuple[Condition, FieldError]],
        what: str,
    ) -> BsonicError:
        """The error of a write of one document whose filter matched nothing: one read by id tells why."""
        name = cls.__name__
        by_id = self._id_filter(id_value)
        collection = self.collection
        data = await collection._find_one_raw(by_id, read_preference="primary")
        if data is None:
            return DocumentNotFoundError(
                f"{what}(): the {name} document does not exist (deleted, or never stored; the id is in .id)",
                model=cls,
                id=id_value,
            )
        stored = _decoded(self._root_plan if self._scope is not None else self._plan, data)
        if stored is not None and not isinstance(stored, self.model_class):
            return DocumentNotFoundError(
                f"{what}(): the document with the id is a {type(stored).__name__}, not a {self.model_class.__name__}",
                model=cls,
                id=id_value,
            )
        if expected is not _UNCHECKED and kind.version is not None:
            current = _core.decode(data).get(kind.version.stored)
            if current != expected:
                return VersionConflictError(
                    f"{name} was written by another writer since this instance was read; refresh() it, apply the "
                    f"change again and {what}() again",
                    expected_version=expected,
                    document=stored,
                )
        for condition in conditions:
            if (
                await collection._find_one_raw(
                    {"$and": [by_id, condition]}, projection={"_id": 1}, read_preference="primary"
                )
                is None
            ):
                return ConditionalCheckFailedError(
                    f"{what}(): the condition does not hold for the {name} document (it is in .document)",
                    document=stored,
                )
        for guard, error in guards:
            guard_filter = compile_filter(guard, self.model_class)
            if (
                await collection._find_one_raw(
                    {"$and": [by_id, guard_filter]}, projection={"_id": 1}, read_preference="primary"
                )
                is None
            ):
                return validation_error(f"{name}.{mask_keys(error.path)}: {error.message}", [error])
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


def _after_load(instance: Any) -> None:
    for hook in _schema(instance).hooks.get("after_load", ()):
        result = hook(instance)
        if inspect.isawaitable(result):
            close = getattr(result, "close", None)
            if close is not None:
                close()
            raise TypeError(
                f"{type(instance).__name__}: after_load hooks are synchronous (they run as documents are read)"
            )


async def _run_hooks(instance: Any, schema: Schema, kind: str) -> None:
    for hook in schema.hooks.get(kind, ()):
        result = hook(instance)
        if inspect.isawaitable(result):
            await result


def _stamps(kind: _Kind, now: datetime, *, created: datetime | None) -> dict[str, Any]:
    """The automatic fields a write sets, by attribute name (``created``: the creation time, if it sets it)."""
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


def _already_exists(cls: type, id_value: Any, error: DuplicateKeyError) -> DocumentAlreadyExistsError:
    refused = DocumentAlreadyExistsError(
        f"a {cls.__name__} document has this id already (it is in .id); put() replaces it, get() reads it", id=id_value
    )
    refused.code = error.code
    refused.code_name = error.code_name
    refused.labels = error.labels
    return refused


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


def _refuse_unsaved(instance: Any, kind: _Kind, raw: bytes, repository: Repository[Any]) -> None:
    """Refuses an update of an instance whose fields changed since it was read: its refresh would lose them."""
    _, as_read, _, _ = repository._baseline(instance, kind, raw)  # a key read under an old name is no change
    changes, removals = _core.diff_documents(_core.encode_model(kind.schema.plan, instance), as_read)
    if changes is None and removals is None:
        return
    by_stored = kind.schema.by_stored
    names: list[str] = []
    for changed in (changes, removals):
        if changed is None:
            continue
        for key in changed.decode():
            top = key.partition(".")[0]
            spec = by_stored.get(top)
            name = spec.name if spec is not None else top
            if name not in names:
                names.append(name)
    cls = type(instance)
    raise ValueError(
        f"update() of a {cls.__name__} with unsaved changes ({', '.join(names)}): its result replaces the "
        "instance's values, so save() them first, or refresh() the instance"
    )


def _equalities(document: dict[str, Any], kind: _Kind) -> tuple[frozenset[str], dict[str, str]]:
    """What an upsert's insert takes from a filter's equalities (``$eq``), which MongoDB copies into it.

    Returns:
        The top-level fields it takes whole, and those it would make of part of their value,
        with the key that would: a path into an embedded document (``address.city``), or one
        element of an array field (``tags.contains("x")`` is ``{"tags": {"$eq": "x"}}``). A
        key of a dict field makes a dict of one key, which is whole.
    """
    whole: set[str] = set()
    partial: dict[str, str] = {}
    for key, value in document.items():
        if key == "$and" and isinstance(value, list):
            for part in value:
                if isinstance(part, dict):
                    found, parts = _equalities(part, kind)
                    whole |= found
                    partial.update(parts)
        elif not key.startswith("$") and isinstance(value, dict) and "$eq" in value:
            top, dot, rest = key.partition(".")
            spec = kind.schema.by_stored.get(top)
            base = _unwrap(spec.type) if spec is not None else None
            if dot:
                if base is not None and base.form == "dict" and "." not in rest:
                    whole.add(top)
                else:
                    partial.setdefault(top, key)
            elif base is not None and "array" in base.bson and bytes(_core.encode({"v": value["$eq"]}))[4] != 4:
                partial.setdefault(top, key)  # an element: MongoDB would store it as the whole array
            else:
                whole.add(top)
    return frozenset(whole), partial


def _sort(sort: SortKey | Path[Any] | Sequence[SortKey | Path[Any]] | None, model: type) -> dict[str, int] | None:
    if sort is None:
        return None
    if isinstance(sort, (SortKey, Path)):
        return compile_sort((sort,), model)
    return compile_sort(sort, model)
