"""The :class:`Collection`: reads and writes of the documents of one collection."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence, Sized
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, cast, overload, override

from bsonic._utils import count, seconds
from bsonic.change_stream import (
    ChangeStream,
    RawBatchChangeStream,
    change_stream,
    raw_batch_change_stream,
    watch_arguments,
)
from bsonic.concerns import call_concerns, scoped_core
from bsonic.cursor import Cursor, RawBatchCursor
from bsonic.expressions import Condition, _typed
from bsonic.results import DeleteResult, InsertManyResult, InsertOneResult, UpdateResult
from bsonic.session import Session

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import timedelta

    from bsonic._core import (
        BulkWriteSpec,
        CallStats,
        CoreClient,
        CoreCursor,
        CoreSession,
        IndexDict,
        RawBatch,
    )
    from bsonic.change_stream import FullDocument, FullDocumentBeforeChange
    from bsonic.client import BulkWriteAnswer, Client
    from bsonic.concerns import Concerns, ReadConcern, ReadPreference, ReadPreferenceMode, WriteConcern
    from bsonic.database import Database
    from bsonic.results import ExecutionPlan, ExplainVerbosity, QueryPlan
    from bsonic.types import Timestamp

__all__ = ["Collection", "Document", "Filter", "Index", "IndexKeys", "Projection", "Sort"]

#: A document read from MongoDB.
type Document = dict[str, Any]

#: A query filter, as MongoDB defines it (``{"age": {"$gte": 18}}``).
type Filter = Mapping[str, Any]

#: Sort order: field names and their direction (``1`` ascending, ``-1`` descending, or
#: ``{"$meta": "textScore"}``), as a mapping or a sequence of pairs, in order of priority.
type Sort = Mapping[str, int | Mapping[str, Any]] | Sequence[tuple[str, int | Mapping[str, Any]]]

#: Which fields a query returns: a mapping (``{"name": 1, "_id": 0}``, or projection operators)
#: or the names of the fields to include (``["name", "email"]``; ``_id`` comes too, and alone
#: for an empty list).
type Projection = Mapping[str, Any] | Sequence[str]

#: The keys of an index: a field name (ascending), or field names and their kind (``1``, ``-1``,
#: ``"text"``, ``"2dsphere"``, ``"2d"``, ``"hashed"``) as a mapping or a sequence of pairs.
type IndexKeys = str | Mapping[str, int | str] | Sequence[tuple[str, int | str]]

#: An index hint: the index's name, or its keys.
type Hint = str | Mapping[str, int | str] | Sequence[tuple[str, int | str]]


def _check_name(name: object) -> str:
    if not isinstance(name, str):
        raise TypeError(f"a collection name must be a str, got {type(name).__name__}")
    if not name:
        raise ValueError("a collection name must not be empty")
    if "$" in name or "\0" in name:
        raise ValueError(f"collection names must not contain '$' or NUL characters, got {name!r}")
    return name


def _pairs(value: Mapping[str, Any] | Sequence[tuple[str, Any]], what: str) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        typed = _typed(value, sort=True) if what == "sort" else None
        got = f"{typed[0]}: {typed[1]}" if typed else type(value).__name__
        raise TypeError(f"{what} must be a mapping or a sequence of (field, value) pairs, got {got}")
    if what == "sort":
        # A list of a model's sort keys ([Order.total.desc(), Order.customer]): a path would be taken
        # for a pair of its own elements (it has __getitem__).
        for item in value:
            if (typed := _typed(item, sort=True)) is not None:
                raise TypeError(
                    "sort must be a mapping or a sequence of (field, value) pairs, got "
                    f"{typed[0]} in a list: {typed[1]}"
                )
    return dict(value)


def _sort(sort: Sort | None) -> Mapping[str, Any] | None:
    return None if sort is None else _pairs(sort, "sort")


def _projection(projection: Projection | None) -> Mapping[str, Any] | None:
    if projection is None or isinstance(projection, Mapping):
        return projection
    if isinstance(projection, (str, bytes)) or not isinstance(projection, Sequence):
        raise TypeError(f"projection must be a mapping or a list of field names, got {type(projection).__name__}")
    # No fields listed: only `_id`, which MongoDB returns unless excluded (an empty mapping would
    # mean no projection, the whole documents).
    return dict.fromkeys(projection, 1) if projection else {"_id": 1}


def _hint(hint: Hint | None) -> str | Mapping[str, Any] | None:
    if hint is None or isinstance(hint, str):
        return hint
    return _pairs(hint, "hint")


def _find_arguments(
    projection: Projection | None,
    sort: Sort | None,
    skip: int | None,
    limit: int | None,
    batch_size: int | None,
    hint: Hint | None,
    max_time: float | timedelta | None,
    allow_disk_use: bool | None,
    collation: Mapping[str, Any] | None,
    comment: str | None,
) -> dict[str, Any]:
    """The options of ``CoreClient.find``, checked."""
    return {
        "projection": _projection(projection),
        "sort": _sort(sort),
        "skip": count(skip, "skip", minimum=0, maximum=2**63 - 1),
        "limit": count(limit, "limit", minimum=0, maximum=2**63 - 1),
        "batch_size": count(batch_size, "batch_size"),
        "hint": _hint(hint),
        "max_time": seconds(max_time, "max_time"),
        "allow_disk_use": allow_disk_use,
        "collation": collation,
        "comment": comment,
    }


def _stages(pipeline: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    if isinstance(pipeline, (Mapping, str, bytes)) or not isinstance(pipeline, Iterable):
        raise TypeError(f"pipeline must be a list of stages, got {type(pipeline).__name__}")
    return list(pipeline)


def _aggregate_arguments(
    batch_size: int | None,
    max_time: float | timedelta | None,
    allow_disk_use: bool | None,
    let: Mapping[str, Any] | None,
    hint: Hint | None,
    collation: Mapping[str, Any] | None,
    comment: str | None,
) -> dict[str, Any]:
    """The options of ``CoreClient.aggregate``, checked."""
    return {
        "batch_size": count(batch_size, "batch_size"),
        "max_time": seconds(max_time, "max_time"),
        "allow_disk_use": allow_disk_use,
        "let_vars": let,
        "hint": _hint(hint),
        "collation": collation,
        "comment": comment,
    }


def _session(client: Client, session: Session | None) -> Session | None:
    """Checks a ``session=`` argument before anything is sent."""
    if session is None:
        return None
    if not isinstance(session, Session):
        raise TypeError(f"session must be a bsonic.Session, got {type(session).__name__}")
    if session.client is not client:
        raise ValueError("the session was started by another client: use it with the client that started it")
    return session


async def _native(client: Client, session: Session | None) -> CoreSession | None:
    """The native session of a ``session=`` argument (started on its first use)."""
    checked = _session(client, session)
    if checked is None:
        return None
    return await checked._core_session(client)


def _update(update: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | list[Mapping[str, Any]]:
    if isinstance(update, Mapping):
        return update
    if isinstance(update, (str, bytes)) or not isinstance(update, Iterable):
        typed = _typed(update)
        got = f"{typed[0]}: {typed[1]}" if typed else type(update).__name__
        raise TypeError(f"update must be a mapping of update operators or a pipeline, got {got}")
    return list(update)


#: The kinds of index keys: ``1`` ascending, ``-1`` descending, and the special indexes.
_INDEX_KINDS: Final = (1, -1, "hashed", "text", "2dsphere", "2d")

#: The verbosities of an explain.
_VERBOSITIES: Final = ("queryPlanner", "executionStats", "allPlansExecution")

#: One key of an index: a field (ascending), or a field and its kind (``bsonic.desc("rating")``).
type IndexKey = str | tuple[str, int | str]


def _index_keys(keys: tuple[Any, ...]) -> tuple[tuple[str, int | str], ...]:
    """The keys of an index as (field, kind) pairs, in order: ``Index("a", desc("b"))``, ``Index({"a": 1})``."""
    if len(keys) == 1 and not isinstance(keys[0], (str, tuple)):
        given: Any = keys[0]
        if isinstance(given, Mapping):
            pairs = list(given.items())
        elif isinstance(given, Sequence) and not isinstance(given, (str, bytes)):
            pairs = list(given)
        else:
            raise TypeError(f"index keys are field names or (field, kind) pairs, got {type(given).__name__}")
    else:
        pairs = [(key, 1) if isinstance(key, str) else key for key in keys]
    if not pairs:
        raise ValueError("an index needs at least one key")
    checked: list[tuple[str, int | str]] = []
    for pair in pairs:
        if not (isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[0], str)):
            raise TypeError(f"index keys are field names or (field, kind) pairs, got {pair!r}")
        name, kind = pair
        if not name:
            raise ValueError("an index key needs a field name")
        if isinstance(kind, bool) or kind not in _INDEX_KINDS:
            raise ValueError(
                f"the kind of index key {name!r} must be 1, -1, 'hashed', 'text', '2dsphere' or '2d', got {kind!r}"
            )
        if any(name == seen for seen, _ in checked):
            raise ValueError(f"index key {name!r} is given twice")
        checked.append((name, kind))
    return tuple(checked)


#: The languages of text indexes (``default_language=``) and text searches: MongoDB's names and
#: codes of the languages it stems, and ``"none"`` (no stemming and no stop words). MongoDB takes
#: them in any case.
TEXT_LANGUAGES: Final = frozenset(
    {
        "none",
        "danish",
        "da",
        "dutch",
        "nl",
        "english",
        "en",
        "finnish",
        "fi",
        "french",
        "fr",
        "german",
        "de",
        "hungarian",
        "hu",
        "italian",
        "it",
        "norwegian",
        "nb",
        "portuguese",
        "pt",
        "romanian",
        "ro",
        "russian",
        "ru",
        "spanish",
        "es",
        "swedish",
        "sv",
        "turkish",
        "tr",
    }
)
#: The bounds of a text index's weights, both excluded.
_MAX_WEIGHT: Final = 100_000


def text_language(language: object, what: str) -> str:
    """``language`` checked: a language that MongoDB's text indexes stem (:data:`TEXT_LANGUAGES`), or ``"none"``.

    Raises:
        TypeError: ``language`` is not a str.
        ValueError: MongoDB has no such language.
    """
    if not isinstance(language, str):
        raise TypeError(f"{what} must be a str, got {type(language).__name__}")
    if language.lower() not in TEXT_LANGUAGES:
        names = sorted(name for name in TEXT_LANGUAGES if len(name) > 2)
        raise ValueError(f"{what} must be a language of MongoDB's text search ({', '.join(names)}), got {language!r}")
    return language


#: What the lint of model indexes finds (``Index(allow=...)`` silences each): an index that starts
#: with the id, and one that is the prefix of another.
LINT_CODES: Final = ("id_prefix", "redundant")
type LintCode = Literal["id_prefix", "redundant"]


@dataclass(frozen=True, slots=True, init=False)
class Index:
    """An index: of a collection (:meth:`Collection.create_indexes`), or declared on a model.

    Example::

        await users.create_indexes([bsonic.Index("email", unique=True), bsonic.Index("org", bsonic.desc("joined"))])


        class Member(bsonic.Model, collection="members"):
            org_id: Attr[ObjectId]
            number: Attr[int]

            number_per_org = bsonic.Index("org_id", "number", unique=True)  # client.ensure_indexes() creates it

    On a collection, keys are stored names. On a model, they are the names of its fields or dotted
    paths through embedded documents (``"address.city"``), which bsonic checks and translates to
    stored names, and the class attribute names the index (``query.hint(Member.number_per_org)``).

    Attributes:
        keys: The indexed fields and their kind, in order: ``1`` ascending, ``-1`` descending
            (:func:`bsonic.desc`), ``"hashed"`` (:func:`bsonic.hashed`), and on collections
            ``"text"``, ``"2dsphere"`` and ``"2d"``. Given as field names, ``(field, kind)``
            pairs, a mapping, or a list of pairs.
        name: The index's name (default: MongoDB's, made of its keys, such as ``email_1``; on a
            model, an index with a partial filter or a collation adds 8 hex digits of their hash).
        unique: Refuse a second document with the same key (a write that would store one raises
            :class:`~bsonic.errors.DuplicateKeyError`, or for a model
            :class:`~bsonic.errors.UniqueConstraintError`).
        sparse: Leave out documents that lack the indexed fields (not on models, whose partial
            filters do more).
        expire_after: A TTL index: delete documents this long (whole seconds or a
            ``timedelta``) after the date in the indexed field. Stored as float seconds.
        partial_filter: Index only the documents this filter matches: a filter, sent as given (as
            ``bsonic.raw_filter()``'s), or on a model a condition of its fields
            (``bsonic.Index("rating", partial_filter=Place.kind == "open")``).
        hidden: Hide the index from the query planner (it is still maintained).
        collation: The index's collation (language-aware string comparison).
        allow: Index lint warnings to silence for this index (models only, see
            :class:`~bsonic.IndexWarning`): ``"id_prefix"`` (it starts with the id) and
            ``"redundant"`` (another index of the model starts with its keys), one or several.
        weights: A text index's weight of each text field (``{"title": 10}``; default 1 each),
            from 1 to 99,999: a search's score adds up each field's matches times its weight.
        default_language: A text index's language (default ``"english"``): how it stems words
            and which stop words it leaves out (:data:`TEXT_LANGUAGES`; ``"none"`` stems nothing).
        language_override: The field of each document that may name its own language (default
            ``"language"``): MongoDB refuses to store a document whose value there is not a
            language it knows (such as ``"en-US"``).
    """

    keys: tuple[tuple[str, int | str], ...]
    name: str | None
    unique: bool | None
    sparse: bool | None
    expire_after: float | None
    partial_filter: Mapping[str, Any] | Condition | None
    hidden: bool | None
    collation: Mapping[str, Any] | None
    allow: tuple[LintCode, ...]
    weights: Mapping[str, int] | None
    default_language: str | None
    language_override: str | None

    def __init__(
        self,
        *keys: IndexKey | Mapping[str, int | str] | Sequence[tuple[str, int | str]],
        name: str | None = None,
        unique: bool | None = None,
        sparse: bool | None = None,
        expire_after: float | timedelta | None = None,
        partial_filter: Mapping[str, Any] | Condition | None = None,
        hidden: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        allow: LintCode | Sequence[LintCode] = (),
        weights: Mapping[str, int] | None = None,
        default_language: str | None = None,
        language_override: str | None = None,
    ) -> None:
        expire = seconds(expire_after, "expire_after", allow_zero=True)
        if expire is not None and not expire.is_integer():
            raise ValueError(f"expire_after must be whole seconds, got {expire_after!r}")
        if name is not None and (not isinstance(name, str) or not name or name == "*"):
            raise ValueError(f"an index name must be a non-empty str other than '*', got {name!r}")
        for option, value in (("unique", unique), ("sparse", sparse), ("hidden", hidden)):
            if value is not None and not isinstance(value, bool):
                raise TypeError(f"{option} must be a bool, got {type(value).__name__}")
        if partial_filter is not None and not isinstance(partial_filter, (Mapping, Condition)):
            raise TypeError(f"partial_filter must be a filter or a condition, got {type(partial_filter).__name__}")
        if collation is not None and not isinstance(collation, Mapping):
            raise TypeError(f"collation must be a mapping, got {type(collation).__name__}")
        allowed: tuple[LintCode, ...] = (allow,) if isinstance(allow, str) else tuple(allow)
        for code in allowed:
            if code not in LINT_CODES:
                raise ValueError(f"allow= takes {' and '.join(repr(known) for known in LINT_CODES)}, got {code!r}")
        pairs = _index_keys(keys)
        text = any(kind == "text" for _, kind in pairs)
        for option, value in (
            ("weights", weights),
            ("default_language", default_language),
            ("language_override", language_override),
        ):
            if value is not None and not text:
                raise ValueError(f"{option}= is an option of text indexes, whose keys are bsonic.text(field)")
        if weights is not None:
            weights = _weights(weights)
        if default_language is not None:
            text_language(default_language, "default_language")
        if language_override is not None and (
            not isinstance(language_override, str)
            or not language_override
            or "." in language_override
            or language_override.startswith("$")
        ):
            raise ValueError(
                "language_override must be the name of a top-level field (no '.', not starting with '$'), got "
                f"{language_override!r}"
            )
        object.__setattr__(self, "keys", pairs)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "unique", unique)
        object.__setattr__(self, "sparse", sparse)
        object.__setattr__(self, "expire_after", expire)
        object.__setattr__(self, "partial_filter", partial_filter)
        object.__setattr__(self, "hidden", hidden)
        object.__setattr__(self, "collation", collation)
        object.__setattr__(self, "allow", tuple(dict.fromkeys(allowed)))
        object.__setattr__(self, "weights", weights)
        object.__setattr__(self, "default_language", default_language)
        object.__setattr__(self, "language_override", language_override)

    def to_core(self) -> IndexDict:
        """The native index specification (``IndexArg`` in ``crates/bsonic-py/src/client.rs``)."""
        partial = self.partial_filter
        if partial is not None and not isinstance(partial, Mapping):
            partial = partial.to_filter()
        return {
            "keys": dict(self.keys),
            "name": self.name,
            "unique": self.unique,
            "sparse": self.sparse,
            "expire_after": self.expire_after,
            "partial_filter": partial,
            "hidden": self.hidden,
            "collation": self.collation,
            "weights": None if self.weights is None else dict(self.weights),
            "default_language": self.default_language,
            "language_override": self.language_override,
        }


def _weights(weights: object) -> dict[str, int]:
    """A text index's weights checked: field names and whole numbers from 1 to 99,999."""
    if not isinstance(weights, Mapping):
        got = type(weights).__name__
        raise TypeError(f"weights must be a mapping of fields to numbers ({{'title': 10}}), got {got}")
    checked: dict[str, int] = {}
    for field, weight in weights.items():
        if not isinstance(field, str) or not field:
            raise TypeError(f"the keys of weights are field names, got {field!r}")
        if isinstance(weight, bool) or not isinstance(weight, int):
            raise TypeError(f"the weight of {field!r} must be an int, got {type(weight).__name__}")
        if not 0 < weight < _MAX_WEIGHT:
            raise ValueError(f"the weight of {field!r} must be from 1 to {_MAX_WEIGHT - 1}, got {weight}")
        checked[field] = weight
    return checked


class Collection:
    """A collection of a database: ``client["app"]["users"]`` or ``database.collection("users")``.

    Cheap to create (nothing is sent): MongoDB creates the collection when something is written
    to it. Documents are plain dicts; see :mod:`bsonic.types` for how BSON types map to Python.

    Filters, updates and pipelines are MongoDB's own syntax, sent as given. Never put a value
    from user input where MongoDB reads operators: wrap it as ``{"field": {"$eq": value}}`` in
    filters and as ``{"$literal": value}`` in pipeline expressions (see the guide). Updates must
    consist of update operators and replacements must not contain any: both are checked before
    anything is sent.

    Its read preference, read concern and write concern are its database's, unless
    :meth:`with_options` (or ``database.collection(name, ...)``) sets its own; a call can set its
    own too (``read_preference=`` and ``read_concern=`` on reads, ``write_concern=`` on writes),
    except in a transaction, which uses the transaction's. Reads in a snapshot session read concern
    ``"snapshot"``.
    """

    __slots__ = ("_client", "_concerns", "_core_view", "_database", "_model", "_name", "_session")

    def __init__(self, database: Database, name: str) -> None:
        self._database = database
        self._client: Client = database.client
        self._name = _check_name(name)
        self._concerns: Concerns = database._concerns
        self._core_view: CoreClient | None = None
        # The model class whose documents the collection holds, when a repository uses it: its
        # operations name it to middleware, spans (``bsonic.model``) and usage records.
        self._model: type | None = None
        # The session its operations run in when they are given none: a session's repositories
        # (``session.model(User)``) read and write through such a collection.
        self._session: Session | None = None

    def _in_session(self, session: Session | None) -> Collection:
        """This collection, its operations run in ``session`` unless they are given one."""
        collection = Collection(self._database, self._name)
        collection._concerns = self._concerns
        collection._model = self._model
        collection._session = session
        return collection

    async def _core(self) -> CoreClient:
        """The core client of the collection's operations (with its settings)."""
        core = await scoped_core(self._client, self._concerns)
        self._core_view = core
        return core

    async def _call_core(
        self,
        session: Session | None,
        what: str,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> CoreClient:
        """The core client of a call that gives its own settings (checked first)."""
        checked = _session(self._client, session)
        concerns = call_concerns(self._concerns, checked, what, read_preference, read_concern, write_concern)
        return await scoped_core(self._client, concerns)

    def with_options(
        self,
        *,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Collection:
        """This collection with other settings (those not given stay as they are); nothing is sent.

        Example::

            audit = client["app"]["audit"].with_options(write_concern=bsonic.WriteConcern.majority(journal=True))
            nearby = users.with_options(read_preference=bsonic.ReadPreference.nearest(tags=[{"region": "eu"}]))

        Args:
            read_preference: Which members serve its reads: a :class:`~bsonic.ReadPreference` or
                a mode's name.
            read_concern: The read concern level of its reads.
            write_concern: How its writes are acknowledged.

        Raises:
            TypeError: A setting of the wrong type.
            ValueError: An invalid setting.
        """
        collection = Collection(self._database, self._name)
        collection._concerns = self._concerns.replaced(read_preference, read_concern, write_concern)
        collection._model = self._model
        collection._session = self._session
        return collection

    @property
    def read_preference(self) -> ReadPreference | None:
        """The read preference of its reads: its own, its database's or the client's (``None``: primary)."""
        return self._concerns.read_preference or self._client.read_preference

    @property
    def read_concern(self) -> ReadConcern | None:
        """The read concern level of its reads: its own, its database's or the client's (``None``: the server's)."""
        return self._concerns.read_concern or self._client.read_concern

    @property
    def write_concern(self) -> WriteConcern | None:
        """How its writes are acknowledged: its own, its database's or the client's (``None``: the server's)."""
        return self._concerns.write_concern or self._client.write_concern

    @property
    def name(self) -> str:
        """The collection's name."""
        return self._name

    @property
    def full_name(self) -> str:
        """The namespace: ``"<database>.<collection>"``."""
        return f"{self._database.name}.{self._name}"

    @property
    def database(self) -> Database:
        """The database the collection belongs to."""
        return self._database

    @override
    def __repr__(self) -> str:
        return f"<bsonic.Collection {self.full_name}>"

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Collection):
            return NotImplemented
        return self._database == other._database and self._name == other._name

    @override
    def __hash__(self) -> int:
        return hash((self._database, self._name))

    # ---- writes ---------------------------------------------------------------------------

    async def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> InsertOneResult:
        """Inserts a document.

        A document without ``_id`` is stored with a new :class:`~bsonic.ObjectId` (the mapping
        passed in is not changed: the result has the id).

        Args:
            document: The document.
            session: Run it in this session (and its transaction, if one is in progress).
            write_concern: How the write is acknowledged (default: the collection's); not in a
                transaction, which has its own.

        Returns:
            The ``_id`` of the document.

        Raises:
            DuplicateKeyError: A unique index (``_id``'s included) has the document's key already.
            InvalidDocumentError: A value BSON cannot store.
        """
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "insert_one", write_concern=write_concern)
        native = await _native(client, session)
        inserted_id = await client._call(
            "insert_one",
            self,
            lambda stats: core.insert_one(self._database.name, self._name, document, session=native, stats=stats),
            session=session,
        )
        return InsertOneResult(inserted_id)

    async def insert_many(
        self,
        documents: Iterable[Mapping[str, Any]],
        *,
        ordered: bool = True,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> InsertManyResult:
        """Inserts documents, in as few round trips as MongoDB allows.

        Args:
            documents: The documents (at least one). Those without ``_id`` get a new ObjectId.
            ordered: Stop at the first document refused (the ones before it stay inserted).
                With ``False``, every document is tried, which is faster on sharded clusters.
            session: Run it in this session (and its transaction, if one is in progress).
            write_concern: How the write is acknowledged (default: the collection's); not in a
                transaction, which has its own.

        Returns:
            The ``_id`` of each document, in order.

        Raises:
            BulkWriteError: Documents were refused: ``.write_errors`` says which and why
                (``.index``), ``.inserted`` the positions of the documents inserted.
        """
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "insert_many", write_concern=write_concern)
        native = await _native(client, session)
        if isinstance(documents, Iterator):  # read once: middleware may run the call again
            documents = list(documents)
        ids = await client._call(
            "insert_many",
            self,
            lambda stats: core.insert_many(
                self._database.name, self._name, documents, ordered=ordered, session=native, stats=stats
            ),
            session=session,
            writes=len(documents) if isinstance(documents, Sized) else None,
        )
        return InsertManyResult(tuple(ids))

    async def update_one(
        self,
        filter: Filter,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        upsert: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> UpdateResult:
        """Updates the first document the filter matches.

        Args:
            filter: Which document to update.
            update: Update operators (``{"$set": {"name": "Ada"}, "$inc": {"logins": 1}}``), or
                an aggregation pipeline (a list of stages such as ``$set`` and ``$unset``).
            upsert: Insert a document when none matches (made of the filter's equalities and
                the update).
            array_filters: Filters of the ``$[<identifier>]`` positional operators.
            hint: The index to use (its name or keys).
            collation: Language-aware string comparison for the filter.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run it in this session (and its transaction, if one is in progress).
            write_concern: How the write is acknowledged (default: the collection's); not in a
                transaction, which has its own.

        Raises:
            ValidationError: ``update`` is not made of update operators (to replace a whole
                document, use :meth:`replace_one`).
        """
        session = self._session if session is None else session
        return await self._update(
            filter, update, False, upsert, array_filters, hint, collation, comment, session, write_concern
        )

    async def update_many(
        self,
        filter: Filter,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        upsert: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> UpdateResult:
        """Updates every document the filter matches (``{}`` for all); see :meth:`update_one`."""
        session = self._session if session is None else session
        return await self._update(
            filter, update, True, upsert, array_filters, hint, collation, comment, session, write_concern
        )

    async def _update(
        self,
        filter: Filter,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        many: bool,
        upsert: bool,
        array_filters: Sequence[Mapping[str, Any]] | None,
        hint: Hint | None,
        collation: Mapping[str, Any] | None,
        comment: str | None,
        session: Session | None,
        write_concern: WriteConcern | None,
    ) -> UpdateResult:
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "update_many" if many else "update_one", write_concern=write_concern)
        native = await _native(client, session)
        matched, modified, upserted_id = await client._call(
            "update_many" if many else "update_one",
            self,
            lambda stats: core.update(
                self._database.name,
                self._name,
                filter,
                _update(update),
                many=many,
                upsert=upsert,
                array_filters=None if array_filters is None else list(array_filters),
                hint=_hint(hint),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )
        return UpdateResult(matched, modified, upserted_id)

    async def replace_one(
        self,
        filter: Filter,
        replacement: Mapping[str, Any],
        *,
        upsert: bool = False,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> UpdateResult:
        """Replaces the first document the filter matches (its ``_id`` stays).

        Args:
            filter: Which document to replace.
            replacement: The new document (no update operators).
            upsert: Insert the replacement when no document matches.
            hint: The index to use (its name or keys).
            collation: Language-aware string comparison for the filter.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run it in this session (and its transaction, if one is in progress).
            write_concern: How the write is acknowledged (default: the collection's); not in a
                transaction, which has its own.

        Raises:
            ValidationError: ``replacement`` contains update operators (use :meth:`update_one`).
        """
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "replace_one", write_concern=write_concern)
        native = await _native(client, session)
        matched, modified, upserted_id = await client._call(
            "replace_one",
            self,
            lambda stats: core.replace_one(
                self._database.name,
                self._name,
                filter,
                replacement,
                upsert=upsert,
                hint=_hint(hint),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )
        return UpdateResult(matched, modified, upserted_id)

    async def delete_one(
        self,
        filter: Filter,
        *,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> DeleteResult:
        """Deletes the first document the filter matches (``session``: run it in this session).

        ``write_concern``: how the delete is acknowledged (default: the collection's).
        """
        session = self._session if session is None else session
        return await self._delete(filter, False, hint, collation, comment, session, write_concern)

    async def delete_many(
        self,
        filter: Filter,
        *,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> DeleteResult:
        """Deletes every document the filter matches (``{}`` for all: the filter is required).

        ``write_concern``: how the delete is acknowledged (default: the collection's).
        """
        session = self._session if session is None else session
        return await self._delete(filter, True, hint, collation, comment, session, write_concern)

    async def _delete(
        self,
        filter: Filter,
        many: bool,
        hint: Hint | None,
        collation: Mapping[str, Any] | None,
        comment: str | None,
        session: Session | None,
        write_concern: WriteConcern | None,
    ) -> DeleteResult:
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "delete_many" if many else "delete_one", write_concern=write_concern)
        native = await _native(client, session)
        deleted = await client._call(
            "delete_many" if many else "delete_one",
            self,
            lambda stats: core.delete(
                self._database.name,
                self._name,
                filter,
                many=many,
                hint=_hint(hint),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )
        return DeleteResult(deleted)

    # ---- reads ----------------------------------------------------------------------------

    async def find_one(
        self,
        filter: Filter | None = None,
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        skip: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
    ) -> Document | None:
        """The first document the filter matches (in ``sort`` order), or ``None``.

        Arguments are those of :meth:`find`.
        """
        session = self._session if session is None else session
        client = self._client
        if read_preference is None and read_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "find_one", read_preference, read_concern)
        native = await _native(client, session)
        return await client._call(
            "find_one",
            self,
            lambda stats: core.find_one(
                self._database.name,
                self._name,
                {} if filter is None else filter,
                projection=_projection(projection),
                sort=_sort(sort),
                skip=count(skip, "skip", minimum=0, maximum=2**63 - 1),
                hint=_hint(hint),
                max_time=seconds(max_time, "max_time"),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )

    async def _find_one_raw(
        self,
        filter: Filter,
        *,
        projection: Projection | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        hint: Hint | None = None,
        max_time: float | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
    ) -> bytes | None:
        """The first document the filter matches, as its bytes (for the model layer; arguments checked)."""
        session = self._session if session is None else session
        client = self._client
        if read_preference is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "find_one", read_preference)
        native = await _native(client, session)
        return await client._call(
            "find_one",
            self,
            lambda stats: core.find_one(
                self._database.name,
                self._name,
                filter,
                projection=_projection(projection),
                sort=_sort(sort),
                skip=skip,
                hint=_hint(hint),
                max_time=max_time,
                collation=collation,
                comment=comment,
                raw=True,
                session=native,
                stats=stats,
            ),
            session=session,
        )

    async def find_one_and_update(
        self,
        filter: Filter,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        upsert: bool = False,
        return_document: Literal["before", "after"] = "before",
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Document | None:
        """Updates the first document the filter matches (in ``sort`` order) and returns it.

        One atomic step (MongoDB's ``findAndModify``): no other writer changes the document
        between the match and the update.

        Example::

            job = await jobs.find_one_and_update(
                {"state": {"$eq": "queued"}},
                {"$set": {"state": "running"}},
                sort={"queued_at": 1},
                return_document="after",
            )

        Args:
            filter: Which document to update.
            update: Update operators, or an aggregation pipeline (as for :meth:`update_one`).
            sort: Which document to take when several match (the first in this order).
            projection: Which fields to return (default: all).
            upsert: Insert a document when none matches.
            return_document: Return the document as it was ``"before"`` the update (the default,
                ``None`` for an upsert that inserted) or as it is ``"after"``.
            array_filters: Filters of the ``$[<identifier>]`` positional operators.
            hint: The index to use (its name or keys).
            max_time: Time limit on the server.
            collation: Language-aware string comparison for the filter and the sort.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run it in this session (and its transaction, if one is in progress).
            write_concern: How the write is acknowledged (default: the collection's); not in a
                transaction, which has its own.

        Returns:
            The document, or ``None`` when none matched (and none was inserted, or
            ``return_document="before"``).

        Raises:
            ValidationError: ``update`` is not made of update operators.
        """
        session = self._session if session is None else session
        return await self._find_and_modify(
            "find_one_and_update",
            filter,
            update=_update(update),
            sort=sort,
            projection=projection,
            upsert=upsert,
            return_after=_return_after(return_document),
            array_filters=array_filters,
            hint=hint,
            max_time=max_time,
            collation=collation,
            comment=comment,
            session=session,
            write_concern=write_concern,
        )

    async def find_one_and_replace(
        self,
        filter: Filter,
        replacement: Mapping[str, Any],
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        upsert: bool = False,
        return_document: Literal["before", "after"] = "before",
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Document | None:
        """Replaces the first document the filter matches (in ``sort`` order) and returns it.

        The arguments are those of :meth:`find_one_and_update`; the replacement keeps the
        document's ``_id``.

        Raises:
            ValidationError: ``replacement`` has update operators (``$set``): use
                :meth:`find_one_and_update`.
        """
        session = self._session if session is None else session
        return await self._find_and_modify(
            "find_one_and_replace",
            filter,
            replacement=replacement,
            sort=sort,
            projection=projection,
            upsert=upsert,
            return_after=_return_after(return_document),
            hint=hint,
            max_time=max_time,
            collation=collation,
            comment=comment,
            session=session,
            write_concern=write_concern,
        )

    async def find_one_and_delete(
        self,
        filter: Filter,
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Document | None:
        """Deletes the first document the filter matches (in ``sort`` order) and returns it.

        The arguments are those of :meth:`find_one_and_update`.

        Returns:
            The deleted document, or ``None`` when none matched.
        """
        session = self._session if session is None else session
        return await self._find_and_modify(
            "find_one_and_delete",
            filter,
            sort=sort,
            projection=projection,
            hint=hint,
            max_time=max_time,
            collation=collation,
            comment=comment,
            session=session,
            write_concern=write_concern,
        )

    async def _find_and_modify(
        self,
        operation: str,
        filter: Filter,
        *,
        update: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        replacement: Mapping[str, Any] | None = None,
        sort: Sort | None = None,
        projection: Projection | None = None,
        upsert: bool = False,
        return_after: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Document | None:
        session = self._session if session is None else session
        client = self._client
        if write_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, operation, write_concern=write_concern)
        native = await _native(client, session)
        return await client._call(
            operation,
            self,
            lambda stats: core.find_and_modify(
                self._database.name,
                self._name,
                filter,
                update=update,
                replacement=replacement,
                sort=_sort(sort),
                projection=_projection(projection),
                upsert=upsert,
                return_after=return_after,
                array_filters=None if array_filters is None else list(array_filters),
                max_time=seconds(max_time, "max_time"),
                hint=_hint(hint),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )

    async def _bulk_write(
        self,
        writes: Sequence[BulkWriteSpec],
        *,
        ordered: bool,
        session: Session | None = None,
        answered: Callable[[BulkWriteAnswer], object] | None = None,
    ) -> BulkWriteAnswer:
        """Writes of documents, an outcome each, with the collection's write concern (for batches).

        ``answered`` gets the core's answer as it comes, before middleware does (see
        ``Client._bulk_write``). See ``CoreClient.bulk_write``: it raises only when nothing was sent.
        """
        session = self._session if session is None else session
        client = self._client
        core = self._core_view or await self._core()
        native = await _native(client, session)

        async def perform(stats: CallStats | None) -> BulkWriteAnswer:
            call = core.bulk_write(writes, ordered=ordered, session=native, stats=stats)
            try:
                answer = await call
            except asyncio.CancelledError:
                client._handed_over("bulk_write", self._database.name, self._name, call)
                raise
            if answered is not None:
                answered(answer)
            return answer

        return await client._call("bulk_write", self, perform, session=session)

    async def _find_and_modify_raw(
        self,
        filter: Filter,
        *,
        update: Mapping[str, Any] | None = None,
        replacement: Mapping[str, Any] | None = None,
        sort: Sort | None = None,
        upsert: bool = False,
        return_after: bool = False,
        array_filters: Sequence[Mapping[str, Any]] | None = None,
        projection: Mapping[str, Any] | None = None,
        session: Session | None = None,
    ) -> bytes | None:
        """:meth:`_find_and_modify`, returning the document's bytes (for the model layer)."""
        session = self._session if session is None else session
        client = self._client
        core = self._core_view or await self._core()
        native = await _native(client, session)
        return await client._call(
            "find_one_and_delete"
            if update is None and replacement is None
            else "find_one_and_replace"
            if update is None
            else "find_one_and_update",
            self,
            lambda stats: core.find_and_modify(
                self._database.name,
                self._name,
                filter,
                update=update,
                replacement=replacement,
                sort=_sort(sort),
                upsert=upsert,
                return_after=return_after,
                array_filters=None if array_filters is None else list(array_filters),
                projection=projection,
                raw=True,
                session=native,
                stats=stats,
            ),
            session=session,
        )

    def find(
        self,
        filter: Filter | None = None,
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        batch_size: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
    ) -> Cursor:
        """The documents the filter matches, as a :class:`~bsonic.Cursor` (nothing is sent yet).

        Example::

            async for user in users.find({"age": {"$gte": 18}}, sort={"age": -1}, limit=10):
                print(user["name"])

        Args:
            filter: Which documents (default: all).
            projection: Which fields to return (default: all).
            sort: The order (default: as stored, which is no order to rely on).
            skip: Documents to skip first.
            limit: The most documents to return (``0`` or ``None``: no limit).
            batch_size: Documents per batch from the server (default: the server's, 101 in the
                first batch and up to 16 MiB in the others).
            hint: The index to use (its name or keys).
            max_time: The server's time limit for the query (seconds or ``timedelta``).
            allow_disk_use: Let a large sort use temporary files on the server.
            collation: Language-aware string comparison for the filter and the sort.
            comment: Shown with the query in the server's logs and profiler.
            session: Run the query, and read every batch, in this session (and its transaction, if
                one is in progress). Each batch is read in the session's turn: await one before
                using the session for something else.
            read_preference: Which members serve the read (default: the collection's); not in a
                transaction, which reads from the primary.
            read_concern: The read concern level of the read (default: the collection's); not in a
                transaction, which has its own, and only ``"snapshot"`` in a snapshot session, which
                reads with it whatever the collection's.

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: A negative ``skip`` or ``limit``, or another value out of range.
        """
        session = self._session if session is None else session
        client = self._client
        database = self._database.name
        name = self._name
        arguments = _find_arguments(
            projection, sort, skip, limit, batch_size, hint, max_time, allow_disk_use, collation, comment
        )
        query = {} if filter is None else filter
        checked = _session(client, session)
        given = None
        if read_preference is not None or read_concern is not None:
            given = call_concerns(self._concerns, checked, "find", read_preference, read_concern)

        async def start() -> tuple[list[Document], CoreCursor[list[Document]] | None]:
            core = (self._core_view or await self._core()) if given is None else await scoped_core(client, given)
            native = await _native(client, checked)
            return await client._call(
                "find",
                self,
                lambda stats: core.find(database, name, query, session=native, stats=stats, **arguments),
                session=checked,
            )

        return Cursor(client, start, target=self, session=checked, options=arguments)

    def find_raw_batches(
        self,
        filter: Filter | None = None,
        projection: Projection | None = None,
        *,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        batch_size: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
    ) -> RawBatchCursor:
        """The batches of :meth:`find` as the server sent them, not decoded (nothing is sent yet).

        Each batch is a :class:`~bsonic.RawBatch` of BSON documents.

        Example::

            async for batch in events.find_raw_batches({"day": {"$eq": day}}, batch_size=10_000):
                archive.write(bytes(batch))

        Args:
            filter: Which documents (default: all).
            projection: Which fields to return (default: all).
            sort: The order (default: as stored, which is no order to rely on).
            skip: Documents to skip first.
            limit: The most documents to return (``0`` or ``None``: no limit).
            batch_size: Documents per batch from the server.
            hint: The index to use (its name or keys).
            max_time: The server's time limit for the query (seconds or ``timedelta``).
            allow_disk_use: Let a large sort use temporary files on the server.
            collation: Language-aware string comparison for the filter and the sort.
            comment: Shown with the query in the server's logs and profiler.
            session: Run the query, and read every batch, in this session (see :meth:`find`).
            read_preference: Which members serve the read (default: the collection's).
            read_concern: The read concern level of the read (default: the collection's); only
                ``"snapshot"`` in a snapshot session.

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: A negative ``skip`` or ``limit``, or another value out of range.
        """
        session = self._session if session is None else session
        client = self._client
        database = self._database.name
        name = self._name
        arguments = _find_arguments(
            projection, sort, skip, limit, batch_size, hint, max_time, allow_disk_use, collation, comment
        )
        query = {} if filter is None else filter
        checked = _session(client, session)
        given = None
        if read_preference is not None or read_concern is not None:
            given = call_concerns(self._concerns, checked, "find", read_preference, read_concern)

        async def start() -> tuple[RawBatch, CoreCursor[RawBatch] | None]:
            core = (self._core_view or await self._core()) if given is None else await scoped_core(client, given)
            native = await _native(client, checked)
            return await client._call(
                "find",
                self,
                lambda stats: core.find(database, name, query, raw=True, session=native, stats=stats, **arguments),
                session=checked,
            )

        return RawBatchCursor(client, start, target=self, session=checked, options=arguments)

    @overload
    async def explain(
        self,
        filter: Filter | None = None,
        *,
        projection: Projection | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        verbosity: Literal["queryPlanner"] = "queryPlanner",
        session: Session | None = None,
    ) -> QueryPlan: ...
    @overload
    async def explain(
        self,
        filter: Filter | None = None,
        *,
        projection: Projection | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        verbosity: Literal["executionStats", "allPlansExecution"],
        session: Session | None = None,
    ) -> ExecutionPlan: ...
    @overload
    async def explain(
        self,
        filter: Filter | None = None,
        *,
        projection: Projection | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        verbosity: ExplainVerbosity,
        session: Session | None = None,
    ) -> QueryPlan: ...
    async def explain(
        self,
        filter: Filter | None = None,
        *,
        projection: Projection | None = None,
        sort: Sort | None = None,
        skip: int | None = None,
        limit: int | None = None,
        hint: Hint | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        verbosity: ExplainVerbosity = "queryPlanner",
        session: Session | None = None,
    ) -> QueryPlan | ExecutionPlan:
        """The server's plan of a :meth:`find` with these arguments: which index it scans and, if asked, what it did.

        Example::

            plan = await users.explain({"email": {"$eq": "ada@example.com"}}, hint="email_1")
            plan["queryPlanner"]["winningPlan"]["stage"]  # "FETCH" over an "IXSCAN"

        It is MongoDB's ``explain`` command, which runs on the primary (as :meth:`Database.command`
        does) whatever the read preference, and which the in-memory MongoDB refuses by name.

        Args:
            filter: Which documents (default: all).
            projection: Which fields to return.
            sort: The order.
            skip: Documents to skip first.
            limit: The most documents (``0`` or ``None``: no limit).
            hint: The index to use (its name or keys).
            max_time: The server's time limit for the query.
            allow_disk_use: Let a large sort use temporary files on the server.
            collation: Language-aware string comparison for the filter and the sort.
            comment: Shown with the query in the server's logs and profiler.
            verbosity: ``"queryPlanner"`` (the default: the plan, the query does not run),
                ``"executionStats"`` (runs it: documents and keys examined, time) or
                ``"allPlansExecution"``.
            session: Run it in this session (MongoDB refuses ``explain`` in a transaction).

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: A negative ``skip`` or ``limit``, an unknown ``verbosity``, or another
                value out of range.
            UnsupportedFeatureError: The in-memory MongoDB.
        """
        if verbosity not in _VERBOSITIES:
            raise ValueError(f"verbosity is one of {', '.join(map(repr, _VERBOSITIES))}, got {verbosity!r}")
        arguments = _find_arguments(
            projection, sort, skip, limit, None, hint, max_time, allow_disk_use, collation, comment
        )
        find: dict[str, Any] = {"find": self._name, "filter": {} if filter is None else filter}
        for key, option in (
            ("projection", "projection"),
            ("sort", "sort"),
            ("skip", "skip"),
            ("hint", "hint"),
            ("allowDiskUse", "allow_disk_use"),
            ("collation", "collation"),
            ("comment", "comment"),
        ):
            if arguments[option] is not None:
                find[key] = arguments[option]
        if arguments["limit"]:  # a limit of 0 is no limit to MongoDB
            find["limit"] = arguments["limit"]
        if arguments["max_time"] is not None:
            find["maxTimeMS"] = math.ceil(arguments["max_time"] * 1000)
        session = self._session if session is None else session
        reply = await self._database.command({"explain": find, "verbosity": verbosity}, session=session)
        return cast("QueryPlan", reply)

    async def count_documents(
        self,
        filter: Filter | None = None,
        *,
        skip: int | None = None,
        limit: int | None = None,
        max_time: float | timedelta | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
    ) -> int:
        """How many documents the filter matches (exact: the server counts them).

        Args:
            filter: Which documents (default: all).
            skip: Documents to skip before counting.
            limit: The most documents to count (``0`` or ``None``: no limit).
            max_time: The server's time limit for the count.
            hint: The index to use (its name or keys).
            collation: Language-aware string comparison for the filter.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run it in this session (and its transaction, if one is in progress).
            read_preference: Which members serve the read (default: the collection's); not in a
                transaction, which reads from the primary.
            read_concern: The read concern level of the read (default: the collection's); not in a
                transaction, which has its own, and only ``"snapshot"`` in a snapshot session, which
                reads with it whatever the collection's.
        """
        session = self._session if session is None else session
        client = self._client
        if read_preference is None and read_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "count_documents", read_preference, read_concern)
        native = await _native(client, session)
        return await client._call(
            "count_documents",
            self,
            lambda stats: core.count_documents(
                self._database.name,
                self._name,
                {} if filter is None else filter,
                skip=count(skip, "skip", minimum=0, maximum=2**63 - 1),
                limit=count(limit, "limit", minimum=0, maximum=2**63 - 1) or None,
                max_time=seconds(max_time, "max_time"),
                hint=_hint(hint),
                collation=collation,
                comment=comment,
                session=native,
                stats=stats,
            ),
            session=session,
        )

    async def distinct(
        self,
        key: str,
        filter: Filter | None = None,
        *,
        max_time: float | timedelta | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
    ) -> list[Any]:
        """The distinct values of a field among the documents the filter matches (MongoDB's ``distinct``).

        An array counts by its elements (``{"tags": ["a", "b"]}`` gives ``"a"`` and ``"b"``), a
        document without the field gives nothing, and ``None`` is a value. Values that MongoDB
        compares as equal count once (``1`` and ``1.0``). The server returns them in its order of
        comparison, and refuses a reply over 16 MiB.

        Example::

            cities = await users.distinct("address.city", {"active": {"$eq": True}})

        Args:
            key: The dotted path of the field.
            filter: Which documents (default: all).
            max_time: The server's time limit for the operation.
            hint: The index to use (its name or keys; MongoDB 7.1 and later).
            collation: Language-aware string comparison for the filter and the values.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run it in this session (and its transaction, if one is in progress; MongoDB
                refuses ``distinct`` on a sharded collection in a transaction).
            read_preference: Which members serve the read (default: the collection's); not in a
                transaction, which reads from the primary.
            read_concern: The read concern level of the read (default: the collection's); not in a
                transaction, which has its own.

        Raises:
            TypeError: A key that is not a ``str``, or another argument of the wrong type.
        """
        return await self._distinct(
            key,
            filter,
            max_time=seconds(max_time, "max_time"),
            hint=hint,
            collation=collation,
            comment=comment,
            session=session,
            read_preference=read_preference,
            read_concern=read_concern,
            raw=False,
        )

    async def _distinct_raw(
        self,
        key: str,
        filter: Filter,
        *,
        max_time: float | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
    ) -> bytes:
        """The values of :meth:`distinct` as the BSON array's bytes (for the model layer; arguments checked)."""
        return await self._distinct(
            key,
            filter,
            max_time=max_time,
            hint=hint,
            collation=collation,
            comment=comment,
            read_preference=read_preference,
            raw=True,
        )

    async def _distinct(
        self,
        key: str,
        filter: Filter | None,
        *,
        max_time: float | None,
        hint: Hint | None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        raw: bool,
    ) -> Any:
        if not isinstance(key, str):
            raise TypeError(f"distinct() takes the dotted path of a field (a str), got {type(key).__name__}")
        session = self._session if session is None else session
        client = self._client
        if read_preference is None and read_concern is None:
            core = self._core_view or await self._core()
        else:
            core = await self._call_core(session, "distinct", read_preference, read_concern)
        native = await _native(client, session)
        database, name, query = self._database.name, self._name, {} if filter is None else filter
        index = _hint(hint)

        def perform(stats: CallStats | None) -> Awaitable[Any]:
            if raw:
                return core.distinct(
                    database, name, key, query, max_time=max_time, hint=index, collation=collation,
                    comment=comment, raw=True, session=native, stats=stats,
                )  # fmt: skip
            return core.distinct(
                database, name, key, query, max_time=max_time, hint=index, collation=collation,
                comment=comment, session=native, stats=stats,
            )  # fmt: skip

        return await client._call("distinct", self, perform, session=session)

    def aggregate(
        self,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        batch_size: int | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        let: Mapping[str, Any] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> Cursor:
        """Runs an aggregation pipeline; its results are a :class:`~bsonic.Cursor` (nothing is sent yet).

        Example::

            pipeline = [{"$match": {"active": True}}, {"$group": {"_id": "$country", "users": {"$sum": 1}}}]
            countries = await users.aggregate(pipeline).to_list()

        Args:
            pipeline: The stages, each a mapping with one ``$stage`` key. In expressions,
                strings that start with ``$`` are field paths: wrap values from user input as
                ``{"$literal": value}``.
            batch_size: Documents per batch from the server.
            max_time: The server's time limit for the pipeline (seconds or ``timedelta``).
            allow_disk_use: Let large stages use temporary files on the server.
            let: Variables for the pipeline (``$$name`` in expressions). Their values are
                expressions too: put a value from user input in ``{"$literal": value}``.
            hint: The index to use (its name or keys).
            collation: Language-aware string comparison.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run the pipeline, and read every batch, in this session (see :meth:`find`).
            read_preference: Which members serve the read (default: the collection's; a pipeline
                with ``$out`` or ``$merge`` may read from a secondary, and writes on the primary).
            read_concern: The read concern level of the read (default: the collection's); only
                ``"snapshot"`` in a snapshot session.
            write_concern: How the writes of ``$out`` or ``$merge`` are acknowledged (default: the
                collection's).

        Raises:
            TypeError: ``pipeline`` is not a list of stages.
        """
        session = self._session if session is None else session
        client = self._client
        database = self._database.name
        name = self._name
        stages = _stages(pipeline)
        arguments = _aggregate_arguments(batch_size, max_time, allow_disk_use, let, hint, collation, comment)
        checked = _session(client, session)
        given = None
        if read_preference is not None or read_concern is not None or write_concern is not None:
            given = call_concerns(self._concerns, checked, "aggregate", read_preference, read_concern, write_concern)

        async def start() -> tuple[list[Document], CoreCursor[list[Document]] | None]:
            core = (self._core_view or await self._core()) if given is None else await scoped_core(client, given)
            native = await _native(client, checked)
            return await client._call(
                "aggregate",
                self,
                lambda stats: core.aggregate(database, name, stages, session=native, stats=stats, **arguments),
                session=checked,
            )

        return Cursor(client, start, target=self, session=checked)

    def aggregate_raw_batches(
        self,
        pipeline: Sequence[Mapping[str, Any]],
        *,
        batch_size: int | None = None,
        max_time: float | timedelta | None = None,
        allow_disk_use: bool | None = None,
        let: Mapping[str, Any] | None = None,
        hint: Hint | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
        session: Session | None = None,
        read_preference: ReadPreference | ReadPreferenceMode | None = None,
        read_concern: ReadConcern | None = None,
        write_concern: WriteConcern | None = None,
    ) -> RawBatchCursor:
        """The batches of :meth:`aggregate` as the server sent them, not decoded (nothing is sent yet).

        Each batch is a :class:`~bsonic.RawBatch` of BSON documents.

        Args:
            pipeline: The stages, each a mapping with one ``$stage`` key. In expressions,
                strings that start with ``$`` are field paths: wrap values from user input as
                ``{"$literal": value}``.
            batch_size: Documents per batch from the server.
            max_time: The server's time limit for the pipeline (seconds or ``timedelta``).
            allow_disk_use: Let large stages use temporary files on the server.
            let: Variables for the pipeline (``$$name`` in expressions). Their values are
                expressions too: put a value from user input in ``{"$literal": value}``.
            hint: The index to use (its name or keys).
            collation: Language-aware string comparison.
            comment: Shown with the operation in the server's logs and profiler.
            session: Run the pipeline, and read every batch, in this session (see :meth:`find`).
            read_preference: Which members serve the read (default: the collection's; a pipeline
                with ``$out`` or ``$merge`` may read from a secondary, and writes on the primary).
            read_concern: The read concern level of the read (default: the collection's); only
                ``"snapshot"`` in a snapshot session.
            write_concern: How the writes of ``$out`` or ``$merge`` are acknowledged (default: the
                collection's).

        Raises:
            TypeError: ``pipeline`` is not a list of stages.
        """
        session = self._session if session is None else session
        client = self._client
        database = self._database.name
        name = self._name
        stages = _stages(pipeline)
        arguments = _aggregate_arguments(batch_size, max_time, allow_disk_use, let, hint, collation, comment)
        checked = _session(client, session)
        given = None
        if read_preference is not None or read_concern is not None or write_concern is not None:
            given = call_concerns(self._concerns, checked, "aggregate", read_preference, read_concern, write_concern)

        async def start() -> tuple[RawBatch, CoreCursor[RawBatch] | None]:
            core = (self._core_view or await self._core()) if given is None else await scoped_core(client, given)
            native = await _native(client, checked)
            return await client._call(
                "aggregate",
                self,
                lambda stats: core.aggregate(
                    database, name, stages, raw=True, session=native, stats=stats, **arguments
                ),
                session=checked,
            )

        return RawBatchCursor(client, start, target=self, session=checked)

    # ---- indexes and the collection itself -----------------------------------------------

    async def create_index(
        self,
        keys: IndexKeys,
        *,
        name: str | None = None,
        unique: bool | None = None,
        sparse: bool | None = None,
        expire_after: float | timedelta | None = None,
        partial_filter: Mapping[str, Any] | None = None,
        hidden: bool | None = None,
        collation: Mapping[str, Any] | None = None,
    ) -> str:
        """Creates an index (nothing happens if the same index exists already).

        Example::

            await users.create_index("email", unique=True)
            await sessions.create_index("created_at", expire_after=timedelta(days=30))

        Arguments are the attributes of :class:`Index`.

        Returns:
            The index's name.

        Raises:
            CommandError: An index of the same name or keys exists with other options.
            DuplicateKeyError: ``unique``, and documents already share a key.
        """
        index = Index(
            keys,
            name=name,
            unique=unique,
            sparse=sparse,
            expire_after=expire_after,
            partial_filter=partial_filter,
            hidden=hidden,
            collation=collation,
        )
        (created,) = await self.create_indexes([index])
        return created

    async def create_indexes(self, indexes: Sequence[Index]) -> list[str]:
        """Creates several indexes in one command (those that exist already are left as they are).

        Returns:
            The names of the indexes, in order.
        """
        specs = []
        for position, index in enumerate(indexes):
            if not isinstance(index, Index):
                raise TypeError(f"indexes[{position}] must be a bsonic.Index, got {type(index).__name__}")
            specs.append(index.to_core())
        core = self._core_view or await self._core()  # with the collection's write concern
        return await self._client._call(
            "create_indexes",
            self,
            lambda stats: core.create_indexes(self._database.name, self._name, specs, stats=stats),
        )

    async def list_indexes(self) -> list[Document]:
        """The collection's indexes, as the server describes them (``[]`` if it does not exist)."""
        client = self._client
        database = self._database.name
        name = self._name

        async def start() -> tuple[list[Document], CoreCursor[list[Document]] | None]:
            core = client._core_client or await client._core()
            return await client._call(
                "list_indexes", self, lambda stats: core.list_indexes(database, name, stats=stats)
            )

        return await Cursor(client, start, target=self).to_list()

    def watch(
        self,
        pipeline: Sequence[Mapping[str, Any]] = (),
        *,
        full_document: FullDocument | None = None,
        full_document_before_change: FullDocumentBeforeChange | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: Timestamp | None = None,
        batch_size: int | None = None,
        max_await_time: float | timedelta | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> ChangeStream:
        """The changes to the collection, as they happen: a :class:`~bsonic.ChangeStream` (nothing is sent yet).

        The stream starts on the server when it is entered, started or first read; change
        streams need a replica set or a sharded cluster (on a standalone server, starting one
        raises :class:`~bsonic.errors.UnsupportedTopologyError`). See
        ``docs/guides/change-streams.md``::

            async with orders.watch([{"$match": {"operationType": "insert"}}]) as stream:
                async for change in stream:
                    await ship(change["fullDocument"])

        Args:
            pipeline: Stages after ``$changeStream`` that filter or reshape the events
                (``$match``, ``$project``, ``$addFields``, ...); they must keep ``_id``, the
                resume token. They are sent as given: values from user input go in
                ``{"$eq": value}`` in a ``$match``, and in ``{"$literal": value}`` in the
                expressions of ``$project`` and ``$addFields``.
            full_document: What update events carry as ``fullDocument``: ``"update_lookup"``
                (the document as it is when the event is read), ``"when_available"`` or
                ``"required"`` (the post-image, which the collection must keep:
                ``changeStreamPreAndPostImages``); inserts and replaces carry it anyway.
            full_document_before_change: ``"when_available"`` or ``"required"``: events of
                updates, replaces and deletes carry the document before the change
                (pre-images, which the collection must keep).
            resume_after: Start after the change of this resume token (``stream.resume_token``,
                or a change's ``_id``).
            start_after: As ``resume_after``, and also after an invalidation (to go on after
                a collection was dropped and created again).
            start_at_operation_time: Start at this cluster time (a ``Timestamp``, such as a
                change's ``clusterTime``).
            batch_size: Changes per batch from the server.
            max_await_time: How long the server waits for changes before it answers a batch
                with none (seconds or ``timedelta``; the server's default is 1 s).
            show_expanded_events: Report DDL events too (``create``, ``createIndexes``, ...).
            collation: Language-aware string comparison for the pipeline.
            comment: Shown with the operation in the server's logs and profiler.

        Raises:
            TypeError: An argument of the wrong type.
            ValueError: More than one of ``resume_after``, ``start_after`` and
                ``start_at_operation_time``, an unknown ``full_document``, or a resume token
                without its ``_data`` text or with a key that starts with ``$`` (a token from a
                request: answer 400).
        """
        stages, options = watch_arguments(
            pipeline,
            full_document=full_document,
            full_document_before_change=full_document_before_change,
            resume_after=resume_after,
            start_after=start_after,
            start_at_operation_time=start_at_operation_time,
            batch_size=batch_size,
            max_await_time=max_await_time,
            show_expanded_events=show_expanded_events,
            collation=collation,
            comment=comment,
        )
        return change_stream(self._client, self, stages, options, self._concerns)

    def watch_raw_batches(
        self,
        pipeline: Sequence[Mapping[str, Any]] = (),
        *,
        full_document: FullDocument | None = None,
        full_document_before_change: FullDocumentBeforeChange | None = None,
        resume_after: Mapping[str, Any] | None = None,
        start_after: Mapping[str, Any] | None = None,
        start_at_operation_time: Timestamp | None = None,
        batch_size: int | None = None,
        max_await_time: float | timedelta | None = None,
        show_expanded_events: bool | None = None,
        collation: Mapping[str, Any] | None = None,
        comment: str | None = None,
    ) -> RawBatchChangeStream:
        """The changes of :meth:`watch` as the server sent them: batches of BSON change events, not decoded.

        Each batch is a :class:`~bsonic.RawBatch`; the arguments are those of :meth:`watch` (the
        pipeline is sent as given, as there)::

            async with orders.watch_raw_batches() as stream:
                async for batch in stream:
                    await archive.write(bytes(batch))
        """
        stages, options = watch_arguments(
            pipeline,
            full_document=full_document,
            full_document_before_change=full_document_before_change,
            resume_after=resume_after,
            start_after=start_after,
            start_at_operation_time=start_at_operation_time,
            batch_size=batch_size,
            max_await_time=max_await_time,
            show_expanded_events=show_expanded_events,
            collation=collation,
            comment=comment,
        )
        return raw_batch_change_stream(self._client, self, stages, options, self._concerns)

    async def drop_index(self, name: str) -> None:
        """Deletes the index ``name`` (``"_id_"``, the index of ``_id``, cannot be dropped)."""
        core = self._core_view or await self._core()  # with the collection's write concern
        await self._client._call(
            "drop_index", self, lambda stats: core.drop_index(self._database.name, self._name, name, stats=stats)
        )

    async def drop(self) -> None:
        """Deletes the collection, its documents and its indexes (nothing happens if it does not exist)."""
        core = self._core_view or await self._core()  # with the collection's write concern
        await self._client._call(
            "drop", self, lambda stats: core.drop_collection(self._database.name, self._name, stats=stats)
        )


def _return_after(return_document: str) -> bool:
    if return_document not in ("before", "after"):
        raise ValueError(f'return_document must be "before" or "after", got {return_document!r}')
    return return_document == "after"
