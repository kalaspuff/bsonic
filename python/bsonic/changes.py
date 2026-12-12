"""Changes to the documents of models, as they happen: typed change streams.

::

    async with client.model(Order).watch(full_document="update_lookup") as stream:
        async for change in stream:
            match change.operation_type:
                case "insert" | "replace":
                    await index(change.new)  # an Order
                case "update":
                    if change.update and change.update.touches(Order.status):
                        await notify(change.new)
                case "delete":
                    await unindex(change.id)
            await checkpoints.store(change.resume_token.to_text())  # after the effect

``client.model(Order).watch()`` watches one model's documents, ``client.watch(Order, Payment)``
several models' in one stream. Each change is a :class:`Change`: the operation, the document's id
and key, the document after and before the change as instances of the model, and an update's
changed fields typed by the model's fields. Built on the low-level change streams
(:mod:`bsonic.change_stream`), which resume by themselves after a failover. See
``docs/guides/change-streams.md``.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, Self, TypedDict, cast, overload, override

from bsonic import _core
from bsonic._core import ConfigurationError, RawBatch, ValueKind
from bsonic._schema import mask_keys, schema_of
from bsonic.change_stream import (
    FullDocument,
    FullDocumentBeforeChange,
    ResumeToken,
    _Stream,
    _token,
    raw_opener,
    watch_arguments,
)
from bsonic.concerns import NONE
from bsonic.errors import ChangeDecodeError, ChangeStreamInvalidatedError, DocumentDecodeError, FieldError, problem_text
from bsonic.expressions import _SECRET, Path, _secret_inside, _Value
from bsonic.types import Timestamp

if TYPE_CHECKING:
    from bsonic._schema import TypeSpec
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.concerns import Concerns
    from bsonic.database import Database
    from bsonic.repository import Repository

__all__ = ["OPERATIONS", "Change", "ModelChangeStream", "ModelWatchOptions", "OperationType", "UpdateDescription"]

#: What a change did to a document: inserted it, updated it (``$set``, ``$inc``, ...), replaced
#: it whole, or deleted it. MongoDB may report an update as a ``"replace"``: handlers of updates
#: take replaces too.
type OperationType = Literal["insert", "update", "replace", "delete"]

#: Every operation: what ``watch()`` reports unless ``operations=`` says otherwise.
OPERATIONS: Final[tuple[OperationType, ...]] = ("insert", "update", "replace", "delete")


class ModelWatchOptions(TypedDict, total=False):
    """The keyword arguments of ``client.watch(Model, ...)`` (those of ``Repository.watch()``)."""

    operations: Iterable[OperationType]
    full_document: FullDocument | None
    full_document_before_change: FullDocumentBeforeChange | None
    resume_after: Mapping[str, Any] | None
    start_after: Mapping[str, Any] | None
    start_at: Timestamp | None
    raw_pipeline: Sequence[Mapping[str, Any]]
    batch_size: int | None
    max_await_time: float | timedelta | None
    comment: str | None


_IMAGES_FULL: Final = ("when_available", "required")
#: The cached value kinds of a route, before they are cleared (array positions make paths many).
_KINDS_KEPT: Final = 4096


@dataclass(frozen=True, slots=True, repr=False)
class UpdateDescription:
    """What an update changed: the fields it set, those it removed, the arrays it truncated.

    Keys are stored paths (``"address.city"``, ``"items.2"``), as MongoDB reports them. Values
    of declared fields are decoded as the model's fields read them (an embedded document as its
    class, a ``datetime`` as a ``datetime``); other values as bsonic decodes documents without a
    model.

    Attributes:
        updated: The values the update set, by stored path.
        removed: The paths the update removed (``$unset``).
        truncated: The arrays the update truncated (``$pop``, ``$pull``, a ``$push`` with
            ``$slice``), by stored path: their new length.
    """

    updated: Mapping[str, Any]
    removed: tuple[str, ...] = ()
    truncated: Mapping[str, int] = field(default_factory=dict)
    #: The model class of the documents: ``repr()`` hides the values of its secret fields.
    _model: type | None = field(default=None, compare=False)

    @override
    def __repr__(self) -> str:
        model = self._model
        updated: Mapping[str, Any] = self.updated
        if model is not None:
            try:
                updated = {path: _SECRET if _hidden(model, path) else value for path, value in updated.items()}
            except Exception:  # noqa: BLE001 - a repr never raises, and then shows no value
                updated = dict.fromkeys(updated, _SECRET)
        return f"UpdateDescription(updated={updated!r}, removed={self.removed!r}, truncated={self.truncated!r})"

    def touches(self, path: Path[Any] | str) -> bool:
        """Whether the update changed ``path``, something inside it, or a document that holds it.

        ``path`` is a typed path (``Order.status``, ``Order.address.city``) or a stored path::

            if change.update.touches(Order.status):
                await notify(change.new)
        """
        target = _stored(path)
        inside = target + "."
        for key in (*self.updated, *self.removed, *self.truncated):
            if key == target or key.startswith(inside) or target.startswith(key + "."):
                return True
        return False

    @overload
    def get[T](self, path: _Value[T], /) -> T | None: ...
    @overload
    def get[T, D](self, path: _Value[T], default: D, /) -> T | D: ...
    @overload
    def get(self, path: str, default: Any = None, /) -> Any: ...
    def get(self, path: _Value[Any] | str, default: Any = None, /) -> Any:
        """The value the update set at exactly ``path``, else ``default``.

        A value set inside the path (``address.city`` when asked for ``address``) is not the
        path's value: :meth:`touches` tells whether the update changed anything there.
        """
        return self.updated.get(_stored(path), default)


def _stored(path: _Value[Any] | str) -> str:
    if isinstance(path, Path):
        return str(path)
    if isinstance(path, str):
        return path
    raise TypeError(f"expected a path (Order.status) or a stored path (a str), got {type(path).__name__}")


@dataclass(frozen=True, slots=True, kw_only=True)
class Change[M]:
    """One change to a document of a model, from a model's change stream.

    Attributes:
        operation_type: ``"insert"``, ``"update"``, ``"replace"`` or ``"delete"``.
        model: The model that was watched (``client.model(Order).watch()``, or one of the models
            of ``client.watch(Order, Payment)``); ``type(change.new)`` is the document's class
            (a subclass of the model, for polymorphic models).
        id: The document's id, typed as the model's id.
        key: The document's key (``documentKey``): its ``_id``, and the shard key's fields on a
            sharded collection, by stored name.
        new: The document after the change: what an insert or a replace wrote, and an update's
            document when ``full_document=`` asks for it (``None`` when there is none).
        old: The document before the change, when ``full_document_before_change=`` asks for it
            (``None`` otherwise, for inserts, and when the image was not kept).
        update: What an update changed (``None`` for other operations).
        resume_token: The token to resume after this change (``resume_after=``).
        cluster_time: When the change was made, as the cluster's time (the oplog entry's).
        wall_time: When the change was made, by the server's clock (UTC).
        namespace: The collection: ``"<database>.<collection>"``.
        event: The change event as MongoDB sent it, without the documents decoded above.
    """

    operation_type: OperationType
    model: type[M]
    id: Any
    key: Mapping[str, Any]
    new: M | None
    old: M | None
    update: UpdateDescription | None
    resume_token: ResumeToken
    cluster_time: Timestamp | None
    wall_time: datetime | None
    namespace: str
    event: Mapping[str, Any] = field(repr=False, compare=False)


@dataclass(slots=True)
class _Route:
    """One model of a stream: its repository, and the entities of its documents."""

    repository: Repository[Any]
    #: The entities its documents name in ``attribute`` (``None``: every document of the collection).
    entities: frozenset[str] | None
    attribute: str
    #: Value kinds by class and stored path (``None``: decoded without a model).
    kinds: dict[tuple[type, str], ValueKind | None] = field(default_factory=dict)

    def kind_of(self, cls: type, path: str) -> ValueKind | None:
        kinds = self.kinds
        key = (cls, path)
        try:
            return kinds[key]
        except KeyError:
            pass
        if len(kinds) >= _KINDS_KEPT:
            kinds.clear()
        spec = _type_at(cls, path)
        base = spec.inner if spec is not None and spec.form == "optional" else spec
        if base is not None and base.form == "tagged" and len(base.kind) > 5:
            spec = None  # a union whose member a field beside it chooses (chosen_by=): a value alone cannot tell
        kind = None if spec is None else _value_kind(spec)
        kinds[key] = kind
        return kind


def _hidden(cls: type, path: str) -> bool:
    """Whether the value at the stored path ``path`` of ``cls``'s documents is a secret field's.

    That is: of a ``secret=True`` field, inside one, or of documents that hold one at any depth.
    Where the documents at a path may be of several classes, a secret field of any of them counts.
    """
    first, _, rest = path.partition(".")
    found = schema_of(cls).by_stored.get(first)
    if found is None:
        return False
    if found.info.secret:
        return True
    current: TypeSpec = found.type
    for segment in rest.split(".") if rest else ():
        while current.form == "optional" and current.inner is not None:
            current = current.inner
        form = current.form
        if form in ("list", "tuple", "set", "frozenset", "dict") and current.element is not None:
            current = current.element
            continue
        fields = [schema_of(document).by_stored.get(segment) for document in current.documents]
        fields = [item for item in fields if item is not None]
        if any(item.info.secret for item in fields):
            return True
        if len(fields) != 1:
            return any(_secret_inside(item.type) is not None for item in fields)
        current = fields[0].type
    return _secret_inside(current) is not None


#: The steps of a problem's path: a name (``.name``), or what brackets hold (``[2]``, ``['key']``).
_STEPS: Final = re.compile(r"\[[^\]]*\]|[^.\[]+")


def _shown_path(cls: type, path: str) -> str:
    """The path of a problem with a change of ``cls``, as its message shows it: keys of data masked.

    The path is a stored path (``prefs.ada@example.com``: what the change set), and what decoding
    the value found inside it (``['key']``, ``.name``, ``[2]``). The names of fields stay, and
    every other key (of a dict, an ``Any`` value, or a document's undeclared one) shows as
    ``[…]``: keys may hold personal data, and messages end up in logs.
    """
    shown = ""
    current: TypeSpec | None = None
    known = True  # whether ``current`` says what the next step is
    for position, step in enumerate(_STEPS.findall(mask_keys(path))):
        if position == 0:
            found = schema_of(cls).by_stored.get(step) or schema_of(cls).fields.get(step)
            shown, current, known = step, None if found is None else found.type, found is not None
            continue
        while current is not None and current.form == "optional" and current.inner is not None:
            current = current.inner
        form = None if current is None else current.form
        if step.startswith("["):  # an index, or a key decoding masked
            # Anything else in brackets is part of a stored key (``labels.a[b]``): data.
            shown += step if step == "[…]" or step[1:-1].isdigit() else "[…]"
            current = current.element if current is not None and form in _CONTAINERS else None
            known = current is not None
        elif known and form in ("list", "tuple", "set", "frozenset") and step.isdigit():
            shown += f".{step}"
            current = current.element if current is not None else None
        elif known and form == "dict":
            shown += "[…]"
            current = current.element if current is not None else None
        elif known and form == "document" and current is not None:
            fields = [
                schema_of(document).by_stored.get(step) or schema_of(document).fields.get(step)
                for document in current.documents
            ]
            fields = [item for item in fields if item is not None]
            if fields:
                shown += f".{step}"
                current = fields[0].type if len(fields) == 1 else None
                known = len(fields) == 1
            else:
                shown, current, known = shown + "[…]", None, False
        else:  # inside a value of no declared shape (Any, a codec's): every key is data
            shown, current, known = shown + ("[…]" if not step.isdigit() else f".{step}"), None, False
    return shown


#: The forms whose values hold elements (of a list, a tuple, a set or a dict's values).
_CONTAINERS: Final = frozenset({"list", "tuple", "set", "frozenset", "dict"})


def _type_at(cls: type, path: str) -> TypeSpec | None:
    """The type of the values at the stored path ``path`` of ``cls``'s documents (``None``: unknown)."""
    first, _, rest = path.partition(".")
    spec = schema_of(cls).by_stored.get(first)
    if spec is None:
        return None
    current: TypeSpec | None = spec.type
    for segment in rest.split(".") if rest else ():
        assert current is not None
        while current.form == "optional" and current.inner is not None:
            current = current.inner
        form = current.form
        if form in ("list", "tuple", "set", "frozenset"):
            current = current.element if segment.isdigit() else None
        elif form == "dict":
            current = current.element
        elif form == "document" and len(current.documents) == 1:
            inner = schema_of(current.documents[0]).by_stored.get(segment)
            current = None if inner is None else inner.type
        else:  # a union, a codec, any value: the path's type is not known
            current = None
        if current is None:
            return None
    return current


def _value_kind(spec: TypeSpec) -> ValueKind:
    kind = spec.value_kind
    if kind is None:
        kind = spec.value_kind = ValueKind(spec.kind)
    return kind


def _route(repository: Repository[Any]) -> _Route:
    scope = repository._scope
    if scope is None:
        options = type.__getattribute__(repository.model_class, "__bsonic_options__")
        return _Route(repository, None, options.type_attribute or "_type")
    ((attribute, condition),) = scope.items()
    return _Route(repository, frozenset(condition["$in"]), attribute)


@dataclass(slots=True)
class _Fragments:
    """The fragments of a split event read so far (``$changeStreamSplitLargeEvent``)."""

    event: dict[str, Any]
    parts: list[bytes | None]
    next: int
    of: int


class ModelChangeStream[M](_Stream[RawBatch]):
    """The changes to the documents of one or more models, as :class:`Change` objects.

    ``async for`` waits for changes as long as the stream is open; :meth:`try_next` returns
    ``None`` when none came within the server's wait. The stream starts on the server when it is
    entered (``async with``), started (:meth:`start`) or first read, and is closed by
    :meth:`close` or at the end of ``async with``::

        async with client.model(Order).watch() as stream:
            async for change in stream:
                print(change.operation_type, change.id)

    It resumes by itself after a failover or a network error, without losing or repeating
    changes. A change whose document does not fit its model raises
    :class:`~bsonic.errors.ChangeDecodeError`, and the stream goes on after it. Dropping or renaming
    the watched collection (or database) ends the stream with
    :class:`~bsonic.errors.ChangeStreamInvalidatedError`.
    """

    __slots__ = ("_batch_token", "_buffer", "_fragments", "_name", "_namespaces", "_operations", "_single")

    def __init__(
        self,
        client: Client,
        routes: Sequence[_Route],
        operations: frozenset[str],
        target: Database | Collection | None,
        pipeline: list[Mapping[str, Any]],
        options: dict[str, Any],
        concerns: Concerns,
    ) -> None:
        super().__init__(client, raw_opener(client, target, pipeline, options, concerns), target)
        self._name = ", ".join(route.repository.model_class.__name__ for route in routes)
        self._operations = operations
        namespaces: dict[tuple[str, str], list[_Route]] = {}
        for route in routes:
            collection = route.repository.collection
            namespaces.setdefault((collection.database.name, collection.name), []).append(route)
        self._namespaces = namespaces
        # The routes of a stream of one collection, which needs no look-up by namespace.
        self._single = next(iter(namespaces.values())) if len(namespaces) == 1 else None
        self._buffer: deque[bytes] = deque()
        self._batch_token: ResumeToken | None = None
        self._fragments: _Fragments | None = None

    @override
    def __repr__(self) -> str:
        state = self._state()
        if self._buffer:
            state += f", {len(self._buffer)} buffered"
        return f"<bsonic.ModelChangeStream {self._name} {state}>"

    @property
    def alive(self) -> bool:
        """Whether changes may still come: the stream is open (or not started), or some are buffered."""
        return not self._closed and (bool(self._buffer) or self._open is not None or self._core is not None)

    async def _fill(self) -> bool:
        """Fetches one batch; ``False`` once the stream has ended (or was closed)."""
        async with self._lock:
            return bool(self._buffer) or await self._fetch()

    async def _fetch(self) -> bool:
        fetched = await self._batch()
        if fetched is None:
            self._buffer.clear()
            return False
        batch, token = fetched
        if token is not None:
            self._batch_token = token
        events = batch.documents()
        if events:
            self._buffer.extend(events)
        elif token is not None and self._fragments is None:
            self._resume_token = token
        return True

    @override
    async def _prime(self) -> None:
        await self._fetch()

    @override
    async def close(self) -> None:
        self._buffer.clear()
        self._fragments = None
        await super().close()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Change[M]:
        while True:
            while not self._buffer:
                if not await self._fill():
                    raise StopAsyncIteration
            change = self._take()
            if change is not None:
                return change

    async def try_next(self) -> Change[M] | None:
        """The next change, or ``None`` when none came within the server's wait.

        ``None`` also once the stream has ended (see :attr:`alive`). Reads at most one batch from
        the server, so a loop over it can do other work while nothing changes.
        """
        if not self._buffer:
            await self._fill()
        while self._buffer:
            change = self._take()
            if change is not None:
                return change
        return None

    # ---- decoding ------------------------------------------------------------------------------

    def _passed(self, token: ResumeToken | None) -> None:
        """The resume token moves past an event (to the batch's token after its last one)."""
        if self._fragments is not None:
            return
        if not self._buffer and self._batch_token is not None:
            self._resume_token = self._batch_token
        elif token is not None:
            self._resume_token = token

    def _take(self) -> Change[M] | None:
        """The next buffered event as a change; ``None`` for one the stream drops (or a fragment)."""
        event, *parts = _core.decode_change(self._buffer.popleft())
        split = event.get("splitEvent")
        if isinstance(split, Mapping):
            joined = self._join(event, parts, cast("Mapping[str, Any]", split))
            if joined is None:
                return None
            event, parts = joined
        token = _token(event.get("_id"))
        try:
            change = self._change(event, parts, token)
        except ChangeStreamInvalidatedError:
            if token is not None:
                self._resume_token = token
            raise
        except Exception:
            self._passed(token)  # the stream goes on after a change that does not decode
            raise
        self._passed(token)
        return change

    def _join(
        self, event: dict[str, Any], parts: list[bytes | None], split: Mapping[str, Any]
    ) -> tuple[dict[str, Any], list[bytes | None]] | None:
        """The whole event once its last fragment came (``None`` before)."""
        number, of = split.get("fragment"), split.get("of")
        pending = self._fragments
        if number == 1 or pending is None:
            if number != 1:
                self._passed(_token(event.get("_id")))
                raise ChangeDecodeError(
                    f"a change of {self._name} came without the first fragments of its event (resumed after "
                    "a token in the middle of a split event): go on after it, or resume at an earlier token",
                    resume_token=_token(event.get("_id")),
                )
            pending = self._fragments = _Fragments({}, [None, None, None, None], 1, of if isinstance(of, int) else 1)
        elif number != pending.next:
            self._fragments = None
            raise ChangeDecodeError(
                f"a change of {self._name}: fragment {number} of a split event came after fragment "
                f"{pending.next - 1}; resume at an earlier token",
                resume_token=self._resume_token,
            )
        pending.event.update(event)
        for position, part in enumerate(parts):
            if part is not None:
                pending.parts[position] = part
        pending.next += 1
        if pending.next <= pending.of:
            return None
        self._fragments = None
        whole = pending.event
        whole.pop("splitEvent", None)
        return whole, pending.parts

    def _change(self, event: dict[str, Any], parts: list[bytes | None], token: ResumeToken | None) -> Change[M] | None:
        operation = event.get("operationType")
        if operation == "invalidate":
            self._end()
            raise ChangeStreamInvalidatedError(
                f"the change stream of {self._name} ended: the collection (or its database) was dropped or "
                "renamed; go on with watch(start_after=error.resume_token)",
                resume_token=token,
            )
        if operation not in self._operations:
            return None
        if token is None:
            raise ChangeDecodeError(
                f"a change of {self._name} has no resume token (_id): a raw_pipeline stage must keep it",
                model=None,
            )
        routes = self._single
        namespace = event.get("ns")
        db = coll = None
        if isinstance(namespace, Mapping):
            db, coll = namespace.get("db"), namespace.get("coll")
            if routes is None:
                routes = self._namespaces.get((db, coll)) if isinstance(db, str) and isinstance(coll, str) else None
        if routes is None:
            return None
        full, before, key, updated = parts
        route = routes[0]
        if len(routes) > 1 or route.entities is not None:
            image = full if full is not None else before
            if image is None:
                raise ChangeDecodeError(
                    f"a{'n' if operation in ('insert', 'update') else ''} {operation} of "
                    f"{_names(routes)} carries no document to tell its entity by (an image that was not "
                    "kept, or an update_lookup that found the document deleted)",
                    resume_token=token,
                    model=route.repository.model_class,
                )
            entity = _core.entity_of(image, route.attribute)
            found = next((item for item in routes if item.entities is None or entity in item.entities), None)
            if found is None:
                return None  # another entity's change
            route = found
        repository = route.repository
        model = repository.model_class
        new = self._image(route, full, token)
        old = self._image(route, before, token)
        cls = type(new) if new is not None else type(old) if old is not None else model
        errors: list[tuple[str, str]] = []
        keys = {} if key is None else _core.decode_fields(key, lambda path: route.kind_of(cls, path), errors)
        description = event.get("updateDescription")
        update = None
        if operation == "update" and isinstance(description, Mapping):
            values = (
                {} if updated is None else _core.decode_fields(updated, lambda path: route.kind_of(cls, path), errors)
            )
            removed = description.get("removedFields") or ()
            truncated = description.get("truncatedArrays") or ()
            update = UpdateDescription(
                values,
                tuple(item for item in removed if isinstance(item, str)),
                {
                    item["field"]: item["newSize"]
                    for item in truncated
                    if isinstance(item, Mapping) and isinstance(item.get("field"), str)
                },
                cls,
            )
        if errors:
            problems = [FieldError(path, message) for path, message in errors]
            raise ChangeDecodeError(
                f"a change of {cls.__name__} does not fit the model: "
                + "; ".join(problem_text(_shown_path(cls, problem.path), problem.message) for problem in problems),
                resume_token=token,
                model=cls,
                id=keys.get("_id"),
                errors=problems,
            )
        cluster_time = event.get("clusterTime")
        wall_time = event.get("wallTime")
        return Change(
            operation_type=cast("OperationType", operation),
            model=model,
            id=keys.get("_id"),
            key=keys,
            new=new,
            old=old,
            update=update,
            resume_token=token,
            cluster_time=cluster_time if isinstance(cluster_time, Timestamp) else None,
            wall_time=wall_time if isinstance(wall_time, datetime) else None,
            namespace=f"{db}.{coll}" if db is not None else repository.collection.full_name,
            event=event,
        )

    def _image(self, route: _Route, data: bytes | None, token: ResumeToken) -> Any:
        """A document of the event as an instance of the route's model (``None`` for another entity's)."""
        if data is None:
            return None
        if route.entities is not None and _core.entity_of(data, route.attribute) not in route.entities:
            return None
        try:
            return route.repository._load(data)
        except DocumentDecodeError as error:
            raise ChangeDecodeError(
                f"a change of {route.repository.model_class.__name__}: {error.message}",
                resume_token=token,
                model=error.model,
                id=error.id,
                errors=error.errors,
            ) from error

    def _end(self) -> None:
        """Ends the stream after its invalidation: later reads find no more changes."""
        self._buffer.clear()
        self._fragments = None
        self._open = None
        core, self._core = self._core, None
        if core is not None:
            core.close()


def _names(routes: Sequence[_Route]) -> str:
    return " or ".join(route.repository.model_class.__name__ for route in routes)


# ---- opening -------------------------------------------------------------------------------------


def _operations(operations: Iterable[str]) -> frozenset[str]:
    if isinstance(operations, (str, bytes)) or not isinstance(operations, Iterable):
        raise TypeError(
            f"operations must be a collection of {', '.join(map(repr, OPERATIONS))}, got {type(operations).__name__}"
        )
    chosen = tuple(operations)
    unknown = [item for item in chosen if item not in OPERATIONS]
    if unknown:
        raise ValueError(f"operations takes {', '.join(map(repr, OPERATIONS))}; got {unknown[0]!r}")
    if not chosen:
        raise ValueError("operations is empty: name at least one of " + ", ".join(map(repr, OPERATIONS)))
    return frozenset(chosen)


def _check_route(
    route: _Route,
    operations: frozenset[str],
    full_document: FullDocument | None,
    full_document_before_change: FullDocumentBeforeChange | None,
) -> None:
    """Refuses a watch whose changes could not be read as asked, before anything is sent."""
    model = route.repository.model_class
    name = model.__name__
    options = type.__getattribute__(model, "__bsonic_options__")
    images = []
    if full_document in _IMAGES_FULL:
        images.append(f"full_document={full_document!r} reads post-images")
    if full_document_before_change in _IMAGES_FULL:
        images.append(f"full_document_before_change={full_document_before_change!r} reads pre-images")
    if images and not options.change_stream_images:
        raise ConfigurationError(
            f"watch() of {name}: {' and '.join(images)}, which the collection keeps only when the model declares "
            f"change_stream_images=True (class {_root_name(model)}(..., change_stream_images=True), then "
            "ensure_indexes()); or use full_document='update_lookup'"
        )
    if route.entities is None:
        return
    before = full_document_before_change in _IMAGES_FULL
    after = full_document not in (None, "default")
    if "update" in operations and not (before or after):
        raise ConfigurationError(
            f"watch() of {name}, a subclass of a polymorphic model: an update's event tells its entity only by "
            "its document, so updates need full_document= ('update_lookup', or with change_stream_images=True "
            "'when_available') or full_document_before_change=; or leave 'update' out of operations="
        )
    if "delete" in operations and not before:
        raise ConfigurationError(
            f"watch() of {name}, a subclass of a polymorphic model: a delete's event tells its entity only by "
            "the document before it, so deletes need full_document_before_change='when_available' (with "
            "change_stream_images=True); or leave 'delete' out of operations="
        )


def _root_name(model: type) -> str:
    from bsonic.repository import _collection_root

    return _collection_root(model).__name__


def watch(
    client: Client,
    repositories: Sequence[Repository[Any]],
    *,
    operations: Iterable[OperationType],
    full_document: FullDocument | None,
    full_document_before_change: FullDocumentBeforeChange | None,
    resume_after: Mapping[str, Any] | None,
    start_after: Mapping[str, Any] | None,
    start_at: Timestamp | None,
    raw_pipeline: Sequence[Mapping[str, Any]],
    batch_size: int | None,
    max_await_time: float | timedelta | None,
    comment: str | None,
) -> ModelChangeStream[Any]:
    """A :class:`ModelChangeStream` of the repositories' models (checked before anything is sent).

    Raises:
        TypeError: An argument of the wrong type, or models whose documents overlap.
        ValueError: An unknown operation, more than one start, or a resume token without its
            ``_data`` text or with a key that starts with ``$``.
        ConfigurationError: Images asked of a model without ``change_stream_images=True``, or
            a subclass's watch whose operations would not tell their entity.
    """
    chosen = _operations(operations)
    routes = [_route(repository) for repository in repositories]
    for route in routes:
        _check_route(route, chosen, full_document, full_document_before_change)
    _check_overlaps(routes)
    stages, options = watch_arguments(
        raw_pipeline,
        full_document=full_document,
        full_document_before_change=full_document_before_change,
        resume_after=resume_after,
        start_after=start_after,
        start_at_operation_time=start_at,
        batch_size=batch_size,
        max_await_time=max_await_time,
        show_expanded_events=None,
        collation=None,
        comment=comment,
    )
    for stage in stages:
        if not isinstance(stage, Mapping):
            raise TypeError(f"raw_pipeline holds stages (mappings), got {type(stage).__name__}")
    target, match = _target(routes, sorted(chosen))
    pipeline = [{"$match": match}, *stages, {"$changeStreamSplitLargeEvent": {}}]
    # A stream of one collection reads with the repository's concerns, one of several
    # collections with their database's, one of several databases with the client's.
    concerns = NONE if target is None else target._concerns
    return ModelChangeStream(client, routes, chosen, target, pipeline, options, concerns)


def _check_overlaps(routes: Sequence[_Route]) -> None:
    seen: dict[tuple[str, str], list[_Route]] = {}
    for route in routes:
        model = route.repository.model_class
        for other in seen.setdefault(_namespace(route), []):
            known = other.repository.model_class
            if known is model:
                raise TypeError(f"watch() got {model.__name__} twice")
            if issubclass(model, known) or issubclass(known, model):
                base, sub = (known, model) if issubclass(model, known) else (model, known)
                raise TypeError(
                    f"watch() got {base.__name__} and its subclass {sub.__name__}, whose changes {base.__name__}'s "
                    f"stream has already: watch {base.__name__} alone, and tell them apart by type(change.new)"
                )
            if route.entities is None or other.entities is None:
                raise TypeError(
                    f"watch() got {known.__name__} and {model.__name__}, which store their documents in the same "
                    "collection: a change cannot tell which of them it belongs to"
                )
        seen[_namespace(route)].append(route)


def _namespace(route: _Route) -> tuple[str, str]:
    collection = route.repository.collection
    return collection.database.name, collection.name


def _target(routes: Sequence[_Route], operations: list[str]) -> tuple[Database | Collection | None, dict[str, Any]]:
    """What the stream watches (a collection, a database, or the deployment) and its ``$match``."""
    namespaces: dict[str, list[str]] = {}
    for route in routes:
        db, coll = _namespace(route)
        names = namespaces.setdefault(db, [])
        if coll not in names:
            names.append(coll)
    first = routes[0].repository.collection
    if len(namespaces) == 1 and len(next(iter(namespaces.values()))) == 1:
        return first, {"operationType": {"$in": [*operations, "invalidate"]}}
    changes: dict[str, Any] = {"operationType": {"$in": operations}}
    if len(namespaces) == 1:
        ((_, names),) = namespaces.items()
        target: Database | Collection | None = first.database
        changes["ns.coll"] = {"$in": names}
    else:
        target = None
        changes["$or"] = [{"ns.db": {"$eq": db}, "ns.coll": {"$in": names}} for db, names in namespaces.items()]
    return target, {"$or": [{"operationType": {"$eq": "invalidate"}}, changes]}
